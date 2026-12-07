"""SQLite 样例库管理：golden 快照、运行库、独占恢复与故障注入。

恢复是“用例退出后、库可再次被用例使用前”的唯一闸门：
- 正常恢复：把 golden 快照原子复制覆盖 runtime 库，并做校验和比对；
- 注入 slow：恢复前 sleep 指定秒数（模拟磁盘/快照慢）；
- 注入 error：在恢复闸门抛出 RestoreError，编排器据此把该库本批停用。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import config
from .sample_data import SEED_SQL


class RestoreError(RuntimeError):
    """库恢复失败（含故障注入的恢复报错）。"""


@dataclass
class RestoreInfo:
    db: str
    ok: bool
    duration_ms: int
    checksum: str | None = None
    error: str | None = None
    injected: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "db": self.db,
            "ok": self.ok,
            "duration_ms": self.duration_ms,
            "checksum": self.checksum,
            "error": self.error,
            "injected": self.injected,
        }


@dataclass
class DbObservation:
    """一次尽力而为（不等待）的库状态观测。

    用于批次详情展示：读取时绝不排队等 SQLite 写锁。
    `readable=False` 表示版本/校验和这次没读全，调用方应标为未知
    或改用上次已核验的值。
    """

    name: str
    version: str | None = None
    checksum: str | None = None
    readable: bool = False
    locked: bool = False
    note: str | None = None
    observed_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "checksum": self.checksum,
            "readable": self.readable,
            "locked": self.locked,
            "note": self.note,
            "observed_at": self.observed_at,
        }


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _remove_sqlite_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        p = Path(str(path) + suffix)
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


class DatabaseManager:
    """管理三个库的 golden / runtime 文件。

    data_dir 可注入临时目录（自测用）；默认取 config.DATA_DIR。
    """

    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir is not None else config.DATA_DIR
        self.golden_dir = self.data_dir / "golden"
        self.runtime_dir = self.data_dir / "runtime"
        self.golden_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.ensure_seeded()

    # ------------------------------------------------------------------ seed
    def golden_path(self, name: str) -> Path:
        return self.golden_dir / config.DB_META[name]["file"]

    def runtime_path(self, name: str) -> Path:
        return self.runtime_dir / config.DB_META[name]["file"]

    def ensure_seeded(self, force: bool = False) -> list[str]:
        """确保三个 golden 与 runtime 样例库存在。返回本次初始化的库名。"""
        created: list[str] = []
        for name in config.DB_NAMES:
            golden = self.golden_path(name)
            if force or not golden.exists():
                self._build_golden(name, golden)
                created.append(name)
            runtime = self.runtime_path(name)
            if force or not runtime.exists():
                self._copy_golden_to_runtime(name)
        return created

    def _build_golden(self, name: str, golden: Path) -> None:
        if golden.exists():
            golden.unlink()
        _remove_sqlite_sidecars(golden)
        conn = sqlite3.connect(str(golden))
        try:
            conn.executescript(SEED_SQL[name])
            conn.commit()
            # 确认没有残留 WAL，快照文件即为完整状态
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        _remove_sqlite_sidecars(golden)

    def _copy_golden_to_runtime(self, name: str) -> None:
        src = self.golden_path(name)
        dst = self.runtime_path(name)
        _remove_sqlite_sidecars(dst)
        tmp = dst.with_name(dst.name + ".seed-tmp")
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
        _remove_sqlite_sidecars(dst)

    # --------------------------------------------------------------- restore
    def reset_all_to_golden(self) -> dict[str, RestoreInfo]:
        """批次开始前把所有 runtime 库重置为样例初态（不注入故障）。"""
        result: dict[str, RestoreInfo] = {}
        for name in config.DB_NAMES:
            result[name] = self.restore(name, fault=None)
        return result

    def restore(self, name: str, fault: dict[str, Any] | None = None) -> RestoreInfo:
        """把指定 runtime 库恢复为 golden 初态。

        fault 形如 {"mode": "slow", "delay": 1.5} / {"mode": "error"} / None。
        失败时抛 RestoreError，由编排器捕获并停用该库。
        """
        label = config.DB_META[name]["label"]
        mode = (fault or {}).get("mode", config.FAULT_NORMAL)
        delay = float((fault or {}).get("delay", 0.0) or 0.0)
        started = time.monotonic()

        # 1) 故障注入：恢复变慢（在恢复动作之前等待，模拟存储卡顿/快照重放慢）
        if mode == config.FAULT_SLOW and delay > 0:
            time.sleep(delay)

        # 2) 故障注入：恢复报错（闸门失败，runtime 保持用例退出后的脏状态，
        #    该库随后被编排器停用，不会再被任何用例使用）
        if mode == config.FAULT_ERROR:
            raise RestoreError(f"注入故障：{label}（{name}）快照恢复失败（restore fault=error）")

        # 3) 原子替换：golden -> 临时文件 -> os.replace 覆盖 runtime
        golden = self.golden_path(name)
        runtime = self.runtime_path(name)
        if not golden.exists():
            raise RestoreError(f"{label}（{name}）golden 快照缺失：{golden}")

        _remove_sqlite_sidecars(runtime)
        tmp = runtime.with_name(runtime.name + ".restore-tmp")
        try:
            shutil.copyfile(golden, tmp)
            if sha256_file(tmp) != sha256_file(golden):
                raise RestoreError(f"{label}（{name}）恢复副本校验和与 golden 不一致")
            os.replace(tmp, runtime)
            _remove_sqlite_sidecars(runtime)
        except RestoreError:
            raise
        except OSError as exc:
            raise RestoreError(f"{label}（{name}）恢复时发生 I/O 错误：{exc}") from exc
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

        # 4) 恢复后完整性 + 校验和复核
        checksum = sha256_file(runtime)
        try:
            conn = sqlite3.connect(f"file:{runtime}?mode=ro", uri=True)
            try:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
                version = conn.execute("SELECT version FROM schema_version").fetchone()[0]
            finally:
                conn.close()
        except sqlite3.DatabaseError as exc:
            raise RestoreError(f"{label}（{name}）恢复后完整性检查失败：{exc}") from exc
        if integrity != "ok":
            raise RestoreError(f"{label}（{name}）PRAGMA integrity_check={integrity}")
        if version != config_sample_version():
            raise RestoreError(
                f"{label}（{name}）恢复后版本为 {version}，应为样例初态 {config_sample_version()}"
            )

        duration_ms = int((time.monotonic() - started) * 1000)
        return RestoreInfo(
            db=name,
            ok=True,
            duration_ms=duration_ms,
            checksum=checksum[:12],
            injected=mode if mode != config.FAULT_NORMAL else None,
        )

    # ------------------------------------------------------------- inspection
    def checksum(self, name: str) -> str:
        return sha256_file(self.runtime_path(name))

    def golden_checksum(self, name: str) -> str:
        return sha256_file(self.golden_path(name))

    def read_version(self, name: str) -> str | None:
        try:
            conn = sqlite3.connect(f"file:{self.runtime_path(name)}?mode=ro", uri=True)
            try:
                row = conn.execute("SELECT version FROM schema_version").fetchone()
                return row[0] if row else None
            finally:
                conn.close()
        except sqlite3.DatabaseError:
            return None

    def read_version_observe(self, name: str, timeout: float = 0.15) -> tuple[str | None, bool]:
        """尽力读取版本：不排队等写锁。返回 (version, locked)。

        读不到（锁/IO 错误）时返回 (None, True 或 False)，调用方必须按“未知”处理。
        """
        try:
            conn = sqlite3.connect(
                f"file:{self.runtime_path(name)}?mode=ro", uri=True, timeout=timeout,
            )
            try:
                row = conn.execute("SELECT version FROM schema_version").fetchone()
                return (row[0] if row else None, False)
            finally:
                conn.close()
        except sqlite3.OperationalError as exc:
            locked = "locked" in str(exc).lower() or "busy" in str(exc).lower()
            return (None, locked)
        except sqlite3.DatabaseError:
            return (None, False)

    def checksum_observe(self, name: str) -> str | None:
        """尽力计算 runtime 校验和；文件不可读或计算期间被改写时返回 None。"""
        path = self.runtime_path(name)
        try:
            before = path.stat()
            digest = sha256_file(path)
            after = path.stat()
        except OSError:
            return None
        # 哈希期间文件被替换/追加（如 SQLite 写事务）则此校验和不对应任一稳定状态
        if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
            return None
        return digest

    def observe(self, name: str) -> DbObservation:
        """尽力观测库的当前版本与校验和，绝不因写锁而阻塞详情查询。"""
        checksum = self.checksum_observe(name)
        version, locked = self.read_version_observe(name)
        if checksum is not None and version is not None:
            return DbObservation(name=name, version=version, checksum=checksum, readable=True)
        if locked:
            note = "库正被写事务占用（SQLite 写锁），本次未排队等待"
        elif checksum is None:
            note = "库文件当前不可读"
        else:
            note = "schema_version 当前不可读"
        return DbObservation(
            name=name, version=version, checksum=checksum, readable=False,
            locked=locked, note=note,
        )


def config_sample_version() -> str:
    from .sample_data import SEED_VERSION

    return SEED_VERSION

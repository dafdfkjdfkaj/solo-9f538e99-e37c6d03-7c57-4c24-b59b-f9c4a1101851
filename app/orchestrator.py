"""批次编排器：两个执行位 + 库级独占 + 用例后恢复闸门 + 故障停用。

调度模型
--------
* 一个批次包含若干已注册 pytest 用例（CaseDef）。
* 批次开始时把三个 runtime 库全部从 golden 重置为样例初态。
* 一个协调线程按目录顺序扫描“尚未终态”的用例：
  当且仅当该用例所需的**全部库**都处于 READY（可用且已恢复到初态）时，
  才原子地把这些库置为 BUSY 并把用例派给一个空闲执行位（A/B）。
  需要同一库的用例因此天然串行；所需库互不相交的用例可在两个执行位并行。
* 执行位线程跑真实 pytest 子进程；进程退出后逐库执行恢复：
  - 恢复成功 -> 库回到 READY，可再次派发；
  - 恢复失败（含注入报错）-> 库本批永久 DISABLED，
    后续任何需要它的用例直接置 BLOCKED 并写明停跑原因，其余库照常调度。
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from . import config
from .catalog import CaseDef
from .db_manager import DatabaseManager, RestoreError, RestoreInfo
from .runner import PytestRunner, PytestResult

# ------------------------------------------------------------------ 状态常量
STATUS_QUEUED = "queued"        # 排队等待派发
STATUS_RUNNING = "running"      # 已占库、pytest 实跑中（含退出后的恢复阶段）
STATUS_PASSED = "passed"        # pytest 退出码 0
STATUS_FAILED = "failed"        # pytest 非 0（含用例主动注入失败）
STATUS_TIMEOUT = "timeout"      # pytest 超时被杀
STATUS_BLOCKED = "blocked"      # 因依赖库被停用而未开跑
STATUS_CANCELLED = "cancelled"  # 批次取消，未开跑

TERMINAL_CASE_STATUSES = {
    STATUS_PASSED,
    STATUS_FAILED,
    STATUS_TIMEOUT,
    STATUS_BLOCKED,
    STATUS_CANCELLED,
}

DB_READY = "ready"
DB_BUSY = "busy"
DB_RESTORING = "restoring"
DB_DISABLED = "disabled"

BATCH_RUNNING = "running"
BATCH_DONE = "done"
BATCH_CANCELLED = "cancelled"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _fmt_clock(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%H:%M:%S", time.localtime(ts)) + f".{int((ts % 1) * 1000):03d}"


@dataclass
class RestoreRecord:
    db: str
    ok: bool
    duration_ms: int
    checksum: str | None = None
    error: str | None = None
    injected: str | None = None
    at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        d = {
            "db": self.db,
            "ok": self.ok,
            "duration_ms": self.duration_ms,
            "checksum": self.checksum,
            "error": self.error,
            "injected": self.injected,
            "at": self.at,
            "clock": _fmt_clock(self.at),
        }
        return d


@dataclass
class CaseRecord:
    case: CaseDef
    seq: int
    status: str = STATUS_QUEUED
    slot: str | None = None
    queued_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    wait_ms: int | None = None          # 排队 -> 获得执行位/库并开跑
    pytest_duration_ms: int | None = None
    occupied_duration_ms: int | None = None  # 派发 -> 恢复全部完成（占用执行位时长）
    exit_code: int | None = None
    summary: str | None = None
    output: str = ""
    timed_out: bool = False
    stop_reason: str | None = None
    case_fault: str | None = None
    restores: list[RestoreRecord] = field(default_factory=list)
    interval: tuple[float, float] | None = None  # pytest 实际执行区间（自测用）

    @property
    def id(self) -> str:
        return self.case.id

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.case.id,
            "seq": self.seq,
            "node": self.case.node,
            "title": self.case.title,
            "summary": self.case.summary,
            "dbs": list(self.case.dbs),
            "db_labels": [config.DB_META[d]["label"] for d in self.case.dbs],
            "group": self.case.group,
            "writes": self.case.writes,
            "status": self.status,
            "slot": self.slot,
            "queued_clock": _fmt_clock(self.queued_at),
            "started_clock": _fmt_clock(self.started_at),
            "finished_clock": _fmt_clock(self.finished_at),
            "wait_ms": self.wait_ms,
            "pytest_duration_ms": self.pytest_duration_ms,
            "occupied_duration_ms": self.occupied_duration_ms,
            "exit_code": self.exit_code,
            "summary": self.summary,
            "output": self.output,
            "timed_out": self.timed_out,
            "stop_reason": self.stop_reason,
            "case_fault": self.case_fault,
            "restores": [r.to_dict() for r in self.restores],
        }


@dataclass
class DbRuntime:
    name: str
    state: str = DB_READY
    holder_case: str | None = None
    disabled_reason: str | None = None
    restore_count: int = 0
    last_restore: RestoreRecord | None = None

    def to_dict(self) -> dict[str, Any]:
        meta = config.DB_META[self.name]
        return {
            "name": self.name,
            "label": meta["label"],
            "file": meta["file"],
            "desc": meta["desc"],
            "emoji": meta["emoji"],
            "state": self.state,
            "holder_case": self.holder_case,
            "disabled_reason": self.disabled_reason,
            "restore_count": self.restore_count,
            "last_restore": self.last_restore.to_dict() if self.last_restore else None,
            "checksum": None,  # 由 snapshot 填充（需要读文件，避免持锁 IO）
            "version": None,
        }


@dataclass
class Event:
    ts: float
    level: str
    message: str
    kind: str = "info"

    def to_dict(self) -> dict[str, Any]:
        return {"ts": self.ts, "clock": _fmt_clock(self.ts), "level": self.level,
                "message": self.message, "kind": self.kind}


class Batch:
    def __init__(self, case_defs: list[CaseDef], faults: dict[str, Any],
                 slot_count: int = config.SLOT_COUNT) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.created_at = time.time()
        self.faults = faults
        self.slot_count = slot_count
        self.records: list[CaseRecord] = [
            CaseRecord(case=c, seq=i + 1, case_fault=(faults.get("case_faults") or {}).get(c.id))
            for i, c in enumerate(case_defs)
        ]
        self.records_by_id: dict[str, CaseRecord] = {r.id: r for r in self.records}
        self.dbs: dict[str, DbRuntime] = {name: DbRuntime(name=name) for name in config.DB_NAMES}
        self.slots: dict[str, dict[str, Any]] = {
            slot_id: {"id": slot_id, "case_id": None, "started_at": None}
            for slot_id in ("A", "B")[:slot_count]
        }
        self.events: deque[Event] = deque(maxlen=300)
        self.status = BATCH_RUNNING
        self.cancel_requested = False
        self.coordinator: threading.Thread | None = None
        self.finished_at: float | None = None

    # -- 事件 -------------------------------------------------------------
    def log(self, message: str, level: str = "info", kind: str = "info") -> None:
        self.events.append(Event(ts=time.time(), level=level, message=message, kind=kind))

    def is_terminal(self) -> bool:
        return all(r.status in TERMINAL_CASE_STATUSES for r in self.records)

    def to_dict(self, db_manager: DatabaseManager | None = None) -> dict[str, Any]:
        db_dicts = []
        for name, dr in self.dbs.items():
            d = dr.to_dict()
            if db_manager is not None:
                try:
                    d["checksum"] = db_manager.checksum(name)[:12]
                    d["version"] = db_manager.read_version(name)
                except Exception:  # noqa: BLE001 - 快照展示不应因读取失败而崩
                    d["checksum"] = None
                    d["version"] = None
            db_dicts.append(d)
        slots = []
        for sid, s in self.slots.items():
            rec = self.records_by_id.get(s["case_id"]) if s["case_id"] else None
            slots.append({
                "id": sid,
                "case_id": s["case_id"],
                "case_title": rec.case.title if rec else None,
                "status": rec.status if rec else None,
                "started_clock": _fmt_clock(s["started_at"]),
            })
        terminal = sum(1 for r in self.records if r.status in TERMINAL_CASE_STATUSES)
        counts: dict[str, int] = {}
        for r in self.records:
            counts[r.status] = counts.get(r.status, 0) + 1
        return {
            "id": self.id,
            "created_clock": _fmt_clock(self.created_at),
            "status": self.status,
            "cancel_requested": self.cancel_requested,
            "slot_count": self.slot_count,
            "faults": self.faults,
            "progress": {"terminal": terminal, "total": len(self.records), "counts": counts},
            "slots": slots,
            "dbs": db_dicts,
            "cases": [r.to_dict() for r in self.records],
            "events": [e.to_dict() for e in self.events],
            "finished_clock": _fmt_clock(self.finished_at),
        }


class Orchestrator:
    """批次管理器：同一时刻只运行一个批次（本地 CI 控制台语义）。"""

    def __init__(
        self,
        db_manager: DatabaseManager | None = None,
        runner: PytestRunner | None = None,
        slot_count: int = config.SLOT_COUNT,
    ) -> None:
        self.db = db_manager or DatabaseManager()
        self.runner = runner or PytestRunner()
        self.slot_count = slot_count
        self._cond = threading.Condition()
        self.current: Batch | None = None
        self.history: deque[Batch] = deque(maxlen=config.HISTORY_LIMIT)

    # ------------------------------------------------------------- 批次控制
    def start_batch(self, case_ids: list[str], faults: dict[str, Any] | None = None) -> Batch:
        from .catalog import validate_case_ids

        case_defs = validate_case_ids(case_ids)
        faults = self._normalize_faults(faults or {})

        with self._cond:
            if self.current is not None and self.current.status == BATCH_RUNNING:
                raise RuntimeError("已有批次正在运行，请等待结束或取消后再启动新批次")
            # 上一批入历史
            if self.current is not None:
                self.history.append(self.current)
            batch = Batch(case_defs, faults, slot_count=self.slot_count)
            self.current = batch

        # 批次开跑前：三个库全部从 golden 重置为样例初态（同步完成，失败则不开批）
        try:
            reset = self.db.reset_all_to_golden()
        except RestoreError as exc:
            with self._cond:
                batch.status = BATCH_DONE
                batch.finished_at = time.time()
                batch.log(f"批次初始化失败：{exc}", level="error", kind="batch")
                for r in batch.records:
                    r.status = STATUS_BLOCKED
                    r.stop_reason = f"批次初始化恢复样例库失败：{exc}"
                    r.finished_at = time.time()
                    r.wait_ms = int((r.finished_at - r.queued_at) * 1000)
            raise
        for name, info in reset.items():
            batch.log(
                f"样例初态就绪：{config.DB_META[name]['label']}({name}) "
                f"checksum={info.checksum}，重置耗时 {info.duration_ms}ms",
                kind="init",
            )
        batch.log(
            f"批次 {batch.id} 启动：{len(batch.records)} 个用例，{batch.slot_count} 个执行位；"
            f"故障配置={faults}",
            kind="batch",
        )
        if faults["case_faults"]:
            for cid, mode in faults["case_faults"].items():
                batch.log(f"用例故障注入：{cid} -> {mode}", level="warn", kind="fault")
        for name, f in faults["restore_faults"].items():
            if f["mode"] != config.FAULT_NORMAL:
                batch.log(
                    f"恢复故障注入：{config.DB_META[name]['label']}({name}) "
                    f"-> {f['mode']}" + (f" delay={f.get('delay')}s" if f["mode"] == "slow" else ""),
                    level="warn",
                    kind="fault",
                )

        coord = threading.Thread(
            target=self._coordinate, args=(batch,), name=f"coord-{batch.id}", daemon=True
        )
        batch.coordinator = coord
        coord.start()
        return batch

    def cancel_batch(self, batch_id: str) -> Batch:
        with self._cond:
            batch = self._get_batch_locked(batch_id)
            if batch.status != BATCH_RUNNING:
                return batch
            batch.cancel_requested = True
            batch.log("收到取消请求：排队中的用例将标记为已取消，在跑用例跑完并完成恢复。",
                      level="warn", kind="cancel")
            self._cond.notify_all()
            return batch

    def get_batch(self, batch_id: str) -> Batch | None:
        with self._cond:
            return self._find_batch_locked(batch_id)

    def current_batch(self) -> Batch | None:
        with self._cond:
            return self.current

    def list_batches(self) -> list[dict[str, Any]]:
        with self._cond:
            batches = list(self.history) + ([self.current] if self.current else [])
            out = []
            for b in reversed(batches):
                d = b.to_dict()
                d.pop("events", None)
                d.pop("cases", None)
                out.append(d)
            return out

    def snapshot(self, batch_id: str | None = None) -> dict[str, Any] | None:
        with self._cond:
            batch = self._find_batch_locked(batch_id) if batch_id else self.current
            if batch is None:
                return None
            return batch.to_dict(db_manager=self.db)

    def wait_for_batch(self, batch: Batch, timeout: float = 120.0) -> Batch:
        """供自测/脚本同步等待批次结束。"""
        deadline = time.time() + timeout
        while batch.status == BATCH_RUNNING and time.time() < deadline:
            if batch.coordinator is not None:
                batch.coordinator.join(timeout=0.5)
        return batch

    # ------------------------------------------------------------- 故障归一化
    @staticmethod
    def _normalize_faults(raw: dict[str, Any]) -> dict[str, Any]:
        raw = raw or {}
        case_faults: dict[str, str] = {}
        cf = raw.get("case_faults") or {}
        if isinstance(cf, dict):
            for cid, mode in cf.items():
                if mode == config.CASE_FAULT_COMMIT_THEN_FAIL:
                    case_faults[cid] = mode
        restore_faults: dict[str, dict[str, Any]] = {}
        rf = raw.get("restore_faults") or {}
        for name in config.DB_NAMES:
            spec = (rf or {}).get(name) or {}
            mode = spec.get("mode", config.FAULT_NORMAL)
            if mode not in config.RESTORE_FAULT_MODES:
                mode = config.FAULT_NORMAL
            delay = 0.0
            try:
                delay = max(0.0, float(spec.get("delay", 0.0)))
            except (TypeError, ValueError):
                delay = 0.0
            restore_faults[name] = {"mode": mode, "delay": delay}
        return {"case_faults": case_faults, "restore_faults": restore_faults}

    def _find_batch_locked(self, batch_id: str) -> Batch | None:
        if self.current is not None and self.current.id == batch_id:
            return self.current
        for b in self.history:
            if b.id == batch_id:
                return b
        return None

    def _get_batch_locked(self, batch_id: str) -> Batch:
        b = self._find_batch_locked(batch_id)
        if b is None:
            raise KeyError(f"批次不存在：{batch_id}")
        return b

    # ------------------------------------------------------------- 协调线程
    def _coordinate(self, batch: Batch) -> None:
        cond = self._cond
        try:
            while True:
                with cond:
                    # 1) 取消：所有仍排队的用例直接取消
                    if batch.cancel_requested:
                        for rec in batch.records:
                            if rec.status == STATUS_QUEUED:
                                rec.status = STATUS_CANCELLED
                                rec.stop_reason = "批次被值班员取消，用例未派发"
                                rec.finished_at = time.time()
                                rec.wait_ms = int((rec.finished_at - rec.queued_at) * 1000)
                                batch.log(f"用例 {rec.case.title} 已取消（未开跑）",
                                          level="warn", kind="cancel")

                    # 2) 依赖库已停用 -> 排队用例直接 BLOCKED（停跑原因明确）
                    for rec in batch.records:
                        if rec.status != STATUS_QUEUED:
                            continue
                        dead = [d for d in rec.case.dbs if batch.dbs[d].state == DB_DISABLED]
                        if dead:
                            names = "、".join(
                                f"{config.DB_META[d]['label']}({d})" for d in dead
                            )
                            reasons = "；".join(
                                batch.dbs[d].disabled_reason or "恢复失败已停用" for d in dead
                            )
                            rec.status = STATUS_BLOCKED
                            rec.stop_reason = f"所需库 {names} 本批已停用：{reasons}"
                            rec.finished_at = time.time()
                            rec.wait_ms = int((rec.finished_at - rec.queued_at) * 1000)
                            batch.log(
                                f"用例 {rec.case.title} 停跑：{rec.stop_reason}",
                                level="error", kind="block",
                            )

                    # 3) 给空闲执行位派发当前可获得全部库的最靠前用例
                    for slot_id, slot in batch.slots.items():
                        if slot["case_id"] is not None:
                            continue
                        target: CaseRecord | None = None
                        for rec in batch.records:
                            if rec.status != STATUS_QUEUED:
                                continue
                            if all(batch.dbs[d].state == DB_READY for d in rec.case.dbs):
                                target = rec
                                break
                        if target is None:
                            continue
                        self._dispatch_locked(batch, target, slot_id)
                        worker = threading.Thread(
                            target=self._run_case_worker,
                            args=(batch, target, slot_id),
                            name=f"case-{target.id}-{slot_id}",
                            daemon=True,
                        )
                        worker.start()

                    # 4) 全部终态且执行位全空 -> 批次结束
                    slots_free = all(s["case_id"] is None for s in batch.slots.values())
                    if batch.is_terminal() and slots_free:
                        batch.status = (
                            BATCH_CANCELLED if batch.cancel_requested else BATCH_DONE
                        )
                        batch.finished_at = time.time()
                        self._summarize(batch)
                        cond.notify_all()
                        return

                    cond.wait(timeout=0.5)
        except Exception as exc:  # noqa: BLE001 - 协调线程不能静默死掉
            with cond:
                batch.log(f"协调器内部错误：{exc!r}", level="error", kind="batch")
                batch.status = BATCH_DONE
                batch.finished_at = time.time()

    def _dispatch_locked(self, batch: Batch, rec: CaseRecord, slot_id: str) -> None:
        now = time.time()
        rec.status = STATUS_RUNNING
        rec.slot = slot_id
        rec.started_at = now
        rec.wait_ms = int((now - rec.queued_at) * 1000)
        for d in rec.case.dbs:
            dr = batch.dbs[d]
            dr.state = DB_BUSY
            dr.holder_case = rec.id
        batch.slots[slot_id] = {"id": slot_id, "case_id": rec.id, "started_at": now}
        db_labels = "、".join(config.DB_META[d]["label"] for d in rec.case.dbs)
        batch.log(
            f"执行位 {slot_id} 派发：{rec.case.title}（独占库：{db_labels}）；"
            f"等待 {rec.wait_ms}ms",
            kind="dispatch",
        )

    # ------------------------------------------------------------- 用例工作线程
    def _run_case_worker(self, batch: Batch, rec: CaseRecord, slot_id: str) -> None:
        cond = self._cond
        db_paths = {d: self.db.runtime_path(d) for d in rec.case.dbs}
        env = self.runner.build_env(db_paths, rec.case_fault)

        # 真实执行 pytest
        t0 = time.monotonic()
        wall_start = time.time()
        result: PytestResult
        try:
            result = self.runner.run(rec.case.node, env)
        except Exception as exc:  # noqa: BLE001 - 执行器异常也要走恢复/收尾
            result = PytestResult(
                node=rec.case.node, returncode=1,
                output=f"[runner] 执行器异常：{exc!r}", duration_ms=int((time.monotonic() - t0) * 1000),
            )
        wall_end = time.time()
        rec.pytest_duration_ms = result.duration_ms
        rec.exit_code = result.returncode
        rec.output = result.output
        rec.summary = result.summary
        rec.timed_out = result.timed_out
        rec.interval = (wall_start, wall_end)

        if result.timed_out:
            rec.status = STATUS_TIMEOUT
        elif result.returncode != 0:
            rec.status = STATUS_FAILED
        elif result.counts.get("skipped") and not result.counts.get("passed"):
            # 目录中的用例应当真实执行；整例跳过通常意味着环境/注入配置错误，
            # 不能因退出码 0 而计为通过。
            rec.status = STATUS_FAILED
            rec.stop_reason = f"pytest 整例被跳过（counts={result.counts}），平台按异常处理"
            rec.summary = (result.summary or "") + "｜整例 SKIPPED"
        else:
            rec.status = STATUS_PASSED

        batch.log(
            f"用例 {rec.case.title} pytest 结束：{rec.status}（exit={result.returncode}，"
            f"{result.duration_ms}ms）{('｜' + result.summary) if result.summary else ''}",
            level="info" if rec.status == STATUS_PASSED else "error",
            kind="pytest",
        )
        if rec.case_fault:
            batch.log(f"用例 {rec.case.title} 携带用例故障注入：{rec.case_fault}",
                      level="warn", kind="fault")

        # 用例退出后：逐库恢复，恢复成功才回到 READY 可供再用
        for name in rec.case.dbs:
            fault = batch.faults["restore_faults"].get(name, {"mode": config.FAULT_NORMAL})
            with cond:
                dr = batch.dbs[name]
                dr.state = DB_RESTORING
                dr.holder_case = rec.id
                batch.log(
                    f"开始恢复 {config.DB_META[name]['label']}({name})"
                    + (f"（注入 {fault['mode']}"
                       + (f" {fault.get('delay')}s）" if fault["mode"] == "slow" else "）")
                       if fault["mode"] != config.FAULT_NORMAL else "）"),
                    kind="restore",
                )
            try:
                info: RestoreInfo = self.db.restore(name, fault)
                rr = RestoreRecord(
                    db=name, ok=True, duration_ms=info.duration_ms,
                    checksum=info.checksum, injected=info.injected,
                )
                rec.restores.append(rr)
                with cond:
                    dr = batch.dbs[name]
                    dr.state = DB_READY
                    dr.holder_case = None
                    dr.restore_count += 1
                    dr.last_restore = rr
                    batch.log(
                        f"恢复成功：{config.DB_META[name]['label']}({name}) "
                        f"{info.duration_ms}ms checksum={info.checksum}"
                        + (f"（含注入延迟）" if info.injected else ""),
                        kind="restore-ok",
                    )
                    cond.notify_all()
            except RestoreError as exc:
                rr = RestoreRecord(db=name, ok=False, duration_ms=0, error=str(exc),
                                   injected=fault.get("mode"))
                rec.restores.append(rr)
                with cond:
                    dr = batch.dbs[name]
                    dr.state = DB_DISABLED
                    dr.holder_case = None
                    dr.disabled_reason = str(exc)
                    dr.restore_count += 1
                    dr.last_restore = rr
                    batch.log(
                        f"恢复失败：{config.DB_META[name]['label']}({name}) -> 本批停用。原因：{exc}",
                        level="error", kind="restore-fail",
                    )
                    cond.notify_all()

        # 释放执行位并记录占用时长
        with cond:
            rec.finished_at = time.time()
            if rec.started_at is not None:
                rec.occupied_duration_ms = int((rec.finished_at - rec.started_at) * 1000)
            batch.slots[slot_id] = {"id": slot_id, "case_id": None, "started_at": None}
            cond.notify_all()

    def _summarize(self, batch: Batch) -> None:
        counts: dict[str, int] = {}
        for r in batch.records:
            counts[r.status] = counts.get(r.status, 0) + 1
        disabled = [n for n, d in batch.dbs.items() if d.state == DB_DISABLED]
        msg = (
            f"批次结束：通过 {counts.get(STATUS_PASSED, 0)}，失败 {counts.get(STATUS_FAILED, 0)}，"
            f"超时 {counts.get(STATUS_TIMEOUT, 0)}，停跑 {counts.get(STATUS_BLOCKED, 0)}，"
            f"取消 {counts.get(STATUS_CANCELLED, 0)}"
        )
        if disabled:
            msg += f"；本批停用库：{', '.join(config.DB_META[n]['label'] for n in disabled)}"
        batch.log(msg, level="info" if counts.get(STATUS_FAILED, 0) == 0
                  and counts.get(STATUS_BLOCKED, 0) == 0 else "warn", kind="summary")

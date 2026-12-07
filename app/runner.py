"""以子进程方式真实执行 pytest 节点。

每个用例一个独立 pytest 进程：用例之间天然隔离，退出后其数据库连接全部关闭，
编排器随后才能安全地做文件级快照恢复。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import config

_OUTPUT_LIMIT = 16_000
_COUNT_RE = re.compile(
    r"(\d+)\s+(passed|failed|error|errors|skipped|xfailed|xpassed|warnings)",
    re.IGNORECASE,
)
_SUMMARY_KEYWORDS = ("passed", "failed", "error", "skipped")


@dataclass
class PytestResult:
    node: str
    returncode: int
    output: str
    duration_ms: int
    timed_out: bool = False
    summary: str = ""
    counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node": self.node,
            "returncode": self.returncode,
            "output": self.output,
            "duration_ms": self.duration_ms,
            "timed_out": self.timed_out,
            "summary": self.summary,
            "counts": self.counts,
        }


class PytestRunner:
    def __init__(self, project_root: Path | str | None = None) -> None:
        self.project_root = Path(project_root) if project_root else config.PROJECT_ROOT

    def build_env(self, db_paths: dict[str, Path], case_fault: str | None) -> dict[str, str]:
        env = os.environ.copy()
        for name, path in db_paths.items():
            env[f"REG_DB_{name.upper()}"] = str(path)
        if case_fault:
            env["REGRESSION_CASE_FAULT"] = case_fault
        else:
            env.pop("REGRESSION_CASE_FAULT", None)
        # 保证从仓库根运行时能找到 app / cases 包
        env["PYTHONPATH"] = str(self.project_root) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def run(
        self,
        node: str,
        env: dict[str, str],
        timeout: int | None = None,
    ) -> PytestResult:
        timeout = timeout or config.CASE_TIMEOUT_SECONDS
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            node,
            "-v",
            "-s",
            "--tb=short",
            "-p",
            "no:cacheprovider",
            "--no-header",
            "-o",
            "addopts=",  # 避免宿主 pytest.ini/addopts 干扰
        ]
        started = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(self.project_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            duration_ms = int((time.monotonic() - started) * 1000)
            output = (proc.stdout or "") + ("\n[stderr]\n" + proc.stderr if proc.stderr else "")
            return self._finalize(node, proc.returncode, output, duration_ms, False)
        except subprocess.TimeoutExpired as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            out = exc.stdout or ""
            if isinstance(out, bytes):
                out = out.decode("utf-8", "replace")
            err = exc.stderr or ""
            if isinstance(err, bytes):
                err = err.decode("utf-8", "replace")
            output = (out or "") + ("\n[stderr]\n" + err if err else "")
            output += f"\n[runner] 用例超过 {timeout}s 超时，已终止 pytest 子进程。"
            return self._finalize(node, 124, output, duration_ms, True)

    def _finalize(
        self, node: str, returncode: int, output: str, duration_ms: int, timed_out: bool
    ) -> PytestResult:
        if len(output) > _OUTPUT_LIMIT:
            output = "…（输出过长，已截断前部）…\n" + output[-_OUTPUT_LIMIT:]
        counts: dict[str, int] = {}
        for num, kind in _COUNT_RE.findall(output):
            k = kind.lower()
            if k == "errors":
                k = "error"
            counts[k] = counts.get(k, 0) + int(num)
        # 汇总行取最后一个含计数关键词的行（通常是 `=== 1 passed ... ===`）
        summary = ""
        for line in output.splitlines():
            low = line.lower()
            if any(kw in low for kw in _SUMMARY_KEYWORDS) and _COUNT_RE.search(line):
                summary = line.strip().strip("=").strip()
        if not summary:
            summary = f"pytest 退出码 {returncode}"
        return PytestResult(
            node=node,
            returncode=returncode,
            output=output,
            duration_ms=duration_ms,
            timed_out=timed_out,
            summary=summary,
            counts=counts,
        )

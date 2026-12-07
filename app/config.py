"""全局配置：路径、样例库元数据、执行参数。

所有路径均可通过环境变量覆盖，便于自测使用临时数据目录，
也便于 Docker Compose 把数据目录挂到卷上。
"""
from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: 数据根目录（golden 快照 + runtime 工作库）
DATA_DIR = Path(os.environ.get("REGRESSION_DATA_DIR", str(PROJECT_ROOT / "data")))
GOLDEN_DIR = DATA_DIR / "golden"
RUNTIME_DIR = DATA_DIR / "runtime"

#: 两个执行位
SLOT_COUNT = int(os.environ.get("REGRESSION_SLOT_COUNT", "2"))

#: 单个 pytest 用例的子进程超时（秒）
CASE_TIMEOUT_SECONDS = int(os.environ.get("REGRESSION_CASE_TIMEOUT", "180"))

#: Flask 监听
SERVER_HOST = os.environ.get("REGRESSION_HOST", "0.0.0.0")
SERVER_PORT = int(os.environ.get("REGRESSION_PORT", "8000"))

#: 页面/接口保留的最近批次数量
HISTORY_LIMIT = 20

#: 三个内置 SQLite 样例库
DB_NAMES: tuple[str, ...] = ("main", "report", "audit")

DB_META: dict[str, dict[str, str]] = {
    "main": {
        "name": "main",
        "label": "主库",
        "file": "main.db",
        "desc": "业务主库：用户 / 订单",
        "emoji": "🗄️",
    },
    "report": {
        "name": "report",
        "label": "报表库",
        "file": "report.db",
        "desc": "报表库：每日销售汇总",
        "emoji": "📊",
    },
    "audit": {
        "name": "audit",
        "label": "审计库",
        "file": "audit.db",
        "desc": "审计库：操作事件流",
        "emoji": "📜",
    },
}

#: 故障注入模式
FAULT_NORMAL = "normal"
FAULT_SLOW = "slow"
FAULT_ERROR = "error"
RESTORE_FAULT_MODES = (FAULT_NORMAL, FAULT_SLOW, FAULT_ERROR)

#: 用例级故障：提交改动后失败
CASE_FAULT_COMMIT_THEN_FAIL = "commit_then_fail"
CASE_FAULT_MODES = ("", CASE_FAULT_COMMIT_THEN_FAIL)


def golden_path(db_name: str, data_dir: Path | None = None) -> Path:
    root = Path(data_dir) if data_dir is not None else GOLDEN_DIR
    return root / DB_META[db_name]["file"]


def runtime_path(db_name: str, data_dir: Path | None = None) -> Path:
    root = Path(data_dir) if data_dir is not None else RUNTIME_DIR
    return root / DB_META[db_name]["file"]

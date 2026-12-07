"""回归用例目录。

网页上勾选的每一项都对应 cases/ 目录下一个真实的 pytest 节点；
`dbs` 声明该用例需要独占的全部 SQLite 库，编排器据此做库级互斥调度。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import config


@dataclass(frozen=True)
class CaseDef:
    id: str
    node: str
    title: str
    summary: str
    dbs: tuple[str, ...]
    writes: bool = True
    fault_capable: bool = True
    group: str = "单库升级"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "node": self.node,
            "title": self.title,
            "summary": self.summary,
            "dbs": list(self.dbs),
            "writes": self.writes,
            "fault_capable": self.fault_capable,
            "group": self.group,
            "db_labels": [config.DB_META[d]["label"] for d in self.dbs],
        }


#: 目录顺序即默认调度扫描顺序；调度器会跳过暂不可获得全部库的用例，
#: 先派发当前可跑的用例，从而让不共用库的用例在两个执行位并行。
CATALOG: tuple[CaseDef, ...] = (
    CaseDef(
        id="main_upgrade",
        node="cases/test_main_upgrade.py::test_main_schema_upgrade",
        title="主库 1.0→1.1 结构升级",
        summary="t_user 增加 email 列，建升级记录表，版本置 1.1.0，校验存量行数不变。",
        dbs=("main",),
        group="单库升级",
    ),
    CaseDef(
        id="main_backfill",
        node="cases/test_main_backfill.py::test_main_email_backfill",
        title="主库邮箱列回填",
        summary="独立从初态执行：加 email 列并按用户回填，验证回填与提交。",
        dbs=("main",),
        group="单库升级",
    ),
    CaseDef(
        id="report_upgrade",
        node="cases/test_report_upgrade.py::test_report_profit_upgrade",
        title="报表库利润字段升级",
        summary="rpt_daily_sales 增加 profit_amount，建报表升级日志与索引。",
        dbs=("report",),
        group="单库升级",
    ),
    CaseDef(
        id="audit_upgrade",
        node="cases/test_audit_upgrade.py::test_audit_trace_upgrade",
        title="审计库链路追踪升级",
        summary="aud_event 增加 trace_id，建审计升级日志与事件时间索引。",
        dbs=("audit",),
        group="单库升级",
    ),
    CaseDef(
        id="main_report_joint",
        node="cases/test_main_report_joint.py::test_main_report_joint_upgrade",
        title="主库+报表库 双库联升",
        summary="同一用例进程内先后提交主库与报表库的升级改动（同时写两个库）。",
        dbs=("main", "report"),
        group="跨库联写",
    ),
    CaseDef(
        id="main_audit_joint",
        node="cases/test_main_audit_joint.py::test_main_audit_joint_upgrade",
        title="主库+审计库 双库联升",
        summary="同一用例进程内同时写主库与审计库，校验两库版本与记录。",
        dbs=("main", "audit"),
        group="跨库联写",
    ),
    CaseDef(
        id="all_three",
        node="cases/test_all_three.py::test_all_three_cross_db_upgrade",
        title="主+报表+审计 三库齐升",
        summary="一个用例独占全部三个库并分别提交升级，做跨库一致性核对。",
        dbs=("main", "report", "audit"),
        group="跨库联写",
    ),
)

CATALOG_BY_ID: dict[str, CaseDef] = {c.id: c for c in CATALOG}

DEFAULT_SELECTED_IDS: tuple[str, ...] = tuple(c.id for c in CATALOG)


def get_case(case_id: str) -> CaseDef:
    try:
        return CATALOG_BY_ID[case_id]
    except KeyError as exc:
        raise KeyError(f"未知用例 id：{case_id}") from exc


def validate_case_ids(case_ids: list[str] | tuple[str, ...]) -> list[CaseDef]:
    if not case_ids:
        raise ValueError("至少选择一个用例")
    if len(set(case_ids)) != len(case_ids):
        raise ValueError("用例列表存在重复")
    return [get_case(cid) for cid in case_ids]

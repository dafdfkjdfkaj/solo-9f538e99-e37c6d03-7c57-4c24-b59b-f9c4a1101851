"""三个 SQLite 样例库的“样例初态”定义。

值班回归开始前，每个库都从这里生成的 golden 快照恢复；
用例对库做的升级 DDL/DML 会在退出后被还原，因此每批、每例都从同一初态开跑。

初态统一停留在 schema 1.0.0，回归用例负责把它们升级到 1.1.0。
"""
from __future__ import annotations

# ---------------------------------------------------------------------------
# 主库 main：用户 / 订单
# ---------------------------------------------------------------------------
MAIN_SEED_SQL = """
PRAGMA journal_mode=DELETE;
CREATE TABLE t_user (
    id         INTEGER PRIMARY KEY,
    user_name  TEXT    NOT NULL,
    dept_id    INTEGER,
    created_at TEXT    NOT NULL
);
CREATE TABLE t_order (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    amount     REAL    NOT NULL,
    status     TEXT    NOT NULL,
    created_at TEXT    NOT NULL
);
CREATE TABLE schema_version (
    version    TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);
INSERT INTO t_user (id, user_name, dept_id, created_at) VALUES
    (1, '张伟', 10, '2026-01-05 09:00:00'),
    (2, '李娜', 10, '2026-02-11 10:30:00'),
    (3, '王强', 20, '2026-03-02 14:15:00');
INSERT INTO t_order (id, user_id, amount, status, created_at) VALUES
    (1001, 1, 129.90, 'paid',   '2026-12-01 08:12:00'),
    (1002, 1,  49.00, 'paid',   '2026-12-01 09:05:00'),
    (1003, 2, 899.00, 'shipped','2026-12-02 11:20:00'),
    (1004, 3,  12.50, 'cancelled','2026-12-02 16:40:00'),
    (1005, 2, 256.75, 'paid',   '2026-12-03 19:02:00');
INSERT INTO schema_version (version, applied_at) VALUES ('1.0.0', '2026-01-01 00:00:00');
"""

# ---------------------------------------------------------------------------
# 报表库 report：每日地区销售汇总
# ---------------------------------------------------------------------------
REPORT_SEED_SQL = """
PRAGMA journal_mode=DELETE;
CREATE TABLE rpt_daily_sales (
    stat_date   TEXT    NOT NULL,
    region      TEXT    NOT NULL,
    sales_amount REAL   NOT NULL,
    order_count INTEGER NOT NULL,
    PRIMARY KEY (stat_date, region)
);
CREATE TABLE schema_version (
    version    TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);
INSERT INTO rpt_daily_sales (stat_date, region, sales_amount, order_count) VALUES
    ('2026-12-01', '华东', 12000.50, 86),
    ('2026-12-01', '华北',  8400.00, 61),
    ('2026-12-02', '华东', 13250.25, 94),
    ('2026-12-02', '华南',  7600.75, 55),
    ('2026-12-03', '华东', 14100.00, 102);
INSERT INTO schema_version (version, applied_at) VALUES ('1.0.0', '2026-01-01 00:00:00');
"""

# ---------------------------------------------------------------------------
# 审计库 audit：操作事件流
# ---------------------------------------------------------------------------
AUDIT_SEED_SQL = """
PRAGMA journal_mode=DELETE;
CREATE TABLE aud_event (
    id         INTEGER PRIMARY KEY,
    event_type TEXT    NOT NULL,
    actor      TEXT    NOT NULL,
    detail     TEXT,
    event_time TEXT    NOT NULL
);
CREATE TABLE schema_version (
    version    TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);
INSERT INTO aud_event (id, event_type, actor, detail, event_time) VALUES
    (1, 'login',   'zhangwei', '登录成功',        '2026-12-03 08:00:11'),
    (2, 'update',  'lina',     '修改订单 1003',   '2026-12-03 09:14:22'),
    (3, 'export',  'wangqiang','导出用户列表',    '2026-12-03 10:02:45'),
    (4, 'login',   'lina',     '登录成功',        '2026-12-03 10:31:09'),
    (5, 'delete',  'admin',    '清理临时报表',    '2026-12-03 11:45:30'),
    (6, 'update',  'zhangwei', '调整库存',        '2026-12-03 13:20:00');
INSERT INTO schema_version (version, applied_at) VALUES ('1.0.0', '2026-01-01 00:00:00');
"""

SEED_SQL: dict[str, str] = {
    "main": MAIN_SEED_SQL,
    "report": REPORT_SEED_SQL,
    "audit": AUDIT_SEED_SQL,
}

#: 初态行数（用例用于回归校验）
SEED_ROW_COUNTS: dict[str, dict[str, int]] = {
    "main": {"t_user": 3, "t_order": 5},
    "report": {"rpt_daily_sales": 5},
    "audit": {"aud_event": 6},
}

SEED_VERSION = "1.0.0"
TARGET_VERSION = "1.1.0"

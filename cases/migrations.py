"""三个样例库 1.0.0 -> 1.1.0 的真实升级操作（被各回归用例调用）。

每个 upgrade_* 都在调用方传入的连接上完成 DDL + DML + COMMIT，
并返回升级摘要，供用例断言与（可选的）故障注入后留痕。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

TARGET_VERSION = "1.1.0"
NOW = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _version(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    return row[0] if row else ""


def upgrade_main(conn: sqlite3.Connection) -> dict:
    """主库：t_user 增加 email；建升级记录表；版本升到 1.1.0。"""
    before_users = conn.execute("SELECT COUNT(*) FROM t_user").fetchone()[0]
    before_orders = conn.execute("SELECT COUNT(*) FROM t_order").fetchone()[0]
    before_version = _version(conn)

    cols = {r[1] for r in conn.execute("PRAGMA table_info(t_user)")}
    added_column = False
    if "email" not in cols:
        conn.execute("ALTER TABLE t_user ADD COLUMN email TEXT")
        added_column = True

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS t_upgrade_record (
            id           INTEGER PRIMARY KEY,
            db_name      TEXT NOT NULL,
            from_version TEXT NOT NULL,
            to_version   TEXT NOT NULL,
            applied_at   TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO t_upgrade_record (db_name, from_version, to_version, applied_at) "
        "VALUES ('main', ?, ?, ?)",
        (before_version, TARGET_VERSION, NOW),
    )
    conn.execute(
        "UPDATE schema_version SET version = ? WHERE version = ?",
        (TARGET_VERSION, before_version),
    )
    conn.commit()

    after_users = conn.execute("SELECT COUNT(*) FROM t_user").fetchone()[0]
    after_orders = conn.execute("SELECT COUNT(*) FROM t_order").fetchone()[0]
    assert after_users == before_users == 3, "主库用户行数在升级后发生变化"
    assert after_orders == before_orders == 5, "主库订单行数在升级后发生变化"
    assert _version(conn) == TARGET_VERSION
    return {
        "db": "main",
        "added_column": "email" if added_column else None,
        "from_version": before_version,
        "to_version": TARGET_VERSION,
        "users": after_users,
        "orders": after_orders,
    }


def backfill_main_emails(conn: sqlite3.Connection) -> dict:
    """主库第二个用例：加 email 列并按 id 回填（同样从 1.0.0 初态出发）。"""
    before = conn.execute("SELECT COUNT(*) FROM t_user").fetchone()[0]
    cols = {r[1] for r in conn.execute("PRAGMA table_info(t_user)")}
    if "email" not in cols:
        conn.execute("ALTER TABLE t_user ADD COLUMN email TEXT")
    conn.execute(
        "UPDATE t_user SET email = 'user' || id || '@example.com' WHERE email IS NULL"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS t_backfill_record (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            db_name TEXT NOT NULL,
            task TEXT NOT NULL,
            rows_updated INTEGER NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    updated = conn.total_changes
    conn.execute(
        "INSERT INTO t_backfill_record (db_name, task, rows_updated, applied_at) "
        "VALUES ('main', 'email_backfill', ?, ?)",
        (before, NOW),
    )
    conn.commit()
    filled = conn.execute("SELECT COUNT(*) FROM t_user WHERE email IS NOT NULL").fetchone()[0]
    assert filled == before == 3
    return {"db": "main", "backfilled": filled, "changes": updated}


def upgrade_report(conn: sqlite3.Connection) -> dict:
    """报表库：日销表增加利润列；建升级日志与索引；版本升级。"""
    before_rows = conn.execute("SELECT COUNT(*) FROM rpt_daily_sales").fetchone()[0]
    before_version = _version(conn)

    cols = {r[1] for r in conn.execute("PRAGMA table_info(rpt_daily_sales)")}
    added = False
    if "profit_amount" not in cols:
        conn.execute("ALTER TABLE rpt_daily_sales ADD COLUMN profit_amount REAL")
        # 利润按销售额的 18% 回填一个确定性初值
        conn.execute(
            "UPDATE rpt_daily_sales SET profit_amount = ROUND(sales_amount * 0.18, 2) "
            "WHERE profit_amount IS NULL"
        )
        added = True

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rpt_upgrade_log (
            id INTEGER PRIMARY KEY,
            db_name TEXT NOT NULL,
            from_version TEXT NOT NULL,
            to_version TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rpt_sales_date ON rpt_daily_sales(stat_date)"
    )
    conn.execute(
        "INSERT INTO rpt_upgrade_log (db_name, from_version, to_version, applied_at) "
        "VALUES ('report', ?, ?, ?)",
        (before_version, TARGET_VERSION, NOW),
    )
    conn.execute(
        "UPDATE schema_version SET version = ? WHERE version = ?",
        (TARGET_VERSION, before_version),
    )
    conn.commit()

    after_rows = conn.execute("SELECT COUNT(*) FROM rpt_daily_sales").fetchone()[0]
    assert after_rows == before_rows == 5
    assert _version(conn) == TARGET_VERSION
    profit_sum = conn.execute("SELECT ROUND(SUM(profit_amount), 2) FROM rpt_daily_sales").fetchone()[0]
    assert profit_sum is not None and profit_sum > 0
    return {
        "db": "report",
        "added_column": "profit_amount" if added else None,
        "rows": after_rows,
        "profit_sum": profit_sum,
        "to_version": TARGET_VERSION,
    }


def upgrade_audit(conn: sqlite3.Connection) -> dict:
    """审计库：事件表增加 trace_id；建升级日志与时间索引；版本升级。"""
    before_rows = conn.execute("SELECT COUNT(*) FROM aud_event").fetchone()[0]
    before_version = _version(conn)

    cols = {r[1] for r in conn.execute("PRAGMA table_info(aud_event)")}
    added = False
    if "trace_id" not in cols:
        conn.execute("ALTER TABLE aud_event ADD COLUMN trace_id TEXT")
        conn.execute(
            "UPDATE aud_event SET trace_id = 'trace-' || printf('%06d', id) "
            "WHERE trace_id IS NULL"
        )
        added = True

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS aud_upgrade_log (
            id INTEGER PRIMARY KEY,
            db_name TEXT NOT NULL,
            from_version TEXT NOT NULL,
            to_version TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_aud_event_time ON aud_event(event_time)"
    )
    conn.execute(
        "INSERT INTO aud_upgrade_log (db_name, from_version, to_version, applied_at) "
        "VALUES ('audit', ?, ?, ?)",
        (before_version, TARGET_VERSION, NOW),
    )
    conn.execute(
        "UPDATE schema_version SET version = ? WHERE version = ?",
        (TARGET_VERSION, before_version),
    )
    conn.commit()

    after_rows = conn.execute("SELECT COUNT(*) FROM aud_event").fetchone()[0]
    assert after_rows == before_rows == 6
    assert _version(conn) == TARGET_VERSION
    traced = conn.execute("SELECT COUNT(*) FROM aud_event WHERE trace_id IS NOT NULL").fetchone()[0]
    assert traced == 6
    return {
        "db": "audit",
        "added_column": "trace_id" if added else None,
        "rows": after_rows,
        "traced": traced,
        "to_version": TARGET_VERSION,
    }

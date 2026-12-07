"""报表库升级回归：利润字段 + 日志 + 索引。"""
from conftest import fail_after_commit_if_injected
from migrations import upgrade_report


def test_report_profit_upgrade(connect, case_fault):
    conn = connect("report")
    summary = upgrade_report(conn)

    cols = {r[1] for r in conn.execute("PRAGMA table_info(rpt_daily_sales)")}
    assert "profit_amount" in cols
    indexes = {r[1] for r in conn.execute("PRAGMA index_list(rpt_daily_sales)")}
    assert "idx_rpt_sales_date" in indexes
    assert conn.execute("SELECT COUNT(*) FROM rpt_upgrade_log").fetchone()[0] == 1
    print("\n[report_upgrade] 升级摘要:", summary)

    fail_after_commit_if_injected(case_fault, "报表库升级")

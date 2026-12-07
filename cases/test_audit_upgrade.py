"""审计库升级回归：trace_id + 日志 + 时间索引。"""
from conftest import fail_after_commit_if_injected
from migrations import upgrade_audit


def test_audit_trace_upgrade(connect, case_fault):
    conn = connect("audit")
    summary = upgrade_audit(conn)

    cols = {r[1] for r in conn.execute("PRAGMA table_info(aud_event)")}
    assert "trace_id" in cols
    indexes = {r[1] for r in conn.execute("PRAGMA index_list(aud_event)")}
    assert "idx_aud_event_time" in indexes
    assert conn.execute("SELECT COUNT(*) FROM aud_upgrade_log").fetchone()[0] == 1
    print("\n[audit_upgrade] 升级摘要:", summary)

    fail_after_commit_if_injected(case_fault, "审计库升级")

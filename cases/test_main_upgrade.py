"""主库升级回归：1.0.0 -> 1.1.0。"""
from conftest import fail_after_commit_if_injected
from migrations import upgrade_main


def test_main_schema_upgrade(connect, case_fault):
    conn = connect("main")
    summary = upgrade_main(conn)

    # 升级结果的显式断言（migrations 内已有行数/版本断言）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(t_user)")}
    assert "email" in cols
    log_count = conn.execute("SELECT COUNT(*) FROM t_upgrade_record").fetchone()[0]
    assert log_count == 1
    print("\n[main_upgrade] 升级摘要:", summary)

    # 演练故障：改动已提交后失败（由网页故障开关开启）
    fail_after_commit_if_injected(case_fault, "主库升级")

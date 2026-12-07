"""主库第二个用例：email 列回填，与 test_main_schema_upgrade 争用同一主库。

两个用例都只声明 main，编排器必须保证它们不会同时操作 runtime/main.db。
"""
from conftest import fail_after_commit_if_injected
from migrations import backfill_main_emails


def test_main_email_backfill(connect, case_fault):
    conn = connect("main")
    summary = backfill_main_emails(conn)
    sample = conn.execute(
        "SELECT id, user_name, email FROM t_user ORDER BY id LIMIT 3"
    ).fetchall()
    assert all(email and email.endswith("@example.com") for _, _, email in sample)
    print("\n[main_backfill] 回填摘要:", summary, "样例:", sample)

    fail_after_commit_if_injected(case_fault, "主库邮箱回填")

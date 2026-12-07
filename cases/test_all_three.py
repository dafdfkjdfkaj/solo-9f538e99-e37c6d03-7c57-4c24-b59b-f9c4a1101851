"""三库齐升用例：一个用例独占主库、报表库、审计库并分别提交。"""
from conftest import fail_after_commit_if_injected
from migrations import upgrade_audit, upgrade_main, upgrade_report


def test_all_three_cross_db_upgrade(connect, case_fault):
    main_conn = connect("main")
    report_conn = connect("report")
    audit_conn = connect("audit")

    main_summary = upgrade_main(main_conn)
    report_summary = upgrade_report(report_conn)
    audit_summary = upgrade_audit(audit_conn)

    # 跨库一致性：三个库的 schema_version 都到 1.1.0
    versions = {
        "main": main_conn.execute("SELECT version FROM schema_version").fetchone()[0],
        "report": report_conn.execute("SELECT version FROM schema_version").fetchone()[0],
        "audit": audit_conn.execute("SELECT version FROM schema_version").fetchone()[0],
    }
    assert versions == {"main": "1.1.0", "report": "1.1.0", "audit": "1.1.0"}, versions
    print("\n[all_three] versions=", versions)
    print("[all_three] summaries=", main_summary, report_summary, audit_summary)

    fail_after_commit_if_injected(case_fault, "主+报表+审计三库齐升")

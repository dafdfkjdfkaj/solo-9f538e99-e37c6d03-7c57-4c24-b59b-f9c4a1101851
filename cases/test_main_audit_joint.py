"""跨库联写用例：同一进程同时升级主库与审计库。"""
from conftest import fail_after_commit_if_injected
from migrations import upgrade_audit, upgrade_main


def test_main_audit_joint_upgrade(connect, case_fault):
    main_conn = connect("main")
    audit_conn = connect("audit")

    main_summary = upgrade_main(main_conn)
    audit_summary = upgrade_audit(audit_conn)

    assert main_summary["to_version"] == "1.1.0"
    assert audit_summary["to_version"] == "1.1.0"
    assert main_conn.execute("SELECT COUNT(*) FROM t_upgrade_record").fetchone()[0] == 1
    assert audit_conn.execute("SELECT COUNT(*) FROM aud_upgrade_log").fetchone()[0] == 1
    print("\n[main_audit_joint] main=", main_summary)
    print("[main_audit_joint] audit=", audit_summary)

    fail_after_commit_if_injected(case_fault, "主库+审计库双库联升")

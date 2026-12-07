"""跨库联写用例：同一 pytest 进程同时升级主库与报表库（各有独立连接并分别提交）。

这是“数据库升级回归有些用例会同时写两个库”的核心场景：
编排器必须在整个用例期间独占 main 与 report 两个库。
"""
from conftest import fail_after_commit_if_injected
from migrations import upgrade_main, upgrade_report


def test_main_report_joint_upgrade(connect, case_fault):
    main_conn = connect("main")
    report_conn = connect("report")

    main_summary = upgrade_main(main_conn)   # 内部已 commit
    report_summary = upgrade_report(report_conn)  # 内部已 commit

    # 两库在同一用例内都已升到 1.1.0 且改动落盘
    assert main_summary["to_version"] == "1.1.0"
    assert report_summary["to_version"] == "1.1.0"
    assert main_conn.execute("SELECT COUNT(*) FROM t_upgrade_record").fetchone()[0] == 1
    assert report_conn.execute("SELECT COUNT(*) FROM rpt_upgrade_log").fetchone()[0] == 1
    print("\n[main_report_joint] main=", main_summary)
    print("[main_report_joint] report=", report_summary)

    # 演练：两个库的改动都已提交后，用例失败 —— 用来验证“写后恢复”
    fail_after_commit_if_injected(case_fault, "主库+报表库双库联升")

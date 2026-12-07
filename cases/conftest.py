"""回归用例公共夹具。

编排器通过环境变量注入三个 runtime SQLite 库的绝对路径：
  REG_DB_MAIN / REG_DB_REPORT / REG_DB_AUDIT
以及可选的用例级故障开关 REGRESSION_CASE_FAULT=commit_then_fail。

用例本身只做真实的 SQLite 升级 DDL/DML 与断言；
“提交改动后失败”由编排器按批次故障配置对指定用例开启。
"""
from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator

import pytest

DB_NAMES = ("main", "report", "audit")


@pytest.fixture(scope="session")
def db_paths() -> dict[str, str]:
    """收集编排器按用例声明注入的库路径（REG_DB_MAIN/REPORT/AUDIT）。

    编排器遵循最小注入：一个用例只会拿到它在目录中声明独占的那些库路径；
    未注入的库即使文件存在也不允许该用例连接（调度层已保证互斥）。
    """
    paths: dict[str, str] = {}
    for name in DB_NAMES:
        value = os.environ.get(f"REG_DB_{name.upper()}")
        if value:
            paths[name] = value
    return paths


@pytest.fixture
def connect(db_paths: dict[str, str]) -> Iterator:
    """返回 connect(name) 工厂；用例结束自动关闭所有连接。"""
    conns: list[sqlite3.Connection] = []

    def _connect(name: str) -> sqlite3.Connection:
        if name not in db_paths:
            pytest.fail(
                f"用例请求了未由编排器注入的库 '{name}'（环境变量 REG_DB_{name.upper()} 缺失）。"
                "请通过 Flask 控制台启动批次，并在目录中声明该用例所需的全部库。"
            )
        conn = sqlite3.connect(db_paths[name], timeout=15)
        conn.execute("PRAGMA foreign_keys=ON")
        conns.append(conn)
        return conn

    yield _connect

    for conn in conns:
        try:
            conn.close()
        except sqlite3.Error:
            pass


@pytest.fixture(scope="session")
def case_fault() -> str:
    return os.environ.get("REGRESSION_CASE_FAULT", "")


def fail_after_commit_if_injected(fault_mode: str, label: str) -> None:
    """模拟“用例已提交改动后失败”的值班故障。"""
    if fault_mode == "commit_then_fail":
        pytest.fail(
            f"【故障注入】{label}：升级改动已 COMMIT 落库，用例按演练预案主动失败；"
            "编排器应随后恢复所占库并校验回初态。"
        )

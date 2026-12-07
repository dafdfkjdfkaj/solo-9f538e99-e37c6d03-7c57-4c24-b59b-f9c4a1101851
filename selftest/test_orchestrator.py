"""平台自测：调度互斥/并行、同库争用、写后恢复、恢复故障停用、HTTP 接口。

运行：
    python3 -m pytest selftest -v
其中含两组真实 pytest 子进程 E2E（会实际跑 cases/ 下的用例并校验 SQLite 校验和）。
"""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from app.catalog import CATALOG
from app.db_manager import DatabaseManager
from app.orchestrator import (
    BATCH_DONE,
    STATUS_BLOCKED,
    STATUS_CANCELLED,
    STATUS_PASSED,
    Orchestrator,
)
from app.runner import PytestResult, PytestRunner
from app.server import create_app

NODE_TO_ID = {c.node: c.id for c in CATALOG}


class FakeRunner:
    """记录执行区间、可脚本化耗时/失败/阻塞的假执行器。

    真实 SQLite 库需要由用例真实改动，因此可传入 `mutate` 回调按用例写库。
    """

    def __init__(self, delays=None, fail_ids=None, block=None, mutate=None):
        self.delays = delays or {}
        self.fail_ids = set(fail_ids or [])
        self.block = block  # (threading.Event, set[case_id])
        self.mutate = mutate  # callable(db_paths, case_id)
        self.intervals: list[tuple[str, float, float]] = []
        self._lock = threading.Lock()

    def build_env(self, db_paths, case_fault):
        return {"FAKE": "1", "_db_paths": db_paths}

    def run(self, node, env, timeout=None):
        cid = NODE_TO_ID[node]
        if self.block and cid in self.block[1]:
            self.block[0].wait(timeout=10)
        if self.mutate:
            self.mutate(env.get("_db_paths") or {}, cid)
        delay = float(self.delays.get(cid, 0.02))
        start = time.time()
        time.sleep(delay)
        end = time.time()
        with self._lock:
            self.intervals.append((cid, start, end))
        rc = 1 if cid in self.fail_ids else 0
        return PytestResult(
            node=node,
            returncode=rc,
            output=f"[fake runner] {cid} delay={delay} rc={rc}",
            duration_ms=int(delay * 1000),
            summary=f"{cid} fake run rc={rc}",
            counts={"passed": 1} if rc == 0 else {"failed": 1},
        )


class GateRunner:
    """可阻塞的执行器：run 等待 gate 放行，用于测试写锁窗口内的派工/取消时序。"""

    def __init__(self, block_ids=()):
        self.gate = threading.Event()
        self.started: dict[str, threading.Event] = {
            cid: threading.Event() for cid in block_ids}
        self.ran: list[str] = []
        self._lock = threading.Lock()

    def build_env(self, db_paths, case_fault):
        return {}

    def run(self, node, env, timeout=None):
        cid = NODE_TO_ID[node]
        ev = self.started.get(cid)
        if ev is not None:
            ev.set()
            self.gate.wait(timeout=30)
        with self._lock:
            self.ran.append(cid)
        return PytestResult(node=node, returncode=0, output=f"[gate] {cid}",
                            duration_ms=1, summary=f"{cid} passed", counts={"passed": 1})


def run_sync(orch: Orchestrator, ids, faults=None, timeout: float = 120.0):
    batch = orch.start_batch(ids, faults or {})
    orch.wait_for_batch(batch, timeout=timeout)
    return batch


def by_id(batch):
    return {r.id: r for r in batch.records}


def intervals_of(fake, cid):
    return [iv for iv in fake.intervals if iv[0] == cid]


def assert_non_overlap(iv1, iv2, tol: float = 0.02):
    """两个执行区间不得重叠；tol 为允许的时钟/线程余量（秒）。

    调度保证：后一例的 pytest 启动晚于前一例争用库恢复完成，
    而前一例的执行区间在其 runner 返回时即结束，因此真实顺序有正向间隔。
    """
    _, s1, e1 = iv1
    _, s2, e2 = iv2
    assert e1 <= s2 + tol or e2 <= s1 + tol, f"执行区间重叠: {iv1} vs {iv2}"


def assert_overlap(iv1, iv2, min_overlap: float = 0.2):
    _, s1, e1 = iv1
    _, s2, e2 = iv2
    overlap = min(e1, e2) - max(s1, s2)
    assert overlap >= min_overlap, f"并行重叠不足: overlap={overlap:.3f}s"


# --------------------------------------------------------------------- 调度
def test_disjoint_db_cases_run_in_two_slots_parallel(tmp_path):
    """不共用库的 report/audit 用例必须在两个执行位真正并行。"""
    dm = DatabaseManager(tmp_path / "data")
    fake = FakeRunner(delays={"report_upgrade": 0.6, "audit_upgrade": 0.6})
    orch = Orchestrator(dm, fake)

    t0 = time.monotonic()
    batch = run_sync(orch, ["report_upgrade", "audit_upgrade"], timeout=30)
    wall = time.monotonic() - t0

    assert batch.status == "done"
    recs = by_id(batch)
    assert recs["report_upgrade"].status == STATUS_PASSED
    assert recs["audit_upgrade"].status == STATUS_PASSED
    assert {r.slot for r in batch.records} == {"A", "B"}

    iv_r = intervals_of(fake, "report_upgrade")[0]
    iv_a = intervals_of(fake, "audit_upgrade")[0]
    assert_overlap(iv_r, iv_a, min_overlap=0.35)
    # 两个 0.6s 用例并行，总墙钟应远小于串行 1.2s
    assert wall < 1.8, f"并行未生效，墙钟 {wall:.2f}s"


def test_same_db_cases_are_exclusive_and_serial(tmp_path):
    """两个都只声明 main 的用例不得重叠，且后者等待时间覆盖前者全生命周期。"""
    dm = DatabaseManager(tmp_path / "data")
    fake = FakeRunner(delays={"main_upgrade": 0.4, "main_backfill": 0.4})
    orch = Orchestrator(dm, fake)

    batch = run_sync(orch, ["main_upgrade", "main_backfill"], timeout=30)
    recs = by_id(batch)
    assert recs["main_upgrade"].status == STATUS_PASSED
    assert recs["main_backfill"].status == STATUS_PASSED

    iv1 = intervals_of(fake, "main_upgrade")[0]
    iv2 = intervals_of(fake, "main_backfill")[0]
    assert_non_overlap(iv1, iv2)

    # 第二例的等待时间至少包含第一例 0.4s 实跑 + 恢复闸门
    assert recs["main_backfill"].wait_ms is not None
    assert recs["main_backfill"].wait_ms >= 350
    # 每例结束后 main 都成功恢复
    assert all(r.ok for r in recs["main_upgrade"].restores if r.db == "main")
    assert all(r.ok for r in recs["main_backfill"].restores if r.db == "main")


def test_joint_case_excludes_every_db_it_claims(tmp_path):
    """三库联写用例持有 M/R/A，期间 report 单用例不得插入。"""
    dm = DatabaseManager(tmp_path / "data")
    fake = FakeRunner(delays={"all_three": 0.5, "report_upgrade": 0.15})
    orch = Orchestrator(dm, fake)

    batch = run_sync(orch, ["all_three", "report_upgrade"], timeout=30)
    recs = by_id(batch)
    joint = recs["all_three"]
    assert joint.status == STATUS_PASSED
    assert {r.db for r in joint.restores} == {"main", "report", "audit"}

    iv_joint = intervals_of(fake, "all_three")[0]
    iv_report = intervals_of(fake, "report_upgrade")[0]
    assert_non_overlap(iv_joint, iv_report)


def test_slow_restore_gates_reuse(tmp_path):
    """指定库恢复变慢：后续用例的等待时间必须计入恢复延迟。"""
    dm = DatabaseManager(tmp_path / "data")
    fake = FakeRunner(delays={"main_upgrade": 0.05, "main_backfill": 0.05})
    orch = Orchestrator(dm, fake)
    faults = {"restore_faults": {"main": {"mode": "slow", "delay": 0.8}}}

    batch = run_sync(orch, ["main_upgrade", "main_backfill"], faults=faults, timeout=30)
    recs = by_id(batch)
    first = recs["main_upgrade"]
    second = recs["main_backfill"]

    assert first.occupied_duration_ms >= 750  # 含 0.8s 注入延迟
    slow_restore = [r for r in first.restores if r.db == "main"][0]
    assert slow_restore.ok and slow_restore.injected == "slow"
    assert second.wait_ms >= 700
    # 慢恢复期间库状态确实经历 restoring（事件流可查）
    assert any("恢复变慢" in e.message or "开始恢复" in e.message for e in batch.events)


def test_restore_error_disables_db_and_blocks_dependents(tmp_path):
    """audit 恢复报错 -> audit 本批停用；依赖 audit 的用例停跑并写明原因；其他库照常。"""
    dm = DatabaseManager(tmp_path / "data")
    fake = FakeRunner(
        delays={"audit_upgrade": 0.05, "main_upgrade": 0.05,
                "main_audit_joint": 0.05, "report_upgrade": 0.05}
    )
    orch = Orchestrator(dm, fake)
    faults = {"restore_faults": {"audit": {"mode": "error"}}}

    batch = run_sync(
        orch,
        ["audit_upgrade", "main_upgrade", "main_audit_joint", "report_upgrade"],
        faults=faults,
        timeout=30,
    )
    recs = by_id(batch)

    assert batch.dbs["audit"].state == "disabled"
    assert "恢复失败" in (batch.dbs["audit"].disabled_reason or "")
    assert batch.dbs["main"].state == "ready"
    assert batch.dbs["report"].state == "ready"

    # 跑过的 audit 用例本身 pytest 成功，但恢复记录失败
    assert recs["audit_upgrade"].status == STATUS_PASSED
    audit_restore = recs["audit_upgrade"].restores[-1]
    assert audit_restore.ok is False and audit_restore.error

    # 依赖 audit 的联写用例未开跑，给出停跑原因
    blocked = recs["main_audit_joint"]
    assert blocked.status == STATUS_BLOCKED
    assert blocked.wait_ms is not None
    assert "audit" in blocked.stop_reason and "停用" in blocked.stop_reason

    # 不依赖 audit 的用例照常跑完
    assert recs["main_upgrade"].status == STATUS_PASSED
    assert recs["report_upgrade"].status == STATUS_PASSED

    # 成功恢复的库文件与 golden 逐字节一致
    assert dm.checksum("main") == dm.golden_checksum("main")
    assert dm.checksum("report") == dm.golden_checksum("report")


def test_cancel_marks_queued_cases(tmp_path):
    """取消批次：排队用例置 cancelled；在跑用例放行后正常收尾。"""
    gate = threading.Event()
    fake = FakeRunner(block=(gate, {"main_upgrade"}))
    orch = Orchestrator(DatabaseManager(tmp_path / "data"), fake)

    batch = orch.start_batch(["main_upgrade", "main_backfill"])
    deadline = time.time() + 10
    while by_id(batch)["main_upgrade"].status != "running" and time.time() < deadline:
        time.sleep(0.02)
    assert by_id(batch)["main_upgrade"].status == "running"

    orch.cancel_batch(batch.id)
    gate.set()
    orch.wait_for_batch(batch, timeout=15)

    assert batch.status == "cancelled"
    recs = by_id(batch)
    assert recs["main_backfill"].status == STATUS_CANCELLED
    assert "取消" in (recs["main_backfill"].stop_reason or "")
    assert recs["main_upgrade"].status == STATUS_PASSED


# ----------------------------------------------------- 真实 pytest + 恢复
def test_catalog_nodes_collectable_by_pytest():
    """目录里的每个节点都能被真实 pytest 收集（防止 node id / 导入错误）。"""
    import subprocess
    import sys
    from app import config

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "cases", "--collect-only", "-q",
         "-p", "no:cacheprovider", "-o", "addopts="],
        cwd=str(config.PROJECT_ROOT), capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for c in CATALOG:
        assert c.node in proc.stdout, f"收集输出缺少节点 {c.node}\n{proc.stdout}"


def test_real_pytest_write_then_restore_restores_checksum(tmp_path):
    """真实跑 main 争用对 + report：用例提交升级后，编排器恢复使 runtime==golden。"""
    dm = DatabaseManager(tmp_path / "data")
    orch = Orchestrator(dm, PytestRunner())

    batch = run_sync(orch, ["main_upgrade", "main_backfill", "report_upgrade"], timeout=180)
    recs = by_id(batch)
    for cid in ("main_upgrade", "main_backfill", "report_upgrade"):
        assert recs[cid].status == STATUS_PASSED, (
            f"{cid} 未通过: {recs[cid].status}\n{recs[cid].output[-3000:]}")

    # 写后恢复：runtime 与 golden 逐字节一致（三个用例都真实提交过改动）
    assert dm.checksum("main") == dm.golden_checksum("main")
    assert dm.checksum("report") == dm.golden_checksum("report")
    assert dm.read_version("main") == "1.0.0"
    assert dm.read_version("report") == "1.0.0"

    # 同库两个真实用例的 pytest 执行区间不重叠（后例在前例恢复闸门后才派发）
    i1 = recs["main_upgrade"].interval
    i2 = recs["main_backfill"].interval
    assert i1 is not None and i2 is not None
    assert i1[1] <= i2[0] + 0.05 or i2[1] <= i1[0] + 0.05, (i1, i2)


def test_real_commit_then_fail_with_restore_error_and_other_db_continues(tmp_path):
    """端到端故障演练：
    主+报表联写用例提交两库改动后失败 -> 两库仍恢复到 golden；
    审计恢复报错 -> 审计停用、依赖审计的联写用例停跑；报表单用例照常通过。
    """
    dm = DatabaseManager(tmp_path / "data")
    orch = Orchestrator(dm, PytestRunner())
    faults = {
        "case_faults": {"main_report_joint": "commit_then_fail"},
        "restore_faults": {"audit": {"mode": "error", "delay": 0}},
    }
    ids = ["main_report_joint", "audit_upgrade", "main_audit_joint", "report_upgrade"]

    batch = run_sync(orch, ids, faults=faults, timeout=240)
    recs = by_id(batch)

    joint = recs["main_report_joint"]
    assert joint.status == "failed", joint.output[-3000:]
    assert "故障注入" in joint.output
    assert {r.db: (r.ok, ) for r in joint.restores} == {"main": (True,), "report": (True,)}

    # 关键：提交过的双库改动被恢复，校验和回到 golden
    assert dm.checksum("main") == dm.golden_checksum("main")
    assert dm.checksum("report") == dm.golden_checksum("report")
    assert dm.read_version("main") == "1.0.0"
    assert dm.read_version("report") == "1.0.0"

    # 审计用例实跑通过但恢复失败 -> 库停用
    assert recs["audit_upgrade"].status == STATUS_PASSED
    assert batch.dbs["audit"].state == "disabled"
    assert recs["main_audit_joint"].status == STATUS_BLOCKED
    assert "audit" in recs["main_audit_joint"].stop_reason

    # 报表库未受审计故障影响，照常供用且恢复成功
    assert recs["report_upgrade"].status == STATUS_PASSED
    assert dm.checksum("report") == dm.golden_checksum("report")


# --------------------------------------------------------------------- HTTP
def test_flask_api_full_batch_flow(tmp_path):
    dm = DatabaseManager(tmp_path / "data")
    orch = Orchestrator(dm, PytestRunner())
    client = create_app(orch).test_client()

    assert client.get("/api/health").status_code == 200
    cat = client.get("/api/catalog").get_json()
    assert len(cat["cases"]) == len(CATALOG) == 7

    resp = client.post("/api/batches", json={"case_ids": ["report_upgrade", "audit_upgrade"]})
    assert resp.status_code == 201, resp.get_data(as_text=True)
    bid = resp.get_json()["batch_id"]

    snap = None
    for _ in range(120):
        snap = client.get(f"/api/batches/{bid}").get_json()["batch"]
        if snap["status"] != "running":
            break
        time.sleep(0.5)
    assert snap["status"] == "done"
    statuses = {c["id"]: c["status"] for c in snap["cases"]}
    assert statuses["report_upgrade"] == STATUS_PASSED
    assert statuses["audit_upgrade"] == STATUS_PASSED
    assert dm.checksum("report") == dm.golden_checksum("report")

    # 入参校验
    assert client.post("/api/batches", json={"case_ids": []}).status_code == 400
    assert client.post("/api/batches", json={"case_ids": ["main_upgrade", "main_upgrade"]}).status_code == 400
    assert client.post("/api/batches", json={"case_ids": ["not_exist"]}).status_code == 400
    assert client.get("/api/batches/nope").status_code == 404


def test_api_rejects_second_concurrent_batch(tmp_path):
    fake = FakeRunner(delays={"report_upgrade": 1.0})
    orch = Orchestrator(DatabaseManager(tmp_path / "data"), fake)
    client = create_app(orch).test_client()

    r1 = client.post("/api/batches", json={"case_ids": ["report_upgrade"]})
    assert r1.status_code == 201
    r2 = client.post("/api/batches", json={"case_ids": ["audit_upgrade"]})
    assert r2.status_code == 409

    bid = r1.get_json()["batch_id"]
    for _ in range(40):
        snap = client.get(f"/api/batches/{bid}").get_json()["batch"]
        if snap["status"] != "running":
            break
        time.sleep(0.25)
    assert snap["status"] == "done"


# ------------------------------------------------ 跨批次回查：结案值冻结
def _db_by_name(snap):
    return {d["name"]: d for d in snap["dbs"]}


def _bump_version(paths, cid):
    """模拟用例真实升级提交：把库版本改成 1.1.0（供 FakeRunner.mutate 使用）。"""
    for name, path in paths.items():
        conn = sqlite3.connect(str(path), timeout=15)
        try:
            conn.execute("UPDATE schema_version SET version = '1.1.0'")
            conn.commit()
        finally:
            conn.close()


def test_history_batch_detail_freezes_concluded_state(tmp_path):
    """上一批结案后重开新批：旧批详情必须保留结案时的状态/版本/校验和。

    回归缺陷：历史批次详情曾实时读当前 runtime 文件，主库仍显示“停用”，
    版本/校验和却变成新批次重置后的 1.0.0 初态（自相矛盾）。
    """
    dm = DatabaseManager(tmp_path / "data")
    fake = FakeRunner(delays={"audit_upgrade": 0.03, "main_upgrade": 0.03,
                              "report_upgrade": 0.03}, mutate=_bump_version)
    orch = Orchestrator(dm, fake)
    client = create_app(orch).test_client()

    faults = {"restore_faults": {"audit": {"mode": "error"}}}
    b1 = run_sync(orch, ["audit_upgrade", "main_upgrade"], faults=faults, timeout=30)
    old = _db_by_name(orch.snapshot(b1.id))
    assert old["audit"]["state"] == "disabled"
    # 审计库恢复失败，runtime 保留用例升级后的脏状态（1.1.0），结案时实测
    assert old["audit"]["source"] == "concluded"
    assert old["audit"]["version"] == "1.1.0"
    assert old["audit"]["checksum"]
    audit_ver, audit_sum = old["audit"]["version"], old["audit"]["checksum"]
    assert b1.dbs["audit"].concluded["disabled_reason"]

    # 再开一批只跑报表库
    b2 = orch.start_batch(["report_upgrade"])
    orch.wait_for_batch(b2, timeout=60)
    assert b2.status == BATCH_DONE

    # 走批次详情接口回查旧批：状态、版本、校验和都仍是结案值
    resp = client.get(f"/api/batches/{b1.id}")
    assert resp.status_code == 200
    again = _db_by_name(resp.get_json()["batch"])
    assert again["audit"]["state"] == "disabled"
    assert again["audit"]["version"] == audit_ver == "1.1.0"
    assert again["audit"]["checksum"] == audit_sum
    assert again["audit"]["source"] == "concluded"
    assert "注入故障" in (again["audit"]["disabled_reason"] or "")
    # 新批所有库重置为 1.0.0，但不影响旧批的结案值
    new = _db_by_name(orch.snapshot(b2.id))
    assert new["audit"]["state"] == "ready"
    assert new["audit"]["version"] == "1.0.0"
    assert new["audit"]["checksum"] != audit_sum

    # 历史列表也不再混入当前文件值
    listed = client.get("/api/batches").get_json()["batches"]
    row = next(b for b in listed if b["id"] == b1.id)
    assert _db_by_name(row)["audit"]["version"] == audit_ver


def test_conclude_marks_unverifiable_values_unknown_with_last_verified_note(tmp_path):
    """结案时读不到（写锁）的库：版本/校验和标未知，并注明取自上次核验。"""
    dm = DatabaseManager(tmp_path / "data")
    fake = FakeRunner(delays={"main_upgrade": 0.02})
    orch = Orchestrator(dm, fake)
    batch = run_sync(orch, ["main_upgrade"], timeout=30)

    # 模拟结案观测时主库读不到（写锁/短超时失败）
    from app.db_manager import DbObservation

    def unreadable(name):
        return DbObservation(name=name, readable=False, locked=True,
                             note="库正被写事务占用（SQLite 写锁），本次未排队等待")

    real_observe = dm.observe
    dm.observe = unreadable
    try:
        # 重新走一次结案冻结（批次已结束，可重复执行）
        batch._conclude(db_manager=dm)
    finally:
        dm.observe = real_observe

    d = _db_by_name(orch.snapshot(batch.id))["main"]
    assert d["version"] is None and d["checksum"] is None
    assert d["source"] == "concluded"
    assert "未核实" in (d["note"] or "")
    # note 里注明上次核验值（成功恢复后的 1.0.0 与校验和），但不是结案实测值
    assert "1.0.0" in d["note"]
    assert dm.golden_checksum("main")[:12] in d["note"]


def test_detail_query_does_not_wait_on_sqlite_write_lock(tmp_path):
    """详情查询碰上 SQLite 独占写锁：立刻返回，不可核实值标未知，不排队等待。"""
    dm = DatabaseManager(tmp_path / "data")
    fake = FakeRunner(delays={"main_upgrade": 0.02})
    orch = Orchestrator(dm, fake)
    batch = run_sync(orch, ["main_upgrade"], timeout=30)
    assert batch.status == BATCH_DONE
    # 清掉结案快照，验证“运行态观测”路径也会即时返回
    for dr in batch.dbs.values():
        dr.concluded = None

    hog = sqlite3.connect(dm.runtime_path("main"), timeout=2, isolation_level=None)
    hog.execute("BEGIN EXCLUSIVE")  # DELETE 日志模式下阻断其他连接的读
    try:
        # 断言锁确实生效：普通连接读超时
        probe = sqlite3.connect(dm.runtime_path("main"), timeout=0)
        with pytest.raises(sqlite3.OperationalError):
            probe.execute("SELECT version FROM schema_version").fetchone()
        probe.close()

        t0 = time.monotonic()
        snap = orch.snapshot(batch.id)
        elapsed = time.monotonic() - t0
        d = _db_by_name(snap)["main"]
        assert elapsed < 0.5, f"详情查询被写锁拖住 {elapsed:.2f}s"
        # 版本/校验和读不到：要么标未知，要么明确注明取自上次核验，不得冒充实时值
        if d["version"] is None and d["checksum"] is None:
            assert d["source"] in ("unknown", "concluded")
        else:
            assert d["source"] in ("last_verified", "concluded")
            assert "上次核验" in (d["note"] or "") or d["source"] == "concluded"
        assert "写锁" in (d["note"] or "")
    finally:
        hog.execute("ROLLBACK")
        hog.close()

    # 锁释放后同一详情又读到稳定值
    d = _db_by_name(orch.snapshot(batch.id))["main"]
    assert d["source"] == "live"
    assert d["version"] == "1.0.0"

def test_cancel_and_dispatch_do_not_wait_on_locked_detail_query(tmp_path):
    """写锁期间取消排队用例、派发不依赖该库的用例，都不等详情查询结束。

    用一个“读接口卡住”的数据库管理器模拟详情观测被外部长时间阻塞，
    证明编排（取消/派工）走的是库状态机，不经过详情读取路径。
    """
    dm = DatabaseManager(tmp_path / "data")
    fake = GateRunner(block_ids={"main_upgrade"})
    orch = Orchestrator(dm, fake)
    client = create_app(orch).test_client()

    batch = orch.start_batch(["main_upgrade", "main_backfill", "report_upgrade"])
    assert fake.started["main_upgrade"].wait(timeout=10)

    # 让新建连接/读取路径直接抛“锁”，证明取消与派工完全不经过 SQLite 读取
    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    real_connect = sqlite3.connect
    sqlite3.connect = locked
    detail_result = {}
    try:
        # 0) 详情查询会撞上写锁：必须快速返回（标未知/上次核验），不排队等待
        t0 = time.monotonic()
        snap = client.get(f"/api/batches/{batch.id}").get_json()["batch"]
        detail_elapsed = time.monotonic() - t0
        assert detail_elapsed < 1.0, f"详情查询被写锁拖住 {detail_elapsed:.2f}s"
        main_d = _db_by_name(snap)["main"]
        assert "写锁" in (main_d["note"] or "")

        # 1) 写锁仍在时，不依赖 main 的用例照常派发并跑完
        deadline = time.time() + 10
        while time.time() < deadline:
            if by_id(batch)["report_upgrade"].status == STATUS_PASSED:
                break
            time.sleep(0.02)
        assert by_id(batch)["report_upgrade"].status == STATUS_PASSED
        assert "main_backfill" not in fake.ran  # main 被占用，必须继续排队

        # 2) 写锁仍在时，取消请求立刻生效：排队用例立即 cancelled
        t0 = time.monotonic()
        resp = client.post(f"/api/batches/{batch.id}/cancel")
        cancel_elapsed = time.monotonic() - t0
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert cancel_elapsed < 1.0, f"取消请求被写锁拖住 {cancel_elapsed:.2f}s"
        # 取消被立即受理；协调器下一拍把排队用例标为 cancelled（不等任何 DB 读）
        deadline = time.time() + 2
        while time.time() < deadline:
            if by_id(batch)["main_backfill"].status == STATUS_CANCELLED:
                break
            time.sleep(0.02)
        assert by_id(batch)["main_backfill"].status == STATUS_CANCELLED
    finally:
        sqlite3.connect = real_connect

    # 放行在跑用例，批次正常收尾（结案观测此时连接已恢复）
    fake.gate.set()
    orch.wait_for_batch(batch, timeout=30)
    assert batch.status == "cancelled"

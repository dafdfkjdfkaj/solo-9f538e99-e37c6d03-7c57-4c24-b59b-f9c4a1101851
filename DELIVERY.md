# 交付说明：数据库升级回归本地 CI 控制台

- 交付目录：`/workspace`（git 仓库，初始提交为空仓库；本次新增全部文件均在工作区，**未代为提交**）
- 交付时间：2026-12-07
- 运行入口：`docker compose up --build` → http://localhost:8000
- 本地自测：`bash scripts/selftest.sh`（最近一次结果：**15 passed in 7.71s**）

---

## 〇、本轮修复（批次详情历史值 / SQLite 写锁）

### 0.1 问题复现
- 场景：一批里审计库恢复报错→本批停用；批次结束后再开一批只跑报表库。
- 旧行为：回查上一批详情时，主库/审计库仍显示“本批停用”，但版本和校验和
  被**实时读取当前 runtime 文件**，于是变成了新批次重置后的 `1.0.0` 初态
  （与“停用”自相矛盾，历史结论无法留档）。
- 实测复现（修复前）：旧批审计库 `state=disabled version=1.1.0 checksum=df6a…`，
  新批开始后回查变成 `state=disabled version=1.0.0 checksum=cd1f…`。

### 0.2 修复内容
1. **批次结案快照（`Batch._conclude`）**：批次进入终态时，在同一临界区内冻结每个库的
   `state / disabled_reason / version / checksum / verified / restore_count / 冻结时刻`，
   之后历史批次详情只读该快照，**不再读当前文件**。先冻结再公开终态，避免
   “已结束但值未冻结”的窗口。批次初始化失败路径同样冻结。
2. **值来源显式化**：库详情增加 `source`（`live` 实时读取 / `last_verified` 取自上次核验 /
   `concluded` 结案快照 / `unknown` 未知 / `none` 未观测）和 `note` 说明；
   页面①区库卡片显示来源徽章与说明文字，历史批次显示“结案快照”。
3. **结案时无法核实就标未知**：结案观测读不到（写锁/IO）时版本与校验和置空，
   `note` 写明“结案时未核实（原因）；上次核验值取自 HH:MM:SS：1.0.0 / sha…”；
   不把上次核验值冒充成结案实测值。
4. **详情查询不排队等写锁**：
   - `DatabaseManager.observe()`：只读连接 `timeout=0.15s`（默认曾为 5s）+ 校验和计算前后
     比对 `stat`（哈希期间文件被改写则视为不可读），失败即返回“未知”，永不排队；
   - `Orchestrator.snapshot()` 只在锁内构建纯内存快照，库观测移到锁外；
   - 详情接口支持 `?observe=0` 完全跳过观测；
   - `POST /api/batches`（启动响应）、`POST /cancel`、`GET /api/batches`（历史列表）都不做
     库观测，因此**取消排队用例、派发不依赖该库的用例、以及详情查询本身**都不会被写锁拖住
     （派工/取消走内存库状态机，本就不经过详情读写路径）。
5. **运行中读不到值的展示**：可标未知，也可注明“取自上次核验”；某库被新用例接管时
   清空其“上次核验值”，避免把上一个用例前的旧快照当作当前值。

### 0.3 本轮实测
- `bash scripts/selftest.sh` → **15 passed in 7.71s**（新增 4 项，见下）。
- 真实 HTTP（gunicorn 与 Dockerfile CMD 同款参数，独立数据目录）：
  - 跨批次回查：批次1（审计恢复报错）`audit disabled 1.1.0 sha 9dcf…` → 批次2 只跑报表库
    （`audit ready 1.0.0 sha cd1f…`）→ 回查批次1 仍为 `audit disabled 1.1.0 sha 9dcf…`
    （`source=concluded`），响应 ~2.7ms；新批不受旧批停用影响。
  - 写锁：外部进程对 `main.db` 持 `BEGIN EXCLUSIVE` 时，详情 10 连询单次 2~5ms；
    报表/审计用例照常派发通过；取消响应 2.4ms。
  - 慢恢复 + 报表库被外部写锁：主库 restoring 2.5s 期间报表详情单次最多 ~157ms
    （短超时上限），标 `concluded / version=null / checksum=null` 并注明
    “结案时未核实（写锁）…上次核验值 1.0.0 / 6852…”；取消 2.7ms，批次正常收尾。
- `python3 -m py_compile` 全部通过；`node --check app/static/app.js` 通过。

### 0.4 本轮新增自测（4 项）
1. `test_history_batch_detail_freezes_concluded_state`：跨批次回查结案状态/版本/校验和冻结；
2. `test_conclude_marks_unverifiable_values_unknown_with_last_verified_note`：结案读不到→未知+上次核验说明；
3. `test_detail_query_does_not_wait_on_sqlite_write_lock`：独占写锁下详情快速返回、来源/说明正确、解锁后恢复实时值；
4. `test_cancel_and_dispatch_do_not_wait_on_locked_detail_query`：写锁期间取消排队用例、派发不依赖该库用例立即生效。

### 0.5 待补 / 限制
1. 仍**未在本沙箱执行 `docker compose up --build`**（环境无 Docker/Compose 运行时）；
   已用同款 gunicorn 命令做真实 HTTP 冒烟，Compose 配置未改动。
2. 结案快照与历史批次仍是**单进程内存**；服务重启后历史批次不保留（与既有定位一致）。
3. 若某个库在结案瞬间正被**外部**长事务写锁（不是调度器持有），结案值会标未知；
   这是有意行为（不排队等锁），并非数据错误。
4. 浏览器端交互未做真实点击回归（沙箱无 Chromium）；页面改动仅涉及库卡片渲染，
   已过 `node --check` 与 Jinja/静态资源 200 冒烟。
5. 改动仍全部在工作区**未提交 git**（按约定不主动 commit）。

---

## 一、已实现（对照需求逐条）

### 1. Flask 本地 CI 回归页
- `app/server.py`：Flask 应用工厂 `create_app(orchestrator=None)` 与路由：
  `GET /`（单页）、`GET /api/health`、`GET /api/catalog`、`GET /api/state`、
  `POST /api/batches`、`GET /api/batches`、`GET /api/batches/<id>`、
  `POST /api/batches/<id>/cancel`。
- `app/templates/index.html` + `app/static/styles.css` + `app/static/app.js`：
  原生 JS 单页，无构建步骤；0.9s 轮询；库卡片、用例勾选表、故障面板、
  执行位卡片、进度条、结果表（行展开完整 pytest 输出）、实时事件流；
  页面刷新后自动接回在跑批次。

### 2. 三个内置 SQLite 样例库（`app/sample_data.py` / `app/db_manager.py`）
- **主库 main**：`t_user`(3 行)、`t_order`(5 行)、`schema_version=1.0.0`；
- **报表库 report**：`rpt_daily_sales`(5 行)、`schema_version=1.0.0`；
- **审计库 audit**：`aud_event`(6 行)、`schema_version=1.0.0`。
- 每个库有 `data/golden/<db>.db` 只读快照与 `data/runtime/<db>.db` 工作副本；
  播种幂等（`scripts/seed_dbs.py [--force]`），容器构建期与 entrypoint 各保障一次。

### 3. 真实 pytest 批次与 7 个回归用例（`cases/`）
| 用例 id | pytest 节点 | 独占库 | 场景 |
| --- | --- | --- | --- |
| `main_upgrade` | `cases/test_main_upgrade.py::test_main_schema_upgrade` | main | 加 email 列+升级记录，1.0→1.1 |
| `main_backfill` | `cases/test_main_backfill.py::test_main_email_backfill` | main | 加列并回填（与上例争用主库） |
| `report_upgrade` | `cases/test_report_upgrade.py::test_report_profit_upgrade` | report | 加 profit_amount、日志、索引 |
| `audit_upgrade` | `cases/test_audit_upgrade.py::test_audit_trace_upgrade` | audit | 加 trace_id、日志、索引 |
| `main_report_joint` | `cases/test_main_report_joint.py::...` | **main+report** | 同进程双库分别提交 |
| `main_audit_joint` | `cases/test_main_audit_joint.py::...` | **main+audit** | 同进程双库分别提交 |
| `all_three` | `cases/test_all_three.py::...` | **main+report+audit** | 三库齐升与跨库版本核对 |

- `app/runner.py` 用 `sys.executable -m pytest <node> -v -s --tb=short ...`
  为**每个用例启动独立子进程**，注入 `REG_DB_<DB>` 路径与故障变量，
  捕获输出、超时（默认 180s）、解析 `N passed/failed/skipped` 汇总。

### 4. 两执行位并跑 + 库级独占调度（`app/orchestrator.py`）
- 一个协调线程 + A/B 两个执行位；单批次同时只允许一个（重复启动返回 409）。
- 库状态机：`ready → busy → restoring → ready`，恢复失败 → `disabled`（本批）。
- 派发规则：按目录顺序扫描，把**所需全部库均为 ready** 的最靠前用例原子置 busy 并派给空闲位；
  需要同一库的用例天然串行，库集合不相交的用例在两位真实并行（贪心跳过暂不可派发的用例）。
- 每批开跑前 `reset_all_to_golden()`，保证“从样例初态开跑”。

### 5. 用例后恢复闸门与故障注入
- 用例进程退出后逐库恢复：注入延迟/报错钩子 → golden 复制到临时文件 →
  sha256 与 golden 比对 → `os.replace` 原子覆盖 → `PRAGMA integrity_check`
  与 `schema_version=1.0.0` 复核；全部通过才置 ready 并通知协调器。
- 页面③支持：
  - 用例级 `commit_then_fail`：对指定用例注入环境变量，测试完成真实 DDL/DML 并
    `COMMIT` 后 `pytest.fail`（`cases/conftest.py:fail_after_commit_if_injected`）；
  - 库级恢复故障：每个库可选 `normal / slow(秒) / error`，在恢复闸门生效。
- 恢复失败的库当批 `disabled` 并记录原因；后续需要它的用例置 `blocked`，
  `stop_reason` 写明停用库与原始恢复错误；不依赖它的用例继续调度；
  新批次重新重置全部库，停用不跨批。

### 6. 页面展示
- 每例：序号、标题/节点、所需库彩色标签、执行位、**等待时间（ms）**、
  **pytest 实跑耗时**、状态徽章（排队/实跑/通过/失败/超时/停跑/取消）、
  pytest 汇总、停跑原因、用例故障标记、逐库恢复结果（✓/✗、耗时、注入类型）；
  点击行展开完整输出。
- 库卡片：状态、持有用例、短校验和、版本、上次恢复信息、停用原因。
- 执行位卡片、总体进度条与计数、带时间戳与分级着色的事件流（可清空）。

### 7. Docker Compose
- `Dockerfile`（`python:3.11-slim-bookworm`，装依赖、拷贝工程、构建期播种、
  gunicorn gthread 单 worker 8 线程启动 `app.server:app`）；
- `docker-compose.yml`（端口 `8000:8000`、命名卷 `db-regression-ci-data:/app/data`、
  环境变量、`/api/health` 健康检查、`restart: unless-stopped`）；
- `scripts/entrypoint.sh`（启动前幂等播种）、`.dockerignore`、`.gitignore`、`requirements.txt`。

### 8. 自动化自测（`selftest/test_orchestrator.py`，15 项）
调度语义用可脚本化 `FakeRunner` 做确定性验证；另含**真实 pytest 子进程** E2E 与
Flask test_client HTTP 测试，使用 `tmp_path` 下独立数据目录，不污染交付样例库。

---

## 二、已验证（在本沙箱实际执行的结果）

环境：Linux x86_64，Python 3.11.2，Flask 3.1.3，pytest 9.2.0，gunicorn 27.0.1，
Node（仅用于 `node --check`）；**沙箱内没有 docker / docker-compose / 容器运行时**
（无 `docker` 二进制、无 `/var/run/docker.sock`）。

### A. 自动化自测：`bash scripts/selftest.sh`
```
15 passed in 7.71s
```
覆盖并通过：
1. `test_disjoint_db_cases_run_in_two_slots_parallel` —— report/audit 各 sleep 0.6s，
   两执行位区间重叠 ≥0.35s，墙钟 <1.8s（串行需 ≥1.2s 且无并行）；
2. `test_same_db_cases_are_exclusive_and_serial` —— 两个 main 用例执行区间不重叠，
   第二例等待 ≥350ms（覆盖前例实跑+恢复）；
3. `test_joint_case_excludes_every_db_it_claims` —— all_three 与 report 用例区间不重叠，
   联写用例留下 main/report/audit 三条恢复记录；
4. `test_slow_restore_gates_reuse` —— main 恢复注入 0.8s，首例占用 ≥750ms，
   次例等待 ≥700ms，恢复记录 `injected=slow`；
5. `test_restore_error_disables_db_and_blocks_dependents` —— audit 恢复报错后
   `audit=disabled`，`main_audit_joint=blocked` 且原因含 audit/停用，
   main/report 用例照常 passed，且 main/report runtime 与 golden 校验和一致；
6. `test_cancel_marks_queued_cases` —— 运行中取消，排队例 `cancelled` 带原因，在跑例收尾通过；
7. `test_catalog_nodes_collectable_by_pytest` —— 7 个目录节点全部可被真实 pytest 收集；
8. `test_real_pytest_write_then_restore_restores_checksum` —— 真实跑
   main_upgrade/main_backfill/report_upgrade，全部 passed；结束后
   `runtime/main.db`、`runtime/report.db` 的 sha256 与 golden **逐字节一致**、版本回到 1.0.0；
   两个 main 真实用例的 pytest 区间不重叠；
9. `test_real_commit_then_fail_with_restore_error_and_other_db_continues` ——
   真实联写用例带 `commit_then_fail` 后 **failed 且输出含“故障注入”**，
   其提交过的 main/report 仍恢复到与 golden 同校验和；audit 实跑通过但恢复报错→停用；
   main_audit_joint blocked；report_upgrade 照常 passed；
10. `test_flask_api_full_batch_flow` —— test_client 走 health/catalog/POST/poll 全流程，
    201/200、7 个目录用例、通过且校验和一致；空列表/重复 id/未知 id 均 400，未知批次 404；
11. `test_api_rejects_second_concurrent_batch` —— 批次运行中再次 POST 返回 **409**。

> 自测过程中发现并修复了一个真实缺陷：初版 `cases/conftest.py` 的 session 夹具要求
> 三个 `REG_DB_*` 全部存在，而编排器按用例声明只注入所需库路径，导致双库/单库用例
> 在 E2E 中被 skip（skip 退出码 0 又被误计为通过）。已改为“按注入集合提供路径、
> 连接未注入库即明确失败”，并在编排器增加“整例 skipped 且无 passed 一律按失败处理”的
> 防线；修复后上述真实 E2E 均为真实执行（故障用例确实走到注入失败断言）。

### B. 真实 HTTP 服务三场景（Flask dev server，`python3 -m app.server`，:8000）

页面与资源：`GET /` → 200（5456B，Jinja 渲染成功）；
`/static/app.js` → 200（17396B）；`/static/styles.css` → 200（12890B）；
`/api/health` → 200 `{"ok":true,"slot_count":2,...}`；`/api/catalog` → 7 例 3 库。

**场景 1：全量 7 例无故障批次**（batch `1921bb505356`，墙钟约 1.5s）
```
 # 用例                    位  等待ms  pytestms  结果
 1 main_upgrade           A      2      241   passed  1 passed
 2 main_backfill          A    246      217   passed
 3 report_upgrade         B      3      232   passed
 4 audit_upgrade          B    237      235   passed
 5 main_report_joint      A    465      216   passed
 6 main_audit_joint       B    684      202   passed
 7 all_three              A    889      226   passed
```
- 首两例 main/report 在 A/B 同时派发（等待 2ms/3ms）→ 不共用库并行；
- 同库链与跨库联写的等待时间严格随恢复闸门推进；0 条 error 事件；
- 批次后三库 runtime 与 golden sha256 全部一致
  （main `b873ae306c80`、report `68528b2bb449`、audit `cd1fa0ff8122`），版本 1.0.0。
- 加 `-s` 后用例输出可见真实升级摘要，例如：
  `[main_upgrade] 升级摘要: {'db': 'main', 'added_column': 'email', 'from_version': '1.0.0', 'to_version': '1.1.0', 'users': 3, 'orders': 5}`。

**场景 2：提交后失败 + 审计恢复报错**（batch `c17ddeeb3a1b`）
- 配置：`case_faults.main_report_joint=commit_then_fail`；`restore_faults.audit=error`。
- 结果计数 `{passed:2, failed:1, blocked:1}`：
  - `main_report_joint` → **failed**（`1 failed`），输出含
    `Failed: 【故障注入】…升级改动已 COMMIT 落库…` 与双库升级摘要；
    main/report 恢复均 `ok=True`，批次后两库校验和与 golden 一致（写后恢复成立）；
  - `audit_upgrade` → passed，但审计恢复 `ok=False`：
    `注入故障：审计库（audit）快照恢复失败（restore fault=error）`；
    审计库状态 `disabled`，其 runtime 校验和变为 `4cd3b978a278`（脏状态被隔离、不再使用）；
  - `main_audit_joint` → **blocked**（未派发、无执行位）：
    `所需库 审计库(audit) 本批已停用：注入故障：…`；
  - `report_upgrade` → passed（不依赖审计，照常供用并恢复成功，校验和一致）。

**场景 3：主库恢复变慢 2s**（batch `04b6b1e8bd08`，main_upgrade + main_backfill）
- 采样到状态时间线：`main busy(main_upgrade)` → `restoring`（恢复耗时 2001ms，injected=slow）
  → `busy(main_backfill)`（第二例等待 **2221ms**）→ `restoring`（2001ms）→ `ready`；
- 首例占用执行位 2216ms（pytest 214ms + 恢复 2001ms），两例均 passed。

### C. 容器启动命令同款 WSGI 冒烟
- 用 `python3 -m gunicorn --worker-class gthread --workers 1 --threads 8 --bind 127.0.0.1:8001 app.server:app`
  （与 Dockerfile CMD 完全一致）启动 gunicorn 27.0.1：
  `/api/health` 200、`/` 200 `text/html` 5456B、`/static/app.js` 200 `text/javascript` 17396B。
- `docker-compose.yml` 通过 PyYAML 解析与结构核对（服务、端口、命名卷、healthcheck 齐全）；
  `Dockerfile` 各步骤与 requirements（Flask 3.x / pytest 8+ / gunicorn 21+，本机已装满足版本）逐一核对。

### D. 静态核对
- `python3 -m py_compile` 覆盖 `app/`、`cases/`、`selftest/`、`scripts/seed_dbs.py` 全部通过；
- `node --check app/static/app.js` 通过；
- 三个 `scripts/*.sh` 均带可执行位；
- `.gitignore` 已忽略 `data/`、`.venv/`、`__pycache__/`、`.pytest_cache/`、`*.db*`。

---

## 三、待补事项 / 已知限制

1. **未在本沙箱实际执行 `docker compose up --build`**：环境内没有 Docker/Compose 运行时
   （也无 root/sudo 安装）。已做的等效验证：Compose YAML 解析与配置核对、
   Dockerfile 步骤审查、镜像内同款 gunicorn 命令本地冒烟通过、依赖版本已实际安装并跑通。
   在有 Docker 的目标机上首次启动请执行 `docker compose up --build` 并访问 :8000；
   如构建期拉取 `python:3.11-slim-bookworm` 受网络限制，需配置镜像加速。
2. **未做真实浏览器截图/端到端点击**：沙箱无 Chromium/Playwright。前端已通过
   JS 语法检查、Jinja 渲染（`GET /` 200）、静态资源 200 与前后端 JSON 契约逐项核对；
   交互逻辑（轮询、勾选、故障收集、展开输出）建议在目标机浏览器过一遍。
3. **批次历史与调度状态为单进程内存**：服务重启后历史批次不可查（当前批次接口/轮询不受影响）；
   样例库与 golden 持久化在 `data/` 或 Compose 命名卷。定位是“本地 CI 回归页”，
   若后续要多值班员/多副本，需把批次与库锁外置（Redis/数据库锁）并把执行位改成 worker 池。
4. **库级独占由调度器保证**：用例代码均为随仓交付的可信回归用例；平台通过只注入声明库的
   `REG_DB_*` 路径与 `connect(name)` 校验做最小授权，但未在操作系统层阻止用例直接打开
   其他 SQLite 文件（本地可信场景可接受；不可信用例需另加文件权限/沙箱）。
5. **恢复故障注入是编排闸门层面的可控模拟**（slow 为 sleep、error 为闸门抛错并保留脏 runtime
   作为隔离证据），不是在文件系统/磁盘层制造真实快照损坏；若需要更逼真的 I/O 故障，
   可在 `DatabaseManager.restore` 增加故障类型（如复制中途失败、权限错误）。
6. 改动目前全部在工作区**未提交 git**（按约定不主动 commit）；需要的话可按
   `feat: 数据库升级回归 Flask CI 控制台` 提交，提交信息会附带
   `Co-Authored-By: Claude Code <noreply@anthropic.com>`。

## 四、复现实验命令清单

```bash
# 1) 平台自测（15 项，含真实 pytest 争用/恢复 E2E、跨批次回查与写锁）
bash scripts/selftest.sh

# 2) 本地起服务
python3 -m pip install -r requirements.txt
python3 scripts/seed_dbs.py
python3 -m app.server            # 然后打开 http://localhost:8000

# 3) Docker 启动（目标环境）
docker compose up --build

# 4) 命令行复现三个演练场景（服务起在 :8000）
#    全量无故障：
curl -s -X POST localhost:8000/api/batches -H 'Content-Type: application/json' \
  -d '{"case_ids":["main_upgrade","main_backfill","report_upgrade","audit_upgrade","main_report_joint","main_audit_joint","all_three"],"faults":{}}'
#    提交后失败 + 审计恢复报错：
curl -s -X POST localhost:8000/api/batches -H 'Content-Type: application/json' \
  -d '{"case_ids":["main_report_joint","audit_upgrade","main_audit_joint","report_upgrade"],"faults":{"case_faults":{"main_report_joint":"commit_then_fail"},"restore_faults":{"audit":{"mode":"error","delay":0}}}}'
#    主库恢复变慢 2s：
curl -s -X POST localhost:8000/api/batches -H 'Content-Type: application/json' \
  -d '{"case_ids":["main_upgrade","main_backfill"],"faults":{"restore_faults":{"main":{"mode":"slow","delay":2}}}}'
# 用返回的 batch_id 轮询：curl -s localhost:8000/api/batches/<batch_id>
# 不读库的详情（立即返回）：curl -s 'localhost:8000/api/batches/<batch_id>?observe=0'

# 5) 跨批次回查：先跑一批含审计恢复报错的批次，再只跑报表库，回查旧批
curl -s -X POST localhost:8000/api/batches -H 'Content-Type: application/json' \
  -d '{"case_ids":["audit_upgrade","main_upgrade"],"faults":{"restore_faults":{"audit":{"mode":"error"}}}}'
curl -s -X POST localhost:8000/api/batches -H 'Content-Type: application/json' \
  -d '{"case_ids":["report_upgrade"]}'
# 旧批详情：audit 仍为 disabled + 结案时版本/校验和（source=concluded），不随新批变为 1.0.0
curl -s localhost:8000/api/batches/<old_batch_id> | python3 -m json.tool
```

## 五、交付文件清单

```
.dockerignore  .gitignore  Dockerfile  README.md  DELIVERY.md
docker-compose.yml  pytest.ini  requirements.txt
app/__init__.py  config.py  sample_data.py  db_manager.py  catalog.py
runner.py  orchestrator.py  server.py
app/templates/index.html  app/static/app.js  app/static/styles.css
cases/conftest.py  migrations.py
cases/test_main_upgrade.py  test_main_backfill.py  test_report_upgrade.py
cases/test_audit_upgrade.py  test_main_report_joint.py
cases/test_main_audit_joint.py  test_all_three.py
selftest/__init__.py  selftest/test_orchestrator.py
scripts/seed_dbs.py  scripts/entrypoint.sh  scripts/run_local.sh  scripts/selftest.sh
```

# 数据库升级回归 · 本地 CI 回归控制台

用 Flask 做的本地 CI 回归页：内置**主库 / 报表库 / 审计库**三个 SQLite 样例库，
值班员在网页上勾选一批真实的 pytest 升级用例并实跑；调度器提供 **2 个执行位**、
**库级独占互斥**与**用例后恢复闸门**，并支持两类故障演练。

## 需求对照

| 需求 | 实现 |
| --- | --- |
| Flask 本地 CI 回归页 | `app/server.py` + `app/templates/index.html` + `app/static/`（原生 JS，无构建） |
| 三个 SQLite 样例库 | 主库 `main`（用户/订单）、报表库 `report`（日销汇总）、审计库 `audit`（事件流），初态均为 schema `1.0.0`，见 `app/sample_data.py` |
| 网页实跑一批 pytest | 每个用例对应 `cases/` 下真实 pytest 节点，由 `app/runner.py` 以独立子进程执行 |
| 不共用库的用例两执行位并跑 | `app/orchestrator.py` 协调器 + A/B 两个执行位；按“所需全部库均 READY”贪心派发 |
| 每例独占所需全部库、从样例初态开跑 | 批次开始把三库从 golden 快照重置；派发时原子置 `BUSY`；同库用例串行 |
| 用例退出后恢复成功才能再用 | 每例 pytest 退出后逐库恢复（golden→runtime 原子替换 + sha256 + integrity_check + 版本校验），成功才回 `READY` |
| 模拟“提交改动后失败” | 页面③选择目标用例并开启；子进程注入 `REGRESSION_CASE_FAULT=commit_then_fail`，用例提交后 `pytest.fail` |
| 指定库恢复变慢 / 报错 | 页面③按库选择 `恢复变慢(秒)` 或 `恢复报错`，在恢复闸门注入 |
| 恢复失败的库本批停用，其他库照常 | 恢复异常 → 该库 `DISABLED`；后续依赖它的用例 `blocked` 并写明原因；其余库继续调度 |
| 显示等待时间、实跑结果/停跑原因 | 结果表含等待 ms、pytest 耗时、状态徽章、pytest 汇总、停跑原因、逐库恢复结果；点行展开完整 pytest 输出；另有实时事件流 |
| 批次详情跨批次回查 | 批次结案时冻结各库状态/版本/校验和；历史批次详情不再读当前文件。结案时无法核实的值标“未知”并注明上次核验值 |
| 详情查询遇 SQLite 写锁不排队等待 | 库观测为“尽力读取”（短超时、不排队）；读不到标未知/取自上次核验。取消排队用例、派发不依赖该库的用例走内存状态机，完全不经详情读写 |
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`（gunicorn gthread，健康检查，命名卷持久化样例库） |
| 自测同库争用与写后恢复 | `selftest/` 15 项（含跨批次回查、写锁期间取值/取消/派工、真实 pytest 子进程 E2E 与 HTTP API 测试），`bash scripts/selftest.sh` |

## 用 Docker Compose 启动（推荐）

```bash
docker compose up --build
```

首次构建会安装 Flask / pytest / gunicorn 并在镜像内预置三个样例库。
启动后打开：

- 控制台：http://localhost:8000
- 健康检查：http://localhost:8000/api/health

停止：`docker compose down`（加 `-v` 会同时删除数据卷，下次重新播种）。

> 容器内以 gunicorn（1 worker / 8 threads，gthread）运行 `app.server:app`；
> 编排状态在单进程内，因此 Compose 固定 `workers=1`，靠线程提供并发。

## 本地直接运行（无需 Docker）

需要 Python 3.11+（已在 Python 3.11.2 验证）：

```bash
python3 -m pip install -r requirements.txt
python3 scripts/seed_dbs.py          # 生成 data/golden/*.db 与 data/runtime/*.db（幂等）
python3 -m app.server                # 默认 0.0.0.0:8000
# 或：bash scripts/run_local.sh
```

环境变量（均有默认值）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `REGRESSION_DATA_DIR` | `./data` | golden 快照与 runtime 工作库目录 |
| `REGRESSION_PORT` | `8000` | 监听端口 |
| `REGRESSION_SLOT_COUNT` | `2` | 执行位数量 |
| `REGRESSION_CASE_TIMEOUT` | `180` | 单用例 pytest 子进程超时秒数 |

## 值班操作流程

1. 打开页面，顶部①区查看三个样例库状态（每批开始都会重置为 1.0.0 初态）。
   库卡片上的来源徽章（`实时读取` / `取自上次核验` / `结案快照` / `未知`）表示版本/校验和从哪来。
2. 在②区勾选本批用例（默认全选 7 例）。用例上的彩色库标签表示它要独占的库。
3. （可选）在③区配置故障演练：
   - **提交后失败**：勾选并选择目标用例（如“主库+报表库 双库联升”）；
   - **恢复故障**：给某个库选“恢复变慢”并填秒数，或选“恢复报错”。
4. 点 **▶ 启动批次实跑**。④区执行位卡片显示 A/B 当前用例；进度条与⑤事件流实时刷新（每 0.9s 轮询）。
5. 在结果表查看每例的**等待时间**、**pytest 实跑耗时**、**通过/失败/停跑/取消/超时**与原因；
   点击任意行展开完整 pytest 输出（含升级摘要与断言细节）。
6. 若某库恢复报错，①区该库变为“本批停用”并显示原因；结果表中依赖它的用例显示“停跑”及原因，
   不依赖它的用例继续执行。下一批启动时三库会重新从 golden 重置，停用状态不跨批。
7. 批次结束即**结案快照**：当时各库的状态、版本、校验和、来源都会冻结；之后再开新批，
   回查旧批详情仍显示旧批结案值（不会变成新批重置后的 1.0.0）。
   - ①区每张库卡片的徽章（`实时读取` / `取自上次核验` / `结案快照` / `未知`）标明值来源；
   - 详情查询碰到 SQLite 写锁时**不排队等待**：本次读不到就标为未知或注明“取自上次核验”，
     查询几百毫秒内返回；取消排队用例、派发不依赖被锁库的用例都不受详情查询影响。
   - 需要只看不读库的详情（例如界面上刷新时怕拖慢）可加 `?observe=0`。

### 建议的演练批次

- **争用与并行**：全选 7 例直接启动。观察首两例（主库 / 报表库）在 A/B 并行，
  两个主库用例与双库联写按恢复闸门串行；等待时间逐级体现排队。
- **写后恢复 + 提交后失败**：只选 `main_report_joint`，③开启该用例“提交改动后失败”。
  用例把主库、报表库升级到 1.1.0 并 COMMIT 后主动失败；批次结束后两库校验和仍与 golden 一致。
- **恢复报错停用**：给审计库选“恢复报错”，选 `audit_upgrade` + `main_audit_joint` + `report_upgrade`。
  审计用例实跑通过但恢复失败→审计停用；`main_audit_joint` 停跑；`report_upgrade` 照常通过。
- **恢复变慢**：给主库选“恢复变慢 2s”，选 `main_upgrade` + `main_backfill`，
  可看到第二例等待时间约等于 2s 恢复延迟，库状态在 `busy → restoring → ready` 间切换。

## HTTP API（可脚本化）

```bash
# 目录
curl -s http://localhost:8000/api/catalog | python3 -m json.tool

# 启动批次（无故障）
curl -s -X POST http://localhost:8000/api/batches \
  -H 'Content-Type: application/json' \
  -d '{"case_ids":["main_upgrade","report_upgrade"],"faults":{}}'

# 故障批次示例：联写用例提交后失败 + 审计恢复报错
curl -s -X POST http://localhost:8000/api/batches \
  -H 'Content-Type: application/json' \
  -d '{
    "case_ids":["main_report_joint","audit_upgrade","main_audit_joint","report_upgrade"],
    "faults":{
      "case_faults":{"main_report_joint":"commit_then_fail"},
      "restore_faults":{
        "main":{"mode":"normal","delay":0},
        "report":{"mode":"normal","delay":0},
        "audit":{"mode":"error","delay":0}
      }
    }
  }'

# 轮询批次快照
curl -s http://localhost:8000/api/batches/<batch_id> | python3 -m json.tool
# 只取已知状态/结案快照，不做库观测（不读 SQLite，立即返回）
curl -s 'http://localhost:8000/api/batches/<batch_id>?observe=0'
# 取消排队用例（在跑用例会跑完并完成恢复；不等待详情查询）
curl -s -X POST http://localhost:8000/api/batches/<batch_id>/cancel
```

## 自测

```bash
bash scripts/selftest.sh          # = python3 -m pytest selftest -v
# 或直接 python3 -m pytest        # pytest.ini 的 testpaths=selftest
```

`selftest/test_orchestrator.py` 覆盖（15 项）：

- 不共用库的用例在两执行位真实时间重叠并行；
- 同库用例执行区间不重叠、等待时间覆盖前例实跑+恢复；
- 跨库联写用例独占其声明的全部库；
- 慢恢复闸门延迟复用；恢复报错→库停用→依赖用例 blocked→其他库照常；
- 取消批次；
- 目录全部节点可被 pytest 收集；
- **真实 pytest 子进程**写库后，runtime 与 golden  sha256 逐字节一致（写后恢复）；
- 真实“提交后失败 + 恢复报错”端到端；
- Flask test_client 的完整 API 流程、入参校验与同批次并发 409；
- **跨批次回查**：旧批结案后重开新批，旧批详情仍保留“停用 + 结案时版本/校验和”，
  不随新批重置变为 1.0.0；结案时读不到的库标未知并注明上次核验值；
- **SQLite 写锁**：详情查询在独占写锁下仍快速返回（标未知/上次核验，不排队）；
- **写锁期间编排**：取消排队用例、派发不依赖被锁库的用例都不经 SQLite 读取，立即生效。

## 目录结构

```
.
├── Dockerfile / docker-compose.yml / requirements.txt
├── pytest.ini
├── app/
│   ├── config.py          # 路径、库元数据、参数
│   ├── sample_data.py     # 三个库的 1.0.0 样例初态 DDL/DML
│   ├── db_manager.py      # golden 播种、原子恢复、校验和/完整性/版本校验、恢复故障点
│   ├── catalog.py         # 7 个用例目录（pytest 节点 + 所需库声明）
│   ├── runner.py          # pytest 子进程执行与结果解析
│   ├── orchestrator.py    # 批次调度：2 执行位、库状态机、恢复闸门、停用/阻塞/取消
│   ├── server.py          # Flask 路由与 create_app 工厂
│   ├── templates/index.html
│   └── static/app.js, styles.css
├── cases/                 # 值班员实跑的真实 pytest 回归用例
│   ├── conftest.py        # REG_DB_* 注入、connect 夹具、提交后失败钩子
│   ├── migrations.py      # 三库 1.0→1.1 升级操作
│   └── test_*.py          # 4 个单库 + 2 个双库联写 + 1 个三库齐升
├── selftest/              # 平台自测（15 项）
└── scripts/               # seed_dbs.py、entrypoint.sh、run_local.sh、selftest.sh
```

## 设计说明与边界

- **隔离粒度是“库级独占”**：调度器保证同一批次内任一时刻，一个库最多被一个用例持有
  （`busy`/`restoring` 期间不可派发）；所需库互不相交的用例可在两个执行位并行。
- **恢复是复用闸门**：用例进程退出后逐库恢复；只有恢复校验通过才置 `ready`。
  恢复失败的库在本批内永久 `disabled`，不做自动重试（避免在脏快照上反复跑）。
- **批次状态在单进程内存中**（本地 CI 控制台定位）：服务重启后历史批次不保留；
  样例库文件与 golden 持久化在 `data/` 或 Compose 命名卷中。
- **批次详情不代读当前文件来“补历史值”**：结案快照是唯一的历史数据源；结案时
  读不到就是未知（可附上次核验值），避免把下一批重置后的 1.0.0 冒充旧批结案值。
- **库观测绝不排队等写锁**：`DatabaseManager.observe()` 用短超时只读连接 + 校验前后
  stat，不做 `Timeout=默认 5s` 的等待；详情接口因此不会被某个长写事务卡住，
  取消/派工更不经过该路径。
- 生产化如需多副本/多机，需要把调度状态外置（如 Redis/DB 锁）并把执行位做成 worker 池。

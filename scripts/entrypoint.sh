#!/usr/bin/env bash
# 容器入口：确保样例库已初始化（命名卷首次挂载 / 本地 bind 挂载均适用），
# 然后执行 CMD（gunicorn）。
set -euo pipefail
cd /app

echo "[entrypoint] 初始化/校验三个 SQLite 样例库 ..."
python scripts/seed_dbs.py

echo "[entrypoint] 启动 CI 回归控制台: $*"
exec "$@"

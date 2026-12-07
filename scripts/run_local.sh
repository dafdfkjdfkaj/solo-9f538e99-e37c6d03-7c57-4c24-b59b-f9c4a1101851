#!/usr/bin/env bash
# 本地直接启动（不使用 Docker）：初始化样例库并运行 Flask 控制台
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m pip install -r requirements.txt || true
python3 scripts/seed_dbs.py
exec python3 -m app.server

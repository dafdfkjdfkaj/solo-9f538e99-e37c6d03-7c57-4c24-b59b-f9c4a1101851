#!/usr/bin/env bash
# 运行平台自测（调度争用 / 写后恢复 / 故障停用 / HTTP 接口 / 真实 pytest E2E）
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m pytest selftest -v "$@"

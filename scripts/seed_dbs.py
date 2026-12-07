#!/usr/bin/env python3
"""初始化三个 SQLite 样例库的 golden 快照与 runtime 工作库。

幂等：默认只在缺失时创建，不覆盖已有 golden（Docker 卷首次挂载时同样安全）。
用法：
    python scripts/seed_dbs.py            # 缺失才建
    python scripts/seed_dbs.py --force     # 重建 golden 并重置 runtime
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.db_manager import DatabaseManager  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="初始化三个 SQLite 样例库")
    parser.add_argument("--force", action="store_true", help="重建 golden 并重置 runtime")
    args = parser.parse_args()

    dm = DatabaseManager()
    created = dm.ensure_seeded(force=args.force)
    print(f"data_dir: {dm.data_dir}")
    for name in ("main", "report", "audit"):
        g = dm.golden_path(name)
        r = dm.runtime_path(name)
        flag = "新建" if name in created or args.force else "已存在"
        print(
            f"  [{flag}] {name:6s} golden={g} sha256={dm.golden_checksum(name)[:12]} "
            f"version={dm.read_version(name) if r.exists() else '?'}"
        )
        print(f"           runtime={r} sha256={dm.checksum(name)[:12]}")
    print("seed done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""
CLI wrapper around app.core.demo_seeder for DeviceFlow.

Usage:
    python scripts/seed_demo_data.py          # Seed 1,000 demo devices
    python scripts/seed_demo_data.py --clean  # Remove all demo records safely
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings
from app.core.demo_seeder import clean_demo_data, seed_demo_data
from app.database import init_db


async def _run(args: argparse.Namespace) -> None:
    if args.db:
        os.environ["SQLITE_DB_PATH"] = args.db
        get_settings.cache_clear()

    await init_db()
    if args.clean:
        res = await clean_demo_data()
        print(f"Cleaned demo data: {res}")
    else:
        res = await seed_demo_data(count=args.count, seed=args.seed)
        print(
            f"Seeded {res['devices']} devices, {res['jobs']} jobs, {res['audit_logs']} audit_logs "
            f"(workflows={res['workflows']}, states={res['states']}, buckets={res['buckets']})"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed or clean demo devices in DeviceFlow.")
    parser.add_argument("--clean", action="store_true", help="Remove all demo records (is_demo=1).")
    parser.add_argument("--count", type=int, default=1000, help="Number of demo devices to generate.")
    parser.add_argument("--db", default="", help="Optional path to SQLite database.")
    parser.add_argument("--seed", type=int, default=None, help="Optional random seed.")
    args = parser.parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()

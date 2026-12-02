#!/usr/bin/env python3
"""Reconcile click counts after a load test.

Compares the number of successful redirects the load generator measured
against the committed PostgreSQL count plus any still-pending Redis counts.
Run after the worker has had a few seconds to flush.

Usage:
    python benchmarks/verify_counts.py --results benchmarks/results.json
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

os.environ.setdefault("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/shortener")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

import asyncpg  # noqa: E402
import redis.asyncio as aioredis  # noqa: E402

from app.config import get_settings  # noqa: E402


async def reconcile(expected_redirects: int) -> dict:
    settings = get_settings()
    conn = await asyncpg.connect(settings.database_url)
    try:
        pg_clicks = await conn.fetchval("SELECT COALESCE(SUM(clicks), 0) FROM links") or 0
        links = await conn.fetchval("SELECT COUNT(*) FROM links")
    finally:
        await conn.close()

    r = aioredis.from_url(settings.redis_url, decode_responses=True)
    try:
        pending = await r.hgetall("clicks:pending")
        orphans = await r.keys("clicks:batch:*")
        total = int(pg_clicks) + sum(int(v) for v in pending.values())
    finally:
        await r.aclose()

    diff = total - expected_redirects
    return {
        "expected_redirects": expected_redirects,
        "postgres_clicks": int(pg_clicks),
        "pending_redis_clicks": sum(int(v) for v in pending.values()),
        "total_clicks": total,
        "difference": diff,
        "total_links": links,
        "orphaned_batch_keys": len(orphans),
        "ok": diff == 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", default="benchmarks/results.json")
    parser.add_argument("--tolerance", type=int, default=0,
                        help="allowed absolute difference (dropped connections)")
    args = parser.parse_args()

    with open(args.results) as f:
        results = json.load(f)
    # Every successful 307 (warmup included) counted a click server-side
    expected = results["total_redirects"]

    report = asyncio.run(reconcile(expected))
    report["within_tolerance"] = abs(report["difference"]) <= args.tolerance
    print(json.dumps(report, indent=2))

    out = Path(args.results).with_suffix(".verification.json")
    with open(out, "w") as f:
        json.dump(report, f, indent=2)
    print(f"Verification written to {out}")

    if not report["ok"]:
        print("\nWARNING: click counts do not match redirects exactly "
              f"(diff={report['difference']})", file=sys.stderr)
    sys.exit(0 if report["within_tolerance"] else 1)


if __name__ == "__main__":
    main()

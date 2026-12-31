"""Cross-replica concurrency checks (run against the load-balanced endpoint).

Verifies, with N concurrent requests distributed by nginx least_conn:
  1. auto-generated codes are unique (PG sequence + ON CONFLICT),
  2. concurrent creation of the same alias yields exactly one 201, rest 409.

Usage: python scripts/replica_concurrency.py [--base-url http://localhost:8080]
"""

import argparse
import asyncio
import sys

import httpx


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:8080")
    parser.add_argument("--creates", type=int, default=100)
    parser.add_argument("--alias-racers", type=int, default=32)
    args = parser.parse_args()

    failures = 0
    async with httpx.AsyncClient(
        base_url=args.base_url, timeout=10.0, limits=httpx.Limits(max_connections=200)
    ) as client:

        async def create(i: int):
            r = await client.post(
                "/api/links", json={"url": f"https://example.com/race-{i}"}
            )
            return r.status_code, r.json().get("code")

        results = await asyncio.gather(*(create(i) for i in range(args.creates)))
        statuses = [s for s, _ in results]
        codes = [c for _, c in results]
        ok = all(s == 201 for s in statuses) and len(set(codes)) == len(codes)
        print(
            f"creates: {statuses.count(201)}/{args.creates} -> 201, "
            f"{len(set(codes))} unique codes"
        )
        failures += 0 if ok else 1

        async def race_alias():
            r = await client.post(
                "/api/links", json={"url": "https://example.com/alias-race", "alias": "race-alias"}
            )
            return r.status_code

        alias_statuses = await asyncio.gather(*(race_alias() for _ in range(args.alias_racers)))
        winners = alias_statuses.count(201)
        conflicts = alias_statuses.count(409)
        ok = winners == 1 and conflicts == args.alias_racers - 1
        print(
            f"alias race: {winners} x 201, {conflicts} x 409 "
            f"(expect 1 winner, {args.alias_racers - 1} conflicts)"
        )
        failures += 0 if ok else 1

    print("PASS" if failures == 0 else "FAIL")
    return failures


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

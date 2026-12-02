#!/usr/bin/env python3
"""Open-loop HTTP load generator for the URL shortener benchmark.

- Sustains a target request rate (reads:writes ratio configurable, default 10:1).
- Reads hit GET /{code} and verify the redirect target (307 + expected Location);
  external redirects are never followed.
- Writes hit POST /api/links and verify 201 + a unique 7-char code.
- Emits per-endpoint latency percentiles and a correctness summary as JSON.
"""

import argparse
import asyncio
import json
import random
import time
from collections import Counter

import httpx


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    idx = max(0, min(len(sorted_vals) - 1, int(round(p / 100 * len(sorted_vals))) - 1))
    return sorted_vals[idx]


def summarize(latencies, ok, errors, duration_s):
    lat = sorted(latencies)
    total = ok + errors
    return {
        "count": total,
        "errors": errors,
        "rps": round(total / duration_s, 1) if duration_s else 0.0,
        "p50_ms": round(percentile(lat, 50) * 1000, 2) if lat else None,
        "p95_ms": round(percentile(lat, 95) * 1000, 2) if lat else None,
        "p99_ms": round(percentile(lat, 99) * 1000, 2) if lat else None,
        "max_ms": round(lat[-1] * 1000, 2) if lat else None,
        "success_rate_pct": round(100.0 * ok / total, 4) if total else None,
    }


class Stats:
    """Mutable counters, reset between warmup and the measured phase.

    total_redirects survives resets: every successful 307 (warmup included)
    increments a click server-side, so verification needs the lifetime count.
    """

    def __init__(self):
        self.total_redirects = 0
        self.known = []
        self.reset()

    def reset(self):
        self.read_lat = []
        self.write_lat = []
        self.read_ok = self.read_err = 0
        self.write_ok = self.write_err = 0
        self.status_counts = Counter()
        self.wrong_redirects = 0
        self.bad_codes = 0
        self.duplicate_codes = 0
        self.scheduler_lag = 0.0
        self.write_seq = 0


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--rate", type=float, default=1200, help="total requests/second")
    parser.add_argument("--duration", type=float, default=600, help="measured seconds")
    parser.add_argument("--warmup", type=float, default=10)
    parser.add_argument("--read-ratio", type=float, default=10 / 11, help="fraction of reads")
    parser.add_argument("--pool-size", type=int, default=2000, help="links pre-created for reads")
    parser.add_argument("--connections", type=int, default=128)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--out", default="benchmarks/results.json")
    args = parser.parse_args()

    limits = httpx.Limits(
        max_connections=args.connections, max_keepalive_connections=args.connections
    )
    stats = Stats()
    seen_codes = set()

    async with httpx.AsyncClient(
        limits=limits, follow_redirects=False, timeout=args.timeout
    ) as client:

        # ---------- request coroutines ----------
        async def do_read():
            code, url = random.choice(stats.known)
            t0 = time.perf_counter()
            try:
                r = await client.get(f"{args.base_url}/{code}")
                dt = time.perf_counter() - t0
                stats.status_counts[r.status_code] += 1
                if r.status_code == 307 and r.headers.get("location") == url:
                    stats.read_lat.append(dt)
                    stats.read_ok += 1
                    stats.total_redirects += 1  # lifetime: clicks were counted
                else:
                    stats.read_err += 1
                    if r.status_code == 307:
                        stats.wrong_redirects += 1
            except Exception as e:
                stats.status_counts[f"{type(e).__name__}"] += 1
                stats.read_err += 1
                stats.read_lat.append(time.perf_counter() - t0)

        async def do_write():
            stats.write_seq += 1
            url = (
                f"https://bench.example.com/create/"
                f"{time.time_ns()}-{stats.write_seq}-{random.randrange(1 << 30)}"
            )
            t0 = time.perf_counter()
            try:
                r = await client.post(f"{args.base_url}/api/links", json={"url": url})
                dt = time.perf_counter() - t0
                stats.status_counts[r.status_code] += 1
                if r.status_code == 201:
                    code = r.json().get("code", "")
                    if code in seen_codes:
                        stats.duplicate_codes += 1
                    seen_codes.add(code)
                    if len(code) != 7:
                        stats.bad_codes += 1
                    stats.write_lat.append(dt)
                    stats.write_ok += 1
                else:
                    stats.write_err += 1
                    stats.write_lat.append(dt)
            except Exception as e:
                stats.status_counts[f"{type(e).__name__}"] += 1
                stats.write_err += 1
                stats.write_lat.append(time.perf_counter() - t0)

        async def run_phase(rate, seconds):
            """Open-loop scheduler: spawn one request every 1/rate seconds."""
            interval = 1.0 / rate
            next_t = time.monotonic() + interval
            end = next_t + seconds
            tasks = set()
            while True:
                now = time.monotonic()
                if now < next_t:
                    await asyncio.sleep(next_t - now)
                else:
                    stats.scheduler_lag += now - next_t  # fell behind target rate
                if time.monotonic() >= end:
                    break
                t = asyncio.create_task(do_read() if random.random() < args.read_ratio else do_write())
                tasks.add(t)
                t.add_done_callback(tasks.discard)
                next_t += interval
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        # ---------- pre-populate redirect pool ----------
        print(f"Pre-populating {args.pool_size} links ...", flush=True)
        known = []
        sem = asyncio.Semaphore(32)
        t_start = time.perf_counter()

        async def populate(i):
            url = f"https://bench.example.com/page/{i:06d}"
            async with sem:
                t0 = time.perf_counter()
                try:
                    r = await client.post(f"{args.base_url}/api/links", json={"url": url}, timeout=10)
                    if r.status_code == 201:
                        known.append((r.json()["code"], url))
                    else:
                        print(f"  populate failed: HTTP {r.status_code}", flush=True)
                except Exception as e:
                    print(f"  populate failed: {type(e).__name__}", flush=True)

        await asyncio.gather(*(populate(i) for i in range(args.pool_size)))
        stats.known = known
        print(f"  done in {time.perf_counter() - t_start:.1f}s ({len(known)} links)", flush=True)
        if not known:
            print("FATAL: no links created; aborting", flush=True)
            raise SystemExit(1)

        # ---------- warmup (not measured) ----------
        if args.warmup > 0:
            print(f"Warmup {args.warmup:.0f}s at {args.rate:.0f} rps ...", flush=True)
            await run_phase(args.rate, args.warmup)

        # ---------- measured phase ----------
        stats.reset()
        stats.known = known
        print(f"Measuring {args.duration:.0f}s at {args.rate:.0f} rps "
              f"({args.read_ratio:.2f} reads) ...", flush=True)
        t0 = time.monotonic()
        await run_phase(args.rate, args.duration)
        wall = time.monotonic() - t0

        results = {
            "target_rps": args.rate,
            "duration_s": round(wall, 1),
            "read_ratio": args.read_ratio,
            "read": summarize(stats.read_lat, stats.read_ok, stats.read_err, wall),
            "write": summarize(stats.write_lat, stats.write_ok, stats.write_err, wall),
            "total_requests": stats.read_ok + stats.read_err + stats.write_ok + stats.write_err,
            "achieved_rps": round(
                (stats.read_ok + stats.read_err + stats.write_ok + stats.write_err) / wall, 1
            ),
            "status_counts": dict(stats.status_counts),
            "total_redirects": stats.total_redirects,
            "wrong_redirects": stats.wrong_redirects,
            "duplicate_codes": stats.duplicate_codes,
            "bad_code_lengths": stats.bad_codes,
            "scheduler_lag_s": round(stats.scheduler_lag, 2),
        }

    with open(args.out, "w") as f:
        json.dump(results, f, indent=2)
    print(json.dumps(results, indent=2))
    print(f"\nResults written to {args.out}")


if __name__ == "__main__":
    asyncio.run(main())

# Shrink: Phase 0 audit and upgrade plan

Date: 30 Nov 2026. Audited commit: `1344e54` (main). No application code was changed.

## 1. Summary

- All 14 existing tests pass (8 backend, 6 frontend). The frontend production build succeeds.
- On a 2-vCPU Linux test machine the current app **saturates at about 440-475 requests/sec**. It does not meet 1,000 RPS there.
- Redirect p95 was 3.9 ms at 100 RPS, 108 ms at 400 RPS (already over the 50 ms target) and about 2.4-2.6 s once saturated.
- Main cause: every redirect performs a durable SQLite write before responding.

## 2. Current architecture

```mermaid
flowchart LR
  B[Browser: React UI] -->|HTTPS| R[Railway]
  R --> U[One Uvicorn process: FastAPI]
  U -->|serves| S[Built frontend files]
  U -->|new connection per request| D[(SQLite file at /data)]
```

| Area | Current state |
|---|---|
| API | `POST /api/links`, `GET /api/links/{code}`, `GET /{code}` (307), `GET /health`; all in `backend/main.py` (180 lines) |
| Schema | `links(code TEXT PRIMARY KEY, url TEXT, clicks INTEGER, created_at TEXT)` |
| Codes | 6 random characters, checked with a SELECT before INSERT; custom aliases share the column |
| Concurrency | Synchronous handlers in FastAPI's thread pool; one writer at a time in SQLite |
| Frontend | React + Vite; recent links kept in `localStorage`; served by FastAPI |
| Docker | Multi-stage, non-root, health check, single Uvicorn worker |
| CI | Backend tests, frontend tests, build, Docker build |

## 3. Findings

### Performance and scaling

| # | Finding | Where | Effect |
|---|---|---|---|
| P1 | `UPDATE clicks` and commit on every redirect | `redirect()` | Reads become writes; they queue on SQLite's single writer and disk sync |
| P2 | Default rollback journal (no WAL) | `db()` | Writers block readers |
| P3 | New connection per request | `db()` | Repeated overhead |
| P4 | No cache | `redirect()` | Every lookup hits the database |
| P5 | Local database file | `DB_PATH` | Cannot safely run several replicas on separate hosts |
| P6 | Click update must succeed before the redirect is sent | `redirect()` | A locked database turns a valid redirect into HTTP 500 (seen under load) |

### Correctness, security and operations

| # | Finding | Evidence |
|---|---|---|
| C1 | Check-then-insert race on aliases (and, very rarely, random codes) gives 500 instead of 409. The primary key still prevents duplicates | Reproduced by forcing two requests to interleave: `[201, 500]`. Not hit in 600 unforced concurrent requests |
| C2 | Alias regex uses `match` with `$`, so `"abc\n"` is accepted; `"api\n"` also passes the reserved check | Reproduced (201) |
| C3 | Malformed URL `http://[bad` returns 500 | Reproduced |
| C4 | Weak URL checks: `http://:80`, `http://exa mple.com`, port `99999999` accepted | Reproduced (201) |
| C5 | No request body limit | A 20 MB body was accepted (201) |
| C6 | If `BASE_URL` is unset, short links are built from the client's `Host` header | Reproduced locally; whether Railway forwards a spoofed host or has `BASE_URL` set is unchecked |
| C7 | No rate limiting; stats endpoint is public, so anyone who knows or guesses a code can read its URL | Code review |
| C8 | `HEAD /{code}` returns 405; some link checkers use HEAD | Reproduced |
| C9 | `/health` does not check the database; no readiness endpoint, metrics or structured logs | Code review |
| C10 | Python dependencies are unpinned (lower bounds only) | `requirements.txt` |
| C11 | `npm audit`: 6 issues (2 critical, 1 high, 3 moderate) in Vite/Vitest tooling; **0 in production dependencies** | `pip-audit` found no known Python vulnerabilities |
| C12 | `.DS_Store` is committed | `git ls-files` |
| C13 | README's backup copies a live SQLite file with `cp`, which can produce an inconsistent copy | Use SQLite's backup command |

## 4. Tests

| Check | Result |
|---|---|
| Backend `pytest` (Python 3.12 and 3.13) | 8 passed, 1 deprecation warning |
| Frontend `vitest` (Node 22; CI uses 20) | 6 passed |
| `vite build` | Success, 145.69 kB JS (47.17 kB gzip) |
| Docker build | **Not run**: the audit environment could not reach Docker Hub |

Missing coverage: concurrency, migrations, body limits, malformed URLs.

## 5. Baseline benchmark

**Setup:** Linux VM, 2 vCPU Intel Xeon 2.1 GHz, 7.8 GB RAM, ext4 disk. Python 3.12, one Uvicorn 0.55 worker pinned to core 0, k6 1.4.2 pinned to core 1, both on the same machine over loopback. 100,000 seeded links, popularity skewed toward a subset, 10:1 redirect/create mix, constant arrival rate, 60 s per run, redirects not followed, status and `Location` verified. Database reset before each run. Max 1,000 virtual users.

This is **not** a measurement of Railway or of a MacBook, and 60 s runs are not a sustained-load test.

| Target RPS | Successful RPS | Avg ms | Redirect p95 ms | Create p95 ms | Overall p99 ms | Errors (of completed) | Dropped | Server CPU (1 core) | Peak RSS MB |
|---|---|---|---|---|---|---|---|---|---|
| 100 | 100 | 3.2 | 3.9 | 4.4 | 8.6 | 0% | 0 | 14% | 62 |
| 400 | 400 | 24.8 | 108 | 107 | 510 | 0% | 0 | 50% | 65 |
| 500 (run 1) | 447 | 1,798 | 2,392 | 4,446 | 4,408 | 0.011% | 3,204 | 59% | 89 |
| 500 (run 2) | 444 | 1,760 | 2,636 | 4,950 | 4,609 | 0.015% | 3,336 | 60% | 89 |
| 1,000 (run 1) | 442 | 2,240 | 2,551 | 4,637 | 4,548 | 0.015% | 33,465 | 58% | 89 |
| 1,000 (run 2) | 474 | 2,080 | 2,389 | 4,345 | 4,264 | 0.014% | 31,561 | 59% | 89 |
| 2,000 | 459 | 2,180 | 2,455 | 4,431 | 4,281 | 0.004% | 92,468 | 58% | 89 |

Cache hit rate: not applicable (no cache). Successful RPS is successes divided by 60 s; in saturated runs it includes requests that finished during k6's drain period, so it is slightly generous. Dropped iterations were never sent and are not counted as successes. Server errors matched `database is locked`. In every run, rows added equalled successful creates. k6 used under 35% of its core.

### Bottleneck diagnostics (same application code)

| Variant | Target | Successful RPS | Redirect p95 ms | Overall p99 ms | Dropped |
|---|---|---|---|---|---|
| WAL mode | 500 | 500 | 7.0 | 24 | 0 |
| WAL mode | 1,000 | 856 | 1,321 | 2,302 | 8,661 |
| Database in RAM | 500 | 500 | 1.8 | 9.5 | 0 |
| Database in RAM | 1,000 | 1,000 | 4.2 | 28 | 0 |

The server did not use a full core while saturated, and removing disk cost removed the limit at 1,000 RPS. This points to write locking and disk sync, driven by P1 and P2. The RAM variant is **not durable** and is only a diagnostic. It does not show that the upgraded system will reach the target.

## 6. Proposed architecture

```mermaid
flowchart LR
  C[Client] --> N[Nginx]
  N --> A1[FastAPI 1]
  N --> A2[FastAPI 2]
  A1 & A2 -->|cache, rate limits, click counters| R[(Redis)]
  A1 & A2 -->|cache miss, creates, stats| P[(PostgreSQL)]
  R --> W[Analytics worker]
  W -->|batched updates| P
```

Nginx also serves the built React files. Start with 2 replicas and change the count only from measurements. No sharding, read replicas, Kafka or separate ID service.

### Key design choices

- **Codes:** PostgreSQL sequence starting at 62^6, encoded with your alphabet. Every generated code is 7 characters, so it cannot collide with legacy 6-character random codes. A 7-character alias can still collide: use `INSERT ... ON CONFLICT DO NOTHING RETURNING` and take the next ID. About 3.4 trillion codes before 8 characters. Column uses `COLLATE "C"` and stays case-sensitive.
- **Predictability:** sequential codes are easy to enumerate, and the stats endpoint reveals URLs. An optional reversible scramble of the ID makes guessing less obvious; it is not security.
- **Cache:** cache-aside with TTL, short negative caching deleted after a create commits, per-process request coalescing for hot misses, short Redis timeouts, and a capped database pool when Redis is down.
- **Analytics:** `HINCRBY` per click. The worker atomically renames the hash to a batch with an ID, then applies counts and records the ID in one PostgreSQL transaction, so a retry cannot double count. With Redis AOF `everysec`, a crash can lose about 1 s of clicks. While Redis is down, redirects continue and clicks are dropped and counted in a metric.
- **Redirects:** keep 307. A 301 may be cached by browsers, reducing server load but hiding repeat clicks and making changes hard to undo. 302 is temporary but may change the request method. 307 is temporary and preserves the method; without cache headers it is normally not cached.

## 7. Roadmap

Each phase ends with tests, a changed-file list, a short report and your approval. Phases 1-5 also rerun the baseline.

| Phase | Work | Main files | Done when |
|---|---|---|---|
| 1 | PostgreSQL, asyncpg pool, Alembic, migration script; fix C1 | `backend/app/db.py`, `backend/alembic/`, `scripts/migrate_sqlite.py` | Tests pass on PostgreSQL; row counts and checksums match after migration |
| 2 | Base62 and sequence; fix C2 | `backend/app/codes.py` | Concurrent creation test has no duplicates or 500s |
| 3 | Redis cache | `backend/app/cache.py` | Hit, miss and Redis-down tests pass |
| 4 | Async handlers, lifespan, timeouts, liveness/readiness, workers | `backend/app/` | No blocking calls; graceful shutdown tested |
| 5 | Buffered analytics and worker | `backend/app/analytics.py`, `backend/worker.py` | Crash/retry test shows no double counting |
| 6 | Rate limits, proxy trust, body limit, URL checks, CORS, logs (C3-C7) | `backend/app/security.py` | 429 with `Retry-After`; abuse tests pass |
| 7 | Compose, Nginx, replicas | `compose.yaml`, `deploy/nginx.conf`, Dockerfiles | Killing one replica keeps service up |
| 8 | Prometheus, Grafana (optional profile), structured logs | `deploy/monitoring/` | Required metrics visible, low cardinality |
| 9 | Full k6 suite and tuning | `benchmarks/` | Targets met, or bottleneck and real numbers documented |
| 10 | CI: integration, security, smoke load; manual benchmark workflow | `.github/workflows/` | CI green |
| 11 | README, diagrams, deployment guide | `README.md`, `docs/` | Matches measured results |

The `backend/app/` layout is a proposal; `main.py` stays as the entry point so `uvicorn main:app` keeps working.

**Expectation:** Phase 1 alone may not raise throughput much, because redirects still write until Phase 5.

### Risks

| Risk | Handling |
|---|---|
| Existing links lost during migration | Backup first, pause writes, verify, keep the SQLite file for rollback. Links created after cutover need copying back if you roll back |
| Railway may auto-deploy `main` | All work stays on `upgrade/scalability` |
| New routes (`ready`, `metrics`) shadow existing aliases | Check live data before choosing names |
| Existing odd aliases (C2) | Preserve them; apply stricter rules to new ones only |
| 8 GB MacBook | Memory limits, monitoring off by default; load generator on the same machine will skew results, so label them |
| 30-minute soak | Adds about 164,000 links; reset the test database between runs |

### Railway cost (not activated)

Railway lists Hobby at $5/month including $5 of usage; RAM $10/GB-month, CPU $20/vCPU-month, egress $0.05/GB, volume $0.15/GB-month ([pricing](https://docs.railway.com/pricing/plans), read 30 Nov 2026). My estimate for an always-on API, worker, PostgreSQL and Redis using about 0.65 GB RAM at low traffic is roughly $7-10/month in total. Actual usage will differ. Do not run load tests against Railway without agreeing a budget.

## 8. Decisions needed before Phase 1

1. **Click counts:** recommended: stats return PostgreSQL count plus pending Redis count, so the UI stays near real-time. The alternative is a few seconds of delay, which needs a change to an existing test.
2. **Code scrambling:** recommended: plain sequential Base62 as specified, with the trade-off documented.
3. **Behaviour changes:** approve rejecting newline aliases and malformed URLs for new links, and adding `HEAD` support (without counting a click).
4. **Production data:** is a Railway volume mounted at `/data`, is `BASE_URL` set, and roughly how many links exist? Without a volume, links can be lost on redeploy; back up first.

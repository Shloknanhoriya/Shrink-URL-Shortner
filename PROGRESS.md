# Progress: URL Shortener Scalability Upgrade

## Current Status (updated 2026-12-03)

Docker stack runs (API, PostgreSQL, Redis healthy). **Worker crash was fixed** — see below. Backend unit suite green: 15/15. Integration suite green: 8/8 (real PG/Redis). Nginx restart loop fixed. Pending: load benchmark, phases 7–11.

### Verification round fixes (2026-12-03)
- `backend/app/main.py` — `create_link` now passes a native timezone-aware `datetime` to asyncpg (TIMESTAMPTZ), serialized to ISO only in the `LinkOut` response. Previously an ISO string was bound to `$2`, which asyncpg rejects with a `DataError` on every auto-coded create. Audit: no other app-path call passes strings for timestamp params (others use SQL `NOW()` or `.isoformat()` at the response boundary); `scripts/migrate_sqlite.py` had the same bug (SQLite string → timestamptz) and now parses to a tz-aware `datetime`.
- `tests/integration/conftest.py` — module-level runner `_run` was shadowed by every helper's identically-named nested coroutine, so `_run(_run)` called the nested coroutine with itself as an argument and raised `TypeError` before `asyncio.run` ever ran; every helper (`_flush`, `_recover`, `_pg_clicks`, `_pending`, `_redis_keys`, `_set_orphan_batch`, `_hincrby_pending`, `_flush_concurrently`, `_set_claim_marker`) and the autouse `clean_stack` fixture were affected. Runner renamed to `_run_async`; helpers unchanged otherwise.
- `nginx/nginx.conf` — added `zone shortener_api 64k;` to the upstream block; OSS nginx requires a shared-memory zone for `resolve` (run-time DNS) upstreams. Resolver/`least_conn`/`keepalive`/proxy settings preserved.
- Rebuilt `api` + `worker`; restarted `nginx`. Verified below.

### Unit test fixes (2026-12-02)
- `backend/app/analytics.py` — added the `-- CLAIM` / `-- RESTORE` marker comments inside the Lua scripts that `MockRedis.eval` (conftest.py) dispatches on. Lua comments are no-ops on real Redis; mock semantics already matched the scripts.
- `backend/app/main.py` — frontend dist is now resolved per request (`FRONTEND_DIST` env override, else the cached settings path) with `/` and `/assets/{path}` always registered (404 when missing). Previously the mount decision was frozen at first import, so `test_frontend_serving.py`'s temp dist was ignored and the default React build was served. Production serving unchanged (nothing else sets `FRONTEND_DIST`).

### Worker fix: exactly-once click flush (code written, needs `docker compose build worker api` + verify)
Root cause: redis-py `rename()` **raises** `ResponseError` ("no such key") on a missing key; the old code assumed it returns falsy. `MockRedis.rename` returned False, so 6/6 tests passed while the real worker crashed on an empty queue.

New protocol in `backend/app/analytics.py` (safe with concurrent flushers + crashes):
1. **CLAIM** — Lua script atomically `RENAME clicks:pending → clicks:batch:{uuid}` + sets a 120s claim marker `clicks:claim:{uuid}`. Empty queue → returns 0 (no exception). Concurrent flushers: exactly one wins.
2. **FLUSH** — single PG transaction: `INSERT INTO flushed_batches (batch_id) ON CONFLICT DO NOTHING RETURNING` (idempotency ledger; migration `002_flushed_batches`), then `executemany UPDATE links SET clicks = clicks + $1`.
3. **RESTORE** — on PG failure, Lua script atomically merges batch back into `clicks:pending` (no loss, no half-restore); if the batch was already applied (crash after commit), it is cleaned up, never re-applied; if DB unreachable, the batch key is left for recovery.
4. **RECOVER** — at worker startup, orphaned `clicks:batch:*` keys (hard crash between claim and flush) are re-flushed exactly once (ledger dedup); batches with a live claim marker are skipped (in-flight elsewhere). Prunes ledger rows older than 7 days.

Supporting changes:
- `backend/worker.py` — thin wrapper over `start/stop_analytics_worker` (loop, recovery, final flush live in analytics.py); flush errors no longer kill the loop; final flush on shutdown.
- `compose.yaml` — api sets `ANALYTICS_WORKER_ENABLED=false` (dedicated worker flushes); `restart: unless-stopped` on all services; Redis AOF enabled (`--appendonly yes`) so pending clicks survive Redis restarts.
- `backend/app/config.py` — new `analytics_worker_enabled` setting.
- `backend/app/db.py` + `backend/alembic/versions/002_flushed_batches.py` — `flushed_batches` table.
- `backend/app/main.py` — fixed `NameError` (`now` undefined) in link_stats fallback paths (now 404).
- `backend/conftest.py` — MockRedis gained eval (CLAIM/RESTORE), scan_iter, renamenx; MockConnection gained executemany + flushed_batches ledger; removed the autouse patch of `flush_pending_clicks` so regression tests hit the real implementation.
- `backend/test_analytics.py` — 7 unit regression tests (empty queue, apply+cleanup, restore on failure, no re-apply after apply, concurrent claim, orphan recovery ×2, in-flight skip).
- `tests/integration/` — real PostgreSQL/Redis suite (own conftest, no mocks): E2E click counting, **empty-queue flush on real Redis**, 4 concurrent flushers exactly-once, orphan recovery, live-marker skip, alias/validation/404, HEAD. Run: `pytest tests/integration -v` with stack up.
- `benchmarks/loadgen.py` — open-loop generator (10:1 ratio, verifies 307 target + unique codes, never follows redirects); `benchmarks/verify_counts.py` — reconciles redirects vs PG+pending click totals.

## Completed Phases (Phases 1-6)

### Phase 1: PostgreSQL + Async Connection Pool (✅ Done)
- `backend/app/config.py` - pydantic-settings configuration
- `backend/app/db.py` - asyncpg connection pool with lifespan management
- `backend/alembic/` - Migration setup with initial schema (sequence starts at 62^6)
- `scripts/migrate_sqlite.py` - SQLite to PostgreSQL migration script

### Phase 2: Base62 Sequential Codes (✅ Done)
- `backend/app/codes.py` - Sequential IDs from PostgreSQL sequence
- 7-character codes (no collision with legacy 6-char random codes)
- `INSERT ... ON CONFLICT DO NOTHING RETURNING` for concurrency safety

### Phase 3: Redis Cache (✅ Done)
- `backend/app/cache.py` - Cache-aside pattern with:
  - Request coalescing for cache misses (per-process locks)
  - Negative caching (30s TTL)
  - TTL-based expiration (5min default)

### Phase 4: Async Handlers + Lifespan (✅ Done)
- All handlers async, no blocking calls
- FastAPI lifespan for startup/shutdown
- Proper connection pool management

### Phase 5: Buffered Analytics + Worker (✅ Done)
- `backend/app/analytics.py` - Buffered click counters in Redis hash
- Atomic batch flush with `RENAME` to prevent double counting
- `backend/worker.py` - Background worker process (separate container)
- Near-real-time stats (PostgreSQL + pending Redis counts)

### Phase 6: Security (✅ Done)
- `backend/app/security.py` - Rate limiting (sliding window), URL validation, body limits
- Strict URL validation (newlines, ports, regex)
- Body size limit middleware (1MB default)
- HEAD support for redirects (no click counting)

## Test Results
```
backend unit: 15/15 passed (6 main + 7 analytics + 2 frontend-serving)
frontend: 6/6 passed (vitest)
frontend build: Success (145.69 kB JS, 47.12 kB gzip)
integration (real PG/Redis): 8/8 passed (2026-12-03)
```

## Docker Status (verified 2026-12-03)
- All 7 services running: postgres/redis/api healthy; worker, nginx, prometheus, grafana up
- Worker/api rebuilt; nginx recreated with the `zone` fix — no restart loop (stable 6+ min, serving proxy traffic)
- Live E2E via nginx :8080: POST /api/links 201 (native-datetime write OK, ISO in response), GET stats OK, redirect 307, worker flushed the click to PG

## Unverified (Require Real Infrastructure)
- [x] Worker runs stably with empty queue and flushes under traffic (verified 2026-12-03)
- [x] Real PostgreSQL/Redis integration tests (`pytest tests/integration -v`) — 8/8
- [ ] 1,000 RPS sustained benchmark (benchmarks/loadgen.py, 10 min, 10:1 read/write)
- [ ] Redirect p95 < 50ms, Create p95 < 150ms
- [ ] 99.9% success rate under load
- [ ] Click-count reconciliation after load (benchmarks/verify_counts.py)
- [ ] Kill-replica HA test (Phase 7)
- [ ] Prometheus metrics / structured logging (Phase 8)

## Remaining Phases
| Phase | Work | Status |
|-------|------|--------|
| 7 | Compose, Nginx, replicas - kill replica test | ⏳ |
| 8 | Prometheus, Grafana, structured logs | ⏳ |
| 9 | Full load suite (benchmarks/loadgen.py) and tuning | ⏳ |
| 10 | CI: integration, security, smoke load | ⏳ |
| 11 | README, diagrams, deployment guide | ⏳ |

## Exact Next Steps
1. `docker compose build worker api && docker compose up -d`
2. Watch worker logs 60s+ with empty queue — must stay up (was crash-looping)
3. `pytest tests/integration -v` (real PG/Redis)
4. `pytest backend` — wait: unit tests run from backend dir: `cd backend && python -m pytest -q`
5. Add rate-limit env for benchmarks (RATE_LIMIT_RPS) before load testing
6. Run benchmark: `python benchmarks/loadgen.py --rate 1200 --duration 600`
7. If < 1,000 RPS or p95 misses, tune (pool sizes, indexes, worker count)
8. Phase 7: nginx + api replicas + kill-replica failover test
9. Phase 8: prometheus-client metrics middleware + Prometheus/Grafana compose services
10. Phase 10: CI workflows; Phase 11: docs

## Modified Files (All Saved)
- `backend/requirements.txt` - asyncpg, alembic, redis, pydantic-settings, python-multipart
- `backend/main.py` - delegates to app.main
- `backend/app/config.py` (new)
- `backend/app/db.py` (new)
- `backend/app/codes.py` (new)
- `backend/app/cache.py` (new)
- `backend/app/analytics.py` (new)
- `backend/app/security.py` (new)
- `backend/app/main.py` (new)
- `backend/app/__init__.py` (new)
- `backend/worker.py` (new)
- `backend/conftest.py` (new)
- `backend/test_main.py` - expects 7-char codes
- `backend/alembic.ini` (new)
- `backend/alembic/env.py` (new)
- `backend/alembic/versions/001_initial_schema.py` (new)
- `scripts/migrate_sqlite.py` (new)
- `Dockerfile` (updated)
- `Dockerfile.worker` (new)
- `compose.yaml` (new)
- `PROGRESS.md` (this file)
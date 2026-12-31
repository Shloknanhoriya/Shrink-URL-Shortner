# Progress: URL Shortener Scalability Upgrade

## Current Status (updated 2026-12-03)

Phases 1–8 done. Phase 9: k6 script + 50 RPS smoke ✅; 1200 RPS × 600s diagnosed (19424× 5xx, all "no live upstreams" after max_fails=2 exclusions under saturation) and **tuning round 1 implemented** (see below) — unit 16/16, integration 8/8, waiting on manual benchmark re-runs. Pending: rebuild + benchmark verification, kill/recovery run, phases 10–11.

## Phase 9 tuning round 1 (2026-12-03) — implemented, benchmark verification pending

| # | Change | File(s) | Rollback |
|---|--------|---------|----------|
| 1 | Upstream exclusion `max_fails=2 fail_timeout=5s` → **`max_fails=5 fail_timeout=2s`**. A dead replica is still detected fast (connect errors count immediately); a slow-but-saturated replica is no longer excluded after 2 read timeouts, and an excluded one returns after 2s not 5s — removes the cascading "no live upstreams" blackout. DNS `resolve`, `least_conn`, `keepalive 64` untouched | `nginx/nginx.conf` | restore old params + `docker compose restart nginx` |
| 2 | Bounded failover: `proxy_next_upstream_tries 2` + `proxy_next_upstream_timeout 8s`. 8s must exceed the 5s read timeout or a timed-out GET could never fail over once; it caps the worst case below k6's 10s client timeout (was unlimited). **POSTs are never retried** — nginx only re-passes an already-sent non-idempotent request with the explicit `non_idempotent` option, deliberately absent | `nginx/nginx.conf` | delete the two directives + restart nginx |
| 3 | **hiredis** C parser for redis-py (auto-detected at import; no code change). Installed in `.venv`; `redis.utils.HIREDIS_AVAILABLE` verified True | `backend/requirements.txt` | remove line |
| 4 | **Access log toggle**: uvicorn per-request access log (one synchronous stderr write per request on the event loop) off in compose via `ACCESS_LOG: "0"`; Dockerfile CMD maps it to `--no-access-log`. Nginx still logs every request (status + upstream time); `uvicorn.error` and `/metrics` unaffected | `Dockerfile`, `compose.yaml` | `ACCESS_LOG: "1"` in compose |
| 5 | **Rate limiter**: 4-command pipeline (zrem+zcard+zadd+expire) → **one atomic EVALSHA** sliding-window Lua script (marker `-- RATE-LIMIT`, EVALSHA-cached). Fixes: (a) count-then-add race under-counted concurrent requests; (b) `str(now)` member collisions same-microsecond under-counted; (c) rejected requests are no longer recorded, so a 429 storm can't grow the zset unboundedly and the client gets exactly `limit` accepts/s. Fail-open on Redis error, 429 headers preserved | `backend/app/security.py`, `backend/conftest.py` (MockRedis `eval` branch + `register_script`) | `git checkout` both files |
| 6 | **Diagnostics** (observe-only, negligible cost): `event_loop_lag_seconds` gauge (worst drift of a 1s sleep, per API process), `db_pool_acquire_seconds` histogram (pool wait — saturation detector), `redis_op_seconds` histogram (labels `get/setex/exists/delete/hincrby/hget`), hiredis detection logged at Redis init | `backend/app/main.py`, `backend/app/db.py`, `backend/app/cache.py` | none needed |

Rate limiter verified on real Redis (limit=3): 3 allowed (remaining 3/2/1) → 10×429 with zset staying at 3 members → after 1.1s window drained (remaining=3). nginx `-t` ok; note: single-file bind mounts keep the old inode after an edit — `docker compose restart nginx` re-resolves.

**Required before benchmarking (running api/worker containers still run the old code):**
```bash
docker compose build api worker && docker compose up -d
docker compose logs api 2>&1 | grep -m2 hiredis   # expect "Redis hiredis parser enabled"
docker compose logs api 2>&1 | grep -m1 "hiredis is not installed" && echo "REBUILD DIDN'T PICK UP requirements"
```
Metric additions are auto-scraped by the existing Prometheus job; no dashboard changes.

## Phase 9: Load benchmarking with k6 (⏳ script + smoke done, full runs pending)

- **`benchmarks/scalable.js` (new)** — k6 `constant-arrival-rate` generator (open-loop, iterations are *dropped* when no VU is free — never queued, so no catch-up bursts and no cumulative scheduler lag like the Python generator at 500 RPS). Reuses the proven `benchmarks/baseline/baseline.js` patterns: per-iteration 307+exact-`Location` verification, `redirects: 0` (never follows external redirects), skewed popularity (`rand^3`), Trends/Rate/Counters, JSON `handleSummary`.
- Config (env): `RATE` (300), `DURATION` (`60s`), `BASE_URL` (`http://localhost:8080` = nginx), `POOL_SIZE` (500 links pre-created in `setup()` via `http.batch`, unique per-run URL token → repeated runs don't collide), `PREALLOCATED_VUS` (200), `MAX_VUS` (1000), `TIMEOUT` (10s), `CREATE_MODULUS` (11), optional `CODES` (SharedArray JSON file for very large pools), `OUT` (compact results JSON), `RAW_OUT` (full raw k6 JSON).
- Mix: exactly 10:1 redirect:create (`iterationInTest % 11 === 10`); create verifies 201 + 7-char code; redirect verifies 307 + exact Location.
- Thresholds (k6 exits non-zero on breach): `redirect_ms p(95)<50`, `create_ms p(95)<150`, `success rate>0.999`, `dropped_iterations count==0`, `correctness_failures_total count==0` (wrong Location / non-7-char / intra-VU duplicate code).
- **Duplicate codes across VUs**: k6 VUs share no memory → per-VU `Set` catches intra-VU duplicates; global uniqueness verified post-run (codes come from one PG sequence): `SELECT code, COUNT(*) FROM links GROUP BY code HAVING COUNT(*) > 1;` (expect 0 rows).
- **Analytics reconciliation across VUs** — self-contained per run (immune to DB history from earlier loadgen runs): setup does creates only, so every 307 = one click on a pool link. After the worker flushes (~5s): `pg_clicks` for the run's token + Redis `clicks:pending` for those codes == `total_redirects` in the `OUT` JSON; `pool_links` == `POOL_SIZE`; `benchmarks/verify_counts.py --results <OUT>` also works (reads `total_redirects`) when the DB click history is empty or zeroed.
- **Smoke test (50 RPS × 10s via nginx :8080)** — ✅ all thresholds passed, k6 exit 0: 501 iterations (456 redirects + 45 creates), 0 dropped, 0 errors, success 100%, redirect p95 **5.98ms**, create p95 **9.97ms**, 0 correctness failures. Results: `benchmarks/smoke_k6.json` (+ raw `smoke_k6.raw.json`).
- Python generator retained untouched (`benchmarks/loadgen.py` + existing `normal_300/500.json`, `killtest.json` results).

### Exact commands (run from repo root, stack up, `RATE_LIMIT_RPS=100000` as in compose.yaml)
```bash
# 300 RPS × 75s
RATE=300 DURATION=75s BASE_URL=http://localhost:8080 POOL_SIZE=500 \
  PREALLOCATED_VUS=100 MAX_VUS=500 \
  OUT=benchmarks/k6_300.json RAW_OUT=benchmarks/k6_300.raw.json k6 run benchmarks/scalable.js

# 500 RPS × 60s
RATE=500 DURATION=60s BASE_URL=http://localhost:8080 POOL_SIZE=500 \
  PREALLOCATED_VUS=200 MAX_VUS=1000 \
  OUT=benchmarks/k6_500.json RAW_OUT=benchmarks/k6_500.raw.json k6 run benchmarks/scalable.js

# 1000 RPS × 60s
RATE=1000 DURATION=60s BASE_URL=http://localhost:8080 POOL_SIZE=1000 \
  PREALLOCATED_VUS=200 MAX_VUS=1000 \
  OUT=benchmarks/k6_1000.json RAW_OUT=benchmarks/k6_1000.raw.json k6 run benchmarks/scalable.js

# 1200 RPS × 60s (the failed Python-loadgen profile, k6 open-loop)
RATE=1200 DURATION=60s BASE_URL=http://localhost:8080 POOL_SIZE=1000 \
  PREALLOCATED_VUS=200 MAX_VUS=1200 \
  OUT=benchmarks/k6_1200.json RAW_OUT=benchmarks/k6_1200.raw.json k6 run benchmarks/scalable.js
```
VU sizing: VU demand ≈ RATE × avg iteration latency (smoke: ~20 VUs handled 50 RPS at ~1 VU; at 1000 RPS expect ~20–50 steady-state, spikes need headroom → `PREALLOCATED_VUS=200/MAX_VUS=1000`). If `dropped_iterations > 0` while VUs < maxVUs, the backend is the bottleneck (latency grew); if maxVUs is hit, raise `MAX_VUS`. After each run (worker flushes ~5s):
```bash
TOK=$(docker compose exec -T postgres psql -U postgres -tA -d shortener -c \
  "SELECT substring(url from '^https://bench.example.com/page/([^/]+)/') FROM links \
   WHERE url LIKE 'https://bench.example.com/page/%' ORDER BY created_at DESC LIMIT 1")
docker compose exec -T postgres psql -U postgres -d shortener -c \
  "SELECT COUNT(*) AS pool_links, COALESCE(SUM(clicks),0) AS pg_clicks FROM links \
   WHERE url LIKE 'https://bench.example.com/page/$TOK/%'"
docker compose exec -T redis redis-cli HGETALL clicks:pending   # add pending counts for pool codes
docker compose exec -T postgres psql -U postgres -d shortener -c \
  "SELECT code, COUNT(*) FROM links GROUP BY code HAVING COUNT(*) > 1;"  # expect 0 rows
# compare pg_clicks + pending == total_redirects in benchmarks/k6_*.json
```

## Phase 7: Horizontal scaling (✅ Done, one verification pending)

- `compose.yaml` — api `deploy.replicas: 2` + 384M memory limit each; **api host port removed** (would collide with 2 replicas; nginx+prometheus use the Docker network). Dev direct access: `docker compose -f compose.yaml -f compose.dev.yaml up -d --scale api=1` (`compose.dev.yaml`, not auto-loaded).
- `backend/app/db.py` — `init_db` DDL wrapped in `pg_advisory_lock(724001)` (session-scoped, released by connection return/crash), so replicas starting concurrently cannot race `CREATE TABLE/SEQUENCE`.
- `backend/app/analytics.py` — worker loop now runs a **periodic recovery sweep** (`analytics_recovery_interval_seconds`, default 60s). Previously orphaned batches (flusher died mid-flight, claim marker expired after 120s) were only recovered at worker startup — a long-lived worker would leave them pending forever. Expired claims are now self-healed at runtime. Regression test: `test_worker_loop_recovers_expired_claim_at_runtime`.

### Analytics correctness review (2026-12-03) — all five risks checked
| Risk | Mechanism | Status |
|------|-----------|--------|
| Concurrent flushers | Atomic Lua claim (one winner), ledger `INSERT ... ON CONFLICT DO NOTHING RETURNING` serializes appliers (uncommitted PK blocks racers) | ✅ unit+integration tests |
| Ambiguous DB commits | `_recover_failed_batch` re-checks the ledger: applied → cleanup only, never re-apply; unknown → leave for recovery | ✅ unit test |
| Lost clicks | RESTORE Lua merges batch back atomically; DB-unreachable batches left in Redis (AOF); startup + periodic recovery | ✅ tests + fixed gap above |
| Double counting | `flushed_batches` unique ledger; duplicate orphan reappears → skip | ✅ unit+integration tests |
| Expired claims | Periodic sweep (was startup-only) | ✅ fixed + regression test |

### Verified live (2 replicas, least_conn)
- 40 concurrent requests via :8080 landed on both replicas (per-container access logs).
- `scripts/replica_concurrency.py`: **100/100 concurrent creates → 201, 100 unique codes** (PG sequence); **alias race 32 concurrent → exactly 1×201 + 31×409**.
- Unit 16/16, integration 8/8 (real PG/Redis) after changes.

### Pending verification (permission mode blocked the shell command — run manually)
```
.venv/bin/python benchmarks/loadgen.py --base-url http://localhost:8080 --rate 300 \
  --duration 75 --warmup 10 --pool-size 100 --connections 64 \
  --out benchmarks/killtest.json > /tmp/killtest.log 2>&1 & LGPID=$!
sleep 40 && docker kill url-shortener-api-1 && sleep 25 && docker start url-shortener-api-1
wait $LGPID; tail -8 /tmp/killtest.log
```
Expected: read failures only during the ~5–10s nginx failover window (max_fails=2/fail_timeout=5s); `up{job="shortener-api"}` back to 2 targets ≤10s after restart (resolver valid=5s).

## Phase 8: Monitoring (✅ Done)

- **Fixed broken SD**: prometheus.yml relabeled on `__meta_docker_container_private_ip`, which Docker SD never sets → targets were `:8000` (connection refused, both DOWN). Correct label is `__meta_docker_network_ip`; instance label normalized (leading `/` stripped). Result: `up{job="shortener-api"}` = **1 for both `url-shortener-api-1` and `-2`** (direct per-replica scrapes, 5s interval).
- Removed the `shortener-nginx` job — it scraped nginx:80/metrics, which just re-proxies the API's metrics under an nginx job label (misleading duplicates). Nginx connection stats would need the nginx-prometheus-exporter sidecar (remaining work, optional).
- Instrumentation added (all low-cardinality, no raw-path labels): `cache_hits_total`/`cache_misses_total` (cache.py), `analytics_flush_batches_total`/`analytics_flush_errors_total`/`analytics_flush_restores_total` + `analytics_batch_codes` histogram (analytics.py), `db_pool_size`/`db_pool_idle` + `analytics_pending_clicks` gauges set at scrape time (main.py /metrics). `_route_path` now folds unmatched routes into `"unmatched"` instead of the raw path (cardinality fix).
- Verified in Prometheus: all new metrics present, 2 series each (one per replica).
- Grafana 11.4: `/api/health` ok; Prometheus datasource provisioned; panel-style query via `/api/ds/query` returns live data (`rate(http_requests_total)` by path). Dashboard extended with Cache hit rate, Analytics flush/pending, DB pool per replica, redirects/creates panels (bind-mounted, provisioned).
- Prometheus config is bind-mounted → `docker compose restart prometheus` after edits.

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
backend unit: 16/16 passed (6 main + 8 analytics + 2 frontend-serving)
frontend: 6/6 passed (vitest)
frontend build: Success (145.69 kB JS, 47.12 kB gzip)
integration (real PG/Redis): 8/8 passed (2026-12-03, post-Phase-7/8 changes)
```

## Docker Status (verified 2026-12-03)
- All 7 services running: postgres/redis/api healthy; worker, nginx, prometheus, grafana up
- Worker/api rebuilt; nginx recreated with the `zone` fix — no restart loop (stable 6+ min, serving proxy traffic)
- Live E2E via nginx :8080: POST /api/links 201 (native-datetime write OK, ISO in response), GET stats OK, redirect 307, worker flushed the click to PG

## Unverified (Require Real Infrastructure)
- [x] Worker runs stably with empty queue and flushes under traffic (verified 2026-12-03)
- [x] Real PostgreSQL/Redis integration tests (`pytest tests/integration -v`) — 8/8
- [ ] 1,000 RPS sustained benchmark (k6 `benchmarks/scalable.js`, command above; Python loadgen also available)
- [ ] Redirect p95 < 50ms, Create p95 < 150ms
- [ ] 99.9% success rate under load
- [ ] Click-count reconciliation after load (benchmarks/verify_counts.py)
- [ ] Kill-replica HA test (Phase 7)
- [ ] Prometheus metrics / structured logging (Phase 8)

## Remaining Phases
| Phase | Work | Status |
|-------|------|--------|
| 7 | Compose, Nginx, replicas - kill replica test | ✅ (kill/recovery run pending, command above) |
| 8 | Prometheus, Grafana, structured logs | ✅ (nginx exporter optional) |
| 9 | Full load suite (k6 `benchmarks/scalable.js`; Python loadgen retained) and tuning | ⏳ script + smoke ✅, tuning round 1 ✅ (above), 300–1200 runs pending |
| 10 | CI: integration, security, smoke load | ⏳ |
| 11 | README, diagrams, deployment guide | ⏳ |

## Modified Files (Phase 7/8)
- `compose.yaml` - api replicas: 2, 384M limit, no host port
- `compose.dev.yaml` (new) - opt-in single-replica host port
- `backend/app/db.py` - advisory-locked init_db
- `backend/app/config.py` - analytics_recovery_interval_seconds
- `backend/app/analytics.py` - periodic recovery sweep, flush metrics
- `backend/app/cache.py` - cache hit/miss counters
- `backend/app/main.py` - pool/pending gauges, unmatched-route label fix
- `backend/test_analytics.py` - runtime-recovery regression test
- `scripts/replica_concurrency.py` (new) - cross-replica duplicate/alias checks
- `monitoring/prometheus.yml` - fixed Docker SD label, dropped nginx job
- `monitoring/grafana/dashboards/shortener.json` - 4 new panels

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
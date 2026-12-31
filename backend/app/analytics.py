"""Buffered click analytics with batched, exactly-once database writes.

Protocol (safe with concurrent flushers and across crashes):

1. CLAIM   - a Lua script atomically RENAMEs ``clicks:pending`` to a unique
   ``clicks:batch:{id}`` key and sets a short-lived claim marker. With an
   empty queue the script returns 0 (no error - a bare RENAME raises
   "no such key" and used to crash the worker).
2. FLUSH   - the batch is applied to PostgreSQL inside one transaction, after
   inserting the batch id into ``flushed_batches`` with ON CONFLICT DO
   NOTHING. If that row already exists the batch was applied before (crash
   between commit and cleanup, or concurrent recovery) and is skipped.
3. RESTORE - if the flush fails before being applied, a Lua script atomically
   merges every entry back into ``clicks:pending`` and deletes the batch, so
   no click is lost and nothing is half-restored.
4. RECOVER - batch keys orphaned by a hard crash (claim without flush) are
   re-flushed at worker startup. Batches whose claim marker is still live are
   in-flight elsewhere and skipped; the flushed_batches unique constraint
   makes concurrent recovery of the same orphan exactly-once.
"""

import asyncio
import logging
import time
import uuid
from typing import Optional

import redis.asyncio as redis
import asyncpg
from prometheus_client import Counter, Histogram

from app import cache
from app.config import get_settings
from app.db import get_pool

logger = logging.getLogger(__name__)

PENDING_KEY = "clicks:pending"
BATCH_PREFIX = "clicks:batch:"
CLAIM_PREFIX = "clicks:claim:"
CLAIM_TTL_SECONDS = 120

FLUSH_BATCHES = Counter(
    "analytics_flush_batches_total", "Click batches applied to PostgreSQL"
)
FLUSH_ERRORS = Counter(
    "analytics_flush_errors_total", "Batch flush failures (restored or left for recovery)"
)
FLUSH_RESTORES = Counter(
    "analytics_flush_restores_total", "Failed batches restored to the pending queue"
)
BATCH_SIZE = Histogram(
    "analytics_batch_codes",
    "Distinct short codes per applied batch",
    buckets=(1, 2, 5, 10, 25, 50, 100, 250, 500, 1000),
)

_worker_task: Optional[asyncio.Task] = None
_shutdown = asyncio.Event()

# CLAIM: atomically move the pending hash to a unique batch key and set a
# short-lived claim marker so recovery can tell in-flight batches from orphans.
_CLAIM_SCRIPT = """
-- CLAIM: atomically move the pending hash to a unique batch key and set a
-- short-lived claim marker so recovery can tell in-flight batches from orphans.
if redis.call('EXISTS', KEYS[1]) == 1 then
  redis.call('RENAME', KEYS[1], KEYS[2])
  redis.call('SET', KEYS[3], '1', 'EX', ARGV[1])
  return 1
else
  return 0
end
"""

# RESTORE: atomically merge every batch entry back into the pending hash and
# delete the batch key plus its claim marker. All-or-nothing in Redis.
_RESTORE_SCRIPT = """
-- RESTORE: atomically merge every batch entry back into the pending hash and
-- delete the batch key plus its claim marker. All-or-nothing in Redis.
local entries = redis.call('HGETALL', KEYS[1])
for i = 1, #entries, 2 do
  redis.call('HINCRBY', KEYS[2], entries[i], entries[i + 1])
end
redis.call('DEL', KEYS[1], KEYS[3])
return #entries / 2
"""


def _batch_key(batch_id: str) -> str:
    return f"{BATCH_PREFIX}{batch_id}"


def _marker_key(batch_id: str) -> str:
    return f"{CLAIM_PREFIX}{batch_id}"


async def claim_pending(redis_client: redis.Redis) -> Optional[str]:
    """Atomically claim the pending click hash.

    Returns the claimed batch key, or None when the queue is empty. Safe with
    concurrent flushers: Redis executes the script atomically, so exactly one
    caller can claim a given set of pending clicks.
    """
    batch_id = uuid.uuid4().hex
    batch_key = _batch_key(batch_id)
    claimed = await redis_client.eval(
        _CLAIM_SCRIPT, 3, PENDING_KEY, batch_key, _marker_key(batch_id), CLAIM_TTL_SECONDS
    )
    return batch_key if claimed else None


async def _restore_batch(redis_client: redis.Redis, batch_key: str, marker_key: str) -> None:
    """Return a claimed batch to the pending hash atomically."""
    try:
        # Re-check existence: another recovery may have handled it already.
        if await redis_client.exists(batch_key):
            await redis_client.eval(_RESTORE_SCRIPT, 3, batch_key, PENDING_KEY, marker_key)
            FLUSH_RESTORES.inc()
    except Exception:
        # Leave the batch key in place - startup recovery will re-process it.
        logger.exception("Could not restore batch %s; leaving it for recovery", batch_key)


async def _recover_failed_batch(
    redis_client: redis.Redis,
    pg_pool: asyncpg.Pool,
    batch_key: str,
    marker_key: str,
    batch_id: str,
) -> None:
    """Decide what to do with a batch whose flush failed.

    - Applied (commit succeeded, cleanup failed): clean up, never re-apply.
    - Not applied: restore counts to pending so nothing is lost.
    - Unknown (database unreachable): leave the batch key for startup recovery,
      which deduplicates via flushed_batches.
    """
    try:
        async with pg_pool.acquire() as conn:
            applied = await conn.fetchval(
                "SELECT 1 FROM flushed_batches WHERE batch_id = $1", batch_id
            )
    except Exception:
        logger.warning("Could not verify batch %s; leaving it for recovery", batch_id)
        return

    if applied:
        try:
            await redis_client.delete(batch_key, marker_key)
        except Exception:
            logger.exception("Could not clean up applied batch %s", batch_id)
    else:
        await _restore_batch(redis_client, batch_key, marker_key)


async def _flush_batch(redis_client: redis.Redis, pg_pool: asyncpg.Pool, batch_key: str) -> int:
    """Apply one claimed batch to PostgreSQL exactly once.

    Returns the number of distinct codes updated (0 if the batch was empty or
    had already been applied).
    """
    batch_id = batch_key[len(BATCH_PREFIX):]
    marker_key = _marker_key(batch_id)

    try:
        clicks = await redis_client.hgetall(batch_key)
        if not clicks:
            await redis_client.delete(batch_key, marker_key)
            return 0

        async with pg_pool.acquire() as conn:
            async with conn.transaction():
                # Idempotency marker: if this batch was already applied, skip it.
                # The unique constraint also serializes concurrent recoveries of
                # the same batch.
                inserted = await conn.fetchval(
                    "INSERT INTO flushed_batches (batch_id) VALUES ($1) "
                    "ON CONFLICT (batch_id) DO NOTHING RETURNING batch_id",
                    batch_id,
                )
                if inserted is None:
                    await redis_client.delete(batch_key, marker_key)
                    return 0

                await conn.executemany(
                    "UPDATE links SET clicks = clicks + $1 WHERE code = $2",
                    [(int(count), code) for code, count in clicks.items()],
                )

        await redis_client.delete(batch_key, marker_key)
        FLUSH_BATCHES.inc()
        BATCH_SIZE.observe(len(clicks))
        logger.info("Flushed %d click updates (batch %s)", len(clicks), batch_id)
        return len(clicks)

    except Exception:
        FLUSH_ERRORS.inc()
        logger.exception("Failed to flush batch %s", batch_key)
        await _recover_failed_batch(redis_client, pg_pool, batch_key, marker_key, batch_id)
        return 0


async def flush_pending_clicks(redis_client: redis.Redis, pg_pool: asyncpg.Pool) -> int:
    """Claim and flush pending clicks to PostgreSQL.

    Returns the number of distinct codes updated. Safe to run from multiple
    processes concurrently, and with an empty queue (returns 0, no error).
    """
    batch_key = await claim_pending(redis_client)
    if batch_key is None:
        return 0
    return await _flush_batch(redis_client, pg_pool, batch_key)


async def recover_orphaned_batches(redis_client: redis.Redis, pg_pool: asyncpg.Pool) -> int:
    """Re-flush batch keys orphaned by a crash between claim and cleanup.

    Batches whose claim marker is still live are in-flight in another process
    and skipped. Concurrent recovery of the same orphan is safe: the
    flushed_batches unique constraint makes application exactly-once.
    Also prunes old batch ids from flushed_batches.
    """
    try:
        batch_keys = [key async for key in redis_client.scan_iter(match=f"{BATCH_PREFIX}*")]
    except Exception:
        logger.exception("Orphaned batch scan failed")
        return 0

    total = 0
    for batch_key in batch_keys:
        batch_id = batch_key[len(BATCH_PREFIX):]
        try:
            if await redis_client.exists(_marker_key(batch_id)):
                continue  # claim marker live -> in-flight elsewhere
        except Exception:
            logger.exception("Marker check failed for %s", batch_key)
            continue
        total += await _flush_batch(redis_client, pg_pool, batch_key)

    try:
        async with pg_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM flushed_batches WHERE created_at < NOW() - INTERVAL '7 days'"
            )
    except Exception:
        logger.exception("flushed_batches pruning failed")

    return total


async def analytics_worker(redis_client: redis.Redis, pg_pool: asyncpg.Pool) -> None:
    """Background worker that periodically flushes pending clicks to PostgreSQL."""
    settings = get_settings()
    recovery_every = max(
        settings.analytics_recovery_interval_seconds,
        settings.analytics_flush_interval_seconds,
    )
    last_recovery = time.monotonic()

    try:
        while not _shutdown.is_set():
            try:
                await asyncio.wait_for(
                    _shutdown.wait(),
                    timeout=settings.analytics_flush_interval_seconds,
                )
            except asyncio.TimeoutError:
                pass  # Normal - time to flush

            if _shutdown.is_set():
                break

            # A failed flush cycle must never kill the worker loop.
            try:
                await flush_pending_clicks(redis_client, pg_pool)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Analytics flush cycle failed")

            # Periodic sweep: a flusher that died mid-flight leaves an orphaned
            # batch whose claim marker expires after CLAIM_TTL_SECONDS. Startup
            # recovery alone would leave those clicks pending until the next
            # restart; sweep instead so a long-lived worker self-heals.
            if time.monotonic() - last_recovery >= recovery_every:
                last_recovery = time.monotonic()
                try:
                    await recover_orphaned_batches(redis_client, pg_pool)
                except Exception:
                    logger.exception("Periodic batch recovery failed")
    finally:
        # Best-effort final flush so shutdown does not delay pending counts.
        try:
            await flush_pending_clicks(redis_client, pg_pool)
        except Exception:
            logger.exception("Final analytics flush failed")


async def start_analytics_worker() -> None:
    """Start the in-process analytics worker unless disabled by configuration."""
    global _worker_task

    if not get_settings().analytics_worker_enabled:
        logger.info("In-process analytics worker disabled by configuration")
        return

    if _worker_task is not None and not _worker_task.done():
        return

    _shutdown.clear()
    redis_client = cache.get_redis()
    pg_pool = get_pool()

    try:
        recovered = await recover_orphaned_batches(redis_client, pg_pool)
        if recovered:
            logger.info("Recovered %d orphaned click batches", recovered)
    except Exception:
        logger.exception("Batch recovery at startup failed")

    _worker_task = asyncio.create_task(analytics_worker(redis_client, pg_pool))


async def stop_analytics_worker() -> None:
    """Stop the analytics worker and flush remaining clicks."""
    global _worker_task
    _shutdown.set()
    if _worker_task:
        try:
            await asyncio.wait_for(_worker_task, timeout=10)
        except asyncio.TimeoutError:
            _worker_task.cancel()
        _worker_task = None


async def get_total_clicks(code: str) -> int:
    """Get total clicks (PostgreSQL + pending Redis) for a code."""
    pg_pool = get_pool()
    async with pg_pool.acquire() as conn:
        pg_clicks = await conn.fetchval(
            "SELECT clicks FROM links WHERE code = $1", code
        ) or 0

    try:
        pending = await cache.get_redis().hget(PENDING_KEY, code)
    except Exception:
        pending = None

    return int(pg_clicks) + (int(pending) if pending else 0)

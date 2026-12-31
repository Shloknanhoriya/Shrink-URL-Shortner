"""Regression tests for the atomic click-analytics flush.

These exercise the real flush protocol against the in-memory Redis/PG mocks:
- empty queue must be a clean no-op (a bare RENAME used to crash the worker)
- counts must never be lost (restore on failure) nor double-counted
  (flushed_batches ledger) nor raced (atomic claim with concurrent flushers)
"""

import asyncio

from app.analytics import (
    PENDING_KEY,
    _batch_key,
    _flush_batch,
    _marker_key,
    flush_pending_clicks,
    recover_orphaned_batches,
)


def _make_link(pool, code):
    pool.conn.links[code] = {
        "url": "https://example.com",
        "clicks": 0,
        "created_at": "2024-01-01T00:00:00",
    }


def _add_clicks(redis, code, n):
    return redis.hincrby(PENDING_KEY, code, n)


def _leftover_batch_keys(redis):
    return [
        k for k in list(redis.hashes) + list(redis.data)
        if k.startswith("clicks:batch:") or k.startswith("clicks:claim:")
    ]


def test_flush_empty_queue_is_noop(mock_redis, mock_pool):
    """Regression: flushing an empty queue must return 0 without raising.

    The old implementation called RENAME unconditionally; on real Redis that
    raises "no such key" when clicks:pending does not exist, which crashed
    the worker container.
    """
    assert asyncio.run(flush_pending_clicks(mock_redis, mock_pool)) == 0
    assert not _leftover_batch_keys(mock_redis)
    assert mock_pool.conn.links == {}


def test_flush_moves_clicks_to_pg_and_cleans_up(mock_redis, mock_pool):
    code = "abc1234"
    _make_link(mock_pool, code)
    asyncio.run(_add_clicks(mock_redis, code, 3))

    assert asyncio.run(flush_pending_clicks(mock_redis, mock_pool)) == 1
    assert mock_pool.conn.links[code]["clicks"] == 3
    assert not mock_redis.hashes.get(PENDING_KEY)
    assert not _leftover_batch_keys(mock_redis)
    assert len(mock_pool.conn.flushed_batches) == 1  # recorded for exactly-once


def test_flush_restores_pending_on_pg_failure(mock_redis, mock_pool, monkeypatch):
    """If the batch was never applied, its counts must return to pending."""
    code = "abc1234"
    _make_link(mock_pool, code)
    asyncio.run(_add_clicks(mock_redis, code, 3))

    real_fetchval = mock_pool.conn.fetchval

    async def failing_fetchval(query, *args):
        if "INSERT INTO flushed_batches" in query:
            raise RuntimeError("pg down")
        return await real_fetchval(query, *args)

    monkeypatch.setattr(mock_pool.conn, "fetchval", failing_fetchval)

    assert asyncio.run(flush_pending_clicks(mock_redis, mock_pool)) == 0
    # Restored, not lost
    assert mock_redis.hashes[PENDING_KEY][code] == 3
    assert not _leftover_batch_keys(mock_redis)
    assert mock_pool.conn.links[code]["clicks"] == 0
    assert not mock_pool.conn.flushed_batches


def test_flush_failure_after_apply_never_reapplies(mock_redis, mock_pool, monkeypatch):
    """If the batch WAS applied (commit succeeded, Redis cleanup failed), the
    failure path must clean up instead of restoring -> no double counting."""
    code = "abc1234"
    _make_link(mock_pool, code)
    asyncio.run(_add_clicks(mock_redis, code, 3))

    real_delete = mock_redis.delete
    delete_failed = False

    async def flaky_delete(*keys):
        nonlocal delete_failed
        if not delete_failed and keys and str(keys[0]).startswith("clicks:batch:"):
            delete_failed = True  # fail only the first post-commit cleanup
            raise RuntimeError("redis blip after commit")
        return await real_delete(*keys)

    monkeypatch.setattr(mock_redis, "delete", flaky_delete)

    assert asyncio.run(flush_pending_clicks(mock_redis, mock_pool)) == 0
    # Applied once, ledger has the batch, and the failure path must NOT push
    # the counts back into pending.
    assert mock_pool.conn.links[code]["clicks"] == 3
    assert len(mock_pool.conn.flushed_batches) == 1
    assert not _leftover_batch_keys(mock_redis)
    assert not mock_redis.hashes.get(PENDING_KEY)

    # A re-flush of the same batch id must be skipped entirely.
    batch_key = _batch_key(next(iter(mock_pool.conn.flushed_batches)))
    mock_redis.hashes[batch_key] = {code: 3}
    assert asyncio.run(_flush_batch(mock_redis, mock_pool, batch_key)) == 0
    assert mock_pool.conn.links[code]["clicks"] == 3
    assert batch_key not in mock_redis.hashes


def test_concurrent_flushers_count_exactly_once(mock_redis, mock_pool):
    """Two flushers racing for the same pending clicks: exactly one claims."""
    code = "concur12"
    _make_link(mock_pool, code)
    asyncio.run(_add_clicks(mock_redis, code, 7))

    async def run_two():
        return await asyncio.gather(
            flush_pending_clicks(mock_redis, mock_pool),
            flush_pending_clicks(mock_redis, mock_pool),
        )

    results = asyncio.run(run_two())
    assert sum(results) == 1  # one flusher claimed the batch, the other got nothing
    assert mock_pool.conn.links[code]["clicks"] == 7
    assert len(mock_pool.conn.flushed_batches) == 1
    assert not _leftover_batch_keys(mock_redis)


def test_recovery_flushes_orphaned_batch_exactly_once(mock_redis, mock_pool):
    """A batch key left behind by a crash is applied once, then never again."""
    code = "orphan12"
    _make_link(mock_pool, code)
    batch_key = _batch_key("deadbeef")
    mock_redis.hashes[batch_key] = {code: 5}

    assert asyncio.run(recover_orphaned_batches(mock_redis, mock_pool)) == 1
    assert mock_pool.conn.links[code]["clicks"] == 5
    assert batch_key not in mock_redis.hashes

    # Simulate the orphan reappearing (e.g. second worker starting late):
    # the flushed_batches ledger must prevent double application.
    mock_redis.hashes[batch_key] = {code: 5}
    assert asyncio.run(recover_orphaned_batches(mock_redis, mock_pool)) == 0
    assert mock_pool.conn.links[code]["clicks"] == 5
    assert batch_key not in mock_redis.hashes


def test_recovery_skips_in_flight_batches(mock_redis, mock_pool):
    """Batches whose claim marker is live belong to a running flusher."""
    code = "inflight"
    _make_link(mock_pool, code)
    batch_key = _batch_key("liveone")
    mock_redis.hashes[batch_key] = {code: 2}
    mock_redis.data[_marker_key("liveone")] = "1"

    assert asyncio.run(recover_orphaned_batches(mock_redis, mock_pool)) == 0
    assert mock_pool.conn.links[code]["clicks"] == 0
    assert mock_redis.hashes[batch_key] == {code: 2}  # untouched


def test_worker_loop_recovers_expired_claim_at_runtime(mock_redis, mock_pool, monkeypatch):
    """A flusher that dies mid-flight leaves an orphaned batch; its claim
    marker eventually expires. Recovery must happen while the worker keeps
    running (periodic sweep), not only at worker startup."""
    from types import SimpleNamespace

    from app import analytics

    code = "expired7"
    _make_link(mock_pool, code)
    batch_key = _batch_key("ghost12")
    mock_redis.hashes[batch_key] = {code: 4}
    # No claim marker at all == TTL long expired.

    stub = SimpleNamespace(
        analytics_flush_interval_seconds=0.05,
        analytics_recovery_interval_seconds=0.1,
    )
    monkeypatch.setattr(analytics, "get_settings", lambda: stub)
    analytics._shutdown.clear()

    async def scenario():
        task = asyncio.create_task(analytics.analytics_worker(mock_redis, mock_pool))
        await asyncio.sleep(0.4)
        analytics._shutdown.set()
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(scenario())

    assert mock_pool.conn.links[code]["clicks"] == 4
    assert batch_key not in mock_redis.hashes
    assert not _leftover_batch_keys(mock_redis)

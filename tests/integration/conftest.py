"""Integration tests against real PostgreSQL and Redis (the compose stack).

These tests deliberately live OUTSIDE backend/ so backend/conftest.py's
mocks do not apply - every test exercises real infrastructure.

Run with the stack up:
    docker compose up -d
    pytest tests/integration -v
"""

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

# Must be set before importing the app
os.environ["DATABASE_URL"] = "postgresql://postgres:postgres@localhost:5432/shortener"
os.environ["REDIS_URL"] = "redis://localhost:6379/1"  # separate DB from the live stack
os.environ["BASE_URL"] = "http://testserver"
os.environ["ENVIRONMENT"] = "test"
os.environ["ANALYTICS_WORKER_ENABLED"] = "false"  # flushes are triggered manually
os.environ["RATE_LIMIT_RPS"] = "100000"

import asyncpg
import pytest
import redis.asyncio as aioredis
from fastapi.testclient import TestClient

from app.config import get_settings


@pytest.fixture(scope="session")
def client():
    from app.main import app

    with TestClient(app) as c:  # runs lifespan: pools, init_db
        yield c


def _run_async(coro):
    return asyncio.run(coro)


@asynccontextmanager
async def _clients():
    """Fresh Redis client + PG connection wrapped in a pool-like adapter."""
    settings = get_settings()
    r = aioredis.from_url(settings.redis_url, decode_responses=True)
    conn = await asyncpg.connect(settings.database_url)

    @asynccontextmanager
    async def acquire():
        yield conn

    pool = SimpleNamespace(acquire=acquire)
    try:
        yield r, conn, pool
    finally:
        await r.aclose()
        await conn.close()


def _flush():
    async def _run():
        async with _clients() as (r, _conn, pool):
            from app import analytics

            return await analytics.flush_pending_clicks(r, pool)

    return _run_async(_run())


def _recover():
    async def _run():
        async with _clients() as (r, _conn, pool):
            from app import analytics

            return await analytics.recover_orphaned_batches(r, pool)

    return _run_async(_run())


def _pg_clicks(code):
    async def _run():
        async with _clients() as (_r, conn, _pool):
            return await conn.fetchval("SELECT clicks FROM links WHERE code = $1", code)

    return _run_async(_run())


def _pending(code):
    async def _run():
        async with _clients() as (r, _conn, _pool):
            return await r.hget("clicks:pending", code)

    return _run_async(_run())


def _redis_keys(pattern):
    async def _run():
        async with _clients() as (r, _conn, _pool):
            return sorted(await r.keys(pattern))

    return _run_async(_run())


def _set_orphan_batch(batch_id, mapping):
    async def _run():
        async with _clients() as (r, _conn, _pool):
            await r.hset(f"clicks:batch:{batch_id}", mapping=mapping)

    return _run_async(_run())


def _hincrby_pending(code, n):
    async def _run():
        async with _clients() as (r, _conn, _pool):
            for _ in range(n):
                await r.hincrby("clicks:pending", code, 1)

    return _run_async(_run())


def _flush_concurrently(n):
    async def _run():
        async with _clients() as (r, _conn, pool):
            from app import analytics

            return list(
                await asyncio.gather(
                    *[analytics.flush_pending_clicks(r, pool) for _ in range(n)]
                )
            )

    return _run_async(_run())


def _set_claim_marker(batch_id, ttl=120):
    async def _run():
        async with _clients() as (r, _conn, _pool):
            await r.set(f"clicks:claim:{batch_id}", "1", ex=ttl)

    return _run_async(_run())


@pytest.fixture(autouse=True)
def clean_stack(client):
    """Truncate tables and flush the test Redis DB before each test."""
    async def _clean():
        async with _clients() as (r, conn, _pool):
            await conn.execute("TRUNCATE links, flushed_batches")
            await r.flushdb()

    _run_async(_clean())
    yield

"""Async PostgreSQL database connection pool."""

import time

import asyncpg
from contextlib import asynccontextmanager
from prometheus_client import Histogram
from typing import AsyncGenerator

from app.config import get_settings


DB_ACQUIRE_SECONDS = Histogram(
    "db_pool_acquire_seconds",
    "Time spent waiting for a PostgreSQL connection from the pool "
    "(sustained growth means the pool is saturated)",
    buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

_pool: asyncpg.Pool | None = None


async def init_pool() -> asyncpg.Pool:
    """Initialize the global connection pool."""
    global _pool
    settings = get_settings()
    _pool = await asyncpg.create_pool(
        settings.database_url,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        command_timeout=5,
    )
    return _pool


async def close_pool() -> None:
    """Close the global connection pool."""
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


def get_pool() -> asyncpg.Pool:
    """Get the global connection pool."""
    if _pool is None:
        raise RuntimeError("Database pool not initialized. Call init_pool() first.")
    return _pool


@asynccontextmanager
async def acquire() -> AsyncGenerator[asyncpg.Connection, None]:
    """Acquire a connection from the pool; the wait time is observed as a metric."""
    start = time.perf_counter()
    async with get_pool().acquire() as conn:
        DB_ACQUIRE_SECONDS.observe(time.perf_counter() - start)
        yield conn


async def init_db() -> None:
    """Initialize database schema (for tests/dev without Alembic)."""
    pool = await init_pool()
    async with pool.acquire() as conn:
        # Serialize schema DDL across API replicas. All replicas start together
        # and would otherwise run CREATE TABLE IF NOT EXISTS / CREATE SEQUENCE
        # concurrently. Session-level lock: released when the connection is
        # returned to the pool (or on crash, by PostgreSQL itself).
        await conn.execute("SELECT pg_advisory_lock(724001)")
        try:
            await _init_db_ddl(conn)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(724001)")


async def _init_db_ddl(conn: asyncpg.Connection) -> None:
    await conn.execute("""
            CREATE TABLE IF NOT EXISTS links (
                code        TEXT PRIMARY KEY COLLATE "C",
                url         TEXT NOT NULL,
                clicks      BIGINT NOT NULL DEFAULT 0,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
    await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_links_created_at ON links(created_at DESC)
        """)
    # Idempotency ledger for click-batch flushes (exactly-once application)
    await conn.execute("""
            CREATE TABLE IF NOT EXISTS flushed_batches (
                batch_id    TEXT PRIMARY KEY COLLATE "C",
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
    # Sequence for sequential IDs starting after legacy 6-char codes
    await conn.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname = 'link_id_seq') THEN
                    CREATE SEQUENCE link_id_seq START WITH 56800235584;
                END IF;
            END
            $$
        """)
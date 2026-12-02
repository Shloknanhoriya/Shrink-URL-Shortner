"""Async PostgreSQL database connection pool."""

import asyncpg
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from app.config import get_settings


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
    """Acquire a connection from the pool."""
    pool = get_pool()
    async with pool.acquire() as conn:
        yield conn


async def init_db() -> None:
    """Initialize database schema (for tests/dev without Alembic)."""
    pool = await init_pool()
    async with pool.acquire() as conn:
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
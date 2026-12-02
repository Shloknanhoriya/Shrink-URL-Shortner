"""Redis cache-aside for URL resolution with request coalescing."""

import asyncio
import redis.asyncio as redis
from typing import Optional

from app.config import get_settings


_redis: redis.Redis | None = None
_miss_locks: dict[str, asyncio.Lock] = {}
_locks_lock = asyncio.Lock()


async def init_redis() -> redis.Redis:
    """Initialize Redis connection pool."""
    global _redis
    settings = get_settings()
    _redis = redis.from_url(
        settings.redis_url,
        max_connections=settings.redis_pool_max,
        decode_responses=True,
        socket_timeout=1.0,
        socket_connect_timeout=1.0,
    )
    return _redis


async def close_redis() -> None:
    """Close Redis connection pool."""
    global _redis
    if _redis:
        await _redis.close()
        _redis = None


def get_redis() -> redis.Redis:
    """Get Redis client."""
    if _redis is None:
        raise RuntimeError("Redis not initialized. Call init_redis() first.")
    return _redis


async def get_url(code: str) -> Optional[str]:
    """Get URL from cache. Returns None on cache miss or Redis error."""
    try:
        r = get_redis()
        url = await r.get(f"url:{code}")
        return url
    except Exception:
        return None


async def set_url(code: str, url: str) -> None:
    """Set URL in cache with TTL."""
    try:
        r = get_redis()
        settings = get_settings()
        await r.setex(f"url:{code}", settings.cache_ttl_seconds, url)
    except Exception:
        pass  # Cache errors are non-fatal


async def delete_url(code: str) -> None:
    """Delete URL from cache (used after create/update)."""
    try:
        r = get_redis()
        await r.delete(f"url:{code}")
    except Exception:
        pass


async def set_negative_cache(code: str) -> None:
    """Set negative cache entry for non-existent code."""
    try:
        r = get_redis()
        settings = get_settings()
        await r.setex(f"url:{code}:neg", settings.negative_cache_ttl_seconds, "1")
    except Exception:
        pass


async def check_negative_cache(code: str) -> bool:
    """Check if code is in negative cache."""
    try:
        r = get_redis()
        return await r.exists(f"url:{code}:neg") > 0
    except Exception:
        return False


async def get_miss_lock(code: str) -> asyncio.Lock:
    """Get or create a lock for request coalescing on cache miss."""
    global _miss_locks
    async with _locks_lock:
        if code not in _miss_locks:
            _miss_locks[code] = asyncio.Lock()
        return _miss_locks[code]


async def release_miss_lock(code: str) -> None:
    """Release and cleanup miss lock."""
    global _miss_locks
    async with _locks_lock:
        if code in _miss_locks:
            del _miss_locks[code]


async def increment_click(code: str) -> int:
    """Increment click counter in Redis. Returns new count."""
    try:
        r = get_redis()
        return await r.hincrby("clicks:pending", code, 1)
    except Exception:
        return 0


async def get_pending_clicks(code: str) -> int:
    """Get pending click count for a code from Redis."""
    try:
        r = get_redis()
        count = await r.hget("clicks:pending", code)
        return int(count) if count else 0
    except Exception:
        return 0
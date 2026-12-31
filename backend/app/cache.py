"""Redis cache-aside for URL resolution with request coalescing."""

import asyncio
import logging
import time
import redis.asyncio as redis
from prometheus_client import Counter, Histogram
from redis.utils import HIREDIS_AVAILABLE
from typing import Optional

from app.config import get_settings

logger = logging.getLogger(__name__)

CACHE_HITS = Counter("cache_hits_total", "URL lookups served from the Redis cache")
CACHE_MISSES = Counter(
    "cache_misses_total", "URL lookups that missed the cache (including Redis errors)"
)
REDIS_OP_SECONDS = Histogram(
    "redis_op_seconds",
    "Latency of Redis operations on the request paths (successful ops only)",
    ["op"],
    buckets=(0.0001, 0.00025, 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25),
)


def _observe(op: str, start: float) -> None:
    REDIS_OP_SECONDS.labels(op).observe(time.perf_counter() - start)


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
    # hiredis (C parser) is auto-detected by redis-py; surface it if missing.
    if HIREDIS_AVAILABLE:
        logger.info("Redis hiredis parser enabled")
    else:
        logger.warning(
            "hiredis is not installed - Redis responses use the slower "
            "pure-Python parser (pip install hiredis)"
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
    start = time.perf_counter()
    try:
        r = get_redis()
        url = await r.get(f"url:{code}")
        _observe("get", start)
    except Exception:
        CACHE_MISSES.inc()  # Redis error behaves like a miss
        return None
    if url is None:
        CACHE_MISSES.inc()
    else:
        CACHE_HITS.inc()
    return url


async def set_url(code: str, url: str) -> None:
    """Set URL in cache with TTL."""
    start = time.perf_counter()
    try:
        r = get_redis()
        settings = get_settings()
        await r.setex(f"url:{code}", settings.cache_ttl_seconds, url)
        _observe("setex", start)
    except Exception:
        pass  # Cache errors are non-fatal


async def delete_url(code: str) -> None:
    """Delete URL from cache (used after create/update)."""
    start = time.perf_counter()
    try:
        r = get_redis()
        await r.delete(f"url:{code}")
        _observe("delete", start)
    except Exception:
        pass


async def set_negative_cache(code: str) -> None:
    """Set negative cache entry for non-existent code."""
    start = time.perf_counter()
    try:
        r = get_redis()
        settings = get_settings()
        await r.setex(f"url:{code}:neg", settings.negative_cache_ttl_seconds, "1")
        _observe("setex", start)
    except Exception:
        pass


async def check_negative_cache(code: str) -> bool:
    """Check if code is in negative cache."""
    start = time.perf_counter()
    try:
        r = get_redis()
        result = await r.exists(f"url:{code}:neg") > 0
        _observe("exists", start)
        return result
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
    start = time.perf_counter()
    try:
        r = get_redis()
        result = await r.hincrby("clicks:pending", code, 1)
        _observe("hincrby", start)
        return result
    except Exception:
        return 0


async def get_pending_clicks(code: str) -> int:
    """Get pending click count for a code from Redis."""
    start = time.perf_counter()
    try:
        r = get_redis()
        count = await r.hget("clicks:pending", code)
        _observe("hget", start)
        return int(count) if count else 0
    except Exception:
        return 0
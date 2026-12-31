"""Security utilities: rate limiting, URL validation, body limits."""

import itertools
import re
import time
from urllib.parse import urlparse

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.cache import get_redis


# URL validation
URL_REGEX = re.compile(
    r"^https?://"  # scheme
    r"(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}"  # domain
    r"(?::\d{1,5})?"  # optional port
    r"(?:/[^\s]*)?$"  # optional path
)

MAX_PORT = 65535
RESERVED = {"api", "docs", "redoc", "openapi.json", "health", "static", "assets", "admin", "ready", "metrics"}
ALIAS_REGEX = re.compile(r"^[A-Za-z0-9_-]{3,32}$")


def validate_url(raw: str) -> str:
    """Validate and normalize URL. Raises HTTPException on invalid URL."""
    raw = raw.strip()
    settings = get_settings()

    if len(raw) > 2048:
        raise HTTPException(422, f"URL too long (max 2048 characters)")

    # Check for newlines and control characters
    if any(ord(c) < 32 for c in raw):
        raise HTTPException(422, "URL contains invalid characters")

    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(422, "URL must start with http:// or https://")
    if not parsed.netloc:
        raise HTTPException(422, "URL must include a host")

    # Validate port if present
    if parsed.port is not None and (parsed.port < 1 or parsed.port > MAX_PORT):
        raise HTTPException(422, f"Invalid port (1-{MAX_PORT})")

    # Regex validation for additional safety
    if not URL_REGEX.match(raw):
        raise HTTPException(422, "Invalid URL format")

    return raw


def validate_alias(alias: str) -> str:
    """Validate custom alias. Raises HTTPException on invalid alias."""
    if not ALIAS_REGEX.match(alias):
        raise HTTPException(422, "Alias must be 3-32 chars: letters, digits, _ or -")
    if alias.lower() in RESERVED:
        raise HTTPException(422, "That alias is reserved")
    return alias


# Rate limiting: Redis sliding-window log, executed as ONE atomic Lua script.
# Hot-path cost drops from a 4-command pipeline (zrem + zcard + zadd + expire)
# to a single EVALSHA, and the old count-then-add race is gone (concurrent
# requests could both pass the zcard check and under-count themselves).
_RATE_LIMIT_SCRIPT = """
-- RATE-LIMIT: sliding window (1s) for one client key. Returns the requests
-- still allowed, or -1 when this request must be rejected.
local key    = KEYS[1]
local limit  = tonumber(ARGV[1])
local now    = tonumber(ARGV[2])
local member = ARGV[3]

redis.call('ZREMRANGEBYSCORE', key, 0, now - 1)
local count = redis.call('ZCARD', key)
if count >= limit then
  -- Rejected requests are not recorded: the window drains as its members age
  -- out, so an abusive client gets at most `limit` accepts per second, and a
  -- sustained 429 storm cannot grow the sorted set unboundedly.
  if redis.call('TTL', key) < 0 then
    redis.call('EXPIRE', key, 2)
  end
  return -1
end
redis.call('ZADD', key, now, member)
redis.call('EXPIRE', key, 2)
return limit - count
"""

# EVALSHA-cached script, bound to the shared Redis client (rebound if the
# client instance changes - e.g. between test mocks).
_rate_script = None
_member_seq = itertools.count()


def _get_rate_script(r):
    global _rate_script
    if _rate_script is None or getattr(_rate_script, "registered_client", None) is not r:
        _rate_script = r.register_script(_RATE_LIMIT_SCRIPT)
    return _rate_script


async def check_rate_limit(request: Request, limit: int | None = None, burst: int | None = None) -> tuple[int, int]:
    """
    Check rate limit using sliding window algorithm.
    Returns (remaining, reset_time).
    Raises HTTPException 429 if limit exceeded.
    """
    settings = get_settings()
    limit = limit or settings.rate_limit_rps
    burst = burst or settings.rate_limit_burst

    # Get client IP (consider X-Forwarded-For if behind proxy)
    client_ip = request.client.host
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        client_ip = forwarded.split(",")[0].strip()

    key = f"ratelimit:{client_ip}"
    now = time.time()
    # Unique member per request: the old code used str(now), so two requests
    # landing in the same ~microsecond overwrote one member and under-counted.
    member = f"{time.time_ns()}-{next(_member_seq)}"

    try:
        r = get_redis()
        result = int(await _get_rate_script(r)(keys=[key], args=[limit, now, member]))
    except Exception:
        # On Redis error, allow request (fail open)
        return limit, int(now) + 1

    if result < 0:
        reset_time = int(now) + 1
        raise HTTPException(
            429,
            "Rate limit exceeded",
            headers={"Retry-After": "1", "X-RateLimit-Reset": str(reset_time)},
        )
    return result, int(now) + 1


async def get_client_ip(request: Request) -> str:
    """Get client IP considering proxy headers."""
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host
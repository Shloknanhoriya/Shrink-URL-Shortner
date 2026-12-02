"""Security utilities: rate limiting, URL validation, body limits."""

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


# Rate limiting with Redis sliding window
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
    window_start = now - 1.0  # 1 second window

    try:
        r = get_redis()

        # Clean old entries and count current window
        pipe = r.pipeline()
        pipe.zremrangebyscore(key, 0, window_start)
        pipe.zcard(key)
        pipe.zadd(key, {str(now): now})
        pipe.expire(key, 2)
        results = await pipe.execute()

        current_count = results[1]

        if current_count >= limit:
            reset_time = int(now) + 1
            raise HTTPException(
                429,
                "Rate limit exceeded",
                headers={"Retry-After": "1", "X-RateLimit-Reset": str(reset_time)},
            )

        remaining = limit - current_count
        return remaining, int(now) + 1

    except HTTPException:
        raise
    except Exception:
        # On Redis error, allow request (fail open)
        return limit, int(now) + 1


async def get_client_ip(request: Request) -> str:
    """Get client IP considering proxy headers."""
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host
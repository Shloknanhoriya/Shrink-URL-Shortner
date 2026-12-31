"""URL Shortener - FastAPI application with PostgreSQL, Redis cache, and buffered analytics."""

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, JSONResponse
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from pydantic import BaseModel, Field

from app.config import get_settings
from app.db import init_pool, close_pool, acquire, init_db, get_pool
from app.cache import init_redis, close_redis, get_redis, get_url, set_url, delete_url, set_negative_cache, check_negative_cache, get_miss_lock, release_miss_lock, increment_click, get_pending_clicks
from app.codes import generate_code, reserve_code, is_legacy_code, encode_base62
from app.security import validate_url, validate_alias, check_rate_limit, get_client_ip
from app.analytics import start_analytics_worker, stop_analytics_worker, get_total_clicks, flush_pending_clicks


# ---------- structured logging ----------
class JsonFormatter(logging.Formatter):
    """One-JSON-object-per-line logs for log shippers (used when LOG_FORMAT=json)."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload)


def _setup_logging() -> None:
    if get_settings().log_format.lower() != "json":
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    for name in ("", "uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers = [handler]
        logger.propagate = False
    # Keep uvicorn access logs in their default plain format (one per request)


_setup_logging()


# ---------- Prometheus metrics ----------
REQUEST_COUNT = Counter(
    "http_requests_total", "Total HTTP requests", ["method", "path", "status"]
)
REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds",
    "Request latency in seconds",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
IN_FLIGHT = Gauge("http_requests_in_progress", "Requests currently being served", ["method"])
REDIRECTS_TOTAL = Counter("redirects_total", "Successful redirects served")
LINKS_CREATED_TOTAL = Counter("links_created_total", "Short links created")
DB_POOL_SIZE = Gauge("db_pool_size", "AsyncPG pool size (open connections)")
DB_POOL_IDLE = Gauge("db_pool_idle", "Idle connections in the AsyncPG pool")
ANALYTICS_PENDING = Gauge(
    "analytics_pending_clicks", "Click counts buffered in Redis, not yet flushed"
)
EVENT_LOOP_LAG = Gauge(
    "event_loop_lag_seconds",
    "Worst-case event-loop lag in the last sampling interval (how late the "
    "loop resumed a 1s asyncio.sleep; healthy is well under 10ms)",
)
_LOOP_LAG_INTERVAL = 1.0


async def _loop_lag_sampler() -> None:
    """Sample event-loop lag once per interval.

    Schedules a sleep and measures how late the loop resumes it - the drift is
    the worst blocking/lag in that window. One timer per process, no per-request
    cost.
    """
    while True:
        start = time.perf_counter()
        await asyncio.sleep(_LOOP_LAG_INTERVAL)
        EVENT_LOOP_LAG.set(time.perf_counter() - start - _LOOP_LAG_INTERVAL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    settings = get_settings()
    await init_db()
    await init_redis()
    await start_analytics_worker()
    lag_sampler = asyncio.create_task(_loop_lag_sampler())
    try:
        yield
    finally:
        # Shutdown
        lag_sampler.cancel()
        try:
            await lag_sampler
        except asyncio.CancelledError:
            pass
        await stop_analytics_worker()
        await close_redis()
        await close_pool()


app = FastAPI(title="URL Shortener", lifespan=lifespan)

settings = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins.split(","),
    allow_methods=["GET", "POST", "HEAD"],
    allow_headers=["*"],
)


# ---------- schemas ----------
class CreateLink(BaseModel):
    url: str = Field(..., examples=["https://example.com/some/very/long/path"])
    alias: str | None = Field(None, description="Optional custom short code")


class LinkOut(BaseModel):
    code: str
    short_url: str
    original_url: str
    clicks: int
    created_at: str


# ---------- frontend serving ----------
def _frontend_dist():
    """Frontend dist directory, honoring a runtime FRONTEND_DIST override.

    Resolved per-request (not at import) so the dist can be repointed without
    restarting; get_settings() is cached at first use and would otherwise
    freeze whatever directory existed then.
    """
    override = os.environ.get("FRONTEND_DIST")
    return Path(override) if override else settings.frontend_dist


@app.get("/", include_in_schema=False)
async def index():
    index_file = _frontend_dist() / "index.html"
    if index_file.is_file():
        return FileResponse(index_file)
    raise HTTPException(404, "Frontend not built")


@app.get("/assets/{file_path:path}", include_in_schema=False)
async def assets(file_path: str):
    assets_dir = (_frontend_dist() / "assets").resolve()
    target = (assets_dir / file_path).resolve()
    if not target.is_relative_to(assets_dir) or not target.is_file():
        raise HTTPException(404, "Not found")
    return FileResponse(target)


# ---------- middleware ----------
@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    # Skip rate limiting for health/ready/metrics
    if request.url.path in ("/health", "/ready", "/metrics"):
        return await call_next(request)

    # Apply body size limit
    content_length = request.headers.get("content-length")
    if content_length and int(content_length) > settings.body_limit_mb * 1024 * 1024:
        return JSONResponse({"detail": "Request body too large"}, status_code=413)

    try:
        await check_rate_limit(request)
    except HTTPException as e:
        return JSONResponse({"detail": e.detail}, status_code=e.status_code, headers=e.headers)

    return await call_next(request)


@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    """Latency + status metrics for every route (registered last = outermost)."""
    method = request.method
    IN_FLIGHT.labels(method).inc()
    start = time.perf_counter()
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:
        REQUEST_COUNT.labels(method, _route_path(request), 500).inc()
        REQUEST_LATENCY.labels(method, _route_path(request)).observe(time.perf_counter() - start)
        raise
    finally:
        IN_FLIGHT.labels(method).dec()

    path = _route_path(request)
    REQUEST_COUNT.labels(method, path, status).inc()
    REQUEST_LATENCY.labels(method, path).observe(time.perf_counter() - start)
    return response


def _route_path(request: Request) -> str:
    """Low-cardinality route template (e.g. /api/links/{code}).

    Unmatched requests (no route) are folded into a constant label: raw paths
    would explode label cardinality under scanning/malformed traffic.
    """
    route = request.scope.get("route")
    return route.path if route is not None else "unmatched"


# ---------- helpers ----------
def base_url(request: Request) -> str:
    return (settings.base_url or str(request.base_url)).rstrip("/")


# ---------- routes ----------
@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/ready")
async def ready():
    """Readiness check - verifies database and Redis connectivity."""
    try:
        async with acquire() as conn:
            await conn.fetchval("SELECT 1")
        r = await init_redis()
        await r.ping()
        return {"status": "ready"}
    except Exception:
        raise HTTPException(503, "Service not ready")


@app.get("/metrics")
async def metrics():
    """Prometheus-compatible metrics endpoint."""
    # Best-effort gauges: pool saturation and the buffered-click backlog.
    try:
        pool = get_pool()
        DB_POOL_SIZE.set(pool.get_size())
        DB_POOL_IDLE.set(pool.get_idle_size())
    except Exception:
        pass
    try:
        pending = await get_redis().hgetall("clicks:pending")
        ANALYTICS_PENDING.set(sum(int(v) for v in pending.values()))
    except Exception:
        pass
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/api/links", response_model=LinkOut, status_code=201)
async def create_link(body: CreateLink, request: Request):
    url = validate_url(body.url)
    # Native tz-aware datetime for asyncpg (TIMESTAMPTZ); serialize to ISO only
    # at the response boundary.
    now = datetime.now(timezone.utc)

    async with acquire() as conn:
        if body.alias:
            code = validate_alias(body.alias)
            success = await reserve_code(conn, code)
            if not success:
                raise HTTPException(409, "That alias is already taken")
        else:
            code = await generate_code(conn)
            # Update the empty URL and created_at
            await conn.execute(
                "UPDATE links SET url = $1, created_at = $2 WHERE code = $3",
                url, now, code
            )

    # Invalidate negative cache for this code
    await delete_url(code)
    LINKS_CREATED_TOTAL.inc()

    return LinkOut(
        code=code,
        short_url=f"{base_url(request)}/{code}",
        original_url=url,
        clicks=0,
        created_at=now.isoformat(),
    )


@app.get("/api/links/{code}", response_model=LinkOut)
async def link_stats(code: str, request: Request):
    # Check cache first
    url = await get_url(code)
    if url is None:
        # Check negative cache
        if await check_negative_cache(code):
            raise HTTPException(404, "Link not found")

        # Cache miss - use request coalescing
        lock = await get_miss_lock(code)
        async with lock:
            # Double-check cache after acquiring lock
            url = await get_url(code)
            if url is None:
                if await check_negative_cache(code):
                    raise HTTPException(404, "Link not found")

                async with acquire() as conn:
                    row = await conn.fetchrow(
                        "SELECT code, url, clicks, created_at FROM links WHERE code = $1", code
                    )
                if not row:
                    await set_negative_cache(code)
                    raise HTTPException(404, "Link not found")

                url = row["url"]
                await set_url(code, url)
                clicks = row["clicks"]
                created_at = row["created_at"].isoformat() if hasattr(row["created_at"], "isoformat") else str(row["created_at"])
            else:
                # Got URL from cache during lock wait
                async with acquire() as conn:
                    row = await conn.fetchrow(
                        "SELECT clicks, created_at FROM links WHERE code = $1", code
                    )
                if row is None:
                    raise HTTPException(404, "Link not found")
                clicks = row["clicks"]
                created_at = row["created_at"].isoformat() if hasattr(row["created_at"], "isoformat") else str(row["created_at"])
        await release_miss_lock(code)
    else:
        # Cache hit
        async with acquire() as conn:
            row = await conn.fetchrow(
                "SELECT clicks, created_at FROM links WHERE code = $1", code
            )
        if row is None:
            raise HTTPException(404, "Link not found")
        clicks = row["clicks"]
        created_at = row["created_at"].isoformat() if hasattr(row["created_at"], "isoformat") else str(row["created_at"])

    # Get pending clicks from Redis
    pending = await get_pending_clicks(code)
    total_clicks = clicks + pending

    return LinkOut(
        code=code,
        short_url=f"{base_url(request)}/{code}",
        original_url=url,
        clicks=total_clicks,
        created_at=created_at,
    )


@app.get("/{code}")
async def redirect(code: str):
    # Check cache first
    url = await get_url(code)
    if url is None:
        # Check negative cache
        if await check_negative_cache(code):
            raise HTTPException(404, "Link not found")

        # Cache miss - use request coalescing
        lock = await get_miss_lock(code)
        async with lock:
            # Double-check cache after acquiring lock
            url = await get_url(code)
            if url is None:
                if await check_negative_cache(code):
                    raise HTTPException(404, "Link not found")

                async with acquire() as conn:
                    row = await conn.fetchrow("SELECT url FROM links WHERE code = $1", code)
                if not row:
                    await set_negative_cache(code)
                    raise HTTPException(404, "Link not found")

                url = row["url"]
                await set_url(code, url)
        await release_miss_lock(code)

    # Increment click counter in Redis (non-blocking, fire-and-forget style)
    await increment_click(code)
    REDIRECTS_TOTAL.inc()

    # 307 keeps the redirect non-cacheable so every click is counted
    return RedirectResponse(url, status_code=307)


@app.head("/{code}")
async def redirect_head(code: str):
    """HEAD request for link checkers - does not count clicks."""
    url = await get_url(code)
    if url is None:
        if await check_negative_cache(code):
            raise HTTPException(404, "Link not found")

        lock = await get_miss_lock(code)
        async with lock:
            url = await get_url(code)
            if url is None:
                if await check_negative_cache(code):
                    raise HTTPException(404, "Link not found")
                async with acquire() as conn:
                    row = await conn.fetchrow("SELECT url FROM links WHERE code = $1", code)
                if not row:
                    await set_negative_cache(code)
                    raise HTTPException(404, "Link not found")
                url = row["url"]
                await set_url(code, url)
        await release_miss_lock(code)

    return Response(status_code=200, headers={"Location": url})


# Compatibility: keep old main.py import working
# This allows `uvicorn main:app` to still work if needed
__all__ = ["app"]
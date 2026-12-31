"""Test configuration and fixtures."""

import fnmatch
import os
from collections import defaultdict
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

# Set test environment variables before importing app
os.environ["DATABASE_URL"] = "postgresql://test:test@localhost:5432/test"
os.environ["REDIS_URL"] = "redis://localhost:6379/1"
os.environ["BASE_URL"] = "http://testserver"
os.environ["ENVIRONMENT"] = "test"
os.environ["RATE_LIMIT_RPS"] = "10000"  # Disable rate limiting in tests


class MockRedis:
    """In-memory mock for Redis."""

    def __init__(self):
        self.data = {}
        self.hashes = defaultdict(dict)
        self.sets = defaultdict(set)
        self.lists = defaultdict(list)
        self.sorted_sets = defaultdict(dict)
        self.expiry = {}

    async def get(self, key):
        return self.data.get(key)

    async def setex(self, key, ttl, value):
        self.data[key] = value

    async def delete(self, *keys):
        for key in keys:
            self.data.pop(key, None)
            self.hashes.pop(key, None)
            self.sets.pop(key, None)
            self.sorted_sets.pop(key, None)

    async def exists(self, key):
        return key in self.data or key in self.hashes or key in self.sets or key in self.sorted_sets

    async def hincrby(self, name, key, amount):
        self.hashes[name][key] = self.hashes[name].get(key, 0) + amount
        return self.hashes[name][key]

    async def hget(self, name, key):
        return self.hashes[name].get(key)

    async def hgetall(self, name):
        return self.hashes[name]

    async def rename(self, src, dst):
        if src in self.hashes:
            self.hashes[dst] = self.hashes.pop(src)
            return True
        if src in self.data:
            self.data[dst] = self.data.pop(src)
            return True
        if src in self.sorted_sets:
            self.sorted_sets[dst] = self.sorted_sets.pop(src)
            return True
        return False

    async def renamenx(self, src, dst):
        if src in self.hashes or src in self.data or src in self.sorted_sets:
            return await self.rename(src, dst)
        return 0

    async def eval(self, script, numkeys, *keys_and_args):
        """Execute the analytics Lua scripts (matched by their marker comment)."""
        if "-- RESTORE" in script:
            batch_key, pending_key, marker_key = keys_and_args[0], keys_and_args[1], keys_and_args[2]
            entries = dict(self.hashes.get(batch_key, {}))
            for field, value in entries.items():
                self.hashes[pending_key][field] = self.hashes[pending_key].get(field, 0) + int(value)
            self.hashes.pop(batch_key, None)
            self.data.pop(marker_key, None)
            return len(entries)
        if "-- CLAIM" in script:
            src, dst, marker = keys_and_args[0], keys_and_args[1], keys_and_args[2]
            ttl = int(keys_and_args[3])
            if src in self.hashes:
                self.hashes[dst] = self.hashes.pop(src)
                self.data[marker] = "1"
                self.expiry[marker] = ttl
                return 1
            return 0
        if "-- RATE-LIMIT" in script:
            # Mirror the real sliding-window script: prune members older than
            # 1s, count, and either reject (-1) or record and return remaining.
            key = keys_and_args[0]
            limit = int(keys_and_args[1])
            now = float(keys_and_args[2])
            member = keys_and_args[3]
            window = self.sorted_sets[key]
            for m, score in list(window.items()):
                if score <= now - 1:
                    del window[m]
            count = len(window)
            if count >= limit:
                return -1
            window[member] = now
            return limit - count
        raise NotImplementedError("MockRedis.eval: unknown script")

    def register_script(self, script):
        """Match redis-py: return a callable script bound to this client."""
        mock = self

        class _MockScript:
            registered_client = mock

            async def __call__(self, keys=None, args=None):
                return await mock.eval(script, len(keys or []), *(keys or []), *(args or []))

        return _MockScript()

    def scan_iter(self, match=None):
        async def _gen():
            all_keys = (
                list(self.data) + list(self.hashes) + list(self.sets)
                + list(self.lists) + list(self.sorted_sets)
            )
            for key in all_keys:
                if match is None or fnmatch.fnmatch(key, match):
                    yield key
        return _gen()

    async def sadd(self, name, *values):
        self.sets[name].update(values)
        return len(values)

    async def lpush(self, name, *values):
        self.lists[name] = list(values) + self.lists[name]
        return len(self.lists[name])

    async def ltrim(self, name, start, end):
        self.lists[name] = self.lists[name][start:end+1]

    async def zremrangebyscore(self, key, min_score, max_score):
        if key in self.sorted_sets:
            self.sorted_sets[key] = {k: v for k, v in self.sorted_sets[key].items() if v > max_score}
        return 0

    async def zcard(self, key):
        return len(self.sorted_sets.get(key, {}))

    async def zadd(self, key, mapping):
        self.sorted_sets[key].update(mapping)
        return len(mapping)

    async def expire(self, key, seconds):
        return True

    def pipeline(self, **kwargs):
        return MockPipeline(self)

    async def close(self):
        pass

    async def ping(self):
        return True

    @classmethod
    def from_url(cls, *args, **kwargs):
        return cls()


class MockPipeline:
    def __init__(self, redis):
        self.redis = redis
        self.commands = []

    def zremrangebyscore(self, key, min_score, max_score):
        self.commands.append(("zremrangebyscore", key, min_score, max_score))
        return self

    def zcard(self, key):
        self.commands.append(("zcard", key))
        return self

    def zadd(self, key, mapping):
        self.commands.append(("zadd", key, mapping))
        return self

    def expire(self, key, seconds):
        self.commands.append(("expire", key, seconds))
        return self

    async def execute(self):
        results = []
        for cmd in self.commands:
            if cmd[0] == "zremrangebyscore":
                results.append(0)
            elif cmd[0] == "zcard":
                results.append(0)
            elif cmd[0] == "zadd":
                results.append(1)
            elif cmd[0] == "expire":
                results.append(True)
        return results


class MockPool:
    """Mock asyncpg pool."""

    def __init__(self):
        self.conn = MockConnection()

    @asynccontextmanager
    async def acquire(self):
        yield self.conn

    async def close(self):
        pass


class MockConnection:
    """Mock asyncpg connection."""

    def __init__(self):
        self.links = {}
        self.flushed_batches = set()
        self.sequence_value = 56800235584

    async def fetchrow(self, query, *args):
        if "nextval('link_id_seq')" in query:
            self.sequence_value += 1
            return {"id": self.sequence_value}
        if "INSERT INTO links" in query and "RETURNING" in query:
            code = args[0]
            if code not in self.links:
                self.links[code] = {"url": "", "clicks": 0, "created_at": "2024-01-01T00:00:00"}
                return {"code": code}
            return None
        if "SELECT url FROM links WHERE code" in query:
            code = args[0] if args else None
            if code in self.links:
                return {"url": self.links[code]["url"]}
            return None
        if "SELECT code, url, clicks, created_at FROM links WHERE code" in query:
            code = args[0] if args else None
            if code in self.links:
                link = self.links[code]
                return {
                    "code": code,
                    "url": link["url"],
                    "clicks": link["clicks"],
                    "created_at": link["created_at"],
                }
            return None
        if "SELECT clicks, created_at FROM links WHERE code" in query:
            code = args[0] if args else None
            if code in self.links:
                link = self.links[code]
                return {
                    "clicks": link["clicks"],
                    "created_at": link["created_at"],
                }
            return None
        if "SELECT 1 FROM links WHERE code" in query:
            code = args[0] if args else None
            return code in self.links
        return None

    async def fetchval(self, query, *args):
        if query == "SELECT 1":
            return 1
        if "INSERT INTO flushed_batches" in query:
            batch_id = args[0]
            if batch_id in self.flushed_batches:
                return None  # ON CONFLICT DO NOTHING
            self.flushed_batches.add(batch_id)
            return batch_id
        if "SELECT 1 FROM flushed_batches" in query:
            return 1 if args[0] in self.flushed_batches else None
        if "SELECT clicks FROM links WHERE code" in query:
            code = args[0] if args else None
            if code in self.links:
                return self.links[code]["clicks"]
            return None
        return None

    async def execute(self, query, *args):
        if "DELETE FROM flushed_batches" in query:
            # Real query only prunes rows older than 7 days; fresh rows stay.
            return "DELETE 0"
        if "INSERT INTO links (code, url, clicks, created_at)" in query:
            code = args[0]
            url = args[1]
            self.links[code] = {"url": url, "clicks": 0, "created_at": "2024-01-01T00:00:00"}
            return "INSERT 0 1"
        if "UPDATE links SET url" in query:
            code = args[2]
            if code in self.links:
                self.links[code]["url"] = args[0]
                return "UPDATE 1"
        if "UPDATE links SET clicks = clicks +" in query:
            code = args[1]
            if code in self.links:
                self.links[code]["clicks"] += args[0]
                return "UPDATE 1"
        if "CREATE TABLE" in query or "CREATE SEQUENCE" in query or "CREATE INDEX" in query:
            return None
        return None

    async def executemany(self, query, args_list):
        for args in args_list:
            await self.execute(query, *args)
        return len(args_list)

    def transaction(self):
        return MockTransaction(self)


class MockTransaction:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


# Global mock instances
_mock_redis = MockRedis()
_mock_pool = MockPool()


@pytest.fixture(autouse=True)
def reset_mocks():
    """Reset mocks between tests."""
    global _mock_redis, _mock_pool
    _mock_redis = MockRedis()
    _mock_pool = MockPool()
    yield


@pytest.fixture
def mock_redis():
    return _mock_redis


@pytest.fixture
def mock_pool():
    return _mock_pool


# Patch the database and cache modules
@pytest.fixture(autouse=True)
def patch_dependencies(mock_pool, mock_redis):
    """Patch database pool and Redis for tests."""
    with patch("app.db.get_pool", return_value=mock_pool), \
         patch("app.db.init_pool", new_callable=AsyncMock) as mock_init_pool, \
         patch("app.db.close_pool", new_callable=AsyncMock), \
         patch("app.cache.get_redis", return_value=mock_redis), \
         patch("app.cache.init_redis", new_callable=AsyncMock) as mock_init_redis, \
         patch("app.cache.close_redis", new_callable=AsyncMock), \
         patch("app.analytics.start_analytics_worker", new_callable=AsyncMock), \
         patch("app.analytics.stop_analytics_worker", new_callable=AsyncMock), \
         patch("app.analytics.get_pool", return_value=mock_pool), \
         patch("redis.asyncio.from_url", return_value=mock_redis):

        mock_init_pool.return_value = mock_pool
        mock_init_redis.return_value = mock_redis
        yield


@pytest.fixture
def client():
    """Create test client."""
    from app.main import app
    return TestClient(app)
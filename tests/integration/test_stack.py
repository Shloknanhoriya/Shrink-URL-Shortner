"""End-to-end tests: real PostgreSQL, real Redis, real Lua scripts."""

from conftest import (
    _flush,
    _flush_concurrently,
    _hincrby_pending,
    _pending,
    _pg_clicks,
    _recover,
    _redis_keys,
    _set_claim_marker,
    _set_orphan_batch,
)


def test_health_and_ready(client):
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200


def test_create_redirect_and_click_count_end_to_end(client):
    """HTTP create -> redirects -> pending count -> flush -> committed count."""
    r = client.post("/api/links", json={"url": "https://example.com/e2e"})
    assert r.status_code == 201
    code = r.json()["code"]

    for _ in range(3):
        redir = client.get(f"/{code}", follow_redirects=False)
        assert redir.status_code == 307
        assert redir.headers["location"] == "https://example.com/e2e"

    # Near-real-time: stats include the pending Redis clicks
    assert client.get(f"/api/links/{code}").json()["clicks"] == 3
    assert _pending(code) == "3"
    assert _pg_clicks(code) == 0  # not yet flushed

    assert _flush() == 1  # one distinct code updated

    assert _pg_clicks(code) == 3
    assert _pending(code) is None
    assert _redis_keys("clicks:batch:*") == []
    assert _redis_keys("clicks:claim:*") == []
    # Stats still correct after flush (now from PostgreSQL)
    assert client.get(f"/api/links/{code}").json()["clicks"] == 3


def test_flush_empty_queue_is_clean_noop(client):
    """THE regression: real Redis RENAME raises 'no such key' on a missing
    key - the worker used to crash on an empty queue. Must return 0."""
    assert _flush() == 0
    assert _flush() == 0  # and again immediately after
    assert _redis_keys("clicks:*") == []


def test_concurrent_flushers_count_exactly_once(client):
    code = client.post("/api/links", json={"url": "https://example.com/race"}).json()["code"]
    _hincrby_pending(code, 5)

    results = _flush_concurrently(4)
    assert sum(results) == 1  # exactly one flusher claimed the batch
    assert _pg_clicks(code) == 5  # all five clicks, none lost, none doubled
    assert _pending(code) is None
    assert _redis_keys("clicks:batch:*") == []
    assert _redis_keys("clicks:claim:*") == []


def test_recovery_applies_orphaned_batch_exactly_once(client):
    """Batch keys orphaned by a crash are applied once; a repeat recovery
    (or a second worker) must not double-apply."""
    code = client.post("/api/links", json={"url": "https://example.com/orphan"}).json()["code"]

    _set_orphan_batch("deadbeef01", {code: 5})

    assert _recover() == 1
    assert _pg_clicks(code) == 5
    assert _redis_keys("clicks:batch:deadbeef01") == []

    # Same orphan reappears (late second worker) -> ledger prevents re-apply
    _set_orphan_batch("deadbeef01", {code: 5})
    assert _recover() == 0
    assert _pg_clicks(code) == 5
    assert _redis_keys("clicks:batch:deadbeef01") == []


def test_recovery_skips_batch_with_live_claim_marker(client):
    """A live claim marker means a flusher is mid-flight - do not touch it."""
    code = client.post("/api/links", json={"url": "https://example.com/live"}).json()["code"]

    _set_orphan_batch("livebeef", {code: 2})
    _set_claim_marker("livebeef")

    assert _recover() == 0
    assert _pg_clicks(code) == 0  # untouched
    assert _redis_keys("clicks:batch:livebeef") == ["clicks:batch:livebeef"]


def test_alias_conflict_validation_and_404(client):
    r1 = client.post("/api/links", json={"url": "https://example.com/a", "alias": "my-alias"})
    assert r1.status_code == 201 and r1.json()["code"] == "my-alias"

    dup = client.post("/api/links", json={"url": "https://example.org/b", "alias": "my-alias"})
    assert dup.status_code == 409

    for bad in ["not a url", "ftp://example.com", "javascript:alert(1)", "https://"]:
        assert client.post("/api/links", json={"url": bad}).status_code == 422

    assert client.get("/doesnotexist", follow_redirects=False).status_code == 404
    assert client.get("/api/links/doesnotexist").status_code == 404


def test_head_redirect_does_not_count_clicks(client):
    code = client.post("/api/links", json={"url": "https://example.com/head"}).json()["code"]
    resp = client.head(f"/{code}")
    assert resp.status_code == 200
    assert resp.headers["location"] == "https://example.com/head"
    assert client.get(f"/api/links/{code}").json()["clicks"] == 0

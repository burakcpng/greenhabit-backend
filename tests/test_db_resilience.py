"""
Database connection resilience (db.get_db) and 503 handling.

- Nothing is cached until the database answers; a failed first connection is
  retried by a later request (no restart needed), with a short backoff.
- Requests that need an unreachable database get a short 503 JSON body.
- The /share page tells "not found" (404) apart from server errors (503/500).

MongoClient is replaced by a scripted fake and the clock is controlled: no
network connection is ever attempted.
"""

import os
import sys
import threading
import time
import uuid

os.environ.setdefault("JWT_SECRET", "test-secret-for-db-resilience-tests-0123456789abcdef")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pymongo.errors import ServerSelectionTimeoutError

import db as db_module
import server
from auth_system import get_current_user
from db import DB_UNAVAILABLE_DETAIL, RETRY_AFTER_SECONDS, DatabaseUnavailable

FAKE_URL = "mongodb://admin:s3cret-pw@db.invalid:27017"


# ======================== FAKES ========================

class Mongo:
    """Scripted stand-in for pymongo.MongoClient: pings fail while `down` is True."""

    def __init__(self):
        self.down = False
        self.ping_delay = 0.0
        self.created = []
        self.backing = mongomock.MongoClient()

    def factory(self, url, **kwargs):
        client = _FakeClient(self, url, kwargs)
        self.created.append(client)
        return client


class _FakeAdmin:
    def __init__(self, mongo):
        self.mongo = mongo

    def command(self, name):
        assert name == "ping"
        if self.mongo.ping_delay:
            time.sleep(self.mongo.ping_delay)
        if self.mongo.down:
            raise ServerSelectionTimeoutError(f"{FAKE_URL}: connection refused")
        return {"ok": 1}


class _FakeClient:
    def __init__(self, mongo, url, kwargs):
        self.mongo, self.url, self.kwargs = mongo, url, kwargs
        self.admin = _FakeAdmin(mongo)
        self.closed = False

    def __getitem__(self, name):
        return self.mongo.backing[name]

    def close(self):
        self.closed = True


class _BrokenCollection:
    def __init__(self, error):
        self.error = error

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise self.error
        return fail


class BrokenDB:
    """A connected handle whose every query fails with `error` (an outage after connecting)."""

    def __init__(self, error):
        self.error = error

    def __getattr__(self, name):
        return _BrokenCollection(self.error)

    def __getitem__(self, name):
        return _BrokenCollection(self.error)


# ======================== FIXTURES ========================

@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(db_module, "_now", lambda: now["t"])
    return now


@pytest.fixture
def mongo(monkeypatch, clock):
    fake = Mongo()
    monkeypatch.setattr(db_module, "MongoClient", fake.factory)
    monkeypatch.setattr(db_module, "_mongo_client", None)
    monkeypatch.setattr(db_module, "_db", None)
    monkeypatch.setattr(db_module, "_last_failure_at", None)
    monkeypatch.setenv("MONGO_URL", FAKE_URL)
    monkeypatch.setenv("DB_NAME", "resilience_test")
    return fake


@pytest.fixture
def client(mongo):
    user = f"user-{uuid.uuid4()}"
    server.app.dependency_overrides[get_current_user] = lambda: user
    yield TestClient(server.app)
    server.app.dependency_overrides.clear()


def assert_db_503(response):
    assert response.status_code == 503, response.text
    assert response.json() == {"detail": DB_UNAVAILABLE_DETAIL}
    assert int(response.headers["retry-after"]) >= 1
    assert "s3cret" not in response.text and "db.invalid" not in response.text


# ======================== get_db: CACHING, RETRY, BACKOFF ========================

class TestGetDb:
    def test_first_connection_fails_then_recovers_without_restart(self, mongo, clock):
        mongo.down = True
        with pytest.raises(DatabaseUnavailable):
            db_module.get_db()
        # Nothing cached from the failed attempt; its client was closed.
        assert db_module._db is None and db_module._mongo_client is None
        assert mongo.created[0].closed is True

        mongo.down = False
        clock["t"] += RETRY_AFTER_SECONDS
        handle = db_module.get_db()
        assert handle is not None and handle.name == "resilience_test"
        assert db_module._mongo_client is mongo.created[-1] and not mongo.created[-1].closed

        # Cached from now on: no new client per call.
        assert db_module.get_db() is handle
        assert len(mongo.created) == 2

    def test_backoff_fails_fast_without_new_attempts(self, mongo, clock):
        mongo.down = True
        with pytest.raises(DatabaseUnavailable):
            db_module.get_db()
        mongo.down = False                      # back up, but still inside the window

        for elapsed, expected_retry_after in [(0.0, 5), (1.2, 4), (4.9, 1)]:
            clock["t"] = 1000.0 + elapsed
            with pytest.raises(DatabaseUnavailable) as info:
                db_module.get_db()
            assert info.value.headers["Retry-After"] == str(expected_retry_after)
        assert len(mongo.created) == 1          # no connection attempts during the window

        clock["t"] = 1000.0 + RETRY_AFTER_SECONDS
        assert db_module.get_db() is not None
        assert len(mongo.created) == 2

    def test_each_failed_attempt_restarts_the_window(self, mongo, clock):
        mongo.down = True
        for _ in range(3):
            with pytest.raises(DatabaseUnavailable):
                db_module.get_db()
            clock["t"] += RETRY_AFTER_SECONDS
        assert len(mongo.created) == 3          # one attempt per window, never a tight loop
        assert all(c.closed for c in mongo.created)

    def test_unavailable_error_is_a_503_http_exception(self, mongo):
        mongo.down = True
        with pytest.raises(HTTPException) as info:
            db_module.get_db()
        assert info.value.status_code == 503 and info.value.detail == DB_UNAVAILABLE_DETAIL

    def test_missing_configuration_is_still_a_500_and_not_cached(self, mongo, monkeypatch):
        monkeypatch.delenv("MONGO_URL")
        with pytest.raises(HTTPException) as info:
            db_module.get_db()
        assert info.value.status_code == 500
        assert mongo.created == [] and db_module._last_failure_at is None

    def test_concurrent_first_requests_open_one_connection(self, mongo):
        mongo.ping_delay = 0.2
        results, errors = [], []

        def call():
            try:
                results.append(db_module.get_db())
            except Exception as e:      # pragma: no cover - would fail the assert below
                errors.append(e)

        threads = [threading.Thread(target=call) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors and len(results) == 8
        assert len(mongo.created) == 1 and all(r is results[0] for r in results)

    def test_log_line_does_not_contain_the_connection_string(self, mongo, capsys):
        mongo.down = True
        with pytest.raises(DatabaseUnavailable):
            db_module.get_db()
        out = capsys.readouterr().out
        assert "ServerSelectionTimeoutError" in out
        assert "s3cret" not in out and "db.invalid" not in out


# ======================== HTTP: 503 WHEN THE DATABASE IS DOWN ========================

class TestHttp503:
    def test_endpoint_that_reraises_http_exceptions(self, client, mongo):
        mongo.down = True
        assert_db_503(client.get("/api/tasks", params={"date": "2030-01-01"}))

    @pytest.mark.parametrize("path", ["/api/stats/weekly", "/api/achievements"])
    def test_more_endpoints_that_reraise(self, client, mongo, path):
        mongo.down = True
        assert_db_503(client.get(path))

    @pytest.mark.parametrize("path", ["/api/ranking", "/api/ranking/tasks", "/api/users/x/followers",
                                      "/api/social/blocked", "/api/users/search?query=ab"])
    def test_endpoint_that_wraps_everything_in_500(self, client, mongo, path):
        """These endpoints turn any error into HTTPException(500) (no `except HTTPException`);
        the DB cause in the exception chain still yields 503."""
        mongo.down = True
        assert_db_503(client.get(path))

    def test_api_recovers_without_restart(self, client, mongo, clock):
        mongo.down = True
        assert_db_503(client.get("/api/tasks", params={"date": "2030-01-01"}))
        mongo.down = False
        assert_db_503(client.get("/api/tasks", params={"date": "2030-01-01"}))   # still in backoff
        clock["t"] += RETRY_AFTER_SECONDS
        response = client.get("/api/tasks", params={"date": "2030-01-01"})
        assert response.status_code == 200 and response.json() == []

    def test_outage_after_connecting_is_503(self, client, monkeypatch):
        monkeypatch.setattr(db_module, "_db", BrokenDB(ServerSelectionTimeoutError("no servers")))
        assert_db_503(client.get("/api/ranking"))
        assert_db_503(client.get("/api/tasks", params={"date": "2030-01-01"}))

    def test_uncaught_connection_failure_is_503(self, client, monkeypatch):
        """An endpoint without its own try/except: the ConnectionFailure handler answers."""
        from fastapi.routing import APIRoute

        def boom():
            raise ServerSelectionTimeoutError("no servers")

        server.app.add_api_route("/__test/uncaught-db", boom, methods=["GET"])
        try:
            assert_db_503(client.get("/__test/uncaught-db"))
        finally:
            server.app.router.routes[:] = [
                r for r in server.app.router.routes
                if not (isinstance(r, APIRoute) and r.path == "/__test/uncaught-db")
            ]

    def test_other_server_errors_stay_500(self, client, monkeypatch):
        monkeypatch.setattr(db_module, "_db", BrokenDB(RuntimeError("bug")))
        response = client.get("/api/ranking")
        assert response.status_code == 500
        assert "retry-after" not in response.headers

    def test_client_errors_are_unchanged(self, client):
        assert client.get("/api/no-such-route").status_code == 404
        assert client.post("/api/tasks", json={}).status_code == 422

    def test_healthz_is_liveness_only(self, client, mongo):
        mongo.down = True
        response = client.get("/healthz")
        assert response.status_code == 200 and response.json() == {"ok": True}
        assert mongo.created == []                 # does not touch the database


# ======================== /share/{id}: NOT FOUND vs SERVER ERROR ========================

class TestSharePageErrors:
    def test_missing_record_is_404(self, client, mongo):
        response = client.get("/share/NOPE00")
        assert response.status_code == 404
        assert "This link doesn't exist" in response.text

    def test_existing_record_renders(self, client, mongo):
        mongo.backing["resilience_test"].shared_tasks.insert_one(
            {"shareId": "OK0001", "title": "Plant a tree", "details": "", "points": 4})
        response = client.get("/share/OK0001")
        assert response.status_code == 200 and "Plant a tree" in response.text

    def test_database_down_is_503_page(self, client, mongo):
        mongo.down = True
        response = client.get("/share/OK0001")
        assert response.status_code == 503
        assert response.headers["content-type"].startswith("text/html")
        assert response.headers["retry-after"] == str(RETRY_AFTER_SECONDS)
        assert "We can't load this right now" in response.text
        assert "doesn't exist" not in response.text
        assert "s3cret" not in response.text and "Timeout" not in response.text
        assert "default-src 'none'" in response.headers["content-security-policy"]

    def test_outage_after_connecting_is_503_page(self, client, monkeypatch):
        monkeypatch.setattr(db_module, "_db", BrokenDB(ServerSelectionTimeoutError("no servers")))
        response = client.get("/share/OK0001")
        assert response.status_code == 503 and "doesn't exist" not in response.text

    def test_other_server_error_is_500_page(self, client, monkeypatch):
        monkeypatch.setattr(db_module, "_db", BrokenDB(RuntimeError("bug details")))
        response = client.get("/share/OK0001")
        assert response.status_code == 500
        assert "Something went wrong" in response.text
        assert "doesn't exist" not in response.text and "bug details" not in response.text
        assert "retry-after" not in response.headers

    def test_share_json_endpoint_is_503_when_down(self, client, mongo):
        mongo.down = True
        assert_db_503(client.get("/api/share/OK0001"))

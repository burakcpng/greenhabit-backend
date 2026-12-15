"""
/api/auth/dev-login hardening.

- Enabled only with DEV_MODE == "1" exactly, and never in production
  (RENDER set, or ENVIRONMENT=production).
- Disabled: indistinguishable from a route that does not exist (404 for every
  method, same body and headers, not in the OpenAPI schema, body never read).
- Enabled: only dev accounts (users.isDevAccount = True, auth_type "dev");
  user IDs of real accounts (Apple, Google, email, or any unmarked record) are refused.

Runs on mongomock. Nothing leaves the process.
"""

import os
import sys
from datetime import datetime

os.environ.setdefault("JWT_SECRET", "test-secret-for-dev-login-tests-0123456789abcdef")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
import pytest
from fastapi.testclient import TestClient

import server
from auth_system import AuthSystem

URL = "/api/auth/dev-login"
UNKNOWN = "/api/auth/no-such-route"
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


@pytest.fixture
def db():
    return mongomock.MongoClient().greenhabit_dev_login_test


@pytest.fixture
def env(monkeypatch):
    """Start from a clean, non-production environment with dev login OFF."""
    for name in ("DEV_MODE", "RENDER", "ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def client(db, env):
    env.setattr(server, "get_db", lambda: db)
    server.app.dependency_overrides.clear()
    return TestClient(server.app)


@pytest.fixture
def enabled(env, client):
    env.setenv("DEV_MODE", "1")
    return client


def login(client, user_id="test-user-a", name="Test User A"):
    return client.post(URL, json={"userId": user_id, "displayName": name})


# ======================== GATE: DEV_MODE + PRODUCTION ========================

class TestGate:
    @pytest.mark.parametrize("value", [None, "", "0", "true", "True", "yes", "on", " 1", "1 ", "01", "1.0", "2"])
    def test_only_exactly_1_enables(self, db, env, client, value):
        if value is not None:
            env.setenv("DEV_MODE", value)
        assert login(client).status_code == 404
        assert db.users.count_documents({}) == 0

    def test_exactly_1_outside_production_enables(self, enabled):
        assert login(enabled).status_code == 200

    @pytest.mark.parametrize("render", ["true", "1", "yes"])
    def test_render_disables_even_with_dev_mode_1(self, db, env, enabled, render):
        env.setenv("RENDER", render)
        assert login(enabled).status_code == 404
        assert db.users.count_documents({}) == 0

    @pytest.mark.parametrize("value", ["production", "Production", " PRODUCTION "])
    def test_environment_production_disables(self, env, enabled, value):
        env.setenv("ENVIRONMENT", value)
        assert login(enabled).status_code == 404

    @pytest.mark.parametrize("value", ["development", "local", "test", ""])
    def test_other_environments_keep_it_enabled(self, env, enabled, value):
        env.setenv("ENVIRONMENT", value)
        assert login(enabled).status_code == 200

    def test_gate_is_read_per_request(self, env, client):
        assert login(client).status_code == 404
        env.setenv("DEV_MODE", "1")
        assert login(client).status_code == 200
        env.setenv("RENDER", "true")
        assert login(client).status_code == 404


# ======================== DISABLED: NOT DISCOVERABLE ========================

class TestDisabledIsUndiscoverable:
    @pytest.mark.parametrize("method", METHODS)
    def test_every_method_looks_like_an_unknown_route(self, client, method):
        hidden = client.request(method, URL)
        unknown = client.request(method, UNKNOWN)
        assert hidden.status_code == unknown.status_code == 404
        assert hidden.content == unknown.content
        assert dict(hidden.headers) == dict(unknown.headers)

    @pytest.mark.parametrize("body", [None, "not json", '{"userId": ""}', '{"nope": 1}', "[]"])
    def test_body_is_never_validated_while_disabled(self, client, body):
        response = client.post(URL, content=body, headers={"Content-Type": "application/json"})
        assert response.status_code == 404        # never a 422 that would reveal the route

    def test_not_in_openapi_schema_or_docs(self, client):
        assert "dev-login" not in client.get("/openapi.json").text

    def test_production_with_dev_mode_also_looks_unknown(self, env, client):
        env.setenv("DEV_MODE", "1")
        env.setenv("RENDER", "true")
        hidden = client.post(URL, json={"userId": "test-user-a"})
        unknown = client.post(UNKNOWN, json={"userId": "test-user-a"})
        assert (hidden.status_code, hidden.content) == (unknown.status_code, unknown.content)


# ======================== ENABLED: DEV ACCOUNTS ONLY ========================

class TestDevAccounts:
    def test_creates_a_marked_dev_account_with_a_working_token(self, db, enabled):
        response = login(enabled)
        assert response.status_code == 200
        body = response.json()
        assert body["userId"] == "test-user-a" and body["isNewUser"] is True
        assert AuthSystem.verify_session_token(body["token"]) == "test-user-a"

        user = db.users.find_one({"userId": "test-user-a"})
        assert user["isDevAccount"] is True and user["auth_type"] == "dev"
        assert user["appleUserId"] is None and "email" not in user and "passwordHash" not in user
        assert db.user_profiles.find_one({"userId": "test-user-a"})["isDevAccount"] is True

    def test_logs_back_into_an_existing_dev_account(self, db, enabled):
        login(enabled)
        again = login(enabled)
        assert again.status_code == 200 and again.json()["isNewUser"] is False
        assert db.users.count_documents({"userId": "test-user-a"}) == 1

    def test_both_simulator_buttons_work(self, enabled):
        """LoginView.swift uses these two fixed IDs."""
        assert login(enabled, "test-user-a", "Test User A").status_code == 200
        assert login(enabled, "test-user-b", "Test User B").status_code == 200

    @pytest.mark.parametrize("real_user", [
        {"auth_type": "apple", "appleUserId": "001234.abcdef"},                   # Apple (as written by /auth/login)
        {"appleUserId": "001234.abcdef", "email": None, "isVerified": True},      # Apple, no auth_type
        {"auth_type": "google", "googleUserId": "g-123", "appleUserId": None},    # Google
        {"auth_type": "email", "email": "a@example.com", "passwordHash": "x"},    # email
        {},                                                                       # unmarked record
        {"isDevAccount": False},                                                  # explicitly not dev
        {"isDevAccount": "true"},                                                 # marker must be the boolean True
    ])
    def test_refuses_real_accounts(self, db, enabled, real_user):
        doc = {"userId": "victim-id", "lastLogin": datetime(2026, 1, 1), **real_user}
        db.users.insert_one(dict(doc))
        response = login(enabled, "victim-id")
        assert response.status_code == 403
        assert "token" not in response.text
        stored = db.users.find_one({"userId": "victim-id"}, {"_id": 0})
        assert stored == doc                                      # untouched: no lastLogin, no marker

    def test_refuses_an_id_that_only_has_a_profile(self, db, enabled):
        db.user_profiles.insert_one({"userId": "profile-only", "displayName": "Real person"})
        assert login(enabled, "profile-only").status_code == 403
        assert db.users.count_documents({"userId": "profile-only"}) == 0

    def test_real_account_is_not_hijacked_after_a_dev_login_attempt(self, db, enabled):
        db.users.insert_one({"userId": "victim-id", "auth_type": "email", "email": "v@example.com"})
        login(enabled, "victim-id")
        assert db.users.find_one({"userId": "victim-id"}).get("isDevAccount") is None

    @pytest.mark.parametrize("body", ["not json", "{}", '{"userId": ""}', '{"userId": "' + "x" * 101 + '"}',
                                      '{"userId": "a", "displayName": "' + "n" * 51 + '"}'])
    def test_invalid_body_is_422_when_enabled(self, db, enabled, body):
        response = enabled.post(URL, content=body, headers={"Content-Type": "application/json"})
        assert response.status_code == 422
        assert db.users.count_documents({}) == 0

    @pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE"])
    def test_other_methods_are_405_when_enabled(self, enabled, method):
        assert enabled.request(method, URL).status_code == 405

"""2.1: "profile setup still to do" kept on the server (users.profileSetupPending).

A 2.1+ app sends X-Client-Features: profile-setup. A new account from such an app is pending until
the app calls POST /api/me/profile-setup/done, on whichever phone. Older apps' accounts are never
marked, and every sign-in answer carries profileSetupPending.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from tests.v2_helpers import as_user, new_db, reset_auth   # first: sets the test environment

import server
from auth_system import AuthSystem

NEW_APP = {"X-Client-Features": "friend-challenges, profile-setup"}
OLD_APP = {"X-Client-Features": "friend-challenges"}


@pytest.fixture
def db():
    return new_db()


@pytest.fixture
def client(monkeypatch, db):
    monkeypatch.setattr(server, "get_db", lambda: db)
    monkeypatch.setattr(server, "check_ip_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(AuthSystem, "verify_apple_token", staticmethod(lambda token: f"apple-{token}"))
    monkeypatch.setattr(AuthSystem, "verify_google_token",
                        staticmethod(lambda token: {"sub": f"g-{token}", "email": f"{token}@example.com", "name": "G"}))
    reset_auth()
    yield TestClient(server.app)
    reset_auth()


def register(client, headers, email=None):
    email = email or f"{uuid.uuid4().hex[:8]}@example.com"
    body = {"email": email, "password": "long-enough-1", "username": uuid.uuid4().hex[:10]}
    r = client.post("/api/auth/email-register", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return email, r.json()


def login(client, email, headers):
    r = client.post("/api/auth/email-login", json={"email": email, "password": "long-enough-1"}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def done(client, user_id):
    as_user(user_id)
    r = client.post("/api/me/profile-setup/done")
    reset_auth()
    return r


class TestNewAccounts:
    def test_signing_up_in_a_new_app_leaves_setup_to_do(self, client, db):
        _, answer = register(client, NEW_APP)
        assert answer["isNewUser"] is True and answer["profileSetupPending"] is True
        assert db.users.find_one({"userId": answer["userId"]})["profileSetupPending"] is True

    def test_signing_in_on_another_phone_before_setup_still_has_it_to_do(self, client):
        email, answer = register(client, NEW_APP)
        again = login(client, email, NEW_APP)       # the second phone: not a new account any more
        assert again["isNewUser"] is False
        assert again["profileSetupPending"] is True, "setup is not skipped on the other phone"

    def test_done_on_one_phone_is_done_everywhere(self, client, db):
        email, answer = register(client, NEW_APP)
        r = done(client, answer["userId"])
        assert r.status_code == 200 and r.json() == {"profileSetupPending": False}
        assert "profileSetupPending" not in db.users.find_one({"userId": answer["userId"]})
        assert login(client, email, NEW_APP)["profileSetupPending"] is False

    def test_done_twice_is_fine(self, client):
        _, answer = register(client, NEW_APP)
        assert done(client, answer["userId"]).status_code == 200
        assert done(client, answer["userId"]).status_code == 200

    def test_done_needs_a_signed_in_account(self, client):
        assert client.post("/api/me/profile-setup/done").status_code in (401, 403)

    def test_apple_and_google_new_accounts_too(self, client):
        apple = client.post("/api/auth/login", json={"appleToken": "a1"}, headers=NEW_APP).json()
        assert apple["isNewUser"] is True and apple["profileSetupPending"] is True
        again = client.post("/api/auth/login", json={"appleToken": "a1"}, headers=NEW_APP).json()
        assert again["isNewUser"] is False and again["profileSetupPending"] is True

        google = client.post("/api/auth/google-login", json={"googleToken": "g1"}, headers=NEW_APP).json()
        assert google["isNewUser"] is True and google["profileSetupPending"] is True


class TestOlderApps:
    def test_an_older_app_never_marks_its_new_accounts(self, client, db):
        # Older apps ask for the profile before sign-in; a later 2.1 sign-in must not ask again.
        for headers in (OLD_APP, {}):
            email, answer = register(client, headers)
            assert answer["isNewUser"] is True and answer["profileSetupPending"] is False
            assert "profileSetupPending" not in db.users.find_one({"userId": answer["userId"]})
            assert login(client, email, NEW_APP)["profileSetupPending"] is False

    def test_existing_accounts_are_not_pending(self, client, db):
        email, answer = register(client, {})
        db.users.update_one({"userId": answer["userId"]}, {"$unset": {"profileSetupPending": ""}})
        assert login(client, email, NEW_APP)["profileSetupPending"] is False

    def test_the_answer_keeps_the_old_fields(self, client):
        email, _ = register(client, NEW_APP)
        answer = login(client, email, {})
        assert {"success", "token", "userId", "isNewUser"} <= set(answer)

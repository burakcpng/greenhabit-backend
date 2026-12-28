"""
2.1 Android groundwork:
- Google sign-in: an email Google hasn't verified never links to an existing account (that let
  anyone with such a Google account sign into someone else's account) and isn't stored.
- /.well-known/assetlinks.json for Android App Links, fingerprints from ANDROID_CERT_SHA256,
  served on the old host too (no redirect).
- X-Client-Platform / X-Client-Version kept on the user at sign-in (only valid values).
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from tests.v2_helpers import new_db, reset_auth

import server  # noqa: F401  (after the helpers, which set JWT_SECRET)
import android_app
import auth_system
import public_url
from auth_system import AuthSystem

FP = ":".join(["AB"] * 32)


@pytest.fixture
def db():
    return new_db()


@pytest.fixture
def client(monkeypatch, db):
    monkeypatch.setattr(server, "get_db", lambda: db)
    monkeypatch.setattr(server, "check_ip_rate_limit", lambda *a, **k: None)
    reset_auth()
    yield TestClient(server.app)
    reset_auth()


def google_says(monkeypatch, sub, email, verified):
    monkeypatch.setattr(AuthSystem, "verify_google_token", staticmethod(
        lambda token: {"sub": sub, "email": email, "email_verified": verified, "name": "G"}))


def victim(db, email="owner@example.com"):
    uid = str(uuid.uuid4())
    db.users.insert_one({"userId": uid, "email": email, "auth_type": "email"})
    return uid


class TestGoogleVerifiedEmail:
    def test_an_unverified_email_never_links_to_an_existing_account(self, monkeypatch, db, client):
        owner = victim(db)
        google_says(monkeypatch, "g-attacker", "owner@example.com", False)
        answer = client.post("/api/auth/google-login", json={"googleToken": "t"}).json()
        assert answer["userId"] != owner, "must not sign into someone else's account"
        assert db.users.find_one({"userId": owner}).get("googleUserId") is None
        assert db.users.find_one({"userId": answer["userId"]})["email"] is None, "not stored either"

    def test_a_verified_email_links_as_before(self, monkeypatch, db, client):
        owner = victim(db)
        google_says(monkeypatch, "g-owner", "owner@example.com", True)
        answer = client.post("/api/auth/google-login", json={"googleToken": "t"}).json()
        assert answer["userId"] == owner
        assert db.users.find_one({"userId": owner})["googleUserId"] == "g-owner"

    def test_an_already_linked_google_account_still_signs_in(self, monkeypatch, db, client):
        owner = victim(db)
        db.users.update_one({"userId": owner}, {"$set": {"googleUserId": "g-owner"}})
        google_says(monkeypatch, "g-owner", "owner@example.com", False)
        assert client.post("/api/auth/google-login", json={"googleToken": "t"}).json()["userId"] == owner

    @pytest.mark.parametrize("raw, verified", [(True, True), ("true", True), (False, False),
                                                ("false", False), (None, False)])
    def test_googles_email_verified_value_is_read(self, monkeypatch, raw, verified):
        from google.oauth2 import id_token
        monkeypatch.setattr(auth_system, "GOOGLE_CLIENT_ID_WEB", "web-client")
        info = {"sub": "s", "email": "A@Example.com", "name": "N"}
        if raw is not None:
            info["email_verified"] = raw
        monkeypatch.setattr(id_token, "verify_oauth2_token", lambda *a, **k: info)
        got = AuthSystem.verify_google_token("token")
        assert got["email_verified"] is verified
        assert got["email"] == "a@example.com"


class TestAssetLinks:
    def test_empty_until_fingerprints_are_set(self, monkeypatch, client):
        monkeypatch.delenv("ANDROID_CERT_SHA256", raising=False)
        response = client.get("/.well-known/assetlinks.json")
        assert response.status_code == 200 and response.json() == []

    def test_the_package_and_fingerprints(self, monkeypatch, client):
        other = ":".join(["01"] * 32)
        monkeypatch.setenv("ANDROID_CERT_SHA256", f" {FP.lower()} , not-a-fingerprint,{other},{FP}")
        [statement] = client.get("/.well-known/assetlinks.json").json()
        assert statement["relation"] == ["delegate_permission/common.handle_all_urls"]
        assert statement["target"] == {"namespace": "android_app", "package_name": "com.burakcpng.greenhabit",
                                       "sha256_cert_fingerprints": [FP, other]}

    def test_the_old_host_serves_it_without_a_redirect(self):
        assert "/.well-known/assetlinks.json" in public_url.REDIRECT_EXEMPT_PATHS


class TestClientHeader:
    @pytest.mark.parametrize("platform, version, expected", [
        ("android", "2.1 (7)", {"lastPlatform": "android", "lastAppVersion": "2.1 (7)"}),
        ("iOS", "2.1", {"lastPlatform": "ios", "lastAppVersion": "2.1"}),
        ("windows", "2.1", {"lastAppVersion": "2.1"}),
        ("android", "<script>", {"lastPlatform": "android"}),
        (None, None, {}),
    ])
    def test_only_valid_values(self, platform, version, expected):
        assert android_app.client(platform, version) == expected

    def test_kept_at_email_register_login_and_google(self, monkeypatch, db, client):
        headers = {"X-Client-Platform": "android", "X-Client-Version": "2.1 (3)"}
        email = f"{uuid.uuid4().hex[:8]}@example.com"
        reg = client.post("/api/auth/email-register", headers=headers,
                          json={"email": email, "password": "long-enough-1", "username": uuid.uuid4().hex[:10]})
        assert reg.status_code == 201, reg.text
        user = db.users.find_one({"userId": reg.json()["userId"]})
        assert user["lastPlatform"] == "android" and user["lastAppVersion"] == "2.1 (3)"
        db.users.update_one({"userId": user["userId"]}, {"$unset": {"lastPlatform": "", "lastAppVersion": ""}})
        assert client.post("/api/auth/email-login", headers=headers,
                           json={"email": email, "password": "long-enough-1"}).status_code == 200
        assert db.users.find_one({"userId": user["userId"]})["lastPlatform"] == "android"
        google_says(monkeypatch, "g-new", "new@example.com", True)
        g = client.post("/api/auth/google-login", headers=headers, json={"googleToken": "t"}).json()
        assert db.users.find_one({"userId": g["userId"]})["lastPlatform"] == "android"

    def test_without_the_header_nothing_is_stored(self, db, client):
        email = f"{uuid.uuid4().hex[:8]}@example.com"
        reg = client.post("/api/auth/email-register",
                          json={"email": email, "password": "long-enough-1", "username": uuid.uuid4().hex[:10]})
        user = db.users.find_one({"userId": reg.json()["userId"]})
        assert "lastPlatform" not in user and "lastAppVersion" not in user

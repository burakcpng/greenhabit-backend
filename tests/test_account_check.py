"""
Every authenticated request checks that the account still exists and isn't
banned (auth_system.check_account), with a real session token (no dependency
override): a deleted account's token stops working at once, a banned account
can only learn that it's banned and delete itself.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tests.v2_helpers import new_db, new_user_id, add_profile, reset_auth  # noqa: E402

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import auth_system  # noqa: E402
import notification_system  # noqa: E402
import server  # noqa: E402
from auth_system import AuthSystem  # noqa: E402


@pytest.fixture
def world(monkeypatch):
    reset_auth()                       # real tokens, no stand-in user
    db = new_db()
    monkeypatch.setattr(server, "get_db", lambda: db)

    async def no_push(*args, **kwargs):
        return None

    monkeypatch.setattr(notification_system, "send_push_notification", no_push)
    user_id = new_user_id("acct")
    add_profile(db, user_id, "Mia")
    token = AuthSystem.create_session_token(user_id)
    yield {"db": db, "client": TestClient(server.app), "user": user_id,
           "headers": {"Authorization": f"Bearer {token}"}}
    reset_auth()


def get(world, path):
    return world["client"].get(f"/api{path}", headers=world["headers"])


def test_a_valid_account_gets_through(world):
    assert get(world, "/badges").status_code == 200
    assert get(world, "/auth/ban-status").json()["isBanned"] is False


def test_a_deleted_account_is_refused_at_once(world):
    assert get(world, "/badges").status_code == 200
    response = world["client"].delete("/api/user/delete", headers=world["headers"])
    assert response.status_code == 200, response.json()
    for path in ("/badges", "/auth/ban-status", "/me/notification-settings"):
        gone = get(world, path)
        assert gone.status_code == 401, path
        assert gone.json()["detail"] == auth_system.ACCOUNT_GONE_DETAIL


def test_an_account_removed_behind_the_servers_back_is_refused(world):
    world["db"].users.delete_one({"userId": world["user"]})
    assert get(world, "/badges").status_code == 401


def test_a_banned_account_only_sees_its_ban_and_can_delete_itself(world):
    world["db"].users.update_one({"userId": world["user"]}, {"$set": {"isBanned": True}})
    refused = get(world, "/badges")
    assert refused.status_code == 403
    assert refused.json()["detail"] == auth_system.ACCOUNT_SUSPENDED_DETAIL
    assert world["client"].post("/api/challenges/x/like", headers=world["headers"]).status_code == 403
    status = get(world, "/auth/ban-status")
    assert status.status_code == 200 and status.json()["isBanned"] is True, "the app shows the ban screen"
    assert world["client"].delete("/api/user/delete", headers=world["headers"]).status_code == 200, \
        "a banned account can still delete itself"
    assert get(world, "/auth/ban-status").status_code == 401


def test_unbanning_lets_the_account_back_in(world):
    world["db"].users.update_one({"userId": world["user"]}, {"$set": {"isBanned": True}})
    assert get(world, "/badges").status_code == 403
    world["db"].users.update_one({"userId": world["user"]}, {"$set": {"isBanned": False}})
    assert get(world, "/badges").status_code == 200


def test_a_forged_token_is_still_refused_before_any_lookup(world):
    forged = {"Authorization": "Bearer not-a-token"}
    assert world["client"].get("/api/badges", headers=forged).status_code == 401
    assert world["client"].get("/api/badges").status_code == 401


def test_an_unreachable_database_never_lets_a_request_through(world, monkeypatch):
    def down():
        raise HTTPException(status_code=503, detail="Database unavailable")

    monkeypatch.setattr(server, "get_db", down)
    assert get(world, "/badges").status_code == 503


def test_public_pages_need_no_account(world):
    assert world["client"].get("/healthz").status_code == 200


def test_an_email_account_without_a_usable_password_hash_is_refused_not_a_500(world):
    for broken in (None, "", "not-a-bcrypt-hash"):
        world["db"].users.update_one({"userId": world["user"]}, {"$set": {
            "email": "mia@example.com", "auth_type": "email", "passwordHash": broken}})
        response = world["client"].post("/api/auth/email-login",
                                        json={"email": "mia@example.com", "password": "whatever-123"})
        assert response.status_code == 401, (broken, response.status_code)

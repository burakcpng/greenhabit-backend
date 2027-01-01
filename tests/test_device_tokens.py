"""
One device token per device: an account gets its pushes on every phone it is signed in on,
signing out removes only that phone, and a token belongs to one account at a time.
"""

import asyncio
from datetime import datetime, timedelta

import pytest

from tests.test_push_dead_tokens import FakeResponse
from tests.v2_helpers import add_profile, as_user, make_client, new_db, new_user_id

import notification_system as ns


class Apple:
    """Answers per token; 200 for the others."""
    def __init__(self):
        self.answers, self.got = {}, []

    async def post(self, url, json=None, headers=None):
        token = url.rsplit("/", 1)[1]
        self.got.append((url.split("/")[2], token))
        answer = self.answers.get(token, FakeResponse(200))
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def db():
    db = new_db()
    ns.ensure_indexes(db)
    return db


@pytest.fixture
def apple(monkeypatch):
    apple = Apple()

    async def client(force_new=False):
        return apple

    async def no_wait(_):
        pass
    monkeypatch.setattr(ns, "_get_apns_client", client)
    monkeypatch.setattr(ns, "_generate_jwt_token", lambda: "jwt")
    monkeypatch.setattr(ns.asyncio, "sleep", no_wait)
    return apple


def push(db, user="u1"):
    return asyncio.run(ns.send_push_notification(db, user, "T", "B", {"type": "new_follower"}))


def tokens(db, user="u1"):
    return sorted(d["token"] for d in db.device_tokens.find({"userId": user}))


def test_every_device_gets_the_push_through_its_own_server(db, apple):
    ns.register_device_token(db, "u1", "phone")
    ns.register_device_token(db, "u1", "xcode", environment="sandbox")
    assert push(db)["success"] is True
    assert sorted(apple.got) == [("api.push.apple.com", "phone"), ("api.sandbox.push.apple.com", "xcode")]


def test_registering_again_is_one_record_with_the_new_details(db):
    ns.register_device_token(db, "u1", "phone", environment="sandbox")
    ns.register_device_token(db, "u1", " phone ", environment="production")
    assert [d["environment"] for d in db.device_tokens.find({})] == ["production"]


def test_a_device_belongs_to_the_account_signed_in_last(db):
    ns.register_device_token(db, "u1", "phone")
    ns.register_device_token(db, "u1", "tablet")
    ns.register_device_token(db, "u2", "phone")
    assert tokens(db, "u1") == ["tablet"]
    assert tokens(db, "u2") == ["phone"]


def test_one_dead_device_is_removed_and_the_other_still_gets_it(db, apple):
    ns.register_device_token(db, "u1", "alive")
    ns.register_device_token(db, "u1", "gone")
    apple.answers["gone"] = FakeResponse(410, {"reason": "Unregistered"})
    assert push(db)["success"] is True
    assert tokens(db) == ["alive"]


def test_one_device_out_of_reach_does_not_stop_the_other(db, apple):
    ns.register_device_token(db, "u1", "alive")
    ns.register_device_token(db, "u1", "broken")
    apple.answers["broken"] = RuntimeError("no connection")
    assert push(db)["success"] is True
    assert tokens(db) == ["alive", "broken"]


def test_no_device_got_it_is_a_failure(db, apple):
    for token in ("a", "b"):
        ns.register_device_token(db, "u1", token)
        apple.answers[token] = FakeResponse(400, {"reason": "BadTopic"})
    assert push(db)["success"] is False


def test_an_android_device_is_kept_but_never_sent_to_apple(db, apple, capsys, monkeypatch):
    monkeypatch.delenv("FCM_SERVICE_ACCOUNT_JSON", raising=False)
    ns.register_device_token(db, "u1", "pixel", platform="android")
    assert push(db)["success"] is False
    assert apple.got == []
    assert tokens(db) == ["pixel"]
    assert "Android pushes are not set up" in capsys.readouterr().out


def test_a_record_from_before_keeps_working(db, apple):
    """Written by the earlier version, maybe without platform or environment."""
    db.device_tokens.insert_one({"userId": "u1", "token": "old"})
    assert push(db)["success"] is True
    assert apple.got == [("api.push.apple.com", "old")]
    ns.register_device_token(db, "u1", "new")
    assert tokens(db) == ["new", "old"]


def test_only_the_ten_latest_devices_are_kept(db):
    for n in range(ns.MAX_DEVICES_PER_USER):
        db.device_tokens.insert_one({"userId": "u1", "token": f"t{n}",
                                     "updatedAt": datetime.utcnow() - timedelta(days=n + 1)})
    ns.register_device_token(db, "u2", "other")
    ns.register_device_token(db, "u1", "new")
    left = tokens(db)
    assert len(left) == ns.MAX_DEVICES_PER_USER
    assert "new" in left and f"t{ns.MAX_DEVICES_PER_USER - 1}" not in left
    assert tokens(db, "u2") == ["other"]


@pytest.mark.parametrize("token, platform, environment", [
    ("", "ios", "production"), ("   ", "ios", "production"), ("x" * 5000, "ios", "production"),
    ("t", "windows", "production"), ("t", "ios", "staging")])
def test_nonsense_is_not_stored(db, token, platform, environment):
    assert ns.register_device_token(db, "u1", token, platform, environment)["success"] is False
    assert db.device_tokens.count_documents({}) == 0


# ======================== SIGNING OUT ========================

def test_signing_out_removes_only_this_device(monkeypatch, db):
    me, other = new_user_id("me"), new_user_id("other")
    add_profile(db, me, "Me")
    add_profile(db, other, "Other")
    client = make_client(monkeypatch, db, me)
    for token in ("phone", "tablet"):
        answer = client.post("/api/notifications/register-token", json={"token": token, "platform": "ios"})
        assert answer.json() == {"success": True, "message": "Token registered"}, "the answer older apps expect"
    assert client.post("/api/notifications/unregister-token", json={"token": "phone"}).json() == {"success": True, "removed": True}
    assert tokens(db, me) == ["tablet"]
    assert client.post("/api/notifications/unregister-token", json={"token": "phone"}).json() == {"success": True, "removed": False}

    as_user(other)
    assert client.post("/api/notifications/unregister-token", json={"token": "tablet"}).json()["removed"] is False
    assert tokens(db, me) == ["tablet"], "nobody removes someone else's device"


def test_a_late_sign_out_does_not_remove_the_next_account(db):
    ns.register_device_token(db, "u1", "phone")
    ns.register_device_token(db, "u2", "phone")
    assert ns.unregister_device_token(db, "u1", "phone")["removed"] is False
    assert tokens(db, "u2") == ["phone"]

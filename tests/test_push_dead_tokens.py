"""
APNs answers that mean a stored device token is dead: 410 (Unregistered, ExpiredToken)
and 400 BadDeviceToken / DeviceTokenNotForTopic. The token record is removed, but only
while it still holds that token (a newer registration is kept). Other 400s keep it.
"""

import asyncio
import json

import pytest

from tests.v2_helpers import new_db

import notification_system as ns


class FakeResponse:
    def __init__(self, status, body=None, text=None):
        self.status_code = status
        self.text = text if text is not None else (json.dumps(body) if body is not None else "")
        self.headers = {"apns-id": "id-1"}


class FakeClient:
    def __init__(self, response, on_post=None):
        self.response = response
        self.on_post = on_post
        self.urls = []

    async def post(self, url, json=None, headers=None):
        self.urls.append(url)
        if self.on_post:
            self.on_post()
        return self.response


@pytest.fixture
def push(monkeypatch):
    db = new_db()
    db.device_tokens.insert_one({"userId": "u1", "token": "tok-old", "environment": "production"})

    def run(response, on_post=None):
        client = FakeClient(response, on_post)

        async def get_client(force_new=False):
            return client

        monkeypatch.setattr(ns, "_get_apns_client", get_client)
        monkeypatch.setattr(ns, "_generate_jwt_token", lambda: "jwt")
        result = asyncio.run(ns.send_push_notification(db, "u1", "Title", "Body"))
        return result, client

    return db, run


@pytest.mark.parametrize("reason", ["BadDeviceToken", "DeviceTokenNotForTopic"])
def test_a_dead_token_reason_removes_the_token(push, reason):
    db, run = push
    result, _ = run(FakeResponse(400, {"reason": reason}))
    assert result == {"success": False, "error": reason, "tokenRemoved": True}
    assert db.device_tokens.count_documents({"userId": "u1"}) == 0


@pytest.mark.parametrize("reason", ["Unregistered", "ExpiredToken"])
def test_410_removes_the_token(push, reason):
    db, run = push
    result, _ = run(FakeResponse(410, {"reason": reason}))
    assert result["error"] == "DeviceTokenExpired"
    assert db.device_tokens.count_documents({"userId": "u1"}) == 0


@pytest.mark.parametrize("response", [
    FakeResponse(400, {"reason": "PayloadTooLarge"}),
    FakeResponse(400, {"reason": "BadTopic"}),
    FakeResponse(400),
    FakeResponse(400, text="not json"),
])
def test_other_400s_keep_the_token(push, response):
    db, run = push
    result, _ = run(response)
    assert result["success"] is False
    assert "tokenRemoved" not in result
    assert db.device_tokens.count_documents({"userId": "u1", "token": "tok-old"}) == 1


def test_a_registration_made_meanwhile_is_kept(push):
    db, run = push

    def app_registers_again():
        db.device_tokens.update_one({"userId": "u1"}, {"$set": {"token": "tok-new", "environment": "sandbox"}})

    result, _ = run(FakeResponse(400, {"reason": "BadDeviceToken"}), on_post=app_registers_again)
    assert result["tokenRemoved"] is False
    assert db.device_tokens.find_one({"userId": "u1"})["token"] == "tok-new"


def test_a_410_never_removes_another_users_record(push):
    db, run = push
    db.device_tokens.insert_one({"userId": "u2", "token": "tok-old", "environment": "production"})
    run(FakeResponse(410, {"reason": "Unregistered"}))
    assert db.device_tokens.count_documents({"userId": "u2"}) == 1


def test_success_keeps_the_token_and_uses_the_stored_environment(push):
    db, run = push
    result, client = run(FakeResponse(200))
    assert result["success"] is True
    assert client.urls == ["https://api.push.apple.com/3/device/tok-old"]
    assert db.device_tokens.count_documents({"userId": "u1"}) == 1


def test_apns_reason_reads_only_a_string_reason():
    assert ns.apns_reason('{"reason": "BadDeviceToken"}') == "BadDeviceToken"
    assert ns.apns_reason('{"reason": 3}') == ""
    assert ns.apns_reason("[]") == ""
    assert ns.apns_reason("") == ""
    assert ns.apns_reason("<html>") == ""


# ======================== LOG LINES ========================

def test_the_log_names_the_push_and_only_the_end_of_the_token(push, monkeypatch, capsys):
    db, run = push
    db.device_tokens.update_one({"userId": "u1"}, {"$set": {"token": "f" * 58 + "abc123"}})
    for response in (FakeResponse(200), FakeResponse(400, {"reason": "BadTopic"}), FakeResponse(410)):
        run(response)
        line = capsys.readouterr().out
        assert "(no type) to u1, token …abc123" in line
        assert "fffabc123" not in line


def test_the_log_says_the_type_and_when_there_is_no_token(capsys):
    result = asyncio.run(ns.send_push_notification(new_db(), "u9", "T", "B", {"type": "team_invitation"}))
    assert result["success"] is False
    assert "(team_invitation) to u9: no device token registered" in capsys.readouterr().out


def test_push_log_lines_are_written_at_once(monkeypatch):
    calls = []
    monkeypatch.setattr("builtins.print", lambda *args, **kwargs: calls.append(kwargs))
    ns.log_push("x")
    assert calls == [{"flush": True}]

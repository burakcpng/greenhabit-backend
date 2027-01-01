"""Android pushes (FCM HTTP v1) against a fake Google: what is sent, retries, dead tokens, no secrets in the log."""

import asyncio
import json
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from tests.v2_helpers import new_db

import fcm
import notification_system as ns

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)        # made for this run only
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption()).decode()


def refusal(status, code, google="X"):
    return httpx.Response(status, json={"error": {"code": status, "status": google, "details": [
        {"@type": "type.googleapis.com/google.firebase.fcm.v1.FcmError", "errorCode": code}]}})


class Google:
    def __init__(self):
        self.logins, self.sends, self.answers = [], [], []

    def __call__(self, request):
        if request.url.host == "oauth2.googleapis.com":
            self.logins.append(parse_qs(request.content.decode()))
            return httpx.Response(200, json={"access_token": f"access-{len(self.logins)}", "expires_in": 3600})
        self.sends.append(request)
        answer = self.answers.pop(0) if self.answers else httpx.Response(200, json={"name": "projects/p/messages/1"})
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def google(monkeypatch):
    google = Google()
    monkeypatch.setenv(fcm.ENV_NAME, json.dumps({"project_id": "green-test", "client_email": "push@green-test.iam",
                                                 "private_key": PEM}))
    monkeypatch.setattr(fcm, "_access", None)
    monkeypatch.setattr(fcm, "_client", httpx.AsyncClient(transport=httpx.MockTransport(google)))

    async def no_wait(_):
        pass
    monkeypatch.setattr(fcm.asyncio, "sleep", no_wait)
    return google


def send(data=None, token="pixel-token"):
    return asyncio.run(fcm.send(token, "Team invitation", "Olga invited you to join Mill crew.", data))


def test_what_is_sent(google):
    assert send({"type": "team_invitation", "teamId": "t1", "count": 3, "none": None}) == {"success": True}
    request = google.sends[0]
    assert str(request.url) == "https://fcm.googleapis.com/v1/projects/green-test/messages:send"
    assert request.headers["authorization"] == "Bearer access-1"
    assert json.loads(request.content) == {"message": {
        "token": "pixel-token",
        "notification": {"title": "Team invitation", "body": "Olga invited you to join Mill crew."},
        "data": {"type": "team_invitation", "teamId": "t1", "count": "3"},
        "android": {"priority": "HIGH", "ttl": "86400s", "notification": {"channel_id": "updates"}}}}


def test_the_login_to_google_is_signed_and_used_again(google):
    send()
    send()
    assert len(google.logins) == 1
    claims = jwt.decode(google.logins[0]["assertion"][0], KEY.public_key(), algorithms=["RS256"], audience=fcm.TOKEN_URL)
    assert claims["iss"] == "push@green-test.iam" and claims["scope"] == fcm.SCOPE


def test_an_access_token_that_ended_early_is_renewed(google):
    google.answers = [refusal(401, "THIRD_PARTY_AUTH_ERROR", "UNAUTHENTICATED")]
    assert send()["success"] is True
    assert [r.headers["authorization"] for r in google.sends] == ["Bearer access-1", "Bearer access-2"]


def test_busy_or_unreachable_is_tried_three_times(google):
    google.answers = [refusal(503, "UNAVAILABLE"), httpx.ConnectError("no route")]
    assert send()["success"] is True
    google.answers = [refusal(503, "UNAVAILABLE")] * 3
    assert send() == {"success": False, "error": "UNAVAILABLE", "dead": False}


@pytest.mark.parametrize("answer, dead", [
    (refusal(404, "UNREGISTERED", "NOT_FOUND"), True), (refusal(403, "SENDER_ID_MISMATCH"), True),
    (refusal(400, "INVALID_ARGUMENT"), False), (httpx.Response(403, text="not json"), False)])
def test_refusals_are_not_tried_again(google, answer, dead):
    google.answers = [answer]
    result = send()
    assert result["success"] is False and result["dead"] is dead
    assert len(google.sends) == 1


@pytest.mark.parametrize("value", ["", "not json", "[]", '{"project_id": "p"}'])
def test_without_a_good_key_it_is_off(monkeypatch, value):
    monkeypatch.setenv(fcm.ENV_NAME, value)
    assert send() == {"success": False, "error": "NotConfigured", "dead": False}
    assert "off" in fcm.describe()


def test_the_startup_line_shows_the_project_and_no_secret(google):
    line = fcm.describe()
    assert "green-test" in line
    assert "PRIVATE" not in line and "iam" not in line


# ======================== WITH THE DEVICES ========================

class Apple:
    def __init__(self):
        self.urls = []

    async def post(self, url, json=None, headers=None):
        self.urls.append(url)
        return httpx.Response(200)


@pytest.fixture
def both(monkeypatch, google):
    db, apple = new_db(), Apple()
    ns.register_device_token(db, "u1", "iphone")
    ns.register_device_token(db, "u1", "pixel", platform="android")

    async def client(force_new=False):
        return apple
    monkeypatch.setattr(ns, "_get_apns_client", client)
    monkeypatch.setattr(ns, "_generate_jwt_token", lambda: "jwt")
    return db, apple


def push(db):
    return asyncio.run(ns.send_push_notification(db, "u1", "T", "B", {"type": "new_follower"}))


def test_the_iphone_gets_it_from_apple_and_the_android_phone_from_google(both, google, capsys):
    db, apple = both
    assert push(db)["success"] is True
    assert [u.rsplit("/", 1)[1] for u in apple.urls] == ["iphone"]
    assert json.loads(google.sends[0].content)["message"]["token"] == "pixel"
    log = capsys.readouterr().out
    assert "token …pixel via FCM" in log
    assert "access-1" not in log


def test_an_uninstalled_android_app_is_removed(both, google):
    db, _ = both
    google.answers = [refusal(404, "UNREGISTERED", "NOT_FOUND")]
    assert push(db)["success"] is True, "the iPhone still got it"
    assert [d["token"] for d in db.device_tokens.find({})] == ["iphone"]

"""
Pushes to Android phones through Firebase Cloud Messaging (HTTP v1 API).

Set up with one environment variable, FCM_SERVICE_ACCOUNT_JSON: the whole service account
key file from the Firebase console. Without it Android pushes are off and nothing else changes.
The key and the access token made from it are never logged.
"""

import asyncio
import json
import os
import time
from typing import Dict, Optional, Tuple

import httpx
import jwt

ENV_NAME = "FCM_SERVICE_ACCOUNT_JSON"
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
CHANNEL_ID = "updates"             # the same id in the Android app (PushChannel)
MAX_TRIES = 3
# Answers that mean this token will never work again (as with Apple: the device is removed).
DEAD_TOKEN_CODES = frozenset({"UNREGISTERED", "SENDER_ID_MISMATCH"})

_access: Optional[Tuple[str, float]] = None        # (token, when it ends)
_client: Optional[httpx.AsyncClient] = None


class NotConfigured(Exception):
    pass


def _account() -> Dict:
    raw = (os.getenv(ENV_NAME) or "").strip()
    if not raw:
        raise NotConfigured("not set")
    try:
        account = json.loads(raw)
    except ValueError:
        raise NotConfigured("not valid JSON") from None
    if not isinstance(account, dict) or any(not account.get(k) for k in ("project_id", "client_email", "private_key")):
        raise NotConfigured("not a service account key file")
    return account


def describe() -> str:
    """One line for the start-up log, without anything secret."""
    try:
        return f"✅ FCM (Android pushes) on: project={_account()['project_id']}"
    except NotConfigured as why:
        return f"ℹ️ FCM (Android pushes) off: {ENV_NAME} is {why}"


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=10.0)
    return _client


async def _access_token(account: Dict, fresh: bool = False) -> str:
    """Google's access token for the service account, kept until 5 minutes before it ends."""
    global _access
    now = time.time()
    if _access and not fresh and _access[1] - 300 > now:
        return _access[0]
    assertion = jwt.encode({"iss": account["client_email"], "scope": SCOPE, "aud": TOKEN_URL,
                            "iat": int(now), "exp": int(now) + 3600}, account["private_key"], algorithm="RS256")
    answer = await _http().post(TOKEN_URL, data={
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
    if answer.status_code != 200:
        raise RuntimeError(f"Google refused the service account ({answer.status_code})")
    body = answer.json()
    _access = (body["access_token"], now + int(body.get("expires_in", 3600)))
    return _access[0]


def message(token: str, title: str, body: str, data: Optional[Dict]) -> Dict:
    """Shown by Android itself when the app is closed; the data comes along with the tap."""
    return {"message": {
        "token": token,
        "notification": {"title": title, "body": body},
        # FCM accepts only text values here.
        "data": {str(k): str(v) for k, v in (data or {}).items() if v is not None},
        "android": {"priority": "HIGH", "ttl": "86400s", "notification": {"channel_id": CHANNEL_ID}},
    }}


def error_code(body_text: str) -> str:
    """FCM's own code (UNREGISTERED…), else Google's status (INVALID_ARGUMENT…), or ""."""
    try:
        error = json.loads(body_text or "{}").get("error") or {}
        for detail in error.get("details") or []:
            if detail.get("errorCode"):
                return str(detail["errorCode"])
        return str(error.get("status") or "")
    except (ValueError, AttributeError):
        return ""


async def send(token: str, title: str, body: str, data: Optional[Dict] = None) -> Dict:
    """
    {"success": True} or {"success": False, "error": <code>, "dead": <the token is gone for good>}.
    Busy or unreachable: three tries. Never raises.
    """
    try:
        account = _account()
    except NotConfigured:
        return {"success": False, "error": "NotConfigured", "dead": False}
    url = SEND_URL.format(project=account["project_id"])
    error, fresh = "", False
    for attempt in range(MAX_TRIES):
        try:
            access = await _access_token(account, fresh)
            fresh = False
            answer = await _http().post(url, json=message(token, title, body, data),
                                        headers={"Authorization": f"Bearer {access}"})
            if answer.status_code == 200:
                return {"success": True}
            error = error_code(answer.text) or str(answer.status_code)
            if error in DEAD_TOKEN_CODES:
                return {"success": False, "error": error, "dead": True}
            if answer.status_code == 401:
                fresh = True                       # the access token ended early: a new one
                continue
            if answer.status_code not in (429, 500, 503):
                return {"success": False, "error": error, "dead": False}
        except Exception as problem:
            error = type(problem).__name__
        if attempt < MAX_TRIES - 1:
            await asyncio.sleep(2 ** attempt)
    return {"success": False, "error": error, "dead": False}

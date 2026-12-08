"""
v2 follow-ups after step 1: /user page XSS, AI endpoint auth + rate limit,
server-owned creatorType, share category whitelist + rate limit, clamped
points when reading old share links.

Runs on mongomock (pip install -r requirements-dev.txt). Nothing leaves the process.
"""

import json
import os
import re
import sys
import uuid
from datetime import datetime
from urllib.parse import quote

os.environ.setdefault("JWT_SECRET", "test-secret-for-v2-followup-tests-0123456789abcdef")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
import pytest
from fastapi.testclient import TestClient

import habit_system
import notification_system
import server
from auth_system import get_current_user


# ======================== FIXTURES ========================

@pytest.fixture
def db():
    database = mongomock.MongoClient().greenhabit_v2_followups
    habit_system.ensure_habit_indexes(database)
    return database


@pytest.fixture
def user_id():
    # Unique per test: the rate limiter keeps in-memory state per user.
    return f"user-{uuid.uuid4()}"


@pytest.fixture
def client(db, user_id, monkeypatch):
    monkeypatch.setattr(server, "get_db", lambda: db)

    async def no_push(*args, **kwargs):
        return None

    monkeypatch.setattr(notification_system, "send_push_notification", no_push)
    server.app.dependency_overrides[get_current_user] = lambda: user_id
    yield TestClient(server.app)
    server.app.dependency_overrides.clear()


@pytest.fixture
def anonymous(db, monkeypatch):
    """A client with no auth override: the real get_current_user runs."""
    monkeypatch.setattr(server, "get_db", lambda: db)
    server.app.dependency_overrides.clear()
    return TestClient(server.app)


# ======================== 1. /user/{user_id} PAGE ========================

def _deep_link_from_page(html: str) -> str:
    match = re.search(r'<script type="application/json" id="gh-link">(.*?)</script>', html, re.S)
    assert match, "JSON data block missing"
    return json.loads(match.group(1))["deepLink"]


def _script_nonce(html: str) -> str:
    match = re.search(r'<script nonce="([^"]+)">', html)
    assert match, "nonce'd script missing"
    return match.group(1)


class TestUserProfilePage:
    # Payloads without "/" so the route matches and the page really renders.
    CRAFTED = [
        '";alert(1);"',                       # break out of a JS string
        '"><svg onload=alert(2)>',            # break out of the href attribute
        "x'onmouseover='alert(3)",            # single-quote attribute break
        "<script>alert(4)<\\script>",         # tag injection (backslash, not slash)
    ]

    @pytest.mark.parametrize("crafted", CRAFTED)
    def test_crafted_user_id_is_inert(self, anonymous, crafted):
        response = anonymous.get("/user/" + quote(crafted, safe=""))
        assert response.status_code == 200
        html = response.text
        assert crafted not in html                     # never echoed raw anywhere
        # Exactly the two script elements the page defines; nothing injected.
        assert html.count("<script") == 2
        # The redirect target is the URL-encoded id, recovered intact from JSON.
        assert _deep_link_from_page(html) == "greenhabit://user?id=" + quote(crafted, safe="")

    def test_no_raw_markup_from_the_id(self, anonymous):
        html = anonymous.get("/user/" + quote('"><svg onload=alert(2)>', safe="")).text
        assert "<svg" not in html and "onload=alert" not in html

    def test_ordinary_id_still_opens_the_app(self, anonymous):
        html = anonymous.get("/user/001234.abcdef-9_8").text
        assert 'href="greenhabit://user?id=001234.abcdef-9_8"' in html
        assert _deep_link_from_page(html) == "greenhabit://user?id=001234.abcdef-9_8"

    def test_script_reads_json_data_not_interpolated_code(self, anonymous):
        html = anonymous.get("/user/abc").text
        script = re.search(r'<script nonce="[^"]+">(.*?)</script>', html, re.S).group(1)
        assert "abc" not in script                     # the id never appears in code
        assert 'JSON.parse(document.getElementById("gh-link").textContent)' in script

    def test_csp_uses_a_fresh_nonce_matching_the_script(self, anonymous):
        first = anonymous.get("/user/abc")
        second = anonymous.get("/user/abc")
        for response in (first, second):
            csp = response.headers["content-security-policy"]
            nonce = _script_nonce(response.text)
            assert f"script-src 'nonce-{nonce}'" in csp
            assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
            assert "unsafe-inline" not in csp.split("script-src")[1]
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["referrer-policy"] == "no-referrer"
        assert _script_nonce(first.text) != _script_nonce(second.text)

    def test_json_for_html_cannot_close_the_script_element(self):
        encoded = server._json_for_html({"deepLink": "</script><script>alert(5)</script>&"})
        assert "<" not in encoded and ">" not in encoded and "&" not in encoded
        assert json.loads(encoded)["deepLink"] == "</script><script>alert(5)</script>&"


# ======================== 2. /ai/generate-tasks AUTH + RATE LIMIT ========================

class TestAiSuggestions:
    def test_requires_authentication(self, anonymous):
        assert anonymous.post("/api/ai/generate-tasks").status_code == 401

    def test_rejects_an_invalid_token(self, anonymous):
        response = anonymous.post("/api/ai/generate-tasks", headers={"Authorization": "Bearer not-a-token"})
        assert response.status_code == 401

    def test_rejects_legacy_user_id_header(self, anonymous):
        response = anonymous.post("/api/ai/generate-tasks", headers={"X-User-Id": "someone"})
        assert response.status_code == 401

    def test_authenticated_user_gets_suggestions(self, client):
        response = client.post("/api/ai/generate-tasks")
        assert response.status_code == 200 and response.json()["count"] >= 3

    def test_rate_limited_per_user(self, client, db, monkeypatch):
        from rate_limiter import RATE_LIMITS
        limit = RATE_LIMITS["ai_generate"]
        assert limit == {"requests": 30, "window_seconds": 3600}
        for _ in range(limit["requests"]):
            assert client.post("/api/ai/generate-tasks").status_code == 200
        assert client.post("/api/ai/generate-tasks").status_code == 429

        # The budget is per user: someone else is unaffected.
        server.app.dependency_overrides[get_current_user] = lambda: f"other-{uuid.uuid4()}"
        assert client.post("/api/ai/generate-tasks").status_code == 200


# ======================== 3. creatorType IS SERVER-OWNED ========================

class TestCreatorType:
    @pytest.mark.parametrize("sent", ["system", "user", "admin", None])
    def test_post_tasks_always_stores_user(self, db, client, sent):
        body = {"title": "My task", "details": "", "category": "Energy", "date": "2030-01-01"}
        if sent is not None:
            body["creatorType"] = sent
        response = client.post("/api/tasks", json=body)
        assert response.status_code == 201, response.text
        assert db.tasks.find_one({"id": response.json()["taskId"]})["creatorType"] == "user"

    def test_client_cannot_hide_its_task_as_system(self, db, client, user_id):
        """A forged "system" task would vanish from the profile list and show as "Green Habit"."""
        client.post("/api/tasks", json={"title": "Visible", "details": "", "category": "Energy",
                                        "date": "2030-01-01", "creatorType": "system"})
        listed = client.get("/api/tasks", params={"date": "2030-01-01"}).json()
        assert [(t["title"], t["creatorType"], t["creatorName"]) for t in listed] == [("Visible", "user", None)]

        from social_system import get_created_tasks
        assert [t["title"] for t in get_created_tasks(db, user_id)["tasks"]] == ["Visible"]

    def test_server_side_system_tasks_still_display_as_system(self, db, client, user_id):
        db.tasks.insert_one({"id": "sys-1", "userId": user_id, "title": "Catalog", "details": "",
                             "category": "Energy", "date": "2030-01-02", "creatorType": "system",
                             "isCompleted": False, "createdAt": datetime.utcnow()})
        listed = client.get("/api/tasks", params={"date": "2030-01-02"}).json()
        assert listed[0]["creatorType"] == "system" and listed[0]["creatorName"] == "Green Habit"

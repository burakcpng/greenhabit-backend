"""
2.1 move to Render Frankfurt (public_url.py): links we hand out use
PUBLIC_BASE_URL (default the Frankfurt service), and the old Oregon service
runs with REDIRECT_TO: everything 308s to Frankfurt except the AASA file and
/healthz, and the database is never opened.
"""

import asyncio

import pytest
from fastapi.testclient import TestClient

from tests.v2_helpers import new_db

import public_url
import server
import telegram_notifications

EU = "https://greenhabit-backend-eu.onrender.com"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("REDIRECT_TO", raising=False)


# ======================== PUBLIC_BASE_URL ========================

def test_default_is_the_frankfurt_service():
    assert public_url.public_base_url() == EU


@pytest.mark.parametrize("value, expected", [
    ("https://greenhabit.example.com", "https://greenhabit.example.com"),
    ("https://greenhabit.example.com/", "https://greenhabit.example.com"),
    ("  HTTPS://Greenhabit.Example.com ", "https://greenhabit.example.com"),
    ("http://greenhabit.example.com", EU),                      # never plain http
    ("https://greenhabit.example.com/api", EU),                 # origin only
    ("https://evil.example.com?x=1", EU),
    ("greenhabit.example.com", EU),
    ("", EU),
])
def test_public_base_url_override(monkeypatch, value, expected):
    monkeypatch.setenv("PUBLIC_BASE_URL", value)
    assert public_url.public_base_url() == expected


def test_join_page_links_to_the_public_host(monkeypatch):
    html = server._join_page_html("ABCD2345")
    assert f"app-argument={EU}/join/ABCD2345" in html
    assert "greenhabit-backend.onrender.com" not in html
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://greenhabit.example.com")
    assert "app-argument=https://greenhabit.example.com/join/ABCD2345" in server._join_page_html("ABCD2345")


def test_telegram_view_profile_uses_the_public_host(monkeypatch):
    sent = {}

    async def capture(message, buttons):
        sent["buttons"] = buttons
        return {"success": True}

    monkeypatch.setattr(telegram_notifications, "send_message_with_buttons", capture)
    asyncio.run(telegram_notifications.send_ugc_report_notification("rep", "own", "profile", "spam", "r1"))
    urls = [b["url"] for row in sent["buttons"] for b in row if "url" in b]
    assert urls == [f"{EU}/user/own"]


def test_no_old_host_left_in_code():
    import pathlib
    root = pathlib.Path(server.__file__).parent
    for path in list(root.glob("*.py")) + [root / "verify_demo_accounts.sh"]:
        assert "greenhabit-backend.onrender.com" not in path.read_text(encoding="utf-8"), path.name


# ======================== REDIRECT MODE (old Oregon service) ========================

@pytest.fixture
def old_service(monkeypatch):
    monkeypatch.setenv("REDIRECT_TO", EU)

    def no_db():
        raise AssertionError("redirect mode must not open the database")

    monkeypatch.setattr(server, "get_db", no_db)
    return TestClient(server.app)


@pytest.mark.parametrize("method, path", [
    ("get", "/api/me/challenges?status=active&date=2026-12-16"),
    ("post", "/api/auth/email-login"),
    ("delete", "/api/user/delete"),
    ("get", "/join/ABCD2345"),
    ("get", "/user/someone"),
    ("post", "/api/telegram/webhook"),
    ("get", "/docs"),
])
def test_everything_is_forwarded_with_308(old_service, method, path):
    response = getattr(old_service, method)(path, follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["location"] == EU + path


def test_post_body_is_not_read_or_answered(old_service):
    response = old_service.post("/api/photos", content=b"x" * 1000, follow_redirects=False,
                                headers={"Content-Type": "application/octet-stream"})
    assert response.status_code == 308 and response.headers["location"] == f"{EU}/api/photos"


def test_aasa_and_health_are_served_by_the_old_service(old_service):
    aasa = old_service.get("/.well-known/apple-app-site-association", follow_redirects=False)
    assert aasa.status_code == 200
    components = aasa.json()["applinks"]["details"][0]["components"]
    assert {c["/"] for c in components} == {"/user/*", "/join/*"}
    assert old_service.get("/healthz", follow_redirects=False).json() == {"ok": True}


def test_startup_skips_the_database_in_redirect_mode(old_service, capsys):
    server.startup_event()                        # get_db would raise
    assert "Redirect mode" in capsys.readouterr().out


@pytest.mark.parametrize("value", ["", "http://greenhabit-backend-eu.onrender.com", "https://x.example.com/api", "nope"])
def test_no_redirect_without_a_valid_target(monkeypatch, value):
    monkeypatch.setenv("REDIRECT_TO", value)
    database = new_db()
    monkeypatch.setattr(server, "get_db", lambda: database)
    response = TestClient(server.app).get("/healthz", follow_redirects=False)
    assert response.status_code == 200
    assert TestClient(server.app).get("/join/ABCD2345", follow_redirects=False).status_code == 200


def test_normal_service_does_not_redirect():
    client = TestClient(server.app)
    assert client.get("/join/ABCD2345", follow_redirects=False).status_code == 200


# ======================== HOSTED PRIVACY POLICY ========================

def test_hosted_privacy_policy_is_complete():
    """The App Store Connect URL points at this file (blob/main/Privacy%20Policy); same text as the app."""
    import pathlib
    root = pathlib.Path(server.__file__).parent
    text = (root / "Privacy Policy").read_text(encoding="utf-8")
    assert not (root / "PrivacyPolicy.txt").exists()
    assert "⟦CONFIRM" not in text and "Turkey" not in text
    for needle in ("Last updated:", "Frankfurt, Germany (European Union)", "## 7. Your Rights (GDPR)", "uoou.gov.cz",
                   "5.3 Telegram (Moderation)", "link previews turned off", "under the age of 16"):
        assert needle in text, needle

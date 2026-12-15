"""
The team join link https://<backend>/join/<CODE> (v2 M7).

With the app installed iOS opens it as a Universal Link (AASA lists /join/*).
Otherwise this fallback page shows the code and an App Store link, with the
same security headers as the share pages. The page never looks the code up.
"""

import pytest

from tests.v2_helpers import make_client, new_db, new_user_id, reset_auth

import server  # noqa: E402,F401  (after the helpers, which set JWT_SECRET)


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


@pytest.fixture
def client(monkeypatch):
    return make_client(monkeypatch, new_db(), new_user_id("me"))


def test_aasa_lists_join_links(client):
    components = client.get("/.well-known/apple-app-site-association").json()["applinks"]["details"][0]["components"]
    paths = [c["/"] for c in components]
    assert "/join/*" in paths
    assert "/user/*" in paths, "profile links stay"
    assert "/share/*" not in paths, "task share links are gone (challenges are shared in the app)"


def test_the_page_shows_the_code_and_the_app_store(client, monkeypatch):
    monkeypatch.delenv("APP_STORE_ID", raising=False)
    r = client.get("/join/abcd-2345")
    assert r.status_code == 200
    html = r.text
    assert "ABCD-2345" in html, "shown like the app shows it"
    assert 'href="greenhabit://join/ABCD2345"' in html
    assert "https://apps.apple.com/app/id6758354350" in html
    assert "noindex" in html


def test_same_security_headers_as_the_other_static_pages(client):
    import server
    r = client.get("/join/ABCD2345")
    for header in ("Content-Security-Policy", "X-Content-Type-Options", "Referrer-Policy"):
        assert r.headers[header] == server._SHARE_PAGE_HEADERS[header]
    assert "script-src" not in r.headers["Content-Security-Policy"], "no scripts at all"
    assert r.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("bad", ["ABCD234", "ABCD23450", "ABCD-I0O1", "<script>", "ab%22cd2345"])
def test_anything_that_cant_be_a_code_is_not_found(client, bad):
    r = client.get(f"/join/{bad}")
    assert r.status_code == 404
    assert "script" not in r.text.lower().replace("noscript", "")


def test_the_page_does_not_say_whether_a_code_exists(client):
    """Unknown and real codes get the same page: nothing to probe."""
    a = client.get("/join/ABCD2345").text.replace("ABCD-2345", "X").replace("ABCD2345", "X").replace("A B C D 2 3 4 5", "X")
    b = client.get("/join/WXYZ6789").text.replace("WXYZ-6789", "X").replace("WXYZ6789", "X").replace("W X Y Z 6 7 8 9", "X")
    assert a == b


def test_a_bad_app_store_id_setting_is_not_put_in_the_page(client, monkeypatch):
    monkeypatch.setenv("APP_STORE_ID", '1"><b>x')
    html = client.get("/join/ABCD2345").text
    assert "<b>x" not in html
    assert "id6758354350" in html

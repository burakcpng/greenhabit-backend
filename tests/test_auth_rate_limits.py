"""
Sign-up and login limits: a group on one Wi-Fi gets in, guessing one account's
password doesn't, and the address counted is the one Cloudflare vouches for.
"""

import bcrypt
import pytest
from fastapi.testclient import TestClient

from tests.v2_helpers import new_db, reset_auth

import rate_limiter
import server
from client_ip import client_ip

WIFI = "203.0.113.7"


@pytest.fixture
def client(monkeypatch):
    database = new_db()
    monkeypatch.setattr(server, "get_db", lambda: database)
    monkeypatch.setattr(rate_limiter, "_rate_limiter", rate_limiter.RateLimiter())
    monkeypatch.setenv("RENDER", "true")
    # The real cost (12 rounds) would only make these tests slow.
    salt = bcrypt.gensalt
    monkeypatch.setattr(server.bcrypt, "gensalt", lambda rounds=4: salt(rounds=4))
    monkeypatch.setattr(server, "_DUMMY_HASH", bcrypt.hashpw(b"x", salt(rounds=4)))
    reset_auth()
    yield TestClient(server.app)
    reset_auth()


def register(client, n, ip=WIFI, **headers):
    return client.post("/api/auth/email-register", headers={"CF-Connecting-IP": ip, **headers},
                       json={"email": f"v{n}@example.com", "password": "password-1", "username": f"Volunteer {n}"})


def login(client, email, password="password-1", ip=WIFI, **headers):
    return client.post("/api/auth/email-login", headers={"CF-Connecting-IP": ip, **headers},
                       json={"email": email, "password": password})


def test_twenty_volunteers_on_one_wifi_sign_up_and_log_in(client):
    for n in range(20):
        assert register(client, n).status_code == 201
        assert register(client, n).status_code == 409, "a second tap is answered, not limited"
    for n in range(20):
        assert login(client, f"v{n}@example.com", "wrong").status_code == 401
        assert login(client, f"v{n}@example.com").status_code == 200


def test_sign_ups_from_one_address_still_end(client):
    codes = [register(client, 0).status_code for _ in range(61)]
    assert codes[59] == 409 and codes[60] == 429
    refused = register(client, 1)
    assert refused.json()["detail"] == "Too many attempts from this network. Please wait a few minutes and try again."
    assert refused.headers["Retry-After"] == "600"
    assert register(client, 1, ip="198.51.100.4").status_code == 201, "another network isn't affected"


def test_logins_from_one_address_still_end(client):
    codes = [login(client, f"nobody{n}@example.com").status_code for n in range(61)]
    assert codes == [401] * 60 + [429]


def test_guessing_one_accounts_password_ends_sooner(client):
    register(client, 0)
    codes = [login(client, " V0@example.com", f"guess {n}").status_code for n in range(11)]
    assert codes == [401] * 10 + [429]
    refused = login(client, "v0@example.com")
    assert refused.status_code == 429, "however the email is written"
    assert refused.json()["detail"].startswith("Too many login attempts for this account.")
    register(client, 1)
    assert login(client, "v1@example.com").status_code == 200, "others on that Wi-Fi still get in"
    assert login(client, "v0@example.com", ip="198.51.100.4").status_code == 200, "nobody can lock the owner out elsewhere"


def test_a_made_up_forwarded_address_changes_nothing(client):
    codes = [login(client, "v0@example.com", ip=WIFI, **{"X-Forwarded-For": f"10.1.1.{n}"}).status_code for n in range(11)]
    assert codes[-1] == 429


class Asked:
    """Just what client_ip reads of a request."""
    def __init__(self, *header, peer="10.0.0.9"):
        from starlette.datastructures import Address, Headers
        self.headers = Headers(raw=[(b"cf-connecting-ip", h.encode()) for h in header])
        self.client = Address(peer, 1) if peer else None


@pytest.mark.parametrize("header, counted", [
    (["203.0.113.7"], "203.0.113.7"),
    ([" 203.0.113.7 "], "203.0.113.7"),
    (["::ffff:203.0.113.7"], "203.0.113.7"),
    (["2001:db8:1:2:aaaa::1"], "2001:db8:1:2::/64"),
    (["2001:db8:1:2:bbbb::9"], "2001:db8:1:2::/64"),
    ([], "10.0.0.9"),
    (["not an address"], "10.0.0.9"),
    (["203.0.113.7", "198.51.100.4"], "10.0.0.9"),
])
def test_the_address_on_render(monkeypatch, header, counted):
    monkeypatch.setenv("RENDER", "true")
    assert client_ip(Asked(*header)) == counted


def test_elsewhere_the_header_is_ignored(monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    assert client_ip(Asked("203.0.113.7", peer="192.168.1.5")) == "192.168.1.5"
    assert client_ip(Asked(peer=None)) == "unknown"

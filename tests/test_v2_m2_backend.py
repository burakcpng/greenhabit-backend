"""
iOS M2 backend changes:
  - /auth/ban-status never answers "not banned" when it couldn't check:
    503 (+ Retry-After) on a database outage, 500 on any other error.
  - Team reads are member-only: non-members get 404 (same as a missing team).
"""

import pytest
from pymongo.errors import ServerSelectionTimeoutError

from tests.v2_helpers import (add_profile, join_team, make_client, make_team, new_db, new_user_id,
                              reset_auth)

import server  # noqa: E402  (after the helpers, which set JWT_SECRET)
from db import DatabaseUnavailable  # noqa: E402


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


class _BrokenUsers:
    def __init__(self, error):
        self.error = error

    def find_one(self, *args, **kwargs):
        raise self.error


class _BrokenDB:
    def __init__(self, error):
        self.users = _BrokenUsers(error)


# ── /auth/ban-status ────────────────────────────────────────────────────────

def test_ban_status_reports_banned_and_not_banned(monkeypatch):
    database = new_db()
    user = new_user_id()
    add_profile(database, user)
    client = make_client(monkeypatch, database, user)
    assert client.get("/api/auth/ban-status").json()["isBanned"] is False
    database.users.update_one({"userId": user}, {"$set": {"isBanned": True}})
    body = client.get("/api/auth/ban-status").json()
    assert body["isBanned"] is True and body["appealUrl"].startswith("https://")


def test_ban_status_is_503_when_the_database_is_unreachable(monkeypatch):
    user = new_user_id()
    client = make_client(monkeypatch, new_db(), user)

    def unavailable():
        raise DatabaseUnavailable(7)

    monkeypatch.setattr(server, "get_db", unavailable)
    response = client.get("/api/auth/ban-status")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "7"
    assert "isBanned" not in response.json()


def test_ban_status_is_503_when_the_query_loses_the_connection(monkeypatch):
    user = new_user_id()
    client = make_client(monkeypatch, new_db(), user)
    monkeypatch.setattr(server, "get_db", lambda: _BrokenDB(ServerSelectionTimeoutError("no servers")))
    response = client.get("/api/auth/ban-status")
    assert response.status_code == 503
    assert "Retry-After" in response.headers
    assert "isBanned" not in response.json()


def test_ban_status_is_500_on_any_other_error_without_details(monkeypatch):
    user = new_user_id()
    client = make_client(monkeypatch, new_db(), user)
    monkeypatch.setattr(server, "get_db", lambda: _BrokenDB(RuntimeError("secret internals")))
    response = client.get("/api/auth/ban-status")
    assert response.status_code == 500
    assert "isBanned" not in response.json()
    assert "secret internals" not in response.text


# ── Team reads are member-only ──────────────────────────────────────────────

TEAM_READS = ["", "/stats", "/leaderboard", "/settings", "/challenges"]


@pytest.fixture
def team_setup(monkeypatch):
    database = new_db()
    owner, member, outsider = new_user_id("owner"), new_user_id("member"), new_user_id("outsider")
    for user in (owner, member, outsider):
        add_profile(database, user)
    team_id = make_team(database, owner)
    join_team(database, team_id, member)
    client = make_client(monkeypatch, database, owner)
    return client, team_id, owner, member, outsider


@pytest.mark.parametrize("path", TEAM_READS)
def test_members_can_read_the_team(team_setup, path):
    client, team_id, _owner, member, _outsider = team_setup
    server.app.dependency_overrides[server.get_current_user] = lambda: member
    assert client.get(f"/api/teams/{team_id}{path}").status_code == 200


@pytest.mark.parametrize("path", TEAM_READS)
def test_non_members_get_the_same_404_as_for_a_missing_team(team_setup, path):
    client, team_id, _owner, _member, outsider = team_setup
    server.app.dependency_overrides[server.get_current_user] = lambda: outsider
    response = client.get(f"/api/teams/{team_id}{path}")
    missing = client.get(f"/api/teams/no-such-team{path}")
    assert response.status_code == 404, response.text
    assert missing.status_code == 404
    assert response.json() == missing.json()


def test_join_code_is_hidden_from_non_members(team_setup):
    client, team_id, owner, _member, outsider = team_setup
    assert client.post(f"/api/teams/{team_id}/join-code").status_code == 200
    server.app.dependency_overrides[server.get_current_user] = lambda: outsider
    assert client.get(f"/api/teams/{team_id}/join-code").status_code == 404


def test_a_member_who_left_loses_read_access(team_setup):
    client, team_id, _owner, member, _outsider = team_setup
    server.app.dependency_overrides[server.get_current_user] = lambda: member
    assert client.get(f"/api/teams/{team_id}/stats").status_code == 200
    assert client.post(f"/api/teams/{team_id}/leave").status_code == 200
    assert client.get(f"/api/teams/{team_id}/stats").status_code == 404
    assert client.get(f"/api/teams/{team_id}/leaderboard").status_code == 404

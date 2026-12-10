"""
App 1.4 (the App Store version until 2.0 ships) must still decode the v2
server's ranking and team stats: its models require these legacy fields.
Remove this test together with the fields once 1.4 is gone.
"""

import pytest

from tests.v2_helpers import add_profile, make_client, make_team, new_db, new_user_id, reset_auth

import server  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


def test_ranking_rows_carry_tasks_completed(monkeypatch):
    db = new_db()
    me = new_user_id("me")
    add_profile(db, me, "Mia")
    client = make_client(monkeypatch, db, me)
    rows = client.get("/api/ranking").json()["rankings"]
    assert rows and all("tasksCompleted" in r and r["tasksCompleted"] == r["challengesCompleted"] for r in rows)
    nearby = client.get("/api/ranking/me").json()["nearbyUsers"]
    assert all("tasksCompleted" in r for r in nearby)


def test_team_stats_carry_the_1_4_fields(monkeypatch):
    db = new_db()
    me = new_user_id("me")
    add_profile(db, me, "Mia")
    team = make_team(db, me, "Kapr")
    client = make_client(monkeypatch, db, me)
    stats = client.get(f"/api/teams/{team}/stats").json()
    assert stats["tasksCompleted"] == stats["challengesCompleted"]
    assert stats["co2Saved"] == 0.0

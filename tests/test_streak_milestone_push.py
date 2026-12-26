"""
2.1: the streak milestone push (3, 7, 30 days) says "🔥 7-day streak!" / "7 days in a row.
Nice work, keep it going!", for a completed task and a completed challenge alike, once
per day (a second completion that day sends nothing). Before, it was sent only for tasks,
via asyncio.create_task in a plain-def endpoint (no event loop there), so it never went out.
"""

from datetime import timedelta

import pytest

from tests.v2_helpers import add_profile, make_client, new_db, new_user_id, reset_auth

import server  # noqa: F401  (after the helpers, which set JWT_SECRET)
import challenge_system as cs
import notification_prefs
import streak_system
from streak_system import milestone_push_text, user_today
from tests.test_badges import SEED, catalog


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


@pytest.fixture
def db():
    database = new_db()
    streak_system.ensure_streak_indexes(database)
    cs.upsert_seed(database, SEED["challenges"], scope="global")
    return database


@pytest.fixture
def me(db):
    uid = new_user_id("me")
    add_profile(db, uid, "Me")
    return uid


@pytest.fixture
def pushes(monkeypatch):
    sent = []

    async def fake_push(db, user_id, kind, title, body, *args, **kwargs):
        sent.append((user_id, kind, title, body))
        return True

    monkeypatch.setattr(notification_prefs, "push", fake_push)
    return sent


@pytest.fixture
def client(monkeypatch, db, me, pushes):
    return make_client(monkeypatch, db, me)


def streak_until_yesterday(db, user_id, days):
    """A streak of `days` that ended yesterday (as stored; older dates can't be recorded now)."""
    today = user_today("UTC")
    db.user_profiles.update_one({"userId": user_id}, {"$set": {
        "currentStreak": days, "longestStreak": days, "streakVersion": 1,
        "lastCompletedLocalDate": (today - timedelta(days=1)).isoformat(), "lastTimezoneIdentifier": "UTC"}})
    return today.isoformat()


def complete_task(client, today):
    task_id = client.post("/api/tasks", json={"title": "Run", "details": "", "category": "physical",
                                              "date": today}).json()["taskId"]
    return client.patch(f"/api/tasks/{task_id}", json={"isCompleted": True, "completionLocalDate": today,
                                                       "timezoneIdentifier": "UTC"}).json()


def complete_challenge(client, db, today, n=0):
    inst = client.post(f"/api/challenges/{catalog(db, n=n)['id']}/add").json()["instance"]
    return client.post(f"/api/me/challenges/{inst['id']}/complete",
                       json={"completionLocalDate": today, "timezoneIdentifier": "UTC"}).json()


def test_the_texts():
    assert milestone_push_text({"currentStreak": 7}) == ("🔥 7-day streak!", "7 days in a row. Nice work, keep it going!")
    assert milestone_push_text({"currentStreak": 3})[0] == "🔥 3-day streak!"
    assert milestone_push_text({"currentStreak": 30})[1] == "30 days in a row. Nice work, keep it going!"
    assert milestone_push_text({"currentStreak": 4}) is None
    assert milestone_push_text({"currentStreak": 7, "isDuplicate": True}) is None
    assert milestone_push_text(None) is None


def test_a_task_that_reaches_day_3_sends_it(db, me, client, pushes):
    today = streak_until_yesterday(db, me, 2)
    assert complete_task(client, today)["streakInfo"]["currentStreak"] == 3
    assert pushes == [(me, "streakMilestone", "🔥 3-day streak!", "3 days in a row. Nice work, keep it going!")]


def test_a_challenge_that_reaches_day_7_sends_it(db, me, client, pushes):
    today = streak_until_yesterday(db, me, 6)
    complete_challenge(client, db, today)
    assert [p[2] for p in pushes if p[1] == "streakMilestone"] == ["🔥 7-day streak!"]


def test_a_second_completion_that_day_sends_nothing_more(db, me, client, pushes):
    today = streak_until_yesterday(db, me, 2)
    complete_challenge(client, db, today, n=0)
    complete_task(client, today)
    complete_challenge(client, db, today, n=1)
    assert [p[2] for p in pushes if p[1] == "streakMilestone"] == ["🔥 3-day streak!"]


def test_other_days_send_nothing(db, me, client, pushes):
    today = streak_until_yesterday(db, me, 3)
    complete_task(client, today)                        # day 4
    assert [p for p in pushes if p[1] == "streakMilestone"] == []

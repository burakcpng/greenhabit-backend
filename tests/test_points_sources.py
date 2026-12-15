"""
Where points come from in v2: ONLY completed challenges (via the ledger).
Tasks and habits give nothing, the streak/category/early-bird bonuses are
gone, and achievements add nothing.
"""

import json
import os
from datetime import date, timedelta

import pytest

from tests.v2_helpers import add_profile, make_client, new_db, new_user_id, reset_auth

import challenge_system as cs
import points_ledger
import rewards_system

SEED = json.load(open(os.path.join(os.path.dirname(__file__), "..", "seed", "challenges_general.json"),
                      encoding="utf-8"))


def utc_today() -> str:
    """The day as the server sees it with tz=UTC (date.today() is the Mac's local day)."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).date().isoformat()


@pytest.fixture
def db():
    database = new_db()
    cs.upsert_seed(database, SEED["challenges"], scope="global")
    return database


@pytest.fixture
def user_id(db):
    uid = new_user_id()
    add_profile(db, uid, "Me")
    return uid


@pytest.fixture
def client(monkeypatch, db, user_id):
    yield make_client(monkeypatch, db, user_id)
    reset_auth()


def complete_task(client, task_id, day):
    return client.patch(f"/api/tasks/{task_id}", json={"isCompleted": True, "completionLocalDate": day,
                                                       "timezoneIdentifier": "UTC"})


class TestTasksAndHabitsGiveNothing:
    def test_completing_a_task(self, db, client, user_id):
        today = utc_today()
        task_id = client.post("/api/tasks", json={"title": "t", "details": "", "category": "other",
                                                  "date": today}).json()["taskId"]
        body = complete_task(client, task_id, today).json()
        assert "rewards" not in body and body["streakInfo"]["currentStreak"] == 1
        stored = db.tasks.find_one({"id": task_id})
        assert {"earnedPoints", "bonuses", "points"}.isdisjoint(stored)
        assert db.points_ledger.count_documents({}) == 0

    def test_completing_a_habit_instance(self, db, client, user_id):
        client.post("/api/habits?tz=UTC", json={"title": "h", "category": "other", "recurrence": {"type": "daily"}})
        today = utc_today()
        instance = client.get("/api/tasks", params={"date": today, "tz": "UTC"}).json()[0]
        assert complete_task(client, instance["id"], today).status_code == 200
        assert db.points_ledger.count_documents({}) == 0

    def test_uncompleting_and_deleting_tasks_touch_no_points(self, db, client, user_id):
        today = utc_today()
        task_id = client.post("/api/tasks", json={"title": "t", "details": "", "category": "other",
                                                  "date": today}).json()["taskId"]
        complete_task(client, task_id, today)
        client.patch(f"/api/tasks/{task_id}", json={"isCompleted": False})
        client.delete(f"/api/tasks/{task_id}")
        assert db.points_ledger.count_documents({}) == 0
        assert "totalPoints" not in db.user_profiles.find_one({"userId": user_id})

    def test_reward_functions_are_gone(self):
        assert not hasattr(rewards_system, "calculate_rewards")
        assert not hasattr(rewards_system, "sync_user_points")


class TestNoBonuses:
    def test_challenge_points_are_exact_despite_streak_category_and_time(self, db, client, user_id):
        from streak_system import record_completion
        for back in range(5, 0, -1):          # a 5-day streak before today
            record_completion(db, user_id, (date.today() - timedelta(days=back)).isoformat(), "UTC")
        physical = list(db.challenges.find({"category": "physical"}).limit(2))
        expected = 0
        for doc in physical:                  # two of the same category on the same day
            inst = client.post(f"/api/challenges/{doc['id']}/add").json()["instance"]
            body = client.post(f"/api/me/challenges/{inst['id']}/complete",
                               json={"timezoneIdentifier": "UTC"}).json()
            assert body["pointsAwarded"] == doc["points"]
            assert body["streakInfo"]["currentStreak"] >= 3     # the old streak bonus would have applied
            expected += doc["points"]
        assert points_ledger.total_points(db, user_id) == expected
        assert sorted(e["amount"] for e in db.points_ledger.find({})) == sorted(d["points"] for d in physical)


class TestAchievementsGiveNothing:
    def test_unlocking_does_not_change_the_total(self, db, client, user_id):
        doc = db.challenges.find_one({"seedKey": "G1"})
        inst = client.post(f"/api/challenges/{doc['id']}/add").json()["instance"]
        body = client.post(f"/api/me/challenges/{inst['id']}/complete").json()
        assert "first_challenge" in [b["id"] for b in body["newBadges"]]
        assert body["totalPoints"] == doc["points"] == points_ledger.total_points(db, user_id)
        assert client.get("/api/achievements").status_code == 200
        assert client.get("/api/badges").status_code == 200
        assert points_ledger.total_points(db, user_id) == doc["points"]

"""
v2 step 2: one category system. Tasks, habits, every share type and challenges
use the 8 challenge categories; the old eco list is gone.
"""

import json
import os

import pytest

from tests.v2_helpers import add_profile, make_client, make_team, join_team, new_db, new_user_id, reset_auth

import challenge_system
import server

SEED_FILE = os.path.join(os.path.dirname(__file__), "..", "seed", "challenges_general.json")
ALL = [key for key, _ in challenge_system.CHALLENGE_CATEGORIES]
NEW = [key for key, _ in challenge_system.USER_CATEGORIES]        # what people can pick (no "friends")
OLD = ["Energy", "Water", "Waste", "Transport", "Food", "Digital", "Social", "Other"]


@pytest.fixture
def db():
    return new_db()


@pytest.fixture
def user_id():
    return new_user_id()


@pytest.fixture
def client(monkeypatch, db, user_id):
    yield make_client(monkeypatch, db, user_id)
    reset_auth()


class TestCategoryList:
    def test_nine_fixed_categories(self):
        assert ALL == ["physical", "night_nature_camping", "travel_culture", "social_home",
                       "food_cooking", "fun_games_performance", "calm_mental", "friends", "other"]
        assert NEW == [key for key in ALL if key != "friends"]
        assert challenge_system.DEFAULT_CATEGORY == "other"

    def test_names_match_the_seed_file(self):
        doc = json.load(open(SEED_FILE, encoding="utf-8"))
        assert [(c["key"], c["name"]) for c in doc["categories"]] == challenge_system.CHALLENGE_CATEGORIES

    def test_server_whitelist_is_the_challenge_list(self):
        assert server._ALLOWED_TASK_CATEGORIES == set(NEW)


class TestTasksHabitsShares:
    @pytest.mark.parametrize("category", NEW)
    def test_tasks_and_habits_accept_new_categories(self, client, category):
        task = client.post("/api/tasks", json={"title": "t", "details": "", "category": category})
        habit = client.post("/api/habits?tz=UTC", json={"title": "h", "category": category,
                                                         "recurrence": {"type": "daily"}})
        assert task.status_code == 201, task.text
        assert habit.status_code == 201, habit.text

    @pytest.mark.parametrize("category", OLD + ["friends"])
    def test_tasks_and_habits_reject_old_categories_and_friends(self, client, category):
        task = client.post("/api/tasks", json={"title": "t", "details": "", "category": category})
        habit = client.post("/api/habits?tz=UTC", json={"title": "h", "category": category,
                                                         "recurrence": {"type": "daily"}})
        assert task.status_code == 422 and habit.status_code == 422


class TestPreferences:
    def test_default_interests_are_the_new_categories(self, client):
        assert client.get("/api/preferences").json()["interests"] == NEW

    def test_interests_must_be_categories(self, client):
        assert client.put("/api/preferences", json={"interests": ["Gardening"]}).status_code == 422
        ok = client.put("/api/preferences", json={"interests": ["physical", "physical", "other"]})
        assert ok.status_code == 200 and ok.json()["interests"] == ["physical", "other"]


class TestLegacyInterestNames:
    """Accounts from before v2 can still have the old eco names saved ("Energy", "Water", ...)."""

    OLD = ["Energy", "Water", "Waste", "Transport", "Food", "Digital", "Social", "Other"]

    def _old_account(self, db, user_id, interests):
        db.preferences.insert_one({"userId": user_id, "country": "🇹🇷 Turkey",
                                   "interests": interests, "language": "en"})

    def test_get_leaves_the_old_names_out_without_writing(self, client, db, user_id):
        self._old_account(db, user_id, ["Energy", "physical", "Water", "calm_mental"])
        assert client.get("/api/preferences").json()["interests"] == ["physical", "calm_mental"]
        saved = db.preferences.find_one({"userId": user_id})["interests"]
        assert saved == ["Energy", "physical", "Water", "calm_mental"], "GET writes nothing"

    def test_get_with_only_old_names_gives_an_empty_list(self, client, db, user_id):
        self._old_account(db, user_id, self.OLD)
        body = client.get("/api/preferences").json()
        assert body["interests"] == [] and body["country"] == "🇹🇷 Turkey"

    def test_put_ignores_old_names_and_saves_the_rest(self, client, db, user_id):
        # What the old Edit Profile sent: the invisible old names plus the new picks.
        self._old_account(db, user_id, ["Energy", "Water"])
        r = client.put("/api/preferences",
                       json={"country": "🇹🇷 Turkey", "interests": ["Energy", "Water", "food_cooking", "friends"],
                             "language": "en"})
        assert r.status_code == 200
        assert r.json()["interests"] == ["food_cooking", "friends"]
        assert db.preferences.find_one({"userId": user_id})["interests"] == ["food_cooking", "friends"]

    def test_put_with_only_old_names_keeps_what_is_saved(self, client, db, user_id):
        self._old_account(db, user_id, ["Energy", "physical"])
        r = client.put("/api/preferences", json={"interests": ["Energy", "Water"]})
        assert r.status_code == 200 and r.json()["interests"] == ["physical"]
        assert db.preferences.find_one({"userId": user_id})["interests"] == ["Energy", "physical"]

    def test_unknown_names_that_were_never_categories_still_get_422(self, client):
        r = client.put("/api/preferences", json={"interests": ["Energy", "Gardening"]})
        assert r.status_code == 422 and "Gardening" in r.json()["detail"]

    def test_the_new_lowercase_other_is_not_an_old_name(self, client):
        r = client.put("/api/preferences", json={"interests": ["other"]})
        assert r.status_code == 200 and r.json()["interests"] == ["other"]

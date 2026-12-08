"""
Completing challenges: one-time, points only through the ledger (0 for your
own challenge, capped for other users'), streak day, achievements (no points),
photo reference, rate limit, concurrency and the repair tool.
"""

import json
import os
import threading
from datetime import datetime

import pytest

from tests.v2_helpers import add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import challenge_system as cs
import points_ledger

SEED = json.load(open(os.path.join(os.path.dirname(__file__), "..", "seed", "challenges_general.json"),
                      encoding="utf-8"))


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


def catalog(db, key):
    return db.challenges.find_one({"seedKey": key})


def add(client, challenge_id):
    return client.post(f"/api/challenges/{challenge_id}/add").json()["instance"]


def complete(client, instance_id, **body):
    return client.post(f"/api/me/challenges/{instance_id}/complete", json=body or None)


class TestPoints:
    def test_catalog_challenge_pays_its_points_through_the_ledger(self, db, client, user_id):
        g5 = catalog(db, "G5")
        inst = add(client, g5["id"])
        response = complete(client, inst["id"], completionLocalDate="2030-01-02", timezoneIdentifier="Europe/Istanbul")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["pointsAwarded"] == g5["points"] and body["totalPoints"] == g5["points"] and body["level"] == 1
        assert body["instance"]["status"] == "completed" and body["instance"]["completionLocalDate"] == "2030-01-02"

        entry = db.points_ledger.find_one({"userId": user_id})
        assert entry["amount"] == g5["points"] and entry["reason"] == "challenge_completion"
        assert entry["idempotencyKey"] == f"challenge_completion:{inst['id']}"
        assert entry["refs"] == {"challengeId": g5["id"], "instanceId": inst["id"], "sourceScope": "global",
                                 "sourceCreatorId": None, "teamId": None}

    def test_total_comes_from_the_ledger_only(self, db, client, user_id):
        db.user_profiles.update_one({"userId": user_id}, {"$set": {"totalPoints": 9999}})
        inst = add(client, catalog(db, "G5")["id"])
        body = complete(client, inst["id"]).json()
        assert body["totalPoints"] == catalog(db, "G5")["points"]
        assert db.user_profiles.find_one({"userId": user_id})["totalPoints"] == 9999      # never written

    def test_own_challenge_pays_zero(self, db, client, user_id):
        created = client.post("/api/challenges", json={"title": "Mine", "description": "d",
                                                       "category": "physical", "points": 10}).json()
        body = complete(client, created["instance"]["id"]).json()
        assert body["pointsAwarded"] == 0 and body["totalPoints"] == 0
        assert db.points_ledger.find_one({"userId": user_id})["amount"] == 0     # still recorded

    def test_edited_catalog_challenge_is_own_and_pays_zero(self, db, client):
        g5 = catalog(db, "G5")
        created = client.post("/api/challenges", json={"title": g5["title"] + "!", "description": g5["description"],
                                                       "category": g5["category"], "points": 10,
                                                       "templateId": g5["id"]}).json()
        assert complete(client, created["instance"]["id"]).json()["pointsAwarded"] == 0

    def test_other_users_challenge_is_capped(self, db, client, user_id):
        creator = new_user_id("creator")
        add_profile(db, creator, "Creator")
        as_user(creator)
        theirs = client.post("/api/challenges", json={"title": "Theirs", "description": "d",
                                                      "category": "physical", "points": 10}).json()["challenge"]
        as_user(user_id)
        inst = add(client, theirs["id"])
        body = complete(client, inst["id"]).json()
        assert body["pointsAwarded"] == 3
        assert db.points_ledger.find_one({"userId": user_id})["refs"]["sourceCreatorId"] == creator
        assert points_ledger.total_points(db, creator) == 0          # no creator rewards yet

    def test_team_challenge_pays_its_points(self, db, client, user_id):
        owner = new_user_id("owner")
        add_profile(db, owner, "Owner")
        team_id = make_team(db, owner)
        join_team(db, team_id, user_id)
        db.challenges.insert_one({"id": "tc1", "title": "Team", "description": "d", "points": 8,
                                  "category": "social_home", "scope": "team", "teamId": team_id,
                                  "hidden": False, "sortOrder": 0, "createdAt": datetime.utcnow()})
        inst = add(client, "tc1")
        body = complete(client, inst["id"]).json()
        assert body["pointsAwarded"] == 8
        assert db.points_ledger.find_one({"userId": user_id})["refs"]["teamId"] == team_id

    def test_seed_edits_do_not_change_frozen_points(self, db, client):
        inst = add(client, catalog(db, "G5")["id"])
        db.challenges.update_one({"seedKey": "G5"}, {"$set": {"points": 10}})
        assert complete(client, inst["id"]).json()["pointsAwarded"] == inst["points"]


class TestOneTime:
    def test_second_completion_is_rejected(self, db, client, user_id):
        inst = add(client, catalog(db, "G5")["id"])
        assert complete(client, inst["id"]).status_code == 200
        assert complete(client, inst["id"]).status_code == 409
        assert db.points_ledger.count_documents({"userId": user_id}) == 1

    def test_concurrent_completions_pay_once(self, db, client, user_id):
        inst = add(client, catalog(db, "G5")["id"])
        outcomes = []

        def attempt():
            try:
                cs.complete_instance(db, user_id, inst["id"])
                outcomes.append("ok")
            except cs.ChallengeError as e:
                outcomes.append(e.status_code)

        threads = [threading.Thread(target=attempt) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert outcomes.count("ok") == 1 and outcomes.count(409) == 7
        assert db.points_ledger.count_documents({"userId": user_id}) == 1

    def test_hidden_challenge_cannot_be_completed(self, db, client, user_id):
        inst = add(client, catalog(db, "G5")["id"])
        db.challenges.update_one({"seedKey": "G5"}, {"$set": {"hidden": True}})
        assert complete(client, inst["id"]).status_code == 404
        assert db.points_ledger.count_documents({}) == 0

    def test_someone_elses_instance(self, db, client):
        inst = add(client, catalog(db, "G5")["id"])
        as_user(new_user_id("other"))
        assert complete(client, inst["id"]).status_code == 404

    def test_crash_between_state_and_ledger_is_repairable(self, db, client, user_id, monkeypatch):
        inst = add(client, catalog(db, "G5")["id"])

        def crash(*args, **kwargs):
            raise RuntimeError("process died")

        monkeypatch.setattr(points_ledger, "record_entry", crash)
        with pytest.raises(RuntimeError):
            cs.complete_instance(db, user_id, inst["id"])
        monkeypatch.undo()
        assert db.user_challenges.find_one({"id": inst["id"]})["status"] == "completed"
        assert db.points_ledger.count_documents({}) == 0
        assert points_ledger.repair_missing_completion_entries(db) == [inst["id"]]
        assert points_ledger.total_points(db, user_id) == catalog(db, "G5")["points"]


class TestCompletionDetails:
    def test_photo_ref_is_stored_for_the_owner(self, db, client):
        inst = add(client, catalog(db, "G5")["id"])
        body = complete(client, inst["id"], photoRef="ABC-123.jpg").json()
        assert body["instance"]["photoRef"] == "ABC-123.jpg"

    @pytest.mark.parametrize("body", [{"photoRef": ""}, {"photoRef": "x" * 301}, {"completionLocalDate": "2030-13-01"}])
    def test_invalid_details(self, db, client, body):
        inst = add(client, catalog(db, "G5")["id"])
        assert complete(client, inst["id"], **body).status_code == 422
        assert db.user_challenges.find_one({"id": inst["id"]})["status"] == "active"
        assert db.points_ledger.count_documents({}) == 0

    def test_counts_as_a_streak_day(self, db, client, user_id):
        from streak_system import user_today
        inst = add(client, catalog(db, "G5")["id"])
        body = complete(client, inst["id"], timezoneIdentifier="UTC").json()
        assert body["streakInfo"]["currentStreak"] == 1
        assert db.habit_completions.count_documents({"userId": user_id,
                                                      "completion_local_date": user_today("UTC").isoformat()}) == 1

    def test_achievements_unlock_but_give_no_points(self, db, client, user_id):
        inst = add(client, catalog(db, "G1")["id"])
        body = complete(client, inst["id"]).json()
        assert "first_task" in [a["id"] for a in body["newAchievements"]]
        assert body["totalPoints"] == catalog(db, "G1")["points"]         # achievement points not added
        assert "first_task" in db.user_profiles.find_one({"userId": user_id})["unlockedAchievements"]

    def test_old_category_achievements_stay_locked(self, db, client, user_id):
        for n in range(1, 9):     # every category, 8 completions
            inst = add(client, db.challenges.find_one({"category": cs.CHALLENGE_CATEGORIES[n - 1][0]})["id"])
            complete(client, inst["id"])
        unlocked = set(db.user_profiles.find_one({"userId": user_id})["unlockedAchievements"])
        assert not unlocked & {"eco_generalist", "energy_specialist", "water_specialist",
                               "waste_specialist", "transport_specialist"}

    def test_empty_body_is_fine(self, db, client):
        inst = add(client, catalog(db, "G5")["id"])
        assert client.post(f"/api/me/challenges/{inst['id']}/complete").status_code == 200

    def test_rate_limited(self, db, client):
        from rate_limiter import RATE_LIMITS
        limit = RATE_LIMITS["challenge_complete"]["requests"]
        instances = [add(client, c["id"]) for c in db.challenges.find({}).limit(limit + 1)]
        for inst in instances[:limit]:
            assert complete(client, inst["id"]).status_code == 200
        assert complete(client, instances[limit]["id"]).status_code == 429

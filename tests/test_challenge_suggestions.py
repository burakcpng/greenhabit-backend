"""
GET /challenges/suggestions (replaces /ai/generate-tasks): random catalog and
team challenges the user hasn't added, never hidden ones; auth and rate limit.
"""

import json
import os
import random

import pytest
from fastapi.testclient import TestClient

from tests.v2_helpers import add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import challenge_system as cs
import server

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


def suggest(client, **params):
    return client.get("/api/challenges/suggestions", params=params)


class TestSuggestions:
    def test_default_three_distinct_catalog_challenges(self, client):
        body = suggest(client).json()
        assert body["count"] == 3 and len({c["id"] for c in body["challenges"]}) == 3
        assert all(c["scope"] == "global" and "seedKey" not in c for c in body["challenges"])

    def test_limit_and_category(self, client):
        calm = suggest(client, category="calm_mental", limit=10).json()["challenges"]
        assert len(calm) == 10 and {c["category"] for c in calm} == {"calm_mental"}
        other = suggest(client, category="other", limit=10).json()["challenges"]
        assert len(other) == 10 and {c["category"] for c in other} == {"other"}   # 17 "other" in the catalog

    @pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 11}, {"category": "Energy"}])
    def test_validation(self, client, params):
        assert suggest(client, **params).status_code == 422

    def test_excludes_added_challenges_in_any_status(self, db, client, user_id):
        night = [c for c in db.challenges.find({"category": "night_nature_camping"})]
        assert len(night) == 4
        for doc in night[:3]:
            client.post(f"/api/challenges/{doc['id']}/add")
        db.user_challenges.update_one({"challengeId": night[0]["id"]}, {"$set": {"status": "completed"}})
        ids = {c["id"] for c in suggest(client, category="night_nature_camping", limit=10).json()["challenges"]}
        assert ids == {night[3]["id"]}

    def test_excludes_hidden_challenges(self, db, client):
        night = list(db.challenges.find({"category": "night_nature_camping"}))
        db.challenges.update_many({"id": {"$in": [d["id"] for d in night[:3]]}}, {"$set": {"hidden": True}})
        for _ in range(5):
            ids = {c["id"] for c in suggest(client, category="night_nature_camping", limit=10).json()["challenges"]}
            assert ids == {night[3]["id"]}

    def test_includes_my_teams_challenges_but_not_other_teams_or_user_ones(self, db, client, user_id):
        owner, stranger = new_user_id("owner"), new_user_id("stranger")
        add_profile(db, owner, "Owner")
        add_profile(db, stranger, "Stranger")
        my_team = make_team(db, owner)
        join_team(db, my_team, user_id)
        other_team = make_team(db, stranger, "Other")
        base = {"description": "d", "points": 5, "category": "other", "hidden": False, "sortOrder": 0}
        db.challenges.insert_one({"id": "mine-team", "title": "Mine", "scope": "team", "teamId": my_team, **base})
        db.challenges.insert_one({"id": "other-team", "title": "Other", "scope": "team", "teamId": other_team, **base})
        db.challenges.insert_one({"id": "user-made", "title": "User", "scope": "user", "creatorId": stranger, **base})
        ids = {c["id"] for c in suggest(client, category="other", limit=10).json()["challenges"]}
        ids |= {c["id"] for _ in range(30) for c in suggest(client, category="other", limit=10).json()["challenges"]}
        catalog_other = {d["id"] for d in db.challenges.find({"scope": "global", "category": "other"})}
        assert ids == {"mine-team"} | catalog_other

    def test_nothing_left_returns_an_empty_list(self, db, client):
        for doc in db.challenges.find({"category": "other"}):
            client.post(f"/api/challenges/{doc['id']}/add")
        assert suggest(client, category="other").json() == {"challenges": [], "count": 0}

    def test_is_random(self, db, user_id):
        picks = {tuple(sorted(c["id"] for c in cs.suggest_challenges(db, user_id, limit=3, rng=random.Random(seed))))
                 for seed in range(10)}
        assert len(picks) > 1


class TestAuthAndRateLimit:
    def test_requires_authentication(self, db, monkeypatch):
        monkeypatch.setattr(server, "get_db", lambda: db)
        reset_auth()
        assert TestClient(server.app).get("/api/challenges/suggestions").status_code == 401

    def test_rate_limited_per_user(self, client):
        from rate_limiter import RATE_LIMITS
        limit = RATE_LIMITS["challenge_suggest"]["requests"]
        for _ in range(limit):
            assert suggest(client).status_code == 200
        assert suggest(client).status_code == 429
        as_user(new_user_id("other"))
        assert suggest(client).status_code == 200

    def test_old_endpoint_is_gone(self, client):
        assert client.post("/api/ai/generate-tasks").status_code == 404

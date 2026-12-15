"""
2.1 friend challenges in the catalog (PR 2): the "friends" category, the
requiresFriend flag, the X-Client-Features header that keeps them away from
older apps, and the rule that a friend challenge is never done solo (409
{"detail", "code": "requires_friend"}). The invite / confirm flow comes later.
"""

import json
import os
from datetime import datetime

import pytest

from tests.v2_helpers import add_profile, make_client, make_team, new_db, new_user_id, reset_auth

import badge_system as bs
import challenge_system as cs

SEED = json.load(open(os.path.join(os.path.dirname(__file__), "..", "seed", "challenges_general.json"),
                      encoding="utf-8"))
FEATURES = {"X-Client-Features": "friend-challenges"}


@pytest.fixture
def db():
    database = new_db()
    cs.upsert_seed(database, SEED["challenges"], scope="global")
    return database


@pytest.fixture
def me(db):
    uid = new_user_id("me")
    add_profile(db, uid, "Me")
    return uid


@pytest.fixture
def client(monkeypatch, db, me):
    yield make_client(monkeypatch, db, me)
    reset_auth()


def seeded(db, key):
    return db.challenges.find_one({"seedKey": key})


def assert_requires_friend(response):
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "requires_friend" and "friend" in body["detail"]


# ---------------- what each app sees ----------------

def test_header_parsing():
    assert cs.client_supports_friend_challenges("friend-challenges")
    assert cs.client_supports_friend_challenges("photos, Friend-Challenges ")
    assert not cs.client_supports_friend_challenges(None)
    assert not cs.client_supports_friend_challenges("")
    assert not cs.client_supports_friend_challenges("friend-challenges-v0")


def test_categories_include_friends_only_for_apps_that_know_them(client):
    old = [c["key"] for c in client.get("/api/challenges/categories").json()["categories"]]
    new = client.get("/api/challenges/categories", headers=FEATURES).json()["categories"]
    assert "friends" not in old and len(old) == 8
    assert [c["key"] for c in new] == old[:-1] + ["friends", "other"]
    assert {"key": "friends", "name": "With friends"} in new


def test_catalog_hides_friend_challenges_from_older_apps(client):
    old = client.get("/api/challenges").json()["challenges"]
    new = client.get("/api/challenges", headers=FEATURES).json()["challenges"]
    assert len(old) == 83 and not any(c["requiresFriend"] for c in old)
    friend = [c for c in new if c["requiresFriend"]]
    assert len(new) == 121 and len(friend) == 38
    assert all(c["category"] == "friends" for c in friend)
    assert client.get("/api/challenges", params={"category": "friends"}).json()["count"] == 0
    assert client.get("/api/challenges", params={"category": "friends"}, headers=FEATURES).json()["count"] == 38


def test_suggestions_never_offer_a_friend_challenge(client):
    for _ in range(15):
        response = client.get("/api/challenges/suggestions", params={"limit": 10}, headers=FEATURES)
        assert response.status_code == 200
        assert not any(c["requiresFriend"] for c in response.json()["challenges"])
    friends_only = client.get("/api/challenges/suggestions", params={"category": "friends"}, headers=FEATURES)
    assert friends_only.json()["count"] == 0


# ---------------- never solo ----------------

def test_a_friend_challenge_cant_be_added_alone(client, db, me):
    assert_requires_friend(client.post(f"/api/challenges/{seeded(db, 'F1')['id']}/add"))
    assert db.user_challenges.count_documents({"userId": me}) == 0
    assert client.post(f"/api/challenges/{seeded(db, 'G1')['id']}/add").status_code == 200


def test_an_instance_of_a_friend_challenge_cant_be_completed_alone(client, db, me):
    """However it got there (an older server, a later invite flow), solo completion is refused."""
    f1 = seeded(db, "F1")
    instance = cs._new_instance(f1, me, datetime.utcnow())
    assert instance["requiresFriend"] is True
    db.user_challenges.insert_one(instance)
    assert_requires_friend(client.post(f"/api/me/challenges/{instance['id']}/complete"))
    # no flag on the instance (added before 2.1): the source challenge decides
    db.user_challenges.update_one({"id": instance["id"]}, {"$unset": {"requiresFriend": ""}})
    assert_requires_friend(client.post(f"/api/me/challenges/{instance['id']}/complete"))
    assert db.user_challenges.find_one({"id": instance["id"]})["status"] == "active"
    assert db.points_ledger.count_documents({"userId": me}) == 0


def test_other_errors_keep_the_plain_detail(client):
    response = client.post("/api/challenges/nope/add")
    assert response.status_code == 404 and response.json() == {"detail": "Challenge not found"}


def test_a_friend_challenge_cant_be_shared(client, db, me):
    friend = new_user_id("friend")
    add_profile(db, friend, "Friend")
    db.follows.insert_one({"followerId": me, "followedId": friend})
    response = client.post(f"/api/challenges/{seeded(db, 'F2')['id']}/share", json={"recipientIds": [friend]})
    assert_requires_friend(response)
    assert db.challenge_shares.count_documents({}) == 0


# ---------------- people's own and team challenges ----------------

def test_own_challenges_cant_use_the_friends_category_or_a_friend_template(client, db):
    body = {"title": "Mine", "description": "Something", "category": "friends", "points": 3}
    response = client.post("/api/challenges", json=body)
    assert response.status_code == 422 and "friends" not in response.json()["detail"].split("Allowed")[1]
    templated = dict(body, category="social_home", templateId=seeded(db, "F3")["id"])
    assert_requires_friend(client.post("/api/challenges", json=templated))
    assert client.post("/api/challenges", json=dict(templated, templateId=seeded(db, "G1")["id"])).status_code == 201


@pytest.fixture
def team(db, me):
    return make_team(db, me, "Mill")


def test_team_challenges_cant_use_the_friends_category(client, db, team):
    body = {"title": "Team one", "description": "Together", "category": "friends", "points": 3}
    assert client.post(f"/api/teams/{team}/challenges", json=body).status_code == 422
    templated = dict(body, category="social_home", templateId=seeded(db, "F4")["id"])
    assert_requires_friend(client.post(f"/api/teams/{team}/challenges", json=templated))


def test_friend_challenges_cant_be_copied_or_imported_to_a_team(client, db, team):
    copy = client.post(f"/api/teams/{team}/challenges/bulk",
                       json={"sourceIds": [seeded(db, "G1")["id"], seeded(db, "F5")["id"]]})
    assert copy.status_code == 422
    assert any("sourceIds[1]" in e and "friend" in e for e in copy.json()["detail"]["errors"])
    imported = client.post(f"/api/teams/{team}/challenges/bulk", json={"challenges": [
        {"key": "M1", "category": "friends", "points": 3, "title": "x", "description": "y"}]})
    assert imported.status_code == 422
    assert db.challenges.count_documents({"scope": "team"}) == 0


def test_a_team_file_made_before_2_1_still_imports(client, db, team):
    old_categories = [c for c in SEED["categories"] if c["key"] != "friends"]
    response = client.post(f"/api/teams/{team}/challenges/bulk", json={
        "version": 1, "categories": old_categories,
        "challenges": [{"key": "M1", "category": "physical", "points": 3, "title": "Hike", "description": "Go"}]})
    assert response.status_code == 200, response.text
    assert db.challenges.count_documents({"scope": "team", "teamId": team}) == 1


# ---------------- badges ----------------

def _completed(db, user_id, category, n=1, **extra):
    for i in range(n):
        db.user_challenges.insert_one({"id": f"{user_id}-{category}-{i}", "userId": user_id,
                                       "challengeId": f"c-{category}-{i}", "cycle": 0, "status": "completed",
                                       "category": category, "completionLocalDate": "2026-12-01",
                                       "completedAt": datetime.utcnow(), **extra})


def test_friend_badges(db, me):
    assert bs.CATEGORIES == [key for key, _ in cs.CHALLENGE_CATEGORIES]
    _completed(db, me, "friends", friendChallengeId="fc-1")
    new = {b["id"] for b in bs.check(db, me)}
    assert {"cat_friends_bronze", "first_friend_challenge"} <= new
    assert "cat_friends_silver" not in new


def test_completions_without_a_friend_challenge_dont_unlock_first_friend(db, me):
    _completed(db, me, "physical", n=2)
    assert "first_friend_challenge" not in {b["id"] for b in bs.check(db, me)}

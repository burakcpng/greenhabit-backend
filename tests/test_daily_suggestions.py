"""
2.1 Home "Suggested for you": GET /challenges/suggestions?daily=1 — 3 from my interests
and 1 from another category, the same set all local day, a new one on refresh=1 or when
my interests change; friend challenges only with a friend (and an app that knows them);
never added or hidden ones. Without daily=1 the endpoint is the old random pick.
Also: "friends" is accepted as an interest.
"""

import json
import os
from datetime import date, datetime

import pytest

from tests.v2_helpers import add_profile, make_client, new_db, new_user_id, reset_auth

import challenge_system as cs
import daily_suggestions as ds
import server  # noqa: F401

SEED = json.load(open(os.path.join(os.path.dirname(__file__), "..", "seed", "challenges_general.json"),
                      encoding="utf-8"))
FEATURES = {"X-Client-Features": "friend-challenges"}


@pytest.fixture
def world(monkeypatch):
    db = new_db()
    cs.upsert_seed(db, SEED["challenges"], scope="global")
    me, friend = new_user_id("me"), new_user_id("friend")
    add_profile(db, me, "Me")
    add_profile(db, friend, "Friend")
    db.preferences.insert_one({"userId": me, "interests": ["physical", "calm_mental"]})
    today = {"value": date(2026, 12, 25)}
    monkeypatch.setattr(ds, "today_for", lambda tz: today["value"])
    client = make_client(monkeypatch, db, me)
    yield {"db": db, "me": me, "friend": friend, "client": client, "today": today}
    reset_auth()


def daily(world, headers=FEATURES, **params):
    response = world["client"].get("/api/challenges/suggestions",
                                   params={"daily": 1, "tz": "Europe/Prague", **params}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["challenges"]


def befriend(world):
    for a, b in ((world["me"], world["friend"]), (world["friend"], world["me"])):
        world["db"].follows.insert_one({"followerId": a, "followedId": b, "createdAt": datetime.utcnow()})


def ids(challenges):
    return [c["id"] for c in challenges]


def test_three_from_my_interests_and_one_from_elsewhere(world):
    picked = daily(world)
    assert len(picked) == 4 and len(set(ids(picked))) == 4
    categories = [c["category"] for c in picked]
    assert sum(c in {"physical", "calm_mental"} for c in categories) == 3
    assert sum(c not in {"physical", "calm_mental"} for c in categories) == 1


def test_the_same_set_all_day_and_a_new_pick_on_the_next_day(world):
    first = ids(daily(world))
    assert ids(daily(world)) == first
    created = world["db"].daily_suggestions.find_one({"userId": world["me"]})["createdAt"]
    world["today"]["value"] = date(2026, 12, 26)
    daily(world)
    saved = world["db"].daily_suggestions.find_one({"userId": world["me"]})
    assert saved["localDate"] == "2026-12-26" and saved["createdAt"] > created


def test_the_day_is_the_users_local_day(world, monkeypatch):
    seen = []
    monkeypatch.setattr(ds, "today_for", lambda tz: seen.append(tz) or date(2026, 12, 25))
    daily(world, tz="Pacific/Auckland")
    assert seen == ["Pacific/Auckland"]
    assert world["db"].daily_suggestions.find_one({"userId": world["me"]})["timeZone"] == "Pacific/Auckland"


def test_refresh_gives_a_new_set(world):
    first = set(ids(daily(world)))
    second = set(ids(daily(world, refresh=1)))
    assert len(second) == 4 and not (first & second)      # enough challenges: no repeats
    assert set(ids(daily(world))) == second               # and that set stays


def test_changing_interests_changes_the_set_at_once(world):
    daily(world)
    response = world["client"].put("/api/preferences", json={"interests": ["food_cooking"]})
    assert response.status_code == 200
    picked = daily(world)
    assert sum(c["category"] == "food_cooking" for c in picked) == 3


def test_no_friend_no_friend_challenges(world):
    world["db"].preferences.update_one({"userId": world["me"]}, {"$set": {"interests": ["friends"]}})
    for _ in range(5):
        assert all(not c.get("requiresFriend") for c in daily(world, refresh=1))


def test_with_a_friend_friend_challenges_can_be_suggested(world):
    befriend(world)
    world["db"].preferences.update_one({"userId": world["me"]}, {"$set": {"interests": ["friends"]}})
    picked = daily(world)
    assert sum(bool(c.get("requiresFriend")) for c in picked) == 3


def test_an_app_without_friend_challenges_never_gets_them(world):
    befriend(world)
    world["db"].preferences.update_one({"userId": world["me"]}, {"$set": {"interests": ["friends"]}})
    for _ in range(5):
        assert all(not c.get("requiresFriend") for c in daily(world, headers={}, refresh=1))


def test_added_and_hidden_challenges_are_never_suggested(world):
    db = world["db"]
    mine = [d["id"] for d in db.challenges.find({"category": {"$in": ["physical", "calm_mental"]}})]
    for challenge_id in mine[:-2]:
        db.user_challenges.insert_one({"id": f"in-{challenge_id}", "userId": world["me"],
                                       "challengeId": challenge_id, "status": "completed"})
    db.challenges.update_one({"id": mine[-1]}, {"$set": {"hidden": True}})
    picked = daily(world)
    assert mine[-2] in ids(picked)
    assert not set(ids(picked)) & set(mine[:-2] + [mine[-1]])
    assert len(picked) == 4                              # the rest is filled from other categories


def test_a_suggestion_i_add_leaves_the_set_without_a_replacement(world):
    first = daily(world)
    assert world["client"].post(f"/api/challenges/{first[0]['id']}/add").status_code == 200
    assert ids(daily(world)) == ids(first)[1:]


def test_new_users_without_interests_get_every_pickable_category(world):
    world["db"].preferences.delete_many({"userId": world["me"]})
    assert ds.user_interests(world["db"], world["me"]) == sorted(cs.USER_CATEGORY_KEYS)
    assert len(daily(world)) == 4


def test_old_apps_without_daily_get_the_old_random_three(world):
    response = world["client"].get("/api/challenges/suggestions", params={"limit": 3})
    assert response.status_code == 200 and response.json()["count"] == 3
    assert world["client"].get("/api/challenges/suggestions").json()["count"] == 3
    assert world["db"].daily_suggestions.count_documents({}) == 0


@pytest.mark.parametrize("limit", [0, 11])
def test_limit_is_checked_in_daily_mode_too(world, limit):
    response = world["client"].get("/api/challenges/suggestions", params={"daily": 1, "limit": limit})
    assert response.status_code == 422


def test_friends_is_accepted_as_an_interest(world):
    response = world["client"].put("/api/preferences", json={"interests": ["friends", "other"]})
    assert response.status_code == 200
    assert world["db"].preferences.find_one({"userId": world["me"]})["interests"] == ["friends", "other"]
    assert world["client"].put("/api/preferences", json={"interests": ["energy"]}).status_code == 422


def test_pick_fills_from_the_interests_when_nothing_is_outside():
    pool = {str(i): {"id": str(i), "category": "physical"} for i in range(6)}
    assert len(ds.pick(pool, ["physical"], 4)) == 4
    few = {"a": {"id": "a", "category": "physical"}, "b": {"id": "b", "category": "other"}}
    assert {d["id"] for d in ds.pick(few, ["physical"], 4)} == {"a", "b"}

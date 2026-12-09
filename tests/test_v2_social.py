"""
M10 social layer: likes, Created lists, Top challenges, creator rewards
(idempotency, daily cap, self-like, unlike reversal, eligibility, blocks,
bans, private profiles, account deletion cleanup).
"""

from datetime import datetime, timedelta

import pytest

from tests.v2_helpers import add_profile, as_user, make_client, new_db, new_user_id, reset_auth

import server  # noqa: E402,F401  (after the helpers, which set JWT_SECRET)
import challenge_social as social
import points_ledger


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


def give_completion(db, user_id):
    """Rewards come only from users who completed a challenge."""
    db.user_challenges.insert_one({"id": f"done-{user_id}", "userId": user_id, "challengeId": "x", "cycle": 0,
                                   "status": "completed", "completedAt": datetime.utcnow()})


@pytest.fixture
def world(monkeypatch):
    db = new_db()
    people = {name: new_user_id(name) for name in ("mia", "bob", "eve", "fan")}
    for name, uid in people.items():
        add_profile(db, uid, name.capitalize())
    client = make_client(monkeypatch, db, people["mia"])
    as_user(people["mia"])
    cid = client.post("/api/challenges", json={"title": "Swim the lake", "description": "Across.",
                                                "category": "physical", "points": 5}).json()["challenge"]["id"]
    for name in ("bob", "eve"):
        give_completion(db, people[name])
    return {"db": db, "client": client, "cid": cid, **people}


def call(world, who, method, path, **kw):
    as_user(world[who])
    return getattr(world["client"], method)(f"/api{path}", **kw)


def creator_points(world):
    return points_ledger.total_points(world["db"], world["mia"])


# ---------------- likes ----------------

def test_like_is_idempotent_and_counts(world):
    first = call(world, "bob", "post", f"/challenges/{world['cid']}/like")
    assert first.status_code == 200 and first.json() == {"liked": True, "likeCount": 1}
    assert call(world, "bob", "post", f"/challenges/{world['cid']}/like").json() == {"liked": True, "likeCount": 1}
    call(world, "eve", "post", f"/challenges/{world['cid']}/like")
    listed = {c["id"]: c for c in call(world, "bob", "get", "/challenges", params={"scope": "user"}).json()["challenges"]}
    assert listed[world["cid"]]["likeCount"] == 2 and listed[world["cid"]]["likedByMe"] is True
    assert creator_points(world) == 2


def test_no_liking_my_own(world):
    assert call(world, "mia", "post", f"/challenges/{world['cid']}/like").status_code == 403
    assert creator_points(world) == 0


def test_only_user_challenges_can_be_liked(world):
    world["db"].challenges.insert_one({"id": "g1", "scope": "global", "title": "C", "description": "c",
                                       "category": "physical", "points": 3})
    assert call(world, "bob", "post", "/challenges/g1/like").status_code == 404


def test_unlike_reverses_once_and_relike_never_pays_again(world):
    url = f"/challenges/{world['cid']}/like"
    call(world, "bob", "post", url)
    assert creator_points(world) == 1
    assert call(world, "bob", "delete", url).json() == {"liked": False, "likeCount": 0}
    assert creator_points(world) == 0, "the like point is taken back"
    call(world, "bob", "delete", url)                     # idempotent
    call(world, "bob", "post", url)
    assert creator_points(world) == 0, "re-liking never pays again"
    call(world, "bob", "delete", url)
    assert creator_points(world) == 0, "never reversed twice"
    reasons = sorted(e["reason"] for e in world["db"].points_ledger.find({"userId": world["mia"]}))
    assert reasons == ["adjustment", "creator_reward"]


def test_blocked_or_banned_creators_cant_be_liked(world):
    world["db"].user_blocks.insert_one({"blockerUserId": world["mia"], "blockedUserId": world["bob"],
                                        "createdAt": datetime.utcnow()})
    assert call(world, "bob", "post", f"/challenges/{world['cid']}/like").status_code == 404
    world["db"].users.update_one({"userId": world["mia"]}, {"$set": {"isBanned": True}})
    assert call(world, "eve", "post", f"/challenges/{world['cid']}/like").status_code == 404


def test_a_private_creator_needs_a_follow(world):
    world["db"].user_privacy.update_one({"userId": world["mia"]}, {"$set": {"profilePublic": False}})
    assert call(world, "bob", "post", f"/challenges/{world['cid']}/like").status_code == 404
    world["db"].follows.insert_one({"followerId": world["bob"], "followedId": world["mia"]})
    assert call(world, "bob", "post", f"/challenges/{world['cid']}/like").status_code == 200


# ---------------- adds ----------------

def test_adding_pays_once_and_removing_reverses_nothing(world):
    added = call(world, "bob", "post", f"/challenges/{world['cid']}/add").json()["instance"]
    assert creator_points(world) == 1
    assert call(world, "bob", "delete", f"/me/challenges/{added['id']}").status_code == 200
    assert creator_points(world) == 1, "removing it reverses nothing"
    call(world, "bob", "post", f"/challenges/{world['cid']}/add")
    assert creator_points(world) == 1, "re-adding never pays again"
    doc = world["db"].challenges.find_one({"id": world["cid"]})
    assert doc["addCount"] == 1, "a person counts once"


def test_only_users_with_a_completion_trigger_rewards(world):
    call(world, "fan", "post", f"/challenges/{world['cid']}/like")
    call(world, "fan", "post", f"/challenges/{world['cid']}/add")
    assert creator_points(world) == 0
    assert world["db"].challenges.find_one({"id": world["cid"]})["likeCount"] == 1, "the like still counts"


def test_my_own_add_pays_nothing(world):
    assert world["db"].challenge_adds.count_documents({}) == 0, "creating it put it on my list, no mark"
    give_completion(world["db"], world["mia"])
    call(world, "mia", "post", f"/challenges/{world['cid']}/add")
    assert creator_points(world) == 0


def test_daily_cap_records_the_excess_with_zero(world):
    db = world["db"]
    day = datetime(2026, 12, 9, 10)
    challenge = db.challenges.find_one({"id": world["cid"]})
    fans = [new_user_id(f"f{i}") for i in range(12)]
    for i, fan in enumerate(fans):
        give_completion(db, fan)
        social.maybe_reward(db, kind="like", challenge=challenge, actor_id=fan, now=day + timedelta(minutes=i))
    entries = list(db.points_ledger.find({"userId": world["mia"], "reason": "creator_reward"}))
    assert len(entries) == 12, "every event is recorded"
    assert sum(e["amount"] for e in entries) == social.CREATOR_DAILY_CAP
    assert sorted(e["amount"] for e in entries)[:2] == [0, 0]
    late = new_user_id("late")
    give_completion(db, late)
    social.maybe_reward(db, kind="like", challenge=challenge, actor_id=late, now=day + timedelta(hours=14))
    assert creator_points(world) == social.CREATOR_DAILY_CAP + 1, "a new UTC day pays again"


def test_unlike_of_a_capped_like_takes_nothing_back(world):
    db = world["db"]
    challenge = db.challenges.find_one({"id": world["cid"]})
    points_ledger.record_entry(db, user_id=world["mia"], amount=social.CREATOR_DAILY_CAP,
                               reason=points_ledger.REASON_CREATOR_REWARD, idempotency_key="seed-cap")
    call(world, "bob", "post", f"/challenges/{world['cid']}/like")
    assert db.points_ledger.find_one({"idempotencyKey": social.reward_key("like", world["cid"], world["bob"])})["amount"] == 0
    call(world, "bob", "delete", f"/challenges/{world['cid']}/like")
    assert db.points_ledger.count_documents({"reason": "adjustment"}) == 0
    assert challenge is not None


# ---------------- Created lists ----------------

def test_created_list_newest_first_paginated(world):
    for i in range(3):
        call(world, "mia", "post", "/challenges", json={"title": f"Extra {i}", "description": "x",
                                                         "category": "other", "points": 2})
    page = call(world, "bob", "get", f"/users/{world['mia']}/created-challenges", params={"limit": 2}).json()
    assert [c["title"] for c in page["challenges"]] == ["Extra 2", "Extra 1"]
    rest = call(world, "bob", "get", f"/users/{world['mia']}/created-challenges",
                params={"limit": 2, "cursor": page["nextCursor"]}).json()
    assert [c["title"] for c in rest["challenges"]] == ["Extra 0", "Swim the lake"]
    assert rest["nextCursor"] is None
    row = rest["challenges"][-1]
    assert {"likeCount", "addCount", "likedByMe", "isAdded"} <= set(row)


def test_created_list_follows_the_profile_rules(world):
    db = world["db"]
    db.challenges.update_one({"id": world["cid"]}, {"$set": {"hidden": True}})
    assert call(world, "bob", "get", f"/users/{world['mia']}/created-challenges").json()["challenges"] == []
    db.challenges.update_one({"id": world["cid"]}, {"$set": {"hidden": False}})
    db.user_privacy.update_one({"userId": world["mia"]}, {"$set": {"profilePublic": False}})
    assert call(world, "bob", "get", f"/users/{world['mia']}/created-challenges").json()["challenges"] == []
    assert len(call(world, "mia", "get", f"/users/{world['mia']}/created-challenges").json()["challenges"]) == 1, "my own"
    db.user_privacy.update_one({"userId": world["mia"]}, {"$set": {"profilePublic": True}})
    db.user_blocks.insert_one({"blockerUserId": world["bob"], "blockedUserId": world["mia"], "createdAt": datetime.utcnow()})
    assert call(world, "bob", "get", f"/users/{world['mia']}/created-challenges").status_code == 403
    db.users.update_one({"userId": world["mia"]}, {"$set": {"isBanned": True}})
    assert call(world, "eve", "get", f"/users/{world['mia']}/created-challenges").status_code == 403


# ---------------- Top challenges ----------------

def test_top_ranks_by_likes_then_adds(world):
    second = call(world, "eve", "post", "/challenges", json={"title": "Eve's run", "description": "Run.",
                                                              "category": "physical", "points": 3}).json()["challenge"]["id"]
    third = call(world, "eve", "post", "/challenges", json={"title": "Eve's read", "description": "Read.",
                                                             "category": "calm_mental", "points": 3}).json()["challenge"]["id"]
    call(world, "bob", "post", f"/challenges/{world['cid']}/like")
    call(world, "fan", "post", f"/challenges/{world['cid']}/like")
    call(world, "bob", "post", f"/challenges/{second}/like")
    call(world, "bob", "post", f"/challenges/{second}/add")
    call(world, "mia", "post", f"/challenges/{third}/like")
    top = [c["id"] for c in call(world, "fan", "get", "/challenges/top").json()["challenges"]]
    assert top[:3] == [world["cid"], second, third]


def test_top_leaves_out_blocked_banned_and_hidden(world):
    db = world["db"]
    call(world, "bob", "post", f"/challenges/{world['cid']}/like")
    db.user_blocks.insert_one({"blockerUserId": world["fan"], "blockedUserId": world["mia"], "createdAt": datetime.utcnow()})
    assert world["cid"] not in [c["id"] for c in call(world, "fan", "get", "/challenges/top").json()["challenges"]]
    assert world["cid"] in [c["id"] for c in call(world, "eve", "get", "/challenges/top").json()["challenges"]]
    db.users.update_one({"userId": world["mia"]}, {"$set": {"isBanned": True}})
    assert world["cid"] not in [c["id"] for c in call(world, "eve", "get", "/challenges/top").json()["challenges"]]
    db.users.update_one({"userId": world["mia"]}, {"$set": {"isBanned": False}})
    db.challenges.update_one({"id": world["cid"]}, {"$set": {"hidden": True}})
    assert world["cid"] not in [c["id"] for c in call(world, "eve", "get", "/challenges/top").json()["challenges"]]


# ---------------- creator activity, cleanup ----------------

def test_creator_activity_today(world):
    call(world, "bob", "post", f"/challenges/{world['cid']}/like")
    call(world, "eve", "post", f"/challenges/{world['cid']}/like")
    call(world, "bob", "post", f"/challenges/{world['cid']}/add")
    activity = call(world, "mia", "get", "/me/creator-activity").json()
    assert (activity["likes"], activity["adds"], activity["points"], activity["dailyCap"]) == (2, 1, 3, 10)
    call(world, "eve", "delete", f"/challenges/{world['cid']}/like")
    activity = call(world, "mia", "get", "/me/creator-activity").json()
    assert (activity["likes"], activity["points"]) == (1, 2), "net points: the unlike took one back"


def test_deleting_the_challenge_removes_likes_but_keeps_points(world):
    call(world, "bob", "post", f"/challenges/{world['cid']}/like")
    assert call(world, "mia", "delete", f"/challenges/{world['cid']}").status_code == 200
    assert world["db"].challenge_likes.count_documents({}) == 0
    assert creator_points(world) == 1


def test_account_deletion_cleans_up_likes_and_counts(world):
    db = world["db"]
    call(world, "bob", "post", f"/challenges/{world['cid']}/like")
    call(world, "bob", "post", f"/challenges/{world['cid']}/add")
    social.delete_user_social(db, world["bob"])
    doc = db.challenges.find_one({"id": world["cid"]})
    assert (doc["likeCount"], doc["addCount"]) == (0, 0)
    assert db.challenge_likes.count_documents({}) == 0 and db.challenge_adds.count_documents({}) == 0
    assert creator_points(world) == 2, "points the creator earned stay"
    call(world, "eve", "post", f"/challenges/{world['cid']}/like")
    social.delete_user_social(db, world["mia"])
    assert db.challenge_likes.count_documents({}) == 0, "likes on the deleted user's challenges go too"

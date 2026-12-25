"""
2.1 friendship model (friendship.py): friends are mutual follows, partners are
friends plus teammates, never blocked (either way), banned or deleted accounts;
GET /api/me/friends loads the whole Friends screen in one request.
"""

from datetime import datetime

import pytest

from tests.v2_helpers import add_profile, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import friendship


@pytest.fixture
def db():
    return new_db()


@pytest.fixture
def people(db):
    ids = {}
    for name in ("me", "ana", "ben", "cem", "dan", "eve", "fay"):
        ids[name] = new_user_id(name)
        add_profile(db, ids[name], name.capitalize())
    return ids


def follow(db, a, b):
    db.follows.insert_one({"followerId": a, "followedId": b, "createdAt": datetime.utcnow()})


@pytest.fixture
def world(db, people):
    p = people
    follow(db, p["me"], p["ana"]); follow(db, p["ana"], p["me"])        # friend
    follow(db, p["me"], p["ben"])                                        # I follow, no follow back
    follow(db, p["cem"], p["me"])                                        # follows me, I don't follow back
    team = make_team(db, p["me"], "Mill")
    join_team(db, team, p["dan"])                                        # teammate, no follows
    join_team(db, team, p["eve"]); follow(db, p["eve"], p["me"])         # teammate who follows me
    follow(db, p["me"], p["fay"]); follow(db, p["fay"], p["me"])         # friend, later blocked/banned
    return p


def test_friends_are_mutual_follows_and_partners_add_teammates(db, world):
    p = world
    assert friendship.friend_ids(db, p["me"]) == {p["ana"], p["fay"]}
    assert friendship.partner_ids(db, p["me"]) == {p["ana"], p["fay"], p["dan"], p["eve"]}
    assert friendship.is_partner(db, p["me"], p["dan"])
    assert not friendship.is_partner(db, p["me"], p["ben"]), "one-way follow"
    assert not friendship.is_partner(db, p["me"], p["cem"]), "one-way follower"
    assert not friendship.is_partner(db, p["me"], p["me"])
    assert not friendship.is_partner(db, p["me"], None)
    assert friendship.is_partner(db, p["ana"], p["me"]), "symmetric"


@pytest.mark.parametrize("how", ["i_blocked", "they_blocked", "banned", "deleted"])
def test_blocked_banned_and_deleted_people_are_never_partners(db, world, how):
    p = world
    if how == "i_blocked":
        db.user_blocks.insert_one({"blockerUserId": p["me"], "blockedUserId": p["fay"]})
    elif how == "they_blocked":
        db.user_blocks.insert_one({"blockerUserId": p["fay"], "blockedUserId": p["me"]})
    elif how == "banned":
        db.users.update_one({"userId": p["fay"]}, {"$set": {"isBanned": True}})
    else:
        db.users.delete_one({"userId": p["fay"]})
    assert p["fay"] not in friendship.partner_ids(db, p["me"])
    overview = friendship.overview(db, p["me"])
    shown = {r["userId"] for key in ("friends", "followsYou", "youFollow") for r in overview[key]}
    assert p["fay"] not in shown


def test_overview_groups_everyone_once(db, world):
    p = world
    o = friendship.overview(db, p["me"])
    by_id = {r["userId"]: r for r in o["friends"]}
    assert set(by_id) == {p["ana"], p["fay"], p["dan"], p["eve"]}
    assert by_id[p["ana"]]["relations"] == ["mutual"]
    assert by_id[p["dan"]]["relations"] == ["team"]
    assert by_id[p["eve"]]["relations"] == ["team"] and by_id[p["eve"]]["followsMe"] and not by_id[p["eve"]]["iFollow"]
    assert [r["userId"] for r in o["followsYou"]] == [p["cem"]], "teammates aren't repeated here"
    assert [r["userId"] for r in o["youFollow"]] == [p["ben"]]
    assert o["counts"] == {"friends": 4, "followsYou": 1, "youFollow": 1}
    assert [r["displayName"] for r in o["friends"]] == ["Ana", "Dan", "Eve", "Fay"], "sorted by name"
    row = o["friends"][0]
    assert set(row) == {"userId", "displayName", "points", "streak", "relations", "iFollow", "followsMe"}


def test_mutual_and_team_together(db, world):
    p = world
    team = db.team_members.find_one({"userId": p["me"]})["teamId"]
    join_team(db, team, p["ana"])
    row = next(r for r in friendship.overview(db, p["me"])["friends"] if r["userId"] == p["ana"])
    assert row["relations"] == ["mutual", "team"]


def test_points_come_from_the_ledger(db, world):
    p = world
    db.points_ledger.insert_one({"userId": p["ana"], "amount": 7, "reason": "challenge_completion",
                                 "idempotencyKey": "k1", "createdAt": datetime.utcnow()})
    row = next(r for r in friendship.overview(db, p["me"])["friends"] if r["userId"] == p["ana"])
    assert row["points"] == 7 and row["streak"] == 0


def test_a_new_user_has_empty_lists(db, people):
    assert friendship.overview(db, people["me"]) == {
        "friends": [], "followsYou": [], "youFollow": [],
        "counts": {"friends": 0, "followsYou": 0, "youFollow": 0}}


def test_the_endpoint(monkeypatch, db, world):
    client = make_client(monkeypatch, db, world["me"])
    try:
        body = client.get("/api/me/friends").json()
        assert body["counts"] == {"friends": 4, "followsYou": 1, "youFollow": 1}
        assert body == friendship.overview(db, world["me"])
    finally:
        reset_auth()

"""
Who made a challenge (iOS: "by <name>", the team's name, "Created by you").

Challenges, instances and completed rows carry:
  - team challenges:      teamName
  - user challenges:      creatorName + creatorHidden; a creator who is blocked
                          (either way) or banned is hidden: no name, no id.
  - catalog challenges:   nothing extra (the app shows its own name)
Only public facts are added: a team's name and a user's display name.
"""

from datetime import datetime

import pytest

from tests.v2_helpers import add_profile, as_user, make_client, make_team, new_db, new_user_id, reset_auth

import server  # noqa: E402,F401  (after the helpers, which set JWT_SECRET)


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


@pytest.fixture
def world(monkeypatch):
    db = new_db()
    me, bea, cid = new_user_id("me"), new_user_id("bea"), new_user_id("cid")
    add_profile(db, me, "Mia Me")
    add_profile(db, bea, "Bea Maker")
    add_profile(db, cid, "Cid Other")
    team_id = make_team(db, me, "Kapr Mill")
    db.challenges.insert_one({"id": "g1", "scope": "global", "title": "Catalog one", "description": "",
                              "category": "physical", "points": 5, "sortOrder": 1, "createdAt": datetime.utcnow()})
    db.challenges.insert_one({"id": "t1", "scope": "team", "teamId": team_id, "title": "Team one",
                              "description": "", "category": "physical", "points": 4, "sortOrder": 1,
                              "createdAt": datetime.utcnow()})
    client = make_client(monkeypatch, db, bea)
    bea_challenge = client.post("/api/challenges", json={"title": "Bea's walk", "description": "x",
                                                         "category": "physical", "points": 5}).json()["challenge"]
    as_user(me)
    return {"db": db, "client": client, "me": me, "bea": bea, "cid": cid, "team": team_id,
            "bea_challenge": bea_challenge["id"]}


def _by_id(rows, key="id"):
    return {r[key]: r for r in rows}


def test_catalog_team_and_community_challenges_say_who_made_them(world):
    c = world["client"]
    catalog = _by_id(c.get("/api/challenges", params={"scope": "all"}).json()["challenges"])
    assert "creatorName" not in catalog["g1"] and "teamName" not in catalog["g1"]
    assert catalog["t1"]["teamName"] == "Kapr Mill"

    community = _by_id(c.get("/api/challenges", params={"scope": "user"}).json()["challenges"])
    bea = community[world["bea_challenge"]]
    assert bea["creatorName"] == "Bea Maker"
    assert bea["creatorHidden"] is False
    assert bea["creatorId"] == world["bea"], "the app opens their profile"


def test_my_own_challenge_and_instances_are_attributed(world):
    c = world["client"]
    created = c.post("/api/challenges", json={"title": "Mine", "description": "Mine to do", "category": "other",
                                              "points": 3}).json()
    assert created["challenge"]["creatorName"] == "Mia Me"
    assert created["instance"]["creatorName"] == "Mia Me"
    assert created["instance"]["sourceCreatorId"] == world["me"]

    added = c.post(f"/api/challenges/{world['bea_challenge']}/add").json()["instance"]
    assert added["creatorName"] == "Bea Maker"
    c.post("/api/challenges/t1/add")
    mine = _by_id(c.get("/api/me/challenges").json()["challenges"], "challengeId")
    assert mine[world["bea_challenge"]]["creatorName"] == "Bea Maker"
    assert mine["t1"]["teamName"] == "Kapr Mill"


@pytest.mark.parametrize("who_blocks", ["me", "them"])
def test_a_blocked_creator_is_hidden_either_way(world, who_blocks):
    c, db = world["client"], world["db"]
    c.post(f"/api/challenges/{world['bea_challenge']}/add")
    blocker, blocked = (world["me"], world["bea"]) if who_blocks == "me" else (world["bea"], world["me"])
    db.user_blocks.insert_one({"blockerUserId": blocker, "blockedUserId": blocked, "createdAt": datetime.utcnow()})

    row = _by_id(c.get("/api/me/challenges").json()["challenges"], "challengeId")[world["bea_challenge"]]
    assert row["creatorHidden"] is True
    assert row["creatorName"] is None
    assert row["sourceCreatorId"] is None, "no id, so no profile link"


def test_a_banned_creator_is_hidden(world):
    c, db = world["client"], world["db"]
    c.post(f"/api/challenges/{world['bea_challenge']}/add")
    db.users.update_one({"userId": world["bea"]}, {"$set": {"isBanned": True}})
    row = _by_id(c.get("/api/me/challenges").json()["challenges"], "challengeId")[world["bea_challenge"]]
    assert row["creatorHidden"] is True and row["creatorName"] is None and row["sourceCreatorId"] is None


def test_completed_lists_and_profiles_carry_the_attribution(world):
    c = world["client"]
    for challenge_id in (world["bea_challenge"], "g1", "t1"):
        instance = c.post(f"/api/challenges/{challenge_id}/add").json()["instance"]
        assert c.post(f"/api/me/challenges/{instance['id']}/complete",
                      json={"completionLocalDate": "2026-12-09", "timezoneIdentifier": "UTC"}).status_code == 200

    rows = _by_id(c.get(f"/api/users/{world['me']}/completed-challenges").json()["challenges"], "challengeId")
    assert rows[world["bea_challenge"]]["sourceScope"] == "user"
    assert rows[world["bea_challenge"]]["creatorName"] == "Bea Maker"
    assert rows["t1"]["teamName"] == "Kapr Mill"
    assert rows["g1"]["sourceScope"] == "global" and "creatorName" not in rows["g1"]

    # Someone else looking at my profile: the same names, seen as *they* may see them.
    world["db"].user_blocks.insert_one({"blockerUserId": world["cid"], "blockedUserId": world["bea"],
                                        "createdAt": datetime.utcnow()})
    as_user(world["cid"])
    seen = _by_id(c.get(f"/api/users/{world['me']}/completed-challenges").json()["challenges"], "challengeId")
    assert seen[world["bea_challenge"]]["creatorHidden"] is True, "Cid blocked Bea"
    assert seen[world["bea_challenge"]]["sourceCreatorId"] is None
    assert "photoRef" not in seen["g1"]
    profile = c.get(f"/api/users/{world['me']}/profile").json()
    first = _by_id(profile["completedChallenges"], "challengeId")
    assert first["t1"]["teamName"] == "Kapr Mill"
    assert first[world["bea_challenge"]]["creatorHidden"] is True


def test_nothing_private_is_added(world):
    c = world["client"]
    bea = _by_id(c.get("/api/challenges", params={"scope": "user"}).json()["challenges"])[world["bea_challenge"]]
    allowed = {"id", "title", "description", "points", "category", "scope", "repeatable", "isAdded",
               "createdAt", "creatorId", "creatorName", "creatorHidden",
               "likeCount", "addCount", "likedByMe",     # M10: public counts, the viewer's own like
               "requiresFriend"}                         # 2.1: done with a friend (catalog flag)
    assert set(bea) <= allowed, set(bea) - allowed

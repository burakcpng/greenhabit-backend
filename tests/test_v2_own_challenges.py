"""Editing and deleting my own challenges (scope "user", created by me)."""

from datetime import datetime

import pytest

from tests.v2_helpers import add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import server  # noqa: E402,F401  (after the helpers, which set JWT_SECRET)


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


@pytest.fixture
def world(monkeypatch):
    db = new_db()
    me, other, admin = new_user_id("me"), new_user_id("other"), new_user_id("admin")
    for uid, name in ((me, "Mia"), (other, "Oli"), (admin, "Ada")):
        add_profile(db, uid, name)
    team = make_team(db, admin, "Kapr")
    join_team(db, team, me)
    client = make_client(monkeypatch, db, me)
    created = client.post("/api/challenges", json={"title": "Swim the lake", "description": "Across and back.",
                                                   "category": "physical", "points": 6}).json()
    return {"db": db, "client": client, "me": me, "other": other, "admin": admin, "team": team,
            "cid": created["challenge"]["id"], "mine": created["instance"]["id"]}


def edit(world, body, who="me"):
    as_user(world[who])
    return world["client"].patch(f"/api/challenges/{world['cid']}", json=body)


def delete(world, who="me"):
    as_user(world[who])
    return world["client"].delete(f"/api/challenges/{world['cid']}")


def my_list(world, who="me"):
    as_user(world[who])
    return {i["challengeId"]: i for i in world["client"].get("/api/me/challenges").json()["challenges"]}


def test_edit_my_challenge_and_my_active_copy(world):
    as_user(world["other"])
    world["client"].post(f"/api/challenges/{world['cid']}/add")
    response = edit(world, {"title": "Swim to the island", "points": 8})
    assert response.status_code == 200, response.json()
    assert response.json()["challenge"]["title"] == "Swim to the island"
    assert response.json()["challenge"]["points"] == 8
    mine = my_list(world)[world["cid"]]
    assert mine["title"] == "Swim to the island" and mine["points"] == 0, "still no points for my own"
    assert mine["sourcePoints"] == 8, "the form can show the challenge's points"
    theirs = my_list(world, "other")[world["cid"]]
    assert theirs["title"] == "Swim the lake", "copies keep what they copied"


def test_edit_rules(world):
    assert edit(world, {"title": "fuck"}).status_code == 422
    assert edit(world, {"title": "x" * 201}).status_code == 422
    assert edit(world, {"points": 11}).status_code == 422
    assert edit(world, {"category": "energy"}).status_code == 422
    assert edit(world, {"scope": "global"}).status_code == 422
    assert edit(world, {"title": None}).status_code == 422
    assert edit(world, {}).status_code == 400


def test_only_the_creator(world):
    assert edit(world, {"title": "Mine now"}, who="other").status_code == 404
    assert delete(world, who="other").status_code == 404
    world["db"].challenges.insert_one({"id": "g1", "scope": "global", "title": "C", "description": "c",
                                       "category": "physical", "points": 3})
    as_user(world["me"])
    assert world["client"].patch("/api/challenges/g1", json={"title": "x"}).status_code == 404
    assert world["client"].delete("/api/challenges/g1").status_code == 404


def test_delete_removes_it_everywhere_but_keeps_copies_and_points(world):
    db, c = world["db"], world["client"]
    as_user(world["other"])
    theirs = c.post(f"/api/challenges/{world['cid']}/add").json()["instance"]
    assert c.post(f"/api/me/challenges/{theirs['id']}/complete",
                  json={"completionLocalDate": "2026-12-09", "timezoneIdentifier": "UTC"}).status_code == 200
    earned = db.points_ledger.count_documents({"userId": world["other"]})
    as_user(world["me"])
    assert c.post(f"/api/challenges/{world['cid']}/suggest").status_code == 201

    response = delete(world)
    assert response.status_code == 200
    assert response.json() == {"success": True, "removedFromList": 1, "suggestionsWithdrawn": 1}
    assert world["cid"] not in my_list(world), "off my list"
    as_user(world["other"])
    community = c.get("/api/challenges", params={"scope": "user"}).json()["challenges"]
    assert world["cid"] not in [x["id"] for x in community], "out of Community"
    assert my_list(world, "other")[world["cid"]]["status"] == "completed", "their copy stays"
    assert db.points_ledger.count_documents({"userId": world["other"]}) == earned, "their points stay"
    as_user(world["admin"])
    assert c.get(f"/api/teams/{world['team']}/suggestions").json()["count"] == 0
    assert delete(world).status_code == 404, "gone"


def test_my_completed_history_keeps_it(world):
    c = world["client"]
    as_user(world["me"])
    assert c.post(f"/api/me/challenges/{world['mine']}/complete",
                  json={"completionLocalDate": "2026-12-09", "timezoneIdentifier": "UTC"}).status_code == 200
    assert delete(world).json()["removedFromList"] == 0
    rows = c.get(f"/api/users/{world['me']}/completed-challenges").json()["challenges"]
    assert [r["challengeId"] for r in rows] == [world["cid"]]
    assert rows[0]["title"] == "Swim the lake"


def test_team_copies_stay(world):
    db = world["db"]
    db.challenges.insert_one({"id": "copy", "scope": "team", "teamId": world["team"], "templateId": world["cid"],
                              "title": "Swim the lake", "description": "x", "category": "physical", "points": 6,
                              "createdAt": datetime.utcnow()})
    delete(world)
    assert db.challenges.find_one({"id": "copy"}) is not None

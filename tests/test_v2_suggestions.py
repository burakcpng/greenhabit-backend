"""
Team challenge suggestions (M7c): a member suggests their own challenge to the
team; managers add it (as is / edited) or decline it.
"""

from datetime import datetime, timedelta

import pytest

from tests.v2_helpers import add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import server  # noqa: E402,F401  (after the helpers, which set JWT_SECRET)
import notification_system
import suggestion_system as ss
import team_system


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


@pytest.fixture
def world(monkeypatch):
    db = new_db()
    people = {role: new_user_id(role) for role in ("owner", "admin", "member", "other", "outsider")}
    for role, uid in people.items():
        add_profile(db, uid, role.capitalize() + " Person")
    team_id = make_team(db, people["owner"], "Kapr")
    join_team(db, team_id, people["admin"], role="admin")
    join_team(db, team_id, people["member"])
    join_team(db, team_id, people["other"])
    client = make_client(monkeypatch, db, people["member"])
    pushes = []

    async def record_push(_db, user_id, title, body, data=None):
        pushes.append((user_id, title, body, data))

    monkeypatch.setattr(notification_system, "send_push_notification", record_push)
    return {"db": db, "client": client, "team": team_id, "pushes": pushes, **people}


def own(world, who="member", title="Swim in the lake", description="Across and back.", points=5):
    as_user(world[who])
    response = world["client"].post("/api/challenges", json={"title": title, "description": description,
                                                              "category": "physical", "points": points})
    assert response.status_code in (200, 201), response.json()
    return response.json()["challenge"]["id"]


def suggest(world, challenge_id, who="member"):
    as_user(world[who])
    return world["client"].post(f"/api/challenges/{challenge_id}/suggest")


def pending(world, who="admin"):
    as_user(world[who])
    return world["client"].get(f"/api/teams/{world['team']}/suggestions")


def status(world, challenge_id, who="member"):
    as_user(world[who])
    return world["client"].get(f"/api/challenges/{challenge_id}/suggestion").json()


# ---------------- suggesting ----------------

def test_a_member_suggests_their_own_challenge(world):
    cid = own(world)
    assert status(world, cid) == {"status": "available", "teamName": "Kapr"}
    response = suggest(world, cid)
    assert response.status_code == 201
    assert response.json()["suggestion"]["status"] == "pending"
    assert status(world, cid)["status"] == "pending"
    rows = pending(world).json()
    assert rows["count"] == 1
    row = rows["suggestions"][0]
    assert (row["title"], row["description"], row["category"], row["points"]) == (
        "Swim in the lake", "Across and back.", "physical", 5)
    assert row["suggestedBy"] == {"id": world["member"], "name": "Member Person"}
    assert row["createdAt"]


def test_only_your_own_challenges(world):
    cid = own(world, who="other")
    assert suggest(world, cid).status_code == 404, "someone else's"
    catalog = "g-1"
    world["db"].challenges.insert_one({"id": catalog, "scope": "global", "title": "C", "description": "c",
                                       "category": "physical", "points": 3})
    assert suggest(world, catalog).status_code == 404, "catalog challenges aren't suggestions"


def test_you_need_a_team(world):
    cid = own(world, who="outsider")
    assert suggest(world, cid, who="outsider").status_code == 403
    assert status(world, cid, who="outsider") == {"status": "noTeam", "teamName": None}


def test_the_same_challenge_once_per_team_even_after_a_decline(world):
    cid = own(world)
    assert suggest(world, cid).status_code == 201
    assert suggest(world, cid).status_code == 409
    sid = pending(world).json()["suggestions"][0]["id"]
    as_user(world["admin"])
    assert world["client"].post(f"/api/teams/{world['team']}/suggestions/{sid}/decline").status_code == 200
    assert status(world, cid)["status"] == "declined"
    assert suggest(world, cid).status_code == 409, "not offered again"


def test_already_on_the_team(world):
    cid = own(world)
    world["db"].challenges.insert_one({"id": "copy", "scope": "team", "teamId": world["team"], "templateId": cid,
                                       "title": "x", "description": "x", "category": "physical", "points": 3})
    assert suggest(world, cid).status_code == 409
    assert status(world, cid)["status"] == "onTeam"


def test_two_a_day_by_utc_day(world):
    ids = [own(world, title=f"Challenge {i}") for i in range(3)]
    day = datetime(2026, 12, 9, 23, 30)
    ss.suggest(world["db"], world["member"], ids[0], now=day)
    ss.suggest(world["db"], world["member"], ids[1], now=day)
    with pytest.raises(ss.ChallengeError) as error:
        ss.suggest(world["db"], world["member"], ids[2], now=day + timedelta(minutes=20))
    assert error.value.status_code == 429
    ss.suggest(world["db"], world["member"], ids[2], now=day + timedelta(minutes=31))   # next UTC day


def test_at_most_ten_pending(world):
    ids = [own(world, title=f"Challenge {i}") for i in range(11)]
    start = datetime(2026, 1, 1, 12)
    for n, cid in enumerate(ids[:10]):
        ss.suggest(world["db"], world["member"], cid, now=start + timedelta(days=n // 2))
    with pytest.raises(ss.ChallengeError) as error:
        ss.suggest(world["db"], world["member"], ids[10], now=start + timedelta(days=30))
    assert error.value.status_code == 429 and "waiting" in str(error.value.detail)


def test_text_rules_are_checked_again(world):
    cid = own(world)
    world["db"].challenges.update_one({"id": cid}, {"$set": {"title": "fuck this"}})
    assert suggest(world, cid).status_code == 422
    world["db"].challenges.update_one({"id": cid}, {"$set": {"title": "x" * 201}})
    assert suggest(world, cid).status_code == 422


# ---------------- managing ----------------

def test_only_managers_see_and_answer(world):
    cid = own(world)
    suggest(world, cid)
    assert pending(world, who="other").status_code == 403
    assert pending(world, who="outsider").status_code in (403, 404)
    sid = pending(world).json()["suggestions"][0]["id"]
    for who in ("other", "outsider"):
        as_user(world[who])
        assert world["client"].post(f"/api/teams/{world['team']}/suggestions/{sid}/accept").status_code in (403, 404)
        assert world["client"].post(f"/api/teams/{world['team']}/suggestions/{sid}/decline").status_code in (403, 404)
    assert pending(world, who="owner").json()["count"] == 1


def test_add_as_is_copies_the_source_and_tells_the_suggester(world):
    cid = own(world)
    suggest(world, cid)
    sid = pending(world).json()["suggestions"][0]["id"]
    as_user(world["admin"])
    response = world["client"].post(f"/api/teams/{world['team']}/suggestions/{sid}/accept")
    assert response.status_code == 200, response.json()
    challenge = response.json()["challenge"]
    assert challenge["title"] == "Swim in the lake" and challenge["points"] == 5
    assert challenge["templateId"] == cid
    assert challenge["suggestedByName"] == "Member Person" and challenge["suggestedBy"] == world["member"]
    assert (world["member"], "Suggestion added", "Your challenge was added to Kapr!",
            {"type": "team_suggestion_added", "teamId": world["team"],
             "challengeId": challenge["id"]}) in world["pushes"]
    # Everyone else on the team (not the admin who added it, not the suggester) hears of the new challenge.
    others = {p[0] for p in world["pushes"] if p[1] == "New team challenge"}
    assert world["member"] not in others and world["admin"] not in others and world["other"] in others
    assert status(world, cid)["status"] == "onTeam"
    assert pending(world).json()["count"] == 0
    # Members see "Suggested by" on the team list too.
    as_user(world["other"])
    team_list = world["client"].get(f"/api/teams/{world['team']}/challenges").json()["challenges"]
    assert team_list[-1]["suggestedByName"] == "Member Person"
    assert world["client"].post(f"/api/teams/{world['team']}/suggestions/{sid}/accept").status_code in (403, 404)


def test_edit_and_add(world):
    cid = own(world)
    suggest(world, cid)
    sid = pending(world).json()["suggestions"][0]["id"]
    as_user(world["admin"])
    url = f"/api/teams/{world['team']}/suggestions/{sid}/accept"
    assert world["client"].post(url, json={"title": "fuck"}).status_code == 422
    assert world["client"].post(url, json={"owner": "me"}).status_code == 422
    response = world["client"].post(url, json={"title": "Swim to the island", "points": 7})
    assert response.status_code == 200
    challenge = response.json()["challenge"]
    assert (challenge["title"], challenge["points"], challenge["description"]) == (
        "Swim to the island", 7, "Across and back.")
    assert world["client"].post(url).status_code == 404, "answered once"


def test_decline_is_silent(world):
    cid = own(world)
    suggest(world, cid)
    sid = pending(world).json()["suggestions"][0]["id"]
    as_user(world["admin"])
    assert world["client"].post(f"/api/teams/{world['team']}/suggestions/{sid}/decline").status_code == 200
    assert world["pushes"] == []
    assert world["db"].challenges.count_documents({"scope": "team"}) == 0


def test_blocked_or_banned_suggesters_are_not_shown(world):
    first, second = own(world, title="One"), own(world, who="other", title="Two")
    suggest(world, first)
    suggest(world, second, who="other")
    world["db"].user_blocks.insert_one({"blockerUserId": world["member"], "blockedUserId": world["admin"],
                                        "createdAt": datetime.utcnow()})
    titles = [r["title"] for r in pending(world).json()["suggestions"]]
    assert titles == ["Two"], "blocked either way"
    assert [r["title"] for r in pending(world, who="owner").json()["suggestions"]] == ["One", "Two"]
    world["db"].users.update_one({"userId": world["other"]}, {"$set": {"isBanned": True}})
    assert [r["title"] for r in pending(world, who="owner").json()["suggestions"]] == ["One"]


def test_suggested_by_hides_a_blocked_suggester(world):
    cid = own(world)
    suggest(world, cid)
    sid = pending(world).json()["suggestions"][0]["id"]
    as_user(world["admin"])
    world["client"].post(f"/api/teams/{world['team']}/suggestions/{sid}/accept")
    world["db"].user_blocks.insert_one({"blockerUserId": world["other"], "blockedUserId": world["member"],
                                        "createdAt": datetime.utcnow()})
    as_user(world["other"])
    row = world["client"].get(f"/api/teams/{world['team']}/challenges").json()["challenges"][-1]
    assert row["suggestedByHidden"] is True and row["suggestedByName"] is None and row["suggestedBy"] is None


# ---------------- cleanup ----------------

def test_leaving_or_being_removed_deletes_pending_suggestions(world):
    one, two = own(world, title="One"), own(world, who="other", title="Two")
    suggest(world, one)
    suggest(world, two, who="other")
    team_system.leave_team(world["db"], world["team"], world["member"])
    team_system.remove_member(world["db"], world["team"], world["owner"], world["other"])
    assert world["db"].team_challenge_suggestions.count_documents({}) == 0
    assert pending(world).json()["count"] == 0


def test_a_deleted_source_withdraws_the_suggestion(world):
    cid = own(world)
    suggest(world, cid)
    ss.withdraw_sources(world["db"], [cid])
    assert pending(world).json()["count"] == 0
    cid2 = own(world, title="Other")
    suggest(world, cid2)
    world["db"].challenges.delete_one({"id": cid2})          # gone some other way
    assert pending(world).json()["count"] == 0


def test_account_deletion_cleans_up(world):
    cid = own(world)
    suggest(world, cid)
    sid = pending(world).json()["suggestions"][0]["id"]
    as_user(world["admin"])
    copy = world["client"].post(f"/api/teams/{world['team']}/suggestions/{sid}/accept").json()["challenge"]
    ss.delete_user_suggestions(world["db"], world["member"])
    assert world["db"].team_challenge_suggestions.count_documents({}) == 0
    assert world["db"].challenges.find_one({"id": copy["id"]})["suggestedBy"] is None, "the copy stays"


def test_no_points_for_suggesting(world):
    cid = own(world)
    suggest(world, cid)
    sid = pending(world).json()["suggestions"][0]["id"]
    as_user(world["admin"])
    world["client"].post(f"/api/teams/{world['team']}/suggestions/{sid}/accept")
    assert world["db"].points_ledger.count_documents({"userId": world["member"]}) == 0

"""
Notification switches kept on the server: New Followers, Challenge Sharing,
Team updates (new team challenge, my suggestion was added) and Likes & adds
on my challenges. A switch that is off means no push from the server.
"""

from datetime import datetime, timedelta

import pytest

from tests.v2_helpers import add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import server  # noqa: E402,F401  (after the helpers, which set JWT_SECRET)
import notification_prefs as prefs
import notification_system


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


@pytest.fixture
def world(monkeypatch):
    db = new_db()
    people = {role: new_user_id(role) for role in ("owner", "admin", "member", "fan")}
    for role, uid in people.items():
        add_profile(db, uid, role.capitalize())
    team_id = make_team(db, people["owner"], "Kapr")
    join_team(db, team_id, people["admin"], role="admin")
    join_team(db, team_id, people["member"])
    client = make_client(monkeypatch, db, people["member"])
    pushes = []

    async def record_push(_db, user_id, title, body, data=None):
        pushes.append((user_id, title, body, data))

    monkeypatch.setattr(notification_system, "send_push_notification", record_push)
    return {"db": db, "client": client, "team": team_id, "pushes": pushes, **people}


def settings(world, who, **changes):
    as_user(world[who])
    if changes:
        return world["client"].patch("/api/me/notification-settings", json=changes)
    return world["client"].get("/api/me/notification-settings")


def own(world, who="member", title="Swim in the lake"):
    as_user(world[who])
    response = world["client"].post("/api/challenges", json={"title": title, "description": "Across.",
                                                              "category": "physical", "points": 5})
    assert response.status_code == 201, response.json()
    return response.json()["challenge"]["id"]


def team_challenge(world, who="admin", title="Clean the park"):
    as_user(world[who])
    return world["client"].post(f"/api/teams/{world['team']}/challenges",
                                json={"title": title, "description": "Bags provided.",
                                      "category": "physical", "points": 4})


# ======================== THE SETTINGS ========================

def test_everything_is_on_until_turned_off(world):
    assert settings(world, "member").json() == {"newFollowers": True, "challengeSharing": True, "likesAndAdds": True,
        "teamNewChallenge": True, "teamSuggestionAccepted": True, "teamCompletions": True,
        "teamWeeklySummary": True, "teamInvitations": True, "friendChallenges": True}


def test_turning_one_off_keeps_the_others(world):
    response = settings(world, "member", teamCompletions=False)
    assert response.status_code == 200
    assert response.json() == {**{"newFollowers": True, "challengeSharing": True, "likesAndAdds": True,
        "teamNewChallenge": True, "teamSuggestionAccepted": True, "teamCompletions": True,
        "teamWeeklySummary": True, "teamInvitations": True, "friendChallenges": True}, "teamCompletions": False}
    assert settings(world, "member").json()["teamCompletions"] is False
    assert settings(world, "admin").json()["teamCompletions"] is True, "per account"


def test_the_old_team_updates_switch_carries_over(world):
    world["db"].notification_prefs.insert_one({"userId": world["member"], "teamUpdates": False})
    values = settings(world, "member").json()
    assert values["teamNewChallenge"] is False and values["teamSuggestionAccepted"] is False
    assert values["teamCompletions"] is True and values["teamWeeklySummary"] is True
    assert "teamUpdates" not in values
    values = settings(world, "admin", teamUpdates=False).json()          # an older app still sets both
    assert values["teamNewChallenge"] is False and values["teamSuggestionAccepted"] is False


@pytest.mark.parametrize("body", [{}, {"dailyReminder": False}, {"teamUpdates": "no"}, {"teamCompletions": 0}])
def test_only_known_switches_and_only_true_or_false(world, body):
    as_user(world["member"])
    assert world["client"].patch("/api/me/notification-settings", json=body).status_code == 422


# ======================== NEW FOLLOWERS ========================

def test_follow_push_respects_new_followers(world):
    as_user(world["fan"])
    world["client"].post(f"/api/users/{world['member']}/follow")
    assert [(p[0], p[1]) for p in world["pushes"]] == [(world["member"], "New Follower! 👤")]
    assert world["pushes"][0][3] == {"type": "new_follower", "followerId": world["fan"]}
    world["pushes"].clear()
    settings(world, "admin", newFollowers=False)
    as_user(world["fan"])
    world["client"].post(f"/api/users/{world['admin']}/follow")
    assert world["pushes"] == []


# ======================== LIKES & ADDS ========================

def test_a_like_tells_the_creator_once_a_day(world):
    challenge_id = own(world, "member")
    as_user(world["fan"])
    world["client"].post(f"/api/challenges/{challenge_id}/like")
    world["client"].delete(f"/api/challenges/{challenge_id}/like")
    response = world["client"].post(f"/api/challenges/{challenge_id}/like")
    assert response.json() == {"liked": True, "likeCount": 1}, "nothing internal leaks"
    likes = [p for p in world["pushes"] if p[1] == "Your challenge was liked"]
    assert len(likes) == 1 and likes[0][0] == world["member"]
    assert likes[0][2] == "Fan liked “Swim in the lake”"
    assert likes[0][3] == {"type": "challenge_liked", "challengeId": challenge_id}


def test_an_add_tells_the_creator(world):
    challenge_id = own(world, "member")
    as_user(world["fan"])
    world["client"].post(f"/api/challenges/{challenge_id}/add")
    world["client"].post(f"/api/challenges/{challenge_id}/add")          # idempotent: no second push
    adds = [p for p in world["pushes"] if p[1] == "Your challenge was added"]
    assert [(p[0], p[2]) for p in adds] == [(world["member"], "Fan added “Swim in the lake” to their list")]


def test_likes_and_adds_off_means_no_push(world):
    challenge_id = own(world, "member")
    settings(world, "member", likesAndAdds=False)
    as_user(world["fan"])
    world["client"].post(f"/api/challenges/{challenge_id}/like")
    world["client"].post(f"/api/challenges/{challenge_id}/add")
    assert world["pushes"] == []


def test_no_push_from_someone_the_creator_blocked(world):
    import asyncio
    from challenge_routes import _notify_creator
    challenge_id = own(world, "member")
    world["db"].user_blocks.insert_one({"blockerUserId": world["member"], "blockedUserId": world["fan"]})
    asyncio.run(_notify_creator(world["db"], "liked", world["member"], world["fan"], challenge_id, "Swim")())
    asyncio.run(_notify_creator(world["db"], "liked", world["member"], world["member"], challenge_id, "Swim")())
    assert world["pushes"] == [], "blocked, or my own action"


# ======================== TEAM UPDATES ========================

def test_a_new_team_challenge_tells_everyone_but_its_author(world):
    response = team_challenge(world)
    assert response.status_code == 201, response.json()
    pushes = [p for p in world["pushes"] if p[1] == "New team challenge"]
    assert {p[0] for p in pushes} == {world["owner"], world["member"]}
    assert pushes[0][2] == "Kapr: Clean the park"
    assert pushes[0][3] == {"type": "team_challenge_added", "teamId": world["team"]}


def test_new_challenge_switch_off_and_the_30_minute_throttle(world):
    settings(world, "owner", teamNewChallenge=False)
    team_challenge(world, title="One")
    team_challenge(world, title="Two")
    pushes = [p for p in world["pushes"] if p[1] == "New team challenge"]
    assert [p[0] for p in pushes] == [world["member"]], "owner off; member once in 30 minutes"


def test_bulk_import_is_one_push(world):
    as_user(world["admin"])
    body = {"challenges": [{"title": f"Bulk {i}", "description": "From the file.", "category": "physical",
                            "points": 2} for i in range(3)]}
    response = world["client"].post(f"/api/teams/{world['team']}/challenges/bulk", json=body)
    assert response.status_code == 200, response.json()
    pushes = [p for p in world["pushes"] if p[0] == world["member"]]
    assert [(p[1], p[2]) for p in pushes] == [("New team challenges", "3 new challenges in Kapr")]


def test_dry_run_pushes_nothing(world):
    as_user(world["admin"])
    body = {"challenges": [{"title": "Bulk", "description": "From the file.", "category": "physical",
                            "points": 2}]}
    world["client"].post(f"/api/teams/{world['team']}/challenges/bulk?dryRun=true", json=body)
    assert world["pushes"] == []


def test_suggestion_added_respects_its_switch(world):
    challenge_id = own(world, "member")
    settings(world, "member", teamSuggestionAccepted=False)
    as_user(world["member"])
    assert world["client"].post(f"/api/challenges/{challenge_id}/suggest").status_code == 201
    as_user(world["admin"])
    sid = world["client"].get(f"/api/teams/{world['team']}/suggestions").json()["suggestions"][0]["id"]
    assert world["client"].post(f"/api/teams/{world['team']}/suggestions/{sid}/accept").status_code == 200
    assert world["member"] not in {p[0] for p in world["pushes"]}
    assert world["owner"] in {p[0] for p in world["pushes"]}, "the owner hears of the new team challenge"


# ======================== THROTTLE AND CLEANUP ========================

def test_throttle_allows_again_after_the_window(world):
    db, now = world["db"], datetime(2030, 1, 1, 12)
    assert prefs.take_throttle(db, "k", 60, now=now) is True
    assert prefs.take_throttle(db, "k", 60, now=now + timedelta(seconds=30)) is False
    assert prefs.take_throttle(db, "k", 60, now=now + timedelta(seconds=61)) is True


def test_a_failed_push_never_raises(world, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("APNs down")
    monkeypatch.setattr(notification_system, "send_push_notification", broken)
    import asyncio
    assert asyncio.run(prefs.push(world["db"], world["member"], "teamNewChallenge", "t", "b")) is False


def test_account_deletion_removes_the_settings(world):
    settings(world, "member", teamCompletions=False)
    prefs.delete_user(world["db"], world["member"])
    assert world["db"].notification_prefs.count_documents({}) == 0


# ======================== TEAM INVITATIONS (2.1) ========================

def invite(world, who="admin", to="fan"):
    as_user(world[who])
    return world["client"].post(f"/api/teams/{world['team']}/invite", json={"userId": world[to]})


def decline(world, who="fan"):
    as_user(world[who])
    invitation = world["client"].get("/api/teams/invitations/incoming").json()["invitations"][0]
    assert world["client"].patch(f"/api/teams/invitations/{invitation['id']}/reject").status_code == 200


def test_an_invitation_is_pushed_to_the_person_invited(world):
    response = invite(world)
    assert response.status_code == 200
    assert set(response.json()) == {"success", "message", "invitationId"}, "the answer is as before"
    assert world["pushes"] == [(world["fan"], "Team invitation", "Admin invited you to join Kapr.",
                                {"type": "team_invitation", "teamId": world["team"]})]


def test_a_refused_invitation_pushes_nothing(world):
    assert invite(world, to="member").status_code == 400, "already in a team"
    invite(world)
    assert invite(world).status_code == 400, "already invited"
    assert len(world["pushes"]) == 1


def test_declined_and_invited_again_is_one_push_a_day(world):
    invite(world)
    decline(world)
    assert invite(world).status_code == 200, "the invitation is there"
    assert len(world["pushes"]) == 1
    world["db"].push_throttle.update_many({}, {"$set": {"at": datetime.utcnow() - timedelta(days=2)}})
    decline(world)
    invite(world)
    assert len(world["pushes"]) == 2


def test_the_invitations_switch_and_muting_the_team(world):
    settings(world, "fan", teamInvitations=False)
    assert invite(world).status_code == 200
    assert world["pushes"] == []
    settings(world, "fan", teamInvitations=True)
    prefs.set_muted(world["db"], world["fan"], world["team"], True)
    decline(world)
    invite(world)
    assert world["pushes"] == []


@pytest.mark.parametrize("blocker, blocked", [("fan", "admin"), ("admin", "fan")])
def test_no_push_between_people_who_blocked_each_other(world, blocker, blocked):
    import block_system
    block_system.block_user(world["db"], world[blocker], world[blocked])
    invite(world)
    assert world["pushes"] == []


def test_a_failed_push_keeps_the_invitation(world, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("APNs is down")
    monkeypatch.setattr(notification_system, "send_push_notification", broken)
    assert invite(world).status_code == 200
    assert world["db"].team_invitations.count_documents({"inviteeId": world["fan"], "status": "pending"}) == 1


def test_friends_chosen_when_creating_a_team_are_told(world):
    other = new_user_id("other")
    add_profile(world["db"], other, "Other")
    as_user(world["fan"])
    response = world["client"].post("/api/teams", json={
        "name": "Mill crew", "invitedUserIds": [other, world["member"], world["fan"]]})
    assert response.status_code == 200, response.json()
    assert set(response.json()) == {"team", "members"}, "the answer is as before"
    team_id = response.json()["team"]["id"]
    assert world["pushes"] == [(other, "Team invitation", "Fan invited you to join Mill crew.",
                                {"type": "team_invitation", "teamId": team_id})], "not the member of another team"


def test_an_invitation_that_reached_nobody_does_not_use_up_the_daily_push(world, monkeypatch):
    """No device token when first invited: inviting again the same day sends it."""
    answers = [{"success": False, "message": "User has no registered device"}, {"success": True}, {"success": True}]
    sent = []

    async def apple(_db, user_id, title, body, data=None):
        sent.append(user_id)
        return answers[len(sent) - 1]
    monkeypatch.setattr(notification_system, "send_push_notification", apple)
    invite(world)
    decline(world)
    invite(world)
    assert sent == [world["fan"]] * 2
    decline(world)
    invite(world)
    assert len(sent) == 2, "delivered once today: no more"


def test_the_log_says_why_an_invitation_push_was_not_sent(world, capsys):
    settings(world, "fan", teamInvitations=False)
    invite(world)
    assert f"(teamInvitations) to {world['fan']}: switched off or team muted" in capsys.readouterr().out

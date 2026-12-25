"""
Sharing challenges in the app (replaces task sharing): to friends (people I
follow) or my team, an inbox with Add (server-side copy) and Dismiss, the
profanity filter, limits, block rules and the "Challenge Sharing" switch.
"""

import json
import os

import pytest

from tests.v2_helpers import add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import server  # noqa: E402,F401  (after the helpers, which set JWT_SECRET)
import challenge_sharing
import challenge_system as cs
import notification_system

SEED = json.load(open(os.path.join(os.path.dirname(__file__), "..", "seed", "challenges_general.json"),
                      encoding="utf-8"))


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


@pytest.fixture
def world(monkeypatch):
    db = new_db()
    cs.upsert_seed(db, SEED["challenges"][:3], scope="global")
    people = {role: new_user_id(role) for role in ("ana", "ben", "cem", "dan", "eve")}
    for role, uid in people.items():
        add_profile(db, uid, role.capitalize())
    # Ana and Ben, Ana and Cem follow each other (friends, 2.1); Dan is a stranger.
    for friend in ("ben", "cem"):
        db.follows.insert_one({"followerId": people["ana"], "followedId": people[friend]})
        db.follows.insert_one({"followerId": people[friend], "followedId": people["ana"]})
    client = make_client(monkeypatch, db, people["ana"])
    pushes = []

    async def record_push(_db, user_id, title, body, data=None):
        pushes.append((user_id, title, body, data))

    monkeypatch.setattr(notification_system, "send_push_notification", record_push)
    catalog = db.challenges.find_one({"scope": "global"})["id"]
    return {"db": db, "client": client, "pushes": pushes, "catalog": catalog, **people}


def share(world, challenge_id, who="ana", **body):
    as_user(world[who])
    return world["client"].post(f"/api/challenges/{challenge_id}/share", json=body)


def inbox(world, who):
    as_user(world[who])
    response = world["client"].get("/api/me/challenge-shares")
    assert response.status_code == 200, response.json()
    return response.json()["shares"]


def own(world, who, title="Swim in the lake"):
    as_user(world[who])
    response = world["client"].post("/api/challenges", json={"title": title, "description": "Across.",
                                                              "category": "physical", "points": 5})
    assert response.status_code == 201, response.json()
    return response.json()["challenge"]["id"]


# ======================== SENDING ========================

def test_share_with_friends_lands_in_their_inbox_with_a_push(world):
    response = share(world, world["catalog"], recipientIds=[world["ben"], world["cem"]], message="Let's do it")
    assert response.status_code == 200, response.json()
    assert response.json() == {"sent": 2, "skipped": []}
    [item] = inbox(world, "ben")
    assert item["senderName"] == "Ana" and item["message"] == "Let's do it" and item["available"] is True
    assert item["challenge"]["id"] == world["catalog"] and item["viaTeam"] is False
    assert {p[0] for p in world["pushes"]} == {world["ben"], world["cem"]}
    assert world["pushes"][0][1] == "Ana shared a challenge"
    assert world["pushes"][0][3] == {"type": "challenge_shared"}


def test_one_way_follows_are_not_friends_but_teammates_are(world):
    """2.1: share with partners only: mutual follows and teammates."""
    db = world["db"]
    db.follows.insert_one({"followerId": world["ana"], "followedId": world["dan"]})     # Ana → Dan only
    db.follows.insert_one({"followerId": world["eve"], "followedId": world["ana"]})     # Eve → Ana only
    response = share(world, world["catalog"], recipientIds=[world["dan"], world["eve"]])
    assert response.json()["sent"] == 0
    assert {s["reason"] for s in response.json()["skipped"]} == {"not_friend"}
    team = make_team(db, world["ana"], "Mill")
    join_team(db, team, world["dan"])
    response = share(world, world["catalog"], recipientIds=[world["dan"]])
    assert response.json() == {"sent": 1, "skipped": []}, "a teammate is a partner without following"


def test_only_people_i_follow_and_never_myself(world):
    response = share(world, world["catalog"], recipientIds=[world["dan"], world["ana"], world["ben"]])
    assert response.json() == {"sent": 1, "skipped": [{"userId": world["dan"], "reason": "not_friend"}]}
    assert inbox(world, "dan") == []


@pytest.mark.parametrize("body,detail", [
    ({}, "Choose friends or your team"),
    ({"recipientIds": ["x"] * 0 + [f"u{i}" for i in range(21)]}, "Up to 20 people at a time"),
])
def test_bad_targets_are_422(world, body, detail):
    response = share(world, world["catalog"], **body)
    assert response.status_code == 422 and response.json()["detail"] == detail


def test_note_is_checked_by_the_profanity_filter_and_limited(world):
    assert share(world, world["catalog"], recipientIds=[world["ben"]], message="fuck").status_code == 422
    assert share(world, world["catalog"], recipientIds=[world["ben"]], message="x" * 141).status_code == 422
    assert world["db"].challenge_shares.count_documents({}) == 0


def test_unknown_or_invisible_challenge_is_404(world):
    assert share(world, "nope", recipientIds=[world["ben"]]).status_code == 404
    team_id = make_team(world["db"], world["dan"], "Other team")
    hidden = cs.create_team_challenge(world["db"], team_id, world["dan"], title="Team only",
                                      description="Only us.", category="physical", points=3)
    assert share(world, hidden["id"], recipientIds=[world["ben"]]).status_code == 404


def test_blocked_and_banned_friends_are_skipped_without_saying_why(world):
    db = world["db"]
    db.user_blocks.insert_one({"blockerUserId": world["ben"], "blockedUserId": world["ana"]})
    db.users.update_one({"userId": world["cem"]}, {"$set": {"isBanned": True}})
    response = share(world, world["catalog"], recipientIds=[world["ben"], world["cem"]])
    assert response.json()["sent"] == 0
    assert {s["reason"] for s in response.json()["skipped"]} == {"unavailable"}


def test_no_second_pending_share_and_nothing_already_on_the_list(world):
    share(world, world["catalog"], recipientIds=[world["ben"]])
    again = share(world, world["catalog"], recipientIds=[world["ben"]])
    assert again.json()["skipped"] == [{"userId": world["ben"], "reason": "already_shared"}]
    as_user(world["cem"])
    world["client"].post(f"/api/challenges/{world['catalog']}/add")
    added = share(world, world["catalog"], recipientIds=[world["cem"]])
    assert added.json()["skipped"] == [{"userId": world["cem"], "reason": "already_added"}]


def test_ten_shares_a_day_to_the_same_person(world):
    ids = [c["id"] for c in world["db"].challenges.find({"scope": "global"})]
    for index in range(challenge_sharing.PER_PAIR_DAILY):
        world["db"].challenge_shares.insert_one({
            "id": f"old-{index}", "senderId": world["ana"], "recipientId": world["ben"],
            "challengeId": "elsewhere", "status": "dismissed", "createdAt": __import__("datetime").datetime.utcnow()})
    response = share(world, ids[1], recipientIds=[world["ben"]])
    assert response.json()["skipped"] == [{"userId": world["ben"], "reason": "limit"}]


def test_share_requests_are_rate_limited(world):
    from rate_limiter import RATE_LIMITS
    limit = RATE_LIMITS["challenge_share"]["requests"]
    for _ in range(limit):
        share(world, world["catalog"], recipientIds=[world["dan"]])        # skipped, still counted
    assert share(world, world["catalog"], recipientIds=[world["dan"]]).status_code == 429


# ======================== TEAM ========================

def test_team_share_needs_the_share_permission_and_reaches_every_member(world):
    db = world["db"]
    team_id = make_team(db, world["dan"], "Kapr")
    join_team(db, team_id, world["ana"])                      # a plain member: not allowed by default
    join_team(db, team_id, world["eve"])
    assert share(world, world["catalog"], team=True).status_code == 403
    db.team_members.update_one({"teamId": team_id, "userId": world["ana"]}, {"$set": {"role": "admin"}})
    response = share(world, world["catalog"], team=True)
    assert response.json() == {"sent": 2, "skipped": []}
    [item] = inbox(world, "eve")
    assert item["viaTeam"] is True


def test_team_share_without_a_team_is_403(world):
    assert share(world, world["catalog"], team=True).status_code == 403


def test_a_team_challenge_only_goes_to_people_on_that_team(world):
    db = world["db"]
    team_id = make_team(db, world["ana"], "Kapr")
    join_team(db, team_id, world["ben"])
    challenge = cs.create_team_challenge(db, team_id, world["ana"], title="Team swim",
                                         description="Together.", category="physical", points=4)
    response = share(world, challenge["id"], recipientIds=[world["ben"], world["cem"]])
    assert response.json() == {"sent": 1, "skipped": [{"userId": world["cem"], "reason": "not_in_team"}]}


# ======================== COMMUNITY CHALLENGES AND PRIVACY ========================

def test_my_own_challenge_can_be_shared_even_with_a_private_profile(world):
    db = world["db"]
    db.user_privacy.update_one({"userId": world["ana"]}, {"$set": {"profilePublic": False}})
    challenge_id = own(world, "ana")
    # Dan is Ana's teammate (a partner) but doesn't follow her: he can't see her private
    # profile's challenges normally, but the share lets him add it.
    team = make_team(db, world["ana"], "Mill")
    join_team(db, team, world["dan"])
    assert share(world, challenge_id, recipientIds=[world["dan"]]).json()["sent"] == 1
    as_user(world["dan"])
    assert world["client"].post(f"/api/challenges/{challenge_id}/add").status_code == 404
    [item] = inbox(world, "dan")
    response = world["client"].post(f"/api/me/challenge-shares/{item['id']}/add")
    assert response.status_code == 200, response.json()
    assert response.json()["instance"]["challengeId"] == challenge_id
    assert response.json()["instance"]["points"] == 3, "another user's challenge pays at most 3, as from the catalog"


def test_someone_elses_challenge_only_while_its_creator_is_public(world):
    db = world["db"]
    challenge_id = own(world, "dan")
    db.follows.insert_one({"followerId": world["ana"], "followedId": world["dan"]})
    db.user_privacy.update_one({"userId": world["dan"]}, {"$set": {"profilePublic": False}})
    response = share(world, challenge_id, recipientIds=[world["ben"]])
    assert response.status_code == 403


# ======================== INBOX: ADD AND DISMISS ========================

def test_add_copies_on_the_server_and_tells_the_creator(world):
    challenge_id = own(world, "cem", "Read a book")
    world["pushes"].clear()
    share(world, challenge_id, recipientIds=[world["ben"]])
    [item] = inbox(world, "ben")
    response = world["client"].post(f"/api/me/challenge-shares/{item['id']}/add")
    assert response.status_code == 200
    instance = response.json()["instance"]
    stored = world["db"].user_challenges.find_one({"userId": world["ben"], "challengeId": challenge_id})
    assert stored["title"] == "Read a book" and stored["sourceCreatorId"] == world["cem"]
    assert instance["id"] == stored["id"]
    assert inbox(world, "ben") == []
    assert world["db"].challenges.find_one({"id": challenge_id})["addCount"] == 1
    assert (world["cem"], "Your challenge was added") in {(p[0], p[1]) for p in world["pushes"]}
    # Adding again is harmless (the same instance).
    again = world["client"].post(f"/api/me/challenge-shares/{item['id']}/add")
    assert again.status_code == 200 and again.json()["instance"]["id"] == instance["id"]


def test_dismiss_removes_it_and_add_afterwards_is_409(world):
    share(world, world["catalog"], recipientIds=[world["ben"]])
    [item] = inbox(world, "ben")
    assert world["client"].post(f"/api/me/challenge-shares/{item['id']}/dismiss").json() == {"success": True}
    assert inbox(world, "ben") == []
    assert world["client"].post(f"/api/me/challenge-shares/{item['id']}/add").status_code == 409


def test_someone_elses_share_is_404(world):
    share(world, world["catalog"], recipientIds=[world["ben"]])
    share_id = world["db"].challenge_shares.find_one({})["id"]
    as_user(world["cem"])
    assert world["client"].post(f"/api/me/challenge-shares/{share_id}/add").status_code == 404
    assert world["client"].post(f"/api/me/challenge-shares/{share_id}/dismiss").status_code == 404


def test_a_challenge_that_went_away_shows_as_unavailable_and_add_is_410(world):
    challenge_id = own(world, "ana")
    share(world, challenge_id, recipientIds=[world["ben"]])
    world["db"].challenges.update_one({"id": challenge_id}, {"$set": {"hidden": True}})
    [item] = inbox(world, "ben")
    assert item["available"] is False and item["challenge"]["title"] == "Swim in the lake"
    response = world["client"].post(f"/api/me/challenge-shares/{item['id']}/add")
    assert response.status_code == 410


def test_a_block_after_sharing_hides_the_share(world):
    share(world, world["catalog"], recipientIds=[world["ben"]])
    share_id = world["db"].challenge_shares.find_one({})["id"]
    as_user(world["ben"])
    assert world["client"].post("/api/social/block", json={"blockedUserId": world["ana"]}).status_code in (200, 201)
    assert inbox(world, "ben") == []
    assert world["db"].challenge_shares.find_one({"id": share_id})["status"] == "dismissed"
    assert world["client"].post(f"/api/me/challenge-shares/{share_id}/add").status_code == 404


def test_a_banned_senders_shares_are_hidden(world):
    share(world, world["catalog"], recipientIds=[world["ben"]])
    world["db"].users.update_one({"userId": world["ana"]}, {"$set": {"isBanned": True}})
    assert inbox(world, "ben") == []


# ======================== THE SWITCH ========================

def test_challenge_sharing_switch_off_means_no_push_but_the_share_arrives(world):
    as_user(world["ben"])
    assert world["client"].patch("/api/me/notification-settings",
                                 json={"challengeSharing": False}).json()["challengeSharing"] is False
    share(world, world["catalog"], recipientIds=[world["ben"], world["cem"]])
    assert [p[0] for p in world["pushes"]] == [world["cem"]]
    assert len(inbox(world, "ben")) == 1


def test_account_deletion_removes_shares(world):
    share(world, world["catalog"], recipientIds=[world["ben"]])
    challenge_sharing.delete_user(world["db"], world["ben"])
    assert world["db"].challenge_shares.count_documents({}) == 0


# ======================== OLD TASK SHARING IS GONE ========================

@pytest.mark.parametrize("method,path", [
    ("post", "/api/shares"), ("get", "/api/shares/incoming"), ("post", "/api/share"),
    ("get", "/api/teams/tasks/incoming"), ("post", "/api/teams/t1/share-task"),
])
def test_old_task_sharing_routes_are_gone(world, method, path):
    response = getattr(world["client"], method)(path, **({"json": {}} if method == "post" else {}))
    assert response.status_code in (404, 405)


def test_old_share_web_page_is_gone(world):
    assert world["client"].get("/share/ABC123").status_code == 404

"""
2.1 friend challenges (PR 4, friend_challenges.py): invite → accept/decline →
either partner completes → the other confirms → both get the points (once per
user per challenge). State machine and wrong actors, expiry on read,
simultaneous Complete, one live attempt per pair, eligibility, block, hidden
challenge, account deletion, points/ledger/streak/badges/team feed, pushes and limits.
"""

import json
import os
from datetime import datetime, timedelta

import pytest

from tests.v2_helpers import add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import challenge_system as cs
import friend_challenges as fc
import notification_system
import points_ledger

SEED = json.load(open(os.path.join(os.path.dirname(__file__), "..", "seed", "challenges_general.json"),
                      encoding="utf-8"))


def follow(db, a, b):
    db.follows.insert_one({"followerId": a, "followedId": b, "createdAt": datetime.utcnow()})


@pytest.fixture
def db():
    database = new_db()
    cs.upsert_seed(database, SEED["challenges"], scope="global")
    return database


@pytest.fixture
def w(monkeypatch, db):
    """ana and ben follow each other; cem follows ana only; dan is ana's teammate (no follows)."""
    ids = {}
    for name in ("ana", "ben", "cem", "dan", "eve"):
        ids[name] = new_user_id(name)
        add_profile(db, ids[name], name.capitalize())
    follow(db, ids["ana"], ids["ben"]); follow(db, ids["ben"], ids["ana"])
    follow(db, ids["cem"], ids["ana"])
    team = make_team(db, ids["ana"], "Mill")
    join_team(db, team, ids["dan"])
    client = make_client(monkeypatch, db, ids["ana"])
    pushes = []

    async def record_push(_db, user_id, title, body, data=None):
        pushes.append({"to": user_id, "title": title, "body": body, "data": data or {}})

    monkeypatch.setattr(notification_system, "send_push_notification", record_push)
    yield {**ids, "client": client, "db": db, "team": team, "pushes": pushes,
           "F1": db.challenges.find_one({"seedKey": "F1"}), "F2": db.challenges.find_one({"seedKey": "F2"}),
           "F3": db.challenges.find_one({"seedKey": "F3"}),
           "G": db.challenges.find_one({"scope": "global", "requiresFriend": {"$ne": True}})}
    reset_auth()


def call(w, who, method, path, **kwargs):
    as_user(w[who])
    return getattr(w["client"], method)(f"/api{path}", **kwargs)


def invite(w, who="ana", to="ben", challenge="F1", message=None):
    body = {"challengeId": w[challenge]["id"], "partnerId": w[to]}
    if message is not None:
        body["message"] = message
    return call(w, who, "post", "/friend-challenges", json=body)


def act(w, who, fc_id, action, json=None):
    return call(w, who, "post", f"/friend-challenges/{fc_id}/{action}", json=json)


def started(w, a="ana", b="ben", challenge="F1"):
    """An accepted attempt between a (inviter) and b."""
    response = invite(w, a, b, challenge)
    assert response.status_code == 201, response.text
    fc_id = response.json()["friendChallenge"]["id"]
    assert act(w, b, fc_id, "accept").status_code == 200
    return fc_id


def done(w, a="ana", b="ben", challenge="F1"):
    fc_id = started(w, a, b, challenge)
    assert act(w, a, fc_id, "complete").status_code == 200
    response = act(w, b, fc_id, "confirm")
    assert response.status_code == 200, response.text
    return fc_id, response.json()


def doc(w, fc_id):
    return w["db"].friend_challenges.find_one({"id": fc_id})


def points(w, who):
    return points_ledger.total_points(w["db"], w[who])


def my_rows(w, who):
    body = call(w, who, "get", "/me/challenges").json()
    return body if isinstance(body, list) else body.get("challenges") or body.get("instances") or []


# ======================== THE HAPPY PATH ========================

def test_invite_accept_complete_confirm_pays_both(w):
    response = invite(w, message="Saturday?")
    assert response.status_code == 201
    item = response.json()["friendChallenge"]
    assert item["status"] == "invited" and item["role"] == "inviter"
    assert item["partner"] == {"userId": w["ben"], "displayName": "Ben", "deleted": False, "unavailable": False}
    assert item["challenge"]["id"] == w["F1"]["id"] and item["challenge"]["points"] == w["F1"]["points"]
    assert item["challenge"]["description"] and item["message"] == "Saturday?"
    assert item["expiresAt"] and item["instanceId"] is None and item["again"] is False

    accepted = act(w, "ben", item["id"], "accept").json()
    assert accepted["friendChallenge"]["status"] == "accepted" and accepted["friendChallenge"]["role"] == "invitee"
    assert accepted["friendChallenge"]["instanceId"] == accepted["instance"]["id"]
    assert accepted["instance"]["friendChallenge"]["partner"]["displayName"] == "Ana"
    assert any(r["challengeId"] == w["F1"]["id"] for r in my_rows(w, "ana")), "both partners get a list instance"

    completed = act(w, "ana", item["id"], "complete").json()
    assert completed["confirmed"] is False
    assert completed["friendChallenge"]["status"] == "pending_confirmation"
    assert completed["friendChallenge"]["completion"]["byMe"] is True
    assert completed["friendChallenge"]["expiresAt"]

    confirmed = act(w, "ben", item["id"], "confirm").json()
    assert confirmed["confirmed"] is True and confirmed["friendChallenge"]["status"] == "completed"
    assert confirmed["friendChallenge"]["completion"]["byMe"] is False
    assert confirmed["pointsAwarded"] == w["F1"]["points"]
    assert confirmed["totalPoints"] == w["F1"]["points"]
    assert "first_friend_challenge" in [b["id"] for b in confirmed["newBadges"]]
    assert confirmed["instance"]["status"] == "completed"
    assert points(w, "ana") == points(w, "ben") == w["F1"]["points"]
    assert w["db"].user_badges.find_one({"userId": w["ana"], "badgeId": "first_friend_challenge"}), "completer too"
    assert w["db"].user_badges.find_one({"userId": w["ana"], "badgeId": "cat_friends_bronze"})


def test_pushes_go_to_the_right_person_and_respect_the_switch(w):
    fc_id = started(w)
    act(w, "ana", fc_id, "complete")
    act(w, "ben", fc_id, "confirm")
    kinds = [(p["to"], p["data"].get("type")) for p in w["pushes"] if "friendChallengeId" in p["data"]]
    assert kinds == [(w["ben"], "friend_challenge_invite"), (w["ana"], "friend_challenge_accepted"),
                     (w["ben"], "friend_challenge_confirm_request"), (w["ana"], "friend_challenge_confirmed")]
    assert all(p["data"]["friendChallengeId"] == fc_id for p in w["pushes"] if "friendChallengeId" in p["data"])
    assert any("Ana" in p["title"] for p in w["pushes"] if p["to"] == w["ben"])

    w["pushes"].clear()
    assert call(w, "ben", "patch", "/me/notification-settings", json={"friendChallenges": False}).status_code == 200
    invite(w, "ana", "ben", "F2")
    assert not [p for p in w["pushes"] if p["to"] == w["ben"]], "switch off: no push"


def test_decline_ends_it_without_a_push(w):
    fc_id = invite(w).json()["friendChallenge"]["id"]
    w["pushes"].clear()
    response = act(w, "ben", fc_id, "decline")
    assert response.json()["friendChallenge"]["status"] == "declined"
    assert "liveKey" not in doc(w, fc_id)
    assert not w["pushes"]
    assert act(w, "ben", fc_id, "decline").status_code == 200, "a repeated tap is fine"
    assert act(w, "ben", fc_id, "accept").status_code == 409


# ======================== WRONG ACTORS AND STATES ========================

def test_only_the_invitee_answers_and_strangers_see_nothing(w):
    fc_id = invite(w).json()["friendChallenge"]["id"]
    assert act(w, "ana", fc_id, "accept").status_code == 403
    assert act(w, "ana", fc_id, "decline").status_code == 403
    assert act(w, "ben", fc_id, "cancel").status_code == 403, "the invitee declines instead"
    for action in ("accept", "decline", "cancel", "complete", "confirm", "reject-completion", "seen"):
        assert act(w, "cem", fc_id, action).status_code == 404, action
    assert act(w, "ana", "nope", "accept").status_code == 404


def test_actions_out_of_order_are_409_with_a_code(w):
    fc_id = invite(w).json()["friendChallenge"]["id"]
    for who, action in (("ana", "complete"), ("ben", "confirm"), ("ben", "reject-completion")):
        response = act(w, who, fc_id, action)
        assert response.status_code == 409 and response.json()["code"] == "wrong_state", action
    act(w, "ben", fc_id, "accept")
    assert act(w, "ben", fc_id, "accept").status_code == 200, "a repeated accept is fine"
    assert act(w, "ana", fc_id, "confirm").json()["code"] == "wrong_state"
    act(w, "ana", fc_id, "complete")
    assert act(w, "ana", fc_id, "confirm").status_code == 409, "you can't confirm your own completion"
    assert act(w, "ana", fc_id, "complete").status_code == 409, "already waiting"
    assert act(w, "ana", fc_id, "reject-completion").status_code == 409
    act(w, "ben", fc_id, "confirm")
    for who, action in (("ana", "cancel"), ("ben", "complete"), ("ben", "confirm")):
        assert act(w, who, fc_id, action).status_code == 409, action


def test_reject_completion_goes_back_to_accepted(w):
    fc_id = started(w)
    act(w, "ana", fc_id, "complete")
    response = act(w, "ben", fc_id, "reject-completion")
    assert response.json()["friendChallenge"]["status"] == "accepted"
    assert response.json()["friendChallenge"]["completion"] is None
    assert act(w, "ben", fc_id, "complete").json()["friendChallenge"]["completion"]["byMe"] is True
    assert act(w, "ana", fc_id, "confirm").status_code == 200
    assert points(w, "ana") == points(w, "ben") == w["F1"]["points"]


def test_simultaneous_complete_counts_as_the_confirmation(w):
    fc_id = started(w)
    act(w, "ana", fc_id, "complete")
    response = act(w, "ben", fc_id, "complete")
    assert response.status_code == 200
    body = response.json()
    assert body["confirmed"] is True and body["friendChallenge"]["status"] == "completed"
    assert body["pointsAwarded"] == w["F1"]["points"]
    assert points(w, "ana") == points(w, "ben") == w["F1"]["points"]


def test_a_lost_race_to_pending_turns_into_the_confirmation(w, monkeypatch):
    """Both tap Complete at once: ben reads `accepted`, but ana's write lands first."""
    fc_id = started(w)
    real_move = fc._move
    raced = {"done": False}

    def racing_move(db, d, from_statuses, fields, **kw):
        if not raced["done"] and fields.get("status") == fc.PENDING:
            raced["done"] = True
            fc.complete(db, w["ana"], fc_id)                      # ana wins
        return real_move(db, d, from_statuses, fields, **kw)

    monkeypatch.setattr(fc, "_move", racing_move)
    body = act(w, "ben", fc_id, "complete").json()
    assert body["confirmed"] is True and doc(w, fc_id)["status"] == "completed"
    assert doc(w, fc_id)["completion"]["byUserId"] == w["ana"]


def test_cancel_by_inviter_or_either_partner_once_accepted_removes_open_instances(w):
    fc_id = invite(w).json()["friendChallenge"]["id"]
    assert act(w, "ana", fc_id, "cancel").json()["friendChallenge"]["status"] == "cancelled"
    fc_id = started(w)
    ids = doc(w, fc_id)["instanceIds"]
    assert w["db"].user_challenges.count_documents({"id": {"$in": list(ids.values())}}) == 2
    assert act(w, "ben", fc_id, "cancel").json()["friendChallenge"]["status"] == "cancelled"
    assert doc(w, fc_id)["cancelledBy"] == w["ben"]
    assert w["db"].user_challenges.count_documents({"id": {"$in": list(ids.values())}}) == 0
    assert invite(w).status_code == 201, "a cancelled attempt frees the pair"


def test_solo_complete_and_delete_of_a_friend_instance_are_refused(w):
    fc_id = started(w)
    instance_id = doc(w, fc_id)["instanceIds"][w["ana"]]
    solo = call(w, "ana", "post", f"/me/challenges/{instance_id}/complete")
    assert solo.status_code == 409 and solo.json()["code"] == "requires_friend"
    delete = call(w, "ana", "delete", f"/me/challenges/{instance_id}")
    assert delete.status_code == 409 and delete.json()["code"] == "friend_challenge"


# ======================== ELIGIBILITY AND LIMITS ========================

def test_friends_and_teammates_can_be_invited_one_way_follows_cannot(w):
    assert invite(w, "ana", "ben").status_code == 201, "mutual follow"
    assert invite(w, "ana", "dan").status_code == 201, "teammate"
    for who, to in (("ana", "cem"), ("cem", "ana"), ("ana", "eve")):
        response = invite(w, who, to)
        assert response.status_code == 403 and response.json()["code"] == "not_partner", (who, to)
    assert invite(w, "ana", "ana").status_code == 422


def test_only_friend_challenges_can_be_invited_to(w):
    response = invite(w, challenge="G")
    assert response.status_code == 422 and response.json()["code"] == "not_friend_challenge"
    missing = call(w, "ana", "post", "/friend-challenges", json={"challengeId": "nope", "partnerId": w["ben"]})
    assert missing.status_code == 404
    w["db"].challenges.update_one({"id": w["F2"]["id"]}, {"$set": {"hidden": True}})
    assert invite(w, challenge="F2").status_code == 404


@pytest.mark.parametrize("how", ["i_blocked", "they_blocked", "banned"])
def test_blocked_or_banned_partners_cannot_be_invited(w, how):
    db = w["db"]
    if how == "banned":
        db.users.update_one({"userId": w["ben"]}, {"$set": {"isBanned": True}})
    else:
        a, b = (w["ana"], w["ben"]) if how == "i_blocked" else (w["ben"], w["ana"])
        db.user_blocks.insert_one({"blockerUserId": a, "blockedUserId": b, "createdAt": datetime.utcnow()})
    assert invite(w).json()["code"] == "not_partner"


def test_eligibility_is_checked_at_invite_time_only(w):
    fc_id = invite(w).json()["friendChallenge"]["id"]
    w["db"].follows.delete_many({"followerId": w["ben"], "followedId": w["ana"]})    # ben unfollows
    assert act(w, "ben", fc_id, "accept").status_code == 200


def test_one_live_attempt_per_pair_and_challenge_in_either_direction(w):
    fc_id = invite(w).json()["friendChallenge"]["id"]
    again = invite(w, "ben", "ana")
    assert again.status_code == 409 and again.json()["code"] == "already_open"
    assert invite(w, "ana", "ben", "F2").status_code == 201, "another challenge is fine"
    assert invite(w, "ana", "dan").status_code == 201, "another partner is fine"
    act(w, "ben", fc_id, "accept"); act(w, "ana", fc_id, "complete"); act(w, "ben", fc_id, "confirm")
    assert invite(w).json()["code"] == "already_done", "a pair does each challenge together once"


def test_the_live_key_is_unique_in_the_database(w):
    from pymongo.errors import DuplicateKeyError
    fc_id = invite(w).json()["friendChallenge"]["id"]
    row = dict(doc(w, fc_id)); row.pop("_id"); row["id"] = "other"
    with pytest.raises(DuplicateKeyError):
        w["db"].friend_challenges.insert_one(row)


def test_reinvite_after_a_decline_waits_24_hours(w):
    fc_id = invite(w).json()["friendChallenge"]["id"]
    act(w, "ben", fc_id, "decline")
    for who, to in (("ana", "ben"), ("ben", "ana")):
        response = invite(w, who, to)
        assert response.status_code == 409 and response.json()["code"] == "declined_recently"
    w["db"].friend_challenges.update_one({"id": fc_id},
                                         {"$set": {"respondedAt": datetime.utcnow() - timedelta(hours=25)}})
    assert invite(w).status_code == 201


def test_invite_limits(w, monkeypatch):
    monkeypatch.setattr(fc, "DAILY_PER_PERSON", 2)
    assert invite(w, challenge="F1").status_code == 201
    assert invite(w, challenge="F2").status_code == 201
    third = invite(w, challenge="F3")
    assert third.status_code == 429 and third.json()["code"] == "limit"

    monkeypatch.setattr(fc, "DAILY_PER_PERSON", 99)
    monkeypatch.setattr(fc, "OPEN_OUTGOING", 3)
    assert invite(w, "ana", "dan", "F1").status_code == 201
    response = invite(w, "ana", "dan", "F2")
    assert response.status_code == 429 and "unanswered" in response.json()["detail"]

    monkeypatch.setattr(fc, "OPEN_OUTGOING", 99)
    monkeypatch.setattr(fc, "DAILY_INVITES", 3)
    assert invite(w, "ana", "dan", "F2").json()["code"] == "limit"


def test_the_hourly_rate_limit_applies(w):
    import rate_limiter
    limit = rate_limiter.RATE_LIMITS["friend_invite"]["requests"]
    for _ in range(limit):
        rate_limiter.check_rate_limit(w["ana"], "friend_invite")
    assert invite(w).status_code == 429


def test_the_note_is_checked(w):
    assert invite(w, message="x" * 141).status_code == 422
    assert invite(w, message="  ").json()["friendChallenge"]["message"] == ""


def test_partners_endpoint_says_who_can_be_invited_and_why_not(w):
    plain = call(w, "ana", "get", "/me/friend-partners").json()["partners"]
    assert {p["userId"]: p["relations"] for p in plain} == {w["ben"]: ["mutual"], w["dan"]: ["team"]}
    assert all(p["available"] for p in plain)

    fc_id = invite(w).json()["friendChallenge"]["id"]
    rows = call(w, "ana", "get", f"/me/friend-partners?challengeId={w['F1']['id']}").json()["partners"]
    by_id = {p["userId"]: p for p in rows}
    assert by_id[w["ben"]] == {"userId": w["ben"], "displayName": "Ben", "relations": ["mutual"],
                               "available": False, "reason": "already_open"}
    assert by_id[w["dan"]]["available"] is True and "reason" not in by_id[w["dan"]]
    act(w, "ben", fc_id, "decline")
    rows = call(w, "ana", "get", f"/me/friend-partners?challengeId={w['F1']['id']}").json()["partners"]
    assert {p["userId"]: p.get("reason") for p in rows}[w["ben"]] == "declined_recently"
    assert call(w, "ana", "get", f"/me/friend-partners?challengeId={w['G']['id']}").status_code == 422


# ======================== EXPIRY (evaluated on read) ========================

def test_an_unanswered_invitation_expires_after_7_days(w):
    fc_id = invite(w).json()["friendChallenge"]["id"]
    row = doc(w, fc_id)
    assert row["inviteExpiresAt"] - row["invitedAt"] == timedelta(days=7)
    w["db"].friend_challenges.update_one({"id": fc_id},
                                         {"$set": {"inviteExpiresAt": datetime.utcnow() - timedelta(seconds=1)}})
    assert call(w, "ben", "get", "/me/friend-challenges").json()["items"] == []
    assert doc(w, fc_id)["status"] == "expired" and "liveKey" not in doc(w, fc_id)
    assert act(w, "ben", fc_id, "accept").json()["code"] == "wrong_state"
    assert invite(w).status_code == 201, "the pair can try again"


def test_an_unanswered_confirmation_goes_back_to_accepted(w):
    fc_id = started(w)
    act(w, "ana", fc_id, "complete")
    row = doc(w, fc_id)
    assert row["completion"]["confirmExpiresAt"] - row["completion"]["at"] == timedelta(days=7)
    w["db"].friend_challenges.update_one(
        {"id": fc_id}, {"$set": {"completion.confirmExpiresAt": datetime.utcnow() - timedelta(seconds=1)}})
    assert act(w, "ben", fc_id, "confirm").json()["code"] == "wrong_state"
    assert doc(w, fc_id)["status"] == "accepted" and doc(w, fc_id)["completion"] is None
    assert act(w, "ben", fc_id, "complete").status_code == 200, "Complete can be tapped again"


# ======================== LISTING ========================

def test_list_counts_and_filters(w):
    invite(w, "ben", "ana", "F1")                     # an invitation for ana
    second = started(w, "dan", "ana", "F2")           # ana must confirm dan's completion
    act(w, "dan", second, "complete")
    body = call(w, "ana", "get", "/me/friend-challenges").json()
    assert body["counts"] == {"invites": 1, "toConfirm": 1, "unseenCompleted": 0}
    assert sorted(i["status"] for i in body["items"]) == ["invited", "pending_confirmation"]
    assert call(w, "dan", "get", "/me/friend-challenges").json()["counts"]["toConfirm"] == 0, "dan waits"
    assert call(w, "ana", "get", "/me/friend-challenges?status=completed").json()["items"] == []
    assert call(w, "ana", "get", "/me/friend-challenges?status=nope").status_code == 422

    act(w, "ana", second, "confirm")
    dan = call(w, "dan", "get", "/me/friend-challenges?status=completed").json()
    assert [i["id"] for i in dan["items"]] == [second] and dan["items"][0]["seen"] is False
    assert dan["counts"]["unseenCompleted"] == 1, "the completer celebrates on the next open"
    assert call(w, "ana", "get", "/me/friend-challenges").json()["counts"]["unseenCompleted"] == 0, "the confirmer did"
    assert act(w, "dan", second, "seen").json() == {"ok": True}
    assert call(w, "dan", "get", "/me/friend-challenges").json()["counts"]["unseenCompleted"] == 0
    assert len(call(w, "ana", "get", "/me/friend-challenges?status=all").json()["items"]) == 2


# ======================== BLOCK, HIDDEN, BAN, DELETION ========================

def test_a_block_cancels_open_attempts_and_completed_ones_show_unavailable(w):
    open_id = started(w, challenge="F2")
    done_id, _ = done(w)
    assert call(w, "ben", "post", "/social/block", json={"blockedUserId": w["ana"]}).status_code == 200
    assert doc(w, open_id)["status"] == "cancelled" and doc(w, open_id)["endReason"] == "blocked"
    assert w["db"].user_challenges.count_documents({"friendChallengeId": open_id}) == 0
    assert doc(w, done_id)["status"] == "completed"
    item = call(w, "ana", "get", "/me/friend-challenges?status=completed").json()["items"][0]
    assert item["partner"] == {"userId": None, "displayName": None, "deleted": False, "unavailable": True}


def test_a_hidden_challenge_cancels_open_attempts(w):
    fc_id = started(w)
    w["db"].challenges.update_one({"id": w["F1"]["id"]}, {"$set": {"hidden": True}})
    assert call(w, "ana", "get", "/me/friend-challenges").json()["items"] == []
    assert doc(w, fc_id)["status"] == "cancelled" and doc(w, fc_id)["endReason"] == "unavailable"
    assert w["db"].user_challenges.count_documents({"friendChallengeId": fc_id}) == 0


def test_completed_ones_of_a_hidden_challenge_are_left_out_like_other_hidden_challenges(w):
    done(w)
    w["db"].challenges.update_one({"id": w["F1"]["id"]}, {"$set": {"hidden": True}})
    assert call(w, "ana", "get", "/me/friend-challenges?status=all").json()["items"] == []
    assert points(w, "ana") == w["F1"]["points"], "points stay"


def test_invitations_from_a_banned_account_are_hidden_and_cant_be_accepted(w):
    fc_id = invite(w).json()["friendChallenge"]["id"]
    w["db"].users.update_one({"userId": w["ana"]}, {"$set": {"isBanned": True}})
    assert call(w, "ben", "get", "/me/friend-challenges").json()["counts"]["invites"] == 0
    assert act(w, "ben", fc_id, "accept").status_code == 404


def test_a_banned_account_cannot_confirm(w):
    fc_id = started(w)
    act(w, "ana", fc_id, "complete")
    w["db"].users.update_one({"userId": w["ben"]}, {"$set": {"isBanned": True}})
    assert act(w, "ben", fc_id, "confirm").status_code == 403


def test_account_deletion_keeps_completed_ones_as_deleted_user(w):
    open_id = started(w, challenge="F2")
    done_id, _ = done(w)
    as_user(w["ben"])
    assert w["client"].delete("/api/user/delete").status_code == 200
    assert w["db"].friend_challenges.find_one({"id": open_id}) is None
    assert w["db"].user_challenges.count_documents({"friendChallengeId": open_id}) == 0, "ana's open copy went too"
    row = doc(w, done_id)
    assert w["ben"] not in json.dumps({k: v for k, v in row.items() if k != "_id"}, default=str)
    item = call(w, "ana", "get", "/me/friend-challenges?status=completed").json()["items"][0]
    assert item["partner"] == {"userId": None, "displayName": None, "deleted": True, "unavailable": False}
    assert points(w, "ana") == w["F1"]["points"], "ana keeps her points"
    completed = cs.list_completed(w["db"], w["ana"], owner_view=True)["challenges"]
    assert completed[0]["friendChallenge"]["partner"]["deleted"] is True
    assert "friendChallenge" not in cs.list_completed(w["db"], w["ana"], owner_view=False)["challenges"][0]
    assert invite(w, "ana", "dan").status_code == 201


# ======================== POINTS ONCE, LEDGER, STREAK, FEED ========================

def test_points_once_per_user_per_challenge_a_repeat_pays_zero_and_says_again(w):
    done(w, "ana", "ben")
    fc_id = started(w, "ana", "dan")
    assert call(w, "ana", "get", "/me/friend-challenges").json()["items"][0]["again"] is True
    assert call(w, "dan", "get", "/me/friend-challenges").json()["items"][0]["again"] is False
    act(w, "dan", fc_id, "complete")
    answer = act(w, "ana", fc_id, "confirm").json()
    assert answer["pointsAwarded"] == 0 and answer["instance"]["friendChallenge"]["again"] is True
    assert points(w, "ana") == w["F1"]["points"], "no second payment"
    assert points(w, "dan") == w["F1"]["points"], "dan's first time pays"
    cycles = sorted(i["cycle"] for i in w["db"].user_challenges.find({"userId": w["ana"], "challengeId": w["F1"]["id"]}))
    assert cycles == [0, 1]


def test_ledger_is_idempotent_and_reading_repairs_a_crashed_confirm(w):
    fc_id = started(w)
    act(w, "ana", fc_id, "complete")
    # A crash right after the state change: completed, instances still active, no ledger entries.
    w["db"].friend_challenges.update_one({"id": fc_id}, {"$set": {"status": "completed",
                                                                 "confirmedAt": datetime.utcnow()}})
    assert points(w, "ana") == 0
    call(w, "ana", "get", "/me/friend-challenges?status=all")      # reading repairs
    assert points(w, "ana") == points(w, "ben") == w["F1"]["points"]
    call(w, "ben", "get", "/me/friend-challenges?status=all")
    assert points(w, "ana") == points(w, "ben") == w["F1"]["points"], "no double entry"
    assert points_ledger.repair_missing_completion_entries(w["db"]) == []
    assert w["db"].points_ledger.count_documents({"userId": w["ana"]}) == 1


def test_streak_day_is_the_confirmation_day_in_each_timezone(w):
    from habit_system import today_for
    fc_id = started(w)
    act(w, "ana", fc_id, "complete", json={"timezoneIdentifier": "Pacific/Kiritimati"})
    act(w, "ben", fc_id, "confirm", json={"timezoneIdentifier": "Pacific/Pago_Pago"})
    ids = doc(w, fc_id)["instanceIds"]
    ana = w["db"].user_challenges.find_one({"id": ids[w["ana"]]})
    ben = w["db"].user_challenges.find_one({"id": ids[w["ben"]]})
    assert ana["completionLocalDate"] == today_for("Pacific/Kiritimati").isoformat()
    assert ben["completionLocalDate"] == today_for("Pacific/Pago_Pago").isoformat()
    assert ana["completionLocalDate"] != ben["completionLocalDate"], "UTC+14 vs UTC-11"
    import rewards_system
    for who in ("ana", "ben"):
        assert rewards_system.calculate_streak(w["db"], w[who])["currentStreak"] >= 1, who


def test_team_feed_gets_one_item_per_partner_in_a_team(w):
    done(w, "ana", "dan")                       # both in the Mill team
    items = list(w["db"].team_feed.find({"teamId": w["team"], "type": "challenge_completed"}))
    assert sorted(i["actorId"] for i in items) == sorted([w["ana"], w["dan"]])


def test_mine_rows_say_who_it_was_with(w):
    fc_id = started(w)
    row = next(r for r in my_rows(w, "ben") if r["challengeId"] == w["F1"]["id"])
    assert row["friendChallenge"] == {"id": fc_id, "again": False,
                                      "partner": {"userId": w["ana"], "displayName": "Ana",
                                                  "deleted": False, "unavailable": False}}


def test_photo_ids_are_checked(w):
    fc_id = started(w)
    assert act(w, "ana", fc_id, "complete", json={"photoId": "unknown"}).status_code == 422
    w["db"].photos.insert_one({"id": "p1", "ownerId": w["ana"]})
    assert act(w, "ben", fc_id, "complete", json={"photoId": "p1"}).status_code == 422, "not ben's photo"
    response = act(w, "ana", fc_id, "complete", json={"photoId": "p1"})
    assert response.json()["friendChallenge"]["completion"]["photo"] == {"id": "p1", "url": None, "expiresAt": None}
    assert w["db"].photos.find_one({"id": "p1"})["friendChallengeId"] == fc_id

"""
friend_challenges.py — 2.1 friend challenges (docs/plan-2.1.md in the iOS repo).

A friend challenge is a catalog challenge with requiresFriend (F1–F38) done by
two partners (friendship.py: friends who follow each other, and teammates):

  invite ──accept──▶ accepted ──complete──▶ pending_confirmation ──confirm──▶ completed
     │                  ▲ │                        │
     ├─decline          │ └─cancel (either)        ├─reject-completion ─▶ accepted
     ├─cancel (inviter) └──────────────────────────┴─ no answer in 7 days ─▶ accepted
     └─no answer in 7 days ─▶ expired

Rules
  • Eligibility (partner, visible requiresFriend challenge) is checked at invite
    time only. A block (either way) cancels every open attempt between the two;
    a hidden or removed challenge cancels its open attempts; a deleted account
    cancels its open attempts and stays as "Deleted user" on completed ones.
  • One live attempt per pair and challenge (unique liveKey, kept on completed
    ones, so a pair does each challenge together once). Re-invite after a
    decline: 24 hours later.
  • On accept each partner gets a normal list instance (friendChallengeId,
    partnerId). Completing it alone is refused (challenge_system: 409
    requires_friend); either partner taps Complete, the other confirms.
  • Points once per user per challenge: the first confirmed attempt pays the
    challenge's points, a repeat with another friend pays 0 ("again"). The
    claim lives in friend_challenge_points (unique userId + challengeId).
  • Simultaneous Complete: only `accepted` moves to pending; the other
    partner's Complete on a pending attempt is their confirmation.
  • Expiry is evaluated on read (`settle`), no job needed. Reading also
    finishes a confirmed attempt whose instances were left active by a crash
    (the ledger keys are idempotent; points_ledger's repair covers the rest).
  • Limits: 20 invites a day, 10 unanswered outgoing invites, 3 a day to the
    same person, plus the `friend_invite` hourly rate limit in the route.

friend_challenges
  id, challengeId, inviterId, inviteeId (None once that account is deleted),
  pairKey "<smaller id>|<larger id>", liveKey "<challengeId>|<pairKey>" (only
  while invited/accepted/pending_confirmation/completed), status, title,
  category, points (frozen), message, invitedAt, inviteExpiresAt, respondedAt,
  completion {byUserId, at, localDate, timezoneIdentifier, photoId,
  confirmExpiresAt} | None, confirmedAt, endedAt, endReason, cancelledBy,
  instanceIds {userId: instance id}, seenBy [userId]
"""

import uuid
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional, Tuple

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

import challenge_system as cs
from challenge_system import ChallengeError

INVITED = "invited"
ACCEPTED = "accepted"
PENDING = "pending_confirmation"
COMPLETED = "completed"
DECLINED = "declined"
CANCELLED = "cancelled"
EXPIRED = "expired"
STATUSES = (INVITED, ACCEPTED, PENDING, COMPLETED, DECLINED, CANCELLED, EXPIRED)
OPEN = (INVITED, ACCEPTED, PENDING)

INVITE_TTL = timedelta(days=7)
CONFIRM_TTL = timedelta(days=7)
REINVITE_AFTER = timedelta(hours=24)
DAILY_INVITES = 20
OPEN_OUTGOING = 10
DAILY_PER_PERSON = 3
LIST_LIMIT = 200
LIST_FILTERS = ("open", "completed", "all")

END_BLOCKED = "blocked"
END_UNAVAILABLE = "unavailable"          # the challenge was hidden or removed
END_DELETED = "deleted"                  # the partner's account was deleted

# Error codes for clients ({"detail", "code"}).
CODE_NOT_FRIEND_CHALLENGE = "not_friend_challenge"
CODE_NOT_PARTNER = "not_partner"
CODE_ALREADY_OPEN = "already_open"
CODE_ALREADY_DONE = "already_done"
CODE_DECLINED_RECENTLY = "declined_recently"
CODE_LIMIT = "limit"
CODE_WRONG_STATE = "wrong_state"


def ensure_indexes(db) -> None:
    c = db.friend_challenges
    c.create_index([("id", 1)], unique=True, name="friend_challenge_id_unique")
    c.create_index([("liveKey", 1)], unique=True, partialFilterExpression={"liveKey": {"$type": "string"}},
                   name="friend_challenge_live_unique")
    c.create_index([("inviteeId", 1), ("status", 1), ("invitedAt", -1)], name="friend_challenge_invitee")
    c.create_index([("inviterId", 1), ("status", 1), ("invitedAt", -1)], name="friend_challenge_inviter")
    c.create_index([("pairKey", 1), ("challengeId", 1)], name="friend_challenge_pair")
    c.create_index([("status", 1), ("inviteExpiresAt", 1)], name="friend_challenge_invite_expiry")
    c.create_index([("status", 1), ("completion.confirmExpiresAt", 1)], name="friend_challenge_confirm_expiry")
    db.friend_challenge_points.create_index([("userId", 1), ("challengeId", 1)], unique=True,
                                            name="friend_points_once")


def pair_key(a: str, b: str) -> str:
    return "|".join(sorted((a, b)))


def live_key(challenge_id: str, pair: str) -> str:
    return f"{challenge_id}|{pair}"


def _partner_of(doc: Dict, user_id: str) -> Optional[str]:
    return doc.get("inviteeId") if doc.get("inviterId") == user_id else doc.get("inviterId")


def _is_member(doc: Dict, user_id: str) -> bool:
    return bool(user_id) and user_id in (doc.get("inviterId"), doc.get("inviteeId"))


def _now(now: Optional[datetime]) -> datetime:
    return now or datetime.utcnow()


# ======================== STATE CHANGES ========================

def _move(db, doc: Dict, from_statuses: Iterable[str], fields: Dict, *, end_live: bool = False,
          extra: Optional[Dict] = None) -> Optional[Dict]:
    """Atomic: only from one of `from_statuses`. Returns the new doc, or None when another request won."""
    query = {"id": doc["id"], "status": {"$in": list(from_statuses)}}
    query.update(extra or {})
    update: Dict = {"$set": fields}
    if end_live:
        update["$unset"] = {"liveKey": ""}
    return db.friend_challenges.find_one_and_update(query, update, return_document=ReturnDocument.AFTER)


def _drop_active_instances(db, doc: Dict) -> None:
    """Open instances of a cancelled attempt go (completed ones stay in history)."""
    ids = list((doc.get("instanceIds") or {}).values())
    if ids:
        db.user_challenges.delete_many({"id": {"$in": ids}, "status": "active"})


def _end(db, doc: Dict, status: str, now: datetime, *, reason: Optional[str] = None,
         by: Optional[str] = None) -> Optional[Dict]:
    fields = {"status": status, "endedAt": now, "endReason": reason}
    if by:
        fields["cancelledBy"] = by
    if status == DECLINED:
        fields["respondedAt"] = now
    moved = _move(db, doc, OPEN, fields, end_live=True)
    if moved:
        _drop_active_instances(db, moved)
    return moved


def _next_cycle(db, user_id: str, challenge_id: str) -> int:
    last = db.user_challenges.find_one({"userId": user_id, "challengeId": challenge_id},
                                       {"cycle": 1}, sort=[("cycle", -1)])
    return int(last.get("cycle") or 0) + 1 if last else 0


def _claim(db, user_id: str, challenge_id: str) -> Optional[Dict]:
    return db.friend_challenge_points.find_one({"userId": user_id, "challengeId": challenge_id})


def _ensure_instances(db, doc: Dict, now: datetime) -> None:
    """Each partner's list instance (ids fixed on accept, so this is safe to repeat)."""
    challenge = db.challenges.find_one({"id": doc["challengeId"]}) or {
        "id": doc["challengeId"], "scope": "global", "title": doc.get("title", ""),
        "category": doc.get("category"), "points": doc.get("points", 0), "requiresFriend": True}
    for user_id, instance_id in (doc.get("instanceIds") or {}).items():
        if not user_id or db.user_challenges.find_one({"id": instance_id}, {"_id": 1}):
            continue
        if not db.users.find_one({"userId": user_id}, {"_id": 1}):
            continue                                   # a deleted account gets nothing
        instance = cs._new_instance(challenge, user_id, now)
        claimed = _claim(db, user_id, doc["challengeId"])
        instance.update({
            "id": instance_id,
            "points": 0 if claimed and claimed.get("instanceId") != instance_id else int(doc.get("points") or 0),
            "requiresFriend": True,
            "friendChallengeId": doc["id"],
            "partnerId": _partner_of(doc, user_id),
        })
        for _attempt in range(5):
            instance["cycle"] = _next_cycle(db, user_id, doc["challengeId"])
            try:
                db.user_challenges.insert_one(dict(instance))
                break
            except DuplicateKeyError:
                if db.user_challenges.find_one({"id": instance_id}, {"_id": 1}):
                    break                              # a concurrent call created it


def _claim_points(db, user_id: str, challenge_id: str, instance_id: str, points: int, now: datetime) -> int:
    """Points once per user per challenge: the first claim pays, a repeat pays 0. Safe to repeat."""
    try:
        db.friend_challenge_points.insert_one({"userId": user_id, "challengeId": challenge_id,
                                               "instanceId": instance_id, "at": now})
        return points
    except DuplicateKeyError:
        existing = _claim(db, user_id, challenge_id) or {}
        return points if existing.get("instanceId") == instance_id else 0


def _finish_instance(db, doc: Dict, user_id: str, now: datetime,
                     tz_id: Optional[str]) -> Tuple[Optional[Dict], Optional[Dict]]:
    """Complete one partner's instance and write its ledger entry (idempotent). Returns (instance, entry)."""
    import points_ledger
    from habit_system import today_for

    instance_id = (doc.get("instanceIds") or {}).get(user_id)
    instance = db.user_challenges.find_one({"id": instance_id}) if instance_id else None
    if not instance:
        return None, None
    if instance["status"] == "active":
        points = _claim_points(db, user_id, doc["challengeId"], instance_id, int(doc.get("points") or 0), now)
        db.user_challenges.update_one(
            {"id": instance_id, "status": "active"},
            {"$set": {"status": "completed", "completedAt": now, "completionLocalDate": today_for(tz_id).isoformat(),
                      "timezoneIdentifier": tz_id, "pointsAwarded": points, "points": points, "updatedAt": now}})
        instance = db.user_challenges.find_one({"id": instance_id})
    entry, _ = points_ledger.record_entry(
        db, user_id=user_id, amount=int(instance.get("pointsAwarded") or 0),
        reason=points_ledger.REASON_CHALLENGE_COMPLETION,
        idempotency_key=points_ledger.completion_key(instance_id),
        refs={**points_ledger.completion_refs(instance), "friendChallengeId": doc["id"]},
        created_at=instance.get("completedAt") or now)
    return instance, entry


def _unavailable_partner(db, doc: Dict, user_id: str) -> bool:
    import friendship
    other = _partner_of(doc, user_id)
    return other is None or other in friendship.unavailable_ids(db, user_id, [other])


def settle(db, docs: List[Dict], now: Optional[datetime] = None) -> List[Dict]:
    """
    Applies what time and other events decided, before anything reads or acts:
    unanswered invites expire, unanswered confirmations go back to accepted, an
    open attempt on a hidden or removed challenge is cancelled, a confirmed
    attempt finishes instances a crash left active. Returns the docs as they are now.
    """
    moment = _now(now)
    ids = list({d["challengeId"] for d in docs if d.get("status") in OPEN})
    gone = set(ids) - {c["id"] for c in db.challenges.find({"id": {"$in": ids}, "hidden": {"$ne": True}}, {"id": 1})}
    done_ids = [d["id"] for d in docs if d.get("status") == COMPLETED]
    unfinished = {i["friendChallengeId"] for i in db.user_challenges.find(
        {"friendChallengeId": {"$in": done_ids}, "status": "active"}, {"friendChallengeId": 1})} if done_ids else set()
    out = []
    for doc in docs:
        current = doc
        status = doc.get("status")
        if status in OPEN and doc["challengeId"] in gone:
            current = _end(db, doc, CANCELLED, moment, reason=END_UNAVAILABLE)
        elif status == INVITED and doc.get("inviteExpiresAt") and doc["inviteExpiresAt"] <= moment:
            current = _move(db, doc, (INVITED,), {"status": EXPIRED, "endedAt": moment}, end_live=True,
                            extra={"inviteExpiresAt": {"$lte": moment}})
        elif status == PENDING and ((doc.get("completion") or {}).get("confirmExpiresAt") or moment) <= moment:
            current = _move(db, doc, (PENDING,), {"status": ACCEPTED, "completion": None},
                            extra={"completion.confirmExpiresAt": {"$lte": moment}})
        elif status in (ACCEPTED, PENDING):
            _ensure_instances(db, doc, moment)
        elif status == COMPLETED and doc["id"] in unfinished:
            completion = doc.get("completion") or {}
            for user_id in (doc.get("instanceIds") or {}):
                tz = completion.get("timezoneIdentifier") if completion.get("byUserId") == user_id else None
                _finish_instance(db, doc, user_id, doc.get("confirmedAt") or moment, tz)
        out.append(current or db.friend_challenges.find_one({"id": doc["id"]}))
    return [d for d in out if d]


def _get(db, user_id: str, fc_id: str, now: datetime) -> Dict:
    """My attempt, settled. 404 when it isn't mine, or it's open and the partner is unavailable to me."""
    doc = db.friend_challenges.find_one({"id": fc_id})
    if not doc or not _is_member(doc, user_id):
        raise ChallengeError(404, "Friend challenge not found")
    me = db.users.find_one({"userId": user_id}, {"isBanned": 1}) or {}
    if me.get("isBanned"):                       # auth refuses banned accounts too; never act for one
        raise ChallengeError(403, "This account is suspended")
    doc = settle(db, [doc], now)[0]
    if doc["status"] in OPEN and _unavailable_partner(db, doc, user_id):
        raise ChallengeError(404, "Friend challenge not found")
    return doc


def _wrong_state(doc: Dict, action: str) -> ChallengeError:
    messages = {
        INVITED: "This invitation hasn't been answered yet",
        ACCEPTED: "Nobody has completed this friend challenge yet",
        PENDING: "This friend challenge is waiting for a confirmation",
        COMPLETED: "This friend challenge is already completed",
        DECLINED: "This invitation was declined",
        CANCELLED: "This friend challenge was cancelled",
        EXPIRED: "This invitation expired",
    }
    return ChallengeError(409, f"Can't {action}: {messages.get(doc['status'], 'wrong state')}.",
                          code=CODE_WRONG_STATE)


# ======================== INVITE ========================

def _friend_challenge(db, user_id: str, challenge_id) -> Dict:
    challenge = db.challenges.find_one({"id": challenge_id}) if isinstance(challenge_id, str) else None
    if not cs._Viewer(db, user_id).can_see(challenge):
        raise ChallengeError(404, "Challenge not found")
    if not cs.requires_friend(challenge):
        raise ChallengeError(422, "Only challenges done with a friend can be friend challenges",
                             code=CODE_NOT_FRIEND_CHALLENGE)
    return challenge


def _blocker(db, user_id: str, partner_id: str, challenge_id: str, now: datetime) -> Optional[ChallengeError]:
    """Why user_id can't invite partner_id to this challenge right now (None: they can)."""
    pair = pair_key(user_id, partner_id)
    live = db.friend_challenges.find_one({"liveKey": live_key(challenge_id, pair)})
    if live:
        live = settle(db, [live], now)[0]
        if live.get("liveKey"):
            if live["status"] == COMPLETED:
                return ChallengeError(409, "You've already done this challenge together", code=CODE_ALREADY_DONE)
            return ChallengeError(409, "You already have this friend challenge together", code=CODE_ALREADY_OPEN)
    if db.friend_challenges.find_one({"pairKey": pair, "challengeId": challenge_id, "status": DECLINED,
                                      "respondedAt": {"$gt": now - REINVITE_AFTER}}, {"_id": 1}):
        return ChallengeError(409, "This invitation was declined recently. Try again tomorrow.",
                              code=CODE_DECLINED_RECENTLY)
    if db.friend_challenges.count_documents({"inviterId": user_id, "inviteeId": partner_id,
                                             "invitedAt": {"$gte": now - timedelta(days=1)}}) >= DAILY_PER_PERSON:
        return ChallengeError(429, f"You can invite the same person {DAILY_PER_PERSON} times a day",
                              code=CODE_LIMIT)
    return None


def invite(db, inviter_id: str, challenge_id, partner_id, message=None, now: Optional[datetime] = None) -> Dict:
    import friendship
    from challenge_sharing import _clean_message

    moment = _now(now)
    if not isinstance(partner_id, str) or not partner_id or partner_id == inviter_id:
        raise ChallengeError(422, "Choose a friend to invite")
    challenge = _friend_challenge(db, inviter_id, challenge_id)
    note = _clean_message(message)
    if partner_id not in friendship.partner_ids(db, inviter_id):
        raise ChallengeError(403, "You can invite friends (people who follow you back) and teammates",
                             code=CODE_NOT_PARTNER)
    if db.friend_challenges.count_documents({"inviterId": inviter_id,
                                             "invitedAt": {"$gte": moment - timedelta(days=1)}}) >= DAILY_INVITES:
        raise ChallengeError(429, f"You can send {DAILY_INVITES} invitations a day", code=CODE_LIMIT)
    open_outgoing = settle(db, list(db.friend_challenges.find({"inviterId": inviter_id, "status": INVITED})), moment)
    if sum(1 for d in open_outgoing if d["status"] == INVITED) >= OPEN_OUTGOING:
        raise ChallengeError(429, f"You have {OPEN_OUTGOING} unanswered invitations. Wait for answers first.",
                             code=CODE_LIMIT)
    problem = _blocker(db, inviter_id, partner_id, challenge["id"], moment)
    if problem:
        raise problem

    pair = pair_key(inviter_id, partner_id)
    doc = {
        "id": str(uuid.uuid4()),
        "challengeId": challenge["id"],
        "inviterId": inviter_id,
        "inviteeId": partner_id,
        "pairKey": pair,
        "liveKey": live_key(challenge["id"], pair),
        "status": INVITED,
        "title": challenge.get("title", ""),
        "category": challenge.get("category", cs.DEFAULT_CATEGORY),
        "points": int(challenge.get("points") or 0),
        "message": note,
        "invitedAt": moment,
        "inviteExpiresAt": moment + INVITE_TTL,
        "respondedAt": None,
        "completion": None,
        "confirmedAt": None,
        "endedAt": None,
        "endReason": None,
        "instanceIds": {},
        "seenBy": [],
    }
    try:
        db.friend_challenges.insert_one(doc)
    except DuplicateKeyError:                    # a concurrent invite for the same pair won
        raise ChallengeError(409, "You already have this friend challenge together", code=CODE_ALREADY_OPEN)
    doc.pop("_id", None)
    return doc


# ======================== ANSWERS ========================

def accept(db, user_id: str, fc_id: str, now: Optional[datetime] = None) -> Dict:
    moment = _now(now)
    doc = _get(db, user_id, fc_id, moment)
    if doc.get("inviteeId") != user_id:
        raise ChallengeError(403, "Only the invited friend can accept")
    if doc["status"] == ACCEPTED:
        return doc                                   # a repeated tap
    if doc["status"] != INVITED:
        raise _wrong_state(doc, "accept")
    instance_ids = {doc["inviterId"]: str(uuid.uuid4()), user_id: str(uuid.uuid4())}
    moved = _move(db, doc, (INVITED,), {"status": ACCEPTED, "respondedAt": moment, "instanceIds": instance_ids})
    if not moved:
        raise _wrong_state(db.friend_challenges.find_one({"id": fc_id}), "accept")
    _ensure_instances(db, moved, moment)
    return moved


def decline(db, user_id: str, fc_id: str, now: Optional[datetime] = None) -> Dict:
    moment = _now(now)
    doc = _get(db, user_id, fc_id, moment)
    if doc.get("inviteeId") != user_id:
        raise ChallengeError(403, "Only the invited friend can decline")
    if doc["status"] == DECLINED:
        return doc
    if doc["status"] != INVITED:
        raise _wrong_state(doc, "decline")
    moved = _move(db, doc, (INVITED,), {"status": DECLINED, "respondedAt": moment, "endedAt": moment},
                  end_live=True)
    if not moved:
        raise _wrong_state(db.friend_challenges.find_one({"id": fc_id}), "decline")
    return moved


def cancel(db, user_id: str, fc_id: str, now: Optional[datetime] = None) -> Dict:
    """The inviter withdraws an invitation; either partner leaves an accepted attempt."""
    moment = _now(now)
    doc = _get(db, user_id, fc_id, moment)
    if doc["status"] == CANCELLED:
        return doc
    if doc["status"] == INVITED and doc.get("inviterId") != user_id:
        raise ChallengeError(403, "Decline the invitation instead")
    if doc["status"] not in OPEN:
        raise _wrong_state(doc, "cancel")
    moved = _end(db, doc, CANCELLED, moment, by=user_id)
    if not moved:
        raise _wrong_state(db.friend_challenges.find_one({"id": fc_id}), "cancel")
    return moved


def _photo_id(db, user_id: str, photo_id) -> Optional[str]:
    """PR 5 uploads photos; until then any photoId is unknown (422)."""
    if photo_id is None:
        return None
    if not isinstance(photo_id, str) or not db.photos.find_one({"id": photo_id, "ownerId": user_id}, {"_id": 1}):
        raise ChallengeError(422, "Photo not found")
    return photo_id


def complete(db, user_id: str, fc_id: str, *, photo_id=None, completion_local_date: Optional[str] = None,
             tz_id: Optional[str] = None, now: Optional[datetime] = None) -> Tuple[Dict, Optional[Dict]]:
    """
    Either partner says "we did it". On an accepted attempt it waits for the
    other's confirmation; on one the other partner already completed it IS the
    confirmation. Returns (doc, confirmation) — confirmation as in `confirm`, or None.
    """
    from habit_system import HabitError, parse_date, today_for

    moment = _now(now)
    doc = _get(db, user_id, fc_id, moment)
    if doc["status"] == PENDING and (doc.get("completion") or {}).get("byUserId") != user_id:
        return confirm(db, user_id, fc_id, tz_id=tz_id, now=moment)
    if doc["status"] != ACCEPTED:
        raise _wrong_state(doc, "complete")
    try:
        local_date = parse_date(completion_local_date, "completionLocalDate").isoformat() \
            if completion_local_date is not None else today_for(tz_id).isoformat()
    except HabitError as e:
        raise ChallengeError(e.status_code, e.detail)
    photo = _photo_id(db, user_id, photo_id)
    completion = {"byUserId": user_id, "at": moment, "localDate": local_date, "timezoneIdentifier": tz_id,
                  "photoId": photo, "confirmExpiresAt": moment + CONFIRM_TTL}
    moved = _move(db, doc, (ACCEPTED,), {"status": PENDING, "completion": completion})
    if not moved:                                    # the partner completed at the same moment
        return complete(db, user_id, fc_id, photo_id=photo_id, completion_local_date=completion_local_date,
                        tz_id=tz_id, now=moment)
    if photo:
        db.photos.update_one({"id": photo}, {"$set": {"friendChallengeId": fc_id}})
    return moved, None


def confirm(db, user_id: str, fc_id: str, *, tz_id: Optional[str] = None,
            now: Optional[datetime] = None) -> Tuple[Dict, Dict]:
    """
    The other partner confirms: both instances complete, each pays the
    challenge's points the first time that user does it (0 again). Returns
    (doc, {"mine": (instance, entry), "theirs": (instance, entry), "completerId"}).
    """
    moment = _now(now)
    doc = _get(db, user_id, fc_id, moment)
    by = (doc.get("completion") or {}).get("byUserId")
    if doc["status"] != PENDING:
        raise _wrong_state(doc, "confirm")
    if by == user_id:
        raise ChallengeError(409, "Your friend confirms what you completed", code=CODE_WRONG_STATE)
    moved = _move(db, doc, (PENDING,), {"status": COMPLETED, "confirmedAt": moment},
                  extra={"completion.byUserId": by})
    if not moved:
        raise _wrong_state(db.friend_challenges.find_one({"id": fc_id}), "confirm")
    db.friend_challenges.update_one({"id": fc_id}, {"$addToSet": {"seenBy": user_id}})   # celebrates now
    mine = _finish_instance(db, moved, user_id, moment, tz_id)
    theirs = _finish_instance(db, moved, by, moment, (moved.get("completion") or {}).get("timezoneIdentifier"))
    return db.friend_challenges.find_one({"id": fc_id}), {"mine": mine, "theirs": theirs, "completerId": by}


def reject_completion(db, user_id: str, fc_id: str, now: Optional[datetime] = None) -> Dict:
    """"We didn't do it yet": back to accepted, Complete can be tapped again."""
    moment = _now(now)
    doc = _get(db, user_id, fc_id, moment)
    by = (doc.get("completion") or {}).get("byUserId")
    if doc["status"] != PENDING:
        raise _wrong_state(doc, "reject the completion")
    if by == user_id:
        raise ChallengeError(409, "Your friend answers what you completed", code=CODE_WRONG_STATE)
    moved = _move(db, doc, (PENDING,), {"status": ACCEPTED, "completion": None, "rejectedAt": moment},
                  extra={"completion.byUserId": by})
    if not moved:
        raise _wrong_state(db.friend_challenges.find_one({"id": fc_id}), "reject the completion")
    return moved


def mark_seen(db, user_id: str, fc_id: str) -> None:
    doc = db.friend_challenges.find_one({"id": fc_id})
    if not doc or not _is_member(doc, user_id):
        raise ChallengeError(404, "Friend challenge not found")
    db.friend_challenges.update_one({"id": fc_id}, {"$addToSet": {"seenBy": user_id}})


# ======================== EVENTS FROM ELSEWHERE ========================

def cancel_between(db, user_a: str, user_b: str, now: Optional[datetime] = None) -> int:
    """A block (either way): every open attempt between the two is cancelled."""
    moment = _now(now)
    docs = list(db.friend_challenges.find({"pairKey": pair_key(user_a, user_b), "status": {"$in": list(OPEN)}}))
    return sum(1 for d in docs if _end(db, d, CANCELLED, moment, reason=END_BLOCKED))


def delete_user(db, user_id: str, now: Optional[datetime] = None) -> None:
    """
    Account deletion: open attempts end (the partner's open instance goes),
    unfinished ones are deleted, completed ones stay for the partner as
    "Deleted user" with this account's photo reference removed.
    """
    moment = _now(now)
    mine = {"$or": [{"inviterId": user_id}, {"inviteeId": user_id}]}
    for doc in db.friend_challenges.find({**mine, "status": {"$in": list(OPEN)}}):
        _end(db, doc, CANCELLED, moment, reason=END_DELETED)
    db.friend_challenges.delete_many({**mine, "status": {"$ne": COMPLETED}})
    for doc in db.friend_challenges.find(mine):
        fields: Dict = {"pairKey": None}
        fields["inviterId" if doc.get("inviterId") == user_id else "inviteeId"] = None
        if (doc.get("completion") or {}).get("byUserId") == user_id:
            fields["completion.byUserId"] = None
            fields["completion.photoId"] = None
        ids = dict(doc.get("instanceIds") or {})
        ids.pop(user_id, None)
        fields["instanceIds"] = ids
        db.friend_challenges.update_one({"id": doc["id"]},
                                        {"$set": fields, "$unset": {"liveKey": ""}, "$pull": {"seenBy": user_id}})
    db.friend_challenge_points.delete_many({"userId": user_id})
    db.user_challenges.update_many({"partnerId": user_id}, {"$set": {"partnerId": None}})


# ======================== READING ========================

class _People:
    """Per-request cache: a partner as one viewer may see them."""

    def __init__(self, db, viewer_id: str):
        self.db = db
        self.viewer_id = viewer_id
        self._cache: Dict[str, Dict] = {}

    def partner(self, other_id: Optional[str]) -> Dict:
        if not other_id:
            return {"userId": None, "displayName": None, "deleted": True, "unavailable": False}
        if other_id not in self._cache:
            import friendship
            from challenge_sharing import _display_name
            exists = self.db.users.find_one({"userId": other_id}, {"_id": 1}) is not None
            if not exists:
                row = {"userId": None, "displayName": None, "deleted": True, "unavailable": False}
            elif other_id in friendship.unavailable_ids(self.db, self.viewer_id, [other_id]):
                row = {"userId": None, "displayName": None, "deleted": False, "unavailable": True}
            else:
                row = {"userId": other_id, "displayName": _display_name(self.db, other_id),
                       "deleted": False, "unavailable": False}
            self._cache[other_id] = row
        return dict(self._cache[other_id])


def _again(db, user_id: str, challenge_id: str, instance_id: Optional[str]) -> bool:
    """This user already earned this challenge's points with someone else (this attempt pays 0)."""
    claim = _claim(db, user_id, challenge_id)
    return bool(claim) and claim.get("instanceId") != instance_id


def public(db, doc: Dict, viewer_id: str, people: Optional[_People] = None,
           challenges: Optional[Dict[str, Dict]] = None) -> Dict:
    people = people or _People(db, viewer_id)
    challenge = (challenges or {}).get(doc["challengeId"]) if challenges is not None \
        else db.challenges.find_one({"id": doc["challengeId"]}, {"description": 1})
    completion = doc.get("completion")
    instance_id = (doc.get("instanceIds") or {}).get(viewer_id)
    status = doc["status"]
    expires = doc.get("inviteExpiresAt") if status == INVITED else \
        (completion or {}).get("confirmExpiresAt") if status == PENDING else None
    return {
        "id": doc["id"],
        "challenge": {"id": doc["challengeId"], "title": doc.get("title", ""),
                      "description": (challenge or {}).get("description", ""),
                      "category": doc.get("category"), "points": int(doc.get("points") or 0)},
        "status": status,
        "role": "inviter" if doc.get("inviterId") == viewer_id else "invitee",
        "partner": people.partner(_partner_of(doc, viewer_id)),
        "message": doc.get("message") or "",
        "invitedAt": doc.get("invitedAt"),
        "expiresAt": expires,
        "respondedAt": doc.get("respondedAt"),
        "completion": None if not completion else {
            "byMe": completion.get("byUserId") == viewer_id,
            "at": completion.get("at"),
            "localDate": completion.get("localDate"),
            "photo": {"id": completion["photoId"], "url": None} if completion.get("photoId") else None,
            "confirmExpiresAt": completion.get("confirmExpiresAt"),
        },
        "confirmedAt": doc.get("confirmedAt"),
        "endedAt": doc.get("endedAt"),
        "endReason": doc.get("endReason"),
        "instanceId": instance_id,
        "again": _again(db, viewer_id, doc["challengeId"], instance_id),
        "seen": viewer_id in (doc.get("seenBy") or []),
    }


def list_for(db, user_id: str, status: str = "open", now: Optional[datetime] = None) -> Dict:
    """
    My friend challenges, newest first: open (invited/accepted/pending), completed or all.
    Open ones with a partner I can't see (blocked, banned) are left out.
    counts: invites (to answer), toConfirm (to confirm), unseenCompleted (to celebrate).
    """
    if status not in LIST_FILTERS:
        raise ChallengeError(422, f"Invalid status '{status}'. Allowed: {list(LIST_FILTERS)}")
    moment = _now(now)
    mine = {"$or": [{"inviterId": user_id}, {"inviteeId": user_id}]}
    docs = list(db.friend_challenges.find({**mine, "status": {"$in": list(OPEN)}}))
    docs = settle(db, docs, moment)
    people = _People(db, user_id)
    visible_open = [d for d in docs if d["status"] in OPEN and not people.partner(_partner_of(d, user_id))["unavailable"]
                    and not people.partner(_partner_of(d, user_id))["deleted"]]
    if status == "open":
        rows = visible_open
    else:
        query = {**mine} if status == "all" else {**mine, "status": COMPLETED}
        rows = settle(db, list(db.friend_challenges.find(query).sort("invitedAt", -1).limit(LIST_LIMIT)), moment)
        open_ids = {d["id"] for d in visible_open}
        rows = [d for d in rows if d["status"] not in OPEN or d["id"] in open_ids]
        if status == "completed":
            rows = [d for d in rows if d["status"] == COMPLETED]
        hidden = cs.hidden_challenge_ids(db, [d["challengeId"] for d in rows])
        rows = [d for d in rows if d["challengeId"] not in hidden]       # the existing hidden rule
    rows = sorted(rows, key=lambda d: d.get("invitedAt") or moment, reverse=True)[:LIST_LIMIT]
    challenges = {c["id"]: c for c in db.challenges.find({"id": {"$in": list({d["challengeId"] for d in rows})}},
                                                         {"id": 1, "description": 1})}
    unseen = db.friend_challenges.count_documents({**mine, "status": COMPLETED, "seenBy": {"$ne": user_id}})
    return {
        "items": [public(db, d, user_id, people, challenges) for d in rows],
        "counts": {
            "invites": sum(1 for d in visible_open if d["status"] == INVITED and d.get("inviteeId") == user_id),
            "toConfirm": sum(1 for d in visible_open if d["status"] == PENDING
                             and (d.get("completion") or {}).get("byUserId") != user_id),
            "unseenCompleted": unseen,
        },
    }


def partners_for(db, user_id: str, challenge_id: Optional[str] = None, now: Optional[datetime] = None) -> Dict:
    """
    Who I can invite: my partners (friends + teammates) with relations; with a
    challengeId, each says whether an invitation is possible now and, if not,
    why (already_open, already_done, declined_recently, limit).
    """
    import friendship
    moment = _now(now)
    challenge = _friend_challenge(db, user_id, challenge_id) if challenge_id is not None else None
    rows = []
    for person in friendship.overview(db, user_id)["friends"]:
        row = {"userId": person["userId"], "displayName": person["displayName"],
               "relations": person["relations"], "available": True}
        if challenge:
            problem = _blocker(db, user_id, person["userId"], challenge["id"], moment)
            if problem:
                row.update({"available": False, "reason": problem.code})
        rows.append(row)
    return {"partners": rows}


def instance_friend(db, instance: Dict, people: Optional[_People] = None) -> Optional[Dict]:
    """For the owner's list rows: "with X" / "again with X" / "Deleted user"."""
    fc_id = instance.get("friendChallengeId")
    if not fc_id:
        return None
    owner = instance.get("userId")
    people = people or _People(db, owner)
    if instance.get("status") == "completed":
        again = int(instance.get("pointsAwarded") or 0) == 0 and int(instance.get("sourcePoints") or 0) > 0
    else:
        again = _again(db, owner, instance.get("challengeId"), instance.get("id"))
    return {"id": fc_id, "partner": people.partner(instance.get("partnerId")), "again": again}

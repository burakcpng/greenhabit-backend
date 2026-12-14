"""
Social layer for user-made challenges (v2 M10): likes, "added by" marks,
the creator's Created list, Top challenges, and creator rewards.

Collections
  challenge_likes  {challengeId, userId, creatorId, createdAt}  unique (challengeId, userId)
  challenge_adds   {challengeId, userId, creatorId, createdAt}  unique (challengeId, userId)
                   — the first time a user added someone's challenge (never removed
                   when the instance is removed: an add counts once)
  challenges.likeCount / addCount  — counters kept with the rows above

Rules
  - Likes only on other users' challenges (scope "user", not mine), visible to
    me under the usual rules (not hidden; creator not blocked either way, not
    banned; public profile or followed). Like/unlike are idempotent.
  - Creator rewards (points_ledger, reason "creator_reward"): +1 when someone
    adds the challenge, +1 when someone likes it.
      * once per (type, challenge, user), ever: key creator_reward:{type}:{challenge}:{user}
      * never for my own challenges
      * only users who completed at least one challenge trigger them
      * at most CREATOR_DAILY_CAP points per creator per UTC day; beyond it the
        entry is written with amount 0 (auditable)
      * unlike reverses a paid like point once with an "adjustment" entry
        (key adjustment:unlike:{challenge}:{user}); removing an added challenge
        reverses nothing
"""

from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

import challenge_system as cs
import points_ledger
from challenge_system import ChallengeError

CREATOR_DAILY_CAP = 10
REWARD_POINTS = 1
CREATED_PAGE_DEFAULT = 10
CREATED_PAGE_MAX = 50
TOP_DEFAULT = 20
TOP_MAX = 50
TOP_CANDIDATES = 500


def ensure_social_indexes(db):
    for name in ("challenge_likes", "challenge_adds"):
        col = db[name]
        col.create_index([("challengeId", 1), ("userId", 1)], unique=True, name=f"{name}_unique")
        col.create_index([("creatorId", 1), ("createdAt", -1)], name=f"{name}_creator_time")
        col.create_index([("userId", 1)], name=f"{name}_user")
    db.challenges.create_index([("scope", 1), ("likeCount", -1), ("addCount", -1)], name="challenge_top")


def _insert_once(col, challenge_id: str, user_id: str, creator_id: str, moment: datetime) -> bool:
    """One row per (challenge, user). True only when this call created it."""
    from pymongo.errors import DuplicateKeyError
    try:
        result = col.update_one(
            {"challengeId": challenge_id, "userId": user_id},
            {"$setOnInsert": {"challengeId": challenge_id, "userId": user_id, "creatorId": creator_id,
                              "createdAt": moment}},
            upsert=True)
    except DuplicateKeyError:                    # a concurrent call won (unique index)
        return False
    return result.upserted_id is not None


def _utc_now(now: Optional[datetime] = None) -> datetime:
    return now or datetime.utcnow()


def _day_start(moment: datetime) -> datetime:
    return datetime(moment.year, moment.month, moment.day)


# ======================== REWARDS ========================

def reward_key(kind: str, challenge_id: str, actor_id: str) -> str:
    return f"{points_ledger.REASON_CREATOR_REWARD}:{kind}:{challenge_id}:{actor_id}"


def unlike_adjustment_key(challenge_id: str, actor_id: str) -> str:
    return f"{points_ledger.REASON_ADJUSTMENT}:unlike:{challenge_id}:{actor_id}"


def has_completed_a_challenge(db, user_id: str) -> bool:
    return db.user_challenges.count_documents({"userId": user_id, "status": "completed"}, limit=1) > 0


def creator_points_today(db, creator_id: str, now: Optional[datetime] = None) -> int:
    """Creator-reward points paid to this creator on the current UTC day (adjustments not counted)."""
    start = _day_start(_utc_now(now))
    rows = db.points_ledger.aggregate([
        {"$match": {"userId": creator_id, "reason": points_ledger.REASON_CREATOR_REWARD,
                    "createdAt": {"$gte": start, "$lt": start + timedelta(days=1)}}},
        {"$group": {"_id": None, "total": {"$sum": "$amount"}}},
    ])
    return next((r["total"] for r in rows), 0)


def maybe_reward(db, *, kind: str, challenge: Dict, actor_id: str, now: Optional[datetime] = None) -> Optional[Dict]:
    """
    Pay the creator for an add or a like, if the rules allow. Returns the
    ledger entry written (amount 1, or 0 over the daily cap), or None.
    """
    creator_id = challenge.get("creatorId")
    if challenge.get("scope") != "user" or not creator_id or creator_id == actor_id:
        return None
    if not has_completed_a_challenge(db, actor_id):
        return None
    key = reward_key(kind, challenge["id"], actor_id)
    if db.points_ledger.find_one({"idempotencyKey": key}, {"_id": 1}):
        return None                                  # this user already triggered it once
    moment = _utc_now(now)
    amount = REWARD_POINTS if creator_points_today(db, creator_id, moment) < CREATOR_DAILY_CAP else 0
    entry, created = points_ledger.record_entry(
        db, user_id=creator_id, amount=amount, reason=points_ledger.REASON_CREATOR_REWARD,
        idempotency_key=key, created_at=moment,
        refs={"challengeId": challenge["id"], "event": kind, "sourceScope": "user", "sourceCreatorId": creator_id})
    return entry if created else None


def reverse_like_reward(db, challenge: Dict, actor_id: str, now: Optional[datetime] = None) -> Optional[Dict]:
    """Unlike: take back the like point once, only if one was actually paid."""
    paid = db.points_ledger.find_one({"idempotencyKey": reward_key("like", challenge["id"], actor_id)})
    if not paid or paid.get("amount", 0) <= 0:
        return None
    entry, created = points_ledger.record_entry(
        db, user_id=paid["userId"], amount=-paid["amount"], reason=points_ledger.REASON_ADJUSTMENT,
        idempotency_key=unlike_adjustment_key(challenge["id"], actor_id), created_at=_utc_now(now),
        refs={"challengeId": challenge["id"], "event": "unlike", "sourceScope": "user",
              "sourceCreatorId": paid["userId"]})
    return entry if created else None


# ======================== ADDS (called by add_to_list) ========================

def record_add(db, challenge: Dict, user_id: str, now: Optional[datetime] = None) -> None:
    """The first time this user adds someone's challenge: count it and maybe reward the creator."""
    if challenge.get("scope") != "user" or challenge.get("creatorId") in (None, user_id):
        return
    moment = _utc_now(now)
    if not _insert_once(db.challenge_adds, challenge["id"], user_id, challenge["creatorId"], moment):
        return                                       # added before: counted once
    db.challenges.update_one({"id": challenge["id"]}, {"$inc": {"addCount": 1}})
    maybe_reward(db, kind="add", challenge=challenge, actor_id=user_id, now=moment)


# ======================== LIKES ========================

def _likeable(db, user_id: str, challenge_id: str) -> Dict:
    challenge = db.challenges.find_one({"id": challenge_id})
    if not challenge or challenge.get("scope") != "user" or not cs._Viewer(db, user_id).can_see(challenge):
        raise ChallengeError(404, "Challenge not found")
    if challenge.get("creatorId") == user_id:
        raise ChallengeError(403, "You can't like your own challenge")
    return challenge


def _like_state(db, challenge_id: str, liked: bool) -> Dict:
    doc = db.challenges.find_one({"id": challenge_id}, {"likeCount": 1}) or {}
    return {"liked": liked, "likeCount": max(0, int(doc.get("likeCount") or 0))}


def like(db, user_id: str, challenge_id: str, now: Optional[datetime] = None) -> Dict:
    challenge = _likeable(db, user_id, challenge_id)
    moment = _utc_now(now)
    if not _insert_once(db.challenge_likes, challenge_id, user_id, challenge["creatorId"], moment):
        return _like_state(db, challenge_id, True)   # already liked: nothing changes
    db.challenges.update_one({"id": challenge_id}, {"$inc": {"likeCount": 1}})
    maybe_reward(db, kind="like", challenge=challenge, actor_id=user_id, now=moment)
    import badge_system
    badge_system.safe_check(db, challenge["creatorId"])        # "Crowd Favorite" for the creator
    state = _like_state(db, challenge_id, True)
    # For the route's push to the creator; removed before the response.
    state["_newLike"] = {"creatorId": challenge["creatorId"], "title": challenge.get("title", "")}
    return state


def unlike(db, user_id: str, challenge_id: str, now: Optional[datetime] = None) -> Dict:
    challenge = _likeable(db, user_id, challenge_id)
    removed = db.challenge_likes.delete_one({"challengeId": challenge_id, "userId": user_id}).deleted_count
    if removed:
        db.challenges.update_one({"id": challenge_id, "likeCount": {"$gt": 0}}, {"$inc": {"likeCount": -1}})
        reverse_like_reward(db, challenge, user_id, now)
    return _like_state(db, challenge_id, False)


def liked_ids(db, user_id: Optional[str], challenge_ids) -> set:
    ids = list(set(challenge_ids))
    if not user_id or not ids:
        return set()
    return {d["challengeId"] for d in db.challenge_likes.find(
        {"userId": user_id, "challengeId": {"$in": ids}}, {"challengeId": 1})}


# ======================== CREATED LIST (profiles, Me) ========================

def _encode_cursor(doc: Dict) -> str:
    import base64
    import json
    raw = json.dumps([doc["createdAt"].isoformat(), doc["id"]])
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> Tuple[datetime, str]:
    import base64
    import json
    try:
        created, doc_id = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        return datetime.fromisoformat(created), str(doc_id)
    except Exception:
        raise ChallengeError(422, "Invalid cursor")


def list_created(db, owner_id: str, viewer_id: str, *, cursor: Optional[str] = None,
                 limit: int = CREATED_PAGE_DEFAULT) -> Dict:
    """
    A user's own challenges, newest first, keyset-paginated on (createdAt, id).
    Hidden ones are left out. The profile gate (blocks, bans, privacy) is the
    route's, the same as for completed challenges.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= CREATED_PAGE_MAX:
        raise ChallengeError(422, f"'limit' must be 1-{CREATED_PAGE_MAX}")
    query: Dict = {"scope": "user", "creatorId": owner_id, "hidden": {"$ne": True}}
    if cursor:
        created, doc_id = _decode_cursor(cursor)
        query["$or"] = [{"createdAt": {"$lt": created}}, {"createdAt": created, "id": {"$lt": doc_id}}]
    docs = list(db.challenges.find(query).sort([("createdAt", -1), ("id", -1)]).limit(limit + 1))
    more = len(docs) > limit
    docs = docs[:limit]
    added = cs.added_challenge_ids(db, viewer_id, [d["id"] for d in docs])
    attribution = cs.Attribution(db, viewer_id)
    rows = [cs.public_challenge(d, is_added=d["id"] in added, attribution=attribution) for d in docs]
    return {"challenges": rows, "nextCursor": _encode_cursor(docs[-1]) if more and docs else None}


# ======================== TOP CHALLENGES ========================

def top_challenges(db, viewer_id: str, *, limit: int = TOP_DEFAULT) -> List[Dict]:
    """
    User challenges ranked by likes, then adds, then newest. Hidden ones and
    those of blocked (either way), banned or otherwise not visible creators are
    left out.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= TOP_MAX:
        raise ChallengeError(422, f"'limit' must be 1-{TOP_MAX}")
    viewer = cs._Viewer(db, viewer_id)
    candidates = db.challenges.find({"scope": "user", "hidden": {"$ne": True}}).sort(
        [("likeCount", -1), ("addCount", -1), ("createdAt", -1)]).limit(TOP_CANDIDATES)
    docs = []
    for doc in candidates:
        if viewer.can_see(doc):
            docs.append(doc)
            if len(docs) == limit:
                break
    added = cs.added_challenge_ids(db, viewer_id, [d["id"] for d in docs])
    attribution = cs.Attribution(db, viewer_id)
    return [cs.public_challenge(d, is_added=d["id"] in added, attribution=attribution) for d in docs]


# ======================== CREATOR ACTIVITY (in-app notice) ========================

def creator_activity_today(db, creator_id: str, now: Optional[datetime] = None) -> Dict:
    """
    Likes and adds my challenges got today (UTC), and the creator points I
    keep from today: rewards minus unlike reversals (the cap counts rewards only).
    """
    start = _day_start(_utc_now(now))
    window = {"creatorId": creator_id, "createdAt": {"$gte": start, "$lt": start + timedelta(days=1)}}
    net = db.points_ledger.aggregate([
        {"$match": {"userId": creator_id, "createdAt": {"$gte": start, "$lt": start + timedelta(days=1)},
                    "$or": [{"reason": points_ledger.REASON_CREATOR_REWARD},
                            {"reason": points_ledger.REASON_ADJUSTMENT, "refs.event": "unlike"}]}},
        {"$group": {"_id": None, "total": {"$sum": "$amount"}}},
    ])
    return {
        "date": start.strftime("%Y-%m-%d"),
        "likes": db.challenge_likes.count_documents(window),
        "adds": db.challenge_adds.count_documents(window),
        "points": max(0, next((r["total"] for r in net), 0)),
        "dailyCap": CREATOR_DAILY_CAP,
    }


# ======================== CLEANUP ========================

def delete_challenge_social(db, challenge_id: str) -> None:
    """A challenge is deleted: its likes and add marks go (ledger entries stay)."""
    db.challenge_likes.delete_many({"challengeId": challenge_id})
    db.challenge_adds.delete_many({"challengeId": challenge_id})


def delete_user_social(db, user_id: str) -> None:
    """
    Account deletion: this user's likes and add marks go and the counters of
    those challenges drop; likes and marks on this user's own challenges go too.
    Points other creators already earned stay.
    """
    for kind, counter in (("challenge_likes", "likeCount"), ("challenge_adds", "addCount")):
        for row in db[kind].find({"userId": user_id}, {"challengeId": 1}):
            db.challenges.update_one({"id": row["challengeId"], counter: {"$gt": 0}}, {"$inc": {counter: -1}})
        db[kind].delete_many({"userId": user_id})
        db[kind].delete_many({"creatorId": user_id})

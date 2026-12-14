"""
Points ledger (v2): the only source of truth for points.

Append-only collection `points_ledger`:
  id, userId, amount (int; 0 allowed, negative reserved for adjustments),
  reason, refs {challengeId, instanceId, sourceScope, sourceCreatorId, teamId},
  idempotencyKey (unique), createdAt

Reasons
  challenge_completion   implemented: the completer earns the instance's points
                         (0 for their own challenge). Key: challenge_completion:{instanceId}
  creator_reward         implemented (M10, challenge_social): the creator of a user
                         challenge gets 1 point when someone adds it or likes it,
                         once per (event, challenge, user); 0 over the daily cap.
                         Key: creator_reward:{add|like}:{challengeId}:{userId}
  adjustment             implemented for unlike (reverses a paid like point once).
                         Key: adjustment:unlike:{challengeId}:{userId}. Also meant
                         for moderation corrections.

Nothing updates or deletes entries except account deletion and the v2 reset
script. totalPoints and level are always derived from the entries.
"""

import uuid
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Tuple

from pymongo.errors import DuplicateKeyError

REASON_CHALLENGE_COMPLETION = "challenge_completion"
REASON_CREATOR_REWARD = "creator_reward"      # M10: adds and likes of a user challenge
REASON_ADJUSTMENT = "adjustment"              # M10: unlike reversal (negative amount)
REASONS = frozenset({REASON_CHALLENGE_COMPLETION, REASON_CREATOR_REWARD, REASON_ADJUSTMENT})

POINTS_PER_LEVEL = 100


def ensure_ledger_indexes(db):
    db.points_ledger.create_index([("idempotencyKey", 1)], unique=True, name="ledger_idempotency_unique")
    db.points_ledger.create_index([("userId", 1), ("createdAt", 1)], name="ledger_user_time")


def _to_millis(value: datetime) -> datetime:
    return value.replace(microsecond=value.microsecond - value.microsecond % 1000)


def completion_key(instance_id: str) -> str:
    return f"{REASON_CHALLENGE_COMPLETION}:{instance_id}"


def record_entry(db, *, user_id: str, amount: int, reason: str, idempotency_key: str,
                 refs: Optional[Dict] = None, created_at: Optional[datetime] = None) -> Tuple[Dict, bool]:
    """
    Append one entry. Idempotent on idempotency_key: a repeated call returns the
    existing entry and False. Returns (entry, created).
    """
    if reason not in REASONS:
        raise ValueError(f"unknown ledger reason {reason!r}")
    if not isinstance(amount, int) or isinstance(amount, bool):
        raise ValueError("ledger amount must be an integer")
    if not user_id or not idempotency_key:
        raise ValueError("ledger entries need a user and an idempotency key")

    entry = {
        "id": str(uuid.uuid4()),
        "userId": user_id,
        "amount": amount,
        "reason": reason,
        "refs": dict(refs or {}),
        "idempotencyKey": idempotency_key,
        # MongoDB keeps milliseconds: truncate here so the returned entry equals the stored one.
        "createdAt": _to_millis(created_at or datetime.utcnow()),
    }
    try:
        db.points_ledger.insert_one(entry)
        entry.pop("_id", None)
        return entry, True
    except DuplicateKeyError:
        existing = db.points_ledger.find_one({"idempotencyKey": idempotency_key}, {"_id": 0})
        return existing, False


def total_points(db, user_id: str, since: Optional[datetime] = None) -> int:
    match = {"userId": user_id}
    if since is not None:
        match["createdAt"] = {"$gte": since}
    result = list(db.points_ledger.aggregate([
        {"$match": match},
        {"$group": {"_id": None, "total": {"$sum": "$amount"}}},
    ]))
    return int(result[0]["total"]) if result else 0


def last_entry_at(db, user_id: str, since: Optional[datetime] = None) -> Optional[datetime]:
    """When the user's total last changed (since `since`): the moment they
    reached the points they have now. None without entries."""
    match = {"userId": user_id}
    if since is not None:
        match["createdAt"] = {"$gte": since}
    doc = db.points_ledger.find_one(match, sort=[("createdAt", -1)])
    return doc.get("createdAt") if doc else None


def totals_by_user(db, user_ids: Optional[Iterable[str]] = None) -> Dict[str, int]:
    """{userId: total} for the given users (or everyone with entries)."""
    match = {}
    if user_ids is not None:
        match["userId"] = {"$in": list(user_ids)}
    pipeline = ([{"$match": match}] if match else []) + [
        {"$group": {"_id": "$userId", "total": {"$sum": "$amount"}}},
    ]
    return {doc["_id"]: int(doc["total"]) for doc in db.points_ledger.aggregate(pipeline)}


def level_for(points: int) -> int:
    """Level formula kept from v1 (rebalanced in the achievements step)."""
    return max(1, int(points) // POINTS_PER_LEVEL + 1)


def repair_missing_completion_entries(db, user_id: Optional[str] = None) -> List[str]:
    """
    Recovery tool, never run automatically: completion is "mark instance
    completed, then write the ledger entry". If a crash happened between the
    two, this writes the missing entries (the keys are deterministic, so it is
    safe to run any number of times). Returns the instance ids it repaired.
    """
    query = {"status": "completed"}
    if user_id:
        query["userId"] = user_id
    repaired = []
    for instance in db.user_challenges.find(query):
        _, created = record_entry(
            db,
            user_id=instance["userId"],
            amount=int(instance.get("pointsAwarded") or 0),
            reason=REASON_CHALLENGE_COMPLETION,
            idempotency_key=completion_key(instance["id"]),
            refs=completion_refs(instance),
            created_at=instance.get("completedAt"),
        )
        if created:
            repaired.append(instance["id"])
    return repaired


def completion_refs(instance: Dict) -> Dict:
    return {
        "challengeId": instance.get("challengeId"),
        "instanceId": instance.get("id"),
        "sourceScope": instance.get("sourceScope"),
        "sourceCreatorId": instance.get("sourceCreatorId"),
        "teamId": instance.get("sourceTeamId"),
    }

"""
Team challenge suggestions (v2 M7c).

A member suggests one of their OWN challenges (scope "user", created by them)
to their team. Users who can manage the team's challenges see the pending ones
and add them as they are (a copy made here from the source challenge,
templateId = source, suggestedBy = suggester), add an edited version, or
decline (silently).

Limits (server-enforced):
  - the team's suggestionDailyLimit (1-5, default DAILY_LIMIT) suggestions per
    member per UTC day (any team, any outcome);
  - none at all while the team's allowSuggestions is off (pending ones can
    still be answered);
  - the same challenge once per team, whatever happened to it (a declined one
    is not offered again);
  - PENDING_LIMIT pending suggestions per member.
Same length limits and profanity filter as challenges.

Cleanup: leaving / being removed from a team deletes that member's pending
suggestions there; a team going away deletes all of its suggestions; deleting
the account (the only way a user challenge is deleted) withdraws the user's
suggestions. A suggestion whose source is gone is withdrawn when it is seen.

Collection team_challenge_suggestions:
  id, teamId, suggesterId, challengeId, status ("pending"|"accepted"|"declined"),
  utcDay ("YYYY-MM-DD", for the daily limit), createdAt, decidedAt, decidedBy,
  teamChallengeId (accepted)
"""

from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import challenge_system as cs
from challenge_system import ChallengeError

DAILY_LIMIT = 2
PENDING_LIMIT = 10
STATUSES = ("pending", "accepted", "declined")


def ensure_suggestion_indexes(db):
    col = db.team_challenge_suggestions
    col.create_index([("id", 1)], unique=True, name="suggestion_id_unique")
    col.create_index([("teamId", 1), ("challengeId", 1)], unique=True, name="suggestion_team_challenge_unique")
    col.create_index([("suggesterId", 1), ("utcDay", 1)], name="suggestion_daily")
    col.create_index([("suggesterId", 1), ("status", 1)], name="suggestion_pending")
    col.create_index([("teamId", 1), ("status", 1), ("createdAt", 1)], name="suggestion_team_status")


def _utc_now(now: Optional[datetime] = None) -> datetime:
    return now or datetime.now(timezone.utc).replace(tzinfo=None)


def _own_challenge(db, user_id: str, challenge_id: str) -> Dict:
    challenge = db.challenges.find_one({"id": challenge_id, "scope": "user", "creatorId": user_id})
    if not challenge or challenge.get("hidden"):
        raise ChallengeError(404, "Challenge not found")
    return challenge


def _team_name(db, team_id: str) -> Optional[str]:
    team = db.teams.find_one({"id": team_id}, {"name": 1})
    return team.get("name") if team else None


def public_suggestion(doc: Dict) -> Dict:
    return {"id": doc["id"], "teamId": doc["teamId"], "challengeId": doc["challengeId"],
            "status": doc["status"], "createdAt": doc.get("createdAt")}


# ======================== THE MEMBER ========================

def suggest(db, user_id: str, challenge_id: str, *, now: Optional[datetime] = None) -> Dict:
    """Suggest my own challenge to my team. Raises ChallengeError (403/404/409/422/429)."""
    import uuid
    from pymongo.errors import DuplicateKeyError

    challenge = _own_challenge(db, user_id, challenge_id)
    team_id = cs.user_team_id(db, user_id)
    if not team_id:
        raise ChallengeError(403, "Join a team to suggest challenges")
    allowed, daily_limit = team_rules(db, team_id)
    if not allowed:
        raise ChallengeError(403, "Your team isn't taking suggestions right now")
    # Same rules as any challenge (lengths, profanity); the text is checked again here.
    cs.validate_challenge_fields(challenge.get("title"), challenge.get("description"),
                                 challenge.get("category"), challenge.get("points"))
    if cs.team_template_ids(db, team_id, [challenge_id]):
        raise ChallengeError(409, "This challenge is already on your team")
    if db.team_challenge_suggestions.find_one({"teamId": team_id, "challengeId": challenge_id}, {"_id": 1}):
        raise ChallengeError(409, "You already suggested this challenge to your team")
    moment = _utc_now(now)
    day = moment.strftime("%Y-%m-%d")
    if db.team_challenge_suggestions.count_documents({"suggesterId": user_id, "utcDay": day}) >= daily_limit:
        what = "1 challenge" if daily_limit == 1 else f"{daily_limit} challenges"
        raise ChallengeError(429, f"You can suggest {what} a day. Try again tomorrow.")
    if db.team_challenge_suggestions.count_documents({"suggesterId": user_id, "status": "pending"}) >= PENDING_LIMIT:
        raise ChallengeError(429, f"You have {PENDING_LIMIT} suggestions waiting for your team. "
                                  "Try again once some are answered.")
    doc = {"id": str(uuid.uuid4()), "teamId": team_id, "suggesterId": user_id, "challengeId": challenge_id,
           "status": "pending", "utcDay": day, "createdAt": moment,
           "decidedAt": None, "decidedBy": None, "teamChallengeId": None}
    try:
        db.team_challenge_suggestions.insert_one(doc)
    except DuplicateKeyError:
        raise ChallengeError(409, "You already suggested this challenge to your team")
    return public_suggestion(doc)


def team_rules(db, team_id: str) -> Tuple[bool, int]:
    """(allowSuggestions, suggestionDailyLimit) from the team's settings."""
    from team_system import PermissionManager
    settings = PermissionManager.get_team_settings(db, team_id)
    limit = settings.get("suggestionDailyLimit", DAILY_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int):
        limit = DAILY_LIMIT
    return bool(settings.get("allowSuggestions", True)), max(1, min(5, limit))


def status_for(db, user_id: str, challenge_id: str) -> Dict:
    """
    What the button on my challenge shows: "noTeam", "available", "pending",
    "onTeam" (added, or the team has it anyway), "declined" (not offered again)
    or "off" (the team isn't taking suggestions).
    """
    _own_challenge(db, user_id, challenge_id)
    team_id = cs.user_team_id(db, user_id)
    if not team_id:
        return {"status": "noTeam", "teamName": None}
    team_name = _team_name(db, team_id)
    if cs.team_template_ids(db, team_id, [challenge_id]):
        return {"status": "onTeam", "teamName": team_name}
    existing = db.team_challenge_suggestions.find_one({"teamId": team_id, "challengeId": challenge_id})
    if not existing:
        allowed, _ = team_rules(db, team_id)
        return {"status": "available" if allowed else "off", "teamName": team_name}
    status = {"pending": "pending", "accepted": "onTeam", "declined": "declined"}[existing["status"]]
    return {"status": status, "teamName": team_name}


# ======================== THE TEAM'S MANAGERS ========================

def _suggester_hidden(db, viewer_blocked: set, suggester_id: str) -> bool:
    if suggester_id in viewer_blocked:
        return True
    user = db.users.find_one({"userId": suggester_id}, {"isBanned": 1})
    return bool(user and user.get("isBanned"))


def list_pending(db, team_id: str, viewer_id: str) -> List[Dict]:
    """
    Pending suggestions, oldest first. Suggestions of users the viewer has
    blocked (or who blocked them) or of banned users are not shown. A
    suggestion whose source is gone is withdrawn.
    """
    from block_system import get_all_blocked_ids
    cs._require_manager(db, team_id, viewer_id)
    blocked = set(get_all_blocked_ids(db, viewer_id))
    rows = []
    for doc in db.team_challenge_suggestions.find({"teamId": team_id, "status": "pending"}).sort("createdAt", 1):
        source = db.challenges.find_one({"id": doc["challengeId"], "scope": "user"})
        if not source:
            db.team_challenge_suggestions.delete_one({"id": doc["id"], "status": "pending"})
            continue
        if _suggester_hidden(db, blocked, doc["suggesterId"]):
            continue
        profile = db.user_profiles.find_one({"userId": doc["suggesterId"]}, {"displayName": 1}) or {}
        rows.append({
            **public_suggestion(doc),
            "title": source.get("title", ""), "description": source.get("description", ""),
            "category": source.get("category", cs.DEFAULT_CATEGORY), "points": source.get("points", 0),
            "suggestedBy": {"id": doc["suggesterId"],
                            "name": profile.get("displayName") or cs.DEFAULT_DISPLAY_NAME},
        })
    return rows


def _pending_for_manager(db, team_id: str, actor_id: str, suggestion_id: str) -> Dict:
    from block_system import get_all_blocked_ids
    cs._require_manager(db, team_id, actor_id)
    doc = db.team_challenge_suggestions.find_one({"id": suggestion_id, "teamId": team_id})
    if not doc or doc["status"] != "pending":
        raise ChallengeError(404, "Suggestion not found")
    if _suggester_hidden(db, set(get_all_blocked_ids(db, actor_id)), doc["suggesterId"]):
        raise ChallengeError(404, "Suggestion not found")
    return doc


def accept(db, team_id: str, actor_id: str, suggestion_id: str, changes: Optional[Dict] = None,
           *, now: Optional[datetime] = None) -> Tuple[Dict, str]:
    """
    Add a suggestion to the team: as it is (copied from the source here), or
    with `changes` (title/description/category/points from "Edit & add").
    Returns (team challenge document, suggester id).
    """
    doc = _pending_for_manager(db, team_id, actor_id, suggestion_id)
    source = db.challenges.find_one({"id": doc["challengeId"], "scope": "user"})
    if not source:
        db.team_challenge_suggestions.delete_one({"id": doc["id"], "status": "pending"})
        raise ChallengeError(404, "This suggestion was withdrawn")
    if changes is not None:
        if not isinstance(changes, dict):
            raise ChallengeError(422, "The changes must be an object")
        unknown = set(changes) - {"title", "description", "category", "points"}
        if unknown:
            raise ChallengeError(422, f"Unknown fields {sorted(unknown)}")
    fields = {key: (changes or {}).get(key, source.get(key)) for key in ("title", "description", "category", "points")}
    values = cs.validate_challenge_fields(fields["title"], fields["description"], fields["category"], fields["points"])
    moment = _utc_now(now)
    if cs.team_template_ids(db, team_id, [source["id"]]):
        db.team_challenge_suggestions.update_one(
            {"id": doc["id"], "status": "pending"},
            {"$set": {"status": "accepted", "decidedAt": moment, "decidedBy": actor_id}})
        raise ChallengeError(409, "This challenge is already on your team")
    # Claim it first: two managers can't both add it.
    claimed = db.team_challenge_suggestions.update_one(
        {"id": doc["id"], "status": "pending"},
        {"$set": {"status": "accepted", "decidedAt": moment, "decidedBy": actor_id}})
    if claimed.modified_count == 0:
        raise ChallengeError(409, "This suggestion was already answered")
    challenge = cs._team_challenge_doc(team_id, actor_id, values, cs._next_team_order(db, team_id), moment,
                                       template_id=source["id"])
    challenge["suggestedBy"] = doc["suggesterId"]
    try:
        db.challenges.insert_one(challenge)
    except Exception:
        db.team_challenge_suggestions.update_one(
            {"id": doc["id"]}, {"$set": {"status": "pending", "decidedAt": None, "decidedBy": None}})
        raise
    db.team_challenge_suggestions.update_one({"id": doc["id"]}, {"$set": {"teamChallengeId": challenge["id"]}})
    import badge_system
    badge_system.safe_check(db, doc["suggesterId"])            # "Idea Maker" for the suggester
    return challenge, doc["suggesterId"]


def decline(db, team_id: str, actor_id: str, suggestion_id: str, *, now: Optional[datetime] = None) -> None:
    """Silent: the suggester is not told."""
    doc = _pending_for_manager(db, team_id, actor_id, suggestion_id)
    result = db.team_challenge_suggestions.update_one(
        {"id": doc["id"], "status": "pending"},
        {"$set": {"status": "declined", "decidedAt": _utc_now(now), "decidedBy": actor_id}})
    if result.modified_count == 0:
        raise ChallengeError(409, "This suggestion was already answered")


def pending_count(db, team_id: str, viewer_id: str) -> int:
    return len(list_pending(db, team_id, viewer_id))


# ======================== CLEANUP ========================

def remove_member_suggestions(db, team_id: str, user_id: Optional[str] = None) -> int:
    """
    A member leaves or is removed: their pending suggestions there go. With no
    user (the team goes away): every suggestion of the team goes.
    """
    if user_id is None:
        return db.team_challenge_suggestions.delete_many({"teamId": team_id}).deleted_count
    return db.team_challenge_suggestions.delete_many(
        {"teamId": team_id, "suggesterId": user_id, "status": "pending"}).deleted_count


def withdraw_sources(db, challenge_ids) -> int:
    """Source challenges deleted: their pending suggestions are withdrawn."""
    ids = list(challenge_ids)
    if not ids:
        return 0
    return db.team_challenge_suggestions.delete_many(
        {"challengeId": {"$in": ids}, "status": "pending"}).deleted_count


def delete_user_suggestions(db, user_id: str) -> int:
    """Account deletion: the user's suggestions go; team copies stay, without the name."""
    db.challenges.update_many({"suggestedBy": user_id}, {"$set": {"suggestedBy": None}})
    return db.team_challenge_suggestions.delete_many({"suggesterId": user_id}).deleted_count

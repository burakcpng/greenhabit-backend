"""
Sharing a challenge in the app (no web links): to friends (2.1: partners, see friendship.py)
or to everyone on my team. Recipients see it in their inbox and can Add it
(a server-side copy, exactly like adding from the catalog: add_to_list) or
Dismiss it. Replaces the old task sharing.

Rules
  • I can share what I can see. A team challenge only goes to people on that
    team (it pays team points).
  • Someone else's community challenge can be shared only while its creator's
    profile is public; my own challenges always (sharing is my choice).
  • Friends: my partners (mutual follows and teammates). Block (either way) and banned accounts are
    skipped without saying why. My team: needs the team's "share" permission.
  • An optional note (140 characters), checked by the profanity filter.
  • Limits: 20 recipients per share, 10 shares a day from one person to the
    same person, no second pending share of the same challenge, and the
    `challenge_share` rate limit (per hour) in the route.
  • Add checks again at that moment (the challenge may be gone, hidden or
    private by then: 410).

challenge_shares
  id, senderId, recipientId, challengeId, viaTeamId (team share) or None,
  message, status ("pending"|"added"|"dismissed"), title, category (shown if the
  challenge goes away), createdAt, respondedAt
"""

import uuid
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional

import challenge_system as cs
from challenge_system import ChallengeError

MESSAGE_MAX = 140
MAX_RECIPIENTS = 20
PER_PAIR_DAILY = 10
INBOX_LIMIT = 100

SKIP_NOT_FRIEND = "not_friend"
SKIP_UNAVAILABLE = "unavailable"        # blocked either way, banned or unknown (never says which)
SKIP_NOT_IN_TEAM = "not_in_team"
SKIP_ALREADY_ADDED = "already_added"
SKIP_ALREADY_SHARED = "already_shared"
SKIP_LIMIT = "limit"


def ensure_indexes(db) -> None:
    db.challenge_shares.create_index([("id", 1)], unique=True)
    db.challenge_shares.create_index([("recipientId", 1), ("status", 1), ("createdAt", -1)])
    db.challenge_shares.create_index([("senderId", 1), ("recipientId", 1), ("createdAt", -1)])


class _ShareViewer(cs._Viewer):
    """What a recipient may add from a share (the creator's profile rule is the sender's choice)."""

    def __init__(self, db, user_id: str, sender_id: str):
        super().__init__(db, user_id)
        self.sender_id = sender_id

    def can_see(self, challenge: Optional[Dict]) -> bool:
        if not challenge or challenge.get("hidden"):
            return False
        return shareable(self.db, challenge, self.sender_id) and _reachable(self, challenge)


def _reachable(viewer: "cs._Viewer", challenge: Dict) -> bool:
    """The recipient side: team challenges need the same team; a creator must not be blocked or banned."""
    scope = challenge.get("scope")
    if scope == "global":
        return True
    if scope == "team":
        return bool(viewer.team_id) and challenge.get("teamId") == viewer.team_id
    if scope == "user":
        creator = challenge.get("creatorId")
        if not creator:
            return False
        if creator == viewer.user_id:
            return True
        if creator in viewer.blocked:
            return False
        user = viewer.db.users.find_one({"userId": creator}, {"isBanned": 1})
        return not (user and user.get("isBanned"))
    return False


def shareable(db, challenge: Dict, sender_id: str) -> bool:
    """The sender side: someone else's community challenge only while its creator's profile is public."""
    if challenge.get("scope") != "user" or challenge.get("creatorId") == sender_id:
        return True
    privacy = db.user_privacy.find_one({"userId": challenge.get("creatorId")}) or {}
    return bool(privacy.get("profilePublic", False))


def _clean_message(message) -> str:
    if message is None:
        return ""
    if not isinstance(message, str):
        raise ChallengeError(422, "The note must be text")
    text = message.strip()
    if len(text) > MESSAGE_MAX:
        raise ChallengeError(422, f"The note can be at most {MESSAGE_MAX} characters")
    if text:
        from utils.text_safety import ProfanityFilter
        try:
            ProfanityFilter.validate_content(text, "Note")
        except ValueError as error:
            raise ChallengeError(422, str(error))
    return text


def _display_name(db, user_id: str) -> str:
    profile = db.user_profiles.find_one({"userId": user_id}, {"displayName": 1}) or {}
    return profile.get("displayName") or cs.DEFAULT_DISPLAY_NAME


def share(db, sender_id: str, challenge_id: str, *, recipient_ids: Optional[Iterable] = None,
          team: bool = False, message=None, now: Optional[datetime] = None) -> Dict:
    """
    Returns {"sent": n, "recipientIds": [...], "skipped": [{"userId", "reason"}],
    "senderName", "title"} (the route pushes to recipientIds).
    """
    from block_system import get_all_blocked_ids

    moment = now or datetime.utcnow()
    challenge = db.challenges.find_one({"id": challenge_id})
    viewer = cs._Viewer(db, sender_id)
    if not viewer.can_see(challenge):
        raise ChallengeError(404, "Challenge not found")
    if cs.requires_friend(challenge):           # 2.1: invite a friend to it instead
        raise cs.requires_friend_error("shared")
    if not shareable(db, challenge, sender_id):
        raise ChallengeError(403, "This challenge can't be shared: its creator's profile is private")
    note = _clean_message(message)

    if recipient_ids is not None and not isinstance(recipient_ids, (list, tuple)):
        raise ChallengeError(422, "recipientIds must be a list")
    friends = [r for r in dict.fromkeys(recipient_ids or []) if isinstance(r, str) and r and r != sender_id]
    if len(friends) > MAX_RECIPIENTS:
        raise ChallengeError(422, f"Up to {MAX_RECIPIENTS} people at a time")
    if not friends and not team:
        raise ChallengeError(422, "Choose friends or your team")

    targets: Dict[str, Optional[str]] = {}      # recipient -> team id (team share) or None
    skipped: List[Dict] = []
    if team:
        from team_system import PermissionManager
        team_id = viewer.team_id
        if not team_id:
            raise ChallengeError(403, "You're not on a team")
        if not PermissionManager.can_perform(db, team_id, sender_id, "share_tasks"):
            raise ChallengeError(403, "You don't have permission to share with your team")
        for member in db.team_members.find({"teamId": team_id}, {"userId": 1}):
            if member["userId"] != sender_id:
                targets[member["userId"]] = team_id
    if friends:
        # 2.1: "friends" means partners: people who follow me back, and my teammates.
        import friendship
        partners = friendship.partner_ids(db, sender_id)
        unavailable = friendship.unavailable_ids(db, sender_id, friends)   # skipped below, reason not given
        for friend in friends:
            if friend in targets:
                continue
            if friend not in partners and friend not in unavailable:
                skipped.append({"userId": friend, "reason": SKIP_NOT_FRIEND})
            else:
                targets[friend] = None

    blocked = set(get_all_blocked_ids(db, sender_id))
    since = moment - timedelta(days=1)
    sent: List[str] = []
    for recipient, via_team in targets.items():
        reason = None
        user = db.users.find_one({"userId": recipient}, {"isBanned": 1})
        if recipient in blocked or not user or user.get("isBanned"):
            reason = SKIP_UNAVAILABLE
        elif challenge.get("scope") == "team" and cs.user_team_id(db, recipient) != challenge.get("teamId"):
            reason = SKIP_NOT_IN_TEAM
        elif db.user_challenges.find_one({"userId": recipient, "challengeId": challenge_id, "cycle": 0}, {"_id": 1}):
            reason = SKIP_ALREADY_ADDED
        elif db.challenge_shares.find_one({"recipientId": recipient, "challengeId": challenge_id,
                                           "status": "pending"}, {"_id": 1}):
            reason = SKIP_ALREADY_SHARED
        elif db.challenge_shares.count_documents({"senderId": sender_id, "recipientId": recipient,
                                                  "createdAt": {"$gte": since}}) >= PER_PAIR_DAILY:
            reason = SKIP_LIMIT
        if reason:
            skipped.append({"userId": recipient, "reason": reason})
            continue
        db.challenge_shares.insert_one({
            "id": str(uuid.uuid4()),
            "senderId": sender_id,
            "recipientId": recipient,
            "challengeId": challenge_id,
            "viaTeamId": via_team,
            "message": note,
            "status": "pending",
            "title": challenge.get("title", ""),
            "category": challenge.get("category", cs.DEFAULT_CATEGORY),
            "createdAt": moment,
            "respondedAt": None,
        })
        sent.append(recipient)
    return {"sent": len(sent), "recipientIds": sent, "skipped": skipped,
            "senderName": _display_name(db, sender_id), "title": challenge.get("title", "")}


def _hidden_senders(db, user_id: str) -> set:
    from block_system import get_all_blocked_ids
    return set(get_all_blocked_ids(db, user_id))


def list_inbox(db, user_id: str) -> Dict:
    """Pending shares for me, newest first; ones from blocked or banned people are left out."""
    hidden = _hidden_senders(db, user_id)
    rows = list(db.challenge_shares.find({"recipientId": user_id, "status": "pending"})
                .sort("createdAt", -1).limit(INBOX_LIMIT))
    sender_ids = {r["senderId"] for r in rows} - hidden
    banned = {u["userId"] for u in db.users.find({"userId": {"$in": list(sender_ids)}, "isBanned": True},
                                                 {"userId": 1})}
    ids = [r["challengeId"] for r in rows]
    challenges = {c["id"]: c for c in db.challenges.find({"id": {"$in": ids}})}
    added = cs.added_challenge_ids(db, user_id, ids)
    attribution = cs.Attribution(db, user_id)
    items = []
    for row in rows:
        sender = row["senderId"]
        if sender in hidden or sender in banned:
            continue
        challenge = challenges.get(row["challengeId"])
        available = bool(challenge) and _ShareViewer(db, user_id, sender).can_see(challenge)
        if available:
            view = cs.public_challenge(challenge, is_added=row["challengeId"] in added, attribution=attribution)
            view["points"] = cs.earnable_points(challenge, user_id)
        else:
            view = {"id": row["challengeId"], "title": row.get("title", ""), "description": "",
                    "category": row.get("category", cs.DEFAULT_CATEGORY), "points": 0, "scope": None,
                    "isAdded": row["challengeId"] in added}
        items.append({
            "id": row["id"],
            "senderId": sender,
            "senderName": _display_name(db, sender),
            "viaTeam": bool(row.get("viaTeamId")),
            "message": row.get("message") or "",
            "createdAt": row.get("createdAt"),
            "available": available,
            "challenge": view,
        })
    return {"shares": items, "count": len(items)}


def pending_count(db, user_id: str) -> int:
    return list_inbox(db, user_id)["count"]


def _own_pending(db, user_id: str, share_id: str) -> Dict:
    row = db.challenge_shares.find_one({"id": share_id, "recipientId": user_id})
    if not row or row["senderId"] in _hidden_senders(db, user_id):
        raise ChallengeError(404, "Share not found")
    return row


def add(db, user_id: str, share_id: str, now: Optional[datetime] = None) -> Dict:
    """Adds the shared challenge to my list (idempotent once added). Returns the instance."""
    row = _own_pending(db, user_id, share_id)
    if row["status"] == "dismissed":
        raise ChallengeError(409, "You dismissed this share")
    viewer = _ShareViewer(db, user_id, row["senderId"])
    try:
        instance, _created = cs.add_to_list(db, user_id, row["challengeId"], viewer=viewer)
    except ChallengeError as error:
        if error.status_code == 404:
            raise ChallengeError(410, "This challenge is no longer available")
        raise
    if row["status"] == "pending":
        db.challenge_shares.update_one({"id": share_id},
                                       {"$set": {"status": "added", "respondedAt": now or datetime.utcnow()}})
    return instance


def dismiss(db, user_id: str, share_id: str, now: Optional[datetime] = None) -> None:
    row = _own_pending(db, user_id, share_id)
    if row["status"] == "pending":
        db.challenge_shares.update_one({"id": share_id},
                                       {"$set": {"status": "dismissed", "respondedAt": now or datetime.utcnow()}})


def dismiss_between(db, user_a: str, user_b: str) -> None:
    """A block: pending shares between the two go away."""
    db.challenge_shares.update_many(
        {"status": "pending", "$or": [{"senderId": user_a, "recipientId": user_b},
                                      {"senderId": user_b, "recipientId": user_a}]},
        {"$set": {"status": "dismissed", "respondedAt": datetime.utcnow()}})


def delete_user(db, user_id: str) -> None:
    db.challenge_shares.delete_many({"$or": [{"senderId": user_id}, {"recipientId": user_id}]})

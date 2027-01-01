"""
Notification switches kept on the server, so a push the user turned off is
never sent (the switches used to live only on the phone, which could not stop
a server push).

  newFollowers            someone followed me
  challengeSharing        someone shared a challenge with me
  likesAndAdds            someone liked or added one of my challenges
  teamNewChallenge        a new team challenge
  teamSuggestionAccepted  my suggestion was added to the team
  teamCompletions         a teammate completed a challenge
  teamWeeklySummary       the weekly team summary
  teamInvitations         someone invited me to their team (2.1)
  friendChallenges        friend challenges (2.1): an invitation, accepted, please confirm, confirmed

All are on until turned off. The old single "teamUpdates" switch became
teamNewChallenge + teamSuggestionAccepted: a stored teamUpdates value is the
default for both, and PATCH {"teamUpdates": x} still sets both.

"Mute this team" (mutedTeams on the same document) silences every team push
for that team, whatever the switches say. Every push that belongs to a switch goes through
`push`, which checks the switch and an optional throttle, then calls
notification_system.send_push_notification (looked up at call time, so tests
can replace it).
"""

from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional

KINDS = ("newFollowers", "challengeSharing", "likesAndAdds",
         "teamNewChallenge", "teamSuggestionAccepted", "teamCompletions", "teamWeeklySummary",
         "teamInvitations", "friendChallenges")
TEAM_KINDS = ("teamNewChallenge", "teamSuggestionAccepted", "teamCompletions", "teamWeeklySummary", "teamInvitations")
LEGACY = {"teamUpdates": ("teamNewChallenge", "teamSuggestionAccepted")}
THROTTLE_TTL_SECONDS = 2 * 86400


class PrefsError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def ensure_indexes(db) -> None:
    db.notification_prefs.create_index([("userId", 1)], unique=True)
    db.push_throttle.create_index([("key", 1)], unique=True)
    db.push_throttle.create_index([("at", 1)], expireAfterSeconds=THROTTLE_TTL_SECONDS)


def _value(doc: Dict, kind: str) -> bool:
    if kind in doc:
        return bool(doc[kind])
    for old, kinds in LEGACY.items():
        if kind in kinds and old in doc:
            return bool(doc[old])
    return True


def get(db, user_id: str) -> Dict[str, bool]:
    doc = db.notification_prefs.find_one({"userId": user_id}) or {}
    return {kind: _value(doc, kind) for kind in KINDS}


def update(db, user_id: str, changes) -> Dict[str, bool]:
    """Only the known switches, only true/false (422 otherwise). Returns all switches."""
    if not isinstance(changes, dict) or not changes:
        raise PrefsError(422, "Nothing to change")
    unknown = sorted(set(changes) - set(KINDS) - set(LEGACY))
    if unknown:
        raise PrefsError(422, f"Unknown setting: {', '.join(unknown)}")
    if any(not isinstance(value, bool) for value in changes.values()):
        raise PrefsError(422, "Settings are true or false")
    expanded = {}
    for key, value in changes.items():
        for kind in LEGACY.get(key, (key,)):
            expanded[kind] = value
    expanded.update({k: v for k, v in changes.items() if k in KINDS})      # an explicit new switch wins
    changes = expanded
    db.notification_prefs.update_one(
        {"userId": user_id},
        {"$set": {**changes, "updatedAt": datetime.utcnow()}, "$setOnInsert": {"userId": user_id}},
        upsert=True)
    return get(db, user_id)


def allows(db, user_id: str, kind: str, team_id: Optional[str] = None) -> bool:
    if kind not in KINDS:
        return True
    doc = db.notification_prefs.find_one({"userId": user_id}) or {}
    if team_id and kind in TEAM_KINDS and team_id in (doc.get("mutedTeams") or []):
        return False
    return _value(doc, kind)


def is_muted(db, user_id: str, team_id: str) -> bool:
    doc = db.notification_prefs.find_one({"userId": user_id}, {"mutedTeams": 1}) or {}
    return team_id in (doc.get("mutedTeams") or [])


def set_muted(db, user_id: str, team_id: str, muted: bool) -> bool:
    op = {"$addToSet": {"mutedTeams": team_id}} if muted else {"$pull": {"mutedTeams": team_id}}
    db.notification_prefs.update_one(
        {"userId": user_id}, {**op, "$set": {"updatedAt": datetime.utcnow()}, "$setOnInsert": {"userId": user_id}},
        upsert=True)
    return is_muted(db, user_id, team_id)


def forget_team(db, team_id: str) -> None:
    """A deleted team: drop it from everyone's mute list."""
    db.notification_prefs.update_many({"mutedTeams": team_id}, {"$pull": {"mutedTeams": team_id}})


def take_throttle(db, key: str, seconds: int, now: Optional[datetime] = None) -> bool:
    """True when nothing was sent under `key` in the last `seconds` (and records this send)."""
    from pymongo.errors import DuplicateKeyError
    moment = now or datetime.utcnow()
    cutoff = moment - timedelta(seconds=seconds)
    result = db.push_throttle.update_one({"key": key, "at": {"$lt": cutoff}}, {"$set": {"at": moment}})
    if result.matched_count:
        return True
    try:
        db.push_throttle.insert_one({"key": key, "at": moment})
        return True
    except DuplicateKeyError:          # sent recently
        return False


def release_throttle(db, key: str) -> None:
    """The push was not delivered: it must not use up the time until the next one."""
    db.push_throttle.delete_one({"key": key})


def delete_user(db, user_id: str) -> None:
    db.notification_prefs.delete_many({"userId": user_id})


async def push(db, user_id: str, kind: str, title: str, body: str, data: Optional[Dict] = None,
               *, throttle_key: Optional[str] = None, throttle_seconds: int = 0,
               team_id: Optional[str] = None) -> bool:
    """Sends unless the switch is off, the team is muted or the throttle says it was just sent. Never raises.
    A push that did not reach Apple (no device token, Apple refused it) does not count for the throttle."""
    import notification_system
    log = notification_system.log_push
    throttled = bool(throttle_key) and throttle_seconds > 0
    taken = False
    try:
        if not allows(db, user_id, kind, team_id):
            log(f"🔕 Push not sent ({kind}) to {user_id}: switched off or team muted")
            return False
        if throttled and not take_throttle(db, throttle_key, throttle_seconds):
            log(f"🔕 Push not sent ({kind}) to {user_id}: one was sent recently")
            return False
        taken = throttled
        result = await notification_system.send_push_notification(db, user_id, title, body, data)
        if isinstance(result, dict) and result.get("success") is False:
            if taken:
                release_throttle(db, throttle_key)
            return False
        return True
    except Exception as error:                 # a failed push never fails the request
        log(f"⚠️ Push ({kind}) failed: {type(error).__name__}")
        if taken:
            try:
                release_throttle(db, throttle_key)
            except Exception:
                pass
        return False


def push_many(db, user_ids: Iterable[str], kind: str, title: str, body: str, data: Optional[Dict] = None,
              *, throttle_prefix: Optional[str] = None, throttle_seconds: int = 0,
              team_id: Optional[str] = None):
    """An async callable for BackgroundTasks: one push per user (throttle key = prefix + user id)."""
    targets: List[str] = list(dict.fromkeys(u for u in user_ids if u))

    async def send():
        for target in targets:
            await push(db, target, kind, title, body, data,
                       throttle_key=f"{throttle_prefix}{target}" if throttle_prefix else None,
                       throttle_seconds=throttle_seconds, team_id=team_id)
    return send

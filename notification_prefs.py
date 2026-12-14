"""
Notification switches kept on the server, so a push the user turned off is
never sent (the switches used to live only on the phone, which could not stop
a server push).

  newFollowers      someone followed me
  challengeSharing  someone shared a challenge with me
  teamUpdates       a new team challenge; my suggestion was added
  likesAndAdds      someone liked or added one of my challenges

All are on until turned off. Every push that belongs to a switch goes through
`push`, which checks the switch and an optional throttle, then calls
notification_system.send_push_notification (looked up at call time, so tests
can replace it).
"""

from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional

KINDS = ("newFollowers", "challengeSharing", "teamUpdates", "likesAndAdds")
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


def get(db, user_id: str) -> Dict[str, bool]:
    doc = db.notification_prefs.find_one({"userId": user_id}) or {}
    return {kind: bool(doc.get(kind, True)) for kind in KINDS}


def update(db, user_id: str, changes) -> Dict[str, bool]:
    """Only the known switches, only true/false (422 otherwise). Returns all switches."""
    if not isinstance(changes, dict) or not changes:
        raise PrefsError(422, "Nothing to change")
    unknown = sorted(set(changes) - set(KINDS))
    if unknown:
        raise PrefsError(422, f"Unknown setting: {', '.join(unknown)}")
    if any(not isinstance(value, bool) for value in changes.values()):
        raise PrefsError(422, "Settings are true or false")
    db.notification_prefs.update_one(
        {"userId": user_id},
        {"$set": {**changes, "updatedAt": datetime.utcnow()}, "$setOnInsert": {"userId": user_id}},
        upsert=True)
    return get(db, user_id)


def allows(db, user_id: str, kind: str) -> bool:
    if kind not in KINDS:
        return True
    doc = db.notification_prefs.find_one({"userId": user_id}, {kind: 1}) or {}
    return bool(doc.get(kind, True))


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


def delete_user(db, user_id: str) -> None:
    db.notification_prefs.delete_many({"userId": user_id})


async def push(db, user_id: str, kind: str, title: str, body: str, data: Optional[Dict] = None,
               *, throttle_key: Optional[str] = None, throttle_seconds: int = 0) -> bool:
    """Sends unless the switch is off or the throttle says it was just sent. Never raises."""
    try:
        if not allows(db, user_id, kind):
            return False
        if throttle_key and throttle_seconds > 0 and not take_throttle(db, throttle_key, throttle_seconds):
            return False
        import notification_system
        await notification_system.send_push_notification(db, user_id, title, body, data)
        return True
    except Exception as error:                 # a failed push never fails the request
        print(f"⚠️ Push ({kind}) failed: {type(error).__name__}")
        return False


def push_many(db, user_ids: Iterable[str], kind: str, title: str, body: str, data: Optional[Dict] = None,
              *, throttle_prefix: Optional[str] = None, throttle_seconds: int = 0):
    """An async callable for BackgroundTasks: one push per user (throttle key = prefix + user id)."""
    targets: List[str] = list(dict.fromkeys(u for u in user_ids if u))

    async def send():
        for target in targets:
            await push(db, target, kind, title, body, data,
                       throttle_key=f"{throttle_prefix}{target}" if throttle_prefix else None,
                       throttle_seconds=throttle_seconds)
    return send

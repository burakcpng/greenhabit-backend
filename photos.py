"""
Friend challenge photos (2.1).

  upload   JPEG only, at most 2 MB. Re-encoded from the pixels alone: turned
           upright, longest side at most 1280 px, no EXIF/GPS/XMP/comments.
           Stored in R2 (EU) under a random key that says nothing about the owner.
  view     Short-lived signed link (10 minutes). The owner, and the partner of
           the friend challenge the photo is attached to, unless they blocked
           each other, the owner is banned, or the viewer reported the photo.
           Everyone else gets 404, never "forbidden", so ids reveal nothing.
  report   The partner only; goes to the moderators' Telegram with a 24-hour
           link, a Remove photo button and Ban. The reporter stops seeing it.
  delete   Account deletion and moderation remove the object and the record.
           A failed R2 delete is queued in photo_purge and retried.

A photo is attached when it is sent with "We did it" and detached again when
that completion is rejected, expires or the attempt is cancelled; photos left
unattached for 24 hours are deleted.

collections:
  photos       {id, ownerId, key, width, height, bytes, createdAt,
                friendChallengeId|None, unattachedSince|None, hiddenFor[]}
  photo_purge  {key, since}
"""

import io
import uuid
from datetime import datetime, timedelta
from typing import Dict, Optional

from pymongo.errors import DuplicateKeyError

import photo_storage
from challenge_system import ChallengeError

MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_SIDE = 1280
MAX_PIXELS = 50_000_000                 # refuse decompression bombs before decoding
JPEG_QUALITY = 82
URL_TTL = timedelta(minutes=10)
MODERATION_URL_TTL = timedelta(hours=24)
DAILY_UPLOADS = 30
UNATTACHED_TTL = timedelta(hours=24)
PURGE_BATCH = 50
REASON_MAX = 200


def ensure_indexes(db) -> None:
    db.photos.create_index("id", unique=True)
    db.photos.create_index([("ownerId", 1), ("createdAt", -1)])
    db.photos.create_index("friendChallengeId")
    db.photos.create_index("unattachedSince")
    db.photo_purge.create_index("key", unique=True)


def _now(now: Optional[datetime]) -> datetime:
    return now or datetime.utcnow()


def _storage_or_503():
    storage = photo_storage.get_storage()
    if storage is None:
        raise ChallengeError(503, "Photos are not available right now", code="photos_off")
    return storage


# ======================== IMAGE ========================

def prepare(raw: bytes):
    """(jpeg_bytes, width, height) from an uploaded JPEG; nothing but the pixels survives."""
    from PIL import Image, ImageOps
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ChallengeError(413, "The photo is larger than 2 MB", code="too_large")
    if not raw.startswith(b"\xff\xd8\xff"):
        raise ChallengeError(415, "Only JPEG photos are accepted", code="not_jpeg")
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.format != "JPEG":
                raise ChallengeError(415, "Only JPEG photos are accepted", code="not_jpeg")
            width, height = img.size
            if width < 1 or height < 1 or width * height > MAX_PIXELS:
                raise ChallengeError(422, "The photo can't be read", code="bad_image")
            upright = ImageOps.exif_transpose(img).convert("RGB")
    except ChallengeError:
        raise
    except Exception:
        raise ChallengeError(422, "The photo can't be read", code="bad_image")
    upright.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    clean = Image.new("RGB", upright.size)     # a fresh image: no info dict, so no metadata to carry over
    clean.paste(upright)
    out = io.BytesIO()
    clean.save(out, "JPEG", quality=JPEG_QUALITY, optimize=True, exif=b"")
    return out.getvalue(), clean.size[0], clean.size[1]


# ======================== UPLOAD ========================

def upload(db, user_id: str, raw: bytes, now: Optional[datetime] = None) -> Dict:
    moment = _now(now)
    storage = _storage_or_503()
    if db.photos.count_documents({"ownerId": user_id, "createdAt": {"$gte": moment - timedelta(days=1)}}) \
            >= DAILY_UPLOADS:
        raise ChallengeError(429, "Too many photos today, try again tomorrow", code="limit")
    data, width, height = prepare(raw)
    photo_id = uuid.uuid4().hex
    key = f"photos/{photo_id}.jpg"
    try:
        storage.put(key, data, "image/jpeg")
    except Exception as error:
        print(f"⚠️ R2 upload failed: {photo_storage.failure(error)}")
        raise ChallengeError(502, "The photo couldn't be saved, try again", code="storage_error")
    db.photos.insert_one({"id": photo_id, "ownerId": user_id, "key": key, "width": width, "height": height,
                          "bytes": len(data), "createdAt": moment, "friendChallengeId": None,
                          "unattachedSince": moment, "hiddenFor": []})
    housekeeping(db, moment)
    return {"photoId": photo_id, "width": width, "height": height}


# ======================== ATTACH (called by friend_challenges) ========================

def attachable(db, user_id: str, photo_id, fc_id: str) -> Optional[str]:
    """Checked before "We did it" is saved: my photo, not attached to another attempt (422 otherwise)."""
    if photo_id is None:
        return None
    if not isinstance(photo_id, str) or not db.photos.find_one(
            {"id": photo_id, "ownerId": user_id, "friendChallengeId": {"$in": [None, fc_id]}}, {"_id": 1}):
        raise ChallengeError(422, "Photo not found")
    return photo_id


def attach(db, user_id: str, photo_id: str, fc_id: str) -> None:
    """After "We did it" was saved: the photo belongs to that attempt and is no longer purged."""
    db.photos.update_one({"id": photo_id, "ownerId": user_id, "friendChallengeId": {"$in": [None, fc_id]}},
                         {"$set": {"friendChallengeId": fc_id, "unattachedSince": None}})


def detach(db, photo_id: Optional[str], now: Optional[datetime] = None) -> None:
    """The completion it belonged to is gone (rejected, expired, cancelled): deleted after 24 h."""
    if photo_id:
        db.photos.update_one({"id": photo_id}, {"$set": {"friendChallengeId": None,
                                                         "unattachedSince": _now(now)}})


# ======================== VIEW ========================

def _can_view(db, viewer_id: str, photo: Optional[Dict]) -> bool:
    if not photo or not viewer_id:
        return False
    owner = photo.get("ownerId")
    if owner == viewer_id:
        return True
    if viewer_id in (photo.get("hiddenFor") or []) or not photo.get("friendChallengeId"):
        return False
    fc = db.friend_challenges.find_one({"id": photo["friendChallengeId"]},
                                       {"inviterId": 1, "inviteeId": 1, "completion": 1})
    if not fc or {fc.get("inviterId"), fc.get("inviteeId")} != {owner, viewer_id}:
        return False
    if (fc.get("completion") or {}).get("photoId") != photo["id"]:
        return False
    import friendship
    return owner not in friendship.unavailable_ids(db, viewer_id, [owner])


def _signed(storage, key: str, ttl: timedelta, now: datetime) -> Dict:
    return {"url": storage.presign_get(key, int(ttl.total_seconds())), "expiresAt": now + ttl}


def view(db, viewer_id: str, photo_id: str, now: Optional[datetime] = None) -> Dict:
    storage = _storage_or_503()
    photo = db.photos.find_one({"id": photo_id})
    if not _can_view(db, viewer_id, photo):
        raise ChallengeError(404, "Photo not found")
    return _signed(storage, photo["key"], URL_TTL, _now(now))


def public_photo(db, viewer_id: str, photo_id: Optional[str], fc_id: str,
                 partner_hidden: bool, now: Optional[datetime] = None) -> Optional[Dict]:
    """
    The completion photo inside a friend challenge answer: {id, url, expiresAt}
    or None. The caller already knows the viewer is a member of fc_id and
    whether the partner is hidden (blocked, banned) for them.
    """
    if not photo_id:
        return None
    photo = db.photos.find_one({"id": photo_id})
    if not photo or photo.get("friendChallengeId") != fc_id:
        return None
    if photo.get("ownerId") != viewer_id and (partner_hidden or viewer_id in (photo.get("hiddenFor") or [])):
        return None
    storage = photo_storage.get_storage()
    if storage is None:
        return {"id": photo_id, "url": None, "expiresAt": None}
    return {"id": photo_id, **_signed(storage, photo["key"], URL_TTL, _now(now))}


# ======================== REPORT ========================

def report(db, reporter_id: str, photo_id: str, reason: str, now: Optional[datetime] = None) -> Dict:
    """
    {reportId, new, ownerId, moderationUrl}. new=False when this person already
    reported this photo (no second Telegram message). The photo is hidden from
    the reporter either way.
    """
    moment = _now(now)
    reason = (reason or "").strip()[:REASON_MAX]
    if not reason:
        raise ChallengeError(422, "A reason is required")
    photo = db.photos.find_one({"id": photo_id})
    if not _can_view(db, reporter_id, photo):
        raise ChallengeError(404, "Photo not found")
    if photo["ownerId"] == reporter_id:
        raise ChallengeError(400, "Cannot report your own photo")
    db.photos.update_one({"id": photo_id}, {"$addToSet": {"hiddenFor": reporter_id}})
    existing = db.reports.find_one({"reporterId": reporter_id, "contentType": "photo", "photoId": photo_id})
    if existing:
        return {"reportId": str(existing["_id"]), "new": False, "ownerId": photo["ownerId"], "moderationUrl": None}
    result = db.reports.insert_one({
        "reporterId": reporter_id, "reportedUserId": photo["ownerId"], "contentType": "photo",
        "photoId": photo_id, "friendChallengeId": photo.get("friendChallengeId"),
        "reason": reason, "status": "pending", "createdAt": moment,
    })
    storage = photo_storage.get_storage()
    url = _signed(storage, photo["key"], MODERATION_URL_TTL, moment)["url"] if storage else None
    return {"reportId": str(result.inserted_id), "new": True, "ownerId": photo["ownerId"], "moderationUrl": url}


# ======================== DELETION ========================

def _delete_object(db, key: str, now: datetime) -> None:
    storage = photo_storage.get_storage()
    try:
        if storage is None:
            raise RuntimeError("photos are off")
        storage.delete(key)
        db.photo_purge.delete_one({"key": key})
    except Exception as error:
        print(f"⚠️ R2 delete queued for retry: {photo_storage.failure(error)}")
        try:
            db.photo_purge.insert_one({"key": key, "since": now})
        except DuplicateKeyError:
            pass


def remove(db, photo_id: str, now: Optional[datetime] = None) -> bool:
    """Moderation or deletion: the object, the record and the completion's reference go."""
    moment = _now(now)
    photo = db.photos.find_one_and_delete({"id": photo_id})
    if not photo:
        return False
    db.friend_challenges.update_many({"completion.photoId": photo_id}, {"$set": {"completion.photoId": None}})
    _delete_object(db, photo["key"], moment)
    return True


def delete_user(db, user_id: str, now: Optional[datetime] = None) -> int:
    """Account deletion: every photo this account uploaded."""
    moment = _now(now)
    count = 0
    for photo in list(db.photos.find({"ownerId": user_id}, {"id": 1})):
        count += remove(db, photo["id"], moment)
    db.photos.update_many({"hiddenFor": user_id}, {"$pull": {"hiddenFor": user_id}})
    return count


def housekeeping(db, now: Optional[datetime] = None) -> Dict[str, int]:
    """Unattached photos older than 24 h go; queued R2 deletes are retried. Small batches."""
    moment = _now(now)
    stale = list(db.photos.find({"friendChallengeId": None, "unattachedSince": {"$lt": moment - UNATTACHED_TTL}},
                                {"id": 1}).limit(PURGE_BATCH))
    removed = sum(remove(db, p["id"], moment) for p in stale)
    retried = 0
    storage = photo_storage.get_storage()
    if storage is not None:
        for row in list(db.photo_purge.find({}).limit(PURGE_BATCH)):
            try:
                storage.delete(row["key"])
                db.photo_purge.delete_one({"key": row["key"]})
                retried += 1
            except Exception:
                break                       # R2 still unreachable; try again next time
    return {"removed": removed, "retried": retried}

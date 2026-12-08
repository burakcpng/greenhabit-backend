"""
HTTP routes for challenges (v2). Kept out of server.py, which is already large.

Every route is a plain `def`: FastAPI runs it in its threadpool, so the
blocking pymongo calls never block the event loop.
"""

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StrictInt

import challenge_system as cs
from auth_system import get_current_user
from rate_limiter import check_rate_limit

router = APIRouter(prefix="/api")


def _db():
    # Resolved at call time so server.get_db stays the single place tests patch.
    from server import get_db
    return get_db()


def _jsonable(value):
    """Datetimes as ISO-8601 UTC with a trailing Z (same format as sanitize_doc)."""
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat() + "Z"
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items() if k != "_id"}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def _http(error: cs.ChallengeError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail=error.detail)


# ======================== CATALOG ========================

@router.get("/challenges/categories")
def get_challenge_categories(user_id: str = Depends(get_current_user)):
    return {"categories": cs.categories_payload()}


@router.get("/challenges")
def get_challenges(
    category: Optional[str] = Query(None),
    scope: str = Query("all"),
    user_id: str = Depends(get_current_user),
):
    try:
        challenges = cs.list_challenges(_db(), user_id, category=category, scope=scope)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"challenges": challenges, "count": len(challenges)})


class CreateChallengePayload(BaseModel):
    title: str = Field(..., max_length=cs.TITLE_MAX)
    description: str = Field(..., max_length=cs.DESCRIPTION_MAX)
    category: str
    points: StrictInt              # "5" or true are rejected, not coerced
    templateId: Optional[str] = None


@router.post("/challenges", status_code=201)
def create_challenge(payload: CreateChallengePayload, user_id: str = Depends(get_current_user)):
    """Create my own challenge (optionally starting from a template) and add it to my list."""
    check_rate_limit(user_id, "challenge_create")
    try:
        challenge, instance = cs.create_user_challenge(
            _db(), user_id, title=payload.title, description=payload.description,
            category=payload.category, points=payload.points, template_id=payload.templateId)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"challenge": cs.public_challenge(challenge, is_added=True),
                      "instance": cs.public_instance(_db(), instance)})


@router.post("/challenges/{challenge_id}/add")
def add_challenge(challenge_id: str, user_id: str = Depends(get_current_user)):
    """
    Add a challenge to my list. No request body is read: every copied field
    comes from the stored challenge. Idempotent.
    """
    check_rate_limit(user_id, "challenge_add")
    db = _db()
    try:
        instance, created = cs.add_to_list(db, user_id, challenge_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"instance": cs.public_instance(db, instance), "created": created})


# ======================== MY LIST ========================

@router.get("/me/challenges")
def get_my_challenges(
    status: str = Query("all"),
    date: Optional[str] = Query(None, description="only instances planned on this day (YYYY-MM-DD)"),
    user_id: str = Depends(get_current_user),
):
    try:
        instances = cs.list_instances(_db(), user_id, status=status, date=date)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"challenges": instances, "count": len(instances)})


@router.patch("/me/challenges/{instance_id}")
def update_my_challenge(
    instance_id: str,
    changes: dict = Body(...),
    tz: Optional[str] = Query(None),
    user_id: str = Depends(get_current_user),
):
    """Plan a challenge: plannedDate, time, reminderOffsets, habitId, targetCount (null clears)."""
    allowed = {"plannedDate", "time", "reminderOffsets", "habitId", "targetCount"}
    unknown = set(changes) - allowed
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown fields {sorted(unknown)}. Allowed: {sorted(allowed)}")
    from habit_system import resolve_tz
    db = _db()
    try:
        instance = cs.update_instance(db, user_id, instance_id, changes, resolve_tz(tz))
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"instance": cs.public_instance(db, instance)})


class CompleteChallengePayload(BaseModel):
    photoRef: Optional[str] = None             # device-only photo reference, shown only to the owner
    completionLocalDate: Optional[str] = None  # "YYYY-MM-DD" in the user's timezone
    timezoneIdentifier: Optional[str] = None   # IANA timezone


@router.post("/me/challenges/{instance_id}/complete")
def complete_my_challenge(
    instance_id: str,
    payload: Optional[CompleteChallengePayload] = Body(None),
    user_id: str = Depends(get_current_user),
):
    """
    One-time, self-declared completion. Points (0 for your own challenge) go to
    the ledger; the day counts for the activity streak; achievements are checked.
    """
    import points_ledger
    from habit_system import resolve_tz
    from rewards_system import check_new_achievements
    from streak_system import InvalidCompletionError, record_completion, safe_streak_fallback

    check_rate_limit(user_id, "challenge_complete")
    payload = payload or CompleteChallengePayload()
    tz_id = resolve_tz(payload.timezoneIdentifier)
    db = _db()
    try:
        instance, entry = cs.complete_instance(
            db, user_id, instance_id, photo_ref=payload.photoRef,
            completion_local_date=payload.completionLocalDate, tz_id=tz_id)
    except cs.ChallengeError as e:
        raise _http(e)

    try:
        streak_info = record_completion(db, user_id, instance["completionLocalDate"], tz_id or "UTC",
                                        source="challenge")
    except InvalidCompletionError as e:
        print(f"⚠️ Streak validation warning (non-blocking): {e}")
        streak_info = safe_streak_fallback(db, user_id)

    new_achievements = check_new_achievements(db, user_id, streak_info.get("currentStreak", 0), tz_id or "UTC")
    total = points_ledger.total_points(db, user_id)
    return _jsonable({
        "instance": cs.public_instance(db, instance),
        "pointsAwarded": entry["amount"],
        "totalPoints": total,
        "level": points_ledger.level_for(total),
        "streakInfo": streak_info,
        "newAchievements": new_achievements,
    })


@router.delete("/me/challenges/{instance_id}")
def delete_my_challenge(instance_id: str, user_id: str = Depends(get_current_user)):
    try:
        cs.delete_instance(_db(), user_id, instance_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return {"success": True}

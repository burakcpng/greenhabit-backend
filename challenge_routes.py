"""
HTTP routes for challenges (v2). Kept out of server.py, which is already large.

Every route is a plain `def`: FastAPI runs it in its threadpool, so the
blocking pymongo calls never block the event loop. One exception: the photo
upload is async to check Content-Length before reading the body; its work
runs in the threadpool.
"""

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Header, HTTPException, Query, Request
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
    exc = HTTPException(status_code=error.status_code, detail=error.detail)
    if error.code:
        exc.error_code = error.code          # server.py adds it to the body: {"detail", "code"}
    return exc


def _friend_features(x_client_features: Optional[str]) -> bool:
    return cs.client_supports_friend_challenges(x_client_features)


# ======================== CATALOG ========================

@router.get("/challenges/categories")
def get_challenge_categories(
    user_id: str = Depends(get_current_user),
    x_client_features: Optional[str] = Header(None),
):
    return {"categories": cs.categories_payload(friend_features=_friend_features(x_client_features))}


@router.get("/challenges")
def get_challenges(
    category: Optional[str] = Query(None),
    scope: str = Query("all"),
    user_id: str = Depends(get_current_user),
    x_client_features: Optional[str] = Header(None),
):
    try:
        challenges = cs.list_challenges(_db(), user_id, category=category, scope=scope,
                                        friend_features=_friend_features(x_client_features))
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"challenges": challenges, "count": len(challenges)})


@router.get("/challenges/suggestions")
def get_challenge_suggestions(
    category: Optional[str] = Query(None),
    limit: Optional[int] = Query(None),
    daily: bool = Query(False),
    refresh: bool = Query(False),
    tz: Optional[str] = Query(None),
    x_client_features: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user),
):
    """
    Without `daily` (older apps): random catalog/team challenges I haven't added, as before.
    `daily=1` (2.1 Home): 3 from my interests + 1 from elsewhere, the same all local day
    (`tz`), a new set on `refresh=1` or when my interests change. See daily_suggestions.py.
    """
    check_rate_limit(user_id, "challenge_suggest")
    try:
        if daily:
            import daily_suggestions
            challenges = daily_suggestions.daily_suggestions(
                _db(), user_id, tz_id=tz, refresh=refresh, friend_features=_friend_features(x_client_features),
                limit=daily_suggestions.DAILY_LIMIT if limit is None else limit)
            return _jsonable({"challenges": challenges, "count": len(challenges)})
        challenges = cs.suggest_challenges(_db(), user_id, category=category,
                                           limit=cs.SUGGESTION_DEFAULT if limit is None else limit)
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
    return _jsonable({"challenge": cs.public_challenge(challenge, is_added=True,
                                                       attribution=cs.Attribution(_db(), user_id)),
                      "instance": cs.public_instance(_db(), instance)})


@router.patch("/challenges/{challenge_id}")
def edit_my_challenge(challenge_id: str, changes: dict = Body(...), user_id: str = Depends(get_current_user)):
    """Edit my own challenge. Other people's copies keep what they copied."""
    check_rate_limit(user_id, "challenge_create")
    try:
        doc = cs.update_user_challenge(_db(), user_id, challenge_id, changes)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"challenge": cs.public_challenge(doc, is_added=True, attribution=cs.Attribution(_db(), user_id))})


@router.delete("/challenges/{challenge_id}")
def delete_my_challenge_source(challenge_id: str, user_id: str = Depends(get_current_user)):
    """Delete my own challenge (see challenge_system.delete_user_challenge)."""
    check_rate_limit(user_id, "challenge_create")
    try:
        result = cs.delete_user_challenge(_db(), user_id, challenge_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return {"success": True, **result}


@router.post("/challenges/{challenge_id}/add")
def add_challenge(challenge_id: str, background: BackgroundTasks, user_id: str = Depends(get_current_user)):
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
    if created:
        background.add_task(_notify_creator(db, "added", instance.get("sourceCreatorId"), user_id,
                                            challenge_id, instance.get("title", "")))
    return _jsonable({"instance": cs.public_instance(db, instance), "created": created})


# ======================== PUSHES (each behind a notification switch) ========================

CREATOR_PUSH_THROTTLE = 86400      # one push per challenge, person and kind a day (like/unlike/like is quiet)
TEAM_PUSH_THROTTLE = 1800          # "new team challenge": at most one per member every 30 minutes


def _name(db, user_id: str) -> str:
    profile = db.user_profiles.find_one({"userId": user_id}, {"displayName": 1}) or {}
    return profile.get("displayName") or "Someone"


def _notify_creator(db, kind: str, creator_id, actor_id: str, challenge_id: str, title: str):
    """Likes & adds on my challenges ("likesAndAdds"); never for my own actions."""
    import notification_prefs as prefs

    async def send():
        if not creator_id or creator_id == actor_id:
            return
        from block_system import is_blocked
        if is_blocked(db, creator_id, actor_id):
            return
        verb = "liked" if kind == "liked" else "added"
        await prefs.push(db, creator_id, "likesAndAdds", f"Your challenge was {verb}",
                         f"{_name(db, actor_id)} {verb} \u201c{title}\u201d" + (" to their list" if kind == "added" else ""),
                         {"type": f"challenge_{kind}", "challengeId": challenge_id},
                         throttle_key=f"{kind}:{challenge_id}:{actor_id}", throttle_seconds=CREATOR_PUSH_THROTTLE)
    return send


def _notify_team_new(db, team_id: str, actor_id: str, titles, skip=()):
    """Team updates: new team challenge(s) for everyone on the team but the one who added them."""
    import notification_prefs as prefs
    team = db.teams.find_one({"id": team_id}, {"name": 1}) or {}
    members = [m["userId"] for m in db.team_members.find({"teamId": team_id}, {"userId": 1})
               if m["userId"] != actor_id and m["userId"] not in skip]
    titles = [t for t in titles if t]
    if len(titles) == 1:
        title, body = "New team challenge", f"{team.get('name') or 'Your team'}: {titles[0]}"
    else:
        title, body = "New team challenges", f"{len(titles)} new challenges in {team.get('name') or 'your team'}"
    return prefs.push_many(db, members, "teamNewChallenge", title, body,
                           {"type": "team_challenge_added", "teamId": team_id},
                           throttle_prefix=f"teamnew:{team_id}:", throttle_seconds=TEAM_PUSH_THROTTLE,
                           team_id=team_id)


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
    background: BackgroundTasks,
    payload: Optional[CompleteChallengePayload] = Body(None),
    user_id: str = Depends(get_current_user),
):
    """
    One-time, self-declared completion. Points (0 for your own challenge) go to
    the ledger; the day counts for the activity streak; badges are checked.
    """
    from habit_system import resolve_tz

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

    return _jsonable(_completion_answer(db, background, user_id, instance, entry, tz_id))


def _completion_effects(db, background: BackgroundTasks, user_id: str, instance, tz_id: Optional[str]):
    """After a completion: the streak day, the team feed (+ push), badges. Returns (streak_info, new_badges)."""
    import badge_system
    import team_feed
    from streak_system import InvalidCompletionError, record_completion, safe_streak_fallback

    try:
        streak_info = record_completion(db, user_id, instance["completionLocalDate"], tz_id or "UTC",
                                        source="challenge")
    except InvalidCompletionError as e:
        print(f"⚠️ Streak validation warning (non-blocking): {e}")
        streak_info = safe_streak_fallback(db, user_id)
    from streak_system import milestone_push
    push = milestone_push(db, user_id, streak_info)        # 3, 7, 30 days: for a challenge too
    if push:
        background.add_task(push)
    item = team_feed.on_completion(db, user_id, instance)
    if item:
        background.add_task(team_feed.completion_push(db, item["teamId"], user_id, instance.get("title", "")))
    return streak_info, badge_system.check(db, user_id)


def _completion_answer(db, background: BackgroundTasks, user_id: str, instance, entry, tz_id: Optional[str]):
    """The answer of a completion (solo complete, friend confirm): points, level, streak, badges."""
    import badge_system
    import points_ledger

    streak_info, new_badges = _completion_effects(db, background, user_id, instance, tz_id)
    total = points_ledger.total_points(db, user_id)
    return {
        "instance": cs.public_instance(db, instance),
        "pointsAwarded": entry["amount"],
        "totalPoints": total,
        "level": points_ledger.level_for(total),
        "streakInfo": streak_info,
        "streakMilestone": badge_system.streak_milestone(streak_info),
        "newBadges": new_badges,
    }


@router.delete("/me/challenges/{instance_id}")
def delete_my_challenge(instance_id: str, user_id: str = Depends(get_current_user)):
    try:
        cs.delete_instance(_db(), user_id, instance_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return {"success": True}


# ======================== TEAM CHALLENGES ========================
# Gated by the team setting whoCanManageChallenges (default: admin and above;
# the owner can always manage). Deleting isn't offered: hiding covers it.

@router.get("/teams/{team_id}/challenges")
def get_team_challenges(
    team_id: str,
    includeHidden: bool = Query(False),
    user_id: str = Depends(get_current_user),
):
    try:
        challenges = cs.list_team_challenges(_db(), team_id, user_id, include_hidden=includeHidden)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"challenges": challenges, "count": len(challenges)})


class TeamChallengePayload(BaseModel):
    title: str = Field(..., max_length=cs.TITLE_MAX)
    description: str = Field(..., max_length=cs.DESCRIPTION_MAX)
    category: str
    points: StrictInt
    templateId: Optional[str] = Field(None, max_length=64)   # "Customize for team": the source challenge


@router.post("/teams/{team_id}/challenges", status_code=201)
def create_team_challenge(team_id: str, payload: TeamChallengePayload, background: BackgroundTasks,
                          user_id: str = Depends(get_current_user)):
    check_rate_limit(user_id, "team_challenge_manage")
    try:
        doc = cs.create_team_challenge(_db(), team_id, user_id, title=payload.title,
                                       description=payload.description, category=payload.category,
                                       points=payload.points, template_id=payload.templateId)
    except cs.ChallengeError as e:
        raise _http(e)
    import team_feed
    team_feed.on_team_challenges(_db(), team_id, user_id, [doc])
    background.add_task(_notify_team_new(_db(), team_id, user_id, [doc.get("title")]))
    return _jsonable({"challenge": cs.public_challenge(doc, admin=True, attribution=cs.Attribution(_db(), user_id))})


@router.patch("/teams/{team_id}/challenges/{challenge_id}")
def update_team_challenge(
    team_id: str,
    challenge_id: str,
    changes: dict = Body(...),
    user_id: str = Depends(get_current_user),
):
    """Edit title/description/category/points, or hide/unhide with {"hidden": true|false}."""
    check_rate_limit(user_id, "team_challenge_manage")
    try:
        doc = cs.update_team_challenge(_db(), team_id, user_id, challenge_id, changes)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"challenge": cs.public_challenge(doc, admin=True, attribution=cs.Attribution(_db(), user_id))})


@router.delete("/teams/{team_id}/challenges/{challenge_id}")
def delete_team_challenge(team_id: str, challenge_id: str, user_id: str = Depends(get_current_user)):
    """Delete a team challenge: gone from the team and from active lists; completed copies and points stay."""
    check_rate_limit(user_id, "team_challenge_manage")
    try:
        result = cs.delete_team_challenge(_db(), team_id, user_id, challenge_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return {"success": True, **result}


class ReorderPayload(BaseModel):
    ids: list


@router.put("/teams/{team_id}/challenges/order")
def reorder_team_challenges(team_id: str, payload: ReorderPayload, user_id: str = Depends(get_current_user)):
    """Full ordered list of the team's challenge ids (hidden ones included)."""
    check_rate_limit(user_id, "team_challenge_manage")
    try:
        challenges = cs.reorder_team_challenges(_db(), team_id, user_id, payload.ids)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"challenges": challenges, "count": len(challenges)})


@router.post("/teams/{team_id}/challenges/bulk")
def bulk_create_team_challenges(
    team_id: str,
    background: BackgroundTasks,
    body: dict = Body(...),
    dryRun: bool = Query(False),
    user_id: str = Depends(get_current_user),
):
    """
    Up to 100 team challenges in the seed-file format, all or nothing; or
    {"sourceIds": [...]}: copies of catalog/community challenges, made on the
    server from the sources (all or nothing, none already on the team).
    ?dryRun=true returns the validation report without writing.
    """
    check_rate_limit(user_id, "team_challenge_manage")
    try:
        report = cs.bulk_create_team_challenges(_db(), team_id, user_id, body, dry_run=dryRun)
    except cs.ChallengeError as e:
        raise _http(e)
    if not report["valid"]:
        raise HTTPException(status_code=422, detail={"message": "Nothing was created", **report})
    created = report.get("created") or []
    if not dryRun and created:
        db = _db()
        docs = list(db.challenges.find({"id": {"$in": created}}, {"id": 1, "title": 1}))
        import team_feed
        team_feed.on_team_challenges(db, team_id, user_id, docs)
        background.add_task(_notify_team_new(db, team_id, user_id, [c.get("title") for c in docs]))
    return report


# ======================== PROFILES: COMPLETED CHALLENGES ========================

def _profile_lists_visible(db, viewer_id: str, target_id: str) -> bool:
    """
    The gate for a profile's challenge lists (Completed, Created): blocked
    (either way) or banned profiles are 403; a private profile shows them only
    to followers; "showStats: false" hides them from others (False = empty
    list). Moderators and the owner see everything.
    """
    from auth_system import is_moderator
    from block_system import is_blocked
    if viewer_id == target_id or is_moderator(db, viewer_id):
        return True
    if is_blocked(db, viewer_id, target_id):
        raise HTTPException(status_code=403, detail="Profile unavailable")
    target = db.users.find_one({"userId": target_id}, {"isBanned": 1})
    if target and target.get("isBanned"):
        raise HTTPException(status_code=403, detail="Profile unavailable")
    privacy = db.user_privacy.find_one({"userId": target_id}) or {}
    following = db.follows.count_documents({"followerId": viewer_id, "followedId": target_id}, limit=1) > 0
    return bool((privacy.get("profilePublic", False) or following) and privacy.get("showStats", True))


@router.get("/users/{target_id}/created-challenges")
def get_created_challenges(
    target_id: str,
    cursor: Optional[str] = Query(None),
    limit: int = Query(10),
    user_id: str = Depends(get_current_user),
):
    """M10: a profile's own challenges, newest first, paginated (same gate as Completed)."""
    import challenge_social as social
    db = _db()
    if not _profile_lists_visible(db, user_id, target_id):
        return {"challenges": [], "nextCursor": None}
    try:
        page = social.list_created(db, target_id, user_id, cursor=cursor, limit=limit)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable(page)


@router.get("/users/{target_id}/completed-challenges")
def get_completed_challenges(
    target_id: str,
    cursor: Optional[str] = Query(None),
    limit: int = Query(cs.COMPLETED_PAGE_DEFAULT),
    user_id: str = Depends(get_current_user),
):
    """
    Completed challenges of a profile, newest first, paginated. Same rules as
    the profile itself: blocked (either way) or banned profiles are 403; a
    private profile shows them only to followers; "showStats: false" hides them
    from others. Moderators see everything. photoRef only for the owner.
    """
    db = _db()
    own = user_id == target_id
    if not _profile_lists_visible(db, user_id, target_id):
        return {"challenges": [], "nextCursor": None}
    try:
        page = cs.list_completed(db, target_id, owner_view=own, cursor=cursor, limit=limit, viewer_id=user_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable(page)


# ======================== TEAM JOIN CODES ========================
# Join a team without an invitation. Managing the code is gated by the team
# setting whoCanManageJoinCode (default admin and above; the owner always).

class JoinTeamPayload(BaseModel):
    code: str = Field(..., max_length=32)


@router.post("/teams/join")
def join_team_with_code(payload: JoinTeamPayload, user_id: str = Depends(get_current_user)):
    import team_system
    check_rate_limit(user_id, "team_join")          # limits code guessing
    return team_system.join_team_with_code(_db(), user_id, payload.code)


@router.get("/teams/{team_id}/join-code")
def get_team_join_code(team_id: str, user_id: str = Depends(get_current_user)):
    import team_system
    return {"joinCode": team_system.get_join_code(_db(), team_id, user_id)}


@router.post("/teams/{team_id}/join-code")
def regenerate_team_join_code(team_id: str, user_id: str = Depends(get_current_user)):
    """Create a new code; the previous one stops working immediately."""
    import team_system
    check_rate_limit(user_id, "team_join_code_manage")
    return {"joinCode": team_system.regenerate_join_code(_db(), team_id, user_id)}


@router.delete("/teams/{team_id}/join-code")
def disable_team_join_code(team_id: str, user_id: str = Depends(get_current_user)):
    import team_system
    check_rate_limit(user_id, "team_join_code_manage")
    team_system.disable_join_code(_db(), team_id, user_id)
    return {"joinCode": None}


# ======================== TEAM SUGGESTIONS (M7c) ========================
# A member suggests one of their own challenges to their team; users who can
# manage the team's challenges add it (as is, or edited) or decline it.

@router.post("/challenges/{challenge_id}/suggest", status_code=201)
def suggest_to_team(challenge_id: str, user_id: str = Depends(get_current_user)):
    """2 per UTC day, once per team per challenge, at most 10 pending (429/409)."""
    import suggestion_system as ss
    check_rate_limit(user_id, "team_suggestion")
    try:
        return {"suggestion": ss.suggest(_db(), user_id, challenge_id)}
    except cs.ChallengeError as e:
        raise _http(e)


@router.get("/challenges/{challenge_id}/suggestion")
def get_suggestion_status(challenge_id: str, user_id: str = Depends(get_current_user)):
    """noTeam | available | pending | onTeam | declined, and the team's name."""
    import suggestion_system as ss
    try:
        return ss.status_for(_db(), user_id, challenge_id)
    except cs.ChallengeError as e:
        raise _http(e)


@router.get("/teams/{team_id}/suggestions")
def get_team_suggestions(team_id: str, user_id: str = Depends(get_current_user)):
    import suggestion_system as ss
    try:
        rows = ss.list_pending(_db(), team_id, user_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"suggestions": rows, "count": len(rows)})


def _notify_added(db, suggester_id: str, team_id: str, challenge_id: str):
    """Push to the suggester, behind "Team updates" (declines are silent)."""
    import notification_prefs as prefs

    async def send():
        team = db.teams.find_one({"id": team_id}, {"name": 1}) or {}
        await prefs.push(db, suggester_id, "teamSuggestionAccepted", "Suggestion added",
                         f"Your challenge was added to {team.get('name') or 'your team'}!",
                         {"type": "team_suggestion_added", "teamId": team_id, "challengeId": challenge_id},
                         team_id=team_id)
    return send


@router.post("/teams/{team_id}/suggestions/{suggestion_id}/accept")
def accept_team_suggestion(
    team_id: str,
    suggestion_id: str,
    background: BackgroundTasks,
    changes: Optional[dict] = Body(None),
    user_id: str = Depends(get_current_user),
):
    """Add as is (no body), or "Edit & add" with title/description/category/points."""
    import suggestion_system as ss
    check_rate_limit(user_id, "team_challenge_manage")
    db = _db()
    try:
        doc, suggester_id = ss.accept(db, team_id, user_id, suggestion_id, changes)
    except cs.ChallengeError as e:
        raise _http(e)
    import team_feed
    team_feed.on_suggestion_accepted(db, team_id, user_id, suggester_id, doc)
    background.add_task(_notify_added(db, suggester_id, team_id, doc["id"]))
    background.add_task(_notify_team_new(db, team_id, user_id, [doc.get("title")], skip={suggester_id}))
    return _jsonable({"challenge": cs.public_challenge(doc, admin=True, attribution=cs.Attribution(db, user_id))})


@router.post("/teams/{team_id}/suggestions/{suggestion_id}/decline")
def decline_team_suggestion(team_id: str, suggestion_id: str, user_id: str = Depends(get_current_user)):
    import suggestion_system as ss
    check_rate_limit(user_id, "team_challenge_manage")
    try:
        ss.decline(_db(), team_id, user_id, suggestion_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return {"success": True}


# ======================== LIKES, TOP CHALLENGES, CREATOR ACTIVITY (M10) ========================

@router.post("/challenges/{challenge_id}/like")
def like_challenge(challenge_id: str, background: BackgroundTasks, user_id: str = Depends(get_current_user)):
    """Idempotent. Not on my own challenges (403); others' must be visible to me (404)."""
    import challenge_social as social
    check_rate_limit(user_id, "like")
    db = _db()
    try:
        state = social.like(db, user_id, challenge_id)
    except cs.ChallengeError as e:
        raise _http(e)
    liked = state.pop("_newLike", None)
    if liked:
        background.add_task(_notify_creator(db, "liked", liked["creatorId"], user_id, challenge_id, liked["title"]))
    return state


@router.delete("/challenges/{challenge_id}/like")
def unlike_challenge(challenge_id: str, user_id: str = Depends(get_current_user)):
    """Idempotent. A paid like point is taken back once (an adjustment)."""
    import challenge_social as social
    check_rate_limit(user_id, "like")
    try:
        return social.unlike(_db(), user_id, challenge_id)
    except cs.ChallengeError as e:
        raise _http(e)


@router.get("/challenges/top")
def get_top_challenges(limit: int = Query(20), user_id: str = Depends(get_current_user)):
    """User challenges by likes, then adds (hidden, blocked and banned creators left out)."""
    import challenge_social as social
    try:
        rows = social.top_challenges(_db(), user_id, limit=limit)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"challenges": rows, "count": len(rows)})


@router.get("/me/creator-activity")
def get_creator_activity(user_id: str = Depends(get_current_user)):
    """Today's (UTC) likes and adds of my challenges and the creator points earned, for an in-app notice."""
    import challenge_social as social
    return social.creator_activity_today(_db(), user_id)


# ======================== CHALLENGE SHARING (in the app, replaces task sharing) ========================

class ShareChallengePayload(BaseModel):
    recipientIds: list = Field(default_factory=list)
    team: bool = False
    message: Optional[str] = Field(None, max_length=500)    # the 140 limit is checked with a clear message


@router.post("/challenges/{challenge_id}/share")
def share_challenge(challenge_id: str, payload: ShareChallengePayload, background: BackgroundTasks,
                    user_id: str = Depends(get_current_user)):
    """To partners (friends who follow back, and teammates) and/or my team. Returns {"sent", "skipped": [{userId, reason}]}."""
    import challenge_sharing as sharing
    import notification_prefs as prefs
    check_rate_limit(user_id, "challenge_share")
    db = _db()
    try:
        result = sharing.share(db, user_id, challenge_id, recipient_ids=payload.recipientIds,
                               team=payload.team, message=payload.message)
    except cs.ChallengeError as e:
        raise _http(e)
    if result["recipientIds"]:
        background.add_task(prefs.push_many(
            db, result["recipientIds"], "challengeSharing", f"{result['senderName']} shared a challenge",
            result["title"], {"type": "challenge_shared"}))
    return {"sent": result["sent"], "skipped": result["skipped"]}


@router.get("/me/challenge-shares")
def get_challenge_inbox(user_id: str = Depends(get_current_user)):
    """Challenges shared with me that I haven't added or dismissed (newest first)."""
    import challenge_sharing as sharing
    return _jsonable(sharing.list_inbox(_db(), user_id))


@router.post("/me/challenge-shares/{share_id}/add")
def add_shared_challenge(share_id: str, background: BackgroundTasks, user_id: str = Depends(get_current_user)):
    """A server-side copy, like adding from the catalog (410 when it's no longer available)."""
    import challenge_sharing as sharing
    check_rate_limit(user_id, "challenge_add")
    db = _db()
    before = db.user_challenges.count_documents({"userId": user_id})
    try:
        instance = sharing.add(db, user_id, share_id)
    except cs.ChallengeError as e:
        raise _http(e)
    if db.user_challenges.count_documents({"userId": user_id}) > before:
        background.add_task(_notify_creator(db, "added", instance.get("sourceCreatorId"), user_id,
                                            instance.get("challengeId"), instance.get("title", "")))
    return _jsonable({"instance": cs.public_instance(db, instance)})


@router.post("/me/challenge-shares/{share_id}/dismiss")
def dismiss_shared_challenge(share_id: str, user_id: str = Depends(get_current_user)):
    import challenge_sharing as sharing
    try:
        sharing.dismiss(_db(), user_id, share_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return {"success": True}


# ======================== FRIEND CHALLENGES (2.1) ========================

def _fc_answer(db, doc, user_id: str):
    import friend_challenges as fc
    return fc.public(db, doc, user_id)


def _fc_push(db, background: BackgroundTasks, target: Optional[str], kind: str, title: str, body: str, doc):
    """One "Friend challenges" push (the friendChallenges switch decides)."""
    import notification_prefs as prefs
    if target:
        background.add_task(prefs.push_many(db, [target], "friendChallenges", title, body,
                                            {"type": kind, "friendChallengeId": doc["id"]}))


def _name(db, user_id: str) -> str:
    from challenge_sharing import _display_name
    return _display_name(db, user_id)


@router.get("/me/friend-partners")
def get_friend_partners(challengeId: Optional[str] = Query(None, max_length=64),
                        user_id: str = Depends(get_current_user)):
    """Who I can invite (friends + teammates); with challengeId, whether each can be invited now and why not."""
    import friend_challenges as fc
    try:
        return _jsonable(fc.partners_for(_db(), user_id, challengeId))
    except cs.ChallengeError as e:
        raise _http(e)


class FriendInvitePayload(BaseModel):
    challengeId: str = Field(..., max_length=64)
    partnerId: str = Field(..., max_length=128)
    message: Optional[str] = Field(None, max_length=500)    # the 140 limit is checked with a clear message


@router.post("/friend-challenges", status_code=201)
def invite_to_friend_challenge(payload: FriendInvitePayload, background: BackgroundTasks,
                               user_id: str = Depends(get_current_user)):
    import friend_challenges as fc
    check_rate_limit(user_id, "friend_invite")
    db = _db()
    try:
        doc = fc.invite(db, user_id, payload.challengeId, payload.partnerId, payload.message)
    except cs.ChallengeError as e:
        raise _http(e)
    _fc_push(db, background, doc["inviteeId"], "friend_challenge_invite",
             f"{_name(db, user_id)} invited you to a friend challenge", doc.get("title", ""), doc)
    return _jsonable({"friendChallenge": _fc_answer(db, doc, user_id)})


@router.get("/me/friend-challenges")
def get_my_friend_challenges(status: str = Query("open"), user_id: str = Depends(get_current_user)):
    """{"items": [...], "counts": {"invites", "toConfirm", "unseenCompleted"}}; status open|completed|all."""
    import friend_challenges as fc
    try:
        return _jsonable(fc.list_for(_db(), user_id, status))
    except cs.ChallengeError as e:
        raise _http(e)


@router.post("/friend-challenges/{fc_id}/accept")
def accept_friend_challenge(fc_id: str, background: BackgroundTasks, user_id: str = Depends(get_current_user)):
    import friend_challenges as fc
    check_rate_limit(user_id, "friend_challenge_action")
    db = _db()
    try:
        before = db.friend_challenges.find_one({"id": fc_id}, {"status": 1}) or {}
        doc = fc.accept(db, user_id, fc_id)
    except cs.ChallengeError as e:
        raise _http(e)
    if before.get("status") == fc.INVITED:
        _fc_push(db, background, doc["inviterId"], "friend_challenge_accepted",
                 f"{_name(db, user_id)} accepted your friend challenge", doc.get("title", ""), doc)
    instance = db.user_challenges.find_one({"id": (doc.get("instanceIds") or {}).get(user_id)})
    return _jsonable({"friendChallenge": _fc_answer(db, doc, user_id),
                      "instance": cs.public_instance(db, instance) if instance else None})


@router.post("/friend-challenges/{fc_id}/decline")
def decline_friend_challenge(fc_id: str, user_id: str = Depends(get_current_user)):
    import friend_challenges as fc
    check_rate_limit(user_id, "friend_challenge_action")
    db = _db()
    try:
        doc = fc.decline(db, user_id, fc_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"friendChallenge": _fc_answer(db, doc, user_id)})


@router.post("/friend-challenges/{fc_id}/cancel")
def cancel_friend_challenge(fc_id: str, user_id: str = Depends(get_current_user)):
    import friend_challenges as fc
    check_rate_limit(user_id, "friend_challenge_action")
    db = _db()
    try:
        doc = fc.cancel(db, user_id, fc_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"friendChallenge": _fc_answer(db, doc, user_id)})


class FriendCompletePayload(BaseModel):
    photoId: Optional[str] = Field(None, max_length=64)
    completionLocalDate: Optional[str] = None
    timezoneIdentifier: Optional[str] = None


class FriendConfirmPayload(BaseModel):
    timezoneIdentifier: Optional[str] = None


def _confirmed_answer(db, background: BackgroundTasks, user_id: str, doc, result, tz_id: Optional[str]):
    """The confirmer's celebration answer; the completer gets the streak, feed, badges and a push."""
    from habit_system import resolve_tz
    completer = result["completerId"]
    theirs, _ = result["theirs"]
    if theirs and completer:
        _completion_effects(db, background, completer, theirs,
                            resolve_tz((doc.get("completion") or {}).get("timezoneIdentifier")))
        points = int(theirs.get("pointsAwarded") or 0)
        _fc_push(db, background, completer, "friend_challenge_confirmed",
                 f"{_name(db, user_id)} confirmed {doc.get('title', '')} 🎉",
                 f"You earned {points} points" if points else "Done together again", doc)
    mine, entry = result["mine"]
    answer = _completion_answer(db, background, user_id, mine, entry, tz_id) if mine else {}
    return {**answer, "friendChallenge": _fc_answer(db, doc, user_id), "confirmed": True}


@router.post("/friend-challenges/{fc_id}/complete")
def complete_friend_challenge(fc_id: str, background: BackgroundTasks,
                              payload: Optional[FriendCompletePayload] = Body(None),
                              user_id: str = Depends(get_current_user)):
    """
    "We did it". Waits for the partner's confirmation; if the partner already
    completed it, this is the confirmation and the answer is the confirm answer.
    """
    import friend_challenges as fc
    from habit_system import resolve_tz
    check_rate_limit(user_id, "challenge_complete")
    payload = payload or FriendCompletePayload()
    tz_id = resolve_tz(payload.timezoneIdentifier)
    db = _db()
    try:
        doc, confirmation = fc.complete(db, user_id, fc_id, photo_id=payload.photoId,
                                        completion_local_date=payload.completionLocalDate, tz_id=tz_id)
    except cs.ChallengeError as e:
        raise _http(e)
    if confirmation:
        return _jsonable(_confirmed_answer(db, background, user_id, doc, confirmation, tz_id))
    _fc_push(db, background, fc._partner_of(doc, user_id), "friend_challenge_confirm_request",
             f"{_name(db, user_id)} completed {doc.get('title', '')}", "Confirm you did it together", doc)
    return _jsonable({"friendChallenge": _fc_answer(db, doc, user_id), "confirmed": False})


@router.post("/friend-challenges/{fc_id}/confirm")
def confirm_friend_challenge(fc_id: str, background: BackgroundTasks,
                             payload: Optional[FriendConfirmPayload] = Body(None),
                             user_id: str = Depends(get_current_user)):
    """Both instances complete; the answer is like /me/challenges/{id}/complete plus friendChallenge."""
    import friend_challenges as fc
    from habit_system import resolve_tz
    check_rate_limit(user_id, "challenge_complete")
    tz_id = resolve_tz((payload or FriendConfirmPayload()).timezoneIdentifier)
    db = _db()
    try:
        doc, result = fc.confirm(db, user_id, fc_id, tz_id=tz_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable(_confirmed_answer(db, background, user_id, doc, result, tz_id))


@router.post("/friend-challenges/{fc_id}/reject-completion")
def reject_friend_completion(fc_id: str, user_id: str = Depends(get_current_user)):
    """"Not yet": back to accepted, either partner can tap Complete again."""
    import friend_challenges as fc
    check_rate_limit(user_id, "friend_challenge_action")
    db = _db()
    try:
        doc = fc.reject_completion(db, user_id, fc_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return _jsonable({"friendChallenge": _fc_answer(db, doc, user_id)})


@router.post("/friend-challenges/{fc_id}/seen")
def mark_friend_challenge_seen(fc_id: str, user_id: str = Depends(get_current_user)):
    """The completer saw the one-time celebration."""
    import friend_challenges as fc
    try:
        fc.mark_seen(_db(), user_id, fc_id)
    except cs.ChallengeError as e:
        raise _http(e)
    return {"ok": True}


# ======================== NOTIFICATION SWITCHES (server side) ========================

@router.get("/me/notification-settings")
def get_notification_settings(user_id: str = Depends(get_current_user)):
    import notification_prefs as prefs
    return prefs.get(_db(), user_id)


@router.patch("/me/notification-settings")
def update_notification_settings(changes: dict = Body(...), user_id: str = Depends(get_current_user)):
    """{"teamCompletions": false, ...}: only the known switches, only true/false ("teamUpdates" sets both old ones)."""
    import notification_prefs as prefs
    try:
        return prefs.update(_db(), user_id, changes)
    except prefs.PrefsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)


# ======================== TEAM: FEED, ALUMNI, CHALLENGE OF THE WEEK, MUTE ========================

def _feed_http(e) -> HTTPException:
    return HTTPException(status_code=e.status_code, detail=e.detail)


@router.get("/teams/{team_id}/feed")
def get_team_feed(team_id: str, background: BackgroundTasks,
                  before: Optional[str] = Query(None, max_length=64),
                  limit: int = Query(20, ge=1, le=50),
                  user_id: str = Depends(get_current_user)):
    """Newest first; pass the last item's id as `before` for the next page (nextCursor)."""
    import team_feed
    db = _db()
    try:
        page = team_feed.list_feed(db, team_id, user_id, before=before, limit=limit)
    except team_feed.FeedError as e:
        raise _feed_http(e)
    if team_feed.weekly_summary_due(db, team_id):
        # Without a weekly job the summary still goes out, the first time someone opens the team.
        background.add_task(team_feed.send_weekly_summary, db, team_id)
    return _jsonable(page)


class ReactionPayload(BaseModel):
    emoji: Optional[str] = Field(None, max_length=8)


@router.put("/teams/{team_id}/feed/{item_id}/reaction")
def react_to_team_feed_item(team_id: str, item_id: str, payload: ReactionPayload,
                            user_id: str = Depends(get_current_user)):
    """{"emoji": "👏"} sets my reaction; the same one again or null takes it back."""
    import team_feed
    check_rate_limit(user_id, "team_react")
    try:
        return _jsonable({"item": team_feed.react(_db(), team_id, user_id, item_id, payload.emoji)})
    except team_feed.FeedError as e:
        raise _feed_http(e)


@router.get("/teams/{team_id}/alumni")
def get_team_alumni(team_id: str, user_id: str = Depends(get_current_user)):
    import team_system
    db = _db()
    if not db.team_members.find_one({"teamId": team_id, "userId": user_id}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Team not found")
    alumni = team_system.list_alumni(db, team_id, user_id)
    return _jsonable({"alumni": alumni, "count": len(alumni)})


class PinPayload(BaseModel):
    challengeId: Optional[str] = Field(None, max_length=64)


@router.put("/teams/{team_id}/challenge-of-the-week")
def pin_challenge_of_the_week(team_id: str, payload: PinPayload, user_id: str = Depends(get_current_user)):
    """{"challengeId": id} pins (replacing any other); {"challengeId": null} unpins. Admins only."""
    import team_feed
    check_rate_limit(user_id, "team_challenge_manage")
    db = _db()
    team = db.teams.find_one({"id": team_id}, {"pinnedChallengeId": 1}) or {}
    try:
        doc = cs.pin_team_challenge(db, team_id, user_id, payload.challengeId)
    except cs.ChallengeError as e:
        raise _http(e)
    if doc and team.get("pinnedChallengeId") != doc["id"]:
        team_feed.on_pinned(db, team_id, user_id, doc)
    return _jsonable({"challengeOfTheWeek": cs.challenge_of_the_week(db, team_id, user_id)})


class MutePayload(BaseModel):
    muted: bool


@router.put("/teams/{team_id}/mute")
def mute_team(team_id: str, payload: MutePayload, user_id: str = Depends(get_current_user)):
    """Mute this team: no team pushes from it, whatever the switches say."""
    import notification_prefs as prefs
    check_rate_limit(user_id, "team_mute")
    db = _db()
    if not db.team_members.find_one({"teamId": team_id, "userId": user_id}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Team not found")
    return {"muted": prefs.set_muted(db, user_id, team_id, payload.muted)}


# ======================== PHOTOS (2.1) ========================
# Friend challenge photos in Cloudflare R2 (EU). Off (503 photos_off) without the R2_* variables.

PHOTO_REPORT_REASONS = ("harassment", "spam", "inappropriate_content", "other")


PHOTO_FORM_OVERHEAD = 16 * 1024          # multipart headers and boundaries around the JPEG


@router.post("/photos", status_code=201)
async def upload_photo(request: Request, user_id: str = Depends(get_current_user)):
    """
    multipart field "photo": a JPEG of at most 2 MB. Stored resized (longest side
    1280 px) without any metadata (no location). Answer {photoId, width, height};
    send photoId with "We did it" within 24 hours or the photo is deleted.

    async only to refuse an oversized body from its Content-Length before it is
    read (a File(...) parameter would receive all of it first); the work runs
    in the threadpool like the plain-def routes.
    """
    import photos
    from starlette.concurrency import run_in_threadpool
    check_rate_limit(user_id, "photo_upload")
    try:
        length = int(request.headers.get("content-length", ""))
    except ValueError:
        raise HTTPException(status_code=411, detail="Content-Length is required")
    if length > photos.MAX_UPLOAD_BYTES + PHOTO_FORM_OVERHEAD:
        exc = HTTPException(status_code=413, detail="The photo is larger than 2 MB")
        exc.error_code = "too_large"
        raise exc
    form = await request.form(max_files=1, max_fields=1)
    try:
        upload = form.get("photo")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=422, detail='The multipart field "photo" is required')
        raw = await upload.read(photos.MAX_UPLOAD_BYTES + 1)
    finally:
        await form.close()
    try:
        return await run_in_threadpool(photos.upload, _db(), user_id, raw)
    except cs.ChallengeError as e:
        raise _http(e)


@router.get("/photos/{photo_id}")
def get_photo(photo_id: str, user_id: str = Depends(get_current_user)):
    """{url, expiresAt}: a signed link valid for 10 minutes. The owner and the partner only (404 otherwise)."""
    import photos
    check_rate_limit(user_id, "photo_view")
    try:
        return _jsonable(photos.view(_db(), user_id, photo_id))
    except cs.ChallengeError as e:
        raise _http(e)


class PhotoReportPayload(BaseModel):
    reason: str = Field(..., description="harassment, spam, inappropriate_content, other")


@router.post("/photos/{photo_id}/report")
def report_photo(photo_id: str, payload: PhotoReportPayload, background: BackgroundTasks,
                 user_id: str = Depends(get_current_user)):
    """
    The partner reports a photo: moderators get it on Telegram (24-hour link,
    Remove photo, Ban User) and the reporter stops seeing it. Reporting the
    same photo again is harmless and sends nothing new.
    """
    import photos
    if payload.reason not in PHOTO_REPORT_REASONS:
        raise HTTPException(status_code=422, detail=f"reason must be one of {list(PHOTO_REPORT_REASONS)}")
    check_rate_limit(user_id, "report")
    try:
        result = photos.report(_db(), user_id, photo_id, payload.reason)
    except cs.ChallengeError as e:
        raise _http(e)
    if result["new"]:
        from telegram_notifications import send_photo_report_notification
        background.add_task(send_photo_report_notification, result["reportId"], user_id, result["ownerId"],
                            photo_id, payload.reason, result["moderationUrl"])
    return {"ok": True, "reportId": result["reportId"]}


# ======================== WEEKLY TEAM SUMMARY (scheduled caller) ========================

CRON_SECRET_MIN_LENGTH = 32


def _cron_secret() -> str:
    """CRON_SECRET from the environment; shorter than 32 characters counts as unset."""
    import os
    secret = os.getenv("CRON_SECRET", "")
    return secret if len(secret) >= CRON_SECRET_MIN_LENGTH else ""


@router.post("/internal/weekly-team-summaries", status_code=202)
def run_weekly_team_summaries(background: BackgroundTasks,
                              x_cron_secret: Optional[str] = Header(default=None)):
    """
    For a scheduled caller (e.g. a GitHub Actions schedule) when there is no
    Render cron job. Off (404) unless CRON_SECRET is set; the caller sends it as
    X-Cron-Secret. Sends last week's summary once per team and week, like
    scripts/send_weekly_team_summaries.py --confirm; calling it again is harmless.
    """
    import hmac
    import team_feed
    secret = _cron_secret()
    if not secret:
        raise HTTPException(status_code=404, detail="Not found")
    if not x_cron_secret or not hmac.compare_digest(x_cron_secret.encode(), secret.encode()):
        raise HTTPException(status_code=403, detail="Forbidden")
    db = _db()
    week, _, _ = team_feed.last_week(datetime.utcnow())
    background.add_task(team_feed.send_all_weekly_summaries, db)
    return {"started": True, "week": week}

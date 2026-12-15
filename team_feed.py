"""
Team activity feed (Team tab), one-tap reactions and the weekly team summary.

Items are written when something happens, for the actor's team at that moment:
  challenge_completed   a member completed a team, catalog or someone else's
                        community challenge (their own private challenges are
                        never shown: the title may be personal)
  team_challenge_added  new team challenge(s) (one item for a bulk import)
  suggestion_accepted   a member's suggestion was added to the team
  badge_unlocked        a member unlocked a badge
  challenge_pinned      an admin made a challenge the challenge of the week

Reading (members only, newest first, pages of PAGE_SIZE with a `before` cursor):
  - items by or about people blocked either way, or banned, are left out;
  - a member who hides their stats (privacy showStats: false) is shown
    without points;
  - names are read live, so a renamed member shows the new name.

Reactions: one per person per item, from REACTIONS; the same one again or
null takes it back. Only members, only on items they can see.

Collections:
  team_feed             id, teamId, type, actorId, createdAt, data {...}
  team_feed_reactions   itemId, teamId, userId, emoji, createdAt
  team_weekly_summaries teamId, week ("2026-W50"), sentAt   (one per team and week)

Account deletion removes the person's items and reactions; a deleted team
takes its feed with it. Writing never fails the request that caused it.
"""

import uuid
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional

PAGE_SIZE = 20
PAGE_MAX = 50
REACTIONS = ("👏", "🎉", "💪", "❤️")
TYPES = ("challenge_completed", "team_challenge_added", "suggestion_accepted", "badge_unlocked",
         "challenge_pinned")
COMPLETION_PUSH_THROTTLE = 3600       # "a teammate completed a challenge": at most one an hour per person and team


class FeedError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def ensure_indexes(db) -> None:
    db.team_feed.create_index([("id", 1)], unique=True, name="feed_id_unique")
    db.team_feed.create_index([("teamId", 1), ("createdAt", -1), ("id", -1)], name="feed_team_time")
    db.team_feed.create_index([("actorId", 1)], name="feed_actor")
    db.team_feed.create_index([("teamId", 1), ("type", 1), ("createdAt", 1)], name="feed_team_type_time")
    db.team_feed_reactions.create_index([("itemId", 1), ("userId", 1)], unique=True, name="reaction_unique")
    db.team_feed_reactions.create_index([("userId", 1)], name="reaction_user")
    db.team_feed_reactions.create_index([("teamId", 1)], name="reaction_team")
    db.team_weekly_summaries.create_index([("teamId", 1), ("week", 1)], unique=True, name="summary_team_week")


# ======================== WRITING ========================

def _team_of(db, user_id: str) -> Optional[str]:
    membership = db.team_members.find_one({"userId": user_id}, {"teamId": 1})
    return membership["teamId"] if membership else None


def record(db, team_id: Optional[str], kind: str, actor_id: str, data: Optional[Dict] = None,
           now: Optional[datetime] = None) -> Optional[Dict]:
    """Adds an item; never raises (a feed problem must not fail a completion)."""
    if not team_id or kind not in TYPES:
        return None
    try:
        doc = {"id": str(uuid.uuid4()), "teamId": team_id, "type": kind, "actorId": actor_id,
               "createdAt": now or datetime.utcnow(), "data": data or {}}
        db.team_feed.insert_one(doc)
        return doc
    except Exception as error:
        print(f"⚠️ Team feed write failed: {type(error).__name__}")
        return None


def completion_is_shown(instance: Dict) -> bool:
    """Team and catalog challenges, and other people's community challenges; never my own."""
    scope = instance.get("sourceScope")
    if scope in ("team", "global"):
        return True
    return scope == "user" and instance.get("sourceCreatorId") not in (None, instance.get("userId"))


def on_completion(db, user_id: str, instance: Dict, now: Optional[datetime] = None) -> Optional[Dict]:
    if not completion_is_shown(instance):
        return None
    return record(db, _team_of(db, user_id), "challenge_completed", user_id, {
        "challengeId": instance.get("challengeId"), "instanceId": instance.get("id"),
        "title": instance.get("title", ""), "category": instance.get("category"),
        "points": int(instance.get("pointsAwarded") or instance.get("points") or 0),
    }, now)


def on_badges(db, user_id: str, badges: Iterable[Dict], now: Optional[datetime] = None) -> None:
    team_id = _team_of(db, user_id)
    for badge in badges or []:
        record(db, team_id, "badge_unlocked", user_id, {
            "badgeId": badge.get("id"), "badgeName": badge.get("name"), "icon": badge.get("icon"),
            "rarity": badge.get("rarity")}, now)


def on_team_challenges(db, team_id: str, actor_id: str, challenges: List[Dict],
                       now: Optional[datetime] = None) -> None:
    challenges = [c for c in challenges if c]
    if not challenges:
        return
    record(db, team_id, "team_challenge_added", actor_id, {
        "challengeId": challenges[0].get("id"), "title": challenges[0].get("title", ""),
        "count": len(challenges)}, now)


def on_suggestion_accepted(db, team_id: str, actor_id: str, suggester_id: str, challenge: Dict,
                           now: Optional[datetime] = None) -> None:
    record(db, team_id, "suggestion_accepted", actor_id, {
        "suggesterId": suggester_id, "challengeId": challenge.get("id"), "title": challenge.get("title", "")}, now)


def on_pinned(db, team_id: str, actor_id: str, challenge: Dict, now: Optional[datetime] = None) -> None:
    record(db, team_id, "challenge_pinned", actor_id, {
        "challengeId": challenge.get("id"), "title": challenge.get("title", "")}, now)


# ======================== READING ========================

def _require_member(db, team_id: str, user_id: str) -> None:
    if not db.team_members.find_one({"teamId": team_id, "userId": user_id}, {"_id": 1}):
        raise FeedError(404, "Team not found")       # same as a missing team: ids can't be probed


class Audience:
    """Who the viewer must not see (blocks both ways, bans), names and stats privacy, cached."""

    def __init__(self, db, viewer_id: str):
        from block_system import get_all_blocked_ids
        self.db = db
        self.viewer_id = viewer_id
        self.blocked = set(get_all_blocked_ids(db, viewer_id))
        self._banned: Dict[str, bool] = {}
        self._names: Dict[str, str] = {}
        self._stats: Dict[str, bool] = {}

    def hidden(self, user_id: Optional[str]) -> bool:
        if not user_id or user_id == self.viewer_id:
            return False
        if user_id in self.blocked:
            return True
        if user_id not in self._banned:
            user = self.db.users.find_one({"userId": user_id}, {"isBanned": 1}) or {}
            self._banned[user_id] = bool(user.get("isBanned"))
        return self._banned[user_id]

    def name(self, user_id: Optional[str]) -> str:
        if not user_id:
            return "Someone"
        if user_id not in self._names:
            profile = self.db.user_profiles.find_one({"userId": user_id}, {"displayName": 1}) or {}
            self._names[user_id] = (profile.get("displayName") or "").strip() or "Anonymous"
        return self._names[user_id]

    def shows_stats(self, user_id: Optional[str]) -> bool:
        if not user_id or user_id == self.viewer_id:
            return True
        if user_id not in self._stats:
            privacy = self.db.user_privacy.find_one({"userId": user_id}, {"showStats": 1}) or {}
            self._stats[user_id] = bool(privacy.get("showStats", True))
        return self._stats[user_id]


def _people(item: Dict) -> List[str]:
    return [p for p in (item.get("actorId"), (item.get("data") or {}).get("suggesterId")) if p]


def _reactions(db, item_ids: List[str], viewer_id: str, audience: Audience) -> Dict[str, Dict]:
    out: Dict[str, Dict] = {i: {"counts": {}, "mine": None} for i in item_ids}
    for r in db.team_feed_reactions.find({"itemId": {"$in": item_ids}}):
        if audience.hidden(r["userId"]):
            continue
        entry = out[r["itemId"]]
        entry["counts"][r["emoji"]] = entry["counts"].get(r["emoji"], 0) + 1
        if r["userId"] == viewer_id:
            entry["mine"] = r["emoji"]
    return out


def public_item(item: Dict, audience: Audience, reactions: Dict) -> Dict:
    data = dict(item.get("data") or {})
    actor = item.get("actorId")
    if "points" in data and not audience.shows_stats(actor):
        data["points"] = None
    out = {
        "id": item["id"], "type": item["type"], "createdAt": item["createdAt"],
        "actorId": actor, "actorName": audience.name(actor),
        "isMine": actor == audience.viewer_id,
        "challengeId": data.get("challengeId"), "title": data.get("title"),
        "points": data.get("points"), "count": data.get("count"),
        "badgeId": data.get("badgeId"), "badgeName": data.get("badgeName"), "badgeIcon": data.get("icon"),
        "reactions": [{"emoji": e, "count": reactions["counts"][e]} for e in REACTIONS if reactions["counts"].get(e)],
        "myReaction": reactions["mine"],
        "suggesterId": None, "suggesterName": None,
    }
    if data.get("suggesterId"):
        out["suggesterId"] = data["suggesterId"]
        out["suggesterName"] = audience.name(data["suggesterId"])
    return out


def list_feed(db, team_id: str, viewer_id: str, *, before: Optional[str] = None,
              limit: int = PAGE_SIZE) -> Dict:
    """{"items": [...], "nextCursor": id or None}. `before` is the last item id of the previous page."""
    _require_member(db, team_id, viewer_id)
    limit = max(1, min(int(limit or PAGE_SIZE), PAGE_MAX))
    query: Dict = {"teamId": team_id}
    if before:
        anchor = db.team_feed.find_one({"id": before, "teamId": team_id}, {"createdAt": 1, "id": 1})
        if not anchor:
            raise FeedError(422, "Unknown cursor")
        query["$or"] = [{"createdAt": {"$lt": anchor["createdAt"]}},
                        {"createdAt": anchor["createdAt"], "id": {"$lt": anchor["id"]}}]
    audience = Audience(db, viewer_id)
    items: List[Dict] = []
    more = False
    # Hidden items are skipped, so keep reading until the page is full.
    for item in db.team_feed.find(query).sort([("createdAt", -1), ("id", -1)]):
        if any(audience.hidden(p) for p in _people(item)):
            continue
        if len(items) == limit:
            more = True
            break
        items.append(item)
    reactions = _reactions(db, [i["id"] for i in items], viewer_id, audience)
    return {"items": [public_item(i, audience, reactions[i["id"]]) for i in items],
            "nextCursor": items[-1]["id"] if more and items else None}


def react(db, team_id: str, viewer_id: str, item_id: str, emoji: Optional[str]) -> Dict:
    """Set (or with None / the same emoji, take back) my reaction. Returns the item as I see it."""
    from pymongo.errors import DuplicateKeyError
    _require_member(db, team_id, viewer_id)
    item = db.team_feed.find_one({"id": item_id, "teamId": team_id})
    audience = Audience(db, viewer_id)
    if not item or any(audience.hidden(p) for p in _people(item)):
        raise FeedError(404, "Not found")
    if emoji is not None and emoji not in REACTIONS:
        raise FeedError(422, "Unknown reaction")
    key = {"itemId": item_id, "userId": viewer_id}
    current = db.team_feed_reactions.find_one(key)
    if emoji is None or (current and current.get("emoji") == emoji):
        db.team_feed_reactions.delete_one(key)
    else:
        try:
            db.team_feed_reactions.update_one(
                key, {"$set": {"emoji": emoji, "teamId": team_id, "createdAt": datetime.utcnow()}}, upsert=True)
        except DuplicateKeyError:          # two taps at once: the other one won
            pass
    reactions = _reactions(db, [item_id], viewer_id, audience)
    return public_item(item, audience, reactions[item_id])


# ======================== CLEANUP ========================

def delete_team(db, team_id: str) -> None:
    db.team_feed.delete_many({"teamId": team_id})
    db.team_feed_reactions.delete_many({"teamId": team_id})
    db.team_weekly_summaries.delete_many({"teamId": team_id})


def delete_user(db, user_id: str) -> None:
    ids = [d["id"] for d in db.team_feed.find(
        {"$or": [{"actorId": user_id}, {"data.suggesterId": user_id}]}, {"id": 1})]
    if ids:
        db.team_feed.delete_many({"id": {"$in": ids}})
        db.team_feed_reactions.delete_many({"itemId": {"$in": ids}})
    db.team_feed_reactions.delete_many({"userId": user_id})


# ======================== PUSHES ========================

def completion_push(db, team_id: Optional[str], actor_id: str, title: str):
    """An async callable: "a teammate completed a challenge" to the others (switch, mute, blocks, throttle)."""
    import notification_prefs as prefs
    from block_system import get_all_blocked_ids

    async def send():
        if not team_id:
            return
        blocked = set(get_all_blocked_ids(db, actor_id))
        profile = db.user_profiles.find_one({"userId": actor_id}, {"displayName": 1}) or {}
        name = (profile.get("displayName") or "").strip() or "A teammate"
        for m in db.team_members.find({"teamId": team_id}, {"userId": 1}):
            target = m["userId"]
            if target == actor_id or target in blocked:
                continue
            await prefs.push(db, target, "teamCompletions", f"{name} completed a challenge 🎉", title,
                             {"type": "team_activity", "teamId": team_id},
                             throttle_key=f"teamdone:{team_id}:{target}",
                             throttle_seconds=COMPLETION_PUSH_THROTTLE, team_id=team_id)
    return send


# ======================== WEEKLY SUMMARY ========================

def last_week(now: datetime):
    """(label, start, end) of the last full ISO week (Monday 00:00 UTC to Monday 00:00 UTC)."""
    this_monday = datetime(now.year, now.month, now.day) - timedelta(days=now.weekday())
    start = this_monday - timedelta(days=7)
    year, week, _ = start.isocalendar()
    return f"{year}-W{week:02d}", start, this_monday


def summary_for(db, team_id: str, start: datetime, end: datetime) -> Optional[Dict]:
    window = {"teamId": team_id, "createdAt": {"$gte": start, "$lt": end}}
    completions = list(db.team_feed.find({**window, "type": "challenge_completed"}))
    added = sum(int((d.get("data") or {}).get("count") or 1)
                for d in db.team_feed.find({**window, "type": "team_challenge_added"}))
    if not completions and not added:
        return None
    return {"completed": len(completions),
            "points": sum(int((d.get("data") or {}).get("points") or 0) for d in completions),
            "people": len({d["actorId"] for d in completions}),
            "newChallenges": added}


def summary_text(team_name: str, s: Dict) -> str:
    parts = []
    if s["completed"]:
        who = "1 person" if s["people"] == 1 else f"{s['people']} people"
        challenges = "1 challenge" if s["completed"] == 1 else f"{s['completed']} challenges"
        parts.append(f"{who} completed {challenges} ({s['points']} points)")
    if s["newChallenges"]:
        parts.append("1 new team challenge" if s["newChallenges"] == 1
                     else f"{s['newChallenges']} new team challenges")
    return f"{team_name} last week: " + ", ".join(parts) + "."


def _claim_week(db, team_id: str, week: str, now: datetime) -> bool:
    """True once per team and week (the unique index decides when two run at once)."""
    from pymongo.errors import DuplicateKeyError
    try:
        db.team_weekly_summaries.insert_one({"teamId": team_id, "week": week, "sentAt": now})
        return True
    except DuplicateKeyError:
        return False


def weekly_summary_due(db, team_id: str, now: Optional[datetime] = None) -> bool:
    week, _, _ = last_week(now or datetime.utcnow())
    return not db.team_weekly_summaries.find_one({"teamId": team_id, "week": week}, {"_id": 1})


async def send_weekly_summary(db, team_id: str, now: Optional[datetime] = None) -> bool:
    """Last week's summary for one team, once, and only if something happened. Never raises."""
    import notification_prefs as prefs
    try:
        moment = now or datetime.utcnow()
        week, start, end = last_week(moment)
        if not weekly_summary_due(db, team_id, moment):
            return False
        team = db.teams.find_one({"id": team_id}, {"name": 1})
        if not team or not _claim_week(db, team_id, week, moment):
            return False
        summary = summary_for(db, team_id, start, end)
        if summary is None:
            return False
        body = summary_text(team.get("name") or "Your team", summary)
        for m in db.team_members.find({"teamId": team_id}, {"userId": 1}):
            await prefs.push(db, m["userId"], "teamWeeklySummary", "Your team's week", body,
                             {"type": "team_weekly_summary", "teamId": team_id}, team_id=team_id)
        return True
    except Exception as error:
        print(f"⚠️ Weekly team summary failed: {type(error).__name__}")
        return False


async def send_all_weekly_summaries(db, now: Optional[datetime] = None) -> int:
    """For the weekly job (scripts/send_weekly_team_summaries.py). Returns how many teams got one."""
    sent = 0
    for team in db.teams.find({}, {"id": 1}):
        if await send_weekly_summary(db, team["id"], now):
            sent += 1
    return sent

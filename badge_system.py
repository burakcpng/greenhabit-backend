"""
badge_system.py — v2 achievements ("badges"). They replace the 19 old ones.

43 badges, none gives points:
  points_25 … points_1000      point milestones (points from the ledger)
  cat_<category>_<tier>         9 categories × bronze/silver/gold at 1/5/15 completed challenges
  specials                      first challenge, first photo, 7/30-day streak, joined a team,
                                first team challenge, a suggestion accepted, 10 likes on one of
                                my challenges, 3 challenges in one day, first friend challenge (2.1)

Storage: user_badges {userId, badgeId, unlockedAt (UTC)}, unique per user and
badge. Once unlocked a badge stays (leaving the team or losing likes keeps it).
Progress is computed from the data each time (current / target).

`check` runs after a challenge or task completion, a like (for the creator), an
accepted suggestion (for the suggester) and a team join; listing badges runs it
too, so a missed trigger catches up. The app holds titles, icons and rarity; the
server sends ids, progress and unlock dates.
"""

from collections import Counter
from datetime import datetime
from typing import Dict, List, Optional

POINT_MILESTONES = [25, 50, 100, 200, 500, 1000]
CATEGORIES = ["physical", "night_nature_camping", "travel_culture", "social_home", "food_cooking",
              "fun_games_performance", "calm_mental", "friends", "other"]
TIERS = [("bronze", 1), ("silver", 5), ("gold", 15)]
SPECIALS = [
    ("first_challenge", 1), ("first_photo", 1), ("streak_7", 7), ("streak_30", 30), ("joined_team", 1),
    ("first_team_challenge", 1), ("suggestion_accepted", 1), ("likes_10", 10), ("three_in_a_day", 3),
    ("first_friend_challenge", 1),
]

# (id, target) in display order: milestones, categories, specials.
BADGES: List[tuple] = (
    [(f"points_{p}", p) for p in POINT_MILESTONES]
    + [(f"cat_{c}_{tier}", n) for c in CATEGORIES for tier, n in TIERS]
    + SPECIALS
)
BADGE_IDS = [badge_id for badge_id, _ in BADGES]


def ensure_badge_indexes(db) -> None:
    db.user_badges.create_index([("userId", 1), ("badgeId", 1)], unique=True, name="user_badge_unique")


def _now(now: Optional[datetime] = None) -> datetime:
    return (now or datetime.utcnow()).replace(microsecond=0)


def progress(db, user_id: str) -> Dict[str, int]:
    """badgeId -> current value (not capped)."""
    import points_ledger

    points = points_ledger.total_points(db, user_id)
    completed = list(db.user_challenges.find(
        {"userId": user_id, "status": "completed"},
        {"category": 1, "photoRef": 1, "sourceScope": 1, "completionLocalDate": 1, "friendChallengeId": 1}))
    by_category = Counter(c.get("category") for c in completed)
    per_day = Counter(c.get("completionLocalDate") for c in completed if c.get("completionLocalDate"))
    profile = db.user_profiles.find_one({"userId": user_id}, {"currentStreak": 1, "longestStreak": 1}) or {}
    streak = max(int(profile.get("currentStreak") or 0), int(profile.get("longestStreak") or 0))
    top_liked = db.challenges.find_one({"scope": "user", "creatorId": user_id, "likeCount": {"$gt": 0}},
                                       {"likeCount": 1}, sort=[("likeCount", -1)]) or {}

    values: Dict[str, int] = {f"points_{p}": points for p in POINT_MILESTONES}
    for category in CATEGORIES:
        for tier, _ in TIERS:
            values[f"cat_{category}_{tier}"] = by_category.get(category, 0)
    values.update({
        "first_challenge": len(completed),
        "first_photo": sum(1 for c in completed if c.get("photoRef")),
        "streak_7": streak,
        "streak_30": streak,
        "joined_team": db.team_members.count_documents({"userId": user_id}, limit=1),
        "first_team_challenge": sum(1 for c in completed if c.get("sourceScope") == "team"),
        "suggestion_accepted": db.team_challenge_suggestions.count_documents(
            {"suggesterId": user_id, "status": "accepted"}, limit=1),
        "likes_10": max(0, int(top_liked.get("likeCount") or 0)),
        "three_in_a_day": max(per_day.values(), default=0),
        # 2.1: a confirmed friend challenge (the instance remembers its friendChallengeId)
        "first_friend_challenge": sum(1 for c in completed if c.get("friendChallengeId")),
    })
    return values


def unlocked_map(db, user_id: str) -> Dict[str, datetime]:
    return {d["badgeId"]: d["unlockedAt"] for d in db.user_badges.find({"userId": user_id})
            if d.get("badgeId") in BADGE_IDS}


def check(db, user_id: str, now: Optional[datetime] = None) -> List[Dict]:
    """Unlocks what is reached and returns the new ones [{id, unlockedAt}] in display order."""
    from pymongo.errors import DuplicateKeyError

    if not user_id:
        return []
    values = progress(db, user_id)
    have = unlocked_map(db, user_id)
    moment = _now(now)
    new = []
    for badge_id, target in BADGES:
        if badge_id in have or values.get(badge_id, 0) < target:
            continue
        try:
            db.user_badges.insert_one({"userId": user_id, "badgeId": badge_id, "unlockedAt": moment})
        except DuplicateKeyError:          # a concurrent check got there first
            continue
        new.append({"id": badge_id, "unlockedAt": moment})
    if new:                                # the team feed shows it (names are the app's)
        import team_feed
        team_feed.on_badges(db, user_id, new, moment)
    return new


def safe_check(db, user_id: str, now: Optional[datetime] = None) -> List[Dict]:
    """For triggers on other actions (like, accept, join): a failure never breaks them."""
    try:
        return check(db, user_id, now)
    except Exception as e:                 # noqa: BLE001 — badges are a side effect
        print(f"⚠️ Badge check failed for {user_id}: {e}")
        return []


def list_badges(db, user_id: str, now: Optional[datetime] = None) -> Dict:
    """Every badge with progress; runs the check first (catch-up)."""
    new = check(db, user_id, now)
    values = progress(db, user_id)
    have = unlocked_map(db, user_id)
    badges = [{
        "id": badge_id,
        "target": target,
        "current": min(values.get(badge_id, 0), target),
        "unlocked": badge_id in have,
        "unlockedAt": have.get(badge_id),
    } for badge_id, target in BADGES]
    return {"badges": badges, "unlockedCount": len(have), "total": len(BADGES), "newBadges": new}


def public_unlocked(db, user_id: str) -> List[Dict]:
    """For profiles: the unlocked ones only, newest first."""
    have = unlocked_map(db, user_id)
    return [{"id": badge_id, "unlockedAt": moment}
            for badge_id, moment in sorted(have.items(), key=lambda item: item[1], reverse=True)]


def streak_milestone(streak_info: Optional[Dict]) -> Optional[int]:
    """7 or 30 when this completion took the streak there (not for a second completion that day)."""
    if not streak_info or streak_info.get("isDuplicate"):
        return None
    current = int(streak_info.get("currentStreak") or 0)
    return current if current in (7, 30) else None


def delete_user_badges(db, user_id: str) -> int:
    return db.user_badges.delete_many({"userId": user_id}).deleted_count

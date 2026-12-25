"""
2.1: "Suggested for you" on Home, chosen per user and local day.

GET /api/challenges/suggestions?daily=1&tz=<IANA> (new apps only; without `daily` the
endpoint stays the old random pick, so older apps calling limit=3 are unchanged):

  - 4 challenges: 3 from the user's interests, 1 from a category outside them. When
    one side runs short, the other fills up.
  - Friend challenges only when the app supports them and the user has at least one
    friend (mutual follow).
  - Never one already on the user's list (any status) or a hidden one.
  - The same set for the whole local day (the user's time zone, not UTC). A new set on
    `refresh=1` (pull-to-refresh: it prefers challenges not in the last set), when the
    interests change, or when the friend rule changes. A suggestion the user adds is
    not replaced that day: the set only shrinks.

One small document per user in `daily_suggestions`, overwritten each new day.
"""
import random
from datetime import datetime
from typing import Dict, List, Optional

import challenge_system as cs
import friendship
from habit_system import resolve_tz, today_for

DAILY_LIMIT = 4


def ensure_indexes(db) -> None:
    db.daily_suggestions.create_index([("userId", 1)], unique=True)


def user_interests(db, user_id: str) -> List[str]:
    """Saved interests that are real categories; none saved (or none valid): every pickable one."""
    prefs = db.preferences.find_one({"userId": user_id}, {"interests": 1}) or {}
    saved = [key for key in (prefs.get("interests") or []) if key in cs.CATEGORY_KEYS]
    return list(dict.fromkeys(saved)) or sorted(cs.USER_CATEGORY_KEYS)


def _candidates(db, user_id: str, include_friend: bool) -> Dict[str, Dict]:
    """Catalog and my team's challenges I could add, by id (hidden and added ones left out)."""
    team_id = cs.user_team_id(db, user_id)
    query: Dict = {"hidden": {"$ne": True}, "$or": [{"scope": "global"}]}
    if team_id:
        query["$or"].append({"scope": "team", "teamId": team_id})
    if not include_friend:
        query["requiresFriend"] = {"$ne": True}
    added = {d["challengeId"] for d in db.user_challenges.find({"userId": user_id}, {"challengeId": 1})}
    return {d["id"]: d for d in db.challenges.find(query) if d["id"] not in added}


def _sample(pool: List[Dict], k: int, avoid: set, rng) -> List[Dict]:
    """k from the pool, preferring ones not in `avoid` (the previous set, on refresh)."""
    fresh = [d for d in pool if d["id"] not in avoid]
    stale = [d for d in pool if d["id"] in avoid]
    picked = rng.sample(fresh, k=min(k, len(fresh)))
    if len(picked) < k:
        picked += rng.sample(stale, k=min(k - len(picked), len(stale)))
    return picked


def pick(candidates: Dict[str, Dict], interests: List[str], limit: int, *, avoid=frozenset(), rng=None) -> List[Dict]:
    """limit-1 from the interests and 1 from elsewhere (3 + 1); either side fills the other's gap."""
    rng = rng or random
    avoid = set(avoid)
    wanted = set(interests)
    inside = [d for d in candidates.values() if d.get("category") in wanted]
    outside = [d for d in candidates.values() if d.get("category") not in wanted]
    chosen = _sample(inside, limit - 1 if limit > 1 else 1, avoid, rng)
    chosen += _sample(outside, limit - len(chosen), avoid, rng)
    if len(chosen) < limit:                                     # few outside: more from the interests
        taken = {d["id"] for d in chosen}
        chosen += _sample([d for d in inside if d["id"] not in taken], limit - len(chosen), avoid, rng)
    return chosen


def daily_suggestions(db, user_id: str, *, tz_id: Optional[str], refresh: bool = False,
                      friend_features: bool = True, limit: int = DAILY_LIMIT, rng=None,
                      now: Optional[datetime] = None) -> List[Dict]:
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= cs.SUGGESTION_MAX:
        raise cs.ChallengeError(422, f"'limit' must be 1-{cs.SUGGESTION_MAX}")
    tz = resolve_tz(tz_id)
    local_date = today_for(tz).isoformat()
    interests = user_interests(db, user_id)
    has_friend = bool(friend_features) and bool(friendship.friend_ids(db, user_id))
    signature = ",".join(sorted(interests)) + ("|friends" if has_friend else "") + f"|{limit}"
    candidates = _candidates(db, user_id, include_friend=has_friend)

    saved = db.daily_suggestions.find_one({"userId": user_id}) or {}
    same_set = saved.get("localDate") == local_date and saved.get("signature") == signature
    if same_set and not refresh:
        chosen = [candidates[i] for i in saved.get("challengeIds", []) if i in candidates]
    else:
        avoid = set(saved.get("challengeIds", [])) if refresh else set()
        chosen = pick(candidates, interests, limit, avoid=avoid, rng=rng)
        db.daily_suggestions.update_one(
            {"userId": user_id},
            {"$set": {"localDate": local_date, "timeZone": tz or "UTC", "signature": signature,
                      "challengeIds": [d["id"] for d in chosen], "createdAt": now or datetime.utcnow()}},
            upsert=True)
    attribution = cs.Attribution(db, user_id)
    return [cs.public_challenge(d, attribution=attribution) for d in chosen]

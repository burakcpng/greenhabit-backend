"""
friendship.py — the one friendship model of 2.1 (docs/plan-2.1.md in the iOS repo).

  follow     one-way, as before (collection `follows`)
  friend     we follow each other (mutual follow)
  teammate   we are in the same team (one team per user)
  partner    a friend or a teammate: who I can share a challenge with and,
             from PR 4, invite to a friend challenge

Never a partner: myself, anyone in a block with me (either way), a banned or
deleted account. No data migration: friends are derived from `follows`.

`overview` feeds the app's Friends screen in one request:
  friends     partners, with relations ["mutual"] / ["team"] / ["mutual", "team"]
  followsYou  people who follow me whom I don't follow back (not teammates): "Follow back"
  youFollow   people I follow who don't follow me back (not teammates): waiting
"""

from typing import Dict, Iterable, List, Optional, Set

RELATION_MUTUAL = "mutual"
RELATION_TEAM = "team"
LIST_LIMIT = 500             # per list; far above any real friend count


def unavailable_ids(db, user_id: str, candidates: Iterable[str]) -> Set[str]:
    """Candidates that must never show up for user_id: blocked either way, banned, deleted."""
    from block_system import get_all_blocked_ids
    ids = set(candidates) - {user_id}
    if not ids:
        return set()
    hidden = ids & set(get_all_blocked_ids(db, user_id))
    live = {u["userId"]: bool(u.get("isBanned"))
            for u in db.users.find({"userId": {"$in": list(ids)}}, {"userId": 1, "isBanned": 1})}
    hidden |= {uid for uid in ids if uid not in live or live[uid]}
    return hidden


def _relations(db, user_id: str) -> Dict[str, Set[str]]:
    following = {d["followedId"] for d in db.follows.find({"followerId": user_id}, {"followedId": 1})}
    followers = {d["followerId"] for d in db.follows.find({"followedId": user_id}, {"followerId": 1})}
    team: Set[str] = set()
    membership = db.team_members.find_one({"userId": user_id}, {"teamId": 1})
    if membership:
        team = {m["userId"] for m in db.team_members.find({"teamId": membership["teamId"]}, {"userId": 1})}
    everyone = following | followers | team
    hidden = unavailable_ids(db, user_id, everyone) | {user_id}
    return {"following": following - hidden, "followers": followers - hidden, "team": team - hidden}


def friend_ids(db, user_id: str) -> Set[str]:
    rel = _relations(db, user_id)
    return rel["following"] & rel["followers"]


def partner_ids(db, user_id: str) -> Set[str]:
    rel = _relations(db, user_id)
    return (rel["following"] & rel["followers"]) | rel["team"]


def is_partner(db, user_id: str, other_id: Optional[str]) -> bool:
    return bool(other_id) and other_id in partner_ids(db, user_id)


def _people(db, ids: Iterable[str]) -> Dict[str, Dict]:
    """Public facts for the rows: name, points, current streak."""
    from points_ledger import totals_by_user
    from rewards_system import calculate_streak
    ids = list(ids)
    if not ids:
        return {}
    names = {p["userId"]: p.get("displayName")
             for p in db.user_profiles.find({"userId": {"$in": ids}}, {"userId": 1, "displayName": 1})}
    points = totals_by_user(db, ids)
    return {uid: {"userId": uid,
                  "displayName": names.get(uid) or "Anonymous",
                  "points": int(points.get(uid, 0)),
                  "streak": int(calculate_streak(db, uid).get("currentStreak", 0))}
            for uid in ids}


def _sorted(rows: List[Dict]) -> List[Dict]:
    return sorted(rows, key=lambda r: ((r.get("displayName") or "").casefold(), r["userId"]))[:LIST_LIMIT]


def overview(db, user_id: str) -> Dict:
    rel = _relations(db, user_id)
    mutual = rel["following"] & rel["followers"]
    partners = mutual | rel["team"]
    follows_you = rel["followers"] - rel["following"] - rel["team"]
    you_follow = rel["following"] - rel["followers"] - rel["team"]
    people = _people(db, partners | follows_you | you_follow)

    def row(uid: str) -> Dict:
        relations = [r for r, member in ((RELATION_MUTUAL, uid in mutual), (RELATION_TEAM, uid in rel["team"]))
                     if member]
        return {**people[uid], "relations": relations,
                "iFollow": uid in rel["following"], "followsMe": uid in rel["followers"]}

    friends = _sorted([row(uid) for uid in partners])
    return {
        "friends": friends,
        "followsYou": _sorted([row(uid) for uid in follows_you]),
        "youFollow": _sorted([row(uid) for uid in you_follow]),
        "counts": {"friends": len(friends), "followsYou": len(follows_you), "youFollow": len(you_follow)},
    }

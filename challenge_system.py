"""
Challenge system (v2).

Challenges are the core of the app:
  - global  : the general catalog, seeded from seed/challenges_general.json
  - team    : a team's own list, only visible to its members
  - user    : created by a user, owned by them

A user's list item is a *challenge instance* (collection `user_challenges`),
created server-side from a source challenge. Points come only from completing
instances and are written to the append-only points ledger (points_ledger.py).

This module holds the shared rules: the fixed category list, field limits and
validation (used by tasks, habits and shares too), and seed-file validation.
"""

import re
from typing import Dict, Iterable, List, Optional, Tuple

# ======================== CATEGORIES ========================

# Fixed, server-validated list. Display names match seed/challenges_general.json
# (a test keeps the two in sync). Order is the display order.
CHALLENGE_CATEGORIES: List[Tuple[str, str]] = [
    ("physical", "Physical"),
    ("night_nature_camping", "Night / Nature / Camping"),
    ("travel_culture", "Travel / Culture"),
    ("social_home", "Social / Home"),
    ("food_cooking", "Food / Cooking"),
    ("fun_games_performance", "Fun / Games / Performance"),
    ("calm_mental", "Calm / Mental"),
    ("friends", "With friends"),
    ("other", "Other"),
]
CATEGORY_KEYS = frozenset(key for key, _ in CHALLENGE_CATEGORIES)
DEFAULT_CATEGORY = "other"

# 2.1: "friends" holds only the catalog's friend challenges (requiresFriend: true,
# done together with a friend). People can't pick it for their own tasks, habits,
# shares, challenges or team challenges.
FRIENDS_CATEGORY = "friends"
USER_CATEGORIES: List[Tuple[str, str]] = [c for c in CHALLENGE_CATEGORIES if c[0] != FRIENDS_CATEGORY]
USER_CATEGORY_KEYS = frozenset(key for key, _ in USER_CATEGORIES)

# Apps that understand friend challenges send "X-Client-Features: friend-challenges"
# (comma-separated list). Older apps never get requiresFriend challenges or the
# friends category: they can't do them and would show an empty chip.
FRIEND_CHALLENGES_FEATURE = "friend-challenges"


def client_supports_friend_challenges(header_value: Optional[str]) -> bool:
    if not isinstance(header_value, str):
        return False
    return FRIEND_CHALLENGES_FEATURE in {part.strip().lower() for part in header_value.split(",")}


def requires_friend(doc: Optional[Dict]) -> bool:
    return bool(doc and doc.get("requiresFriend"))

# ======================== LIMITS ========================

TITLE_MAX = 200          # same limits as tasks
DESCRIPTION_MAX = 1000
MIN_POINTS = 1
MAX_POINTS = 10
SEED_KEY_MAX = 64
BULK_MAX = 100           # POST /teams/{id}/challenges/bulk


def categories_payload(*, friend_features: bool = True) -> List[Dict]:
    pairs = CHALLENGE_CATEGORIES if friend_features else USER_CATEGORIES
    return [{"key": key, "name": name} for key, name in pairs]


def is_valid_category(value) -> bool:
    return isinstance(value, str) and value in CATEGORY_KEYS


def is_user_category(value) -> bool:
    """A category people can choose for their own things (every one but "friends")."""
    return isinstance(value, str) and value in USER_CATEGORY_KEYS


def is_valid_points(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and MIN_POINTS <= value <= MAX_POINTS


# ======================== SEED / BULK FILE VALIDATION ========================

def validate_challenge_entries(entries, *, require_keys: bool = True, allow_friend: bool = False) -> List[str]:
    """
    Validate a list of {key, category, points, title, description} entries
    (seed files and team bulk uploads). Returns human-readable errors; empty = valid.
    Profanity is checked separately by callers that accept user input.
    allow_friend (the general catalog only): entries may carry requiresFriend: true,
    which goes together with the "friends" category. Team lists can use neither.
    """
    fields = {"key", "category", "points", "title", "description"} | ({"requiresFriend"} if allow_friend else set())
    categories = CATEGORY_KEYS if allow_friend else USER_CATEGORY_KEYS
    errors: List[str] = []
    if not isinstance(entries, list) or not entries:
        return ["'challenges' must be a non-empty list"]

    seen = {}
    for index, entry in enumerate(entries):
        where = f"challenges[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{where}: must be an object")
            continue
        key = entry.get("key")
        if key is not None or require_keys:
            if not isinstance(key, str) or not key.strip():
                errors.append(f"{where}: 'key' must be a non-empty string")
            elif len(key) > SEED_KEY_MAX:
                errors.append(f"{where}: 'key' is longer than {SEED_KEY_MAX} characters")
            else:
                where = f"{where} ({key})"
                if key in seen:
                    errors.append(f"{where}: duplicate key (also at challenges[{seen[key]}])")
                else:
                    seen[key] = index
        category = entry.get("category")
        if not (isinstance(category, str) and category in categories):
            errors.append(f"{where}: unknown category {category!r}; allowed: {sorted(categories)}")
        if allow_friend:
            friend = entry.get("requiresFriend", False)
            if not isinstance(friend, bool):
                errors.append(f"{where}: 'requiresFriend' must be true or false")
            elif friend != (category == FRIENDS_CATEGORY):
                errors.append(f"{where}: requiresFriend: true and category '{FRIENDS_CATEGORY}' go together")
        if not is_valid_points(entry.get("points")):
            errors.append(f"{where}: 'points' must be an integer {MIN_POINTS}-{MAX_POINTS}, "
                          f"got {entry.get('points')!r}")
        for field, limit in (("title", TITLE_MAX), ("description", DESCRIPTION_MAX)):
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{where}: '{field}' must be non-empty text")
            elif len(value) > limit:
                errors.append(f"{where}: '{field}' is longer than {limit} characters")
        unknown = set(entry) - fields
        if unknown:
            errors.append(f"{where}: unknown fields {sorted(unknown)}")
    return errors


def validate_seed_document(doc, *, check_category_list: bool = True, allow_friend: bool = False) -> List[str]:
    """
    Validate a whole seed file: {"version", "categories": [...], "challenges": [...]}.
    The general catalog (allow_friend) lists every category; a team file may list
    every category or every one but "friends" (the format before 2.1).
    """
    if not isinstance(doc, dict):
        return ["the file must contain a JSON object"]
    errors: List[str] = []
    if "challenges" not in doc:
        errors.append("missing 'challenges'")
    if check_category_list and "categories" in doc:
        listed = doc.get("categories")
        if not isinstance(listed, list) or not all(isinstance(c, dict) for c in listed):
            errors.append("'categories' must be a list of {key, name}")
        else:
            file_pairs = [(c.get("key"), c.get("name")) for c in listed]
            accepted = [CHALLENGE_CATEGORIES] if allow_friend else [CHALLENGE_CATEGORIES, USER_CATEGORIES]
            if file_pairs not in accepted:
                errors.append("'categories' does not match the server's category list "
                              f"{CHALLENGE_CATEGORIES} (update challenge_system.CHALLENGE_CATEGORIES "
                              "and the file together)")
    if "challenges" in doc:
        errors.extend(validate_challenge_entries(doc.get("challenges"), allow_friend=allow_friend))
    return errors


def clean_text(value: Optional[str]) -> str:
    return (value or "").strip()


# ======================== COLLECTIONS AND INDEXES ========================
#
# challenges
#   id, seedKey (seeded only, internal), title, description, points (1-10),
#   category, scope ("global"|"team"|"user"), teamId (team), creatorId (user),
#   createdBy/updatedBy (team: who created/edited it, internal audit),
#   templateId (user/team: the catalog or community challenge it started from;
#   a team has at most one challenge per templateId), repeatable (False),
#   hidden (False), sortOrder (global: file order; team: admin order),
#   requiresFriend (global only, seeded; true = done with a friend, category "friends"),
#   createdAt, updatedAt
#
# user_challenges (a challenge in a user's list = "instance")
#   id, userId, challengeId, cycle (0; reserved for repeatable challenges),
#   sourceScope, sourceTeamId, sourceCreatorId, title/description/category
#   (copied when added, frozen), sourcePoints (the challenge's points then),
#   points (what completing it pays this user: 0 for their own challenge,
#   capped for other users' ones), status ("active"|"completed"), addedAt,
#   plannedDate, time, reminderOffsets, habitId, habitLinkedDate, targetCount,
#   completedAt, completionLocalDate, timezoneIdentifier, photoRef,
#   pointsAwarded, updatedAt

SCOPES = ("global", "team", "user")
SEED_ACTOR = "seed-script"


def ensure_challenge_indexes(db):
    db.challenges.create_index([("id", 1)], unique=True, name="challenge_id_unique")
    # One document per seed key within a scope/team. Only seeded challenges have a seedKey.
    db.challenges.create_index(
        [("scope", 1), ("teamId", 1), ("seedKey", 1)],
        unique=True,
        partialFilterExpression={"seedKey": {"$type": "string"}},
        name="challenge_seed_key_unique",
    )
    db.challenges.create_index([("scope", 1), ("hidden", 1), ("category", 1)], name="challenge_scope_hidden")
    db.challenges.create_index([("teamId", 1), ("sortOrder", 1)], name="challenge_team_order")
    db.challenges.create_index([("creatorId", 1), ("createdAt", -1)], name="challenge_creator")

    db.user_challenges.create_index([("id", 1)], unique=True, name="instance_id_unique")
    # Adding the same challenge twice is idempotent (cycle stays 0 while repeatable is unused).
    db.user_challenges.create_index(
        [("userId", 1), ("challengeId", 1), ("cycle", 1)], unique=True, name="instance_user_challenge_unique"
    )
    db.user_challenges.create_index([("userId", 1), ("status", 1), ("completedAt", -1)], name="instance_user_status")
    db.user_challenges.create_index([("challengeId", 1)], name="instance_challenge")
    db.user_challenges.create_index([("sourceTeamId", 1), ("userId", 1), ("status", 1)], name="instance_team")


# ======================== SEEDING (general catalog and team files) ========================

_SEEDED_FIELDS = ("title", "description", "points", "category")


def profanity_errors(entries) -> List[str]:
    """Run the authoritative server filter on every title/description."""
    from utils.text_safety import ProfanityFilter
    errors = []
    for index, entry in enumerate(entries or []):
        if not isinstance(entry, dict):
            continue
        label = entry.get("key") or f"challenges[{index}]"
        for field in ("title", "description"):
            value = entry.get(field)
            if isinstance(value, str) and value.strip():
                try:
                    ProfanityFilter.validate_content(value, field)
                except ValueError:
                    errors.append(f"{label}: '{field}' contains inappropriate content")
    return errors


def load_seed_file(path: str, *, allow_friend: bool = False) -> Tuple[Optional[dict], List[str]]:
    import json
    try:
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
    except FileNotFoundError:
        return None, [f"file not found: {path}"]
    except json.JSONDecodeError as e:
        return None, [f"invalid JSON in {path}: line {e.lineno}, column {e.colno}: {e.msg}"]
    errors = validate_seed_document(doc, allow_friend=allow_friend)
    if not errors:
        errors = profanity_errors(doc.get("challenges"))
    return doc, errors


def upsert_seed(db, entries: List[Dict], *, scope: str, team_id: Optional[str] = None,
                apply: bool = True, now=None) -> Dict:
    """
    Idempotent seed: match by (scope, teamId, seedKey). New keys are created;
    existing ones get title/description/points/category updated when they
    differ (hidden, createdAt and sortOrder of team challenges are never touched).
    Keys in the database but missing from the file are only reported.
    Existing user instances keep the values they copied when added.

    Returns {"created": [...], "updated": [...], "unchanged": [...], "missingFromFile": [...]}.
    """
    import uuid
    from datetime import datetime

    if scope not in ("global", "team"):
        raise ValueError("seed scope must be 'global' or 'team'")
    if scope == "team" and not team_id:
        raise ValueError("team seeds need a team_id")
    now = now or datetime.utcnow()
    base = {"scope": scope, "teamId": team_id if scope == "team" else None}

    existing = {doc["seedKey"]: doc for doc in db.challenges.find({**base, "seedKey": {"$type": "string"}})}
    file_keys = [entry["key"] for entry in entries]
    report = {"created": [], "updated": [], "unchanged": [],
              "missingFromFile": sorted(set(existing) - set(file_keys))}

    next_team_order = None
    if scope == "team":
        last = list(db.challenges.find({"scope": "team", "teamId": team_id}).sort("sortOrder", -1).limit(1))
        next_team_order = (last[0].get("sortOrder", -1) + 1) if last else 0

    for position, entry in enumerate(entries):
        key = entry["key"]
        values = {field: (entry[field].strip() if isinstance(entry[field], str) else entry[field])
                  for field in _SEEDED_FIELDS}
        friend = scope == "global" and entry.get("requiresFriend") is True
        current = existing.get(key)
        if current is None:
            report["created"].append(key)
            if apply:
                doc = {"id": str(uuid.uuid4()), "seedKey": key, **values, **base,
                       "creatorId": None, "repeatable": False, "hidden": False,
                       "createdAt": now, "updatedAt": now}
                if friend:
                    doc["requiresFriend"] = True
                if scope == "team":
                    doc.update({"sortOrder": next_team_order, "createdBy": SEED_ACTOR, "updatedBy": SEED_ACTOR})
                    next_team_order += 1
                else:
                    doc["sortOrder"] = position
                db.challenges.insert_one(doc)
            continue

        changes = {field: values[field] for field in _SEEDED_FIELDS if current.get(field) != values[field]}
        if bool(current.get("requiresFriend")) != friend:     # absent = False (G and team challenges)
            changes["requiresFriend"] = friend
        if scope == "global" and current.get("sortOrder") != position:
            changes["sortOrder"] = position          # global order follows the file
        if changes:
            report["updated"].append(key)
            if apply:
                changes["updatedAt"] = now
                if scope == "team":
                    changes["updatedBy"] = SEED_ACTOR
                db.challenges.update_one({"_id": current["_id"]}, {"$set": changes})
        else:
            report["unchanged"].append(key)
    return report


def format_seed_report(report: Dict, applied: bool) -> str:
    verb = "" if applied else "would be "
    lines = [
        f"  {len(report['created'])} {verb}created" + (f": {', '.join(report['created'])}" if report['created'] else ""),
        f"  {len(report['updated'])} {verb}updated" + (f": {', '.join(report['updated'])}" if report['updated'] else ""),
        f"  {len(report['unchanged'])} unchanged",
    ]
    if report["missingFromFile"]:
        lines.append(f"  WARNING: {len(report['missingFromFile'])} key(s) are in the database but not in the "
                     f"file and were NOT deleted: {', '.join(report['missingFromFile'])}")
    return "\n".join(lines)


# ======================== ERRORS ========================

class ChallengeError(Exception):
    """Carries the HTTP status the endpoint should return (like habit_system.HabitError)."""

    def __init__(self, status_code: int, detail: str, code: Optional[str] = None):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.code = code             # optional, for clients: {"detail": ..., "code": ...}


REQUIRES_FRIEND_CODE = "requires_friend"


def requires_friend_error(action: str) -> ChallengeError:
    return ChallengeError(409, f"This challenge is done together with a friend, so it can't be {action}. "
                               "Invite a friend to it instead.", code=REQUIRES_FRIEND_CODE)


# ======================== POINTS RULES ========================

# Another user's challenge pays at most this much (anti-farming, until creator
# rewards exist). Catalog and team challenges pay their own points.
USER_CHALLENGE_POINTS_CAP = 3


def earnable_points(challenge: Dict, user_id: str) -> int:
    """What completing this challenge will award `user_id` (frozen into the instance)."""
    points = int(challenge.get("points") or 0)
    if challenge.get("scope") == "user":
        if challenge.get("creatorId") == user_id:
            return 0                                   # your own challenge
        return min(points, USER_CHALLENGE_POINTS_CAP)
    return points


# ======================== VISIBILITY ========================

def user_team_id(db, user_id: str) -> Optional[str]:
    """The one team a user belongs to (one team per user), or None."""
    membership = db.team_members.find_one({"userId": user_id}, {"teamId": 1})
    return membership["teamId"] if membership else None


class _Viewer:
    """Per-request cache of what a viewer is allowed to see."""

    def __init__(self, db, user_id: str):
        from block_system import get_all_blocked_ids
        self.db = db
        self.user_id = user_id
        self.team_id = user_team_id(db, user_id)
        self.blocked = set(get_all_blocked_ids(db, user_id))
        self._creator_ok: Dict[str, bool] = {}

    def can_see_creator(self, creator_id: Optional[str]) -> bool:
        """Created-tasks rules: not blocked either way, not banned, public profile or followed."""
        if not creator_id:
            return False
        if creator_id == self.user_id:
            return True
        if creator_id not in self._creator_ok:
            ok = creator_id not in self.blocked
            if ok:
                user = self.db.users.find_one({"userId": creator_id}, {"isBanned": 1})
                ok = not (user and user.get("isBanned"))
            if ok:
                privacy = self.db.user_privacy.find_one({"userId": creator_id}) or {}
                ok = bool(privacy.get("profilePublic", False)) or self.db.follows.count_documents(
                    {"followerId": self.user_id, "followedId": creator_id}, limit=1) > 0
            self._creator_ok[creator_id] = ok
        return self._creator_ok[creator_id]

    def can_see(self, challenge: Optional[Dict]) -> bool:
        if not challenge or challenge.get("hidden"):
            return False
        scope = challenge.get("scope")
        if scope == "global":
            return True
        if scope == "team":
            return bool(self.team_id) and challenge.get("teamId") == self.team_id
        if scope == "user":
            return self.can_see_creator(challenge.get("creatorId"))
        return False


DEFAULT_DISPLAY_NAME = "Anonymous"


class Attribution:
    """
    Who made a challenge, as one viewer may see it. Only public facts: a team's
    name, a user's display name. A creator who is blocked (either way) or banned
    is hidden: no name, no id ("creatorHidden": true), so no profile link.
    One instance per request (it caches lookups).
    """

    def __init__(self, db, viewer_id: Optional[str]):
        from block_system import get_all_blocked_ids
        self.db = db
        self.viewer_id = viewer_id
        self.blocked = set(get_all_blocked_ids(db, viewer_id)) if viewer_id else set()
        self._users: Dict[str, Tuple[bool, Optional[str]]] = {}
        self._teams: Dict[str, Optional[str]] = {}
        self._liked: Optional[set] = None

    def _user(self, user_id: str) -> Tuple[bool, Optional[str]]:
        """(hidden, display name)"""
        if user_id not in self._users:
            hidden = user_id != self.viewer_id and user_id in self.blocked
            if not hidden and user_id != self.viewer_id:
                user = self.db.users.find_one({"userId": user_id}, {"isBanned": 1})
                hidden = bool(user and user.get("isBanned"))
            name = None
            if not hidden:
                profile = self.db.user_profiles.find_one({"userId": user_id}, {"displayName": 1}) or {}
                name = profile.get("displayName") or DEFAULT_DISPLAY_NAME
            self._users[user_id] = (hidden, name)
        return self._users[user_id]

    def _team(self, team_id: Optional[str]) -> Optional[str]:
        if not team_id:
            return None
        if team_id not in self._teams:
            team = self.db.teams.find_one({"id": team_id}, {"name": 1})
            self._teams[team_id] = team.get("name") if team else None
        return self._teams[team_id]

    def fields(self, scope: Optional[str], creator_id: Optional[str], team_id: Optional[str]) -> Dict:
        if scope == "team":
            return {"teamName": self._team(team_id)}
        if scope == "user":
            if not creator_id:
                return {"creatorName": None, "creatorHidden": True}
            hidden, name = self._user(creator_id)
            return {"creatorName": name, "creatorHidden": hidden}
        return {}

    def liked(self, challenge_id: str) -> bool:
        """M10: has the viewer liked this challenge (loaded once per request)."""
        if self._liked is None:
            self._liked = {d["challengeId"] for d in self.db.challenge_likes.find(
                {"userId": self.viewer_id}, {"challengeId": 1})} if self.viewer_id else set()
        return challenge_id in self._liked

    def challenge(self, out: Dict) -> Dict:
        extra = self.fields(out.get("scope"), out.get("creatorId"), out.get("teamId"))
        out.update(extra)
        if out.get("scope") == "user":
            out["likedByMe"] = self.liked(out["id"])
        if extra.get("creatorHidden"):
            out["creatorId"] = None
        if out.get("suggestedBy"):
            # A team challenge that came from a member's suggestion: same rules
            # as creators (blocked either way or banned: no name, no id).
            hidden, name = self._user(out["suggestedBy"])
            out["suggestedByName"] = name
            out["suggestedByHidden"] = hidden
            if hidden:
                out["suggestedBy"] = None
        return out

    def instance(self, out: Dict) -> Dict:
        extra = self.fields(out.get("sourceScope"), out.get("sourceCreatorId"), out.get("sourceTeamId"))
        out.update(extra)
        if extra.get("creatorHidden"):
            out["sourceCreatorId"] = None
        return out


def public_challenge(doc: Dict, *, is_added: bool = False, admin: bool = False,
                     attribution: Optional[Attribution] = None) -> Dict:
    """Client view of a challenge. seedKey is internal and never returned."""
    out = {
        "id": doc["id"],
        "title": doc.get("title", ""),
        "description": doc.get("description", ""),
        "points": doc.get("points", 0),
        "category": doc.get("category", DEFAULT_CATEGORY),
        "scope": doc.get("scope"),
        "repeatable": bool(doc.get("repeatable", False)),
        "requiresFriend": requires_friend(doc),
        "isAdded": is_added,
        "createdAt": doc.get("createdAt"),
    }
    if doc.get("scope") == "team":
        out["teamId"] = doc.get("teamId")
        out["sortOrder"] = doc.get("sortOrder", 0)
        if doc.get("suggestedBy") and attribution is not None:
            out["suggestedBy"] = doc["suggestedBy"]          # M7c: "Suggested by <name>"
    if doc.get("scope") == "user":
        out["creatorId"] = doc.get("creatorId")
        # M10: likes and the number of people who added it
        out["likeCount"] = max(0, int(doc.get("likeCount") or 0))
        out["addCount"] = max(0, int(doc.get("addCount") or 0))
    if admin:
        out.update({"hidden": bool(doc.get("hidden")), "createdBy": doc.get("createdBy"),
                    "updatedBy": doc.get("updatedBy"), "updatedAt": doc.get("updatedAt")})
        if doc.get("scope") == "team":
            # Managers see which catalog/community challenge a team one came from
            # ("On your team" in the app).
            out["templateId"] = doc.get("templateId")
    if attribution is not None:
        attribution.challenge(out)
    return out


def added_challenge_ids(db, user_id: str, challenge_ids: Iterable) -> set:
    ids = list(challenge_ids)
    if not ids:
        return set()
    return {d["challengeId"] for d in db.user_challenges.find(
        {"userId": user_id, "challengeId": {"$in": ids}}, {"challengeId": 1})}


LIST_SCOPES = ("all", "global", "team", "user")
USER_SCOPE_LIST_LIMIT = 200


def list_challenges(db, user_id: str, *, category: Optional[str] = None, scope: str = "all",
                    friend_features: bool = True) -> List[Dict]:
    """
    Challenges the user can see, never hidden ones. Without friend_features (an
    app older than 2.1) requiresFriend challenges are left out.
      global : the catalog (file order)
      team   : the user's team list (admin order)
      user   : the user's own challenges + other users' visible ones (newest first)
      all    : global + team
    """
    if scope not in LIST_SCOPES:
        raise ChallengeError(422, f"Invalid scope '{scope}'. Allowed: {list(LIST_SCOPES)}")
    if category is not None and not is_valid_category(category):
        raise ChallengeError(422, f"Invalid category '{category}'. Allowed: {sorted(CATEGORY_KEYS)}")
    viewer = _Viewer(db, user_id)
    base = {"hidden": {"$ne": True}}
    if category:
        base["category"] = category
    if not friend_features:
        base["requiresFriend"] = {"$ne": True}

    docs: List[Dict] = []
    if scope in ("all", "global"):
        docs += list(db.challenges.find({**base, "scope": "global"}).sort("sortOrder", 1))
    if scope in ("all", "team") and viewer.team_id:
        docs += list(db.challenges.find({**base, "scope": "team", "teamId": viewer.team_id}).sort("sortOrder", 1))
    if scope == "user":
        candidates = db.challenges.find({**base, "scope": "user"}).sort("createdAt", -1).limit(USER_SCOPE_LIST_LIMIT)
        docs += [d for d in candidates if viewer.can_see(d)]

    added = added_challenge_ids(db, user_id, [d["id"] for d in docs])
    attribution = Attribution(db, user_id)
    return [public_challenge(d, is_added=d["id"] in added, attribution=attribution) for d in docs]


# ======================== INSTANCES: ADD ========================

def _new_instance(challenge: Dict, user_id: str, now) -> Dict:
    import uuid
    return {
        "id": str(uuid.uuid4()),
        "userId": user_id,
        "challengeId": challenge["id"],
        "cycle": 0,
        "sourceScope": challenge.get("scope"),
        "sourceTeamId": challenge.get("teamId") if challenge.get("scope") == "team" else None,
        "sourceCreatorId": challenge.get("creatorId") if challenge.get("scope") == "user" else None,
        "title": challenge.get("title", ""),
        "description": challenge.get("description", ""),
        "category": challenge.get("category", DEFAULT_CATEGORY),
        "requiresFriend": requires_friend(challenge),
        "sourcePoints": int(challenge.get("points") or 0),
        "points": earnable_points(challenge, user_id),
        "status": "active",
        "addedAt": now,
        "plannedDate": None,
        "time": None,
        "reminderOffsets": [],
        "habitId": None,
        "habitLinkedDate": None,
        "targetCount": None,
        "completedAt": None,
        "completionLocalDate": None,
        "timezoneIdentifier": None,
        "photoRef": None,
        "pointsAwarded": None,
        "updatedAt": now,
    }


def add_to_list(db, user_id: str, challenge_id: str, *, viewer: Optional["_Viewer"] = None) -> Tuple[Dict, bool]:
    """
    Add a challenge to the user's list. Every copied field comes from the stored
    challenge; nothing from the client. Idempotent: returns (instance, created).
    Unknown, hidden or not-visible challenges are all 404 (nothing leaks).
    """
    from datetime import datetime
    from pymongo.errors import DuplicateKeyError

    challenge = db.challenges.find_one({"id": challenge_id})
    viewer = viewer or _Viewer(db, user_id)
    if not viewer.can_see(challenge):
        raise ChallengeError(404, "Challenge not found")
    if requires_friend(challenge):
        raise requires_friend_error("added on your own")

    existing = db.user_challenges.find_one({"userId": user_id, "challengeId": challenge_id, "cycle": 0})
    if existing:
        return existing, False
    instance = _new_instance(challenge, user_id, datetime.utcnow())
    try:
        db.user_challenges.insert_one(instance)
    except DuplicateKeyError:                      # a concurrent add won
        return db.user_challenges.find_one({"userId": user_id, "challengeId": challenge_id, "cycle": 0}), False
    # M10: someone else's challenge, added for the first time: count it, maybe reward its creator.
    from challenge_social import record_add
    record_add(db, challenge, user_id)
    return instance, True


# ======================== USER-CREATED CHALLENGES ========================

def validate_challenge_fields(title, description, category, points, *, partial: bool = False) -> Dict:
    """Shared rules for user and team challenges. Returns cleaned values; raises ChallengeError(422)."""
    from utils.text_safety import ProfanityFilter
    cleaned = {}
    for field, value, limit in (("title", title, TITLE_MAX), ("description", description, DESCRIPTION_MAX)):
        if value is None and partial:
            continue
        text = clean_text(value)
        if not text:
            raise ChallengeError(422, f"'{field}' must not be empty")
        if len(text) > limit:
            raise ChallengeError(422, f"'{field}' must be at most {limit} characters")
        try:
            ProfanityFilter.validate_content(text, "Challenge " + field.capitalize())
        except ValueError as e:
            raise ChallengeError(422, str(e))
        cleaned[field] = text
    if category is not None or not partial:
        if not is_user_category(category):
            raise ChallengeError(422, f"Invalid category '{category}'. Allowed: {sorted(USER_CATEGORY_KEYS)}")
        cleaned["category"] = category
    if points is not None or not partial:
        if not is_valid_points(points):
            raise ChallengeError(422, f"'points' must be an integer {MIN_POINTS}-{MAX_POINTS}")
        cleaned["points"] = points
    return cleaned


def create_user_challenge(db, user_id: str, *, title, description, category, points,
                          template_id: Optional[str] = None) -> Tuple[Dict, Dict]:
    """
    Create a challenge owned by the user (scope "user") and add it to their list.
    Starting from a template only records templateId: the result is always the
    user's own challenge, so completing it earns 0 points.
    Returns (challenge, instance).
    """
    import uuid
    from datetime import datetime

    values = validate_challenge_fields(title, description, category, points)
    viewer = _Viewer(db, user_id)
    if template_id is not None:
        template = db.challenges.find_one({"id": template_id})
        if not viewer.can_see(template):
            raise ChallengeError(404, "Template challenge not found")
        if requires_friend(template):
            raise requires_friend_error("copied into your own challenge")
    now = datetime.utcnow()
    challenge = {
        "id": str(uuid.uuid4()), **values, "scope": "user", "teamId": None, "creatorId": user_id,
        "templateId": template_id, "repeatable": False, "hidden": False,
        "createdAt": now, "updatedAt": now,
    }
    db.challenges.insert_one(challenge)
    instance, _ = add_to_list(db, user_id, challenge["id"], viewer=viewer)
    return challenge, instance


USER_EDITABLE = ("title", "description", "category", "points")


def _own_user_challenge(db, user_id: str, challenge_id: str) -> Dict:
    challenge = db.challenges.find_one({"id": challenge_id, "scope": "user"})
    # Someone else's (or a missing) challenge: the same 404, so ids can't be probed.
    if not challenge or challenge.get("creatorId") != user_id:
        raise ChallengeError(404, "Challenge not found")
    return challenge


def update_user_challenge(db, user_id: str, challenge_id: str, changes) -> Dict:
    """
    Edit my own challenge (title/description/category/points, any subset).
    My own ACTIVE copy on my list follows; copies other people added keep the
    values they copied, and my completed history stays as it was.
    """
    from datetime import datetime
    _own_user_challenge(db, user_id, challenge_id)
    if not isinstance(changes, dict):
        raise ChallengeError(422, "The changes must be an object")
    unknown = set(changes) - set(USER_EDITABLE)
    if unknown:
        raise ChallengeError(422, f"Unknown fields {sorted(unknown)}. Allowed: {list(USER_EDITABLE)}")
    if not changes:
        raise ChallengeError(400, "No fields to update")
    for field in USER_EDITABLE:
        if field in changes and changes[field] is None:
            raise ChallengeError(422, f"'{field}' can't be null")
    update = validate_challenge_fields(changes.get("title"), changes.get("description"), changes.get("category"),
                                       changes.get("points"), partial=True)
    now = datetime.utcnow()
    db.challenges.update_one({"id": challenge_id}, {"$set": {**update, "updatedAt": now}})
    mirrored = {k: v for k, v in update.items() if k in ("title", "description", "category")}
    if "points" in update:
        mirrored["sourcePoints"] = update["points"]       # what it is worth to others; mine stays 0
    if mirrored:
        db.user_challenges.update_many({"userId": user_id, "challengeId": challenge_id, "status": "active"},
                                       {"$set": {**mirrored, "updatedAt": now}})
    return db.challenges.find_one({"id": challenge_id})


def delete_user_challenge(db, user_id: str, challenge_id: str) -> Dict:
    """
    Delete my own challenge: it leaves Community and my list (if still active);
    a pending team suggestion of it is withdrawn. My completed copy stays in my
    history; other people's copies and the points they earned stay; team
    copies stay.
    """
    from suggestion_system import withdraw_sources
    _own_user_challenge(db, user_id, challenge_id)
    removed = db.user_challenges.delete_many(
        {"userId": user_id, "challengeId": challenge_id, "status": "active"}).deleted_count
    withdrawn = withdraw_sources(db, [challenge_id])
    from challenge_social import delete_challenge_social
    delete_challenge_social(db, challenge_id)       # likes and add marks; earned points stay
    db.challenges.delete_one({"id": challenge_id, "scope": "user", "creatorId": user_id})
    return {"removedFromList": removed, "suggestionsWithdrawn": withdrawn}


# ======================== INSTANCES: LIST, PLAN, DELETE ========================

INSTANCE_STATUSES = ("active", "completed", "all")
MAX_TARGET_COUNT = 1000


def hidden_challenge_ids(db, challenge_ids: Iterable) -> set:
    ids = list(set(challenge_ids))
    if not ids:
        return set()
    return {d["id"] for d in db.challenges.find({"id": {"$in": ids}, "hidden": True}, {"id": 1})}


def habit_progress(db, user_id: str, instance: Dict) -> Optional[int]:
    """Completed occurrences of the linked habit since it was linked (display only)."""
    habit_id = instance.get("habitId")
    if not habit_id:
        return None
    query = {
        "userId": user_id,
        "isCompleted": True,
        "$or": [{"habitId": habit_id}, {"originHabitId": habit_id}],   # rescheduled days count too
    }
    if instance.get("habitLinkedDate"):
        query["date"] = {"$gte": instance["habitLinkedDate"]}
    count = db.tasks.count_documents(query)
    target = instance.get("targetCount")
    return min(count, target) if target else count


def public_instance(db, instance: Dict, *, owner_view: bool = True,
                    attribution: Optional[Attribution] = None) -> Dict:
    out = {
        "id": instance["id"],
        "challengeId": instance["challengeId"],
        "sourceScope": instance.get("sourceScope"),
        "sourceTeamId": instance.get("sourceTeamId"),
        "sourceCreatorId": instance.get("sourceCreatorId"),
        "title": instance.get("title", ""),
        "description": instance.get("description", ""),
        "category": instance.get("category", DEFAULT_CATEGORY),
        "points": instance.get("points", 0),
        "sourcePoints": instance.get("sourcePoints"),     # the challenge's own points (editing my own)
        "status": instance.get("status"),
        "addedAt": instance.get("addedAt"),
        "completedAt": instance.get("completedAt"),
        "pointsAwarded": instance.get("pointsAwarded"),
    }
    if owner_view:
        out.update({
            "plannedDate": instance.get("plannedDate"),
            "time": instance.get("time"),
            "reminderOffsets": instance.get("reminderOffsets") or [],
            "habitId": instance.get("habitId"),
            "targetCount": instance.get("targetCount"),
            "progress": habit_progress(db, instance["userId"], instance),
            "completionLocalDate": instance.get("completionLocalDate"),
            "photoRef": instance.get("photoRef"),        # device-only, owner only
        })
    if instance.get("friendChallengeId"):            # 2.1: "with X" / "again with X" / "Deleted user"
        import friend_challenges
        out["friendChallenge"] = friend_challenges.instance_friend(db, instance)
    # Instances are only ever returned to their owner: attribute as the owner sees it.
    (attribution or Attribution(db, instance.get("userId"))).instance(out)
    return out


def list_instances(db, user_id: str, *, status: str = "all", date: Optional[str] = None) -> List[Dict]:
    if status not in INSTANCE_STATUSES:
        raise ChallengeError(422, f"Invalid status '{status}'. Allowed: {list(INSTANCE_STATUSES)}")
    query = {"userId": user_id}
    if status != "all":
        query["status"] = status
    if date is not None:
        from habit_system import parse_date, HabitError
        try:
            query["plannedDate"] = parse_date(date).isoformat()
        except HabitError as e:
            raise ChallengeError(e.status_code, e.detail)
    instances = list(db.user_challenges.find(query))
    hidden = hidden_challenge_ids(db, [i["challengeId"] for i in instances])
    instances = [i for i in instances if i["challengeId"] not in hidden]
    active = sorted([i for i in instances if i["status"] == "active"],
                    key=lambda i: (i.get("plannedDate") or "9999-99-99", i.get("time") or "99:99", i["addedAt"]))
    done = sorted([i for i in instances if i["status"] == "completed"],
                  key=lambda i: i.get("completedAt"), reverse=True)
    attribution = Attribution(db, user_id)
    return [public_instance(db, i, attribution=attribution) for i in active + done]


def _owned_instance(db, user_id: str, instance_id: str) -> Dict:
    instance = db.user_challenges.find_one({"id": instance_id, "userId": user_id})
    if not instance or instance["challengeId"] in hidden_challenge_ids(db, [instance["challengeId"]]):
        raise ChallengeError(404, "Challenge not found in your list")
    return instance


def update_instance(db, user_id: str, instance_id: str, changes: Dict, tz_id: Optional[str] = None) -> Dict:
    """
    Plan an active instance: plannedDate, time, reminderOffsets (same rules as
    tasks: reminders need a time), habitId (link/unlink one of the user's active
    habits) and targetCount. Only fields present in `changes` are touched;
    null clears. A time needs a planned date.
    """
    from datetime import datetime
    from habit_system import HabitError, normalize_reminder_offsets, parse_date, today_for, validate_time

    instance = _owned_instance(db, user_id, instance_id)
    if instance["status"] != "active":
        raise ChallengeError(409, "Completed challenges can't be changed")
    if not changes:
        raise ChallengeError(400, "No fields to update")

    update: Dict = {}
    try:
        if "plannedDate" in changes:
            update["plannedDate"] = parse_date(changes["plannedDate"], "plannedDate").isoformat() \
                if changes["plannedDate"] is not None else None
        planned = update.get("plannedDate", instance.get("plannedDate"))

        new_time = instance.get("time")
        if "time" in changes:
            new_time = validate_time(changes["time"])
            update["time"] = new_time
        if new_time is not None and planned is None:
            raise ChallengeError(422, "A time needs a planned date")

        if changes.get("reminderOffsets") is not None:
            update["reminderOffsets"] = normalize_reminder_offsets(changes["reminderOffsets"], new_time)
        elif "time" in changes and new_time is None:
            update["reminderOffsets"] = []        # clearing the time clears its reminders
        elif "time" in changes:
            update["reminderOffsets"] = normalize_reminder_offsets(instance.get("reminderOffsets") or [], new_time)
    except HabitError as e:
        raise ChallengeError(e.status_code, e.detail)

    if "habitId" in changes:
        habit_id = changes["habitId"]
        if habit_id is None:
            update.update({"habitId": None, "habitLinkedDate": None})
        else:
            habit = db.habits.find_one({"id": habit_id, "userId": user_id, "active": True})
            if not habit:
                raise ChallengeError(404, "Habit not found")
            if habit_id != instance.get("habitId"):
                update.update({"habitId": habit_id, "habitLinkedDate": today_for(tz_id).isoformat()})

    if "targetCount" in changes:
        target = changes["targetCount"]
        if target is not None and (not isinstance(target, int) or isinstance(target, bool)
                                   or not 1 <= target <= MAX_TARGET_COUNT):
            raise ChallengeError(422, f"'targetCount' must be an integer 1-{MAX_TARGET_COUNT}")
        update["targetCount"] = target

    update["updatedAt"] = datetime.utcnow()
    result = db.user_challenges.update_one({"id": instance_id, "userId": user_id, "status": "active"},
                                           {"$set": update})
    if result.matched_count == 0:
        raise ChallengeError(409, "Completed challenges can't be changed")
    return db.user_challenges.find_one({"id": instance_id})


def delete_instance(db, user_id: str, instance_id: str) -> None:
    instance = _owned_instance(db, user_id, instance_id)
    if instance["status"] != "active":
        raise ChallengeError(409, "Completed challenges stay in your history")
    if instance.get("friendChallengeId"):
        raise ChallengeError(409, "Cancel the friend challenge instead", code="friend_challenge")
    result = db.user_challenges.delete_one({"id": instance_id, "userId": user_id, "status": "active"})
    if result.deleted_count == 0:
        raise ChallengeError(409, "Completed challenges stay in your history")


# ======================== COMPLETION ========================

PHOTO_REF_MAX = 300


def complete_instance(db, user_id: str, instance_id: str, *, photo_ref: Optional[str] = None,
                      completion_local_date: Optional[str] = None, tz_id: Optional[str] = None) -> Tuple[Dict, Dict]:
    """
    Self-declared, one-time completion.

    1. Atomically move the instance from "active" to "completed" (only one
       request can win; a completed instance can't be completed again).
    2. Append the ledger entry, idempotent on challenge_completion:{instanceId}.
       The amount is the instance's frozen `points` (0 for your own challenge).
    If the process stopped between 1 and 2, points_ledger.repair_missing_completion_entries
    writes the missing entry. Returns (instance, ledger_entry).
    """
    from datetime import datetime
    from habit_system import HabitError, parse_date, today_for
    import points_ledger

    instance = _owned_instance(db, user_id, instance_id)       # 404 also for hidden sources
    if instance["status"] == "completed":
        raise ChallengeError(409, "This challenge is already completed")
    if instance.get("requiresFriend") or requires_friend(db.challenges.find_one({"id": instance.get("challengeId")},
                                                                               {"requiresFriend": 1})):
        raise requires_friend_error("completed on your own")

    if photo_ref is not None:
        if not isinstance(photo_ref, str) or not photo_ref.strip() or len(photo_ref) > PHOTO_REF_MAX:
            raise ChallengeError(422, f"'photoRef' must be non-empty text up to {PHOTO_REF_MAX} characters")
    try:
        local_date = parse_date(completion_local_date, "completionLocalDate").isoformat() \
            if completion_local_date is not None else today_for(tz_id).isoformat()
    except HabitError as e:
        raise ChallengeError(e.status_code, e.detail)

    now = datetime.utcnow()
    points = int(instance.get("points") or 0)
    result = db.user_challenges.update_one(
        {"id": instance_id, "userId": user_id, "status": "active"},
        {"$set": {"status": "completed", "completedAt": now, "completionLocalDate": local_date,
                  "timezoneIdentifier": tz_id, "photoRef": photo_ref, "pointsAwarded": points,
                  "updatedAt": now}},
    )
    if result.matched_count == 0:
        raise ChallengeError(409, "This challenge is already completed")

    completed = db.user_challenges.find_one({"id": instance_id})
    entry, _ = points_ledger.record_entry(
        db, user_id=user_id, amount=points, reason=points_ledger.REASON_CHALLENGE_COMPLETION,
        idempotency_key=points_ledger.completion_key(instance_id),
        refs=points_ledger.completion_refs(completed), created_at=now,
    )
    return completed, entry


# ======================== TEAM CHALLENGES ========================

def _team_role(db, team_id: str, user_id: str) -> Optional[str]:
    from team_system import PermissionManager
    return PermissionManager.get_member_role(db, team_id, user_id)


def can_manage_team_challenges(db, team_id: str, user_id: str) -> bool:
    from team_system import PermissionManager
    return PermissionManager.can_perform(db, team_id, user_id, "manage_challenges")


def _require_team(db, team_id: str):
    team = db.teams.find_one({"id": team_id})
    if not team:
        raise ChallengeError(404, "Team not found")
    return team


def _require_manager(db, team_id: str, user_id: str):
    _require_team(db, team_id)
    if not _team_role(db, team_id, user_id):
        raise ChallengeError(403, "You are not a member of this team")
    if not can_manage_team_challenges(db, team_id, user_id):
        raise ChallengeError(403, "You don't have permission to manage team challenges")


def list_team_challenges(db, team_id: str, user_id: str, *, include_hidden: bool = False) -> List[Dict]:
    """
    Members see the visible challenges in the team's order. Users who can
    manage challenges may ask for hidden ones too; they also get
    hidden/createdBy/updatedBy/updatedAt.
    """
    _require_team(db, team_id)
    if not _team_role(db, team_id, user_id):
        raise ChallengeError(404, "Team not found")     # same as a missing team: ids can't be probed
    manager = can_manage_team_challenges(db, team_id, user_id)
    if include_hidden and not manager:
        raise ChallengeError(403, "You don't have permission to see hidden team challenges")
    query = {"scope": "team", "teamId": team_id}
    if not include_hidden:
        query["hidden"] = {"$ne": True}
    docs = list(db.challenges.find(query).sort([("sortOrder", 1), ("createdAt", 1)]))
    pinned = _pinned_id(db, team_id)
    docs.sort(key=lambda d: 0 if d["id"] == pinned else 1)        # the challenge of the week first (stable)
    added = added_challenge_ids(db, user_id, [d["id"] for d in docs])
    attribution = Attribution(db, user_id)
    out = []
    for d in docs:
        item = public_challenge(d, is_added=d["id"] in added, admin=manager, attribution=attribution)
        item["isPinned"] = d["id"] == pinned
        out.append(item)
    return out


# ======================== CHALLENGE OF THE WEEK ========================
#
# An admin (manage_challenges) pins one visible team challenge; it stays until
# it is unpinned or replaced. Stored on the team (pinnedChallengeId, pinnedAt,
# pinnedBy). A pinned challenge that gets hidden is no longer shown, and the
# pin is cleared the next time it's read.

def _pinned_id(db, team_id: str) -> Optional[str]:
    team = db.teams.find_one({"id": team_id}, {"pinnedChallengeId": 1}) or {}
    pinned = team.get("pinnedChallengeId")
    if not pinned:
        return None
    doc = db.challenges.find_one({"id": pinned, "scope": "team", "teamId": team_id}, {"hidden": 1})
    if not doc or doc.get("hidden"):
        db.teams.update_one({"id": team_id, "pinnedChallengeId": pinned},
                            {"$set": {"pinnedChallengeId": None, "pinnedAt": None, "pinnedBy": None}})
        return None
    return pinned


def challenge_of_the_week(db, team_id: str, user_id: str) -> Optional[Dict]:
    """For a member: the pinned challenge as in the team list (isAdded for them), or None."""
    pinned = _pinned_id(db, team_id)
    if not pinned:
        return None
    doc = db.challenges.find_one({"id": pinned})
    team = db.teams.find_one({"id": team_id}, {"pinnedAt": 1}) or {}
    item = public_challenge(doc, is_added=bool(added_challenge_ids(db, user_id, [pinned])),
                            attribution=Attribution(db, user_id))
    item["isPinned"] = True
    item["pinnedAt"] = team.get("pinnedAt")
    return item


def pin_team_challenge(db, team_id: str, actor_id: str, challenge_id: Optional[str]) -> Optional[Dict]:
    """Pin (replacing any other) or, with None, unpin. Returns the pinned challenge document or None."""
    from datetime import datetime
    _require_manager(db, team_id, actor_id)
    now = datetime.utcnow()
    if challenge_id is None:
        db.teams.update_one({"id": team_id}, {"$set": {"pinnedChallengeId": None, "pinnedAt": None,
                                                       "pinnedBy": None, "updatedAt": now}})
        return None
    doc = db.challenges.find_one({"id": challenge_id, "scope": "team", "teamId": team_id})
    if not doc:
        raise ChallengeError(404, "Challenge not found")
    if doc.get("hidden"):
        raise ChallengeError(409, "Show this challenge to the team before pinning it")
    db.teams.update_one({"id": team_id}, {"$set": {"pinnedChallengeId": challenge_id, "pinnedAt": now,
                                                   "pinnedBy": actor_id, "updatedAt": now}})
    return doc


def _next_team_order(db, team_id: str) -> int:
    last = list(db.challenges.find({"scope": "team", "teamId": team_id}).sort("sortOrder", -1).limit(1))
    return (last[0].get("sortOrder", -1) + 1) if last else 0


def _team_challenge_doc(team_id: str, actor_id: str, values: Dict, sort_order: int, now, seed_key=None,
                        template_id: Optional[str] = None) -> Dict:
    import uuid
    doc = {"id": str(uuid.uuid4()), **values, "scope": "team", "teamId": team_id, "creatorId": None,
           "createdBy": actor_id, "updatedBy": actor_id, "repeatable": False, "hidden": False,
           "sortOrder": sort_order, "createdAt": now, "updatedAt": now}
    if seed_key is not None:
        doc["seedKey"] = seed_key
    if template_id is not None:
        doc["templateId"] = template_id
    return doc


TEAM_SOURCE_SCOPES = ("global", "user")


def _team_source(db, viewer: "_Viewer", source_id) -> Optional[Dict]:
    """A catalog or community challenge the actor can see, or None."""
    if not isinstance(source_id, str) or not source_id:
        return None
    source = db.challenges.find_one({"id": source_id})
    if not source or source.get("scope") not in TEAM_SOURCE_SCOPES or not viewer.can_see(source):
        return None
    return source


def team_template_ids(db, team_id: str, source_ids: Iterable) -> set:
    """Which of these sources the team already has (hidden ones count)."""
    ids = list(set(source_ids))
    if not ids:
        return set()
    return {d["templateId"] for d in db.challenges.find(
        {"scope": "team", "teamId": team_id, "templateId": {"$in": ids}}, {"templateId": 1})}


def create_team_challenge(db, team_id: str, actor_id: str, *, title, description, category, points,
                          template_id: Optional[str] = None) -> Dict:
    """
    A new team challenge from the form. With template_id (a catalog/community
    challenge the actor can see) it is a customized copy; a team holds one
    challenge per source (409 when it is already there).
    """
    from datetime import datetime
    _require_manager(db, team_id, actor_id)
    values = validate_challenge_fields(title, description, category, points)
    if template_id is not None:
        source = _team_source(db, _Viewer(db, actor_id), template_id)
        if source is None:
            raise ChallengeError(404, "Source challenge not found")
        if requires_friend(source):
            raise requires_friend_error("put on a team")
        if team_template_ids(db, team_id, [template_id]):
            raise ChallengeError(409, "This challenge is already on your team")
    doc = _team_challenge_doc(team_id, actor_id, values, _next_team_order(db, team_id), datetime.utcnow(),
                              template_id=template_id)
    db.challenges.insert_one(doc)
    return doc


def copy_to_team(db, team_id: str, actor_id: str, source_ids, *, dry_run: bool = False) -> Dict:
    """
    Copy catalog/community challenges to the team as they are, all or nothing
    (bulk endpoint with {"sourceIds": [...]}). Fields come from the source on
    the server, never from the client; each copy remembers its source as
    templateId. Same report shape as the file import.
    """
    from datetime import datetime
    errors: List[str] = []
    if not isinstance(source_ids, list) or not source_ids:
        return {"valid": False, "errors": ["'sourceIds' must be a non-empty list"], "count": 0, "created": [], "keys": []}
    if len(source_ids) > BULK_MAX:
        return {"valid": False, "errors": [f"at most {BULK_MAX} challenges per request (got {len(source_ids)})"],
                "count": len(source_ids), "created": [], "keys": []}
    viewer = _Viewer(db, actor_id)
    taken = team_template_ids(db, team_id, [s for s in source_ids if isinstance(s, str)])
    sources, seen = [], set()
    for index, source_id in enumerate(source_ids):
        where = f"sourceIds[{index}]"
        source = _team_source(db, viewer, source_id)
        if source is None:
            errors.append(f"{where}: challenge not found")
        elif requires_friend(source):
            errors.append(f"{where}: done together with a friend, so it can't be put on a team")
        elif source_id in seen:
            errors.append(f"{where}: listed twice")
        elif source_id in taken:
            errors.append(f"{where}: already on your team")
        else:
            sources.append(source)
        if isinstance(source_id, str):
            seen.add(source_id)
    if errors or dry_run:
        return {"valid": not errors, "errors": errors, "count": len(source_ids), "created": [], "keys": []}
    now = datetime.utcnow()
    order = _next_team_order(db, team_id)
    docs = []
    for offset, source in enumerate(sources):
        values = {"title": source.get("title", ""), "description": source.get("description", ""),
                  "category": source.get("category") if is_user_category(source.get("category")) else DEFAULT_CATEGORY,
                  "points": source.get("points") if is_valid_points(source.get("points")) else MIN_POINTS}
        docs.append(_team_challenge_doc(team_id, actor_id, values, order + offset, now, template_id=source["id"]))
    try:
        db.challenges.insert_many(docs, ordered=True)
    except Exception:
        db.challenges.delete_many({"id": {"$in": [d["id"] for d in docs]}})
        raise ChallengeError(409, "The challenges could not be saved; nothing was created. Please try again.")
    return {"valid": True, "errors": [], "count": len(docs), "created": [d["id"] for d in docs], "keys": []}


TEAM_EDITABLE = ("title", "description", "category", "points", "hidden")


def update_team_challenge(db, team_id: str, actor_id: str, challenge_id: str, changes: Dict) -> Dict:
    """Edit title/description/category/points or hide/unhide. Existing instances keep their copies."""
    from datetime import datetime
    _require_manager(db, team_id, actor_id)
    challenge = db.challenges.find_one({"id": challenge_id, "scope": "team", "teamId": team_id})
    if not challenge:
        raise ChallengeError(404, "Team challenge not found")
    unknown = set(changes) - set(TEAM_EDITABLE)
    if unknown:
        raise ChallengeError(422, f"Unknown fields {sorted(unknown)}. Allowed: {list(TEAM_EDITABLE)}")
    if not changes:
        raise ChallengeError(400, "No fields to update")
    update = validate_challenge_fields(changes.get("title"), changes.get("description"), changes.get("category"),
                                       changes.get("points"), partial=True)
    for field in ("title", "description", "category", "points"):
        if field in changes and changes[field] is None:
            raise ChallengeError(422, f"'{field}' can't be null")
    if "hidden" in changes:
        if not isinstance(changes["hidden"], bool):
            raise ChallengeError(422, "'hidden' must be true or false")
        update["hidden"] = changes["hidden"]
    update.update({"updatedBy": actor_id, "updatedAt": datetime.utcnow()})
    db.challenges.update_one({"id": challenge_id}, {"$set": update})
    return db.challenges.find_one({"id": challenge_id})


def delete_team_challenge(db, team_id: str, actor_id: str, challenge_id: str) -> Dict:
    """
    Delete a team challenge (who may: the same as edit/hide). It leaves the team list and the
    members' lists where it is still active; completed copies and the points earned stay (unlike
    hiding, which also drops completed ones from counts). Unpinned if pinned. Open friend
    challenges on it end at their next read (friend_challenges.settle: the challenge is gone).
    """
    from datetime import datetime
    _require_manager(db, team_id, actor_id)
    challenge = db.challenges.find_one({"id": challenge_id, "scope": "team", "teamId": team_id})
    if not challenge:
        raise ChallengeError(404, "Team challenge not found")
    removed = db.user_challenges.delete_many({"challengeId": challenge_id, "status": "active"}).deleted_count
    from challenge_social import delete_challenge_social
    delete_challenge_social(db, challenge_id)              # likes and add marks; earned points stay
    db.teams.update_one({"id": team_id, "pinnedChallengeId": challenge_id},
                        {"$set": {"pinnedChallengeId": None, "pinnedAt": None, "pinnedBy": None,
                                  "updatedAt": datetime.utcnow()}})
    db.challenges.delete_one({"id": challenge_id, "scope": "team", "teamId": team_id})
    return {"deleted": challenge_id, "removedFromLists": removed}


def reorder_team_challenges(db, team_id: str, actor_id: str, ordered_ids) -> List[Dict]:
    """Set the team's order from the FULL list of its challenge ids (hidden ones included)."""
    _require_manager(db, team_id, actor_id)
    if not isinstance(ordered_ids, list) or not all(isinstance(i, str) for i in ordered_ids):
        raise ChallengeError(422, "'ids' must be a list of challenge ids")
    if len(set(ordered_ids)) != len(ordered_ids):
        raise ChallengeError(422, "'ids' contains duplicates")
    current = {d["id"] for d in db.challenges.find({"scope": "team", "teamId": team_id}, {"id": 1})}
    if set(ordered_ids) != current:
        missing, extra = sorted(current - set(ordered_ids)), sorted(set(ordered_ids) - current)
        raise ChallengeError(422, f"'ids' must list every challenge of this team exactly once "
                                  f"(missing: {missing}, unknown: {extra})")
    for position, challenge_id in enumerate(ordered_ids):
        db.challenges.update_one({"id": challenge_id, "teamId": team_id}, {"$set": {"sortOrder": position}})
    return list_team_challenges(db, team_id, actor_id, include_hidden=True)


_NUMBERED_KEY = re.compile(r"^(.*?)(\d+)$")
AUTO_KEY_PREFIX = "T"


def next_numbered_keys(existing: Iterable, count: int) -> List[str]:
    """
    `count` new keys continuing from the highest numbered key ("M32" -> "M33",
    "M34", ...). The prefix is the one of that highest key; with no numbered
    key yet: T1, T2, ...
    """
    best_prefix, best_number = AUTO_KEY_PREFIX, 0
    for key in existing:
        match = _NUMBERED_KEY.match(key) if isinstance(key, str) else None
        if match and int(match.group(2)) > best_number:
            best_prefix, best_number = match.group(1), int(match.group(2))
    return [f"{best_prefix}{best_number + i}" for i in range(1, count + 1)]


def _assign_missing_keys(db, team_id: str, entries) -> None:
    """Entries pasted without a key get the team's next numbered keys (in place)."""
    if not isinstance(entries, list):
        return
    missing = [e for e in entries if isinstance(e, dict) and e.get("key") is None]
    if not missing:
        return
    taken = [d.get("seedKey") for d in db.challenges.find(
        {"scope": "team", "teamId": team_id, "seedKey": {"$exists": True}}, {"seedKey": 1})]
    taken += [e.get("key") for e in entries if isinstance(e, dict)]
    for entry, key in zip(missing, next_numbered_keys(taken, len(missing))):
        entry["key"] = key


def bulk_create_team_challenges(db, team_id: str, actor_id: str, body, *, dry_run: bool = False) -> Dict:
    """
    Create up to BULK_MAX team challenges from seed-format entries, all or nothing.
    Accepts {"challenges": [...]} or a whole seed document (version/categories/challenges).
    Keys are stored as seedKey (scoped to this team), so a later seed-script run updates them.
    An entry without a key gets the team's next numbered key (after the highest
    existing one, e.g. M32 -> M33). A key that already exists in this team is
    an error (bulk only creates).
    Returns {"valid", "errors", "count", "created": [ids], "keys": [per entry]}
    (created is empty on dry runs).
    """
    from datetime import datetime
    _require_manager(db, team_id, actor_id)
    if not isinstance(body, dict):
        return {"valid": False, "errors": ["the body must be a JSON object"], "count": 0, "created": [], "keys": []}
    if "sourceIds" in body:
        if set(body) != {"sourceIds"}:
            return {"valid": False, "errors": ["send either 'sourceIds' or 'challenges', not both"],
                    "count": 0, "created": [], "keys": []}
        return copy_to_team(db, team_id, actor_id, body["sourceIds"], dry_run=dry_run)
    entries = body.get("challenges")
    if isinstance(entries, list) and len(entries) <= BULK_MAX:
        _assign_missing_keys(db, team_id, entries)
    keys = [e.get("key") if isinstance(e, dict) else None for e in entries] if isinstance(entries, list) else []
    errors = validate_seed_document({k: v for k, v in body.items() if k in ("version", "categories", "challenges")})
    if isinstance(entries, list) and len(entries) > BULK_MAX:
        errors.append(f"at most {BULK_MAX} challenges per request (got {len(entries)})")
    if not errors:
        errors += profanity_errors(entries)
        keys = [e["key"] for e in entries]
        taken = {d["seedKey"] for d in db.challenges.find(
            {"scope": "team", "teamId": team_id, "seedKey": {"$in": keys}}, {"seedKey": 1})}
        errors += [f"{key}: this key already exists in the team" for key in keys if key in taken]
    count = len(entries) if isinstance(entries, list) else 0
    if errors or dry_run:
        return {"valid": not errors, "errors": errors, "count": count, "created": [], "keys": keys}

    now = datetime.utcnow()
    order = _next_team_order(db, team_id)
    docs = []
    for offset, entry in enumerate(entries):
        values = {field: entry[field].strip() if isinstance(entry[field], str) else entry[field]
                  for field in ("title", "description", "category", "points")}
        docs.append(_team_challenge_doc(team_id, actor_id, values, order + offset, now, seed_key=entry["key"]))
    try:
        db.challenges.insert_many(docs, ordered=True)
    except Exception:
        # All or nothing: remove whatever part of this batch got in (e.g. a concurrent duplicate key).
        db.challenges.delete_many({"id": {"$in": [d["id"] for d in docs]}})
        raise ChallengeError(409, "The challenges could not be saved; nothing was created. Please try again.")
    return {"valid": True, "errors": [], "count": len(docs), "created": [d["id"] for d in docs], "keys": keys}


# ======================== TEAM CLEANUP ========================

def remove_team_instances(db, team_id: str, user_id: Optional[str] = None) -> int:
    """
    Leaving / being removed from a team (or the team going away) removes the
    user's UNCOMPLETED instances of that team's challenges. Completed ones and
    earned points stay.
    """
    query = {"sourceTeamId": team_id, "status": "active"}
    if user_id:
        query["userId"] = user_id
    # M7c: their pending suggestions to this team go too (all of them when the team goes).
    from suggestion_system import remove_member_suggestions
    remove_member_suggestions(db, team_id, user_id)
    return db.user_challenges.delete_many(query).deleted_count


def delete_team_challenges(db, team_id: str) -> int:
    """When a team is deleted: drop its uncompleted instances and its challenges."""
    remove_team_instances(db, team_id)
    return db.challenges.delete_many({"scope": "team", "teamId": team_id}).deleted_count


# ======================== SUGGESTIONS ========================

SUGGESTION_DEFAULT = 3
SUGGESTION_MAX = 10


def suggest_challenges(db, user_id: str, *, category: Optional[str] = None, limit: int = SUGGESTION_DEFAULT,
                       rng=None) -> List[Dict]:
    """
    A few random catalog and team challenges the user hasn't added yet (in any
    status), never hidden ones, optionally from one category.
    """
    import random
    if category is not None and not is_valid_category(category):
        raise ChallengeError(422, f"Invalid category '{category}'. Allowed: {sorted(CATEGORY_KEYS)}")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= SUGGESTION_MAX:
        raise ChallengeError(422, f"'limit' must be 1-{SUGGESTION_MAX}")
    team_id = user_team_id(db, user_id)
    query = {"hidden": {"$ne": True}, "requiresFriend": {"$ne": True}, "$or": [{"scope": "global"}]}
    if team_id:
        query["$or"].append({"scope": "team", "teamId": team_id})
    if category:
        query["category"] = category
    added = {d["challengeId"] for d in db.user_challenges.find({"userId": user_id}, {"challengeId": 1})}
    candidates = [d for d in db.challenges.find(query) if d["id"] not in added]
    picked = (rng or random).sample(candidates, k=min(limit, len(candidates)))
    attribution = Attribution(db, user_id)
    return [public_challenge(d, attribution=attribution) for d in picked]


# ======================== MODERATION ========================

def report_snapshot(db, challenge_id: str) -> Optional[Dict]:
    """
    What a report about a challenge stores, taken from the database (never from
    the client): the text as it was when reported, its scope and its owner.
    """
    doc = db.challenges.find_one({"id": challenge_id})
    if not doc:
        return None
    return {
        "challengeId": doc["id"],
        "title": doc.get("title", ""),
        "description": doc.get("description", ""),
        "scope": doc.get("scope"),
        "teamId": doc.get("teamId"),
        "creatorId": doc.get("creatorId"),
        "hidden": bool(doc.get("hidden")),
    }


# ======================== COMPLETED CHALLENGES (profiles, ranking, export, calendar) ========================

def all_hidden_challenge_ids(db) -> List[str]:
    """Hidden challenges are few (moderation); used to filter derived lists and counts."""
    return [d["id"] for d in db.challenges.find({"hidden": True}, {"id": 1})]


def _completed_query(user_id: str, hidden: Iterable, since=None) -> Dict:
    query = {"userId": user_id, "status": "completed"}
    hidden = list(hidden)
    if hidden:
        query["challengeId"] = {"$nin": hidden}
    if since is not None:
        query["completedAt"] = {"$gte": since}
    return query


def count_completed(db, user_id: str, *, since=None, hidden: Optional[Iterable] = None) -> int:
    hidden = all_hidden_challenge_ids(db) if hidden is None else hidden
    return db.user_challenges.count_documents(_completed_query(user_id, hidden, since))


def completed_counts_by_user(db, user_ids: Optional[Iterable[str]] = None) -> Dict[str, int]:
    match = {"status": "completed"}
    hidden = all_hidden_challenge_ids(db)
    if hidden:
        match["challengeId"] = {"$nin": hidden}
    if user_ids is not None:
        match["userId"] = {"$in": list(user_ids)}
    return {d["_id"]: d["count"] for d in db.user_challenges.aggregate(
        [{"$match": match}, {"$group": {"_id": "$userId", "count": {"$sum": 1}}}])}


def completed_entry(instance: Dict, *, owner_view: bool,
                    attribution: Optional[Attribution] = None) -> Dict:
    """One row of a profile's completed-challenges list (with who made the challenge)."""
    entry = {
        "id": instance["id"],
        "challengeId": instance["challengeId"],
        "title": instance.get("title", ""),
        "category": instance.get("category", DEFAULT_CATEGORY),
        "pointsEarned": int(instance.get("pointsAwarded") or 0),
        "completedAt": instance.get("completedAt"),
        "completionLocalDate": instance.get("completionLocalDate"),
        "sourceScope": instance.get("sourceScope"),
        "sourceCreatorId": instance.get("sourceCreatorId"),
        "sourceTeamId": instance.get("sourceTeamId"),
    }
    if owner_view:
        entry["photoRef"] = instance.get("photoRef")     # device-only, owner only
    if attribution is not None:
        attribution.instance(entry)
    return entry


COMPLETED_PAGE_DEFAULT = 10
COMPLETED_PAGE_MAX = 50


def list_completed(db, user_id: str, *, owner_view: bool, cursor: Optional[str] = None,
                   limit: int = COMPLETED_PAGE_DEFAULT, viewer_id: Optional[str] = None) -> Dict:
    """
    Completed challenges, newest first, keyset-paginated on (completedAt, id).
    Instances of hidden challenges are left out. Returns {"challenges", "nextCursor"}.
    """
    import base64
    from datetime import datetime

    if not isinstance(limit, int) or not 1 <= limit <= COMPLETED_PAGE_MAX:
        raise ChallengeError(422, f"'limit' must be 1-{COMPLETED_PAGE_MAX}")
    query = _completed_query(user_id, all_hidden_challenge_ids(db))
    if cursor:
        try:
            stamp, last_id = base64.urlsafe_b64decode(cursor.encode()).decode().rsplit("|", 1)
            when = datetime.fromisoformat(stamp)
        except Exception:
            raise ChallengeError(422, "Invalid cursor")
        query["$or"] = [{"completedAt": {"$lt": when}}, {"completedAt": when, "id": {"$lt": last_id}}]
    rows = list(db.user_challenges.find(query).sort([("completedAt", -1), ("id", -1)]).limit(limit + 1))
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        next_cursor = base64.urlsafe_b64encode(f"{last['completedAt'].isoformat()}|{last['id']}".encode()).decode()
    # Who made each challenge, as the viewer (default: the owner) may see it.
    attribution = Attribution(db, viewer_id or user_id)
    entries = [completed_entry(r, owner_view=owner_view, attribution=attribution) for r in rows]
    if owner_view:                                   # 2.1: who I did a friend challenge with (owner only)
        import friend_challenges
        people = friend_challenges._People(db, user_id)
        for entry, row in zip(entries, rows):
            if row.get("friendChallengeId"):
                entry["friendChallenge"] = friend_challenges.instance_friend(db, row, people)
    return {"challenges": entries, "nextCursor": next_cursor}


def calendar_challenge_counts(db, user_id: str, year: int, month: int) -> List[Dict]:
    """Per day of the month: challenges planned on it and challenges completed on it."""
    import calendar
    _, last_day = calendar.monthrange(year, month)
    start, end = f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"
    hidden = all_hidden_challenge_ids(db)
    base = {"userId": user_id}
    if hidden:
        base["challengeId"] = {"$nin": hidden}
    days: Dict[str, Dict[str, int]] = {}
    for inst in db.user_challenges.find({**base, "plannedDate": {"$gte": start, "$lte": end}}, {"plannedDate": 1}):
        days.setdefault(inst["plannedDate"], {"plannedCount": 0, "completedCount": 0})["plannedCount"] += 1
    for inst in db.user_challenges.find({**base, "status": "completed",
                                         "completionLocalDate": {"$gte": start, "$lte": end}},
                                        {"completionLocalDate": 1}):
        days.setdefault(inst["completionLocalDate"], {"plannedCount": 0, "completedCount": 0})["completedCount"] += 1
    return [{"date": day, **counts} for day, counts in sorted(days.items())]


def export_completed(db, user_id: str, year: int, month: int) -> List[Dict]:
    """Completed challenges whose completion day falls in the month (owner view, oldest first)."""
    import calendar
    _, last_day = calendar.monthrange(year, month)
    start, end = f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"
    query = _completed_query(user_id, all_hidden_challenge_ids(db))
    query["completionLocalDate"] = {"$gte": start, "$lte": end}
    rows = db.user_challenges.find(query).sort([("completionLocalDate", 1), ("completedAt", 1)])
    return [completed_entry(r, owner_view=True) for r in rows]

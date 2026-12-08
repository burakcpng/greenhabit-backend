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

from typing import Dict, List, Optional, Tuple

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
    ("other", "Other"),
]
CATEGORY_KEYS = frozenset(key for key, _ in CHALLENGE_CATEGORIES)
DEFAULT_CATEGORY = "other"

# ======================== LIMITS ========================

TITLE_MAX = 200          # same limits as tasks
DESCRIPTION_MAX = 1000
MIN_POINTS = 1
MAX_POINTS = 10
SEED_KEY_MAX = 64
BULK_MAX = 100           # POST /teams/{id}/challenges/bulk


def categories_payload() -> List[Dict]:
    return [{"key": key, "name": name} for key, name in CHALLENGE_CATEGORIES]


def is_valid_category(value) -> bool:
    return isinstance(value, str) and value in CATEGORY_KEYS


def is_valid_points(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and MIN_POINTS <= value <= MAX_POINTS


# ======================== SEED / BULK FILE VALIDATION ========================

def validate_challenge_entries(entries, *, require_keys: bool = True) -> List[str]:
    """
    Validate a list of {key, category, points, title, description} entries
    (seed files and team bulk uploads). Returns human-readable errors; empty = valid.
    Profanity is checked separately by callers that accept user input.
    """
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
        if not is_valid_category(entry.get("category")):
            errors.append(f"{where}: unknown category {entry.get('category')!r}; "
                          f"allowed: {sorted(CATEGORY_KEYS)}")
        if not is_valid_points(entry.get("points")):
            errors.append(f"{where}: 'points' must be an integer {MIN_POINTS}-{MAX_POINTS}, "
                          f"got {entry.get('points')!r}")
        for field, limit in (("title", TITLE_MAX), ("description", DESCRIPTION_MAX)):
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{where}: '{field}' must be non-empty text")
            elif len(value) > limit:
                errors.append(f"{where}: '{field}' is longer than {limit} characters")
        unknown = set(entry) - {"key", "category", "points", "title", "description"}
        if unknown:
            errors.append(f"{where}: unknown fields {sorted(unknown)}")
    return errors


def validate_seed_document(doc, *, check_category_list: bool = True) -> List[str]:
    """Validate a whole seed file: {"version", "categories": [...], "challenges": [...]}."""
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
            if file_pairs != CHALLENGE_CATEGORIES:
                errors.append("'categories' does not match the server's category list "
                              f"{CHALLENGE_CATEGORIES} (update challenge_system.CHALLENGE_CATEGORIES "
                              "and the file together)")
    if "challenges" in doc:
        errors.extend(validate_challenge_entries(doc.get("challenges")))
    return errors


def clean_text(value: Optional[str]) -> str:
    return (value or "").strip()


# ======================== COLLECTIONS AND INDEXES ========================
#
# challenges
#   id, seedKey (seeded only, internal), title, description, points (1-10),
#   category, scope ("global"|"team"|"user"), teamId (team), creatorId (user),
#   createdBy/updatedBy (team: who created/edited it, internal audit),
#   templateId (user: catalog challenge it started from), repeatable (False),
#   hidden (False), sortOrder (global: file order; team: admin order),
#   createdAt, updatedAt
#
# user_challenges (a challenge in a user's list = "instance")
#   id, userId, challengeId, cycle (0; reserved for repeatable challenges),
#   sourceScope, sourceTeamId, sourceCreatorId, title/description/category/points
#   (copied when added, frozen), status ("active"|"completed"), addedAt,
#   plannedDate, time, reminderOffsets, habitId, habitLinkedAt, targetCount,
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


def load_seed_file(path: str) -> Tuple[Optional[dict], List[str]]:
    import json
    try:
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
    except FileNotFoundError:
        return None, [f"file not found: {path}"]
    except json.JSONDecodeError as e:
        return None, [f"invalid JSON in {path}: line {e.lineno}, column {e.colno}: {e.msg}"]
    errors = validate_seed_document(doc)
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
        current = existing.get(key)
        if current is None:
            report["created"].append(key)
            if apply:
                doc = {"id": str(uuid.uuid4()), "seedKey": key, **values, **base,
                       "creatorId": None, "repeatable": False, "hidden": False,
                       "createdAt": now, "updatedAt": now}
                if scope == "team":
                    doc.update({"sortOrder": next_team_order, "createdBy": SEED_ACTOR, "updatedBy": SEED_ACTOR})
                    next_team_order += 1
                else:
                    doc["sortOrder"] = position
                db.challenges.insert_one(doc)
            continue

        changes = {field: values[field] for field in _SEEDED_FIELDS if current.get(field) != values[field]}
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

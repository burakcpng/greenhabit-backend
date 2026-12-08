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

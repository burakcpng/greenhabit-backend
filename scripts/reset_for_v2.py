#!/usr/bin/env python3
"""
One-off database cleanup for the v2 overhaul (CO₂/Learn removed, challenges added).

Always (with --confirm):
  drops the collections nothing uses any more:
    ef_transport, ef_spend          (CO₂ calculator factors)
    learning                        (Learn articles)
    invitations, achievements,      (legacy, never written by the server)
    streak_data
  `shared_tasks` is NOT dropped: share links (/share) still use it.

With --wipe-user-data (and --confirm), also starts everyone fresh:
  deletes all documents in tasks, habits, habit_completions, task_likes,
  task_adds, task_shares, team_task_shares, user_challenges (everyone's
  challenge lists) and points_ledger (all points);
  deletes user-created challenges (scope "user"). The general catalog and
  team challenges are NEVER deleted;
  resets every user_profiles document: unlockedAchievements [], streaks 0,
  and removes the pre-v2 point fields (totalPoints, level, tasksCompleted).
  Accounts, display names, bios, follows, privacy, blocks, teams, team
  members, invitations and device tokens are kept. streakVersion is kept on
  purpose: it is the streak write guard (compare-and-swap counter).

Without --confirm nothing is changed: the script only prints what it would do.

Usage (from the backend repo root, e.g. ~/Developer/greenhabit-backend):
  MONGO_URL=... DB_NAME=GreenHabit_db python3 scripts/reset_for_v2.py
  MONGO_URL=... DB_NAME=GreenHabit_db python3 scripts/reset_for_v2.py --confirm
  MONGO_URL=... DB_NAME=GreenHabit_db python3 scripts/reset_for_v2.py --wipe-user-data --confirm
"""

import argparse
import os
import sys
from typing import Dict, List
from urllib.parse import urlsplit

DROP_COLLECTIONS = [
    "ef_transport",
    "ef_spend",
    "learning",
    "invitations",
    "achievements",
    "streak_data",
]

WIPE_COLLECTIONS = [
    "tasks",
    "habits",
    "habit_completions",
    "task_likes",
    "task_adds",
    "task_shares",
    "team_task_shares",
    "user_challenges",      # v2: everyone's challenge lists
    "points_ledger",        # v2: all points
    "user_badges",          # v2: badges (old unlocks are dropped)
]

# v2: only user-created challenges are user data; catalog and team challenges stay.
USER_CHALLENGES_FILTER = {"scope": "user"}

# Pre-v2 point fields: points now live only in the ledger.
PROFILE_LEGACY_FIELDS = ("totalPoints", "level", "tasksCompleted", "totalTasksCompleted")

PROFILE_RESET = {
    "unlockedAchievements": [],
    "currentStreak": 0,
    "longestStreak": 0,
    "lastCompletedLocalDate": None,
}


def plan_actions(db, wipe_user_data: bool) -> List[Dict]:
    """What the script would do, with current document counts. Reads only."""
    existing = set(db.list_collection_names())
    actions = []
    for name in DROP_COLLECTIONS:
        actions.append({
            "kind": "drop",
            "collection": name,
            "count": db[name].count_documents({}) if name in existing else 0,
            "exists": name in existing,
        })
    if wipe_user_data:
        for name in WIPE_COLLECTIONS:
            actions.append({
                "kind": "delete_all",
                "collection": name,
                "count": db[name].count_documents({}) if name in existing else 0,
                "exists": name in existing,
            })
        actions.append({
            "kind": "delete_user_challenges",
            "collection": "challenges",
            "count": db["challenges"].count_documents(USER_CHALLENGES_FILTER) if "challenges" in existing else 0,
            "exists": "challenges" in existing,
        })
        actions.append({
            "kind": "reset_profiles",
            "collection": "user_profiles",
            "count": db["user_profiles"].count_documents({}) if "user_profiles" in existing else 0,
            "exists": "user_profiles" in existing,
        })
    return actions


def describe(action: Dict) -> str:
    name, count = action["collection"], action["count"]
    if not action["exists"]:
        return f"  - {name}: not present, nothing to do"
    if action["kind"] == "drop":
        return f"  - DROP collection {name} ({count} documents)"
    if action["kind"] == "delete_all":
        return f"  - DELETE all {count} documents in {name} (collection and indexes kept)"
    if action["kind"] == "delete_user_challenges":
        return f"  - DELETE {count} user-created challenges (catalog and team challenges kept)"
    return f"  - RESET points, level, achievements and streaks on {count} {name} documents"


def apply_actions(db, actions: List[Dict]) -> None:
    for action in actions:
        if not action["exists"]:
            continue
        name = action["collection"]
        if action["kind"] == "drop":
            db.drop_collection(name)
        elif action["kind"] == "delete_all":
            db[name].delete_many({})
        elif action["kind"] == "delete_user_challenges":
            db[name].delete_many(dict(USER_CHALLENGES_FILTER))
        elif action["kind"] == "reset_profiles":
            db[name].update_many({}, {"$set": dict(PROFILE_RESET),
                                      "$unset": {field: "" for field in PROFILE_LEGACY_FIELDS}})
        print(f"  done: {describe(action).strip()}")


def _redacted_host(mongo_url: str) -> str:
    """Host part of the URL without credentials, for the confirmation printout."""
    try:
        return urlsplit(mongo_url).hostname or "(unknown host)"
    except ValueError:
        return "(unparseable URL)"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="GreenHabit v2 database cleanup (step 1).")
    parser.add_argument("--wipe-user-data", action="store_true",
                        help="also delete all tasks/habits/social task data and reset profile points")
    parser.add_argument("--confirm", action="store_true",
                        help="actually apply the changes (default: print the plan only)")
    args = parser.parse_args(argv)

    mongo_url = os.getenv("MONGO_URL")
    db_name = os.getenv("DB_NAME", "GreenHabit_db")
    if not mongo_url:
        print("MONGO_URL is not set. Nothing done.", file=sys.stderr)
        return 2

    from pymongo import MongoClient
    client = MongoClient(mongo_url, serverSelectionTimeoutMS=5000)
    db = client[db_name]

    actions = plan_actions(db, args.wipe_user_data)
    print(f"Target: host {_redacted_host(mongo_url)}, database '{db_name}'")
    print("Plan:" + (" (including --wipe-user-data)" if args.wipe_user_data else ""))
    for action in actions:
        print(describe(action))
    print("  - shared_tasks is kept (share links still use it)")

    if not args.confirm:
        print("\nDry run only. Re-run with --confirm to apply.")
        return 0

    print("\nApplying...")
    apply_actions(db, actions)
    print("Finished.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

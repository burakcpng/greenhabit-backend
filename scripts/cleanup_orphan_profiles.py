#!/usr/bin/env python3
"""
Removes profile leftovers that have no account behind them, and extra copies of a profile.

1. Orphans: a user_profiles document whose userId has no users document (the account was
   deleted, but an older deletion path left the profile). Every request with such an id is
   refused by the account check, but the profile still shows up in search. For each orphan
   id this deletes its rows in the profile-side collections below.
   Team membership or a team it created is NOT handled here: if an orphan has any, the
   script stops (STOP line) and writes nothing.
2. Duplicates: an account with more than one user_profiles document. The copy kept is
   the one `db.user_profiles.find_one({"userId": ...})` returns: the exact query every
   server read and update uses (no sort, no userId index, so MongoDB's storage order
   decides, which isn't necessarily the oldest _id). The app has been showing and
   updating that copy, so nothing visible changes. The others are deleted.

Prints counts and field names only: never names, emails or other profile values.
--show-duplicates additionally prints, for your own terminal only, each copy's
displayName, createdAt and updatedAt, and which copy is kept.
Dry run by default; --confirm writes.

Usage (from the backend repo root, e.g. ~/Developer/greenhabit-backend):
  MONGO_URL=... DB_NAME=GreenHabit_db python3 scripts/cleanup_orphan_profiles.py            # dry run
  MONGO_URL=... DB_NAME=GreenHabit_db python3 scripts/cleanup_orphan_profiles.py --confirm  # write
"""

import argparse
import os
import sys
from typing import Dict, List
from urllib.parse import urlsplit

# (collection, field(s) holding the user id) for an orphan's leftover rows.
ORPHAN_ROWS = [
    ("user_profiles", ["userId"]),
    ("user_privacy", ["userId"]),
    ("preferences", ["userId"]),
    ("notification_prefs", ["userId"]),
    ("device_tokens", ["userId"]),
    ("user_badges", ["userId"]),
    ("user_challenges", ["userId"]),
    ("points_ledger", ["userId"]),
    ("follows", ["followerId", "followedId"]),
    ("user_blocks", ["blockerUserId", "blockedUserId"]),
]


def _filter(fields: List[str], ids: List[str]) -> Dict:
    if len(fields) == 1:
        return {fields[0]: {"$in": ids}}
    return {"$or": [{f: {"$in": ids}} for f in fields]}


def plan(db) -> Dict:
    """Reads only."""
    accounts = {u["userId"] for u in db.users.find({}, {"userId": 1}) if u.get("userId")}
    by_user: Dict[str, List] = {}
    for p in db.user_profiles.find({}, {"userId": 1}).sort("_id", 1):
        by_user.setdefault(p.get("userId"), []).append(p["_id"])
    orphans = sorted((uid for uid in by_user if uid not in accounts), key=str)
    duplicates = {uid: ids for uid, ids in by_user.items() if uid in accounts and len(ids) > 1}

    rows = {name: (db[name].count_documents(_filter(fields, orphans)) if orphans else 0)
            for name, fields in ORPHAN_ROWS}
    stops = []
    if orphans:
        members = db.team_members.count_documents({"userId": {"$in": orphans}})
        created = db.teams.count_documents({"creatorId": {"$in": orphans}})
        if members or created:
            stops.append(f"STOP: orphans are in {members} team membership(s) and created {created} team(s); "
                         "not handled by this script.")

    diffs = []
    for uid, ids in duplicates.items():
        docs = [db.user_profiles.find_one({"_id": i}) or {} for i in ids]
        keys = set().union(*(d.keys() for d in docs)) - {"_id"}
        differing = sorted(k for k in keys if len({repr(d.get(k)) for d in docs}) > 1)
        keep = db.user_profiles.find_one({"userId": uid}, {"_id": 1})["_id"]   # the server's query
        diffs.append({"copies": len(ids), "keep_id": keep, "extra_ids": [i for i in ids if i != keep],
                      "differing_fields": differing, "docs": docs})
    return {"accounts": len(accounts), "profiles": sum(len(v) for v in by_user.values()),
            "orphans": orphans, "orphan_rows": rows, "duplicates": diffs, "stops": stops}


def describe(p: Dict) -> List[str]:
    lines = [f"{p['accounts']} accounts, {p['profiles']} profiles",
             f"Orphan profiles (no account): {len(p['orphans'])}"]
    if p["orphans"]:
        found = [f"{n} {name}" for name, n in p["orphan_rows"].items() if n]
        lines.append("  would delete: " + (", ".join(found) or "nothing"))
    lines.append(f"Accounts with more than one profile: {len(p['duplicates'])}")
    for i, d in enumerate(p["duplicates"], 1):
        fields = ", ".join(d["differing_fields"]) or "none (identical copies)"
        position = [doc.get("_id") for doc in d["docs"]].index(d["keep_id"]) + 1
        lines.append(f"  #{i}: {d['copies']} copies; keep copy {position} of {d['copies']} by age "
                     f"(the one the server reads), delete {len(d['extra_ids'])}. Fields that differ: {fields}")
    lines.extend(p["stops"])
    return lines


def show_duplicates(p: Dict) -> List[str]:
    """Profile values, for the operator's own terminal only (--show-duplicates)."""
    lines = []
    for i, d in enumerate(p["duplicates"], 1):
        lines.append(f"  #{i}:")
        for n, doc in enumerate(d["docs"], 1):
            mark = "KEEP (the server reads this one)" if doc.get("_id") == d["keep_id"] else "delete"
            lines.append(f"    copy {n} (by age): displayName={doc.get('displayName')!r} "
                         f"createdAt={doc.get('createdAt')} updatedAt={doc.get('updatedAt')}  -> {mark}")
    return lines


def apply(db, p: Dict) -> Dict:
    if p["stops"]:
        raise SystemExit("\n".join(p["stops"]) + "\nNothing was written.")
    deleted = {}
    if p["orphans"]:
        for name, fields in ORPHAN_ROWS:
            deleted[name] = db[name].delete_many(_filter(fields, p["orphans"])).deleted_count
    extra = [i for d in p["duplicates"] for i in d["extra_ids"]]
    deleted["duplicate profiles"] = (
        db.user_profiles.delete_many({"_id": {"$in": extra}}).deleted_count if extra else 0)
    return deleted


def main(argv=None, db=None) -> int:
    parser = argparse.ArgumentParser(description="Remove orphan and duplicate user profiles.")
    parser.add_argument("--confirm", action="store_true", help="write (default: dry run)")
    parser.add_argument("--show-duplicates", action="store_true",
                        help="also print each duplicate copy's displayName and dates (your terminal only)")
    args = parser.parse_args(argv)
    if db is None:
        url = os.getenv("MONGO_URL")
        if not url:
            print("MONGO_URL is not set. Nothing done.", file=sys.stderr)
            return 2
        from pymongo import MongoClient
        name = os.getenv("DB_NAME", "GreenHabit_db")
        db = MongoClient(url, serverSelectionTimeoutMS=10000)[name]
        print(f"Target: host {urlsplit(url).hostname or '(unknown host)'}, database '{name}'")
    p = plan(db)
    for line in describe(p):
        print(line)
    if args.show_duplicates:
        for line in show_duplicates(p):
            print(line)
    if p["stops"]:
        print("Nothing was written.")
        return 1
    if not args.confirm:
        print("\nDry run only. Re-run with --confirm to apply.")
        return 0
    deleted = apply(db, p)
    print("Deleted: " + (", ".join(f"{n} {k}" for k, n in deleted.items() if n) or "nothing"))
    print("Finished.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

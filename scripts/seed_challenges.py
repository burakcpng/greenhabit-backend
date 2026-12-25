#!/usr/bin/env python3
"""
Seed (or re-seed) the general challenge catalog from seed/challenges_general.json.

  - Validates the whole file first (unique keys, known categories, points 1-10,
    non-empty title/description, length limits, profanity) and stops with a
    clear message on any problem.
  - Idempotent: challenges are matched by their seed key (G1, G2, ...). New keys
    are created, changed ones updated; nothing else is touched.
  - A key that is in the database but no longer in the file is reported, never
    deleted.
  - Users' lists keep the title/points they copied when they added a challenge.

Dry run by default; --confirm writes.

Usage (from the backend repo root, e.g. ~/Developer/greenhabit-backend):
  MONGO_URL=... DB_NAME=GreenHabit_db python3 scripts/seed_challenges.py
  MONGO_URL=... DB_NAME=GreenHabit_db python3 scripts/seed_challenges.py --confirm
"""

import argparse
import os
import sys
from urllib.parse import urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import challenge_system  # noqa: E402

DEFAULT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "seed", "challenges_general.json")


def _connect():
    mongo_url = os.getenv("MONGO_URL")
    if not mongo_url:
        return None, None, None
    from pymongo import MongoClient
    db_name = os.getenv("DB_NAME", "GreenHabit_db")
    client = MongoClient(mongo_url, serverSelectionTimeoutMS=5000)
    host = urlsplit(mongo_url).hostname or "(unknown host)"
    return client[db_name], host, db_name


def main(argv=None, db=None) -> int:
    parser = argparse.ArgumentParser(description="Seed the general challenge catalog.")
    parser.add_argument("--file", default=DEFAULT_FILE, help="seed file (default: seed/challenges_general.json)")
    parser.add_argument("--confirm", action="store_true", help="write the changes (default: dry run)")
    args = parser.parse_args(argv)

    doc, errors = challenge_system.load_seed_file(args.file, allow_friend=True)
    if errors:
        print(f"Seed file is invalid ({len(errors)} problem(s)); nothing was written:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    entries = doc["challenges"]

    if db is None:
        db, host, db_name = _connect()
        if db is None:
            print("MONGO_URL is not set. Nothing done.", file=sys.stderr)
            return 2
        print(f"Target: host {host}, database '{db_name}'")
    challenge_system.ensure_challenge_indexes(db)

    report = challenge_system.upsert_seed(db, entries, scope="global", apply=args.confirm)
    print(f"General catalog ({len(entries)} challenges in {os.path.basename(args.file)}, version {doc.get('version')}):")
    print(challenge_system.format_seed_report(report, applied=args.confirm))
    if not args.confirm:
        print("\nDry run only. Re-run with --confirm to apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

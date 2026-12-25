#!/usr/bin/env python3
"""
Seed (or re-seed) one team's challenges from a JSON file in the same format as
seed/challenges_general.json (keys like M1, M2, ...). Keep the file outside the repo.

  - Validates the file first (same rules as the general seed, plus profanity)
    and checks that the team exists.
  - Idempotent per team: matched by the seed key within that team. New keys are
    appended to the end of the team's list; existing ones are updated in place
    (their position, hidden flag and creation date are kept).
  - Keys that are in the database but not in the file are reported, never deleted.

Dry run by default; --confirm writes.

Usage (from the backend repo root, e.g. ~/Developer/greenhabit-backend):
  MONGO_URL=... DB_NAME=GreenHabit_db python3 scripts/seed_team_challenges.py --team-id <id> --file <path>
  MONGO_URL=... DB_NAME=GreenHabit_db python3 scripts/seed_team_challenges.py --team-id <id> --file <path> --confirm
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import challenge_system  # noqa: E402
from seed_challenges import _connect  # noqa: E402


def main(argv=None, db=None) -> int:
    parser = argparse.ArgumentParser(description="Seed one team's challenges.")
    parser.add_argument("--team-id", required=True, help="the team's id")
    parser.add_argument("--file", required=True, help="team seed file (same format as the general seed)")
    parser.add_argument("--confirm", action="store_true", help="write the changes (default: dry run)")
    args = parser.parse_args(argv)

    doc, errors = challenge_system.load_seed_file(args.file)
    if errors:
        print(f"Team seed file is invalid ({len(errors)} problem(s)); nothing was written:", file=sys.stderr)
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

    team = db.teams.find_one({"id": args.team_id})
    if not team:
        print(f"Team '{args.team_id}' not found. Nothing done.", file=sys.stderr)
        return 1
    challenge_system.ensure_challenge_indexes(db)

    report = challenge_system.upsert_seed(db, entries, scope="team", team_id=args.team_id, apply=args.confirm)
    print(f"Team '{team.get('name')}' ({args.team_id}): {len(entries)} challenges in {os.path.basename(args.file)}")
    print(challenge_system.format_seed_report(report, applied=args.confirm))
    if not args.confirm:
        print("\nDry run only. Re-run with --confirm to apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

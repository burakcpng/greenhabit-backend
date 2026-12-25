#!/usr/bin/env python3
"""
Send last week's team summary push ("Your team's week") to every team that
had activity, once per team and week (team_weekly_summaries decides; a team
that already got this week's summary, e.g. because someone opened the team
feed, is skipped). Members who turned "Weekly team summary" off or muted the
team get nothing.

Meant for a weekly job (e.g. a Render cron job on Monday morning UTC). Dry run
by default: lists what would be sent and writes nothing; --confirm sends.

Usage (from the backend repo root, e.g. ~/Developer/greenhabit-backend):
  MONGO_URL=... DB_NAME=GreenHabit_db python3 scripts/send_weekly_team_summaries.py
  MONGO_URL=... DB_NAME=GreenHabit_db python3 scripts/send_weekly_team_summaries.py --confirm
"""

import argparse
import asyncio
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import team_feed  # noqa: E402


def preview(db, now: datetime) -> list:
    week, start, end = team_feed.last_week(now)
    rows = []
    for team in db.teams.find({}, {"id": 1, "name": 1}):
        if not team_feed.weekly_summary_due(db, team["id"], now):
            continue
        summary = team_feed.summary_for(db, team["id"], start, end)
        if summary:
            rows.append((team["id"], team_feed.summary_text(team.get("name") or "Your team", summary)))
    return rows


def main(argv=None, db=None, now: datetime = None) -> int:
    parser = argparse.ArgumentParser(description="Send last week's team summaries.")
    parser.add_argument("--confirm", action="store_true", help="send (default: dry run)")
    args = parser.parse_args(argv)
    if db is None:
        from seed_challenges import _connect
        db = _connect()
    moment = now or datetime.utcnow()
    week, _, _ = team_feed.last_week(moment)
    rows = preview(db, moment)
    print(f"Week {week}: {len(rows)} team(s) with a summary to send.")
    for team_id, text in rows:
        print(f"  {team_id}: {text}")
    if not args.confirm:
        print("Dry run: nothing sent. Add --confirm to send.")
        return 0
    sent = asyncio.run(team_feed.send_all_weekly_summaries(db, moment))
    print(f"Sent to {sent} team(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())

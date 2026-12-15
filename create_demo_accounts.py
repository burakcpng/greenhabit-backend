"""
create_demo_accounts.py
Creates the two demo accounts for App Store review (v2 content).

  reviewer@greenhabit.app  — the account Apple signs in with: completed and
                             active catalog challenges (points come from the
                             ledger), a few plain tasks (no points).
  demouser@greenhabit.app  — public profile, a few completions, and two
                             community challenges of its own, so the reviewer
                             can try Report challenge and Block user.

Neither account is a moderator: the reviewer must see what any user sees
(moderators bypass the profile block checks).

Idempotent: stable ids, safe to run again (an existing password is replaced
by the new DEMO_PASSWORD). Run scripts/seed_challenges.py --confirm first.

The ids end in -002: the -001 accounts used a password that leaked, and a
session token is a signed user id, so new ids keep any token issued to the old
accounts from ever matching an account again. If an account with a demo email
but another id still exists, the script stops: remove it first
(remove_demo_accounts.py --confirm).

Dry run by default (checks everything, writes nothing); --confirm writes.

Usage (DEMO_PASSWORD is required, at least 12 characters; it is never printed):
    MONGO_URL="..." DB_NAME="GreenHabit_db" DEMO_PASSWORD="..." python3 create_demo_accounts.py            # dry run
    MONGO_URL="..." DB_NAME="GreenHabit_db" DEMO_PASSWORD="..." python3 create_demo_accounts.py --confirm  # write
"""

import os
import sys
from datetime import datetime, timedelta
from typing import Dict, List, Optional

MIN_PASSWORD_LENGTH = 12

REVIEWER = {
    "userId": "demo-reviewer-002", "email": "reviewer@greenhabit.app",
    "username": "eco_reviewer", "displayName": "App Review", "createdDaysAgo": 30,
    "completed": [f"G{i}" for i in range(1, 9)],          # 8 completed catalog challenges
    "active": ["G9", "G10", "G11"],                         # on the list, G9 planned today
    "tasks": [
        # (category, title, days_ago, done)
        ("physical", "Stretch for 10 minutes", 0, False),
        ("social_home", "Call grandma", 0, False),
        ("calm_mental", "Read 20 pages", 1, True),
        ("food_cooking", "Plan this week's meals", 2, True),
        ("social_home", "Water the plants", 3, True),
        ("travel_culture", "Book the train for the weekend trip", 5, True),
    ],
    "own": [],
}

EXPLORER = {
    "userId": "demo-explorer-002", "email": "demouser@greenhabit.app",
    "username": "green_explorer", "displayName": "Demo Explorer", "createdDaysAgo": 20,
    "completed": [f"G{i}" for i in range(12, 17)],
    "active": [],
    "tasks": [
        ("physical", "Morning run", 1, True),
        ("calm_mental", "Ten minutes without the phone", 2, True),
    ],
    # Community challenges by this account (scope "user"): the reviewer can report them
    # and block their creator.
    "own": [
        ("sunrise", "Watch the sunrise from a hill",
         "Get up before dawn, walk up the nearest hill and watch the sun rise.", "night_nature_camping", 5),
        ("new-dish", "Cook a dish from another country",
         "Pick a country you have never cooked from and make one of its classic dishes.", "food_cooking", 4),
    ],
}


def require_password(env: Dict[str, str]) -> str:
    """DEMO_PASSWORD must be set (no fallback in code) and at least MIN_PASSWORD_LENGTH long."""
    password = env.get("DEMO_PASSWORD", "")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SystemExit(f"Set DEMO_PASSWORD (at least {MIN_PASSWORD_LENGTH} characters). Nothing was written.")
    return password


def _catalog_challenge(db, key: str) -> Dict:
    challenge = db.challenges.find_one({"scope": "global", "seedKey": key})
    if not challenge:
        raise SystemExit(f"Catalog challenge {key} not found: run scripts/seed_challenges.py --confirm first.")
    return challenge


def _add_instances(db, account: Dict, now: datetime) -> int:
    """Completed (with ledger entries) and active catalog challenges. Returns the points."""
    import challenge_system
    import points_ledger

    user_id = account["userId"]
    total = 0
    for days_ago, key in enumerate(account["completed"], start=1):
        challenge = _catalog_challenge(db, key)
        completed_at = now - timedelta(days=days_ago)
        instance = challenge_system._new_instance(challenge, user_id, completed_at)
        instance.update({
            "id": f"{user_id}-challenge-{key}",
            "status": "completed",
            "completedAt": completed_at,
            "completionLocalDate": completed_at.strftime("%Y-%m-%d"),
            "timezoneIdentifier": "UTC",
            "pointsAwarded": instance["points"],
        })
        db.user_challenges.update_one({"userId": user_id, "challengeId": challenge["id"], "cycle": 0},
                                      {"$setOnInsert": instance}, upsert=True)
        stored = db.user_challenges.find_one({"userId": user_id, "challengeId": challenge["id"], "cycle": 0})
        entry, _ = points_ledger.record_entry(
            db, user_id=user_id, amount=int(stored.get("pointsAwarded") or 0),
            reason=points_ledger.REASON_CHALLENGE_COMPLETION,
            idempotency_key=points_ledger.completion_key(stored["id"]),
            refs=points_ledger.completion_refs(stored), created_at=stored["completedAt"])
        total += entry["amount"]

    for index, key in enumerate(account["active"]):
        challenge = _catalog_challenge(db, key)
        instance = challenge_system._new_instance(challenge, user_id, now - timedelta(days=1))
        instance["id"] = f"{user_id}-challenge-{key}"
        if index == 0:
            instance["plannedDate"] = now.strftime("%Y-%m-%d")     # shows under Today on Home
        db.user_challenges.update_one({"userId": user_id, "challengeId": challenge["id"], "cycle": 0},
                                      {"$setOnInsert": instance}, upsert=True)
    return total


def _add_own_challenges(db, account: Dict, now: datetime) -> List[str]:
    """The account's community challenges (scope "user"), each also on its own list."""
    import challenge_system

    ids = []
    for slug, title, description, category, points in account["own"]:
        challenge_id = f"{account['userId']}-own-{slug}"
        doc = {
            "id": challenge_id, "title": title, "description": description, "category": category,
            "points": points, "scope": "user", "teamId": None, "creatorId": account["userId"],
            "templateId": None, "repeatable": False, "hidden": False,
            "createdAt": now - timedelta(days=2), "updatedAt": now - timedelta(days=2),
        }
        db.challenges.update_one({"id": challenge_id}, {"$setOnInsert": doc}, upsert=True)
        instance = challenge_system._new_instance(doc, account["userId"], doc["createdAt"])
        instance["id"] = f"{challenge_id}-mine"
        db.user_challenges.update_one({"userId": account["userId"], "challengeId": challenge_id, "cycle": 0},
                                      {"$setOnInsert": instance}, upsert=True)
        ids.append(challenge_id)
    return ids


def upsert_account(db, account: Dict, password_hash: str, now: datetime) -> Dict:
    user_id = account["userId"]
    created_at = now - timedelta(days=account["createdDaysAgo"])
    db.users.update_one({"userId": user_id}, {"$set": {
        "userId": user_id, "appleUserId": None, "email": account["email"],
        "username": account["username"], "displayName": account["displayName"],
        "passwordHash": password_hash, "auth_type": "email",
        "createdAt": created_at, "lastLogin": now, "isVerified": True,
        "isModerator": False,            # see the module docstring
    }}, upsert=True)
    db.user_profiles.update_one({"userId": user_id}, {
        "$set": {"userId": user_id, "displayName": account["displayName"],
                 "bio": "Demo account for App Store review", "createdAt": created_at},
        "$unset": {"totalPoints": "", "tasksCompleted": "", "level": ""},     # v2: points live in the ledger
    }, upsert=True)
    db.preferences.update_one({"userId": user_id}, {"$set": {
        "userId": user_id, "country": "🇺🇸 United States",
        "interests": ["physical", "food_cooking", "calm_mental"], "language": "en",
    }}, upsert=True)
    # Public, so the reviewer reaches the other account from Community and the leaderboard.
    db.user_privacy.update_one({"userId": user_id}, {"$set": {
        "userId": user_id, "profilePublic": True, "showAchievements": True, "showStats": True,
        "showInterests": True, "showFollowers": True, "appearInLeaderboard": True,
    }}, upsert=True)

    for category, title, days_ago, done in account["tasks"]:
        day = now - timedelta(days=days_ago)
        slug = "".join(ch if ch.isalnum() else "-" for ch in title.lower())[:32]
        db.tasks.update_one({"userId": user_id, "id": f"{user_id}-task-{slug}"}, {"$setOnInsert": {
            "id": f"{user_id}-task-{slug}", "userId": user_id, "title": title, "details": "",
            "category": category, "date": day.strftime("%Y-%m-%d"), "isCompleted": done,
            "completedAt": day if done else None, "creatorType": "user", "sharedBy": None,
            "createdAt": day, "updatedAt": day,
        }}, upsert=True)

    points = _add_instances(db, account, now)
    own = _add_own_challenges(db, account, now)
    return {"email": account["email"], "points": points, "completed": len(account["completed"]),
            "active": len(account["active"]), "tasks": len(account["tasks"]), "own": own}


def plan(db) -> List[str]:
    """What --confirm would do, and why it can't. Reads only. Problems start with "STOP"."""
    lines = []
    for account in (REVIEWER, EXPLORER):
        existing = db.users.find_one({"email": account["email"]}, {"userId": 1})
        if existing and existing.get("userId") != account["userId"]:
            lines.append(f"STOP: {account['email']} belongs to {existing.get('userId')}, not {account['userId']}. "
                         "Run remove_demo_accounts.py --confirm first.")
        elif existing:
            lines.append(f"update {account['email']} ({account['userId']}): new password, content kept as is")
        else:
            lines.append(f"create {account['email']} ({account['userId']}): {len(account['completed'])} completed, "
                         f"{len(account['active'])} active, {len(account['tasks'])} tasks, "
                         f"{len(account['own'])} community challenges")
    keys = [k for account in (REVIEWER, EXPLORER) for k in account["completed"] + account["active"]]
    missing = [k for k in keys if not db.challenges.find_one({"scope": "global", "seedKey": k}, {"_id": 1})]
    if missing:
        lines.append(f"STOP: catalog challenges missing ({', '.join(missing[:5])}…): "
                     "run scripts/seed_challenges.py --confirm first.")
    return lines


def main(db, password: str, now: Optional[datetime] = None, rounds: int = 12) -> List[Dict]:
    import bcrypt
    problems = [line for line in plan(db) if line.startswith("STOP")]
    if problems:
        raise SystemExit("\n".join(problems) + "\nNothing was written.")
    now = now or datetime.utcnow()
    password_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=rounds)).decode("utf-8")
    return [upsert_account(db, account, password_hash, now) for account in (REVIEWER, EXPLORER)]


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Create the App Store review demo accounts.")
    parser.add_argument("--confirm", action="store_true", help="write (default: dry run)")
    args = parser.parse_args()
    password = require_password(dict(os.environ))
    if not os.getenv("MONGO_URL"):
        sys.exit("MONGO_URL is not set. Nothing was written.")
    import certifi
    from pymongo import MongoClient
    url = os.environ["MONGO_URL"]
    # Atlas (mongodb+srv, TLS) gets certifi's CA list; a local plain MongoDB gets none.
    uses_tls = url.startswith("mongodb+srv://") or "tls=true" in url.lower() or "ssl=true" in url.lower()
    client = MongoClient(url, serverSelectionTimeoutMS=10000, **({"tlsCAFile": certifi.where()} if uses_tls else {}))
    database = client[os.getenv("DB_NAME", "GreenHabit_db")]
    from urllib.parse import urlsplit
    print(f"Target: host {urlsplit(os.environ['MONGO_URL']).hostname or '(unknown host)'}, "
          f"database '{database.name}'")   # never the user name or password in the URL
    lines = plan(database)
    for line in lines:
        print(f"  {line}")
    if any(line.startswith("STOP") for line in lines):
        sys.exit("\n".join(l for l in lines if l.startswith("STOP")) + "\nNothing was written.")
    if not args.confirm:
        print("\nDry run: nothing written. DEMO_PASSWORD is long enough (not printed). Add --confirm to write.")
        sys.exit(0)
    for result in main(database, password):
        print(f"✅ {result['email']}: {result['points']} points, {result['completed']} completed, "
              f"{result['active']} active, {result['tasks']} tasks, community challenges: {len(result['own'])}")
    print("\nDemo accounts ready. The password is the DEMO_PASSWORD you set (not printed).")

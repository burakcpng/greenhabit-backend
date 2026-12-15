"""
remove_demo_accounts.py
Removes both App Store review demo accounts and all their data (v2 included:
challenge lists, points, their community challenges, likes, adds, suggestions).

Dry run by default (lists what would go, deletes nothing); --confirm deletes.
Looks the accounts up by email, so it removes the old -001 accounts as well as
the -002 ones.

Usage:
    MONGO_URL="..." DB_NAME="GreenHabit_db" python3 remove_demo_accounts.py            # dry run
    MONGO_URL="..." DB_NAME="GreenHabit_db" python3 remove_demo_accounts.py --confirm  # delete
"""

import os
import sys

DEMO_EMAILS = ["reviewer@greenhabit.app", "demouser@greenhabit.app"]


def describe(db, email: str) -> str:
    """One line: what --confirm would delete for this email. Reads only."""
    user = db.users.find_one({"email": email}, {"userId": 1})
    if not user:
        return f"{email}: not found, nothing to delete"
    uid = user["userId"]
    counts = {
        "tasks": db.tasks.count_documents({"userId": uid}),
        "habits": db.habits.count_documents({"userId": uid}),
        "challenge list": db.user_challenges.count_documents({"userId": uid}),
        "ledger entries": db.points_ledger.count_documents({"userId": uid}),
        "community challenges": db.challenges.count_documents({"scope": "user", "creatorId": uid}),
        "follows": db.follows.count_documents({"$or": [{"followerId": uid}, {"followedId": uid}]}),
    }
    return f"{email} ({uid}): delete the account and " + ", ".join(f"{n} {k}" for k, n in counts.items())


def delete_account(db, email: str) -> bool:
    from challenge_social import delete_user_social
    from suggestion_system import delete_user_suggestions, withdraw_sources

    user = db.users.find_one({"email": email})
    if not user:
        print(f"⚠️  {email} not found — skipping")
        return False
    user_id = user["userId"]
    own = [d["id"] for d in db.challenges.find({"scope": "user", "creatorId": user_id}, {"id": 1})]

    tasks_deleted = db.tasks.delete_many({"userId": user_id}).deleted_count
    db.user_challenges.delete_many({"userId": user_id})
    db.points_ledger.delete_many({"userId": user_id})
    db.user_badges.delete_many({"userId": user_id})
    delete_user_social(db, user_id)                    # their likes/adds (counters drop) and those on their challenges
    withdraw_sources(db, own)
    delete_user_suggestions(db, user_id)
    db.challenges.delete_many({"scope": "user", "creatorId": user_id})
    db.habits.delete_many({"userId": user_id})
    db.habit_completions.delete_many({"userId": user_id})
    for collection in ("user_profiles", "preferences", "achievements", "streak_data", "user_privacy",
                       "notification_prefs"):
        db[collection].delete_many({"userId": user_id})
    db.follows.delete_many({"$or": [{"followerId": user_id}, {"followedId": user_id}]})
    db.users.delete_one({"userId": user_id})
    print(f"🗑️  Deleted {user.get('username', 'unknown')} ({email})  |  {tasks_deleted} tasks, "
          f"{len(own)} community challenges removed")
    return True


def main(db, confirm: bool = False) -> int:
    """Dry run unless confirm: prints what would go. Returns how many accounts were deleted."""
    if not confirm:
        for email in DEMO_EMAILS:
            print(f"  {describe(db, email)}")
        return 0
    return sum(delete_account(db, email) for email in DEMO_EMAILS)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Remove the App Store review demo accounts.")
    parser.add_argument("--confirm", action="store_true", help="delete (default: dry run)")
    args = parser.parse_args()
    if not os.getenv("MONGO_URL"):
        sys.exit("MONGO_URL is not set. Nothing was removed.")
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
    removed = main(database, confirm=args.confirm)
    if args.confirm:
        print(f"\nDemo accounts removed: {removed}.")
    else:
        print("\nDry run: nothing deleted. Add --confirm to delete.")

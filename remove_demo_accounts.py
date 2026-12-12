"""
remove_demo_accounts.py
Removes both App Store review demo accounts and all their data (v2 included:
challenge lists, points, their community challenges, likes, adds, suggestions).

Usage:
    MONGO_URL="..." DB_NAME="GreenHabit_db" python3 remove_demo_accounts.py
"""

import os
import sys

DEMO_EMAILS = ["reviewer@greenhabit.app", "demouser@greenhabit.app"]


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
    for collection in ("user_profiles", "preferences", "achievements", "streak_data", "user_privacy"):
        db[collection].delete_many({"userId": user_id})
    db.follows.delete_many({"$or": [{"followerId": user_id}, {"followedId": user_id}]})
    db.users.delete_one({"userId": user_id})
    print(f"🗑️  Deleted {user.get('username', 'unknown')} ({email})  |  {tasks_deleted} tasks, "
          f"{len(own)} community challenges removed")
    return True


def main(db) -> int:
    return sum(delete_account(db, email) for email in DEMO_EMAILS)


if __name__ == "__main__":
    if not os.getenv("MONGO_URL"):
        sys.exit("MONGO_URL is not set. Nothing was removed.")
    import certifi
    from pymongo import MongoClient
    client = MongoClient(os.environ["MONGO_URL"], serverSelectionTimeoutMS=10000, tlsCAFile=certifi.where())
    main(client[os.getenv("DB_NAME", "GreenHabit_db")])
    print("\nDemo accounts removed.")

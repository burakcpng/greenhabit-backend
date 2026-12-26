"""
Rewards helpers for GreenHabit: streak calculation and the user profile
document. Achievements were replaced by badges (badge_system.py).
"""

from pymongo.errors import DuplicateKeyError
from datetime import datetime, date, timedelta
from typing import List, Dict, Optional

# v2: the 19 old achievements are gone; badges live in badge_system.py.

# ======================== STREAK FUNCTIONS ========================

def calculate_streak(db, user_id: str) -> Dict:
    """
    DEPRECATED: Use streak_system.calculate_streak_from_completions() instead.
    Kept for backward compatibility during migration.
    """
    # Redirect to new system if habit_completions exist
    completions_count = db.habit_completions.count_documents({"userId": user_id})
    if completions_count > 0:
        from streak_system import calculate_streak_from_completions
        return calculate_streak_from_completions(db, user_id)
    
    # Legacy fallback: derive from tasks collection
    pipeline = [
        {"$match": {"userId": user_id, "isCompleted": True}},
        {"$group": {"_id": "$date"}},
        {"$sort": {"_id": -1}}
    ]
    
    completed_dates = [doc["_id"] for doc in db.tasks.aggregate(pipeline)]
    
    if not completed_dates:
        return {
            "currentStreak": 0,
            "longestStreak": 0,
            "lastCompletedDate": None
        }
    
    current_streak = 0
    today = date.today()
    check_date = today
    
    for completed_date_str in completed_dates:
        completed_date = date.fromisoformat(completed_date_str)
        
        if completed_date == check_date:
            current_streak += 1
            check_date = check_date - timedelta(days=1)
        elif completed_date < check_date:
            break
    
    longest_streak = 0
    temp_streak = 0
    prev_date = None
    
    for date_str in sorted(completed_dates):
        current_date = date.fromisoformat(date_str)
        
        if prev_date is None:
            temp_streak = 1
        elif (current_date - prev_date).days == 1:
            temp_streak += 1
        else:
            longest_streak = max(longest_streak, temp_streak)
            temp_streak = 1
        
        prev_date = current_date
    
    longest_streak = max(longest_streak, temp_streak)
    
    return {
        "currentStreak": current_streak,
        "longestStreak": longest_streak,
        "lastCompletedDate": completed_dates[0] if completed_dates else None
    }

# v2: calculate_rewards (streak/category/early-bird bonuses) and
# sync_user_points were removed. Points come only from completing challenges
# and live in the points ledger (points_ledger.py).


# ======================== USER PROFILE ========================

def get_user_profile(db, user_id: str) -> Dict:
    """Get or create user profile with stats"""
    profile = db.user_profiles.find_one({"userId": user_id})
    import accounts
    if not profile and not accounts.exists(db, user_id):
        # A deleted account: never create its profile again (it would show up as "Anonymous").
        return {"userId": user_id, "unlockedAchievements": [], "currentStreak": 0, "longestStreak": 0}
    
    if not profile:
        streak_info = calculate_streak(db, user_id)
        now = datetime.utcnow()
        # Upsert, not insert: two requests right after sign-up used to both see no
        # profile and both insert one (a duplicate). With the unique userId index the
        # second one only finds the first; a duplicate-key race just re-reads it.
        try:
            db.user_profiles.update_one({"userId": user_id}, {"$setOnInsert": {
                "userId": user_id,
                "unlockedAchievements": [],
                "currentStreak": streak_info["currentStreak"],
                "longestStreak": streak_info["longestStreak"],
                "createdAt": now,
                "updatedAt": now,
            }}, upsert=True)
        except DuplicateKeyError:
            pass
        profile = db.user_profiles.find_one({"userId": user_id})
    
    # Remove MongoDB _id
    if "_id" in profile:
        profile["id"] = str(profile["_id"])
        del profile["_id"]
    
    return profile
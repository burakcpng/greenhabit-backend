"""
Rewards and Achievement System for GreenHabit
Handles streaks, bonuses, and achievements
"""

from datetime import datetime, date, timedelta
from typing import List, Dict, Optional

# ======================== ACHIEVEMENTS ========================

ACHIEVEMENTS = {
    "first_task": {
        "id": "first_task",
        "name": "🌱 First Step",
        "description": "Complete your first eco-task",
        "icon": "🌱",
        "points": 10
    },
    "week_warrior": {
        "id": "week_warrior",
        "name": "💪 Week Warrior",
        "description": "Complete tasks 7 days in a row",
        "icon": "💪",
        "points": 50
    },
    "task_master_10": {
        "id": "task_master_10",
        "name": "⭐ Task Master",
        "description": "Complete 10 tasks",
        "icon": "⭐",
        "points": 25
    },
    "task_master_50": {
        "id": "task_master_50",
        "name": "🏆 Eco Champion",
        "description": "Complete 50 tasks",
        "icon": "🏆",
        "points": 100
    },
    "task_master_100": {
        "id": "task_master_100",
        "name": "👑 Eco Legend",
        "description": "Complete 100 tasks",
        "icon": "👑",
        "points": 200
    },
    "energy_specialist": {
        "id": "energy_specialist",
        "name": "⚡ Energy Expert",
        "description": "Complete 10 Energy tasks",
        "icon": "⚡",
        "points": 30
    },
    "water_specialist": {
        "id": "water_specialist",
        "name": "💧 Water Guardian",
        "description": "Complete 10 Water tasks",
        "icon": "💧",
        "points": 30
    },
    "waste_specialist": {
        "id": "waste_specialist",
        "name": "♻️ Waste Warrior",
        "description": "Complete 10 Waste tasks",
        "icon": "♻️",
        "points": 30
    },
    "transport_specialist": {
        "id": "transport_specialist",
        "name": "🚲 Green Commuter",
        "description": "Complete 10 Transport tasks",
        "icon": "🚲",
        "points": 30
    },
    "perfect_day": {
        "id": "perfect_day",
        "name": "✨ Perfect Day",
        "description": "Complete all tasks in one day",
        "icon": "✨",
        "points": 40
    },
    "early_bird": {
        "id": "early_bird",
        "name": "🌅 Early Bird",
        "description": "Complete a task before 9 AM",
        "icon": "🌅",
        "points": 15
    },
    "streak_3": {
        "id": "streak_3",
        "name": "🔥 On Fire",
        "description": "3 day streak",
        "icon": "🔥",
        "points": 15
    },
    "streak_7": {
        "id": "streak_7",
        "name": "🔥 Unstoppable",
        "description": "7 day streak",
        "icon": "🔥",
        "points": 35
    },
    "streak_30": {
        "id": "streak_30",
        "name": "🔥 Legendary Streak",
        "description": "30 day streak",
        "icon": "🔥",
        "points": 150
    },
    "social_butterfly": {
        "id": "social_butterfly",
        "name": "🦋 Social Butterfly",
        "description": "Send 5 invitations",
        "icon": "🦋",
        "points": 40
    },
    "team_player": {
        "id": "team_player",
        "name": "🤝 Team Player",
        "description": "Join a team",
        "icon": "🤝",
        "points": 30
    },
    "night_owl": {
        "id": "night_owl",
        "name": "🦉 Night Owl",
        "description": "Complete a task after 10 PM",
        "icon": "🦉",
        "points": 20
    },
    "weekend_warrior": {
        "id": "weekend_warrior",
        "name": "🎉 Weekend Warrior",
        "description": "Complete tasks on Sat & Sun",
        "icon": "🎉",
        "points": 40
    },
    "eco_generalist": {
        "id": "eco_generalist",
        "name": "🌍 Eco Generalist",
        "description": "Complete a task in all 7 categories",
        "icon": "🌍",
        "points": 75
    }
}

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

# ======================== REWARDS CALCULATION ========================

def calculate_rewards(db, user_id: str, task: dict, current_streak: int = 0, tz_id: str = "UTC") -> Dict:
    """
    Calculate rewards for completing a task
    Returns points breakdown and bonuses
    
    Args:
        current_streak: Pre-calculated streak from streak_system (avoids redundant DB query)
    """
    try:
        base_points = int(task.get("points", 10))
    except (ValueError, TypeError):
        base_points = 10
    
    # Streak bonus: 2 points per day, max 50
    streak_bonus = min(current_streak * 2, 50) if current_streak > 0 else 0
    
    # Category bonus: First task of this category today
    # Bug 2 fix: use task["date"] (user's local date sent by iOS) instead of
    # date.today() (UTC server date) — these differ for non-UTC timezones after midnight.
    task_local_date = task.get("date", date.today().isoformat())
    category_tasks_today = db.tasks.count_documents({
        "userId": user_id,
        "date": task_local_date,
        "category": task["category"],
        "isCompleted": True
    })
    
    category_bonus = 5 if category_tasks_today == 1 else 0
    
    # Time bonus: Early bird (before 9 AM)
    import zoneinfo
    try:
        current_hour = datetime.utcnow().replace(tzinfo=zoneinfo.ZoneInfo("UTC")).astimezone(zoneinfo.ZoneInfo(tz_id)).hour
    except Exception:
        current_hour = datetime.utcnow().hour
    time_bonus = 5 if current_hour < 9 else 0
    
    total_points = base_points + streak_bonus + category_bonus + time_bonus
    
    return {
        "basePoints": base_points,
        "streakBonus": streak_bonus,
        "categoryBonus": category_bonus,
        "timeBonus": time_bonus,
        "bonuses": {
            "streak": streak_bonus,
            "category": category_bonus,
            "time": time_bonus
        },
        "earnedPoints": total_points,
        "totalPoints": total_points,
        "multiplier": round(total_points / base_points, 2) if base_points > 0 else 1.0
    }

# ======================== POINTS CACHE SYNC =========================

def sync_user_points(db, user_id: str):
    """
    Atomically force sync user's total points based on their actual earnedPoints.
    Prevents cache desync exploits when tasks are deleted or un-completed.
    """
    pipeline = [
        {"$match": {"userId": user_id, "isCompleted": True}},
        {"$group": {"_id": None, "totalTaskPoints": {"$sum": {"$ifNull": ["$earnedPoints", "$points"]}}}}
    ]
    result = list(db.tasks.aggregate(pipeline))
    total_task_points = result[0]["totalTaskPoints"] if result else 0
    
    # Needs to also sum achievement points
    profile = db.user_profiles.find_one({"userId": user_id})
    achievement_points = 0
    if profile:
        from rewards_system import ACHIEVEMENTS
        unlocked = profile.get("unlockedAchievements", [])
        for ach_id in unlocked:
            ach = ACHIEVEMENTS.get(ach_id)
            if ach:
                achievement_points += ach.get("points", 0)
                
    total_points = total_task_points + achievement_points
    
    db.user_profiles.update_one(
        {"userId": user_id},
        {"$set": {"totalPoints": total_points, "updatedAt": datetime.utcnow()}}
    )
    return total_points

# ======================== ACHIEVEMENT CHECK ========================

# Achievements that depend on the old eco categories. They stay defined (and
# visible as locked) but can't be unlocked until the achievement copy is
# rewritten in a later step.
UNREACHABLE_ACHIEVEMENTS = frozenset({
    "energy_specialist", "water_specialist", "waste_specialist", "transport_specialist", "eco_generalist",
})


def check_new_achievements(db, user_id: str, current_streak: int = 0, tz_id: str = "UTC") -> List[Dict]:
    """
    v2: unlock achievements from completed CHALLENGES (user_challenges), the
    activity streak and team activity. Achievements give no points: this only
    records unlocks and never writes totalPoints (points live in the ledger).
    Returns the newly unlocked achievements.
    """
    import zoneinfo

    user_profile = db.user_profiles.find_one({"userId": user_id})
    if not user_profile:
        user_profile = {"userId": user_id, "unlockedAchievements": [], "createdAt": datetime.utcnow()}
        db.user_profiles.insert_one(user_profile)
    unlocked = set(user_profile.get("unlockedAchievements", []))

    completed = list(db.user_challenges.find(
        {"userId": user_id, "status": "completed"},
        {"completedAt": 1, "completionLocalDate": 1},
    ))
    total = len(completed)

    try:
        zone = zoneinfo.ZoneInfo(tz_id or "UTC")
    except Exception:
        zone = zoneinfo.ZoneInfo("UTC")

    def local_hour(completed_at) -> Optional[int]:
        if not isinstance(completed_at, datetime):
            return None
        aware = completed_at if completed_at.tzinfo else completed_at.replace(tzinfo=zoneinfo.ZoneInfo("UTC"))
        return aware.astimezone(zone).hour

    days = [c.get("completionLocalDate") for c in completed if c.get("completionLocalDate")]
    hours = [h for h in (local_hour(c.get("completedAt")) for c in completed) if h is not None]

    from streak_system import user_today
    try:
        today = user_today(tz_id)
    except Exception:
        today = date.today()
    week_start = today - timedelta(days=today.weekday())
    this_week = {(week_start + timedelta(days=i)).isoformat() for i in range(7)}

    def weekday(day_str) -> Optional[int]:
        try:
            return date.fromisoformat(day_str).weekday()
        except (TypeError, ValueError):
            return None

    checks = {
        "first_task": total >= 1,
        "task_master_10": total >= 10,
        "task_master_50": total >= 50,
        "task_master_100": total >= 100,
        "perfect_day": days.count(today.isoformat()) >= 3,
        "streak_3": current_streak >= 3,
        "streak_7": current_streak >= 7,
        "streak_30": current_streak >= 30,
        "week_warrior": this_week.issubset(set(days)),
        "early_bird": any(h < 9 for h in hours),
        "night_owl": any(h >= 22 for h in hours),
        "weekend_warrior": any(weekday(d) == 5 for d in days) and any(weekday(d) == 6 for d in days),
        # Team invitations this user sent (any status).
        "social_butterfly": db.team_invitations.count_documents({"inviterId": user_id}) >= 5,
        # Membership lives in team_members (team docs have no members array).
        "team_player": db.team_members.count_documents({"userId": user_id}, limit=1) > 0,
    }
    for achievement_id in UNREACHABLE_ACHIEVEMENTS:
        checks[achievement_id] = False

    new_achievements = []
    for achievement_id, condition in checks.items():
        if condition and achievement_id not in unlocked and achievement_id in ACHIEVEMENTS:
            new_achievements.append(ACHIEVEMENTS[achievement_id])
            unlocked.add(achievement_id)

    if new_achievements:
        db.user_profiles.update_one(
            {"userId": user_id},
            {"$set": {"unlockedAchievements": sorted(unlocked), "updatedAt": datetime.utcnow()}},
        )
    return new_achievements

# ======================== USER PROFILE ========================

def get_user_profile(db, user_id: str) -> Dict:
    """Get or create user profile with stats"""
    profile = db.user_profiles.find_one({"userId": user_id})
    
    if not profile:
        # Calculate initial stats
        total_tasks = db.tasks.count_documents({
            "userId": user_id,
            "isCompleted": True
        })
        
        streak_info = calculate_streak(db, user_id)
        
        profile = {
            "userId": user_id,
            "unlockedAchievements": [],
            "totalPoints": 0,
            "level": 1,
            "totalTasksCompleted": total_tasks,
            "currentStreak": streak_info["currentStreak"],
            "longestStreak": streak_info["longestStreak"],
            "createdAt": datetime.utcnow(),
            "updatedAt": datetime.utcnow()
        }
        
        db.user_profiles.insert_one(profile)
    
    # Remove MongoDB _id
    if "_id" in profile:
        profile["id"] = str(profile["_id"])
        del profile["_id"]
    
    return profile
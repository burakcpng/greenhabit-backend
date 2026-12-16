"""
Shared helpers for the v2 step 2 tests (challenges, ledger, profiles, teams).

Every test runs on mongomock with the auth dependency overridden; push
notifications are stubbed. Nothing leaves the process.
"""

import os
import sys
import uuid
from datetime import datetime

os.environ.setdefault("JWT_SECRET", "test-secret-for-v2-step2-tests-0123456789abcdef")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
from fastapi.testclient import TestClient

import habit_system
import notification_system
import server
from auth_system import get_current_user


def new_db():
    database = mongomock.MongoClient()[f"greenhabit_v2_{uuid.uuid4().hex[:8]}"]
    habit_system.ensure_habit_indexes(database)
    try:
        import challenge_system
        if hasattr(challenge_system, "ensure_challenge_indexes"):
            challenge_system.ensure_challenge_indexes(database)
        import points_ledger
        points_ledger.ensure_ledger_indexes(database)
        import challenge_social
        challenge_social.ensure_social_indexes(database)
        import suggestion_system
        suggestion_system.ensure_suggestion_indexes(database)
        import badge_system
        badge_system.ensure_badge_indexes(database)
        import challenge_sharing
        challenge_sharing.ensure_indexes(database)
        import notification_prefs
        notification_prefs.ensure_indexes(database)
        import team_feed
        team_feed.ensure_indexes(database)
        import team_system
        team_system.ensure_alumni_indexes(database)
        import friend_challenges
        friend_challenges.ensure_indexes(database)
    except ImportError:
        pass
    return database


def new_user_id(prefix="user") -> str:
    # Unique per test: the rate limiter keeps in-memory state per user.
    return f"{prefix}-{uuid.uuid4()}"


def make_client(monkeypatch, database, user_id) -> TestClient:
    monkeypatch.setattr(server, "get_db", lambda: database)
    monkeypatch.setattr(server, "check_toggle_cooldown", lambda *a, **k: True)

    async def no_push(*args, **kwargs):
        return None

    monkeypatch.setattr(notification_system, "send_push_notification", no_push)
    as_user(user_id)
    return TestClient(server.app)


def as_user(user_id: str):
    server.app.dependency_overrides[get_current_user] = lambda: user_id


def reset_auth():
    server.app.dependency_overrides.clear()


def add_profile(database, user_id, name="Someone", public=True):
    database.user_profiles.insert_one({"userId": user_id, "displayName": name,
                                       "unlockedAchievements": [], "createdAt": datetime.utcnow()})
    database.users.insert_one({"userId": user_id, "auth_type": "email", "createdAt": datetime.utcnow()})
    if public:
        database.user_privacy.insert_one({"userId": user_id, "profilePublic": True})


def make_team(database, owner_id, name="Volunteers"):
    import team_system
    return team_system.create_team(database, owner_id, name)["teamId"]


def join_team(database, team_id, user_id, role="member", joined_at=None):
    database.team_members.insert_one({"teamId": team_id, "userId": user_id, "role": role,
                                      "joinedAt": joined_at or datetime.utcnow()})
    database.teams.update_one({"id": team_id}, {"$inc": {"memberCount": 1}})

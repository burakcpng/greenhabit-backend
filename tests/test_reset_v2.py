"""
scripts/reset_for_v2.py --wipe-user-data in v2: clears everyone's challenge
lists, the points ledger and user-created challenges, never the catalog or
team challenges.
"""

import importlib.util
import os

import pytest

from tests.v2_helpers import new_db


def _script():
    path = os.path.join(os.path.dirname(__file__), "..", "scripts", "reset_for_v2.py")
    spec = importlib.util.spec_from_file_location("reset_for_v2_v2", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def seeded():
    db = new_db()
    for scope, extra in (("global", {"seedKey": "G1"}), ("team", {"teamId": "t1", "seedKey": "M1"}),
                         ("user", {"creatorId": "u1"}), ("user", {"creatorId": "u2"})):
        db.challenges.insert_one({"id": f"{scope}-{extra.get('seedKey') or extra.get('creatorId')}",
                                  "scope": scope, "title": "x", **extra})
    db.user_challenges.insert_one({"id": "i1", "userId": "u1", "challengeId": "global-G1", "cycle": 0})
    db.points_ledger.insert_one({"id": "l1", "userId": "u1", "amount": 4, "idempotencyKey": "k1"})
    db.user_profiles.insert_one({"userId": "u1", "displayName": "Kept", "totalPoints": 4, "level": 1,
                                 "unlockedAchievements": ["first_task"], "currentStreak": 2, "streakVersion": 3})
    return db


def test_wipe_clears_v2_user_data_but_keeps_catalog_and_team(seeded):
    script = _script()
    actions = script.plan_actions(seeded, wipe_user_data=True)
    assert {"user_challenges", "points_ledger"} <= {a["collection"] for a in actions if a["kind"] == "delete_all"}
    user_action = [a for a in actions if a["kind"] == "delete_user_challenges"][0]
    assert user_action["count"] == 2
    script.apply_actions(seeded, actions)

    assert seeded.user_challenges.count_documents({}) == 0
    assert seeded.points_ledger.count_documents({}) == 0
    assert sorted(d["scope"] for d in seeded.challenges.find({})) == ["global", "team"]
    profile = seeded.user_profiles.find_one({"userId": "u1"})
    assert profile["displayName"] == "Kept" and profile["unlockedAchievements"] == []
    assert "totalPoints" not in profile and "level" not in profile and profile["streakVersion"] == 3


def test_without_wipe_nothing_of_v2_is_touched(seeded):
    script = _script()
    script.apply_actions(seeded, script.plan_actions(seeded, wipe_user_data=False))
    assert seeded.challenges.count_documents({}) == 4
    assert seeded.user_challenges.count_documents({}) == 1 and seeded.points_ledger.count_documents({}) == 1

"""
create_demo_accounts.py in v2: demo users get completed catalog challenges with
ledger entries (no profile point fields); re-running never duplicates anything.
Runs the script against mongomock; no real connection is made.
"""

import json
import os
import runpy

import mongomock
import pymongo
import pytest

import challenge_system as cs
import points_ledger

ROOT = os.path.join(os.path.dirname(__file__), "..")
SEED = json.load(open(os.path.join(ROOT, "seed", "challenges_general.json"), encoding="utf-8"))


@pytest.fixture
def fake_mongo(monkeypatch):
    client = mongomock.MongoClient()
    monkeypatch.setattr(pymongo, "MongoClient", lambda *a, **k: client)
    monkeypatch.setenv("MONGO_URL", "mongodb://demo.invalid:27017")
    monkeypatch.setenv("DB_NAME", "demo_test")
    return client["demo_test"]


def run_script():
    runpy.run_path(os.path.join(ROOT, "create_demo_accounts.py"), run_name="__main__")


def test_needs_the_catalog(fake_mongo):
    with pytest.raises(SystemExit) as info:
        run_script()
    assert "seed_challenges.py" in str(info.value)


def test_demo_points_come_from_challenges_and_rerun_is_idempotent(fake_mongo):
    cs.ensure_challenge_indexes(fake_mongo)
    points_ledger.ensure_ledger_indexes(fake_mongo)
    cs.upsert_seed(fake_mongo, SEED["challenges"], scope="global")
    run_script()
    run_script()

    expected_a = sum(c["points"] for c in SEED["challenges"][:30])
    expected_b = sum(c["points"] for c in SEED["challenges"][30:45])
    assert points_ledger.total_points(fake_mongo, "demo-reviewer-001") == expected_a
    assert points_ledger.total_points(fake_mongo, "demo-explorer-001") == expected_b
    assert fake_mongo.user_challenges.count_documents({"userId": "demo-reviewer-001", "status": "completed"}) == 30
    assert fake_mongo.points_ledger.count_documents({}) == 45
    profile = fake_mongo.user_profiles.find_one({"userId": "demo-reviewer-001"})
    assert not {"totalPoints", "tasksCompleted", "level"} & set(profile)
    assert all("points" not in t for t in fake_mongo.tasks.find({}))

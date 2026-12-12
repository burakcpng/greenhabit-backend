"""
create_demo_accounts.py in v2: demo users get completed catalog challenges with
ledger entries (no profile point fields), plain tasks without points, and the
second account has community challenges the reviewer can report and block.
DEMO_PASSWORD is required (no fallback in code). Re-running never duplicates
anything. Runs against mongomock; no real connection is made.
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
POINTS = {c["key"]: c["points"] for c in SEED["challenges"]}


@pytest.fixture
def fake_mongo(monkeypatch):
    client = mongomock.MongoClient()
    monkeypatch.setattr(pymongo, "MongoClient", lambda *a, **k: client)
    monkeypatch.setenv("MONGO_URL", "mongodb://demo.invalid:27017")
    monkeypatch.setenv("DB_NAME", "demo_test")
    monkeypatch.setenv("DEMO_PASSWORD", "a-long-demo-password")
    return client["demo_test"]


def run_script():
    runpy.run_path(os.path.join(ROOT, "create_demo_accounts.py"), run_name="__main__")


def seed(db):
    cs.ensure_challenge_indexes(db)
    points_ledger.ensure_ledger_indexes(db)
    cs.upsert_seed(db, SEED["challenges"], scope="global")


def test_needs_a_password_and_writes_nothing_without_one(fake_mongo, monkeypatch):
    seed(fake_mongo)
    for value in (None, "short"):
        if value is None:
            monkeypatch.delenv("DEMO_PASSWORD")
        else:
            monkeypatch.setenv("DEMO_PASSWORD", value)
        with pytest.raises(SystemExit) as info:
            run_script()
        assert "DEMO_PASSWORD" in str(info.value)
    assert fake_mongo.users.count_documents({}) == 0


def test_needs_the_catalog(fake_mongo):
    with pytest.raises(SystemExit) as info:
        run_script()
    assert "seed_challenges.py" in str(info.value)


def test_demo_content_and_rerun_is_idempotent(fake_mongo, capsys):
    seed(fake_mongo)
    run_script()
    run_script()
    out = capsys.readouterr().out
    assert "a-long-demo-password" not in out, "the password is never printed"

    expected_a = sum(POINTS[f"G{i}"] for i in range(1, 9))
    expected_b = sum(POINTS[f"G{i}"] for i in range(12, 17))
    assert points_ledger.total_points(fake_mongo, "demo-reviewer-001") == expected_a
    assert points_ledger.total_points(fake_mongo, "demo-explorer-001") == expected_b
    assert fake_mongo.user_challenges.count_documents({"userId": "demo-reviewer-001", "status": "completed"}) == 8
    assert fake_mongo.user_challenges.count_documents({"userId": "demo-reviewer-001", "status": "active"}) == 3
    assert fake_mongo.points_ledger.count_documents({}) == 13
    profile = fake_mongo.user_profiles.find_one({"userId": "demo-reviewer-001"})
    assert not {"totalPoints", "tasksCompleted", "level"} & set(profile)
    assert all("points" not in t for t in fake_mongo.tasks.find({}))
    assert fake_mongo.tasks.count_documents({}) == 8
    for account in ("demo-reviewer-001", "demo-explorer-001"):
        assert fake_mongo.users.find_one({"userId": account})["isModerator"] is False


def test_the_reviewer_sees_community_challenges_to_report_and_block(fake_mongo):
    seed(fake_mongo)
    run_script()
    community = cs.list_challenges(fake_mongo, "demo-reviewer-001", scope="user")
    mine = [c for c in community if c["creatorId"] == "demo-explorer-001"]
    assert {c["title"] for c in mine} == {"Watch the sunrise from a hill", "Cook a dish from another country"}
    assert all(c["creatorName"] == "Demo Explorer" for c in mine)


def test_no_v1_eco_content(fake_mongo):
    seed(fake_mongo)
    run_script()
    text = " ".join(t["title"] for t in fake_mongo.tasks.find({})).lower()
    for word in ("eco", "co2", "carbon", "led bulb", "recycl", "plastic"):
        assert word not in text, word


def test_removal_takes_everything_of_the_demo_accounts(fake_mongo):
    import importlib
    import sys
    sys.path.insert(0, ROOT)
    remove = importlib.import_module("remove_demo_accounts")
    seed(fake_mongo)
    run_script()
    fake_mongo.follows.insert_one({"followerId": "someone", "followedId": "demo-explorer-001"})
    assert remove.main(fake_mongo) == 2
    for collection in ("users", "user_challenges", "points_ledger", "tasks", "follows", "user_privacy"):
        assert fake_mongo[collection].count_documents({}) == 0, collection
    assert fake_mongo.challenges.count_documents({"scope": "user"}) == 0
    assert fake_mongo.challenges.count_documents({"scope": "global"}) == len(SEED["challenges"]), "catalog stays"

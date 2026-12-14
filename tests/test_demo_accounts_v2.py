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


def run_script(*args, confirm=True):
    """The script as you'd run it: `--confirm` unless confirm=False (dry run)."""
    import sys
    argv = ["create_demo_accounts.py", *(["--confirm"] if confirm else []), *args]
    old = sys.argv
    sys.argv = argv
    try:
        runpy.run_path(os.path.join(ROOT, "create_demo_accounts.py"), run_name="__main__")
    except SystemExit as stop:
        if stop.code not in (None, 0):
            raise
    finally:
        sys.argv = old


def run_remove(confirm):
    import sys
    old = sys.argv
    sys.argv = ["remove_demo_accounts.py", *(["--confirm"] if confirm else [])]
    try:
        runpy.run_path(os.path.join(ROOT, "remove_demo_accounts.py"), run_name="__main__")
    finally:
        sys.argv = old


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
    assert points_ledger.total_points(fake_mongo, "demo-reviewer-002") == expected_a
    assert points_ledger.total_points(fake_mongo, "demo-explorer-002") == expected_b
    assert fake_mongo.user_challenges.count_documents({"userId": "demo-reviewer-002", "status": "completed"}) == 8
    assert fake_mongo.user_challenges.count_documents({"userId": "demo-reviewer-002", "status": "active"}) == 3
    assert fake_mongo.points_ledger.count_documents({}) == 13
    profile = fake_mongo.user_profiles.find_one({"userId": "demo-reviewer-002"})
    assert not {"totalPoints", "tasksCompleted", "level"} & set(profile)
    assert all("points" not in t for t in fake_mongo.tasks.find({}))
    assert fake_mongo.tasks.count_documents({}) == 8
    for account in ("demo-reviewer-002", "demo-explorer-002"):
        assert fake_mongo.users.find_one({"userId": account})["isModerator"] is False


def test_the_reviewer_sees_community_challenges_to_report_and_block(fake_mongo):
    seed(fake_mongo)
    run_script()
    community = cs.list_challenges(fake_mongo, "demo-reviewer-002", scope="user")
    mine = [c for c in community if c["creatorId"] == "demo-explorer-002"]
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
    fake_mongo.follows.insert_one({"followerId": "someone", "followedId": "demo-explorer-002"})
    assert remove.main(fake_mongo) == 0, "dry run by default"
    assert fake_mongo.users.count_documents({}) == 2
    assert remove.main(fake_mongo, confirm=True) == 2
    for collection in ("users", "user_challenges", "points_ledger", "tasks", "follows", "user_privacy"):
        assert fake_mongo[collection].count_documents({}) == 0, collection
    assert fake_mongo.challenges.count_documents({"scope": "user"}) == 0
    assert fake_mongo.challenges.count_documents({"scope": "global"}) == len(SEED["challenges"]), "catalog stays"


# ======================== DRY RUNS AND THE LEAKED -001 ACCOUNTS ========================

def test_the_create_dry_run_writes_nothing_and_never_prints_the_password(fake_mongo, capsys):
    seed(fake_mongo)
    run_script(confirm=False)
    out = capsys.readouterr().out
    assert fake_mongo.users.count_documents({}) == 0
    assert "create reviewer@greenhabit.app (demo-reviewer-002)" in out
    assert "Dry run: nothing written" in out
    assert "a-long-demo-password" not in out
    assert "demo.invalid" in out and "database 'demo_test'" in out, "shows the target host and database"


def test_new_ids_and_an_old_account_with_the_same_email_stops_the_script(fake_mongo, capsys):
    seed(fake_mongo)
    fake_mongo.users.insert_one({"userId": "demo-reviewer-001", "email": "reviewer@greenhabit.app",
                                 "passwordHash": "leaked"})
    for confirm in (False, True):
        with pytest.raises(SystemExit):
            run_script(confirm=confirm)
    assert "STOP: reviewer@greenhabit.app belongs to demo-reviewer-001" in capsys.readouterr().out
    assert fake_mongo.users.count_documents({}) == 1, "nothing written next to the old account"


def test_the_remove_dry_run_lists_and_confirm_deletes_the_old_accounts(fake_mongo, capsys):
    fake_mongo.users.insert_one({"userId": "demo-reviewer-001", "email": "reviewer@greenhabit.app"})
    fake_mongo.tasks.insert_many([{"userId": "demo-reviewer-001", "id": f"t{i}"} for i in range(3)])
    fake_mongo.habits.insert_one({"userId": "demo-reviewer-001", "id": "h1"})
    run_remove(confirm=False)
    out = capsys.readouterr().out
    assert "reviewer@greenhabit.app (demo-reviewer-001): delete the account and 3 tasks, 1 habits" in out
    assert "demouser@greenhabit.app: not found" in out
    assert "Dry run: nothing deleted" in out
    assert fake_mongo.users.count_documents({}) == 1 and fake_mongo.tasks.count_documents({}) == 3
    run_remove(confirm=True)
    assert "Demo accounts removed: 1." in capsys.readouterr().out
    assert fake_mongo.users.count_documents({}) == 0
    assert fake_mongo.tasks.count_documents({}) == 0 and fake_mongo.habits.count_documents({}) == 0
    # Then the new accounts can be made.
    seed(fake_mongo)
    run_script()
    assert fake_mongo.users.find_one({"email": "reviewer@greenhabit.app"})["userId"] == "demo-reviewer-002"

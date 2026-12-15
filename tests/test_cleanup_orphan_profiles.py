"""
scripts/cleanup_orphan_profiles.py: dry run writes nothing and prints no profile values;
--confirm removes orphan profiles (and their rows) and extra copies of a profile, keeping
the oldest; it stops on orphans in teams. Account deletion removes every profile copy.
Runs against mongomock.
"""

import importlib.util
import os

import mongomock

import social_system

ROOT = os.path.join(os.path.dirname(__file__), "..")
_spec = importlib.util.spec_from_file_location(
    "cleanup_orphan_profiles", os.path.join(ROOT, "scripts", "cleanup_orphan_profiles.py"))
cleanup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cleanup)


def world():
    db = mongomock.MongoClient()["cleanup_test"]
    db.users.insert_many([{"userId": "alice"}, {"userId": "bob"}])
    db.user_profiles.insert_one({"userId": "alice", "displayName": "Alice Secretname"})
    db.user_profiles.insert_one({"userId": "bob", "displayName": "Bob"})
    db.user_profiles.insert_one({"userId": "bob", "displayName": "Bobby", "bio": "copy"})
    db.user_profiles.insert_one({"userId": "ghost", "displayName": "Ghost Privatename"})
    db.user_privacy.insert_many([{"userId": "ghost"}, {"userId": "alice"}])
    db.follows.insert_many([{"followerId": "ghost", "followedId": "alice"},
                            {"followerId": "alice", "followedId": "bob"}])
    db.user_blocks.insert_one({"blockerUserId": "bob", "blockedUserId": "ghost"})
    return db


def test_dry_run_writes_nothing_and_prints_no_profile_values(capsys):
    db = world()
    assert cleanup.main([], db=db) == 0
    out = capsys.readouterr().out
    assert db.user_profiles.count_documents({}) == 4
    assert "Orphan profiles (no account): 1" in out
    assert "1 user_profiles, 1 user_privacy, 1 follows, 1 user_blocks" in out
    assert "Accounts with more than one profile: 1" in out
    assert "#1: 2 copies; keep the oldest, delete 1. Fields that differ: bio, displayName" in out
    for secret in ("Secretname", "Privatename", "Bobby", "ghost", "alice", "bob"):
        assert secret not in out, secret
    assert "Dry run only" in out


def test_confirm_removes_orphans_and_extra_copies_and_keeps_the_rest(capsys):
    db = world()
    assert cleanup.main(["--confirm"], db=db) == 0
    assert "Finished." in capsys.readouterr().out
    assert db.user_profiles.count_documents({"userId": "ghost"}) == 0
    assert db.user_privacy.count_documents({"userId": "ghost"}) == 0
    assert db.user_blocks.count_documents({}) == 0
    assert list(db.follows.find({}, {"_id": 0})) == [{"followerId": "alice", "followedId": "bob"}]
    bobs = list(db.user_profiles.find({"userId": "bob"}))
    assert len(bobs) == 1 and bobs[0]["displayName"] == "Bob", "the oldest copy is kept"
    assert db.user_profiles.count_documents({"userId": "alice"}) == 1
    assert db.user_privacy.count_documents({"userId": "alice"}) == 1
    # A second run finds nothing.
    assert cleanup.main([], db=db) == 0
    out = capsys.readouterr().out
    assert "Orphan profiles (no account): 0" in out and "Accounts with more than one profile: 0" in out


def test_orphans_in_a_team_stop_the_script_without_writing(capsys):
    db = world()
    db.team_members.insert_one({"userId": "ghost", "teamId": "t1"})
    assert cleanup.main(["--confirm"], db=db) == 1
    assert "STOP: orphans are in 1 team membership(s)" in capsys.readouterr().out
    assert db.user_profiles.count_documents({}) == 4


def test_nothing_to_do_on_a_clean_database(capsys):
    db = mongomock.MongoClient()["clean"]
    db.users.insert_one({"userId": "alice"})
    db.user_profiles.insert_one({"userId": "alice"})
    assert cleanup.main(["--confirm"], db=db) == 0
    assert "Deleted: nothing" in capsys.readouterr().out
    assert db.user_profiles.count_documents({}) == 1


def test_account_deletion_removes_every_copy_of_the_profile():
    db = world()
    social_system.handle_user_deletion_social(db, "bob")
    assert db.user_profiles.count_documents({"userId": "bob"}) == 0

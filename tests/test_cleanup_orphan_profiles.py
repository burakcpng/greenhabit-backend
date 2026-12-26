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
    assert "Deleted accounts with leftovers (no account, but a profile, privacy, follow or team row): 1" in out
    assert "1 user_profiles, 1 user_privacy, 1 follows, 1 user_blocks" in out
    assert "Accounts with more than one profile: 1" in out
    assert "#1: 2 copies; keep copy 1 of 2 by age (the one the server reads), delete 1. " \
           "Fields that differ: bio, displayName" in out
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
    assert len(bobs) == 1 and bobs[0]["displayName"] == "Bob", "the copy the server reads is kept"
    assert db.user_profiles.count_documents({"userId": "alice"}) == 1
    assert db.user_privacy.count_documents({"userId": "alice"}) == 1
    # A second run finds nothing.
    assert cleanup.main([], db=db) == 0
    out = capsys.readouterr().out
    assert "Deleted accounts with leftovers (no account, but a profile, privacy, follow or team row): 0" in out
    assert "Accounts with more than one profile: 0" in out


def test_an_orphan_who_created_a_team_stops_the_script_without_writing(capsys):
    db = world()
    db.teams.insert_one({"id": "t1", "creatorId": "ghost", "memberCount": 1})
    assert cleanup.main(["--confirm"], db=db) == 1
    assert "STOP: orphans created 1 team(s)" in capsys.readouterr().out
    assert db.user_profiles.count_documents({}) == 4


def test_an_orphans_team_memberships_go_and_the_count_drops(capsys):
    db = world()
    db.teams.insert_one({"id": "t1", "creatorId": "alice", "memberCount": 2})
    db.team_members.insert_many([{"userId": "alice", "teamId": "t1"}, {"userId": "ghost", "teamId": "t1"}])
    assert cleanup.main(["--confirm"], db=db) == 0
    assert "1 team_members" in capsys.readouterr().out
    assert [m["userId"] for m in db.team_members.find()] == ["alice"]
    assert db.teams.find_one({"id": "t1"})["memberCount"] == 1


def test_leftovers_without_a_profile_count_too(capsys):
    """A follow of an already deleted account (possible before 2.1 fix batch 2) and nothing else."""
    db = mongomock.MongoClient()["follow_only"]
    db.users.insert_one({"userId": "alice"})
    db.user_profiles.insert_one({"userId": "alice"})
    db.follows.insert_one({"followerId": "alice", "followedId": "gone"})
    assert cleanup.main([], db=db) == 0
    out = capsys.readouterr().out
    assert "row): 1" in out and "1 follows" in out and "gone" not in out
    assert cleanup.main(["--confirm"], db=db) == 0
    assert db.follows.count_documents({}) == 0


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


def test_keeps_the_copy_the_server_query_returns_even_when_it_is_not_the_oldest(capsys, monkeypatch):
    db = world()
    newer = db.user_profiles.find_one({"userId": "bob", "displayName": "Bobby"})["_id"]
    real_find_one = type(db.user_profiles).find_one

    def storage_order(self, filter=None, *args, **kwargs):
        # Simulate MongoDB returning the newer copy first for the server's query.
        if self.name == "user_profiles" and filter == {"userId": "bob"}:
            return real_find_one(self, {"_id": newer}, *args, **kwargs)
        return real_find_one(self, filter, *args, **kwargs)

    monkeypatch.setattr(type(db.user_profiles), "find_one", storage_order)
    assert cleanup.main([], db=db) == 0
    assert "keep copy 2 of 2 by age" in capsys.readouterr().out
    assert cleanup.main(["--confirm"], db=db) == 0
    monkeypatch.undo()
    bobs = list(db.user_profiles.find({"userId": "bob"}))
    assert [b["displayName"] for b in bobs] == ["Bobby"]


def test_show_duplicates_prints_names_only_when_asked(capsys):
    db = world()
    cleanup.main(["--show-duplicates"], db=db)
    out = capsys.readouterr().out
    assert "copy 1 (by age): displayName='Bob'" in out and "-> KEEP (the server reads this one)" in out
    assert "copy 2 (by age): displayName='Bobby'" in out and "-> delete" in out
    assert "Privatename" not in out, "orphans are never shown"
    assert db.user_profiles.count_documents({}) == 4


# ======================== ONE PROFILE PER ACCOUNT (2.0 follow-up) ========================

def test_the_unique_profile_index_is_built_on_a_clean_database_and_blocks_a_second_copy():
    import pymongo.errors
    import pytest
    db = mongomock.MongoClient()["unique_ok"]
    db.user_profiles.insert_one({"userId": "alice"})
    assert social_system.ensure_profile_unique_index(db) is True
    with pytest.raises(pymongo.errors.DuplicateKeyError):
        db.user_profiles.insert_one({"userId": "alice"})


def test_with_duplicates_the_index_is_skipped_and_logged_and_startup_goes_on(capsys):
    db = world()                                   # bob has two copies
    assert social_system.ensure_profile_unique_index(db) is False
    assert "cleanup_orphan_profiles.py" in capsys.readouterr().out
    social_system.ensure_social_indexes(db)        # the other indexes are still created
    assert any(i.get("unique") for i in db.follows.index_information().values())


def test_get_user_profile_creates_one_profile_even_when_called_twice():
    import rewards_system
    db = mongomock.MongoClient()["create_once"]
    db.users.insert_one({"userId": "new-user"})
    social_system.ensure_profile_unique_index(db)
    first = rewards_system.get_user_profile(db, "new-user")
    second = rewards_system.get_user_profile(db, "new-user")
    assert db.user_profiles.count_documents({"userId": "new-user"}) == 1
    assert first["userId"] == second["userId"] == "new-user"


def test_get_user_profile_survives_losing_the_creation_race(monkeypatch):
    """Another request inserts the profile between our read and our write."""
    import pymongo.errors
    import rewards_system
    db = mongomock.MongoClient()["race"]
    db.users.insert_one({"userId": "racer"})
    social_system.ensure_profile_unique_index(db)
    collection_type = type(db.user_profiles)
    real_update_one = collection_type.update_one

    def racing_update_one(self, filter, update, *args, **kwargs):
        if self.name == "user_profiles" and kwargs.get("upsert"):
            self.insert_one({"userId": filter["userId"], "displayName": "Created by the other request"})
            raise pymongo.errors.DuplicateKeyError("E11000 duplicate key")
        return real_update_one(self, filter, update, *args, **kwargs)

    monkeypatch.setattr(collection_type, "update_one", racing_update_one)
    profile = rewards_system.get_user_profile(db, "racer")
    monkeypatch.undo()
    assert profile["displayName"] == "Created by the other request"
    assert db.user_profiles.count_documents({"userId": "racer"}) == 1


def test_get_user_profile_never_creates_one_for_a_deleted_account():
    import rewards_system
    db = mongomock.MongoClient()["no_account"]
    profile = rewards_system.get_user_profile(db, "deleted-user")
    assert profile["userId"] == "deleted-user"
    assert db.user_profiles.count_documents({}) == 0, "it would show up as Anonymous"

"""
A profile without a display name takes the account's real name once (Sign in
with Apple/Google name, email username); placeholders never count, and the
server never answers with "GreenHabit User".
"""

from datetime import datetime

import pytest

from tests.v2_helpers import make_client, new_db, new_user_id, reset_auth

import server  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


def account(db, uid, **user):
    db.users.insert_one({"userId": uid, "createdAt": datetime.utcnow(), **user})
    db.user_profiles.insert_one({"userId": uid, "createdAt": datetime.utcnow()})


@pytest.mark.parametrize("user,expected", [
    ({"displayName": "Burak C"}, "Burak C"),
    ({"displayName": "Eco Warrior"}, None),
    ({"displayName": None, "username": "burak01"}, "burak01"),
    ({"displayName": "GreenHabit User"}, None),
])
def test_profile_name_comes_from_the_account(monkeypatch, user, expected):
    db, uid = new_db(), new_user_id("me")
    account(db, uid, **user)
    client = make_client(monkeypatch, db, uid)
    assert client.get("/api/social/profile").json()["displayName"] == expected
    assert db.user_profiles.find_one({"userId": uid}).get("displayName") == expected


def test_a_name_already_set_is_never_replaced(monkeypatch):
    db, uid = new_db(), new_user_id("me")
    account(db, uid, displayName="Apple Name")
    db.user_profiles.update_one({"userId": uid}, {"$set": {"displayName": "Chosen"}})
    client = make_client(monkeypatch, db, uid)
    assert client.get("/api/social/profile").json()["displayName"] == "Chosen"


def test_no_greenhabit_user_placeholder_left_in_the_server():
    import glob
    import os
    root = os.path.join(os.path.dirname(__file__), "..")
    for path in glob.glob(os.path.join(root, "*.py")):
        text = open(path, encoding="utf-8").read()
        if os.path.basename(path) == "social_system.py":
            text = text.replace('"GreenHabit User", "Anonymous"', "")      # the placeholder list itself
        assert '"GreenHabit User"' not in text, path

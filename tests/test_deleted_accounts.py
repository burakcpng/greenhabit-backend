"""
2.1 fix batch 2: a deleted account disappears everywhere (leaderboards, rankings,
follower/following lists and counts, team member lists, search), can't be followed,
and opening its profile never creates it again (that made it show up as "Anonymous").
While a deletion runs, the account already counts as gone and its session is refused;
anything recreated meanwhile is swept at the end.
"""

from tests import v2_helpers  # noqa: F401  (sets JWT_SECRET first)
from tests.v2_helpers import add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import pytest
from fastapi import HTTPException

import accounts
import auth_system
import server


@pytest.fixture
def db():
    return new_db()


@pytest.fixture
def people(db):
    ids = {name: new_user_id(name) for name in ("viewer", "friend", "gone")}
    for name, uid in ids.items():
        add_profile(db, uid, name.capitalize())
    return ids


@pytest.fixture
def client(monkeypatch, db, people):
    yield make_client(monkeypatch, db, people["viewer"])
    reset_auth()


def leftovers(db, people):
    """The deleted account as an older bug left it: no users record, but a profile, follows, a team."""
    gone = people["gone"]
    db.users.delete_one({"userId": gone})
    db.user_profiles.update_one({"userId": gone}, {"$unset": {"displayName": ""}})     # "Anonymous"
    db.follows.insert_many([{"followerId": gone, "followedId": people["viewer"]},
                            {"followerId": people["viewer"], "followedId": gone}])
    team = make_team(db, people["viewer"])
    join_team(db, team, gone)
    join_team(db, team, people["friend"])
    return team


class TestLeftoversAreInvisible:
    def test_not_on_the_leaderboard_or_in_my_rank(self, db, client, people):
        leftovers(db, people)
        ranked = [r["userId"] for r in client.get("/api/ranking?limit=100").json()["rankings"]]
        assert people["gone"] not in ranked and people["friend"] in ranked
        assert client.get("/api/ranking").json()["totalUsers"] == 2
        nearby = [u["userId"] for u in client.get("/api/ranking/me").json()["nearbyUsers"]]
        assert people["gone"] not in nearby

    def test_not_in_follower_lists_or_counts(self, db, client, people):
        leftovers(db, people)
        me = client.get("/api/social/profile").json()
        assert me["followerCount"] == 0 and me["followingCount"] == 0
        followers = client.get(f"/api/users/{people['viewer']}/followers").json()
        following = client.get(f"/api/users/{people['viewer']}/following").json()
        assert followers["users"] == [] and followers["total"] == 0
        assert following["users"] == [] and following["total"] == 0

    def test_not_in_team_members(self, db, client, people):
        team = leftovers(db, people)
        members = [m["userId"] for m in client.get(f"/api/teams/{team}").json()["members"]]
        assert people["gone"] not in members and people["friend"] in members

    def test_not_in_search(self, db, client, people):
        leftovers(db, people)
        db.user_profiles.update_one({"userId": people["gone"]}, {"$set": {"displayName": "Gonzo"}})
        db.user_profiles.update_one({"userId": people["friend"]}, {"$set": {"displayName": "Gonda"}})
        found = [u["userId"] for u in client.get("/api/users/search", params={"query": "Gon"}).json()["users"]]
        assert people["gone"] not in found and people["friend"] in found


class TestNeverRecreated:
    def test_opening_the_profile_is_404_and_creates_nothing_even_for_a_moderator(self, db, client, people):
        gone = people["gone"]
        db.users.delete_one({"userId": gone})
        db.user_profiles.delete_many({"userId": gone})
        db.user_privacy.delete_many({"userId": gone})
        assert client.get(f"/api/users/{gone}/profile").status_code == 404
        db.users.update_one({"userId": people["viewer"]}, {"$set": {"isModerator": True}})
        assert client.get(f"/api/users/{gone}/profile").status_code == 404
        assert db.user_profiles.count_documents({"userId": gone}) == 0, "it would show up as Anonymous"

    def test_following_it_is_404(self, db, client, people):
        db.users.delete_one({"userId": people["gone"]})
        response = client.post(f"/api/users/{people['gone']}/follow")
        assert response.status_code == 404
        assert db.follows.count_documents({"followedId": people["gone"]}) == 0

    def test_a_live_account_still_works(self, db, client, people):
        assert client.get(f"/api/users/{people['friend']}/profile").status_code == 200
        assert client.post(f"/api/users/{people['friend']}/follow").status_code == 200


class TestDeletion:
    def test_while_it_runs_the_session_is_refused_and_it_counts_as_gone(self, db, monkeypatch, people):
        monkeypatch.setattr(auth_system, "account_db", lambda: db)
        auth_system.check_account(people["gone"], "/api/tasks")              # fine before
        accounts.mark_deleting(db, people["gone"])
        with pytest.raises(HTTPException) as refused:
            auth_system.check_account(people["gone"], "/api/tasks")
        assert refused.value.status_code == 401
        assert accounts.gone_ids(db, [people["gone"], people["friend"]]) == {people["gone"]}

    def test_anything_recreated_meanwhile_is_swept(self, db, client, monkeypatch, people):
        import photos
        real = photos.delete_user

        def racing(database, user_id):
            # Late in the deletion (after the social cleanup), another request recreates its
            # profile and a follow, as opening a deleted profile used to.
            database.user_profiles.insert_one({"userId": user_id})
            database.follows.insert_one({"followerId": people["friend"], "followedId": user_id})
            return real(database, user_id)

        monkeypatch.setattr(photos, "delete_user", racing)
        as_user(people["gone"])
        assert client.delete("/api/user/delete").status_code == 200
        assert db.users.count_documents({"userId": people["gone"]}) == 0
        assert db.user_profiles.count_documents({"userId": people["gone"]}) == 0
        assert db.follows.count_documents({"followedId": people["gone"]}) == 0

    def test_a_deletion_that_fails_midway_leaves_the_account_usable(self, db, client, monkeypatch, people):
        import photos

        def broken(database, user_id):
            raise RuntimeError("storage down")

        monkeypatch.setattr(photos, "delete_user", broken)
        monkeypatch.setattr(auth_system, "account_db", lambda: db)
        as_user(people["gone"])
        assert client.delete("/api/user/delete").status_code == 500
        auth_system.check_account(people["gone"], "/api/user/delete")      # not refused: can retry
        assert accounts.exists(db, people["gone"])

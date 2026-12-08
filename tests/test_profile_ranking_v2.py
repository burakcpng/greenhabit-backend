"""
Profiles, ranking, team stats/leaderboard/members, /profile, export and
calendar: everything reads the points ledger and challenge completions.
"""

import json
import os
from datetime import date, datetime, timedelta

import pytest

from tests.v2_helpers import add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import challenge_system as cs
import points_ledger

SEED = json.load(open(os.path.join(os.path.dirname(__file__), "..", "seed", "challenges_general.json"),
                      encoding="utf-8"))


@pytest.fixture
def db():
    database = new_db()
    cs.upsert_seed(database, SEED["challenges"], scope="global")
    return database


@pytest.fixture
def me(db):
    uid = new_user_id("me")
    add_profile(db, uid, "Me")
    return uid


@pytest.fixture
def client(monkeypatch, db, me):
    yield make_client(monkeypatch, db, me)
    reset_auth()


def finish(client, db, user, keys, **complete_body):
    """Add and complete the catalog challenges `keys` as `user`; returns total points."""
    as_user(user)
    total = 0
    for key in keys:
        doc = db.challenges.find_one({"seedKey": key})
        inst = client.post(f"/api/challenges/{doc['id']}/add").json()["instance"]
        body = client.post(f"/api/me/challenges/{inst['id']}/complete", json=complete_body or None).json()
        total += body["pointsAwarded"]
    return total


def points(db, key):
    return db.challenges.find_one({"seedKey": key})["points"]


# ======================== PROFILES ========================

class TestOwnProfile:
    def test_points_count_and_first_page(self, db, client, me):
        total = finish(client, db, me, ["G1", "G2", "G3"], photoRef="pic.jpg")
        db.user_profiles.update_one({"userId": me}, {"$set": {"totalPoints": 9999, "tasksCompleted": 50}})
        profile = client.get("/api/social/profile").json()
        assert profile["totalPoints"] == total and profile["level"] == points_ledger.level_for(total)
        assert profile["challengesCompleted"] == 3
        assert "weeklyStats" not in profile and "tasksCompleted" not in profile
        rows = profile["completedChallenges"]
        assert [r["title"] for r in rows] == [db.challenges.find_one({"seedKey": k})["title"] for k in ("G3", "G2", "G1")]
        assert rows[0]["pointsEarned"] == points(db, "G3") and rows[0]["photoRef"] == "pic.jpg"
        assert rows[0]["completedAt"].endswith("Z") and profile["completedChallengesNextCursor"] is None

    def test_rewards_profile_endpoint(self, db, client, me):
        total = finish(client, db, me, ["G4"])
        body = client.get("/api/profile").json()
        assert body["totalPoints"] == total and body["level"] == 1 and body["challengesCompleted"] == 1
        assert "tasksCompleted" not in body


class TestOtherProfiles:
    @pytest.fixture
    def other(self, db, client):
        uid = new_user_id("other")
        add_profile(db, uid, "Other")
        finish(client, db, uid, ["G5", "G6"], photoRef="secret.jpg")
        return uid

    def test_public_profile_hides_photo(self, db, client, me, other):
        as_user(me)
        profile = client.get(f"/api/users/{other}/profile").json()
        assert profile["totalPoints"] == points(db, "G5") + points(db, "G6")
        assert profile["challengesCompleted"] == 2
        assert all("photoRef" not in r for r in profile["completedChallenges"])

    def test_show_stats_off_hides_points_and_list(self, db, client, me, other):
        db.user_privacy.update_one({"userId": other}, {"$set": {"showStats": False}})
        as_user(me)
        profile = client.get(f"/api/users/{other}/profile").json()
        assert profile["totalPoints"] == 0 and profile["challengesCompleted"] == 0
        assert profile["completedChallenges"] == []
        assert client.get(f"/api/users/{other}/completed-challenges").json()["challenges"] == []

    def test_private_profile_only_for_followers(self, db, client, me, other):
        db.user_privacy.update_one({"userId": other}, {"$set": {"profilePublic": False}})
        as_user(me)
        assert client.get(f"/api/users/{other}/completed-challenges").json()["challenges"] == []
        db.follows.insert_one({"followerId": me, "followedId": other})
        assert len(client.get(f"/api/users/{other}/completed-challenges").json()["challenges"]) == 2

    @pytest.mark.parametrize("who_blocks", ["me", "them"])
    def test_blocked_is_403(self, db, client, me, other, who_blocks):
        blocker, blocked = (me, other) if who_blocks == "me" else (other, me)
        db.user_blocks.insert_one({"blockerUserId": blocker, "blockedUserId": blocked})
        as_user(me)
        assert client.get(f"/api/users/{other}/completed-challenges").status_code == 403

    def test_banned_is_403(self, db, client, me, other):
        db.users.update_one({"userId": other}, {"$set": {"isBanned": True}})
        as_user(me)
        assert client.get(f"/api/users/{other}/completed-challenges").status_code == 403


class TestCompletedList:
    def test_pagination_newest_first(self, db, client, me):
        keys = [f"G{i}" for i in range(1, 16)]
        finish(client, db, me, keys)
        # distinct, increasing completion times
        for n, inst in enumerate(db.user_challenges.find({"userId": me}).sort("addedAt", 1)):
            db.user_challenges.update_one({"id": inst["id"]},
                                          {"$set": {"completedAt": datetime(2030, 1, 1) + timedelta(minutes=n)}})
        first = client.get(f"/api/users/{me}/completed-challenges").json()
        assert len(first["challenges"]) == 10 and first["nextCursor"]
        second = client.get(f"/api/users/{me}/completed-challenges", params={"cursor": first["nextCursor"]}).json()
        assert len(second["challenges"]) == 5 and second["nextCursor"] is None
        ids = [r["id"] for r in first["challenges"] + second["challenges"]]
        assert len(set(ids)) == 15
        stamps = [r["completedAt"] for r in first["challenges"] + second["challenges"]]
        assert stamps == sorted(stamps, reverse=True)

    @pytest.mark.parametrize("params", [{"cursor": "!!bad"}, {"limit": 0}, {"limit": 51}])
    def test_invalid_paging(self, client, me, params):
        assert client.get(f"/api/users/{me}/completed-challenges", params=params).status_code == 422

    def test_hidden_challenges_are_left_out_but_points_stay(self, db, client, me):
        total = finish(client, db, me, ["G1", "G2"])
        db.challenges.update_one({"seedKey": "G1"}, {"$set": {"hidden": True}})
        rows = client.get(f"/api/users/{me}/completed-challenges").json()["challenges"]
        assert [r["title"] for r in rows] == [db.challenges.find_one({"seedKey": "G2"})["title"]]
        profile = client.get("/api/social/profile").json()
        assert profile["challengesCompleted"] == 1 and profile["totalPoints"] == total


# ======================== RANKING ========================

class TestRanking:
    def test_ranked_by_ledger_points(self, db, client, me):
        a, b = new_user_id("a"), new_user_id("b")
        add_profile(db, a, "A")
        add_profile(db, b, "B")
        pa = finish(client, db, a, ["G1"])
        pb = finish(client, db, b, ["G2", "G3", "G4"])
        db.user_profiles.update_one({"userId": a}, {"$set": {"totalPoints": 100000}})   # stale field ignored
        as_user(me)
        body = client.get("/api/ranking").json()
        rows = {r["userId"]: r for r in body["rankings"]}
        assert rows[a]["points"] == pa and rows[b]["points"] == pb and rows[me]["points"] == 0
        assert rows[b]["challengesCompleted"] == 3 and "tasksCompleted" not in rows[b]
        points_in_order = [r["points"] for r in body["rankings"]]
        assert points_in_order == sorted(points_in_order, reverse=True)
        assert body["rankings"][-1]["userId"] == me

    def test_opted_out_blocked_and_banned_are_left_out(self, db, client, me):
        out, blocked, banned = new_user_id("out"), new_user_id("blk"), new_user_id("ban")
        for uid in (out, blocked, banned):
            add_profile(db, uid, uid)
        db.user_privacy.update_one({"userId": out}, {"$set": {"appearInLeaderboard": False}})
        db.user_blocks.insert_one({"blockerUserId": me, "blockedUserId": blocked})
        db.users.update_one({"userId": banned}, {"$set": {"isBanned": True}})
        as_user(me)
        ids = {r["userId"] for r in client.get("/api/ranking").json()["rankings"]}
        assert ids.isdisjoint({out, blocked, banned}) and me in ids

    def test_my_rank(self, db, client, me):
        total = finish(client, db, me, ["G1"])
        body = client.get("/api/ranking/me").json()
        assert body["points"] == total and body["rank"] == 1


# ======================== TEAMS ========================

class TestTeams:
    def test_points_since_joining(self, db, client, me):
        owner = new_user_id("owner")
        add_profile(db, owner, "Owner")
        team_id = make_team(db, owner)
        before = finish(client, db, me, ["G1"])                 # earned before joining
        db.points_ledger.update_many({"userId": me}, {"$set": {"createdAt": datetime(2020, 1, 1)}})
        db.user_challenges.update_many({"userId": me}, {"$set": {"completedAt": datetime(2020, 1, 1)}})
        join_team(db, team_id, me, joined_at=datetime(2021, 1, 1))
        after = finish(client, db, me, ["G2", "G3"])
        owner_pts = finish(client, db, owner, ["G4"])
        as_user(me)

        board = client.get(f"/api/teams/{team_id}/leaderboard").json()["leaderboard"]
        rows = {r["userId"]: r for r in board}
        assert rows[me]["pointsSinceJoining"] == after and rows[me]["challengesCompletedSinceJoining"] == 2
        assert rows[owner]["pointsSinceJoining"] == owner_pts
        assert board[0]["rank"] == 1 and board[0]["pointsSinceJoining"] == max(after, owner_pts)

        stats = client.get(f"/api/teams/{team_id}/stats").json()
        assert stats["totalPoints"] == after + owner_pts and stats["challengesCompleted"] == 3
        assert "tasksCompleted" not in stats

        members = {m["userId"]: m for m in client.get(f"/api/teams/{team_id}").json()["members"]}
        assert members[me]["pointsSinceJoining"] == after
        assert members[me]["level"] == points_ledger.level_for(before + after)

    def test_leaver_no_longer_counts(self, db, client, me):
        owner = new_user_id("owner")
        add_profile(db, owner, "Owner")
        team_id = make_team(db, owner)
        join_team(db, team_id, me, joined_at=datetime(2021, 1, 1))
        finish(client, db, me, ["G1"])
        as_user(me)
        client.post(f"/api/teams/{team_id}/leave")
        as_user(owner)
        assert client.get(f"/api/teams/{team_id}/stats").json()["totalPoints"] == 0
        assert points_ledger.total_points(db, me) == points(db, "G1")      # points stay with the user


# ======================== EXPORT AND CALENDAR ========================

class TestExportAndCalendar:
    def test_export_lists_challenges_and_points(self, db, client, me):
        today = date.today()
        finish(client, db, me, ["G1", "G2"])
        task_id = client.post("/api/tasks", json={"title": "t", "details": "", "category": "other",
                                                  "date": today.isoformat()}).json()["taskId"]
        client.patch(f"/api/tasks/{task_id}", json={"isCompleted": True,
                                                    "completionLocalDate": today.isoformat()})
        body = client.get("/api/tasks/export", params={"year": today.year, "month": today.month}).json()
        assert body["count"] == 1 and "points" not in body["tasks"][0]
        assert body["challengeCount"] == 2 and body["totalPoints"] == points(db, "G1") + points(db, "G2")
        assert {"title", "category", "pointsEarned", "completedAt", "photoRef"} <= set(body["challenges"][0])

    def test_calendar_challenge_counts(self, db, client, me):
        g1, g2 = db.challenges.find_one({"seedKey": "G1"}), db.challenges.find_one({"seedKey": "G2"})
        a = client.post(f"/api/challenges/{g1['id']}/add").json()["instance"]
        b = client.post(f"/api/challenges/{g2['id']}/add").json()["instance"]
        client.patch(f"/api/me/challenges/{a['id']}", json={"plannedDate": "2030-03-05"})
        client.patch(f"/api/me/challenges/{b['id']}", json={"plannedDate": "2030-03-05"})
        client.post(f"/api/me/challenges/{b['id']}/complete", json={"completionLocalDate": "2030-03-06"})
        body = client.get("/api/calendar/2030/3").json()
        assert body["challengeCounts"] == [
            {"date": "2030-03-05", "plannedCount": 2, "completedCount": 0},
            {"date": "2030-03-06", "plannedCount": 0, "completedCount": 1},
        ]
        assert "days" in body                                   # tasks/habits unchanged

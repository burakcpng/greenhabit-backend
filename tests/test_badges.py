"""
v2 badges (badge_system.py): 39 badges, none gives points; unlockedAt stored
once per badge; progress (current / target) for locked ones; checked on
challenge completion, like, suggestion accept and team join (and catch-up on
listing); profiles show the unlocked ones (privacy respected); account
deletion removes them.
"""

import json
import os
from datetime import datetime, timedelta

import pytest

from tests.v2_helpers import (add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id,
                              reset_auth)

import server  # noqa: E402,F401  (after the helpers, which set JWT_SECRET)
import badge_system as bs
import challenge_system as cs
import points_ledger

SEED = json.load(open(os.path.join(os.path.dirname(__file__), "..", "seed", "challenges_general.json"),
                      encoding="utf-8"))


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


@pytest.fixture
def db():
    database = new_db()
    import streak_system
    streak_system.ensure_streak_indexes(database)     # one streak day per date, as in production
    cs.upsert_seed(database, SEED["challenges"], scope="global")
    return database


@pytest.fixture
def me(db):
    uid = new_user_id("me")
    add_profile(db, uid, "Me")
    return uid


@pytest.fixture
def client(monkeypatch, db, me):
    return make_client(monkeypatch, db, me)


def catalog(db, category=None, n=0):
    query = {"scope": "global", "requiresFriend": {"$ne": True}}       # friend ones can't be added solo
    if category:
        query["category"] = category
    return list(db.challenges.find(query).sort("seedKey", 1))[n]


def add_and_complete(client, challenge_id, day=None, **body):
    inst = client.post(f"/api/challenges/{challenge_id}/add").json()["instance"]
    payload = dict(body)
    if day:
        payload.update({"completionLocalDate": day, "timezoneIdentifier": "UTC"})
    response = client.post(f"/api/me/challenges/{inst['id']}/complete", json=payload or None)
    assert response.status_code == 200, response.text
    return response.json()


def completed(db, user_id, category="physical", day="2026-12-01", n=1, **extra):
    for i in range(n):
        row_id = f"{user_id}-{category}-{day}-{i}-{extra.get('sourceScope', '')}"
        db.user_challenges.insert_one({"id": row_id,
                                       "userId": user_id, "challengeId": f"c-{row_id}", "cycle": 0,
                                       "status": "completed", "category": category,
                                       "completionLocalDate": day, "completedAt": datetime.utcnow(), **extra})


def unlocked(db, user_id):
    return set(bs.unlocked_map(db, user_id))


# ---------------- catalog ----------------

def test_forty_three_badges_in_display_order():
    assert len(bs.BADGES) == 43 and len(set(bs.BADGE_IDS)) == 43
    assert bs.BADGE_IDS[:6] == ["points_25", "points_50", "points_100", "points_200", "points_500", "points_1000"]
    assert bs.BADGE_IDS[6:9] == ["cat_physical_bronze", "cat_physical_silver", "cat_physical_gold"]
    assert dict(bs.BADGES)["cat_calm_mental_gold"] == 15
    assert dict(bs.BADGES)["cat_friends_gold"] == 15 and dict(bs.BADGES)["first_friend_challenge"] == 1
    assert bs.BADGE_IDS[-1] == "first_friend_challenge"
    assert [key for key, _ in cs.CHALLENGE_CATEGORIES] == bs.CATEGORIES, "same categories, same order"


# ---------------- unlocking ----------------

def test_points_milestones_follow_the_ledger_and_give_nothing(db, me):
    points_ledger.record_entry(db, user_id=me, amount=60, reason=points_ledger.REASON_CHALLENGE_COMPLETION,
                               idempotency_key="k1", refs={})
    new = {b["id"] for b in bs.check(db, me)}
    assert {"points_25", "points_50"} <= new and "points_100" not in new
    assert points_ledger.total_points(db, me) == 60, "badges add no points"
    assert bs.check(db, me) == [], "never unlocked twice"


def test_category_tiers_at_1_5_15(db, me):
    completed(db, me, "food_cooking", n=4)
    assert {"cat_food_cooking_bronze"} <= unlocked(db, me) | {b["id"] for b in bs.check(db, me)}
    assert "cat_food_cooking_silver" not in unlocked(db, me)
    completed(db, me, "food_cooking", day="2026-12-02", n=1)
    bs.check(db, me)
    assert "cat_food_cooking_silver" in unlocked(db, me)
    listing = {b["id"]: b for b in bs.list_badges(db, me)["badges"]}
    gold = listing["cat_food_cooking_gold"]
    assert gold == {"id": "cat_food_cooking_gold", "target": 15, "current": 5, "unlocked": False, "unlockedAt": None}
    assert listing["cat_food_cooking_bronze"]["current"] == 1, "progress is capped at the target"


def test_specials_from_data(db, me):
    completed(db, me, "physical", day="2026-12-03", n=3, photoRef="local-photo-1")
    completed(db, me, "calm_mental", day="2026-12-04", n=1, sourceScope="team")
    db.user_profiles.update_one({"userId": me}, {"$set": {"currentStreak": 2, "longestStreak": 8}})
    new = {b["id"] for b in bs.check(db, me)}
    assert {"first_challenge", "first_photo", "three_in_a_day", "first_team_challenge", "streak_7"} <= new
    assert "streak_30" not in new
    streak_30 = next(b for b in bs.list_badges(db, me)["badges"] if b["id"] == "streak_30")
    assert streak_30["current"] == 8, "the best streak so far"


def test_three_in_a_day_needs_the_same_day(db, me):
    completed(db, me, "physical", day="2026-12-01", n=2)
    completed(db, me, "physical", day="2026-12-02", n=2)
    bs.check(db, me)
    assert "three_in_a_day" not in unlocked(db, me)


# ---------------- triggers ----------------

def test_completion_returns_new_badges_and_the_streak_milestone(db, me, client):
    body = add_and_complete(client, catalog(db, "physical")["id"], day="2030-01-01")
    assert {"first_challenge", "cat_physical_bronze"} <= {b["id"] for b in body["newBadges"]}
    assert body["streakMilestone"] is None
    second = add_and_complete(client, catalog(db, "physical", 1)["id"], day="2030-01-01")
    assert {b["id"] for b in second["newBadges"]}.isdisjoint({"first_challenge", "cat_physical_bronze"})
    row = db.user_badges.find_one({"userId": me, "badgeId": "first_challenge"})
    assert isinstance(row["unlockedAt"], datetime)


def test_streak_milestone_only_when_reached_today():
    assert bs.streak_milestone({"currentStreak": 7, "isDuplicate": False}) == 7
    assert bs.streak_milestone({"currentStreak": 30, "isDuplicate": False}) == 30
    assert bs.streak_milestone({"currentStreak": 7, "isDuplicate": True}) is None, "second completion that day"
    assert bs.streak_milestone({"currentStreak": 8}) is None
    assert bs.streak_milestone(None) is None


def utc_today():
    from datetime import timezone
    return datetime.now(timezone.utc).date()


def test_seventh_day_in_a_row_returns_the_milestone(db, me, client):
    today = utc_today()
    # Six days in a row up to yesterday (the server only accepts today's completions).
    db.user_profiles.update_one({"userId": me}, {"$set": {
        "currentStreak": 6, "longestStreak": 6, "streakVersion": 1,
        "lastCompletedLocalDate": (today - timedelta(days=1)).isoformat()}})
    body = add_and_complete(client, catalog(db, n=0)["id"], day=today.isoformat())
    assert body["streakInfo"]["currentStreak"] == 7
    assert body["streakMilestone"] == 7
    assert "streak_7" in {b["id"] for b in body["newBadges"]}
    again = add_and_complete(client, catalog(db, n=1)["id"], day=today.isoformat())
    assert again["streakMilestone"] is None, "once per day"


def test_task_completion_checks_badges(db, me, client):
    today = utc_today().isoformat()
    task_id = client.post("/api/tasks", json={"title": "Morning run", "details": "", "category": "physical",
                                              "date": today}).json()["taskId"]
    body = client.patch(f"/api/tasks/{task_id}", json={"isCompleted": True, "completionLocalDate": today,
                                                       "timezoneIdentifier": "UTC"}).json()
    assert body["newBadges"] == [], "tasks alone unlock no challenge badges"
    assert body["streakMilestone"] is None


def test_like_unlocks_crowd_favorite_for_the_creator(db, me, client):
    cid = client.post("/api/challenges", json={"title": "Swim the lake", "description": "Across.",
                                               "category": "physical", "points": 5}).json()["challenge"]["id"]
    for n in range(10):
        fan = new_user_id(f"fan{n}")
        add_profile(db, fan, f"Fan {n}")
        as_user(fan)
        assert client.post(f"/api/challenges/{cid}/like").status_code == 200
        if n == 8:
            assert "likes_10" not in unlocked(db, me)
    assert "likes_10" in unlocked(db, me)
    assert unlocked(db, fan) == set(), "the liker gets nothing"


def test_join_by_code_unlocks_team_player_and_it_stays(db, me, client):
    owner = new_user_id("owner")
    add_profile(db, owner, "Owner")
    team_id = make_team(db, owner)
    assert "joined_team" in unlocked(db, owner), "creating a team is joining it"
    as_user(owner)
    code = client.post(f"/api/teams/{team_id}/join-code").json()["joinCode"]
    as_user(me)
    assert client.post("/api/teams/join", json={"code": code}).status_code == 200
    assert "joined_team" in unlocked(db, me)
    client.post(f"/api/teams/{team_id}/leave")
    assert "joined_team" in unlocked(db, me), "a badge stays"


def test_accepted_suggestion_unlocks_idea_maker(db, me, client):
    owner = new_user_id("owner")
    add_profile(db, owner, "Owner")
    team_id = make_team(db, owner)
    join_team(db, team_id, me)
    cid = client.post("/api/challenges", json={"title": "Bake bread", "description": "From scratch.",
                                               "category": "food_cooking", "points": 4}).json()["challenge"]["id"]
    assert client.post(f"/api/challenges/{cid}/suggest").status_code == 201
    as_user(owner)
    sid = client.get(f"/api/teams/{team_id}/suggestions").json()["suggestions"][0]["id"]
    assert "suggestion_accepted" not in unlocked(db, me)
    assert client.post(f"/api/teams/{team_id}/suggestions/{sid}/accept").status_code == 200
    assert "suggestion_accepted" in unlocked(db, me)


def test_a_failing_check_never_breaks_the_action(db, me, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("down")
    monkeypatch.setattr(bs, "check", broken)
    assert bs.safe_check(db, me) == []


# ---------------- endpoints, profiles, deletion ----------------

def test_badges_endpoint_lists_all_with_progress(db, me, client):
    add_and_complete(client, catalog(db, "physical")["id"], day="2030-01-01")
    body = client.get("/api/badges").json()
    assert body["total"] == 43 and len(body["badges"]) == 43
    assert body["unlockedCount"] == sum(b["unlocked"] for b in body["badges"]) >= 2
    first = next(b for b in body["badges"] if b["id"] == "first_challenge")
    assert first["unlocked"] and first["unlockedAt"] and first["current"] == first["target"] == 1
    assert client.get("/api/achievements").json()["total"] == 43, "the old path serves badges"


def test_listing_catches_up_missed_unlocks(db, me, client):
    completed(db, me, "travel_culture")
    body = client.get("/api/badges").json()
    assert {"first_challenge", "cat_travel_culture_bronze"} <= {b["id"] for b in body["newBadges"]}
    assert client.get("/api/badges").json()["newBadges"] == []


def test_profiles_show_unlocked_badges_and_respect_privacy(db, me, client):
    completed(db, me, "physical")
    bs.check(db, me)
    viewer = new_user_id("viewer")
    add_profile(db, viewer, "Viewer")
    as_user(viewer)
    profile = client.get(f"/api/users/{me}/profile").json()
    assert {b["id"] for b in profile["badges"]} == {"first_challenge", "cat_physical_bronze"}
    assert profile["achievements"] == []
    db.user_privacy.update_one({"userId": me}, {"$set": {"showAchievements": False}})
    assert client.get(f"/api/users/{me}/profile").json()["badges"] == []


def test_account_deletion_removes_badges(db, me, client):
    completed(db, me, "physical")
    bs.check(db, me)
    assert db.user_badges.count_documents({"userId": me}) > 0
    assert client.delete("/api/user/delete").status_code == 200
    assert db.user_badges.count_documents({"userId": me}) == 0

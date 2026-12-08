"""
v2 step 1: CO₂ and Learn removed, interim 1-10 points, share and webhook hardening,
fixed achievements, reset script.

Runs on mongomock (pip install -r requirements-dev.txt), like test_habit_system.py.
Push notifications and Telegram calls are stubbed: nothing leaves the process.
"""

import importlib.util
import os
import sys
import uuid
from datetime import datetime

os.environ.setdefault("JWT_SECRET", "test-secret-for-v2-step1-tests-0123456789abcdef")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import mongomock
import pytest
from fastapi.testclient import TestClient

import habit_system
import notification_system
import server
import task_templates
import telegram_notifications
from auth_system import get_current_user
from points import DEFAULT_POINTS, MAX_POINTS, MIN_POINTS, clamp_points
from rewards_system import check_new_achievements

WEBHOOK = "/api/telegram/webhook"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
CO2_KEYS = {"co2Kg", "co2Saved", "estimatedImpact"}


# ======================== FIXTURES ========================

@pytest.fixture
def db():
    database = mongomock.MongoClient().greenhabit_v2_test
    habit_system.ensure_habit_indexes(database)
    return database


@pytest.fixture
def user_id():
    # Unique per test: the rate limiter keeps in-memory state per user.
    return f"user-{uuid.uuid4()}"


@pytest.fixture
def client(db, user_id, monkeypatch):
    monkeypatch.setattr(server, "get_db", lambda: db)
    monkeypatch.setattr(server, "check_toggle_cooldown", lambda *a, **k: True)

    async def no_push(*args, **kwargs):
        return None

    monkeypatch.setattr(notification_system, "send_push_notification", no_push)
    server.app.dependency_overrides[get_current_user] = lambda: user_id
    yield TestClient(server.app)
    server.app.dependency_overrides.clear()


def as_user(uid: str):
    server.app.dependency_overrides[get_current_user] = lambda: uid


def add_profile(db, uid: str, name: str = "Someone"):
    db.user_profiles.insert_one({"userId": uid, "displayName": name, "totalPoints": 0,
                                 "unlockedAchievements": [], "createdAt": datetime.utcnow()})


def create_task(client, **fields) -> dict:
    body = {"title": "Walk to the shop", "details": "", "category": "travel_culture",
            "date": "2030-01-01"}
    body.update(fields)
    response = client.post("/api/tasks", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def stored_task(db, task_id: str) -> dict:
    return db.tasks.find_one({"id": task_id})


def assert_no_co2_keys(value):
    """Walk a JSON response and fail on any CO₂-era key."""
    if isinstance(value, dict):
        leaked = CO2_KEYS & set(value)
        assert not leaked, f"CO₂ keys still in response: {leaked}"
        for item in value.values():
            assert_no_co2_keys(item)
    elif isinstance(value, list):
        for item in value:
            assert_no_co2_keys(item)


# ======================== POINTS: clamp_points ========================

class TestClampPoints:
    @pytest.mark.parametrize("value, expected", [
        (None, DEFAULT_POINTS), (1, 1), (5, 5), (10, 10),
        (0, MIN_POINTS), (-5, MIN_POINTS), (11, MAX_POINTS), (1_000_000, MAX_POINTS),
        ("7", 7), ("lots", DEFAULT_POINTS), (True, DEFAULT_POINTS), (7.9, 7),
    ])
    def test_clamp(self, value, expected):
        assert clamp_points(value) == expected

    def test_range_and_default(self):
        assert (MIN_POINTS, MAX_POINTS, DEFAULT_POINTS) == (1, 10, 3)


# ======================== POINTS: tasks and habits ========================

class TestTaskAndHabitPoints:
    @pytest.mark.parametrize("sent, stored", [(7, 7), (0, 1), (-5, 1), (11, 10), (99, 10), (1, 1), (10, 10)])
    def test_task_points_are_clamped(self, db, client, sent, stored):
        task_id = create_task(client, points=sent)["taskId"]
        assert stored_task(db, task_id)["points"] == stored

    def test_task_points_default_to_3(self, db, client):
        task_id = create_task(client)["taskId"]
        assert stored_task(db, task_id)["points"] == 3

    def test_non_integer_points_are_rejected(self, client):
        response = client.post("/api/tasks", json={
            "title": "x", "details": "", "category": "physical", "points": "lots"})
        assert response.status_code == 422

    def test_task_document_has_no_co2_fields(self, db, client):
        task_id = create_task(client, points=4, co2Kg=9.9, estimatedImpact="Saves ~9.9kg CO₂")["taskId"]
        doc = stored_task(db, task_id)
        assert not (CO2_KEYS & set(doc))
        assert doc["points"] == 4    # client co2 is ignored, points are not derived from it

    def test_habit_points_clamped_default_and_copied_to_instances(self, db, client):
        body = {"title": "Stretch", "category": "social_home", "recurrence": {"type": "daily"}}
        default = client.post("/api/habits?tz=UTC", json=body).json()["habit"]
        assert default["points"] == 3 and not (CO2_KEYS & set(default))

        big = client.post("/api/habits?tz=UTC", json={**body, "title": "Big", "points": 50}).json()["habit"]
        assert big["points"] == 10

        edited = client.patch(f"/api/habits/{big['id']}?tz=UTC", json={"points": 0}).json()["habit"]
        assert edited["points"] == 1

        today = habit_system.today_for("UTC").isoformat()
        tasks = client.get("/api/tasks", params={"date": today, "tz": "UTC"}).json()
        assert sorted(t["points"] for t in tasks) == [1, 3]
        assert_no_co2_keys(tasks)

    def test_ai_suggestions_have_points_in_range_and_no_co2(self, client):
        for _ in range(10):
            tasks = client.post("/api/ai/generate-tasks").json()["tasks"]
            assert tasks
            assert all(MIN_POINTS <= t["points"] <= MAX_POINTS for t in tasks)
            assert_no_co2_keys(tasks)

    def test_templates_carry_no_co2(self):
        templates = [t for pool in task_templates.TASK_POOL.values() for t in pool]
        assert len(templates) == 84
        assert all(set(t) == {"title", "details", "points"} for t in templates)
        assert not hasattr(task_templates, "parse_co2_impact")


# ======================== CO₂ AND LEARN ARE GONE ========================

class TestRemovedSurface:
    @pytest.mark.parametrize("method, path", [
        ("get", "/api/learning"),
        ("get", "/api/calc/transport/modes"),
        ("get", "/api/calc/spend/sectors"),
        ("post", "/api/calc/transport"),
        ("post", "/api/calc/spend"),
    ])
    def test_endpoints_are_404(self, client, method, path):
        assert getattr(client, method)(path).status_code == 404

    def test_stats_export_and_profile_have_no_co2(self, db, client, user_id):
        add_profile(db, user_id)
        task_id = create_task(client, points=5, date=datetime.utcnow().date().isoformat())["taskId"]
        db.tasks.update_one({"id": task_id}, {"$set": {"isCompleted": True, "completedAt": datetime.utcnow()}})

        weekly = client.get("/api/stats/weekly").json()
        monthly = client.get("/api/stats/monthly").json()
        now = datetime.utcnow()
        export = client.get("/api/tasks/export", params={"year": now.year, "month": now.month}).json()
        profile = client.get("/api/social/profile").json()
        for response in (weekly, monthly, export, profile):
            assert_no_co2_keys(response)
        assert weekly["totalPoints"] == 5
        assert export["count"] == 1 and "evidenceImageData" not in export["tasks"][0]

    def test_team_stats_have_no_co2(self, db, client, user_id):
        import team_system
        add_profile(db, user_id)
        team_id = team_system.create_team(db, user_id, "Volunteers")["teamId"]
        stats = client.get(f"/api/teams/{team_id}/stats").json()
        assert_no_co2_keys(stats)


# ======================== sharedBy IS NOT TRUSTED ========================

def test_create_task_ignores_client_shared_by(db, client):
    task_id = create_task(client, sharedBy="victim-user")["taskId"]
    assert stored_task(db, task_id)["sharedBy"] is None


# ======================== FRIEND SHARES ========================

class TestFriendShares:
    @pytest.fixture
    def recipient(self, db):
        uid = f"recipient-{uuid.uuid4()}"
        add_profile(db, uid, "Recipient")
        return uid

    def share(self, client, recipient, **fields):
        body = {"recipientId": recipient, "title": "Cycle today", "details": "", "category": "travel_culture"}
        body.update(fields)
        return client.post("/api/shares", json=body)

    @pytest.mark.parametrize("sent, stored", [(1_000_000, 10), (0, 1), (-3, 1), (6, 6), (None, 3)])
    def test_client_points_are_clamped(self, db, client, recipient, sent, stored):
        fields = {} if sent is None else {"points": sent}
        assert self.share(client, recipient, **fields).status_code == 200
        assert db.task_shares.find_one({"recipientId": recipient})["taskPoints"] == stored

    def test_owned_source_task_points_win_over_client_value(self, db, client, recipient):
        task_id = create_task(client, points=4)["taskId"]
        self.share(client, recipient, taskId=task_id, points=1_000_000)
        assert db.task_shares.find_one({"recipientId": recipient})["taskPoints"] == 4

    def test_someone_elses_task_id_is_not_used(self, db, client, recipient):
        db.tasks.insert_one({"id": "foreign-task", "userId": "other-user", "points": 9})
        self.share(client, recipient, taskId="foreign-task", points=2)
        assert db.task_shares.find_one({"recipientId": recipient})["taskPoints"] == 2

    def test_source_task_with_legacy_large_points_is_clamped(self, db, client, user_id, recipient):
        db.tasks.insert_one({"id": "legacy-task", "userId": user_id, "points": 80})
        self.share(client, recipient, taskId="legacy-task")
        assert db.task_shares.find_one({"recipientId": recipient})["taskPoints"] == 10

    @pytest.mark.parametrize("fields", [{"title": "fuck this"}, {"details": "fuck this"}])
    def test_profanity_is_rejected(self, db, client, recipient, fields):
        response = self.share(client, recipient, **fields)
        assert response.status_code == 422
        assert db.task_shares.count_documents({}) == 0

    def test_photo_is_not_stored_or_returned(self, db, client, recipient):
        self.share(client, recipient, photoData="aGVsbG8=", estimatedImpact="Saves ~2kg CO₂")
        doc = db.task_shares.find_one({"recipientId": recipient})
        assert "taskPhotoData" not in doc and "taskEstimatedImpact" not in doc

        as_user(recipient)
        incoming = client.get("/api/shares/incoming").json()
        assert incoming["shares"] and all("photoData" not in s for s in incoming["shares"])

    def test_accept_clamps_points_of_old_share_documents(self, db, client, user_id, recipient):
        share_id = db.task_shares.insert_one({
            "senderId": user_id, "senderName": "Sender", "recipientId": recipient,
            "taskTitle": "Old share", "taskDetails": "", "taskCategory": "physical",
            "taskPoints": 1_000_000, "taskEstimatedImpact": "Saves ~1kg CO₂",
            "taskPhotoData": "aGVsbG8=", "status": "pending", "createdAt": datetime.utcnow(),
        }).inserted_id

        as_user(recipient)
        incoming = client.get("/api/shares/incoming").json()["shares"]
        assert all("photoData" not in s and "taskPhotoData" not in s and "taskEstimatedImpact" not in s
                   for s in incoming)

        response = client.patch(f"/api/shares/{share_id}/accept", params={"localDate": "2030-01-01"})
        assert response.status_code == 200, response.text
        task = stored_task(db, response.json()["taskId"])
        assert task["points"] == 10
        assert task["sharedBy"] == user_id     # set server-side from the share
        assert not ({"co2Kg", "estimatedImpact", "evidenceImageData"} & set(task))


# ======================== TEAM SHARES ========================

class TestTeamShares:
    @pytest.fixture
    def team(self, db, user_id):
        import team_system
        add_profile(db, user_id, "Owner")
        team_id = team_system.create_team(db, user_id, "Volunteers")["teamId"]
        member = f"member-{uuid.uuid4()}"
        add_profile(db, member, "Member")
        db.team_members.insert_one({"teamId": team_id, "userId": member, "role": "member",
                                    "joinedAt": datetime.utcnow()})
        return team_id, member

    def share(self, client, team_id, **fields):
        body = {"title": "Beach clean-up", "details": "", "category": "social_home"}
        body.update(fields)
        return client.post(f"/api/teams/{team_id}/share-task", json=body)

    def test_client_points_are_clamped(self, db, client, team):
        team_id, member = team
        assert self.share(client, team_id, points=1_000_000).status_code == 200
        assert db.team_task_shares.find_one({"recipientId": member})["taskPoints"] == 10

    def test_owned_source_task_points_win(self, db, client, team):
        team_id, member = team
        task_id = create_task(client, points=2)["taskId"]
        self.share(client, team_id, taskId=task_id, points=9)
        assert db.team_task_shares.find_one({"recipientId": member})["taskPoints"] == 2

    @pytest.mark.parametrize("fields", [{"title": "fuck this"}, {"details": "fuck this"}])
    def test_profanity_is_rejected(self, db, client, team, fields):
        team_id, _ = team
        assert self.share(client, team_id, **fields).status_code == 422
        assert db.team_task_shares.count_documents({}) == 0

    def test_accept_clamps_points_of_old_share_documents(self, db, client, team, user_id):
        team_id, member = team
        db.team_task_shares.insert_one({
            "id": "old-team-share", "groupShareId": "g", "teamId": team_id, "teamName": "Volunteers",
            "senderId": user_id, "senderName": "Owner", "recipientId": member,
            "taskTitle": "Old", "taskDetails": "", "taskCategory": "social_home",
            "taskPoints": 5000, "taskEstimatedImpact": "Saves ~1kg CO₂",
            "status": "pending", "createdAt": datetime.utcnow(), "updatedAt": datetime.utcnow(),
        })
        as_user(member)
        pending = client.get("/api/teams/tasks/incoming").json()
        assert_no_co2_keys(pending)
        response = client.patch("/api/teams/tasks/old-team-share/accept")
        assert response.status_code == 200, response.text
        task = stored_task(db, response.json()["taskId"])
        assert task["points"] == 10 and "estimatedImpact" not in task


# ======================== SHARE LINKS (/share) ========================

class TestShareLinks:
    def test_points_clamped_and_profanity_rejected(self, db, client):
        ok = client.post("/api/share", json={"title": "Cycle", "details": "", "category": "travel_culture",
                                             "points": 1000})
        assert ok.status_code == 200, ok.text
        assert db.shared_tasks.find_one({"shareId": ok.json()["shareId"]})["points"] == 10

        bad = client.post("/api/share", json={"title": "fuck this", "category": "travel_culture"})
        assert bad.status_code == 422

    def test_page_escapes_database_values(self, db, client):
        db.shared_tasks.insert_one({
            "shareId": "XSS123", "creatorId": "attacker",
            "title": "<script>alert(1)</script>",
            "details": '"><img src=x onerror=alert(2)>',
            "points": '<b onmouseover="x">',
            "createdAt": datetime.utcnow(),
        })
        response = client.get("/share/XSS123")
        assert response.status_code == 200
        html = response.text
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert "<img src=x" not in html and "&lt;img src=x onerror=alert(2)&gt;" in html
        assert "<b onmouseover" not in html
        assert "carbon" not in html.lower()

    def test_page_escapes_the_share_id_from_the_url(self, db, client):
        # A link stored under a crafted id, so the full page renders (unknown ids get
        # the static 404 page). No "/" in the payload, so the route matches.
        db.shared_tasks.insert_one({"shareId": '"><svg onload=alert(3)>', "title": "t",
                                    "details": "", "points": 3})
        response = client.get("/share/%22%3E%3Csvg%20onload%3Dalert(3)%3E")
        assert response.status_code == 200
        assert "<svg" not in response.text
        assert "%3Csvg" in response.text      # URL-encoded inside the href instead

    def test_page_sends_a_restrictive_csp(self, db, client):
        db.shared_tasks.insert_one({"shareId": "CSP123", "title": "t", "details": "", "points": 3})
        csp = client.get("/share/CSP123").headers["content-security-policy"]
        assert "default-src 'none'" in csp
        assert "script-src" not in csp            # no scripts allowed at all (default-src 'none')
        assert "frame-ancestors 'none'" in csp


# ======================== TELEGRAM WEBHOOK ========================

class TestTelegramWebhook:
    SECRET = "s3cret-token_ABC"
    ADMIN = "424242"

    @pytest.fixture
    def webhook(self, db, monkeypatch):
        monkeypatch.setattr(server, "get_db", lambda: db)
        monkeypatch.setattr(server, "TELEGRAM_CHAT_ID", self.ADMIN)

        async def noop(*args, **kwargs):
            return {"ok": True}

        monkeypatch.setattr(telegram_notifications, "answer_callback_query", noop)
        monkeypatch.setattr(telegram_notifications, "edit_message_text", noop)
        return TestClient(server.app)

    def ban_update(self, from_id: str, target: str = "bad-user") -> dict:
        return {"callback_query": {"id": "cb1", "from": {"id": int(from_id)}, "data": f"ban_{target}",
                                   "message": {"message_id": 1, "chat": {"id": int(self.ADMIN)}}}}

    def test_rejected_when_secret_env_unset(self, db, webhook, monkeypatch):
        monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET", raising=False)
        db.users.insert_one({"userId": "bad-user"})
        response = webhook.post(WEBHOOK, json=self.ban_update(self.ADMIN),
                                headers={SECRET_HEADER: self.SECRET})
        assert response.status_code == 403
        assert not db.users.find_one({"userId": "bad-user"}).get("isBanned")

    def test_rejected_when_secret_env_empty(self, webhook, monkeypatch):
        monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "")
        assert webhook.post(WEBHOOK, json={}, headers={SECRET_HEADER: ""}).status_code == 403

    def test_rejected_without_header(self, db, webhook, monkeypatch):
        monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", self.SECRET)
        db.users.insert_one({"userId": "bad-user"})
        assert webhook.post(WEBHOOK, json=self.ban_update(self.ADMIN)).status_code == 403
        assert not db.users.find_one({"userId": "bad-user"}).get("isBanned")

    @pytest.mark.parametrize("wrong", ["wrong", SECRET[:-1], SECRET + "x", SECRET.upper()])
    def test_rejected_with_wrong_secret(self, webhook, monkeypatch, wrong):
        monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", self.SECRET)
        response = webhook.post(WEBHOOK, json=self.ban_update(self.ADMIN), headers={SECRET_HEADER: wrong})
        assert response.status_code == 403

    def test_correct_secret_but_wrong_sender_is_still_rejected(self, webhook, monkeypatch):
        monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", self.SECRET)
        response = webhook.post(WEBHOOK, json=self.ban_update("999"), headers={SECRET_HEADER: self.SECRET})
        assert response.status_code == 403

    def test_correct_secret_and_sender_bans(self, db, webhook, monkeypatch):
        monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", self.SECRET)
        db.users.insert_one({"userId": "bad-user"})
        response = webhook.post(WEBHOOK, json=self.ban_update(self.ADMIN), headers={SECRET_HEADER: self.SECRET})
        assert response.status_code == 200 and response.json()["action"] == "user_banned"
        assert db.users.find_one({"userId": "bad-user"})["isBanned"] is True


# ======================== FIXED ACHIEVEMENTS ========================

class TestFixedAchievements:
    def unlocked_ids(self, db, uid):
        return {a["id"] for a in check_new_achievements(db, uid, 0)}

    def test_social_butterfly_counts_team_invitations(self, db, user_id):
        add_profile(db, user_id)
        for n in range(4):
            db.team_invitations.insert_one({"id": f"inv-{n}", "inviterId": user_id, "inviteeId": f"u{n}",
                                            "status": "pending", "createdAt": datetime.utcnow()})
        db.team_invitations.insert_one({"id": "other", "inviterId": "someone-else", "inviteeId": user_id})
        assert "social_butterfly" not in self.unlocked_ids(db, user_id)

        db.team_invitations.insert_one({"id": "inv-5", "inviterId": user_id, "inviteeId": "u5",
                                        "status": "rejected", "createdAt": datetime.utcnow()})
        assert "social_butterfly" in self.unlocked_ids(db, user_id)

    def test_team_player_checks_team_members(self, db, user_id):
        add_profile(db, user_id)
        db.team_members.insert_one({"teamId": "t1", "userId": "someone-else", "role": "member"})
        assert "team_player" not in self.unlocked_ids(db, user_id)

        db.team_members.insert_one({"teamId": "t1", "userId": user_id, "role": "member"})
        assert "team_player" in self.unlocked_ids(db, user_id)

    def test_joining_through_the_real_flow_unlocks_team_player(self, db, user_id):
        import team_system
        add_profile(db, user_id)
        team_system.create_team(db, user_id, "Volunteers")
        assert "team_player" in self.unlocked_ids(db, user_id)


# ======================== RESET SCRIPT ========================

def _load_reset_script():
    path = os.path.join(os.path.dirname(__file__), "..", "scripts", "reset_for_v2.py")
    spec = importlib.util.spec_from_file_location("reset_for_v2", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestResetScript:
    @pytest.fixture
    def seeded(self, db):
        for name in ["ef_transport", "ef_spend", "learning", "invitations", "achievements", "streak_data",
                     "shared_tasks", "tasks", "habits", "habit_completions", "task_likes", "task_adds",
                     "task_shares", "team_task_shares", "users", "follows", "teams"]:
            db[name].insert_one({"marker": name})
        db.user_profiles.insert_one({"userId": "u1", "displayName": "Kept", "totalPoints": 900, "level": 9,
                                     "tasksCompleted": 40, "unlockedAchievements": ["first_task"],
                                     "currentStreak": 5, "longestStreak": 8,
                                     "lastCompletedLocalDate": "2026-01-01", "streakVersion": 7})
        return db

    def test_main_without_mongo_url_does_nothing(self, monkeypatch):
        monkeypatch.delenv("MONGO_URL", raising=False)
        assert _load_reset_script().main(["--confirm"]) == 2

    def test_plan_is_read_only(self, seeded):
        script = _load_reset_script()
        before = {n: seeded[n].count_documents({}) for n in seeded.list_collection_names()}
        actions = script.plan_actions(seeded, wipe_user_data=True)
        after = {n: seeded[n].count_documents({}) for n in seeded.list_collection_names()}
        assert before == after
        assert {a["collection"] for a in actions if a["kind"] == "drop"} == set(script.DROP_COLLECTIONS)
        assert "shared_tasks" not in {a["collection"] for a in actions}

    def test_apply_without_wipe_only_drops_unused_collections(self, seeded):
        script = _load_reset_script()
        script.apply_actions(seeded, script.plan_actions(seeded, wipe_user_data=False))
        names = set(seeded.list_collection_names())
        assert not (set(script.DROP_COLLECTIONS) & names)
        assert {"shared_tasks", "tasks", "habits", "users", "follows", "teams"} <= names
        assert seeded.tasks.count_documents({}) == 1
        assert seeded.user_profiles.find_one({"userId": "u1"})["totalPoints"] == 900

    def test_apply_with_wipe_resets_user_data_but_keeps_accounts(self, seeded):
        script = _load_reset_script()
        script.apply_actions(seeded, script.plan_actions(seeded, wipe_user_data=True))
        for name in script.WIPE_COLLECTIONS:
            assert seeded[name].count_documents({}) == 0
        profile = seeded.user_profiles.find_one({"userId": "u1"})
        assert profile["displayName"] == "Kept"
        assert (profile["totalPoints"], profile["level"], profile["tasksCompleted"]) == (0, 1, 0)
        assert profile["unlockedAchievements"] == [] and profile["currentStreak"] == 0
        assert profile["lastCompletedLocalDate"] is None
        assert profile["streakVersion"] == 7        # streak write guard untouched
        for kept in ("shared_tasks", "users", "follows", "teams"):
            assert seeded[kept].count_documents({}) == 1

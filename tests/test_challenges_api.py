"""
Challenge catalog, my list (instances), user-created challenges, visibility,
planning and deleting. Completion and points are in test_challenge_completion.py.
"""

import json
from datetime import datetime

import pytest

from tests.v2_helpers import add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import challenge_system as cs

SEED = json.load(open(__import__("os").path.join(__import__("os").path.dirname(__file__), "..", "seed",
                                                  "challenges_general.json"), encoding="utf-8"))


@pytest.fixture
def db():
    database = new_db()
    cs.upsert_seed(database, SEED["challenges"], scope="global")
    return database


@pytest.fixture
def user_id(db):
    uid = new_user_id()
    add_profile(db, uid, "Me")
    return uid


@pytest.fixture
def client(monkeypatch, db, user_id):
    yield make_client(monkeypatch, db, user_id)
    reset_auth()


def catalog(db, key):
    return db.challenges.find_one({"seedKey": key})


def add(client, challenge_id, **kwargs):
    return client.post(f"/api/challenges/{challenge_id}/add", **kwargs)


def own(client, **fields):
    body = {"title": "Run 5 km", "description": "Any route", "category": "physical", "points": 6}
    body.update(fields)
    return client.post("/api/challenges", json=body)


def walk(value):
    """Every key anywhere in a JSON value."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v)


# ======================== CATALOG ========================

class TestCatalog:
    def test_categories(self, client):
        body = client.get("/api/challenges/categories").json()
        assert [c["key"] for c in body["categories"]][0] == "physical" and len(body["categories"]) == 8
        assert {"key": "night_nature_camping", "name": "Night / Nature / Camping"} in body["categories"]

    def test_lists_the_catalog_in_file_order_without_seed_keys(self, client):
        body = client.get("/api/challenges").json()
        assert body["count"] == 99                  # G1–G99 (friend challenges only for apps that know them)
        assert [c["title"] for c in body["challenges"][:2]] == [SEED["challenges"][0]["title"],
                                                                   SEED["challenges"][1]["title"]]
        assert "seedKey" not in set(walk(body)) and "hidden" not in body["challenges"][0]
        assert all(c["scope"] == "global" and c["isAdded"] is False for c in body["challenges"])

    def test_category_filter_and_validation(self, client):
        calm = client.get("/api/challenges", params={"category": "calm_mental"}).json()["challenges"]
        assert len(calm) == 13 and {c["category"] for c in calm} == {"calm_mental"}
        assert client.get("/api/challenges", params={"category": "Energy"}).status_code == 422
        assert client.get("/api/challenges", params={"scope": "everything"}).status_code == 422

    def test_hidden_challenges_are_excluded(self, db, client):
        db.challenges.update_one({"seedKey": "G1"}, {"$set": {"hidden": True}})
        ids = {c["id"] for c in client.get("/api/challenges").json()["challenges"]}
        assert catalog(db, "G1")["id"] not in ids and len(ids) == 98

    def test_is_added_flag(self, db, client):
        add(client, catalog(db, "G3")["id"])
        flags = {c["id"]: c["isAdded"] for c in client.get("/api/challenges").json()["challenges"]}
        assert flags[catalog(db, "G3")["id"]] is True and sum(flags.values()) == 1


# ======================== ADD TO MY LIST ========================

class TestAdd:
    def test_copies_fields_from_the_stored_challenge(self, db, client, user_id):
        g5 = catalog(db, "G5")
        response = add(client, g5["id"])
        assert response.status_code == 200 and response.json()["created"] is True
        inst = response.json()["instance"]
        assert (inst["title"], inst["description"], inst["category"], inst["points"]) == \
               (g5["title"], g5["description"], g5["category"], g5["points"])
        assert inst["challengeId"] == g5["id"] and inst["sourceScope"] == "global" and inst["status"] == "active"
        stored = db.user_challenges.find_one({"id": inst["id"]})
        assert stored["userId"] == user_id and stored["sourcePoints"] == g5["points"] and stored["cycle"] == 0

    def test_client_fields_are_ignored(self, db, client):
        g5 = catalog(db, "G5")
        response = add(client, g5["id"], json={"title": "HACKED", "points": 10, "category": "other",
                                                "userId": "someone-else", "sourceScope": "team"})
        inst = response.json()["instance"]
        assert inst["title"] == g5["title"] and inst["points"] == g5["points"] and inst["category"] == g5["category"]
        assert inst["sourceScope"] == "global"

    def test_adding_twice_is_idempotent(self, db, client, user_id):
        first = add(client, catalog(db, "G5")["id"]).json()
        second = add(client, catalog(db, "G5")["id"]).json()
        assert second["created"] is False and second["instance"]["id"] == first["instance"]["id"]
        assert db.user_challenges.count_documents({"userId": user_id}) == 1

    def test_adding_after_completion_returns_the_completed_instance(self, db, client):
        inst = add(client, catalog(db, "G5")["id"]).json()["instance"]
        db.user_challenges.update_one({"id": inst["id"]}, {"$set": {"status": "completed"}})
        again = add(client, catalog(db, "G5")["id"]).json()
        assert again["created"] is False and again["instance"]["status"] == "completed"

    @pytest.mark.parametrize("challenge_id", ["nope", ""])
    def test_unknown_challenge_is_404(self, client, challenge_id):
        assert add(client, challenge_id or "x").status_code == 404

    def test_hidden_challenge_cannot_be_added(self, db, client):
        db.challenges.update_one({"seedKey": "G1"}, {"$set": {"hidden": True}})
        assert add(client, catalog(db, "G1")["id"]).status_code == 404

    def test_rate_limited(self, db, client):
        from rate_limiter import RATE_LIMITS
        ids = [c["id"] for c in db.challenges.find({}).limit(61)]
        for cid in ids[:RATE_LIMITS["challenge_add"]["requests"]]:
            assert add(client, cid).status_code == 200
        assert add(client, ids[60]).status_code == 429


# ======================== MY OWN CHALLENGES ========================

class TestCreateOwn:
    def test_creates_my_challenge_and_adds_it(self, db, client, user_id):
        response = own(client)
        assert response.status_code == 201, response.text
        challenge, inst = response.json()["challenge"], response.json()["instance"]
        assert challenge["scope"] == "user" and challenge["creatorId"] == user_id and challenge["isAdded"] is True
        stored = db.challenges.find_one({"id": challenge["id"]})
        assert stored["points"] == 6 and stored["hidden"] is False and stored["repeatable"] is False
        assert inst["challengeId"] == challenge["id"] and inst["points"] == 0      # own challenge pays 0
        assert db.user_challenges.find_one({"id": inst["id"]})["sourcePoints"] == 6

    def test_from_a_template_is_still_mine(self, db, client):
        g10 = catalog(db, "G10")
        response = own(client, title=g10["title"] + " (my way)", description=g10["description"],
                       category=g10["category"], points=g10["points"], templateId=g10["id"])
        assert response.status_code == 201
        stored = db.challenges.find_one({"id": response.json()["challenge"]["id"]})
        assert stored["scope"] == "user" and stored["templateId"] == g10["id"]
        assert response.json()["instance"]["points"] == 0
        assert catalog(db, "G10")["title"] == g10["title"]                         # template untouched

    def test_hidden_or_unknown_template_is_404(self, db, client):
        db.challenges.update_one({"seedKey": "G10"}, {"$set": {"hidden": True}})
        assert own(client, templateId=catalog(db, "G10")["id"]).status_code == 404
        assert own(client, templateId="nope").status_code == 404

    @pytest.mark.parametrize("fields", [
        {"title": "fuck this"}, {"description": "fuck this"},
        {"title": ""}, {"title": "   "}, {"description": ""},
        {"title": "x" * 201}, {"description": "x" * 1001},
        {"category": "Energy"}, {"category": "Other"},
        {"points": 0}, {"points": 11}, {"points": "5"}, {"points": True}, {"points": 2.5},
    ])
    def test_validation(self, db, client, user_id, fields):
        assert own(client, **fields).status_code == 422
        assert db.challenges.count_documents({"scope": "user"}) == 0
        assert db.user_challenges.count_documents({"userId": user_id}) == 0

    def test_text_is_trimmed(self, db, client):
        challenge = own(client, title="  Spaced  ", description=" d ").json()["challenge"]
        assert (challenge["title"], challenge["description"]) == ("Spaced", "d")

    def test_rate_limited(self, client):
        from rate_limiter import RATE_LIMITS
        for n in range(RATE_LIMITS["challenge_create"]["requests"]):
            assert own(client, title=f"Mine {n}").status_code == 201
        assert own(client, title="One too many").status_code == 429


# ======================== OTHER USERS' CHALLENGES ========================

class TestOtherUsersChallenges:
    def make_creator(self, db, public=True):
        creator = new_user_id("creator")
        add_profile(db, creator, "Creator", public=public)
        return creator

    def create_as(self, client, user, **fields):
        as_user(user)
        challenge = own(client, **fields).json()["challenge"]
        return challenge

    def test_public_creator_challenge_is_visible_and_capped(self, db, client, user_id):
        creator = self.make_creator(db)
        challenge = self.create_as(client, creator, points=9)
        as_user(user_id)
        listed = client.get("/api/challenges", params={"scope": "user"}).json()["challenges"]
        assert challenge["id"] in [c["id"] for c in listed]
        inst = add(client, challenge["id"]).json()["instance"]
        assert inst["points"] == cs.USER_CHALLENGE_POINTS_CAP == 3
        assert inst["sourceScope"] == "user" and inst["sourceCreatorId"] == creator

    def test_low_points_are_not_raised_to_the_cap(self, db, client, user_id):
        challenge = self.create_as(client, self.make_creator(db), points=2)
        as_user(user_id)
        assert add(client, challenge["id"]).json()["instance"]["points"] == 2

    def test_private_creator_only_for_followers(self, db, client, user_id):
        creator = self.make_creator(db, public=False)
        challenge = self.create_as(client, creator)
        as_user(user_id)
        assert add(client, challenge["id"]).status_code == 404
        assert challenge["id"] not in [c["id"] for c in
                                       client.get("/api/challenges", params={"scope": "user"}).json()["challenges"]]
        db.follows.insert_one({"followerId": user_id, "followedId": creator})
        assert add(client, challenge["id"]).status_code == 200

    @pytest.mark.parametrize("who_blocks", ["me", "them"])
    def test_blocked_either_way_is_invisible(self, db, client, user_id, who_blocks):
        creator = self.make_creator(db)
        challenge = self.create_as(client, creator)
        blocker, blocked = (user_id, creator) if who_blocks == "me" else (creator, user_id)
        db.user_blocks.insert_one({"blockerUserId": blocker, "blockedUserId": blocked})
        as_user(user_id)
        assert add(client, challenge["id"]).status_code == 404

    def test_banned_creator_is_invisible(self, db, client, user_id):
        creator = self.make_creator(db)
        challenge = self.create_as(client, creator)
        db.users.update_one({"userId": creator}, {"$set": {"isBanned": True}})
        as_user(user_id)
        assert add(client, challenge["id"]).status_code == 404

    def test_user_scope_lists_mine_and_visible_others(self, db, client, user_id):
        mine = own(client, title="Mine").json()["challenge"]
        public = self.create_as(client, self.make_creator(db), title="Public")
        private = self.create_as(client, self.make_creator(db, public=False), title="Private")
        as_user(user_id)
        ids = [c["id"] for c in client.get("/api/challenges", params={"scope": "user"}).json()["challenges"]]
        assert mine["id"] in ids and public["id"] in ids and private["id"] not in ids
        assert mine["id"] not in [c["id"] for c in client.get("/api/challenges").json()["challenges"]]


# ======================== TEAM VISIBILITY (lists) ========================

class TestTeamVisibility:
    def team_challenge(self, db, team_id, title="Team thing"):
        doc = {"id": f"tc-{title}", "title": title, "description": "d", "points": 5, "category": "social_home",
               "scope": "team", "teamId": team_id, "creatorId": None, "hidden": False, "repeatable": False,
               "sortOrder": 0, "createdAt": datetime.utcnow()}
        db.challenges.insert_one(doc)
        return doc

    def test_only_members_see_and_add_team_challenges(self, db, client, user_id):
        owner = new_user_id("owner")
        add_profile(db, owner, "Owner")
        team_id = make_team(db, owner)
        challenge = self.team_challenge(db, team_id)
        assert add(client, challenge["id"]).status_code == 404
        assert challenge["id"] not in [c["id"] for c in client.get("/api/challenges").json()["challenges"]]

        join_team(db, team_id, user_id)
        listed = client.get("/api/challenges", params={"scope": "team"}).json()["challenges"]
        assert [c["id"] for c in listed] == [challenge["id"]] and listed[0]["teamId"] == team_id
        inst = add(client, challenge["id"]).json()["instance"]
        assert inst["sourceScope"] == "team" and inst["sourceTeamId"] == team_id and inst["points"] == 5


# ======================== MY LIST ========================

class TestMyList:
    def test_list_status_and_order(self, db, client):
        a = add(client, catalog(db, "G1")["id"]).json()["instance"]
        b = add(client, catalog(db, "G2")["id"]).json()["instance"]
        c = add(client, catalog(db, "G3")["id"]).json()["instance"]
        client.patch(f"/api/me/challenges/{b['id']}", json={"plannedDate": "2030-01-01"})
        db.user_challenges.update_one({"id": c["id"]}, {"$set": {"status": "completed",
                                                                  "completedAt": datetime.utcnow()}})
        everything = client.get("/api/me/challenges").json()["challenges"]
        assert [i["id"] for i in everything] == [b["id"], a["id"], c["id"]]          # planned first, done last
        assert [i["id"] for i in client.get("/api/me/challenges", params={"status": "active"}).json()["challenges"]] \
            == [b["id"], a["id"]]
        assert [i["id"] for i in client.get("/api/me/challenges", params={"status": "completed"}).json()["challenges"]] \
            == [c["id"]]
        assert [i["id"] for i in client.get("/api/me/challenges", params={"date": "2030-01-01"}).json()["challenges"]] \
            == [b["id"]]
        assert client.get("/api/me/challenges", params={"status": "nope"}).status_code == 422
        assert client.get("/api/me/challenges", params={"date": "01-01-2030"}).status_code == 422

    def test_instances_of_hidden_challenges_disappear(self, db, client):
        inst = add(client, catalog(db, "G1")["id"]).json()["instance"]
        db.challenges.update_one({"seedKey": "G1"}, {"$set": {"hidden": True}})
        assert client.get("/api/me/challenges").json()["challenges"] == []
        assert client.patch(f"/api/me/challenges/{inst['id']}", json={"plannedDate": "2030-01-01"}).status_code == 404

    def test_only_my_instances(self, db, client):
        inst = add(client, catalog(db, "G1")["id"]).json()["instance"]
        as_user(new_user_id("other"))
        assert client.get("/api/me/challenges").json()["challenges"] == []
        assert client.patch(f"/api/me/challenges/{inst['id']}", json={"plannedDate": "2030-01-01"}).status_code == 404
        assert client.delete(f"/api/me/challenges/{inst['id']}").status_code == 404


# ======================== PLANNING ========================

class TestPlanning:
    @pytest.fixture
    def inst(self, db, client):
        return add(client, catalog(db, "G1")["id"]).json()["instance"]

    def patch(self, client, inst, **changes):
        return client.patch(f"/api/me/challenges/{inst['id']}", json=changes)

    def test_plan_date_time_and_reminders(self, client, inst):
        body = self.patch(client, inst, plannedDate="2030-05-01", time="08:30", reminderOffsets=[30, 0]).json()
        planned = body["instance"]
        assert (planned["plannedDate"], planned["time"], planned["reminderOffsets"]) == ("2030-05-01", "08:30", [0, 30])

    def test_clearing_the_time_clears_reminders(self, client, inst):
        self.patch(client, inst, plannedDate="2030-05-01", time="08:30", reminderOffsets=[15])
        planned = self.patch(client, inst, time=None).json()["instance"]
        assert planned["time"] is None and planned["reminderOffsets"] == []

    @pytest.mark.parametrize("changes", [
        {"time": "08:30"},                                        # a time needs a planned date
        {"plannedDate": "2030-05-01", "reminderOffsets": [15]},   # reminders need a time
        {"plannedDate": "2030-02-30"},
        {"plannedDate": "2030-05-01", "time": "8:30"},
        {"plannedDate": "2030-05-01", "time": "08:30", "reminderOffsets": [0, 5, 10]},
        {"targetCount": 0}, {"targetCount": 1001}, {"targetCount": "7"}, {"targetCount": True},
        {"points": 10}, {"title": "x"}, {"status": "completed"},   # not plannable fields
    ])
    def test_invalid_changes(self, db, client, inst, changes):
        assert self.patch(client, inst, **changes).status_code in (400, 422)
        stored = db.user_challenges.find_one({"id": inst["id"]})
        assert stored["status"] == "active" and stored["points"] == inst["points"]

    def test_empty_patch_is_400(self, client, inst):
        assert self.patch(client, inst).status_code == 400

    def test_completed_instance_cannot_be_planned(self, db, client, inst):
        db.user_challenges.update_one({"id": inst["id"]}, {"$set": {"status": "completed"}})
        assert self.patch(client, inst, plannedDate="2030-05-01").status_code == 409

    def test_link_habit_and_progress(self, db, client, user_id, inst):
        habit = client.post("/api/habits?tz=UTC", json={"title": "Veggie", "category": "food_cooking",
                                                         "recurrence": {"type": "daily"}}).json()["habit"]
        linked = self.patch(client, inst, habitId=habit["id"], targetCount=3).json()["instance"]
        assert linked["habitId"] == habit["id"] and linked["targetCount"] == 3 and linked["progress"] == 0

        linked_on = db.user_challenges.find_one({"id": inst["id"]})["habitLinkedDate"]
        from datetime import date as _date, timedelta
        day = lambda n: (_date.fromisoformat(linked_on) + timedelta(days=n)).isoformat()
        db.tasks.delete_many({"userId": user_id})       # drop today's materialized row, if any
        rows = [("t1", day(0), True, "habitId"), ("t2", day(1), True, "originHabitId"),
                ("t3", day(2), False, "habitId"), ("t4", day(-30), True, "habitId")]
        for tid, d, done, field in rows:
            db.tasks.insert_one({"id": tid, "userId": user_id, field: habit["id"], "date": d, "isCompleted": done})
        progress = client.get("/api/me/challenges").json()["challenges"][0]["progress"]
        assert progress == 2                    # completed, on/after the link day, incl. a rescheduled one
        db.tasks.insert_one({"id": "t5", "userId": user_id, "habitId": habit["id"], "date": day(3), "isCompleted": True})
        db.tasks.insert_one({"id": "t6", "userId": user_id, "habitId": habit["id"], "date": day(4), "isCompleted": True})
        assert client.get("/api/me/challenges").json()["challenges"][0]["progress"] == 3   # capped at targetCount
        assert db.user_challenges.find_one({"id": inst["id"]})["status"] == "active"        # never auto-completes

    def test_only_my_active_habits_can_be_linked(self, db, client, inst):
        db.habits.insert_one({"id": "theirs", "userId": "someone-else", "active": True})
        db.habits.insert_one({"id": "deleted", "userId": db.user_challenges.find_one({"id": inst["id"]})["userId"],
                              "active": False})
        assert self.patch(client, inst, habitId="theirs").status_code == 404
        assert self.patch(client, inst, habitId="deleted").status_code == 404

    def test_unlink(self, db, client, inst):
        habit = client.post("/api/habits?tz=UTC", json={"title": "H", "category": "other",
                                                         "recurrence": {"type": "daily"}}).json()["habit"]
        self.patch(client, inst, habitId=habit["id"])
        unlinked = self.patch(client, inst, habitId=None, targetCount=None).json()["instance"]
        assert unlinked["habitId"] is None and unlinked["progress"] is None and unlinked["targetCount"] is None


# ======================== DELETE ========================

class TestDelete:
    def test_delete_active(self, db, client):
        inst = add(client, catalog(db, "G1")["id"]).json()["instance"]
        assert client.delete(f"/api/me/challenges/{inst['id']}").status_code == 200
        assert db.user_challenges.count_documents({}) == 0
        assert add(client, catalog(db, "G1")["id"]).json()["created"] is True       # can be added again

    def test_completed_stays(self, db, client):
        inst = add(client, catalog(db, "G1")["id"]).json()["instance"]
        db.user_challenges.update_one({"id": inst["id"]}, {"$set": {"status": "completed"}})
        assert client.delete(f"/api/me/challenges/{inst['id']}").status_code == 409
        assert db.user_challenges.count_documents({}) == 1

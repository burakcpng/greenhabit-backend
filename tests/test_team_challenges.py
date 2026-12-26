"""
Team challenges: visibility, the whoCanManageChallenges permission, create /
edit / hide / reorder / bulk, and cleanup when members leave, are removed or
the team is deleted.
"""

import json
import os
from datetime import datetime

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
def team(db):
    people = {role: new_user_id(role) for role in ("owner", "admin", "moderator", "member", "outsider")}
    for role, uid in people.items():
        add_profile(db, uid, role.capitalize())
    team_id = make_team(db, people["owner"])
    for role in ("admin", "moderator", "member"):
        join_team(db, team_id, people[role], role=role)
    return {"id": team_id, **people}


@pytest.fixture
def client(monkeypatch, db, team):
    yield make_client(monkeypatch, db, team["owner"])
    reset_auth()


def body(**fields):
    data = {"title": "Clean the beach", "description": "Bring gloves", "category": "social_home", "points": 6}
    data.update(fields)
    return data


def create(client, team, as_role="owner", **fields):
    as_user(team[as_role])
    return client.post(f"/api/teams/{team['id']}/challenges", json=body(**fields))


def listing(client, team, as_role="member", **params):
    as_user(team[as_role])
    return client.get(f"/api/teams/{team['id']}/challenges", params=params)


# ======================== PERMISSIONS ========================

class TestPermissions:
    @pytest.mark.parametrize("role, allowed", [("owner", True), ("admin", True), ("moderator", False),
                                               ("member", False), ("outsider", False)])
    def test_default_is_admin_and_above(self, client, team, role, allowed):
        assert create(client, team, role).status_code == (201 if allowed else 403)

    def test_setting_can_open_it_to_moderators_and_members(self, client, team):
        assert create(client, team, "moderator").status_code == 403
        as_user(team["owner"])
        settings = client.get(f"/api/teams/{team['id']}/settings").json()
        assert settings["whoCanManageChallenges"] == "admin"
        assert client.patch(f"/api/teams/{team['id']}/settings",
                            json={"whoCanManageChallenges": "moderator"}).status_code == 200
        assert create(client, team, "moderator").status_code == 201
        assert create(client, team, "member").status_code == 403
        as_user(team["owner"])
        client.patch(f"/api/teams/{team['id']}/settings", json={"whoCanManageChallenges": "member"})
        assert create(client, team, "member").status_code == 201

    def test_owner_is_always_allowed(self, client, team):
        as_user(team["owner"])
        client.patch(f"/api/teams/{team['id']}/settings", json={"whoCanManageChallenges": "creator"})
        assert create(client, team, "admin").status_code == 403
        assert create(client, team, "owner").status_code == 201

    def test_unknown_team(self, client, team):
        as_user(team["owner"])
        assert client.post("/api/teams/nope/challenges", json=body()).status_code == 404
        assert client.get("/api/teams/nope/challenges").status_code == 404


# ======================== CREATE / LIST ========================

class TestCreateAndList:
    def test_create(self, db, client, team):
        response = create(client, team, "admin")
        challenge = response.json()["challenge"]
        assert challenge["scope"] == "team" and challenge["teamId"] == team["id"] and challenge["hidden"] is False
        assert challenge["createdBy"] == team["admin"] == challenge["updatedBy"] and challenge["sortOrder"] == 0
        assert "seedKey" not in challenge
        second = create(client, team, "owner", title="Second").json()["challenge"]
        assert second["sortOrder"] == 1                                     # new ones go to the end

    @pytest.mark.parametrize("fields", [{"title": "fuck this"}, {"description": ""}, {"category": "Energy"},
                                        {"points": 0}, {"points": 11}, {"points": "6"}, {"title": "x" * 201}])
    def test_validation(self, db, client, team, fields):
        assert create(client, team, **fields).status_code == 422
        assert db.challenges.count_documents({"scope": "team"}) == 0

    def test_members_see_visible_ones_in_order_without_admin_fields(self, client, team):
        a = create(client, team, title="A").json()["challenge"]
        b = create(client, team, title="B").json()["challenge"]
        as_user(team["owner"])
        client.patch(f"/api/teams/{team['id']}/challenges/{b['id']}", json={"hidden": True})
        listed = listing(client, team).json()["challenges"]
        assert [c["id"] for c in listed] == [a["id"]]
        assert "createdBy" not in listed[0] and "hidden" not in listed[0]

    def test_include_hidden_is_for_managers(self, client, team):
        a = create(client, team, title="A").json()["challenge"]
        as_user(team["owner"])
        client.patch(f"/api/teams/{team['id']}/challenges/{a['id']}", json={"hidden": True})
        assert listing(client, team, "member", includeHidden="true").status_code == 403
        listed = listing(client, team, "admin", includeHidden="true").json()["challenges"]
        assert [(c["id"], c["hidden"]) for c in listed] == [(a["id"], True)]
        assert {"createdBy", "updatedBy", "updatedAt"} <= set(listed[0])

    def test_outsiders_cannot_list(self, client, team):
        create(client, team)
        assert listing(client, team, "outsider").status_code == 404   # member-only: same as a missing team

    def test_team_challenges_reach_members_through_the_general_list(self, client, team):
        tc = create(client, team).json()["challenge"]
        as_user(team["member"])
        assert tc["id"] in [c["id"] for c in client.get("/api/challenges").json()["challenges"]]
        as_user(team["outsider"])
        assert tc["id"] not in [c["id"] for c in client.get("/api/challenges").json()["challenges"]]
        assert client.post(f"/api/challenges/{tc['id']}/add").status_code == 404


# ======================== EDIT / HIDE ========================

class TestEditAndHide:
    def patch(self, client, team, challenge_id, as_role="admin", **changes):
        as_user(team[as_role])
        return client.patch(f"/api/teams/{team['id']}/challenges/{challenge_id}", json=changes)

    def test_edit_keeps_creator_and_existing_copies(self, db, client, team):
        tc = create(client, team, "owner").json()["challenge"]
        as_user(team["member"])
        inst = client.post(f"/api/challenges/{tc['id']}/add").json()["instance"]
        edited = self.patch(client, team, tc["id"], title="New title", points=9).json()["challenge"]
        assert edited["title"] == "New title" and edited["points"] == 9
        assert edited["createdBy"] == team["owner"] and edited["updatedBy"] == team["admin"]
        stored = db.user_challenges.find_one({"id": inst["id"]})
        assert stored["title"] == "Clean the beach" and stored["points"] == 6

    @pytest.mark.parametrize("changes", [{"title": None}, {"points": 12}, {"category": "x"}, {"hidden": "yes"},
                                         {"seedKey": "M1"}, {"teamId": "other"}, {}])
    def test_invalid_edits(self, client, team, changes):
        tc = create(client, team).json()["challenge"]
        assert self.patch(client, team, tc["id"], **changes).status_code in (400, 422)

    def test_member_cannot_edit(self, client, team):
        tc = create(client, team).json()["challenge"]
        assert self.patch(client, team, tc["id"], "member", title="x").status_code == 403

    def test_other_teams_challenge_is_404(self, db, client, team):
        other_owner = new_user_id("o2")
        add_profile(db, other_owner, "O2")
        other_team = make_team(db, other_owner, "Other")
        as_user(other_owner)
        theirs = client.post(f"/api/teams/{other_team}/challenges", json=body()).json()["challenge"]
        assert self.patch(client, team, theirs["id"], title="x").status_code == 404

    def test_hide_and_unhide(self, db, client, team):
        tc = create(client, team).json()["challenge"]
        as_user(team["member"])
        inst = client.post(f"/api/challenges/{tc['id']}/add").json()["instance"]
        self.patch(client, team, tc["id"], hidden=True)
        as_user(team["member"])
        assert tc["id"] not in [c["id"] for c in client.get("/api/challenges").json()["challenges"]]
        assert client.get("/api/me/challenges").json()["challenges"] == []
        assert client.post(f"/api/me/challenges/{inst['id']}/complete").status_code == 404
        self.patch(client, team, tc["id"], hidden=False)
        as_user(team["member"])
        assert [i["id"] for i in client.get("/api/me/challenges").json()["challenges"]] == [inst["id"]]


# ======================== DELETE ========================

class TestDelete:
    def delete(self, client, team, challenge_id, as_role="admin"):
        as_user(team[as_role])
        return client.delete(f"/api/teams/{team['id']}/challenges/{challenge_id}")

    def test_gone_from_the_team_and_active_lists_completed_and_points_stay(self, db, client, team):
        tc = create(client, team, points=7).json()["challenge"]
        as_user(team["member"])
        done = client.post(f"/api/challenges/{tc['id']}/add").json()["instance"]
        assert client.post(f"/api/me/challenges/{done['id']}/complete").status_code == 200
        as_user(team["moderator"])
        active = client.post(f"/api/challenges/{tc['id']}/add").json()["instance"]
        before = points_ledger.total_points(db, team["member"])
        response = self.delete(client, team, tc["id"])
        assert response.status_code == 200
        assert response.json() == {"success": True, "deleted": tc["id"], "removedFromLists": 1}
        assert db.challenges.find_one({"id": tc["id"]}) is None
        assert tc["id"] not in [c["id"] for c in listing(client, team, "owner", includeHidden=True).json()["challenges"]]
        assert db.user_challenges.find_one({"id": active["id"]}) is None, "the active copy goes"
        assert db.user_challenges.find_one({"id": done["id"]})["status"] == "completed", "the completed copy stays"
        assert points_ledger.total_points(db, team["member"]) == before == 7
        as_user(team["member"])
        assert cs.count_completed(db, team["member"]) == 1, "still counts (hiding would drop it)"
        mine = client.get("/api/me/challenges", params={"status": "completed"}).json()["challenges"]
        assert [i["id"] for i in mine] == [done["id"]]

    @pytest.mark.parametrize("role", ["moderator", "member", "outsider"])
    def test_only_who_may_manage(self, db, client, team, role):
        tc = create(client, team).json()["challenge"]
        assert self.delete(client, team, tc["id"], role).status_code == 403
        assert db.challenges.find_one({"id": tc["id"]}) is not None

    def test_another_teams_or_a_catalog_challenge_is_404(self, db, client, team):
        other_owner = new_user_id("o3")
        add_profile(db, other_owner, "O3")
        other_team = make_team(db, other_owner, "Other")
        as_user(other_owner)
        theirs = client.post(f"/api/teams/{other_team}/challenges", json=body()).json()["challenge"]
        assert self.delete(client, team, theirs["id"]).status_code == 404
        g1 = db.challenges.find_one({"seedKey": "G1"})
        assert self.delete(client, team, g1["id"]).status_code == 404
        assert db.challenges.find_one({"id": g1["id"]}) is not None
        assert self.delete(client, team, "nope").status_code == 404

    def test_a_pinned_one_is_unpinned_and_the_order_still_works(self, db, client, team):
        ids = [create(client, team, title=t).json()["challenge"]["id"] for t in "ABC"]
        cs.pin_team_challenge(db, team["id"], team["owner"], ids[1])
        assert self.delete(client, team, ids[1]).status_code == 200
        assert db.teams.find_one({"id": team["id"]})["pinnedChallengeId"] is None
        as_user(team["owner"])
        assert client.put(f"/api/teams/{team['id']}/challenges/order", json={"ids": [ids[2], ids[0]]}).status_code == 200

    def test_twice_is_404(self, client, team):
        tc = create(client, team).json()["challenge"]
        assert self.delete(client, team, tc["id"]).status_code == 200
        assert self.delete(client, team, tc["id"]).status_code == 404


# ======================== REORDER ========================

class TestReorder:
    def test_full_list_reorders_including_hidden(self, client, team):
        ids = [create(client, team, title=t).json()["challenge"]["id"] for t in "ABC"]
        as_user(team["owner"])
        client.patch(f"/api/teams/{team['id']}/challenges/{ids[1]}", json={"hidden": True})
        response = client.put(f"/api/teams/{team['id']}/challenges/order", json={"ids": [ids[2], ids[1], ids[0]]})
        assert response.status_code == 200
        assert [c["id"] for c in response.json()["challenges"]] == [ids[2], ids[1], ids[0]]
        assert [c["id"] for c in listing(client, team).json()["challenges"]] == [ids[2], ids[0]]
        new = create(client, team, title="D").json()["challenge"]
        assert [c["id"] for c in listing(client, team).json()["challenges"]][-1] == new["id"]

    @pytest.mark.parametrize("make_ids", [
        lambda ids: ids[:2],                    # missing one
        lambda ids: ids + ["unknown"],          # extra
        lambda ids: ids + [ids[0]],             # duplicate
        lambda ids: [],
    ])
    def test_must_be_the_exact_full_list(self, client, team, make_ids):
        ids = [create(client, team, title=t).json()["challenge"]["id"] for t in "ABC"]
        as_user(team["owner"])
        assert client.put(f"/api/teams/{team['id']}/challenges/order", json={"ids": make_ids(ids)}).status_code == 422
        assert [c["id"] for c in listing(client, team).json()["challenges"]] == ids

    def test_member_cannot_reorder(self, client, team):
        ids = [create(client, team, title=t).json()["challenge"]["id"] for t in "AB"]
        as_user(team["member"])
        assert client.put(f"/api/teams/{team['id']}/challenges/order", json={"ids": ids[::-1]}).status_code == 403


# ======================== BULK ========================

def entries(n, prefix="M"):
    return [{"key": f"{prefix}{i}", "category": "physical", "points": 4,
             "title": f"Team challenge {i}", "description": f"Description {i}"} for i in range(1, n + 1)]


class TestBulk:
    def bulk(self, client, team, payload, as_role="admin", dry=False):
        as_user(team[as_role])
        return client.post(f"/api/teams/{team['id']}/challenges/bulk", json=payload,
                           params={"dryRun": "true"} if dry else None)

    def test_dry_run_reports_without_writing(self, db, client, team):
        response = self.bulk(client, team, {"challenges": entries(5)}, dry=True)
        assert response.status_code == 200
        assert response.json() == {"valid": True, "errors": [], "count": 5, "created": [],
                                   "keys": ["M1", "M2", "M3", "M4", "M5"]}
        assert db.challenges.count_documents({"scope": "team"}) == 0

    def test_dry_run_with_problems_is_422_with_the_report(self, db, client, team):
        bad = entries(3)
        bad[1]["points"] = 99
        response = self.bulk(client, team, {"challenges": bad}, dry=True)
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert detail["valid"] is False and detail["count"] == 3
        assert detail["errors"] == ["challenges[1] (M2): 'points' must be an integer 1-10, got 99"]

    def test_creates_all_in_order_with_team_scoped_keys(self, db, client, team):
        create(client, team, title="Existing")
        response = self.bulk(client, team, {"challenges": entries(3)})
        assert response.status_code == 200 and len(response.json()["created"]) == 3
        docs = list(db.challenges.find({"teamId": team["id"]}).sort("sortOrder", 1))
        assert [d.get("seedKey") for d in docs] == [None, "M1", "M2", "M3"]
        assert [d["sortOrder"] for d in docs] == [0, 1, 2, 3]
        assert all(d["createdBy"] == team["admin"] for d in docs[1:])

    def test_accepts_a_whole_seed_document(self, client, team):
        doc = {"version": 1, "categories": SEED["categories"], "challenges": entries(2)}
        assert self.bulk(client, team, doc).status_code == 200

    @pytest.mark.parametrize("payload, message", [
        ({"challenges": entries(101)}, "at most 100"),
        ({"challenges": []}, "non-empty list"),
        ({"challenges": entries(2) + [dict(entries(1)[0])]}, "duplicate key"),
        ({"challenges": [dict(entries(1)[0], title="fuck this")]}, "inappropriate content"),
        ({"challenges": [dict(entries(1)[0], category="Energy")]}, "unknown category"),
        ({"version": 1, "categories": SEED["categories"][:3], "challenges": entries(1)}, "category list"),
        ({"items": entries(1)}, "missing 'challenges'"),
    ])
    def test_all_or_nothing_validation(self, db, client, team, payload, message):
        response = self.bulk(client, team, payload)
        assert response.status_code == 422
        assert any(message in e for e in response.json()["detail"]["errors"]), response.json()
        assert db.challenges.count_documents({"scope": "team"}) == 0

    def test_existing_key_rejects_the_whole_batch(self, db, client, team):
        self.bulk(client, team, {"challenges": entries(2)})
        response = self.bulk(client, team, {"challenges": entries(3)})
        assert response.status_code == 422
        assert response.json()["detail"]["errors"] == ["M1: this key already exists in the team",
                                                       "M2: this key already exists in the team"]
        assert db.challenges.count_documents({"scope": "team"}) == 2

    def test_insert_failure_leaves_nothing_behind(self, db, client, team, monkeypatch):
        original = db.challenges.insert_many

        def half_then_fail(docs, ordered=True):
            original(docs[:2], ordered=ordered)
            raise RuntimeError("connection lost")

        monkeypatch.setattr(db.challenges, "insert_many", half_then_fail)
        response = self.bulk(client, team, {"challenges": entries(5)})
        assert response.status_code == 409
        assert db.challenges.count_documents({"scope": "team"}) == 0

    def test_entries_without_a_key_continue_from_the_highest_key(self, db, client, team):
        self.bulk(client, team, {"challenges": entries(32)})
        pasted = [{k: v for k, v in e.items() if k != "key"} for e in entries(2, prefix="x")]
        dry = self.bulk(client, team, {"challenges": pasted}, dry=True)
        assert dry.status_code == 200 and dry.json()["keys"] == ["M33", "M34"], "shown before saving"
        assert self.bulk(client, team, {"challenges": pasted}).json()["keys"] == ["M33", "M34"]
        keys = {d["seedKey"] for d in db.challenges.find({"teamId": team["id"]})}
        assert {"M32", "M33", "M34"} <= keys

    def test_auto_keys_skip_keys_given_in_the_same_paste(self, client, team):
        mixed = [dict(entries(1)[0], key="M7")] + [{k: v for k, v in e.items() if k != "key"} for e in entries(2)]
        assert self.bulk(client, team, {"challenges": mixed}, dry=True).json()["keys"] == ["M7", "M8", "M9"]

    def test_a_team_without_numbered_keys_starts_at_t1(self, client, team):
        create(client, team, title="Made by hand")       # no key at all
        pasted = [{k: v for k, v in e.items() if k != "key"} for e in entries(2)]
        assert self.bulk(client, team, {"challenges": pasted}, dry=True).json()["keys"] == ["T1", "T2"]

    def test_errors_of_a_pasted_entry_name_its_position(self, client, team):
        pasted = [{k: v for k, v in e.items() if k != "key"} for e in entries(3)]
        pasted[2]["points"] = 0
        detail = self.bulk(client, team, {"challenges": pasted}, dry=True).json()["detail"]
        assert detail["errors"] == ["challenges[2] (T3): 'points' must be an integer 1-10, got 0"]
        assert detail["keys"] == ["T1", "T2", "T3"]

    def test_member_cannot_bulk(self, client, team):
        assert self.bulk(client, team, {"challenges": entries(1)}, as_role="member").status_code == 403

    def test_seed_script_updates_bulk_created_challenges(self, db, client, team):
        self.bulk(client, team, {"challenges": entries(2)})
        changed = entries(2)
        changed[0]["title"] = "Renamed by the seed file"
        report = cs.upsert_seed(db, changed, scope="team", team_id=team["id"])
        assert report["updated"] == ["M1"] and report["unchanged"] == ["M2"]


# ======================== CLEANUP ========================

class TestCleanup:
    @pytest.fixture
    def setup(self, db, client, team):
        """The member has: an active and a completed team instance, an active global one."""
        tc1 = create(client, team, title="T1", points=5).json()["challenge"]
        tc2 = create(client, team, title="T2", points=7).json()["challenge"]
        as_user(team["member"])
        active = client.post(f"/api/challenges/{tc1['id']}/add").json()["instance"]
        done = client.post(f"/api/challenges/{tc2['id']}/add").json()["instance"]
        client.post(f"/api/me/challenges/{done['id']}/complete")
        g1 = db.challenges.find_one({"seedKey": "G1"})
        global_inst = client.post(f"/api/challenges/{g1['id']}/add").json()["instance"]
        return {"active": active, "done": done, "global": global_inst}

    def remaining(self, db, user_id):
        return {i["id"] for i in db.user_challenges.find({"userId": user_id})}

    def test_leaving(self, db, client, team, setup):
        as_user(team["member"])
        assert client.post(f"/api/teams/{team['id']}/leave").status_code == 200
        assert self.remaining(db, team["member"]) == {setup["done"]["id"], setup["global"]["id"]}
        assert points_ledger.total_points(db, team["member"]) == 7

    def test_being_removed(self, db, client, team, setup):
        as_user(team["owner"])
        assert client.delete(f"/api/teams/{team['id']}/members/{team['member']}").status_code == 200
        assert self.remaining(db, team["member"]) == {setup["done"]["id"], setup["global"]["id"]}
        assert points_ledger.total_points(db, team["member"]) == 7

    def test_team_deleted(self, db, client, team, setup):
        as_user(team["owner"])
        assert client.delete(f"/api/teams/{team['id']}").status_code == 200
        assert db.challenges.count_documents({"teamId": team["id"]}) == 0
        assert self.remaining(db, team["member"]) == {setup["done"]["id"], setup["global"]["id"]}
        assert points_ledger.total_points(db, team["member"]) == 7

    def test_owner_account_deletion_disbands_and_cleans_up(self, db, client, team, setup):
        import team_system
        team_system.handle_user_deletion_teams(db, team["owner"])
        assert db.challenges.count_documents({"teamId": team["id"]}) == 0
        assert self.remaining(db, team["member"]) == {setup["done"]["id"], setup["global"]["id"]}

    def test_other_members_keep_their_instances_when_one_leaves(self, db, client, team, setup):
        tc = db.challenges.find_one({"teamId": team["id"], "title": "T1"})
        as_user(team["admin"])
        admin_inst = client.post(f"/api/challenges/{tc['id']}/add").json()["instance"]
        as_user(team["member"])
        client.post(f"/api/teams/{team['id']}/leave")
        assert db.user_challenges.find_one({"id": admin_inst["id"]}) is not None


# ======================== FROM THE CATALOG (M7b) ========================

class TestFromCatalog:
    """Catalog/community challenges copied to the team on the server, remembered as templateId."""

    def catalog_ids(self, db, n):
        return [d["id"] for d in db.challenges.find({"scope": "global"}).sort("sortOrder", 1).limit(n)]

    def copy(self, client, team, ids, as_role="admin", dry=False):
        as_user(team[as_role])
        return client.post(f"/api/teams/{team['id']}/challenges/bulk", json={"sourceIds": ids},
                           params={"dryRun": "true"} if dry else None)

    def test_add_as_is_copies_the_source_on_the_server(self, db, client, team):
        source_id = self.catalog_ids(db, 1)[0]
        source = db.challenges.find_one({"id": source_id})
        response = self.copy(client, team, [source_id])
        assert response.status_code == 200, response.json()
        doc = db.challenges.find_one({"id": response.json()["created"][0]})
        assert doc["scope"] == "team" and doc["teamId"] == team["id"]
        assert doc["templateId"] == source_id
        assert (doc["title"], doc["description"], doc["category"], doc["points"]) == (
            source["title"], source["description"], source["category"], source["points"])
        listed = listing(client, team, as_role="admin", includeHidden="true").json()["challenges"]
        assert [c["templateId"] for c in listed] == [source_id], "managers see where it came from"
        member_view = listing(client, team, as_role="member").json()["challenges"]
        assert "templateId" not in member_view[0]

    def test_many_at_once_in_order_all_or_nothing(self, db, client, team):
        ids = self.catalog_ids(db, 3)
        self.copy(client, team, ids[:1])
        dry = self.copy(client, team, ids, dry=True)
        assert dry.status_code == 422
        assert dry.json()["detail"]["errors"] == ["sourceIds[0]: already on your team"]
        assert db.challenges.count_documents({"scope": "team"}) == 1, "nothing added"
        ok = self.copy(client, team, ids[1:], dry=True)
        assert ok.status_code == 200 and ok.json()["created"] == []
        saved = self.copy(client, team, ids[1:])
        assert len(saved.json()["created"]) == 2
        docs = list(db.challenges.find({"teamId": team["id"]}).sort("sortOrder", 1))
        assert [d["templateId"] for d in docs] == ids

    def test_hidden_copies_still_count_as_on_the_team(self, db, client, team):
        source_id = self.catalog_ids(db, 1)[0]
        copy_id = self.copy(client, team, [source_id]).json()["created"][0]
        client.patch(f"/api/teams/{team['id']}/challenges/{copy_id}", json={"hidden": True})
        assert self.copy(client, team, [source_id]).status_code == 422

    @pytest.mark.parametrize("bad, message", [
        (["nope"], "challenge not found"),
        ([], "non-empty list"),
        ("x", "non-empty list"),
    ])
    def test_unknown_sources(self, db, client, team, bad, message):
        response = self.copy(client, team, bad)
        assert response.status_code == 422
        assert any(message in e for e in response.json()["detail"]["errors"])

    def test_a_source_listed_twice(self, db, client, team):
        source_id = self.catalog_ids(db, 1)[0]
        errors = self.copy(client, team, [source_id, source_id]).json()["detail"]["errors"]
        assert errors == ["sourceIds[1]: listed twice"]

    def test_team_and_invisible_sources_are_refused(self, db, client, team):
        own_team = create(client, team, title="Team one").json()["challenge"]["id"]
        stranger = new_user_id("stranger")
        add_profile(db, stranger, "Stranger", public=False)   # private profile, not followed
        db.challenges.insert_one({"id": "private-one", "scope": "user", "creatorId": stranger, "title": "P",
                                  "description": "p", "category": "other", "points": 3, "hidden": False})
        errors = self.copy(client, team, [own_team, "private-one"]).json()["detail"]["errors"]
        assert errors == ["sourceIds[0]: challenge not found", "sourceIds[1]: challenge not found"]

    def test_a_community_challenge_can_be_copied(self, db, client, team):
        as_user(team["admin"])
        mine = client.post("/api/challenges", json={"title": "My walk", "description": "Walk.",
                                                    "category": "physical", "points": 4}).json()["challenge"]
        assert self.copy(client, team, [mine["id"]]).status_code == 200

    def test_members_cannot_copy(self, db, client, team):
        assert self.copy(client, team, self.catalog_ids(db, 1), as_role="member").status_code == 403

    def test_sources_and_entries_cannot_be_mixed(self, db, client, team):
        as_user(team["admin"])
        response = client.post(f"/api/teams/{team['id']}/challenges/bulk",
                               json={"sourceIds": self.catalog_ids(db, 1), "challenges": entries(1)})
        assert response.status_code == 422

    def test_customize_for_team_keeps_the_source(self, db, client, team):
        source_id = self.catalog_ids(db, 1)[0]
        response = create(client, team, as_role="admin", title="Our version", templateId=source_id)
        assert response.status_code == 201, response.json()
        assert response.json()["challenge"]["templateId"] == source_id
        assert response.json()["challenge"]["title"] == "Our version", "the form's fields, not the source's"
        again = create(client, team, as_role="admin", title="Again", templateId=source_id)
        assert again.status_code == 409
        assert self.copy(client, team, [source_id]).status_code == 422, "add as is sees it too"

    def test_customize_with_an_unknown_source(self, client, team):
        assert create(client, team, as_role="admin", templateId="nope").status_code == 404

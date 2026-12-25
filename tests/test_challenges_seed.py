"""
Seeding the challenge catalog and team lists: validation, idempotency,
reporting (never deleting) removed keys, and the two seed scripts.
"""

import copy
import importlib.util
import json
import os
import sys

import pytest

from tests.v2_helpers import new_db, new_user_id, make_team, add_profile

import challenge_system

ROOT = os.path.join(os.path.dirname(__file__), "..")
SEED_FILE = os.path.join(ROOT, "seed", "challenges_general.json")
ALL = 83 + 38 + 16     # G1–G83, the friend challenges F1–F38 (2.1), then 16 more "Other" G84–G99 (2.1)
sys.path.insert(0, os.path.join(ROOT, "scripts"))


def _load_script(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def db():
    return new_db()


@pytest.fixture
def general():
    return json.load(open(SEED_FILE, encoding="utf-8"))


def write(tmp_path, doc, name="seed.json"):
    path = tmp_path / name
    path.write_text(json.dumps(doc), encoding="utf-8")
    return str(path)


def team_doc(general, keys=("M1", "M2", "M3")):
    entries = []
    for i, key in enumerate(keys):
        entries.append({"key": key, "category": "social_home", "points": 3,
                        "title": f"Team task {key}", "description": f"Do {key} together"})
    return {"version": 1, "categories": general["categories"], "challenges": entries}


# ======================== VALIDATION ========================

class TestValidation:
    def test_the_real_file_is_valid(self):
        doc, errors = challenge_system.load_seed_file(SEED_FILE, allow_friend=True)
        assert errors == [] and len(doc["challenges"]) == ALL and doc["version"] == 2
        assert [c["key"] for c in doc["challenges"]] == ([f"G{i}" for i in range(1, 84)] + [f"F{i}" for i in range(1, 39)]
                                                         + [f"G{i}" for i in range(84, 100)])
        added = doc["challenges"][-16:]
        assert all(c["category"] == "other" and not c.get("requiresFriend") for c in added)
        friends = [c for c in doc["challenges"] if c.get("requiresFriend")]
        assert [c["key"] for c in friends] == [f"F{i}" for i in range(1, 39)]
        assert all(c["category"] == "friends" for c in friends)

    @pytest.mark.parametrize("mutate, message", [
        (lambda d: d["challenges"][1].update(key="G1"), "duplicate key"),
        (lambda d: d["challenges"][0].update(category="Energy"), "unknown category 'Energy'"),
        (lambda d: d["challenges"][0].update(points=0), "'points' must be an integer 1-10"),
        (lambda d: d["challenges"][0].update(points=11), "'points' must be an integer 1-10"),
        (lambda d: d["challenges"][0].update(points="5"), "'points' must be an integer 1-10"),
        (lambda d: d["challenges"][0].update(points=True), "'points' must be an integer 1-10"),
        (lambda d: d["challenges"][0].update(title="  "), "'title' must be non-empty text"),
        (lambda d: d["challenges"][0].update(description=""), "'description' must be non-empty text"),
        (lambda d: d["challenges"][0].update(title="x" * 201), "'title' is longer than 200"),
        (lambda d: d["challenges"][0].update(key=""), "'key' must be a non-empty string"),
        (lambda d: d["challenges"][0].update(extra=1), "unknown fields ['extra']"),
        (lambda d: d["categories"].pop(), "does not match the server's category list"),
        (lambda d: d.pop("challenges"), "missing 'challenges'"),
        (lambda d: d.update(challenges=[]), "must be a non-empty list"),
    ])
    def test_problems_are_reported_clearly(self, general, mutate, message):
        doc = copy.deepcopy(general)
        mutate(doc)
        errors = challenge_system.validate_seed_document(doc, allow_friend=True)
        assert any(message in e for e in errors), errors

    def test_errors_name_the_key(self, general):
        doc = copy.deepcopy(general)
        doc["challenges"][4]["points"] = 99
        errors = challenge_system.validate_seed_document(doc, allow_friend=True)
        assert errors == ["challenges[4] (G5): 'points' must be an integer 1-10, got 99"]

    def test_profanity_is_rejected(self, tmp_path, general):
        doc = copy.deepcopy(general)
        doc["challenges"][0]["title"] = "fuck this"
        _, errors = challenge_system.load_seed_file(write(tmp_path, doc), allow_friend=True)
        assert errors == ["G1: 'title' contains inappropriate content"]

    def test_invalid_json_and_missing_file(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{ not json", encoding="utf-8")
        _, errors = challenge_system.load_seed_file(str(bad))
        assert errors and "invalid JSON" in errors[0]
        _, errors = challenge_system.load_seed_file(str(tmp_path / "nope.json"))
        assert errors and "file not found" in errors[0]


# ======================== UPSERT ========================

class TestUpsert:
    def test_first_run_creates_the_catalog(self, db, general):
        report = challenge_system.upsert_seed(db, general["challenges"], scope="global")
        assert len(report["created"]) == ALL and not report["updated"] and not report["missingFromFile"]
        docs = list(db.challenges.find({}).sort("sortOrder", 1))
        assert len(docs) == ALL
        first = docs[0]
        assert first["seedKey"] == "G1" and first["scope"] == "global" and first["teamId"] is None
        assert first["hidden"] is False and first["repeatable"] is False and first["creatorId"] is None
        assert [d["sortOrder"] for d in docs] == list(range(ALL))
        assert first["title"] == general["challenges"][0]["title"]
        assert "requiresFriend" not in first                       # G challenges don't carry the flag
        assert [d["seedKey"] for d in docs if d.get("requiresFriend") is True] == [f"F{i}" for i in range(1, 39)]

    def test_rerun_is_idempotent(self, db, general):
        challenge_system.upsert_seed(db, general["challenges"], scope="global")
        ids = sorted(d["id"] for d in db.challenges.find({}))
        report = challenge_system.upsert_seed(db, general["challenges"], scope="global")
        assert len(report["unchanged"]) == ALL and not report["created"] and not report["updated"]
        assert sorted(d["id"] for d in db.challenges.find({})) == ids

    def test_edit_updates_in_place_and_keeps_users_copies(self, db, general):
        challenge_system.upsert_seed(db, general["challenges"], scope="global")
        g2 = db.challenges.find_one({"seedKey": "G2"})
        db.challenges.update_one({"_id": g2["_id"]}, {"$set": {"hidden": True}})        # moderation
        db.user_challenges.insert_one({"id": "inst", "userId": "u", "challengeId": g2["id"], "cycle": 0,
                                       "title": g2["title"], "points": g2["points"], "status": "active"})

        edited = copy.deepcopy(general["challenges"])
        edited[1]["title"] = "A new title"
        edited[1]["points"] = 9
        report = challenge_system.upsert_seed(db, edited, scope="global")
        assert report["updated"] == ["G2"] and len(report["unchanged"]) == ALL - 1

        after = db.challenges.find_one({"seedKey": "G2"})
        assert after["id"] == g2["id"] and after["title"] == "A new title" and after["points"] == 9
        assert after["hidden"] is True and after["createdAt"] == g2["createdAt"]
        instance = db.user_challenges.find_one({"id": "inst"})
        assert instance["title"] == g2["title"] and instance["points"] == g2["points"]

    def test_removed_key_is_reported_not_deleted(self, db, general):
        challenge_system.upsert_seed(db, general["challenges"], scope="global")
        trimmed = [c for c in general["challenges"] if c["key"] not in ("G7", "G40")]
        report = challenge_system.upsert_seed(db, trimmed, scope="global")
        assert report["missingFromFile"] == ["G40", "G7"]
        assert db.challenges.count_documents({}) == ALL
        assert "NOT deleted: G40, G7" in challenge_system.format_seed_report(report, applied=True)

    def test_dry_run_writes_nothing(self, db, general):
        report = challenge_system.upsert_seed(db, general["challenges"], scope="global", apply=False)
        assert len(report["created"]) == ALL and db.challenges.count_documents({}) == 0

    def test_seed_key_is_unique_per_scope(self, db, general):
        challenge_system.upsert_seed(db, general["challenges"], scope="global")
        doc = db.challenges.find_one({"seedKey": "G1"})
        dup = dict(doc)
        dup.pop("_id")
        dup["id"] = "another"
        from pymongo.errors import DuplicateKeyError
        with pytest.raises(DuplicateKeyError):
            db.challenges.insert_one(dup)


# ======================== GENERAL SEED SCRIPT ========================

class TestGeneralScript:
    def test_dry_run_by_default(self, db, capsys):
        script = _load_script("seed_challenges")
        assert script.main([], db=db) == 0
        assert db.challenges.count_documents({}) == 0
        assert f"{ALL} would be created" in capsys.readouterr().out

    def test_confirm_writes_and_rerun_reports_unchanged(self, db, capsys):
        script = _load_script("seed_challenges")
        assert script.main(["--confirm"], db=db) == 0
        assert db.challenges.count_documents({"scope": "global"}) == ALL
        capsys.readouterr()
        assert script.main(["--confirm"], db=db) == 0
        assert f"{ALL} unchanged" in capsys.readouterr().out

    def test_invalid_file_writes_nothing(self, db, tmp_path, general, capsys):
        doc = copy.deepcopy(general)
        doc["challenges"][2]["category"] = "nope"
        script = _load_script("seed_challenges")
        assert script.main(["--file", write(tmp_path, doc), "--confirm"], db=db) == 1
        assert db.challenges.count_documents({}) == 0
        assert "unknown category 'nope'" in capsys.readouterr().err

    def test_without_mongo_url_does_nothing(self, monkeypatch):
        monkeypatch.delenv("MONGO_URL", raising=False)
        assert _load_script("seed_challenges").main(["--confirm"]) == 2

    def test_a_2_0_catalog_gets_only_the_friend_challenges_added(self, db, general, capsys):
        """A G1–G83 catalog (version 1 file): F1–F38 and G84–G99 are created, nothing updated."""
        challenge_system.upsert_seed(db, [c for c in general["challenges"][:83]], scope="global")
        script = _load_script("seed_challenges")
        assert script.main([], db=db) == 0
        out = capsys.readouterr().out
        assert "54 would be created: F1, F2" in out and "G99" in out and "83 unchanged" in out
        assert "would be updated" not in out or "0 would be updated" in out
        assert "WARNING" not in out

    def test_the_live_2_1_catalog_gets_only_the_16_new_other_challenges(self, db, general, capsys):
        """Production holds G1–G83 + F1–F38 (2.1 seed): this run creates G84–G99 and touches nothing else."""
        challenge_system.upsert_seed(db, general["challenges"][:121], scope="global")
        before = {d["seedKey"]: d for d in db.challenges.find({"scope": "global"})}
        script = _load_script("seed_challenges")
        assert script.main([], db=db) == 0
        out = capsys.readouterr().out
        assert "16 would be created: " + ", ".join(f"G{i}" for i in range(84, 100)) in out
        assert "121 unchanged" in out and "WARNING" not in out
        assert db.challenges.count_documents({"scope": "global"}) == 121, "a dry run writes nothing"
        assert script.main(["--confirm"], db=db) == 0
        after = {d["seedKey"]: d for d in db.challenges.find({"scope": "global"})}
        assert set(after) - set(before) == {f"G{i}" for i in range(84, 100)}
        assert all(after[k] == before[k] for k in before), "existing challenges unchanged"
        assert [after[f"G{i}"]["sortOrder"] for i in range(84, 100)] == list(range(121, 137))
        assert {after[f"G{i}"]["category"] for i in range(84, 100)} == {"other"}
        assert not any(after[f"G{i}"].get("requiresFriend") for i in range(84, 100))


# ======================== FRIEND CHALLENGES IN SEED FILES (2.1) ========================

class TestFriendEntries:
    def _f1(self, general):
        return copy.deepcopy(next(c for c in general["challenges"] if c["key"] == "F1"))

    @pytest.mark.parametrize("change, message", [
        ({"requiresFriend": False}, "requiresFriend: true and category 'friends' go together"),
        ({"category": "physical"}, "requiresFriend: true and category 'friends' go together"),
        ({"requiresFriend": "yes"}, "'requiresFriend' must be true or false"),
    ])
    def test_flag_and_category_go_together(self, general, change, message):
        doc = copy.deepcopy(general)
        entry = next(c for c in doc["challenges"] if c["key"] == "F1")
        entry.update(change)
        errors = challenge_system.validate_seed_document(doc, allow_friend=True)
        assert any(message in e for e in errors), errors

    def test_a_g_entry_in_the_friends_category_needs_the_flag(self, general):
        doc = copy.deepcopy(general)
        doc["challenges"][0]["category"] = "friends"
        errors = challenge_system.validate_seed_document(doc, allow_friend=True)
        assert any("go together" in e for e in errors), errors

    def test_team_files_can_use_neither(self, general):
        team = team_doc(general)
        team["challenges"][0]["category"] = "friends"
        team["challenges"][1]["requiresFriend"] = True
        errors = challenge_system.validate_seed_document(team)
        assert any("M1" in e and "unknown category 'friends'" in e for e in errors), errors
        assert any("M2" in e and "unknown fields ['requiresFriend']" in e for e in errors), errors

    def test_team_files_may_list_the_categories_with_or_without_friends(self, general):
        with_friends = team_doc(general)
        without = team_doc(general)
        without["categories"] = [c for c in general["categories"] if c["key"] != "friends"]
        assert challenge_system.validate_seed_document(with_friends) == []
        assert challenge_system.validate_seed_document(without) == []      # files made before 2.1

    def test_the_general_file_must_list_friends(self, general):
        doc = copy.deepcopy(general)
        doc["categories"] = [c for c in doc["categories"] if c["key"] != "friends"]
        errors = challenge_system.validate_seed_document(doc, allow_friend=True)
        assert any("does not match" in e for e in errors), errors

    def test_flag_changes_are_seeded_and_team_seeds_never_set_it(self, db, general):
        challenge_system.upsert_seed(db, general["challenges"], scope="global")
        entries = copy.deepcopy(general["challenges"])
        f1 = next(c for c in entries if c["key"] == "F1")
        f1.update(requiresFriend=False, category="social_home")      # a later file moves it out
        report = challenge_system.upsert_seed(db, entries, scope="global")
        assert report["updated"] == ["F1"]
        assert db.challenges.find_one({"seedKey": "F1"})["requiresFriend"] is False
        team = team_doc(general)
        report = challenge_system.upsert_seed(db, team["challenges"], scope="team", team_id="t1")
        assert all("requiresFriend" not in d for d in db.challenges.find({"teamId": "t1"}))


# ======================== TEAM SEED SCRIPT ========================

class TestTeamScript:
    @pytest.fixture
    def team_id(self, db):
        owner = new_user_id("owner")
        add_profile(db, owner, "Owner")
        return make_team(db, owner)

    def test_unknown_team_is_refused(self, db, tmp_path, general, capsys):
        script = _load_script("seed_team_challenges")
        assert script.main(["--team-id", "nope", "--file", write(tmp_path, team_doc(general)), "--confirm"], db=db) == 1
        assert db.challenges.count_documents({}) == 0
        assert "not found" in capsys.readouterr().err

    def test_dry_run_then_confirm(self, db, tmp_path, general, team_id):
        script = _load_script("seed_team_challenges")
        path = write(tmp_path, team_doc(general))
        assert script.main(["--team-id", team_id, "--file", path], db=db) == 0
        assert db.challenges.count_documents({}) == 0
        assert script.main(["--team-id", team_id, "--file", path, "--confirm"], db=db) == 0
        docs = list(db.challenges.find({"teamId": team_id}).sort("sortOrder", 1))
        assert [d["seedKey"] for d in docs] == ["M1", "M2", "M3"]
        assert all(d["scope"] == "team" and d["createdBy"] == "seed-script" for d in docs)
        assert [d["sortOrder"] for d in docs] == [0, 1, 2]

    def test_keys_are_scoped_to_the_team(self, db, tmp_path, general, team_id):
        other_owner = new_user_id("owner2")
        add_profile(db, other_owner, "Owner 2")
        other_team = make_team(db, other_owner, "Other team")
        script = _load_script("seed_team_challenges")
        path = write(tmp_path, team_doc(general))
        assert script.main(["--team-id", team_id, "--file", path, "--confirm"], db=db) == 0
        assert script.main(["--team-id", other_team, "--file", path, "--confirm"], db=db) == 0
        challenge_system.upsert_seed(db, [dict(general["challenges"][0], key="M1")], scope="global")
        assert db.challenges.count_documents({"seedKey": "M1"}) == 3

    def test_reseed_appends_new_keys_and_keeps_admin_order(self, db, tmp_path, general, team_id):
        script = _load_script("seed_team_challenges")
        assert script.main(["--team-id", team_id, "--file", write(tmp_path, team_doc(general)), "--confirm"], db=db) == 0
        db.challenges.update_one({"teamId": team_id, "seedKey": "M1"}, {"$set": {"sortOrder": 50}})  # admin moved it
        bigger = team_doc(general, keys=("M1", "M2", "M3", "M4"))
        bigger["challenges"][1]["title"] = "Renamed"
        assert script.main(["--team-id", team_id, "--file", write(tmp_path, bigger, "b.json"), "--confirm"], db=db) == 0
        by_key = {d["seedKey"]: d for d in db.challenges.find({"teamId": team_id})}
        assert by_key["M1"]["sortOrder"] == 50                        # not reset by the seed
        assert by_key["M4"]["sortOrder"] == 51                        # appended after the last one
        assert by_key["M2"]["title"] == "Renamed" and by_key["M2"]["updatedBy"] == "seed-script"

    def test_removed_team_key_is_reported(self, db, tmp_path, general, team_id, capsys):
        script = _load_script("seed_team_challenges")
        script.main(["--team-id", team_id, "--file", write(tmp_path, team_doc(general)), "--confirm"], db=db)
        capsys.readouterr()
        smaller = team_doc(general, keys=("M1",))
        script.main(["--team-id", team_id, "--file", write(tmp_path, smaller, "s.json"), "--confirm"], db=db)
        assert "NOT deleted: M2, M3" in capsys.readouterr().out
        assert db.challenges.count_documents({"teamId": team_id}) == 3

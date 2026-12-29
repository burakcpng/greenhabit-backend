"""
Team join codes: random unambiguous codes, regenerate/disable gated by
whoCanManageJoinCode, joining keeps the one-team rule, rate-limited joins.
"""

from datetime import datetime

import pytest

from tests.v2_helpers import add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import team_system


@pytest.fixture
def db():
    database = new_db()
    team_system.ensure_team_indexes(database)
    return database


@pytest.fixture
def team(db):
    people = {role: new_user_id(role) for role in ("owner", "admin", "moderator", "member", "joiner")}
    for role, uid in people.items():
        add_profile(db, uid, role)
    team_id = make_team(db, people["owner"])
    for role in ("admin", "moderator", "member"):
        join_team(db, team_id, people[role], role=role)
    return {"id": team_id, **people}


@pytest.fixture
def client(monkeypatch, db, team):
    yield make_client(monkeypatch, db, team["owner"])
    reset_auth()


def regenerate(client, team, role="owner"):
    as_user(team[role])
    return client.post(f"/api/teams/{team['id']}/join-code")


def join(client, user, code):
    as_user(user)
    return client.post("/api/teams/join", json={"code": code})


class TestCodes:
    def test_format(self, client, team):
        code = regenerate(client, team).json()["joinCode"]
        assert len(code) == 8 and set(code) <= set(team_system.JOIN_CODE_ALPHABET)
        assert not set("ILO01") & set(team_system.JOIN_CODE_ALPHABET)

    def test_codes_are_random_and_unique(self, db):
        codes = {team_system._new_join_code() for _ in range(500)}
        assert len(codes) == 500
        index = db.teams.index_information()["team_join_code_unique"]
        assert index["unique"] is True

    @pytest.mark.parametrize("role, allowed", [("owner", True), ("admin", True), ("moderator", False),
                                               ("member", False)])
    def test_default_permission_is_admin_and_above(self, client, team, role, allowed):
        assert regenerate(client, team, role).status_code == (200 if allowed else 403)
        as_user(team[role])
        assert client.get(f"/api/teams/{team['id']}/join-code").status_code == (200 if allowed else 403)
        assert client.delete(f"/api/teams/{team['id']}/join-code").status_code == (200 if allowed else 403)

    def test_setting_opens_it_to_moderators(self, client, team):
        as_user(team["owner"])
        client.patch(f"/api/teams/{team['id']}/settings", json={"whoCanManageJoinCode": "moderator"})
        assert regenerate(client, team, "moderator").status_code == 200
        assert regenerate(client, team, "member").status_code == 403

    def test_outsider_and_unknown_team(self, client, team):
        assert regenerate(client, team, "joiner").status_code == 404   # non-members: same as a missing team
        as_user(team["owner"])
        assert client.post("/api/teams/nope/join-code").status_code == 404

    def test_get_shows_the_current_code(self, client, team):
        as_user(team["owner"])
        assert client.get(f"/api/teams/{team['id']}/join-code").json() == {"joinCode": None}
        code = regenerate(client, team).json()["joinCode"]
        assert client.get(f"/api/teams/{team['id']}/join-code").json() == {"joinCode": code}


class TestTeamAnswers:
    """The team itself carries the code only for members who may manage it (it used to go to everyone)."""

    @staticmethod
    def answers(client, team, role):
        as_user(team[role])
        mine = client.get("/api/teams/my")
        by_id = client.get(f"/api/teams/{team['id']}")
        assert mine.status_code == by_id.status_code == 200
        return mine.json()["team"], by_id.json()

    @pytest.mark.parametrize("role, allowed", [("owner", True), ("admin", True), ("moderator", False), ("member", False)])
    def test_only_allowed_roles_get_the_code(self, client, team, role, allowed):
        code = regenerate(client, team).json()["joinCode"]
        for answer in self.answers(client, team, role):
            if allowed:
                assert answer["joinCode"] == code
            else:
                assert not [key for key in answer if key.startswith("joinCode")]
                assert code not in str(answer)

    def test_follows_the_setting(self, client, team):
        code = regenerate(client, team).json()["joinCode"]
        as_user(team["owner"])
        client.patch(f"/api/teams/{team['id']}/settings", json={"whoCanManageJoinCode": "moderator"})
        assert [a["joinCode"] for a in self.answers(client, team, "moderator")] == [code, code]
        assert not any("joinCode" in a for a in self.answers(client, team, "member"))
        as_user(team["owner"])
        client.patch(f"/api/teams/{team['id']}/settings", json={"whoCanManageJoinCode": "creator"})
        assert not any("joinCode" in a for a in self.answers(client, team, "admin"))
        assert [a["joinCode"] for a in self.answers(client, team, "owner")] == [code, code]

    def test_everything_else_in_the_answer_stays(self, client, team):
        regenerate(client, team)
        owner, owner_by_id = self.answers(client, team, "owner")
        member, member_by_id = self.answers(client, team, "member")
        hidden = {key for key in owner if key.startswith("joinCode")}
        assert set(owner) - hidden == set(member)
        assert set(owner_by_id) - hidden == set(member_by_id)


class TestJoining:
    def test_join_as_member(self, db, client, team):
        code = regenerate(client, team).json()["joinCode"]
        before = db.teams.find_one({"id": team["id"]})["memberCount"]
        response = join(client, team["joiner"], f" {code[:4].lower()}-{code[4:]} ")
        assert response.status_code == 200 and response.json()["teamId"] == team["id"]
        membership = db.team_members.find_one({"userId": team["joiner"]})
        assert membership["role"] == "member" and membership["teamId"] == team["id"]
        assert isinstance(membership["joinedAt"], datetime) and membership["joinedVia"] == "code"
        assert db.teams.find_one({"id": team["id"]})["memberCount"] == before + 1

    def test_pending_invitation_becomes_accepted(self, db, client, team):
        db.team_invitations.insert_one({"id": "inv", "teamId": team["id"], "inviteeId": team["joiner"],
                                        "inviterId": team["owner"], "status": "pending"})
        code = regenerate(client, team).json()["joinCode"]
        join(client, team["joiner"], code)
        assert db.team_invitations.find_one({"id": "inv"})["status"] == "accepted"

    def test_one_team_per_user(self, db, client, team):
        code = regenerate(client, team).json()["joinCode"]
        assert join(client, team["member"], code).status_code == 409          # already in this team
        other_owner = new_user_id("o2")
        add_profile(db, other_owner, "O2")
        make_team(db, other_owner, "Other")
        assert join(client, other_owner, code).status_code == 409             # in another team
        assert db.team_members.count_documents({"userId": other_owner}) == 1

    @pytest.mark.parametrize("code", ["", "ABC", "ABCDEFGHJ", "ABCDEFG0", "ABCDEFGI", "ZZZZZZZZ", 12345678])
    def test_invalid_codes_get_one_generic_answer(self, client, team, code):
        regenerate(client, team)
        response = join(client, team["joiner"], code)
        assert response.status_code in (404, 422)
        if response.status_code == 404:
            assert response.json()["detail"] == "Invalid or expired join code"

    def test_regenerate_invalidates_the_old_code(self, client, team):
        old = regenerate(client, team).json()["joinCode"]
        new = regenerate(client, team).json()["joinCode"]
        assert old != new
        assert join(client, team["joiner"], old).status_code == 404
        assert join(client, team["joiner"], new).status_code == 200

    def test_disabled_code_stops_working(self, client, team):
        code = regenerate(client, team).json()["joinCode"]
        as_user(team["owner"])
        client.delete(f"/api/teams/{team['id']}/join-code")
        assert join(client, team["joiner"], code).status_code == 404

    def test_deleted_team_code_stops_working(self, client, team):
        code = regenerate(client, team).json()["joinCode"]
        as_user(team["owner"])
        client.delete(f"/api/teams/{team['id']}")
        assert join(client, team["joiner"], code).status_code == 404

    def test_joiner_sees_team_challenges(self, db, client, team):
        as_user(team["owner"])
        tc = client.post(f"/api/teams/{team['id']}/challenges", json={
            "title": "Team thing", "description": "d", "category": "other", "points": 4}).json()["challenge"]
        code = regenerate(client, team).json()["joinCode"]
        join(client, team["joiner"], code)
        assert tc["id"] in [c["id"] for c in client.get("/api/challenges").json()["challenges"]]

    def test_join_attempts_are_rate_limited(self, client, team):
        from rate_limiter import RATE_LIMITS
        regenerate(client, team)
        for _ in range(RATE_LIMITS["team_join"]["requests"]):
            assert join(client, team["joiner"], "ZZZZZZZZ").status_code == 404
        assert join(client, team["joiner"], "ZZZZZZZZ").status_code == 429

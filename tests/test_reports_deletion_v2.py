"""
Moderation hook (reports can carry a challengeId; the snapshot is taken
server-side) and account deletion of challenge data.
"""

import asyncio
import json
import os

import pytest

from tests.v2_helpers import add_profile, as_user, make_client, new_db, new_user_id, reset_auth

import challenge_system as cs
import points_ledger
import telegram_notifications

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
def sent(monkeypatch):
    """Captures Telegram notifications instead of sending them."""
    calls = []

    async def fake(**kwargs):
        calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(telegram_notifications, "send_ugc_report_notification", fake)
    return calls


@pytest.fixture
def client(monkeypatch, db, me, sent):
    yield make_client(monkeypatch, db, me)
    reset_auth()


def user_challenge(client, owner, **fields):
    as_user(owner)
    body = {"title": "Creator text", "description": "Original description", "category": "other", "points": 5}
    body.update(fields)
    return client.post("/api/challenges", json=body).json()


class TestReports:
    def test_user_challenge_report_snapshots_the_stored_text(self, db, client, me, sent):
        creator = new_user_id("creator")
        add_profile(db, creator, "Creator")
        challenge = user_challenge(client, creator)["challenge"]
        as_user(me)
        response = client.post("/api/social/report", json={
            "challengeId": challenge["id"], "reason": "inappropriate_content",
            "title": "client says something else", "contentType": "bio"})
        assert response.status_code == 200, response.text
        report = db.reports.find_one({})
        assert report["contentType"] == "challenge" and report["reportedUserId"] == creator
        assert report["challengeId"] == challenge["id"]
        assert report["challengeSnapshot"]["title"] == "Creator text"
        assert report["challengeSnapshot"]["description"] == "Original description"
        assert report["challengeSnapshot"]["scope"] == "user"
        # Editing later doesn't change what was reported
        db.challenges.update_one({"id": challenge["id"]}, {"$set": {"title": "Cleaned up"}})
        assert db.reports.find_one({})["challengeSnapshot"]["title"] == "Creator text"
        assert sent[0]["challenge"]["title"] == "Creator text" and sent[0]["reported_user_id"] == creator

    def test_catalog_challenge_has_no_reported_user(self, db, client, me, sent):
        g1 = db.challenges.find_one({"seedKey": "G1"})
        assert client.post("/api/social/report", json={"challengeId": g1["id"], "reason": "spam"}).status_code == 200
        report = db.reports.find_one({})
        assert report["reportedUserId"] is None and report["challengeSnapshot"]["scope"] == "global"
        assert sent[0]["reported_user_id"] is None

    def test_unknown_challenge_is_404(self, client):
        assert client.post("/api/social/report", json={"challengeId": "nope", "reason": "spam"}).status_code == 404

    def test_needs_a_user_or_a_challenge(self, db, client):
        assert client.post("/api/social/report", json={"reason": "spam"}).status_code == 422
        assert db.reports.count_documents({}) == 0

    def test_cannot_report_own_challenge(self, db, client, me):
        challenge = user_challenge(client, me)["challenge"]
        assert client.post("/api/social/report", json={"challengeId": challenge["id"],
                                                        "reason": "spam"}).status_code == 400

    def test_plain_user_reports_still_work(self, db, client, me, sent):
        other = new_user_id("other")
        add_profile(db, other, "Other")
        response = client.post("/api/social/report", json={"reportedUserId": other, "contentType": "bio",
                                                            "reason": "harassment"})
        assert response.status_code == 200
        report = db.reports.find_one({})
        assert report["reportedUserId"] == other and report["contentType"] == "bio" and "challengeId" not in report

    def test_notification_without_a_user_has_no_ban_button(self, monkeypatch):
        captured = {}

        async def fake_send(message, buttons):
            captured["message"], captured["buttons"] = message, buttons
            return {"ok": True}

        monkeypatch.setattr(telegram_notifications, "send_message_with_buttons", fake_send)
        snapshot = {"challengeId": "c1", "scope": "global", "teamId": None, "title": "Walk 3 km"}
        asyncio.run(telegram_notifications.send_ugc_report_notification(
            reporter_id="r", reported_user_id=None, content_type="challenge", reason="spam", challenge=snapshot))
        assert captured["buttons"] == [] and "Walk 3 km" in captured["message"]
        asyncio.run(telegram_notifications.send_ugc_report_notification(
            reporter_id="r", reported_user_id="u1", content_type="challenge", reason="spam", challenge=snapshot))
        assert captured["buttons"][0][1]["callback_data"] == "ban_u1"


class TestAccountDeletion:
    def test_deletes_own_challenge_data_and_unlinks_others(self, db, client, me):
        other = new_user_id("other")
        add_profile(db, other, "Other")
        mine = user_challenge(client, me, points=8)
        g1 = db.challenges.find_one({"seedKey": "G1"})
        as_user(me)
        inst = client.post(f"/api/challenges/{g1['id']}/add").json()["instance"]
        client.post(f"/api/me/challenges/{inst['id']}/complete")

        as_user(other)
        theirs = client.post(f"/api/challenges/{mine['challenge']['id']}/add").json()["instance"]
        client.post(f"/api/me/challenges/{theirs['id']}/complete")
        other_points = points_ledger.total_points(db, other)
        assert other_points == 3                                       # capped

        as_user(me)
        assert client.delete("/api/user/delete").status_code == 200
        assert db.user_challenges.count_documents({"userId": me}) == 0
        assert db.points_ledger.count_documents({"userId": me}) == 0
        assert db.challenges.count_documents({"scope": "user", "creatorId": me}) == 0
        assert db.challenges.count_documents({"scope": "global"}) == 83            # catalog untouched

        kept = db.user_challenges.find_one({"id": theirs["id"]})
        assert kept is not None and kept["sourceCreatorId"] is None and kept["title"] == "Creator text"
        assert db.points_ledger.find_one({"userId": other})["refs"]["sourceCreatorId"] is None
        assert points_ledger.total_points(db, other) == other_points

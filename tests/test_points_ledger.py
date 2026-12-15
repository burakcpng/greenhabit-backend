"""
The points ledger: append-only entries, idempotency keys, totals and levels
derived from it, reserved reasons, and the repair tool.
"""

from datetime import datetime, timedelta

import pytest

from tests.v2_helpers import new_db

import points_ledger as ledger


@pytest.fixture
def db():
    return new_db()


def add(db, user="u1", amount=5, key=None, reason=ledger.REASON_CHALLENGE_COMPLETION, when=None):
    return ledger.record_entry(db, user_id=user, amount=amount, reason=reason,
                               idempotency_key=key or f"k-{user}-{amount}-{when}", created_at=when)


class TestEntries:
    def test_entry_shape(self, db):
        entry, created = ledger.record_entry(
            db, user_id="u1", amount=4, reason=ledger.REASON_CHALLENGE_COMPLETION,
            idempotency_key=ledger.completion_key("inst-1"),
            refs={"challengeId": "c1", "instanceId": "inst-1", "sourceScope": "global"})
        assert created is True
        stored = db.points_ledger.find_one({}, {"_id": 0})
        assert stored == entry
        assert stored["idempotencyKey"] == "challenge_completion:inst-1"
        assert stored["refs"]["challengeId"] == "c1" and isinstance(stored["createdAt"], datetime)

    def test_same_key_is_recorded_once(self, db):
        first, created_first = add(db, key="same", amount=5)
        second, created_second = add(db, key="same", amount=9)
        assert created_first is True and created_second is False
        assert second["id"] == first["id"] and second["amount"] == 5
        assert db.points_ledger.count_documents({}) == 1

    @pytest.mark.parametrize("amount", [1.5, "3", True, None])
    def test_amount_must_be_an_integer(self, db, amount):
        with pytest.raises(ValueError):
            add(db, amount=amount)

    def test_zero_and_negative_amounts_are_storable(self, db):
        add(db, amount=0, key="zero")
        add(db, amount=-2, key="adj", reason=ledger.REASON_ADJUSTMENT)
        assert ledger.total_points(db, "u1") == -2

    def test_reasons(self, db):
        with pytest.raises(ValueError):
            add(db, reason="streak_bonus")
        # Reserved for later steps: the schema accepts it, nothing writes it yet.
        _, created = add(db, reason=ledger.REASON_CREATOR_REWARD, key="creator_reward:added:inst-9")
        assert created is True

    def test_module_has_no_update_or_delete_api(self):
        names = [n for n in dir(ledger) if not n.startswith("_")]
        assert not [n for n in names if n.startswith(("update", "delete", "remove", "set_"))]


class TestTotals:
    def test_total_is_the_sum_of_entries(self, db):
        for i, amount in enumerate([3, 4, 0, 10]):
            add(db, amount=amount, key=f"k{i}")
        add(db, user="u2", amount=7, key="other")
        assert ledger.total_points(db, "u1") == 17
        assert ledger.total_points(db, "nobody") == 0
        assert ledger.totals_by_user(db) == {"u1": 17, "u2": 7}
        assert ledger.totals_by_user(db, ["u2", "x"]) == {"u2": 7}

    def test_total_since_a_date(self, db):
        t0 = datetime(2026, 1, 1)
        add(db, amount=5, key="old", when=t0)
        add(db, amount=3, key="new", when=t0 + timedelta(days=2))
        assert ledger.total_points(db, "u1", since=t0 + timedelta(days=1)) == 3
        assert ledger.total_points(db, "u1", since=t0) == 8

    @pytest.mark.parametrize("points, level", [(0, 1), (99, 1), (100, 2), (250, 3), (-5, 1)])
    def test_level(self, points, level):
        assert ledger.level_for(points) == level


class TestRepair:
    def test_writes_missing_entries_once(self, db):
        db.user_challenges.insert_one({"id": "i1", "userId": "u1", "challengeId": "c1", "status": "completed",
                                       "pointsAwarded": 6, "sourceScope": "global",
                                       "completedAt": datetime(2026, 5, 1)})
        db.user_challenges.insert_one({"id": "i2", "userId": "u1", "challengeId": "c2", "status": "active"})
        add(db, key=ledger.completion_key("i3"), amount=2)       # already has its entry
        db.user_challenges.insert_one({"id": "i3", "userId": "u1", "challengeId": "c3", "status": "completed",
                                       "pointsAwarded": 2})
        assert ledger.repair_missing_completion_entries(db) == ["i1"]
        assert ledger.repair_missing_completion_entries(db) == []
        assert ledger.total_points(db, "u1") == 8
        assert db.points_ledger.find_one({"idempotencyKey": "challenge_completion:i1"})["createdAt"] == datetime(2026, 5, 1)

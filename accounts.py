"""
Which accounts still exist (2.1 fix batch 2).

A deleted account must disappear everywhere: leaderboards, rankings, follower and
following lists and counts, team member lists, search, friends. Its `users` record is
the source of truth: it goes last in the deletion, and while a deletion runs it carries
DELETING_FIELD, so the account already counts as gone (and its session is refused).

Profiles, follows and similar rows can outlive the account (an old deletion bug, a
request that raced the deletion, or code that created a missing profile on read), so
every place that shows other people filters through here instead of trusting them.
"""

from datetime import datetime
from typing import Iterable, Optional, Set

DELETING_FIELD = "deletionStartedAt"


def live_ids(db, user_ids: Iterable[str]) -> Set[str]:
    """The ids that belong to an existing account that isn't being deleted."""
    ids = {uid for uid in user_ids if uid}
    if not ids:
        return set()
    return {d["userId"] for d in db.users.find({"userId": {"$in": list(ids)}, DELETING_FIELD: {"$exists": False}},
                                               {"userId": 1})}


def gone_ids(db, user_ids: Iterable[str]) -> Set[str]:
    """The ids whose account was deleted (or is being deleted)."""
    ids = {uid for uid in user_ids if uid}
    return ids - live_ids(db, ids)


def exists(db, user_id: Optional[str]) -> bool:
    return bool(user_id) and user_id in live_ids(db, [user_id])


def mark_deleting(db, user_id: str, now: Optional[datetime] = None) -> None:
    """First step of a deletion: from here on the account counts as gone."""
    db.users.update_one({"userId": user_id}, {"$set": {DELETING_FIELD: now or datetime.utcnow()}})


def unmark_deleting(db, user_id: str) -> None:
    """A deletion that failed midway: the account works again, so the user can retry."""
    db.users.update_one({"userId": user_id}, {"$unset": {DELETING_FIELD: ""}})


def sweep_leftovers(db, user_id: str) -> dict:
    """
    Last step of a deletion (and the cleanup script): the rows that make an account
    visible to others, in case something recreated them while the deletion ran.
    """
    return {
        "user_profiles": db.user_profiles.delete_many({"userId": user_id}).deleted_count,
        "follows": db.follows.delete_many({"$or": [{"followerId": user_id}, {"followedId": user_id}]}).deleted_count,
        "user_privacy": db.user_privacy.delete_many({"userId": user_id}).deleted_count,
        "team_members": db.team_members.delete_many({"userId": user_id}).deleted_count,
    }

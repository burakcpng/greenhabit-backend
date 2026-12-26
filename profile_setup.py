"""2.1: "profile setup still to do", kept on the server.

A new account has to set up its profile (name, country, interests) once. The app used to remember
that only on the phone, so signing up on one phone and finishing on another skipped the setup.
Now the account carries `profileSetupPending: true` until the app says setup is done.

Compatible with older apps:
- Only apps that send `X-Client-Features: profile-setup` get new accounts marked. Older apps show
  their own onboarding before sign-in, so their accounts are never marked (and never asked twice).
- Every sign-in answer gets `profileSetupPending` (true/false); older apps ignore unknown fields.
- Accounts without the field are not pending.
"""

from typing import Optional

FEATURE = "profile-setup"
FIELD = "profileSetupPending"


def client_supports(header_value: Optional[str]) -> bool:
    if not isinstance(header_value, str):
        return False
    return FEATURE in {part.strip().lower() for part in header_value.split(",")}


def is_pending(db, user_id: str) -> bool:
    user = db.users.find_one({"userId": user_id}, {FIELD: 1}) or {}
    return user.get(FIELD) is True


def mark_pending(db, user_id: str) -> None:
    db.users.update_one({"userId": user_id}, {"$set": {FIELD: True}})


def mark_done(db, user_id: str) -> None:
    db.users.update_one({"userId": user_id}, {"$unset": {FIELD: ""}})


def after_sign_in(db, user_id: str, is_new_user: bool, x_client_features: Optional[str]) -> bool:
    """Call when a sign-in answer is built: marks a new account from a 2.1+ app, returns the state."""
    if is_new_user and client_supports(x_client_features):
        mark_pending(db, user_id)
    return is_pending(db, user_id)

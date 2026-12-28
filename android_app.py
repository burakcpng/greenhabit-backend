"""
The Android app (com.burakcpng.greenhabit), 2.1:

- assetlinks.json (Android App Links) for /join/* and /user/* links, served at
  /.well-known/assetlinks.json. The SHA-256 fingerprints of the signing keys come from
  ANDROID_CERT_SHA256 (comma-separated, e.g. the Play App Signing key and the upload key).
  They are public values, not secrets. Unset: an empty list (no app is associated).
- X-Client-Platform ("ios" / "android") and X-Client-Version ("2.1" or "2.1 (7)"): read
  only. At sign-in they are kept on the user as lastPlatform / lastAppVersion, so we can
  see who uses which app and gate old versions later. Missing or invalid: nothing stored.
"""

import os
import re
from datetime import datetime
from typing import Dict, List, Optional

PACKAGE = "com.burakcpng.greenhabit"
PLATFORMS = ("ios", "android")

_FINGERPRINT = re.compile(r"^([0-9A-F]{2}:){31}[0-9A-F]{2}$")
_VERSION = re.compile(r"^\d{1,3}(\.\d{1,3}){0,3}( \(\d{1,6}\))?$")


def fingerprints(raw: Optional[str] = None) -> List[str]:
    """Valid SHA-256 fingerprints from ANDROID_CERT_SHA256 (upper-case, colon-separated)."""
    raw = os.getenv("ANDROID_CERT_SHA256", "") if raw is None else raw
    found = []
    for part in raw.split(","):
        value = part.strip().upper()
        if _FINGERPRINT.match(value) and value not in found:
            found.append(value)
    return found


def assetlinks(raw: Optional[str] = None) -> List[Dict]:
    prints = fingerprints(raw)
    if not prints:
        return []
    return [{
        "relation": ["delegate_permission/common.handle_all_urls"],
        "target": {"namespace": "android_app", "package_name": PACKAGE, "sha256_cert_fingerprints": prints},
    }]


def client(platform: Optional[str], version: Optional[str]) -> Dict:
    """The valid parts of the two headers, as fields for the users document."""
    fields = {}
    p = (platform or "").strip().lower()
    if p in PLATFORMS:
        fields["lastPlatform"] = p
    v = (version or "").strip()
    if v and _VERSION.match(v):
        fields["lastAppVersion"] = v
    return fields


def remember(db, user_id: str, request) -> None:
    """At sign-in: keep the platform and version on the user (never fails the request)."""
    try:
        fields = client(request.headers.get("X-Client-Platform"), request.headers.get("X-Client-Version"))
        if fields:
            fields["lastClientSeenAt"] = datetime.utcnow()
            db.users.update_one({"userId": user_id}, {"$set": fields})
    except Exception as error:
        print(f"⚠️ client info not stored: {type(error).__name__}")

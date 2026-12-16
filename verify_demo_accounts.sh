#!/usr/bin/env bash
# Checks the App Store review demo accounts against a live server (v2).
# Run after create_demo_accounts.py --confirm. Reads only, except one task
# that the profanity filter must refuse (so nothing is created).
#
# Usage:  DEMO_PASSWORD=... bash verify_demo_accounts.sh
#         GH_BASE_URL=http://127.0.0.1:8000/api DEMO_PASSWORD=... bash verify_demo_accounts.sh   (local)
#
# Never prints the password or the session token; the password is sent from
# Python (stdin/environment), not on a command line other processes can see.

set -euo pipefail
: "${DEMO_PASSWORD:?Set DEMO_PASSWORD (the one used with create_demo_accounts.py --confirm)}"
export GH_BASE_URL="${GH_BASE_URL:-https://greenhabit-backend-eu.onrender.com/api}"

python3 - <<'PY'
import json, os, sys, urllib.error, urllib.request

BASE = os.environ["GH_BASE_URL"]
failures = 0


def call(method, path, body=None, token=None):
    request = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json",
                 **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read() or b"null")
        except ValueError:
            return error.code, None


def check(ok, text):
    global failures
    print(f"  {'✅' if ok else '❌'} {text}")
    failures += 0 if ok else 1


print(f"Server: {BASE}")
status, body = call("POST", "/auth/email-login",
                    {"email": "reviewer@greenhabit.app", "password": os.environ["DEMO_PASSWORD"]})
token = (body or {}).get("token") if status == 200 else None
check(bool(token), f"reviewer@greenhabit.app signs in (HTTP {status}; token not shown)")
if not token:
    sys.exit(1)
check((body or {}).get("userId") == "demo-reviewer-002", f"it is the new account (userId {(body or {}).get('userId')})")

status, profile = call("GET", "/social/profile", token=token)
check(status == 200 and (profile or {}).get("displayName") == "App Review", f"own profile loads (HTTP {status})")

status, mine = call("GET", "/me/challenges?status=completed", token=token)
items = mine.get("challenges", mine) if isinstance(mine, dict) else (mine or [])
check(status == 200 and len(items) == 8, f"8 completed challenges (HTTP {status}, got {len(items)})")

status, other = call("GET", "/users/demo-explorer-002/profile", token=token)
check(status == 200 and not (other or {}).get("isPrivate"), f"Demo Explorer's profile is public (HTTP {status})")

status, _ = call("POST", "/tasks", {"title": "fucking test", "details": "", "category": "physical"}, token=token)
check(status == 422, f"the profanity filter refuses a bad task title (HTTP {status}, expected 422)")

status, _ = call("POST", "/auth/email-login", {"email": "reviewer@greenhabit.app", "password": "wrong-password-123"})
check(status == 401, f"a wrong password is refused (HTTP {status})")

print("\nAll checks passed." if failures == 0 else f"\n{failures} check(s) failed.")
sys.exit(1 if failures else 0)
PY

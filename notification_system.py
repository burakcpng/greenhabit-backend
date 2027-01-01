
import os
import time
import json
import jwt
import httpx
import asyncio
from datetime import datetime
from typing import Dict, List, Optional

# --- Configuration ---
TEAM_ID = os.getenv("APNS_TEAM_ID", "")
KEY_ID = os.getenv("APNS_KEY_ID", "")
BUNDLE_ID = os.getenv("APNS_BUNDLE_ID", "com.burakcpng.GreenHabit")
AUTH_KEY_PATH = os.getenv("APNS_AUTH_KEY_PATH", "AuthKey_K7P6P48699.p8")

# Production by default — entitlements are set to production
APNS_HOST = os.getenv("APNS_HOST", "https://api.push.apple.com")

# --- JWT Caching ---
_cached_jwt: Optional[str] = None
_cached_jwt_time: float = 0
JWT_REFRESH_INTERVAL = 2400  # 40 minutes (Apple limit is 60 min)

# --- Connection Pool ---
_apns_client: Optional[httpx.AsyncClient] = None


def validate_apns_config():
    """Validate APNs configuration at startup. Call from server startup_event."""
    errors = []
    if not TEAM_ID:
        errors.append("APNS_TEAM_ID is not set")
    if not KEY_ID:
        errors.append("APNS_KEY_ID is not set")
    if not os.path.exists(AUTH_KEY_PATH):
        errors.append(f"APNS Auth Key file not found at: {AUTH_KEY_PATH}")
    
    if errors:
        for e in errors:
            print(f"⚠️ CRITICAL APNs Config: {e}")
        print("⚠️ Push notifications will NOT work until APNs configuration is fixed.")
    else:
        print(f"✅ APNs configured: host={APNS_HOST}, team={TEAM_ID}, key={KEY_ID}")


def register_device_token(db, user_id: str, token: str, platform: str = "ios", environment: str = "production") -> Dict:
    """Store or update user's device token"""
    try:
        # Step 1: Remove this token from any other user (atomic ownership claim)
        db.device_tokens.delete_many({
            "token": token,
            "userId": {"$ne": user_id}
        })
        
        # Step 2: Upsert for the current user
        db.device_tokens.update_one(
            {"userId": user_id},
            {
                "$set": {
                    "token": token,
                    "platform": platform,
                    "environment": environment,
                    "updatedAt": datetime.utcnow()
                }
            },
            upsert=True
        )
        return {"success": True, "message": "Token registered"}
    except Exception as e:
        print(f"Error registering token: {e}")
        return {"success": False, "message": str(e)}


def get_user_token(db, user_id: str) -> Optional[str]:
    """Retrieve device token for a user"""
    record = db.device_tokens.find_one({"userId": user_id})
    return record["token"] if record else None


def _generate_jwt_token() -> str:
    """Generate JWT token for APNs authorization with caching."""
    global _cached_jwt, _cached_jwt_time
    
    now = time.time()
    
    # Return cached token if still valid
    if _cached_jwt and (now - _cached_jwt_time) < JWT_REFRESH_INTERVAL:
        return _cached_jwt
    
    # Strict validation — no mock fallback
    if not os.path.exists(AUTH_KEY_PATH):
        raise FileNotFoundError(
            f"APNS Auth Key not found at {AUTH_KEY_PATH}. "
            "Push notifications cannot be sent without a valid .p8 key."
        )
    
    if not TEAM_ID or not KEY_ID:
        raise ValueError(
            "APNS_TEAM_ID and APNS_KEY_ID must be configured. "
            f"Current: TEAM_ID='{TEAM_ID}', KEY_ID='{KEY_ID}'"
        )
    
    with open(AUTH_KEY_PATH, 'r') as f:
        secret = f.read()
    
    _cached_jwt = jwt.encode(
        {
            'iss': TEAM_ID,
            'iat': now
        },
        secret,
        algorithm='ES256',
        headers={
            'alg': 'ES256',
            'kid': KEY_ID
        }
    )
    _cached_jwt_time = now
    return _cached_jwt


async def _get_apns_client(force_new: bool = False) -> httpx.AsyncClient:
    """Get or create a persistent HTTP/2 client for APNs."""
    global _apns_client
    if force_new and _apns_client:
        await _apns_client.aclose()
        _apns_client = None
        
    if _apns_client is None or _apns_client.is_closed:
        limits = httpx.Limits(max_keepalive_connections=20, keepalive_expiry=30.0)
        _apns_client = httpx.AsyncClient(http2=True, limits=limits, timeout=10.0)
    return _apns_client


# APNs 400 reasons that mean this token will never work for this app: drop it. The app
# registers again on its next launch (with the right environment), so nothing is lost.
# Retrying them only costs a request per push. (410 Unregistered/ExpiredToken: dropped too.)
DEAD_TOKEN_REASONS = frozenset({"BadDeviceToken", "DeviceTokenNotForTopic"})


def apns_reason(response_text: str) -> str:
    """The `reason` of an APNs error body ({"reason": "BadDeviceToken"}), or ""."""
    try:
        reason = json.loads(response_text or "{}").get("reason")
    except (ValueError, AttributeError):
        return ""
    return reason if isinstance(reason, str) else ""


def remove_dead_token(db, user_id: str, token: str) -> bool:
    """
    Deletes this user's token record, but only while it still holds this token: a new
    registration made while the push was on its way is kept. True when one was deleted.
    """
    return db.device_tokens.delete_one({"userId": user_id, "token": token}).deleted_count > 0


def log_push(line: str) -> None:
    """Written at once: without flush a line waits until the next request is logged (the process's output is a pipe on Render)."""
    print(line, flush=True)


def token_tail(token) -> str:
    """The last 6 characters: enough to tell devices apart, never the whole token."""
    return f"…{str(token)[-6:]}"


async def send_push_notification(db, user_id: str, title: str, body: str, data: Dict = None):
    """Send push notification to a specific user with retry policy."""
    kind = (data or {}).get("type") or "no type"
    token_record = db.device_tokens.find_one({"userId": user_id})
    if not token_record:
        log_push(f"📭 Push not sent ({kind}) to {user_id}: no device token registered")
        return {"success": False, "message": "User has no registered device"}
    
    token = token_record["token"]
    environment = token_record.get("environment", "production")
    what = f"({kind}) to {user_id}, token {token_tail(token)}"
    
    # Build payload — protect aps from being overwritten
    payload = {
        "aps": {
            "alert": {
                "title": title,
                "body": body
            },
            "sound": "default",
            "badge": 1
        }
    }
    
    if data:
        for key, value in data.items():
            if key != "aps":  # Never allow overwriting aps
                payload[key] = value
                
    # Payload Size Enforcement (4KB)
    payload_bytes = json.dumps(payload).encode('utf-8')
    if len(payload_bytes) > 4096:
        # Safely truncate respecting UTF-8 multi-byte boundaries
        excess = len(payload_bytes) - 4000  # 96-byte safety margin
        current_body = payload["aps"]["alert"]["body"]
        encoded_body = current_body.encode('utf-8')
        truncated = encoded_body[:max(0, len(encoded_body) - excess)].decode('utf-8', errors='ignore')
        payload["aps"]["alert"]["body"] = truncated + "..."
    
    # Generate JWT (cached)
    try:
        jwt_token = _generate_jwt_token()
    except (FileNotFoundError, ValueError) as e:
        log_push(f"❌ Push not sent {what}: APNs JWT generation failed: {e}")
        return {"success": False, "error": str(e)}
    
    # Headers with proper expiration and priority
    headers = {
        "authorization": f"bearer {jwt_token}",
        "apns-topic": BUNDLE_ID,
        "apns-push-type": "alert",
        "apns-priority": "10",
        "apns-expiration": str(int(time.time()) + 86400),  # 24-hour TTL
    }
    
    # Explicit Environment Routing
    apns_host = "https://api.sandbox.push.apple.com" if environment == "sandbox" else "https://api.push.apple.com"
    url = f"{apns_host}/3/device/{token}"
    
    # Retry policy: 3 attempts with exponential backoff
    max_retries = 3
    
    for attempt in range(max_retries):
        try:
            client = await _get_apns_client()
            response = await client.post(url, json=payload, headers=headers)
            
            if response.status_code == 200:
                log_push(f"✅ Push sent {what} via {apns_host}")
                return {"success": True, "apns_id": response.headers.get("apns-id")}
            
            # Handle specific error codes
            if response.status_code == 410:
                # Token no longer valid (Unregistered / ExpiredToken) — remove it
                remove_dead_token(db, user_id, token)
                log_push(f"🗑️ Push failed {what} (410): expired token removed")
                return {"success": False, "error": "DeviceTokenExpired"}
            
            if response.status_code == 400:
                error_body = response.text
                reason = apns_reason(error_body)
                if reason in DEAD_TOKEN_REASONS:
                    removed = remove_dead_token(db, user_id, token)
                    log_push(f"🗑️ Push failed {what} (400 - {reason}, {environment}): "
                             f"token {'removed' if removed else 'already replaced'}")
                    return {"success": False, "error": reason, "tokenRemoved": removed}
                log_push(f"❌ Push failed {what} (400 - BadRequest): {error_body}")
                return {"success": False, "error": error_body}
            
            if response.status_code == 403:
                # Auth issue — JWT invalid, don't retry (will fail again)
                # Invalidate JWT cache so next call regenerates
                global _cached_jwt, _cached_jwt_time
                _cached_jwt = None
                _cached_jwt_time = 0
                error_body = response.text
                log_push(f"❌ Push failed {what} (403 - Forbidden): {error_body}")
                return {"success": False, "error": error_body}
            
            if response.status_code in (429, 500, 503):
                # Retryable errors
                log_push(f"⚠️ Push attempt {attempt + 1}/{max_retries} failed {what} ({response.status_code}) via {apns_host}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(2 ** attempt)  # 1s, 2s, 4s
                    continue
                break # Exhausted retries
            
            # Other unexpected status
            log_push(f"❌ Push failed {what} ({response.status_code}): {response.text}")
            return {"success": False, "error": response.text}
            
        except (httpx.TransportError, httpx.ReadError) as e:
            log_push(f"⚠️ Push attempt {attempt + 1}/{max_retries} failed {what}: {type(e).__name__}")
            await _get_apns_client(force_new=True)  # Destroy dead socket
            if attempt < max_retries - 1:
                await asyncio.sleep(2 ** attempt)
                continue
            break
        except Exception as e:
            log_push(f"⚠️ Push attempt {attempt + 1}/{max_retries} failed {what} via {apns_host}: {type(e).__name__}")
            if attempt < max_retries - 1:
                await asyncio.sleep(2 ** attempt)
                continue
            break
            
    log_push(f"❌ Push not delivered {what}: every attempt failed")
    return {"success": False, "error": "Exhausted all retries for APNs push"}

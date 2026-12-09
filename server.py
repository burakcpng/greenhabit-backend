from fastapi import FastAPI, APIRouter, HTTPException, Query, Body, Header, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from datetime import datetime, date, timedelta
from typing import List, Optional
import os
import re
import uuid
import random
import bcrypt
from pymongo import MongoClient, DESCENDING
from bson import ObjectId
from db import get_db, sanitize_doc, sanitize_docs

# Import external data files

from utils.text_safety import ProfanityFilter # ✅ Apple Guideline 1.2 Compliance
from auth_system import AuthSystem, get_current_user, is_moderator # ✅ NEW Secure Auth
from rate_limiter import check_rate_limit, check_toggle_cooldown, check_ip_rate_limit  # ✅ Security: Rate Limiting

app = FastAPI(
    title="GreenHabit API",
    description="Sustainable habits tracking platform",
    version="2.1.0",
    docs_url="/docs",
    redoc_url="/redoc"
)

api = APIRouter(prefix="/api")

# SECURITY: Restrict CORS to legitimate origins only
# For mobile-only API, we can be very restrictive
ALLOWED_ORIGINS = os.getenv("CORS_ORIGINS", "").split(",")
# Filter empty strings that result from empty env var
ALLOWED_ORIGINS = [origin.strip() for origin in ALLOWED_ORIGINS if origin.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,  # Empty list = no browser access (mobile-only)
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-User-Id"],
)

# get_db, sanitize_doc, sanitize_docs are imported from db.py

# ======================== DATABASE UNAVAILABLE → 503 ========================
# Many endpoints end with `except Exception as e: raise HTTPException(500, ...)`.
# When the real cause is an unreachable database (DatabaseUnavailable from
# get_db, or a pymongo ConnectionFailure during a query), that 500 still carries
# the original error in its exception chain. These handlers turn such responses
# into one short 503 JSON body (no internal error text), with Retry-After.

from fastapi.exception_handlers import http_exception_handler as _default_http_exception_handler
from fastapi.responses import JSONResponse as _JSONResponse
from pymongo.errors import ConnectionFailure as _ConnectionFailure
from starlette.exceptions import HTTPException as _StarletteHTTPException
from db import DB_UNAVAILABLE_DETAIL, RETRY_AFTER_SECONDS, is_database_unavailable


def _db_unavailable_json(retry_after: Optional[str] = None) -> _JSONResponse:
    return _JSONResponse(
        status_code=503,
        content={"detail": DB_UNAVAILABLE_DETAIL},
        headers={"Retry-After": retry_after or str(RETRY_AFTER_SECONDS)},
    )


@app.exception_handler(_StarletteHTTPException)
async def _http_exception_with_db_check(request: Request, exc: _StarletteHTTPException):
    if exc.status_code >= 500 and is_database_unavailable(exc):
        retry_after = (getattr(exc, "headers", None) or {}).get("Retry-After")
        return _db_unavailable_json(retry_after)
    return await _default_http_exception_handler(request, exc)


@app.exception_handler(_ConnectionFailure)
async def _uncaught_db_connection_failure(request: Request, exc: _ConnectionFailure):
    # A pymongo connection error that no endpoint caught.
    return _db_unavailable_json()

def get_user_id(x_user_id: Optional[str] = Header(None)) -> str:
    """
    Get user ID from header
    ✅ FIX 4: Never generate ID on backend, always require from client
    """
    if not x_user_id or x_user_id.strip() == "":
        raise HTTPException(
            status_code=401,
            detail="User ID required. Please provide X-User-Id header."
        )
    return x_user_id.strip()

# ======================== MODELS ========================

class CreateTaskPayload(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    details: str = Field(..., max_length=1000)
    category: str
    date: Optional[str] = None
    evidenceImagePath: Optional[str] = None  # ✅ FIX: Photo proof persistence
    # No `creatorType` here: tasks created through this endpoint are always "user".
    # Only server-side code paths may store "system".
    # v2 step 1: no `sharedBy` here. A client-supplied creator id is never trusted
    # (it would also trigger pushes to that user); only server-side share accepts set it.
    time: Optional[str] = None  # v1.5: optional "HH:mm" (floating wall-clock)
    reminderOffsets: Optional[List[int]] = None  # v1.5: minutes before `time`, max 2, needs a time


class UpdateTaskPayload(BaseModel):
    isCompleted: Optional[bool] = None
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    details: Optional[str] = Field(None, max_length=1000)
    # Category is immutable after creation (tasks carry no points in v2)
    evidenceImagePath: Optional[str] = None  # ✅ FIX: Photo proof persistence
    completionLocalDate: Optional[str] = None  # ✅ Streak v2: "YYYY-MM-DD" in user's local TZ
    timezoneIdentifier: Optional[str] = None   # ✅ Streak v2: IANA TZ (e.g. "Europe/Istanbul")
    # v1.5 reschedule: only applied to uncompleted tasks. A value equal to the
    # stored one is a no-op, so clients that echo the current date are safe.
    date: Optional[str] = None                 # "YYYY-MM-DD"
    time: Optional[str] = None                 # "HH:mm"; explicit null clears the time
    # v1.5 reminders: minutes before `time`, max 2. Absent/null = unchanged,
    # [] = none. Clearing the time clears them too.
    reminderOffsets: Optional[List[int]] = None

# ✅ Streak v2: Batch offline completion sync payload
class CompletionSyncPayload(BaseModel):
    completions: List[dict]  # [{taskId, completionLocalDate, timezoneIdentifier, completedAt}]


# ======================== v1.5 HABIT MODELS ========================

class HabitRecurrencePayload(BaseModel):
    type: str                                  # "daily" | "weekdays" | "everyNDays"
    weekdays: Optional[List[int]] = None       # ISO-8601: 1 = Monday ... 7 = Sunday
    interval: Optional[int] = None             # everyNDays, anchored on startDate


class CreateHabitPayload(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    details: str = Field("", max_length=1000)
    category: str
    time: Optional[str] = None                 # "HH:mm" or null = all-day
    recurrence: HabitRecurrencePayload
    reminderOffsets: List[int] = Field(default_factory=list)  # minutes before `time`, max 2
    startDate: Optional[str] = None            # default: today in the user's timezone
    endDate: Optional[str] = None              # inclusive


class UpdateHabitPayload(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    details: Optional[str] = Field(None, max_length=1000)
    category: Optional[str] = None
    time: Optional[str] = None                 # explicit null = make all-day
    recurrence: Optional[HabitRecurrencePayload] = None
    reminderOffsets: Optional[List[int]] = None
    endDate: Optional[str] = None              # explicit null = no end date


class SkipHabitPayload(BaseModel):
    date: str                                  # "YYYY-MM-DD"

# ======================== ROOT ENDPOINTS ========================

@app.get("/")
async def root():
    return {
        "service": "GreenHabit API",
        "version": "2.1.0",
        "status": "running"
    }

@app.get("/healthz")
async def health_check():
    return {"ok": True}

# ======================== AUTH ROUTES (NEW) ========================

class LoginPayload(BaseModel):
    appleToken: str
    legacyUuid: Optional[str] = None # For syncing old data
    fullName: Optional[str] = None # From Apple (only on first login)

@api.post("/auth/login")
def login_with_apple(payload: LoginPayload):
    try:
        db = get_db()
        
        # 1. Verify Apple Token
        apple_user_id = AuthSystem.verify_apple_token(payload.appleToken)
        current_time = datetime.utcnow()
        
        # 2. Check if user exists
        user = db.users.find_one({"appleUserId": apple_user_id})
        
        if not user:
            # 3. New User or Migration
            
            # Check for legacy migration
            if payload.legacyUuid:
                # Try to find legacy user by UUID
                # Note: Legacy users don't have a 'users' collection entry typically, 
                # they just have tasks/stats with that userId.
                # But if we want to migrate, we need to associate that old ID with this new Apple ID.
                
                # Check if tasks exist for this legacy ID
                legacy_task_count = db.tasks.count_documents({"userId": payload.legacyUuid})
                
                if legacy_task_count > 0:
                    print(f"🔄 Migrating user {payload.legacyUuid} to Apple ID {apple_user_id}")
                    # MIGRATION STRATEGY:
                    # We will treat the 'apple_user_id' as the NEW canonical ID.
                    # We need to update all old documents to point to the new ID.
                    # This is heavy but safer than keeping the insecure UUID.
                    
                    # Update Tasks
                    db.tasks.update_many(
                        {"userId": payload.legacyUuid},
                        {"$set": {"userId": apple_user_id}}
                    )
                    
                    # Update Preferences
                    db.preferences.update_many(
                        {"userId": payload.legacyUuid},
                        {"$set": {"userId": apple_user_id}}
                    )
                    
                    # Update Achievements/Stats (if stored with ID)
                     # (Assuming simple aggregation, but if there are specific docs, update them too)
            
            # Create User Record
            new_user = {
                "userId": apple_user_id, # Our internal ID is now the Apple Sub 
                "appleUserId": apple_user_id,
                "email": None, # Apple might not provide it reliably every time
                "displayName": payload.fullName or "Eco Warrior",
                "createdAt": current_time,
                "lastLogin": current_time,
                "isVerified": True
            }
            db.users.insert_one(new_user)
            print(f"✅ Created new user: {apple_user_id}")
            
        else:
            # Update last login
            db.users.update_one(
                {"appleUserId": apple_user_id},
                {"$set": {"lastLogin": current_time}}
            )
            print(f"👋 Welcome back: {apple_user_id}")
            
        # 4. Issue Session Token
        session_token = AuthSystem.create_session_token(apple_user_id)
        
        return {
            "success": True,
            "token": session_token,
            "userId": apple_user_id,
            "isNewUser": user is None
        }

    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ Login failed: {e}")
        raise HTTPException(status_code=500, detail=f"Login processing failed: {str(e)}")

# ======================== GOOGLE LOGIN (ANDROID) ========================

class GoogleLoginPayload(BaseModel):
    googleToken: str
    fullName: Optional[str] = None  # Android may pass account.displayName

@api.post("/auth/google-login")
def login_with_google(payload: GoogleLoginPayload):
    """
    Android Google Sign-In. Separate from /auth/login so the Apple flow is
    untouched. Verifies the Google ID token, links by email to any existing
    account, otherwise creates a new user. Returns the same session response
    shape as the Apple/email flows.
    """
    try:
        db = get_db()
        current_time = datetime.utcnow()

        # 1. Verify the Google ID token (audience = GOOGLE_CLIENT_ID_WEB)
        gid = AuthSystem.verify_google_token(payload.googleToken)
        google_user_id = gid["sub"]
        email = gid["email"]
        display_name = payload.fullName or gid["name"] or "Eco Warrior"

        # 2. Already linked by googleUserId?
        user = db.users.find_one({"googleUserId": google_user_id})

        # 3. Else link to an existing account by email (Apple/email/any)
        if not user and email:
            existing = db.users.find_one({"email": email})
            if existing:
                db.users.update_one(
                    {"userId": existing["userId"]},
                    {"$set": {"googleUserId": google_user_id, "lastLogin": current_time}}
                )
                user = existing

        is_new_user = user is None

        if is_new_user:
            # 4. Brand-new user (mirrors the email-register document shape)
            user_id = str(uuid.uuid4())
            db.users.insert_one({
                "userId": user_id,
                "appleUserId": None,
                "googleUserId": google_user_id,
                "email": email,
                "displayName": display_name,
                "auth_type": "google",
                "createdAt": current_time,
                "lastLogin": current_time,
                "isVerified": True
            })
            db.user_profiles.update_one(
                {"userId": user_id},
                {"$setOnInsert": {
                    "userId": user_id,
                    "displayName": display_name,
                    "bio": "",
                    "createdAt": current_time
                }},
                upsert=True
            )
            print(f"✅ Created new Google user: {user_id}")
        else:
            user_id = user["userId"]
            db.users.update_one(
                {"userId": user_id},
                {"$set": {"lastLogin": current_time}}
            )
            print(f"👋 Google login: {user_id}")

        # 5. Issue session token (same shape as Apple/email login)
        session_token = AuthSystem.create_session_token(user_id)
        return {
            "success": True,
            "token": session_token,
            "userId": user_id,
            "isNewUser": is_new_user
        }

    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ Google login failed: {e}")
        raise HTTPException(status_code=500, detail=f"Login processing failed: {str(e)}")

# ======================== DEV LOGIN (SIMULATOR ONLY) ========================

class DevLoginPayload(BaseModel):
    userId: str = Field(..., min_length=1, max_length=100)
    displayName: Optional[str] = Field(None, max_length=50)


def _is_production() -> bool:
    """
    True when the server runs in production. Two independent signals; either one is enough:
      - RENDER: set automatically by Render on every service, so the hosted backend
        counts as production even if nobody configures anything.
      - ENVIRONMENT=production (any case): an explicit switch for any other host.
    """
    if os.getenv("RENDER"):
        return True
    return os.getenv("ENVIRONMENT", "").strip().lower() == "production"


def _dev_login_enabled() -> bool:
    """Dev login needs DEV_MODE to be exactly "1" AND a non-production environment."""
    return os.getenv("DEV_MODE") == "1" and not _is_production()


# Hidden from /docs and /openapi.json, and registered for every method so that,
# when disabled, it answers exactly like a path that does not exist (404 for any
# method, never a 405 that would reveal the route).
_ALL_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


@api.api_route("/auth/dev-login", methods=_ALL_METHODS, include_in_schema=False)
async def dev_login(request: Request):
    """
    Simulator-only login bypass. Skips Apple token verification.

    SECURITY:
      - Enabled only with DEV_MODE == "1" outside production (see _dev_login_enabled).
        Otherwise every request gets 404, before the body is even read, so a
        missing or malformed body can't reveal the route through a 422.
      - Only dev accounts: creates or logs into users marked isDevAccount=True /
        auth_type="dev". A userId that belongs to any other account (Apple, Google,
        email, or a profile without a dev marker) is refused.
    """
    if not _dev_login_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    if request.method != "POST":
        raise HTTPException(status_code=405, detail="Method Not Allowed")

    try:
        payload = DevLoginPayload(**(await request.json()))
    except Exception:
        raise HTTPException(status_code=422, detail="Body must be JSON with userId (1-100 chars)")

    try:
        db = get_db()
        dev_user_id = payload.userId
        current_time = datetime.utcnow()

        user = db.users.find_one({"userId": dev_user_id})
        if user is not None and user.get("isDevAccount") is not True:
            raise HTTPException(status_code=403, detail="This userId belongs to a real account")
        if user is None and db.user_profiles.find_one({"userId": dev_user_id}) is not None:
            # A profile without a users record is never a dev account: don't adopt it.
            raise HTTPException(status_code=403, detail="This userId belongs to a real account")

        if user is None:
            db.users.insert_one({
                "userId": dev_user_id,
                "appleUserId": None,
                "auth_type": "dev",
                "isDevAccount": True,          # the marker every dev login checks
                "displayName": payload.displayName or f"Test {dev_user_id}",
                "createdAt": current_time,
                "lastLogin": current_time,
                "isVerified": True
            })
            print(f"🧪 Dev: Created dev account '{dev_user_id}'")
        else:
            db.users.update_one(
                {"userId": dev_user_id, "isDevAccount": True},
                {"$set": {"lastLogin": current_time}}
            )
            print(f"🧪 Dev: Welcome back '{dev_user_id}'")

        # Ensure user_profiles entry exists (for display in follower/following lists)
        db.user_profiles.update_one(
            {"userId": dev_user_id},
            {"$setOnInsert": {
                "userId": dev_user_id,
                "displayName": payload.displayName or f"Test {dev_user_id}",
                "bio": "",
                "isDevAccount": True,
                "createdAt": current_time
            }},
            upsert=True
        )

        # Issue session token (same as real login)
        session_token = AuthSystem.create_session_token(dev_user_id)

        return {
            "success": True,
            "token": session_token,
            "userId": dev_user_id,
            "isNewUser": user is None
        }

    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ Dev login failed: {e}")
        raise HTTPException(status_code=500, detail="Dev login failed")

# ======================== EMAIL AUTH ========================

_EMAIL_RE = re.compile(r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$')
# Pre-computed hash so non-existent-user login takes same time as a real bcrypt verify.
_DUMMY_HASH = bcrypt.hashpw(b"greenhabit_dummy_placeholder_v1", bcrypt.gensalt(rounds=10))


def _sanitize(value: str) -> str:
    """Strip $ characters to prevent MongoDB operator injection."""
    return re.sub(r'\$', '', value)


class EmailRegisterPayload(BaseModel):
    email: str = Field(..., max_length=254)
    password: str = Field(..., min_length=8, max_length=128)
    username: str = Field(..., min_length=1, max_length=50)


class EmailLoginPayload(BaseModel):
    email: str = Field(..., max_length=254)
    password: str = Field(..., max_length=128)


@api.post("/auth/email-register", status_code=201)
def email_register(payload: EmailRegisterPayload, request: Request):
    ip = (request.client.host if request.client else "unknown")
    check_ip_rate_limit(ip, "auth_register")

    email = _sanitize(payload.email.lower().strip())
    username = _sanitize(payload.username.strip())

    if not _EMAIL_RE.match(email):
        raise HTTPException(status_code=422, detail="Invalid email format")

    db = get_db()

    if db.users.find_one({"email": email}):
        raise HTTPException(status_code=409, detail="An account with this email already exists")
    if db.users.find_one({"username": username}):
        raise HTTPException(status_code=409, detail="This username is already taken")

    password_hash = bcrypt.hashpw(payload.password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("utf-8")
    user_id = str(uuid.uuid4())
    current_time = datetime.utcnow()

    db.users.insert_one({
        "userId": user_id,
        "appleUserId": None,
        "email": email,
        "username": username,
        "displayName": username,
        "passwordHash": password_hash,
        "auth_type": "email",
        "createdAt": current_time,
        "lastLogin": current_time,
        "isVerified": False
    })

    db.user_profiles.update_one(
        {"userId": user_id},
        {"$setOnInsert": {
            "userId": user_id,
            "displayName": username,
            "bio": "",
            "createdAt": current_time
        }},
        upsert=True
    )

    session_token = AuthSystem.create_session_token(user_id)
    return {"success": True, "token": session_token, "userId": user_id, "isNewUser": True}


@api.post("/auth/email-login")
def email_login(payload: EmailLoginPayload, request: Request):
    ip = (request.client.host if request.client else "unknown")
    check_ip_rate_limit(ip, "auth_login")

    email = _sanitize(payload.email.lower().strip())
    db = get_db()
    user = db.users.find_one({"email": email, "auth_type": "email"})

    _GENERIC_401 = "Invalid email or password"

    if not user:
        # Constant-time rejection: run a real bcrypt verify so timing doesn't reveal existence
        bcrypt.checkpw(payload.password.encode("utf-8"), _DUMMY_HASH)
        raise HTTPException(status_code=401, detail=_GENERIC_401)

    stored_hash = user.get("passwordHash", "").encode("utf-8")
    if not bcrypt.checkpw(payload.password.encode("utf-8"), stored_hash):
        raise HTTPException(status_code=401, detail=_GENERIC_401)

    db.users.update_one({"userId": user["userId"]}, {"$set": {"lastLogin": datetime.utcnow()}})
    session_token = AuthSystem.create_session_token(user["userId"])
    return {"success": True, "token": session_token, "userId": user["userId"], "isNewUser": False}


# ======================== TASK ROUTES ========================

@api.get("/tasks")
def get_tasks(
    date: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    completed: Optional[bool] = Query(None),
    limit: int = Query(100, ge=1, le=500),
    tz: Optional[str] = Query(None),  # v1.5: IANA timezone; enables habit materialization
    user_id: str = Depends(get_current_user) # ✅ Secure Dependency
):
    try:
        db = get_db()
        # user_id is now provided by Depends

        # v1.5 habits: only when the client sends a valid tz AND a date.
        #   date <= today (user TZ) → materialize due habits as real task rows
        #   date  > today           → virtual occurrences appended below (no DB write)
        # Without tz (old clients) nothing here runs and behaviour is unchanged.
        virtual_tasks = []
        if date and tz:
            try:
                from habit_system import resolve_tz, sync_day
                valid_tz = resolve_tz(tz)
                if valid_tz:
                    virtual_tasks = sync_day(db, user_id, date, valid_tz)
            except Exception as habit_err:
                # Never let the habit layer break the task list
                print(f"⚠️ Habit sync failed (non-blocking): {habit_err}")
                virtual_tasks = []

        query = {"userId": user_id}
        if date:
            query["date"] = date
        if category:
            query["category"] = category
        if completed is not None:
            query["isCompleted"] = completed
        
        tasks = list(db.tasks.find(query).sort("createdAt", DESCENDING).limit(limit))
        
        # ✅ Enrich shared tasks with creator info
        shared_by_ids = set(t.get("sharedBy") for t in tasks if t.get("sharedBy"))
        creator_names = {}
        
        if shared_by_ids:
            # Batch lookup creator profiles
            profiles = db.user_profiles.find({"userId": {"$in": list(shared_by_ids)}})
            for profile in profiles:
                creator_names[profile["userId"]] = profile.get("displayName", "GreenHabit User")
        
        # Add creatorId, creatorName, and creatorType to tasks
        for task in tasks:
            # Get stored creatorType, default to "user" for backward compatibility
            creator_type = task.get("creatorType", "user")
            shared_by = task.get("sharedBy")
            
            if creator_type == "system":
                # ✅ System-generated task (AI): Display as "Green Habit"
                task["creatorType"] = "system"
                task["creatorId"] = None
                task["creatorName"] = "Green Habit"
            elif shared_by:
                # ✅ Shared task: Display original creator
                task["creatorType"] = "user"
                task["creatorId"] = shared_by
                task["creatorName"] = creator_names.get(shared_by, "GreenHabit User")
            else:
                # ✅ User's own task: No external creator
                task["creatorType"] = "user"
                task["creatorId"] = None
                task["creatorName"] = None

        # v1.5: future-date virtual habit occurrences (never completed, never stored)
        if virtual_tasks and completed is not True:
            if category:
                virtual_tasks = [v for v in virtual_tasks if v.get("category") == category]
            tasks.extend(virtual_tasks)

        return sanitize_docs(tasks)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch tasks: {str(e)}")

# v2: tasks, habits, every share type and challenges use the same 8 categories.
from challenge_system import (
    CATEGORY_KEYS as _CHALLENGE_CATEGORY_KEYS,
    CHALLENGE_CATEGORIES as _CHALLENGE_CATEGORIES,
)
_ALLOWED_TASK_CATEGORIES = set(_CHALLENGE_CATEGORY_KEYS)


def _validate_task_category(category: Optional[str]):
    """Category whitelist shared by tasks, habits and every kind of share (422 otherwise)."""
    if category is not None and category not in _ALLOWED_TASK_CATEGORIES:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid category '{category}'. "
                   f"Allowed: {sorted(_ALLOWED_TASK_CATEGORIES)}"
        )


@api.post("/tasks", status_code=201)
def create_task(
    payload: CreateTaskPayload,
    tz: Optional[str] = Query(None),  # v1.5: IANA timezone for the default date
    user_id: str = Depends(get_current_user)
):
    try:
        # ✅ SECURITY: Rate limit task creation (20/hour)
        check_rate_limit(user_id, "task_create")

        # ✅ Apple Guideline 1.2: Profanity filter on UGC fields
        # ValueError from validate_content is a user content error (422), not a server error.
        try:
            ProfanityFilter.validate_content(payload.title, "Task Title")
            if payload.details:
                ProfanityFilter.validate_content(payload.details, "Task Details")
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

        # ✅ Category whitelist — reject unknown/arbitrary strings
        _validate_task_category(payload.category)

        # v1.5: optional time of day and reminders (same rules as habits)
        reminder_offsets = []
        if payload.time is not None or payload.reminderOffsets:
            from habit_system import validate_time, normalize_reminder_offsets, HabitError
            try:
                validate_time(payload.time)
                reminder_offsets = normalize_reminder_offsets(payload.reminderOffsets, payload.time)
            except HabitError as e:
                raise HTTPException(status_code=e.status_code, detail=e.detail)

        # v1.5 TZ fix: when the client omits the date, "today" is the USER's
        # today (same rule as streak_system.user_today), not the server's.
        # Without a valid tz the legacy server-date fallback is kept.
        task_date = payload.date
        if not task_date:
            from habit_system import resolve_tz
            from streak_system import user_today
            valid_tz = resolve_tz(tz)
            task_date = (user_today(valid_tz) if valid_tz else date.today()).isoformat()
        # user_id provided by Depends

        task_id = str(uuid.uuid4())

        task_dict = {
            "id": task_id,
            "userId": user_id,
            "title": payload.title,
            "details": payload.details,
            "category": payload.category,
            "date": task_date,
            "evidenceImagePath": payload.evidenceImagePath,  # ✅ FIX: Save photo proof path
            "creatorType": "user",  # never taken from the client
            "sharedBy": None,  # v2 step 1: never taken from the client
            "isCompleted": False,
            "completedAt": None,
            "createdAt": datetime.utcnow(),
            "updatedAt": datetime.utcnow()
        }
        if payload.time is not None:
            task_dict["time"] = payload.time  # v1.5 (key absent for untimed tasks)
        if reminder_offsets:
            task_dict["reminderOffsets"] = reminder_offsets  # v1.5 (key absent without reminders)

        db = get_db()
        result = db.tasks.insert_one(task_dict)
        
        return {
            "success": True,
            "taskId": task_id,
            "message": "Task created successfully"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create task: {str(e)}")

def _reschedule_virtual_task(db, user_id: str, habit_id: str, occurrence_date: str, raw_update: dict):
    """
    v1.5: PATCH on a virtual (future, not yet materialized) habit occurrence.
    Only a reschedule is possible: it creates a detached one-off task on the
    new date/time and adds the original date to the habit's skippedDates.
    """
    from habit_system import reschedule_virtual_occurrence, HabitError

    if raw_update.get("isCompleted") is not None:
        raise HTTPException(status_code=400, detail="Future habit occurrences can't be completed yet")

    time_sent = "time" in raw_update
    if raw_update.get("date") is None and not time_sent:
        raise HTTPException(
            status_code=400,
            detail="Future habit occurrences can only be rescheduled or skipped"
        )

    # Creates a real task, so it shares the task-creation budget (20/hour)
    check_rate_limit(user_id, "task_create")

    try:
        new_task = reschedule_virtual_occurrence(
            db, user_id, habit_id, occurrence_date,
            raw_update.get("date"), time_sent, raw_update.get("time"),
            raw_update.get("reminderOffsets")
        )
    except HabitError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)

    return {
        "success": True,
        "message": "Occurrence rescheduled",
        "modified": True,
        "detached": True,
        "taskId": new_task["id"],
        "originHabitId": habit_id
    }


@api.patch("/tasks/{task_id}")
def update_task(
    task_id: str,
    payload: UpdateTaskPayload,
    user_id: str = Depends(get_current_user) # ✅ Secure Dependency
):
    try:
        db = get_db()
        # user_id is now provided by Depends
        raw_update = payload.dict(exclude_unset=True)

        task = db.tasks.find_one({"id": task_id, "userId": user_id})

        if not task:
            try:
                object_id = ObjectId(task_id)
                task = db.tasks.find_one({"_id": object_id, "userId": user_id})
            except:
                pass

        # v1.5: "habit_{habitId}_{YYYY-MM-DD}" addresses a virtual occurrence
        if not task:
            from habit_system import parse_virtual_id
            virtual_ref = parse_virtual_id(task_id)
            if virtual_ref:
                habit_id, occurrence_date = virtual_ref
                task = db.tasks.find_one(
                    {"userId": user_id, "habitId": habit_id, "date": occurrence_date}
                )
                if task:
                    # Materialized in the meantime: treat as the real task
                    task_id = task["id"]
                else:
                    return _reschedule_virtual_task(db, user_id, habit_id, occurrence_date, raw_update)

        if not task:
            raise HTTPException(status_code=404, detail="Task not found")

        update_data = {k: v for k, v in raw_update.items() if v is not None}

        # v1.5 reschedule: date/time may change on UNCOMPLETED tasks only.
        # A value equal to the stored one is ignored (old clients may echo it).
        detach_habit_id = None
        new_date = update_data.pop("date", None)
        update_data.pop("time", None)
        time_sent = "time" in raw_update
        new_time = raw_update.get("time")
        date_changed = new_date is not None and new_date != task.get("date")
        time_changed = time_sent and new_time != task.get("time")

        # v1.5 reminders. They need a time, so the rule is checked against the
        # time the task will have after this request.
        sent_offsets = update_data.pop("reminderOffsets", None)
        stored_offsets = task.get("reminderOffsets") or []
        result_time = new_time if time_changed else task.get("time")
        is_habit_instance = isinstance(task.get("habitId"), str)
        will_detach = is_habit_instance and (date_changed or time_changed)

        if sent_offsets is not None:
            from habit_system import normalize_reminder_offsets, HabitError
            try:
                sent_offsets = normalize_reminder_offsets(sent_offsets, result_time)
            except HabitError as e:
                raise HTTPException(status_code=e.status_code, detail=e.detail)
            if sent_offsets != stored_offsets or will_detach:
                if is_habit_instance and not will_detach:
                    # One source of truth: a habit's occurrences follow the habit.
                    raise HTTPException(
                        status_code=400,
                        detail="Reminders of a habit task are set on the habit"
                    )
                update_data["reminderOffsets"] = sent_offsets
        elif will_detach:
            # The detached one-off keeps the habit's reminders (none without a time)
            from habit_system import inherited_reminder_offsets
            source_habit = db.habits.find_one({"id": task["habitId"], "userId": user_id})
            update_data["reminderOffsets"] = inherited_reminder_offsets(
                source_habit or {"reminderOffsets": stored_offsets},
                result_time
            )
        elif time_changed and result_time is None and stored_offsets:
            update_data["reminderOffsets"] = []

        if date_changed or time_changed:
            if task.get("isCompleted", False):
                raise HTTPException(status_code=400, detail="Completed tasks cannot be rescheduled")

            from habit_system import parse_date, validate_time, HabitError
            try:
                if date_changed:
                    parse_date(new_date)
                    update_data["date"] = new_date
                if time_changed:
                    validate_time(new_time)
                    update_data["time"] = new_time  # None clears the time
            except HabitError as e:
                raise HTTPException(status_code=e.status_code, detail=e.detail)

            # A rescheduled habit instance is DETACHED: it becomes a one-off
            # (habitId removed, originHabitId kept) and the original date is
            # skipped so the habit does not re-materialize it.
            if isinstance(task.get("habitId"), str):
                detach_habit_id = task["habitId"]
                update_data["originHabitId"] = detach_habit_id

        if not update_data:
            raise HTTPException(status_code=400, detail="No fields to update")
        
        # ✅ SECURITY: Check if this is a completion toggle
        is_toggling_completion = "isCompleted" in update_data
        
        if is_toggling_completion:
            # Rate limit task completions (30/min)
            check_rate_limit(user_id, "task_complete")
            
            # Cooldown: Prevent rapid toggling of the same task (5 second minimum)
            last_updated = task.get("updatedAt")
            if last_updated:
                check_toggle_cooldown(user_id, task_id, last_updated)
        
        # ✅ COMPLETION FINALITY — prevent complete → uncomplete → complete re-award cycling
        if is_toggling_completion and not update_data["isCompleted"]:
            if task.get("completedAt") is not None:
                update_data["wasReversed"] = True
                update_data["completedAt"] = None
        
        update_data["updatedAt"] = datetime.utcnow()

        # v1.5: single update document for every write below. `update_data` is
        # referenced, not copied, so fields added later (completedAt) are included.
        update_ops = {"$set": update_data}
        if detach_habit_id:
            update_ops["$unset"] = {"habitId": ""}
            # Skip the original date BEFORE detaching: if the write below fails,
            # the instance row is still there and nothing is duplicated.
            from habit_system import add_skipped_dates
            add_skipped_dates(db, user_id, detach_habit_id, [task.get("date")])

        # Check if task is being completed (not already completed AND not previously reversed)
        is_completing_task = (
            is_toggling_completion
            and update_data["isCompleted"]
            and not task.get("isCompleted", False)
            and not task.get("wasReversed", False)  # Block re-award on reversed tasks
        )
        
        # ✅ SECURITY: Atomic completion guard - prevents double completion race condition
        if is_completing_task:
            update_data["completedAt"] = datetime.utcnow()
            
            # Atomic update: only update if still not completed
            if "id" in task:
                result = db.tasks.update_one(
                    {"id": task_id, "userId": user_id, "isCompleted": False},
                    update_ops
                )
            else:
                result = db.tasks.update_one(
                    {"_id": task["_id"], "userId": user_id, "isCompleted": False},
                    update_ops
                )
            
            # If no document matched, task was already completed
            if result.matched_count == 0:
                return {
                    "success": True,
                    "message": "Task was already completed",
                    "alreadyCompleted": True,
                    "modified": False
                }
        else:
            # Non-completion update (or uncompleting)
            if "id" in task:
                result = db.tasks.update_one(
                    {"id": task_id, "userId": user_id},
                    update_ops
                )
            else:
                result = db.tasks.update_one(
                    {"_id": task["_id"], "userId": user_id},
                    update_ops
                )
        
        # Build response
        response = {
            "success": True,
            "message": "Task updated successfully",
            "modified": result.modified_count > 0
        }
        if detach_habit_id:
            response["detached"] = True
            response["originHabitId"] = detach_habit_id

        # If completing task: streak day and achievements (v2: tasks and habits give no points)
        if is_completing_task and result.modified_count > 0:
            from streak_system import record_completion, InvalidCompletionError, safe_streak_fallback
            from rewards_system import check_new_achievements
            
            # ✅ Streak v3: Record completion with timezone safety
            local_date = payload.completionLocalDate or task.get("date", date.today().isoformat())
            tz_id = payload.timezoneIdentifier or "UTC"
            
            try:
                streak_info = record_completion(db, user_id, local_date, tz_id, source="online")
            except InvalidCompletionError as e:
                print(f"⚠️ Streak validation warning (non-blocking): {e}")
                # ✅ v3 FIX: Return STORED streak, never hardcode 0
                streak_info = safe_streak_fallback(db, user_id)
            
            # Check for new achievements (streak-based ones can unlock from tasks too)
            new_achievements = check_new_achievements(db, user_id, streak_info.get("currentStreak", 0), tz_id)

            response["newAchievements"] = new_achievements
            response["streakInfo"] = streak_info
            response["celebration"] = True  # Frontend trigger
            
            # ✅ ULTRATHINK: Add Missing Push Notifications (Apple Guideline Compliance & UX)
            try:
                from notification_system import send_push_notification
                import asyncio
                
                # Get current user's name for notifications
                user_profile = db.user_profiles.find_one({"userId": user_id})
                user_name = user_profile.get("displayName", "Someone") if user_profile else "Someone"
                
                # 1. SERIES NOTIFICATION: Trigger if they hit a milestone
                current_streak = streak_info.get("currentStreak", 0)
                milestones = [3, 7, 30]
                if current_streak in milestones:
                    asyncio.create_task(send_push_notification(
                        db,
                        user_id,
                        "Streak Milestone! 🔥",
                        f"Awesome! You've reached a {current_streak}-day eco streak!"
                    ))
                
                # 2. TASK SUBMISSION NOTIFICATION: Trigger if task was shared by a team member
                shared_by_id = task.get("sharedBy")
                if shared_by_id and shared_by_id != user_id:
                    task_title = task.get("title", "a shared task")
                    asyncio.create_task(send_push_notification(
                        db,
                        shared_by_id,
                        "Task Completed! ✅",
                        f"{user_name} just completed '{task_title}'!"
                    ))
            except Exception as push_err:
                print(f"⚠️ Failed to queue push notification: {push_err}")
        
        return response
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update task: {str(e)}")


# ✅ ULTRATHINK FIX: Bulk-delete MUST be defined BEFORE /{task_id} to prevent route shadowing
# FastAPI matches routes in definition order - "bulk-delete" would be matched as task_id otherwise

# Payload class moved here (must be defined before use)
class BulkDeletePayload(BaseModel):
    taskIds: List[str]

@api.delete("/tasks/bulk-delete")

def bulk_delete_tasks_endpoint(
    payload: BulkDeletePayload,
    user_id: str = Depends(get_current_user)
):
    """Delete multiple tasks after export confirmation"""
    try:
        db = get_db()
        
        if not payload.taskIds:
            raise HTTPException(status_code=400, detail="No task IDs provided")
        
        from social_system import bulk_delete_tasks

        # v1.5: deleted habit instances must not be re-materialized on the next fetch
        from habit_system import register_deleted_instances
        register_deleted_instances(db, user_id, payload.taskIds)

        result = bulk_delete_tasks(db, user_id, payload.taskIds)
        
        # ✅ ULTRATHINK: Never return 404 for bulk operations
        # Always return 200 with success/failure info in response body
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete tasks: {str(e)}")

@api.delete("/tasks/{task_id}")
def delete_task(
    task_id: str,
    user_id: str = Depends(get_current_user) # ✅ Secure Dependency
):
    try:
        db = get_db()
        # user_id is now provided by Depends

        # v1.5: deleting a habit instance skips that date for the habit, so the
        # occurrence is not re-materialized on the next fetch.
        from habit_system import register_deleted_instances
        register_deleted_instances(db, user_id, [task_id])

        result = db.tasks.delete_one({"id": task_id, "userId": user_id})
        
        if result.deleted_count == 0:
            try:
                object_id = ObjectId(task_id)
                result = db.tasks.delete_one({"_id": object_id, "userId": user_id})
            except:
                pass
        
        if result.deleted_count == 0:
            raise HTTPException(status_code=404, detail="Task not found")
            
        return {
            "success": True,
            "message": "Task deleted successfully"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete task: {str(e)}")

# ======================== v1.5 HABIT ROUTES ========================
# A habit is a recurring definition. Its occurrences reach clients through
# GET /tasks: real task rows for dates <= today, virtual items for future dates.
# All endpoints take an optional `tz` (IANA) query param for "today".

def _validate_habit_content(title: Optional[str], details: Optional[str], category: Optional[str]):
    """Same content rules as POST /tasks: profanity filter + category whitelist."""
    try:
        if title:
            ProfanityFilter.validate_content(title, "Habit Title")
        if details:
            ProfanityFilter.validate_content(details, "Habit Details")
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    _validate_task_category(category)


@api.get("/habits")
def get_habits(user_id: str = Depends(get_current_user)):
    """List the user's active habits (newest first)."""
    try:
        db = get_db()
        from habit_system import list_habits
        return sanitize_docs(list_habits(db, user_id))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch habits: {str(e)}")


@api.post("/habits", status_code=201)
def create_habit_endpoint(
    payload: CreateHabitPayload,
    tz: Optional[str] = Query(None),
    user_id: str = Depends(get_current_user)
):
    """Create a recurring habit. Max 30 active habits per user."""
    try:
        from habit_system import create_habit, HabitError

        check_rate_limit(user_id, "habit_create")
        _validate_habit_content(payload.title, payload.details, payload.category)

        db = get_db()
        try:
            habit = create_habit(db, user_id, payload.dict(), tz)
        except HabitError as e:
            raise HTTPException(status_code=e.status_code, detail=e.detail)

        return {
            "success": True,
            "habitId": habit["id"],
            "message": "Habit created successfully",
            "habit": sanitize_doc(habit)
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create habit: {str(e)}")


@api.patch("/habits/{habit_id}")
def update_habit_endpoint(
    habit_id: str,
    payload: UpdateHabitPayload,
    tz: Optional[str] = Query(None),
    user_id: str = Depends(get_current_user)
):
    """
    Edit a habit ("this and future"). Completed history is untouched; today's
    uncompleted instance is removed so it re-materializes from the new definition.
    A recurrence change resets startDate to the user's today.
    """
    try:
        from habit_system import update_habit, HabitError

        changes = payload.dict(exclude_unset=True)
        _validate_habit_content(changes.get("title"), changes.get("details"), changes.get("category"))

        db = get_db()
        try:
            habit, removed = update_habit(db, user_id, habit_id, changes, tz)
        except HabitError as e:
            raise HTTPException(status_code=e.status_code, detail=e.detail)

        return {
            "success": True,
            "message": "Habit updated successfully",
            "habit": sanitize_doc(habit),
            "removedInstances": removed
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update habit: {str(e)}")


@api.delete("/habits/{habit_id}")
def delete_habit_endpoint(
    habit_id: str,
    tz: Optional[str] = Query(None),
    user_id: str = Depends(get_current_user)
):
    """Soft-delete a habit (active=false). Completed history stays."""
    try:
        from habit_system import soft_delete_habit, HabitError

        db = get_db()
        try:
            removed = soft_delete_habit(db, user_id, habit_id, tz)
        except HabitError as e:
            raise HTTPException(status_code=e.status_code, detail=e.detail)

        return {
            "success": True,
            "message": "Habit deleted successfully",
            "removedInstances": removed
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete habit: {str(e)}")


@api.post("/habits/{habit_id}/skip")
def skip_habit_occurrence_endpoint(
    habit_id: str,
    payload: SkipHabitPayload,
    user_id: str = Depends(get_current_user)
):
    """Skip a single occurrence: that date is never materialized for this habit."""
    try:
        from habit_system import skip_occurrence, HabitError

        db = get_db()
        try:
            habit, removed_instance = skip_occurrence(db, user_id, habit_id, payload.date)
        except HabitError as e:
            raise HTTPException(status_code=e.status_code, detail=e.detail)

        return {
            "success": True,
            "message": "Occurrence skipped",
            "habitId": habit_id,
            "date": payload.date,
            "removedInstance": removed_instance,
            "skippedDates": habit.get("skippedDates", [])
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to skip occurrence: {str(e)}")

# v2: /stats/weekly and /stats/monthly were removed; profiles show challenge points instead.

# ======================== PREFERENCES ROUTES ========================

@api.get("/preferences")
async def get_preferences(user_id: str = Depends(get_current_user)):
    try:
        db = get_db()
        # user_id provided by Depends
        prefs = db.preferences.find_one({"userId": user_id})
        
        if not prefs:
            prefs = {
                "userId": user_id,
                "country": "EU",
                "interests": [key for key, _ in _CHALLENGE_CATEGORIES],
                "language": "en"
            }
            db.preferences.insert_one(prefs)
            prefs = db.preferences.find_one({"userId": user_id})
        
        return sanitize_doc(prefs)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch preferences: {str(e)}")

@api.put("/preferences")
async def update_preferences(
    country: Optional[str] = Body(None),
    interests: Optional[List[str]] = Body(None),
    language: Optional[str] = Body(None),
    user_id: str = Depends(get_current_user) # ✅ Secure Dependency
):
    try:
        db = get_db()
        # user_id is now provided by Depends

        
        update_data = {}
        if country:
            update_data["country"] = country
        if interests:
            # v2: interests are challenge categories
            unknown = [i for i in interests if i not in _ALLOWED_TASK_CATEGORIES]
            if unknown:
                raise HTTPException(status_code=422, detail=f"Unknown interests {unknown}. "
                                                            f"Allowed: {sorted(_ALLOWED_TASK_CATEGORIES)}")
            update_data["interests"] = list(dict.fromkeys(interests))
        if language:
            update_data["language"] = language
        
        if not update_data:
            raise HTTPException(status_code=400, detail="No fields to update")
        
        db.preferences.update_one(
            {"userId": user_id},
            {"$set": update_data},
            upsert=True
        )
        
        prefs = db.preferences.find_one({"userId": user_id})
        return sanitize_doc(prefs)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update preferences: {str(e)}")

# v2: /ai/generate-tasks was replaced by GET /api/challenges/suggestions (challenge_routes.py).

# ======================== LIFECYCLE HANDLERS ========================

@app.on_event("startup")
def startup_event():
    """Initialize resources on startup"""
    print("🚀 GreenHabit API starting up...")
    # Trigger DB connection
    try:
        db = get_db()
        print("✅ Database connected successfully")
        
        # Create social indexes
        from social_system import ensure_social_indexes
        ensure_social_indexes(db)
        
        # Create team indexes
        from team_system import ensure_team_indexes
        ensure_team_indexes(db)
        
        # ✅ Streak v2: Create streak indexes
        from streak_system import ensure_streak_indexes
        ensure_streak_indexes(db)
        
        # ✅ Block system: Create block indexes
        from block_system import ensure_block_indexes
        ensure_block_indexes(db)

        # v1.5 Habits: indexes incl. the partial unique (userId, habitId, date).
        # Isolated so a failure here cannot skip the remaining startup steps.
        try:
            from habit_system import ensure_habit_indexes
            ensure_habit_indexes(db)
        except Exception as habit_idx_err:
            print(f"❌ Habit index creation failed: {habit_idx_err}")

        # v2 challenges: catalog, instances and points ledger indexes.
        # Isolated like the habit indexes.
        try:
            from challenge_system import ensure_challenge_indexes
            from points_ledger import ensure_ledger_indexes
            from suggestion_system import ensure_suggestion_indexes
            from challenge_social import ensure_social_indexes
            ensure_challenge_indexes(db)
            ensure_ledger_indexes(db)
            ensure_suggestion_indexes(db)
            ensure_social_indexes(db)
        except Exception as challenge_idx_err:
            print(f"❌ Challenge index creation failed: {challenge_idx_err}")

        # ✅ APNs: Validate push notification configuration
        from notification_system import validate_apns_config
        validate_apns_config()
    except Exception as e:
        print(f"❌ Database connection failed: {e}")

@app.on_event("shutdown")
def shutdown_event():
    """Cleanup resources on shutdown"""
    import db as _db_module
    if _db_module._mongo_client:
        _db_module._mongo_client.close()
        print("👋 MongoDB connection closed")
    print("👋 GreenHabit API shutting down...")

# ======================== NEW: USER PROFILE & ACHIEVEMENTS ========================

@api.get("/profile")
def get_profile(user_id: str = Depends(get_current_user)):
    """Get user profile with achievements and stats"""
    try:
        db = get_db()
        # user_id provided by Depends
        
        from rewards_system import get_user_profile
        
        profile = get_user_profile(db, user_id)
        
        # ✅ Streak v2: Read stored streak from user_profiles (O(1))
        profile["currentStreak"] = profile.get("currentStreak", 0)
        profile["longestStreak"] = profile.get("longestStreak", 0)

        # v2: points and level from the points ledger, completions from challenges
        from points_ledger import level_for, total_points
        from challenge_system import count_completed
        points = total_points(db, user_id)
        profile["totalPoints"] = points
        profile["level"] = level_for(points)
        profile["challengesCompleted"] = count_completed(db, user_id)
        profile.pop("tasksCompleted", None)
        profile.pop("totalTasksCompleted", None)

        return profile
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch profile: {str(e)}")

@api.get("/achievements")
def get_achievements(user_id: str = Depends(get_current_user)):
    """Get all achievements with unlock status"""
    try:
        db = get_db()
        # user_id provided by Depends
        
        from rewards_system import ACHIEVEMENTS, get_user_profile
        
        profile = get_user_profile(db, user_id)
        unlocked = set(profile.get("unlockedAchievements", []))
        
        achievements_list = []
        for achievement_id, achievement in ACHIEVEMENTS.items():
            achievements_list.append({
                **achievement,
                "unlocked": achievement_id in unlocked
            })
        
        return {
            "achievements": achievements_list,
            "totalUnlocked": len(unlocked),
            "totalAvailable": len(ACHIEVEMENTS)
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch achievements: {str(e)}")

@api.get("/streak")
def get_streak(
    tz: Optional[str] = Query(None),  # IANA timezone the client is in right now
    user_id: str = Depends(get_current_user)
):
    """Get streak information with read-time decay — O(1) read + TZ date math."""
    try:
        db = get_db()

        from streak_system import get_streak_with_decay

        return get_streak_with_decay(db, user_id, tz)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch streak: {str(e)}")

# ✅ Streak v2: Batch offline completion sync
@api.post("/completions/sync")
def sync_completions(
    payload: CompletionSyncPayload,
    user_id: str = Depends(get_current_user)
):
    """Batch-validate and record offline completions with streak calculation."""
    try:
        db = get_db()
        
        from streak_system import validate_offline_completions
        
        result = validate_offline_completions(db, user_id, payload.completions)
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to sync completions: {str(e)}")

# ✅ Streak v3: Force recalculate streak from completions (recovery endpoint)
@api.post("/streak/recalculate")
def recalculate_streak(user_id: str = Depends(get_current_user)):
    """Recalculate streak from habit_completions — use for recovery."""
    try:
        db = get_db()
        
        from streak_system import _recalculate_and_store
        
        # ✅ v3: Delegates storage to streak_system (includes streakVersion bump)
        return _recalculate_and_store(db, user_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to recalculate streak: {str(e)}")

# ======================== APPLE TOKEN REVOCATION + ACCOUNT DELETION ========================
# Apple Guideline 5.1.1: Must revoke Apple Sign In tokens BEFORE deleting user data.
# Flow: Client re-authenticates → sends authorizationCode → backend revokes → then deletes.

class RevokeAndDeletePayload(BaseModel):
    authorizationCode: str = Field(..., min_length=1, max_length=2048)

@api.post("/auth/revoke-and-delete")
def revoke_and_delete_account(
    payload: RevokeAndDeletePayload,
    user_id: str = Depends(get_current_user)
):
    """
    FULL Apple-compliant account deletion flow:
    1. Revoke Apple Sign In tokens (Guideline 5.1.1)
    2. Delete ALL user data (GDPR Article 17)
    
    CRITICAL: User data is NEVER deleted if revocation fails.
    This endpoint is idempotent — safe to retry on network failure.
    """
    try:
        # ── Step 1: Revoke Apple tokens ──────────────────────────
        # This call exchanges the authorizationCode for a refresh_token,
        # then calls Apple's /auth/revoke endpoint.
        # If this fails, we abort — no data deletion without revocation.
        try:
            AuthSystem.revoke_apple_token(payload.authorizationCode)
        except HTTPException as revoke_err:
            print(f"❌ Apple token revocation failed for {user_id}: {revoke_err.detail}")
            raise HTTPException(
                status_code=revoke_err.status_code,
                detail=f"Account deletion aborted: {revoke_err.detail}"
            )
        except Exception as e:
            print(f"❌ Unexpected revocation error for {user_id}: {e}")
            raise HTTPException(
                status_code=502,
                detail="Account deletion aborted: Could not revoke Apple credentials."
            )
        
        # ── Step 2: Delete ALL user data (cascading) ─────────────
        # Reuse the existing deletion logic
        return _perform_full_deletion(user_id)
        
    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ Revoke-and-delete failed: {e}")
        raise HTTPException(status_code=500, detail=f"Account deletion failed: {str(e)}")


def _perform_full_deletion(user_id: str):
    """
    Internal function: Cascading deletion of ALL user data.
    Extracted from /user/delete so both endpoints can reuse it.
    14-step deletion covering all collections.
    """
    try:
        db = get_db()
        
        print(f"🗑️ Starting full account deletion for user: {user_id}")
        
        # ── Phase 1: Primary Data ──────────────────────────────
        tasks_result = db.tasks.delete_many({"userId": user_id})
        print(f"   1. Deleted {tasks_result.deleted_count} tasks")

        habits_result = db.habits.delete_many({"userId": user_id})
        print(f"   1b. Deleted {habits_result.deleted_count} habits")

        # v2 challenges: the user's list, points and own challenges go. Other
        # users keep their copies and earned points; the link to this creator
        # is cleared on their instances and ledger entries.
        instances_result = db.user_challenges.delete_many({"userId": user_id})
        ledger_result = db.points_ledger.delete_many({"userId": user_id})
        from suggestion_system import delete_user_suggestions, withdraw_sources
        from challenge_social import delete_user_social
        delete_user_social(db, user_id)          # M10: their likes/adds (counters drop), and those on their challenges
        withdraw_sources(db, [d["id"] for d in db.challenges.find({"scope": "user", "creatorId": user_id}, {"id": 1})])
        delete_user_suggestions(db, user_id)
        own_challenges_result = db.challenges.delete_many({"scope": "user", "creatorId": user_id})
        db.user_challenges.update_many({"sourceCreatorId": user_id}, {"$set": {"sourceCreatorId": None}})
        db.points_ledger.update_many({"refs.sourceCreatorId": user_id}, {"$set": {"refs.sourceCreatorId": None}})
        print(f"   1c. Deleted {instances_result.deleted_count} challenge instances, "
              f"{ledger_result.deleted_count} ledger entries, {own_challenges_result.deleted_count} own challenges")

        prefs_result = db.preferences.delete_many({"userId": user_id})
        print(f"   2. Deleted {prefs_result.deleted_count} preferences")
        
        # ── Phase 2: Team System ───────────────────────────────
        from team_system import handle_user_deletion_teams
        team_cleanup = handle_user_deletion_teams(db, user_id)
        print(f"   3. Team cleanup: {team_cleanup}")
        
        # ── Phase 3: Social System ─────────────────────────────
        from social_system import handle_user_deletion_social
        social_cleanup = handle_user_deletion_social(db, user_id)
        print(f"   4. Social cleanup: {social_cleanup}")
        
        # ── Phase 4: Notification System ───────────────────────
        tokens_result = db.device_tokens.delete_many({"userId": user_id})
        print(f"   5. Deleted {tokens_result.deleted_count} device tokens")
        
        # ── Phase 5: Streak & Completion History ───────────────
        completions_result = db.habit_completions.delete_many({"userId": user_id})
        print(f"   6. Deleted {completions_result.deleted_count} habit completions")
        
        # ── Phase 6: Social Activity Footprint ─────────────────
        likes_result = db.task_likes.delete_many({"userId": user_id})
        print(f"   7. Deleted {likes_result.deleted_count} task likes")
        
        adds_result = db.task_adds.delete_many({"userId": user_id})
        print(f"   8. Deleted {adds_result.deleted_count} task adds")
        
        invitations_result = db.invitations.delete_many({"senderId": user_id})
        print(f"   9. Deleted {invitations_result.deleted_count} invitations")
        
        # ── Phase 7: Block Relationships ───────────────────────
        blocks_result = db.user_blocks.delete_many({
            "$or": [
                {"blockerUserId": user_id},
                {"blockedUserId": user_id}
            ]
        })
        print(f"  10. Deleted {blocks_result.deleted_count} block records")
        
        # ── Phase 8: Anonymize Shared Content ──────────────────
        shared_result = db.shared_tasks.update_many(
            {"creatorId": user_id},
            {"$set": {"creatorId": "[deleted]"}}
        )
        print(f"  11. Anonymized {shared_result.modified_count} shared tasks")
        
        reports_reporter = db.reports.update_many(
            {"reporterId": user_id},
            {"$set": {"reporterId": "[deleted]"}}
        )
        reports_reported = db.reports.update_many(
            {"reportedUserId": user_id},
            {"$set": {"reportedUserId": "[deleted]"}}
        )
        print(f"  12. Anonymized {reports_reporter.modified_count + reports_reported.modified_count} report records")
        
        task_shares_result = db.task_shares.update_many(
            {"senderId": user_id},
            {"$set": {"senderId": "[deleted]"}}
        )
        print(f"  13. Anonymized {task_shares_result.modified_count} task shares")
        
        # ── Phase 9: Identity Record (LAST) ────────────────────
        user_result = db.users.delete_one({"userId": user_id})
        print(f"  14. Deleted {user_result.deleted_count} user records")
        
        print(f"✅ Full account deletion complete for: {user_id}")
        
        return {
            "success": True,
            "message": "Account and all data permanently deleted"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ Account deletion failed: {e}")
        raise HTTPException(
            status_code=500, 
            detail=f"Failed to delete account: {str(e)}"
        )


# ======================== USER ACCOUNT DELETION (LEGACY) ========================

@api.delete("/user/delete")
def delete_user_account(user_id: str = Depends(get_current_user)):
    """
    LEGACY: Delete user account without Apple token revocation.
    Kept for backward compatibility. Prefer /auth/revoke-and-delete.
    Apple Guideline 5.1.1(v) + GDPR Article 17 compliance.
    """
    return _perform_full_deletion(user_id)




# ======================== NEW: SHARING ROUTES ========================

class ShareTaskPayload(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    details: str = Field("", max_length=1000)
    category: str


def _validate_share_content(title: Optional[str], details: Optional[str], category: Optional[str]):
    """Same profanity rule and category whitelist as POST /tasks for every kind of share (422)."""
    try:
        if title:
            ProfanityFilter.validate_content(title, "Task Title")
        if details:
            ProfanityFilter.validate_content(details, "Task Details")
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    _validate_task_category(category)

def generate_share_id():
    """Generate a short 6-character ID"""
    chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # Removed ambiguous chars (I, 1, O, 0)
    return "".join(random.choice(chars) for _ in range(6))

@api.post("/share")
def share_task(payload: ShareTaskPayload, user_id: str = Depends(get_current_user)):
    """Create a short share link for a task"""
    try:
        check_rate_limit(user_id, "task_share")  # one budget for all share kinds
        _validate_share_content(payload.title, payload.details, payload.category)
        db = get_db()

        # Generate unique ID
        share_id = generate_share_id()
        while db.shared_tasks.find_one({"shareId": share_id}):
            share_id = generate_share_id()
        
        share_doc = {
            "shareId": share_id,
            "creatorId": user_id,
            "title": payload.title,
            "details": payload.details,
            "category": payload.category,
            "createdAt": datetime.utcnow()
        }

        db.shared_tasks.insert_one(share_doc)
        
        return {
            "success": True,
            "shareId": share_id,
            "shareUrl": f"https://greenhabit-backend.onrender.com/share/{share_id}"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to share task: {str(e)}")

@api.get("/share/{share_id}")
def get_shared_task(share_id: str):
    """Get shared task details"""
    try:
        db = get_db()
        
        task = db.shared_tasks.find_one({"shareId": share_id})
        if not task:
            raise HTTPException(status_code=404, detail="Shared task not found")

        # v2: shares carry no points; old links may still hold points/CO₂ text.
        task.pop("points", None)
        task.pop("estimatedImpact", None)
        return sanitize_doc(task)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch shared task: {str(e)}")

# ======================== SOCIAL SYSTEM ROUTES ========================

# Pydantic models for social endpoints
class ProfileUpdatePayload(BaseModel):
    displayName: Optional[str] = Field(None, max_length=50)
    bio: Optional[str] = Field(None, max_length=200)

class PrivacySettingsPayload(BaseModel):
    profilePublic: Optional[bool] = None
    showAchievements: Optional[bool] = None
    showStats: Optional[bool] = None
    showInterests: Optional[bool] = None
    showFollowers: Optional[bool] = None
    appearInLeaderboard: Optional[bool] = None

# --- Ranking Endpoints ---

@api.get("/ranking")
def get_ranking(
    limit: int = Query(50, ge=1, le=100),
    user_id: str = Depends(get_current_user)
):
    """Get global leaderboard (filtered by viewer's blocked users)"""
    try:
        db = get_db()
        from social_system import get_global_ranking
        
        # Apple Guideline 1.2: Pass viewer_id for blocked user filtering
        ranking = get_global_ranking(db, limit, viewer_id=user_id)
        return ranking
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch ranking: {str(e)}")

@api.get("/ranking/me")
def get_my_rank(user_id: str = Depends(get_current_user)):
    """Get current user's rank and nearby users"""
    try:
        db = get_db()
        # user_id provided by Depends
        from social_system import get_user_rank
        
        rank_info = get_user_rank(db, user_id)
        return rank_info
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch rank: {str(e)}")

@api.get("/ranking/tasks")
def get_task_ranking(
    limit: int = Query(30, ge=1, le=50),
    user_id: str = Depends(get_current_user)
):
    """Get leaderboard of most-liked user-created tasks"""
    try:
        db = get_db()
        from social_system import get_task_leaderboard

        # Apple Guideline 1.2: Pass viewer_id for blocked user filtering
        result = get_task_leaderboard(db, limit, viewer_id=user_id)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch task ranking: {str(e)}")

# --- Social Profile Endpoints ---

@api.get("/social/profile")
def get_social_profile_endpoint(user_id: str = Depends(get_current_user)):
    """Get current user's extended social profile"""
    try:
        db = get_db()
        # user_id provided by Depends
        from social_system import get_social_profile, get_user_rank
        
        profile = get_social_profile(db, user_id, viewer_id=user_id)
        
        # Add rank
        rank_info = get_user_rank(db, user_id)
        profile["rank"] = rank_info["rank"]
        
        return profile
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch profile: {str(e)}")

@api.patch("/social/profile")
def update_social_profile(
    payload: ProfileUpdatePayload,
    user_id: str = Depends(get_current_user)
):
    """Update current user's profile (displayName, bio)"""
    try:
        db = get_db()
        # user_id provided by Depends
        from social_system import update_user_profile
        
        # ✅ Apple Guideline 1.2: Content Safety Check
        try:
            if payload.displayName:
                ProfanityFilter.validate_content(payload.displayName, "Display Name")
            if payload.bio:
                ProfanityFilter.validate_content(payload.bio, "Bio")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        
        profile = update_user_profile(db, user_id, payload.displayName, payload.bio)
        return profile
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update profile: {str(e)}")

@api.get("/users/{target_id}/profile")
def get_public_profile(
    target_id: str,
    user_id: str = Depends(get_current_user)
):
    """Get another user's public profile"""
    try:
        db = get_db()
        viewer_id = user_id  # The authenticated user is the viewer

        from social_system import get_social_profile, get_user_rank
        from block_system import is_blocked

        # Moderators reviewing reports must always see the full profile so they can
        # act within the 24-hour Apple Guideline 1.2 window.  The flag is set only
        # via direct DB access — no API can grant it.
        viewer_is_moderator = (viewer_id != target_id) and is_moderator(db, viewer_id)

        if not viewer_is_moderator:
            # ✅ Apple 1.2: Block guard — bidirectional (skip for moderators)
            if viewer_id != target_id and is_blocked(db, viewer_id, target_id):
                raise HTTPException(status_code=403, detail="Profile unavailable")

            # 🚫 Ban guard — hide banned profiles from regular users (moderators
            #    need to see even banned users to review & action reports)
            if viewer_id != target_id:
                target_user = db.users.find_one({"userId": target_id}, {"isBanned": 1})
                if target_user and target_user.get("isBanned", False):
                    raise HTTPException(status_code=403, detail="Profile unavailable")

            # Privacy gate — return stub for private profiles (skip for moderators)
            privacy = db.user_privacy.find_one({"userId": target_id}) or {"profilePublic": False}
            if not privacy.get("profilePublic", False) and viewer_id != target_id:
                is_following = db.follows.count_documents({
                    "followerId": viewer_id,
                    "followedId": target_id
                }) > 0 if viewer_id else False

                if not is_following:
                    return {
                        "userId": target_id,
                        "isPrivate": True,
                        "message": "This profile is private"
                    }

        profile = get_social_profile(db, target_id, viewer_id, as_public=True)

        # Moderators bypass the privacy gate — strip the flag so the client
        # doesn't mistake a full-data response for the private-profile stub.
        if viewer_is_moderator:
            profile.pop("isPrivate", None)

        # Add rank
        rank_info = get_user_rank(db, target_id)
        profile["rank"] = rank_info["rank"]

        return profile
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch profile: {str(e)}")

# --- Follow System Endpoints ---

@api.post("/users/{target_id}/follow")
async def follow_user_endpoint(
    target_id: str,
    user_id: str = Depends(get_current_user)
):
    """Follow a user"""
    try:
        db = get_db()
        from social_system import follow_user
        from block_system import is_blocked
        
        # ✅ Apple 1.2: Block guard — cannot follow blocked user
        if is_blocked(db, user_id, target_id):
            raise HTTPException(status_code=403, detail="Interaction not allowed due to block relationship")
        
        # 🚫 Ban guard — cannot follow banned user
        target_user = db.users.find_one({"userId": target_id}, {"isBanned": 1})
        if target_user and target_user.get("isBanned", False):
            raise HTTPException(status_code=403, detail="Cannot follow this user")
        
        result = await follow_user(db, user_id, target_id)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to follow user: {str(e)}")

@api.delete("/users/{target_id}/follow")
def unfollow_user_endpoint(
    target_id: str,
    user_id: str = Depends(get_current_user)
):
    """Unfollow a user"""
    try:
        db = get_db()
        from social_system import unfollow_user
        
        result = unfollow_user(db, user_id, target_id)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to unfollow user: {str(e)}")

# --- Task Like Endpoints ---

@api.post("/tasks/{task_id}/like")
def like_task_endpoint(
    task_id: str,
    user_id: str = Depends(get_current_user)
):
    """Like a task on someone's profile"""
    try:
        db = get_db()
        from social_system import like_task
        from block_system import is_blocked
        from bson import ObjectId
        
        # ✅ Apple 1.2: Resolve task owner and check block
        task = db.tasks.find_one({"$or": [{"id": task_id}, {"_id": ObjectId(task_id) if ObjectId.is_valid(task_id) else None}]})
        if task:
            task_owner = task.get("userId")
            if task_owner and task_owner != user_id and is_blocked(db, user_id, task_owner):
                raise HTTPException(status_code=403, detail="Interaction not allowed due to block relationship")
        
        result = like_task(db, user_id, task_id)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result.get("message", "Failed to like task"))
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to like task: {str(e)}")

@api.delete("/tasks/{task_id}/like")
def unlike_task_endpoint(
    task_id: str,
    user_id: str = Depends(get_current_user)
):
    """Unlike a task"""
    try:
        db = get_db()
        from social_system import unlike_task
        
        result = unlike_task(db, user_id, task_id)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to unlike task: {str(e)}")

# --- Created Tasks (Paginated) ---

@api.get("/users/{user_id}/created-tasks")
def get_user_created_tasks_endpoint(
    user_id: str,
    cursor: Optional[str] = Query(None),
    limit: int = Query(10, ge=1, le=50),
    current_user: str = Depends(get_current_user)
):
    """Cursor-paginated created tasks for a user's profile"""
    try:
        db = get_db()
        from social_system import get_created_tasks, get_blocked_users

        viewer_is_moderator = (current_user != user_id) and is_moderator(db, current_user)

        if not viewer_is_moderator:
            # ✅ Apple 1.2: Block guard (skip for moderators)
            blocked_ids = get_blocked_users(db, current_user)
            if user_id in blocked_ids:
                raise HTTPException(status_code=403, detail="Profile unavailable")

            # Privacy check — if not own profile, respect visibility (skip for moderators)
            if current_user != user_id:
                privacy = db.user_privacy.find_one({"userId": user_id}) or {"profilePublic": False}
                if not privacy.get("profilePublic", False):
                    return {"tasks": [], "nextCursor": None}
        
        result = get_created_tasks(
            db,
            user_id=user_id,
            viewer_id=current_user,
            cursor=cursor,
            limit=limit
        )
        
        # Sanitize dates
        for task in result.get("tasks", []):
            for date_key in ["createdAt", "completedAt"]:
                if isinstance(task.get(date_key), datetime):
                    task[date_key] = task[date_key].isoformat().split(".")[0] + "Z"
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch created tasks: {str(e)}")

# --- Task Add (from profile) ---

@api.post("/tasks/{task_id}/add")
def add_task_from_profile_endpoint(
    task_id: str,
    current_user: str = Depends(get_current_user)
):
    """Track that a user added a task from another user's profile"""
    try:
        db = get_db()
        from social_system import add_task_from_profile
        from block_system import is_blocked
        from bson import ObjectId
        
        # ✅ Apple 1.2: Resolve task owner and check block
        task = db.tasks.find_one({"$or": [{"id": task_id}, {"_id": ObjectId(task_id) if ObjectId.is_valid(task_id) else None}]})
        if task:
            task_owner = task.get("userId")
            if task_owner and task_owner != current_user and is_blocked(db, current_user, task_owner):
                raise HTTPException(status_code=403, detail="Interaction not allowed due to block relationship")
        
        result = add_task_from_profile(db, current_user, task_id)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result.get("message", "Failed to add task"))
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to add task: {str(e)}")

@api.get("/users/{target_id}/followers")
def get_followers_endpoint(
    target_id: str,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=50),
    user_id: str = Depends(get_current_user)
):
    """Get followers list for a user (filtered by viewer's blocked users)"""
    try:
        db = get_db()
        from social_system import get_followers
        
        # Apple Guideline 1.2: Pass viewer_id for blocked user filtering
        result = get_followers(db, target_id, page, limit, viewer_id=user_id)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch followers: {str(e)}")

@api.get("/users/{target_id}/following")
def get_following_endpoint(
    target_id: str,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=50),
    user_id: str = Depends(get_current_user)
):
    """Get following list for a user (filtered by viewer's blocked users)"""
    try:
        db = get_db()
        from social_system import get_following
        
        # Apple Guideline 1.2: Pass viewer_id for blocked user filtering
        result = get_following(db, target_id, page, limit, viewer_id=user_id)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch following: {str(e)}")

# --- Privacy Settings Endpoints ---

@api.get("/social/privacy")
def get_privacy_endpoint(user_id: str = Depends(get_current_user)):
    """Get current user's privacy settings"""
    try:
        db = get_db()
        from social_system import get_privacy_settings
        
        return get_privacy_settings(db, user_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch privacy settings: {str(e)}")

@api.patch("/social/privacy")
def update_privacy_endpoint(
    payload: PrivacySettingsPayload,
    user_id: str = Depends(get_current_user)
):
    """Update user's privacy settings"""
    try:
        db = get_db()
        from social_system import update_privacy_settings
        
        settings = payload.dict(exclude_unset=True)
        result = update_privacy_settings(db, user_id, settings)
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update privacy settings: {str(e)}")

# ======================== UGC REPORT & BLOCK SYSTEM ========================
# Apple Guideline 1.2 Compliance: User-generated content moderation

class ReportUserPayload(BaseModel):
    reportedUserId: Optional[str] = None   # optional when challengeId is given
    contentType: str = Field("profile", description="bio, name, post, profile, task, challenge")
    reason: str = Field(..., description="harassment, spam, inappropriate_content")
    challengeId: Optional[str] = None      # v2: report a challenge (snapshot taken server-side)

class BlockUserPayload(BaseModel):
    blockedUserId: str

@api.post("/social/report")
async def report_user_endpoint(
    payload: ReportUserPayload,
    user_id: str = Depends(get_current_user)
):
    """
    Report a user for inappropriate content.
    Triggers immediate Telegram notification for 24-hour response compliance.
    """
    try:
        # Rate limit: prevent report spam
        check_rate_limit(user_id, "report")
        
        db = get_db()

        reported_user_id = payload.reportedUserId
        content_type = payload.contentType
        snapshot = None
        if payload.challengeId:
            # v2: the snapshot comes from the database, never from the client.
            # Looked up in the threadpool: this endpoint is async.
            from starlette.concurrency import run_in_threadpool
            from challenge_system import report_snapshot
            snapshot = await run_in_threadpool(report_snapshot, db, payload.challengeId)
            if snapshot is None:
                raise HTTPException(status_code=404, detail="Challenge not found")
            content_type = "challenge"
            # A user challenge reports its creator; catalog/team ones have no user.
            reported_user_id = snapshot["creatorId"] if snapshot["scope"] == "user" else None
        elif not reported_user_id:
            raise HTTPException(status_code=422, detail="reportedUserId or challengeId is required")

        # Prevent self-reporting
        if reported_user_id == user_id:
            raise HTTPException(status_code=400, detail="Cannot report yourself")

        # Create report document
        report_doc = {
            "reporterId": user_id,
            "reportedUserId": reported_user_id,
            "contentType": content_type,
            "reason": payload.reason,
            "status": "pending",
            "createdAt": datetime.utcnow()
        }
        if snapshot:
            report_doc["challengeId"] = snapshot["challengeId"]
            report_doc["challengeSnapshot"] = snapshot
        
        result = db.reports.insert_one(report_doc)
        report_id = str(result.inserted_id)
        
        # Send Telegram notification (async - don't block response)
        try:
            from telegram_notifications import send_ugc_report_notification
            await send_ugc_report_notification(
                reporter_id=user_id,
                reported_user_id=reported_user_id,
                content_type=content_type,
                reason=payload.reason,
                report_id=report_id,
                challenge=snapshot,
            )
        except Exception as telegram_error:
            print(f"⚠️ Telegram notification failed (non-blocking): {telegram_error}")
        
        return {
            "success": True,
            "message": "Report submitted successfully",
            "reportId": report_id
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to submit report: {str(e)}")

@api.post("/social/block")
def block_user_endpoint(
    payload: BlockUserPayload,
    user_id: str = Depends(get_current_user)
):
    """
    Block a user. Apple Guideline 1.2 compliant.
    - Inserts into user_blocks collection
    - Removes follow relationships in both directions
    - Cancels pending task shares
    - Blocked users won't appear in any social surface
    """
    try:
        db = get_db()
        from block_system import block_user
        
        result = block_user(db, user_id, payload.blockedUserId)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to block user: {str(e)}")

@api.delete("/social/block/{target_id}")
def unblock_user_endpoint(
    target_id: str,
    user_id: str = Depends(get_current_user)
):
    """
    Unblock a previously blocked user.
    Only removes the caller's block; if the other user also blocked, that remains.
    """
    try:
        db = get_db()
        from block_system import unblock_user
        
        result = unblock_user(db, user_id, target_id)
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to unblock user: {str(e)}")

@api.get("/social/blocked")
def get_blocked_users_endpoint(
    user_id: str = Depends(get_current_user)
):
    """
    Get list of all users blocked by the current user.
    Used for Settings → Blocked Users screen.
    """
    try:
        db = get_db()
        from block_system import get_blocked_users_list
        
        users = get_blocked_users_list(db, user_id)
        return {"users": users}
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch blocked users: {str(e)}")

# ======================== TASK SHARING ROUTES ========================

class TaskSharePayload(BaseModel):
    recipientId: str
    title: str = Field(..., min_length=1, max_length=200)   # same limits as POST /tasks
    details: str = Field("", max_length=1000)
    category: str = "other"

@api.post("/shares")
async def create_share(
    payload: TaskSharePayload,
    user_id: str = Depends(get_current_user)
):
    """Send a task to a friend"""
    try:
        check_rate_limit(user_id, "task_share")  # one budget for all share kinds
        db = get_db()
        from task_sharing import create_task_share
        from block_system import is_blocked
        
        # ✅ Apple 1.2: Block guard — cannot send task to blocked user
        if is_blocked(db, user_id, payload.recipientId):
            raise HTTPException(status_code=403, detail="Interaction not allowed due to block relationship")

        _validate_share_content(payload.title, payload.details, payload.category)

        task_data = {
            "title": payload.title,
            "details": payload.details,
            "category": payload.category,
        }

        result = await create_task_share(db, user_id, payload.recipientId, task_data)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to share task: {str(e)}")

@api.get("/shares/incoming")
def get_incoming(
    status: Optional[str] = Query("pending"),
    user_id: str = Depends(get_current_user)
):
    """Get incoming task shares"""
    try:
        db = get_db()
        from task_sharing import get_incoming_shares
        
        shares = get_incoming_shares(db, user_id, status)
        return {"shares": shares, "count": len(shares)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch shares: {str(e)}")

@api.get("/shares/sent")
def get_sent(user_id: str = Depends(get_current_user)):
    """Get sent task shares"""
    try:
        db = get_db()
        from task_sharing import get_sent_shares
        
        shares = get_sent_shares(db, user_id)
        return {"shares": shares, "count": len(shares)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch shares: {str(e)}")

@api.get("/shares/pending-count")
def get_pending(user_id: str = Depends(get_current_user)):
    """Get count of pending incoming shares"""
    try:
        db = get_db()
        from task_sharing import get_pending_count
        
        count = get_pending_count(db, user_id)
        return {"count": count}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch count: {str(e)}")

@api.patch("/shares/{share_id}/accept")
def accept_share_endpoint(
    share_id: str,
    localDate: Optional[str] = Query(None, description="Recipient's local date (YYYY-MM-DD)"),
    user_id: str = Depends(get_current_user)
):
    """Accept a shared task.

    localDate: the recipient's local calendar date so the created task appears
    on the correct day in their Tasks list regardless of timezone.
    """
    try:
        db = get_db()
        from task_sharing import accept_share

        result = accept_share(db, share_id, user_id, local_date=localDate)

        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])

        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to accept share: {str(e)}")

@api.patch("/shares/{share_id}/reject")
def reject_share_endpoint(
    share_id: str,
    user_id: str = Depends(get_current_user)
):
    """Reject a shared task"""
    try:
        db = get_db()
        from task_sharing import reject_share
        
        result = reject_share(db, share_id, user_id)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to reject share: {str(e)}")


# ======================== TEAM ROUTES ========================

class CreateTeamPayload(BaseModel):
    name: str = Field(..., min_length=2, max_length=50)
    description: Optional[str] = ""
    icon: Optional[str] = "person.3.fill"
    invitedUserIds: Optional[List[str]] = None

class InviteToTeamPayload(BaseModel):
    userId: str

class ShareTaskToTeamPayload(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)   # same limits as POST /tasks
    details: str = Field("", max_length=1000)
    category: str = "other"

# --- Team CRUD ---

@api.post("/teams")
def create_team_endpoint(
    payload: CreateTeamPayload,
    user_id: str = Depends(get_current_user)
):
    """Create a new team"""
    try:
        db = get_db()
        from team_system import create_team, get_my_team, get_team_members
        
        # ✅ Apple Guideline 1.2: Content Safety Check
        try:
            ProfanityFilter.validate_content(payload.name, "Team Name")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        
        result = create_team(db, user_id, payload.name, payload.description or "", payload.icon or "person.3.fill", payload.invitedUserIds)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        # Return full team response for iOS decoding (TeamResponse expects {team, members})
        team = get_my_team(db, user_id)
        members = get_team_members(db, result["teamId"]) if result.get("teamId") else []
        return {"team": team, "members": members}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create team: {str(e)}")

@api.get("/teams/my")
def get_my_team_endpoint(user_id: str = Depends(get_current_user)):
    """Get current user's team"""
    try:
        db = get_db()
        from team_system import get_my_team, get_team_members
        
        team = get_my_team(db, user_id)
        if not team:
            return {"team": None}
        
        # Include members - return at top level to match Swift TeamResponse
        members = get_team_members(db, team["id"])
        
        return {"team": team, "members": members}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get team: {str(e)}")

def _require_team_member(db, team_id: str, user_id: str) -> None:
    """Team reads are for members only. Everyone else gets the same 404 as for a
    team that doesn't exist, so team ids can't be probed."""
    if not db.team_members.find_one({"teamId": team_id, "userId": user_id}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Team not found")


@api.get("/teams/{team_id}")
def get_team_endpoint(
    team_id: str,
    user_id: str = Depends(get_current_user)
):
    """Get team by ID"""
    try:
        db = get_db()
        from team_system import get_team, get_team_members
        _require_team_member(db, team_id, user_id)
        
        team = get_team(db, team_id)
        if not team:
            raise HTTPException(status_code=404, detail="Team not found")
        
        # Include members
        members = get_team_members(db, team_id)
        team["members"] = members
        
        return team
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get team: {str(e)}")

@api.delete("/teams/{team_id}")
def delete_team_endpoint(
    team_id: str,
    user_id: str = Depends(get_current_user)
):
    """Delete team (creator only)"""
    try:
        db = get_db()
        from team_system import delete_team
        
        result = delete_team(db, team_id, user_id)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete team: {str(e)}")

@api.post("/teams/{team_id}/leave")
def leave_team_endpoint(
    team_id: str,
    user_id: str = Depends(get_current_user)
):
    """Leave team (members only)"""
    try:
        db = get_db()
        from team_system import leave_team
        
        result = leave_team(db, team_id, user_id)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to leave team: {str(e)}")

# --- Team Member Management ---

@api.delete("/teams/{team_id}/members/{target_user_id}")
def remove_member_endpoint(
    team_id: str,
    target_user_id: str,
    user_id: str = Depends(get_current_user)
):
    """Remove member from team (creator only)"""
    try:
        db = get_db()
        from team_system import remove_member
        
        result = remove_member(db, team_id, user_id, target_user_id)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to remove member: {str(e)}")


class UpdateMemberPermissionsPayload(BaseModel):
    canShareTasks: bool = False


@api.patch("/teams/{team_id}/members/{target_user_id}/permissions")
def update_member_permissions_endpoint(
    team_id: str,
    target_user_id: str,
    payload: UpdateMemberPermissionsPayload,
    user_id: str = Depends(get_current_user)
):
    """Update member permissions (creator only)"""
    try:
        db = get_db()
        from team_system import update_member_permissions
        
        result = update_member_permissions(
            db, 
            team_id, 
            user_id, 
            target_user_id, 
            payload.canShareTasks
        )
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update permissions: {str(e)}")

# --- Team Invitations ---

@api.post("/teams/{team_id}/invite")
def invite_to_team_endpoint(
    team_id: str,
    payload: InviteToTeamPayload,
    user_id: str = Depends(get_current_user)
):
    """Invite user to team (creator only)"""
    try:
        db = get_db()
        from team_system import invite_to_team
        
        result = invite_to_team(db, team_id, user_id, payload.userId)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to invite user: {str(e)}")

@api.get("/teams/invitations/incoming")
def get_pending_invitations_endpoint(user_id: str = Depends(get_current_user)):
    """Get pending team invitations for current user"""
    try:
        db = get_db()
        from team_system import get_pending_invitations
        
        invitations = get_pending_invitations(db, user_id)
        return {"invitations": invitations, "count": len(invitations)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get invitations: {str(e)}")

@api.get("/teams/invitations/sent")
def get_sent_invitations_endpoint(user_id: str = Depends(get_current_user)):
    """Get team invitations sent by current user (outgoing)"""
    try:
        db = get_db()
        from team_system import get_sent_invitations
        
        invitations = get_sent_invitations(db, user_id)
        return {"invitations": invitations, "count": len(invitations)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get sent invitations: {str(e)}")

@api.patch("/teams/invitations/{invitation_id}/accept")
def accept_invitation_endpoint(
    invitation_id: str,
    user_id: str = Depends(get_current_user)
):
    """Accept team invitation"""
    try:
        db = get_db()
        from team_system import accept_invitation
        
        result = accept_invitation(db, invitation_id, user_id)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to accept invitation: {str(e)}")

@api.patch("/teams/invitations/{invitation_id}/reject")
def reject_invitation_endpoint(
    invitation_id: str,
    user_id: str = Depends(get_current_user)
):
    """Reject team invitation"""
    try:
        db = get_db()
        from team_system import reject_invitation
        
        result = reject_invitation(db, invitation_id, user_id)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to reject invitation: {str(e)}")

# --- Team Task Sharing ---

@api.post("/teams/{team_id}/share-task")
async def share_task_to_team_endpoint(
    team_id: str,
    payload: ShareTaskToTeamPayload,
    user_id: str = Depends(get_current_user)
):
    """Share task to all team members (creator only)"""
    try:
        check_rate_limit(user_id, "task_share")  # one budget for all share kinds
        _validate_share_content(payload.title, payload.details, payload.category)

        db = get_db()
        from team_system import share_task_to_team

        task_data = {
            "title": payload.title,
            "details": payload.details,
            "category": payload.category,
        }
        
        result = await share_task_to_team(db, team_id, user_id, task_data)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to share task: {str(e)}")

@api.get("/teams/tasks/incoming")
def get_pending_team_tasks_endpoint(user_id: str = Depends(get_current_user)):
    """Get pending team task shares for current user"""
    try:
        db = get_db()
        from team_system import get_pending_team_tasks
        
        tasks = get_pending_team_tasks(db, user_id)
        return {"tasks": tasks, "count": len(tasks)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get team tasks: {str(e)}")

@api.patch("/teams/tasks/{share_id}/accept")
def accept_team_task_endpoint(
    share_id: str,
    user_id: str = Depends(get_current_user)
):
    """Accept team task share"""
    try:
        db = get_db()
        from team_system import accept_team_task
        
        result = accept_team_task(db, share_id, user_id)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to accept task: {str(e)}")

@api.patch("/teams/tasks/{share_id}/reject")
def reject_team_task_endpoint(
    share_id: str,
    user_id: str = Depends(get_current_user)
):
    """Reject team task share"""
    try:
        db = get_db()
        from team_system import reject_team_task
        
        result = reject_team_task(db, share_id, user_id)
        
        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to reject task: {str(e)}")

# --- Team Stats & Leaderboard ---

@api.get("/teams/{team_id}/stats")
def get_team_stats_endpoint(
    team_id: str,
    user_id: str = Depends(get_current_user)
):
    """Get team statistics"""
    try:
        db = get_db()
        from team_system import get_team_stats
        _require_team_member(db, team_id, user_id)
        
        stats = get_team_stats(db, team_id)
        if not stats:
            raise HTTPException(status_code=404, detail="Team not found")
        
        return stats
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get stats: {str(e)}")

@api.get("/teams/{team_id}/leaderboard")
def get_team_leaderboard_endpoint(
    team_id: str,
    user_id: str = Depends(get_current_user)
):
    """Get team leaderboard"""
    try:
        db = get_db()
        from team_system import get_team_leaderboard
        _require_team_member(db, team_id, user_id)
        
        leaderboard = get_team_leaderboard(db, team_id)
        return {"leaderboard": leaderboard, "count": len(leaderboard)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get leaderboard: {str(e)}")


# --- Team Settings, Role Management & Ownership ---

class UpdateTeamSettingsPayload(BaseModel):
    whoCanInvite: Optional[str] = None
    whoCanShareTasks: Optional[str] = None
    whoCanRemoveMembers: Optional[str] = None
    whoCanChangeSettings: Optional[str] = None
    whoCanManageChallenges: Optional[str] = None
    whoCanManageJoinCode: Optional[str] = None

class UpdateTeamInfoPayload(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=50)
    description: Optional[str] = Field(None, max_length=200)
    icon: Optional[str] = None

class UpdateMemberRolePayload(BaseModel):
    role: str

class TransferOwnershipPayload(BaseModel):
    newOwnerId: str


@api.get("/teams/{team_id}/settings")
def get_team_settings_endpoint(
    team_id: str,
    user_id: str = Depends(get_current_user)
):
    """Get team settings (any member)"""
    try:
        db = get_db()
        from team_system import get_team_settings_data
        _require_team_member(db, team_id, user_id)
        
        result = get_team_settings_data(db, team_id, user_id)
        if not result.get("success", False):
            raise HTTPException(status_code=403, detail=result.get("message", "Access denied"))
        
        return result["settings"]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get settings: {str(e)}")


@api.patch("/teams/{team_id}/settings")
def update_team_settings_endpoint(
    team_id: str,
    payload: UpdateTeamSettingsPayload,
    user_id: str = Depends(get_current_user)
):
    """Update team permission policies (requires change_settings permission)"""
    try:
        db = get_db()
        from team_system import update_team_settings
        
        settings_data = {k: v for k, v in payload.dict(exclude_unset=True).items() if v is not None}
        result = update_team_settings(db, team_id, user_id, settings_data)
        
        if not result["success"]:
            raise HTTPException(status_code=403, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update settings: {str(e)}")


@api.patch("/teams/{team_id}/info")
def update_team_info_endpoint(
    team_id: str,
    payload: UpdateTeamInfoPayload,
    user_id: str = Depends(get_current_user)
):
    """Update team name, description, icon (requires change_settings permission)"""
    try:
        db = get_db()
        from team_system import update_team_info
        
        # Apple Guideline 1.2: Content safety check on name
        if payload.name:
            try:
                ProfanityFilter.validate_content(payload.name, "Team Name")
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
        
        if payload.description:
            try:
                ProfanityFilter.validate_content(payload.description, "Team Description")
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
        
        result = update_team_info(db, team_id, user_id, payload.name, payload.description, payload.icon)
        
        if not result["success"]:
            raise HTTPException(status_code=403, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update team info: {str(e)}")


@api.patch("/teams/{team_id}/members/{target_user_id}/role")
def update_member_role_endpoint(
    team_id: str,
    target_user_id: str,
    payload: UpdateMemberRolePayload,
    user_id: str = Depends(get_current_user)
):
    """Change a member's role (admin+ only)"""
    try:
        db = get_db()
        from team_system import update_member_role
        
        result = update_member_role(db, team_id, user_id, target_user_id, payload.role)
        
        if not result["success"]:
            raise HTTPException(status_code=403, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update role: {str(e)}")


@api.post("/teams/{team_id}/transfer-ownership")
def transfer_ownership_endpoint(
    team_id: str,
    payload: TransferOwnershipPayload,
    user_id: str = Depends(get_current_user)
):
    """Transfer team ownership (creator only)"""
    try:
        db = get_db()
        from team_system import transfer_ownership
        
        result = transfer_ownership(db, team_id, user_id, payload.newOwnerId)
        
        if not result["success"]:
            raise HTTPException(status_code=403, detail=result["message"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to transfer ownership: {str(e)}")


# ======================== USER SEARCH ROUTES ========================

@api.get("/users/search")
def search_users_endpoint(
    query: str = Query(..., min_length=2, max_length=100),
    limit: int = Query(20, ge=1, le=50),
    user_id: str = Depends(get_current_user)
):
    """Search for users by display name"""
    try:
        db = get_db()
        from social_system import search_users
        
        users = search_users(db, query, limit, user_id)
        return {"users": users, "count": len(users)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to search users: {str(e)}")


# ======================== CALENDAR DATA ROUTES ========================

@api.get("/calendar/{year}/{month}")
def get_calendar_endpoint(
    year: int,
    month: int,
    tz: Optional[str] = Query(None),  # v1.5: IANA timezone; enables habit counts
    user_id: str = Depends(get_current_user)
):
    """Get daily task completion data for a specific month"""
    try:
        db = get_db()
        
        if month < 1 or month > 12:
            raise HTTPException(status_code=400, detail="Invalid month")
        if year < 2020 or year > 2100:
            raise HTTPException(status_code=400, detail="Invalid year")
        
        from social_system import get_calendar_data
        
        calendar_data = get_calendar_data(db, user_id, year, month)

        # v1.5: add habit occurrences that have no task row yet (future days and
        # past days never opened). Read-only — the calendar never materializes.
        # Only for clients that send a valid tz, so old clients see no change.
        if tz:
            try:
                from habit_system import resolve_tz, calendar_virtual_counts, merge_calendar_counts
                if resolve_tz(tz):
                    calendar_data = merge_calendar_counts(
                        calendar_data,
                        calendar_virtual_counts(db, user_id, year, month)
                    )
            except Exception as habit_err:
                print(f"⚠️ Habit calendar counts failed (non-blocking): {habit_err}")

        # v2: challenges planned / completed per day (tasks and habits stay in "days")
        from challenge_system import calendar_challenge_counts
        calendar_data["challengeCounts"] = calendar_challenge_counts(db, user_id, year, month)

        return calendar_data
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get calendar data: {str(e)}")




# ======================== EXPORT DATA ROUTES ========================
# NOTE: BulkDeletePayload class moved to line 430 (before bulk-delete endpoint)


@api.get("/tasks/export")
def export_tasks_endpoint(
    year: int = Query(...),
    month: int = Query(...),
    user_id: str = Depends(get_current_user)
):
    """Completed tasks and completed challenges of a month, for export (PDF generation)."""
    try:
        db = get_db()
        
        if month < 1 or month > 12:
            raise HTTPException(status_code=400, detail="Invalid month")
        if year < 2020 or year > 2100:
            raise HTTPException(status_code=400, detail="Invalid year")
        
        from social_system import get_tasks_for_export
        from challenge_system import export_completed

        tasks = get_tasks_for_export(db, user_id, year, month)          # v2: tasks carry no points
        challenges = export_completed(db, user_id, year, month)

        return {
            "tasks": tasks,
            "count": len(tasks),
            "challenges": [{**c, "completedAt": c["completedAt"].isoformat() + "Z" if c.get("completedAt") else None}
                           for c in challenges],
            "challengeCount": len(challenges),
            "year": year,
            "month": month,
            "totalPoints": sum(c["pointsEarned"] for c in challenges)    # points earned that month
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to export tasks: {str(e)}")


# NOTE: bulk-delete endpoint moved to line 425 (before /tasks/{task_id}) to fix route shadowing

# ======================== NOTIFICATION ROUTES ========================

class DeviceTokenPayload(BaseModel):
    token: str
    platform: str = "ios"
    environment: str = "production"

@api.post("/notifications/register-token")
def register_token_endpoint(
    payload: DeviceTokenPayload,
    user_id: str = Depends(get_current_user)
):
    """Register device token for push notifications"""
    try:
        db = get_db()
        from notification_system import register_device_token
        
        return register_device_token(db, user_id, payload.token, payload.platform, payload.environment)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to register token: {str(e)}")


# ======================== TELEGRAM WEBHOOK (Moderation) ========================
# Apple Guideline 1.2 Compliance: Instant moderation actions from Telegram

from fastapi import Request

# Get authorized Telegram chat ID from environment
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# Telegram sends the `secret_token` given to setWebhook in this header.
TELEGRAM_SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"


def _telegram_secret_is_valid(received: Optional[str]) -> bool:
    """
    Constant-time check of the webhook secret against TELEGRAM_WEBHOOK_SECRET.
    Fails closed: with the variable unset or empty, nothing is accepted.
    The variable is read per request (not cached at import).
    """
    expected = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    if not expected or not received:
        return False
    import hmac
    return hmac.compare_digest(received.encode("utf-8"), expected.encode("utf-8"))


@app.post("/api/telegram/webhook")
async def telegram_webhook(request: Request):
    """
    Handle Telegram callback queries for moderation actions.

    Security (two layers):
      1. The X-Telegram-Bot-Api-Secret-Token header must match
         TELEGRAM_WEBHOOK_SECRET (constant-time; rejected when unset).
      2. The callback's from.id must be the authorized TELEGRAM_CHAT_ID.
    This endpoint handles "Ban User" button presses from UGC report notifications.
    """
    # Layer 1: checked before the body is parsed, outside the try below.
    if not _telegram_secret_is_valid(request.headers.get(TELEGRAM_SECRET_HEADER)):
        print("⚠️ Telegram webhook rejected: missing or wrong secret token")
        raise HTTPException(status_code=403, detail="Forbidden")

    try:
        data = await request.json()
        
        # Check if this is a callback query (button press)
        callback_query = data.get("callback_query")
        if not callback_query:
            # Not a callback query - just acknowledge
            return {"ok": True}
        
        # ✅ SECURITY layer 2: Verify sender is authorized
        from_id = str(callback_query.get("from", {}).get("id", ""))
        
        if not TELEGRAM_CHAT_ID or from_id != TELEGRAM_CHAT_ID:
            print(f"⚠️ Unauthorized Telegram callback from: {from_id}")
            raise HTTPException(
                status_code=403, 
                detail="Unauthorized: Sender ID not authorized"
            )
        
        callback_data = callback_query.get("data", "")
        callback_query_id = callback_query.get("id", "")
        message = callback_query.get("message", {})
        chat_id = str(message.get("chat", {}).get("id", ""))
        message_id = message.get("message_id")
        
        # Handle "ban_[user_id]" callback
        if callback_data.startswith("ban_"):
            user_id_to_ban = callback_data[4:]  # Remove "ban_" prefix
            
            if not user_id_to_ban:
                raise HTTPException(status_code=400, detail="Invalid user ID")
            
            db = get_db()
            
            # ✅ Acknowledge callback immediately (within 30s requirement)
            from telegram_notifications import answer_callback_query, edit_message_text
            await answer_callback_query(
                callback_query_id, 
                text="✅ User banned successfully!",
                show_alert=True
            )
            
            # Update user document to set isBanned: true
            result = db.users.update_one(
                {"userId": user_id_to_ban},
                {"$set": {"isBanned": True, "bannedAt": datetime.utcnow()}}
            )
            
            if result.matched_count > 0:
                print(f"🚫 User {user_id_to_ban} has been banned via Telegram")
                
                # Update the original message with Unban button
                if message_id and chat_id:
                    timestamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
                    unban_buttons = [[
                        {
                            "text": "👤 View Profile",
                            "url": f"https://greenhabit-backend.onrender.com/user/{user_id_to_ban}"
                        },
                        {
                            "text": "✅ Unban User",
                            "callback_data": f"unban_{user_id_to_ban}"
                        }
                    ]]
                    await edit_message_text(
                        chat_id=chat_id,
                        message_id=message_id,
                        new_text=f"🚫 *User Banned*\n\n"
                                 f"• User ID: `{user_id_to_ban}`\n"
                                 f"• Banned At: `{timestamp}`\n\n"
                                 f"_Tap 'Unban User' to reverse this action._",
                        buttons=unban_buttons
                    )
                
                return {"ok": True, "action": "user_banned", "userId": user_id_to_ban}
            else:
                print(f"⚠️ User {user_id_to_ban} not found in database")
                return {"ok": True, "action": "user_not_found"}
        
        # Handle "unban_[user_id]" callback
        if callback_data.startswith("unban_"):
            user_id_to_unban = callback_data[6:]  # Remove "unban_" prefix
            
            if not user_id_to_unban:
                raise HTTPException(status_code=400, detail="Invalid user ID")
            
            db = get_db()
            
            from telegram_notifications import answer_callback_query, edit_message_text
            await answer_callback_query(
                callback_query_id,
                text="✅ User unbanned successfully!",
                show_alert=True
            )
            
            # Remove ban from user document
            result = db.users.update_one(
                {"userId": user_id_to_unban},
                {"$set": {"isBanned": False}, "$unset": {"bannedAt": ""}}
            )
            
            if result.matched_count > 0:
                print(f"✅ User {user_id_to_unban} has been unbanned via Telegram")
                
                # Update the message with Re-Ban button
                if message_id and chat_id:
                    timestamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
                    reban_buttons = [[
                        {
                            "text": "👤 View Profile",
                            "url": f"https://greenhabit-backend.onrender.com/user/{user_id_to_unban}"
                        },
                        {
                            "text": "🚫 Ban User",
                            "callback_data": f"ban_{user_id_to_unban}"
                        }
                    ]]
                    await edit_message_text(
                        chat_id=chat_id,
                        message_id=message_id,
                        new_text=f"✅ *User Unbanned*\n\n"
                                 f"• User ID: `{user_id_to_unban}`\n"
                                 f"• Unbanned At: `{timestamp}`\n\n"
                                 f"_Tap 'Ban User' to re-ban if needed._",
                        buttons=reban_buttons
                    )
                
                return {"ok": True, "action": "user_unbanned", "userId": user_id_to_unban}
            else:
                print(f"⚠️ User {user_id_to_unban} not found in database")
                return {"ok": True, "action": "user_not_found"}
        
        return {"ok": True}
        
    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ Telegram webhook error: {e}")
        raise HTTPException(status_code=500, detail=f"Webhook processing failed: {str(e)}")


# ======================== BAN STATUS ENDPOINT ========================

@api.get("/auth/ban-status")
def get_ban_status(user_id: str = Depends(get_current_user)):
    """
    Check if the current user is banned.
    Called on app launch to enforce ban at the client level.
    
    Returns:
        isBanned: bool - Whether the user is currently banned
        appealUrl: str - Instagram URL for ban appeals

    Never answers "not banned" when it could not check: an unreachable database
    gives 503 (with Retry-After), any other failure 500. The app keeps its last
    known ban state in both cases.
    """
    try:
        db = get_db()
        user = db.users.find_one({"userId": user_id}, {"isBanned": 1})
    except HTTPException:
        raise                                   # DatabaseUnavailable → 503
    except Exception as e:
        print(f"❌ Ban status check failed: {type(e).__name__}")
        # A pymongo ConnectionFailure in the chain is turned into 503 by the
        # app-wide handler above; anything else stays a 500.
        raise HTTPException(status_code=500, detail="Could not check the ban status") from e
    is_banned = bool(user.get("isBanned", False)) if user else False
    return {
        "isBanned": is_banned,
        "appealUrl": "https://www.instagram.com/greenhabitofficial"
    }


app.include_router(api)

# v2 challenges (plain-def routes in challenge_routes.py)
from challenge_routes import router as challenge_router
app.include_router(challenge_router)



# ======================== WEB/DEEP LINK ROUTES ========================
from fastapi.responses import JSONResponse, HTMLResponse

@app.get("/.well-known/apple-app-site-association")
async def apple_app_site_association():
    """Serve AASA file for iOS Universal Links (v2 format)"""
    content = {
        "applinks": {
            "details": [
                {
                    "appIDs": ["9264X3737M.burakcpng.GreenHabit"],
                    "components": [
                        {"/": "/share/*", "comment": "Task Sharing"},
                        {"/": "/user/*",  "comment": "User Profile (Moderation)"},
                        {"/": "/join/*",  "comment": "Team join code (v2)"}
                    ]
                }
            ]
        }
    }
    return JSONResponse(content=content)


# ======================== USER PROFILE UNIVERSAL LINK ========================
# Telegram requires HTTPS URLs - iOS intercepts this via Universal Links

def _html_page_headers(script_nonce: Optional[str] = None) -> dict:
    """
    Security headers for the public HTML pages (/user/{id}, /share/{id}).
    Nothing loads from anywhere; inline <style> is allowed. A page with an
    inline script passes a per-response nonce: only that script may run.
    """
    script_src = f"; script-src 'nonce-{script_nonce}'" if script_nonce else ""
    return {
        "Content-Security-Policy": (
            "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'" + script_src
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }


def _json_for_html(value) -> str:
    """JSON that is safe inside an HTML <script> element: <, > and & are \\u-escaped."""
    import json
    return (json.dumps(value)
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


@app.get("/user/{user_id}", response_class=HTMLResponse)
def user_profile_redirect(user_id: str):
    """
    Universal Link endpoint for user profiles.

    iOS: Universal Links intercept this → opens ProfileView(userId:)
    Browser: Shows HTML fallback with deep link button

    Security: user_id comes straight from the URL. It is URL-encoded into the
    deep link, HTML-escaped for the href, and handed to the redirect script as
    JSON data (never interpolated into script code). A per-response CSP nonce
    is the only way any script runs on this page.
    """
    import secrets
    from html import escape as _esc
    from urllib.parse import quote as _url_quote

    deep_link = f"greenhabit://user?id={_url_quote(str(user_id), safe='')}"
    href = _esc(deep_link, quote=True)
    link_json = _json_for_html({"deepLink": deep_link})
    nonce = secrets.token_urlsafe(16)

    html_content = f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>View Profile • GreenHabit</title>
        <style>
            :root {{
                --bg-color: #0b1c2d;
                --text-primary: #FFFFFF;
                --accent: #00E676;
            }}
            body {{
                margin: 0;
                padding: 40px 20px;
                background-color: var(--bg-color);
                color: var(--text-primary);
                font-family: -apple-system, BlinkMacSystemFont, sans-serif;
                display: flex;
                flex-direction: column;
                align-items: center;
                justify-content: center;
                min-height: 100vh;
                text-align: center;
            }}
            .logo {{ font-size: 64px; margin-bottom: 20px; }}
            h1 {{ font-size: 24px; margin-bottom: 16px; }}
            p {{ color: rgba(255,255,255,0.6); margin-bottom: 24px; }}
            .btn {{
                display: inline-block;
                padding: 16px 32px;
                background: var(--accent);
                color: #000;
                text-decoration: none;
                border-radius: 12px;
                font-weight: 600;
            }}
        </style>
    </head>
    <body>
        <div class="logo">🌿</div>
        <h1>Opening GreenHabit...</h1>
        <p>If the app doesn't open, tap the button below.</p>
        <a id="openBtn" href="{href}" class="btn">Open in App</a>
        <script type="application/json" id="gh-link">{link_json}</script>
        <script nonce="{nonce}">
            // Attempt custom scheme redirect via JS (meta-refresh is blocked by iOS Safari)
            setTimeout(function() {{
                var data = JSON.parse(document.getElementById("gh-link").textContent);
                window.location.href = data.deepLink;
            }}, 300);
        </script>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content, headers=_html_page_headers(script_nonce=nonce))

# The share page has no scripts, images or fonts: only inline <style> is allowed.
_SHARE_PAGE_HEADERS = _html_page_headers()

# Static status pages: placeholders are filled only from the fixed strings
# below, never from the URL or the database.
_SHARE_STATUS_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="robots" content="noindex">
    <title>__TITLE__ • GreenHabit</title>
    <style>
        body { margin: 0; padding: 40px 20px; min-height: 100vh; display: flex; flex-direction: column;
               align-items: center; justify-content: center; text-align: center;
               background: #0b1c2d; color: #fff; font-family: -apple-system, BlinkMacSystemFont, sans-serif; }
        p { color: rgba(255,255,255,0.6); }
    </style>
</head>
<body>
    <div style="font-size: 64px">🌿</div>
    <h1>__HEADING__</h1>
    <p>__MESSAGE__</p>
</body>
</html>
"""

_SHARE_STATUS_TEXT = {
    404: ("Link not found", "This link doesn't exist", "It may have been mistyped or removed."),
    503: ("Temporarily unavailable", "We can't load this right now", "Please try again in a moment."),
    500: ("Something went wrong", "Something went wrong", "Please try again later."),
}


def _share_status_page(status: int) -> HTMLResponse:
    title, heading, message = _SHARE_STATUS_TEXT[status]
    html = (_SHARE_STATUS_HTML.replace("__TITLE__", title)
            .replace("__HEADING__", heading).replace("__MESSAGE__", message))
    headers = dict(_SHARE_PAGE_HEADERS)
    if status == 503:
        headers["Retry-After"] = str(RETRY_AFTER_SECONDS)
    return HTMLResponse(content=html, status_code=status, headers=headers)


def _share_not_found_page() -> HTMLResponse:
    return _share_status_page(404)


# ======================== TEAM JOIN LINK (v2 M7) ========================
# https://<backend>/join/<CODE>: with the app installed, iOS opens it through the
# Universal Link (AASA above). Otherwise this page shows the code to type in the
# app and an App Store link. It never looks the code up: the page is the same
# for valid and unknown codes, so it can't be used to probe codes. Only the
# normalized code (fixed alphabet) is put in the HTML.

_DEFAULT_APP_STORE_ID = "6758354350"

_JOIN_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="robots" content="noindex">
    <title>Join a team • GreenHabit</title>
    <meta property="og:title" content="Join my team on GreenHabit">
    __SMART_BANNER__
    <style>
        body { margin: 0; padding: 40px 20px; min-height: 100vh; box-sizing: border-box; display: flex;
               flex-direction: column; align-items: center; justify-content: center; text-align: center;
               background: #0b1c2d; color: #fff; font-family: -apple-system, BlinkMacSystemFont, sans-serif; }
        main { width: 100%; max-width: 400px; }
        p { color: rgba(255,255,255,0.65); line-height: 1.5; }
        .code { font: 600 34px ui-monospace, SFMono-Regular, Menlo, monospace; letter-spacing: 4px;
                background: rgba(255,255,255,0.08); border-radius: 16px; padding: 18px 12px; margin: 24px 0;
                user-select: all; -webkit-user-select: all; }
        .btn { display: block; padding: 16px; border-radius: 16px; font-size: 17px; font-weight: 600;
               text-decoration: none; margin-bottom: 14px; }
        .primary { background: #00E676; color: #0b1c2d; }
        .secondary { background: rgba(255,255,255,0.1); color: #fff; }
    </style>
</head>
<body>
<main>
    <div style="font-size: 64px">🌿</div>
    <h1>Join a team on GreenHabit</h1>
    <p>Open GreenHabit, go to the Team tab and enter this code:</p>
    <div class="code" aria-label="Join code __CODE_SPOKEN__">__CODE_DISPLAY__</div>
    <a class="btn primary" href="greenhabit://join/__CODE__">Open in GreenHabit</a>
    <a class="btn secondary" href="__APP_STORE_URL__">Download on the App Store</a>
    <p>Don't have the app yet? Install it, sign in, then enter the code.</p>
</main>
</body>
</html>
"""


def _join_page_html(code: str) -> str:
    """The page for a normalized code (A–Z and 2–9 only, so nothing to escape)."""
    from html import escape as _esc
    app_store_id = os.getenv("APP_STORE_ID", "").strip() or _DEFAULT_APP_STORE_ID
    if not app_store_id.isdigit():
        app_store_id = _DEFAULT_APP_STORE_ID
    store_url = f"https://apps.apple.com/app/id{app_store_id}"
    universal = f"https://greenhabit-backend.onrender.com/join/{code}"
    banner = f'<meta name="apple-itunes-app" content="app-id={app_store_id}, app-argument={_esc(universal, quote=True)}">'
    return (_JOIN_PAGE_HTML
            .replace("__SMART_BANNER__", banner)
            .replace("__CODE_DISPLAY__", f"{code[:4]}-{code[4:]}")
            .replace("__CODE_SPOKEN__", " ".join(code))
            .replace("__CODE__", code)
            .replace("__APP_STORE_URL__", store_url))


@app.get("/join/{raw_code}", response_class=HTMLResponse)
def team_join_landing_page(raw_code: str):
    """Fallback page for a team join link opened outside the app."""
    from team_system import normalize_join_code
    code = normalize_join_code(raw_code)
    if not code:
        return _share_not_found_page()
    headers = dict(_SHARE_PAGE_HEADERS)
    headers["Cache-Control"] = "no-store"        # a code can be regenerated or disabled
    return HTMLResponse(content=_join_page_html(code), headers=headers)


@app.get("/share/{share_id}", response_class=HTMLResponse)
def share_landing_page(share_id: str):
    """HTML Landing Page for when link is opened in browser"""
    try:
        db = get_db()
        task = db.shared_tasks.find_one({"shareId": share_id})
        if not task:
            return _share_not_found_page()

        # v2 step 1 security: every value below ends up in HTML, so each one is
        # escaped here (database values AND the share_id path segment). The
        # template itself only interpolates these escaped variables.
        from html import escape as _esc
        from urllib.parse import quote as _url_quote

        raw_title = task.get('title', 'Task')
        raw_details = task.get('details', 'Join me on GreenHabit!')
        safe_share_id = _url_quote(str(share_id), safe="")

        title = _esc(str(raw_title), quote=True)
        details = _esc(str(raw_details), quote=True)
        ios_url = _esc(f"greenhabit://share?id={safe_share_id}", quote=True)  # Fallback custom scheme
        universal_url = _esc(f"https://greenhabit-backend.onrender.com/share/{safe_share_id}", quote=True)

        app_store_id = _esc(os.getenv("APP_STORE_ID", ""), quote=True)
        smart_banner_tag = f'<meta name="apple-itunes-app" content="app-id={app_store_id}, app-argument={universal_url}">' if app_store_id else ""

        html_content = f"""
        <!DOCTYPE html>
        <html lang="en">
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
            
            <title>{title} • GreenHabit</title>
            <meta property="og:title" content="{title}">
            <meta property="og:description" content="Join me on GreenHabit!">
            {smart_banner_tag}
            
            <style>
                :root {{
                    --bg-color: #0b1c2d;
                    --card-bg: rgba(255, 255, 255, 0.08);
                    --text-primary: #FFFFFF;
                    --text-secondary: rgba(255, 255, 255, 0.6);
                    --accent: #00E676;
                    --accent-dim: rgba(0, 230, 118, 0.15);
                }}
                
                body {{
                    margin: 0;
                    padding: 0;
                    background-color: var(--bg-color);
                    color: var(--text-primary);
                    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
                    display: flex;
                    flex-direction: column;
                    align-items: center;
                    justify-content: center;
                    min-height: 100vh;
                    -webkit-font-smoothing: antialiased;
                }}
                
                .container {{
                    width: 90%;
                    max-width: 400px;
                    text-align: center;
                    padding: 40px 24px;
                }}
                
                .logo {{
                    width: 80px;
                    height: 80px;
                    background: linear-gradient(135deg, #00E676 0%, #00B359 100%);
                    border-radius: 22px;
                    margin: 0 auto 32px;
                    box-shadow: 0 12px 24px rgba(0, 230, 118, 0.2);
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    font-size: 40px;
                }}
                
                h1 {{
                    font-size: 28px;
                    font-weight: 700;
                    margin: 0 0 12px;
                    letter-spacing: -0.5px;
                    line-height: 1.2;
                }}
                
                .badge {{
                    display: inline-block;
                    background: var(--accent-dim);
                    color: var(--accent);
                    padding: 6px 14px;
                    border-radius: 100px;
                    font-size: 14px;
                    font-weight: 600;
                    margin-bottom: 24px;
                }}
                
                p {{
                    font-size: 16px;
                    line-height: 1.5;
                    color: var(--text-secondary);
                    margin: 0 0 40px;
                }}
                
                .btn {{
                    display: block;
                    width: 100%;
                    padding: 16px;
                    border-radius: 16px;
                    font-size: 17px;
                    font-weight: 600;
                    text-decoration: none;
                    transition: transform 0.1s ease, opacity 0.2s;
                    box-sizing: border-box;
                    cursor: pointer;
                    margin-bottom: 16px;
                }}
                
                .btn:active {{
                    transform: scale(0.98);
                }}
                
                .btn-primary {{
                    background: var(--accent);
                    color: #003b1c;
                    box-shadow: 0 4px 12px rgba(0, 230, 118, 0.3);
                }}
                
                .btn-secondary {{
                    background: var(--card-bg);
                    color: var(--text-primary);
                    backdrop-filter: blur(10px);
                    -webkit-backdrop-filter: blur(10px);
                }}

                .footer {{
                    margin-top: 40px;
                    font-size: 13px;
                    color: var(--text-secondary);
                    opacity: 0.5;
                }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="logo">🌿</div>
                
                <h1>{title}</h1>
                
                <p>{details}</p>
                
                <a href="{ios_url}" class="btn btn-primary">Open in GreenHabit</a>
                <a href="#" class="btn btn-secondary">Download on App Store</a>
                
                <div class="footer">GreenHabit • Sustainable Living</div>
            </div>
        </body>
        </html>
        """
        return HTMLResponse(content=html_content, headers=_SHARE_PAGE_HEADERS)
    except Exception as e:
        # Only a missing record is "not found" (handled above). Anything else is
        # a server-side problem: 503 when the database is unreachable, else 500.
        # The page is generic; the error type is logged, never shown.
        print(f"⚠️ Share page error ({type(e).__name__})")
        return _share_status_page(503 if is_database_unavailable(e) else 500)

import math
import os
import threading
import time
from datetime import datetime
from fastapi import HTTPException
from pymongo import MongoClient
from pymongo.errors import ConnectionFailure

_mongo_client = None
_db = None

# Connection state. Nothing is cached until the database has answered a ping:
# a failed attempt leaves _mongo_client/_db as None so a later request retries.
_last_failure_at = None          # time.monotonic() of the last failed attempt
RETRY_AFTER_SECONDS = 5          # no new attempt sooner than this after a failure
_connect_lock = threading.Lock() # one connection attempt at a time (threadpool endpoints)

DB_UNAVAILABLE_DETAIL = "Database temporarily unavailable. Please try again shortly."


class DatabaseUnavailable(HTTPException):
    """
    The database can't be reached (now or during the retry backoff). It is an
    HTTPException (503 + Retry-After) so endpoints that re-raise HTTPException
    pass it through unchanged; server.py also maps a 500 raised *because of* it
    (or because of a pymongo ConnectionFailure) to the same 503.
    """

    def __init__(self, retry_after: int = RETRY_AFTER_SECONDS):
        super().__init__(
            status_code=503,
            detail=DB_UNAVAILABLE_DETAIL,
            headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
        )


def is_database_unavailable(exc: BaseException) -> bool:
    """True if exc, or any exception it was raised from/during, means the DB is unreachable."""
    seen = 0
    while exc is not None and seen < 20:
        if isinstance(exc, (DatabaseUnavailable, ConnectionFailure)):
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


def _now() -> float:
    return time.monotonic()


def get_db():
    """
    The shared database handle, connecting on first use.

    - Cached only after a successful ping; a failure is never cached as a handle.
    - After a failure, requests within RETRY_AFTER_SECONDS fail fast with
      DatabaseUnavailable (503) instead of each trying to connect again; the
      first request after that window retries.
    - Once connected, pymongo reconnects by itself; operations during an outage
      raise ConnectionFailure subclasses, which server.py turns into 503.
    """
    global _mongo_client, _db, _last_failure_at
    if _db is not None:
        return _db

    mongo_url = os.getenv("MONGO_URL")
    db_name = os.getenv("DB_NAME", "GreenHabit_db")
    if not mongo_url:
        raise HTTPException(status_code=500, detail="Database configuration missing")

    with _connect_lock:
        if _db is not None:                      # another thread connected meanwhile
            return _db

        if _last_failure_at is not None:
            remaining = RETRY_AFTER_SECONDS - (_now() - _last_failure_at)
            if remaining > 0:
                raise DatabaseUnavailable(retry_after=remaining)

        client = None
        try:
            client = MongoClient(
                mongo_url,
                serverSelectionTimeoutMS=3000,
                connectTimeoutMS=3000,
                maxPoolSize=10,
                retryWrites=True,
            )
            client.admin.command("ping")
        except Exception as e:
            _last_failure_at = _now()
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            # Type only: the message can contain the host or connection string details.
            print(f"❌ MongoDB connection failed ({type(e).__name__}); next attempt in {RETRY_AFTER_SECONDS}s")
            raise DatabaseUnavailable() from e

        _mongo_client = client
        _db = client[db_name]
        _last_failure_at = None
        print("✅ MongoDB connection established")
        return _db


def sanitize_doc(doc):
    if doc and "_id" in doc:
        if "id" not in doc:
            doc["id"] = str(doc["_id"])
        del doc["_id"]
    date_fields = ["createdAt", "updatedAt", "completedAt"]
    for field in date_fields:
        if field in doc and doc[field] is not None:
            if isinstance(doc[field], datetime):
                doc[field] = doc[field].replace(microsecond=0).isoformat() + "Z"
    return doc


def sanitize_docs(docs):
    return [sanitize_doc(doc) for doc in docs]

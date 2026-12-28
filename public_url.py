"""
The server's public address (2.1: moved to Render Frankfurt).

  PUBLIC_BASE_URL  the address in links we hand out (join pages, Telegram
                   "View Profile"). Default: the Frankfurt service.
  REDIRECT_TO      set only on the old Oregon service: every request gets a
                   308 to the same path and query there (method and body kept),
                   except the Apple app-site-association file (Apple's CDN
                   doesn't follow redirects, and old links must keep opening
                   the app) and /healthz. In this mode the server never opens
                   the database.

Both must be exactly https://<host>, nothing after the host; anything else is
ignored (PUBLIC_BASE_URL falls back to the default, REDIRECT_TO to "off").
Read on each call, so a change on Render applies after the restart it causes.
"""

import os
import re
from typing import Optional

DEFAULT_PUBLIC_BASE_URL = "https://greenhabit-backend-eu.onrender.com"
REDIRECT_EXEMPT_PATHS = frozenset({"/.well-known/apple-app-site-association", "/.well-known/assetlinks.json",
                                   "/healthz"})   # Android verifies assetlinks without following redirects

_ORIGIN_RE = re.compile(r"^https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def _origin(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip().rstrip("/").lower()
    return value if _ORIGIN_RE.match(value) else None


def public_base_url() -> str:
    return _origin(os.getenv("PUBLIC_BASE_URL")) or DEFAULT_PUBLIC_BASE_URL


def redirect_target() -> Optional[str]:
    """The origin to send everything to, or None (normal service)."""
    return _origin(os.getenv("REDIRECT_TO"))


def redirect_url(target: str, path: str, query: str) -> str:
    return f"{target}{path}" + (f"?{query}" if query else "")

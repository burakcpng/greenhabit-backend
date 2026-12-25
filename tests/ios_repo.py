"""Where the iOS repo is on this machine, for the parity tests.

Two local layouts are supported:
  - side by side:   <dir>/greenhabit-backend and <dir>/GreenHabit (~/Developer)
  - nested (older): <ios repo>/GREENHABİTBACK

IOS_ROOT is None when neither is there (CI, Render); the parity tests skip then.
"""

import os

BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PARENT = os.path.dirname(BACKEND_ROOT)


def _is_ios_repo(path: str) -> bool:
    return os.path.isdir(os.path.join(path, "GreenHabit.xcodeproj"))


def find_ios_root():
    for candidate in (os.path.join(_PARENT, "GreenHabit"), _PARENT):
        if _is_ios_repo(candidate):
            return candidate
    return None


IOS_ROOT = find_ios_root()


def ios_path(*parts: str):
    """A path inside the iOS repo, or None when the repo isn't found."""
    return os.path.join(IOS_ROOT, *parts) if IOS_ROOT else None

"""
Interim task points (v2 step 1).

Points no longer come from CO₂. Until the challenge model exists, a task or
habit carries an integer `points` value that the server clamps to 1-10.
Every place that writes `points` into a task, habit or share goes through
clamp_points, so no client value can push a score outside this range.
"""

from typing import Any

MIN_POINTS = 1
MAX_POINTS = 10
DEFAULT_POINTS = 3


def clamp_points(value: Any) -> int:
    """Return value clamped to MIN_POINTS..MAX_POINTS; DEFAULT_POINTS when missing or unusable."""
    if value is None or isinstance(value, bool):
        return DEFAULT_POINTS
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_POINTS
    return max(MIN_POINTS, min(MAX_POINTS, number))

"""
Interim task points (v2 step 1).

Points no longer come from CO₂. Until the challenge model exists, a task or
habit carries an integer `points` value that the server clamps to 1-10.
Every place that writes `points` into a task, habit or share goes through
clamp_points, so no client value can push a score outside this range.
"""

from typing import Any, Optional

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


def resolve_share_points(db, sender_id: str, task_id: Optional[str], client_points: Any) -> int:
    """
    Points for a share (friend share, team share or share link).

    When the share names a source task (`task_id`) that belongs to the sender,
    the task's stored points are used; the client's value is ignored. Otherwise
    the client's value is only accepted inside the 1-10 range. Either way the
    result is clamped, so old task documents with larger values cannot leak out.
    """
    if task_id:
        task = db.tasks.find_one({"id": task_id, "userId": sender_id}, {"points": 1})
        if task:
            return clamp_points(task.get("points"))
    return clamp_points(client_points)

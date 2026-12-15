"""Event logging with a fixed, validated schema.

Every event written to ``robots/{id}/events`` has the shape
``{ "type": str, "detail": {...}, "created_at": <ts> }``. The ``detail`` keys
are fixed per type and all required; :meth:`EventLog.log` rejects a wrong key
set so a typo fails loudly in tests rather than shipping a malformed document.
``error`` detail fields carry a short one-line message, never a stack trace.
"""

from __future__ import annotations

from typing import Any

from .store import utcnow

# type -> exact set of required detail keys.
EVENT_SCHEMA: dict[str, set[str]] = {
    "state_change": {"from", "to", "seq"},
    "bump": {"state", "seq"},
    "reading_gap": {"expected_seq", "got_seq", "missing"},
    "robot_offline": {"last_seq"},
    "robot_online": {"offline_seconds"},
    "manual_drive_timeout": {"last_direction"},
    "schedule_started": {"schedule_id", "planned_time", "duration_min"},
    "schedule_finished": {"schedule_id", "ran_min"},
    "schedule_invalid": {"schedule_id", "error"},
    "camera_error": {"event_id", "error"},
    "upload_error": {"event_id", "error"},
}


class EventLog:
    def __init__(self, store: Any) -> None:
        self._store = store

    def log(self, type_: str, **detail: Any) -> None:
        """Validate the detail keys for ``type_`` and write the event."""
        expected = EVENT_SCHEMA.get(type_)
        if expected is None:
            raise ValueError(f"unknown event type: {type_!r}")
        keys = set(detail)
        if keys != expected:
            raise ValueError(
                f"event {type_!r} detail keys {sorted(keys)} != required {sorted(expected)}"
            )
        self._store.add_event({"type": type_, "detail": detail, "created_at": utcnow()})

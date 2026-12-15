"""Tests for the event schema validator — one case per event type."""

from __future__ import annotations

import pytest

from backend.events import EVENT_SCHEMA, EventLog


VALID = {
    "state_change": {"from": "PATROL", "to": "SEEK", "seq": 1042},
    "bump": {"state": "PATROL", "seq": 1042},
    "reading_gap": {"expected_seq": 1042, "got_seq": 1044, "missing": 2},
    "robot_offline": {"last_seq": 1042},
    "robot_online": {"offline_seconds": 4.2},
    "manual_drive_timeout": {"last_direction": "FORWARD"},
    "schedule_started": {"schedule_id": "s1", "planned_time": "10:00", "duration_min": 20},
    "schedule_finished": {"schedule_id": "s1", "ran_min": 20.0},
    "schedule_invalid": {"schedule_id": "s1", "error": "bad time"},
    "camera_error": {"event_id": "purify-1", "error": "no device"},
    "upload_error": {"event_id": "purify-1", "error": "upload failed"},
}


def test_every_schema_type_has_a_fixture():
    assert set(VALID) == set(EVENT_SCHEMA)


@pytest.mark.parametrize("type_,detail", list(VALID.items()))
def test_valid_event_is_written(fake_store, type_, detail):
    EventLog(fake_store).log(type_, **detail)
    assert fake_store.events[-1] == {
        "type": type_, "detail": detail, "created_at": fake_store.events[-1]["created_at"]
    }


@pytest.mark.parametrize("type_,detail", list(VALID.items()))
def test_missing_key_is_rejected(fake_store, type_, detail):
    if not detail:
        pytest.skip("no keys to drop")
    partial = dict(detail)
    partial.pop(next(iter(partial)))
    with pytest.raises(ValueError):
        EventLog(fake_store).log(type_, **partial)
    assert fake_store.events == []


def test_extra_key_is_rejected(fake_store):
    with pytest.raises(ValueError):
        EventLog(fake_store).log("bump", state="PATROL", seq=1, unexpected=True)


def test_unknown_type_is_rejected(fake_store):
    with pytest.raises(ValueError):
        EventLog(fake_store).log("explosion", boom=True)

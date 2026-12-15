"""Tests for schedule firing: DST, no double-run, overlap, auto-STOP skip."""

from __future__ import annotations

from zoneinfo import ZoneInfo

from backend.scheduler import Scheduler
from backend.state import AppState

from .conftest import utc

TORONTO = ZoneInfo("America/Toronto")
ALL_DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]


def make_scheduler(fake_store, state=None):
    sent: list[str] = []
    sched = Scheduler(fake_store, lambda m, **k: sent.append(m) or True, state or AppState(), TORONTO)
    return sched, sent


def schedule(**overrides):
    base = {"enabled": True, "days": ALL_DAYS, "time": "09:00", "duration_min": 30}
    base.update(overrides)
    return base


def actions(fake_store):
    return [e["type"] for e in fake_store.events]


# -- DST correctness ---------------------------------------------------------
# "09:00" local must fire at 14:00 UTC in winter (EST) and 13:00 UTC in summer (EDT).


def test_fires_at_correct_utc_instant_in_winter(fake_store):
    sched, sent = make_scheduler(fake_store)
    sched.update_schedules([("s1", schedule())])
    sched.tick(now=utc(2025, 1, 15, 13, 0))  # 08:00 EST, too early
    assert sent == []
    sched.tick(now=utc(2025, 1, 15, 14, 0))  # 09:00 EST
    assert sent == ["PATROL"]


def test_fires_at_correct_utc_instant_in_summer(fake_store):
    sched, sent = make_scheduler(fake_store)
    sched.update_schedules([("s1", schedule())])
    sched.tick(now=utc(2025, 7, 16, 12, 0))  # 08:00 EDT, too early
    assert sent == []
    sched.tick(now=utc(2025, 7, 16, 13, 0))  # 09:00 EDT
    assert sent == ["PATROL"]


# -- no double-run -----------------------------------------------------------


def test_never_fires_twice_same_day(fake_store):
    sched, sent = make_scheduler(fake_store)
    sched.update_schedules([("s1", schedule())])
    sched.tick(now=utc(2025, 1, 15, 14, 0))
    sched.tick(now=utc(2025, 1, 15, 14, 1))
    assert sent == ["PATROL"]


def test_fires_again_next_day(fake_store):
    sched, sent = make_scheduler(fake_store)
    sched.update_schedules([("s1", schedule())])
    sched.tick(now=utc(2025, 1, 15, 14, 0))
    sched.tick(now=utc(2025, 1, 16, 14, 0))
    assert sent == ["PATROL", "PATROL"]


def test_missed_run_is_not_made_up(fake_store):
    sched, sent = make_scheduler(fake_store)
    sched.update_schedules([("s1", schedule())])
    sched.tick(now=utc(2025, 1, 15, 17, 0))  # 12:00 EST, well outside the 2-min window
    assert sent == []


# -- filters -----------------------------------------------------------------


def test_disabled_schedule_does_not_fire(fake_store):
    sched, sent = make_scheduler(fake_store)
    sched.update_schedules([("s1", schedule(enabled=False))])
    sched.tick(now=utc(2025, 1, 15, 14, 0))
    assert sent == []


def test_wrong_day_does_not_fire(fake_store):
    sched, sent = make_scheduler(fake_store)
    sched.update_schedules([("s1", schedule(days=["MON"]))])  # Jan 15 2025 is a Wednesday
    sched.tick(now=utc(2025, 1, 15, 14, 0))
    assert sent == []


def test_invalid_schedule_is_logged_and_ignored(fake_store):
    sched, sent = make_scheduler(fake_store)
    sched.update_schedules([("bad", {"enabled": True, "days": ["MON"], "time": "9h", "duration_min": 0})])
    assert "schedule_invalid" in actions(fake_store)
    sched.tick(now=utc(2025, 1, 15, 14, 0))
    assert sent == []


# -- STOP + overlap ----------------------------------------------------------


def test_stop_fires_after_duration(fake_store):
    sched, sent = make_scheduler(fake_store)
    sched.update_schedules([("s1", schedule(duration_min=30))])
    sched.tick(now=utc(2025, 1, 15, 14, 0))   # START
    sched.tick(now=utc(2025, 1, 15, 14, 29))  # not yet
    sched.tick(now=utc(2025, 1, 15, 14, 31))  # STOP
    assert sent == ["PATROL", "STOP"]


def test_stop_skipped_if_person_took_over(fake_store):
    state = AppState()
    sched, sent = make_scheduler(fake_store, state)
    sched.update_schedules([("s1", schedule(duration_min=30))])
    sched.tick(now=utc(2025, 1, 15, 14, 0))
    state.mark_manual_command(utc(2025, 1, 15, 14, 10))  # person sent a command after START
    sched.tick(now=utc(2025, 1, 15, 14, 31))
    assert sent == ["PATROL"]  # STOP skipped because a person took over
    finished = [e for e in fake_store.events if e["type"] == "schedule_finished"]
    assert finished and finished[-1]["detail"]["schedule_id"] == "s1"


def test_overlapping_schedule_cancels_earlier_stop(fake_store):
    sched, sent = make_scheduler(fake_store)
    sched.update_schedules([
        ("early", schedule(time="09:00", duration_min=60)),
        ("late", schedule(time="09:01", duration_min=60)),
    ])
    sched.tick(now=utc(2025, 1, 15, 14, 0))    # early START (STOP would be 15:00)
    sched.tick(now=utc(2025, 1, 15, 14, 1))    # late START cancels early's pending STOP
    sched.tick(now=utc(2025, 1, 15, 15, 0, 1)) # early STOP time: must NOT fire
    sched.tick(now=utc(2025, 1, 15, 15, 1, 1)) # late STOP time: fires
    assert sent == ["PATROL", "PATROL", "STOP"]

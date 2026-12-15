"""Tests for telemetry: autonomous-only PURIFY dispatch and event shapes."""

from __future__ import annotations

from backend.state import AppState
from backend.telemetry import Telemetry

from .conftest import Clock, FakeStore


def make_telemetry(on_purify, state):
    return Telemetry(FakeStore(), state, on_purify, ai_min_interval_s=30, monotonic=Clock())


def reading(seq, state, **extra):
    base = {"seq": seq, "state": state, "aq_in": 50, "aq_out": 40,
            "temp_c": 22.0, "hum_pct": 45.0, "bump": False}
    base.update(extra)
    return base


def test_autonomous_purify_dispatches_ai():
    fired = []
    state = AppState()  # manual_purify defaults False
    tel = make_telemetry(lambda r, ts, b: fired.append(ts), state)
    tel.handle(reading(1, "PATROL"))
    tel.handle(reading(2, "PURIFY"))
    assert len(fired) == 1


def test_manual_purify_does_not_dispatch_ai():
    fired = []
    state = AppState()
    state.set_resume("PATROL", manual_purify=True)  # robot is in MANUAL_PURIFY
    tel = make_telemetry(lambda r, ts, b: fired.append(ts), state)
    tel.handle(reading(1, "PATROL"))
    tel.handle(reading(2, "PURIFY"))
    assert fired == []


def test_events_use_required_detail_shapes():
    store = FakeStore()
    tel = Telemetry(store, AppState(), lambda *a: None, ai_min_interval_s=30, monotonic=Clock())
    tel.handle(reading(1, "PATROL"))
    tel.handle(reading(4, "SEEK", bump=True))  # seq jumped 1 -> 4, plus a bump + state change

    by_type = {e["type"]: e["detail"] for e in store.events}
    assert by_type["state_change"] == {"from": "PATROL", "to": "SEEK", "seq": 4}
    assert by_type["bump"] == {"state": "SEEK", "seq": 4}
    assert by_type["reading_gap"] == {"expected_seq": 2, "got_seq": 4, "missing": 2}


def test_lower_seq_is_not_a_gap():
    store = FakeStore()
    tel = Telemetry(store, AppState(), lambda *a: None, ai_min_interval_s=30, monotonic=Clock())
    tel.handle(reading(1000, "PATROL"))
    tel.handle(reading(1, "PATROL"))  # embedded restarted
    assert not any(e["type"] == "reading_gap" for e in store.events)

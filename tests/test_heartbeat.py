"""Tests for the heartbeat writer and robot online/offline detection."""

from __future__ import annotations

from backend.heartbeat import Heartbeat
from backend.state import AppState

from .conftest import Clock


def make(fake_store, clock):
    state = AppState(monotonic=clock)
    hb = Heartbeat(fake_store, state, heartbeat_interval_s=5, offline_timeout_s=3, monotonic=clock)
    return hb, state


def event_types(fake_store):
    return [e["type"] for e in fake_store.events]


def test_heartbeat_writes_pi_last_seen(fake_store):
    clock = Clock(1000)
    hb, _ = make(fake_store, clock)
    hb.tick()
    assert any("pi_last_seen" in u for u in fake_store.robot_updates)


def test_no_online_event_before_any_reading(fake_store):
    clock = Clock(1000)
    hb, _ = make(fake_store, clock)
    hb.tick()
    assert event_types(fake_store) == []


def test_online_offline_transitions(fake_store):
    clock = Clock(1000)
    hb, state = make(fake_store, clock)

    state.mark_reading()
    clock.advance(1)
    hb.tick()  # fresh reading -> online

    clock.advance(5)
    hb.tick()  # 6s since reading -> offline

    state.mark_reading()
    clock.advance(1)
    hb.tick()  # reading resumed -> online

    assert event_types(fake_store) == ["robot_online", "robot_offline", "robot_online"]

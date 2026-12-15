"""Tests for command validation, ordering, expiry, exactly-once, resume_state."""

from __future__ import annotations

from datetime import timedelta

from backend.commands import CommandProcessor, validate_command
from backend.state import AppState

from .conftest import utc


# -- validation --------------------------------------------------------------


def test_validate_unknown_type_is_rejected():
    spec = validate_command("DANCE", {})
    assert not spec.ok and "unknown" in spec.message


def test_validate_start_stop_ok():
    assert validate_command("START", {}).ok
    assert validate_command("STOP", {}).ok


def test_validate_manual_purify_ok():
    # Fan is fixed at 100; any params.fan is ignored.
    assert validate_command("MANUAL_PURIFY", {}).ok
    assert validate_command("MANUAL_PURIFY", {"fan": 37}).ok


# -- helpers -----------------------------------------------------------------


def make_processor(fake_store, send, *, now, state=None, retries=1):
    return CommandProcessor(
        fake_store, send, state or AppState(), now_fn=lambda: now, retries=retries
    )


def doc(doc_id, cmd_type, created_at, params=None, status="pending"):
    return (doc_id, {"type": cmd_type, "params": params or {}, "created_at": created_at, "status": status})


def recorder():
    sent = []
    return sent, (lambda mode, **kw: sent.append(mode) or True)


# -- ordering & expiry -------------------------------------------------------


def test_commands_processed_in_created_at_order(fake_store):
    sent, send = recorder()
    proc = make_processor(fake_store, send, now=utc(2025, 1, 1, 12, 0, 5))
    proc.process_snapshot([
        doc("b", "STOP", utc(2025, 1, 1, 12, 0, 3)),
        doc("a", "START", utc(2025, 1, 1, 12, 0, 1)),  # out of order on purpose
    ])
    assert sent == ["PATROL", "STOP"]  # START resumes default PATROL


def test_command_older_than_last_applied_is_expired(fake_store):
    sent, send = recorder()
    proc = make_processor(fake_store, send, now=utc(2025, 1, 1, 12, 0, 5))
    proc.process_snapshot([doc("new", "STOP", utc(2025, 1, 1, 12, 0, 4))])
    proc.process_snapshot([doc("old", "START", utc(2025, 1, 1, 12, 0, 2))])
    assert sent == ["STOP"]
    assert dict(fake_store.commands)["old"]["status"] == "expired"


def test_stale_command_is_expired(fake_store):
    sent, send = recorder()
    now = utc(2025, 1, 1, 12, 0, 30)
    proc = make_processor(fake_store, send, now=now)
    proc.process_snapshot([doc("x", "START", now - timedelta(seconds=20))])
    assert sent == []
    assert fake_store.commands[0][1]["status"] == "expired"


def test_stop_never_expires_by_age(fake_store):
    # Safety: a late STOP (60s old) still stops the robot.
    sent, send = recorder()
    now = utc(2025, 1, 1, 12, 0, 30)
    proc = make_processor(fake_store, send, now=now)
    proc.process_snapshot([doc("s", "STOP", now - timedelta(seconds=60))])
    assert sent == ["STOP"]
    assert fake_store.commands[0][1]["status"] == "done"


def test_stop_still_respects_ordering(fake_store):
    # A STOP older than a newer command we already applied does NOT fire,
    # so a fresh START is not undone by a stale STOP.
    sent, send = recorder()
    proc = make_processor(fake_store, send, now=utc(2025, 1, 1, 12, 0, 30))
    proc.process_snapshot([doc("start", "START", utc(2025, 1, 1, 12, 0, 20))])
    proc.process_snapshot([doc("oldstop", "STOP", utc(2025, 1, 1, 12, 0, 10))])
    assert sent == ["PATROL"]
    assert dict(fake_store.commands)["oldstop"]["status"] == "expired"


def test_unresolved_server_timestamp_is_skipped(fake_store):
    sent, send = recorder()
    proc = make_processor(fake_store, send, now=utc(2025, 1, 1, 12, 0, 1))
    proc.process_snapshot([("ts", {"type": "START", "created_at": None, "status": "pending"})])
    assert sent == [] and fake_store.commands == []


# -- exactly-once ------------------------------------------------------------


def test_command_applied_at_most_once(fake_store):
    sent, send = recorder()
    proc = make_processor(fake_store, send, now=utc(2025, 1, 1, 12, 0, 1))
    d = doc("dup", "START", utc(2025, 1, 1, 12, 0, 0))
    for _ in range(3):
        proc.process_snapshot([d])
    assert sent == ["PATROL"]


# -- retry / failure ---------------------------------------------------------


def test_send_false_retries_once_then_failed(fake_store):
    calls = []
    proc = make_processor(fake_store, lambda mode, **kw: calls.append(mode) or False,
                          now=utc(2025, 1, 1, 12, 0, 1))
    proc.process_snapshot([doc("f", "START", utc(2025, 1, 1, 12, 0, 0))])
    assert calls == ["PATROL", "PATROL"]  # original + 1 retry
    assert fake_store.commands[0][1]["status"] == "failed"


def test_send_succeeds_on_retry(fake_store):
    results = iter([False, True])
    proc = make_processor(fake_store, lambda mode, **kw: next(results),
                          now=utc(2025, 1, 1, 12, 0, 1))
    proc.process_snapshot([doc("r", "START", utc(2025, 1, 1, 12, 0, 0))])
    assert fake_store.commands[0][1]["status"] == "done"


# -- resume_state ------------------------------------------------------------


def test_start_resumes_patrol_on_first_boot(fake_store):
    sent, send = recorder()
    proc = make_processor(fake_store, send, now=utc(2025, 1, 1, 12, 0, 1))
    proc.process_snapshot([doc("s", "START", utc(2025, 1, 1, 12, 0, 0))])
    assert sent == ["PATROL"]


def test_autonomous_purify_then_stop_then_start_resumes_purify(fake_store):
    sent = []
    state = AppState()
    state.set_state("PURIFY")  # robot is autonomously purifying

    def send(mode, **kw):
        sent.append((mode, kw.get("fan", 0)))
        return True

    proc = make_processor(fake_store, send, now=utc(2025, 1, 1, 12, 0, 5), state=state)
    proc.process_snapshot([doc("stop", "STOP", utc(2025, 1, 1, 12, 0, 1))])
    proc.process_snapshot([doc("start", "START", utc(2025, 1, 1, 12, 0, 2))])

    assert sent == [("STOP", 0), ("PURIFY", 100)]  # resumed the autonomous purify at full fan


def test_manual_purify_then_stop_then_start_resumes_patrol(fake_store):
    sent = []
    state = AppState()
    state.set_state("PATROL")  # robot was patrolling

    def send(mode, **kw):
        sent.append((mode, kw.get("fan", 0)))
        state.set_state("PURIFY" if mode == "PURIFY" else mode)  # reflect the applied state
        return True

    proc = make_processor(fake_store, send, now=utc(2025, 1, 1, 12, 0, 9), state=state)
    proc.process_snapshot([doc("mp", "MANUAL_PURIFY", utc(2025, 1, 1, 12, 0, 1), {"fan": 100})])
    proc.process_snapshot([doc("stop", "STOP", utc(2025, 1, 1, 12, 0, 2))])
    proc.process_snapshot([doc("start", "START", utc(2025, 1, 1, 12, 0, 3))])

    # Manual purify must not become the resume target: START goes back to PATROL.
    assert sent == [("PURIFY", 100), ("STOP", 0), ("PATROL", 0)]


# -- manual drive ------------------------------------------------------------


def make_drive_processor(fake_store, send, *, state, clock):
    from backend.commands import CommandProcessor

    return CommandProcessor(
        fake_store, send, state,
        now_fn=lambda: utc(2025, 1, 1, 12, 0, 0),
        monotonic=clock, manual_speed=50, manual_turn_speed=40,
    )


def drive_doc(doc_id, direction, created_at):
    return doc(doc_id, "MANUAL_DRIVE", created_at, {"direction": direction})


def test_manual_drive_direction_mapping(fake_store):
    from .conftest import Clock

    calls = []
    state = AppState()
    state.set_state("PATROL")
    proc = make_drive_processor(
        fake_store, lambda mode, **kw: calls.append((mode, kw)) or True, state=state, clock=Clock()
    )

    for i, direction in enumerate(["FORWARD", "BACKWARD", "LEFT", "RIGHT"]):
        proc.process_snapshot([drive_doc(f"d{i}", direction, utc(2025, 1, 1, 11, 59, 59, i))])

    vectors = [(kw["left"], kw["right"]) for _, kw in calls]
    assert all(mode == "MANUAL" for mode, _ in calls)
    assert vectors == [(50, 50), (-50, -50), (-40, 40), (40, -40)]


def test_manual_drive_unknown_direction_is_rejected(fake_store):
    from .conftest import Clock

    state = AppState()
    proc = make_drive_processor(fake_store, lambda *a, **k: True, state=state, clock=Clock())
    proc.process_snapshot([drive_doc("d", "DIAGONAL", utc(2025, 1, 1, 11, 59, 59))])
    assert fake_store.commands[0][1]["status"] == "rejected"


def test_stale_manual_drive_expires_after_1s(fake_store):
    from .conftest import Clock

    sent = []
    state = AppState()
    proc = make_drive_processor(
        fake_store, lambda mode, **kw: sent.append(mode) or True, state=state, clock=Clock()
    )
    # created_at is 3s before now (12:00:00) -> past the 1s MANUAL_DRIVE limit.
    proc.process_snapshot([drive_doc("d", "FORWARD", utc(2025, 1, 1, 11, 59, 57))])
    assert sent == []
    assert fake_store.commands[0][1]["status"] == "expired"


def test_manual_drive_auto_stop_after_timeout(fake_store):
    from .conftest import Clock

    sent = []
    state = AppState()
    state.set_state("PATROL")
    clock = Clock(1000)
    proc = make_drive_processor(
        fake_store, lambda mode, **kw: sent.append(mode) or True, state=state, clock=clock
    )

    proc.process_snapshot([drive_doc("d", "FORWARD", utc(2025, 1, 1, 11, 59, 59, 999999))])
    assert sent == ["MANUAL"]

    clock.advance(0.5)
    assert proc.check_manual_drive_timeout() is False  # still within the 1s window
    clock.advance(0.6)
    assert proc.check_manual_drive_timeout() is True    # 1.1s of silence -> STOP
    assert sent == ["MANUAL", "STOP"]

    timeouts = [e for e in fake_store.events if e["type"] == "manual_drive_timeout"]
    assert timeouts and timeouts[-1]["detail"]["last_direction"] == "FORWARD"

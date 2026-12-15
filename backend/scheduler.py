"""Scheduled patrols.

Schedules live in ``robots/{id}/schedules/{id}``:

    { enabled: bool, days: ["MON".."SUN"], time: "HH:MM", duration_min: 1..240,
      last_run_date: "YYYY-MM-DD" }

The app owns create/edit/delete; the Pi listens live and checks the clock every
30 s. When a schedule's local time fell within the last 2 minutes and it hasn't
run today, the Pi issues START, records ``last_run_date``, and logs
``schedule_started``; after ``duration_min`` it issues STOP and logs
``schedule_finished`` (STOP skipped if a person sent a command in between). A run
missed because the Pi was off is skipped, not made up. If two schedules overlap,
the later start wins and the earlier one's STOP is cancelled. Invalid docs are
ignored and logged as ``schedule_invalid``.

Local time and DST are handled with :mod:`zoneinfo`: the tick converts the
current UTC instant to the configured zone, so a "09:00" schedule fires at the
correct UTC instant on both sides of a DST transition. ``now_fn`` is injectable
for tests.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from .config import SCHEDULE_FIRE_WINDOW_S, SCHEDULE_MAX_DURATION_MIN, SCHEDULE_TICK_S
from .events import EventLog
from .state import AppState
from .store import Store, utcnow

log = logging.getLogger(__name__)

DAY_CODES = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]  # Monday-first

SendCommand = Callable[..., bool]
NowFn = Callable[[], datetime]


def weekday_code(dt: datetime) -> str:
    return DAY_CODES[dt.weekday()]


def parse_hhmm(value: object) -> Optional[tuple[int, int]]:
    if not isinstance(value, str) or ":" not in value:
        return None
    try:
        hh, mm = (int(p) for p in value.split(":", 1))
    except ValueError:
        return None
    return (hh, mm) if 0 <= hh <= 23 and 0 <= mm <= 59 else None


def schedule_error(data: dict) -> Optional[str]:
    """Return a one-line reason the schedule is invalid, or None if valid."""
    if not isinstance(data.get("enabled"), bool):
        return "enabled must be a bool"
    if not isinstance(data.get("days"), list) or not all(d in DAY_CODES for d in data["days"]):
        return "days must be a list of MON..SUN"
    if parse_hhmm(data.get("time")) is None:
        return "time must be 'HH:MM'"
    dur = data.get("duration_min")
    if not isinstance(dur, int) or not 1 <= dur <= SCHEDULE_MAX_DURATION_MIN:
        return f"duration_min must be 1..{SCHEDULE_MAX_DURATION_MIN}"
    return None


class Scheduler:
    def __init__(
        self,
        store: Store,
        send_command: SendCommand,
        app_state: AppState,
        tz: ZoneInfo,
        *,
        now_fn: NowFn = utcnow,
        tick_s: float = SCHEDULE_TICK_S,
        fire_window_s: float = SCHEDULE_FIRE_WINDOW_S,
    ) -> None:
        self._store = store
        self._send = send_command
        self._state = app_state
        self._events = EventLog(store)
        self._tz = tz
        self._now = now_fn
        self._tick_s = tick_s
        self._fire_window_s = fire_window_s

        self._lock = threading.Lock()
        self._schedules: dict[str, dict] = {}
        self._invalid: set[str] = set()
        self._pending_stops: dict[str, tuple[datetime, datetime]] = {}  # sid -> (stop_at, start_at)

        self._thread: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()
        self._watch = None

    def start(self) -> None:
        self._watch = self._store.client.collection(
            f"{self._store.robot_path}/schedules"
        ).on_snapshot(self._on_snapshot)
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run, name="scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._watch is not None:
            try:
                self._watch.unsubscribe()
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=2.0)

    def _on_snapshot(self, col_snapshot, _changes, _read_time) -> None:
        self.update_schedules([(d.id, d.to_dict() or {}) for d in col_snapshot])

    def _run(self) -> None:
        while not self._stop_evt.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            self._stop_evt.wait(self._tick_s)

    def update_schedules(self, docs: list[tuple[str, dict]]) -> None:
        with self._lock:
            valid: dict[str, dict] = {}
            invalid: set[str] = set()
            for doc_id, data in docs:
                err = schedule_error(data)
                if err is None:
                    valid[doc_id] = data
                else:
                    invalid.add(doc_id)
                    if doc_id not in self._invalid:  # log once per newly-invalid doc
                        self._events.log("schedule_invalid", schedule_id=doc_id, error=err)
            self._schedules = valid
            self._invalid = invalid
            present = valid.keys() | invalid
            for sid in list(self._pending_stops):
                if sid not in present:
                    self._pending_stops.pop(sid, None)

    def tick(self, now: Optional[datetime] = None) -> None:
        """Evaluate all schedules at the given (or current) UTC instant."""
        now_utc = now or self._now()
        local = now_utc.astimezone(self._tz)
        with self._lock:
            for sid, sched in list(self._schedules.items()):
                if self._start_due(sched, local):
                    self._fire_start(sid, sched, now_utc, local)
            self._fire_due_stops(now_utc)

    def _start_due(self, sched: dict, local: datetime) -> bool:
        if not sched.get("enabled"):
            return False
        if weekday_code(local) not in sched["days"]:
            return False
        hh, mm = parse_hhmm(sched["time"])  # type: ignore[misc]
        scheduled = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
        elapsed = (local - scheduled).total_seconds()
        if not 0 <= elapsed <= self._fire_window_s:
            return False
        return sched.get("last_run_date") != local.date().isoformat()

    def _fire_start(self, sid: str, sched: dict, now_utc: datetime, local: datetime) -> None:
        run_date = local.date().isoformat()
        sched["last_run_date"] = run_date  # mark in memory + persist so we never double-fire today
        self._store.update_schedule(sid, {"last_run_date": run_date})

        self._pending_stops.clear()  # later start wins: cancel any earlier pending STOP
        ok = self._safe_send("PATROL")
        duration_min = int(sched["duration_min"])
        self._pending_stops[sid] = (now_utc + timedelta(minutes=duration_min), now_utc)

        self._events.log("schedule_started", schedule_id=sid,
                         planned_time=sched["time"], duration_min=duration_min)
        log.info("schedule %s START (confirmed=%s)", sid, ok)

    def _fire_due_stops(self, now_utc: datetime) -> None:
        for sid, (stop_at, start_at) in list(self._pending_stops.items()):
            if now_utc < stop_at:
                continue
            self._pending_stops.pop(sid, None)
            ran_min = round((now_utc - start_at).total_seconds() / 60.0, 2)
            if self._state.manual_command_since(start_at):
                log.info("schedule %s STOP skipped (person took over)", sid)
            else:
                self._safe_send("STOP")
                log.info("schedule %s STOP", sid)
            self._events.log("schedule_finished", schedule_id=sid, ran_min=ran_min)

    def _safe_send(self, mode: str) -> bool:
        try:
            return bool(self._send(mode))
        except Exception:
            log.exception("scheduler send_command(%s) raised", mode)
            return False

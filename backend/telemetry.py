"""Telemetry: mirror readings into Firestore and detect noteworthy events.

Per incoming reading:

* Update ``robots/{id}`` with the latest reading (flat fields) + ``updated_at``.
* Every 5 s, append a history doc to ``robots/{id}/telemetry`` with an
  ``expire_at`` 24 h ahead (Firestore TTL deletes it later).
* Emit events on state changes, bumps, and sequence gaps (validated shapes via
  :class:`~backend.events.EventLog`).
* On the edge into PURIFY, hand off the AI job — but only for *autonomous*
  PURIFY (skipped when it was started by MANUAL_PURIFY), debounced to once per
  episode and at most every 30 s. A baseline (previous-60 s average) is passed
  to the fallback rules.

The handler does no network I/O itself and dispatches the AI job to a callback,
so the serial loop never stalls.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from datetime import timedelta
from typing import Callable, Optional

from .config import AI_BASELINE_WINDOW_S, TELEMETRY_HISTORY_INTERVAL_S, TELEMETRY_TTL_HOURS
from .events import EventLog
from .state import AppState
from .store import Store, utcnow

log = logging.getLogger(__name__)

# Called with (reading, unix_ts, baseline) when a PURIFY episode should run AI.
PurifyCallback = Callable[[dict, int, dict], None]


class PurifyDetector:
    """Decides when a PURIFY entry should trigger the AI pipeline.

    Returns True at most once per contiguous PURIFY episode (edge detection),
    never more often than ``min_interval_s`` apart, and never when ``skip`` is
    set (manual purify). A skipped edge does not consume the debounce, so a later
    autonomous PURIFY is not blocked by a phantom run.
    """

    def __init__(
        self,
        *,
        min_interval_s: float,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._min_interval_s = min_interval_s
        self._monotonic = monotonic
        self._prev_state: Optional[str] = None
        self._last_fire: Optional[float] = None

    def update(self, state: str, *, skip: bool = False) -> bool:
        edge = self._prev_state != "PURIFY" and state == "PURIFY"
        self._prev_state = state
        if not edge or skip:
            return False
        now = self._monotonic()
        if self._last_fire is not None and (now - self._last_fire) < self._min_interval_s:
            log.debug("PURIFY edge within debounce window; skipping AI")
            return False
        self._last_fire = now
        return True


class Telemetry:
    def __init__(
        self,
        store: Store,
        app_state: AppState,
        on_purify: PurifyCallback,
        *,
        history_interval_s: float = TELEMETRY_HISTORY_INTERVAL_S,
        ai_min_interval_s: float,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._state = app_state
        self._events = EventLog(store)
        self._on_purify = on_purify
        self._history_interval_s = history_interval_s
        self._monotonic = monotonic
        self._purify = PurifyDetector(min_interval_s=ai_min_interval_s, monotonic=monotonic)

        self._prev_state: Optional[str] = None
        self._prev_seq: Optional[int] = None
        self._last_history_at: Optional[float] = None
        self._recent: deque[tuple[float, float, float]] = deque()  # (mono, hum, temp)

    def handle(self, reading: dict) -> None:
        """Process a single reading. Cheap and non-blocking."""
        now_mono = self._monotonic()
        now_utc = utcnow()
        state = str(reading.get("state", "UNKNOWN"))
        seq = reading.get("seq")

        self._state.mark_reading(seq if isinstance(seq, int) else None)
        self._state.set_state(state)
        self._track_baseline(reading, now_mono)

        self._update_latest(reading, state, now_utc)
        self._maybe_append_history(reading, now_mono, now_utc)
        self._detect_events(reading, state, seq)
        self._maybe_trigger_purify(reading, state)

        self._prev_state = state
        if isinstance(seq, int):
            self._prev_seq = seq

    def _detect_events(self, reading: dict, state: str, seq) -> None:
        if self._prev_state is not None and state != self._prev_state:
            self._events.log("state_change", **{"from": self._prev_state, "to": state, "seq": seq})
        if reading.get("bump"):
            self._events.log("bump", state=state, seq=seq)
        # reading_gap only when seq jumped forward; a lower seq means embedded
        # restarted — not a gap, just continue from the new seq.
        if isinstance(seq, int) and isinstance(self._prev_seq, int) and seq > self._prev_seq + 1:
            self._events.log(
                "reading_gap",
                expected_seq=self._prev_seq + 1,
                got_seq=seq,
                missing=seq - self._prev_seq - 1,
            )

    def _update_latest(self, reading: dict, state: str, now_utc) -> None:
        # Flat robot doc: spread the reading's fields alongside live metadata.
        self._store.update_robot({**reading, "state": state, "updated_at": now_utc, "robot_online": True})

    def _maybe_append_history(self, reading: dict, now_mono: float, now_utc) -> None:
        if self._last_history_at is None or (now_mono - self._last_history_at) >= self._history_interval_s:
            self._last_history_at = now_mono
            self._store.add_telemetry(
                {**reading, "created_at": now_utc, "expire_at": now_utc + timedelta(hours=TELEMETRY_TTL_HOURS)}
            )

    def _maybe_trigger_purify(self, reading: dict, state: str) -> None:
        if not self._purify.update(state, skip=self._state.manual_purify):
            return
        unix_ts = int(time.time())
        log.info("Autonomous PURIFY detected; dispatching AI job (ts=%d)", unix_ts)
        try:
            self._on_purify(dict(reading), unix_ts, self._baseline())
        except Exception:
            log.exception("PURIFY callback failed")

    # -- baseline for the fallback rules ------------------------------------

    def _track_baseline(self, reading: dict, now_mono: float) -> None:
        hum, temp = reading.get("hum_pct"), reading.get("temp_c")
        if isinstance(hum, (int, float)) and isinstance(temp, (int, float)):
            self._recent.append((now_mono, float(hum), float(temp)))
        cutoff = now_mono - AI_BASELINE_WINDOW_S
        while self._recent and self._recent[0][0] < cutoff:
            self._recent.popleft()

    def _baseline(self) -> dict:
        if not self._recent:
            return {}
        n = len(self._recent)
        return {
            "hum_pct": sum(r[1] for r in self._recent) / n,
            "temp_c": sum(r[2] for r in self._recent) / n,
        }

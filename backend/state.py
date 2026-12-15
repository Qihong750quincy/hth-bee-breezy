"""Thread-safe shared runtime state.

A small amount of state crosses threads: the last reading time (heartbeat
watchdog), the last time a person sent a command (so a schedule can skip its
auto-STOP), and the resume bookkeeping the START button needs. One guarded
object keeps the locking in a single place.

``resume_state`` and ``manual_purify`` are mirrored to the robot document so
they survive a Pi restart; :meth:`seed` restores them on boot.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Optional


class AppState:
    def __init__(self, *, monotonic=time.monotonic) -> None:
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._last_reading_monotonic: Optional[float] = None
        self._last_state: Optional[str] = None
        self._last_seq: Optional[int] = None
        self._last_manual_command_at: Optional[datetime] = None
        self._resume_state: str = "PATROL"
        self._manual_purify: bool = False

    # -- reading / state ----------------------------------------------------

    def mark_reading(self, seq: Optional[int] = None) -> None:
        with self._lock:
            self._last_reading_monotonic = self._monotonic()
            if seq is not None:
                self._last_seq = seq

    @property
    def last_seq(self) -> Optional[int]:
        with self._lock:
            return self._last_seq

    def seconds_since_reading(self) -> Optional[float]:
        with self._lock:
            if self._last_reading_monotonic is None:
                return None
            return self._monotonic() - self._last_reading_monotonic

    def set_state(self, state: str) -> None:
        with self._lock:
            self._last_state = state

    @property
    def last_state(self) -> Optional[str]:
        with self._lock:
            return self._last_state

    # -- person-initiated commands ------------------------------------------

    def mark_manual_command(self, when: datetime) -> None:
        with self._lock:
            self._last_manual_command_at = when

    def manual_command_since(self, when: datetime) -> bool:
        with self._lock:
            return (
                self._last_manual_command_at is not None
                and self._last_manual_command_at > when
            )

    # -- resume bookkeeping -------------------------------------------------

    def seed(self, resume_state: Optional[str], manual_purify: Optional[bool]) -> None:
        with self._lock:
            if resume_state:
                self._resume_state = resume_state
            if manual_purify is not None:
                self._manual_purify = manual_purify

    @property
    def resume_state(self) -> str:
        with self._lock:
            return self._resume_state

    @property
    def manual_purify(self) -> bool:
        with self._lock:
            return self._manual_purify

    def set_resume(self, resume_state: str, manual_purify: bool) -> None:
        with self._lock:
            self._resume_state = resume_state
            self._manual_purify = manual_purify

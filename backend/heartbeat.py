"""Heartbeat and online/offline watchdog.

* Every 5 s, writes ``pi_last_seen`` (and ``pi_online: true``) on the robot doc
  so the app can tell the Pi process is alive.
* Watches the reading stream: if no reading arrives for 3 s, sets
  ``robot_online = false`` and logs an event; sets it back to ``true`` (with an
  event) when readings resume.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from .config import HEARTBEAT_INTERVAL_S, READING_OFFLINE_TIMEOUT_S
from .events import EventLog
from .state import AppState
from .store import Store, utcnow

log = logging.getLogger(__name__)


class Heartbeat:
    """Background heartbeat writer + reading watchdog."""

    def __init__(
        self,
        store: Store,
        app_state: AppState,
        *,
        heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S,
        offline_timeout_s: float = READING_OFFLINE_TIMEOUT_S,
        check_interval_s: float = 1.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._state = app_state
        self._events = EventLog(store)
        self._heartbeat_interval_s = heartbeat_interval_s
        self._offline_timeout_s = offline_timeout_s
        self._check_interval_s = check_interval_s
        self._monotonic = monotonic
        self._offline_since: Optional[float] = None

        self._thread: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()
        self._robot_online: Optional[bool] = None
        self._last_heartbeat: Optional[float] = None

    def start(self) -> None:
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run, name="heartbeat", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        while not self._stop_evt.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("heartbeat tick failed")
            self._stop_evt.wait(self._check_interval_s)

    def tick(self) -> None:
        """One heartbeat/watchdog iteration. Separated out for testing."""
        now = self._monotonic()
        if self._last_heartbeat is None or (now - self._last_heartbeat) >= self._heartbeat_interval_s:
            self._last_heartbeat = now
            self._store.update_robot({"pi_last_seen": utcnow(), "pi_online": True})

        self._check_reading_health()

    def _check_reading_health(self) -> None:
        since = self._state.seconds_since_reading()
        if since is None:
            return  # no readings seen yet; nothing to judge
        online = since <= self._offline_timeout_s
        if online == self._robot_online:
            return
        self._robot_online = online
        self._store.update_robot({"robot_online": online})
        now_mono = self._monotonic()
        if online:
            offline_seconds = round(now_mono - self._offline_since, 2) if self._offline_since else round(since, 2)
            self._offline_since = None
            self._events.log("robot_online", offline_seconds=offline_seconds)
        else:
            self._offline_since = now_mono
            self._events.log("robot_offline", last_seq=self._state.last_seq)
        log.info("robot_online -> %s (%.1fs since reading)", online, since)

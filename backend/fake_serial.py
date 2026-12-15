"""In-process fake of the embedded serial module.

Emits a realistic reading every second on a background thread, moves between
states, drifts into PURIFY now and then, and confirms every command. It mirrors
embedded's interface exactly, so the real module can replace it with no other
code change:

    on_reading(callback)
    send_command(mode: str, fan: int = 0) -> bool

It adds ``start()`` / ``stop()`` so the host can control its thread.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)

Reading = dict
ReadingCallback = Callable[[Reading], None]


class FakeSerial:
    def __init__(self, *, tick_s: float = 1.0, seed: Optional[int] = None) -> None:
        self._tick_s = tick_s
        self._rng = random.Random(seed)
        self._callback: Optional[ReadingCallback] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

        self._seq = 0
        self._state = "PATROL"
        self._aq_in = 42.0
        self._aq_out = 38.0
        self._temp_c = 22.0
        self._hum_pct = 45.0
        self._purify_ticks_left = 0

    def on_reading(self, callback: ReadingCallback) -> None:
        self._callback = callback

    def send_command(self, mode: str, fan: int = 0, left: int = 0, right: int = 0) -> bool:
        with self._lock:
            self._state = mode
            if mode == "PURIFY":
                self._purify_ticks_left = max(self._purify_ticks_left, 20)
        log.debug("fake send_command mode=%s fan=%s left=%s right=%s", mode, fan, left, right)
        time.sleep(0.02)  # mimic the confirm round-trip
        return True

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="fake-serial", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        while not self._stop.is_set():
            reading = self._next_reading()
            if self._callback is not None:
                try:
                    self._callback(reading)
                except Exception:  # a consumer must never kill the serial loop
                    log.exception("reading callback raised")
            self._stop.wait(self._tick_s)

    def _next_reading(self) -> Reading:
        with self._lock:
            self._seq += 1
            self._temp_c = _clamp(self._temp_c + self._rng.uniform(-0.2, 0.2), 15, 35)
            self._hum_pct = _clamp(self._hum_pct + self._rng.uniform(-1, 1), 20, 90)
            self._aq_out = _clamp(self._aq_out + self._rng.uniform(-2, 2), 10, 200)

            if self._state == "PURIFY":
                self._aq_in = _clamp(self._aq_in - self._rng.uniform(1, 4), 5, 300)
                self._purify_ticks_left -= 1
                if self._purify_ticks_left <= 0:
                    self._state = "PATROL"
            elif self._state in ("STOP", "MANUAL"):
                # Idle or hand-driven: air wanders, no autonomous PURIFY trip.
                self._aq_in = _clamp(self._aq_in + self._rng.uniform(-1, 1), 5, 300)
            else:  # PATROL / SEEK: air wanders and may trip autonomous PURIFY
                self._aq_in = _clamp(self._aq_in + self._rng.uniform(-3, 4), 5, 300)
                if self._aq_in > 120 or self._rng.random() < 0.02:
                    self._state = "PURIFY"
                    self._purify_ticks_left = self._rng.randint(8, 18)
                elif self._rng.random() < 0.05:
                    self._state = "SEEK" if self._state == "PATROL" else "PATROL"

            reading: Reading = {
                "seq": self._seq,
                "state": self._state,
                "aq_in": round(self._aq_in, 1),
                "aq_out": round(self._aq_out, 1),
                "temp_c": round(self._temp_c, 1),
                "hum_pct": round(self._hum_pct, 1),
                "bump": self._rng.random() < 0.03,
                "fw": "fake-1.0",  # extra field, proves pass-through works
            }
        return reading


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# Module-level functions so the fake matches a real module exposed at module
# scope. The service uses the class via SerialIface; tests use the class.
_default = FakeSerial()


def on_reading(callback: ReadingCallback) -> None:
    _default.on_reading(callback)


def send_command(mode: str, fan: int = 0, left: int = 0, right: int = 0) -> bool:
    return _default.send_command(mode, fan=fan, left=left, right=right)

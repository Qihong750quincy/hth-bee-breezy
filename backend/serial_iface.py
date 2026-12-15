"""Serial interface wrapper.

Selects the fake or real embedded module and exposes the one surface the rest of
the service uses. The embedded team owns the real module; we depend only on its
documented contract:

    on_reading(callback)                       # callback(reading: dict), >=1/s
    send_command(mode, fan=0, left=0, right=0) -> bool   # True once Arduino confirms
"""

from __future__ import annotations

import importlib
import logging
from typing import Callable, Protocol

from .config import Config

log = logging.getLogger(__name__)

Reading = dict
ReadingCallback = Callable[[Reading], None]

VALID_MODES = frozenset({"PATROL", "SEEK", "PURIFY", "STOP", "MANUAL"})


class SerialModule(Protocol):
    def on_reading(self, callback: ReadingCallback) -> None: ...
    def send_command(self, mode: str, fan: int = 0, left: int = 0, right: int = 0) -> bool: ...


class SerialIface:
    """Thin adapter over whichever serial module is configured."""

    def __init__(self, module: SerialModule) -> None:
        self._module = module

    @classmethod
    def from_config(cls, config: Config) -> "SerialIface":
        if config.use_fake_serial:
            from . import fake_serial

            log.info("Using fake serial backend")
            return cls(fake_serial.FakeSerial())
        log.info("Loading real serial module: %s", config.real_serial_module)
        return cls(importlib.import_module(config.real_serial_module))  # type: ignore[arg-type]

    def on_reading(self, callback: ReadingCallback) -> None:
        self._module.on_reading(callback)

    def send_command(self, mode: str, fan: int = 0, left: int = 0, right: int = 0) -> bool:
        if mode not in VALID_MODES:
            raise ValueError(f"Unknown command mode: {mode!r}")
        return self._module.send_command(mode, fan=fan, left=left, right=right)

    def start(self) -> None:
        start = getattr(self._module, "start", None)
        if callable(start):
            start()

    def stop(self) -> None:
        stop = getattr(self._module, "stop", None)
        if callable(stop):
            stop()

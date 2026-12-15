"""Service entrypoint.

Wires the components together, restores resume state from Firestore, starts the
threads, and shuts down cleanly on SIGINT/SIGTERM. Readings drive telemetry
directly (the handler is cheap and non-blocking); commands, schedules and the
heartbeat run on their own threads.
"""

from __future__ import annotations

import json
import logging
import signal
import sys
import threading
from datetime import datetime, timezone

from .ai_hook import AiRunner
from .camera import Camera
from .commands import CommandProcessor
from .config import AI_MIN_INTERVAL_S, load_config
from .heartbeat import Heartbeat
from .scheduler import Scheduler
from .serial_iface import SerialIface
from .state import AppState
from .store import LocalQueue, Store
from .telemetry import Telemetry
from .uploader import Uploader

log = logging.getLogger(__name__)


class JsonFormatter(logging.Formatter):
    """Format log records as single-line JSON (greppable in journalctl)."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        fields = getattr(record, "fields", None)  # from logger.info(..., extra={"fields": {...}})
        if isinstance(fields, dict):
            payload.update(fields)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def setup_logging(level: str = "INFO") -> None:
    """Configure the root logger for structured stdout logging (idempotent)."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)


class Service:
    def __init__(self) -> None:
        self.config = load_config()
        setup_logging(self.config.log_level)
        log.info("Starting BeeBreezy service for robot %s", self.config.robot_id)

        self.app_state = AppState()
        self.queue = LocalQueue(self.config.queue_db_path)
        self.store = Store(self.config, self.queue)
        self._restore_state()

        self.serial = SerialIface.from_config(self.config)
        self.uploader = Uploader(self.config)
        self.camera = Camera(self.config.camera_index)
        self.ai_runner = AiRunner(self.config, self.store, self.uploader, self.camera)
        self.telemetry = Telemetry(
            self.store, self.app_state, self.ai_runner.submit, ai_min_interval_s=AI_MIN_INTERVAL_S
        )
        self.commands = CommandProcessor(
            self.store, self.serial.send_command, self.app_state,
            manual_speed=self.config.manual_speed, manual_turn_speed=self.config.manual_turn_speed,
        )
        self.scheduler = Scheduler(self.store, self.serial.send_command, self.app_state, self.config.tz)
        self.heartbeat = Heartbeat(self.store, self.app_state)

        self._command_watch = None
        self._shutdown = threading.Event()

    def _restore_state(self) -> None:
        """Load resume_state / manual_purify from the robot doc (survives restart)."""
        robot = self.store.get_robot() or {}
        self.app_state.seed(robot.get("resume_state"), robot.get("manual_purify"))

    def start(self) -> None:
        self.serial.on_reading(self.telemetry.handle)
        self.heartbeat.start()
        self.scheduler.start()
        self._command_watch = self.commands.start()
        self.serial.start()
        log.info("All components started")

    def run_forever(self) -> None:
        self.start()
        signal.signal(signal.SIGINT, self._signal)
        signal.signal(signal.SIGTERM, self._signal)
        self._shutdown.wait()
        self.stop()

    def _signal(self, signum, _frame) -> None:
        log.info("Received signal %s; shutting down", signum)
        self._shutdown.set()

    def stop(self) -> None:
        log.info("Stopping components")
        self.serial.stop()  # stop producers first
        if self._command_watch is not None:
            try:
                self._command_watch.unsubscribe()
            except Exception:
                pass
        self.commands.stop()  # stop the drive watchdog
        self.scheduler.stop()
        self.heartbeat.stop()
        self.ai_runner.shutdown()  # also closes the camera
        self.store.stop()  # drains buffered writes
        self.queue.close()
        log.info("Shutdown complete")


def main() -> None:
    Service().run_forever()


if __name__ == "__main__":
    main()

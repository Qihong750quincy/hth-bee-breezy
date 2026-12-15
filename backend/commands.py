"""Command handling.

Listens to ``robots/{id}/commands`` for ``status == "pending"`` docs and applies
them. The decision logic is pure and injectable so it is unit-testable without
Firestore:

* **Exactly-once**: each doc is claimed (pending -> processing) via a Firestore
  transaction before it is applied, and an in-memory set guards re-delivery.
* **Ordering**: by the app-set ``created_at``. A command older than the last
  applied one becomes ``expired``; so does one older than 10 s, or older than 1 s
  for MANUAL_DRIVE.
* **Handler table** keyed by ``type``; an unknown type, or a MANUAL_DRIVE with an
  unknown direction, becomes ``rejected``.
* **Retry**: if ``send_command`` returns False, retry once, then ``failed``.
* **resume_state**: START resumes whatever the robot was doing before the last
  STOP / MANUAL_PURIFY / first MANUAL_DRIVE (see :meth:`_resume_before_pause`).
* **Manual drive**: MANUAL_DRIVE maps a direction to fixed wheel speeds. If no
  new MANUAL_DRIVE arrives within 1 s, a watchdog issues STOP and logs
  ``manual_drive_timeout`` (letting go of the key stops the robot).
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional

from .config import COMMAND_MAX_AGE_S, COMMAND_RETRIES, MANUAL_DRIVE_MAX_AGE_S, MANUAL_DRIVE_TIMEOUT_S
from .events import EventLog
from .state import AppState
from .store import Store, utcnow

log = logging.getLogger(__name__)

SendCommand = Callable[..., bool]
NowFn = Callable[[], datetime]

AUTONOMOUS_STATES = ("PATROL", "SEEK", "PURIFY")  # states the robot reaches on its own
DIRECTIONS = ("FORWARD", "BACKWARD", "LEFT", "RIGHT")


MANUAL_PURIFY_FAN = 100  # manual purify always runs the fan at full


@dataclass(frozen=True)
class CommandSpec:
    """Result of validating a command's type + params."""

    ok: bool
    direction: str = ""
    message: str = ""


def validate_command(cmd_type: Any, params: Optional[dict]) -> CommandSpec:
    """Validate type and params. The send mode/speeds are resolved at apply time."""
    params = params or {}
    if cmd_type in ("START", "STOP", "MANUAL_PURIFY"):
        return CommandSpec(ok=True)
    if cmd_type == "MANUAL_DRIVE":
        direction = params.get("direction")
        if direction not in DIRECTIONS:
            return CommandSpec(ok=False, message=f"unknown direction: {direction!r}")
        return CommandSpec(ok=True, direction=direction)
    return CommandSpec(ok=False, message=f"unknown command type: {cmd_type!r}")


class CommandProcessor:
    def __init__(
        self,
        store: Store,
        send_command: SendCommand,
        app_state: AppState,
        *,
        now_fn: NowFn = utcnow,
        monotonic: Callable[[], float] = time.monotonic,
        max_age_s: float = COMMAND_MAX_AGE_S,
        manual_drive_max_age_s: float = MANUAL_DRIVE_MAX_AGE_S,
        manual_drive_timeout_s: float = MANUAL_DRIVE_TIMEOUT_S,
        retries: int = COMMAND_RETRIES,
        manual_speed: int = 50,
        manual_turn_speed: int = 40,
    ) -> None:
        self._store = store
        self._send = send_command
        self._state = app_state
        self._events = EventLog(store)
        self._now = now_fn
        self._monotonic = monotonic
        self._max_age_s = max_age_s
        self._manual_drive_max_age_s = manual_drive_max_age_s
        self._manual_drive_timeout_s = manual_drive_timeout_s
        self._retries = retries
        self._manual_speed = manual_speed
        self._manual_turn_speed = manual_turn_speed

        self._lock = threading.Lock()
        self._processed: set[str] = set()
        self._last_applied: Optional[datetime] = None

        # Manual-drive watchdog state.
        self._drive_active = False
        self._last_drive_mono = 0.0
        self._drive_direction = ""
        self._wd_thread: Optional[threading.Thread] = None
        self._wd_stop = threading.Event()

    # -- listener + watchdog lifecycle --------------------------------------

    def start(self):
        """Attach the snapshot listener and start the drive watchdog."""
        query = self._store.client.collection(f"{self._store.robot_path}/commands").where(
            "status", "==", "pending"
        )

        def on_snapshot(col_snapshot, _changes, _read_time):
            docs = [(d.id, d.to_dict() or {}) for d in col_snapshot]
            try:
                self.process_snapshot(docs)
            except Exception:
                log.exception("command snapshot processing failed")

        self._wd_stop.clear()
        self._wd_thread = threading.Thread(target=self._wd_loop, name="drive-watchdog", daemon=True)
        self._wd_thread.start()
        return query.on_snapshot(on_snapshot)

    def stop(self) -> None:
        self._wd_stop.set()
        if self._wd_thread:
            self._wd_thread.join(timeout=2.0)

    def _wd_loop(self) -> None:
        while not self._wd_stop.is_set():
            try:
                self.check_manual_drive_timeout()
            except Exception:
                log.exception("drive watchdog failed")
            self._wd_stop.wait(0.2)

    def check_manual_drive_timeout(self, now_mono: Optional[float] = None) -> bool:
        """Issue STOP if no MANUAL_DRIVE arrived within the timeout. Returns fired."""
        now_mono = self._monotonic() if now_mono is None else now_mono
        with self._lock:
            if not self._drive_active or (now_mono - self._last_drive_mono) < self._manual_drive_timeout_s:
                return False
            direction = self._drive_direction
            self._drive_active = False
        self._safe_send("STOP")
        self._events.log("manual_drive_timeout", last_direction=direction)
        log.info("manual drive timed out; sent STOP")
        return True

    # -- command processing --------------------------------------------------

    def process_snapshot(self, docs: list[tuple[str, dict]]) -> None:
        """Process a batch of command docs in created_at order."""
        with self._lock:
            ready = [
                (doc_id, data)
                for doc_id, data in docs
                if data.get("status") == "pending"
                and doc_id not in self._processed
                and data.get("created_at") is not None
            ]
            ready.sort(key=lambda t: t[1]["created_at"])
            for doc_id, data in ready:
                self._process_one(doc_id, data)

    def _process_one(self, doc_id: str, data: dict) -> None:
        self._processed.add(doc_id)
        try:
            claimed = self._store.claim_command(doc_id)
        except Exception:
            log.exception("claim failed for command %s", doc_id)
            self._processed.discard(doc_id)  # let a later snapshot retry
            return
        if not claimed:
            return

        cmd_type = data.get("type")
        created_at: datetime = data["created_at"]
        if self._last_applied is not None and created_at <= self._last_applied:
            self._finish(doc_id, "expired", "superseded by a newer command")
            return
        # STOP is a safety command: it never expires by age (but a strictly newer
        # command still supersedes it, above). Everything else has an age limit.
        if cmd_type != "STOP":
            max_age = self._manual_drive_max_age_s if cmd_type == "MANUAL_DRIVE" else self._max_age_s
            if (self._now() - created_at).total_seconds() > max_age:
                self._finish(doc_id, "expired", f"command older than {max_age:g}s")
                return

        spec = validate_command(cmd_type, data.get("params"))
        if not spec.ok:
            self._finish(doc_id, "rejected", spec.message)
            return

        ok, message = self._apply(str(cmd_type), spec)
        if ok:
            self._last_applied = created_at
            self._state.mark_manual_command(created_at)  # a person acted -> cancels auto-STOP
            self._finish(doc_id, "done", message)
        else:
            self._finish(doc_id, "failed", "device did not confirm command")

    def _apply(self, cmd_type: str, spec: CommandSpec) -> tuple[bool, str]:
        """Run the command's side effects. Returns (confirmed, message)."""
        if cmd_type == "START":
            resume = self._state.resume_state
            if not self._send_with_retry(resume, fan=100 if resume == "PURIFY" else 0):
                return False, ""
            self._set_resume(resume, manual_purify=False)
            self._drive_active = False
            return True, f"resumed {resume}"

        if cmd_type == "STOP":
            resume = self._resume_before_pause()
            if not self._send_with_retry("STOP"):
                return False, ""
            self._set_resume(resume, manual_purify=False)
            self._drive_active = False
            return True, "stopped"

        if cmd_type == "MANUAL_PURIFY":
            resume = self._resume_before_pause()
            if not self._send_with_retry("PURIFY", fan=MANUAL_PURIFY_FAN):
                return False, ""
            self._set_resume(resume, manual_purify=True)
            self._drive_active = False
            return True, f"manual purify (fan={MANUAL_PURIFY_FAN})"

        # MANUAL_DRIVE
        resume = self._resume_before_pause()
        left, right = self._drive_vector(spec.direction)
        if not self._send_with_retry("MANUAL", left=left, right=right):
            return False, ""
        self._set_resume(resume, manual_purify=False)
        self._drive_active = True
        self._last_drive_mono = self._monotonic()
        self._drive_direction = spec.direction
        return True, f"manual drive {spec.direction}"

    def _drive_vector(self, direction: str) -> tuple[int, int]:
        speed, turn = self._manual_speed, self._manual_turn_speed
        return {
            "FORWARD": (speed, speed),
            "BACKWARD": (-speed, -speed),
            "LEFT": (-turn, turn),
            "RIGHT": (turn, -turn),
        }[direction]

    def _resume_before_pause(self) -> str:
        """The state to resume to, captured just before a STOP / MANUAL_PURIFY /
        first MANUAL_DRIVE: keep the current state only if it is the robot's own
        behaviour and not a manual purify; otherwise keep the saved resume_state.
        """
        current = self._state.last_state
        if current in AUTONOMOUS_STATES and not (current == "PURIFY" and self._state.manual_purify):
            return current
        return self._state.resume_state

    def _set_resume(self, resume_state: str, *, manual_purify: bool) -> None:
        self._state.set_resume(resume_state, manual_purify)
        self._store.update_robot({"resume_state": resume_state, "manual_purify": manual_purify})

    def _send_with_retry(self, mode: str, **kwargs) -> bool:
        for attempt in range(1, 2 + max(0, self._retries)):
            try:
                if self._send(mode, **kwargs):
                    return True
            except Exception:
                log.exception("send_command raised (mode=%s)", mode)
            log.warning("send_command not confirmed (mode=%s, attempt=%d)", mode, attempt)
        return False

    def _safe_send(self, mode: str, **kwargs) -> bool:
        try:
            return bool(self._send(mode, **kwargs))
        except Exception:
            log.exception("send_command(%s) raised", mode)
            return False

    def _finish(self, doc_id: str, status: str, message: str) -> None:
        self._store.update_command(doc_id, {"status": status, "message": message, "processed_at": utcnow()})
        log.info("command %s -> %s", doc_id, status, extra={"fields": {"message": message}})

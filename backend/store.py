"""Firestore writes with a local offline buffer.

The Python server SDK has no offline cache, so this module owns all writes and
guarantees two things the rest of the service relies on:

* **Non-blocking:** callers hand off an operation to an in-memory inbox and
  return immediately. A single writer thread does the slow network work, so a
  flaky link never stalls reading or command handling.
* **Durable + ordered:** if a write fails, it is appended to the SQLite
  :class:`LocalQueue` and replayed in FIFO order when the link recovers. New
  writes queue behind any backlog so ordering is preserved.

Document ids for "append" collections (telemetry/events) are generated on the
Pi, so replaying a buffered write is idempotent (same id -> same document).
"""

from __future__ import annotations

import json
import logging
import queue
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from .config import Config, QUEUE_MAX_AGE_S, QUEUE_MAX_ROWS

log = logging.getLogger(__name__)

_STOP = object()


def utcnow() -> datetime:
    """Timezone-aware UTC now. Used for all client-set timestamps."""
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Local SQLite write-buffer. Holds plain write *operations* (set/update on a
# document path), replayed in FIFO order when connectivity returns. Capped by
# age (~10 min) and row count so a long outage cannot fill the Pi's disk. Knows
# nothing about Firestore, which keeps it trivially unit-testable.
# ---------------------------------------------------------------------------


def _json_default(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return {"__dt__": obj.astimezone(timezone.utc).isoformat()}
    raise TypeError(f"Not JSON serializable: {type(obj)!r}")


def _json_object_hook(d: dict) -> Any:
    if set(d.keys()) == {"__dt__"}:
        return datetime.fromisoformat(d["__dt__"])
    return d


def _dumps(payload: dict) -> str:
    return json.dumps(payload, default=_json_default)


def _loads(text: str) -> dict:
    return json.loads(text, object_hook=_json_object_hook)


class LocalQueue:
    """A durable FIFO queue of pending write operations."""

    def __init__(
        self,
        path: str,
        *,
        max_age_s: float = QUEUE_MAX_AGE_S,
        max_rows: int = QUEUE_MAX_ROWS,
    ) -> None:
        self._path = path
        self._max_age_s = max_age_s
        self._max_rows = max_rows
        self._lock = threading.Lock()
        # check_same_thread=False: guarded by our own lock, shared across workers.
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ops (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                enqueued_at REAL NOT NULL,
                payload TEXT NOT NULL
            )
            """
        )
        self._conn.commit()

    def enqueue(self, op: dict, *, now: float | None = None) -> None:
        """Append an operation, pruning stale/overflow rows first."""
        now = time.time() if now is None else now
        with self._lock:
            self._prune(now)
            self._conn.execute(
                "INSERT INTO ops (enqueued_at, payload) VALUES (?, ?)",
                (now, _dumps(op)),
            )
            self._conn.commit()

    def peek(self, limit: int) -> list[tuple[int, dict]]:
        """Return up to ``limit`` oldest operations as (row_id, op)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, payload FROM ops ORDER BY id ASC LIMIT ?", (limit,)
            ).fetchall()
        return [(rid, _loads(text)) for rid, text in rows]

    def delete(self, ids: Iterable[int]) -> None:
        ids = list(ids)
        if not ids:
            return
        with self._lock:
            self._conn.executemany("DELETE FROM ops WHERE id = ?", [(i,) for i in ids])
            self._conn.commit()

    def count(self) -> int:
        with self._lock:
            (n,) = self._conn.execute("SELECT COUNT(*) FROM ops").fetchone()
        return int(n)

    def __len__(self) -> int:
        return self.count()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _prune(self, now: float) -> None:
        """Drop rows older than ``max_age_s`` and trim to ``max_rows`` (caller holds lock)."""
        cutoff = now - self._max_age_s
        self._conn.execute("DELETE FROM ops WHERE enqueued_at < ?", (cutoff,))
        self._conn.execute(
            """
            DELETE FROM ops WHERE id IN (
                SELECT id FROM ops ORDER BY id DESC LIMIT -1 OFFSET ?
            )
            """,
            (self._max_rows,),
        )


class Store:
    """Owns Firestore writes and the offline buffer."""

    def __init__(
        self,
        config: Config,
        local_queue: LocalQueue,
        client: Any = None,
        *,
        start_worker: bool = True,
        flush_interval_s: float = 2.0,
        batch_size: int = 50,
    ) -> None:
        self._config = config
        self._queue = local_queue
        self._client = client if client is not None else _make_client(config)
        self._flush_interval_s = flush_interval_s
        self._batch_size = batch_size

        self._inbox: "queue.Queue[Any]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._online = True  # last known connectivity, for logging transitions

        if start_worker:
            self.start()

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._writer_loop, name="store-writer", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._inbox.put(_STOP)
        if self._thread:
            self._thread.join(timeout=5.0)

    @property
    def client(self) -> Any:
        """The underlying Firestore client (used for snapshot listeners)."""
        return self._client

    @property
    def robot_path(self) -> str:
        return f"robots/{self._config.robot_id}"

    # -- high-level write helpers -------------------------------------------

    def update_robot(self, data: dict) -> None:
        """Merge fields into the robot's top-level document."""
        self._submit({"kind": "set", "path": self.robot_path, "data": data, "merge": True})

    def add_telemetry(self, data: dict) -> str:
        """Append a history document; returns the generated id."""
        doc_id = utcnow().strftime("%Y%m%dT%H%M%S%f") + "-" + uuid.uuid4().hex[:6]
        self._submit(
            {
                "kind": "set",
                "path": f"{self.robot_path}/telemetry/{doc_id}",
                "data": data,
                "merge": False,
            }
        )
        return doc_id

    def add_event(self, data: dict, *, event_id: Optional[str] = None) -> str:
        """Append an event document; returns its id."""
        event_id = event_id or (utcnow().strftime("%Y%m%dT%H%M%S%f") + "-" + uuid.uuid4().hex[:6])
        self._submit(
            {
                "kind": "set",
                "path": f"{self.robot_path}/events/{event_id}",
                "data": data,
                "merge": False,
            }
        )
        return event_id

    def set_ai(self, event_id: str, data: dict) -> None:
        """Write the AI explanation document for a PURIFY episode."""
        self._submit(
            {
                "kind": "set",
                "path": f"{self.robot_path}/ai/{event_id}",
                "data": data,
                "merge": False,
            }
        )

    def update_command(self, doc_id: str, data: dict) -> None:
        self._submit({"kind": "update", "path": f"{self.robot_path}/commands/{doc_id}", "data": data})

    def claim_command(self, doc_id: str) -> bool:
        """Atomically move a command from ``pending`` to ``processing``.

        Returns True if this caller won the claim. Runs synchronously (not
        through the offline buffer): a command can only arrive while online, so
        claiming it needs connectivity anyway. Guarantees exactly-once handling
        even across a restart, since the status is persisted before we act.
        """
        from google.cloud import firestore  # type: ignore

        ref = self._client.document(f"{self.robot_path}/commands/{doc_id}")
        txn = self._client.transaction()

        @firestore.transactional
        def claim(transaction) -> bool:
            snap = ref.get(transaction=transaction)
            if not snap.exists or (snap.to_dict() or {}).get("status") != "pending":
                return False
            transaction.update(ref, {"status": "processing"})
            return True

        return bool(claim(txn))

    def get_robot(self) -> Optional[dict]:
        """Read the robot document once (used to restore state on boot)."""
        try:
            snap = self._client.document(self.robot_path).get()
            return snap.to_dict() if snap.exists else None
        except Exception:
            log.warning("Could not read robot doc on boot (offline?)")
            return None

    def update_schedule(self, doc_id: str, data: dict) -> None:
        self._submit({"kind": "update", "path": f"{self.robot_path}/schedules/{doc_id}", "data": data})

    # -- queueing ------------------------------------------------------------

    def _submit(self, op: dict) -> None:
        """Hand an operation to the writer thread (non-blocking)."""
        self._inbox.put(op)

    # -- writer thread -------------------------------------------------------

    def _writer_loop(self) -> None:
        while True:
            try:
                item = self._inbox.get(timeout=self._flush_interval_s)
            except queue.Empty:
                # Idle: keep trying to drain any backlog.
                self._flush_backlog()
                continue
            if item is _STOP:
                break
            self._drain_and_write(item)

    def _drain_and_write(self, op: dict) -> None:
        """Write ``op``, keeping it behind any existing backlog."""
        if len(self._queue) > 0:
            self._flush_backlog()
            if len(self._queue) > 0:
                # Still offline: this op must wait behind the backlog.
                self._queue.enqueue(op)
                return
        if not self._apply(op):
            self._queue.enqueue(op)
            self._set_online(False)

    def _flush_backlog(self) -> None:
        """Replay buffered operations in FIFO order until one fails."""
        while True:
            batch = self._queue.peek(self._batch_size)
            if not batch:
                self._set_online(True)
                return
            applied: list[int] = []
            for row_id, op in batch:
                if self._apply(op):
                    applied.append(row_id)
                else:
                    self._queue.delete(applied)
                    self._set_online(False)
                    return
            self._queue.delete(applied)

    def _apply(self, op: dict) -> bool:
        """Apply a single operation to Firestore. Returns success."""
        try:
            doc = self._client.document(op["path"])
            if op["kind"] == "set":
                doc.set(op["data"], merge=op.get("merge", False))
            elif op["kind"] == "update":
                doc.update(op["data"])
            else:  # pragma: no cover - guarded by our own op construction
                raise ValueError(f"Unknown op kind: {op['kind']!r}")
            return True
        except Exception:
            log.warning("Firestore write failed; buffering (path=%s)", op.get("path"))
            return False

    def _set_online(self, online: bool) -> None:
        if online != self._online:
            self._online = online
            log.info(
                "Firestore connectivity %s (buffered=%d)",
                "restored" if online else "lost",
                len(self._queue),
            )


def _make_client(config: Config) -> Any:
    """Create a real Firestore client. Imported lazily so tests need no creds."""
    from google.cloud import firestore  # type: ignore

    return firestore.Client(project=config.project_id)

"""Shared test fakes and fixtures.

These avoid any real Firestore / Cloud Storage dependency. Firestore writes are
recorded in memory; connectivity can be toggled to exercise the offline path.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest


class FakeStore:
    """Records Store write calls without touching Firestore."""

    def __init__(self) -> None:
        self.robot_path = "robots/test-bot"
        self.commands: list[tuple[str, dict]] = []
        self.events: list[dict] = []
        self.schedules: list[tuple[str, dict]] = []
        self.ai: list[tuple[str, dict]] = []
        self.telemetry: list[dict] = []
        self.robot_updates: list[dict] = []
        self.claimed: set[str] = set()

    def claim_command(self, doc_id: str) -> bool:
        if doc_id in self.claimed:
            return False
        self.claimed.add(doc_id)
        return True

    def update_command(self, doc_id: str, data: dict) -> None:
        self.commands.append((doc_id, data))

    def add_event(self, data: dict, *, event_id: str | None = None) -> str:
        self.events.append(data)
        return event_id or f"evt-{len(self.events)}"

    def update_schedule(self, doc_id: str, data: dict) -> None:
        self.schedules.append((doc_id, data))

    def set_ai(self, event_id: str, data: dict) -> None:
        self.ai.append((event_id, data))

    def add_telemetry(self, data: dict) -> str:
        self.telemetry.append(data)
        return f"tel-{len(self.telemetry)}"

    def update_robot(self, data: dict) -> None:
        self.robot_updates.append(data)


class FakeDoc:
    def __init__(self, client: "FakeFirestore", path: str) -> None:
        self._client = client
        self._path = path

    def set(self, data: dict, merge: bool = False) -> None:
        self._client._write(self._path, data, merge)

    def update(self, data: dict) -> None:
        self._client._write(self._path, data, True)


class FakeFirestore:
    """Minimal Firestore client: toggle ``online`` to simulate outages."""

    def __init__(self) -> None:
        self.online = True
        self.docs: dict[str, dict] = {}
        self.applied_order: list[str] = []

    def document(self, path: str) -> FakeDoc:
        return FakeDoc(self, path)

    def _write(self, path: str, data: dict, merge: bool) -> None:
        if not self.online:
            raise RuntimeError("simulated network failure")
        if merge:
            self.docs.setdefault(path, {}).update(data)
        else:
            self.docs[path] = dict(data)
        self.applied_order.append(path)


class Clock:
    """A manually-advanced monotonic clock for deterministic tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def utc(*args: int) -> datetime:
    """Build a UTC datetime, e.g. utc(2025, 1, 15, 14, 0)."""
    return datetime(*args, tzinfo=timezone.utc)


@pytest.fixture
def fake_store() -> FakeStore:
    return FakeStore()


@pytest.fixture
def fake_firestore() -> FakeFirestore:
    return FakeFirestore()

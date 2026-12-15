"""Tests for the SQLite offline buffer and ordered flush on reconnect."""

from __future__ import annotations

from types import SimpleNamespace

from backend.store import LocalQueue
from backend.store import Store


def op(path: str, value: int) -> dict:
    return {"kind": "set", "path": path, "data": {"v": value}, "merge": False}


# -- LocalQueue --------------------------------------------------------------


def test_fifo_peek_and_delete(tmp_path):
    q = LocalQueue(str(tmp_path / "q.db"))
    for i in range(3):
        q.enqueue(op(f"p/{i}", i))

    batch = q.peek(10)
    assert [data["data"]["v"] for _, data in batch] == [0, 1, 2]

    q.delete([batch[0][0]])
    assert [d["data"]["v"] for _, d in q.peek(10)] == [1, 2]
    q.close()


def test_prunes_entries_older_than_max_age(tmp_path):
    q = LocalQueue(str(tmp_path / "q.db"), max_age_s=600)
    q.enqueue(op("old", 0), now=0.0)
    q.enqueue(op("new", 1), now=1000.0)  # prunes anything older than 400

    remaining = [d["path"] for _, d in q.peek(10)]
    assert remaining == ["new"]
    q.close()


def test_row_cap_is_bounded(tmp_path):
    q = LocalQueue(str(tmp_path / "q.db"), max_rows=3)
    for i in range(10):
        q.enqueue(op(f"p/{i}", i))

    assert q.count() <= 4  # capped (allowing the just-inserted row)
    newest = [d["data"]["v"] for _, d in q.peek(10)]
    assert 9 in newest and 0 not in newest
    q.close()


# -- Store flush -------------------------------------------------------------


def make_store(tmp_path, fake_firestore) -> Store:
    config = SimpleNamespace(robot_id="test-bot", project_id="p", bucket="b")
    queue = LocalQueue(str(tmp_path / "q.db"))
    return Store(config, queue, client=fake_firestore, start_worker=False)


def test_writes_buffer_while_offline(tmp_path, fake_firestore):
    store = make_store(tmp_path, fake_firestore)
    fake_firestore.online = False

    store._drain_and_write(op("robots/test-bot/telemetry/1", 1))
    store._drain_and_write(op("robots/test-bot/telemetry/2", 2))

    assert len(store._queue) == 2
    assert fake_firestore.docs == {}


def test_flush_replays_in_order_on_reconnect(tmp_path, fake_firestore):
    store = make_store(tmp_path, fake_firestore)
    fake_firestore.online = False
    store._drain_and_write(op("robots/test-bot/telemetry/1", 1))
    store._drain_and_write(op("robots/test-bot/telemetry/2", 2))

    fake_firestore.online = True
    store._flush_backlog()

    assert len(store._queue) == 0
    assert fake_firestore.applied_order == [
        "robots/test-bot/telemetry/1",
        "robots/test-bot/telemetry/2",
    ]


def test_new_write_queues_behind_backlog(tmp_path, fake_firestore):
    store = make_store(tmp_path, fake_firestore)
    fake_firestore.online = False
    store._drain_and_write(op("robots/test-bot/telemetry/1", 1))

    # Link is back, but there is a backlog: the new op must land after it.
    fake_firestore.online = True
    store._drain_and_write(op("robots/test-bot/telemetry/2", 2))

    assert fake_firestore.applied_order == [
        "robots/test-bot/telemetry/1",
        "robots/test-bot/telemetry/2",
    ]
    assert len(store._queue) == 0


def test_online_write_goes_direct(tmp_path, fake_firestore):
    store = make_store(tmp_path, fake_firestore)
    store._drain_and_write(op("robots/test-bot/events/1", 1))
    assert fake_firestore.docs["robots/test-bot/events/1"] == {"v": 1}
    assert len(store._queue) == 0

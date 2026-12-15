"""Tests for PURIFY edge detection and the minimum-interval debounce."""

from __future__ import annotations

from backend.telemetry import PurifyDetector

from .conftest import Clock


def test_fires_only_on_edge_into_purify():
    det = PurifyDetector(min_interval_s=30, monotonic=Clock())
    assert det.update("PATROL") is False
    assert det.update("PURIFY") is True   # edge
    assert det.update("PURIFY") is False  # still purifying, no new edge
    assert det.update("SEEK") is False


def test_debounce_blocks_rapid_reentry():
    clock = Clock()
    det = PurifyDetector(min_interval_s=30, monotonic=clock)

    assert det.update("PURIFY") is True   # first episode
    det.update("PATROL")

    clock.advance(10)                     # only 10s later
    assert det.update("PURIFY") is False  # debounced


def test_fires_again_after_interval():
    clock = Clock()
    det = PurifyDetector(min_interval_s=30, monotonic=clock)

    assert det.update("PURIFY") is True
    det.update("PATROL")

    clock.advance(31)                     # past the 30s window
    assert det.update("PURIFY") is True


def test_initial_purify_counts_as_edge():
    # First reading ever is already PURIFY.
    det = PurifyDetector(min_interval_s=30, monotonic=Clock())
    assert det.update("PURIFY") is True


def test_manual_purify_is_skipped_without_consuming_debounce():
    clock = Clock()
    det = PurifyDetector(min_interval_s=30, monotonic=clock)

    assert det.update("PURIFY", skip=True) is False  # manual purify: no AI
    det.update("PATROL")
    # A later autonomous PURIFY soon after must still fire (debounce not consumed).
    assert det.update("PURIFY", skip=False) is True

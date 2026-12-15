"""Tests for sharpest-frame selection, using synthetic images."""

from __future__ import annotations

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from backend.camera import laplacian_sharpness, pick_sharpest


def _sharp_frame() -> np.ndarray:
    # High-frequency stripes -> large Laplacian variance.
    frame = np.zeros((120, 120, 3), dtype=np.uint8)
    frame[::2] = 255
    return frame


def _blurry_frame() -> np.ndarray:
    return cv2.GaussianBlur(_sharp_frame(), (11, 11), 6)


def test_sharp_scores_higher_than_blurry():
    assert laplacian_sharpness(_sharp_frame()) > laplacian_sharpness(_blurry_frame())


def test_pick_sharpest_returns_the_sharp_frame():
    sharp, blurry = _sharp_frame(), _blurry_frame()
    chosen, score = pick_sharpest([blurry, sharp, blurry])
    assert np.array_equal(chosen, sharp)
    assert score == laplacian_sharpness(sharp)


def test_pick_sharpest_rejects_empty():
    from backend.camera import CameraError

    with pytest.raises(CameraError):
        pick_sharpest([])

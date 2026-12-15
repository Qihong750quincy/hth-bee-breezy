"""Tests for the AiRunner: blurry flag, confidence cap, and ai doc shape."""

from __future__ import annotations

from types import SimpleNamespace

from backend.ai_hook import AiRunner

from .conftest import FakeStore


def config(min_sharpness=100.0):
    return SimpleNamespace(
        camera_index=0, capture_delay_s=0.0, min_sharpness=min_sharpness, photo_retention_days=7
    )


class FakeCamera:
    def __init__(self, sharpness):
        self._sharpness = sharpness
        self.closed = False

    def capture_sharpest(self):
        return "/tmp/does-not-exist.jpg", self._sharpness

    def close(self):
        self.closed = True


class FakeUploader:
    def upload_photo(self, local_path, unix_ts):
        return f"robots/bee-01/photos/{unix_ts}.jpg"


def run(store, camera, explain_result):
    runner = AiRunner(config(), store, FakeUploader(), camera, explain_fn=lambda p, r: explain_result)
    runner._run({"hum_pct": 60, "temp_c": 23}, 1734273072, {"hum_pct": 45, "temp_c": 23})
    return store.ai[-1][1]


def test_sharp_photo_keeps_confidence_and_records_sharpness():
    store = FakeStore()
    doc = run(store, FakeCamera(sharpness=500.0),
              {"cause": "mist", "label": "steam", "confidence": 0.9})
    assert doc["blurry"] is False
    assert doc["confidence"] == 0.9
    assert doc["sharpness"] == 500.0
    assert doc["storage_path"].endswith("1734273072.jpg")
    assert "expire_at" in doc


def test_blurry_photo_sets_flag_and_caps_confidence():
    store = FakeStore()
    doc = run(store, FakeCamera(sharpness=10.0),
              {"cause": "mist", "label": "steam", "confidence": 0.9})
    assert doc["blurry"] is True
    assert doc["confidence"] == 0.5  # capped


def test_passes_sharpness_into_explain():
    store = FakeStore()
    seen = {}

    def explain(path, reading):
        seen.update(reading)
        return {"cause": "x", "label": "unknown", "confidence": 0.2}

    runner = AiRunner(config(), store, FakeUploader(), FakeCamera(42.0), explain_fn=explain)
    runner._run({"hum_pct": 60}, 111, {})
    assert seen["image_sharpness"] == 42.0

"""Camera capture via OpenCV, selecting the sharpest frame.

The robot stops moving on PURIFY, so the caller waits briefly (CAPTURE_DELAY_S)
before capturing. Each capture discards a few warm-up frames (auto-exposure),
grabs several frames, and keeps the sharpest by variance-of-Laplacian — a
standard blur metric. The handle is kept open across captures.

``laplacian_sharpness`` and ``pick_sharpest`` are pure functions so frame
selection can be unit-tested with synthetic images.
"""

from __future__ import annotations

import logging
import os
import tempfile
from typing import Any, Optional

from .config import CAMERA_MAX_WIDTH_PX

log = logging.getLogger(__name__)

WARMUP_FRAMES = 3
CAPTURE_FRAMES = 5


class CameraError(RuntimeError):
    """Raised when a frame cannot be captured."""


def laplacian_sharpness(frame: Any) -> float:
    """Variance of the Laplacian of a BGR (or gray) frame. Higher = sharper."""
    import cv2  # type: ignore

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def pick_sharpest(frames: list) -> tuple[Any, float]:
    """Return the (frame, score) with the highest Laplacian variance."""
    if not frames:
        raise CameraError("no frames to choose from")
    scored = [(f, laplacian_sharpness(f)) for f in frames]
    return max(scored, key=lambda fs: fs[1])


class Camera:
    """Persistent USB camera; captures the sharpest of several frames."""

    def __init__(self, index: int, *, max_width: int = CAMERA_MAX_WIDTH_PX) -> None:
        self._index = index
        self._max_width = max_width
        self._cap: Optional[Any] = None

    def _ensure_open(self) -> Any:
        import cv2  # type: ignore

        if self._cap is None or not self._cap.isOpened():
            self._cap = cv2.VideoCapture(self._index)
            if not self._cap.isOpened():
                raise CameraError(f"Camera index {self._index} could not be opened")
        return self._cap

    def capture_sharpest(self) -> tuple[str, float]:
        """Capture frames and write the sharpest as JPEG. Returns (path, score)."""
        import cv2  # type: ignore

        cap = self._ensure_open()
        for _ in range(WARMUP_FRAMES):
            cap.read()
        frames = []
        for _ in range(CAPTURE_FRAMES):
            ok, frame = cap.read()
            if ok and frame is not None:
                frames.append(frame)
        if not frames:
            raise CameraError("Failed to read any frame from the camera")

        best, score = pick_sharpest(frames)

        height, width = best.shape[:2]
        if width > self._max_width:
            scale = self._max_width / float(width)
            best = cv2.resize(best, (self._max_width, int(round(height * scale))),
                              interpolation=cv2.INTER_AREA)

        fd, path = tempfile.mkstemp(prefix="beebreezy-", suffix=".jpg")
        os.close(fd)
        if not cv2.imwrite(path, best, [cv2.IMWRITE_JPEG_QUALITY, 85]):
            raise CameraError("Failed to encode JPEG")
        return path, score

    def close(self) -> None:
        if self._cap is not None:
            self._cap.release()
            self._cap = None

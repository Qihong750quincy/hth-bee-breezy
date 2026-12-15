"""AI explanation hook with timeout and rule-based fallback.

The real model is implemented by the AI teammate behind this signature:

    explain(image_path: str | None, reading: dict) -> {"cause": str,
                                                        "label": str,
                                                        "confidence": float}

``label`` is one of ``smoke`` / ``steam`` / ``cooking`` / ``unknown``;
``confidence`` is 0..1; ``cause`` is one short plain-English sentence.

The shipped :func:`explain` raises ``NotImplementedError`` so the fallback is
used until the real model lands. :func:`run_explain` enforces a 4 s timeout and
falls back to the rule-based explanation on timeout or error, tagging the result
``source = "api"`` or ``"fallback"``.

:class:`AiRunner` drives the whole PURIFY pipeline on a background worker
(capture -> upload -> explain -> write the ai doc), so the reading loop is never
blocked.
"""

from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import timedelta
from typing import Callable, Optional, TypedDict

from .camera import Camera
from .config import AI_TIMEOUT_S, Config
from .events import EventLog
from .store import Store, utcnow
from .uploader import Uploader

log = logging.getLogger(__name__)

FALLBACK_CONFIDENCE = 0.3
HUMIDITY_RISE_POINTS = 10.0
TEMP_RISE_C = 2.0
BLURRY_CONFIDENCE_CAP = 0.5


class Explanation(TypedDict):
    cause: str
    label: str
    confidence: float


ExplainFn = Callable[[Optional[str], dict], Explanation]


def explain(image_path: Optional[str], reading: dict) -> Explanation:
    """Stub model. The AI teammate replaces this with the real implementation."""
    raise NotImplementedError("Real AI model not wired in yet")


def rule_based_fallback(reading: dict, baseline: dict) -> Explanation:
    """Explain from readings vs the previous-60 s baseline. First match wins."""
    hum = _num(reading.get("hum_pct"))
    temp = _num(reading.get("temp_c"))
    base_hum = _num(baseline.get("hum_pct"))
    base_temp = _num(baseline.get("temp_c"))

    if hum is not None and base_hum is not None and (hum - base_hum) >= HUMIDITY_RISE_POINTS:
        return {"cause": "Possible mist or steam, such as a humidifier or kettle",
                "label": "steam", "confidence": FALLBACK_CONFIDENCE}
    if temp is not None and base_temp is not None and (temp - base_temp) >= TEMP_RISE_C:
        return {"cause": "Possible smoke or a heat source",
                "label": "smoke", "confidence": FALLBACK_CONFIDENCE}
    return {"cause": "Air quality dropped; cause unknown",
            "label": "unknown", "confidence": FALLBACK_CONFIDENCE}


def run_explain(
    image_path: Optional[str],
    reading: dict,
    baseline: dict,
    *,
    explain_fn: Optional[ExplainFn] = None,
    timeout_s: float = AI_TIMEOUT_S,
) -> dict:
    """Run the AI hook with a timeout; fall back to rules on timeout/error.

    Returns the explanation with an added ``source`` field (``api``/``fallback``).
    """
    fn = explain_fn or explain
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(fn, image_path, reading).result(timeout=timeout_s)
        if not _valid(result):
            raise ValueError(f"Hook returned malformed result: {result!r}")
        return {**result, "source": "api"}
    except FutureTimeout:
        log.warning("AI hook timed out after %.1fs; using fallback", timeout_s)
    except Exception:
        log.warning("AI hook failed; using fallback", exc_info=True)
    return {**rule_based_fallback(reading, baseline), "source": "fallback"}


def _valid(result: object) -> bool:
    return (
        isinstance(result, dict)
        and isinstance(result.get("cause"), str)
        and isinstance(result.get("label"), str)
        and isinstance(result.get("confidence"), (int, float))
    )


def _num(value: object) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) else None


def _one_line(exc: Exception) -> str:
    return str(exc).splitlines()[0][:200] if str(exc) else exc.__class__.__name__


class AiRunner:
    """Drives the PURIFY pipeline on a background worker (autonomous PURIFY only).

    capture the sharpest frame -> upload -> run the hook (4 s timeout, fallback)
    -> write robots/{id}/ai/purify-{unix_ts}. The ai doc stores the storage
    *path* (not a URL) and an ``expire_at`` for TTL cleanup; a blurry frame
    (sharpness < MIN_SHARPNESS) still gets an explanation but with capped
    confidence and ``blurry: true``.
    """

    def __init__(
        self,
        config: Config,
        store: Store,
        uploader: Uploader,
        camera: Camera,
        *,
        explain_fn: Optional[ExplainFn] = None,
    ) -> None:
        self._config = config
        self._store = store
        self._uploader = uploader
        self._camera = camera
        self._events = EventLog(store)
        self._explain_fn = explain_fn
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ai-job")

    def submit(self, reading: dict, unix_ts: int, baseline: dict) -> None:
        """Queue an AI job (non-blocking)."""
        self._pool.submit(self._run, reading, unix_ts, baseline)

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._camera.close()

    def _run(self, reading: dict, unix_ts: int, baseline: dict) -> None:
        event_id = f"purify-{unix_ts}"
        time.sleep(self._config.capture_delay_s)  # let the robot settle before the shot

        local_path, sharpness = self._capture(event_id)
        storage_path = self._upload(local_path, unix_ts, event_id)
        blurry = sharpness is not None and sharpness < self._config.min_sharpness

        try:
            result = run_explain(
                local_path, {**reading, "image_sharpness": sharpness}, baseline,
                explain_fn=self._explain_fn,
            )
            confidence = result["confidence"]
            if blurry:
                confidence = min(confidence, BLURRY_CONFIDENCE_CAP)

            now = utcnow()
            self._store.set_ai(event_id, {
                "cause": result["cause"],
                "label": result["label"],
                "confidence": confidence,
                "source": result["source"],
                "sharpness": sharpness,
                "blurry": blurry,
                "storage_path": storage_path,
                "reading": reading,
                "created_at": now,
                "expire_at": now + timedelta(days=self._config.photo_retention_days),
            })
            log.info("AI explanation written", extra={"fields": {
                "event_id": event_id, "source": result["source"], "blurry": blurry}})
        except Exception:
            log.exception("AI job failed for %s", event_id)
        finally:
            if local_path and os.path.exists(local_path):
                try:
                    os.remove(local_path)  # local temp only; Storage photo kept for the app
                except OSError:
                    pass

    def _capture(self, event_id: str) -> tuple[Optional[str], Optional[float]]:
        try:
            return self._camera.capture_sharpest()
        except Exception as exc:
            log.exception("Camera capture failed for %s", event_id)
            self._events.log("camera_error", event_id=event_id, error=_one_line(exc))
            return None, None

    def _upload(self, local_path: Optional[str], unix_ts: int, event_id: str) -> Optional[str]:
        if not local_path:
            return None
        storage_path = self._uploader.upload_photo(local_path, unix_ts)
        if storage_path is None:
            self._events.log("upload_error", event_id=event_id, error="upload to Cloud Storage failed")
        return storage_path

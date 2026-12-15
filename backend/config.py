"""Configuration loaded from environment variables.

All settings come from the environment (optionally seeded from a `.env` file).
Secrets stay out of code; Google credentials are provided via
``GOOGLE_APPLICATION_CREDENTIALS``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo

try:
    from dotenv import load_dotenv
except Exception:  # pragma: no cover
    def load_dotenv(*_args, **_kwargs) -> bool:  # type: ignore[misc]
        return False


# Fixed timings and thresholds from the design doc.
TELEMETRY_HISTORY_INTERVAL_S = 5.0
HEARTBEAT_INTERVAL_S = 5.0
TELEMETRY_TTL_HOURS = 24
READING_OFFLINE_TIMEOUT_S = 3.0
COMMAND_MAX_AGE_S = 10.0
MANUAL_DRIVE_MAX_AGE_S = 1.0
MANUAL_DRIVE_TIMEOUT_S = 1.0  # auto-STOP if no new MANUAL_DRIVE within this window
COMMAND_RETRIES = 1
AI_TIMEOUT_S = 4.0
AI_MIN_INTERVAL_S = 30.0
AI_BASELINE_WINDOW_S = 60.0
PHOTO_RETENTION_DAYS_DEFAULT = 7
CAMERA_MAX_WIDTH_PX = 1280
SCHEDULE_TICK_S = 30.0
SCHEDULE_FIRE_WINDOW_S = 120.0
SCHEDULE_MAX_DURATION_MIN = 240
QUEUE_MAX_AGE_S = 600.0  # ~10 minutes of buffered writes
QUEUE_MAX_ROWS = 5000


def _get(name: str, default: str | None = None, *, required: bool = False) -> str:
    value = os.environ.get(name, default)
    if required and not value:
        raise RuntimeError(f"Required environment variable {name} is not set")
    return value or ""


def _get_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"Environment variable {name} must be an integer") from exc


def _get_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise RuntimeError(f"Environment variable {name} must be a number") from exc


@dataclass(frozen=True)
class Config:
    robot_id: str
    project_id: str
    bucket: str
    serial_mode: str  # "fake" | "real"
    real_serial_module: str
    camera_index: int
    timezone_name: str
    queue_db_path: str
    log_level: str
    manual_speed: int
    manual_turn_speed: int
    photo_retention_days: int
    capture_delay_s: float
    min_sharpness: float

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    @property
    def use_fake_serial(self) -> bool:
        return self.serial_mode.lower() == "fake"


def load_config(*, load_env_file: bool = True) -> Config:
    """Load and validate configuration from the environment."""
    if load_env_file:
        load_dotenv()

    timezone_name = _get("TIMEZONE", "America/Toronto")
    ZoneInfo(timezone_name)  # fail fast on a bad zone

    serial_mode = _get("SERIAL_MODE", "fake").lower()
    if serial_mode not in ("fake", "real"):
        raise RuntimeError("SERIAL_MODE must be 'fake' or 'real'")

    return Config(
        robot_id=_get("ROBOT_ID", "bee-01"),
        project_id=_get("GCP_PROJECT_ID", required=True),
        bucket=_get("STORAGE_BUCKET", required=True),
        serial_mode=serial_mode,
        real_serial_module=_get("REAL_SERIAL_MODULE", "embedded_serial"),
        camera_index=_get_int("CAMERA_INDEX", 0),
        timezone_name=timezone_name,
        queue_db_path=_get("QUEUE_DB", "queue.db"),
        log_level=_get("LOG_LEVEL", "INFO").upper(),
        manual_speed=_get_int("MANUAL_SPEED", 50),
        manual_turn_speed=_get_int("MANUAL_TURN_SPEED", 40),
        photo_retention_days=_get_int("PHOTO_RETENTION_DAYS", PHOTO_RETENTION_DAYS_DEFAULT),
        capture_delay_s=_get_float("CAPTURE_DELAY_S", 0.8),
        min_sharpness=_get_float("MIN_SHARPNESS", 100.0),
    )

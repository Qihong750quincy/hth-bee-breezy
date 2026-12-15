"""Cloud Storage uploads.

Uploads photos to ``robots/<robot_id>/photos/<unix_ts>.jpg`` and returns the
storage path (not a URL). The app resolves a download URL with the Firebase
Storage SDK, so the backend never mints signed URLs.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from .config import Config

log = logging.getLogger(__name__)


class Uploader:
    """Thin wrapper over a Cloud Storage bucket."""

    def __init__(self, config: Config, client: Any = None) -> None:
        self._config = config
        self._client = client
        self._bucket: Any = None

    def _ensure_bucket(self) -> Any:
        if self._bucket is None:
            if self._client is None:
                from google.cloud import storage  # type: ignore

                self._client = storage.Client(project=self._config.project_id)
            self._bucket = self._client.bucket(self._config.bucket)
        return self._bucket

    def storage_path(self, unix_ts: int) -> str:
        return f"robots/{self._config.robot_id}/photos/{unix_ts}.jpg"

    def upload_photo(self, local_path: str, unix_ts: int) -> Optional[str]:
        """Upload a local JPEG. Returns the storage path, or None on failure."""
        path = self.storage_path(unix_ts)
        try:
            blob = self._ensure_bucket().blob(path)
            blob.upload_from_filename(local_path, content_type="image/jpeg")
            log.info("Uploaded photo", extra={"fields": {"storage_path": path}})
            return path
        except Exception:
            log.exception("Photo upload failed (path=%s)", path)
            return None

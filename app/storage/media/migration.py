"""Detection of a media storage backend switch.

The media files are never migrated between backends. To force a full
re-download after a switch, the ``media.last_usn`` marker of every
account is reset to 0.
"""

from __future__ import annotations
from app.config import Settings

import contextlib
import logging
import os
from pathlib import Path

from app.storage.account import LAST_USN_FILE
from app.storage.media.s3 import KEY_PREFIX
from app.toolkit import ACCOUNTS_DIR, DATA_ROOT

logger = logging.getLogger(__name__)

#: File in the data root holding the signature of the active backend.
STORAGE_MARKER_FILE = "media.storage"


def reset_media_usn_if_storage_backend_changed(settings: Settings) -> None:
  """Resets the media USN when the storage backend has changed."""

  current = _storage_signature(settings)
  marker = _storage_marker_path()

  # Read the previous signature from the marker file. Read error is fatal.
  previous = _read_signature(marker)

  if previous is None:
    previous = "local"

  if previous != current:
    logger.warning(f"Storage backend changed: {previous} -> {current}, media_usn reset")
    _reset_media_usn()

  _write_signature_once(marker, current)


def _storage_marker_path() -> Path:
  """Returns the path of the file recording the active backend."""

  return DATA_ROOT / STORAGE_MARKER_FILE


def _storage_signature(settings: Settings) -> str:
  """Returns the signature of the configured media storage backend."""

  if not settings.s3_enabled:
    return "local"
  
  return f"s3|{settings.s3_endpoint}|{settings.s3_bucket}|{settings.s3_region}|{KEY_PREFIX}"


def _read_signature(marker: Path) -> str | None:
  """Returns the recorded signature."""

  try:
    content = marker.read_text(encoding="utf-8").strip()
    return content
  except FileNotFoundError:
    return None


def _write_signature_once(marker: Path, signature: str) -> bool:
  """Writes the signature to the marker file in one atomic step.

  Returns:
    True if the marker was written.
  """

  tmp = marker.with_name(f"{marker.name}.{os.getpid()}.tmp")
  try:
    marker.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(signature, encoding="utf-8")
    os.replace(tmp, marker)
    return True
  except OSError:
    logger.exception("Failed to write the media storage marker: %r", marker)
    with contextlib.suppress(OSError):
      tmp.unlink(missing_ok=True)

    raise


def _reset_media_usn() -> None:
  """Sets ``media.last_usn`` of every existing account to 0."""

  if not ACCOUNTS_DIR.is_dir():
    return

  for account_dir in ACCOUNTS_DIR.iterdir():
    if not account_dir.is_dir():
      continue

    usn_path = account_dir / LAST_USN_FILE
    if not usn_path.exists():
      continue

    try:
      usn_path.write_text("0", encoding="utf-8")
    except OSError:
      logger.exception(f"Failed to reset media USN: {usn_path}")

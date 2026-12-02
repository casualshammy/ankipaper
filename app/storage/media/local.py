"""Local filesystem media storage backend."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Sequence
from pathlib import Path

from app.storage.account import MEDIA_DIR_NAME
from app.storage.media.base import MediaStore, MediaStoreError, safe_media_path
from app.toolkit import ACCOUNTS_DIR
from app.toolkit.account_toolkit import get_account_logger


class LocalMediaStore(MediaStore):
  """Media storage backed by the local ``collection.media/`` directory.

  Args:
    account_id: sanitized account id; the media directory is
      ``accounts/<account_id>/collection.media``.
  """

  _logger: logging.Logger
  _media_dir: Path

  def __init__(self, account_id: str) -> None:
    self._logger = get_account_logger(__name__, account_id)
    self._media_dir = ACCOUNTS_DIR / account_id / MEDIA_DIR_NAME

  def put(self, name: str, data: bytes) -> bool:
    """Stores ``data`` under ``name`` inside the media directory.

    Returns:
      ``True`` if the file was written, ``False`` if the name was
      rejected as unsafe.

    Raises:
      MediaStoreError: if the file could not be written.
    """

    target = safe_media_path(name, self._media_dir)
    if target is None:
      self._logger.warning(f"Skipping media file with unsafe filename: {name}")
      return False

    try:
      target.parent.mkdir(parents=True, exist_ok=True)
      target.write_bytes(data)
      return True
    except Exception as exc:
      raise MediaStoreError(f"Failed to write media file {name!r}: {exc}") from exc


  def delete(self, name: str) -> bool:
    """Removes the local file stored under ``name``.

    Returns:
      ``True`` if the file is gone afterwards, ``False`` if the name
      was rejected as unsafe.

    Raises:
      MediaStoreError: if the file could not be removed (permission
        denied, file in use, etc.). The media sync fails then and
        the deletion is retried on the next sync.
    """

    target = safe_media_path(name, self._media_dir)
    if target is None:
      self._logger.warning(f"Skipping media deletion with unsafe filename: {name}")
      return False
    
    try:
      target.unlink()
      return True
    except FileNotFoundError:
      return True
    except Exception as exc:
      raise MediaStoreError(f"Failed to delete media file {name!r}: {exc}") from exc
    

  def url_for(self, name: str) -> str:
    """Returns the ``/ms/`` path served by our media route."""

    return f"/ms/{name}"

  def filter_existing(self, names: Sequence[str]) -> set[str]:
    """Returns the subset of ``names`` present in the media directory.

    Args:
      names: list of media file names.

    Returns:
      The names that exist on disk.
    """

    if not names:
      return set()

    present: set[str] = set()
    if self._media_dir.is_dir():
      for root, _, files in os.walk(self._media_dir):
        root_path = Path(root)
        for file_name in files:
          relative = (root_path / file_name).relative_to(self._media_dir)
          present.add(relative.as_posix())

    result: set[str] = set()
    for name in names:
      if name.replace("\\", "/") in present:
        result.add(name)

    return result

  def get_sha1_for_many(self, names: list[str]) -> dict[str, str | None]:
    """Returns the SHA1 hash for each of the given media file names.

    Args:
      names: list of media file names.

    Returns:
      A dictionary mapping each name to its SHA1 hash, or ``None`` if the
      file is missing or unreadable.
    """

    result: dict[str, str | None] = {}
    for name in names:
      target = safe_media_path(name, self._media_dir)
      if target is None or not target.is_file():
        result[name] = None
        continue

      try:
        with target.open("rb") as f:
          sha1 = hashlib.sha1()
          while chunk := f.read(60*1024):
            sha1.update(chunk)

        result[name] = sha1.hexdigest()
      except Exception as exc:
        self._logger.exception(f"Failed to read media file {name!r}: {exc}")
        result[name] = None
        
    return result
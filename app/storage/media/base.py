"""Media storage abstraction.

Defines the backend-independent contract used by the media-sync and the
card renderer.
"""

from __future__ import annotations

import abc
import mimetypes
from collections.abc import Iterable, Sequence
from pathlib import Path

_CONTENT_TYPES: dict[str, str] = {
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".png": "image/png",
  ".webp": "image/webp",
  ".otf": "font/otf",
  ".ttf": "font/ttf",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
  ".css": "text/css",
}

#: Fallback content type for unknown extensions.
_DEFAULT_CONTENT_TYPE = "application/octet-stream"

#: How many names the default ``delete_many`` implementation handles per
#: yielded chunk. Progress granularity only — not an API limit.
_DELETE_BATCH = 250


class MediaStoreError(Exception):
  """Raised when a media storage backend fails an operation."""


def safe_media_path(real_name: str, target_dir: Path) -> Path | None:
  """Resolves ``real_name`` within ``target_dir`` without escape.

  Returns the absolute destination path if it is a regular file inside
  ``target_dir``. Returns ``None`` if the name is absolute, contains
  traversal components (``..``) or NUL bytes, points through a
  symlink, or otherwise escapes ``target_dir`` after resolution.
  """

  parts = _is_safe_media_name_with_return(real_name)
  if parts is None:
    return None

  target_dir_resolved = target_dir.resolve()
  target = target_dir.joinpath(*parts).resolve()
  try:
    target.relative_to(target_dir_resolved)
  except ValueError:
    return None

  # Defence in depth: refuse to traverse any existing symlink under
  # ``target_dir``. ``ZipFile.open`` never produces symlinks, but a
  # previously extracted media file could be one pointing outside the
  # media directory.
  for ancestor in target.parents:
    if not ancestor.is_relative_to(target_dir_resolved):
      break
    if ancestor.is_symlink():
      return None
    
  return target


def is_safe_media_name(name: str) -> bool:
  """True if ``name`` is a safe media file name, False otherwise.

  Args:
    name: candidate media file name (as stored by AnkiWeb).
  """

  return _is_safe_media_name_with_return(name) is not None


def content_type_for(name: str) -> str:
  """Returns the content type to serve the media file ``name`` with."""

  suffix = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
  explicit = _CONTENT_TYPES.get(suffix)
  if explicit is not None:
    return explicit
  
  guessed, _ = mimetypes.guess_type(name)
  return guessed or _DEFAULT_CONTENT_TYPE


def _is_safe_media_name_with_return(name: str) -> list[str] | None:
  """Returns the path components of a safe media file name, or None if unsafe.

  Args:
    name: candidate media file name (as stored by AnkiWeb).
  """

  if not name or "\x00" in name:
    return None
  normalised = name.replace("\\", "/")
  if normalised.startswith("/"):
    return None
  if len(normalised) >= 2 and normalised[1] == ":":
    return None
  parts = [p for p in normalised.split("/") if p not in ("", ".")]
  if not parts:
    return None
  return parts if all(p != ".." for p in parts) else None


class MediaStore(abc.ABC):
  """Storage backend for the media files of a single account."""

  @abc.abstractmethod
  def put(self, name: str, data: bytes) -> bool:
    """Stores ``data`` under ``name``.

    Args:
      name: media file name (must pass :func:`is_safe_media_name`).
      data: raw file contents.

    Returns:
      ``True`` if the file was stored, ``False`` if the name was
      rejected as unsafe.

    Raises:
      MediaStoreError: if the backend failed to store the file.
    """

  @abc.abstractmethod
  def delete(self, name: str) -> bool:
    """Removes the file stored under ``name``.

    Returns:
      ``True`` if the file is gone afterwards (including the case
      when it never existed). ``False`` is returned **only** when
      the name was rejected as unsafe.

    Raises:
      MediaStoreError: if the backend failed to delete the file.
    """

  @abc.abstractmethod
  def url_for(self, name: str) -> str:
    """Returns the URL the browser should use to fetch ``name``."""    

  def delete_many(
      self,
      names: Sequence[str],
    ) -> Iterable[dict[str, bool]]:
    """Removes several files at once, reporting the result in chunks.

    The returned iterator is lazy: the deletions start only when it is
    consumed. Each yielded mapping covers one processed chunk of names —
    ``True`` when the file is gone, ``False`` when the name was rejected.
    Chunking lets the caller report progress while the deletion is still
    running.

    Raises:
      MediaStoreError: if the backend failed to delete a file.
    """

    for start in range(0, len(names), _DELETE_BATCH):
      chunk = names[start : start + _DELETE_BATCH]
      yield {name: self.delete(name) for name in chunk}

  @abc.abstractmethod
  def filter_existing(self, names: Sequence[str]) -> set[str]:
    """Returns the subset of ``names`` that is actually present in the storage.

    Args:
      names: media file names to check.

    Returns:
      The names that are present in the storage.
    """

  @abc.abstractmethod
  def get_sha1_for_many(self, names: list[str]) -> dict[str, str | None]:
    """Returns the SHA1 hash for each of the given media file names.

    Args:
      names: list of media file names.

    Returns:
      A dictionary mapping each name to its SHA1 hash, or ``None`` if the
      file is missing or unreadable.
    """

"""Parsing of the media zips downloaded from AnkiWeb."""

from __future__ import annotations

import json
import logging
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS: frozenset[str] = frozenset(
  {
    ".jpg", ".jpeg", ".png", ".webp",
    ".otf", ".ttf", ".woff", ".woff2",
  }
)

_META_ENTRY = "_meta"


@dataclass(frozen=True, slots=True)
class MediaEntry:
  """A single media file read from a media zip.

  ``data`` is ``None`` when the file was skipped because it exceeds
  the size limit. The entry is still reported, so that the caller can
  count the skipped files.
  """

  name: str
  """Real file name (the value of the ``_meta`` entry)."""
  data: bytes | None
  """Raw file contents, or ``None`` for a skipped (oversize) file."""


def is_supported(fname: str) -> bool:
  """True if ``fname`` has an extension we want to download.

  Check is case-insensitive; we look at the **last** suffix, so
  ``foo.tar.gz`` is filtered out as ``.gz`` (not supported), and
  ``image.JPG.bak`` as ``.bak``. AnkiWeb always stores names in NFC
  with a single extension, so in practice this is a simple check.
  """

  return Path(fname).suffix.lower() in SUPPORTED_EXTENSIONS


def iter_zip_entries(
  zip_bytes: bytes,
  *,
  max_file_bytes: int | None,
) -> Iterator[MediaEntry]:
  """Yields the media files contained in a media zip.

  The declared size in the zip central directory (``info.file_size``)
  is **not trusted** for limit enforcement. A crafted zip can lie
  about the size while delivering a much larger payload. The limit is
  therefore enforced against actual bytes while reading; the header is
  only used as an advisory pre-filter, and a mismatch between header
  and actual size is logged.

  Oversize files are reported with ``data=None`` — they are neither
  written anywhere nor counted as downloaded.

  Args:
    zip_bytes: zip contents from the server.
    max_file_bytes: if not None, individual files larger than this
      are skipped.
  """

  with zipfile.ZipFile(BytesIO(zip_bytes)) as zf:
    meta = _read_meta(zf)
    for info in zf.infolist():
      if info.filename == _META_ENTRY or info.is_dir():
        continue

      real_name = meta.get(info.filename, info.filename)
      # Advisory pre-filter on the declared size. The header lies —
      # the real limit is enforced below against actual bytes.
      if max_file_bytes is not None and info.file_size > max_file_bytes:
        logger.warning(
          "Skipping oversize media file: %r size=%d > %d",
          real_name, info.file_size, max_file_bytes,
        )
        yield MediaEntry(name=real_name, data=None)
        continue

      data = _read_entry(zf, info, real_name, max_file_bytes=max_file_bytes)
      if data is not None and info.file_size and len(data) != info.file_size:
        logger.warning(
          "Media zip entry size mismatch: %r header=%d actual=%d",
          real_name, info.file_size, len(data),
        )
      yield MediaEntry(name=real_name, data=data)


def _read_meta(zf: zipfile.ZipFile) -> dict[str, str]:
  """Returns the ``_meta`` mapping from a zip, or empty dict if absent."""

  if _META_ENTRY not in zf.namelist():
    return {}
  with zf.open(_META_ENTRY) as f:
    json_str = f.read().decode("utf-8")
    obj = json.loads(json_str)
    if not isinstance(obj, dict):
      raise ValueError(f"Invalid _meta format: expected dict, got {type(obj).__name__}")
    return obj


def _read_entry(
  zf: zipfile.ZipFile,
  info: zipfile.ZipInfo,
  real_name: str,
  *,
  max_file_bytes: int | None,
) -> bytes | None:
  """Reads a single zip entry into memory with limit enforcement.

  Returns ``None`` if the entry is oversize (the data is discarded).
  """

  buffer = bytearray()
  with zf.open(info) as src:
    while True:
      chunk = src.read(60*1024)
      if not chunk:
        break
      buffer.extend(chunk)
      if max_file_bytes is not None and len(buffer) > max_file_bytes:
        logger.warning(
          "Media file exceeds max_file_bytes while reading: %r actual>%d",
          real_name, max_file_bytes,
        )
        return None

  return bytes(buffer)

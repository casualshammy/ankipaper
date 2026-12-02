"""Direct media-file synchronisation with AnkiWeb via HTTP."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import NamedTuple

from app.storage.media import MediaStore
from app.sync.endpoints import normalize_endpoint
from app.sync.media_deletions import apply_deletions
from app.sync.media_download import PendingMediaFile, download_all
from app.sync.media_files import is_supported
from app.sync.media_progress import ProgressCallback, emit_progress
from app.sync.media_protocol import (
  USER_AGENT,
  SyncHttpError,
  decode_response,
  make_session_key,
  post_json,
)
from app.toolkit.account_toolkit import get_account_logger

_MEDIA_CHANGES_BATCH = 1000


class ChangesSummary(NamedTuple):
  """Output of :func:`_collect_changes`."""

  all_files: list[PendingMediaFile]
  to_delete: list[str]
  skipped_unsupported: int
  """Changes we never handle: unsupported file types (including their tombstones)."""


def sync_media_direct(
  *,
  account_id: str,
  host_key: str,
  endpoint: str | None,
  store: MediaStore,
  last_usn_path: Path,
  batch_limit: int = 25,
  progress_callback: ProgressCallback | None = None,
  max_file_bytes: int | None = None,
) -> None:
  """Downloads media files from AnkiWeb into ``store``."""

  base = normalize_endpoint(endpoint)
  session_key = make_session_key()

  logger = get_account_logger(__name__, account_id)

  logger.info("Media sync: endpoint=%s", base)

  server_usn = _begin_session(base, host_key, session_key)
  logger.info("Media sync: server_usn=%s", server_usn)

  last_usn = _read_last_usn(last_usn_path)
  changes = _collect_changes(
    logger,
    base,
    host_key,
    session_key,
    last_usn,
    progress_callback,
  )

  downloads = download_all(
    logger,
    base,
    host_key,
    session_key,
    changes.all_files,
    store,
    batch_limit=batch_limit,
    max_file_bytes=max_file_bytes,
    progress_callback=progress_callback,
  )

  deletions = apply_deletions(
    logger,
    changes.to_delete,
    store,
    progress_callback=progress_callback,
  )

  last_usn_path.parent.mkdir(parents=True, exist_ok=True)
  last_usn_path.write_text(str(server_usn))

  logger.info(
    f"Media sync complete: {len(downloads.downloaded)} files downloaded, "
    f"{deletions.deleted} deleted, "
    f"{deletions.absent} deletion tombstones for files we do not have, "
    f"{changes.skipped_unsupported} unsupported-type changes skipped, "
    f"{downloads.skipped_oversize} oversize skipped, "
    f"{downloads.skipped_existing} already present, "
    f"{downloads.skipped_unsafe} unsafe-name skipped, "
    f"{deletions.skipped_unsafe} unsafe-name deletions skipped, "
    f"{downloads.bytes_written} bytes written, "
    f"last_usn={server_usn}",
  )


# ---------------------------------------------------------------------------
# Phase helpers
# ---------------------------------------------------------------------------


def _begin_session(base: str, host_key: str, session_key: str) -> int:
  """Calls ``/msync/begin`` and returns the server's current USN."""

  raw = post_json(base, "begin", host_key, {"v": USER_AGENT}, session_key)
  begin = decode_response(raw)
  if not isinstance(begin, dict):
    raise SyncHttpError(f"Unexpected begin response: {begin!r}")

  return int(begin["usn"])


def _read_last_usn(last_usn_path: Path) -> int:
  """Reads the persisted USN, falling back to 0 on missing/corrupt files."""

  if not last_usn_path.exists():
    return 0

  try:
    return int(last_usn_path.read_text().strip())
  except ValueError:
    return 0


def _collect_changes(
  logger: logging.Logger,
  base: str,
  host_key: str,
  session_key: str,
  last_usn: int,
  progress_callback: ProgressCallback | None,
) -> ChangesSummary:
  """Paginates ``/msync/mediaChanges`` and partitions entries by action.

  AnkiWeb never removes a row from its media database: a deleted file is
  kept with ``size = 0`` and reported with an empty sha1.
  The server history is therefore eternal and a full ``mediaChanges``
  listing contains a tombstone for every file that was ever deleted.
  """

  all_files: list[PendingMediaFile] = []
  to_delete: list[str] = []
  skipped_unsupported = 0
  seen = 0

  while True:
    raw = post_json(
      base, "mediaChanges", host_key, {"lastUsn": last_usn}, session_key,
    )
    changes = decode_response(raw)
    if not isinstance(changes, list):
      raise SyncHttpError(f"Unexpected mediaChanges response: {changes!r}")

    if not changes:
      break

    for entry in changes:
      if not isinstance(entry, list) or len(entry) < 3:
        logger.warning("Skipping malformed media change entry: %r", entry)
        continue

      fname, _, sha1 = entry
      if not is_supported(fname):
        skipped_unsupported += 1
      elif not sha1:
        to_delete.append(fname)
      else:
        all_files.append(PendingMediaFile(fname, sha1))

    last_usn = int(changes[-1][1])
    seen += len(changes)
    logger.info(
      f"Media sync: {len(changes)} entries in this batch, "
      f"next last_usn={last_usn} (total so far: {len(all_files)})")

    emit_progress(logger, progress_callback, "mediaChanges", seen, 0, 0)

    if len(changes) < _MEDIA_CHANGES_BATCH:
      break

  return ChangesSummary(
    all_files=all_files,
    to_delete=to_delete,
    skipped_unsupported=skipped_unsupported,
  )

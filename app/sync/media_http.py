"""Direct media-file synchronisation with AnkiWeb via HTTP."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from app.storage.media import MediaStore
from app.storage.media.factory import media_store_put_many
from app.sync.endpoints import normalize_endpoint
from app.sync.media_files import is_supported, iter_zip_entries
from app.sync.media_protocol import (
  USER_AGENT,
  SyncHttpError,
  decode_response,
  decompress_if_zstd,
  make_session_key,
  post_json,
)
from app.sync.state import SyncStatePhase
from app.toolkit.account_toolkit import get_account_logger

_MEDIA_CHANGES_BATCH = 1000


class PendingMediaFile(NamedTuple):
  """One media file queued for download by media-sync."""

  fname: str
  sha1: str


class ChangesSummary(NamedTuple):
  """Output of :func:`_collect_changes`."""

  all_files: list[PendingMediaFile]
  to_delete: list[str]
  skipped_unsupported: int


class DownloadSummary(NamedTuple):
  """Output of :func:`_download_all`."""

  downloaded: list[str]
  bytes_written: int
  skipped_oversize: int
  skipped_existing: int
  skipped_unsafe: int


class DeletionSummary(NamedTuple):
  """Output of :func:`_apply_deletions`."""

  deleted: int
  skipped_unsafe: int
  """Files AnkiWeb deleted whose name we refuse to touch (unsafe name)."""


class FilteredBatch(NamedTuple):
  to_download: list[PendingMediaFile]
  skipped_existing: int


ProgressCallback = Callable[[SyncStatePhase, int, int, int], None]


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
    server_usn,
    progress_callback,
  )
  _emit_progress(logger, progress_callback, "mediaChanges", server_usn, server_usn, 0)

  downloads = _download_all(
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

  deletions = _apply_deletions(changes.to_delete, store)

  last_usn_path.parent.mkdir(parents=True, exist_ok=True)
  last_usn_path.write_text(str(server_usn))

  logger.info(
    f"Media sync complete: {len(downloads.downloaded)} files downloaded, "
    f"{deletions.deleted} deleted, "
    f"{changes.skipped_unsupported} unsupported, "
    f"skipped, {downloads.skipped_oversize} oversize skipped, "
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
  server_usn: int,
  progress_callback: ProgressCallback | None,
) -> ChangesSummary:
  """Paginates ``/msync/mediaChanges`` and partitions entries by action."""

  all_files: list[PendingMediaFile] = []
  to_delete: list[str] = []
  skipped_unsupported = 0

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
      if not sha1:
        to_delete.append(fname)
      elif not is_supported(fname):
        skipped_unsupported += 1
      else:
        all_files.append(PendingMediaFile(fname, sha1))

    last_usn = int(changes[-1][1])
    logger.info(f"Media sync: {len(changes)} entries in this batch, next last_usn={last_usn} (total so far: {len(all_files)})")

    _emit_progress(logger, progress_callback, "mediaChanges", last_usn, max(last_usn, server_usn), 0)

    if len(changes) < _MEDIA_CHANGES_BATCH:
      break

  return ChangesSummary(
    all_files=all_files,
    to_delete=to_delete,
    skipped_unsupported=skipped_unsupported,
  )


def _download_all(
  logger: logging.Logger,
  base: str,
  host_key: str,
  session_key: str,
  all_files: list[PendingMediaFile],
  store: MediaStore,
  *,
  batch_limit: int,
  max_file_bytes: int | None,
  progress_callback: ProgressCallback | None,
) -> DownloadSummary:
  """Downloads every entry in ``all_files`` in batches of ``batch_limit``."""

  downloaded: list[str] = []
  bytes_written = 0
  skipped_oversize = 0
  skipped_existing = 0
  skipped_unsafe = 0
  total_files = len(all_files)
  progress_total = max(total_files, 1)

  for i in range(0, total_files, batch_limit):
    batch_with_sha = all_files[i : i + batch_limit]
    if not batch_with_sha:
      continue

    end_index = min(i + len(batch_with_sha), total_files)
    filtered = _filter_batch_by_stored_hash(batch_with_sha, store)
    skipped_existing += filtered.skipped_existing
    logger.info(
      f"Media batch {i}-{end_index}/{total_files}: {len(filtered.to_download)} to download, "
      f"{filtered.skipped_existing} already present")

    if not filtered.to_download:
      _emit_progress(
        logger,
        progress_callback, 
        "downloadFiles",
        end_index, 
        progress_total,
        skipped_existing,
      )
      continue

    _log_batch_start(logger, i, [p.fname for p in filtered.to_download], total_files)
    zip_bytes = _fetch_zip(
      base, 
      host_key, 
      session_key,
      [p.fname for p in filtered.to_download],
    )
    entries: list[tuple[str, bytes]] = []
    for entry in iter_zip_entries(zip_bytes, max_file_bytes=max_file_bytes):
      if entry.data is None:
        skipped_oversize += 1
        continue
      
      entries.append((entry.name, entry.data))

    if entries:
      put_results = media_store_put_many(store, dict(entries))
      for name, data in entries:
        stored = put_results.get(name, False)
        if not stored:
          skipped_unsafe += 1
          continue
        
        downloaded.append(name)
        bytes_written += len(data)

    _emit_progress(
      logger,
      progress_callback, 
      "downloadFiles",
      end_index, 
      progress_total,
      skipped_existing,
    )

  return DownloadSummary(
    downloaded=downloaded,
    bytes_written=bytes_written,
    skipped_oversize=skipped_oversize,
    skipped_existing=skipped_existing,
    skipped_unsafe=skipped_unsafe,
  )


def _log_batch_start(
  logger: logging.Logger,
  i: int, 
  batch: list[str], 
  total: int) -> None:
  """Logs the start of a download batch (with first-payload debug)."""

  logger.info(
    "Downloading media batch %d-%d/%d (sample: %r)",
    i, i + len(batch), total, batch[:3],
  )
  if i == 0:
    # Log the full payload of the first request for 400 debugging.
    logger.debug("downloadFiles payload: %s", json.dumps({"files": batch})[:500])


def _fetch_zip(
  base: str,
  host_key: str,
  session_key: str,
  batch: list[str],
) -> bytes:
  """Fetches a ``downloadFiles`` batch and returns the raw zip bytes.

  The server returns a zstd-compressed zip body — ``decode_response``
  cannot help here because it falls back to the still-compressed raw
  bytes when JSON parsing fails (a zip isn't JSON).
  """

  raw = post_json(
    base, "downloadFiles", host_key, {"files": batch}, session_key,
  )
  return decompress_if_zstd(raw)


def _apply_deletions(
  to_delete: list[str],
  store: MediaStore,
) -> DeletionSummary:
  """Removes the files AnkiWeb has deleted, via the storage backend."""

  deleted = 0
  skipped_unsafe = 0
  
  for _, ok in store.delete_many(to_delete).items():
    if ok:
      deleted += 1
    else:
      skipped_unsafe += 1

  return DeletionSummary(deleted=deleted, skipped_unsafe=skipped_unsafe)


def _filter_batch_by_stored_hash(
  batch: list[PendingMediaFile],
  store: MediaStore,
) -> FilteredBatch:
  """Drops entries whose stored copy already matches the server's sha1."""

  to_download: list[PendingMediaFile] = []
  skipped = 0
  stored = store.get_sha1_for_many([entry.fname for entry in batch])
  for entry in batch:
    stored_sha = stored.get(entry.fname)
    if stored_sha is None:
      to_download.append(entry)
      continue
    
    if stored_sha == entry.sha1:
      skipped += 1
      continue
    
    to_download.append(entry)

  return FilteredBatch(to_download=to_download, skipped_existing=skipped)


def _emit_progress(
  logger: logging.Logger,
  callback: ProgressCallback | None,
  phase: SyncStatePhase,
  current: int,
  total: int,
  skipped_existing: int,
) -> None:
  """Invokes ``callback`` with defensive error handling."""

  if callback is None:
    return
  try:
    callback(phase, current, total, skipped_existing)
  except Exception:
    logger.exception("progress_callback raised during %s", phase)
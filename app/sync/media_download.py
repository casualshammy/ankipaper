"""Download phase of the media sync.

Downloads the media files AnkiWeb reports as changed. The server
truncates a ``downloadFiles`` answer as soon as the accumulated file size
exceeds 2.5 MiB — **without an error** — so the missing tail of a batch
is requested again, exactly like the Anki client does.
"""

from __future__ import annotations

import json
import logging
from typing import NamedTuple

from app.storage.media import MediaStore
from app.storage.media.factory import media_store_put_many
from app.sync.media_files import iter_zip_entries
from app.sync.media_progress import ProgressCallback, emit_progress
from app.sync.media_protocol import SyncHttpError, decompress_if_zstd, post_json

_MAX_DOWNLOAD_ATTEMPTS = 32
"""How many times a truncated ``downloadFiles`` answer may be re-requested."""


class PendingMediaFile(NamedTuple):
  """One media file queued for download by media-sync."""

  fname: str
  sha1: str


class DownloadSummary(NamedTuple):
  """Output of :func:`download_all`."""

  downloaded: list[str]
  bytes_written: int
  skipped_oversize: int
  skipped_existing: int
  skipped_unsafe: int


class BatchSummary(NamedTuple):
  """Output of :func:`_download_batch` — one batch of the download phase."""

  downloaded: list[str]
  bytes_written: int
  skipped_oversize: int
  skipped_unsafe: int


class FilteredBatch(NamedTuple):
  """A batch split into the files to download and the already stored ones."""

  to_download: list[PendingMediaFile]
  skipped_existing: int


def download_all(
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
  """Downloads every entry in ``all_files`` in batches of ``batch_limit``.

  Raises:
    SyncHttpError: if a batch could not be downloaded completely.
  """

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

    summary = _download_batch(
      logger,
      base,
      host_key,
      session_key,
      filtered.to_download,
      store,
      batch_index=i,
      total_files=total_files,
      max_file_bytes=max_file_bytes,
    )

    downloaded.extend(summary.downloaded)
    bytes_written += summary.bytes_written
    skipped_oversize += summary.skipped_oversize
    skipped_unsafe += summary.skipped_unsafe

    emit_progress(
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


def _download_batch(
  logger: logging.Logger,
  base: str,
  host_key: str,
  session_key: str,
  to_download: list[PendingMediaFile],
  store: MediaStore,
  *,
  batch_index: int,
  total_files: int,
  max_file_bytes: int | None,
) -> BatchSummary:
  """Downloads one batch, re-requesting the part the server cut off.

  The server stops filling the zip as soon as the accumulated file size
  exceeds 2.5 MiB (``MEDIA_SYNC_TARGET_ZIP_BYTES``) and does so
  **without an error** — the missing tail of the batch is simply absent
  from the answer. The Anki client re-requests it
  (``_anki_repo/rslib/src/sync/media/syncer.rs``); we do the same.

  Raises:
    SyncHttpError: if the server kept truncating the answer and the batch
      is still incomplete. The sync must fail then — advancing
      ``media.last_usn`` with a partially downloaded batch would lose
      those files forever.
  """

  downloaded: list[str] = []
  bytes_written = 0
  skipped_oversize = 0
  skipped_unsafe = 0

  pending = [entry.fname for entry in to_download]
  attempt = 0

  while pending and attempt < _MAX_DOWNLOAD_ATTEMPTS:
    attempt += 1
    _log_batch_start(logger, batch_index, pending, total_files, attempt)
    zip_bytes = _fetch_zip(base, host_key, session_key, pending)

    yielded = list(iter_zip_entries(zip_bytes, max_file_bytes=max_file_bytes))
    entries: list[tuple[str, bytes]] = []
    for entry in yielded:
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

    # The server returns a PREFIX of the requested list, so the pointer
    # advances by the number of files that actually arrived — the same
    # rule the Anki client uses (``dl_fnames = &dl_fnames[len..]``).
    # Matching by name would be fragile: AnkiWeb normalises names to NFC.
    pending = pending[len(yielded):]
    if pending:
      logger.warning(
        "Media batch %d/%d: server returned only part of the request, "
        "%d file(s) still missing — requesting them again",
        batch_index, total_files, len(pending),
      )

  if pending:
    raise SyncHttpError(
      f"AnkiWeb returned an incomplete media batch after {attempt} attempts: "
      f"{len(pending)} file(s) still missing (e.g. {pending[:3]!r})"
    )

  return BatchSummary(
    downloaded=downloaded,
    bytes_written=bytes_written,
    skipped_oversize=skipped_oversize,
    skipped_unsafe=skipped_unsafe,
  )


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


def _log_batch_start(
  logger: logging.Logger,
  i: int,
  batch: list[str],
  total: int,
  attempt: int,
) -> None:
  """Logs the start of a download batch (with first-payload debug)."""

  logger.info(
    "Downloading media batch %d-%d/%d (attempt %d, sample: %r)",
    i, i + len(batch), total, attempt, batch[:3],
  )
  if i == 0 and attempt == 1:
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

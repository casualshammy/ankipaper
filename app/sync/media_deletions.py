"""Deletion phase of the media sync."""

from __future__ import annotations

import logging
from typing import NamedTuple

from app.storage.media import MediaStore
from app.sync.media_progress import ProgressCallback, emit_progress


class DeletionSummary(NamedTuple):
  """Output of :func:`apply_deletions`."""

  deleted: int
  skipped_unsafe: int
  """Files AnkiWeb deleted whose name we refuse to touch (unsafe name)."""
  absent: int
  """Files AnkiWeb deleted that we do not have in the storage backend."""


def apply_deletions(
  logger: logging.Logger,
  to_delete: list[str],
  store: MediaStore,
  *,
  progress_callback: ProgressCallback | None,
) -> DeletionSummary:
  """Removes the files AnkiWeb has deleted, via the storage backend.

  Args:
    logger: logger of the account being synced.
    to_delete: names AnkiWeb reported as deleted.
    store: storage backend holding the media files.
    progress_callback: callback reporting the progress of the phase.

  Returns:
    A summary of the deletion.

  Raises:
    MediaStoreError: if the storage backend failed to list or delete.
  """

  if not to_delete:
    return DeletionSummary(deleted=0, skipped_unsafe=0, absent=0)

  existing = list(store.filter_existing(to_delete))
  absent = len(to_delete) - len(existing)
  logger.info(
    f"Media deletions: {len(to_delete)} tombstone(s), {len(existing)} of them are present in the storage"
  )

  processed = 0
  total = len(existing)
  deleted = 0
  skipped_unsafe = 0
  emit_progress(logger, progress_callback, "deleteFiles", processed, total, 0)

  if not existing:
    return DeletionSummary(deleted=deleted, skipped_unsafe=skipped_unsafe, absent=absent)

  for result in store.delete_many(existing):
    processed += len(result)
    emit_progress(logger, progress_callback, "deleteFiles", processed, total, 0)

    for _, ok in result.items():
      if ok:
        deleted += 1
      else:
        skipped_unsafe += 1

  return DeletionSummary(deleted=deleted, skipped_unsafe=skipped_unsafe, absent=absent)

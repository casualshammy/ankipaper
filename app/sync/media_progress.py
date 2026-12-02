"""Progress reporting for the media-sync phases."""

from __future__ import annotations

import logging
from collections.abc import Callable

from app.sync.state import SyncStatePhase

ProgressCallback = Callable[[SyncStatePhase, int, int, int], None]
"""Callback signature: ``(phase, current, total, skipped_existing)``."""


def emit_progress(
  logger: logging.Logger,
  callback: ProgressCallback | None,
  phase: SyncStatePhase,
  current: int,
  total: int,
  skipped_existing: int,
) -> None:
  """Invokes ``callback`` with defensive error handling.

  Args:
    logger: logger used to report a failing callback.
    callback: the callback; ``None`` disables the reporting.
    phase: the phase the progress belongs to.
    current: number of processed items.
    total: number of items in total (0 — unknown).
    skipped_existing: number of items skipped as already present.
  """

  if callback is None:
    return

  try:
    callback(phase, current, total, skipped_existing)
  except Exception:
    logger.exception("progress_callback raised during %s", phase)

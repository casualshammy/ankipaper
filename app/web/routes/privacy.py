"""Route for serving the operator-provided privacy policy page."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.config import get_settings

router = APIRouter()


@router.get("/privacy-policy", response_model=None, include_in_schema=False)
async def privacy_policy() -> FileResponse:
  """Serves the privacy policy HTML file configured by the operator.

  Raises:
    HTTPException: 404 if the setting is empty or the configured file is missing.
  """

  settings = get_settings()
  raw_path = settings.privacy_policy_path.strip()
  if not raw_path:
    raise HTTPException(status_code=404, detail="Not found")

  file_path = Path(raw_path)
  if not file_path.is_file():
    raise HTTPException(status_code=404, detail="Not found")

  return FileResponse(file_path, media_type="text/html; charset=utf-8")

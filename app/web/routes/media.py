"""Route for serving media files of the Anki collection."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response

from app.config import get_settings
from app.storage.account import Account
from app.storage.media import content_type_for, get_media_store, is_safe_media_name
from app.storage.media.local import safe_media_path
from app.web.deps import get_current_account

router = APIRouter()


@router.get("/ms/{filename:path}", response_model=None)
async def serve_media(
  filename: str,
  account: Account = Depends(get_current_account),
) -> Response:
  """Serves a media file of the current account.

  Raises:
    HTTPException: 404 if the file is missing, 400 if the path escapes the media storage.
  """

  if not is_safe_media_name(filename):
    raise HTTPException(status_code=400, detail="Invalid path")

  settings = get_settings()
  store = get_media_store(settings, account.id)

  if settings.s3_enabled:
    return RedirectResponse(
      store.url_for(filename),
      status_code=302,
      headers={"Cache-Control": "private, no-store"}, # The signature is short-lived — the redirect must not be cached
    )

  media_root = account.media_dir()
  file_path = safe_media_path(filename, media_root)
  if file_path is None:
    raise HTTPException(status_code=400, detail="Invalid path")

  if not file_path.is_file():
    raise HTTPException(status_code=404, detail="Media not found")

  return FileResponse(
    file_path,
    media_type=content_type_for(filename),
    headers = {
      "Cache-Control": "private, max-age=60",
      "Vary": "Cookie"
    })

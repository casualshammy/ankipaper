"""S3-compatible media storage backend."""

from __future__ import annotations

import hashlib
import logging
import threading
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.config import Settings
from app.storage.media.base import (
  MediaStore,
  MediaStoreError,
  content_type_for,
  is_safe_media_name,
)

if TYPE_CHECKING:
  from types_boto3_s3 import S3Client

#: Prefix of every object key written by the application. Part of the
#: storage signature — see ``app/storage/media/migration.py``.
KEY_PREFIX = "accounts"

#: Max keys per ``delete_objects`` request (S3 limit).
_DELETE_CHUNK = 1000

_CLIENT: S3Client | None = None
_CLIENT_LOCK = threading.Lock()

_executor_many_hash = ThreadPoolExecutor(max_workers=8, thread_name_prefix="s3-hash-lookup")


def _get_s3_client(settings: Settings) -> S3Client:
  """Returns a cached boto3 S3 client."""

  global _CLIENT
  if _CLIENT is not None:
    return _CLIENT

  with _CLIENT_LOCK:
    if _CLIENT is None:
      _CLIENT = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        config=Config(
          signature_version="s3v4",
          retries={"max_attempts": 5, "mode": "standard"},
          s3={"addressing_style": settings.s3_addressing_style},
        ),
      )

    return _CLIENT


class S3MediaStore(MediaStore):
  """Media storage backed by an S3-compatible object storage.

  Args:
    settings: application settings (endpoint, bucket, credentials).
    account_id: sanitized account id; used as the key prefix so that accounts cannot reach each other's files.
  """

  _logger: logging.Logger
  _settings: Settings
  _account_id: str

  def __init__(self, settings: Settings, account_id: str) -> None:
    self._logger = logging.getLogger(f"{__name__}/{account_id}")
    self._settings = settings
    self._account_id = account_id


  @property
  def bucket(self) -> str:
    """Name of the bucket holding the media files."""

    return self._settings.s3_bucket


  def key_for(self, name: str) -> str:
    """Returns the object key for the media file ``name``."""

    return f"{KEY_PREFIX}/{self._account_id}/{name}"


  def put(self, name: str, data: bytes) -> bool:
    """Uploads ``data`` under ``name`` into the bucket.

    Returns:
      ``True`` if the object was stored, ``False`` if the name was rejected as unsafe.

    Raises:
      MediaStoreError: if the upload failed.
    """

    if not is_safe_media_name(name):
      self._logger.warning("Skipping media file with unsafe filename: %r", name)
      return False

    key = self.key_for(name)

    sha1 = hashlib.sha1()
    sha1.update(data)
    sha1_digest = sha1.hexdigest()

    try:
      _get_s3_client(self._settings).put_object(
        Bucket=self.bucket,
        Key=key,
        Body=data,
        ContentType=content_type_for(name),
        CacheControl=f"private, max-age={self._settings.s3_url_ttl_seconds}",
        Metadata={"sha1": sha1_digest},
      )
      return True
    except Exception as exc:
      self._logger.error(f"Failed to upload media file {name}: {exc}")
      raise MediaStoreError(f"Failed to upload media file {name}: {exc}") from exc
    

  def delete(self, name: str) -> bool:
    """Deletes the object stored under ``name``.

    Returns:
      ``True`` if the object is gone afterwards, ``False`` if the
      name was rejected as unsafe.

    Raises:
      MediaStoreError: if the deletion failed.
    """

    if not is_safe_media_name(name):
      self._logger.warning("Skipping media deletion with unsafe filename: %r", name)
      return False

    try:
      _get_s3_client(self._settings).delete_object(Bucket=self.bucket, Key=self.key_for(name))
      return True
    except Exception as exc:
      self._logger.error(f"Failed to delete media file {name}: {exc}")
      raise MediaStoreError(f"Failed to delete media file {name!r}: {exc}") from exc


  def delete_many(self, names: Sequence[str]) -> dict[str, bool]:
    """Deletes several objects with as few requests as possible."""

    safe: list[str] = []
    unsafe: set[str] = set()
    for name in names:
      if is_safe_media_name(name):
        safe.append(name)
      else:
        unsafe.add(name)
        self._logger.warning("Skipping media deletion with unsafe filename: %r", name)

    client = _get_s3_client(self._settings)
    for start in range(0, len(safe), _DELETE_CHUNK):
      chunk = safe[start : start + _DELETE_CHUNK]
      try:
        response = client.delete_objects(
          Bucket=self.bucket,
          Delete={
            "Objects": [{"Key": self.key_for(name)} for name in chunk],
            "Quiet": True,
          },
        )
      except Exception as exc:
        raise MediaStoreError(f"Failed to delete media files: {exc}") from exc

      errors = response.get("Errors") or []
      if errors:
        first = errors[0]
        raise MediaStoreError(
          f"Failed to delete {len(errors)} of {len(chunk)} media files: "
          f"{first.get('Code', 'unknown')}"
        )

    result = dict[str, bool]()
    for name in names:
      result[name] = name not in unsafe

    return result


  def url_for(self, name: str) -> str:
    """Returns a presigned URL for the media file ``name``.

    The URL is valid for ``ANKIPAPER_S3_URL_TTL_SECONDS`` seconds.
    Signing is a local operation — no request is made to the object
    storage.
    """

    return _get_s3_client(self._settings).generate_presigned_url(
      "get_object",
      Params={"Bucket": self.bucket, "Key": self.key_for(name)},
      ExpiresIn=self._settings.s3_url_ttl_seconds,
    )

  def get_sha1_for_many(self, names: list[str]) -> dict[str, str | None]:
    """Returns the SHA1 hash for each of the given media file names.

    Args:
      names: list of media file names.

    Returns:
      A dictionary mapping each name to its SHA1 hash, or ``None`` if the
      file is missing, unsafe or unreadable.
    """

    result: dict[str, str | None] = dict.fromkeys(names)
    candidates = [name for name in names if is_safe_media_name(name)]
    if not candidates:
      return result

    client = _get_s3_client(self._settings)
    futures: dict[str, Future[str | None]] = {}
    for name in candidates:
      futures[name] = _executor_many_hash.submit(self._head_sha1, client, name)

    for name, future in futures.items():
      result[name] = future.result()

    return result


  def _head_sha1(self, client: S3Client, name: str) -> str | None:
    """Returns the sha1 metadata of the object ``name``.

    Returns ``None`` when the object does not exist or cannot be read
    (the file is then downloaded again — the safe fallback).
    """

    try:
      response = client.head_object(Bucket=self.bucket, Key=self.key_for(name))
    except Exception as exc:
      return None

    sha1 = (response.get("Metadata") or {}).get("sha1")
    return str(sha1) if sha1 else None
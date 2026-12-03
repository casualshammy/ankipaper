"""S3-compatible media storage backend."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.config import Settings
from app.storage.media.base import (
  MediaStore,
  MediaStoreError,
  content_type_for,
  is_safe_media_name,
)
from app.toolkit.account_toolkit import get_account_logger

if TYPE_CHECKING:
  from types_boto3_s3 import S3Client
  from types_boto3_s3.type_defs import ListObjectsV2OutputTypeDef

#: Prefix of every object key written by the application. Part of the
#: storage signature — see ``app/storage/media/migration.py``.
KEY_PREFIX = "accounts"

#: Max keys per ``delete_objects`` request (S3 limit).
_DELETE_CHUNK = 1000
#: Max keys per ``list_objects_v2`` request (S3 limit).
_LIST_CHUNK = 1000

_CLIENT: S3Client | None = None
_CLIENT_LOCK = threading.Lock()

#: Cache of presigned media URLs: key -> (url, expires_at).
_URL_CACHE: dict[str, tuple[str, float]] = {}

#: Upper bound for the number of cached URLs (memory guard).
_URL_CACHE_MAX_ENTRIES = 10*1024

_URL_CACHE_LOCK = threading.Lock()

_executor_many_hash = ThreadPoolExecutor(max_workers=8, thread_name_prefix="s3-hash-lookup")


def _evict_oldest_urls() -> None:
  """Drops the oldest cached URLs so that the cache stays bounded.

  Must be called with ``_URL_CACHE_LOCK`` held.
  """

  overflow = len(_URL_CACHE) - _URL_CACHE_MAX_ENTRIES + 1
  if overflow <= 0:
    return

  sorted_keys = sorted(_URL_CACHE.items(), key=lambda kv: kv[1][1])
  for key, _ in sorted_keys[:overflow]:
    _URL_CACHE.pop(key, None)


def _set_url_cache(
    cache_key: str, 
    url: str, 
    ttl: float) -> None:
  """Sets a URL in the cache, evicting old entries if necessary.

  Must be called with ``_URL_CACHE_LOCK`` held.
  """

  now = time.time()
  margin = min(60, max(1, ttl // 10))
  expires_at = now + ttl - margin

  with _URL_CACHE_LOCK:
    if len(_URL_CACHE) >= _URL_CACHE_MAX_ENTRIES:
      _evict_oldest_urls()

    _URL_CACHE[cache_key] = (url, expires_at)


def _invalidate_url_cache(bucket: str, account_id: str, name: str) -> None:
  """Invalidates the cached URL for the given media file."""

  cache_key = f"{bucket}/{account_id}/{name}"
  with _URL_CACHE_LOCK:
    _URL_CACHE.pop(cache_key, None)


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
    self._logger = get_account_logger(__name__, account_id)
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

      _invalidate_url_cache(self.bucket, self._account_id, name)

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

      _invalidate_url_cache(self.bucket, self._account_id, name)

      return True
    except Exception as exc:
      self._logger.error(f"Failed to delete media file {name}: {exc}")
      raise MediaStoreError(f"Failed to delete media file {name!r}: {exc}") from exc


  def delete_many(
      self,
      names: Sequence[str],
    ) -> Iterable[dict[str, bool]]:
    """Deletes several objects with as few requests as possible.

    The returned iterator is lazy: the deletions start only when it is
    consumed. One mapping is yielded per deleted chunk of objects; the
    names rejected as unsafe are reported first.
    """

    safe: list[str] = []
    unsafe: set[str] = set()
    for name in names:
      if is_safe_media_name(name):
        safe.append(name)
      else:
        unsafe.add(name)
        self._logger.warning("Skipping media deletion with unsafe filename: %r", name)

    if unsafe:
      yield {name: False for name in unsafe}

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

        for name in chunk:
          _invalidate_url_cache(self.bucket, self._account_id, name)
      except Exception as exc:
        raise MediaStoreError(f"Failed to delete media files: {exc}") from exc

      errors = response.get("Errors") or []
      if errors:
        first = errors[0]
        raise MediaStoreError(
          f"Failed to delete {len(errors)} of {len(chunk)} media files: "
          f"{first.get('Code', 'unknown')}"
        )

      yield {name: True for name in chunk}


  def filter_existing(self, names: Sequence[str]) -> set[str]:
    """Returns the subset of ``names`` present in the bucket.

    The candidates are looked up with ``list_objects_v2`` over the account
    prefix. The listing gets a budget of **one page per candidate**, so
    it can never cost more requests than probing every candidate with
    ``head_object`` would. The listing also stops as soon as all
    candidates are found; whatever it does not settle is probed directly.

    Args:
      names: list of media file names.

    Returns:
      The names that exist in the bucket.

    Raises:
      MediaStoreError: if the bucket could not be listed — in particular
        when the credentials lack the ``s3:ListBucket`` permission.
    """

    result: set[str] = set()
    if not names:
      return result

    missing = set(names)
    client = _get_s3_client(self._settings)
    prefix = f"{KEY_PREFIX}/{self._account_id}/"
    continuation: str | None = None
    listing_complete = False

    # One page per candidate: the listing never costs more requests than
    # the per-candidate ``head_object`` fallback would.
    budget = len(missing)

    while missing and budget > 0:
      request: dict[str, Any] = {
        "Bucket": self.bucket,
        "Prefix": prefix,
        "MaxKeys": _LIST_CHUNK,
      }
      if continuation:
        request["ContinuationToken"] = continuation

      response = self._list_page(client, request)
      budget -= 1

      for entry in response.get("Contents") or []:
        key = entry.get("Key") or ""
        if not key.startswith(prefix):
          continue
        key_filename = key[len(prefix):]
        if key_filename in missing:
          missing.discard(key_filename)
          result.add(key_filename)

      if not missing:
        break

      if not response.get("IsTruncated"):
        # The whole prefix has been listed: the candidates we have not
        # seen are definitively absent.
        listing_complete = True
        break

      continuation = response.get("NextContinuationToken")
      if not continuation:
        break

    if missing and not listing_complete:
      # The listing ran out of budget — probe the rest directly.
      for name in sorted(missing):
        if self._object_exists(client, name):
          result.add(name)

    return result


  def url_for(self, name: str) -> str:
    """Returns a presigned URL for the media file ``name``.

    The URL is valid for ``ANKIPAPER_S3_URL_TTL_SECONDS`` seconds.
    Signing is a local operation — no request is made to the object
    storage.

    The same object gets the same URL until the signed URL approaches
    its expiry (see ``_URL_CACHE``): browsers key their cache by URL,
    so a stable URL lets the browser reuse the already downloaded file
    instead of fetching it again for every card.
    """

    cache_key = f"{self.bucket}/{self._account_id}/{name}"
    now = time.time()

    with _URL_CACHE_LOCK:
      cached = _URL_CACHE.get(cache_key)
      if cached is not None:
        url, expires_at = cached
        if now < expires_at:
          return url

    url = _get_s3_client(self._settings).generate_presigned_url(
      "get_object",
      Params={"Bucket": self.bucket, "Key": self.key_for(name)},
      ExpiresIn=self._settings.s3_url_ttl_seconds,
    )

    _set_url_cache(cache_key, url, self._settings.s3_url_ttl_seconds)

    return url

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
    except Exception:
      return None

    sha1 = (response.get("Metadata") or {}).get("sha1")
    return str(sha1) if sha1 else None


  def _object_exists(self, client: S3Client, name: str) -> bool:
    """True if the object ``name`` is present in the bucket.

    Args:
      client: the S3 client to use.
      name: media file name.

    Returns:
      ``True`` if the object exists, ``False`` if it does not (or if the
      name is unsafe and therefore was never stored).

    Raises:
      MediaStoreError: if the bucket could not be queried for a reason
        other than the object being absent.
    """

    if not is_safe_media_name(name):
      return False

    try:
      client.head_object(Bucket=self.bucket, Key=self.key_for(name))
      return True
    except ClientError as exc:
      code = str((exc.response or {}).get("Error", {}).get("Code", ""))
      if code in ("404", "NoSuchKey", "NotFound"):
        return False
      raise MediaStoreError(
        f"Failed to check media file {name!r} in bucket {self.bucket}: {exc}"
      ) from exc
    except Exception as exc:
      raise MediaStoreError(
        f"Failed to check media file {name!r} in bucket {self.bucket}: {exc}"
      ) from exc


  def _list_page(self, client: S3Client, request: dict[str, Any]) -> ListObjectsV2OutputTypeDef:
    """Runs one ``list_objects_v2`` request and returns its raw response.

    Raises:
      MediaStoreError: if the request failed; an ``AccessDenied`` answer is
        reported with the permission that is missing.
    """

    try:
      return client.list_objects_v2(**request)
    except ClientError as exc:
      code = str((exc.response or {}).get("Error", {}).get("Code", ""))
      if code in ("AccessDenied", "403"):
        raise MediaStoreError(
          f"s3:ListBucket permission is required to apply media deletions "
          f"on bucket {self.bucket} (got {code})"
        ) from exc
      raise MediaStoreError(
        f"Failed to list media files in bucket {self.bucket}: {exc}"
      ) from exc
    except Exception as exc:
      raise MediaStoreError(
        f"Failed to list media files in bucket {self.bucket}: {exc}"
      ) from exc
import threading
import time
from collections import OrderedDict
from itertools import islice
from typing import NamedTuple


class S3UrlCacheStats(NamedTuple):
  total: int
  expired: int

class _URLCacheEntry(NamedTuple):
  url: str
  expires_at: float

_URL_CACHE: OrderedDict[str, _URLCacheEntry] = OrderedDict()
_URL_CACHE_MAX_ENTRIES = 10*1024
_URL_CACHE_LOCK = threading.Lock()


def set_s3_url_cache(
    bucket: str, 
    account_id: str, 
    name: str, 
    url: str, 
    ttl: float) -> None:
  """Sets a URL in the cache, evicting old entries if necessary."""

  now = time.time()
  margin = min(60, max(1, ttl // 10))
  expires_at = now + ttl - margin

  with _URL_CACHE_LOCK:
    overflow = len(_URL_CACHE) - _URL_CACHE_MAX_ENTRIES + 1
    if overflow > 0:
      coldest_entries = list(islice(_URL_CACHE.items(), 128))
      for candidate in coldest_entries:
        if candidate[1].expires_at < now:
          _URL_CACHE.pop(candidate[0], None)

      overflow = len(_URL_CACHE) - _URL_CACHE_MAX_ENTRIES + 1
      while overflow > 0:
        _URL_CACHE.popitem(last=False)
        overflow = overflow - 1
  
    cache_key = _cache_key(bucket, account_id, name)
    _URL_CACHE[cache_key] = _URLCacheEntry(url=url, expires_at=expires_at)
    _URL_CACHE.move_to_end(cache_key)


def invalidate_s3_url_cache(bucket: str, account_id: str, name: str) -> None:
  """Invalidates the cached URL for the given media file."""

  cache_key = _cache_key(bucket, account_id, name)
  with _URL_CACHE_LOCK:
    _URL_CACHE.pop(cache_key, None)


def get_s3_url_cache(bucket: str, account_id: str, name: str) -> str | None:
  """Returns the cached URL for the given media file, or None if not present or expired."""

  cache_key = _cache_key(bucket, account_id, name)
  now = time.time()
  with _URL_CACHE_LOCK:
    entry = _URL_CACHE.get(cache_key)
    if entry is None:
      return None

    if entry.expires_at < now:
      _URL_CACHE.pop(cache_key, None)
      return None

    _URL_CACHE.move_to_end(cache_key)
    return entry.url

def get_s3_url_cache_size() -> S3UrlCacheStats:
  """Returns the total number of cache entries and the number of expired entries."""

  now = time.time()
  total = 0
  expired = 0
  with _URL_CACHE_LOCK:
    for entry in _URL_CACHE.values():
      total += 1
      if entry.expires_at < now:
        expired += 1

  return S3UrlCacheStats(total=total, expired=expired)

def _cache_key(bucket: str, account_id: str, name: str) -> str:
  return f"{bucket}/{account_id}/{name}"
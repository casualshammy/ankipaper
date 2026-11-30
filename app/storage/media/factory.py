"""Media storage backend selection and concurrent uploads."""

from concurrent.futures import Future, ThreadPoolExecutor

from app.config import Settings
from app.storage.media.base import MediaStore
from app.storage.media.local import LocalMediaStore
from app.storage.media.s3 import S3MediaStore

put_executor: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=8)

def get_media_store(settings: Settings, account_id: str) -> MediaStore:
  """Returns the media storage backend to use for the given account.

  Args:
    settings: application settings; ``s3_enabled`` selects the backend.
    account_id: sanitized account id.

  Returns:
    An :class:`S3MediaStore` when S3 storage is enabled, a :class:`LocalMediaStore` otherwise.
  """

  if settings.s3_enabled:
    return S3MediaStore(settings, account_id)
  
  return LocalMediaStore(account_id)

def media_store_put_many(
    store: MediaStore,
    entries:dict[str, bytes]) -> dict[str, bool]:
  """Puts multiple media entries concurrently.

  Args:
    store: The media store to use for storing the entries.
    entries: A dictionary mapping media names to their corresponding byte data.

  Returns:
    A dictionary mapping media names to a boolean indicating success.
  """

  futures:dict[str, Future[bool]] = {}

  for name, data in entries.items():
    futures[name] = put_executor.submit(store.put, name, data)

  result: dict[str, bool] = {}

  for name, future in futures.items():
    result[name] = future.result()

  return result


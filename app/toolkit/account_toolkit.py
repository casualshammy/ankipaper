import logging
from functools import lru_cache
from logging import Logger
from pathlib import Path

DATA_ROOT = Path("/data")
ACCOUNTS_DIR = DATA_ROOT / "accounts"

def sanitize_account_id_or_throw(username: str) -> str:
  """Returns a safe account directory name from an AnkiWeb username.

  The username is lowercased so that ``Alice`` and ``alice`` map to the
  same account — AnkiWeb treats usernames case-insensitively, and a
  case-different login would otherwise create a duplicate account and
  silently overwrite the hostKey.

  Raises:
      ValueError: if the username is empty, reserved, or contains
          invalid characters (``/``, ``\\``, NUL).
  """

  username = username.strip()
  if not username:
    raise ValueError("Empty username")
  
  cleaned = username.lower()
  if cleaned in (".", ".."):
    raise ValueError("Reserved account id")
  if any(c in cleaned for c in ("/", "\\", "\0")):
    raise ValueError("Invalid characters in username")
  if len(cleaned) > 64:
    raise ValueError("Username too long")
  
  return cleaned

def get_account_logger_from_logger(common_logger: Logger, account_id: str) -> Logger:
  """Returns a logger instance for the given account."""

  return get_account_logger(common_logger.name, account_id)

@lru_cache(maxsize=256)
def get_account_logger(base_name: str, account_id: str) -> Logger:
  """Returns a logger instance for the given account."""

  logger_name = f"{base_name} [{account_id}]"
  return logging.getLogger(logger_name)
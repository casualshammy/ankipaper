"""Application configuration for AnkiPaper."""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_S3AddressingStyle = Literal["auto", "path", "virtual"]

class Settings(BaseSettings):
  """Application settings read from environment variables and the .env file."""

  model_config = SettingsConfigDict(
    env_prefix="ANKIPAPER_",
    env_file=".env",
    env_file_encoding="utf-8",
    extra="ignore",
    hide_input_in_errors=True,
  )

  cookie_max_age_days: int = Field(
    default=30,
    ge=1,
    description="Cookie session lifetime in days.",
  )

  trusted_upstream_https_proxy: bool = Field(
    default=False,
    description=(
      "True if the application runs behind a trusted upstream proxy "
      "that terminates TLS. Enables Secure cookies, X-Forwarded-For IP trust, "
      "and proxy-aware canonical URLs."
    ),
  )

  cookie_insecure_hosts: Annotated[list[str], NoDecode] = Field(
    default=[],
    description=(
      "Comma-separated list of Host header values (exact match or "
      "'*.suffix' wildcard) for which the session cookie should be "
      "set without the Secure flag. Required to allow LAN access over "
      "plain HTTP when ANKIPAPER_TRUSTED_UPSTREAM_HTTPS_PROXY=true "
      "and the same process serves both Cloudflare-fronted and direct "
      "LAN access. Example: 'ankipaper.lan,192.168.1.10'."
    ),
  )

  privacy_policy_path: str = Field(
    default="",
    description=(
      "Absolute path inside the container to an HTML privacy policy file "
      "served at /privacy-policy. Empty disables the page and hides links."
    ),
  )

  contacts_email: str = Field(
    default="",
    description=(
      "Email address for contacting the site administrator. "
      "Shown in the footer if provided."
    ),
  )

  redis_url: str = Field(
    default="redis://localhost:6379/0",
    description="Redis connection URL used for rate limiting.",
  )

  metrics_username: str = Field(
    default="",
    description=(
      "HTTP Basic username required by the Prometheus scraper. "
      "Empty disables /metrics with HTTP 503."
    ),
  )
  metrics_password: str = Field(
    default="",
    description=(
      "HTTP Basic password required by the Prometheus scraper. "
      "Empty disables /metrics with HTTP 503."
    ),
  )

  login_ip_max_attempts: int = Field(
    default=5,
    ge=1,
    description="Maximum failed login attempts per IP within the IP window.",
  )
  login_ip_window_seconds: int = Field(
    default=60,
    ge=1,
    description="Rolling window for the per-IP login rate limit.",
  )
  login_user_max_attempts: int = Field(
    default=10,
    ge=1,
    description="Maximum failed login attempts per username within the user window.",
  )
  login_user_window_seconds: int = Field(
    default=3600,
    ge=1,
    description="Rolling window for the per-username login rate limit.",
  )

  data_max_bytes: int = Field(
    default=0,
    ge=0,
    description=(
      "Maximum total size of /data in bytes for new accounts. "
      "Zero disables the limit."
    ),
  )
  media_max_file_bytes: int = Field(
    default=1 * 1024 * 1024,
    ge=1,
    description=(
      "Maximum size of a single media file in bytes. Files larger "
      "than this are skipped during media-sync (with a warning)."
    ),
  )

  public_url: str = Field(
    default="",
    description=(
      "Public origin used in canonical, Open Graph and sitemap URLs "
      "(for example, https://ankipaper.study). Empty -> the URL is "
      "derived from the incoming request."
    ),
  )

  s3_enabled: bool = Field(
    default=False,
    description="True to store collection media files in an S3-compatible object storage instead of the local directory.",
  )
  s3_endpoint: str = Field(
    default="",
    description=(
      "Base URL of the S3-compatible service. Must be reachable "
      "from the user's browser, because signed URLs are handed out to it."
    ),
  )
  s3_access_key: str = Field(
    default="",
    description="Access key id used to sign S3 requests.",
  )
  s3_secret_key: str = Field(
    default="",
    description="Secret key used to sign S3 requests.",
  )
  s3_bucket: str = Field(
    default="",
    description="Name of the S3 bucket holding media files.",
  )
  s3_region: str = Field(
    default="us-east-1",
    description="Region name passed to the S3 client.",
  )
  s3_url_ttl_seconds: int = Field(
    default=3600,
    ge=60,
    description="Lifetime of a signed media URL in seconds.",
  )
  s3_addressing_style: _S3AddressingStyle = Field(
    default="auto",
    description=(
      "How the bucket is addressed in S3 requests: 'auto' (path style "
      "for custom endpoints), 'path' (https://host/bucket/key) or "
      "'virtual' (https://bucket.host/key)."
    ),
  )

  @field_validator("cookie_insecure_hosts", mode="before")
  @classmethod
  def _parse_cookie_insecure_hosts(cls, value: Any) -> Any:
    """Splits a comma-separated string into a list of host patterns."""

    if not isinstance(value, str):
      return value
    return [part.strip() for part in value.split(",") if part.strip()]

  @model_validator(mode="after")
  def _check_s3_settings(self) -> Settings:
    """Ensures the mandatory S3 settings are present when S3 is enabled.

    Raises:
      ValueError: if ``s3_enabled`` is true and one of the endpoint, access key, secret key or bucket settings is empty.
    """

    if not self.s3_enabled:
      return self

    missing = [
      name
      for name in ("s3_endpoint", "s3_access_key", "s3_secret_key", "s3_bucket")
      if not getattr(self, name).strip()
    ]
    if missing:
      joined = ", ".join(f"ANKIPAPER_{name.upper()}" for name in missing)
      raise ValueError("S3 storage is enabled but the following settings are empty: " + joined)

    return self

  @property
  def privacy_policy_enabled(self) -> bool:
    """True if a non-empty privacy policy path is configured."""

    return bool(self.privacy_policy_path.strip())

  @property
  def s3_endpoint_is_secure(self) -> bool:
    """True if the S3 endpoint is served over HTTPS."""

    return self.s3_endpoint.strip().lower().startswith("https://")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
  """Returns the singleton Settings instance for the application."""

  return Settings()

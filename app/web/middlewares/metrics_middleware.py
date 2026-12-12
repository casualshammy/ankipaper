"""Records request count, latency and in-progress gauge per route template. 
Paths under ``/healthz`` are excluded to keep healthcheck / static-asset / media 
traffic out of the dashboards.
"""

from __future__ import annotations

import re
import time

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.metrics.definitions import HTTP_REQUEST_DURATION, HTTP_REQUESTS, HTTP_USER_AGENTS

_EXCLUDED_PREFIXES: frozenset[str] = frozenset({"/healthz", "/metrics"})
_EXCLUDED_EXACT: frozenset[str] = frozenset({"/favicon.ico"})
_EXCLUDED_METHODS: frozenset[str] = frozenset({"HEAD"})

_BROWSER_BUCKETS: tuple[tuple[str, tuple[str, ...]], ...] = (
  ("edge", ("edg/", "edgios/")),
  ("chrome", ("chrome/", "crios/", "chromium/", "opr/", "samsungbrowser/", "brave/")),
  ("firefox", ("firefox/", "fxios/")),
  ("safari", ("safari/",)),
)

_BOT_TOKENS: frozenset[str] = frozenset({
  "bot", "bots", "crawler", "crawling", "spider", "spiders", "slurp",
  "archiver", "scraper", "scrapy", "wget", "curl", "python-requests",
  "python-urllib", "httpclient", "feedfetcher", "ia_archiver",
})

_CRAWLER_TOKENS: frozenset[str] = frozenset({
  "googlebot", "bingbot", "duckduckbot", "yandexbot", "baiduspider",
  "applebot", "ahrefsbot", "semrushbot", "dotbot", "petalbot", "coccocbot",
  "seznambot", "exabot", "amazonbot", "ccbot", "rogerbot", "mj12bot",
  "majestic12", "claudebot", "gptbot", "perplexitybot", "zoominfobot",
  "dataforseobot", "adsbot-google",
})


class MetricsMiddleware(BaseHTTPMiddleware):
  """Records HTTP request count and latency per route template."""

  async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
    if not self._should_measure(request):
      return await call_next(request)

    method = request.method
    start = time.monotonic()

    response = await call_next(request)

    route = self._get_route_label(request)
    HTTP_REQUEST_DURATION.labels(
      route=route
    ).observe(time.monotonic() - start)
    HTTP_REQUESTS.labels(
      method=method,
      route=route,
      status_class=self._status_class(response.status_code),
    ).inc()
    HTTP_USER_AGENTS.labels(
      user_agent=MetricsMiddleware._user_agent(request)
    ).inc()
    return response

  @staticmethod
  def _should_measure(req: Request) -> bool:
    path = req.url.path
    if path in _EXCLUDED_EXACT:
      return False

    method = req.method
    if method in _EXCLUDED_METHODS:
      return False

    return not any(path.startswith(p) for p in _EXCLUDED_PREFIXES)

  @staticmethod
  def _get_route_label(request: Request) -> str:
    """Returns the route template, or a synthetic bucket for unknown routes.

    ``request.scope["route"]`` is populated by the router only AFTER
    routing has happened, so this must be called after ``call_next``.
    """

    route = request.scope.get("route")
    if route is not None and getattr(route, "path", None):
      return str(route.path)
    return "__not_found__"

  @staticmethod
  def _status_class(status_code: int) -> str:
    """Returns the HTTP status class label, e.g. ``"2xx"``."""

    return f"{status_code // 100}xx"

  @staticmethod
  def _user_agent(req: Request) -> str:
    """Maps the User-Agent header to a bounded bucket name."""

    raw_user_agent = req.headers.get("user-agent", "").lower()
    if not raw_user_agent:
      return "unknown"

    if "kindle" in raw_user_agent or "silk" in raw_user_agent:
      return "kindle"

    all_tokens = set(re.split(r"[^a-z0-9]+", raw_user_agent))
    if bool(all_tokens & _BOT_TOKENS) or bool(all_tokens & _CRAWLER_TOKENS):
      return "bot"

    for bucket, tokens in _BROWSER_BUCKETS:
      if any(token in raw_user_agent for token in tokens):
        return bucket

    return "other"

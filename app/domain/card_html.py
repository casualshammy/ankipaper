"""Card HTML preparation for the e-ink Kindle.

Takes the raw HTML Anki renders for a card and turns it into something
a Kindle browser can display:

- drops ``<script>`` and the media tags the device cannot play;
- rewrites media references to URLs the browser can actually fetch —
  either our own ``/ms/`` route (local storage) or a signed object
  storage URL (S3 storage);
- keeps the ``<style>`` block of the card template, because without it
  the card loses Anki's original styling.

The URL of a media file is provided by the storage backend
(:class:`app.storage.media.MediaStore`), so the same code serves both
modes.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from html import escape

from app.storage.media import MediaStore, is_safe_media_name

logger = logging.getLogger(__name__)

# Tags stripped from card HTML for e-ink rendering.
_MEDIA_TAGS = ("audio", "video", "source", "iframe", "object", "embed", "canvas")

# URL prefixes that we do NOT rewrite into media URLs.
_ABSOLUTE_URL_PREFIXES = ("http://", "https://", "data:", "/ms/")


# Pre-compiled regexes for ``sanitize_for_eink``. Module-level to avoid
# recompiling on every card render.
_RE_SCRIPT = re.compile(r"<script\b[^>]*>.*?</script>", re.DOTALL | re.IGNORECASE)
_RE_MEDIA_PAIR = {
    tag: re.compile(rf"<{tag}\b[^>]*>.*?</{tag}>", re.DOTALL | re.IGNORECASE)
    for tag in _MEDIA_TAGS
}
_RE_MEDIA_SELF = {tag: re.compile(rf"<{tag}\b[^>]*/?>", re.IGNORECASE) for tag in _MEDIA_TAGS}
_RE_ANKI_PLAYBACK = re.compile(r"\[anki:(?:play|pause):[^\]]*\]")
_RE_SOUND = re.compile(r"\[sound:[^\]]*\]")
_RE_IMG_SRC = re.compile(r'<img\b[^>]*\bsrc="(?P<src>[^"]+)"[^>]*>', re.IGNORECASE)
_RE_LINK_HREF = re.compile(r'<link\b[^>]*\bhref="(?P<href>[^"]+)"[^>]*>', re.IGNORECASE)
_RE_STYLE_BLOCK = re.compile(r"<style\b[^>]*>.*?</style>", re.DOTALL | re.IGNORECASE)
_RE_STYLE_URL = re.compile(r"url\(\s*['\"]?(?P<url>[^'\")]+)['\"]?\s*\)", re.IGNORECASE)


def sanitize_for_eink(html: str, store: MediaStore) -> str:
    """Prepares card HTML for rendering on an e-ink Kindle.

    - Removes ``<script>`` (Kindle WebKit 1.x does not support JS and it is
      a security hole).
    - Removes ``<audio>``, ``<video>``, ``<source>``, ``<iframe>``,
      ``<object>``, ``<embed>``, ``<canvas>`` — Kindle cannot play them.
    - Removes Anki's audio/video playback markers (``[anki:play:a:0]``,
      ``[anki:pause:a:0]``, ``[anki:play:v:0]``) and the legacy
      ``[sound:filename.mp3]`` shorthand.
    - Rewrites ``<img src="filename">`` and ``<link href="filename.css">``
      to the URL of the media file, so that images and stylesheets are
      loaded through the storage backend.
    - Preserves ``<style>`` of the card template — without it the card
      loses Anki's original styling. The blue ``color: blue`` issue for
      cloze is handled by an ``!important`` override in ``eink.css``.

    Args:
        html: raw card HTML.
        store: media storage backend providing the URLs.
    """

    html = _RE_SCRIPT.sub("", html)

    # Remove the whole tag with contents (Anki renders relearn_audio/[sound:...]
    # as <audio>, video as <video>, etc.), then any self-closing variants.
    for tag in _MEDIA_TAGS:
        html = _RE_MEDIA_PAIR[tag].sub("", html)
        html = _RE_MEDIA_SELF[tag].sub("", html)

    # Strip Anki playback markers: [anki:play:a:0], [anki:pause:v:1] and the legacy [sound:foo.mp3].
    html = _RE_ANKI_PLAYBACK.sub("", html)
    html = _RE_SOUND.sub("", html)

    # <img src="filename"> → <img src="<media url>">.
    html = _RE_IMG_SRC.sub(_img_src_replacer(store), html)

    # <link href="filename.css"> → <link href="<media url>">. Anki
    # embeds notetype styles via <link rel="stylesheet">.
    html = _RE_LINK_HREF.sub(_link_href_replacer(store), html)

    # Inside <style>: url(filename.ttf) → url("<media url>"). Anki
    # embeds fonts via @font-face { src: url("_NotoSansJP.otf") }.
    html = _RE_STYLE_BLOCK.sub(_style_block_replacer(store), html)

    return html


def _img_src_replacer(store: MediaStore) -> Callable[[re.Match[str]], str]:
    """Returns a replacement function for ``<img src="...">`` tags."""

    def _replace(match: re.Match[str]) -> str:
        full = match.group(0)
        src = match["src"]
        if _is_absolute_url(src):
            return full
        url = _media_url(src, store)
        if url is None:
            return full
        # A function replacement: the URL may contain backslashes and
        # backreferences, which ``re.sub`` would interpret otherwise.
        return re.sub(
            r'src="[^"]*"',
            lambda _m: f'src="{escape(url, quote=True)}"',
            full,
            count=1,
        )

    return _replace


def _link_href_replacer(store: MediaStore) -> Callable[[re.Match[str]], str]:
    """Returns a replacement function for ``<link href="...">`` tags."""

    def _replace(match: re.Match[str]) -> str:
        full = match.group(0)
        href = match["href"]
        if _is_absolute_url(href):
            return full
        url = _media_url(href, store)
        if url is None:
            return full
        return re.sub(
            r'href="[^"]*"',
            lambda _m: f'href="{escape(url, quote=True)}"',
            full,
            count=1,
        )

    return _replace


def _style_block_replacer(store: MediaStore) -> Callable[[re.Match[str]], str]:
    """Returns a replacement function for ``<style>`` blocks."""

    def _replace(match: re.Match[str]) -> str:
        return _RE_STYLE_URL.sub(_style_url_replacer(store), match.group(0))

    return _replace


def _style_url_replacer(store: MediaStore) -> Callable[[re.Match[str]], str]:
    """Returns a replacement function for ``url(...)`` inside a stylesheet."""

    def _replace(match: re.Match[str]) -> str:
        url = match["url"]
        if _is_absolute_url(url):
            return match.group(0)
        media_url = _media_url(url, store)
        if media_url is None:
            return match.group(0)
        # The style block is raw CSS — HTML entities are not decoded
        # there, so the URL is quoted as a CSS string instead.
        return f'url("{_css_escape(media_url)}")'

    return _replace


def _media_url(name: str, store: MediaStore) -> str | None:
    """Returns the URL of the media file ``name``.

    Returns ``None`` when the name is not a safe media file name — such
    a reference is left untouched.
    """

    if not is_safe_media_name(name):
        logger.warning("Leaving unsafe media reference untouched: %r", name)
        return None
    return store.url_for(name)


def _css_escape(value: str) -> str:
    """Escapes a value so that it can be put inside a CSS string."""

    return value.replace("\\", "\\\\").replace('"', '\\"')


def _is_absolute_url(url: str) -> bool:
    """True if ``url`` already points outside the media dir or is a data URI."""

    return url.startswith(_ABSOLUTE_URL_PREFIXES)

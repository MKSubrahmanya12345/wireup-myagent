"""Safe, useful diagnostics for upstream HTTP blocks and rate limits."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_HTML_MARKERS = (
    "<!doctype html",
    "<html",
    "<head",
    "<body",
    "<title>",
    "<meta ",
)

_TAG_RE = re.compile(r"<[^>]{0,400}>")
_WHITESPACE_RE = re.compile(r"\s+")


def _body_text(body: bytes | bytearray | memoryview | str, limit: int = 8192) -> str:
    if isinstance(body, (bytes, bytearray, memoryview)):
        return bytes(body[:limit]).decode("utf-8", "replace")
    return str(body)[:limit]


def looks_like_html_page(
    headers: Mapping[str, Any],
    body: bytes | bytearray | memoryview | str,
) -> bool:
    """True when an upstream answered with a rendered HTML page, not API payload.

    Render, Cloudflare, and most edge proxies serve their own branded HTML error
    page ("Application failed to respond", 502/503) before the app is listening.
    Echoing that markup into a UI banner is noise, so callers summarize it instead.
    """
    content_type = str(headers.get("content-type", "")).lower()
    if "text/html" in content_type:
        return True
    head = _body_text(body, 2048).lstrip().lower()
    return any(marker in head for marker in _HTML_MARKERS)


def is_cloudflare_challenge(
    status_code: int,
    headers: Mapping[str, Any],
    body: bytes | bytearray | memoryview | str,
) -> bool:
    """Identify Cloudflare's browser challenge pages returned to server clients."""
    mitigated = str(headers.get("cf-mitigated", "")).lower()
    if mitigated == "challenge":
        return True
    if status_code not in (403, 429, 503):
        return False
    server = str(headers.get("server", "")).lower()
    ray = str(headers.get("cf-ray", "")).strip()
    text = _body_text(body).lower()
    challenge_marker = any(
        marker in text
        for marker in (
            "just a moment",
            "cf-chl-",
            "challenge-platform",
            "cloudflare ray id",
        )
    )
    return challenge_marker or (bool(ray) and "cloudflare" in server)


def _edge_page_reason(status_code: int) -> str:
    if status_code in (502, 503, 504):
        return (
            "the edge returned its own HTML error page instead of a response from the service, "
            "so the instance is either still cold-starting after a sleep or its last deploy crashed "
            "/ never bound the port. Retry in about a minute; if it keeps failing, open that "
            "service's Deploy and Runtime logs on the host."
        )
    return (
        "the edge returned an HTML page instead of the JSON API response this caller expects; "
        "check the service URL, the route path, and that service's logs."
    )


def upstream_http_error(
    service: str,
    status_code: int,
    headers: Mapping[str, Any],
    body: bytes | bytearray | memoryview | str,
) -> str:
    """Return a short diagnostic without echoing an HTML challenge/edge page."""
    if is_cloudflare_challenge(status_code, headers, body):
        ray = str(headers.get("cf-ray", "")).strip()
        ray_note = f" Cloudflare Ray ID: {ray}." if ray else ""
        return (
            f"{service} was blocked by a Cloudflare browser challenge (HTTP {status_code}). "
            "Server-to-server API/SSE requests cannot complete that challenge; configure the "
            "edge to allow these routes without browser challenges and set suitable rate limits."
            + ray_note
        )
    if status_code == 429:
        return f"{service} rate-limited this server request (HTTP 429); wait briefly before retrying."
    if looks_like_html_page(headers, body):
        return f"{service} returned HTTP {status_code} — {_edge_page_reason(status_code)}"
    raw = _body_text(body, 300)
    detail = _WHITESPACE_RE.sub(" ", _TAG_RE.sub(" ", raw) if "<" in raw else raw).strip()
    return f"{service} returned HTTP {status_code}" + (f": {detail}" if detail else ".")

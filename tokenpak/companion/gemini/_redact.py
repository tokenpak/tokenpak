# SPDX-License-Identifier: Apache-2.0
"""Show configured URLs without the parts that can carry credentials.

A proxy or gateway URL can hold a credential in its user info, path, query or
fragment (``https://user:key@host/key?key=...``). TokenPak's startup banner,
``tokenpak gemini doctor`` and ``tokenpak integrate`` print URLs only through
:func:`redact_url`, which keeps the scheme, host and port and replaces every
other part with ``<redacted>``. Setup instructions that a user copies use
:func:`url_or_placeholder`, which prints a placeholder instead of a URL that
had anything to redact. The configured value itself is never changed: the
launched client still receives it in full.
"""

from __future__ import annotations

from urllib.parse import urlsplit

__all__ = ["REDACTED", "redact_url", "url_or_placeholder"]

REDACTED = "<redacted>"
_UNPARSEABLE = "<redacted URL>"
PROXY_URL_PLACEHOLDER = "<your TokenPak proxy URL>"


def _ascii(text: str) -> str:
    """Escape anything outside printable ASCII so output never fails to encode."""
    return "".join(ch if " " < ch < "\x7f" else ch.encode("unicode_escape").decode() for ch in text)


def redact_url(url: object) -> str:
    """Return *url* with user info, path, query and fragment redacted.

    A value that is not a string, or that does not parse as a URL with a
    scheme and a host, is shown only as ``<redacted URL>``.
    """
    if not isinstance(url, str):
        return _UNPARSEABLE
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return _UNPARSEABLE
    host = parts.hostname
    if not parts.scheme or not host:
        return _UNPARSEABLE
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    if parts.username is not None or parts.password is not None:
        netloc = f"{REDACTED}@{netloc}"
    path = parts.path if parts.path in ("", "/") else f"/{REDACTED}"
    query = f"?{REDACTED}" if parts.query else ""
    fragment = f"#{REDACTED}" if parts.fragment else ""
    return _ascii(f"{parts.scheme}://{netloc}{path}{query}{fragment}")


def url_or_placeholder(url: object, placeholder: str = PROXY_URL_PLACEHOLDER) -> str:
    """Return *url* when it has nothing to redact, else *placeholder*."""
    if isinstance(url, str) and redact_url(url) == url.strip():
        return url.strip()
    return placeholder

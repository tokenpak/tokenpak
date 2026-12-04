# SPDX-License-Identifier: Apache-2.0
"""Compare proxy URLs by the endpoint they name, not by their spelling.

``tokenpak doctor`` and ``tokenpak uninstall --soft`` both ask whether a
Claude Code setting points at the TokenPak proxy. They must give the same
answer for equivalent spellings of one endpoint: the case of the scheme and
host, trailing slashes, surrounding whitespace, and ``localhost`` for
``127.0.0.1``. Every part that can name a different endpoint still counts:
scheme, credentials, host, effective port, path (case-sensitive), query and
fragment. A value that is not a string, or does not parse as a URL with a
scheme and host, only matches itself.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

_DEFAULT_PORTS = {"http": 80, "https": 443}
# Names that resolve to the address the proxy listens on.
_LOOPBACK_ALIASES = {"localhost": "127.0.0.1"}


def _endpoint(url: str) -> Optional[tuple[Any, ...]]:
    """Return a comparison key for *url*, or ``None`` when it does not parse."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = parts.hostname  # lowercased by urlsplit
    if not scheme or not host:
        return None
    return (
        scheme,
        parts.username,
        parts.password,
        _LOOPBACK_ALIASES.get(host, host),
        port if port is not None else _DEFAULT_PORTS.get(scheme),
        parts.path.rstrip("/"),
        parts.query,
        parts.fragment,
    )


def same_endpoint(value: Any, url: str) -> bool:
    """Whether *value* names the same endpoint as *url*. Never raises."""
    if not isinstance(value, str):
        return False
    if value == url:
        return True
    key = _endpoint(value)
    return key is not None and key == _endpoint(url)


def matches_any(value: Any, urls: Iterable[str]) -> bool:
    """Whether *value* names the same endpoint as any of *urls*."""
    return any(same_endpoint(value, url) for url in urls)

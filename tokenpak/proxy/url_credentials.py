# SPDX-License-Identifier: Apache-2.0
"""Keep credentials out of the URLs and the error texts that the proxy stores.

Some clients put their key into the URL, for example ``?key=...`` for Google.
The URL of a request goes into the ledger, the recovery files and the log of the
HTTP client. An error about a wrong header quotes its value. A credential must
never go there.
"""

from __future__ import annotations

__all__: list[str] = []

import re
from urllib.parse import unquote_plus, urlsplit, urlunsplit

import httpx

#: Query parameters that carry a credential, in lower case and with ``_``.
CREDENTIAL_QUERY_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "auth_token",
        "authorization",
        "client_secret",
        "key",
        "oauth_token",
        "subscription_key",
        "token",
        "x_api_key",
        "x_goog_api_key",
    }
)


def usable_key(value: object) -> str:
    """The key without space around it, or ``""`` if HTTP cannot carry it.

    A key from a file or a shell often has a line break at its end.
    """
    key = value.strip() if isinstance(value, str) else ""
    return key if key.isascii() and key.isprintable() else ""


def error_text(error: BaseException) -> str:
    """The text of *error* for a client, a file or a log, without header values."""
    text = str(error)
    if isinstance(error, httpx.LocalProtocolError):
        # For example: Illegal header value b'Bearer ...'
        text = re.split(r"b?['\"]", text, maxsplit=1)[0].rstrip()
    return text


def _name(parameter: str) -> str:
    """The normalized name of one ``name=value`` part of a query."""
    return unquote_plus(parameter.partition("=")[0]).lower().lstrip("$").replace("-", "_")


def _google_keys(query: str) -> list[str]:
    return [unquote_plus(p.partition("=")[2]) for p in query.split("&") if _name(p) == "key"]


def has_google_key(url: str) -> bool:
    """Whether the URL has an API key in the way that Google's clients write it."""
    return any(map(usable_key, _google_keys(url.partition("?")[2])))


def take_google_key(url: str) -> tuple[str, str]:
    """Split a Google request URL into the URL without its API key, and the key.

    Google accepts the key as the ``key`` parameter and as the
    ``x-goog-api-key`` header. The caller sends it as the header, so that the
    URL has no credential. Each other URL comes back as it is, with ``""``.
    """
    from tokenpak.proxy.circuit_breaker import provider_from_url

    if "?" not in url or provider_from_url(url) != "google":
        return url, ""
    parts = urlsplit(url)
    key = next(filter(str.strip, _google_keys(parts.query)), "")
    if not (key := usable_key(key)):
        return url, ""
    query = "&".join(p for p in parts.query.split("&") if _name(p) != "key")
    return urlunsplit(parts._replace(query=query)), key


def drop_google_key(headers: dict[str, str], url: str) -> None:
    """Remove Google's key header from a request to another provider that we know."""
    from tokenpak.proxy.circuit_breaker import KNOWN_PROVIDERS, provider_from_url

    if provider_from_url(url) in KNOWN_PROVIDERS - {"google"}:
        for name in [name for name in headers if name.lower() == "x-goog-api-key"]:
            del headers[name]


def without_credentials(url: str) -> str:
    """*url* for a file, a database or a log: without credentials.

    It drops the user name and the password before the host, and the value of
    each query parameter that carries a credential.
    """
    if not url or ("?" not in url and "@" not in url):
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url.split("?", 1)[0].rsplit("@", 1)[-1]
    query = "&".join(
        p.partition("=")[0] + "=REDACTED" if _name(p) in CREDENTIAL_QUERY_KEYS else p
        for p in parts.query.split("&")
    )
    return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1], query=query))

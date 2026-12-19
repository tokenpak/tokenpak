# SPDX-License-Identifier: Apache-2.0
"""Keep credentials out of the URLs that the proxy stores.

Some clients put their key into the URL, for example ``?key=...`` for Google.
The URL of a request goes into the ledger, the recovery files and the log of the
HTTP client. A credential must never go there.
"""

from __future__ import annotations

from urllib.parse import unquote_plus, urlsplit, urlunsplit

#: Query parameters that carry a credential, in lower case and with ``_``.
CREDENTIAL_QUERY_KEYS = frozenset(
    {"access_token", "api_key", "apikey", "authorization", "key", "oauth_token", "token"}
)


def _name(parameter: str) -> str:
    """The normalized name of one ``name=value`` part of a query."""
    return unquote_plus(parameter.partition("=")[0]).lower().lstrip("$").replace("-", "_")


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
    parameters = parts.query.split("&")
    keys = [unquote_plus(p.partition("=")[2]).strip() for p in parameters if _name(p) == "key"]
    key = next(filter(None, keys), "")
    if not (key and key.isascii() and key.isprintable()):
        return url, ""
    query = "&".join(p for p in parameters if _name(p) != "key")
    return urlunsplit(parts._replace(query=query)), key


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

# SPDX-License-Identifier: Apache-2.0
"""Keep credentials out of the URLs and the error texts that the proxy stores.

Some clients put their key into the URL, for example ``?key=...`` for Google.
The URL of a request goes into the ledger, the recovery files and the log of the
HTTP client. An error about a wrong header quotes its value. A credential must
never go there.
"""

from __future__ import annotations

__all__: list[str] = []

import hmac
import os
import re
from typing import Mapping
from urllib.parse import unquote_plus, urlsplit, urlunsplit

import httpx

#: Sentinel values some clients send in place of a real upstream credential.
PLACEHOLDER_CREDENTIALS = frozenset(
    {
        "custom-local",
        "placeholder",
        "none",
        "null",
        "tokenpak",
    }
)

#: The headers that carry a credential for a provider.
CREDENTIAL_HEADERS = frozenset(
    {
        "api-key",
        "anthropic-api-key",
        "authorization",
        "openai-api-key",
        "x-api-key",
        "x-goog-api-key",
    }
)

BUILT_IN_VENDORS = frozenset({"anthropic", "openai", "openai-codex", "google"})

_VENDOR_PREFIXES: tuple[tuple[str, str, int], ...] = (
    # (case-sensitive prefix or lower-matched handled below, vendor, min_len)
    ("sk-ant-", "anthropic", 10),
    ("sk-proj-", "openai", 12),
    ("sk-svcacct-", "openai", 14),
    ("sk-admin-", "openai", 12),
    ("sk-or-", "openrouter", 10),
    ("xai-", "xai", 8),
    ("gsk_", "groq", 8),
    ("hf_", "huggingface", 8),
)


def _strip_bearer(value: object) -> str:
    """Return the raw token from an Authorization or API-key header value."""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    lower = text.lower()
    if lower == "bearer":
        return ""
    if lower.startswith("bearer "):
        return text[7:].strip()
    return text


def is_placeholder_credential(value: object) -> bool:
    """True when *value* is empty or a known non-credential sentinel."""
    token = _strip_bearer(value)
    return not token or token.lower() in PLACEHOLDER_CREDENTIALS


def credential_vendor_hint(value: object) -> str:
    """Return the unambiguous vendor for a known API-key prefix, or ``""``.

    Operates strictly on key-prefix shape; never stores or logs values.
    Ambiguous keys (legacy ``sk-...``, test tokens, opaque OAuth bearers)
    return ``""`` so valid unknown formats are never falsely rejected.
    """
    token = _strip_bearer(value)
    if not token:
        return ""
    # Google API keys always start with case-sensitive ``AIza`` and are 39 chars
    # in production (require >= 20 chars to avoid accidental matches).
    # Google OAuth access tokens always start with ``ya29.``.
    if token.startswith("AIza") and len(token) >= 20:
        return "google"
    if token.startswith("ya29.") and len(token) >= 20:
        return "google"
    lowered = token.lower()
    for prefix, vendor, min_len in _VENDOR_PREFIXES:
        if lowered.startswith(prefix) and len(token) >= min_len:
            return vendor
    return ""


def credential_kinds(headers: Mapping[str, str], target_url: str) -> dict[str, str]:
    """The name of each credential header, with the vendor and the kind of its value.

    The token of the proxy itself is no credential of the request.
    """
    from tokenpak.proxy.proxy_auth import _is_proxy_credential

    kinds = {}
    for name in sorted(CREDENTIAL_HEADERS):
        value = str(headers.get(name) or "").strip()
        if value and not _is_proxy_credential(value):
            kind = classify_connection_class({name: value}, target_url)
            kinds[name] = f"{credential_vendor_hint(value)}/{kind}"
    return kinds


def has_duplicate_auth_headers(header_items: object) -> str | None:
    """Return the lowercased header name if an auth header appears more than once.

    Accepts an ``HTTPMessage`` (supporting ``.items()`` with repeated keys) or any
    iterable of ``(name, value)`` pairs. Rejects duplicate credential headers
    case-insensitively so conflicting credentials cannot bypass dict-based
    validation.

    When ``TOKENPAK_PROXY_AUTH_TOKEN`` is configured and one or more
    ``Authorization`` lines carry the local proxy auth token (with at most one
    non-proxy ``Authorization`` line), the proxy strips *all* ``Authorization``
    lines before upstream forwarding (I5), so those pairs are allowed to reach
    the proxy-auth stripper cleanly.
    """
    from tokenpak.proxy.proxy_auth import _is_proxy_credential

    if hasattr(header_items, "items"):
        pairs = list(header_items.items())
    else:
        pairs = list(header_items)
    seen: set[str] = set()
    auth_values: list[str] = []
    for key, raw_value in pairs:
        lower = str(key).lower()
        if lower == "authorization":
            auth_values.append(str(raw_value or ""))
            continue
        if lower in (
            "api-key",
            "anthropic-api-key",
            "openai-api-key",
            "x-api-key",
            "x-goog-api-key",
        ):
            if lower in seen:
                return lower
            seen.add(lower)
    if len(auth_values) > 1:
        has_proxy_line = any(_is_proxy_credential(v) for v in auth_values)
        non_proxy_count = sum(1 for v in auth_values if not _is_proxy_credential(v))
        if not (has_proxy_line and non_proxy_count <= 1):
            return "authorization"
    return None


def credential_vendor_mismatch(
    headers: Mapping[str, str],
    target_provider: str,
    *,
    target_url: str = "",
) -> str | None:
    """Return an error description when a known vendor key targets the wrong provider.

    Checks both authentication headers (``Authorization``, ``x-api-key``,
    ``x-goog-api-key``, ``api-key``, ``anthropic-api-key``, ``openai-api-key``)
    and credential-bearing URL query parameters when *target_url* is supplied.
    Returns ``None`` when credentials match *target_provider*, when the key
    format is ambiguous/opaque, or when *target_provider* is a custom/unknown
    route. Never includes credential text in the returned message.
    """
    target = (target_provider or "").strip().lower()
    if target not in BUILT_IN_VENDORS:
        return None

    allowed_vendors: dict[str, frozenset[str]] = {
        "anthropic": frozenset({"anthropic"}),
        "openai": frozenset({"openai"}),
        # Codex backend accepts subscription OAuth, never static API keys from
        # OpenAI or another vendor.
        "openai-codex": frozenset(),
        "google": frozenset({"google"}),
    }
    permitted = allowed_vendors[target]

    items = headers.items()
    for key, raw_value in items:
        header = str(key).lower()
        if header not in (
            "api-key",
            "anthropic-api-key",
            "authorization",
            "openai-api-key",
            "x-api-key",
            "x-goog-api-key",
        ):
            continue
        vendor = credential_vendor_hint(raw_value)
        if not vendor:
            continue
        if vendor not in permitted:
            return (
                f"Credential vendor mismatch: {vendor} credential in {header!r} "
                f"cannot be forwarded to provider {target!r}"
            )

    if target_url and "?" in target_url:
        query = urlsplit(target_url).query
        for part in re.split(r"[&;]", query):
            if not part or "=" not in part:
                continue
            qkey = _name(part)
            if qkey not in CREDENTIAL_QUERY_KEYS:
                continue
            qsecret = unquote_plus(part.partition("=")[2]).strip()
            vendor = credential_vendor_hint(qsecret)
            if vendor and vendor not in permitted:
                return (
                    f"Credential vendor mismatch: {vendor} credential in query parameter "
                    f"{qkey!r} cannot be forwarded to provider {target!r}"
                )
    return None


def _is_configured_proxy_bearer(token: str) -> bool:
    """True when *token* matches the local proxy auth token (never an upstream cred)."""
    configured = os.environ.get("TOKENPAK_PROXY_AUTH_TOKEN", "").strip()
    if not configured or not token:
        return False
    try:
        return hmac.compare_digest(token.encode("utf-8"), configured.encode("utf-8"))
    except UnicodeEncodeError:
        return False


def is_anthropic_oauth_headers(
    headers: Mapping[str, str],
    target_url: str = "",
) -> bool:
    """Return True when *headers* carry an Anthropic subscription OAuth Bearer.

    Operates strictly on header shape/prefix and route target; never logs,
    retains, or mutates credential values.

    Matches both:
    - Explicit Anthropic OAuth access-token prefix (``sk-ant-oat...``) in
      ``Authorization: Bearer ...`` (even without ``X-Claude-Code-Session-Id``).
    - Non-API-key ``Authorization: Bearer <token>`` sent to an Anthropic target
      (or ``/v1/messages``) when no ``x-api-key`` header is present.
    """
    lower = {str(k).lower(): str(v) for k, v in headers.items()}
    auth = lower.get("authorization", "").strip()
    if not auth.lower().startswith("bearer "):
        return False
    token = auth[7:].strip()
    if not token or is_placeholder_credential(token) or _is_configured_proxy_bearer(token):
        return False
    lowered_token = token.lower()
    if lowered_token.startswith("sk-ant-oat"):
        return True
    if lower.get("x-api-key", "").strip():
        return False
    # Static Anthropic API keys (sk-ant-api...) are API credentials, not OAuth.
    if lowered_token.startswith("sk-ant-api"):
        return False
    vendor = credential_vendor_hint(token)
    if vendor and vendor != "anthropic":
        return False
    if lowered_token.startswith("sk-"):
        return False
    has_oauth_signal = (
        "oauth" in lower.get("anthropic-beta", "").lower()
        or bool(lower.get("x-claude-code-session-id", "").strip())
        or len(token) >= 16
    )
    if not has_oauth_signal:
        return False
    is_anthropic_target = False
    if target_url:
        from tokenpak.proxy.circuit_breaker import provider_from_url

        if provider_from_url(target_url) == "anthropic":
            is_anthropic_target = True
        else:
            path = urlsplit(target_url).path if "://" in target_url else target_url.split("?", 1)[0]
            if "/v1/messages" in path:
                is_anthropic_target = True
    elif lower.get("anthropic-version") or lower.get("anthropic-beta"):
        is_anthropic_target = True
    return is_anthropic_target


def classify_connection_class(
    headers: Mapping[str, str],
    target_url: str = "",
) -> str:
    """Classify the request's upstream connection as ``subscription``, ``api``, or ``unknown``.

    Read-only classification; never records or logs any credential value.
    """
    if is_anthropic_oauth_headers(headers, target_url):
        return "subscription"
    lower = {str(k).lower(): str(v) for k, v in headers.items()}
    path = urlsplit(target_url).path if "://" in target_url else target_url.split("?", 1)[0]
    if "chatgpt.com" in target_url.lower() or ("://" not in target_url and "/codex/" in path):
        if lower.get("authorization", "").strip():
            # ChatGPT reads only this header.
            lower = {"authorization": lower["authorization"]}
    if lower.get("x-api-key", "").strip() and not is_placeholder_credential(lower["x-api-key"]):
        return "api"
    if lower.get("x-goog-api-key", "").strip() and not is_placeholder_credential(
        lower["x-goog-api-key"]
    ):
        return "api"
    auth = lower.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if not token or is_placeholder_credential(token) or _is_configured_proxy_bearer(token):
            return "unknown"
        if token.lower().startswith("sk-") or credential_vendor_hint(token):
            return "api"
        # Non-sk Bearer on Codex/ChatGPT target -> subscription OAuth
        from tokenpak.proxy.circuit_breaker import provider_from_url

        if (
            provider_from_url(target_url) == "openai"
            or "chatgpt.com" in target_url.lower()
            or "/codex/" in path
            or "/v1/responses" in path
        ):
            return "subscription"
    return "unknown"


def _is_subscription_request(headers: Mapping[str, str], target_url: str = "") -> bool:
    """True for a request with a sign-in of Anthropic, OpenAI or ChatGPT.

    Any host can serve ``/v1/responses``. The unknown token of another host, such as
    the key of a configured gateway, is an API key and no sign-in.
    """
    if is_anthropic_oauth_headers(headers, target_url):
        return True
    if classify_connection_class(headers, target_url) != "subscription":
        return False
    from tokenpak.proxy.circuit_breaker import provider_from_url

    return "://" not in target_url or provider_from_url(target_url) == "openai"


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
    return [
        unquote_plus(p.partition("=")[2]) for p in re.split(r"[&;]", query) if _name(p) == "key"
    ]


def has_google_key(url: str) -> bool:
    """Whether the URL has an API key in the way that Google's clients write it."""
    return any(map(usable_key, _google_keys(url.partition("?")[2])))


def take_google_key(url: str, *, gateway: bool = False) -> tuple[str, str]:
    """Split a Google request URL into the URL without its API key, and the key.

    Google accepts the key as the ``key`` parameter and as the
    ``x-goog-api-key`` header. The caller sends it as the header, so that the
    URL has no credential. Each other URL comes back as it is, with ``""``.
    With *gateway* the URL is one of a gateway that is configured for Google.
    """
    from tokenpak.proxy.circuit_breaker import provider_from_url

    if "?" not in url or not (gateway or provider_from_url(url) == "google"):
        return url, ""
    parts = urlsplit(url)
    key = next(filter(str.strip, _google_keys(parts.query)), "")
    if not (key := usable_key(key)):
        return url, ""
    tokens = re.split(r"([&;])", parts.query)
    out: list[str] = []
    skipped_between = False
    for idx in range(0, len(tokens), 2):
        param = tokens[idx]
        if not param or _name(param) == "key":
            if out:
                skipped_between = True
            continue
        if out:
            sep = "&" if skipped_between else tokens[idx - 1]
            out.append(sep)
        out.append(param)
        skipped_between = False
    query = "".join(out)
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
    tokens = re.split(r"([&;])", parts.query)
    redacted = [
        tok
        if tok in ("&", ";")
        else (tok.partition("=")[0] + "=REDACTED" if _name(tok) in CREDENTIAL_QUERY_KEYS else tok)
        for tok in tokens
    ]
    query = "".join(redacted)
    return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1], query=query))


def stored_address(url: str) -> str:
    """*url* for a row of a ledger: without credentials and without its query.

    A query can hold words of a user. ``?beta=true`` stays, as the whole query: Claude Code
    sends it, and ``tokenpak status`` knows the requests of Claude Code by it.
    """
    if not url:
        return url
    address = re.split(r"[?#]", without_credentials(url), maxsplit=1)[0]
    return address + "?beta=true" if url.endswith("?beta=true") else address

"""Per-route HTTP header forwarding for the tokenpak proxy pipeline.

Extracted from proxy.py.

Each route classification maps to a header-forwarding strategy:
- ``forward_all``: relay every client header (Claude Code client-auth pass-through)
- ``allowlist``:   only forward headers on the route's allowlist (OpenClaw)
- ``sanitize``:    strip known-bad hop-by-hop / dangerous headers (SDK, non-Anthropic)

Whichever strategy builds the upstream header set, headers in the
TokenPak-internal namespace (``x-tokenpak-*`` / ``x-tpk-*``) are stripped
before the request leaves the proxy: they are internal plumbing and must
never reach a provider upstream. The allowlist strategies exclude them by
construction (no allowlist contains an internal name); the relay and
sanitize strategies strip them explicitly.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from typing import Dict

from tokenpak.proxy.request import ROUTE_CLAUDE_CODE, ROUTE_OPENCLAW

logger = logging.getLogger(__name__)

# Header prefixes always permitted on Anthropic / Claude Code forwarding paths
# (never matching hop-by-hop or TokenPak-internal headers).
ANTHROPIC_ALLOWED_HEADER_PREFIXES: tuple[str, ...] = (
    "anthropic-",
    "x-claude-code-",
)

# ---------------------------------------------------------------------------
# Header allowlists — mirrors proxy.py
# ---------------------------------------------------------------------------

# OPENCLAW_HEADER_ALLOWLIST must never gain new entries — OpenClaw traffic
# must produce exactly the same forwarded headers as before (bit-for-bit).
OPENCLAW_HEADER_ALLOWLIST: frozenset[str] = frozenset(
    (
        "x-api-key",
        "authorization",
        "anthropic-version",
        "anthropic-beta",
    )
)

# CLAUDE_CODE_HEADER_ALLOWLIST extends it with Claude Code-specific headers.
CLAUDE_CODE_HEADER_ALLOWLIST: frozenset[str] = frozenset(
    (
        "x-api-key",
        "authorization",
        "content-type",
        "anthropic-version",
        "anthropic-beta",
        "anthropic-dangerous-direct-browser-access",
        "x-claude-code-session-id",
        "user-agent",
        # Claude Code native headers — required for proper quota routing
        "accept",
        "x-app",
        "x-stainless-arch",
        "x-stainless-lang",
        "x-stainless-os",
        "x-stainless-package-version",
        "x-stainless-retry-count",
        "x-stainless-runtime",
        "x-stainless-runtime-version",
        "x-stainless-timeout",
    )
)

# Headers that should never be forwarded (hop-by-hop + proxy internals).
_HOP_BY_HOP_HEADERS: frozenset[str] = frozenset(
    (
        "host",
        "connection",
        "content-length",
        "transfer-encoding",
        "accept-encoding",
    )
)

# Broader blocklist for the ``sanitize`` and ``forward_all`` strategies.
BLOCKED_FORWARD_HEADERS: frozenset[str] = frozenset(
    (
        "host",
        "connection",
        "content-length",
        "transfer-encoding",
        "accept-encoding",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "trailers",
        "upgrade",
    )
)

_FORWARD_ALL_BLOCKED: frozenset[str] = BLOCKED_FORWARD_HEADERS | frozenset(("cookie",))


def _connection_nominated_headers(raw_headers: Mapping[str, str]) -> frozenset[str]:
    """Return lowercased header names nominated by inbound ``Connection`` headers."""
    values: list[str] = []
    if hasattr(raw_headers, "get_all"):
        values.extend(str(v) for v in (raw_headers.get_all("connection") or ()))
    else:
        for k, v in raw_headers.items():
            if str(k).lower() == "connection":
                values.append(str(v))
    nominated: set[str] = set()
    for val in values:
        for token in val.split(","):
            name = token.strip().lower()
            if name:
                nominated.add(name)
    return frozenset(nominated)


def _merge_repeated_header_items(raw_headers: Mapping[str, str]) -> list[tuple[str, str]]:
    """Preserve repeated ``anthropic-beta`` values in original order without dropping flags."""
    if not hasattr(raw_headers, "items"):
        return list(raw_headers)
    items = list(raw_headers.items())
    betas: list[str] = []
    other: list[tuple[str, str]] = []
    beta_key_name = "anthropic-beta"
    for k, v in items:
        if str(k).lower() == "anthropic-beta":
            if not betas:
                beta_key_name = str(k)
            val = str(v).strip()
            if val:
                betas.append(val)
        else:
            other.append((str(k), str(v)))
    if betas:
        other.append((beta_key_name, ",".join(betas)))
    return other


# ---------------------------------------------------------------------------
# Internal-namespace strip (final upstream forwarding boundary)
# ---------------------------------------------------------------------------


def _is_internal_header(name: str) -> bool:
    """True when *name* is a TokenPak-internal header (never forwarded).

    Delegates to the single canonical namespace predicate so the forwarding
    boundary and the traffic classifier can never disagree on the strip set.
    """
    from tokenpak.proxy.tokenpak_guard.classifier import is_internal_header

    return is_internal_header(name)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _matches_prefix(name_lower: str, prefixes: tuple[str, ...]) -> bool:
    return any(name_lower.startswith(prefix) for prefix in prefixes)


def filter_anthropic_headers(
    raw_headers: Mapping[str, str],
    *,
    route: str,
    client_has_auth: bool = False,
    allowlist: Collection[str] | None = None,
) -> Dict[str, str]:
    """Build forwarded headers for an Anthropic upstream request.

    - For Claude Code with client-supplied auth (or Anthropic subscription
      OAuth), honors ``route_policy``'s ``forward_all`` strategy: forwards every
      client header unchanged (including byte-for-byte ``anthropic-beta`` and
      all ``anthropic-*`` / ``x-claude-code-*`` headers) while stripping only
      hop-by-hop and TokenPak-internal (``x-tokenpak-*`` / ``x-tpk-*``) headers.
    - For allowlist-governed Anthropic routes, permits ``allowlist`` plus all
      ``anthropic-*`` and ``x-claude-code-*`` prefixes (excluding hop-by-hop
      and internal headers), and logs dropped header **names** (never values).
    """
    from tokenpak.proxy.url_credentials import is_anthropic_oauth_headers

    nominated = _connection_nominated_headers(raw_headers)
    blocked = _FORWARD_ALL_BLOCKED | nominated
    merged_items = _merge_repeated_header_items(raw_headers)

    if (route == ROUTE_CLAUDE_CODE and client_has_auth) or is_anthropic_oauth_headers(raw_headers):
        return {
            k: v for k, v in merged_items if k.lower() not in blocked and not _is_internal_header(k)
        }

    effective_allowlist = (
        CLAUDE_CODE_HEADER_ALLOWLIST
        if allowlist is None and route == ROUTE_CLAUDE_CODE
        else (frozenset(allowlist) if allowlist is not None else CLAUDE_CODE_HEADER_ALLOWLIST)
    )
    forwarded: Dict[str, str] = {}
    dropped: list[str] = []
    for key, value in merged_items:
        lower = key.lower()
        if _is_internal_header(key) or lower in blocked:
            continue
        if lower in effective_allowlist or _matches_prefix(
            lower, ANTHROPIC_ALLOWED_HEADER_PREFIXES
        ):
            forwarded[lower] = value
        else:
            dropped.append(lower)
    if dropped:
        logger.debug(
            "tokenpak.proxy.headers: dropped non-allowlisted Anthropic headers (%s): %s",
            route or "default",
            ", ".join(sorted(set(dropped))),
        )
    return forwarded


def forward_headers(
    raw_headers: Dict[str, str],
    route: str,
    client_has_auth: bool = False,
) -> Dict[str, str]:
    """Build the forwarded-header dict for an outbound request.

    Args:
        raw_headers: Incoming request headers (key-value mapping from
            the HTTP handler or ``ProxyRequest.headers``).
        route: Route classification string — one of ``ROUTE_CLAUDE_CODE``,
            ``ROUTE_OPENCLAW``, ``ROUTE_SDK``, or any string.
        client_has_auth: True when the client supplied its own
            ``x-api-key`` or ``Authorization`` header.  Claude Code
            client-auth requests forward ALL headers (pure relay).

    Returns:
        A new header dict containing only the headers that should be
        forwarded to the upstream provider. TokenPak-internal headers
        (``x-tokenpak-*`` / ``x-tpk-*``) are never included, whichever
        strategy applies.
    """
    nominated = _connection_nominated_headers(raw_headers)
    blocked = _FORWARD_ALL_BLOCKED | nominated
    merged_items = _merge_repeated_header_items(raw_headers)

    if route == ROUTE_CLAUDE_CODE and client_has_auth:
        # Client-auth pass-through: forward ALL headers (like a pure relay),
        # except hop-by-hop, proxy-auth, cookie, Connection-nominated, and
        # TokenPak-internal headers.
        return {
            k: v for k, v in merged_items if k.lower() not in blocked and not _is_internal_header(k)
        }

    if route == ROUTE_CLAUDE_CODE:
        forwarded: Dict[str, str] = {}
        dropped: list[str] = []
        for k, v in merged_items:
            kl = k.lower()
            if _is_internal_header(k) or kl in blocked:
                continue
            if kl in CLAUDE_CODE_HEADER_ALLOWLIST or _matches_prefix(
                kl, ANTHROPIC_ALLOWED_HEADER_PREFIXES
            ):
                forwarded[kl] = v
            else:
                dropped.append(kl)
        if dropped:
            logger.debug(
                "tokenpak.proxy.headers: dropped non-allowlisted claude-code headers: %s",
                ", ".join(sorted(set(dropped))),
            )
        return forwarded

    if route == ROUTE_OPENCLAW:
        return {k.lower(): v for k, v in merged_items if k.lower() in OPENCLAW_HEADER_ALLOWLIST}

    # Default (SDK + unknown): sanitize — strip known-bad headers
    return sanitize_headers(raw_headers)


def sanitize_headers(raw_headers: Dict[str, str]) -> Dict[str, str]:
    """Strip hop-by-hop, dangerous, Connection-nominated, and TokenPak-internal headers."""
    blocked = BLOCKED_FORWARD_HEADERS | _connection_nominated_headers(raw_headers)
    merged_items = _merge_repeated_header_items(raw_headers)
    return {
        k: v for k, v in merged_items if k.lower() not in blocked and not _is_internal_header(k)
    }

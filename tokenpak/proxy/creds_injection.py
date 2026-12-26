# SPDX-License-Identifier: Apache-2.0
"""Feature-flagged credential injection using the creds router.

Default **off**. Flip ``TOKENPAK_CREDS_ROUTER_ENABLED=1`` to route
request credentials through :mod:`tokenpak.creds.router` + per-provider
``resolve_secret`` instead of the hardcoded Codex-auth-file path.

Design goals:

* **Fail-open.** Any router error (no route, ambiguous, secret
  unresolvable, exception) falls back to the caller's existing flow.
  The proxy must never drop a working request because of this module.
* **No cache.** Providers' ``resolve()`` functions already read fresh
  from their owning tool's auth file. Caching here would re-introduce
  the staleness class of bug we built the router to surface.
* **Explicit inputs.** Destination host + caller identity come from the
  request; callers can add ``X-Tokenpak-Credential`` for explicit-tag
  routing or ``X-Tokenpak-Caller`` to identify themselves to rules.

Return contract: ``maybe_inject()`` returns True iff the caller should
**skip** the old hardcoded Codex injection — i.e. we've injected a
router-chosen credential and the caller is done. Otherwise the caller
continues with its existing logic unchanged.
"""

from __future__ import annotations

__all__ = (
    "enabled",
    "maybe_inject",
)

import logging
import os
from dataclasses import dataclass
from typing import Callable, Mapping, Optional
from urllib.parse import urlparse

from tokenpak.creds.model import KIND_API_KEY, KIND_BEARER, KIND_OAUTH
from tokenpak.proxy.url_credentials import (
    _is_subscription_request,
    classify_connection_class,
    is_placeholder_credential,
    usable_key,
)

log = logging.getLogger(__name__)

_ENABLED_ENV = "TOKENPAK_CREDS_ROUTER_ENABLED"

# Client-side hints the proxy honours. Both are optional; absence means
# "let the router use its default chain".
_HEADER_EXPLICIT_TAG = "X-Tokenpak-Credential"
_HEADER_CALLER = "X-Tokenpak-Caller"


def enabled() -> bool:
    """True if the router path should run at all.

    Read each call so the flag is flippable at runtime by an operator
    toggling the env var in the service unit and restarting."""
    return os.environ.get(_ENABLED_ENV, "").lower() in ("1", "true", "yes")


def _get_header_ci(headers: Mapping[str, str], name: str) -> Optional[str]:
    """Case-insensitive lookup into an arbitrary headers mapping."""
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


# Header names that signal "the client supplied its own credential".
# Any non-empty value here means the request already has auth the
# router should not disturb unless explicitly asked to.
_CLIENT_CRED_HEADERS = ("x-api-key", "x-goog-api-key", "authorization")


def _client_has_credentials(headers: Mapping[str, str]) -> bool:
    """True if the inbound request already carries real auth.

    We treat obviously-placeholder values (``custom-local``, ``placeholder``,
    ``tokenpak``, ``none``, ``null``, or empty strings — both raw and after
    ``Bearer ``) as "no credential" so gateway/adapter clients that send a
    sentinel marker don't bypass the router. Real OAuth tokens and API keys
    are never this short/generic.
    """
    for header in _CLIENT_CRED_HEADERS:
        value = _get_header_ci(headers, header) or ""
        value = value.strip()
        if not value:
            continue
        if header == "authorization":
            # Require a real-looking bearer — "Bearer " alone is
            # effectively empty.
            parts = value.split(None, 1)
            if len(parts) < 2 or not parts[1].strip():
                continue
        if is_placeholder_credential(value):
            continue
        return True
    return False


def _selection(headers: Mapping[str, str]) -> tuple[Optional[str], Optional[str], bool]:
    """All that the router reads of a request: the tag, the caller, and own credentials."""
    return (
        _get_header_ci(headers, _HEADER_EXPLICIT_TAG),
        _get_header_ci(headers, _HEADER_CALLER),
        _client_has_credentials(headers),
    )


@dataclass(frozen=True)
class _ResolvedCredential:
    """Single-resolution credential decision shared between RoutePlan and forwarding."""

    credential_id: str
    platform: str
    kind: str
    secret: str
    layer: str
    reason: str
    connection_class: str


def _resolve_for_request(
    target_url: str,
    client_headers: Mapping[str, str],
) -> Optional[_ResolvedCredential]:
    """Resolve a router-chosen credential ONCE for a single HTTP request.

    Planning and forwarding must bind to the exact same resolved decision so a
    request never plans as ``unknown``/``api``, mutates the body, and then
    re-resolves into an OAuth ``subscription`` at forwarding time.
    """
    if not enabled():
        return None
    try:
        explicit_tag, caller_identity, client_has_creds = _selection(client_headers)
        has_tokenpak_hint = bool(explicit_tag or caller_identity)
    except Exception as exc:
        log.warning("creds router header inspection failed, passthrough: %s", exc)
        return None
    if client_has_creds and not has_tokenpak_hint:
        return None
    try:
        from tokenpak.creds.providers import resolve_secret
        from tokenpak.creds.router import (
            AmbiguousRoute,
            NoRoute,
            RouteContext,
            select,
        )
    except Exception as exc:
        log.warning("creds router unavailable, falling back to passthrough: %s", exc)
        return None
    try:
        dest_host = urlparse(target_url).netloc or ""
        if not dest_host:
            return None
        ctx = RouteContext(
            destination_host=dest_host,
            caller_identity=caller_identity,
            explicit_tag=explicit_tag,
        )
    except Exception as exc:
        log.warning("creds router context prep failed, passthrough: %s", exc)
        return None
    try:
        decision = select(ctx)
    except (NoRoute, AmbiguousRoute) as exc:
        log.info("creds router declined (%s): %s", exc.tag, exc)
        return None
    except Exception as exc:
        log.warning("creds router raised, falling back to passthrough: %s", exc)
        return None
    try:
        secret = usable_key(resolve_secret(decision.credential))
    except Exception as exc:
        log.warning("creds router secret resolution raised, passthrough: %s", exc)
        return None
    if not secret:
        log.info(
            "creds router chose %s but it has no usable secret; passthrough",
            decision.credential.id,
        )
        return None
    if decision.credential.kind == KIND_OAUTH and decision.credential.platform in (
        "anthropic",
        "openai",
    ):
        conn_class = "subscription"
    else:
        probe: dict[str, str] = dict(client_headers)
        _inject_secret(probe, decision.credential.platform, secret, decision.credential.kind)
        conn_class = classify_connection_class(probe, target_url)
        if conn_class == "subscription" and (
            decision.credential.kind == KIND_API_KEY
            or not _is_subscription_request(probe, target_url)
        ):
            conn_class = "api"  # An opaque key, such as the one of a gateway.
    return _ResolvedCredential(
        credential_id=str(decision.credential.id),
        platform=str(decision.credential.platform),
        kind=str(decision.credential.kind),
        secret=secret,
        layer=str(decision.layer),
        reason=str(decision.reason),
        connection_class=conn_class,
    )


def _apply_resolved(
    fwd_headers: dict[str, str],
    resolved: _ResolvedCredential,
    *,
    provenance_callback: Callable[[str, str], None] | None = None,
) -> bool:
    """Apply a previously resolved credential decision into ``fwd_headers``."""
    _inject_secret(fwd_headers, resolved.platform, resolved.secret, resolved.kind)
    if provenance_callback is not None:
        provenance_callback(resolved.platform, resolved.kind)
    log.info(
        "creds router → %s (platform=%s layer=%s reason=%s)",
        resolved.credential_id,
        resolved.platform,
        resolved.layer,
        resolved.reason,
    )
    return True


def _peek_selected_connection_class(
    target_url: str,
    client_headers: Mapping[str, str],
) -> Optional[str]:
    """Read-only preview of the connection class the creds router will inject.

    Returns ``"subscription"`` if ``maybe_inject`` would select an OAuth /
    subscription credential (e.g., Anthropic OAuth or Codex OAuth), ``"api"``
    if it would inject an API key, or ``None`` if the router is disabled,
    declines, or cannot resolve a usable secret. Never returns secret bytes.
    """
    resolved = _resolve_for_request(target_url, client_headers)
    return resolved.connection_class if resolved is not None else None


def maybe_inject(
    fwd_headers: dict[str, str],
    target_url: str,
    client_headers: Mapping[str, str],
    *,
    provenance_callback: Callable[[str, str], None] | None = None,
) -> bool:
    """Inject a router-chosen credential into ``fwd_headers``.

    Policy (maintainer decision 2026-04-17, "explicit-only override"):

    * If the client sent an explicit tokenpak header (``X-Tokenpak-
      Credential`` or ``X-Tokenpak-Caller``), run the router — the
      client explicitly asked for it.
    * Else if the client sent no credentials at all (no ``x-api-key``,
      ``x-goog-api-key`` or ``Authorization``), run the router — it has to pick
      something or the upstream will reject.
    * Else pass through unchanged. An agent that sent its own valid
      credential gets to keep it; we only take over when asked.

    Returns True only on full success (router decided + secret
    resolved + headers injected). Any decline, ambiguity, unresolvable
    secret, or exception returns False with ``fwd_headers`` unchanged.
    """
    resolved = _resolve_for_request(target_url, client_headers)
    if resolved is None:
        return False
    return _apply_resolved(fwd_headers, resolved, provenance_callback=provenance_callback)


def _inject_secret(
    fwd_headers: dict[str, str],
    platform: str,
    secret: str,
    kind: str,
) -> None:
    """Write the right header shape for the platform.

    Anthropic uses ``x-api-key`` for API keys and Google ``x-goog-api-key``;
    their OAuth and bearer tokens go in ``Authorization: Bearer``. Every other
    platform we know about uses ``Authorization: Bearer`` for all kinds.
    """
    known = platform in ("anthropic", "openai", "google", "xai", "grok")
    # An unknown platform keeps the other headers of the caller.
    for name in _CLIENT_CRED_HEADERS if known else ("authorization",):
        _strip(fwd_headers, name)
    is_token = kind in (KIND_OAUTH, KIND_BEARER)
    if platform == "anthropic" and not is_token:
        fwd_headers["x-api-key"] = secret
    elif platform == "google" and not is_token:
        fwd_headers["x-goog-api-key"] = secret
    else:
        fwd_headers["Authorization"] = f"Bearer {secret}"


def _strip(headers: dict[str, str], name: str) -> None:
    """Remove a header in any case variant."""
    target = name.lower()
    for key in [k for k in headers if k.lower() == target]:
        headers.pop(key, None)

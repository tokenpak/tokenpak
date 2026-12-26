# SPDX-License-Identifier: Apache-2.0
"""Route classification policy matrix and ``RoutePlan`` builder for the proxy.

Centralizes per-route behavior decisions and constructs the authoritative,
immutable :class:`tokenpak.core.route_plan.RoutePlan` governing each request.

Usage::

    from tokenpak.proxy.route_policy import build_route_plan, get_policy, ROUTE_CLAUDE_CODE

    plan = build_route_plan(
        route=ROUTE_CLAUDE_CODE,
        provider="anthropic",
        target_url="https://api.anthropic.com/v1/messages",
        headers=headers,
    )
    if plan.is_byte_exact:
        body = original_body
"""

from __future__ import annotations

from typing import Dict, Mapping

from tokenpak.core.route_plan import (
    BYTE_EXACT_TRANSFORMS as _BYTE_EXACT_TRANSFORMS,
)
from tokenpak.core.route_plan import (
    NORMALIZED_ROUTE_TRANSFORMS as _NORMALIZED_ROUTE_TRANSFORMS,
)
from tokenpak.core.route_plan import (
    RoutePlan as _RoutePlan,
)
from tokenpak.core.route_plan import (
    billing_mode_for_connection as _billing_mode_for_connection,
)
from tokenpak.proxy import _sdk_transforms
from tokenpak.proxy.request import ROUTE_CLAUDE_CODE, ROUTE_OPENCLAW, ROUTE_SDK
from tokenpak.proxy.url_credentials import (
    _is_subscription_request,
)
from tokenpak.proxy.url_credentials import (
    classify_connection_class as _classify_connection_class,
)
from tokenpak.proxy.url_credentials import (
    is_anthropic_oauth_headers as _is_anthropic_oauth_headers,
)
from tokenpak.proxy.url_credentials import (
    without_credentials as _without_credentials,
)

ROUTE_DEFAULT = "default"

# ---------------------------------------------------------------------------
# Behavior matrix — live keys only (dead keys and unreachable rows removed)
# ---------------------------------------------------------------------------

ROUTE_POLICIES: Dict[str, Dict[str, str]] = {
    ROUTE_CLAUDE_CODE: {
        # Auth: pass client's Authorization: Bearer through unchanged
        "auth": "passthrough",
        # Body: preserve original bytes — no json.loads/json.dumps
        # (JSON re-serialization breaks Anthropic billing routing)
        "body": "byte_preserved",
        # Vault injection: disabled — byte-exact routes never rewrite body bytes.
        "vault_injection": "disabled",
        # Cache control: client manages its own TTL ordering
        "cache_control": "client_managed",
        # Platform tag for telemetry/monitor.db
        "platform_tag": "claude-code",
        # Cache poison removal: enabled (read-only unless changed; bytes restored)
        "cache_poison_removal": "enabled",
    },
    ROUTE_DEFAULT: {
        "auth": "passthrough",
        "body": "full_pipeline",
        "vault_injection": "json_inject",
        "cache_control": "proxy_managed",
        "platform_tag": "default",
        "cache_poison_removal": "enabled",
    },
}

# Explicit compatibility views for ROUTE_SDK and ROUTE_OPENCLAW callers.
_SDK_POLICY: Dict[str, str] = {**ROUTE_POLICIES[ROUTE_DEFAULT], "platform_tag": "sdk"}
_OPENCLAW_POLICY: Dict[str, str] = {
    **ROUTE_POLICIES[ROUTE_DEFAULT],
    "auth": "inject",
    "platform_tag": "openclaw",
}

# Default policy for unrecognized routes.
_DEFAULT_POLICY: Dict[str, str] = {**ROUTE_POLICIES[ROUTE_DEFAULT], "platform_tag": "unknown"}


def get_policy(route: str) -> Dict[str, str]:
    """Look up the behavior policy for a route classification.

    Returns a fresh shallow copy so callers mutating the returned dict
    cannot corrupt shared built-in policy templates.

    Args:
        route: Route string from ``_classify_route()`` — ``ROUTE_CLAUDE_CODE``,
               ``ROUTE_DEFAULT``, ``ROUTE_SDK``, ``ROUTE_OPENCLAW``, or any
               string (falls back to the default policy).
    """
    if route in (ROUTE_SDK, "tokenpak"):
        # Standalone pipeline consumers use this compatibility view directly.
        cache = _sdk_transforms.configured(route).cache_markers
        if cache is False:
            return {**_SDK_POLICY, "cache_control": "client_managed"}
        if cache is True:
            return {**_SDK_POLICY, "cache_control": "sdk_markers"}
        return dict(_SDK_POLICY)
    if route == ROUTE_OPENCLAW:
        return dict(_OPENCLAW_POLICY)
    return dict(ROUTE_POLICIES.get(route, _DEFAULT_POLICY))


def is_byte_preserved(route: str) -> bool:
    """Convenience: does this route require byte-level body preservation?"""
    return get_policy(route)["body"] == "byte_preserved"


def is_byte_exact_request(
    *,
    route: str,
    headers: Mapping[str, str],
    target_url: str = "",
    compilation_mode: str = "",
    should_intercept_host: bool = True,
) -> bool:
    """Return True when the outbound request body MUST remain byte-exact.

    Byte-exact preservation is keyed on route policy, credential class +
    provider (Anthropic subscription OAuth even without
    ``X-Claude-Code-Session-Id``), transparent compilation mode, and
    unintercepted passthrough targets.
    """
    if not should_intercept_host:
        return True
    if (compilation_mode or "").strip().lower() == "transparent":
        return True
    if is_byte_preserved(route):
        return True
    if _is_subscription_request(headers, target_url):
        return True
    return False


def _header_ci(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v).strip()
    return ""


def build_route_plan(
    *,
    route: str,
    provider: str,
    target_url: str,
    headers: Mapping[str, str],
    compilation_mode: str = "",
    should_intercept_host: bool = True,
    _sdk: _sdk_transforms.SdkTransforms | None = None,
    effective_connection_class: str | None = None,
) -> _RoutePlan:
    """Build the single authoritative, immutable :class:`RoutePlan` for a request."""
    # A credential that the proxy sends goes before the one of the client.
    if effective_connection_class is None:
        conn_class = _classify_connection_class(headers, target_url)
        is_sign_in = _is_subscription_request(headers, target_url)
    else:
        conn_class = effective_connection_class
        is_sign_in = conn_class == "subscription"
    billing_mode = _billing_mode_for_connection(conn_class)

    # Telemetry-only client profile attribution (never alters body semantics).
    explicit_client = _header_ci(headers, "X-TokenPak-Client")
    client_profile = explicit_client or platform_tag(route)

    reasons: list[str] = []
    if not should_intercept_host:
        reasons.append("unintercepted_passthrough")
    if (compilation_mode or "").strip().lower() == "transparent":
        reasons.append("transparent_mode")
    if is_byte_preserved(route):
        reasons.append(f"route_policy:{route}")
    if effective_connection_class in (None, "subscription") and _is_anthropic_oauth_headers(
        headers, target_url
    ):
        reasons.append("anthropic_oauth_subscription")
    elif is_sign_in:
        reasons.append("oauth_subscription")

    if reasons:
        allowed = _BYTE_EXACT_TRANSFORMS
        policy_reason = ",".join(reasons)
    else:
        sdk = _sdk if _sdk is not None else _sdk_transforms.configured(route)
        allowed = sdk.restrict(_NORMALIZED_ROUTE_TRANSFORMS)
        policy_reason = f"normalized_route:{route or ROUTE_DEFAULT}"

    # Names of configured providers can differ only in case, so they stay as they are.
    name = (provider or "").strip()
    if not name.startswith("custom-"):
        name = name.lower()

    return _RoutePlan(
        provider=name or "unknown",
        destination=_without_credentials(target_url),
        credential_class=conn_class,
        billing_mode=billing_mode,
        client_profile=client_profile,
        allowed_transforms=allowed,
        policy_reason=policy_reason,
    )


def is_auth_passthrough(route: str) -> bool:
    """Convenience: does this route pass client auth through unchanged?"""
    return get_policy(route)["auth"] == "passthrough"


def is_compaction_enabled(route: str) -> bool:
    """Deprecated compatibility helper: live HTTP compaction is disabled."""
    return False


def is_cache_client_managed(route: str) -> bool:
    """Convenience: does the client manage its own caching for this route?"""
    return get_policy(route)["cache_control"] == "client_managed"


def platform_tag(route: str) -> str:
    """Convenience: get the telemetry platform tag for this route."""
    return get_policy(route)["platform_tag"]

"""
TokenPak Proxy-Level Authentication Gate
========================================

Opt-in middleware that enforces ``Authorization: Bearer <token>`` or
``X-TokenPak-Auth: <token>`` on **non-localhost** requests when
``TOKENPAK_PROXY_AUTH_TOKEN`` is set in the environment. Localhost (``127.0.0.1`` / ``::1``) is always trusted to preserve
the long-standing single-user developer workflow.

Decision tree
-------------

================== ============================== ============= ====================
client_ip          TOKENPAK_PROXY_AUTH_TOKEN      Token sent    Decision
================== ============================== ============= ====================
localhost          (any)                           (any)         allow (mode=localhost)
non-localhost      unset                           (any)         403 (mode=forbidden)
non-localhost      set                             missing       401 (mode=missing)
non-localhost      set                             wrong         401 (mode=missing)
non-localhost      set                             correct       allow (mode=bearer)
================== ============================== ============= ====================

Setting ``TOKENPAK_PROXY_AUTH_REQUIRE_LOCALHOST`` turns the gate into a
loopback-only gate: every non-localhost request gets 403 (mode=forbidden),
even with a correct Bearer token. ``1``, ``true``, ``yes`` and ``on`` turn it
on; unset, empty, ``0``, ``false``, ``no`` and ``off`` leave it off (case and
surrounding spaces are ignored). Any other value turns it on, so a mistyped
value never opens the proxy to the network.

``X-TokenPak-Auth`` is for a client that needs ``Authorization`` for its provider, as
OpenAI clients do. One correct header is enough.

The comparison uses :func:`hmac.compare_digest` to be timing-safe.

Identity
--------

When the gate allows a request with the token, the decision exposes
``user_id_hash`` — the lower-case hex SHA-256 of the supplied token. This is
the *only* identity that downstream telemetry (``telemetry-row.user_id``) ever
sees. The raw token is never logged, persisted, or copied to outbound headers.

I5 header-allowlist
-------------------

A header that carried the *proxy* auth token must NOT be forwarded upstream.
No ``X-TokenPak-*`` header ever is (see ``proxy/headers.py``), and an
``Authorization`` with another value is the credential of the provider and stays. The upstream provider (Anthropic, OpenAI, Google, …) gets
its own credential from the request's ``x-api-key`` header or from a credential
the proxy injects server-side; the proxy auth Bearer token lives only between
the client and the proxy. :func:`strip_proxy_auth_for_upstream` enforces this
on the forwarding side.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from typing import Any, Mapping, Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PROXY_AUTH_ENV_VAR: str = "TOKENPAK_PROXY_AUTH_TOKEN"
"""Environment variable that, when set, activates the proxy-level auth gate."""

_REQUIRE_LOCALHOST_ENV_VAR: str = "TOKENPAK_PROXY_AUTH_REQUIRE_LOCALHOST"
_REQUIRE_LOCALHOST_OFF: frozenset[str] = frozenset({"", "0", "false", "no", "off"})

LOCAL_IPS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})
"""Client addresses that bypass the auth gate (single-user dev workflow)."""

_WRAPPER_HEADER = "x-tokenpak-auth"
#: Headers with a key of TokenPak itself. Nothing may store them.
_OWN_KEY_HEADERS: frozenset[str] = frozenset(
    {_WRAPPER_HEADER, "x-tokenpak-dashboard-token", "x-tokenpak-key", "x-tpk-key"}
)

_DECISION_LOCALHOST = "localhost"
_DECISION_BEARER = "bearer"
_DECISION_MISSING = "missing"
_DECISION_FORBIDDEN = "forbidden"


# ---------------------------------------------------------------------------
# Decision record
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProxyAuthDecision:
    """Outcome of the proxy auth check.

    Attributes
    ----------
    allowed : bool
        True iff the request may proceed past the gate.
    status_code : int
        HTTP status code to return when ``allowed`` is False (200 otherwise).
    error_body : bytes
        JSON body to send when ``allowed`` is False (empty otherwise).
    user_id_hash : str | None
        SHA-256 hex of the proxy auth token when the request carried it, else
        None. Downstream telemetry must use this — never the raw token.
    mode : str
        One of ``localhost``, ``bearer`` (the token in one of its two headers),
        ``missing``, ``forbidden`` — useful for structured logging.
    """

    allowed: bool
    status_code: int
    error_body: bytes
    user_id_hash: Optional[str]
    mode: str


def _err(error_type: str, message: str) -> bytes:
    return json.dumps({"error": {"type": error_type, "message": message}}).encode("utf-8")


def _is_localhost(client_ip: str) -> bool:
    if not client_ip:
        return False
    ip = client_ip.strip().lower()
    if ip in LOCAL_IPS:
        return True
    # ::ffff:127.0.0.1 — IPv4-mapped IPv6 form some servers emit
    if ip.startswith("::ffff:") and ip.split("::ffff:", 1)[1] in LOCAL_IPS:
        return True
    return False


def _require_localhost(env: Mapping[str, str]) -> bool:
    """Return True unless ``TOKENPAK_PROXY_AUTH_REQUIRE_LOCALHOST`` is off.

    Unset and the listed off values leave the gate as it was. Every other
    value, including a value that is not text, requires loopback.
    """
    raw = env.get(_REQUIRE_LOCALHOST_ENV_VAR)
    if raw is None:
        return False
    if not isinstance(raw, str):
        return True
    return raw.strip().lower() not in _REQUIRE_LOCALHOST_OFF


def _first_value(headers: object, wanted: str) -> Optional[str]:
    """Return the first value of the header *wanted* (case-insensitive) or None."""
    if headers is None:
        return None
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if isinstance(k, str) and k.lower() == wanted.lower() and isinstance(v, str):
                return v
    if hasattr(headers, "get"):
        for variant in (wanted.title(), wanted.lower(), wanted.upper()):
            v = headers.get(variant)
            if isinstance(v, str) and v:
                return v
    return None


def _sent_proxy_token(headers: object, expected: str) -> Optional[str]:
    """Return the proxy token when the request carries it in one of its two headers."""
    scheme, *rest = (_first_value(headers, "Authorization") or "").strip().split(None, 1) or [""]
    bearer = rest[0] if rest and scheme.lower() == "bearer" else ""
    for supplied in (_first_value(headers, _WRAPPER_HEADER) or "", bearer):
        supplied = supplied.strip()
        # Bytes, because ``compare_digest`` refuses text that is not ASCII.
        if supplied and hmac.compare_digest(
            supplied.encode("utf-8", "surrogatepass"), expected.encode("utf-8", "surrogatepass")
        ):
            return supplied
    return None


def _is_proxy_credential(authorization: str) -> bool:
    """Whether an ``Authorization`` on its way to a provider is the proxy token."""
    expected = os.environ.get(PROXY_AUTH_ENV_VAR, "").strip()
    value = authorization.strip()
    return bool(expected) and (
        value == expected or value.endswith((f" {expected}", f"\t{expected}"))
    )


def hash_token(token: str) -> str:
    """Return the lower-case hex SHA-256 digest of *token*.

    Used as the canonical identity for telemetry. Stable across restarts,
    one-way, and (with a high-entropy token) un-correlatable to the raw
    secret.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Core check
# ---------------------------------------------------------------------------


def check_proxy_auth(
    client_ip: str,
    headers: Any,
    env: Optional[Mapping[str, str]] = None,
) -> ProxyAuthDecision:
    """Evaluate the proxy-level auth gate for one incoming request.

    This is a pure function: no I/O, no side effects, no logging. Callers wire
    the decision into their HTTP server (see ``_ProxyHandler`` in
    ``proxy/server.py``).

    Parameters
    ----------
    client_ip : str
        Remote address of the TCP connection (``self.client_address[0]`` on
        ``BaseHTTPRequestHandler``).
    headers : Mapping
        The incoming request headers. Any object supporting ``.items()`` /
        ``.get()`` works (``http.client.HTTPMessage``, plain dict, etc.).
    env : Mapping[str, str], optional
        Override for ``os.environ`` — primarily for tests.
    """
    if env is None:
        env = os.environ

    if _is_localhost(client_ip):
        return ProxyAuthDecision(
            allowed=True,
            status_code=200,
            error_body=b"",
            user_id_hash=None,
            mode=_DECISION_LOCALHOST,
        )

    if _require_localhost(env):
        return ProxyAuthDecision(
            allowed=False,
            status_code=403,
            error_body=_err(
                "forbidden",
                "non-localhost access is disabled by TOKENPAK_PROXY_AUTH_REQUIRE_LOCALHOST",
            ),
            user_id_hash=None,
            mode=_DECISION_FORBIDDEN,
        )

    expected = env.get(PROXY_AUTH_ENV_VAR, "").strip()
    if not expected:
        return ProxyAuthDecision(
            allowed=False,
            status_code=403,
            error_body=_err(
                "forbidden",
                "non-localhost access requires TOKENPAK_PROXY_AUTH_TOKEN",
            ),
            user_id_hash=None,
            mode=_DECISION_FORBIDDEN,
        )

    supplied = _sent_proxy_token(headers, expected)
    if supplied is None:
        return ProxyAuthDecision(
            allowed=False,
            status_code=401,
            error_body=_err("unauthorized", "invalid or missing proxy auth token"),
            user_id_hash=None,
            mode=_DECISION_MISSING,
        )

    return ProxyAuthDecision(
        allowed=True,
        status_code=200,
        error_body=b"",
        user_id_hash=hash_token(supplied),
        mode=_DECISION_BEARER,
    )


# ---------------------------------------------------------------------------
# I5 — strip the proxy auth Bearer from upstream-bound headers
# ---------------------------------------------------------------------------


def strip_proxy_auth_for_upstream(
    fwd_headers: dict[str, str],
    client_authorization: Optional[str],
) -> dict[str, str]:
    """Remove the proxy auth Bearer token from headers about to leave the proxy.

    This protects against the I5 invariant — the Bearer token authenticating
    the *client to the proxy* must never leak to the upstream provider.

    Parameters
    ----------
    fwd_headers : dict
        Mutable headers dict that will be sent upstream. Modified in place.
    client_authorization : str | None
        The Authorization header value as it arrived from the client. When the
        proxy auth gate accepted the request via the Bearer path, this is the
        same value the gate matched against ``TOKENPAK_PROXY_AUTH_TOKEN``.

    Returns
    -------
    dict
        ``fwd_headers`` (same instance, returned for call-site convenience).

    Notes
    -----
    Only the *client-supplied* Authorization is stripped. Subsequent injection
    paths (``creds_router``, codex OAuth) may set their own ``Authorization``
    header; those are upstream credentials and remain.
    """
    if not client_authorization:
        return fwd_headers
    # The name can have any case. The gate does not count space around the value,
    # and the forwarded value may have lost it.
    for name in tuple(fwd_headers):
        if name.lower() == "authorization" and (
            fwd_headers[name].strip() == client_authorization.strip()
        ):
            del fwd_headers[name]
    return fwd_headers

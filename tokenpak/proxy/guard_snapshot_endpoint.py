# SPDX-License-Identifier: Apache-2.0
"""Authenticated observations from the proxy that owns pending spend.

This is a diagnostic input to future live guard resolution, not permission
to recommend or spend. Existing process-local accounting has incomplete
coverage; every response preserves that ineligibility explicitly.
"""

from __future__ import annotations

__all__ = ("handle_post",)

import hashlib
import hmac
import json
import math
import os
from collections.abc import Iterator
from dataclasses import asdict
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from .tokenpak_guard.policy import SpendGuardConfig

_MAX_BODY = 4096
_ROLLING_FIELDS = (
    "rolling_caps_enabled",
    "rolling_caps_window_seconds",
    "rolling_caps_per_agent_max_cost_usd",
    "rolling_caps_per_agent_max_tokens_total",
    "rolling_caps_per_agent_max_cache_read_tokens",
    "rolling_caps_per_fleet_max_cost_usd",
    "rolling_caps_per_fleet_max_tokens_total",
    "rolling_caps_per_fleet_max_cache_read_tokens",
)


def _limits_from_start() -> Iterator[tuple[str, Any]]:
    """The rolling limits, their window and their database from the start of the proxy.

    Only values that work: the file can be repaired since then.
    """
    from tokenpak.core import config_loader

    start = config_loader.guard_settings(config_loader.load_config())
    for name in (*_ROLLING_FIELDS[1:], "audit_db_path"):
        value: Any = start.get(name)
        if name == "audit_db_path":
            if isinstance(value, str) and value:
                yield name, value
        elif (number := config_loader.limit_number(name, value)) is not None and number > 0:
            # A window that is shorter than the built-in one makes a limit weaker.
            if name != "rolling_caps_window_seconds" or number >= 3600:
                yield name, value


def _raw_config() -> dict[str, Any]:
    """Read the selected configuration without its cache.

    A rolling limit from the start of the proxy stays until the file sets
    another value: an empty file or a removed line switches no limit off.
    """
    from tokenpak.core import config_loader

    path = config_loader.config_read_path()
    if os.environ.get("TOKENPAK_CONFIG", "").strip() and not path.exists():
        raise FileNotFoundError(f"TOKENPAK_CONFIG names a missing file: {path}")
    start = {"spend_guard": dict(_limits_from_start())}
    current = config_loader.read_current()
    # A fixed limit that the file has now replaces the one from the start, but not when it
    # is no valid number.
    now = config_loader.guard_settings(current)
    before = config_loader.guard_settings(config_loader.load_config())
    for name in config_loader.FIXED_LIMITS:
        damaged = now.get(name) is not None and config_loader.limit_number(name, now[name]) is None
        if damaged and config_loader.limit_number(name, before.get(name)) is not None:
            start["spend_guard"][name] = before[name]
    return config_loader.with_guard_settings(current, start)


def _effective_config() -> SpendGuardConfig:
    """Use the effective policy parser without config migration or writes."""
    from tokenpak.proxy.tokenpak_guard.policy import load_config

    return load_config(raw_config=_raw_config())


def _effective_policy(config=None) -> tuple[dict[str, Any], str]:
    resolved = asdict(config if config is not None else _effective_config())
    # Which values the user wrote is no part of the policy: the proxy and a command can
    # have the same limits from different places.
    del resolved["explicit_limits"]
    # A fixed limit that somebody set also counts for models with a window.
    for name in ("user_block_tokens", "user_hard_block_tokens"):
        if resolved[name] is None:
            del resolved[name]
    if not resolved["fixed_limit_unreadable"]:
        del resolved["fixed_limit_unreadable"]
    digest = hashlib.sha256(
        json.dumps(resolved, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    policy = {name: resolved[name] for name in ("enabled", *_ROLLING_FIELDS)}
    for name, value in policy.items():
        if name.endswith("enabled"):
            if type(value) is not bool:
                raise ValueError("invalid policy switch")
        elif type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("invalid rolling policy value")
    return policy, digest


def _send(handler: Any, status: int, body: dict[str, Any]) -> None:
    raw = json.dumps(body, allow_nan=False, separators=(",", ":")).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(raw)


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def handle_post(
    handler: Any, *, include_workload: bool = False, include_tokens: bool = False
) -> None:
    """Serve only an explicit session, with a configured existing app key.

    Localhost alone is not proof of same-user access. This route requires
    the existing app key even when the general proxy permits loopback.
    """
    handler.close_connection = True
    key = os.environ.get("TOKENPAK_PROXY_KEY", "").strip()
    if not key:
        _send(handler, 503, {"error": "snapshot_auth_unconfigured"})
        return
    supplied = handler.headers.get("X-TPK-Key", "")
    if handler.client_address[0] not in ("127.0.0.1", "::1") or not hmac.compare_digest(
        supplied.encode(), key.encode()
    ):
        _send(handler, 401, {"error": "unauthorized"})
        return
    # No browser-origin access, including on deployments allowing app CORS.
    if handler.headers.get("Origin") is not None:
        _send(handler, 403, {"error": "browser_origin_forbidden"})
        return
    try:
        if urlsplit(handler.path).query:
            raise ValueError("query parameters forbidden")
        lengths = handler.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or handler.headers.get("Transfer-Encoding"):
            raise ValueError("one Content-Length required")
        length = int(lengths[0])
        if not 0 < length <= _MAX_BODY:
            _send(handler, 413, {"error": "snapshot_body_size"})
            return
        if handler.headers.get_content_type() != "application/json":
            raise ValueError("JSON content type required")
        handler.connection.settimeout(2.0)
        raw = handler.rfile.read(length)
        if len(raw) != length:
            raise ValueError("incomplete body")
        payload = json.loads(raw, object_pairs_hook=_object)
        if not isinstance(payload, dict) or set(payload) != {"session_id"}:
            raise ValueError("exact session input required")
        session_id = payload["session_id"]
        if (
            not isinstance(session_id, str)
            or not session_id
            or len(session_id) > 512
            or session_id.strip() != session_id
            or any(ord(c) < 32 for c in session_id)
        ):
            raise ValueError("invalid explicit session")
        from tokenpak.proxy.request_pipeline import _resolve_session_id

        header_session = _resolve_session_id(handler.headers, "")
        if header_session and header_session != session_id:
            raise ValueError("conflicting session identity")
        stable_headers = {
            "x-claude-code-session-id",
            "x-tokenpak-session",
            "session-id",
        }
        if not handler.headers.get("session-id"):  # With it, this is an agent of the session.
            stable_headers.add("thread-id")
        if any(
            name.lower() in stable_headers and value != session_id
            for name, value in handler.headers.items()
        ):
            raise ValueError("contradictory stable session headers")
    except (ValueError, TypeError, UnicodeError, OSError, RecursionError):
        _send(handler, 400, {"error": "invalid_snapshot_input"})
        return

    owner = getattr(handler.server, "proxy_server", None)
    monitor = getattr(owner, "monitor", None)
    owner_id = getattr(owner, "_guard_snapshot_owner_id", None)
    if monitor is None or not owner_id:
        _send(handler, 503, {"error": "snapshot_owner_unavailable"})
        return
    try:
        from tokenpak.proxy.tokenpak_guard.rolling_caps import _capture_rolling_snapshot

        config = _effective_config()
        from tokenpak.proxy.tokenpak_guard.serving_basis import check_environment, check_policy

        intent = getattr(owner, "_guard_serving_basis", None)
        check_environment(intent)
        check_policy(config, intent)
        policy, policy_hash = _effective_policy(config)
        durable = config.enabled and config.reservations_enabled
        if include_tokens:
            if not durable or config.accounting_basis != "provider_tokens":
                _send(handler, 503, {"error": "token_accounting_unavailable"})
                return
            from tokenpak.proxy.tokenpak_guard.reservation import ReservationStore

            components = ReservationStore(
                config.audit_db_path, monitor.db_path, accounting_basis="provider_tokens"
            ).token_snapshot(
                session_id, policy["rolling_caps_window_seconds"], owner_instance_id=owner_id
            )
            _send(
                handler,
                200,
                {
                    "schema_version": "native-token-snapshot/1",
                    "session_id": session_id,
                    "owner_instance_id": owner_id,
                    "effective_policy_sha256": policy_hash,
                    **components,
                },
            )
            return
        if include_workload and not durable:
            _send(handler, 503, {"error": "workload_accounting_unavailable"})
            return
        if durable:
            from tokenpak.proxy.tokenpak_guard.reservation import ReservationStore

            components = ReservationStore(
                config.audit_db_path, monitor.db_path, accounting_basis=config.accounting_basis
            ).snapshot(
                session_id, policy["rolling_caps_window_seconds"], include_workload=include_workload
            )
        else:
            components = _capture_rolling_snapshot(
                session_id,
                policy["rolling_caps_window_seconds"],
                monitor_db_path=str(monitor.db_path),
            )
    except Exception:
        # Do not expose config paths, input text, credentials or raw errors.
        _send(handler, 503, {"error": "snapshot_resolution_unavailable"})
        return
    _send(
        handler,
        200,
        {
            "schema_version": (
                "native-workload-snapshot/1"
                if include_workload
                else "native-guard-snapshot/2"
                if durable
                else "native-guard-snapshot/1"
            ),
            "session_id": session_id,
            "owner_instance_id": owner_id,
            "scope": "configured_monitor_domain" if durable else "serving_proxy_process",
            "produced_at": datetime.now(timezone.utc).isoformat(),
            "rolling_policy": policy,
            "effective_policy_sha256": policy_hash,
            **components,
        },
    )

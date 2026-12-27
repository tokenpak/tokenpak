# SPDX-License-Identifier: Apache-2.0
"""Authoritative immutable ``RoutePlan`` and execution-receipt contracts.

Every routed proxy request resolves once into a frozen :class:`RoutePlan` that
governs validation, credential handling, permitted transforms, final outbound
DLP, forwarding, and telemetry.

Design invariants:
- ``body_policy`` is strictly derived from ``allowed_transforms``:
  ``"normalized"`` when ``allowed_transforms`` is non-empty, else ``"byte_exact"``.
- ``allowed_transforms`` governs proxy-initiated outbound transforms (schema
  normalization, cache markers, capsules, vault injection, DLP redaction).
  Explicit user-authored ``[TPK: ...]`` control directives (including legacy
  aliases) are part of the user control plane rather than a proxy-initiated
  transform; when stripped before upstream send, receipts record
  ``directive_stripped=True``.
- Every member of :class:`Transform` corresponds to a live, tested executor in
  the proxy — zero dead settings or speculative transforms.
- :class:`RouteExecutionReceipt` and :func:`write_session_cache_snapshot` record
  observed provider cache windows (``ephemeral_1h_input_tokens`` vs
  ``ephemeral_5m_input_tokens``) and credential connection class
  (``subscription`` / ``api`` / ``unknown``) in a strictly read-only manner:
  they NEVER mutate requests or responses and NEVER store credential values.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import stat
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Mapping, Optional

from tokenpak.core.atomic_config_io import (
    SymlinkPolicy,
    atomic_write_text,
    locked,
)

ConnectionClass = Literal["subscription", "api", "unknown"]
BillingMode = Literal["subscription", "api_metered", "unknown"]
BodyPolicy = Literal["byte_exact", "normalized"]
CacheWindow = Literal["1h", "5m", "mixed", "none", "unknown"]

_VALID_CONNECTION_CLASSES: frozenset[str] = frozenset({"subscription", "api", "unknown"})
_VALID_BILLING_MODES: frozenset[str] = frozenset({"subscription", "api_metered", "unknown"})
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SESSION_DIR_ENV = "TOKENPAK_COMPANION_SESSION_DIR"

_MAX_VALID_TTL_SECONDS = 86400 * 7
_SNAPSHOT_LOCK_TIMEOUT_SECONDS = 1.5


def _safe_valid_ttl(value: object) -> int | None:
    """Return a bounded positive integer TTL in seconds, or None if invalid/overflowing."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value <= 0 or value > _MAX_VALID_TTL_SECONDS:
        return None
    return value


#: Cache-window to TTL seconds mapping (matches ``session_forecast._CACHE_TTL_SECONDS``).
CACHE_WINDOW_TTL_SECONDS: dict[str, int] = {
    "5m": 300,
    "1h": 3600,
    "mixed": 300,
}


class Transform(str, Enum):
    """Permitted outbound request transforms backed by live tested executors."""

    TPK_DIRECTIVE_STRIP = "tpk_directive_strip"
    TOOL_SCHEMA_NORMALIZE = "tool_schema_normalize"
    CACHE_MARKERS = "cache_markers"
    CAPSULE = "capsule"
    VAULT_INJECT = "vault_inject"
    DLP_REDACT = "dlp_redact"


#: Explicit allowlist of transforms permitted on normalized (non-byte-exact)
#: routes. Enumerated explicitly rather than derived from ``frozenset(Transform)``
#: so future :class:`Transform` members default to denied unless explicitly
#: granted by a reviewed route policy decision.
NORMALIZED_ROUTE_TRANSFORMS: frozenset[Transform] = frozenset(
    {
        Transform.TPK_DIRECTIVE_STRIP,
        Transform.TOOL_SCHEMA_NORMALIZE,
        Transform.CACHE_MARKERS,
        Transform.CAPSULE,
        Transform.VAULT_INJECT,
        Transform.DLP_REDACT,
    }
)

#: Byte-exact routes permit ZERO proxy-initiated body transforms.
#: Explicit user-authored ``[TPK:]`` control directives are still stripped by
#: TokenPakGuard / reroute so control headers never reach upstream, and are
#: recorded via ``RouteExecutionReceipt.directive_stripped=True``.
BYTE_EXACT_TRANSFORMS: frozenset[Transform] = frozenset()


def billing_mode_for_connection(connection_class: str) -> BillingMode:
    """Map a credential connection class to a billing mode."""
    norm = (connection_class or "").strip().lower()
    if norm == "subscription":
        return "subscription"
    if norm == "api":
        return "api_metered"
    return "unknown"


@dataclass(frozen=True)
class RoutePlan:
    """Immutable per-request routing and transform contract."""

    provider: str
    destination: str
    credential_class: ConnectionClass
    billing_mode: BillingMode
    client_profile: str
    allowed_transforms: frozenset[Transform] = field(default_factory=frozenset)
    policy_reason: str = ""

    def __post_init__(self) -> None:
        if self.credential_class not in _VALID_CONNECTION_CLASSES:
            raise ValueError(
                f"Invalid credential_class {self.credential_class!r}; "
                f"expected one of {sorted(_VALID_CONNECTION_CLASSES)}"
            )
        if self.billing_mode not in _VALID_BILLING_MODES:
            raise ValueError(
                f"Invalid billing_mode {self.billing_mode!r}; "
                f"expected one of {sorted(_VALID_BILLING_MODES)}"
            )
        normalized_transforms: set[Transform] = set()
        for item in self.allowed_transforms:
            if isinstance(item, Transform):
                normalized_transforms.add(item)
            elif isinstance(item, str):
                normalized_transforms.add(Transform(item))
            else:
                raise TypeError(
                    f"allowed_transforms members must be Transform instances, got {type(item).__name__}"
                )
        object.__setattr__(self, "allowed_transforms", frozenset(normalized_transforms))

    @property
    def body_policy(self) -> BodyPolicy:
        """Derived body policy: ``normalized`` iff any transform is permitted."""
        return "normalized" if self.allowed_transforms else "byte_exact"

    @property
    def is_byte_exact(self) -> bool:
        """True when no outbound body transform is permitted."""
        return not self.allowed_transforms

    def permits(self, transform: Transform) -> bool:
        """Return True iff *transform* is explicitly permitted by this plan."""
        return transform in self.allowed_transforms

    def to_dict(self) -> dict[str, Any]:
        """Serialize plan metadata safely (contains zero credential material)."""
        return {
            "provider": self.provider,
            "destination": self.destination,
            "credential_class": self.credential_class,
            "billing_mode": self.billing_mode,
            "client_profile": self.client_profile,
            "body_policy": self.body_policy,
            "allowed_transforms": sorted(t.value for t in self.allowed_transforms),
            "policy_reason": self.policy_reason,
        }


def classify_observed_cache_window(
    *,
    ephemeral_1h_input_tokens: int = 0,
    ephemeral_5m_input_tokens: int = 0,
    total_cache_creation_tokens: int = 0,
) -> tuple[CacheWindow, Optional[int]]:
    """Derive ``(cache_window, ttl_seconds)`` purely from observed provider usage.

    Returns ``("1h", 3600)`` when only 1h writes were observed, ``("5m", 300)``
    when only 5m writes were observed, ``("mixed", 300)`` when both were
    observed, ``("unknown", None)`` when cache creation occurred without a TTL
    breakdown, and ``("none", None)`` when no cache write occurred.
    """
    t1h = max(0, int(ephemeral_1h_input_tokens or 0))
    t5m = max(0, int(ephemeral_5m_input_tokens or 0))
    total = max(0, int(total_cache_creation_tokens or 0))
    if t1h > 0 and t5m > 0:
        return "mixed", CACHE_WINDOW_TTL_SECONDS["mixed"]
    if t1h > 0:
        return "1h", CACHE_WINDOW_TTL_SECONDS["1h"]
    if t5m > 0:
        return "5m", CACHE_WINDOW_TTL_SECONDS["5m"]
    if total > 0:
        return "unknown", None
    return "none", None


@dataclass(frozen=True)
class RouteExecutionReceipt:
    """Immutable per-request execution receipt including read-only footer fields."""

    route_plan: RoutePlan
    outcome: str
    applied_transforms: tuple[Transform, ...] = ()
    skipped_transforms: tuple[tuple[Transform, str], ...] = ()
    decision_reason: str = ""
    session_id: str = ""
    connection_class: ConnectionClass = "unknown"
    cache_window: CacheWindow = "none"
    cache_creation_ephemeral_1h_input_tokens: int = 0
    cache_creation_ephemeral_5m_input_tokens: int = 0
    ttl_seconds: Optional[int] = None
    directive_stripped: bool = False

    def __post_init__(self) -> None:
        if self.connection_class not in _VALID_CONNECTION_CLASSES:
            raise ValueError(
                f"Invalid connection_class {self.connection_class!r}; "
                f"expected one of {sorted(_VALID_CONNECTION_CLASSES)}"
            )

    def applied_transform_counts(self) -> dict[str, int]:
        """Return counts of each applied transform by name (no payload content)."""
        counts: dict[str, int] = {}
        for t in self.applied_transforms:
            counts[t.value] = counts.get(t.value, 0) + 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt safely (contains zero credential values or raw payload content)."""
        return {
            "route_plan": self.route_plan.to_dict(),
            "outcome": self.outcome,
            "applied_transforms": [t.value for t in self.applied_transforms],
            "skipped_transforms": [[t.value, reason] for t, reason in self.skipped_transforms],
            "decision_reason": self.decision_reason,
            "session_id": self.session_id,
            "connection_class": self.connection_class,
            "cache_window": self.cache_window,
            "cache_creation_ephemeral_1h_input_tokens": self.cache_creation_ephemeral_1h_input_tokens,
            "cache_creation_ephemeral_5m_input_tokens": self.cache_creation_ephemeral_5m_input_tokens,
            "ttl_seconds": self.ttl_seconds,
            "directive_stripped": self.directive_stripped,
        }


def _is_link_or_reparse_point(path: Path) -> bool:
    """Return True if *path* is a symlink or NTFS mount-point junction; fail closed on lstat errors."""
    if path.is_symlink():
        return True
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    if os.name == "nt":
        junction_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
        reparse_tag = getattr(st, "st_reparse_tag", 0)
        if reparse_tag == junction_tag:
            return True
        if reparse_tag == 0 and (getattr(st, "st_file_attributes", 0) & 0x0400):
            return True
    return False


def _snapshot_lock_dir(target: Path) -> Path:
    """Return the launch-local lock directory ``<run_dir>/.status-locks`` without scanning home dirs."""
    status_dir = target.parent
    run_dir = status_dir.parent
    if _is_link_or_reparse_point(status_dir):
        raise OSError(f"Refusing symlinked status directory: {status_dir}")
    if _is_link_or_reparse_point(run_dir):
        raise OSError(f"Refusing symlinked status parent directory: {run_dir}")
    lock_dir = run_dir / ".status-locks"
    if _is_link_or_reparse_point(lock_dir):
        raise OSError(f"Refusing symlinked snapshot lock directory: {lock_dir}")
    lock_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(lock_dir, 0o700)
        except OSError:
            pass
    return lock_dir


def resolve_status_snapshot_dir(
    session_dir: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the session directory containing ``status/<session>.json``."""
    if session_dir is not None:
        return session_dir
    env = os.environ if environ is None else environ
    scoped = (env.get(_SESSION_DIR_ENV) or "").strip()
    if scoped:
        return Path(scoped)
    from tokenpak import _paths

    return _paths.companion_run_dir()


def write_session_cache_snapshot(
    *,
    session_id: str,
    connection_class: ConnectionClass,
    ephemeral_1h_input_tokens: int = 0,
    ephemeral_5m_input_tokens: int = 0,
    total_cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
    provider: str = "unknown",
    session_dir: Path | None = None,
    now_epoch: float | None = None,
    response_ok: bool = True,
) -> Optional[Path]:
    """Merge read-only per-session cache-window and connection truth into ``status/<session>.json``.

    Performs a locked read-merge-write so keys owned by ``status/worker.py``
    (``schema_version``, ``session_cost``, ``routing_mode``, guard/advisory
    fields under ``session_economics``) are NEVER removed or overwritten.

    Preserves the last observed valid ``ttl_seconds`` / ``cache_window`` across
    subsequent cache-read-only turns where no new cache creation occurred, and
    never advances cache activity timestamps on non-2xx error responses.

    Strictly read-only with respect to provider traffic: never mutates requests
    or responses, and never writes any credential value.
    """
    if not response_ok:
        return None
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        return None
    if connection_class not in _VALID_CONNECTION_CLASSES:
        connection_class = "unknown"

    now = time.time() if now_epoch is None else float(now_epoch)
    t1h = max(0, int(ephemeral_1h_input_tokens or 0))
    t5m = max(0, int(ephemeral_5m_input_tokens or 0))
    t_create = max(0, int(total_cache_creation_tokens or 0))
    t_read = max(0, int(cache_read_tokens or 0))
    cache_window, ttl_seconds = classify_observed_cache_window(
        ephemeral_1h_input_tokens=t1h,
        ephemeral_5m_input_tokens=t5m,
        total_cache_creation_tokens=t_create,
    )
    has_cache_activity = (t1h > 0) or (t5m > 0) or (t_create > 0) or (t_read > 0)

    as_of_iso = (
        datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )

    base_dir = resolve_status_snapshot_dir(session_dir)
    target = base_dir / "status" / f"{session_id}.json"
    if _is_link_or_reparse_point(target.parent):
        raise OSError(f"Refusing symlinked status directory: {target.parent}")
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(target.parent, 0o700)
        except OSError:
            pass
    lock_state_dir = _snapshot_lock_dir(target)

    with locked(
        target,
        timeout=_SNAPSHOT_LOCK_TIMEOUT_SECONDS,
        state_dir=lock_state_dir,
        symlink_policy=SymlinkPolicy.REFUSE,
    ):
        existing: dict[str, Any] = {}
        if target.is_file():
            try:
                parsed = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    existing = parsed
            except (OSError, ValueError):
                existing = {}

        # Preserve prior valid observed TTL/cache_window ONLY across
        # cache-read-only / no-creation turns (cache_window == "none").
        # When a NEW cache creation occurred without a 1h/5m TTL breakdown
        # (cache_window == "unknown"), clear any stale prior TTL so an old
        # observation is never presented as current.
        prev_ttl = _safe_valid_ttl(existing.get("ttl_seconds"))
        prev_window = existing.get("cache_window")
        if cache_window == "none":
            effective_ttl = prev_ttl
            effective_window: str = (
                str(prev_window)
                if isinstance(prev_window, str) and prev_window != "none"
                else "none"
            )
        elif cache_window == "unknown":
            effective_ttl = None
            effective_window = "unknown"
        else:
            effective_ttl = _safe_valid_ttl(ttl_seconds)
            effective_window = cache_window

        has_worker_snapshot = "generated_at" in existing or "schema_version" in existing

        merged = dict(existing)
        merged["session_id"] = session_id
        merged["provider"] = provider or merged.get("provider") or "unknown"
        merged["connection"] = connection_class
        merged["connection_class"] = connection_class
        merged["cache_window"] = effective_window
        merged["ttl_seconds"] = effective_ttl
        merged["cache_creation_ephemeral_1h_input_tokens"] = t1h
        merged["cache_creation_ephemeral_5m_input_tokens"] = t5m

        econ_existing = merged.get("session_economics")
        econ: dict[str, Any] = dict(econ_existing) if isinstance(econ_existing, dict) else {}
        state_existing = econ.get("state")
        state_block: dict[str, Any] = (
            dict(state_existing) if isinstance(state_existing, dict) else {}
        )

        if effective_ttl is not None:
            state_block["cache_ttl_seconds"] = {
                "state": "observed",
                "value": effective_ttl,
                "source": "proxy.route_plan",
                "unit": "seconds",
            }
        elif cache_window == "unknown":
            state_block["cache_ttl_seconds"] = {
                "state": "no_data",
                "value": None,
                "reason": "cache_window_unknown",
                "unit": "seconds",
            }

        if has_cache_activity:
            merged["cache_observed_at"] = round(now, 3)
            merged["updated_at"] = round(now, 3)
            state_block["idle_seconds"] = {
                "state": "observed",
                "value": 0.0,
                "source": "proxy.route_plan",
                "unit": "seconds",
            }
            state_block["cache_state"] = "warm"
            if not has_worker_snapshot:
                ttl_horizon = float(effective_ttl) if effective_ttl is not None else 300.0
                merged["expires_at"] = round(now + max(ttl_horizon, 300.0), 3)
                econ["as_of"] = as_of_iso
            else:
                econ.setdefault("as_of", as_of_iso)
        elif "updated_at" not in merged:
            # First snapshot for a session without cache activity yet: record
            # connection metadata without manufacturing cache idle activity.
            merged["updated_at"] = round(now, 3)
            if not has_worker_snapshot and "expires_at" not in merged:
                merged["expires_at"] = round(now + 300.0, 3)
            econ.setdefault("as_of", as_of_iso)

        econ["state"] = state_block
        merged["session_economics"] = econ

        atomic_write_text(
            target,
            json.dumps(merged, separators=(",", ":"), sort_keys=True),
            mode=0o600,
            symlink_policy=SymlinkPolicy.REFUSE,
        )
    return target


__all__ = [
    "BYTE_EXACT_TRANSFORMS",
    "BillingMode",
    "BodyPolicy",
    "CACHE_WINDOW_TTL_SECONDS",
    "CacheWindow",
    "ConnectionClass",
    "NORMALIZED_ROUTE_TRANSFORMS",
    "RouteExecutionReceipt",
    "RoutePlan",
    "Transform",
    "billing_mode_for_connection",
    "classify_observed_cache_window",
    "resolve_status_snapshot_dir",
    "write_session_cache_snapshot",
]

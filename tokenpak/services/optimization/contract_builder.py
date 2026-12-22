# SPDX-License-Identifier: Apache-2.0
"""Build a per-request ``OptimizationContract``.

Provides both the legacy proxy-local ``_LocalOptimizationContract`` shape
returned by :func:`build_contract` and direct convergence onto the canonical
``tokenpak.protocol.optimization_contract.OptimizationContract`` via
:func:`build_protocol_contract` and
:meth:`_LocalOptimizationContract.to_protocol_contract`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Optional

from tokenpak.protocol.cache_contract import CachePolicy
from tokenpak.protocol.capabilities import TPK_CACHE_PROXY_MANAGED
from tokenpak.protocol.compression_contract import CompressionPolicy
from tokenpak.protocol.fidelity_contract import FidelityPolicy, default_policy_for_route
from tokenpak.protocol.optimization_contract import OptimizationContract
from tokenpak.protocol.route_contract import OptimizationRouteClass
from tokenpak.protocol.telemetry_contract import TelemetryPolicy

_FIDELITY_ALIASES: Dict[str, FidelityPolicy] = {
    "lossless": FidelityPolicy.LOSSLESS_REQUIRED,
    "lossless_required": FidelityPolicy.LOSSLESS_REQUIRED,
    "byte_exact": FidelityPolicy.NO_OPTIMIZE,
    "byte_preserved": FidelityPolicy.NO_OPTIMIZE,
    "no_optimize": FidelityPolicy.NO_OPTIMIZE,
    "semantic": FidelityPolicy.SEMANTIC_SAFE,
    "semantic_safe": FidelityPolicy.SEMANTIC_SAFE,
    "aggressive": FidelityPolicy.AGGRESSIVE_OK,
    "aggressive_ok": FidelityPolicy.AGGRESSIVE_OK,
    "cache_response_safe": FidelityPolicy.CACHE_RESPONSE_SAFE,
}


def _map_route_class(route: Optional[str]) -> OptimizationRouteClass:
    if not route:
        return OptimizationRouteClass.UNKNOWN
    normalized = route.strip().lower().replace("-", "_")
    try:
        return OptimizationRouteClass(normalized)
    except ValueError:
        return OptimizationRouteClass.UNKNOWN


def _map_fidelity_policy(
    fidelity: Optional[str],
    route_enum: OptimizationRouteClass,
    policy: Optional[Dict[str, Any]] = None,
) -> FidelityPolicy:
    if policy:
        body_mode = str(policy.get("body", "")).strip().lower()
        if body_mode in {"byte_preserved", "byte_exact"}:
            return FidelityPolicy.NO_OPTIMIZE
    normalized = (fidelity or "").strip().lower().replace("-", "_")
    if not normalized or normalized == "default":
        return default_policy_for_route(route_enum)
    if normalized in _FIDELITY_ALIASES:
        return _FIDELITY_ALIASES[normalized]
    try:
        return FidelityPolicy(normalized)
    except ValueError:
        return default_policy_for_route(route_enum)


@dataclass(frozen=True)
class _LocalOptimizationContract:
    """Compatibility wrapper backed by canonical ``tokenpak.protocol`` enums.

    Preserves the lightweight ``.has(...)`` and attribute surface expected by
    existing callers while converting cleanly to a canonical
    :class:`tokenpak.protocol.optimization_contract.OptimizationContract`.
    """

    capabilities: FrozenSet[str] = field(default_factory=frozenset)
    route_class: str = ""
    platform: str = ""
    fidelity: str = "default"
    extras: Dict[str, Any] = field(default_factory=dict)

    def has(self, capability: str) -> bool:
        return capability in self.capabilities

    def to_protocol_contract(
        self,
        *,
        request_id: str = "",
        adapter_format: str = "unknown",
        model: str = "unknown",
        safety_flags: Optional[List[str]] = None,
    ) -> OptimizationContract:
        """Convert to a canonical ``tokenpak.protocol.optimization_contract.OptimizationContract``."""
        policy = self.extras.get("policy") if isinstance(self.extras.get("policy"), dict) else None
        route_enum = _map_route_class(self.route_class)
        fidelity_enum = _map_fidelity_policy(self.fidelity, route_enum, policy)
        cache_enabled = TPK_CACHE_PROXY_MANAGED in self.capabilities
        cache_policy = CachePolicy(enabled=cache_enabled)
        compression_policy = CompressionPolicy(enabled=fidelity_enum.allows_compression)
        return OptimizationContract(
            request_id=request_id,
            adapter_format=adapter_format,
            model=model,
            capabilities=set(self.capabilities),
            route_class=route_enum,
            fidelity_policy=fidelity_enum,
            cache_policy=cache_policy,
            compression_policy=compression_policy,
            telemetry_policy=TelemetryPolicy(),
            platform=self.platform or None,
            safety_flags=list(safety_flags or ()),
        )


def _adapter_capabilities(adapter: Any) -> FrozenSet[str]:
    """Read ``capabilities`` off the format adapter, if it declares any."""
    raw = getattr(adapter, "capabilities", None)
    if raw is None:
        return frozenset()
    try:
        return frozenset(str(c) for c in raw)
    except TypeError:
        return frozenset()


def build_contract(
    *,
    adapter: Any = None,
    platform: Optional[str] = None,
    route: Optional[str] = None,
    policy: Optional[Dict[str, Any]] = None,
    fidelity: str = "default",
    extras: Optional[Dict[str, Any]] = None,
) -> _LocalOptimizationContract:
    """Construct an OptimizationContract compatibility wrapper for the current request."""
    caps = _adapter_capabilities(adapter)
    route_class = route or ""
    platform_str = platform or ""
    extras_dict = dict(extras or {})
    if policy:
        extras_dict.setdefault("policy", dict(policy))

    return _LocalOptimizationContract(
        capabilities=caps,
        route_class=route_class,
        platform=platform_str,
        fidelity=fidelity,
        extras=extras_dict,
    )


def build_protocol_contract(
    *,
    request_id: str,
    adapter_format: str,
    model: str,
    adapter: Any = None,
    platform: Optional[str] = None,
    route: Optional[str] = None,
    policy: Optional[Dict[str, Any]] = None,
    fidelity: str = "default",
    safety_flags: Optional[List[str]] = None,
) -> OptimizationContract:
    """Construct a canonical ``tokenpak.protocol.optimization_contract.OptimizationContract``."""
    local = build_contract(
        adapter=adapter,
        platform=platform,
        route=route,
        policy=policy,
        fidelity=fidelity,
    )
    return local.to_protocol_contract(
        request_id=request_id,
        adapter_format=adapter_format,
        model=model,
        safety_flags=safety_flags,
    )


__all__ = ["build_contract", "build_protocol_contract", "_LocalOptimizationContract"]

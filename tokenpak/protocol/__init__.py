# SPDX-License-Identifier: Apache-2.0
"""TIP Optimization Contracts — protocol-level vocabulary for the optimization layer.

This package defines the shared types, constants, and contracts that
sit at the TIP/Protocol layer of the optimization architecture:

    TIP/Protocol layer  (this package)
         ↓
    Proxy layer         (tokenpak/proxy/optimization/)
         ↓
    Adapter layer       (tokenpak/proxy/adapters/, tokenpak/agent/adapters/)

Nothing in this package should import from proxy or adapter modules.
Downstream consumers import from here; this package imports only from
tokenpak.core (for version/header contracts) and the standard library.

Exported surface:

    capabilities        - TIP optimization capability label constants
    route_contract      - OptimizationRouteClass enum (request semantic type)
    fidelity_contract   - FidelityPolicy enum (content preservation policy)
    cache_contract      - CachePolicy dataclass + CacheMissReason constants
    compression_contract- CompressionPolicy dataclass + ProtectedSpanType
    telemetry_contract  - TelemetryPolicy dataclass + SavingsSource constants
    trace_contract      - OptimizationTrace + constituent dataclasses
    optimization_contract - OptimizationContract (top-level per-request contract)
"""

from __future__ import annotations

from tokenpak.protocol.cache_contract import CacheMissReason, CachePolicy
from tokenpak.protocol.capabilities import (
    ALL_OPTIMIZATION_CAPABILITIES,
    CONTROL_PLANE_CAPABILITIES,
    MULTIPAK_CAPABILITIES,
    PAK_RECALL_CAPABILITIES,
    TIP_CACHE_AUDIT_V1,
    TIP_CACHE_PROMPT_KEY_PRESERVED,
    TIP_CACHE_PROVIDER_AWARE,
    TIP_CACHE_PROXY_MANAGED,
    TIP_CACHE_SEMANTIC_V1,
    TIP_CACHE_TTL_ORDERING,
    TIP_CAPSULES_V1,
    TIP_COMPRESSION_V1,
    TIP_CONTEXT_COVERAGE,
    TIP_CONTEXT_HANDOFF,
    TIP_CONTEXT_PACKAGE,
    TIP_CONTEXT_POLICY,
    TIP_CONTEXT_RESUME,
    TIP_FIDELITY_POLICY_V1,
    TIP_INTENT_CLASSIFICATION_V1,
    TIP_INTENT_SUGGESTION_V1,
    TIP_PAK_CAPTURE,
    TIP_PAK_HYDRATE,
    TIP_PAK_INDEX,
    TIP_PAK_PROMOTE,
    TIP_PAK_RECALL,
    TIP_ROUTE_CLASS_V1,
    TIP_SESSION_REROUTE_V1,
    TIP_SPEND_GUARD_V1,
    TIP_TELEMETRY_ATTRIBUTION_V1,
    TIP_TOKENPAK_GUARD_V1,
    TIP_TOOL_SCHEMA_STABILITY_V1,
    TPK_CACHE_AUDIT_V1,
    TPK_CACHE_PROMPT_KEY_PRESERVED,
    TPK_CACHE_PROVIDER_AWARE,
    TPK_CACHE_PROXY_MANAGED,
    TPK_CACHE_SEMANTIC_V1,
    TPK_CACHE_TTL_ORDERING,
    TPK_CAPSULES_V1,
    TPK_COMPRESSION_V1,
    TPK_CONTEXT_COVERAGE,
    TPK_CONTEXT_HANDOFF,
    TPK_CONTEXT_PACKAGE,
    TPK_CONTEXT_POLICY,
    TPK_CONTEXT_RESUME,
    TPK_FIDELITY_POLICY_V1,
    TPK_INTENT_CLASSIFICATION_V1,
    TPK_INTENT_SUGGESTION_V1,
    TPK_PAK_CAPTURE,
    TPK_PAK_HYDRATE,
    TPK_PAK_INDEX,
    TPK_PAK_PROMOTE,
    TPK_PAK_RECALL,
    TPK_ROUTE_CLASS_V1,
    TPK_SESSION_REROUTE_V1,
    TPK_TELEMETRY_ATTRIBUTION_V1,
    TPK_TOKENPAK_GUARD_V1,
    TPK_TOOL_SCHEMA_STABILITY_V1,
)
from tokenpak.protocol.compression_contract import CompressionPolicy, ProtectedSpanType
from tokenpak.protocol.context_package import (
    AnchorBlockPosition,
    ContextLevel,
    ContextPackage,
    ContextScope,
    CoverageConfidence,
    CoverageReport,
    CoverageState,
    OrderingHints,
    PolicyDecision,
    context_level_label,
    parse_context_level,
)
from tokenpak.protocol.control_plane_contract import (
    ERR_SESSION_REROUTE_RECOMMENDED,
    ERR_SPEND_GUARD_BLOCKED,
    ERR_SPEND_GUARD_HARD_BLOCKED,
    ERR_TOKENPAK_GUARD_BLOCKED,
    ERR_TOKENPAK_GUARD_HARD_BLOCKED,
    LEGACY_TIP_VERSION_HEADER,
    PROTOCOL_VERSION,
    PROTOCOL_VERSION_HEADER,
    REROUTE_HEADER_NAMES,
    TIP_CONTROL_PLANE_VERSION,
    TIP_DIRECTIVE_KEYS,
    TPK_CONTROL_PLANE_VERSION,
    TPK_DIRECTIVE_KEYS,
    CacheInvalidationReason,
    RerouteHeaderContract,
    SessionReroutePayload,
    SpendGuardBlockPayload,
    TokenPakGuardBlockPayload,
)
from tokenpak.protocol.fidelity_contract import FidelityPolicy
from tokenpak.protocol.optimization_contract import OptimizationContract
from tokenpak.protocol.pak import (
    Pak,
    PakAnchor,
    PakAuthority,
    PakConfidence,
    PakPrivacy,
    PakPrivacyClass,
    PakRelationships,
    PakRetention,
    PakRetentionPolicy,
    PakScope,
    PakSource,
    PakSourceType,
    PakStatus,
    PakSubtype,
    all_subtypes,
    default_retention_for,
)
from tokenpak.protocol.route_contract import OptimizationRouteClass
from tokenpak.protocol.telemetry_contract import SavingsSource, TelemetryPolicy
from tokenpak.protocol.trace_contract import (
    CacheTrace,
    CompressionTrace,
    OptimizationTrace,
    Recommendation,
    SavingsAttribution,
    StageTrace,
)

__all__ = [
    # Capability constants
    "TIP_COMPRESSION_V1",
    "TIP_CACHE_PROXY_MANAGED",
    "TIP_CACHE_PROVIDER_AWARE",
    "TIP_CACHE_PROMPT_KEY_PRESERVED",
    "TIP_CACHE_TTL_ORDERING",
    "TIP_CACHE_SEMANTIC_V1",
    "TIP_ROUTE_CLASS_V1",
    "TIP_FIDELITY_POLICY_V1",
    "TIP_TELEMETRY_ATTRIBUTION_V1",
    "TIP_INTENT_CLASSIFICATION_V1",
    "TIP_INTENT_SUGGESTION_V1",
    "TIP_TOOL_SCHEMA_STABILITY_V1",
    "TIP_CAPSULES_V1",
    # Canonical TPK_* aliases:
    "TPK_COMPRESSION_V1",
    "TPK_CACHE_PROXY_MANAGED",
    "TPK_CACHE_PROVIDER_AWARE",
    "TPK_CACHE_PROMPT_KEY_PRESERVED",
    "TPK_CACHE_TTL_ORDERING",
    "TPK_CACHE_SEMANTIC_V1",
    "TPK_ROUTE_CLASS_V1",
    "TPK_FIDELITY_POLICY_V1",
    "TPK_TELEMETRY_ATTRIBUTION_V1",
    "TPK_INTENT_CLASSIFICATION_V1",
    "TPK_INTENT_SUGGESTION_V1",
    "TPK_TOOL_SCHEMA_STABILITY_V1",
    "TPK_CAPSULES_V1",
    "TPK_PAK_CAPTURE",
    "TPK_PAK_INDEX",
    "TPK_PAK_RECALL",
    "TPK_PAK_HYDRATE",
    "TPK_PAK_PROMOTE",
    "TPK_CONTEXT_PACKAGE",
    "TPK_CONTEXT_HANDOFF",
    "TPK_CONTEXT_RESUME",
    "TPK_CONTEXT_COVERAGE",
    "TPK_CONTEXT_POLICY",
    "TPK_TOKENPAK_GUARD_V1",
    "TPK_SESSION_REROUTE_V1",
    "TPK_CACHE_AUDIT_V1",
    "ALL_OPTIMIZATION_CAPABILITIES",
    # PakRecall:
    "TIP_PAK_CAPTURE",
    "TIP_PAK_INDEX",
    "TIP_PAK_RECALL",
    "TIP_PAK_HYDRATE",
    "TIP_PAK_PROMOTE",
    "TIP_CONTEXT_PACKAGE",
    "TIP_CONTEXT_HANDOFF",
    "TIP_CONTEXT_RESUME",
    "TIP_CONTEXT_COVERAGE",
    "TIP_CONTEXT_POLICY",
    "PAK_RECALL_CAPABILITIES",
    "MULTIPAK_CAPABILITIES",
    # Control Plane:
    "TIP_TOKENPAK_GUARD_V1",
    "TIP_SPEND_GUARD_V1",
    "TIP_SESSION_REROUTE_V1",
    "TIP_CACHE_AUDIT_V1",
    "CONTROL_PLANE_CAPABILITIES",
    "PROTOCOL_VERSION",
    "PROTOCOL_VERSION_HEADER",
    "LEGACY_TIP_VERSION_HEADER",
    "TPK_CONTROL_PLANE_VERSION",
    "TIP_CONTROL_PLANE_VERSION",
    "ERR_TOKENPAK_GUARD_BLOCKED",
    "ERR_TOKENPAK_GUARD_HARD_BLOCKED",
    "ERR_SPEND_GUARD_BLOCKED",
    "ERR_SPEND_GUARD_HARD_BLOCKED",
    "ERR_SESSION_REROUTE_RECOMMENDED",
    "TPK_DIRECTIVE_KEYS",
    "TIP_DIRECTIVE_KEYS",
    "REROUTE_HEADER_NAMES",
    "CacheInvalidationReason",
    "TokenPakGuardBlockPayload",
    "SpendGuardBlockPayload",
    "SessionReroutePayload",
    "RerouteHeaderContract",
    # Enums
    "OptimizationRouteClass",
    "FidelityPolicy",
    "CacheMissReason",
    "ProtectedSpanType",
    "SavingsSource",
    # PakRecall enums:
    "PakSubtype",
    "PakAuthority",
    "PakStatus",
    "PakConfidence",
    "PakRetention",
    "PakSourceType",
    "PakPrivacyClass",
    "ContextLevel",
    "CoverageState",
    "CoverageConfidence",
    "AnchorBlockPosition",
    # Dataclasses
    "CachePolicy",
    "CompressionPolicy",
    "TelemetryPolicy",
    "OptimizationContract",
    "StageTrace",
    "SavingsAttribution",
    "CacheTrace",
    "CompressionTrace",
    "Recommendation",
    "OptimizationTrace",
    # PakRecall dataclasses:
    "Pak",
    "PakAnchor",
    "PakPrivacy",
    "PakRelationships",
    "PakRetentionPolicy",
    "PakScope",
    "PakSource",
    "ContextPackage",
    "ContextScope",
    "CoverageReport",
    "OrderingHints",
    "PolicyDecision",
    # PakRecall helpers:
    "all_subtypes",
    "default_retention_for",
    "context_level_label",
    "parse_context_level",
]

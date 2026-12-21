# SPDX-License-Identifier: Apache-2.0
"""Built-in client harness adapters and default harness registry.

Architectural boundary (enforced by ``.importlinter``):

- ``tokenpak.cli``, ``tokenpak.companion``, and ``tokenpak.sdk`` may import
  ``tokenpak.harnesses`` to enumerate adapters, build per-launch plans, inspect
  client integration state, and run diagnostics without duplicating client logic.
- ``tokenpak.proxy`` may NEVER import ``tokenpak.harnesses``.
- ``tokenpak.harnesses`` may import only ``tokenpak.core`` primitives (never
  ``tokenpak.proxy``, ``tokenpak.services``, or pipeline subsystems).
"""

from __future__ import annotations

from tokenpak.core.harness import (
    HARNESS_API_VERSION,
    HARNESS_ENTRY_POINT_GROUP,
    ClientProfile,
    ContextBridgeSupport,
    DetectionResult,
    DoctorCheck,
    EditOp,
    EditOpKind,
    EditPlan,
    EditPlanRequest,
    EphemeralFile,
    HarnessAdapter,
    HarnessEntry,
    HarnessRegistry,
    HarnessSource,
    HarnessTrustStore,
    HookTrustState,
    InspectReport,
    IntegrationMode,
    LaunchPlan,
    LaunchRequest,
    MaterializedLaunch,
    NativeApproval,
    RoutingSurface,
    VerifyResult,
    apply_edit_plan,
    materialize_launch_plan,
    revert_adapter_state,
    revert_edit_plan,
    supports_harness_api,
    validate_default_flag_combination,
    validate_edit_plan,
    validate_launch_plan,
)

_DEFAULT_REGISTRY: HarnessRegistry | None = None


def get_default_registry() -> HarnessRegistry:
    """Return the lazily initialized default :class:`HarnessRegistry`."""
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        _DEFAULT_REGISTRY = HarnessRegistry()
    return _DEFAULT_REGISTRY


__all__ = [
    "ClientProfile",
    "ContextBridgeSupport",
    "DetectionResult",
    "DoctorCheck",
    "EditOp",
    "EditOpKind",
    "EditPlan",
    "EditPlanRequest",
    "EphemeralFile",
    "HARNESS_API_VERSION",
    "HARNESS_ENTRY_POINT_GROUP",
    "HarnessAdapter",
    "HarnessEntry",
    "HarnessRegistry",
    "HarnessSource",
    "HarnessTrustStore",
    "HookTrustState",
    "InspectReport",
    "IntegrationMode",
    "LaunchPlan",
    "LaunchRequest",
    "MaterializedLaunch",
    "NativeApproval",
    "RoutingSurface",
    "VerifyResult",
    "apply_edit_plan",
    "get_default_registry",
    "materialize_launch_plan",
    "revert_adapter_state",
    "revert_edit_plan",
    "supports_harness_api",
    "validate_default_flag_combination",
    "validate_edit_plan",
    "validate_launch_plan",
]

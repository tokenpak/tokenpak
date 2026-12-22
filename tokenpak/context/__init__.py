# SPDX-License-Identifier: Apache-2.0
"""TokenPak Context Toolkit: compact handoff codec, lazy ctx:// store, calibrated router, and fidelity gates."""

from __future__ import annotations

from .bridge import (
    ArtifactPayload,
    ClaimedHandoff,
    ContextBridge,
    HandoffMailbox,
    ReceiverBinding,
    canonical_workspace_path,
    resolve_receiver_binding,
    workspace_digest,
    workspace_mailbox_id,
)
from .codec import (
    DEFAULT_CODEBOOK_PATH,
    DEFAULT_DECISION_SCHEMA_PATH,
    DEFAULT_STATE_SCHEMA_PATH,
    Codebook,
    DecisionSchema,
    EnvelopeGuard,
    HandoffCodecError,
    HybridPak,
    UsageRecord,
    break_even_fanout,
    canonical_json,
    content_sha256,
    full_count_cost,
    make_ulid,
    token_efficiency_gain,
)
from .deferral_router import CalibratedRouter, PlattCalibrator, apply_causal_budget
from .fidelity import (
    ArmDecision,
    GateResult,
    distribution_overlap,
    evaluate_multi_arm,
    is_graded,
    scan_no_leak,
)
from .store import ChunkManifestEntry, ContextStore, build_cache_stable_prompt

__all__ = [
    "ArmDecision",
    "ArtifactPayload",
    "CalibratedRouter",
    "ChunkManifestEntry",
    "ClaimedHandoff",
    "Codebook",
    "ContextBridge",
    "ContextStore",
    "HandoffMailbox",
    "ReceiverBinding",
    "canonical_workspace_path",
    "resolve_receiver_binding",
    "workspace_digest",
    "workspace_mailbox_id",
    "DEFAULT_CODEBOOK_PATH",
    "DEFAULT_DECISION_SCHEMA_PATH",
    "DEFAULT_STATE_SCHEMA_PATH",
    "DecisionSchema",
    "EnvelopeGuard",
    "GateResult",
    "HandoffCodecError",
    "HybridPak",
    "PlattCalibrator",
    "UsageRecord",
    "apply_causal_budget",
    "break_even_fanout",
    "build_cache_stable_prompt",
    "canonical_json",
    "content_sha256",
    "distribution_overlap",
    "evaluate_multi_arm",
    "full_count_cost",
    "is_graded",
    "make_ulid",
    "scan_no_leak",
    "token_efficiency_gain",
]

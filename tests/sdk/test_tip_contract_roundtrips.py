# SPDX-License-Identifier: Apache-2.0
"""Round trips at the boundary between TIP, editor requests and SDK results."""

import json
from dataclasses import replace

import pytest

from tokenpak.sdk import parse_control_plane_error, parse_reroute_headers
from tokenpak.tip.cache_contract import CachePolicy
from tokenpak.tip.compression_contract import CompressionPolicy
from tokenpak.tip.context_package import ContextPackage, OrderingHints, parse_context_level
from tokenpak.tip.control_plane_contract import (
    RerouteHeaderContract,
    SessionReroutePayload,
    SpendGuardBlockPayload,
)
from tokenpak.tip.fidelity_contract import FidelityPolicy, default_policy_for_route
from tokenpak.tip.optimization_contract import OptimizationContract
from tokenpak.tip.pak import Pak
from tokenpak.tip.route_contract import OptimizationRouteClass
from tokenpak.tip.telemetry_contract import SavingsSource, TelemetryPolicy
from tokenpak.tip.trace_contract import (
    CompressionTrace,
    OptimizationTrace,
    SavingsAttribution,
    StageTrace,
)


def test_request_scoped_bypasses_keep_the_global_policy_intact():
    cache = CachePolicy()
    compression = CompressionPolicy(recipe_ids=["logs"], protected_span_types=["file_path"])
    assert cache.is_active() and not cache.with_bypass("cold").is_active()
    assert TelemetryPolicy().is_active() and not TelemetryPolicy(enabled=False).is_active()
    disabled = compression.with_bypass("critical code")
    assert not disabled.is_active()
    disabled.recipe_ids.clear()
    disabled.protected_span_types.append("command")
    assert compression.recipe_ids == ["logs"] and compression.is_active()
    assert compression.protected_span_types == ["file_path"]
    assert not CompressionPolicy().is_active()


@pytest.mark.parametrize("route", list(OptimizationRouteClass))
def test_default_fidelity_consistency(route):
    policy = default_policy_for_route(route)
    if route.is_code_task or route == OptimizationRouteClass.UNKNOWN:
        assert policy == FidelityPolicy.LOSSLESS_REQUIRED
        assert not policy.allows_compression
    assert policy.allows_response_reuse == route.allows_response_reuse_by_default
    assert policy.requires_protected_span_check
    contract = OptimizationContract(
        "r", "messages", "demo", capabilities={"x"}, route_class=route, fidelity_policy=policy
    )
    assert contract.effective_route_class_str() == route.value
    assert contract.effective_fidelity_str() == policy.value
    assert contract.has_capability("x") and not contract.has_capability("missing")
    assert contract.is_optimization_eligible()
    assert not replace(contract, safety_flags=["no_optimize"]).is_optimization_eligible()
    assert not replace(
        contract, fidelity_policy=FidelityPolicy.NO_OPTIMIZE
    ).is_optimization_eligible()


def test_measured_zero_is_distinct_from_unknown_and_savings_are_attributed():
    assert CompressionTrace(tokens_before=25, tokens_after=0).compression_ratio() == 0
    assert CompressionTrace(tokens_before=25).compression_ratio() is None
    assert CompressionTrace(tokens_before=0, tokens_after=0).compression_ratio() is None
    trace = OptimizationTrace("r", "demo")
    stage = StageTrace("prune", True, tokens_before=25, tokens_after=0)
    trace.add_stage(stage)
    assert trace.stages[0].tokens_saved() == 25
    assert StageTrace("skip", False, skip_reason="disabled").tokens_saved() is None
    for name in SavingsSource.ALL:
        trace.add_savings(SavingsAttribution(name, saved_tokens=25))
    assert trace.tokenpak_saved_tokens() == 25 * len(SavingsSource.TOKENPAK_MANAGED)
    assert trace.total_saved_tokens == trace.tokenpak_saved_tokens()
    restored = OptimizationTrace("r", "demo", savings=list(trace.savings))
    assert restored.total_saved_tokens == trace.total_saved_tokens
    external = SavingsAttribution(SavingsSource.PROVIDER_PROMPT_CACHE, saved_tokens=100)
    external.credited_to_tokenpak = True
    restored.add_savings(external)
    assert restored.total_saved_tokens == trace.total_saved_tokens
    assert StageTrace("skip", False, tokens_before=20, tokens_after=0).tokens_saved() == 0


@pytest.mark.parametrize("bad", [-1, 0.5, 2**53, "5", True, float("inf")])
def test_savings_reject_impossible_accounting(bad):
    for field in ("raw_tokens", "sent_tokens", "saved_tokens"):
        with pytest.raises(ValueError, match=field):
            SavingsAttribution(SavingsSource.TOKENPAK_COMPRESSION, **{field: bad})


@pytest.mark.parametrize("kind", ["hard_blocked", "rolling_cap_blocked"])
def test_spend_contract_agrees_on_non_retryable_responses(kind):
    error = {
        "type": "tokenpak_spend_guard_" + kind,
        "retryable": True,
        "projected_input_tokens": "20",
    }
    payload = SpendGuardBlockPayload.from_dict(error)
    assert not payload.retryable
    assert not SpendGuardBlockPayload(error_type=error["type"]).to_dict()["error"]["retryable"]
    assert payload.projected_input_tokens == 20
    assert SpendGuardBlockPayload.from_dict(payload.to_dict()) == payload
    assert parse_control_plane_error(402, payload.to_dict()).is_hard_stop


def test_reroute_payload_round_trips_proxy_evidence():
    original = {
        "type": "tokenpak_reroute_recommended",
        "savings_usd": 0.0013,
        "tokens_shed": 21,
        "reasons": ["new task"],
        "topic_drift": {"score": 0.81, "label": "pivot"},
    }
    parsed = SessionReroutePayload.from_dict({"error": original})
    wire = json.loads(json.dumps(parsed.to_dict(), allow_nan=False))
    for field, value in original.items():
        assert wire["error"][field] == value
    assert parse_control_plane_error(402, wire).topic_drift == original["topic_drift"]
    assert SessionReroutePayload.from_dict(wire) == parsed
    hdrs = RerouteHeaderContract(action="warn_reroute", savings_usd=0.0013, break_even_turns=0)
    summary = parse_reroute_headers(hdrs.to_headers())
    assert summary.savings_usd == hdrs.to_dict()["savings_usd"] and summary.break_even_turns == 0


@pytest.mark.parametrize("invalid", [True, 10**400, float("nan"), "1e999", [1], {}, ""])
def test_bad_optional_measurements_do_not_hide_the_decision(invalid):
    bad = {
        "tokens_shed": invalid,
        "savings_usd": invalid,
        "reasons": "oops",
        "break_even_turns": invalid,
    }
    reroute = SessionReroutePayload.from_dict(bad)
    assert reroute.tokens_shed == reroute.savings_usd == 0
    assert reroute.break_even_turns is None and reroute.reasons == ()
    guard = SpendGuardBlockPayload.from_dict({"retryable": "false", "projected_cost_usd": invalid})
    assert not guard.retryable and guard.projected_cost_usd is None
    json.dumps([guard.to_dict(), reroute.to_dict()], allow_nan=False)


@pytest.mark.parametrize("bad", [True, False, 2.0, [], None])
def test_context_level_requires_a_real_level_or_name(bad):
    with pytest.raises(ValueError, match="level"):
        parse_context_level(bad)


@pytest.mark.parametrize(
    "field",
    [
        "stable_first",
        "task_delta_after_stable_context",
        "output_requirements_near_end",
        "cache_sensitive_blocks",
    ],
)
def test_ordering_avoids_truthy_strings_and_split_ids(field):
    with pytest.raises(ValueError, match=field):
        OrderingHints.from_wire({field: "false"})


def test_context_rejects_split_ids_and_invalid_counts():
    original = {
        "package_id": "run",
        "recall_query": "fix tests",
        "context_level": "handoff_pak",
        "coverage": {"state": "partial"},
        "generated_at": "2026-12-01T00:00:00Z",
    }
    for parent, field, bad in [
        ("", "included_pak_ids", "pak-id"),
        ("", "hydrated_anchor_ids", [12]),
        ("coverage", "included_paks", -2),
        ("coverage", "missing_context", "file"),
        ("policy", "blocked_pak_ids", "id"),
        ("policy", "cross_project_blocked", "false"),
    ]:
        changed = json.loads(json.dumps(original))
        target = changed.setdefault(parent, {}) if parent else changed
        target[field] = bad
        with pytest.raises(ValueError, match=field):
            ContextPackage.from_dict(changed)


def test_pak_preserves_relationship_ids_and_reports_wrong_types():
    good = {
        "pak_id": "p",
        "pak_type": "decision",
        "title": "edit",
        "summary": "summary",
        "source": {
            "platform": "ide",
            "source_type": "code",
            "source_hash": "s",
            "created_at": "now",
        },
        "authority": "file_source",
        "status": "proposed",
        "confidence": "medium",
        "relationships": {"related": ["api.py"]},
    }
    pak = Pak.from_dict(good)
    assert Pak.from_dict(json.loads(json.dumps(pak.to_dict()))) == pak
    with pytest.raises(ValueError, match="related"):
        Pak.from_dict({**good, "relationships": {"related": "api.py"}})
    with pytest.raises(ValueError, match="pak_type"):
        Pak.from_dict({**good, "pak_type": 0})

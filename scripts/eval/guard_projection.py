# SPDX-License-Identifier: Apache-2.0
"""Compare projections offline with synthetic fixtures and count-only observations.

Run as a standalone process. Temporary usage-anchor entries created for each
fixture scope are cleaned up immediately after comparison so unrelated anchors
remain untouched. Reports contain counts and enumerated labels. They cannot
enable a route.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import replace
from itertools import count
from pathlib import Path
from statistics import mean


def offline(event, args):
    if event.startswith("socket.") and event != "socket.__new__":
        raise RuntimeError("Offline fixtures only")


if __name__ == "__main__":
    sys.addaudithook(offline)
    home = tempfile.TemporaryDirectory(prefix="guard-projection-")
    for key in list(os.environ):
        if key.upper().startswith("TOKENPAK_"):
            del os.environ[key]
    os.environ.update(HOME=home.name, USERPROFILE=home.name, TOKENPAK_HOME=home.name)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.eval import guard_cases as cases
from tokenpak.proxy.tokenpak_guard import estimator, policy, shadow_projection, usage_anchor

_SESSIONS = count()


def counts(route, usage):
    """Read only the fixture schemas. Cache buckets are additive on Anthropic alone."""
    if type(usage) is not dict or route not in cases.ROUTES:
        return None
    if route.provider == "anthropic":
        inputs = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        output = "output_tokens"
        cached = usage.get("cache_read_input_tokens")
    elif route.provider == "google":
        inputs, output = ("promptTokenCount",), "candidatesTokenCount"
        cached = usage.get("cachedContentTokenCount")
        if "cachedContentTokenCount" in usage and cached is None:
            return None
    else:
        field = "prompt_tokens" if route.field == "messages" else "input_tokens"
        inputs = (field,)
        output = "completion_tokens" if field == "prompt_tokens" else "output_tokens"
        cached = None
        if field + "_details" in usage:
            details = usage[field + "_details"]
            if type(details) is not dict or details.get("cached_tokens") is None:
                return None
            cached = details["cached_tokens"]
    values = [usage.get(key) for key in (*inputs, output)]
    if cached is not None:
        values.append(cached)
    if not all(type(n) is int and 0 <= n <= 10**9 for n in values):
        return None
    total = sum(usage[key] for key in inputs)
    if (
        not total
        or (cached or 0) > total
        or usage_anchor._observed_input(usage, route.provider) != total
    ):
        return None
    for key in ("total_tokens", "totalTokenCount"):
        if key in usage and (type(usage[key]) is not int or usage[key] != total + usage[output]):
            return None
    return total, cached, usage[output]


def shadow(case, prior, projection, baseline, disabled):
    """Evaluate the safety-first route-calibrated shadow candidate."""
    return shadow_projection.project_shadow(
        body=case.body,
        route=case.route.spec,
        baseline=baseline,
        projection=projection,
        previous=case.previous,
        previous_route=case.previous_route.spec if case.previous_route else None,
        prior_counts=prior,
        linked=case.linked,
        cache=case.cache,
        prefix_continuity=case.prefix_continuity,
        disabled_routes=disabled,
    )


def components(body, model, *, window=None, provider=""):
    # Deltas are on private copies for diagnostics only. Neither comparison path
    # strips encrypted items, tool schemas, or unknown-size files from the input.
    breakdown = shadow_projection.decompose_request(body, model, window=window, provider=provider)
    return dict(
        visible_and_structure=breakdown.visible_and_structure,
        opaque=breakdown.opaque,
        tools=breakdown.tools,
        tool_history=breakdown.tool_history,
        files=breakdown.files,
        raw_allowance=breakdown.raw_allowance,
    )


def compare(case, disabled=frozenset()):
    # The current estimate knows an earlier request by its session and model alone. Without
    # the earlier route, the alternative gets no counts.
    route, previous = case.route, case.previous_route or case.route
    model, window = route.model, route.window
    # A repeated case with missing usage must not find an earlier run's anchor,
    # and the temporary fixture scope is cleaned up immediately on exit.
    scope = f"projection-fixture-{next(_SESSIONS)}"
    prior = counts(case.previous_route, case.usage)
    recorded = False
    try:
        if case.previous and case.linked is True and type(case.usage) is dict:
            usage_anchor.record_completed(
                case.previous,
                previous.model,
                scope,
                case.usage,
                provider=previous.provider,
                started_at=1.0,
            )
            recorded = True
        standalone = estimator.estimate(case.body, model)
        projection = usage_anchor.project_or_none(case.body, model, scope)
    finally:
        if recorded:
            with usage_anchor._LOCK:
                usage_anchor._ANCHORS.pop((scope, previous.model), None)

    actual = estimator.estimate(case.body, model, projection=projection)
    baseline = actual.projected_input_tokens
    shadow_result = shadow(case, prior, projection, baseline, disabled)
    candidate = shadow_result.projected_input_tokens
    reason = shadow_result.reason

    def band(estimate):
        # The cases were built for hard stops that count encrypted reasoning, as in
        # 1.39. The guard leaves it out of them now; its own tests cover that.
        estimate = replace(estimate, encrypted_reasoning_tokens=0)
        decision = policy.decide(estimate, cases.DEFAULTS, model_max_context_tokens=window).decision
        return {"block": "soft", "hard_block": "hard"}.get(decision, "clear")

    # Only classify default token thresholds. This never prices the shadow,
    # consumes a grant, or submits anything for admission.
    original = band(actual)
    proposed = band(replace(actual, projected_input_tokens=candidate))
    label = case.label
    expected = (
        None
        if label is None
        else band(replace(actual, projected_input_tokens=label, unreadable_input_tokens=0))
    )
    is_observation = case.source == "codex_observation"
    fixture_anchor = projection.input_tokens if projection else None
    row = dict(
        route=route.name,
        source=case.source,
        shape=case.shape,
        body_bytes=len(case.body),
        cache=case.cache,
        prefix_continuity=case.prefix_continuity,
        prior_count=prior[0] if prior else None,
        prior_cache_read=prior[1] if prior else None,
        **components(case.body, model, window=window, provider=route.provider),
        allowance=actual.unreadable_input_tokens,
        estimated_cached=actual.current_context_tokens,
        target_cache_read=case.target_cache,
        output_label=case.target_output,
        output_budget=actual.projected_output_tokens,
        standalone=standalone.projected_input_tokens,
        # Keep observed rows distinct from fixture-derived anchor projections (DR-6).
        anchor=None if is_observation else fixture_anchor,
        baseline=baseline,
        shadow=candidate,
        prefix_opaque_anchored=shadow_result.prefix_opaque_tokens,
        new_opaque_bounded=shadow_result.new_opaque_tokens,
        suffix_est=shadow_result.suffix_est_tokens,
        suffix_upper=shadow_result.suffix_upper_tokens,
        capped_by_baseline=shadow_result.capped_by_baseline,
        baseline_error=baseline - label if label is not None else None,
        shadow_error=candidate - label if label is not None else None,
        reason=reason,
        label=label,
        expected=expected,
        baseline_band=original,
        shadow_band=proposed,
        changed=original != proposed,
        new_miss=expected == "hard" and original == "hard" and proposed != "hard",
        new_false_hard=(
            expected is not None
            and expected != "hard"
            and original != "hard"
            and proposed == "hard"
        ),
        fixed_hard_miss=expected == "hard" and original != "hard" and proposed == "hard",
    )
    if case.observation_meta is not None or is_observation:
        meta = dict(case.observation_meta or {})
        if is_observation:
            meta["fixture_anchor_projection"] = fixture_anchor
        row["observation_meta"] = meta
    return row


def fixtures():
    for route in (cases.MESSAGES, cases.CHAT, cases.GENERATE, cases.CODEX):
        body = (cases.FIXTURES / (route.name + "_request.json")).read_bytes()
        answer = json.loads((cases.FIXTURES / (route.name + "_response.json")).read_bytes())
        observed = counts(route, answer.get("usage", answer.get("usageMetadata")))
        if (
            not observed
            or json.loads(body)["model"] != route.model
            or answer.get("model", route.model) != route.model
        ):
            raise ValueError(f"Inconsistent paired fixture for {route.name}")
        yield cases.Case(
            route,
            "public_fixture",
            "cold",
            body,
            label=observed[0],
            target_cache=observed[1],
            target_output=observed[2],
        )
    yield from cases.loopback()
    yield from cases.documents()
    for route in cases.ROUTES:
        if route != cases.DOCUMENTS:
            yield from cases.controls(route)
            yield from cases.boundaries(route)
            yield from cases.adversarial_boundaries(route)
    yield from cases.opaque_boundaries()
    yield from cases.opaque_controls()
    yield from cases.codex_observations()


def codex_observation_sensitivity(disabled=frozenset()):
    """Report count-only Codex observations plus disclosed counterfactual illustrations.

    Unavailable usage fields (``prior_cache_read``, ``prior_output_tokens``) and
    unobserved held-request fields (``actual_held_input``,
    ``opaque_prefix_unchanged``, ``true_threshold_crossing``) stay explicitly
    ``"unknown"``. Synthetic cache/output/suffix assumptions are confined
    strictly to ``disclosed_counterfactual_illustrations``.
    """
    entries = []
    for obs in cases.CODEX_OBSERVATIONS:
        prev_full, body_full = cases.build_codex_observation_bodies(obs, new_opaque_fraction=0.0)
        observed_usage = (
            {"input_tokens": obs.previous_request_input}
            if obs.proxy_had_prior_anchor is True
            else None
        )
        observed_case = cases.Case(
            cases.CODEX,
            "codex_observation",
            f"obs_{obs.observation}",
            body_full,
            previous=prev_full,
            usage=observed_usage,
            cache="unknown",
            linked=obs.proxy_had_prior_anchor is True,
            label=None,
            prefix_continuity="unknown",
            observation_meta={"observation": obs.observation},
        )
        observed_row = compare(observed_case, disabled)

        scenarios = {}
        for scenario_name, new_frac in (
            ("if_prefix_verified_100pct_unchanged", 0.0),
            ("if_prefix_verified_90pct_unchanged_10pct_new_opaque", 0.10),
            ("if_100pct_opaque_new", 1.0),
        ):
            prev_s, body_s = cases.build_codex_observation_bodies(obs, new_opaque_fraction=new_frac)
            sim_usage = cases.CODEX.usage(obs.previous_request_input)
            sim_case = cases.Case(
                cases.CODEX,
                "codex_observation_counterfactual",
                f"obs_{obs.observation}_{scenario_name}",
                body_s,
                previous=prev_s,
                usage=sim_usage,
                cache="warm",
                linked=True,
                label=None,
                previous_route=cases.CODEX,  # Also an assumption: the same session.
                prefix_continuity="verified",
            )
            sim_row = compare(sim_case, disabled)
            last_turn = json.loads(body_s)["input"][-1]
            content = last_turn.get("content", "")
            suffix_text_bytes = len(content.encode("utf-8")) if isinstance(content, str) else 0
            cached_tokens = sim_usage["input_tokens_details"]["cached_tokens"]
            scenarios[scenario_name] = {
                "synthetic_assumptions": {
                    "cache": sim_case.cache,
                    "prior_cache_read_tokens": cached_tokens,
                    "output_tokens": sim_usage["output_tokens"],
                    "suffix_text_bytes": suffix_text_bytes,
                    "new_opaque_fraction": new_frac,
                },
                "baseline": sim_row["baseline"],
                "shadow": sim_row["shadow"],
                "delta_vs_baseline": sim_row["shadow"] - sim_row["baseline"],
                "shadow_to_previous_ratio": round(
                    sim_row["shadow"] / obs.previous_request_input, 4
                ),
                "baseline_band": sim_row["baseline_band"],
                "shadow_band": sim_row["shadow_band"],
                "reason": sim_row["reason"],
                "prefix_opaque_anchored": sim_row["prefix_opaque_anchored"],
                "new_opaque_bounded": sim_row["new_opaque_bounded"],
            }

        opaque_tokens_4 = obs.opaque_chars // 4
        diff = obs.projected_input - obs.previous_request_input
        entries.append(
            {
                "observation": obs.observation,
                "route": cases.CODEX.name,
                "projected_input": obs.projected_input,
                "previous_request_input": obs.previous_request_input,
                "opaque_chars": obs.opaque_chars,
                "opaque_tokens_at_4_chars": opaque_tokens_4,
                "non_opaque_projected": obs.projected_input - opaque_tokens_4,
                "projection_to_previous": round(
                    obs.projected_input / obs.previous_request_input, 4
                ),
                "difference": diff,
                "difference_minus_chars_over_4": diff - opaque_tokens_4,
                "proxy_had_prior_anchor": obs.proxy_had_prior_anchor,
                "prior_cache_read": obs.prior_cache_read,
                "prior_output_tokens": obs.prior_output_tokens,
                "actual_held_input": obs.actual_held_input,
                "opaque_prefix_unchanged": obs.opaque_prefix_unchanged,
                "true_threshold_crossing": obs.true_threshold_crossing,
                "observed_shadow": {
                    "baseline": observed_row["baseline"],
                    "shadow": observed_row["shadow"],
                    "fixture_anchor_projection": observed_row["observation_meta"][
                        "fixture_anchor_projection"
                    ],
                    "baseline_band": observed_row["baseline_band"],
                    "shadow_band": observed_row["shadow_band"],
                    "reason": observed_row["reason"],
                },
                "disclosed_counterfactual_illustrations": scenarios,
            }
        )
    return entries


def _bucket_shape(row):
    source, shape = row["source"], row["shape"]
    if source in ("boundary", "adversarial_boundary", "opaque_boundary"):
        for prefix in ("ultra_dense", "cjk_dense", "uniform", "dense"):
            if shape.startswith(prefix + "_"):
                return prefix
    return shape


def distributions(rows):
    buckets = defaultdict(list)
    for row in rows:
        if row["label"] is not None:
            buckets[(row["route"], row["source"], _bucket_shape(row))].append(row)
    for (route, source, shape), group in sorted(buckets.items()):
        summary = dict(
            route=route,
            source=source,
            shape=shape,
            n=len(group),
            paired=sum(row["reason"] in ("paired", "paired_with_new_opaque") for row in group),
            changed=sum(row["changed"] for row in group),
            new_miss=sum(row["new_miss"] for row in group),
            new_false_hard=sum(row["new_false_hard"] for row in group),
            fixed_hard_miss=sum(row["fixed_hard_miss"] for row in group),
        )
        for side in ("baseline", "shadow"):
            errors = [row[side + "_error"] for row in group]
            absolute = sorted(map(abs, errors))
            summary[side] = dict(
                mean_error=mean(errors),
                mae=mean(absolute),
                abs_p50=absolute[math.ceil(len(group) * 0.5) - 1],
                abs_p95=absolute[math.ceil(len(group) * 0.95) - 1],
                crossings=dict(
                    Counter(f"{row['expected']}->{row[side + '_band']}" for row in group)
                ),
            )
        yield summary


def _denominators(samples):
    labeled = [row for row in samples if row["label"] is not None]
    hard_miss_eligible = [
        row for row in labeled if row["expected"] == "hard" and row["baseline_band"] == "hard"
    ]
    baseline_hard_miss_eligible = [
        row for row in labeled if row["expected"] == "hard" and row["baseline_band"] != "hard"
    ]
    false_hard_eligible = [
        row for row in labeled if row["expected"] != "hard" and row["baseline_band"] != "hard"
    ]
    return dict(
        total_cases=len(samples),
        labeled_cases=len(labeled),
        unlabeled_cases=len(samples) - len(labeled),
        hard_miss_eligible_cases=len(hard_miss_eligible),
        baseline_hard_miss_eligible_cases=len(baseline_hard_miss_eligible),
        false_hard_eligible_cases=len(false_hard_eligible),
    )


def report(disabled):
    rows = [compare(case, disabled) for case in fixtures()]
    decisions = {}
    for route in cases.ROUTES:
        samples = [r for r in rows if r["route"] == route.name]
        denoms = _denominators(samples)
        misses = (
            sum(row["new_miss"] for row in samples)
            if denoms["hard_miss_eligible_cases"] > 0
            else None
        )
        false_hards = (
            sum(row["new_false_hard"] for row in samples)
            if denoms["false_hard_eligible_cases"] > 0
            else None
        )
        fixed_misses = (
            sum(row["fixed_hard_miss"] for row in samples)
            if denoms["baseline_hard_miss_eligible_cases"] > 0
            else None
        )
        held_obs = sum(row["source"] == "codex_observation" for row in samples)
        reasons = ["no_held_out_provider_usage", "context_rejections_unmeasured"]
        if denoms["labeled_cases"] == 0:
            reasons.append("no_labeled_cases")
        if misses:
            reasons.append("synthetic_hard_misses")
        if false_hards:
            reasons.append("synthetic_new_false_hard_blocks")
        if route.window is None:
            reasons.append("unknown_window")
        if held_obs:
            reasons.append("held_observations_lack_actual_input")
        decisions[route.name] = dict(
            provider=route.provider,
            model=route.model,
            window=route.window,
            basis="input" if route.window else "input+output",
            thresholds=list(route.thresholds),
            paired=sum(row["reason"] in ("paired", "paired_with_new_opaque") for row in samples),
            **denoms,
            new_misses=misses,
            new_false_hards=false_hards,
            fixed_hard_misses=fixed_misses,
            reasons=reasons,
            decision="retain",
            rolled_back=route.name in disabled,
            provider_observations=0,
            held_observations=held_obs,
            held_observations_actual_input_known=0,
            context_rejections=None,
        )
    overall_denoms = _denominators(rows)
    return dict(
        evidence=(
            "synthetic fixtures plus 6 count-only Codex held-request observations "
            "(actual_held_input, prior_cache_read, and prior_output_tokens unknown); "
            "no held-out completed provider usage pairs or context rejection measurements"
        ),
        catalog_sha256=hashlib.sha256(cases.CATALOG.read_bytes()).hexdigest(),
        sample_counts=dict(Counter(row["source"] for row in rows)),
        coverage_denominators=overall_denoms,
        safety_summary=dict(
            new_misses=sum(row["new_miss"] for row in rows),
            hard_miss_eligible_cases=overall_denoms["hard_miss_eligible_cases"],
            new_false_hards=sum(row["new_false_hard"] for row in rows),
            false_hard_eligible_cases=overall_denoms["false_hard_eligible_cases"],
            fixed_hard_misses=sum(row["fixed_hard_miss"] for row in rows),
            baseline_hard_miss_eligible_cases=overall_denoms["baseline_hard_miss_eligible_cases"],
        ),
        route_decisions=decisions,
        distributions=list(distributions(rows)),
        codex_observations=codex_observation_sensitivity(disabled),
        pairs=rows,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--disable", action="append", choices=[r.name for r in cases.ROUTES], default=[]
    )
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(args.output)
    result = report(set(args.disable))
    with args.output.open("x", encoding="utf8") as out:
        json.dump(result, out, indent=2, allow_nan=False)
        out.write("\n")


if __name__ == "__main__":
    try:
        main()
    finally:
        home.cleanup()

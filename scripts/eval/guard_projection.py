# SPDX-License-Identifier: Apache-2.0
"""Compare projections offline with fixed, synthetic fixtures.

Run as a standalone process. Only the local usage-anchor cache is exercised.
Reports contain counts and enumerated labels. They cannot enable a route.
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
from tokenpak.proxy.tokenpak_guard import estimator, policy, usage_anchor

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
    """Test a narrow alternative to taking the maximum of the anchor and structural input."""
    route = case.route
    if route.name in disabled:
        return baseline, "rolled_back"
    if case.previous is None:
        return baseline, "cold"
    if case.previous_route is not None and case.previous_route != route:
        return (
            baseline,
            "model_changed" if case.previous_route.model != route.model else "route_changed",
        )
    if case.linked is not True or not prior:
        return baseline, "unmatched_usage"
    if case.cache != "warm" or not prior[1]:
        return baseline, "cache_uncertain"
    if route.window is None:
        return baseline, "unknown_window"
    reference = json.loads(case.previous)
    body = json.loads(case.body)
    if reference.get("model") != route.model or body.get("model") != route.model:
        return baseline, "model_changed"
    field = route.field
    old, new = reference.get(field), body.get(field)
    if not isinstance(old, list) or not isinstance(new, list) or len(new) != len(old) + 1:
        return baseline, "history_shape"
    # A history digest alone does not preserve tool order, key order and wire bytes.
    if cases.encode({**body, field: new[:-1]}) != case.previous or cases.encode(body) != case.body:
        return baseline, "prefix_changed"
    turn = new[-1]
    if not isinstance(turn, dict):
        return baseline, "unsupported_suffix"
    parts = turn.get("parts")
    text = (
        parts[0].get("text")
        if isinstance(parts, list) and parts and isinstance(parts[0], dict)
        else turn.get("content")
    )
    growth = len(case.body) - len(case.previous)
    if not (
        isinstance(text, str)
        and text.isascii()
        and text.isprintable()
        and 0 < len(text) <= 128
        and turn == route.turn(text)
        and 0 < growth <= 256
    ):
        return baseline, "unsupported_suffix"
    if not projection or projection.counted_tokens != prior[0]:
        return baseline, "anchor_mismatch"
    suffix = projection.input_tokens - prior[0]
    if not 0 < suffix <= growth or projection.unreadable_tokens or projection.new_file_tokens:
        return baseline, "unbounded_suffix"
    return prior[0] + suffix, "paired"


def components(body, model):
    # Deltas are on private copies for diagnostics only. Neither comparison path
    # strips encrypted items, tool schemas, or unknown-size files from the input.
    parsed = json.loads(body)
    size = estimator.measure(parsed, model)
    for item in parsed.get("input", []):
        if isinstance(item, dict) and "encrypted_content" in item:
            item["encrypted_content"] = ""
    plain = estimator.measure(parsed, model)
    parsed.pop("tools", None)
    without_schema = estimator.measure(parsed, model)
    if isinstance(parsed.get("input"), list):
        parsed["input"] = [
            item
            for item in parsed["input"]
            if not isinstance(item, dict)
            or item.get("type") not in ("custom_tool_call", "custom_tool_call_output")
        ]
    text = estimator.measure(parsed, model)
    return dict(
        visible_and_structure=text.fresh + text.cached - text.files,
        opaque=size.fresh + size.cached - plain.fresh - plain.cached,
        tools=plain.fresh + plain.cached - without_schema.fresh - without_schema.cached,
        tool_history=without_schema.fresh + without_schema.cached - text.fresh - text.cached,
        files=size.files,
        raw_allowance=size.unreadable,
    )


def compare(case, disabled=frozenset()):
    route, previous = case.route, case.previous_route or case.route
    model, window = route.model, route.window
    # A repeated case with missing usage must not find an earlier run's anchor.
    scope = f"projection-fixture-{next(_SESSIONS)}"
    prior = counts(previous, case.usage)
    if case.previous and case.linked is True and type(case.usage) is dict:
        usage_anchor.record_completed(
            case.previous,
            previous.model,
            scope,
            case.usage,
            provider=previous.provider,
            started_at=1.0,
        )
    standalone = estimator.estimate(case.body, model)
    projection = usage_anchor.project_or_none(case.body, model, scope)
    actual = estimator.estimate(case.body, model, projection=projection)
    baseline = actual.projected_input_tokens
    candidate, reason = shadow(case, prior, projection, baseline, disabled)

    def band(estimate):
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
    return dict(
        route=route.name,
        source=case.source,
        shape=case.shape,
        body_bytes=len(case.body),
        cache=case.cache,
        prior_count=prior[0] if prior else None,
        prior_cache_read=prior[1] if prior else None,
        **components(case.body, model),
        allowance=actual.unreadable_input_tokens,
        estimated_cached=actual.current_context_tokens,
        target_cache_read=case.target_cache,
        output_label=case.target_output,
        output_budget=actual.projected_output_tokens,
        standalone=standalone.projected_input_tokens,
        anchor=projection.input_tokens if projection else None,
        baseline=baseline,
        shadow=candidate,
        baseline_error=baseline - label if label is not None else None,
        shadow_error=candidate - label if label is not None else None,
        reason=reason,
        label=label,
        expected=expected,
        baseline_band=original,
        shadow_band=proposed,
        changed=original != proposed,
        new_miss=expected == "hard" and original == "hard" and proposed != "hard",
    )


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


def distributions(rows):
    buckets = defaultdict(list)
    for row in rows:
        if row["label"] is not None:
            shape = row["shape"].split("_")[0] if row["source"] == "boundary" else row["shape"]
            buckets[(row["route"], row["source"], shape)].append(row)
    for (route, source, shape), group in sorted(buckets.items()):
        summary = dict(
            route=route,
            source=source,
            shape=shape,
            n=len(group),
            paired=sum(row["reason"] == "paired" for row in group),
            changed=sum(row["changed"] for row in group),
            new_miss=sum(row["new_miss"] for row in group),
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


def report(disabled):
    rows = [compare(case, disabled) for case in fixtures()]
    decisions = {}
    for route in cases.ROUTES:
        samples = [r for r in rows if r["route"] == route.name]
        misses = sum(row["new_miss"] for row in samples)
        reasons = ["no_held_out_provider_usage", "context_rejections_unmeasured"]
        if misses:
            reasons.append("synthetic_hard_misses")
        if route.window is None:
            reasons.append("unknown_window")
        decisions[route.name] = dict(
            provider=route.provider,
            model=route.model,
            window=route.window,
            basis="input" if route.window else "input+output",
            thresholds=route.thresholds,
            paired=sum(row["reason"] == "paired" for row in samples),
            new_misses=misses,
            reasons=reasons,
            decision="retain",
            rolled_back=route.name in disabled,
            provider_observations=0,
            context_rejections=None,
        )
    return dict(
        evidence="synthetic only; no held-out provider observations or context rejection measurements",
        catalog_sha256=hashlib.sha256(cases.CATALOG.read_bytes()).hexdigest(),
        sample_counts=Counter(row["source"] for row in rows),
        route_decisions=decisions,
        distributions=list(distributions(rows)),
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

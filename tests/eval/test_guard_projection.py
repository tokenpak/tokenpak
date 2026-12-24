# SPDX-License-Identifier: Apache-2.0
"""Synthetic usage is useful to disprove safety, never to promote a route."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from collections import OrderedDict
from dataclasses import replace

import pytest

from scripts.eval import guard_cases as cases
from scripts.eval import guard_projection as replay
from tokenpak.proxy.tokenpak_guard import estimator, orchestrator, policy, usage_anchor


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    def refuse(*args, **kwargs):
        pytest.fail("The offline comparison attempted network access")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(usage_anchor, "_ANCHORS", OrderedDict())


def run_cli(output, *args):
    return subprocess.run(
        [sys.executable, "-m", "scripts.eval.guard_projection", "--output", str(output), *args],
        cwd=cases.ROOT,
        capture_output=True,
        timeout=90,
        text=True,
    )


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    output = tmp_path_factory.mktemp("projection") / "measurements.json"
    run = run_cli(output)
    assert run.returncode == 0, run.stderr
    raw = output.read_text(encoding="utf8")
    assert all(
        text not in raw
        for text in ("fixture data", "example.invalid", "ledger totals", "encrypted_content")
    )
    return json.loads(raw)


def test_cli_is_offline_and_output_failure_is_fatal(tmp_path):
    with pytest.raises(RuntimeError, match="Offline"):
        replay.offline("socket.connect", ())
    output = tmp_path / "exists"
    output.write_text("keep", encoding="utf8")
    run = run_cli(output, "--disable", cases.CHAT.name)
    assert run.returncode != 0
    assert "FileExistsError" in run.stderr
    assert output.read_text(encoding="utf8") == "keep"


def test_measurements_have_zero_new_hard_misses_and_no_promotion(results):
    assert results["sample_counts"] == dict(
        public_fixture=4,
        sgr03_stub=2,
        file=4,
        control=58,
        boundary=60,
        adversarial_boundary=30,
        opaque_boundary=50,
        opaque_control=6,
        codex_observation=6,
    )
    assert len({(p["route"], p["source"], p["shape"]) for p in results["pairs"]}) == 220
    for name, route in results["route_decisions"].items():
        assert route["decision"] == "retain"
        assert route["new_misses"] == 0
        assert "synthetic_hard_misses" not in route["reasons"]
        assert route["provider_observations"] == 0
        assert route["context_rejections"] is None
        if name == cases.CODEX.name:
            assert route["held_observations"] == 6
            assert route["held_observations_actual_input_known"] == 0
            assert "held_observations_lack_actual_input" in route["reasons"]
        else:
            assert route["held_observations"] == 0
    for row in results["pairs"]:
        if row["reason"] not in ("paired", "paired_with_new_opaque"):
            assert row["shadow"] == row["baseline"] and not row["changed"]
        assert (
            row["standalone"]
            == row["visible_and_structure"]
            + row["opaque"]
            + row["tools"]
            + row["tool_history"]
            + row["files"]
            + row["allowance"]
        )


def test_all_boundaries_and_adversarial_densities_have_zero_new_hard_misses(results):
    misses = [row for row in results["pairs"] if row["new_miss"]]
    assert misses == []

    for group in results["distributions"]:
        if group["source"] == "boundary":
            assert group["n"] == 6
            assert group["new_miss"] == 0
            assert group["shadow"]["mae"] <= group["baseline"]["mae"]
            assert group["shadow"]["crossings"].get("hard->soft", 0) == 0
            assert group["shadow"]["crossings"].get("hard->hard", 0) == 2
        elif group["source"] == "adversarial_boundary":
            # Byte-bounded suffix fixes all 20 baseline hard-limit misses on
            # 1-byte/token punctuation and multi-byte CJK suffixes.
            assert group["n"] == 3
            assert group["new_miss"] == 0
            assert group["baseline"]["crossings"]["hard->soft"] == 2
            assert group["shadow"]["crossings"]["hard->hard"] == 2
            assert group["shadow"]["mae"] < group["baseline"]["mae"]


def test_opaque_prefix_anchoring_reduces_error_without_missing_hard_limits(results):
    opaque_groups = [d for d in results["distributions"] if d["source"] == "opaque_boundary"]
    assert opaque_groups
    for group in opaque_groups:
        assert group["new_miss"] == 0
        assert group["shadow"]["mae"] < group["baseline"]["mae"] / 40
        if group["shape"] in ("uniform", "dense", "ultra_dense"):
            assert group["shadow"]["crossings"]["hard->hard"] == 2
        if group["shape"] in ("mid_window_clear", "tool_loop_clear", "new_opaque_small_clear"):
            assert group["baseline"]["crossings"] == {"clear->soft": 1}
            assert group["shadow"]["crossings"] == {"clear->clear": 1}


def test_opaque_prefix_controls_stay_conservatively_bounded(results):
    controls = {p["shape"]: p for p in results["pairs"] if p["source"] == "opaque_control"}
    assert controls["new_opaque_huge_hold"]["reason"] == "paired_with_new_opaque"
    assert controls["new_opaque_huge_hold"]["new_opaque_bounded"] == 300_000
    assert controls["new_opaque_huge_hold"]["shadow_band"] == "soft"

    for shape, reason in (
        ("rewritten_opaque", "prefix_changed"),
        ("expired_opaque", "cache_uncertain"),
        ("missing_usage_opaque", "unmatched_usage"),
        ("model_change_opaque", "model_changed"),
        ("unreadable_file_opaque", "unsupported_suffix"),
    ):
        row = controls[shape]
        assert row["reason"] == reason
        assert row["shadow"] == row["baseline"]
        assert row["shadow_band"] == "soft"


def test_codex_observations_preserve_unknown_fields_and_show_disclosed_sensitivity(results):
    obs_pairs = [p for p in results["pairs"] if p["source"] == "codex_observation"]
    obs_report = results["codex_observations"]
    assert len(obs_pairs) == len(obs_report) == 6

    expected_projected = [497_358, 497_642, 496_136, 500_846, 499_229, 496_207]
    expected_previous = [233_006, 225_408, 237_550, 221_363, 220_337, 219_490]
    expected_opaque_chars = [1_042_088, 1_113_064, 966_352, 1_116_200, 1_110_512, 1_103_116]

    for idx, (pair, entry) in enumerate(zip(obs_pairs, obs_report)):
        # Exact counts reproduced; unknown ground truth is NEVER fabricated (DR-6).
        assert pair["baseline"] == entry["projected_input"] == expected_projected[idx]
        assert pair["prior_count"] == entry["previous_request_input"] == expected_previous[idx]
        assert entry["opaque_chars"] == expected_opaque_chars[idx]
        assert pair["opaque"] == expected_opaque_chars[idx] // 4
        assert pair["label"] is None and pair["expected"] is None
        assert pair["baseline_band"] == "soft"
        assert pair["reason"] == "prefix_continuity_unknown"
        assert pair["shadow"] == pair["baseline"]

        for field in ("actual_held_input", "opaque_prefix_unchanged", "true_threshold_crossing"):
            assert entry[field] == "unknown"
            assert pair["observation_meta"][field] == "unknown"

        # Row 1 had a stored anchor (233,006), reproducing the live max() rule.
        if idx == 0:
            assert entry["proxy_had_prior_anchor"] is True
            assert pair["anchor"] is not None and pair["anchor"] < pair["baseline"]
        else:
            assert entry["proxy_had_prior_anchor"] == "unknown"

        # Disclosed counterfactual sensitivity stays bounded across all 3 scenarios.
        sens = entry["disclosed_sensitivity"]
        unchanged = sens["if_prefix_verified_100pct_unchanged"]
        assert unchanged["reason"] == "paired"
        assert unchanged["shadow_band"] == "clear"
        assert unchanged["shadow"] < 240_000
        assert unchanged["shadow_to_previous_ratio"] < 1.01

        ten_pct = sens["if_prefix_verified_90pct_unchanged_10pct_new_opaque"]
        assert ten_pct["reason"] == "paired_with_new_opaque"
        assert ten_pct["new_opaque_bounded"] > 20_000
        assert unchanged["shadow"] < ten_pct["shadow"] < 270_000

        all_new = sens["if_100pct_opaque_new"]
        assert all_new["reason"] == "unsupported_suffix"
        assert all_new["shadow"] == all_new["baseline"]
        assert all_new["shadow_band"] == "soft"


def test_trace_reproduces_standalone_opaque_and_tool_estimates(results):
    rows = [row for row in results["pairs"] if row["source"] == "sgr03_stub"]
    assert [row["baseline"] for row in rows] == [500021, 500179]
    assert rows[0]["tool_history"] == 0 < rows[1]["tool_history"]
    for row in rows:
        assert row["opaque"] == 325000 and row["label"] == 220000
        assert row["anchor"] is None and row["baseline_band"] == "soft"


def test_unknown_assets_keep_the_allowance_but_do_not_mask_a_readable_hard_limit(results):
    rows = {r["shape"]: r for r in results["pairs"] if r["source"] == "file"}
    assert rows["inline"]["files"] > 0 and rows["inline"]["baseline_band"] == "clear"
    for name in ("url", "file_id"):
        row = rows[name]
        assert row["raw_allowance"] == 2740800 and row["allowance"] == 200000
        assert row["files"] == 0 and row["baseline_band"] == "soft"
    assert rows["hard_with_file"]["baseline_band"] == "hard"


def test_history_wire_and_route_mismatches_retain_baseline(results):
    by_shape = {p["shape"]: p for p in results["pairs"] if p["route"] == cases.CHAT.name}
    for shape, reason in (
        ("tool_key_order", "prefix_changed"),
        ("tool_reorder", "prefix_changed"),
        ("rewritten", "prefix_changed"),
        ("compacted", "history_shape"),
        ("missing_usage", "unmatched_usage"),
        ("expired", "cache_uncertain"),
        ("partial", "unmatched_usage"),
        ("conflicting", "unmatched_usage"),
        ("route_change", "route_changed"),
        ("model_change", "model_changed"),
        ("over_bound", "unsupported_suffix"),
    ):
        assert by_shape[shape]["reason"] == reason
    assert by_shape["tool_reorder"]["tools"] > 0
    assert by_shape["model_change"]["anchor"] is None


def test_route_rollback_preserves_wire_and_other_route():
    chat = cases.continuation(cases.CHAT)
    messages = cases.continuation(cases.MESSAGES)
    codex_opaque = next(
        c
        for c in cases.opaque_boundaries()
        if c.route == cases.CODEX and c.shape == "mid_window_clear"
    )
    chat_body = memoryview(chat.body).tobytes()
    codex_body = memoryview(codex_opaque.body).tobytes()

    initial_chat = replay.compare(chat)
    other_messages = replay.compare(messages)
    initial_codex = replay.compare(codex_opaque)
    assert initial_chat["shadow"] == 936 < initial_chat["baseline"] == initial_chat["standalone"]
    assert initial_codex["shadow"] < 240_000 < initial_codex["baseline"]

    disabled_chat = {cases.CHAT.name}
    reverted_chat = replay.compare(chat, disabled_chat)
    assert reverted_chat["reason"] == "rolled_back"
    assert reverted_chat["shadow"] == initial_chat["baseline"]
    assert replay.compare(messages, disabled_chat) == other_messages
    assert replay.compare(codex_opaque, disabled_chat) == initial_codex
    assert replay.compare(chat) == initial_chat
    assert chat.body == chat_body

    disabled_codex = {cases.CODEX.name}
    reverted_codex = replay.compare(codex_opaque, disabled_codex)
    assert reverted_codex["reason"] == "rolled_back"
    assert reverted_codex["shadow"] == initial_codex["baseline"]
    assert reverted_codex["shadow_band"] == initial_codex["baseline_band"]
    assert replay.compare(chat, disabled_codex) == initial_chat
    assert codex_opaque.body == codex_body
    assert replay.compare(replace(chat, usage=None))["anchor"] is None

    # Codex sensitivity analysis also obeys per-route rollback byte-for-byte.
    rolled_back_obs = replay.codex_observation_sensitivity(disabled_codex)
    for entry in rolled_back_obs:
        for scenario in entry["disclosed_sensitivity"].values():
            assert scenario["reason"] == "rolled_back"
            assert scenario["shadow"] == scenario["baseline"]


def test_shadow_non_interference_with_live_guard_admission(tmp_path):
    """Running shadow comparisons never changes live admission decisions or wire bytes."""
    codex_case = next(
        c
        for c in cases.opaque_boundaries()
        if c.route == cases.CODEX and c.shape == "mid_window_clear"
    )
    body_before = bytes(codex_case.body)
    cfg = policy.TokenPakGuardConfig(
        audit_db_path=str(tmp_path / "guard.db"),
        rolling_caps_enabled=False,
    )
    usage_anchor.record_completed(
        codex_case.previous,
        codex_case.route.model,
        "live-session",
        codex_case.usage,
        provider=codex_case.route.provider,
        started_at=1.0,
    )
    proj_before = usage_anchor.project_or_none(
        codex_case.body, codex_case.route.model, "live-session"
    )
    live_est_before = estimator.estimate(
        codex_case.body, codex_case.route.model, projection=proj_before
    )
    live_outcome_before = orchestrator.evaluate(
        codex_case.body, codex_case.route.model, "live-session", {}, config=cfg
    )

    shadow_row = replay.compare(codex_case)
    assert shadow_row["shadow"] < 240_000 and shadow_row["shadow_band"] == "clear"
    assert shadow_row["baseline_band"] == "soft"

    # Live estimator, anchor table, admission decision, and wire bytes remain identical.
    assert codex_case.body == body_before
    proj_after = usage_anchor.project_or_none(
        codex_case.body, codex_case.route.model, "live-session"
    )
    assert proj_after == proj_before
    live_est_after = estimator.estimate(
        codex_case.body, codex_case.route.model, projection=proj_after
    )
    assert live_est_after == live_est_before
    cfg_after = policy.TokenPakGuardConfig(
        audit_db_path=str(tmp_path / "guard2.db"),
        rolling_caps_enabled=False,
    )
    live_outcome_after = orchestrator.evaluate(
        codex_case.body, codex_case.route.model, "live-session", {}, config=cfg_after
    )
    assert live_outcome_after.kind == live_outcome_before.kind == "block"
    assert live_outcome_after.http_status == live_outcome_before.http_status == 402
    assert live_outcome_after.decision.risk == live_outcome_before.decision.risk


def test_repeated_cases_preserve_unrelated_anchors():
    case = cases.continuation(cases.CHAT)
    usage_anchor.record_completed(
        case.previous,
        case.route.model,
        "other",
        case.usage,
        provider=case.route.provider,
        started_at=1.0,
    )
    before = usage_anchor.project(case.body, case.route.model, "other")
    assert before and before.counted_tokens == 800
    # Exercising fixture helpers repeatedly must not reset the anchor table.
    replay.compare(case)
    replay.compare(replace(case, usage=None))
    assert usage_anchor.project(case.body, case.route.model, "other") == before


def test_new_opaque_and_file_items_fall_back_even_with_a_known_window():
    case = cases.continuation(cases.CHAT)
    body = json.loads(case.body)
    for item in (
        {"type": "reasoning", "encrypted_content": "opaque"},
        cases.CHAT.turn([{"type": "file", "file_id": "unknown"}]),
    ):
        body["messages"][-1] = item
        row = replay.compare(replace(case, body=cases.encode(body)))
        assert row["reason"] == "unsupported_suffix" and row["shadow"] == row["baseline"]


def test_stored_history_and_oversized_opaque_suffix_fall_back_to_baseline():
    codex_case = next(
        c
        for c in cases.opaque_boundaries()
        if c.route == cases.CODEX and c.shape == "mid_window_clear"
    )
    parsed = json.loads(codex_case.body)
    prev = json.loads(codex_case.previous)

    stored_prev = cases.encode({**prev, "previous_response_id": "resp_prev"})
    stored_body = cases.encode({**parsed, "previous_response_id": "resp_prev"})
    stored_row = replay.compare(replace(codex_case, previous=stored_prev, body=stored_body))
    assert stored_row["reason"] == "stored_history"
    assert stored_row["shadow"] == stored_row["baseline"]

    huge_suffix = cases.encode(
        {**parsed, "input": prev["input"] + [cases.CODEX.turn("Z" * 20_000)]}
    )
    over_row = replay.compare(replace(codex_case, body=huge_suffix))
    assert over_row["reason"] == "suffix_over_bound"
    assert over_row["shadow"] == over_row["baseline"]


def test_cache_accounting_and_absent_cache_metadata():
    for route in cases.ROUTES:
        assert replay.counts(route, route.usage(800)) == (800, 400, 7)
    prior = cases.MESSAGES.usage(800)
    prior["cache_creation_input_tokens"] = 50
    assert replay.counts(cases.MESSAGES, prior) == (850, 400, 7)
    usage = cases.CHAT.usage(800)
    del usage["prompt_tokens_details"]
    assert replay.counts(cases.CHAT, usage) == (800, None, 7)
    assert (
        replay.compare(replace(cases.continuation(cases.CHAT), usage=usage))["reason"]
        == "cache_uncertain"
    )


@pytest.mark.parametrize(
    "bad",
    [
        None,
        True,
        -1,
        0.1,
        10**400,
        float("nan"),
        float("inf"),
        [],
        {},
        object(),
        "unknown",
        "\ud800",
    ],
)
def test_bad_counts_are_not_measurements(bad):
    case = cases.continuation(cases.CHAT)
    if bad is not True:
        assert replay.compare(replace(case, linked=bad))["reason"] == "unmatched_usage"
    with pytest.raises(ValueError, match="size limit"):
        cases.padding(bad)
    for route in cases.ROUTES:
        assert replay.counts(route, bad) is None
        usage = route.usage(800)
        for key in [*usage, "total_tokens"]:
            assert replay.counts(route, {**usage, key: bad}) is None
        for key in usage:
            if key.endswith("_details") or key == "cachedContentTokenCount":
                continue
            assert replay.counts(route, {k: v for k, v in usage.items() if k != key}) is None


def test_missing_conflicting_or_unknown_evidence():
    usage = cases.CHAT.usage(800)
    for conflict in ({"cached_tokens": 801}, {"cached_tokens": True}, {}, {"cached_tokens": -1}):
        assert replay.counts(cases.CHAT, {**usage, "prompt_tokens_details": conflict}) is None
    assert replay.counts(cases.CHAT, {**usage, "total_tokens": 1}) is None
    case = cases.continuation(cases.CHAT)
    for unknown in (None, [], "unknown", object()):
        assert replay.compare(replace(case, cache=unknown))["reason"] == "cache_uncertain"


def test_unconfirmed_windows_never_feed_a_comparison(monkeypatch):
    monkeypatch.setattr(cases._context_window, "get_model_max_context", lambda model: 1)
    with pytest.raises(ValueError, match="disagree"):
        replay.compare(cases.continuation(cases.CHAT))
    with pytest.raises(ValueError, match="disagree"):
        replay.compare(cases.continuation(cases.CODEX))
    with pytest.raises(ValueError, match="size limit"):
        cases.continuation(cases.CHAT, 10**400)

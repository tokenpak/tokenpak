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
from tokenpak.proxy.tokenpak_guard import (
    estimator,
    orchestrator,
    policy,
    shadow_projection,
    usage_anchor,
)

# The first use of `results` runs the whole comparison, about a minute or more on a busy machine.
pytestmark = pytest.mark.timeout(300)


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
        timeout=270,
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


def test_measurements_report_denominators_bidirectional_safety_and_no_promotion(results):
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
    assert results["coverage_denominators"] == {
        "total_cases": 220,
        "labeled_cases": 146,
        "unlabeled_cases": 74,
        "hard_miss_eligible_cases": 34,
        "baseline_hard_miss_eligible_cases": 20,
        "false_hard_eligible_cases": 69,
    }
    assert results["safety_summary"] == {
        "new_misses": 0,
        "hard_miss_eligible_cases": 34,
        "new_false_hards": 10,
        "false_hard_eligible_cases": 69,
        "fixed_hard_misses": 20,
        "baseline_hard_miss_eligible_cases": 20,
    }
    for name, route in results["route_decisions"].items():
        assert route["decision"] == "retain"
        assert route["provider_observations"] == 0
        assert route["context_rejections"] is None
        assert route["labeled_cases"] + route["unlabeled_cases"] == route["total_cases"]
        if name == cases.DOCUMENTS.name:
            # Unlabeled document route reports unmeasured (None), never 0 misses.
            assert route["labeled_cases"] == 0
            assert route["hard_miss_eligible_cases"] == 0
            assert route["baseline_hard_miss_eligible_cases"] == 0
            assert route["false_hard_eligible_cases"] == 0
            assert route["new_misses"] is None
            assert route["new_false_hards"] is None
            assert route["fixed_hard_misses"] is None
            assert "no_labeled_cases" in route["reasons"]
        else:
            assert route["new_misses"] == 0
            assert route["new_false_hards"] == 2
            assert route["fixed_hard_misses"] == 4
            assert route["baseline_hard_miss_eligible_cases"] == 4
            assert "synthetic_hard_misses" not in route["reasons"]
            assert "synthetic_new_false_hard_blocks" in route["reasons"]
        if name == cases.CODEX.name:
            assert route["held_observations"] == 6
            assert route["held_observations_actual_input_known"] == 0
            assert "held_observations_lack_actual_input" in route["reasons"]
        else:
            assert route["held_observations"] == 0
    for row in results["pairs"]:
        # N2 + N3: only codex_observation rows have no known earlier route,
        # and zero fixtures may silently trip invalid_json / invalid_payload.
        assert row["reason"] not in ("invalid_json", "invalid_payload")
        assert row["reason"] != "prefix_continuity_unknown"
        assert (row["reason"] == "route_unknown") is (row["source"] == "codex_observation")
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


def test_all_boundaries_and_adversarial_densities_report_bidirectional_tradeoffs(results):
    misses = [row for row in results["pairs"] if row["new_miss"]]
    false_hards = [row for row in results["pairs"] if row["new_false_hard"]]
    fixed_misses = [row for row in results["pairs"] if row["fixed_hard_miss"]]
    assert misses == []
    assert len(false_hards) == 10
    assert {r["source"] for r in false_hards} == {"adversarial_boundary"}
    assert {r["shape"] for r in false_hards} == {"ultra_dense_hard_-1", "cjk_dense_hard_-1"}
    assert len(fixed_misses) == 20

    for group in results["distributions"]:
        if group["source"] == "boundary":
            assert group["n"] == 6
            assert group["new_miss"] == 0
            assert group["new_false_hard"] == 0
            assert group["shadow"]["mae"] <= group["baseline"]["mae"]
            assert group["shadow"]["crossings"].get("hard->soft", 0) == 0
            assert group["shadow"]["crossings"].get("hard->hard", 0) == 2
        elif group["source"] == "adversarial_boundary":
            # Byte-bounded suffix fixes 2 baseline hard misses per group at the
            # disclosed cost of 1 new false hard block at hard_-1 (+8 framing).
            assert group["n"] == 3
            assert group["new_miss"] == 0
            assert group["fixed_hard_miss"] == 2
            assert group["new_false_hard"] == 1
            assert group["baseline"]["crossings"] == {"soft->soft": 1, "hard->soft": 2}
            assert group["shadow"]["crossings"] == {"soft->hard": 1, "hard->hard": 2}
            assert group["shadow"]["mae"] < group["baseline"]["mae"]


def test_opaque_prefix_anchoring_reduces_error_without_missing_hard_limits(results):
    opaque_groups = [d for d in results["distributions"] if d["source"] == "opaque_boundary"]
    assert opaque_groups
    for group in opaque_groups:
        assert group["new_miss"] == 0
        assert group["new_false_hard"] == 0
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


def test_codex_observations_never_fabricate_cache_or_output_and_isolate_counterfactuals(results):
    obs_pairs = [p for p in results["pairs"] if p["source"] == "codex_observation"]
    obs_report = results["codex_observations"]
    assert len(obs_pairs) == len(obs_report) == 6

    expected_projected = [497_358, 497_642, 496_136, 500_846, 499_229, 496_207]
    expected_previous = [233_006, 225_408, 237_550, 221_363, 220_337, 219_490]
    expected_opaque_chars = [1_042_088, 1_113_064, 966_352, 1_116_200, 1_110_512, 1_103_116]

    for idx, (pair, entry) in enumerate(zip(obs_pairs, obs_report)):
        # Observed rows NEVER synthesize cached_tokens or output_tokens (DR-6).
        assert pair["baseline"] == entry["projected_input"] == expected_projected[idx]
        assert entry["previous_request_input"] == expected_previous[idx]
        assert pair["observation_meta"]["previous_request_input"] == expected_previous[idx]
        assert pair["prior_count"] is None
        assert pair["prior_cache_read"] is None
        assert entry["opaque_chars"] == expected_opaque_chars[idx]
        assert pair["opaque"] == expected_opaque_chars[idx] // 4
        assert pair["label"] is None and pair["expected"] is None
        assert pair["baseline_band"] == "soft"
        assert pair["reason"] == "route_unknown"
        assert pair["shadow"] == pair["baseline"]

        for field in (
            "prior_cache_read",
            "prior_output_tokens",
            "actual_held_input",
            "opaque_prefix_unchanged",
            "true_threshold_crossing",
        ):
            assert entry[field] == "unknown"
            assert pair["observation_meta"][field] == "unknown"

        # Observed rows keep pairs[].anchor as None; fixture-derived anchor lives
        # strictly in fixture_anchor_projection (Codex B3).
        assert pair["anchor"] is None
        if idx == 0:
            assert entry["proxy_had_prior_anchor"] is True
            assert pair["observation_meta"]["fixture_anchor_projection"] == 233_041
            assert entry["observed_shadow"]["fixture_anchor_projection"] == 233_041
        else:
            assert entry["proxy_had_prior_anchor"] == "unknown"
            assert pair["observation_meta"]["fixture_anchor_projection"] is None
            assert entry["observed_shadow"]["fixture_anchor_projection"] is None

        # Synthetic cache/output/suffix assumptions are derived and confined to counterfactuals.
        sens = entry["disclosed_counterfactual_illustrations"]
        unchanged = sens["if_prefix_verified_100pct_unchanged"]
        assert unchanged["synthetic_assumptions"] == {
            "cache": "warm",
            "prior_cache_read_tokens": expected_previous[idx] // 2,
            "output_tokens": 7,
            "suffix_text_bytes": 128,
            "new_opaque_fraction": 0.0,
        }
        assert unchanged["reason"] == "paired"
        assert unchanged["shadow_band"] == "clear"
        assert unchanged["shadow"] < 240_000
        assert unchanged["shadow_to_previous_ratio"] < 1.01

        ten_pct = sens["if_prefix_verified_90pct_unchanged_10pct_new_opaque"]
        assert ten_pct["synthetic_assumptions"] == {
            "cache": "warm",
            "prior_cache_read_tokens": expected_previous[idx] // 2,
            "output_tokens": 7,
            "suffix_text_bytes": 128,
            "new_opaque_fraction": 0.10,
        }
        assert ten_pct["reason"] == "paired_with_new_opaque"
        assert ten_pct["new_opaque_bounded"] > 20_000
        assert unchanged["shadow"] < ten_pct["shadow"] < 270_000

        all_new = sens["if_100pct_opaque_new"]
        assert all_new["synthetic_assumptions"] == {
            "cache": "warm",
            "prior_cache_read_tokens": expected_previous[idx] // 2,
            "output_tokens": 7,
            "suffix_text_bytes": 128,
            "new_opaque_fraction": 1.0,
        }
        assert all_new["reason"] == "unsupported_suffix"
        assert all_new["shadow"] == all_new["baseline"]
        assert all_new["shadow_band"] == "soft"


def test_nested_lookalike_encrypted_content_in_tools_never_bypasses_suffix_bound():
    """Arbitrary encrypted_content keys inside tool_use/tool calls stay visible (Codex B1)."""
    # 1. Oversized Anthropic tool_use.input carrying lookalike encrypted_content must hit suffix_over_bound.
    prefix_items = [
        cases.MESSAGES.turn("X" * 40_000),
        {
            "role": "assistant",
            "content": [
                {"type": "redacted_thinking", "data": "R" * 200_000},
                {"type": "text", "text": "ok"},
            ],
        },
    ]
    tool_msg_huge = {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": "tu_1",
                "name": "store_blob",
                "input": {"encrypted_content": "A" * 40_000},
            }
        ],
    }
    assert (
        shadow_projection.opaque_tokens_in_items([tool_msg_huge], "messages", provider="anthropic")
        == 0
    )
    prev_bytes = cases.encode({"model": cases.MESSAGES.model, "messages": prefix_items})
    body_bytes = cases.encode(
        {"model": cases.MESSAGES.model, "messages": prefix_items + [tool_msg_huge]}
    )
    breakdown = shadow_projection.decompose_request(
        body_bytes,
        cases.MESSAGES.model,
        window=cases.MESSAGES.window,
        provider=cases.MESSAGES.provider,
    )
    assert breakdown.opaque == 50_000  # ONLY redacted_thinking, never tool_use.input
    assert breakdown.tool_history >= 10_000
    row_huge = replay.compare(
        cases.Case(
            cases.MESSAGES,
            "control",
            "tool_use_lookalike_huge",
            body_bytes,
            previous=prev_bytes,
            usage=cases.MESSAGES.usage(10_000),
            cache="warm",
            previous_route=cases.MESSAGES,
            prefix_continuity="verified",
        )
    )
    assert row_huge["reason"] == "suffix_over_bound"
    assert row_huge["new_opaque_bounded"] == 0
    assert row_huge["shadow"] == row_huge["baseline"]

    # 2. Moderate tool_use.input lookalike at hard boundary must stay byte-bounded (0 hard miss).
    tool_msg_dense = {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": "tu_2",
                "name": "store_blob",
                "input": {"encrypted_content": "!" * 200},
            }
        ],
    }
    prior = 200_000 - 200
    prev_hard = cases.encode(
        {
            "model": cases.MESSAGES.model,
            "messages": [
                cases.MESSAGES.turn("X" * (4 * prior)),
                {
                    "role": "assistant",
                    "content": [{"type": "redacted_thinking", "data": "R" * 200_000}],
                },
            ],
        }
    )
    body_hard = cases.encode(
        {
            "model": cases.MESSAGES.model,
            "messages": json.loads(prev_hard)["messages"] + [tool_msg_dense],
        }
    )
    row_hard = replay.compare(
        cases.Case(
            cases.MESSAGES,
            "opaque_boundary",
            "tool_use_lookalike_hard",
            body_hard,
            previous=prev_hard,
            usage=cases.MESSAGES.usage(prior),
            cache="warm",
            label=200_000,
            previous_route=cases.MESSAGES,
            prefix_continuity="verified",
        )
    )
    assert row_hard["new_opaque_bounded"] == 0
    assert row_hard["shadow"] >= 200_000
    assert row_hard["shadow_band"] == "hard"
    assert row_hard["new_miss"] is False

    # 3. Responses custom_tool_call / custom_tool_call_output lookalike stays visible.
    resp_prev_items = [
        cases.CODEX.turn("X" * 40_000),
        {"type": "reasoning", "encrypted_content": "E" * 1_080_000},
    ]
    resp_tool_suffix = [
        {
            "type": "custom_tool_call",
            "call_id": "c1",
            "name": "emit",
            "input": {"encrypted_content": "B" * 40_000},
        }
    ]
    assert (
        shadow_projection.opaque_tokens_in_items(resp_tool_suffix, "input", provider="openai-codex")
        == 0
    )
    resp_row = replay.compare(
        cases.Case(
            cases.CODEX,
            "control",
            "responses_tool_lookalike_huge",
            cases.encode({"model": cases.CODEX.model, "input": resp_prev_items + resp_tool_suffix}),
            previous=cases.encode({"model": cases.CODEX.model, "input": resp_prev_items}),
            usage=cases.CODEX.usage(10_000),
            cache="warm",
            previous_route=cases.CODEX,
            prefix_continuity="verified",
        )
    )
    assert resp_row["reason"] == "suffix_over_bound"
    assert resp_row["new_opaque_bounded"] == 0
    assert resp_row["shadow"] == resp_row["baseline"]


def test_malformed_or_non_anthropic_redacted_thinking_never_bypasses_suffix_bound():
    """Codex B1 + Claude N1: redacted_thinking requires Anthropic assistant string data, no text."""
    valid_prefix = [
        cases.MESSAGES.turn("X" * 40_000),
        {
            "role": "assistant",
            "content": [{"type": "redacted_thinking", "data": "R" * 200_000}],
        },
    ]
    prev_bytes = cases.encode({"model": cases.MESSAGES.model, "messages": valid_prefix})

    # 1. Mixed data + text block: never counted as opaque, never cleared from visible bytes.
    mixed_block = {"type": "redacted_thinking", "data": "R" * 40, "text": "!" * 40_000}
    mixed_msg = {"role": "assistant", "content": [mixed_block]}
    assert (
        shadow_projection.opaque_tokens_in_items([mixed_msg], "messages", provider="anthropic") == 0
    )
    mixed_row = replay.compare(
        cases.Case(
            cases.MESSAGES,
            "control",
            "mixed_redacted_thinking",
            cases.encode({"model": cases.MESSAGES.model, "messages": valid_prefix + [mixed_msg]}),
            previous=prev_bytes,
            usage=cases.MESSAGES.usage(10_000),
            cache="warm",
            previous_route=cases.MESSAGES,
            prefix_continuity="verified",
        )
    )
    assert mixed_row["reason"] == "suffix_over_bound"
    assert mixed_row["new_opaque_bounded"] == 0
    assert mixed_row["shadow"] == mixed_row["baseline"]

    # 2. Non-string data payloads (dict and list) are never treated as opaque or cleared.
    for kind_name, bad_data in (
        ("dict", {"blob": "!" * 40_000}),
        ("list", ["!" * 40_000]),
    ):
        bad_msg = {
            "role": "assistant",
            "content": [{"type": "redacted_thinking", "data": bad_data}],
        }
        assert (
            shadow_projection.opaque_tokens_in_items([bad_msg], "messages", provider="anthropic")
            == 0
        )
        bad_row = replay.compare(
            cases.Case(
                cases.MESSAGES,
                "control",
                f"non_string_redacted_thinking_{kind_name}",
                cases.encode({"model": cases.MESSAGES.model, "messages": valid_prefix + [bad_msg]}),
                previous=prev_bytes,
                usage=cases.MESSAGES.usage(10_000),
                cache="warm",
                previous_route=cases.MESSAGES,
                prefix_continuity="verified",
            )
        )
        assert bad_row["reason"] == "suffix_over_bound"
        assert bad_row["new_opaque_bounded"] == 0
        assert bad_row["shadow"] == bad_row["baseline"]

    # 3. Non-assistant role (user) carrying redacted_thinking is never opaque.
    user_redacted = {
        "role": "user",
        "content": [{"type": "redacted_thinking", "data": "R" * 40_000}],
    }
    assert (
        shadow_projection.opaque_tokens_in_items([user_redacted], "messages", provider="anthropic")
        == 0
    )

    # 4. OpenAI Chat (provider="openai") and omitted/empty provider on Claude models never
    # treat redacted_thinking as opaque; explicit provider="anthropic" matches everywhere (Codex B1).
    asst_redacted = {
        "role": "assistant",
        "content": [{"type": "redacted_thinking", "data": "R" * 40_000}],
    }
    assert (
        shadow_projection.opaque_tokens_in_items([asst_redacted], "messages", provider="openai")
        == 0
    )
    assert shadow_projection.opaque_tokens_in_items([asst_redacted], "messages") == 0
    assert shadow_projection.opaque_tokens_in_items([asst_redacted], "messages", provider="") == 0
    assert (
        shadow_projection.opaque_tokens_in_items([asst_redacted], "messages", provider="anthropic")
        == 10_000
    )
    chat_body = cases.encode({"model": cases.CHAT.model, "messages": [asst_redacted]})
    assert (
        shadow_projection.decompose_request(
            chat_body, cases.CHAT.model, window=cases.CHAT.window, provider="openai"
        ).opaque
        == 0
    )
    claude_model = "claude-sonnet-4-5"
    claude_body = cases.encode({"model": claude_model, "messages": [asst_redacted]})
    assert shadow_projection.decompose_request(claude_body, claude_model).opaque == 0
    assert shadow_projection.decompose_request(claude_body, claude_model, provider="").opaque == 0
    assert (
        shadow_projection.decompose_request(claude_body, claude_model, provider="anthropic").opaque
        == 10_000
    )
    parsed_empty_provider = json.loads(claude_body)
    shadow_projection._clear_opaque_body_in_place(parsed_empty_provider, provider="")
    assert parsed_empty_provider["messages"][0]["content"][0]["data"] == "R" * 40_000
    parsed_anthropic = json.loads(claude_body)
    shadow_projection._clear_opaque_body_in_place(parsed_anthropic, provider="anthropic")
    assert parsed_anthropic["messages"][0]["content"][0]["data"] == ""

    # 5. Positive Branch B Anthropic control: valid assistant redacted_thinking suffix clears
    # data, bounds new_opaque, and returns paired_with_new_opaque (Claude O5).
    assert cases.MESSAGES.provider == "anthropic"
    valid_new_opaque_suffix = [
        {
            "role": "assistant",
            "content": [
                {"type": "redacted_thinking", "data": "R" * 40_000},
                {"type": "text", "text": "next step"},
            ],
        },
        cases.MESSAGES.turn("continue please"),
    ]
    valid_opaque_row = replay.compare(
        cases.Case(
            cases.MESSAGES,
            "opaque_boundary",
            "valid_anthropic_redacted_thinking_branch_b",
            cases.encode(
                {"model": cases.MESSAGES.model, "messages": valid_prefix + valid_new_opaque_suffix}
            ),
            previous=prev_bytes,
            usage=cases.MESSAGES.usage(10_000),
            cache="warm",
            previous_route=cases.MESSAGES,
            prefix_continuity="verified",
        )
    )
    assert valid_opaque_row["reason"] == "paired_with_new_opaque"
    assert valid_opaque_row["prefix_opaque_anchored"] == 50_000
    assert valid_opaque_row["new_opaque_bounded"] == 10_000
    assert valid_opaque_row["shadow"] < 21_000 < valid_opaque_row["baseline"]

    # 6. Density classifier rejects dense summary, uncleared non-string encrypted_content,
    # unexpected summary keys, and extra keys on redacted_thinking (Claude O4 + Codex N14).
    dense_summary_suffix = [
        {"type": "reasoning", "encrypted_content": "", "summary": [{"text": "!" * 128}]},
        cases.CODEX.turn("next" * 32),
    ]
    assert (
        shadow_projection._visible_suffix_is_low_density_ascii(
            dense_summary_suffix, "input", provider="openai-codex"
        )
        is False
    )
    uncleared_reasoning_suffix = [
        {"type": "reasoning", "encrypted_content": {"blob": "!" * 128}},
        cases.CODEX.turn("next" * 32),
    ]
    assert (
        shadow_projection._visible_suffix_is_low_density_ascii(
            uncleared_reasoning_suffix, "input", provider="openai-codex"
        )
        is False
    )
    extra_summary_key_suffix = [
        {
            "type": "reasoning",
            "encrypted_content": "",
            "summary": [{"type": "summary_text", "text": "plain text", "extra": "!" * 128}],
        },
        cases.CODEX.turn("next" * 32),
    ]
    assert (
        shadow_projection._visible_suffix_is_low_density_ascii(
            extra_summary_key_suffix, "input", provider="openai-codex"
        )
        is False
    )
    extra_key_redacted = [
        {
            "role": "assistant",
            "content": [
                {"type": "redacted_thinking", "data": "", "extra": "!" * 128},
                {"type": "text", "text": "plain prose"},
            ],
        }
    ]
    assert (
        shadow_projection._visible_suffix_is_low_density_ascii(
            extra_key_redacted, "messages", provider="anthropic"
        )
        is False
    )
    cache_control_redacted = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "redacted_thinking",
                    "data": "",
                    "cache_control": {"type": "ephemeral"},
                },
                {"type": "text", "text": "plain prose"},
            ],
        }
    ]
    assert (
        shadow_projection._visible_suffix_is_low_density_ascii(
            cache_control_redacted, "messages", provider="anthropic"
        )
        is True
    )


def test_plain_turn_extra_keys_are_rejected_and_malformed_json_reports_invalid_json():
    """Claude N3 & N12: extra keys cannot hide in Branch A; JSON decode errors stay invalid_json."""
    assert (
        shadow_projection._extract_plain_turn_text(
            {"role": "user", "content": "next", "name": "!" * 200}, "messages"
        )
        is None
    )
    chat = cases.continuation(cases.CHAT)
    parsed = json.loads(chat.body)
    parsed["messages"][-1]["name"] = "!" * 200
    extra_row = replay.compare(replace(chat, body=cases.encode(parsed)))
    assert extra_row["reason"] == "unsupported_suffix"
    assert extra_row["shadow"] == extra_row["baseline"]

    bad_json = shadow_projection.project_shadow(
        body=b"{not valid json",
        route=cases.CHAT.spec,
        baseline=500,
        projection=None,
        previous=chat.previous,
        previous_route=cases.CHAT.spec,
        prior_counts=(100, 50, 7),
        linked=True,
        cache="warm",
        prefix_continuity="verified",
    )
    assert bad_json.reason == "invalid_json"
    assert bad_json.projected_input_tokens == 500


def test_mixed_density_alphanumeric_and_small_opaque_dense_suffix_stay_unclamped():
    """Mixed alphanumeric ('a1'*64) is not low-density prose; dense suffixes stay unclamped."""
    assert shadow_projection._is_low_density_ascii("next" * 32) is True
    assert shadow_projection._is_low_density_ascii("a1" * 64) is False
    assert shadow_projection._is_low_density_ascii("!" * 128) is False
    assert shadow_projection._is_low_density_ascii("中" * 40) is False

    # Branch A: 'a1' * 64 at hard_+0 (true suffix = 128) catches hard stop where baseline misses.
    for route in (cases.MESSAGES, cases.CHAT, cases.CODEX):
        output = estimator.estimate(
            cases.continuation(route).body, route.model
        ).projected_output_tokens
        label = route.thresholds[1] - (0 if route.window else output)
        prior = label - 128
        case = replace(
            cases.continuation(route, 4 * (prior + 80), suffix_text="a1" * 64),
            source="adversarial_boundary",
            shape="mixed_dense_hard_+0",
            usage=route.usage(prior),
            label=label,
        )
        row = replay.compare(case)
        assert row["baseline_band"] == "soft"
        assert row["shadow_band"] == "hard"
        assert row["shadow"] == label + 8
        assert row["new_miss"] is False

    # Branch B: tiny opaque prefix (10 tokens) + dense '!' * 128 suffix stays unclamped.
    prior_b = 200_000 - 128
    prev_b = cases.encode(
        {
            "model": cases.MESSAGES.model,
            "messages": [
                cases.MESSAGES.turn("X" * (4 * (prior_b + 80))),
                {"role": "assistant", "content": [{"type": "redacted_thinking", "data": "R" * 40}]},
            ],
        }
    )
    body_b = cases.encode(
        {
            "model": cases.MESSAGES.model,
            "messages": json.loads(prev_b)["messages"] + [cases.MESSAGES.turn("!" * 128)],
        }
    )
    row_b = replay.compare(
        cases.Case(
            cases.MESSAGES,
            "opaque_boundary",
            "tiny_opaque_dense_hard",
            body_b,
            previous=prev_b,
            usage=cases.MESSAGES.usage(prior_b),
            cache="warm",
            label=200_000,
            previous_route=cases.MESSAGES,
            prefix_continuity="verified",
        )
    )
    assert row_b["shadow"] >= 200_000
    assert row_b["shadow_band"] == "hard"
    assert row_b["capped_by_baseline"] is False


def test_project_shadow_fail_safe_default_and_invalid_payload_safety():
    """prefix_continuity defaults to unknown; lone surrogates and deep nesting fall back."""
    chat = cases.continuation(cases.CHAT)
    proj = shadow_projection.project_shadow(
        body=chat.body,
        route=chat.route.spec,
        baseline=1056,
        projection=None,
        previous=chat.previous,
        previous_route=cases.CHAT.spec,
        prior_counts=(800, 400, 7),
        linked=True,
        cache="warm",
    )
    assert proj.reason == "prefix_continuity_unknown"
    assert proj.projected_input_tokens == 1056

    # Escaped lone surrogate in valid JSON triggers UnicodeEncodeError inside canonical_encode.
    surrogate_prev = b'{"model":"gpt-4o-mini","messages":[{"role":"user","content":"\\ud800"}]}'
    surrogate_body = (
        b'{"model":"gpt-4o-mini","messages":'
        b'[{"role":"user","content":"\\ud800"},{"role":"user","content":"next"}]}'
    )
    surrogate_res = shadow_projection.project_shadow(
        body=surrogate_body,
        route=cases.CHAT.spec,
        baseline=500,
        projection=None,
        previous=surrogate_prev,
        previous_route=cases.CHAT.spec,
        prior_counts=(100, 50, 7),
        linked=True,
        cache="warm",
        prefix_continuity="verified",
    )
    assert surrogate_res.reason == "invalid_payload"
    assert surrogate_res.projected_input_tokens == 500

    # Deeply nested JSON triggers RecursionError and falls back cleanly.
    depth = 100_000  # The C limit is above 10,000 on some systems.
    deep = ('{"a":' * depth) + "0" + ("}" * depth)
    deep_bytes = deep.encode("ascii")
    deep_res = shadow_projection.project_shadow(
        body=deep_bytes,
        route=cases.CHAT.spec,
        baseline=500,
        projection=None,
        previous=deep_bytes,
        previous_route=cases.CHAT.spec,
        prior_counts=(100, 50, 7),
        linked=True,
        cache="warm",
        prefix_continuity="verified",
    )
    assert deep_res.reason == "invalid_payload"
    assert deep_res.projected_input_tokens == 500


def test_openai_chat_tool_and_function_role_messages_attribute_to_tool_history():
    body = cases.encode(
        {
            "model": cases.CHAT.model,
            "messages": [
                {"role": "user", "content": "Run lookup"},
                {"role": "tool", "tool_call_id": "call_1", "content": "tool result " * 200},
                {"role": "function", "name": "legacy_fn", "content": "func result " * 200},
            ],
        }
    )
    breakdown = shadow_projection.decompose_request(
        body, cases.CHAT.model, window=cases.CHAT.window
    )
    standalone = estimator.estimate(body, cases.CHAT.model).projected_input_tokens
    assert breakdown.standalone_input == standalone
    assert breakdown.tool_history == 1200
    assert breakdown.visible_and_structure == 2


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

    # Codex counterfactual illustrations also obey per-route rollback byte-for-byte.
    rolled_back_obs = replay.codex_observation_sensitivity(disabled_codex)
    for entry in rolled_back_obs:
        for scenario in entry["disclosed_counterfactual_illustrations"].values():
            assert scenario["reason"] == "rolled_back"
            assert scenario["shadow"] == scenario["baseline"]


def test_shadow_non_interference_with_live_guard_admission_and_anchors(tmp_path):
    """Running shadow comparisons cleans up temporary scopes and leaves live admission intact."""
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
    anchors_before = dict(usage_anchor._ANCHORS)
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

    # Temporary scope is cleaned up: anchor table, live estimator, admission, and bytes match.
    assert dict(usage_anchor._ANCHORS) == anchors_before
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
    anchors_before = dict(usage_anchor._ANCHORS)
    assert before and before.counted_tokens == 800
    # Exercising fixture helpers repeatedly must not reset or pollute the anchor table.
    replay.compare(case)
    replay.compare(replace(case, usage=None))
    assert usage_anchor.project(case.body, case.route.model, "other") == before
    assert dict(usage_anchor._ANCHORS) == anchors_before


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

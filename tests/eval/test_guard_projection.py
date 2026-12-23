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
from tokenpak.proxy.tokenpak_guard import usage_anchor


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


def test_only_synthetic_measurements_and_no_promotion(results):
    assert results["sample_counts"] == dict(
        public_fixture=4, sgr03_stub=2, file=4, control=58, boundary=60
    )
    assert len({(p["route"], p["source"], p["shape"]) for p in results["pairs"]}) == 128
    for route in results["route_decisions"].values():
        assert route["decision"] == "retain"
        assert route["provider_observations"] == 0
        assert route["context_rejections"] is None
    for row in results["pairs"]:
        if row["reason"] != "paired":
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


def test_boundary_bias_and_new_hard_misses_do_not_disappear_in_means(results):
    for group in results["distributions"]:
        if group["source"] != "boundary":
            continue
        assert group["n"] == 6
        decision = results["route_decisions"][group["route"]]
        if decision["window"] is None:
            assert group["baseline"] == group["shadow"]
            assert decision["thresholds"] == [500000, 1000000]
            assert decision["basis"] == "input+output"
            assert not decision["paired"]
        elif group["shape"] == "dense":
            assert group["shadow"]["mae"] < group["baseline"]["mae"]
            assert group["new_miss"] == decision["new_misses"] == 2
            assert group["shadow"]["crossings"]["hard->soft"] == 2
        else:
            assert group["new_miss"] == 0
    misses = [row for row in results["pairs"] if row["new_miss"]]
    assert len(misses) == 6
    assert {row["shape"] for row in misses} == {"dense_hard_+0", "dense_hard_+1"}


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
    body = memoryview(chat.body).tobytes()
    initial = replay.compare(chat)
    other = replay.compare(messages)
    assert initial["shadow"] == 832 < initial["baseline"] == initial["standalone"]
    disabled = {cases.CHAT.name}
    reverted = replay.compare(chat, disabled)
    assert reverted["reason"] == "rolled_back" and reverted["shadow"] == initial["baseline"]
    assert replay.compare(messages, disabled) == other
    assert replay.compare(chat) == initial
    assert chat.body == body
    assert replay.compare(replace(chat, usage=None))["anchor"] is None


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

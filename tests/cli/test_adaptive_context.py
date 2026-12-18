"""Opt-in forecasting, pricing and reversible pattern views."""

from __future__ import annotations

import argparse
import json

import pytest

from tokenpak.cli.commands.context import build_context_parser
from tokenpak.proxy.context_recovery import cache_guard
from tokenpak.proxy.forecast_selection import Selector, _choose, prefix
from tokenpak.proxy.work_outlook import outlook
from tokenpak.services.optimization.pattern_view import _expand_rows, _render
from tokenpak.services.optimization.verified_context import view


def run(capsys, *args, code=0):
    parser = argparse.ArgumentParser()
    build_context_parser(parser.add_subparsers())
    opts = parser.parse_args(["context", *map(str, args)])
    assert opts.func(opts) == code
    return capsys.readouterr().out.strip()


def task(i, role="review", cost=200):
    calls = [100, cost]
    return dict(
        session=f"s{i}",
        role=role,
        model="m",
        effort="high",
        start=i * 2,
        end=i * 2 + 1,
        status="completed",
        calls=calls,
        activity=[
            dict(
                input=n - 1,
                output=1,
                cached=0,
                tools=1,
                tool_chars=3,
                errors=0,
                updates=0,
                request_chars=4,
                phase="work",
            )
            for n in calls
        ],
    )


def test_selection_checks_history_and_consistency():
    gain = (100, dict(activity=200, historical=100, blended=141))
    assert _choose([gain] * 11)["reason"] == "insufficient_validation"
    assert _choose([gain] * 12)["method"] == "historical"
    reversal = (100, dict(activity=100, historical=105, blended=102))
    assert _choose([gain] * 6 + [reversal] * 6)["reason"] == "no_consistent_gain"
    large = (10000, dict(activity=10000, historical=5000, blended=7071))
    assert _choose(([gain] * 5 + [large]) * 2)["method"] == "activity"


def test_selector_never_scores_target_future_or_same_session():
    rows = [task(i) for i in range(60)]
    cur = prefix(task(60), 1)

    def project(hist):
        return Selector(hist).select(cur, outlook(cur, hist))

    expected = project(rows)
    assert expected["scope"] == "role" and expected["sessions"] == 24
    assert expected["method"] == "activity" and expected["remaining_tokens"] == 200
    assert expected == project(
        rows[::-1]
        + [
            task(63, cost=99999),
            dict(task(1), session=cur["session"]),
            dict(task(3), session="other", end=cur["start"]),
            dict(task(4), model="different"),
        ]
    )
    repeated = [dict(t, session="one") for t in rows]
    assert project(repeated)["sessions"] == 0
    # An anchor with only 19 earlier completions cannot borrow later evidence.
    assert project(rows[:20])["reason"] == "insufficient_validation"
    assert project(rows[:20])["sessions"] == 0
    assert project(rows[:21])["sessions"] == 1
    assert project([dict(t, role="another") for t in rows])["scope"] == "model_effort"


def test_nested_replay_cli_keeps_baselines_and_timing(tmp_path, capsys):
    rows = [task(i) for i in range(65)]
    f = tmp_path / "history.json"
    f.write_text(json.dumps(dict(history=rows)))
    args = ("evaluate", "--history", f, "--since-ms", "100", "--minimum-calls", "2")
    original = json.loads(run(capsys, *args))
    trial = json.loads(run(capsys, *args, "--adaptive"))
    assert trial["scored"] == 15
    assert original["timing"] == trial["timing"]
    assert trial["selection"]["methods"] == {"activity": 15}
    assert trial["forecasts"]["adaptive"] == original["forecasts"]["activity"]
    assert trial["selection"]["reasons"] == {"no_consistent_gain": 15}
    assert "adaptive" not in original["forecasts"]


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_exact_multiline_templates(ending):
    src = (
        "\r\n".join(
            f"## An unusually long section heading for job {i:04d}\r\n   Collect sample café_{i} and preserve all whitespace."
            for i in range(100)
        )
        + ending
    )
    result = view(src, patterns=True)
    assert result["method"] == "repeated_blocks"
    assert _render(result["body"]).encode() == src.encode()
    assert result["after"] < view(src)["after"]
    assert view(src, patterns=True, count=lambda s: 100)["body"] == src
    with pytest.raises(ValueError):
        view(src, mode="changes", patterns=True)


def test_irregular_records_preserve_missing_and_null_and_string_types():
    rows = []
    for i in range(80):
        row = {"field_with_long_name": str(i), "exact_order_required": [1, True, None]}
        if i % 2:
            row["nullable_version_number"] = None
        rows.append(row)
    src = json.dumps(rows, separators=(",", ":"))
    result = view(src, patterns=True)
    assert result["method"] == "pattern_rows"
    assert json.dumps(_expand_rows(result["body"]), separators=(",", ":")) == src
    for i, row in enumerate(rows):
        row["workspace"] = "long_module_name_that_repeats_" + str((i // 10) % 2)
        row.pop("nullable_version_number", None)
    src = json.dumps(rows, indent=2)
    result = view(src, patterns=True)
    assert result["method"] == "pattern_rows"
    assert json.dumps(_expand_rows(result["body"]), indent=2) == src


def test_guard_counts_downstream_and_expected_full_recovery():
    src = "a long repeated phrase\n" * 100
    raw = view(src, count=len)
    gap = raw["before"] - raw["after"]

    def guard(**kw):
        return cache_guard(src, raw, cached_tokens=0, read_weight=0, **kw)

    assert (
        guard(downstream_cached_tokens=gap)["cache_decision"]["reason"] == "downstream_cache_loss"
    )
    assert guard(minimum_savings=gap + 1)["preserve_prefix"]
    assert not guard(minimum_savings=gap)["preserve_prefix"]
    price = dict(recovery_tokens=gap, recovery_probability=0.5)
    optimistic = guard(**price)
    assert optimistic["cache_decision"]["selected_savings"] == gap / 2
    strict = guard(**price, require_recovery_margin=True)
    assert strict["body"] == src and strict["cache_decision"]["reason"] == "recovery_cost"
    assert strict["cache_decision"]["selected_savings"] == 0
    for bad in [
        dict(recovery_tokens=1),
        dict(recovery_probability=1),
        dict(recovery_probability=True),
        dict(downstream_cached_tokens=-1),
        dict(require_recovery_margin=1),
        dict(minimum_savings=True),
    ]:
        with pytest.raises(ValueError):
            guard(**bad)


def test_pilot_example_distinguishes_bills_from_models(capsys, tmp_path):
    path = tmp_path / "example.csv"
    path.write_text(run(capsys, "pilot", "--example", "--billed"))
    args = ("pilot", "--csv", path, "--billed", "--output-weight", "5")
    for rate, cheaper in [(0, "control"), (1, "candidate")]:
        result = json.loads(run(capsys, *args, "--read-weight", rate))
        assert result["billing"]["saving_per_accepted_pct"] == -25
        assert result["scenario"]["cheaper"] == cheaper
        assert result["scenario"]["break_even_read_weight"] == pytest.approx(40 / 90)
        assert not result["validated"]
    for extra in [[], ["--read-weight", "1.01"], ["--read-weight", "nan"]]:
        assert json.loads(run(capsys, *args, *extra, code=2))["status"] == "blocked"

"""Local replay and billed-receipt checks. No network or user data."""

from __future__ import annotations

import argparse
import json

import pytest

from tokenpak.cli.commands.context import build_context_parser
from tokenpak.proxy.context_pilot import BILLED_COLUMNS, COLUMNS, assess_csv


def command(capsys, *args, code=0):
    parser = argparse.ArgumentParser()
    build_context_parser(parser.add_subparsers())
    opts = parser.parse_args(["context", *map(str, args)])
    assert opts.func(opts) == code
    return capsys.readouterr().out.strip()


def billed(n=1, *, cost=125, baseline=100, failed=False):
    rows = [",".join(BILLED_COLUMNS)]
    for i in range(n):
        first = "control" if i % 2 == 0 else "candidate"
        prefix = f"fixture,t{i % 4},job{i},build,m,high,c,warm,raw,{first},"
        ok = int(not (failed and i == 0))
        rows.append(prefix + f"control,0,1,1,1,0,100,90,10,0,0,3,USD,{baseline}")
        rows.append(prefix + f"candidate,0,1,{ok},{ok},0,50,0,10,0,0,6,USD,{cost}")
    return "\n".join(rows)


def test_metered_reversal_holds_even_with_raw_improvement(tmp_path, capsys):
    assert command(capsys, "pilot", "--header", "--billed") == ",".join(BILLED_COLUMNS)
    assert command(capsys, "pilot", "--header") == ",".join(COLUMNS)
    path = tmp_path / "pairs.csv"
    path.write_text(billed(n=60))
    report = json.loads(command(capsys, "pilot", "--csv", path, "--billed"))
    assert report["saving_per_accepted_pct"] == pytest.approx(100 * 50 / 110)
    assert report["billing"]["saving_per_accepted_pct"] == -25
    assert report["billing"]["paired_cluster_interval_pct"] == [-25, -25]
    assert report["candidate"]["seconds_per_accepted"] == 6
    assert report["candidate"]["charge_micros_per_accepted"] == 125
    assert "no measured charge reduction per accepted task" in report["holds"]
    assert report["status"] == "held" and not report["validated"]


def test_all_attempts_charged_and_undefined_savings_explicit():
    threshold = assess_csv(billed().replace("50,0,10", "89,0,10"))
    assert threshold["saving_per_accepted_pct"] == 10
    assert "practical benefit below threshold or undefined" not in threshold["holds"]
    r = assess_csv(billed(n=2, cost=60, failed=True))
    assert r["candidate"]["charge_micros_per_accepted"] == 120
    assert r["candidate"]["seconds_per_accepted"] == 12
    assert r["billing"]["saving_per_accepted_pct"] == pytest.approx(-20)
    assert assess_csv(billed(baseline=0))["billing"]["saving_per_accepted_pct"] is None
    assert assess_csv(billed(failed=True))["billing"]["saving_per_accepted_pct"] is None
    assert assess_csv(billed(cost=0))["billing"]["saving_per_accepted_pct"] == 100


def test_charges_must_be_comparable_and_explicit(tmp_path, capsys):
    path = tmp_path / "pairs.csv"
    for change in ["EUR,125", "usd,125", "USD,12.5", "USD,-1", "USD,", "USD,1,2"]:
        path.write_text(billed().replace("USD,125", change))
        assert json.loads(command(capsys, "pilot", "--csv", path, code=2))["status"] == "blocked"
    path.write_text("\n".join(row.rsplit(",", 2)[0] for row in billed().splitlines()))
    assert json.loads(command(capsys, "pilot", "--csv", path))["billing"] is None
    assert (
        json.loads(command(capsys, "pilot", "--csv", path, "--billed", code=2))["status"]
        == "blocked"
    )


def task(session, start, calls, *, end=None, phase="work"):
    return dict(
        session=session,
        start=start,
        end=start + 1 if end is None else end,
        status="completed",
        role="build",
        model="test",
        effort="high",
        calls=calls,
        activity=[
            dict(
                input=n - 1,
                output=1,
                cached=0,
                tools=1,
                tool_chars=10,
                errors=0,
                updates=0,
                request_chars=4,
                phase=phase,
            )
            for n in calls
        ],
    )


def earlier():
    return [task(f"h{i}", i, [100] * 5) for i in range(20)]


def active():
    t = task("now", 100, [100])
    del t["end"]
    t.update(phase="work", pending_tools=0, status="active", request_sha256="0" * 64)
    return t


def test_replay_cli_freezes_training_and_handles_exclusions(tmp_path, capsys):
    train = earlier()
    targets = [
        task("one", 100, [100] * 5),
        task("two", 200, [100] * 3),
        task("ended", 300, [100]),
        task("done", 400, [100, 100], phase="final"),
        task("overlap", 90, [100] * 6, end=101),
    ]
    args = ["evaluate", "--since-ms", 100, "--at-call", 1, "--minimum-calls", 4]
    for j, rows in enumerate([train, targets]):
        f = tmp_path / f"{j}.json"
        f.write_text(json.dumps({"history": rows}))
        args.extend(["--history", f])
    result = json.loads(command(capsys, *args))
    assert result["training_pool"] == 20 and result["crossing_cutoff"] == 1
    assert result["target_tasks"] == 4 and result["scored"] == 2
    assert result["already_ended"] == result["finishing"] == 1
    assert result["forecasts"]["activity"]["median_remaining_error_pct"] == 50
    assert result["forecasts"]["blended"]["mean_absolute_error_tokens"] == 100
    assert result["forecasts"]["historical"]["within_25_pct_of_total"] == 50
    assert result["p90_coverage_pct"] == dict(tokens=100, calls=100)
    assert result["timing"]["p25"]["false_flags"] == 1
    assert result["timing"]["p25"]["precision_pct"] == 50
    assert result["timing"]["always_stay"]["precision_pct"] is None
    assert "overlap" not in json.dumps(result)
    assert json.loads(command(capsys, *args, "--history", f, code=2))["status"] == "blocked"


def test_no_future_same_session_or_test_window_learning():
    from tokenpak.proxy.context_evaluation import evaluate

    rows = earlier()[:19] + [task("h0", 100, [100, 100]), task("new", 200, [100, 100])]
    frozen = evaluate(rows, at_call=1, minimum_calls=2, since_ms=100)
    assert frozen["status"] == "insufficient_history" and frozen["sparse"] == 2
    walk = evaluate(rows, at_call=1, minimum_calls=2)
    assert walk["scored"] == 1 and walk["sparse"] == 20
    assert evaluate(list(reversed(rows)), at_call=1, minimum_calls=2) == walk
    same = evaluate(
        earlier() + [task("h1", 100, [100, 100])], at_call=1, minimum_calls=2, since_ms=100
    )
    assert same["sparse"] == 1


def test_replay_rejects_mixed_or_malformed_data():
    from tokenpak.proxy.context_evaluation import evaluate

    for changes in [
        dict(model="different"),
        dict(effort="low"),
        dict(activity=[]),
        dict(status="active"),
        dict(start=2, session="h2"),
    ]:
        with pytest.raises(ValueError):
            evaluate(
                earlier() + [dict(task("new", 100, [100] * 5), **changes)],
                at_call=1,
                minimum_calls=2,
            )
    for invalid in [0, False, -1, 10001]:
        with pytest.raises(ValueError):
            evaluate(earlier(), at_call=invalid, minimum_calls=1)


def test_forecast_ties_and_after_cost_threshold():
    from tokenpak.proxy.context_advice import compare_paths
    from tokenpak.proxy.work_outlook import outlook, session_advice

    train = earlier()
    train[-1] = task("unusual", 25, [100] * 18)
    r = outlook(active(), train)
    assert r == outlook(active(), train[::-1])
    assert r["blended_remaining"] == 400
    assert r["peer_sessions"] == 15
    assumptions = dict(
        system=100, history=1100, seed=160, seed_hit=0, read_weight=0.1, preparation=50, recovery=20
    )
    info = session_advice(active(), train, assumptions, verified=True)
    assert info["timing"] == dict(minimum_calls=4, peers=15, sessions=15, peers_reaching_minimum=15)
    assert info["recommendation"] == "consider_handoff"
    concentrated = [dict(row, session="same") for row in train]
    assert (
        session_advice(active(), concentrated, assumptions, verified=True)["reason"]
        == "single_peer_session"
    )
    # At 10% reads, a 30-token warm prefix and 3-token cold prefix tie exactly.
    for weight, first in [(0, None), (0.1, 2), (0.2, 1)]:
        result = compare_paths(
            system=0,
            history=30,
            seed=3,
            seed_hit=0,
            resume_hit=1,
            later_hit=1,
            read_weight=weight,
            preparation=0,
            recovery=0,
            turns=1,
            verified=True,
        )
        assert result["first_favorable_across_cache_range"] == first
        assert (result["recommendation"] == "consider_handoff") == (first == 1)

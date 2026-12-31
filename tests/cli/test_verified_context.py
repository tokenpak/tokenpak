"""Exercise the CLI using real builder output. No provider or fleet access."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone

import pytest

from tokenpak.cli.commands.context import build_context_parser
from tokenpak.proxy.context_advice import compare_paths, forecast
from tokenpak.proxy.reroute import TopicDriftResult, build_reroute_handoff_pak
from tokenpak.services.optimization.verified_context import digest, parse_json, recover, view
from tokenpak.tip.handoff_evidence import verify_handoff


def invoke(*args):
    parser = argparse.ArgumentParser()
    build_context_parser(parser.add_subparsers())
    ns = parser.parse_args([str(x) for x in ("context", *args)])
    return ns.func(ns)


def test_source_round_trip(tmp_path, capsys):
    source = tmp_path / "source"
    text = "ü\r\n" * 150 + "end"
    source.write_bytes(text.encode())
    assert invoke("view", source) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["method"] == "runs"
    assert parse_json(result["body"])["count_then_line"] == [[150, "ü\r\n"], [1, "end"]]
    assert result["before"] == len(text.encode())
    assert invoke("recover", source, "--sha256", result["sha256"], "--body-only") == 0
    assert capsys.readouterr().out == text
    source.write_bytes(b"new private source")
    for op in ("recover", "view"):
        assert invoke(op, source, "--sha256", result["sha256"], "--body-only") == 2
        capture = capsys.readouterr()
        assert not capture.out and "private" not in capture.err


def test_table_and_fallback():
    rows = [{"id": str(100 - i), "v": i, "fixed": "a  b"} for i in range(80)]
    text = json.dumps(rows, indent=2)
    selected = view(text)
    assert selected["method"] == "indexed_table"
    assert parse_json(selected["body"])["records"] == [[r["id"], r["v"]] for r in rows]
    assert recover(text, selected["sha256"]) == text
    for source in (
        text + "\n",
        json.dumps(rows),
        "a\na\n",
        "abc",
        "",
    ):
        assert view(source)["body"] == source
    assert view(text, count=lambda s: 1)["body"] == text
    for indent in (2, 4):
        src = json.dumps({"a  b": [True, None, 1.0, "A  B"]}, indent=indent)
        item = view(src)
        assert item["method"] == f"json_indent_{indent}"
        assert json.dumps(parse_json(item["body"]), indent=indent) == src


def test_select_order_and_types():
    source = '[{"k":"","v":"root"},{"k":"1","v":"01"},{"k":1,"v":2}]'
    contract = {"id": "k", "field": "v", "keys": [1, "", "1"]}
    output = view(source, mode="select", contract=contract)
    assert output["scope"] == "partial"
    assert parse_json(output["body"])["records"] == [[1, 2], ["", "root"], ["1", "01"]]
    assert (
        parse_json(view(source, mode="select", contract=dict(contract, output="pairs"))["body"])
        == parse_json(output["body"])["records"]
    )
    values = view(source, mode="select", contract=dict(contract, output="values"))
    assert parse_json(values["body"]) == [2, "root", "01"]
    text = 'k,v,ignore\r\n1,"a,b",hidden\r\n2,"multi\nline",hidden\r\n'
    selected = view(text, mode="select", contract=dict(contract, keys=[2, 1]))
    assert parse_json(selected["body"])["records"] == [["2", "multi\nline"], ["1", "a,b"]]
    assert "hidden" not in selected["body"]


@pytest.mark.parametrize(
    "indent,method", [(None, "indexed_compact"), (2, "indexed_table"), (4, "indexed_indent_4")]
)
def test_table_variants_preserve_scalar_types(indent, method):
    rows = [
        {"row": j, "common": "repeating long label", "flag": True if j % 2 else 1, "unused": None}
        for j in range(50)
    ]
    text = json.dumps(rows, indent=indent, separators=(",", ":") if indent is None else None)
    result = view(text)
    assert result["method"] == method
    data = parse_json(result["body"])
    assert data["constant"] == {"common": "repeating long label", "unused": None}
    assert data["fields"] == ["row", "flag"]
    assert type(data["records"][0][1]) is int
    assert data["records"][1][1] is True


@pytest.mark.parametrize("end", ["\n", "\r\n", ""])
def test_search_hits_keep_source_order(end):
    path = "C:\\repo\\src\\under_test.py"
    lines = [f"{path}:{i}:left: right" for i in range(20)]
    lines += ["src/test.ts:2:ok", lines[2]]
    text = (end or "\n").join(lines) + end
    result = view(text)
    assert result["method"] == "search_hits"
    assert result["body"].count("file: " + path + "\n") == 2
    assert result["body"].endswith("2:left: right" + end)
    assert view(text + "\nunrecognised")["body"] == text + "\nunrecognised"


def test_exact_nested_rows():
    rows = [
        {"seq": i, "rate": -0.0 if i % 2 else 0.0, "nested": {"label": [True if i % 2 else 1]}}
        for i in range(50)
    ]
    result = view(json.dumps(rows, separators=(",", ":")))
    assert result["method"] == "indexed_compact"
    records = parse_json(result["body"])["records"]
    assert type(records[0][2]["label"][0]) is int
    assert records[1][2]["label"][0] is True
    assert str(records[1][1]) == "-0.0"


def test_csv_and_key_value_round_trips():
    text = "item,region,description\r\n" + "".join(
        f'{n},constant-region-name,"a,b"\r\n' for n in range(50)
    )
    for src in (text, text[:-2]):
        result = view(src)
        assert result["method"] == "csv_table"
        data = parse_json(result["body"])
        assert data["constant"]["description"] == "a,b"
        assert data["records"][12] == ["12"]
    for src in (
        text + "bad",
        text.replace("region", "item", 1),
        text.replace('"a,b"', '"unfinished', 1),
    ):
        assert view(src)["body"] == src
    logs = "\n".join(
        f"2026-01-01T01:02:{i:02}Z INFO source=worker-east-1 retry=no tag={i}" for i in range(50)
    )
    result = view(logs)
    assert result["method"] == "log_table"
    assert parse_json(result["body"])["records"][0][1] == "0"
    for bad in (
        logs.replace("tag=", "source=", 1),
        logs.replace("retry=no", "retry=no reason=other", 1),
    ):
        assert view(bad)["body"] == bad


@pytest.mark.parametrize(
    "text",
    [
        '[{"k":1,"v":false,"v":true}]',
        '[{"k":true,"v":"x"}]',
        '[{"k":1,"v":"x"},{"k":1,"v":"x"}]',
        '[{"k":1,"v":NaN}]',
        '[{"k":1,"v":1e999}]',
        "k,k,v\n1,2,3",
        "k,v\n1,2,3",
        "k,v\n2,3",
        "k,v\n1",
        "k,v\n1,2\n1,3",
    ],
)
def test_ambiguous_data(text):
    with pytest.raises(ValueError):
        view(text, mode="select", contract={"id": "k", "field": "v", "keys": [1]})


def test_missing_selection_does_not_leak(tmp_path, capsys):
    source = tmp_path / "source"
    source.write_text("k,v\n1,private")
    contract = tmp_path / "contract"
    contract.write_text('{"id":"k","field":"v","keys":[2]}')
    assert invoke("view", source, "--mode", "select", "--contract", contract) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "blocked", "operation": "view"}
    assert invoke("view", source, "--contract", contract) == 2


@pytest.mark.parametrize(
    "mode,src",
    [
        ("errors", "INFO fine\nERROR 14\n  trace"),
        ("errors", "INFO pass"),
        ("build", "FAILED test\nnew line"),
        ("changes", "untracked"),
    ],
)
def test_unknown_format(mode, src):
    with pytest.raises(ValueError):
        view(src, mode=mode)


def test_numbered_failures():
    for level, mode in (("ERROR", "errors"), ("FAILED", "build")):
        source = f"INFO OK\n{level} a\n{level} b"
        assert parse_json(view(source, mode=mode)["body"])["line_then_message"] == [
            [2, f"{level} a"],
            [3, f"{level} b"],
        ]


def test_git_ranges():
    patch = (
        "diff --git a/one b/one\nindex 321..123 100644\n--- a/one\n+++ b/one\n"
        "@@ -1,2 +1,2 @@ function\n line\n-old\n+new\n"
        "diff --git a/two b/two\nnew file mode 100644\n--- /dev/null\n+++ b/two\n"
        "@@ -0,0 +1 @@\n+line\n"
    )
    files = parse_json(view(patch, mode="changes")["body"])["files"]
    assert files[0]["hunks"] == [[5, "@@ -1,2 +1,2 @@ function"]]
    assert files[0]["removed"] == files[0]["added"] == 1
    assert files[1]["line"] == 9 and files[1]["kind"] == "added"
    for invalid in (patch[:-6], patch.replace("+++ b/one", "+++ b/two"), patch * 2):
        with pytest.raises(ValueError):
            view(invalid, mode="changes")


SCOPE = dict(workspace="alpha", session="sess", revision="42")
FACT = "REV-1 use version 42"


def fixture(answer=FACT, request="continue"):
    pak, _ = build_reroute_handoff_pak(
        {
            "messages": [
                {"role": "assistant", "content": answer},
                {"role": "user", "content": request},
            ]
        },
        session_id="sess",
        model="fixture",
        tokens_shed=5000,
        savings_usd=0,
        topic_drift=TopicDriftResult(score=0.1, label="on_topic", reason="test"),
    )
    wire = json.dumps(pak)
    manifest = dict(
        **SCOPE,
        sha256=digest(wire),
        required={"REV-1": digest(FACT)},
        expires=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    )
    return wire, manifest


@pytest.mark.parametrize("state", [FACT, "missing"])
def test_metadata_request_tail_blocks_conflicts_before_recovery(state):
    request = "x" * 1001 + "\n- REV-1 use version 43"
    wire, m = fixture(state, request)
    pak = json.loads(wire)
    assert "version 43" not in pak["summary"]
    assert pak["reroute_metadata"]["candidates"] == [request]
    with pytest.raises(ValueError, match="conflicting evidence"):
        verify_handoff(wire, m, **SCOPE, lookup=lambda key: pytest.fail("premature lookup"))

    wire, m = fixture(state, "x" * 1001 + "\n" + FACT)
    if state == FACT:
        assert verify_handoff(wire, m, **SCOPE)["recovered"] == []
    else:
        with pytest.raises(ValueError, match="missing evidence"):
            verify_handoff(wire, m, **SCOPE)


def test_requests_to_choose_from_block_conflicts():
    wire, m = fixture(FACT, "Write a poem about rain\n" + "x" * 1001 + "\n- REV-1 use version 43")
    pak = json.loads(wire)
    pak["reroute_metadata"].update(
        next_task="", candidates=["Write a poem\n- REV-1 use version 43"]
    )
    for candidates, error in (
        (None, "conflicting evidence"),
        ("text", "invalid"),
        ([1], "invalid"),
    ):
        if candidates is not None:
            pak["reroute_metadata"]["candidates"] = candidates
        wire = json.dumps(pak)
        with pytest.raises(ValueError, match=error):
            verify_handoff(wire, {**m, "sha256": digest(wire)}, **SCOPE)


def test_recover_omissions_only():
    records = dict(**SCOPE, facts={"REV-1": FACT})
    wire, m = fixture("nothing here")
    with pytest.raises(ValueError):
        verify_handoff(wire, m, **SCOPE)
    result = verify_handoff(wire, m, **SCOPE, records=records)
    assert result == {"status": "verified", "facts": records["facts"], "recovered": ["REV-1"]}
    with pytest.raises(ValueError):
        verify_handoff(wire, m, **SCOPE, records=dict(records, revision="yesterday"))
    wire, m = fixture("REV-1 use version 43")
    with pytest.raises(ValueError):
        verify_handoff(wire, m, **SCOPE, records=records)
    wire, m = fixture("REV-1: use version 43")
    with pytest.raises(ValueError):
        verify_handoff(wire, m, **SCOPE, records=records)


def test_scope_time_conflicts_and_digest():
    wire, m = fixture()
    assert verify_handoff(wire, m, **SCOPE)["recovered"] == []
    for key in SCOPE:
        with pytest.raises(ValueError):
            verify_handoff(wire, m, **dict(SCOPE, **{key: "other"}))
    for invalid in (
        dict(m, required={}),
        dict(m, expires="2000-01-01T00:00:00Z"),
        dict(m, sha256=""),
    ):
        with pytest.raises(ValueError):
            verify_handoff(wire, invalid, **SCOPE)
    for key, bad in [
        ("summary", "changed"),
        ("status", "confirmed"),
        ("privacy", {}),
        ("relationships", dict(conflicts_with=["x"])),
        ("revision", "old"),
    ]:
        changed = json.dumps(dict(json.loads(wire), **{key: bad}))
        with pytest.raises(ValueError):
            verify_handoff(changed, dict(m, sha256=digest(changed)), **SCOPE)
    pak = json.loads(wire)
    pak["summary"] += "\n- " + FACT
    pak["source"]["source_hash"] = digest(pak["summary"])
    changed = json.dumps(pak)
    with pytest.raises(ValueError):
        verify_handoff(changed, dict(m, sha256=digest(changed)), **SCOPE)


def test_request_cannot_establish_a_fact():
    wire, m = fixture("missing")
    pak = json.loads(wire)
    pak["summary"] += "\nRecent established state:\n- " + FACT
    pak["source"]["source_hash"] = digest(pak["summary"])
    changed = json.dumps(pak)
    trusted = dict(m, sha256=digest(changed))
    with pytest.raises(ValueError):
        verify_handoff(changed, trusted, **SCOPE)
    records = dict(**SCOPE, facts={"REV-1": FACT})
    assert verify_handoff(changed, trusted, **SCOPE, records=records)["recovered"] == ["REV-1"]


ASSUMPTIONS = dict(
    system=1000,
    history=9000,
    seed=1000,
    turns=4,
    resume_hit=1,
    seed_hit=0,
    later_hit=1,
    read_weight=0.1,
    preparation=100,
    recovery=0,
)


def test_cache_break_even():
    result = compare_paths(**ASSUMPTIONS)
    assert result["break_even_read_weight"] == pytest.approx(2100 / 34000)
    assert result["projected_benefit_at_weight"] == "above"
    fixed = compare_paths(**dict(ASSUMPTIONS, resume_hit=0, seed_hit=0, later_hit=0))
    assert (
        fixed["break_even_read_weight"] is None and fixed["projected_benefit_at_weight"] == "always"
    )
    inverse = compare_paths(**dict(ASSUMPTIONS, history=500, turns=1, resume_hit=0, seed_hit=1))
    assert inverse["break_even_read_weight"] == pytest.approx(0.7)
    assert inverse["projected_benefit_at_weight"] == "below"
    assert result["resume"] == 4000 and result["handoff"] == 2700
    assert result["first_favorable_turn"] == 3 and result["projected_savings"] == 1300
    assert result["recommendation"] == "continue"
    assert result["reason"] == "unverified_evidence"
    sensitive = compare_paths(**dict(ASSUMPTIONS, turns=2, later_hit=0), verified=True)
    assert sensitive["first_hit_range"][0] > 0
    assert sensitive["cache_range"][0] < 0
    assert sensitive["reason"] == "cache_sensitive" and sensitive["recommendation"] == "continue"
    assert compare_paths(**ASSUMPTIONS, verified=True)["recommendation"] == "consider_handoff"
    for changes in (dict(recovery=5000), dict(read_weight=0), dict(turns=1, seed_hit=1)):
        assert (
            compare_paths(**dict(ASSUMPTIONS, **changes), verified=True)["recommendation"]
            == "continue"
        )
    for changes in (
        dict(later_hit=-0.1),
        dict(recovery=True),
        dict(turns=0),
        dict(read_weight=1.1),
    ):
        with pytest.raises(ValueError):
            compare_paths(**dict(ASSUMPTIONS, **changes))


def test_advice_requires_actual_evidence(tmp_path, capsys):
    wire, m = fixture()
    settings = tmp_path / "settings"
    settings.write_text(json.dumps(ASSUMPTIONS))
    pak = tmp_path / "pak"
    pak.write_bytes(wire.encode())
    manifest = tmp_path / "manifest"
    manifest.write_text(json.dumps(m))
    args = [
        "--pak",
        pak,
        "--manifest",
        manifest,
        "--workspace",
        "alpha",
        "--revision",
        "42",
        "--session",
        "sess",
    ]
    assert invoke("advise", settings) == 0
    assert json.loads(capsys.readouterr().out)["recommendation"] == "continue"
    assert invoke("verify", *args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "verified"
    assert invoke("advise", settings, *args) == 0
    assert json.loads(capsys.readouterr().out)["recommendation"] == "consider_handoff"
    settings.write_text(json.dumps(dict(ASSUMPTIONS, verified=True)))
    assert invoke("advise", settings) == 2
    assert "blocked" in capsys.readouterr().out


@pytest.mark.parametrize("active,prior", [("x", digest("x")), (digest("x"), "x")])
def test_forecast_excludes_exported_same_session(active, prior):
    current = dict(role="test", session=active, model="m", effort="e", start=100, calls=[20])
    history = [
        dict(current, session=prior, start=i, end=i + 1, calls=[10, 1000]) for i in range(20)
    ]
    assert forecast(current, history) == forecast(current, [])
    other = [dict(row, session=digest(str(i))) for i, row in enumerate(history)]
    assert forecast(current, history + other) == forecast(current, other)
    assert forecast(current, other)["neighbors"] == 20


def test_forecast_history_is_point_in_time():
    current = dict(role="test", session="x", model="m", effort="e", start=100, calls=[20])
    prior = [dict(current, session=str(i), start=1, end=10, calls=[10, 10 + i]) for i in range(26)]
    res = forecast(current, prior)
    assert res["neighbors"] == 25 and res["prefix"]["p90"] == 86
    assert res["recent_pace"] == res["prefix"]
    assert res["reserve"] == max(res["engine_p90"], 86)
    assert res["historical_median"] == {"remaining": 23, "total": 43}
    assert res["reserve_to_median"] == round(res["reserve"] / 43, 3)
    assert forecast(current, prior[:19])["status"] == "insufficient_history"
    assert (
        forecast(
            current,
            prior
            + [
                dict(prior[0], **kwargs)
                for kwargs in ({"session": "x"}, {"end": 100}, {"model": "y"}, {"effort": "other"})
            ],
        )
        == res
    )
    with pytest.raises(ValueError):
        forecast(current, prior + prior)
    with pytest.raises(ValueError):
        forecast(dict(current, calls=[0]), prior)


def test_v1_handoff_evidence_reader_refuses_authorization_control_and_withdrawals():
    """Older v1 handoff_evidence reader fails closed on authorization-bearing handoffs."""
    wire, manifest = fixture(FACT, "continue")
    pak = json.loads(wire)
    pak["authorization_control"] = {
        "schema_version": 1,
        "required_capability": "tokenpak.handoff.authorization_record.v1",
        "requires_host_policy_check": True,
        "restriction_present": True,
        "grants_transferred": False,
        "history_digest": "0" * 64,
    }
    controlled_wire = json.dumps(pak)
    with pytest.raises(ValueError, match="unsupported authorization control"):
        verify_handoff(controlled_wire, {**manifest, "sha256": digest(controlled_wire)}, **SCOPE)

    # A handoff carrying an authorization withdrawal/change also refuses v1 load.
    withdrawn_pak, _ = build_reroute_handoff_pak(
        {
            "messages": [
                {"role": "user", "content": "You may deploy to production."},
                {"role": "assistant", "content": FACT},
                {"role": "user", "content": "I withdraw permission to deploy to production."},
            ]
        },
        session_id="sess",
        model="fixture",
        tokens_shed=5000,
        savings_usd=0,
        topic_drift=TopicDriftResult(score=0.1, label="on_topic", reason="test"),
    )
    withdrawn_wire = json.dumps(withdrawn_pak)
    with pytest.raises(ValueError, match="policy-aware v2 reader"):
        verify_handoff(withdrawn_wire, {**manifest, "sha256": digest(withdrawn_wire)}, **SCOPE)

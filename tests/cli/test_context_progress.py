"""Progress, storage, cache sensitivity and signed receipt contract tests."""

from __future__ import annotations

import argparse
import base64
import json
from datetime import datetime, timedelta, timezone

import pytest

from tokenpak.cli.commands.context import build_context_parser
from tokenpak.proxy.context_advice import view
from tokenpak.proxy.context_recovery import cache_guard, recall, remember
from tokenpak.proxy.session_progress import read_tasks
from tokenpak.proxy.work_outlook import outlook, session_advice
from tokenpak.services.optimization.verified_context import digest
from tokenpak.tip.manifest_trust import authenticated_manifest


def cli(capsys, *args, code=0):
    parser = argparse.ArgumentParser()
    build_context_parser(parser.add_subparsers())
    opts = parser.parse_args(["context", *map(str, args)])
    assert opts.func(opts) == code
    return json.loads(capsys.readouterr().out)


def event(kind, tag, **data):
    return (
        json.dumps(
            {"timestamp": "2026-01-01T00:00:00Z", "type": kind, "payload": dict(data, type=tag)}
        ).encode()
        + b"\n"
    )


def usage(n):
    return event(
        "event_msg",
        "token_count",
        info={
            "total_token_usage": {
                "input_tokens": 90 * n,
                "cached_input_tokens": 45 * n,
                "output_tokens": 10 * n,
            }
        },
    )


def output(msg):
    return [
        event("response_item", "custom_tool_call", call_id="id", name="exec"),
        event(
            "response_item",
            "custom_tool_call_output",
            call_id="id",
            output=[{"type": "output_text", "text": msg}],
        ),
    ]


REQUEST = "Run both checks. Do not report success until they pass."
PLAN = {
    "session": "s1",
    "start": 1767225600000,
    "request_sha256": digest(REQUEST),
    "milestones": [
        dict(id="a", weight=3, pass_line="A passed", reopen_line="A failed"),
        dict(id="b", weight=1, pass_line="B passed", reopen_line="B failed"),
    ],
}


def sample():
    return [
        event("session_meta", None, id="s1"),
        usage(7),
        event("event_msg", "task_started", turn_id="t"),
        event("turn_context", None, model="example", effort="high"),
        event("response_item", "message", role="user", content=[{"text": REQUEST}]),
        event(
            "response_item",
            "message",
            role="assistant",
            phase="commentary",
            content=[{"text": "B passed"}],
        ),
        event("response_item", "function_call_output", call_id="orphan", output="B passed"),
        *output("A passed\nunrelated test result"),
        usage(8),
        usage(8),
    ]


def current(*extra, plan=PLAN):
    return list(read_tasks(sample() + list(extra), role="test", plan=plan))[-1]


def cohort(t, count=22):
    return [
        dict(
            t,
            status="completed",
            session=f"prior-{j}",
            start=1,
            end=100,
            calls=[100] + [100] * (5 + j % 4),
            activity=t["activity"] * (6 + j % 4),
        )
        for j in range(count)
    ]


def test_active_and_reopened_progress():
    t = current()
    assert t["calls"] == [100]
    assert t["progress"]["weighted_percent"] == 75
    assert t["progress"]["observed"] == ["a"]
    assert t["progress"]["outstanding"] == ["b"]
    assert REQUEST not in json.dumps(t)
    assert current(*output("A failed"))["progress"]["weighted_percent"] == 0
    assert current(*output("B passed"))["progress"]["weighted_percent"] == 100
    assert current(*output("B passed later"))["progress"]["weighted_percent"] == 75
    assert current(*output("2 failed"))["phase"] == "repair"


def test_reject_ambiguous_or_stale_plan():
    for plan in [
        dict(PLAN, start=99),
        dict(PLAN, session="s2"),
        dict(PLAN, request_sha256="stale"),
        dict(PLAN, milestones=PLAN["milestones"] * 2),
    ]:
        with pytest.raises(ValueError):
            current(plan=plan)
    with pytest.raises(ValueError):
        current(event("response_item", "message", role="user", content="change scope"))
    with pytest.raises(ValueError):
        current(usage(1))
    with pytest.raises(ValueError):
        current(event("turn_context", None, model="different", effort="high"))
    assert not list(read_tasks(sample() + [event("event_msg", "turn_aborted")], role="test"))


def test_history_only_admits_eligible_peers():
    t = current()
    earlier = cohort(t)
    result = outlook(t, earlier)
    assert result["remaining_calls"] == dict(p25=5, p50=6, p75=7, p90=8)
    assert result["estimated_total"] == 700
    assert result["linear_scenario"] == dict(remaining_calls=1, remaining_tokens=34)
    assert result["cache_read_share"] == 0.5
    assert outlook(t, earlier[:19])["status"] == "insufficient_history"
    assert (
        outlook(
            t,
            earlier
            + [
                dict(earlier[0], **kw)
                for kw in [
                    dict(session="s1"),
                    dict(session=digest("s1")),
                    dict(end=t["start"]),
                    dict(model="else"),
                    dict(effort="low"),
                ]
            ],
        )
        == result
    )
    with pytest.raises(ValueError):
        outlook(t, earlier + earlier)


@pytest.mark.parametrize("duplicate", [False, True])
def test_raw_and_exported_peer_cannot_inflate_handoff_support(duplicate):
    from tokenpak.proxy.context_advice import forecast
    from tokenpak.proxy.context_evaluation import evaluate
    from tokenpak.proxy.forecast_selection import Selector

    t = current()
    peer = [dict(row, session="peer", start=i + 1) for i, row in enumerate(cohort(t, 20))]
    mixed = peer[:10] + [
        dict(row, session=digest("peer")) for row in (peer[:10] if duplicate else peer[10:])
    ]
    expected = outlook(t, peer)
    assert expected["peer_sessions"] == 1
    for attempt in (
        lambda: outlook(t, mixed),
        lambda: forecast(t, mixed),
        lambda: session_advice(t, mixed, {}, verified=True),
        lambda: evaluate(mixed, at_call=1, minimum_calls=2),
        lambda: Selector(mixed).select(t, expected),
    ):
        with pytest.raises(ValueError, match="mixed raw and exported"):
            attempt()


def test_session_handoff_holds():
    t = current()
    hist = cohort(t)
    settings = dict(
        system=100, history=1100, seed=160, seed_hit=0, read_weight=0.1, preparation=50, recovery=0
    )
    assert session_advice(t, hist, settings, verified=False)["reason"] == "unverified_evidence"
    # Even when every empirical horizon suggests a switch, an almost
    # complete plan makes it uneconomic at the one-call horizon.
    r = session_advice(t, hist, settings, verified=True)
    assert r["scenarios"]["p25"]["recommendation"] == "consider_handoff"
    assert r["scenarios"]["plan"]["recommendation"] == "continue"
    assert r["recommendation"] == "continue"
    expensive = dict(settings, history=10000)
    assert session_advice(t, hist, expensive, verified=True)["recommendation"] == "consider_handoff"
    for failure in ("A failed", "A failed\nA passed", "A passed\nA failed"):
        still_open = current(*output(failure), *output("30 passed"))
        assert still_open["progress"]["reopened"] == ["a"]
        assert still_open["progress"]["completed_weight"] == 0
        blocked = session_advice(still_open, hist, expensive, verified=True)
        assert blocked["reason"] == "milestone_reopened" and blocked["recommendation"] == "continue"
        repaired = current(*output(failure), *output("A passed"))
        assert repaired["progress"]["reopened"] == []
        assert (
            session_advice(repaired, hist, expensive, verified=True)["recommendation"]
            == "consider_handoff"
        )
    for other, reason in [
        (current(*output("B passed")), "checks_satisfied"),
        (current(*output("2 failed")), "repair_in_progress"),
        (current(event("response_item", "function_call", call_id="q")), "pending_tools"),
        (
            current(event("response_item", "message", role="assistant", phase="final_answer")),
            "finishing",
        ),
        (dict(t, changed=True), "scope_changed"),
    ]:
        answer = session_advice(other, hist, expensive, verified=True)
        assert answer["recommendation"] == "continue" and answer["reason"] == reason
    with pytest.raises(ValueError):
        session_advice(t, hist, dict(settings, turns=10), verified=True)


def test_cli_explicit_session(tmp_path, capsys):
    log = tmp_path / "native.jsonl"
    log.write_bytes(b"".join(sample()))
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(PLAN))
    opts = ["--log", log, "--role", "test", "--plan", plan]
    answer = cli(capsys, "progress", *opts)
    assert answer["progress"]["observed"] == ["a"] and answer["status"] == "insufficient_history"
    log.write_bytes(log.read_bytes() + event("event_msg", "task_complete", turn_id="t"))
    assert cli(capsys, "progress", *opts)["status"] == "no_active_task"
    history = cli(capsys, "history", "--role", "test", "--log", log)
    assert history["history"][0]["session"] == digest("s1")
    assert REQUEST not in json.dumps(history)


SCOPE = {"workspace": "work", "session": "s1", "revision": "r1", "recipient": "client"}


def test_lookup_and_expiration(tmp_path, monkeypatch):
    db = tmp_path / "local.db"
    clock = [1000.0]
    monkeypatch.setattr("time.time", lambda: clock[0])
    text = "skip\ntarget A\ntarget B\nfinal"
    ref = remember(db, SCOPE, text, ttl=2)
    assert json.loads(recall(db, SCOPE, ref, match="target")["body"]) == [
        [2, "target A"],
        [3, "target B"],
    ]
    assert json.loads(recall(db, SCOPE, ref, lines="4:4")["body"]) == [[4, "final"]]
    for k in SCOPE:
        with pytest.raises(ValueError):
            recall(db, dict(SCOPE, **{k: "other"}), ref, lines="1:1")
    for kwargs in (
        dict(match="missing"),
        dict(lines="0:2"),
        dict(match="target", limit=3),
        dict(lines="1:3", match="skip"),
    ):
        with pytest.raises(ValueError):
            recall(db, SCOPE, ref, **kwargs)
    clock[0] = 1002.0
    with pytest.raises(ValueError):
        recall(db, SCOPE, ref, lines="1:1")


def test_selector_after_source_is_gone(tmp_path, capsys):
    db = tmp_path / "local.db"
    source = tmp_path / "data.csv"
    source.write_bytes(b"k,v,unused\n1,ok,secret\n2,other,secret")
    query = tmp_path / "query"
    scope = tmp_path / "scope"
    scope.write_text(json.dumps(SCOPE))
    query.write_text(json.dumps(dict(id="k", field="v", keys=[1])))
    opts = ["--scope", scope, "--store", db]
    saved = cli(capsys, "view", source, "--mode", "select", "--contract", query, *opts)
    assert "secret" not in json.dumps(saved)
    source.write_bytes(b"unrelated")
    query.write_text(json.dumps(dict(id="k", field="v", keys=[2])))
    result = cli(capsys, "recall", "--ref", saved["reference"], "--contract", query, *opts)
    assert json.loads(result["body"])["records"] == [["2", "other"]]
    assert result["sha256"] == saved["sha256"]


def test_cache_discount_changes_selection():
    src = "long line\n" * 100
    encoded = view(src, count=len)
    cold = cache_guard(src, encoded, cached_tokens=0, read_weight=0)
    hot = cache_guard(src, encoded, cached_tokens=len(src), read_weight=0)
    assert hot["body"] == src and hot["preserve_prefix"]
    assert cold["smaller"] and not cold["preserve_prefix"]
    with pytest.raises(ValueError):
        cache_guard(src, encoded, cached_tokens=len(src) + 1, read_weight=0.1)


def test_pinned_receiver_and_revocation():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    signer = Ed25519PrivateKey.generate()
    now = datetime.now(timezone.utc)
    manifest = dict(
        profile="tokenpak.local.handoff.v1",
        recipient="client",
        issuer="trusted",
        sha256=digest("artifact"),
        issued=(now - timedelta(seconds=1)).isoformat(),
        expires=(now + timedelta(seconds=60)).isoformat(),
    )
    wire = json.dumps(manifest)
    signature = base64.b64encode(signer.sign(wire.encode())).decode()
    trust = {
        "issuers": {"trusted": base64.b64encode(signer.public_key().public_bytes_raw()).decode()},
        "revoked": [],
    }

    def check(text, recipient="client", registry=trust):
        return authenticated_manifest(
            text, signature=signature, trust=registry, recipient=recipient
        )

    assert check(wire) == manifest
    with pytest.raises(ValueError):
        check(wire + " ")
    with pytest.raises(ValueError):
        check(wire, "wrong")
    with pytest.raises(ValueError):
        check(wire, registry=dict(trust, revoked=[manifest["sha256"]]))


def test_signed_store_recovery_cli(tmp_path, capsys):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from tokenpak.proxy.reroute import TopicDriftResult, build_reroute_handoff_pak

    def write(name, value):
        path = tmp_path / name
        path.write_bytes(json.dumps(value).encode())
        return path

    pak, _ = build_reroute_handoff_pak(
        {
            "messages": [
                {"role": "assistant", "content": "Sample"},
                {"role": "user", "content": "Next"},
            ]
        },
        session_id=SCOPE["session"],
        model="test",
        tokens_shed=9000,
        savings_usd=0,
        topic_drift=TopicDriftResult(score=0.1, label="on_topic", reason="test"),
    )
    db = tmp_path / "store.sqlite"
    fact = "D1 keep current format"
    ref = remember(db, SCOPE, "unrelated\n" + fact)
    now = datetime.now(timezone.utc)
    manifest = dict(
        SCOPE,
        profile="tokenpak.local.handoff.v1",
        issuer="issuer",
        sha256=digest(json.dumps(pak)),
        issued=(now - timedelta(seconds=1)).isoformat(),
        expires=(now + timedelta(minutes=10)).isoformat(),
        required={"D1": digest(fact)},
        references={"D1": ref},
    )
    signer = Ed25519PrivateKey.generate()
    public = base64.b64encode(signer.public_key().public_bytes_raw()).decode()
    signature = tmp_path / "signature"
    signature.write_bytes(base64.b64encode(signer.sign(json.dumps(manifest).encode())))
    args = [
        "verify",
        "--pak",
        write("pak", pak),
        "--manifest",
        write("manifest", manifest),
        "--session",
        SCOPE["session"],
        "--workspace",
        SCOPE["workspace"],
        "--revision",
        SCOPE["revision"],
    ]
    assert cli(capsys, *args, code=2)["status"] == "blocked"
    args += [
        "--signature",
        signature,
        "--recipient",
        SCOPE["recipient"],
        "--trust",
        write("registry", dict(issuers={"issuer": public}, revoked=[])),
    ]
    assert cli(capsys, *args, code=2)["status"] == "blocked"
    result = cli(capsys, *args, "--fact-store", db)
    assert result == dict(status="verified", trust="signed", recovered=["D1"], facts={"D1": fact})
    signature.write_text("changed")
    assert cli(capsys, *args, "--fact-store", db, code=2)["status"] == "blocked"


def test_pointer_preserves_number_tokens_in_scalars_and_subtrees(tmp_path):
    db = tmp_path / "storage"
    nested = '{"n":[9007199254740993.0,1e-400,-0,2.5000E+07,"1e-400",true,null]}'
    ref = remember(db, SCOPE, '{"hidden":0,"visible":' + nested + "}")
    assert recall(db, SCOPE, ref, pointer="/visible")["body"] == nested
    for idx, token in enumerate(("9007199254740993.0", "1e-400", "-0", "2.5000E+07", '"1e-400"')):
        assert recall(db, SCOPE, ref, pointer=f"/visible/n/{idx}")["body"] == token
    with pytest.raises(ValueError, match="limit"):
        recall(db, SCOPE, ref, pointer="/visible/n/0", limit=5)
    for invalid in ('{"n":1,"n":2}', '{"n":NaN}', '{"n":Infinity}'):
        with pytest.raises(ValueError):
            recall(db, SCOPE, remember(db, SCOPE, invalid), pointer="/n")


def test_pointer_preserves_deep_containers_and_empty_siblings(tmp_path):
    db = tmp_path / "storage"
    for nested in ("[" * 450 + "1" + "]" * 450, '{"k":' * 450 + "1e-400" + "}" * 450):
        subtree = "[{},[]," + nested + ',{"a":[false,{},null]}]'
        ref = remember(db, SCOPE, '{"result":' + subtree + "}")
        assert recall(db, SCOPE, ref, pointer="/result")["body"] == subtree


def test_pointer_reads_one_nested_value(tmp_path):
    db = tmp_path / "storage"
    ref = remember(db, SCOPE, '[{"a/b":{"~key":"value"},"private":"other"}]')
    assert recall(db, SCOPE, ref, pointer="/0/a~1b/~0key")["body"] == '"value"'
    for pointer in ("", "/00", "/1", "/0/a~2b", "0", "/-1"):
        with pytest.raises(ValueError):
            recall(db, SCOPE, ref, pointer=pointer)


def test_pilot_counts_retries_once_and_holds_internal_receipts(tmp_path, capsys):
    from tokenpak.proxy.context_pilot import COLUMNS

    control = (
        "internal,t1,task,lookup,m,high,c,cold,raw,control,control,0,1,1,1,0,300,100,30,0,20,1"
    )
    candidate = (
        "internal,t1,task,lookup,m,high,c,cold,raw,control,candidate,0,1,1,0,0,150,50,20,45,10,1"
    )
    path = tmp_path / "pairs.csv"
    records = "\n".join([",".join(COLUMNS), control, candidate])
    path.write_text(records)
    result = cli(capsys, "pilot", "--csv", path)
    assert result["control"]["raw_per_accepted"] == 350
    assert result["candidate"]["raw_per_accepted"] == 180
    assert result["status"] == "held" and not result["validated"]
    assert "paired correctness regression" in result["holds"]
    for bad in (
        records + "\n" + candidate,
        records.replace("internal", "external"),
        records.replace("150,50", "10,50"),
    ):
        path.write_text(bad)
        assert cli(capsys, "pilot", "--csv", path, code=2)["status"] == "blocked"

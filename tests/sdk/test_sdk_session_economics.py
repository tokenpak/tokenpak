# SPDX-License-Identifier: Apache-2.0
"""Test the actual token and cost inputs to session-switch advice, offline."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tokenpak import count_tokens, evaluate_reroute
from tokenpak.models._pricing import RateBand
from tokenpak.models._registry import ModelInfo
from tokenpak.proxy.reroute import (
    RerouteConfig,
    TopicDriftResult,
    build_reroute_handoff_pak,
    decompose_request_tokens,
    load_reroute_config,
    scan_recent_reroute_opportunities,
)
from tokenpak.sdk import parse_reroute_headers


def test_nested_tools_system_role_and_tool_history_are_counted():
    call = {
        "name": "find",
        "description": "search source files",
        "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}}},
    }
    system = "Only edit public methods."
    question = {"role": "user", "content": "What broke?"}
    tools = [{"type": "function", "function": call}]
    openai = {"tools": tools, "messages": [{"role": "system", "content": system}, question]}
    anthropic = {
        "system": system,
        "tools": [
            {
                "name": call["name"],
                "description": call["description"],
                "input_schema": call["parameters"],
            }
        ],
        "messages": [question],
    }
    reference = decompose_request_tokens(anthropic)
    assert reference[0] > count_tokens(system)
    assert reference == decompose_request_tokens(openai)
    openai["messages"].insert(
        1,
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"function": {"arguments": "pattern " * 200}}],
        },
    )
    assert decompose_request_tokens(openai)[1] >= count_tokens("pattern " * 200)
    anthropic["messages"].insert(
        0,
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "name": "find", "input": {"pattern": "pattern " * 200}}
            ],
        },
    )
    assert decompose_request_tokens(anthropic)[1] >= count_tokens("pattern " * 200)


def test_prices_each_path_and_turn_at_its_own_catalog_band(monkeypatch):
    band = RateBand("long", 5, 10, "fixture", "https://example.test", min_input_tokens=1000)
    pricing = ModelInfo("coding-model", "test", 1, 1, 2, rate_bands=(band,))
    monkeypatch.setattr("tokenpak.models.get_pricing", lambda _: pricing)
    config = RerouteConfig(
        min_history_tokens=1, min_handoff_tokens=0, handoff_compression_ratio=0.1
    )
    decision = evaluate_reroute(
        {"model": "coding-model", "max_tokens": 20},
        cache_state_override="cold",
        history_tokens_override=900,
        system_tokens_override=30,
        current_turn_tokens_override=40,
        config=config,
        horizon_turns_override=2,
        include_handoff=False,
    )
    assert decision.output_tokens_p50 == 20
    # Initially both requests use the base price. Only continuing crosses the
    # long-input threshold once the prior output and follow-up are added.
    assert decision.turn1_continue_usd == pytest.approx((970 + 20 * 2) / 1e6)
    assert decision.turn1_cold_start_usd == pytest.approx((160 + 20 * 2) / 1e6)
    assert decision.continue_cost_usd == pytest.approx((1010 + 1110 * 5 + 20 * 10) / 1e6)
    assert decision.cold_start_cost_usd == pytest.approx((200 + 300 + 20 * 2) / 1e6)
    assert decision.to_dict()["economics"]["pricing_source"] == "seed"
    assert decision.to_dict()["economics"]["rate_bands"] == ["long"]
    assert not any("cheaper" in reason for reason in decision.reasons)


def test_inferred_prices_are_identified_in_the_forecast():
    result = evaluate_reroute(
        {"model": "unlisted-local-model", "messages": []}, include_handoff=False
    )
    assert result.to_dict()["economics"]["pricing_source"] == "inferred"


@pytest.mark.parametrize("mode", ["disabled", "bypass", "off"])
def test_opt_out_writes_no_artifact(tmp_path, mode):
    cfg = RerouteConfig(
        handoff_dir=str(tmp_path),
        enabled=mode != "disabled",
        mode="off" if mode == "off" else "advise",
    )
    question = "[TIP: reroute=skip] Review" if mode == "bypass" else "Review"
    dec = evaluate_reroute(
        {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": question}]},
        config=cfg,
        history_tokens_override=120_000,
        cache_state_override="expired",
    )
    assert dec.action == "continue" and dec.tip_handoff_pak is None
    assert dec.handoff_pak_path is None and not list(tmp_path.iterdir())
    if mode == "bypass":
        assert dec.bypassed and parse_reroute_headers(dec.response_headers()).bypassed


def test_long_history_cannot_displace_latest_task_or_silently_cut_the_end():
    paths = " ".join(f"src/{'subdir/' * 7}file_{i}.py" for i in range(20))
    instructions = "Update parse(). " + "details " * 100 + "Keep the API intact."
    pak, seed = build_reroute_handoff_pak(
        {
            "messages": [
                {"role": "assistant", "content": paths},
                {"role": "user", "content": "[TIP: allow=once] " + instructions},
            ]
        },
        session_id="demo",
        model="m",
        topic_drift=TopicDriftResult(0, "on_topic", "same"),
        tokens_shed=200,
        savings_usd=0.02,
        max_summary_chars=280,
    )
    assert len(seed) <= 280 and seed == pak["summary"]
    assert "Update parse()" in seed and seed.endswith("Keep the API intact.")
    assert "[TIP:" not in seed and "…" in seed
    assert pak["reroute_metadata"]["next_task_truncated"]


def test_similar_session_names_get_independent_files(tmp_path):
    config = RerouteConfig(handoff_dir=str(tmp_path))
    sessions = ["a/b", "a_b", "same" * 20 + "1", "same" * 20 + "2"]
    paths = []
    for session in sessions:
        dec = evaluate_reroute(
            {"model": "claude-sonnet-4-6", "messages": []},
            config=config,
            session_id=session,
            history_tokens_override=120_000,
            cache_state_override="expired",
        )
        paths.append(Path(dec.handoff_pak_path))
    assert len(set(paths)) == len(sessions)
    for path, sid in zip(paths, sessions):
        data = json.loads(path.read_text("utf-8"))
        assert data["pak"]["reroute_metadata"]["source_session_id"] == sid


def test_session_scan_uses_completed_rows_and_the_whole_requested_interval(tmp_path):
    db = tmp_path / "monitor.db"
    fields = "(id integer primary key, timestamp text, session_id text, input_tokens integer, cache_creation_tokens integer, status_code integer)"
    recent = datetime.now(timezone.utc)
    offset = timezone(timedelta(hours=-7))
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE requests " + fields)
        conn.executemany(
            "INSERT INTO requests VALUES (NULL,?,?,?,?,?)",
            [(recent.isoformat(), "demo", 1000, 10, 200)] * 2001,
        )
        conn.execute(
            "INSERT INTO requests VALUES (NULL,?,?,?,?,?)",
            (recent.isoformat(), "demo", 99_000, 0, 500),
        )
        conn.execute(
            "INSERT INTO requests VALUES (NULL,?,?,?,?,?)",
            (recent.astimezone(offset).isoformat(), "other", 4567, 0, 200),
        )
        conn.commit()
    for hours in (0, 1):
        found = scan_recent_reroute_opportunities(db, hours=hours)
        items = {r["session_id"]: r for r in found["sessions"]}
        assert set(items) == {"demo", "other"}
        assert items["demo"]["turns"] == 2001
        assert items["demo"]["latest_input_tokens"] == 1000
        assert items["demo"]["cache_state"] == "warm"
    live = evaluate_reroute({"messages": []}, db_path=db, session_id="demo", include_handoff=False)
    assert live.cache_state == "warm"
    assert live.history_tokens == 1000


def test_invalid_configuration_uses_finite_defaults(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "reroute": {
                    "min_savings_usd": "nan",
                    "min_savings_pct": "inf",
                    "drift_threshold": "nan",
                    "horizon_turns": 1.9,
                }
            }
        )
    )
    for field in ("MIN_SAVINGS_USD", "MIN_SAVINGS_PCT", "DRIFT_THRESHOLD", "HORIZON_TURNS"):
        monkeypatch.delenv(f"TOKENPAK_REROUTE_{field}", raising=False)
    cfg = load_reroute_config(path)
    assert (cfg.min_savings_usd, cfg.min_savings_pct, cfg.drift_threshold, cfg.horizon_turns) == (
        0.02,
        15,
        0.72,
        6,
    )


def test_responses_inputs_keep_the_latest_task_and_tool_results():
    body = {
        "instructions": "Keep the API.",
        "max_output_tokens": 14,
        "input": [
            {"role": "user", "content": "Review parser.py"},
            {"type": "function_call", "name": "read", "arguments": '{"file":"parser.py"}'},
            {"type": "function_call_output", "output": "one " * 200},
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "[TIP: reroute=skip] Next"}],
            },
        ],
    }
    sys, hist, current, _ = decompose_request_tokens(body)
    assert sys == count_tokens(body["instructions"]) and hist >= count_tokens("one " * 200)
    assert current == count_tokens("[TIP: reroute=skip] Next")
    result = evaluate_reroute(body, include_handoff=False)
    assert result.bypassed and result.output_tokens_p50 == 14
    assert result.total_input_tokens == sys + hist + current
    text = {"input": "[TIP: bypass=off] Fix it"}
    assert not evaluate_reroute(text, include_handoff=False).bypassed


@pytest.mark.parametrize(
    "option,value",
    [
        ("history_tokens_override", True),
        ("system_tokens_override", 1.5),
        ("current_turn_tokens_override", -1),
        ("drift_override", float("nan")),
        ("cache_state_override", "incorrect"),
        ("include_handoff", "false"),
        ("horizon_turns_override", 1001),
        ("horizon_turns_override", 0),
    ],
)
def test_bad_simulation_options_report_the_field(option, value):
    with pytest.raises(ValueError, match=option.removesuffix("_override")):
        evaluate_reroute({}, **{option: value})


@pytest.mark.parametrize("shape", ["minimal", "no_id", "no_status", "current", "without_rowid"])
def test_session_scan_with_older_column_sets(tmp_path, shape):
    """Both forecast paths work without migrating or fetching prompt text."""
    db = tmp_path / "history.db"
    sid = "review 'June'?"
    with closing(sqlite3.connect(db)) as conn:
        if shape == "minimal":
            conn.execute("CREATE TABLE requests(session_id TEXT, input_tokens INTEGER, body TEXT)")
        elif shape == "no_id":
            conn.execute(
                "CREATE TABLE requests(session_id TEXT, input_tokens INTEGER, status_code INTEGER, "
                "timestamp TEXT, cache_read_tokens INTEGER, body TEXT)"
            )
        elif shape == "no_status":
            conn.execute(
                "CREATE TABLE requests(id INTEGER, session_id TEXT, input_tokens INTEGER, "
                "model TEXT, cache_read_tokens INTEGER, body TEXT)"
            )
        elif shape == "without_rowid":
            conn.execute(
                "CREATE TABLE requests(id INTEGER PRIMARY KEY, session_id TEXT, "
                "input_tokens INTEGER, body TEXT) WITHOUT ROWID"
            )
        else:
            conn.execute(
                "CREATE TABLE requests(id INTEGER PRIMARY KEY, session_id TEXT, input_tokens INTEGER, "
                "model TEXT, cache_read_tokens INTEGER, cache_creation_tokens INTEGER, "
                "status_code INTEGER, timestamp TEXT, body TEXT)"
            )

        # An invalid UTF-8 payload would fail a SELECT * even on a small DB.
        if shape != "without_rowid":
            conn.executemany(
                "INSERT INTO requests(session_id, input_tokens, body) VALUES (?, ?, CAST(x'ff' AS TEXT))",
                [(sid, 100), (sid, 5200), ("", 123), (None, 123)],
            )
        else:
            conn.executemany(
                "INSERT INTO requests(id, session_id, input_tokens, body) VALUES (?, ?, ?, CAST(x'ff' AS TEXT))",
                [(2, sid, 5200), (1, sid, 100)],
            )
        if shape in {"current", "no_id"}:
            conn.execute("UPDATE requests SET status_code = 299, timestamp = datetime('now')")
            conn.execute(
                "INSERT INTO requests(session_id, input_tokens, timestamp, status_code) "
                "VALUES (?, 19000, datetime('now'), 429)",
                (sid,),
            )
        if shape == "no_status":
            # Insertion order and declared order differ.
            conn.execute("UPDATE requests SET id = rowid")
            conn.execute(
                "INSERT INTO requests(id, session_id, input_tokens) VALUES (0, ?, 10)", (sid,)
            )
        warm = shape in {"current", "no_id", "no_status"}
        if warm:
            conn.execute("UPDATE requests SET cache_read_tokens = 100 WHERE input_tokens = 5200")
        conn.commit()
    original = db.read_bytes()
    found = scan_recent_reroute_opportunities(db, hours=1)
    assert found["sessions_scanned"] == 1
    summary = found["sessions"][0]
    assert summary["session_id"] == sid
    assert summary["turns"] == (3 if shape == "no_status" else 2)
    assert summary["latest_input_tokens"] == 5200
    assert summary["cache_state"] == ("warm" if warm else "cold")
    live = evaluate_reroute({"messages": []}, db_path=db, session_id=sid, include_handoff=False)
    assert live.history_tokens == 5200
    assert live.cache_state == summary["cache_state"]
    assert db.read_bytes() == original

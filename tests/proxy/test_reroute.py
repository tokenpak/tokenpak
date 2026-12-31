# SPDX-License-Identifier: Apache-2.0
"""Tests for TIP Session Reroute (continue-vs-cold-start forecasting, topic drift,
TIP Handoff Paks, proxy advise/enforce hook, POST /v1/messages/reroute, and CLI).
"""

from __future__ import annotations

import http.client
import json
import socket
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from tests.proxy.test_handoff_transfer import reader_files
from tests.proxy.test_local_request_counts import (
    BLOCK_TYPES,
    block_conversation,
    search_result_session,
)
from tokenpak._cli_core import build_parser
from tokenpak.proxy.reroute import (
    ERR_REROUTE_RECOMMENDED,
    HTTP_REROUTE,
    RerouteConfig,
    build_reroute_block_response,
    compute_topic_drift,
    decompose_request_tokens,
    evaluate_reroute,
    has_reroute_skip_directive,
    load_reroute_config,
    scan_recent_reroute_opportunities,
)
from tokenpak.proxy.server import ProxyServer
from tokenpak.tip.pak import Pak, PakPrivacyClass, PakSubtype


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_large_session_messages(*, last_prompt: str, repeat: int = 240) -> list[dict[str, Any]]:
    """Create a realistic long coding-agent conversation focused on billing/SQLite."""
    chunk = (
        "We are refactoring billing_ledger.py and proxy/spend_guard/policy.py to enforce "
        "SQLite WAL transaction locks, idempotent ledger commits, and Stripe invoice reconciliation. "
        "Check reconcile_invoice() and verify rollback semantics on sqlite3 OperationalError. "
    )
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": "Audit billing_ledger.py and proxy/spend_guard/policy.py."},
        {"role": "assistant", "content": chunk * repeat},
        {"role": "user", "content": "Add unit tests for reconcile_invoice rollback semantics."},
        {"role": "assistant", "content": chunk * repeat},
        {"role": "user", "content": last_prompt},
    ]
    return msgs


# ---------------------------------------------------------------------------
# Topic Drift Tests
# ---------------------------------------------------------------------------


def test_topic_drift_protects_short_followups():
    msgs = _make_large_session_messages(last_prompt="looks good, run pytest now", repeat=10)
    res = compute_topic_drift(msgs)
    assert res.label == "on_topic"
    assert res.reason == "short_followup_protected"
    assert res.score <= 0.2


def test_topic_drift_stays_on_topic_for_same_files():
    msgs = _make_large_session_messages(
        last_prompt=(
            "Update reconcile_invoice in billing_ledger.py to also log sqlite3 rollback "
            "attempts in proxy/spend_guard/policy.py."
        ),
        repeat=10,
    )
    res = compute_topic_drift(msgs)
    assert res.label == "on_topic"
    assert res.score < 0.45


def test_topic_drift_detects_explicit_pivot_and_new_files():
    msgs = _make_large_session_messages(
        last_prompt=(
            "Unrelated question — let's switch gears and debug our Kubernetes ingress TLS "
            "certificate renewal in infra/k8s/cert_manager.yaml and helm/charts/gateway.yaml."
        ),
        repeat=10,
    )
    res = compute_topic_drift(msgs)
    assert res.label == "topic_pivot"
    assert res.score >= 0.72
    assert res.explicit_pivot_cue is True


# ---------------------------------------------------------------------------
# Continue-vs-Cold-Start Economics Tests
# ---------------------------------------------------------------------------


def test_small_history_always_continues():
    cfg = RerouteConfig(write_handoff_pak=False)
    dec = evaluate_reroute(
        {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]},
        config=cfg,
        cache_state_override="warm",
        system_tokens_override=8_000,
        history_tokens_override=2_500,
    )
    assert dec.action == "continue"
    assert any("history_below_threshold" in r for r in dec.reasons)


def test_warm_cache_on_topic_moderate_history_stays_cheaper():
    """With a warm cache and on-topic modest history over a short horizon, continuing beats cold-start."""
    cfg = RerouteConfig(write_handoff_pak=False, horizon_turns=4)
    dec = evaluate_reroute(
        {"model": "claude-sonnet-4-6", "messages": []},
        config=cfg,
        cache_state_override="warm",
        system_tokens_override=12_000,
        history_tokens_override=15_000,
        current_turn_tokens_override=300,
        drift_override=0.05,
    )
    assert dec.action == "continue"
    assert dec.turn1_continue_usd < dec.turn1_cold_start_usd


def test_expired_cache_ttl_bomb_triggers_immediate_turn1_reroute():
    """When the 5-min prompt cache TTL expires, rewriting 80k history at 1.25x loses on Turn 1."""
    cfg = RerouteConfig(write_handoff_pak=False, horizon_turns=6)
    dec = evaluate_reroute(
        {"model": "claude-sonnet-4-6", "messages": []},
        config=cfg,
        cache_state_override="expired",
        system_tokens_override=8_000,
        history_tokens_override=80_000,
        current_turn_tokens_override=400,
        drift_override=0.1,
    )
    assert dec.action == "reroute"
    assert dec.break_even_turns == 1
    assert dec.turn1_savings_usd > 0.0
    assert dec.savings_usd > 0.25
    assert "cache_expired_rewrite_penalty" in dec.reasons


def test_warm_cache_off_topic_pivot_triggers_reroute_even_while_cached():
    """Even with a WARM cache, pivoting off-topic on a large session beats continuing."""
    cfg = RerouteConfig(write_handoff_pak=False, horizon_turns=6)
    msgs = _make_large_session_messages(
        last_prompt=(
            "Completely different task now: write a Terraform module in infra/aws/eks_cluster.tf "
            "for VPC peering, NAT gateways, and Prometheus scrape annotations."
        ),
        repeat=180,
    )
    dec = evaluate_reroute(
        {
            "model": "claude-sonnet-4-6",
            "system": [
                {
                    "type": "text",
                    "text": "You are a coding assistant.",
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": msgs,
        },
        config=cfg,
        cache_state_override="warm",
        system_tokens_override=6_000,
        history_tokens_override=95_000,
    )
    assert dec.topic_drift.label == "topic_pivot"
    assert dec.action == "reroute"
    assert dec.effective_handoff_tokens <= cfg.pivot_handoff_tokens
    assert dec.savings_usd > 0.05
    assert dec.break_even_turns is not None and dec.break_even_turns <= 6


def test_cold_uncached_session_triggers_turn1_reroute():
    cfg = RerouteConfig(write_handoff_pak=False, horizon_turns=5)
    dec = evaluate_reroute(
        {"model": "claude-sonnet-4-6", "messages": []},
        config=cfg,
        cache_state_override="cold",
        system_tokens_override=6_000,
        history_tokens_override=55_000,
        current_turn_tokens_override=350,
    )
    assert dec.action == "reroute"
    assert dec.break_even_turns == 1
    assert dec.savings_usd > 0.5


# ---------------------------------------------------------------------------
# TIP Handoff Pak Validation, Bypass Directives & SQLite Warmth
# ---------------------------------------------------------------------------


def test_reroute_emits_valid_tip_handoff_pak_and_persists(tmp_path: Path):
    handoff_dir = tmp_path / "handoffs"
    cfg = RerouteConfig(write_handoff_pak=True, handoff_dir=str(handoff_dir))
    msgs = _make_large_session_messages(
        last_prompt="Switch gears to Kubernetes cert renewal in infra/k8s/cert_manager.yaml.",
        repeat=80,
    )
    dec = evaluate_reroute(
        {"model": "claude-sonnet-4-6", "messages": msgs},
        session_id="sess-test-42",
        config=cfg,
        cache_state_override="expired",
        history_tokens_override=70_000,
        include_handoff=True,
    )
    assert dec.action == "reroute"
    assert dec.tip_handoff_pak is not None
    assert dec.seed_prompt is not None and "cert_manager.yaml" in dec.seed_prompt
    assert dec.handoff_pak_path is not None and Path(dec.handoff_pak_path).is_file()

    # Validate against official TIP Pak v1 wire contract
    pak = Pak.from_dict(dec.tip_handoff_pak)
    assert pak.pak_type == PakSubtype.HANDOFF
    assert pak.privacy.class_ == PakPrivacyClass.LOCAL_ONLY
    assert pak.pak_id.startswith("pak_reroute_")


def test_bypass_directive_detection():
    body_skip = {"messages": [{"role": "user", "content": "[TIP: reroute=skip] Keep going here."}]}
    body_allow = {"messages": [{"role": "user", "content": "[TIP: allow=once] Continue please."}]}
    body_normal = {
        "messages": [{"role": "user", "content": "Mention [TIP: reroute=skip] mid-text."}]
    }
    assert has_reroute_skip_directive(body_skip) is True
    assert has_reroute_skip_directive(body_allow) is True
    assert has_reroute_skip_directive(body_normal) is False


# Long enough to pass the short follow-up protection of the topic drift check.
_TASK = "write a haiku about autumn leaves with poetry rhythm, syllable counts and maple forests"
_SKIP = "[TIP: reroute=skip] " + _TASK


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"input": _SKIP}, True),
        ({"input": "[TIP: allow=once] continue"}, True),
        ({"input": "Mention [TIP: reroute=skip] mid-text."}, False),
        ({"input": [{"role": "user", "content": _SKIP}]}, True),
        ({"input": [{"role": "user", "content": [{"type": "input_text", "text": _SKIP}]}]}, True),
        (
            {
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_image", "image_url": "x"}, {"text": _SKIP}],
                    }
                ]
            },
            True,
        ),
        # Tool items after the current user turn do not hide its directive.
        (
            {
                "input": [
                    {"role": "user", "content": [{"type": "input_text", "text": _SKIP}]},
                    {"type": "function_call", "name": "f", "arguments": "{}", "call_id": "c"},
                    {"type": "function_call_output", "call_id": "c", "output": "ok"},
                ]
            },
            True,
        ),
        # Only the latest user turn counts, as in Messages.
        (
            {
                "input": [
                    {"role": "user", "content": _SKIP},
                    {"role": "assistant", "content": "done"},
                    {"role": "user", "content": "next step"},
                ]
            },
            False,
        ),
        ({"input": [{"role": "developer", "content": _SKIP}]}, False),
        ({"input": []}, False),
        ({"input": ""}, False),
        ({"input": None}, False),
        ({"input": {"role": "user", "content": _SKIP}}, False),
        ({"input": [_SKIP, None, 3]}, False),
        # A messages field wins over input, as in every other local reader.
        ({"messages": [], "input": _SKIP}, False),
        ({"messages": "x", "input": _SKIP}, False),
        ({"messages": [{"role": "user", "content": _SKIP}], "input": "plain"}, True),
        ({}, False),
    ],
)
def test_bypass_directive_detection_reads_responses_input(body: dict[str, Any], expected: bool):
    assert has_reroute_skip_directive(body) is expected


def _same_conversation_in_three_shapes(last: str) -> dict[str, dict[str, Any]]:
    old = " ".join(f"database migration schema column index table{i} postgres" for i in range(2000))
    return {
        "messages": {
            "model": "claude-sonnet-4-5",
            "messages": [
                {"role": "user", "content": old},
                {"role": "assistant", "content": old},
                {"role": "user", "content": last},
            ],
        },
        "chat": {
            "model": "gpt-4o",
            "messages": [
                {"role": "user", "content": old},
                {"role": "assistant", "content": old},
                {"role": "user", "content": last},
            ],
        },
        "responses": {
            "model": "gpt-4o",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": old}]},
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": old}],
                },
                {"role": "user", "content": [{"type": "input_text", "text": last}]},
            ],
        },
    }


@pytest.mark.parametrize("shape", ["messages", "chat", "responses"])
def test_enforce_skip_directive_bypasses_every_request_shape(shape: str):
    cfg = RerouteConfig(mode="enforce", write_handoff_pak=False)
    plain = _same_conversation_in_three_shapes(_TASK)[shape]
    skip = _same_conversation_in_three_shapes(_SKIP)[shape]

    paused = evaluate_reroute(plain, db_path=None, config=cfg, include_handoff=False)
    assert paused.history_tokens >= cfg.min_history_tokens
    assert paused.topic_drift.label == "topic_pivot"
    assert (paused.action, paused.bypassed) == ("reroute", False)

    allowed = evaluate_reroute(skip, db_path=None, config=cfg, include_handoff=True)
    assert (allowed.action, allowed.bypassed) == ("reroute", True)
    # The handoff seed carries the task without the directive in each shape.
    assert allowed.seed_prompt is not None
    assert "write a haiku" in allowed.seed_prompt
    assert "[TIP:" not in allowed.seed_prompt


def _expired_session_db(path: Path, session_id: str, input_tokens: int) -> Path:
    conn = sqlite3.connect(str(path))
    conn.execute(
        """CREATE TABLE requests (
               id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT, model TEXT,
               session_id TEXT, input_tokens INTEGER, output_tokens INTEGER,
               cache_read_tokens INTEGER, cache_creation_tokens INTEGER, status_code INTEGER)"""
    )
    conn.execute(
        """INSERT INTO requests (timestamp, model, session_id, input_tokens, output_tokens,
               cache_read_tokens, cache_creation_tokens, status_code)
           VALUES (datetime('now', '-10 minutes'), 'gpt-4o', ?, ?, 600, ?, 0, 200)""",
        (session_id, input_tokens, input_tokens - 1000),
    )
    conn.commit()
    conn.close()
    return path


def test_enforce_skip_directive_bypasses_responses_string_input(tmp_path: Path):
    db = _expired_session_db(tmp_path / "monitor.db", "sess-resp", 85_000)
    cfg = RerouteConfig(mode="enforce", write_handoff_pak=False, cache_ttl_seconds=300)

    def decide(text: str) -> Any:
        return evaluate_reroute(
            {"model": "gpt-4o", "input": text},
            db_path=db,
            session_id="sess-resp",
            config=cfg,
            include_handoff=False,
        )

    paused = decide("Next step")
    assert (paused.cache_state, paused.action, paused.bypassed) == ("expired", "reroute", False)
    allowed = decide("[TIP: reroute=skip] Next step")
    assert (allowed.cache_state, allowed.action, allowed.bypassed) == ("expired", "reroute", True)


def test_cli_reroute_check_reads_responses_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    parser = build_parser()
    responses = _same_conversation_in_three_shapes(_SKIP)["responses"]
    req_file = tmp_path / "responses.json"
    req_file.write_text(json.dumps(responses), encoding="utf-8")

    def check(*extra: str) -> dict[str, Any]:
        args = parser.parse_args(
            ["reroute", "check", "--request-json", str(req_file), "--json", *extra]
        )
        assert args.func(args) == 0
        out: dict[str, Any] = json.loads(capsys.readouterr().out)
        return out

    skipped = check()
    assert skipped["bypassed"] is True
    assert skipped["tokens"]["history"] >= 12_000
    assert skipped["topic_drift"]["label"] == "topic_pivot"

    # --prompt becomes the newest Responses user turn, for list and string input;
    # the earlier haiku turn moves into history, so the new turn is on topic.
    prompted = check("--prompt", _TASK)
    assert prompted["bypassed"] is False
    assert prompted["tokens"]["history"] > skipped["tokens"]["history"]
    assert prompted["topic_drift"]["label"] == "on_topic"

    req_file.write_text(json.dumps({"model": "gpt-4o", "input": "earlier turn"}), encoding="utf-8")
    assert check("--prompt", "[TIP: reroute=skip] next")["bypassed"] is True


def test_scan_preserves_session_keys_used_by_cache_lookup(tmp_path: Path):
    from tokenpak.proxy.reroute import _read_session_cache_context

    db = tmp_path / "monitor.db"
    expected = {"demo": 2000, "demo\t": 60000, " demo": 7200, "demo ": 12000}
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "CREATE TABLE requests (id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT, "
            "session_id TEXT, input_tokens INTEGER, cache_read_tokens INTEGER)"
        )
        conn.executemany(
            "INSERT INTO requests (timestamp,model,session_id,input_tokens,cache_read_tokens) "
            "VALUES (datetime('now'),'claude-sonnet-4-6',?,?,0)",
            [*expected.items(), ("\t", 50), ("", 40), (None, 30)],
        )
        conn.commit()
    finally:
        conn.close()
    for hours in (0, 24):
        rows = scan_recent_reroute_opportunities(db, hours=hours)["sessions"]
        assert {s["session_id"]: s["latest_input_tokens"] for s in rows} == expected
        for row in rows:
            assert row["turns"] == 1
            assert (
                _read_session_cache_context(db, row["session_id"])[2] == row["latest_input_tokens"]
            )


@pytest.mark.parametrize("status", [304, 400, 429, 529])
def test_a_refused_request_does_not_change_the_cache_state_of_its_session(tmp_path: Path, status):
    """One HTTP 429 made a warm session look cold, with a saving that did not exist."""
    from tokenpak.proxy.reroute import _read_session_cache_context

    def results(name, refusals):
        db = tmp_path / name
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                "CREATE TABLE requests (id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT, "
                "session_id TEXT, input_tokens INTEGER, cache_read_tokens INTEGER, "
                "cache_creation_tokens INTEGER, status_code INTEGER)"
            )
            rows = [("-60 seconds", 1_000, 200_000, 200)] * 10
            rows += [("-30 seconds", 201_000, 0, status)] * refusals
            conn.executemany(
                "INSERT INTO requests (timestamp, model, session_id, input_tokens, "
                "cache_read_tokens, cache_creation_tokens, status_code) "
                "VALUES (datetime('now', ?), 'claude-sonnet-4-6', 's', ?, ?, 0, ?)",
                rows,
            )
        state, age, tokens, model, _ = _read_session_cache_context(db, "s")
        scans = [scan_recent_reroute_opportunities(db, hours=hours) for hours in (0, 24)]
        return (state, tokens, model), [scan["sessions"] for scan in scans], age

    context, sessions, age = results("refused.db", 3)
    assert age >= 59
    assert (context, sessions) == results("clean.db", 0)[:2]
    assert context[0] == "warm" and sessions[0][0]["turns"] == 10


def test_monitor_db_detects_expired_cache_ttl_and_retrospective_scan(tmp_path: Path):
    db = tmp_path / "monitor.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """CREATE TABLE requests (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               timestamp TEXT,
               model TEXT,
               session_id TEXT,
               input_tokens INTEGER,
               output_tokens INTEGER,
               cache_read_tokens INTEGER,
               cache_creation_tokens INTEGER,
               status_code INTEGER
           )"""
    )
    # Row from 10 minutes ago (expired Anthropic 5-minute TTL)
    conn.execute(
        """INSERT INTO requests
           (timestamp, model, session_id, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, status_code)
           VALUES (datetime('now', '-10 minutes'), ?, ?, ?, ?, ?, ?, 200)""",
        ("claude-sonnet-4-6", "sess-stale", 85_000, 600, 75_000, 0),
    )
    # Recent warm row (30 seconds ago)
    conn.execute(
        """INSERT INTO requests
           (timestamp, model, session_id, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, status_code)
           VALUES (datetime('now', '-30 seconds'), ?, ?, ?, ?, ?, ?, 200)""",
        ("claude-sonnet-4-6", "sess-warm", 14_000, 400, 10_000, 0),
    )
    conn.commit()
    conn.close()

    cfg = RerouteConfig(write_handoff_pak=False, cache_ttl_seconds=300.0)
    dec_stale = evaluate_reroute(
        {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "Next step"}]},
        db_path=db,
        session_id="sess-stale",
        config=cfg,
        include_handoff=False,
    )
    assert dec_stale.cache_state == "expired"
    assert dec_stale.action == "reroute"

    dec_warm = evaluate_reroute(
        {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "Next step"}]},
        db_path=db,
        session_id="sess-warm",
        config=cfg,
        history_tokens_override=10_000,
        include_handoff=False,
    )
    assert dec_warm.cache_state == "warm"
    assert dec_warm.action == "continue"

    scan = scan_recent_reroute_opportunities(db, hours=24, config=cfg)
    assert scan["sessions_scanned"] == 2
    assert scan["reroute_candidates"] >= 1
    assert scan["estimated_saveable_usd"] > 0.0


def test_config_env_overrides(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setenv("TOKENPAK_REROUTE_HORIZON_TURNS", "10")
    monkeypatch.setenv("TOKENPAK_REROUTE_MIN_HISTORY_TOKENS", "30000")
    cfg = load_reroute_config(config_path=Path("/nonexistent/config.yaml"))
    assert cfg.mode == "enforce"
    assert cfg.enabled is True
    assert cfg.horizon_turns == 10
    assert cfg.min_history_tokens == 30_000

    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    cfg_off = load_reroute_config(config_path=Path("/nonexistent/config.yaml"))
    assert cfg_off.mode == "off"
    assert cfg_off.enabled is False


def test_block_response_contract():
    cfg = RerouteConfig(write_handoff_pak=False)
    dec = evaluate_reroute(
        {
            "model": "claude-sonnet-4-6",
            "messages": _make_large_session_messages(last_prompt="Switch to Docker.", repeat=50),
        },
        config=cfg,
        cache_state_override="expired",
        history_tokens_override=75_000,
        include_handoff=True,
    )
    raw = build_reroute_block_response(dec)
    parsed = json.loads(raw.decode("utf-8"))
    err = parsed["error"]
    assert err["type"] == ERR_REROUTE_RECOMMENDED
    assert err["retryable"] is True
    assert err["bypass_directive"] == "[TPK: reroute=skip]"
    assert err["savings_usd"] > 0
    assert err["seed_prompt"]
    assert "seed_prompt" not in err["message"] and "No handoff" not in err["message"]

    # Claude Code and Codex show only the text, so it says why there is no handoff.
    err = json.loads(build_reroute_block_response(replace(dec, seed_prompt=None)))["error"]
    assert "seed_prompt" not in err["message"]
    assert (
        "No handoff was made, because a check found a possible credential or could not finish."
        " Start a new session with a short summary of your own, or prepend '[TPK: reroute=skip]'"
    ) in err["message"]


def test_decompose_request_tokens():
    body = {
        "system": [
            {
                "type": "text",
                "text": "You are a careful systems engineer auditing proxy routing. " * 12,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        "messages": [
            {"role": "user", "content": "Inspect billing ledger invariants across workers. " * 25},
            {"role": "assistant", "content": "Audited ledger commit semantics and WAL mode. " * 25},
            {
                "role": "user",
                "content": "Summarize the remaining database lock issues concisely. " * 5,
            },
        ],
    }
    sys_t, hist_t, cur_t, has_cc = decompose_request_tokens(body)
    assert has_cc is True
    assert sys_t >= 90
    assert hist_t >= 350
    assert cur_t >= 35


# ---------------------------------------------------------------------------
# CLI Tests (`tokenpak reroute ...`)
# ---------------------------------------------------------------------------


def test_cli_reroute_simulate_check_pack_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    parser = build_parser()

    # simulate --json
    args_sim = parser.parse_args(
        ["reroute", "simulate", "--history-tokens", "80000", "--cache", "expired", "--json"]
    )
    rc = args_sim.func(args_sim)
    assert rc == 0
    sim_out = json.loads(capsys.readouterr().out)
    assert sim_out["action"] == "reroute"
    assert sim_out["break_even_turns"] == 1
    assert len(sim_out["turn_curve"]) == 8

    # check --request-json --pack --json
    req_file = tmp_path / "req.json"
    req_file.write_text(
        json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "messages": _make_large_session_messages(
                    last_prompt="Switch gears to Kubernetes ingress in infra/k8s/ingress.yaml",
                    repeat=40,
                ),
            }
        ),
        encoding="utf-8",
    )
    args_chk = parser.parse_args(
        [
            "reroute",
            "check",
            "--request-json",
            str(req_file),
            "--history-tokens",
            "85000",
            "--cache",
            "warm",
            "--pack",
            "--json",
        ]
    )
    assert args_chk.func(args_chk) == 0
    chk_out = json.loads(capsys.readouterr().out)
    assert chk_out["action"] == "reroute"
    assert chk_out["topic_drift"]["label"] == "topic_pivot"
    # The user has to choose the request, so the portable Pak needs the files of a reader.
    assert "tip_handoff_pak" not in chk_out and chk_out["authorization_required"] is True

    # pack --out
    pak_out = tmp_path / "handoff.pak.json"
    args_pack = parser.parse_args(
        ["reroute", "pack", "--request-json", str(req_file), "--out", str(pak_out), "--json"]
    )
    assert args_pack.func(args_pack) == 0
    pack_json = json.loads(capsys.readouterr().out)
    written = json.loads(pak_out.read_text(encoding="utf-8"))
    for answer in (pack_json, written):
        assert "pak" not in answer and answer["authorization_required"] is True
        assert "infra/k8s/ingress.yaml" in answer["seed_prompt"]

    # pack --out with the files of a reader
    session = ["--session", "pack-session", *reader_files(tmp_path, "pack-session", "agent:next")]
    args_pack = parser.parse_args(
        ["reroute", "pack", "--request-json", str(req_file), "--out", str(pak_out), "--json"]
        + session
    )
    assert args_pack.func(args_pack) == 0
    pack_json = json.loads(capsys.readouterr().out)
    assert json.loads(pak_out.read_text(encoding="utf-8"))["pak"] == pack_json["pak"]
    assert pack_json["pak"]["pak_type"] == "handoff"
    assert pack_json["pak"]["authority"] == "host_policy_gated"

    # status --json
    args_st = parser.parse_args(["reroute", "status", "--db", str(tmp_path / "empty.db"), "--json"])
    assert args_st.func(args_st) == 0
    st_json = json.loads(capsys.readouterr().out)
    assert st_json["config"]["mode"] in ("advise", "enforce", "off")
    assert st_json["scan"]["sessions_scanned"] == 0


# ---------------------------------------------------------------------------
# Live Proxy HTTP Integration Tests (/v1/messages/reroute + advise/enforce)
# ---------------------------------------------------------------------------


@pytest.mark.timeout(60)
def test_proxy_reroute_endpoint_and_enforce_advise_modes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    received_bodies: list[dict[str, Any]] = []

    class _StubUpstream(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                received_bodies.append(json.loads(raw.decode("utf-8")))
            except Exception:
                pass
            resp = json.dumps(
                {
                    "id": "msg_test_reroute",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 100, "output_tokens": 10},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:
            return

    up_port = _free_port()
    upstream = HTTPServer(("127.0.0.1", up_port), _StubUpstream)
    up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    up_thread.start()

    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_VAULT_INDEX", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "0")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{up_port}")

    proxy_port = _free_port()
    server = ProxyServer(host="127.0.0.1", port=proxy_port, intercept_hosts={"127.0.0.1"})
    server.start(blocking=False)
    deadline = time.time() + 8
    while time.time() < deadline:
        try:
            s = socket.create_connection(("127.0.0.1", proxy_port), timeout=0.5)
            s.close()
            break
        except OSError:
            time.sleep(0.05)

    try:
        # 1. Direct local endpoint: POST /v1/messages/reroute (zero upstream calls)
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=10)
        ep_body = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "messages": [{"role": "user", "content": "Unrelated Kubernetes task"}],
                "history_tokens": 80_000,
                "system_tokens": 8_000,
                "cache_state": "expired",
            }
        ).encode("utf-8")
        conn.request(
            "POST",
            "/v1/messages/reroute",
            body=ep_body,
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert resp.getheader("X-TokenPak-Reroute") == "reroute"
        assert data["action"] == "reroute"
        assert data["break_even_turns"] == 1
        assert len(received_bodies) == 0
        conn.close()

        # Build a large uncached request (> 60k tokens) that triggers reroute cleanly
        big_req = {
            "model": "claude-sonnet-4-6",
            "max_tokens": 256,
            "messages": _make_large_session_messages(
                last_prompt="Switch gears to Kubernetes ingress in infra/k8s/ingress.yaml",
                repeat=360,
            ),
        }
        big_bytes = json.dumps(big_req).encode("utf-8")

        # 2. Proxy in ADVISE mode -> forwards upstream and stamps X-TokenPak-Reroute headers
        monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=10)
        conn.request(
            "POST",
            f"http://127.0.0.1:{up_port}/v1/messages",
            body=big_bytes,
            headers={"Content-Type": "application/json", "x-api-key": "sk-ant-test"},
        )
        resp = conn.getresponse()
        _ = resp.read()
        assert resp.status == 200
        assert resp.getheader("X-TokenPak-Reroute") == "reroute"
        assert resp.getheader("X-TokenPak-Reroute-Mode") == "advise"
        assert len(received_bodies) == 1
        conn.close()

        # 3. Proxy in ENFORCE mode -> pauses before provider send with HTTP 402
        monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=10)
        conn.request(
            "POST",
            f"http://127.0.0.1:{up_port}/v1/messages",
            body=big_bytes,
            headers={"Content-Type": "application/json", "x-api-key": "sk-ant-test"},
        )
        resp = conn.getresponse()
        err_json = json.loads(resp.read().decode("utf-8"))
        assert resp.status == HTTP_REROUTE
        assert err_json["error"]["type"] == ERR_REROUTE_RECOMMENDED
        assert resp.getheader("X-TokenPak-Reroute-Mode") == "enforce"
        assert len(received_bodies) == 1  # NOT forwarded upstream!
        conn.close()

        # 4. Proxy in ENFORCE mode with [TIP: reroute=skip] -> bypasses and strips TIP prefix
        bypass_req = json.loads(big_bytes.decode("utf-8"))
        bypass_req["messages"][-1]["content"] = (
            "[TIP: reroute=skip] " + bypass_req["messages"][-1]["content"]
        )
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=10)
        conn.request(
            "POST",
            f"http://127.0.0.1:{up_port}/v1/messages",
            body=json.dumps(bypass_req).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-api-key": "sk-ant-test"},
        )
        resp = conn.getresponse()
        _ = resp.read()
        assert resp.status == 200
        assert resp.getheader("X-TokenPak-Reroute-Bypassed") == "true"
        assert len(received_bodies) == 2
        forwarded_last = received_bodies[-1]["messages"][-1]["content"]
        assert "[TIP:" not in forwarded_last
        conn.close()
    finally:
        server.stop()
        upstream.shutdown()


@pytest.mark.timeout(90)
@pytest.mark.parametrize("spend_guard", ["0", "1"], ids=["guard-off", "guard-strips-first"])
def test_proxy_enforce_skip_directive_bypasses_responses_and_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spend_guard: str
):
    """The live pre-send check honors the directive for /v1/responses and Chat.

    With Spend Guard on, the guard strips the directive before Session Reroute
    sees the body, so the check reads the body from before the guard.
    """
    received: list[tuple[str, dict[str, Any]]] = []

    class _StubUpstream(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            received.append((self.path, json.loads(raw.decode("utf-8"))))
            resp = b'{"id":"resp_test","object":"response","output":[],"usage":{"input_tokens":100,"output_tokens":10}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:
            return

    up_port = _free_port()
    upstream = HTTPServer(("127.0.0.1", up_port), _StubUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    db = _expired_session_db(tmp_path / "monitor.db", "sess-resp-live", 85_000)
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(db))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", spend_guard)
    monkeypatch.setenv("TOKENPAK_VAULT_INDEX", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")

    proxy_port = _free_port()
    server = ProxyServer(host="127.0.0.1", port=proxy_port, intercept_hosts={"127.0.0.1"})
    server.start(blocking=False)
    deadline = time.time() + 8
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", proxy_port), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.05)

    def send(path: str, body: dict[str, Any], session: str = "") -> tuple[int, Any, bytes]:
        headers = {"Content-Type": "application/json", "Authorization": "Bearer sk-test"}
        if session:
            headers["X-TokenPak-Session"] = session
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=30)
        try:
            conn.request(
                "POST",
                f"http://127.0.0.1:{up_port}{path}",
                body=json.dumps(body).encode("utf-8"),
                headers=headers,
            )
            resp = conn.getresponse()
            return resp.status, resp, resp.read()
        finally:
            conn.close()

    plain = _same_conversation_in_three_shapes(_TASK)
    skip = _same_conversation_in_three_shapes(_SKIP)
    try:
        # Without the directive the large Responses request pauses before send.
        status, resp, raw = send("/v1/responses", plain["responses"])
        assert status == HTTP_REROUTE, raw[:300]
        assert json.loads(raw)["error"]["type"] == ERR_REROUTE_RECOMMENDED
        assert received == []

        # With it, Responses list input and Chat are forwarded without the prefix.
        for path, body in (
            ("/v1/responses", skip["responses"]),
            ("/v1/chat/completions", skip["chat"]),
        ):
            status, resp, raw = send(path, body)
            assert status == 200, raw[:300]
            assert resp.getheader("X-TokenPak-Reroute") == "reroute"
            assert resp.getheader("X-TokenPak-Reroute-Bypassed") == "true"
            sent_path, sent = received[-1]
            assert sent_path == path
            assert "[TIP:" not in json.dumps(sent)
            assert "write a haiku" in json.dumps(sent)

        # Responses string input, with the history at the provider: it comes from the
        # expired session row.
        kept = {"model": "gpt-4o", "previous_response_id": "resp_1"}
        status, resp, raw = send("/v1/responses", {**kept, "input": "Next step"}, "sess-resp-live")
        assert status == HTTP_REROUTE, raw[:300]
        assert resp.getheader("X-TokenPak-Reroute-Cache-State") == "expired"
        assert len(received) == 2
        status, resp, raw = send(
            "/v1/responses",
            {**kept, "input": "[TIP: reroute=skip] Next step"},
            "sess-resp-live",
        )
        assert status == 200, raw[:300]
        assert resp.getheader("X-TokenPak-Reroute") == "reroute"
        assert resp.getheader("X-TokenPak-Reroute-Bypassed") == "true"
        assert received[-1] == ("/v1/responses", {**kept, "input": "Next step"})
    finally:
        server.stop()
        upstream.shutdown()
        upstream.server_close()


def _quarter(text: str) -> int:
    return len(text) // 4


def _session_with_marked_image() -> dict[str, Any]:
    """About 12,900 history tokens at chars/4; an image holds the only cache marker."""
    msgs = _make_large_session_messages(
        last_prompt="Now add the reconcile_invoice rollback test for sqlite3 OperationalError.",
        repeat=100,
    )
    image = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
        "cache_control": {"type": "ephemeral"},
    }
    msgs[0] = {"role": "user", "content": [{"type": "text", "text": msgs[0]["content"]}, image]}
    return {"model": "claude-sonnet-4-6", "max_tokens": 1024, "messages": msgs}


def _session_with_mcp_result() -> dict[str, Any]:
    """A 64,000-character MCP tool result in history, then a new request."""
    result = "invoice 4471 reconciled; " * 2560
    return {
        "model": "claude-sonnet-4-6",
        "max_tokens": 1024,
        "messages": [
            {"role": "user", "content": "Reconcile the open invoices."},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "mcp_tool_use",
                        "id": "mcptoolu_1",
                        "name": "ledger_export",
                        "server_name": "ledger",
                        "input": {"month": "2026-11"},
                    },
                    {
                        "type": "mcp_tool_result",
                        "tool_use_id": "mcptoolu_1",
                        "is_error": False,
                        "content": [{"type": "text", "text": result}],
                    },
                    {"type": "text", "text": "The export is loaded."},
                ],
            },
            {"role": "user", "content": "List the invoices that still need review."},
        ],
    }


def test_image_marker_and_mcp_history_decide_as_on_main(monkeypatch: pytest.MonkeyPatch):
    """origin/main kept the first session warm and read the MCP result as history."""
    monkeypatch.setattr("tokenpak.proxy.token_cache.count_tokens", _quarter)
    cfg = RerouteConfig(mode="enforce", write_handoff_pak=False)

    warm = evaluate_reroute(_session_with_marked_image(), config=cfg, include_handoff=False)
    assert warm.history_tokens >= cfg.min_history_tokens
    assert (warm.cache_state, warm.action) == ("warm", "continue")
    # Without the marker the same request is cold and pauses.
    unmarked = _session_with_marked_image()
    del unmarked["messages"][0]["content"][1]["cache_control"]
    cold = evaluate_reroute(unmarked, config=cfg, include_handoff=False)
    assert (cold.cache_state, cold.action) == ("cold", "reroute")

    mcp = evaluate_reroute(_session_with_mcp_result(), config=cfg, include_handoff=False)
    assert mcp.history_tokens >= 16_000
    assert (mcp.cache_state, mcp.action) == ("cold", "reroute")


@pytest.mark.timeout(90)
def test_proxy_enforce_reads_image_markers_and_mcp_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Live pre-send check: origin/main forwarded the first request and paused the second."""
    received: list[dict[str, Any]] = []

    class _StubUpstream(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            received.append(json.loads(self.rfile.read(length) if length > 0 else b"{}"))
            resp = json.dumps(
                {
                    "id": "msg_markers",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 100, "output_tokens": 10},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:
            return

    up_port = _free_port()
    upstream = HTTPServer(("127.0.0.1", up_port), _StubUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    monkeypatch.setattr("tokenpak.proxy.token_cache.count_tokens", _quarter)
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_VAULT_INDEX", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")

    proxy_port = _free_port()
    server = ProxyServer(host="127.0.0.1", port=proxy_port, intercept_hosts={"127.0.0.1"})
    server.start(blocking=False)
    deadline = time.time() + 8
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", proxy_port), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.05)

    def send(body: dict[str, Any], session: str) -> tuple[int, Any, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=30)
        try:
            conn.request(
                "POST",
                f"http://127.0.0.1:{up_port}/v1/messages",
                body=json.dumps(body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": "sk-ant-test",
                    "anthropic-version": "2023-06-01",
                    "X-TokenPak-Session": session,
                },
            )
            resp = conn.getresponse()
            return resp.status, resp, resp.read()
        finally:
            conn.close()

    try:
        status, resp, raw = send(_session_with_mcp_result(), "sess-mcp")
        assert status == HTTP_REROUTE, raw[:300]
        assert json.loads(raw)["error"]["type"] == ERR_REROUTE_RECOMMENDED
        assert resp.getheader("X-TokenPak-Reroute-Cache-State") == "cold"
        assert received == []

        status, resp, raw = send(_session_with_marked_image(), "sess-image")
        assert status == 200, raw[:300]
        assert resp.getheader("X-TokenPak-Reroute-Cache-State") == "warm"
        assert resp.getheader("X-TokenPak-Reroute") == "continue"
        assert len(received) == 1
    finally:
        server.stop()
        upstream.shutdown()
        upstream.server_close()


# origin/main read none of these blocks, so it continued the small history.
_MAIN_CONTINUES = {
    "image",
    "pdf",
    "text document",
    "tool use",
    "server tool use",
    "mcp tool use",
    "container upload",
    "thinking",
    "redacted thinking",
    "Chat image",
    "Chat audio",
}


@pytest.mark.timeout(120)
def test_proxy_enforce_decides_each_block_type_as_on_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """origin/main paused each 64,000-character history it counted and continued the rest.

    This branch matches it, and also pauses where it reads tool input, thinking
    or a text document that main left out.
    """
    forwarded: list[str] = []

    class _StubUpstream(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            forwarded.append(self.headers.get("X-TokenPak-Session", ""))
            resp = json.dumps(
                {
                    "id": "msg_blocks",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 100, "output_tokens": 10},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:
            return

    up_port = _free_port()
    upstream = HTTPServer(("127.0.0.1", up_port), _StubUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    monkeypatch.setattr("tokenpak.proxy.token_cache.count_tokens", _quarter)
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_VAULT_INDEX", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")

    proxy_port = _free_port()
    server = ProxyServer(host="127.0.0.1", port=proxy_port, intercept_hosts={"127.0.0.1"})
    server.start(blocking=False)
    deadline = time.time() + 8
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", proxy_port), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.05)

    decisions: dict[str, int] = {}
    expected: dict[str, int] = {}
    try:
        for name, (block, relation) in BLOCK_TYPES.items():
            main_status = 200 if name in _MAIN_CONTINUES else HTTP_REROUTE
            expected[name] = HTTP_REROUTE if relation == "more" else main_status
            conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=30)
            try:
                conn.request(
                    "POST",
                    f"http://127.0.0.1:{up_port}/v1/messages",
                    body=json.dumps(block_conversation(block)).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "x-api-key": "sk-ant-test",
                        "anthropic-version": "2023-06-01",
                        "X-TokenPak-Session": f"sess-{len(decisions)}",
                    },
                )
                resp = conn.getresponse()
                resp.read()
                decisions[name] = resp.status
            finally:
                conn.close()
    finally:
        server.stop()
        upstream.shutdown()
        upstream.server_close()
    assert decisions == expected
    assert len(forwarded) == list(expected.values()).count(200)


def _search_results_near_threshold(source: bool = True) -> dict[str, Any]:
    """12,019 history tokens at chars/4; the text alone is 8,119."""
    return search_result_session(
        "https://example.org/ledger/2026-11/invoice/reconciliation/accounts/item-{i:03d}"
        if source
        else "",
        "Invoice reconciliation report for account {i:03d}: payments matched to the November ledger"
        if source
        else "",
    )


@pytest.mark.timeout(90)
def test_proxy_enforce_counts_search_result_source_and_title(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """origin/main paused these search results (14,562 history tokens with the repr
    framing) and continued them without source and title (10,537). This branch
    counts the billed source and title, so it decides both as main did.
    """
    monkeypatch.setattr("tokenpak.proxy.token_cache.count_tokens", _quarter)
    cfg = RerouteConfig(mode="enforce", write_handoff_pak=False)
    near = evaluate_reroute(_search_results_near_threshold(), config=cfg, include_handoff=False)
    assert (near.history_tokens, near.action) == (12_019, "reroute")
    bare = evaluate_reroute(
        _search_results_near_threshold(False), config=cfg, include_handoff=False
    )
    assert (bare.history_tokens, bare.action) == (8_119, "continue")

    forwarded: list[str] = []

    class _StubUpstream(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            forwarded.append(self.path)
            resp = json.dumps(
                {
                    "id": "msg_search",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 100, "output_tokens": 10},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:
            return

    up_port = _free_port()
    upstream = HTTPServer(("127.0.0.1", up_port), _StubUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_VAULT_INDEX", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")

    proxy_port = _free_port()
    server = ProxyServer(host="127.0.0.1", port=proxy_port, intercept_hosts={"127.0.0.1"})
    server.start(blocking=False)
    deadline = time.time() + 8
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", proxy_port), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.05)

    def send(body: dict[str, Any], session: str) -> tuple[int, Any, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=30)
        try:
            conn.request(
                "POST",
                f"http://127.0.0.1:{up_port}/v1/messages",
                body=json.dumps(body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": "sk-ant-test",
                    "anthropic-version": "2023-06-01",
                    "X-TokenPak-Session": session,
                },
            )
            resp = conn.getresponse()
            return resp.status, resp, resp.read()
        finally:
            conn.close()

    try:
        status, resp, raw = send(_search_results_near_threshold(), "sess-search")
        assert status == HTTP_REROUTE, raw[:300]
        assert json.loads(raw)["error"]["type"] == ERR_REROUTE_RECOMMENDED
        assert resp.getheader("X-TokenPak-Reroute-Cache-State") == "cold"
        assert forwarded == []

        status, resp, raw = send(_search_results_near_threshold(False), "sess-bare")
        assert status == 200, raw[:300]
        assert resp.getheader("X-TokenPak-Reroute") == "continue"
        assert len(forwarded) == 1
    finally:
        server.stop()
        upstream.shutdown()
        upstream.server_close()


@pytest.mark.parametrize("field, kind", [("messages", "text"), ("input", "input_text")])
@pytest.mark.parametrize(
    "texts, expected",
    [
        (["<system-reminder>today</system-reminder>", _SKIP], True),
        (["do the next step\n", _SKIP], True),
        (["do the next step\n", _SKIP, "<system-reminder>today</system-reminder>"], True),
        (["do the next step", "and then this"], False),
        (["one", _SKIP, "three"], False),
        ([f"<system-reminder>{_SKIP}</system-reminder>", "next"], False),
        ([], False),
    ],
)
def test_bypass_directive_in_a_message_with_several_blocks(field, kind, texts, expected):
    """Claude Code puts reminders in front, and merges a reply into the paused message."""
    content = [{"type": kind, "text": text} for text in texts]
    assert has_reroute_skip_directive({field: [{"role": "user", "content": content}]}) is expected


def test_bypass_directive_in_a_tool_result_is_text():
    result = {"type": "tool_result", "tool_use_id": "1", "content": _SKIP}
    assert (
        has_reroute_skip_directive({"messages": [{"role": "user", "content": [result]}]}) is False
    )


# ---------------------------------------------------------------------------
# Cache lifetime and price of a cache write
# ---------------------------------------------------------------------------

OPUS = "claude-opus-5-5"


def _ledger(path: Path, *rows: tuple[str, str, int, int, int, Any]) -> Path:
    """Rows of (model, minutes ago, input, cache read, cache write, reported lifetime)."""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE requests (id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT, "
            "session_id TEXT, input_tokens INTEGER, cache_read_tokens INTEGER, "
            "cache_creation_tokens INTEGER, ttl_attribution TEXT, status_code INTEGER)"
        )
        conn.executemany(
            "INSERT INTO requests (model, timestamp, session_id, input_tokens, cache_read_tokens, "
            "cache_creation_tokens, ttl_attribution, status_code) "
            "VALUES (?, datetime('now', '-' || ? || ' minutes'), 's', ?, ?, ?, ?, 200)",
            rows,
        )
    return path


def _decide(body: dict[str, Any], db: Path | None = None, **kwargs: Any) -> Any:
    body = {"messages": [{"role": "user", "content": "go on"}], "max_tokens": 600, **body}
    kwargs = {"history_tokens_override": 65_000, "system_tokens_override": 20_000} | kwargs
    return evaluate_reroute(
        body,
        db_path=db,
        session_id="s",
        config=RerouteConfig(write_handoff_pak=False),
        current_turn_tokens_override=400,
        include_handoff=False,
        **kwargs,
    )


def _marked(lifetime: str | None) -> dict[str, Any]:
    marker = {"type": "ephemeral"} | ({"ttl": lifetime} if lifetime else {})
    return {"model": OPUS, "system": [{"type": "text", "text": "x", "cache_control": marker}]}


@pytest.mark.parametrize(
    "body, reported, minutes, state",
    [
        ({"model": OPUS}, "1h", "40", "warm"),
        ({"model": OPUS}, "1h", "61", "expired"),
        ({"model": OPUS}, "5m", "4", "warm"),
        ({"model": OPUS}, "5m", "6", "expired"),
        ({"model": OPUS}, "mixed", "6", "expired"),
        # Nothing reported: the request shows the lifetime, or else the setting counts.
        (_marked("1h"), "none", "40", "warm"),
        (_marked(None), "none", "6", "expired"),
        ({"model": OPUS}, None, "6", "expired"),
        ({"model": OPUS, "prompt_cache_options": {"ttl": "12h"}}, "none", "6", "expired"),
        # Another conversation of the session, such as a subagent, wrote the last entry.
        (_marked("1h"), "5m", "6", "warm"),
        (_marked(None), "1h", "6", "expired"),
        ({"model": "gpt-6.2-sol"}, "none", "29", "warm"),
        ({"model": "openai/gpt-5.6-terra"}, "none", "29", "warm"),
        ({"model": "openai/gpt-5.6-terra"}, "none", "31", "expired"),
        ({"model": "gpt-6", "prompt_cache_options": {"ttl": "12h"}}, "none", "600", "warm"),
        ({"model": "gpt-6", "prompt_cache_options": {"ttl": ["12h"]}}, "none", "40", "expired"),
        # A marker for Claude says nothing about a GPT cache.
        (_marked(None) | {"model": "openai/gpt-6"}, "none", "29", "warm"),
        (_marked("1h") | {"model": "openai/gpt-6"}, "none", "31", "expired"),
        ({"model": "gpt-4o"}, "none", "6", "expired"),
        ({"model": "gpt-5.5"}, "none", "29", "warm"),
        ({"model": "gpt-5.5"}, "none", "31", "expired"),
        ({"model": "gpt-5.1-codex-max-2026-01-20"}, "none", "29", "warm"),
        ({"model": "gpt-5.5", "prompt_cache_retention": "in_memory"}, "none", "6", "expired"),
        ({"model": "gpt-5-nano"}, "none", "6", "expired"),
    ],
)
def test_the_cache_state_follows_the_lifetime_of_the_cache(
    tmp_path: Path, body, reported, minutes, state
):
    """A warm 1-hour cache looked expired after 5 minutes, with a saving that did not exist."""
    model = body["model"]
    db = _ledger(tmp_path / "monitor.db", (model, minutes, 85_000, 80_000, 4_000, reported))
    assert _decide(body, db).cache_state == state
    (row,) = scan_recent_reroute_opportunities(
        db, config=RerouteConfig(write_handoff_pak=False), hours=24
    )["sessions"]
    if len(body) == 1:  # the scan has no request to look at
        assert row["cache_state"] == state


def test_a_read_keeps_the_lifetime_of_the_last_write(tmp_path: Path):
    rows = [(OPUS, "50", 85_000, 0, 85_000, "1h"), (OPUS, "30", 90_000, 85_000, 0, "none")]
    db = _ledger(tmp_path / "monitor.db", *rows)
    decision = _decide({"model": OPUS}, db)
    assert decision.cache_state == "warm"
    assert 1_790 <= decision.seconds_since_last_turn <= 1_810
    assert scan_recent_reroute_opportunities(db)["sessions"][0]["cache_state"] == "warm"


def test_an_old_cache_is_expired_whatever_came_after_it(tmp_path: Path):
    """The cache ages from its last use, the session from its last request."""
    rows = [(OPUS, "10", 85_000, 0, 85_000, "5m"), (OPUS, "1", 900, 0, 0, "none")]
    decision = _decide({"model": OPUS}, _ledger(tmp_path / "monitor.db", *rows))
    assert decision.cache_state == "expired"
    assert decision.seconds_since_last_turn < 70


def test_the_check_and_the_status_agree_about_one_session(tmp_path: Path, capsys):
    """`check --session` without a model took Sonnet, which has no cache in this session."""
    rows = [
        ("claude-haiku-4-5", "3", 900, 0, 0, "none"),  # a title request
        (OPUS, "2", 100, 0, 85_000, "1h"),
        (OPUS, "1", 100, 0, 85_000, "1h"),
    ]
    db = _ledger(tmp_path / "monitor.db", *rows)
    (status,) = scan_recent_reroute_opportunities(db)["sessions"]
    assert (status["model"], status["cache_state"]) == (OPUS, "warm")

    def check(*more: str) -> dict[str, Any]:
        args = build_parser().parse_args(["reroute", "check", "--db", str(db), "--json", *more])
        assert args.func(args) == 0
        return json.loads(capsys.readouterr().out)

    for more in ([], ["--prompt", "go on"], ["--model", OPUS]):
        result = check("--session", "s", *more)
        assert (result["model"], result["cache_state"]) == (OPUS, "warm")
    assert check("--session", "s", "--model", "claude-haiku-4-5")["cache_state"] == "cold"
    for more in ([], ["--session", "unknown"]):
        assert check(*more)["model"] == "claude-sonnet-4-6"


def test_the_scan_uses_the_price_of_the_reported_lifetime(tmp_path: Path):
    def saving(reported):
        db = _ledger(tmp_path / f"{reported}.db", (OPUS, "90", 85_000, 84_000, 900, reported))
        return scan_recent_reroute_opportunities(db)["sessions"][0]["savings_usd"]

    assert saving("1h") > saving("5m") + 0.1


@pytest.mark.parametrize("other", [(OPUS, 900), ("claude-haiku-4-5", 60_000)])
def test_a_request_without_a_cache_says_nothing_about_it(tmp_path: Path, other):
    """A title request behind each answer made the whole session look cold."""
    model, size = other
    rows = [(OPUS, "2", 85_000, 80_000, 4_000, "1h"), (model, "1", size, 0, 0, "none")]
    db = _ledger(tmp_path / "monitor.db", *rows)
    assert _decide({"model": OPUS}, db).cache_state == "warm"
    # The other model has no cache of this conversation.
    if model != OPUS:
        assert _decide({"model": model}, db).cache_state == "cold"
        assert _decide({"model": "claude-sonnet-5-5"}, db).cache_state == "cold"
    else:
        assert scan_recent_reroute_opportunities(db)["sessions"][0]["cache_state"] == "warm"


def _both_doors(db: Path, model: str = OPUS) -> set[str]:
    (status,) = scan_recent_reroute_opportunities(db)["sessions"]
    assert status["model"] == model
    return {status["cache_state"], _decide({"model": model}, db).cache_state}


def test_the_cache_of_another_model_says_nothing(tmp_path: Path):
    """Neither its age nor its lifetime."""
    haiku = "claude-haiku-4-5"
    old = [(haiku, "70", 900, 0, 60_000, "1h"), (OPUS, "1", 100, 0, 85_000, "5m")]
    assert _both_doors(_ledger(tmp_path / "age.db", *old)) == {"warm"}
    short = [(OPUS, "20", 100, 0, 85_000, "1h"), (haiku, "19", 900, 0, 60_000, "5m")]
    short += [(OPUS, "18", 85_000, 0, 0, "none")]
    assert _both_doors(_ledger(tmp_path / "lifetime.db", *short)) == {"warm"}


def test_only_claude_reports_a_lifetime(tmp_path: Path):
    db = _ledger(tmp_path / "monitor.db", ("kimi-k2", "7", 100, 0, 85_000, "1h"))
    assert _both_doors(db, "kimi-k2") == {"expired"}


def test_a_text_in_a_cache_column_is_no_use_of_the_cache(tmp_path: Path):
    """One such row made the whole status empty."""
    rows = [(OPUS, "90", 100, 0, 85_000, "1h"), (OPUS, "1", 85_000, "n/a", "n/a", "1h")]
    assert _both_doors(_ledger(tmp_path / "monitor.db", *rows)) == {"expired"}


@pytest.mark.parametrize(
    "model, reported, lifetime",
    [(OPUS, "5m", 300), (OPUS, "1h", 3_600), ("gpt-5", None, 1_800), ("gpt-4o", None, 900)],
)
@pytest.mark.parametrize("early, state", [(1, "warm"), (0, "expired")])
def test_a_cache_expires_exactly_at_its_lifetime(
    tmp_path: Path, monkeypatch, model, reported, lifetime, early, state
):
    db = _ledger(tmp_path / "monitor.db", (model, "0", 100, 0, 85_000, reported))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE requests SET timestamp = '2026-12-01T10:00:00Z'")
    now = datetime(2026, 12, 1, 10, tzinfo=timezone.utc).timestamp() + lifetime - early
    config = RerouteConfig(write_handoff_pak=False, cache_ttl_seconds=900)
    body = {"model": model, "messages": [{"role": "user", "content": "go on"}]}
    decision = evaluate_reroute(body, db_path=db, session_id="s", config=config, now_epoch=now)
    assert decision.cache_state == state
    monkeypatch.setattr("tokenpak.proxy.reroute.time.time", lambda: now)
    (status,) = scan_recent_reroute_opportunities(db, config=config, hours=0)["sessions"]
    assert status["cache_state"] == state


def test_a_ledger_without_cache_columns_says_cold(tmp_path: Path):
    db = tmp_path / "monitor.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE requests (id, timestamp, session_id, input_tokens)")
        conn.execute("INSERT INTO requests VALUES (1, datetime('now'), 's', 85000)")
    decision = _decide({}, db)
    assert (decision.cache_state, decision.caching_active) == ("cold", False)
    assert scan_recent_reroute_opportunities(db)["sessions"][0]["cache_state"] == "cold"


@pytest.mark.parametrize(
    "body, reported, write, read",
    [
        (_marked(None), None, 5.0, 0.2),
        ({"model": OPUS}, None, 5.0, 0.2),
        (_marked("1h"), None, 8.0, 0.2),
        (
            _marked("1h") | {"tools": [{"name": "a", "cache_control": {"type": "ephemeral"}}]},
            None,
            5.0,
            0.2,
        ),
        # Automatic caching has its marker beside the messages.
        ({"model": OPUS, "cache_control": {"type": "ephemeral", "ttl": "1h"}}, "5m", 8.0, 0.2),
        ({"model": OPUS, "cache_control": {"type": "ephemeral"}}, "1h", 5.0, 0.2),
        (
            {"model": OPUS, "tools": [{"function": {"cache_control": {"ttl": "1h"}}}]},
            "5m",
            8.0,
            0.2,
        ),
        ({"model": OPUS}, "1h", 8.0, 0.2),
        ({"model": OPUS}, "mixed", 5.0, 0.2),
        # The next write has the lifetime that the request asks for.
        (_marked("1h"), "5m", 8.0, 0.2),
        (_marked(None), "1h", 5.0, 0.2),
        ({"model": "gpt-5.6-sol"}, None, 6.25, 0.5),
        ({"model": "gpt-6.2-sol"}, None, 2.5, 0.1),
        ({"model": "gpt-6.2-sol", "prompt_cache_options": {"ttl": "12h"}}, None, 5.0, 0.1),
        # No price for a write, and a cache without markers.
        ({"model": "gpt-5"}, None, 1.25, 0.125),
        (_marked("1h") | {"model": "gpt-5.6-sol"}, None, 6.25, 0.5),
        ({"model": "gemini-2.5-pro"}, None, 1.5, 0.15),
    ],
)
def test_the_cost_of_each_turn_follows_the_provider(body, reported, write, read):
    """The first request writes everything, later ones the last answer and the new message."""
    decision = _decide(
        body,
        cache_state_override="expired",
        cache_lifetime_override=reported,
        horizon_turns_override=2,
    )
    from tokenpak.models import get_pricing

    output = 600 * get_pricing(body["model"]).output_per_mtok
    first = 85_400 * write + output
    second = 85_400 * read + (400 + 600) * write + output
    assert decision.turn1_continue_usd == pytest.approx(first / 1e6)
    assert decision.continue_cost_usd == pytest.approx((first + second) / 1e6)
    assert decision.turn1_cold_start_usd == pytest.approx(
        ((20_400 + decision.effective_handoff_tokens) * write + output) / 1e6
    )


def test_a_warm_request_reads_the_history_and_writes_the_message():
    decision = _decide(_marked("1h"), cache_state_override="warm", horizon_turns_override=1)
    assert decision.continue_cost_usd == pytest.approx((85_000 * 0.2 + 400 * 8 + 600 * 20) / 1e6)


def test_without_a_cache_each_turn_pays_the_input_price_for_everything():
    decision = _decide({"model": OPUS}, horizon_turns_override=3)
    assert not decision.caching_active

    def turns(first):
        tokens = first + (first + 1_000) + (first + 2_000)
        return pytest.approx((tokens * 4 + 3 * 600 * 20) / 1e6)

    assert decision.continue_cost_usd == turns(85_400)
    assert decision.cold_start_cost_usd == turns(20_400 + decision.effective_handoff_tokens)


def test_a_request_without_a_model_has_the_default_price():
    decision = _decide(_marked("1h") | {"model": ""}, cache_state_override="cold")
    assert decision.turn1_continue_usd == pytest.approx((85_400 * 3 * 2 + 600 * 15) / 1e6)


def test_a_long_prompt_costs_more_per_token():
    """Each turn of each side has the price for its own size."""
    decision = _decide(
        {"model": "gpt-5.6-sol"},
        cache_state_override="warm",
        horizon_turns_override=2,
        history_tokens_override=251_100,
    )
    first = 271_100 * 0.5 + 400 * 6.25 + 600 * 30  # 271,500 tokens
    second = 271_500 * 1.0 + 1_000 * 12.5 + 600 * 45  # 272,500 tokens
    assert decision.turn1_continue_usd == pytest.approx(first / 1e6)
    assert decision.continue_cost_usd == pytest.approx((first + second) / 1e6)
    fresh = 20_400 + decision.effective_handoff_tokens
    cold = fresh * 6.25 + 600 * 30 + fresh * 0.5 + 1_000 * 6.25 + 600 * 30
    assert decision.cold_start_cost_usd == pytest.approx(cold / 1e6)


@pytest.mark.parametrize(
    "model, cached",
    [
        ("gpt-5", True),
        ("gpt-6.2-sol", True),
        ("gpt-4-turbo", False),  # no price for cached input
        ("gpt-5.5-pro", False),  # cached input has the normal price
        (OPUS, False),
        ("gemini-3-pro", False),
    ],
)
def test_openai_caches_without_markers(model, cached):
    """Every turn of a new GPT session was charged at the full input price."""
    decision = _decide({"model": model}, horizon_turns_override=2)
    assert (decision.cache_state, decision.caching_active) == ("cold", cached)
    marked = _decide({**_marked(None), "model": OPUS}, cache_state_override="cold")
    assert marked.turn1_continue_usd == pytest.approx((85_400 * 5 + 600 * 20) / 1e6)


def test_a_warm_one_hour_session_continues(tmp_path: Path):
    """With the 5-minute price, a fresh session seemed to save money here."""
    db = _ledger(tmp_path / "monitor.db", (OPUS, "20", 85_000, 80_000, 4_000, "1h"))
    decision = _decide({"model": OPUS}, db, horizon_turns_override=6)
    assert decision.action == "continue"
    assert decision.savings_usd < 0


@pytest.mark.parametrize("name", ["config.json", "config.yaml"])
@pytest.mark.parametrize(
    "value, on",
    [("0", False), ("1", True), ("false", False), ('"0"', False), ("true", True)]
    + [(other, True) for other in ("null", "2", "-1", "0.5", '"unknown"', "[]", "{}")],
)
def test_zero_in_the_settings_turns_a_switch_off(tmp_path, monkeypatch, name, value, on):
    for variable in ("ENABLED", "MODE", "WRITE_HANDOFF"):
        monkeypatch.delenv(f"TOKENPAK_REROUTE_{variable}", raising=False)
    path = tmp_path / name
    path.write_text('{"reroute": {"write_handoff_pak": %s}}' % value, encoding="utf-8")
    assert load_reroute_config(path).write_handoff_pak is on
    path.write_text('{"reroute": {"enabled": %s}}' % value, encoding="utf-8")
    assert (load_reroute_config(path).mode != "off") is on

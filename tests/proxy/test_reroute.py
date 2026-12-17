# SPDX-License-Identifier: Apache-2.0
"""Tests for TIP Session Reroute (continue-vs-cold-start forecasting, topic drift,
TIP Handoff Paks, proxy advise/enforce hook, POST /v1/messages/reroute, and CLI).
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import sqlite3
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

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
from tokenpak.proxy.server import ProxyServer, _ProxyHandler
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


def test_default_handoff_returns_seed_without_writing(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    cfg = load_reroute_config(tmp_path / "absent.yaml")
    decision = evaluate_reroute(
        {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "Continue testing"}],
        },
        config=cfg,
        cache_state_override="expired",
        history_tokens_override=80_000,
    )
    assert decision.action == "reroute"
    assert "Continue testing" in decision.seed_prompt
    assert not (tmp_path / "paks" / "handoffs").exists()
    assert decision.handoff_pak_path is None
    assert RerouteConfig().write_handoff_pak is False
    assert cfg.write_handoff_pak is False


@pytest.mark.parametrize("value", [False, None, [], {}, 0, 1, -1, 1.5, "unknown", "\ud800"])
def test_persistence_config_requires_recognized_opt_in(tmp_path, value):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"reroute": {"write_handoff_pak": value}}), encoding="utf-8")
    assert not load_reroute_config(path).write_handoff_pak


@pytest.mark.parametrize("drift", [0.0, 0.9])
def test_configured_handoff_redacts_before_truncating(monkeypatch, tmp_path, drift):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    config = tmp_path / "config.json"
    config.write_text('{"reroute": {"write_handoff_pak": true}}', encoding="utf-8")
    secret = "synthetic" * 4
    standalone = "sk" + "-" + "dummy" * 6
    body = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {"role": "assistant", "content": "Earlier state " + standalone},
            {"role": "assistant", "content": "State " + "a" * 295 + "\napi_key=" + secret},
            {"role": "user", "content": "Next task " + "b" * 975 + "\napi_key=" + secret},
        ],
    }
    decision = evaluate_reroute(
        body,
        config=load_reroute_config(config),
        session_id="test",
        cache_state_override="expired",
        history_tokens_override=80_000,
        drift_override=drift,
    )
    path = Path(decision.handoff_pak_path)
    assert path.parent == tmp_path / "paks" / "handoffs"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert Pak.from_dict(saved["pak"]).summary == decision.seed_prompt == saved["seed_prompt"]
    assert "Next task " in decision.seed_prompt
    if drift == 0.0:
        assert "State " in decision.seed_prompt
        assert "Earlier state [REDACTED-SK]" in decision.seed_prompt
    assert secret[:5] not in decision.seed_prompt
    assert secret[:5] not in json.dumps(saved)
    assert "[REDACTED:generic-api-key]" in saved["pak"]["reroute_metadata"]["next_task"]


def test_topic_drift_reports_only_redacted_file_references():
    secret = "synthetic" * 4
    result = compute_topic_drift(
        [
            {"role": "user", "content": "Review tests/old.py"},
            {"role": "assistant", "content": 'password="' + secret + '.json"'},
            {
                "role": "user",
                "content": 'Switch gears to tests/new.py\npassword="' + secret + '.py"',
            },
        ]
    )
    assert result.label == "topic_pivot"
    assert result.new_files == ("tests/new.py",)
    assert result.history_files == ("tests/old.py",)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX file modes")
@pytest.mark.parametrize("existing", [None, b"", b"\xef\xbb\xbf", b"old content", "link"])
def test_handoff_file_modes(monkeypatch, tmp_path, existing):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "1")
    directory = tmp_path / "paks" / "handoffs"
    path = directory / "reroute_default.pak.json"
    target = path
    if existing is not None:
        directory.mkdir(parents=True, mode=0o755)
        if existing == "link":
            target = tmp_path / "existing.pak.json"
            path.symlink_to(target)
            target.write_bytes(b"old content")
        else:
            target.write_bytes(existing)
        target.chmod(0o644)
    decision = evaluate_reroute(
        {"model": "claude-sonnet-4-6", "messages": []},
        cache_state_override="expired",
        history_tokens_override=80_000,
    )
    assert decision.handoff_pak_path == str(path)
    assert path.is_symlink() is (existing == "link")
    assert path.read_bytes() == target.read_bytes()
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert Pak.from_dict(json.loads(path.read_bytes())["pak"]).summary == decision.seed_prompt


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX file modes")
@pytest.mark.parametrize("denied", ["directory", "file"])
def test_handoff_write_preserves_existing_file_when_mode_cannot_be_set(
    monkeypatch, tmp_path, denied
):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "1")
    directory = tmp_path / "paks" / "handoffs"
    directory.mkdir(parents=True)
    path = directory / "reroute_default.pak.json"
    path.write_bytes(b"old content")

    def deny(*args, **kwargs):
        raise PermissionError("test mode change denied")

    if denied == "directory":
        monkeypatch.setattr(Path, "chmod", deny)
    else:
        monkeypatch.setattr(os, "fchmod", deny)
    decision = evaluate_reroute(
        {"model": "claude-sonnet-4-6", "messages": []},
        cache_state_override="expired",
        history_tokens_override=80_000,
    )
    assert decision.seed_prompt
    assert decision.handoff_pak_path is None
    assert path.read_bytes() == b"old content"


def test_bypass_directive_detection():
    body_skip = {"messages": [{"role": "user", "content": "[TIP: reroute=skip] Keep going here."}]}
    body_allow = {"messages": [{"role": "user", "content": "[TIP: allow=once] Continue please."}]}
    body_normal = {
        "messages": [{"role": "user", "content": "Mention [TIP: reroute=skip] mid-text."}]
    }
    assert has_reroute_skip_directive(body_skip) is True
    assert has_reroute_skip_directive(body_allow) is True
    assert has_reroute_skip_directive(body_normal) is False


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
    assert err["bypass_directive"] == "[TIP: reroute=skip]"
    assert err["savings_usd"] > 0
    assert err["seed_prompt"]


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


def test_cli_reroute_simulate_check_pack_status(
    monkeypatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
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
    secret = "synthetic" * 4
    session = "synthetic-session@example.test"
    model = "synthetic-model@example.test"
    req_file.write_text(
        json.dumps(
            {
                "model": model,
                "messages": _make_large_session_messages(
                    last_prompt=(
                        "Switch gears to Kubernetes ingress in infra/k8s/ingress.yaml\napi_key="
                        + secret
                    ),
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
            "--session",
            session,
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
    assert chk_out["tip_handoff_pak"]["pak_type"] == "handoff"

    # pack --out
    pak_out = tmp_path / "handoff.pak.json"
    args_pack = parser.parse_args(
        [
            "reroute",
            "pack",
            "--request-json",
            str(req_file),
            "--session",
            session,
            "--out",
            str(pak_out),
            "--json",
        ]
    )
    assert args_pack.func(args_pack) == 0
    pack_json = json.loads(capsys.readouterr().out)
    assert pak_out.is_file()
    assert Pak.from_dict(pack_json["pak"]).pak_type == PakSubtype.HANDOFF

    # status --json
    args_st = parser.parse_args(["reroute", "status", "--db", str(tmp_path / "empty.db"), "--json"])
    assert args_st.func(args_st) == 0
    st_json = json.loads(capsys.readouterr().out)
    assert st_json["config"]["mode"] in ("advise", "enforce", "off")
    assert st_json["scan"]["sessions_scanned"] == 0
    disk_pack = json.loads(pak_out.read_bytes())
    assert Pak.from_dict(disk_pack["pak"]).summary == disk_pack["seed_prompt"]
    assert secret not in chk_out["seed_prompt"]
    assert secret not in pack_json["seed_prompt"]
    assert secret not in disk_pack["seed_prompt"]
    for pak in (chk_out["tip_handoff_pak"], pack_json["pak"], disk_pack["pak"]):
        assert session not in json.dumps(pak)
        assert model not in json.dumps(pak)


# ---------------------------------------------------------------------------
# Live Proxy HTTP Integration Tests (/v1/messages/reroute + advise/enforce)
# ---------------------------------------------------------------------------


@pytest.fixture
def post_reroute(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", tmp_path / "monitor.db")

    class RerouteServer(HTTPServer):
        proxy_server = SimpleNamespace(shutdown=SimpleNamespace(is_shutting_down=False))

    with RerouteServer(("127.0.0.1", 0), _ProxyHandler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()

        def post(payload, headers=None):
            conn = http.client.HTTPConnection(*server.server_address, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/v1/messages/reroute",
                    payload if isinstance(payload, bytes) else json.dumps(payload).encode(),
                    {
                        "Content-Type": "application/json",
                        "Origin": "https://example.test",
                        **(headers or {}),
                    },
                )
                response = conn.getresponse()
                return response, json.loads(response.read())
            finally:
                conn.close()

        try:
            yield post
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    ("enabled", "opt_in", "writes", "includes_seed"),
    [
        (True, {}, False, True),
        (True, {"include_handoff": True}, True, True),
        (False, {"include_handoff": True}, False, True),
        *[
            (True, {"include_handoff": value}, False, False)
            for value in (
                False,
                "true",
                1,
                0,
                None,
                [],
                {},
                [True],
                -1,
                1.5,
                float("nan"),
                float("inf"),
                "\ud800",
            )
        ],
    ],
)
def test_reroute_endpoint_handoff_opt_in(
    monkeypatch, tmp_path, post_reroute, enabled, opt_in, writes, includes_seed
):
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", str(int(enabled)))
    secret = "synthetic" * 4
    payload = {
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "Continue\napi_key=" + secret}],
        "history_tokens": 80_000,
        "cache_state": "expired",
        **opt_in,
    }

    response, result = post_reroute(payload)
    assert response.status == 200
    assert result["action"] == "reroute"
    paths = list((tmp_path / "paks" / "handoffs").glob("*.pak.json"))
    assert bool(paths) is writes
    assert bool(result["handoff_pak_path"]) is writes
    assert bool(result["seed_prompt"]) is includes_seed
    assert secret not in json.dumps(result)
    if writes:
        saved = json.loads(paths[0].read_bytes())
        assert Pak.from_dict(saved["pak"]).summary == result["seed_prompt"]
        assert secret not in json.dumps(saved)
    assert response.getheader("Access-Control-Allow-Origin") is None


@pytest.mark.parametrize(
    ("field", "include_handoff"), [("model", True), ("model", False), ("messages", True)]
)
def test_reroute_endpoint_refuses_invalid_utf8_text(post_reroute, field, include_handoff):
    payload = {"model": "claude-sonnet-4-6", "messages": [], "history_tokens": 80_000}
    payload[field] = "\ud800" if field == "model" else [{"role": "user", "content": "\ud800"}]
    payload["include_handoff"] = include_handoff
    response, result = post_reroute(payload)
    assert response.status == 400
    assert result["error"]["message"].endswith("valid UTF-8 text")
    assert field in result["error"]["message"]


@pytest.mark.parametrize("drift", [0.0, 0.9])
@pytest.mark.parametrize("field", ["seed", "scope", "session", "model", "filename"])
def test_reroute_endpoint_redacts_handoff_identifiers(monkeypatch, post_reroute, drift, field):
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "1")
    session = "synthetic-session@example.test"
    model = "synthetic-model@example.test"
    response, result = post_reroute(
        {
            "model": model,
            "messages": [{"role": "user", "content": f"Continue with {session}"}],
            "history_tokens": 80_000,
            "cache_state": "expired",
            "drift": drift,
            "include_handoff": True,
        },
        {"X-TokenPak-Session": session},
    )
    assert response.status == 200
    path = Path(result["handoff_pak_path"])
    saved = json.loads(path.read_bytes())
    assert Pak.from_dict(saved["pak"]).summary == saved["seed_prompt"]
    assert saved == {"pak": result["tip_handoff_pak"], "seed_prompt": result["seed_prompt"]}
    pak = saved["pak"]
    values = {
        "seed": saved["seed_prompt"],
        "scope": pak["scope"]["project"],
        "session": pak["reroute_metadata"]["source_session_id"],
        "model": pak["reroute_metadata"]["model"],
        "filename": path.name,
    }
    assert "synthetic-session" not in values[field]
    assert "synthetic-model" not in values[field]


@pytest.mark.parametrize("sessions", [("sample/a", "sample_a"), ("", "default")])
def test_managed_handoff_paths_keep_sessions_distinct(monkeypatch, post_reroute, sessions):
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "1")
    payload = {
        "model": "claude-sonnet-4-6",
        "history_tokens": 80_000,
        "cache_state": "expired",
        "include_handoff": True,
    }
    paths = []
    for session in (*sessions, sessions[0]):
        response, result = post_reroute(payload, {"X-TokenPak-Session": session})
        assert response.status == 200
        assert result["session_id"] == session
        paths.append(Path(result["handoff_pak_path"]))
    assert paths[0] == paths[2]
    assert paths[0] != paths[1]
    assert all(path.is_file() for path in paths)


@pytest.mark.parametrize("field", ["session_id", "model"])
def test_handoff_builder_refuses_unencodable_identifiers(tmp_path, field):
    identifiers = {"session_id": "session", "model": "claude-sonnet-4-6"}
    identifiers[field] = "\ud800"
    with pytest.raises(ValueError, match=field):
        evaluate_reroute(
            {"model": identifiers["model"]},
            session_id=identifiers["session_id"],
            config=RerouteConfig(write_handoff_pak=True, handoff_dir=str(tmp_path)),
            cache_state_override="expired",
            history_tokens_override=80_000,
        )
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        (b"[]", {"Content-Length": "bad"}),
        (b"[" * 100_000 + b"]" * 100_000, {}),
    ],
    ids=["bad-length", "deep-json"],
)
def test_reroute_endpoint_returns_json_for_parse_errors(post_reroute, body, headers):
    response, result = post_reroute(body, headers)
    assert response.status == 400
    assert result["error"]["type"] == "invalid_request_error"
    assert response.getheader("Access-Control-Allow-Origin") is None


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
        assert "Switch gears to Kubernetes ingress" in err_json["error"]["seed_prompt"]
        assert err_json["error"]["handoff_pak_path"] is None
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

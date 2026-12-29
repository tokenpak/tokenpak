# SPDX-License-Identifier: Apache-2.0
"""Tests for TokenPak TIP Control-Plane CLI UI/UX, watch HUD, cache-audit
invalidation cost estimates, setup flags, plugin warning hygiene, and
dashboard TIP Control-Plane panels.
"""

from __future__ import annotations

import logging
import sqlite3
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from tokenpak import _cli_core
from tokenpak.cli._ui import (
    badge,
    fmt_tokens,
    fmt_usd,
    render_table,
    render_watch_frame,
    style,
    visible_len,
)
from tokenpak.cli.commands import setup as setup_cmd
from tokenpak.dashboard import DASHBOARD_DIR
from tokenpak.plugins.registry import PluginRegistry
from tokenpak.proxy.cache_audit import run_cache_audit


def test_ui_formatters_and_ansi_alignment():
    assert fmt_usd(0) == "$0.00"
    assert fmt_usd(1242.08) == "$1,242.08"
    assert fmt_usd(0.0042) == "$0.0042"
    assert fmt_usd(-3.5) == "-$3.50"
    assert fmt_usd(2.5, signed=True) == "+$2.50"

    assert fmt_tokens(840) == "840"
    assert fmt_tokens(36_500) == "36.5k"
    assert fmt_tokens(1_250_000) == "1.2M"

    colored = badge("REROUTE", "warn", use_color=True)
    assert visible_len(colored) == len("[REROUTE]")
    plain = style("hello", "ok", use_color=False)
    assert plain == "hello"

    lines = render_table(
        ["Model", "Net"],
        [[style("claude-sonnet-4-6", "ok", use_color=False), "$1,218.45"]],
        alignments=["l", "r"],
    )
    assert len(lines) == 3
    assert "claude-sonnet-4-6" in lines[2]
    assert "$1,218.45" in lines[2]


def test_render_watch_frame_offline_and_live():
    with patch("tokenpak.cli._ui._fetch_json", return_value=None):
        frame = render_watch_frame("http://127.0.0.1:8766", use_color=False)
    assert "[OFFLINE]" in frame
    assert "tokenpak start" in frame

    def _fake_fetch(url: str, *, method: str = "GET", body=None):
        if url.endswith("/health"):
            return {"status": "ok", "in_flight_requests": 1}
        if "/session-economics" in url:
            return {
                "facts": {"cost_usd": {"state": "observed", "value": 1.25}},
                "session": {"turns_observed": 7},
                "runway": {"guard_state": "allow"},
            }
        if "/cache-audit" in url:
            return {
                "summary": {
                    "requests": 40,
                    "cache_hit_rate": 0.925,
                    "cache_read_share": 0.64,
                    "net_cache_savings_usd": 14.5,
                },
                "invalidations": [{"event_type": "tools_changed", "count": 2}],
            }
        if "/paks/handoffs" in url:
            return {"count": 2, "handoffs": []}
        return None

    with patch("tokenpak.cli._ui._fetch_json", side_effect=_fake_fetch):
        live = render_watch_frame("http://127.0.0.1:8766", use_color=False)
    assert "[OK]" in live
    assert "[ALLOW]  session $1.25 (7 turns)" in live
    assert "92.5% hit" in live
    assert "64.0% input reused" in live
    assert "$14.50 net saved" in live
    assert "tools_changed" in live
    assert "saved Handoff Paks: 2" in live


def test_plugin_registry_ignores_malformed_non_dotted_entry_without_warning(caplog):
    reg = PluginRegistry()
    with caplog.at_level(logging.WARNING, logger="tokenpak.plugins.registry"):
        reg._load_plugin_path("a")
        reg._load_plugin_path("")
    assert caplog.records == []


def test_setup_openai_proxy_default_port_is_8766():
    assert setup_cmd.OPENAI_PROXY_URL.endswith(":8766")


def test_cache_audit_estimates_invalidation_usd_when_zero(tmp_path: Path):
    db = tmp_path / "monitor.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE requests (
            timestamp TEXT,
            status_code INTEGER,
            model TEXT,
            input_tokens INTEGER,
            cache_read_tokens INTEGER,
            cache_creation_tokens INTEGER,
            ttfb_ms REAL,
            stream_duration_ms REAL
        );
        CREATE TABLE cache_invalidations (
            timestamp TEXT,
            event_type TEXT,
            estimated_lost_savings_usd REAL
        );
        """
    )
    conn.execute(
        "INSERT INTO requests VALUES (datetime('now'), 200, 'claude-sonnet-4-6', 1000, 100000, 5000, 400, 1200)"
    )
    conn.execute("INSERT INTO cache_invalidations VALUES (datetime('now'), 'tools_changed', 0.0)")
    conn.execute("INSERT INTO cache_invalidations VALUES (datetime('now'), 'tools_changed', 0.0)")
    conn.commit()
    conn.close()

    report = run_cache_audit(db, hours=24)
    assert len(report["invalidations"]) == 1
    inv = report["invalidations"][0]
    assert inv["event_type"] == "tools_changed"
    assert inv["count"] == 2
    assert inv["estimated_lost_savings_usd"] > 0.0
    assert inv["lost_savings_source"] == "estimated"


def test_setup_writes_reroute_mode_and_daily_budget(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(k, raising=False)

    rc = _cli_core.cmd_setup(
        Namespace(
            profile="balanced",
            yes=True,
            port=8766,
            start=False,
            reroute_mode="enforce",
            budget_daily=25.0,
        )
    )
    assert rc == 0
    cfg = yaml.safe_load((tmp_path / ".tpk" / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["reroute"]["mode"] == "enforce"
    # TPK-013: the proxy has no daily budget cap. Spend Guard refuses the
    # unknown ``daily_budget_usd`` key and fails closed on every request, so
    # setup must not write it, and must say the flag was not applied.
    assert "spend_guard" not in cfg
    assert "tip_spend_guard" not in cfg
    from tokenpak.proxy.spend_guard.policy import load_config

    assert load_config(cfg).enabled is True
    out = capsys.readouterr().out
    assert "--budget-daily was not applied" in out
    assert "daily cap: $" not in out


def test_dashboard_exposes_tip_control_plane_panels():
    html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="kpi-strip"' in html
    assert 'id="cache-forensics-panel"' in html
    assert 'id="reroute-panel"' in html
    assert 'id="flight-recorder-panel"' in html
    assert "/v1/cache-audit" in html
    assert "/v1/reroute/scan" in html
    assert "/v1/paks/handoffs" in html
    assert "/v1/guard/summary" in html
    assert "__copySeed" in html


def _setup_args(**overrides) -> Namespace:
    values = dict(
        profile="balanced",
        yes=True,
        port=8766,
        start=False,
        reroute_mode=None,
        budget_daily=None,
    )
    values.update(overrides)
    return Namespace(**values)


def _isolated_home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(k, raising=False)


def test_setup_budget_daily_config_lets_a_normal_request_forward(tmp_path: Path, monkeypatch):
    """TPK-013: `setup --budget-daily 20` must not leave the proxy refusing
    every request. The written config loads, and a normal request forwards."""
    _isolated_home(tmp_path, monkeypatch)
    assert _cli_core.cmd_setup(_setup_args(budget_daily=20.0)) == 0
    cfg_yaml = yaml.safe_load((tmp_path / ".tpk" / "config.yaml").read_text(encoding="utf-8"))

    from tokenpak.proxy import spend_guard
    from tokenpak.proxy.spend_guard import _sqlite
    from tokenpak.proxy.spend_guard.policy import load_config

    sg_cfg = load_config(cfg_yaml)
    sg_cfg.audit_db_path = str(tmp_path / "spend_guard.db")
    body = (
        b'{"model":"claude-opus-4-7","max_tokens":16,'
        b'"messages":[{"role":"user","content":"hello"}]}'
    )
    try:
        out = spend_guard.evaluate(body, "claude-opus-4-7", "setup-session", {}, config=sg_cfg)
    finally:
        _sqlite.reset_for_testing()
    assert out.kind == "forward"
    assert out.http_status == 200


@pytest.mark.parametrize("budget", [0.0, -5.0, float("nan"), float("inf"), 1e308])
def test_setup_budget_daily_any_value_is_not_written(tmp_path: Path, monkeypatch, capsys, budget):
    _isolated_home(tmp_path, monkeypatch)
    assert _cli_core.cmd_setup(_setup_args(budget_daily=budget)) == 0
    cfg = yaml.safe_load((tmp_path / ".tpk" / "config.yaml").read_text(encoding="utf-8"))
    assert "spend_guard" not in cfg
    assert "--budget-daily was not applied" in capsys.readouterr().out


def test_setup_without_budget_daily_prints_no_budget_note(tmp_path: Path, monkeypatch, capsys):
    _isolated_home(tmp_path, monkeypatch)
    assert _cli_core.cmd_setup(_setup_args()) == 0
    assert "--budget-daily" not in capsys.readouterr().out


def test_setup_writes_nothing_when_spend_guard_would_refuse_it(tmp_path: Path, monkeypatch, capsys):
    _isolated_home(tmp_path, monkeypatch)

    def refuse(_config):
        raise ValueError("Unknown spend_guard.example config key")

    monkeypatch.setattr("tokenpak.proxy.spend_guard.policy.load_config", refuse)
    assert _cli_core.cmd_setup(_setup_args()) == 2
    out = capsys.readouterr().out
    assert "Spend Guard would refuse this configuration" in out
    assert "No configuration was written." in out
    assert not (tmp_path / ".tpk" / "config.yaml").exists()


def test_setup_overwrite_clears_a_stale_daily_budget_key(tmp_path: Path, monkeypatch):
    """A config written by an earlier setup (which Spend Guard refuses) is
    replaced by `setup --yes`, and the replacement loads."""
    _isolated_home(tmp_path, monkeypatch)
    cfg_dir = tmp_path / ".tpk"
    cfg_dir.mkdir()
    (cfg_dir / "config.yaml").write_text(
        "proxy: {port: 8766}\nspend_guard: {daily_budget_usd: 25.0}\n", encoding="utf-8"
    )
    from tokenpak.proxy.spend_guard.policy import load_config

    stale = yaml.safe_load((cfg_dir / "config.yaml").read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="tokenpak setup --budget-daily"):
        load_config(stale)
    assert _cli_core.cmd_setup(_setup_args(budget_daily=25.0)) == 0
    fresh = yaml.safe_load((cfg_dir / "config.yaml").read_text(encoding="utf-8"))
    assert "spend_guard" not in fresh
    assert load_config(fresh).enabled is True

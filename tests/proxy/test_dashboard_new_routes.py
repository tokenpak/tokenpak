# SPDX-License-Identifier: Apache-2.0
"""GET /savings, /recent, /cache-stats (window_24h), and /metrics/dashboard
(window_24h) route tests.

These four surfaces feed the dashboard hero metric, cache strip, recent-
requests table, and compression chart. Each is dispatched through the real
``do_GET`` handler against a real ``ProxyServer`` instance with its monitor
pointed at a temporary SQLite database — no running proxy or network I/O
required.
"""

from __future__ import annotations

import io
import json
import sqlite3
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from tokenpak.proxy import server as proxy_server
from tokenpak.proxy.monitor import Monitor

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_server(tmp_path, with_monitor: bool = True) -> proxy_server.ProxyServer:
    ps = proxy_server.ProxyServer(host="127.0.0.1", port=0)
    if with_monitor:
        ps.monitor = Monitor(db_path=str(tmp_path / "monitor.db"))
    else:
        ps.monitor = None
    return ps


def _fake_handler(ps: proxy_server.ProxyServer, path: str):
    handler = object.__new__(proxy_server._ProxyHandler)
    handler.path = path
    handler.headers = {}
    handler.rfile = io.BytesIO()
    handler.wfile = io.BytesIO()
    handler.client_address = ("127.0.0.1", 12345)
    handler._sent_headers = []
    handler.server = SimpleNamespace(proxy_server=ps)
    handler._enforce_proxy_auth = lambda: True

    def send_response(code: int, *args, **kwargs) -> None:
        handler._status = code

    def send_header(name: str, value: str) -> None:
        handler._sent_headers.append((name, value))

    handler.send_response = send_response
    handler.send_header = send_header
    handler.end_headers = lambda: None
    return handler


def _get(ps: proxy_server.ProxyServer, path: str) -> Dict[str, Any]:
    handler = _fake_handler(ps, path)
    proxy_server._ProxyHandler.do_GET(handler)
    assert handler._status == 200
    return json.loads(handler.wfile.getvalue().decode())


def _insert_request(
    db_path,
    *,
    timestamp=None,
    model="claude-sonnet-4-6",
    input_tokens=0,
    output_tokens=0,
    estimated_cost=0.0,
    compressed_tokens=0,
    cache_read_tokens=0,
    cache_origin="proxy",
    attribution_source="unknown",
    would_have_saved=None,
):
    import sqlite3
    from datetime import datetime

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO requests (timestamp, model, input_tokens, output_tokens, "
            "estimated_cost, compressed_tokens, cache_read_tokens, cache_origin, "
            "attribution_source, would_have_saved) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                timestamp or datetime.now().isoformat(),
                model,
                input_tokens,
                output_tokens,
                estimated_cost,
                compressed_tokens,
                cache_read_tokens,
                cache_origin,
                attribution_source,
                would_have_saved if would_have_saved is not None else compressed_tokens,
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# /savings
# ---------------------------------------------------------------------------


class TestSavingsRoute:
    def test_unavailable_when_monitor_disabled(self, tmp_path):
        ps = _make_server(tmp_path, with_monitor=False)
        body = _get(ps, "/savings")
        assert body["available"] is False

    def test_available_with_real_data(self, tmp_path):
        from datetime import date

        ps = _make_server(tmp_path)
        today = date.today().isoformat()
        _insert_request(
            ps.monitor.db_path,
            timestamp=f"{today}T12:00:00",
            compressed_tokens=1000,
            cache_origin="proxy",
        )
        body = _get(ps, "/savings")
        assert body["available"] is True
        assert body["total_requests"] == 1
        assert body["total_tokens_saved"] >= 1000

    def test_empty_db_reports_available_with_zero_requests(self, tmp_path):
        ps = _make_server(tmp_path)
        body = _get(ps, "/savings")
        assert body["available"] is True
        assert body["total_requests"] == 0


# ---------------------------------------------------------------------------
# /recent
# ---------------------------------------------------------------------------


class TestRecentRoute:
    def test_empty_when_monitor_disabled(self, tmp_path):
        ps = _make_server(tmp_path, with_monitor=False)
        body = _get(ps, "/recent")
        assert body["requests"] == []

    def test_returns_inserted_rows(self, tmp_path):
        ps = _make_server(tmp_path)
        _insert_request(
            ps.monitor.db_path, model="claude-sonnet-4-6", input_tokens=100, output_tokens=50
        )
        body = _get(ps, "/recent")
        assert len(body["requests"]) == 1
        row = body["requests"][0]
        assert row["model"] == "claude-sonnet-4-6"
        assert row["input_tokens"] == 100
        assert row["output_tokens"] == 50

    def test_limit_query_param_caps_at_20(self, tmp_path):
        ps = _make_server(tmp_path)
        for i in range(25):
            _insert_request(ps.monitor.db_path, model=f"m{i}")
        body = _get(ps, "/recent?limit=100")
        assert len(body["requests"]) <= 20

    def test_limit_query_param_respected_below_20(self, tmp_path):
        ps = _make_server(tmp_path)
        for i in range(5):
            _insert_request(ps.monitor.db_path, model=f"m{i}")
        body = _get(ps, "/recent?limit=3")
        assert len(body["requests"]) == 3

    def test_bad_limit_falls_back_to_20(self, tmp_path):
        ps = _make_server(tmp_path)
        _insert_request(ps.monitor.db_path)
        body = _get(ps, "/recent?limit=not-a-number")
        assert len(body["requests"]) == 1  # only one row exists; no crash


# ---------------------------------------------------------------------------
# /cache-stats (window_24h)
# ---------------------------------------------------------------------------


class TestCacheStatsWindow:
    def test_window_24h_present_and_not_uptime_derived(self, tmp_path):
        ps = _make_server(tmp_path)
        _insert_request(ps.monitor.db_path, cache_read_tokens=500, cache_origin="proxy")
        _insert_request(ps.monitor.db_path, cache_read_tokens=500, cache_origin="client")
        body = _get(ps, "/cache-stats")
        assert "window_24h" in body
        window = body["window_24h"]
        assert window["total_requests"] == 2
        # A hit rate derived from real cache reads, not from proxy uptime —
        # both requests carry cache_read_tokens > 0, so both windows agree
        # at 1.0 regardless of how long the process has been running.
        assert window["hit_rate"] == 1.0
        assert window["tokenpak_hit_rate"] == 0.5
        assert window["cache_read_by_origin"] == {"client": 500, "proxy": 500, "unknown": 0}

    def test_window_24h_empty_db(self, tmp_path):
        ps = _make_server(tmp_path)
        body = _get(ps, "/cache-stats")
        window = body["window_24h"]
        assert window["total_requests"] == 0
        assert window["hit_rate"] == 0.0

    def test_window_24h_unavailable_when_monitor_disabled(self, tmp_path):
        ps = _make_server(tmp_path, with_monitor=False)
        body = _get(ps, "/cache-stats")
        assert "error" in body["window_24h"]


# ---------------------------------------------------------------------------
# /metrics/dashboard (window_24h)
# ---------------------------------------------------------------------------


class TestMetricsDashboardWindow:
    def test_window_24h_present_with_real_stats(self, tmp_path):
        ps = _make_server(tmp_path)
        _insert_request(ps.monitor.db_path, input_tokens=1000, compressed_tokens=300)
        body = _get(ps, "/metrics/dashboard")
        assert "window_24h" in body
        window = body["window_24h"]
        assert window["available"] is True
        assert window["requests"] == 1
        assert window["input_tokens"] == 1000
        assert window["compressed_tokens"] == 300

    def test_window_24h_unavailable_when_monitor_disabled(self, tmp_path):
        ps = _make_server(tmp_path, with_monitor=False)
        body = _get(ps, "/metrics/dashboard")
        assert body["window_24h"]["available"] is False

    def test_sessions_key_still_present(self, tmp_path):
        ps = _make_server(tmp_path)
        body = _get(ps, "/metrics/dashboard")
        assert "sessions" in body

    def test_sessions_batched_p50_latency(self, tmp_path):
        import sqlite3

        ps = _make_server(tmp_path)
        conn = sqlite3.connect(str(ps.monitor.db_path))
        try:
            for sid, lat in (
                ("sess-a", 100),
                ("sess-a", 300),
                ("sess-a", 200),
                ("sess-b", 40),
                ("sess-b", 80),
            ):
                conn.execute(
                    "INSERT INTO requests (timestamp, model, session_id, input_tokens, "
                    "output_tokens, estimated_cost, latency_ms) "
                    "VALUES ('2026-12-11T12:00:00', 'claude-sonnet-4-6', ?, 100, 50, 0.01, ?)",
                    (sid, lat),
                )
            conn.commit()
        finally:
            conn.close()

        body = _get(ps, "/metrics/dashboard")
        by_sid = {s["session_id"]: s for s in body["sessions"]}
        assert by_sid["sess-a"]["latency_p50"] == 200
        assert by_sid["sess-b"]["latency_p50"] == 60


# ---------------------------------------------------------------------------
# /v1/reroute/scan & /v1/spend-guard/summary (TIP Mission Control endpoints)
# ---------------------------------------------------------------------------


class TestRerouteScanRoute:
    def test_returns_config_and_scan_payload(self, tmp_path):
        ps = _make_server(tmp_path)
        body = _get(ps, "/v1/reroute/scan?hours=24")
        assert "config" in body
        assert "scan" in body
        assert "mode" in body["config"]
        assert "enabled" in body["config"]
        assert "sessions_scanned" in body["scan"]
        assert "reroute_candidates" in body["scan"]
        assert "estimated_saveable_usd" in body["scan"]
        assert isinstance(body["scan"]["sessions"], list)

    def test_supports_all_window_param(self, tmp_path):
        ps = _make_server(tmp_path)
        body = _get(ps, "/v1/reroute/scan?hours=all")
        assert body["scan"]["sessions_scanned"] == 0
        assert body["scan"]["reroute_candidates"] == 0


class TestSpendGuardSummaryRoute:
    def test_returns_policy_and_window_spend(self, tmp_path):
        ps = _make_server(tmp_path)
        _insert_request(
            ps.monitor.db_path,
            model="claude-sonnet-4-6",
            input_tokens=500,
            output_tokens=100,
            estimated_cost=1.25,
        )
        _insert_request(
            ps.monitor.db_path,
            model="claude-sonnet-4-6",
            input_tokens=500,
            output_tokens=100,
            estimated_cost=0.75,
        )
        body = _get(ps, "/v1/spend-guard/summary?hours=24")
        assert "config" in body
        assert "window" in body
        assert "counts" in body
        assert "recent_events" in body
        assert body["window_hours"] == 24
        assert body["window"]["requests"] == 2
        assert abs(body["window"]["spend_usd"] - 2.0) < 1e-4
        assert body["window"]["burn_usd_per_hr"] >= 0.0

    def test_supports_all_window_and_disabled_monitor(self, tmp_path):
        ps = _make_server(tmp_path, with_monitor=False)
        body = _get(ps, "/v1/spend-guard/summary?hours=all")
        assert body["window_hours"] is None
        assert "config" in body
        assert isinstance(body["recent_events"], list)

    def test_shows_the_rules_of_the_models_used_last(self, tmp_path, monkeypatch):
        """One rule, the other one, and both when both apply."""
        monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "300000")
        ps = _make_server(tmp_path)
        for model in ("gpt-5.5", "claude-sonnet-4-5", "gpt-6.3-astra", "gpt-5.5", "unknown"):
            _insert_request(ps.monitor.db_path, model=model)
        old = {"timestamp": "2020-01-01T00:00:00", "model": "gpt-4o"}
        _insert_request(ps.monitor.db_path, **old)
        body = _get(ps, "/v1/guard/summary?hours=24")
        rules = {limits["model"]: limits["rules"] for limits in body["model_limits"]}
        assert rules == {
            "gpt-5.5": ["user_fixed_limit", "default_fixed_limit"],
            "gpt-6.3-astra": ["window_percent", "user_fixed_limit"],
            "claude-sonnet-4-5": ["window_percent"],
        }
        assert list(rules)[0] == "gpt-5.5"  # the last one used
        assert body["config"]["block_tokens"] == 300_000
        everything = _get(ps, "/v1/guard/summary?hours=all")["model_limits"]
        assert "gpt-4o" in {limits["model"] for limits in everything}

    def test_hides_a_secret_in_the_name_of_a_model(self, tmp_path):
        secret = "AKIA" + "QZ7RTYLK3MNBV8WX"
        ps = _make_server(tmp_path)
        _insert_request(ps.monitor.db_path, model=f"claude-sonnet-4-5-{secret}")
        shown = _get(ps, "/v1/guard/summary?hours=24")["model_limits"]
        assert (secret in json.dumps(shown), shown[0]["context_window"]) == (False, 200_000)

    @pytest.mark.parametrize("durable", [True, False])
    def test_shows_the_settings_that_decide_a_request_now(self, tmp_path, monkeypatch, durable):
        """With durable reservations, admission reads the file again. Else it does not."""
        from tokenpak.core import config_loader
        from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting

        path = tmp_path / "config.yaml"
        audit = json.dumps(str(tmp_path / "guard.db"))
        always = f"reservations_enabled: {json.dumps(durable)}, audit_db_path: {audit}"
        path.write_text(f"tokenpak_guard: {{{always}}}\n", encoding="utf-8")
        monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
        for name in ("ENABLED", "RESERVATIONS_ENABLED"):
            monkeypatch.delenv(f"TOKENPAK_GUARD_{name}", raising=False)
            monkeypatch.delenv(f"TOKENPAK_SPEND_GUARD_{name}", raising=False)
        monkeypatch.setattr(config_loader, "_config", None)
        config_loader.load_config()  # The proxy reads the file at its start.
        ps = _make_server(tmp_path)
        _insert_request(ps.monitor.db_path, model="gpt-6.3-astra")
        body = {"model": "gpt-6.3-astra", "input": [{"role": "user", "content": "x" * 1_240_000}]}
        raw = json.dumps(body).encode()

        def refused():
            accounting = RequestAccounting(ps, {}, ledger_path=str(ps.monitor.db_path))
            answer = accounting.preview_admit(raw, "gpt-6.3-astra", "request", {})
            return answer is not None and answer.kind == "hard_block"

        def shown():
            body = _get(ps, "/v1/guard/summary?hours=24")
            (limits,) = body["model_limits"]
            return [entry["tokens"] for entry in limits["hard_stop"]], body["config"]

        assert (refused(), shown()[0]) == (False, [922_000])
        text = f"tokenpak_guard: {{{always}, block_tokens: 500000, hard_block_tokens: 300000}}\n"
        path.write_text(text, encoding="utf-8")
        limits, config = shown()
        assert refused() is durable
        assert limits == ([922_000, 300_000] if durable else [922_000])
        assert config["soft_context_pct"] == 90
        path.write_text(f"tokenpak_guard: {{{always}, default_context_window_percent: 50}}\n")
        assert shown()[1]["soft_context_pct"] == (50 if durable else 90)

    def test_shows_no_rule_but_the_events_when_the_settings_do_not_work(
        self, tmp_path, monkeypatch
    ):
        from tokenpak.core import config_loader
        from tokenpak.proxy.tokenpak_guard.audit import write_audit

        path, audit = tmp_path / "config.yaml", str(tmp_path / "own.db")
        section = f"reservations_enabled: true, audit_db_path: {json.dumps(audit)}"
        path.write_text(f"tokenpak_guard: {{{section}}}\n", encoding="utf-8")
        monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
        monkeypatch.setattr(config_loader, "_config", None)
        config_loader.load_config()
        ps = _make_server(tmp_path)
        _insert_request(ps.monitor.db_path, model="gpt-6.3-astra")
        write_audit(audit, event_type="block", session_id="s", decision_str="block")
        path.write_text(f"tokenpak_guard: {{{section}, no_such_name: 1}}\n", encoding="utf-8")
        body = _get(ps, "/v1/guard/summary?hours=24")
        assert (body["model_limits"], body["counts"]["blocks"]) == (None, 1)

    def test_a_ledger_without_requests_is_not_one_that_cannot_be_read(self, tmp_path):
        ps = _make_server(tmp_path)
        assert _get(ps, "/v1/guard/summary?hours=24")["model_limits"] == []
        with sqlite3.connect(ps.monitor.db_path) as conn:
            conn.execute("ALTER TABLE requests RENAME TO other")
        assert _get(ps, "/v1/guard/summary?hours=24")["model_limits"] is None


def test_cache_audit_uses_provider_totals_with_missing_observations(tmp_path):
    ps = _make_server(tmp_path)
    try:
        for provider_input, cached in [(100, 80), (5, 8)]:
            ps.monitor.log(
                model="example",
                input_tokens=999,
                output_tokens=42,
                cost=0,
                latency_ms=80,
                status_code=200,
                endpoint="local",
                provider_usage_provider="openai",
                provider_usage_source="provider_usage_object",
                provider_input_tokens=provider_input,
                provider_cache_read_tokens=cached,
            )
        assert ps.monitor.flush()
        summary = _get(ps, "/v1/cache-audit?hours=24&model=example")["summary"]
        assert summary["cache_hit_rate"] == 1
        assert summary["cache_read_share"] == 0.8
        assert summary["share_samples"] == 1
        assert summary["input_mix"] == {
            "cache_read_tokens": 80,
            "cache_creation_tokens": 0,
            "uncached_input_tokens": 20,
        }
    finally:
        ps.monitor.stop()

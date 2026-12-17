"""Request receipts are useful on a fresh installation and after the proxy exits."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tokenpak import _cli_core
from tokenpak.cli.exit_codes import EXIT_FAILURE, EXIT_NO_DATA
from tokenpak.proxy._monitor_usage import count, measurement, recorded_usage
from tokenpak.proxy.cache_audit import run_cache_audit


def _cli(home: Path, *args: str, encoding="utf-8", stdin=b""):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TOKENPAK_HOME=str(home / ".tpk"),
        TOKENPAK_PORT="1",
        TOKENPAK_NONINTERACTIVE="1",
        NO_COLOR="1",
        PYTHONIOENCODING=encoding + ":strict",
    )
    result = subprocess.run(
        [sys.executable, "-m", "tokenpak", *args],
        env=env,
        capture_output=True,
        input=stdin,
        timeout=30,
    )
    assert b"Traceback" not in result.stderr, result.stderr
    return result


def test_first_run_offline(tmp_path):
    last = _cli(tmp_path, "last", "--json")
    assert last.returncode == EXIT_NO_DATA
    data = json.loads(last.stdout)
    assert data["state"] == "no_data" and data["requests"] == []
    audit = _cli(tmp_path, "cache-audit", "--json")
    assert audit.returncode == 0
    data = json.loads(audit.stdout)
    assert data["summary"]["requests"] == 0
    assert data["db_path"] is None
    assert data["summary"]["cache_read_share"] is None
    assert "tokenpak serve" in data["recommendations"][0]
    assert not (tmp_path / ".tpk" / "monitor.db").exists()
    text = _cli(tmp_path, "cache-audit", encoding="cp1252")
    assert b"tokenpak demo" in text.stdout and b"$0.00" not in text.stdout
    assert json.loads(_cli(tmp_path, "models", "--raw").stdout) == []
    stats = _cli(tmp_path, "stats", "--raw")
    assert stats.returncode == 0
    assert "requests_total" in json.loads(stats.stdout)


def test_stats_after_shutdown_only_reads_committed_metadata(tmp_path):
    path = tmp_path / ".tpk" / "monitor.db"
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("""CREATE TABLE requests (
            timestamp TEXT, model TEXT, status_code INTEGER, input_tokens INTEGER,
            compressed_tokens INTEGER, latency_ms REAL, guard_reservation_id TEXT,
            provider_input_tokens INTEGER, request_body TEXT, session_id TEXT)""")
        writer.executemany(
            "INSERT INTO requests VALUES ('now', 'model', ?, ?, ?, ?, ?, 2, 'secret-body', 'private-id')",
            [
                (200, 100, 50, 12.5, ""),
                (200, 5000, 0, 0, ""),
                (429, 10, 10, 1000, ""),
                (200, 10, 20, None, ""),
                (200, 10, 2, 25, "guarded"),
                (200, None, 1, float("inf"), ""),
            ],
        )
        writer.commit()
        writer.execute("INSERT INTO requests (status_code) VALUES (500)")
        result = _cli(tmp_path, "stats", "--raw")
        assert result.returncode == 0
        assert b"secret-body" not in result.stdout and b"private-id" not in result.stdout
        data = json.loads(result.stdout)
        assert data["source"] == "monitor"
        assert data["requests_total"] == data["status_samples"] == 6
        assert data["requests_errors"] == 1
        assert data["ratio_samples"] == 2
        assert data["avg_ratio"]["value"] == 0.25
        assert data["latency_samples"] == 3
        assert data["avg_latency_ms"]["value"] == 12.5
        assert json.loads(_cli(tmp_path, "stats", "--local", "--json").stdout) == data
        writer.commit()
    text = _cli(tmp_path, "stats", "--local", encoding="cp1252")
    assert text.returncode == 0
    assert b"7 total, 2 errors" in text.stdout and b"25.0%" in text.stdout
    assert b"12.5ms" in text.stdout and b"local requests" in text.stdout


def test_stats_window_respects_recording_order_and_measured_zero(tmp_path):
    path = tmp_path / "r\u00e9sum\u00e9 #1 %.db"
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("""CREATE TABLE requests (
            timestamp TEXT, status_code INTEGER, input_tokens INTEGER,
            compressed_tokens INTEGER, latency_ms REAL)""")
        writer.execute("INSERT INTO requests VALUES ('later', 500, 1, 1, 99)")
        writer.executemany("INSERT INTO requests VALUES ('earlier', 200, ?, 0, 0)", [(100,)] * 100)
    data = json.loads(_cli(tmp_path, "stats", "--db", str(path), "--json").stdout)
    assert data["requests_total"] == data["ratio_samples"] == data["latency_samples"] == 100
    assert data["requests_errors"] == 0
    for key in ("avg_ratio", "avg_latency_ms"):
        assert data[key]["state"] == "measured" and data[key]["value"] == 0
    text = _cli(tmp_path, "stats", "--db", str(path))
    assert b"0.0%" in text.stdout and b"0.0ms" in text.stdout


def test_stats_missing_and_unknown_measurements_are_not_zero(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("CREATE TABLE requests (model TEXT, status_code, latency_ms)")
        writer.executemany(
            "INSERT INTO requests VALUES ('m', ?, ?)", [(None, 0), (999, 5), (400, 1), (200, -1)]
        )
    data = json.loads(_cli(tmp_path, "stats", "--db", str(path), "--raw").stdout)
    assert data["requests_total"] == 4 and data["requests_errors"] is None
    assert data["status_samples"] == 2 and data["observed_errors"] == 1
    assert data["avg_ratio"]["value"] is None and data["avg_latency_ms"]["value"] is None


def test_stats_cannot_open_selected_database(tmp_path):
    path = tmp_path / "missing.db"
    for exists in (False, True):
        if exists:
            path.write_bytes(b"private data, not a monitor")
        result = _cli(tmp_path, "stats", "--db", str(path), "--json")
        assert result.returncode == EXIT_FAILURE
        assert json.loads(result.stdout)["state"] == "error" and b"private" not in result.stdout
        assert path.exists() is exists


def test_stats_keeps_live_and_historical_sources_separate(monkeypatch, tmp_path, capsys):
    import argparse
    import io

    path = tmp_path / "history.db"
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("CREATE TABLE requests (model TEXT, status_code INT, latency_ms INT)")
        writer.execute("INSERT INTO requests VALUES ('m', 200, 20)")

    def unexpected(*args, **kwargs):
        pytest.fail("unexpected access to the other source")

    def health(*args, **kwargs):
        return io.BytesIO(b'{"requests_total":0,"requests_errors":0,"uptime_seconds":3}')

    monkeypatch.setattr("urllib.request.urlopen", health)
    monkeypatch.setattr(_cli_core, "_get_monitor_db_path", unexpected)
    _cli_core.cmd_stats(argparse.Namespace(raw=True))
    live = json.loads(capsys.readouterr().out)
    assert live["source"] == "proxy" and live["requests_total"] == 0
    assert live["avg_latency_ms"]["value"] is None
    monkeypatch.setattr(_cli_core, "_get_monitor_db_path", lambda: path)
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda *a, **kw: io.BytesIO(b'{"error": "offline"}')
    )
    _cli_core.cmd_stats(argparse.Namespace(raw=True))
    assert json.loads(capsys.readouterr().out)["requests_total"] == 1
    monkeypatch.setattr("urllib.request.urlopen", unexpected)
    for kwargs in ({"local": True}, {"monitor_db": str(path)}):
        _cli_core.cmd_stats(argparse.Namespace(raw=True, **kwargs))
        local = json.loads(capsys.readouterr().out)
        assert local["source"] == "monitor" and local["requests_total"] == 1
        assert local["avg_latency_ms"]["value"] == 20


def test_session_analyzer_opens_the_selected_monitor_read_only(tmp_path, monkeypatch):
    from tokenpak.cli.commands import optimize

    path = tmp_path / "audit #2 %.db"
    monkeypatch.setattr(optimize, "_monitor_db", lambda: str(path))
    assert optimize._db_connect() is None and not path.exists()
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("CREATE TABLE requests (status_code INTEGER)")
        writer.execute("INSERT INTO requests VALUES (200)")
        writer.commit()
    with closing(optimize._db_connect()) as reader:
        assert reader.execute("SELECT * FROM requests").fetchone()[0] == 200
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("INSERT INTO requests VALUES (500)")


def test_last_with_live_writer_and_filters(tmp_path):
    path = tmp_path / "read #1 %.db"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("""CREATE TABLE requests (
            id INTEGER PRIMARY KEY, model TEXT, session_id TEXT, timestamp TEXT, status_code INTEGER,
            input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, compressed_tokens INTEGER,
            estimated_cost REAL, cost_basis TEXT, latency_ms INTEGER, endpoint TEXT, request_body TEXT)""")
        sql = """INSERT INTO requests VALUES (NULL, ?, ?, '2025-04-12T00:00:00', ?, 90, 0, 50,
            0, 0.003, ?, 42, 'private-url', 'private-text')"""
        writer.execute(sql, ("a", "hidden-id", 200, "provider_usage_rate_estimate"))
        writer.execute(sql, ("b", "other", 429, ""))
        writer.commit()
        writer.execute(sql, ("pending", "other", 200, ""))
        result = _cli(tmp_path, "last", "--db", str(path), "--json", "--limit", "3")
        assert result.returncode == 0
        assert b"private" not in result.stdout and b"hidden-id" not in result.stdout
        rows = json.loads(result.stdout)["requests"]
        assert [r["model"] for r in rows] == ["b", "a"]
        assert rows[0]["estimated_cost_usd"] is None
        assert rows[1]["estimated_cost_usd"] == 0.003
        assert rows[1]["ttfb_ms"] is None and rows[1]["output_tokens"] == 0
        writer.commit()
        match = _cli(
            tmp_path, "last", "--db", str(path), "--session", "other", "--model", "pending", "-v"
        )
        assert (
            b"pending" in match.stdout
            and b"other" in match.stdout
            and b"private" not in match.stdout
        )
        line = _cli(tmp_path, "last", "--db", str(path), "--line", "--limit", "2")
        assert len(line.stdout.splitlines()) == 2 and b"HTTP 429" in line.stdout
        miss = _cli(tmp_path, "last", "--db", str(path), "--session", "not found", "--json")
        assert miss.returncode == EXIT_NO_DATA and json.loads(miss.stdout)["requests"] == []


@pytest.mark.parametrize(
    "provider,reported",
    [("openai", 1000), ("openai-codex", 1000), ("google", 1000), ("anthropic", 100)],
)
def test_ledger_uses_registered_cache_semantics(tmp_path, provider, reported):
    from tokenpak.proxy.monitor import Monitor

    path = tmp_path / ".tpk" / "monitor.db"
    path.parent.mkdir()
    monitor = Monitor(path)
    try:
        monitor.log(
            model="model",
            input_tokens=4500,
            output_tokens=21,
            cost=0.25,
            latency_ms=450,
            status_code=200,
            endpoint="never-show-this",
            session_id="private-session",
            cache_read_tokens=1,
            ttfb_ms=90,
            provider_usage_provider=provider,
            provider_usage_source="provider_usage_object",
            provider_input_tokens=reported,
            provider_output_tokens=23,
            provider_cache_read_tokens=850,
            provider_cache_creation_tokens=50,
            cost_basis="subscription_billed_cost_unknown",
        )
        assert monitor.flush()
        row = json.loads(_cli(tmp_path, "last", "--json").stdout)["requests"][0]
        assert row["input_source"] == row["output_source"] == "provider"
        assert row["input_tokens"] == 1000 and row["output_tokens"] == 23
        assert row["cache_read_tokens"] == 850 and row["compressed_tokens"] == 0
        assert row["ttfb_ms"] == 90 and row["estimated_cost_usd"] is None
        report = run_cache_audit(path)
        assert report["summary"]["cache_read_share"] == 0.85
        assert report["summary"]["uncached_input_tokens"] == 100
        assert report["models"][0]["median_cache_read_share"] == 0.85
    finally:
        monitor.stop()


def test_audit_partial_history_and_offset_times(tmp_path):
    path = tmp_path / "monitor.db"
    recent = (datetime.now(timezone.utc) - timedelta(minutes=2)).astimezone(
        timezone(timedelta(hours=-10))
    )
    stale = (recent - timedelta(hours=2)).astimezone(timezone(timedelta(hours=10)))
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""CREATE TABLE requests (model, timestamp, status_code, input_tokens,
                      cache_read_tokens, cache_creation_tokens, ttfb_ms, request_body)""")
        for ts, code, tokens in [
            (recent, 200, 100),
            (recent, 200, 0),
            (recent, 500, 99),
            (stale, 200, 200),
            (recent, "bad", 123),
            (recent, 200, -5),
        ]:
            conn.execute(
                "INSERT INTO requests VALUES ('m', ?, ?, 100, ?, 0, ?, CAST(x'ff' AS TEXT))",
                (ts.isoformat(), code, tokens, float("inf")),
            )
        conn.execute(
            "CREATE TABLE cache_invalidations (timestamp, event_type, estimated_lost_savings_usd)"
        )
        conn.execute(
            "INSERT INTO cache_invalidations VALUES (?, 'tools_changed', ?)",
            (recent.isoformat(), float("inf")),
        )
        conn.commit()
    report = run_cache_audit(path, hours=1)
    assert report["summary"]["requests"] == 2
    assert report["summary"]["cache_hit_rate"] == 0.5
    assert report["summary"]["cache_read_share"] == 0.3333
    assert report["models"][0]["cache_read_share"] == 0.3333
    assert report["models"][0]["median_cache_read_share"] == 0.5
    assert report["models"][0]["share_samples"] == 2
    assert report["models"][0]["ttfb_p50_ms"] is None
    assert report["invalidations"]
    json.dumps(report, allow_nan=False)
    assert run_cache_audit(path, model="m")["invalidations"] == []
    assert run_cache_audit(path, session_id="unknown")["summary"]["requests"] == 0
    assert run_cache_audit(path, hours=0)["summary"]["requests"] == 3
    assert run_cache_audit(path, hours=1_000_000)["summary"]["requests"] == 3
    assert run_cache_audit(path, hours=10**400)["summary"]["requests"] == 3


@pytest.mark.parametrize("bad", [True, False, 1.5, "24", -1])
def test_invalid_window_fails_also_on_empty_history(bad):
    with pytest.raises(ValueError, match="hours"):
        run_cache_audit(None, hours=bad)


def test_live_monitor_estimates_already_include_cache():
    row = dict(
        provider_usage_source="unavailable",
        provider_usage_provider="openai",
        input_tokens=100,
        cache_read_tokens=60,
        cache_creation_tokens=10,
    )
    usage = recorded_usage(row)
    assert usage.input_source == "monitor" and usage.uncached_input == 30
    assert recorded_usage(dict(row, input_tokens=50)).uncached_input is None
    assert recorded_usage(dict(row, cache_creation_tokens=None)).uncached_input is None


def test_models_include_exactly_thirty_local_dates(tmp_path):
    db = tmp_path / ".tpk" / "monitor.db"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE requests (model TEXT, timestamp TEXT, status_code INT)")
        conn.executemany(
            "INSERT INTO requests VALUES (?, datetime('now', 'localtime', ?), 200)",
            [("old", "-30 days"), ("first", "-29 days"), ("today", "+0 days")],
        )
        conn.commit()
    result = _cli(tmp_path, "models", "--raw")
    assert result.returncode == 0
    assert [row["model"] for row in json.loads(result.stdout)] == ["first", "today"]


def test_model_report_and_audit_agree_using_only_metadata(tmp_path):
    db = tmp_path / ".tpk" / "monitor.db"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("""CREATE TABLE requests (
            model TEXT, timestamp TEXT, status_code INT, input_tokens INT, output_tokens INT,
            cache_read_tokens INT, cache_creation_tokens INT, provider_usage_source TEXT,
            provider_usage_provider TEXT, provider_input_tokens INT, provider_cache_read_tokens INT,
            latency_ms REAL, estimated_cost REAL, cost_basis TEXT, compressed_tokens INT, request_body TEXT)""")
        conn.executemany(
            """INSERT INTO requests VALUES (?, datetime('now'), ?, 4700, 50, 2, 0, 'provider_usage_object',
               ?, ?, ?, ?, 0.008, ?, 0, CAST(x'ff' AS TEXT))""",
            [
                ("alpha", 200, "openai", 1000, 800, 50, "provider_usage_rate_estimate"),
                ("alpha", 200, "openai", 200, 100, 150, "provider_usage_rate_estimate"),
                ("alpha", 500, "openai", 800, 800, 1000, "non_success_cost_unmeasured"),
                ("beta", 200, "anthropic", 300, 0, None, "subscription_billed_cost_unknown"),
            ],
        )
        conn.commit()
    full = _cli(tmp_path, "models", "--raw")
    assert full.returncode == 0
    models = json.loads(full.stdout)
    assert [m["model"] for m in models] == ["alpha", "beta"]
    alpha, beta = models
    assert alpha["requests"] == 2 and alpha["input_tokens"] == 1200
    assert alpha["cache_read"] == 900 and alpha["avg_latency"] == 100
    assert alpha["cost"] == 0.016 and beta["cost"] is None and beta["avg_latency"] is None
    assert (
        alpha["cache_read_share"]
        == run_cache_audit(db, model="alpha")["summary"]["cache_read_share"]
        == 0.75
    )
    assert json.loads(_cli(tmp_path, "models", "ALP", "--raw").stdout) == [alpha]
    assert json.loads(_cli(tmp_path, "models", "none", "--raw").stdout) == []
    table = _cli(tmp_path, "models", encoding="cp1252")
    assert b"60.0%" in table.stdout and b"75.0%" in table.stdout and b"n/a" in table.stdout
    assert b"3 of 3" in table.stdout


@pytest.mark.parametrize(
    "bad", [None, True, [], {}, -1, 10**400, float("inf"), float("nan"), "1", object()]
)
def test_invalid_measurements_do_not_turn_into_counts(bad):
    assert count(bad) is None and measurement(bad) is None
    assert recorded_usage({"input_tokens": bad}).input_tokens is None


def test_partial_usage_and_conflicting_provider_observations():
    assert count(0.5) is None and measurement(0.5) == 0.5
    row = dict(
        provider_usage_source="provider_usage_object",
        provider_usage_provider="openai",
        input_tokens=50,
        provider_input_tokens=0,
        provider_cache_read_tokens=1,
    )
    assert recorded_usage(row).input_tokens is None
    for key in ("provider_usage_source", "provider_usage_provider", "provider_input_tokens"):
        assert recorded_usage({k: v for k, v in row.items() if k != key}).input_tokens == 50
    assert (
        recorded_usage(dict(row, provider_usage_provider="unrecognized")).input_source == "monitor"
    )
    assert recorded_usage(dict(row, provider_usage_provider="anthropic")).input_tokens is None


@pytest.mark.parametrize("command", ["last", "cache-audit"])
def test_invalid_database_is_a_json_error(tmp_path, command):
    path = tmp_path / "bad.db"
    path.write_bytes(b"not a ledger")
    result = _cli(tmp_path, command, "--db", str(path), "--json")
    assert result.returncode == EXIT_FAILURE
    assert json.loads(result.stdout)["state"] == "error"
    assert path.read_bytes() == b"not a ledger"


@pytest.mark.parametrize("limit", ["0", "-1", "1.5", "101", "abc", str(10**400)])
def test_limit_is_bounded(limit):
    with pytest.raises(SystemExit) as exc:
        _cli_core.build_parser().parse_args(["last", "--limit", limit])
    assert exc.value.code == 2


def test_status_uses_selected_proxy(monkeypatch):
    from tokenpak.cli.commands import status

    monkeypatch.setenv("TOKENPAK_PORT", "7777")
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:8765/")
    calls = []
    monkeypatch.setattr(status, "run", lambda **kw: calls.append(kw["proxy_base"]))
    _cli_core.cmd_status(_cli_core.build_parser().parse_args(["status", "--json"]))
    assert calls == ["http://127.0.0.1:8765"]

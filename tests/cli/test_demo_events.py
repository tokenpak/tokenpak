# SPDX-License-Identifier: Apache-2.0
"""End-to-end checks for synthetic event reporting and non-destructive cleanup."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tokenpak.telemetry import _proxy_stats, demo
from tokenpak.telemetry.model_analytics import ModelAnalyzer, get_model_pricing


def test_model_analytics_preserves_compression_stats_import():
    from tokenpak.telemetry.model_analytics import CompressionStats

    assert CompressionStats is _proxy_stats.CompressionStats


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    assert _proxy_stats.default_log_path() == tmp_path / "compression_events.jsonl"
    return tmp_path / "compression_events.jsonl"


@pytest.mark.parametrize("dirname", [".tpk", ".tokenpak"])
def test_explicit_home_never_uses_another_installations_log(monkeypatch, tmp_path, dirname):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    elsewhere = tmp_path / dirname / "compression_events.jsonl"
    elsewhere.parent.mkdir()
    original = b'{"model":"customer"}\n{"model":"example","is_demo":true}\n'
    elsewhere.write_bytes(original)
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    assert _proxy_stats.default_log_path() == elsewhere

    scoped = tmp_path / "isolated"
    monkeypatch.setenv("TOKENPAK_HOME", str(scoped))
    assert _proxy_stats.default_log_path() == scoped / elsewhere.name
    assert not ModelAnalyzer().load_from_file()
    assert demo.demo_report()["events"] == 0
    assert demo.clear_demo_data() == {"deleted_events": 0, "remaining_events": 0}
    assert not scoped.exists()
    assert demo.seed_demo_data(count=2, hours=1)["total_events"] == 2
    assert _proxy_stats.CompressionStats().flush_shutdown_record({"event": "shutdown"})
    assert demo.clear_demo_data() == {"deleted_events": 2, "remaining_events": 1}
    assert json.loads((scoped / elsewhere.name).read_bytes()) == {"event": "shutdown"}
    assert elsewhere.read_bytes() == original
    assert list(elsewhere.parent.iterdir()) == [elsewhere]


def _command(home, *flags, code=0):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TOKENPAK_HOME=str(home / ".tpk"),
        TOKENPAK_NONINTERACTIVE="1",
        TOKENPAK_NO_UPDATE_CHECK="1",
        PYTHONIOENCODING="cp1252",
        PYTHONUTF8="0",
        NO_COLOR="1",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "tokenpak", "demo", *flags],
        input=b"",
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == code, (proc.stdout, proc.stderr)
    assert b"Traceback" not in proc.stderr
    return proc.stdout.decode("cp1252")


def test_cli_reports_only_samples_and_preserves_unrelated_records(tmp_path):
    target = tmp_path / ".tpk" / "compression_events.jsonl"
    target.parent.mkdir()
    before = b'{ "model":"customer-model","cache_hits":9 }\r\n'
    target.write_bytes(before)
    seeded = json.loads(
        _command(tmp_path, "--seed", "--seed-count", "44", "--seed-hours", "1", "--json")
    )
    assert seeded["source"] == "demo" and seeded["operation"] == "seed"
    assert seeded["events"] == 44 and seeded["total_events"] == 45
    report = json.loads(_command(tmp_path, "--report", "--json"))
    assert "customer-model" not in str(report)
    assert report["source"] == "demo" and report["operation"] == "report"
    assert sum(row["requests"] for row in report["models"]) == 44
    assert 0 <= report["cache_hit_rate"] == seeded["cache_hit_rate"] <= 1
    assert report["cache_read_total"] == seeded["cache_read_total"]
    assert "44 sample requests (offline simulation)" in _command(tmp_path, "--report")
    cleared = json.loads(_command(tmp_path, "--clear", "--json"))
    assert cleared["deleted_events"] == 44 and cleared["remaining_events"] == 1
    assert target.read_bytes() == before
    assert json.loads(_command(tmp_path, "--json"))["events"] == 0


@pytest.mark.parametrize(
    "options",
    [
        ("--seed", "--clear"),
        ("--report", "--clear"),
        ("--clear", "--list"),
        ("--seed", "--seed-count", "-3"),
        ("--seed", "--seed-hours", "0"),
    ],
)
def test_incompatible_or_invalid_options_leave_log_alone(tmp_path, options):
    target = tmp_path / ".tpk" / "compression_events.jsonl"
    target.parent.mkdir()
    before = b'{"is_demo":true,"model":"fixture"}\n'
    target.write_bytes(before)
    _command(tmp_path, *options, code=2)
    assert target.read_bytes() == before


def test_seed_stays_in_utc_window_and_separates_unterminated_input(log):
    log.write_bytes(b'{"model":"real"}')
    earliest = datetime.now(timezone.utc) - timedelta(hours=1)
    demo.seed_demo_data(500, 1)
    latest = datetime.now(timezone.utc)
    records = [json.loads(line) for line in log.read_bytes().splitlines()]
    assert records[0] == {"model": "real"}
    assert len(records) == 501
    for row in records[1:]:
        stamp = datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
        assert earliest <= stamp <= latest
        assert row["is_demo"] is True
    assert set(ModelAnalyzer().load_from_file()) == {"real"}


def test_clear_preserves_all_non_demo_bytes_and_skips_noop_publish(log):
    keep = (
        b'  {"model":"Caf\xc3\xa9"} \r\n\nnull\r\n[]\n"sample"\n'
        b'{"is_demo": "false"}\n{"is_demo":1}\r\n\xff\x00\n'
        b'{broken\n{"is_demo":false}\r\n{"model":"last"}'
    )
    log.write_bytes(b'{"is_demo":true}\n' + keep)
    assert demo.clear_demo_data()["deleted_events"] == 1
    assert log.read_bytes() == keep
    revision = log.stat()
    assert demo.clear_demo_data()["deleted_events"] == 0
    assert log.read_bytes() == keep
    assert log.stat().st_mtime_ns == revision.st_mtime_ns
    assert log.stat().st_ino == revision.st_ino


@pytest.mark.parametrize("operation", [demo.clear_demo_data, demo.seed_demo_data])
@pytest.mark.parametrize("failure", ["read", "replace", "fsync"])
def test_io_failure_keeps_original_and_cleans_staging(monkeypatch, log, operation, failure):
    original = b'{"is_demo":true}\n{"model":"real"}\n'
    log.write_bytes(original)

    def fail(*args, **kwargs):
        raise OSError(failure)

    if failure == "read":
        open_file = Path.open

        def guarded(path, *args, **kwargs):
            if path == log:
                fail()
            return open_file(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", guarded)
    else:
        monkeypatch.setattr(demo.os, failure, fail)
    with pytest.raises(OSError, match=failure):
        operation()
    monkeypatch.undo()
    assert log.read_bytes() == original
    assert not list(log.parent.glob("*.tmp"))


def test_detects_uncoordinated_file_growth_before_replacement(monkeypatch, log):
    original = b'{"is_demo":true}\n'
    log.write_bytes(original)
    extra = b'{"model":"new"}\n'
    real_sync = demo.os.fsync

    def grow(fd):
        real_sync(fd)
        with log.open("ab") as append:
            append.write(extra)

    monkeypatch.setattr(demo.os, "fsync", grow)
    with pytest.raises(OSError, match="changed"):
        demo.clear_demo_data()
    assert log.read_bytes() == original + extra


def test_seed_does_not_force_rotation_of_measured_data(log, monkeypatch):
    log.write_bytes(b'{"model":"real"}\n')
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 256)
    with pytest.raises(ValueError, match="fill"):
        demo.seed_demo_data(count=10)
    assert log.read_bytes() == b'{"model":"real"}\n'


def test_reader_limits_after_filtering_and_counts_requests_with_hits(log):
    log.write_bytes(
        b'{"model":"old"}\n{"model":"a","cache_hits":4,"cache_read_tokens":50}\n'
        b'{"is_demo":true,"model":"example","cache_read":26}\n'
        b'null\n{"model":[]}\n{"event":"shutdown"}\n\xff\n'
        b'{"model":"a","input_tokens":40,"output_tokens":"bad"}\n'
    )
    analyzer = ModelAnalyzer()
    stats = analyzer.load_from_file(limit=2)
    assert set(stats) == {"a"}
    assert stats["a"].to_dict()["cache_hit_rate"] == 50.0
    assert analyzer.get_summary()["total_cache_hits"] == 4
    assert analyzer.get_summary()["overall_cache_hit_rate"] == 50.0
    assert demo.demo_report()["cache_read_total"] == 26
    assert analyzer.load_from_file(limit=0) == {}
    assert analyzer.get_summary()["total_requests"] == 0
    assert get_model_pricing("gpt-4o-mini-2024-07-18") == get_model_pricing("gpt-4o-mini")


def test_shutdown_append_survives_concurrent_cleanup(log, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    original = b'{"model":"keep"}\n'
    log.write_bytes(original + b'{"model":"sample","is_demo":true}\n')
    staged = Event()
    publish = Event()
    appending = Event()
    real_sync = demo.os.fsync

    def pause_cleanup(fd):
        real_sync(fd)
        if not staged.is_set():
            staged.set()
            assert publish.wait(10)

    def append():
        appending.set()
        return _proxy_stats.CompressionStats(log_path=log).flush_shutdown_record(
            {"event": "shutdown", "session_requests": 3}
        )

    monkeypatch.setattr(demo.os, "fsync", pause_cleanup)
    with ThreadPoolExecutor(max_workers=2) as pool:
        clearing = pool.submit(demo.clear_demo_data)
        assert staged.wait(10)
        shutdown = pool.submit(append)
        try:
            assert appending.wait(10)
            assert not shutdown.done()
        finally:
            publish.set()
        assert clearing.result()["deleted_events"] == 1
        assert shutdown.result()
    assert [json.loads(line) for line in log.read_bytes().splitlines()] == [
        {"model": "keep"},
        {"event": "shutdown", "session_requests": 3},
    ]


def test_empty_report_and_clear_create_no_log_or_parent(tmp_path, monkeypatch):
    home = tmp_path / "empty"
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    assert demo.demo_report()["events"] == 0
    assert demo.clear_demo_data() == {"deleted_events": 0, "remaining_events": 0}
    assert not home.exists()

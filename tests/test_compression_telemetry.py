"""Coverage for proxy compression counters, rolling averages, and shutdown logging."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from tokenpak.proxy.stats import ROLLING_WINDOW, CompressionStats


@pytest.fixture
def log_path(tmp_path, monkeypatch):
    home = tmp_path / "tokenpak"
    # Existing logs can resolve from either user-home directory.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    return home / "compression_events.jsonl"


@pytest.fixture
def stats(log_path):
    return CompressionStats(log_path=log_path)


def test_record_returns_event(stats, log_path):
    event = stats.record_compression("model-a", 500, 200, 0.4, 25)

    assert event == {
        "model": "model-a",
        "tokens_in": 500,
        "tokens_out": 200,
        "ratio": 0.4,
        "latency_ms": 25,
        "status": "ok",
    }
    assert stats.get_stats() == {
        "requests_total": 1,
        "requests_errors": 0,
        "avg_ratio": 0.4,
        "avg_latency_ms": 25,
    }
    assert not log_path.exists()


def test_error_events_count_toward_both_averages(stats):
    stats.record_compression("model-a", 1000, 400, 0.4, 30)
    event = stats.record_compression("model-b", 1000, 0, 0.0, 5, "error")

    assert event["status"] == "error"
    summary = stats.get_stats()
    assert summary["requests_total"] == 2
    assert summary["requests_errors"] == 1
    assert summary["avg_ratio"] == pytest.approx(0.2)
    assert summary["avg_latency_ms"] == 17


def test_rolling_averages_evict_oldest_sample_and_keep_lifetime_counts(stats):
    stats.record_compression("model-a", 100, 0, 0.0, 0, "error")
    for _ in range(ROLLING_WINDOW - 1):
        stats.record_compression("model-a", 100, 100, 1.0, 10)

    before = stats.get_stats()
    assert before["avg_ratio"] == pytest.approx((ROLLING_WINDOW - 1) / ROLLING_WINDOW)
    assert before["avg_latency_ms"] == 10 * (ROLLING_WINDOW - 1) // ROLLING_WINDOW

    stats.record_compression("model-a", 100, 100, 1.0, 10)

    assert stats.get_stats() == {
        "requests_total": ROLLING_WINDOW + 1,
        "requests_errors": 1,
        "avg_ratio": 1.0,
        "avg_latency_ms": 10,
    }


def test_shutdown_creates_log_and_appends_records(stats, log_path):
    stats.record_compression("model-a", 100, 50, 0.5, 10)
    first = {"type": "shutdown", **stats.get_stats()}
    assert not log_path.parent.exists()
    assert stats.flush_shutdown_record(first) is True
    assert log_path.read_text(encoding="utf-8").endswith("\n")

    next_session = CompressionStats(log_path=log_path)
    next_session.record_compression("model-b", 100, 0, 0.0, 5, "error")
    second = {"type": "shutdown", **next_session.get_stats()}
    assert next_session.flush_shutdown_record(second) is True

    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == [first, second]


def test_shutdown_reports_log_write_failure(stats, log_path, capsys):
    log_path.parent.write_text("blocks directory creation", encoding="utf-8")

    assert stats.flush_shutdown_record({"type": "shutdown"}) is False
    assert "telemetry write dropped (shutdown_record)" in capsys.readouterr().err


def test_concurrent_records_keep_all_requests(stats):
    def record(_):
        stats.record_compression("model-a", 100, 50, 0.5, 10)

    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(record, range(100)))

    assert stats.get_stats()["requests_total"] == 100


def test_proxy_server_uses_compression_stats(log_path):
    from tokenpak.proxy.server import ProxyServer

    proxy = ProxyServer()

    assert isinstance(proxy.compression_stats, CompressionStats)
    assert proxy.compression_stats.log_path == log_path

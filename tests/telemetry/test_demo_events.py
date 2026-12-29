"""Demo records stay out of the compression log, and clearing them never rewrites it."""

import argparse
import json
import threading

import pytest

from tokenpak import _cli_core
from tokenpak.telemetry import _proxy_stats, demo
from tokenpak.telemetry.model_analytics import ModelAnalyzer

SHUTDOWN = b'{"event": "shutdown", "session_requests": 3}\n'
REAL = b'{"model": "gpt-4o", "input_tokens": 12}\n'
OLD_DEMO = b'{"model": "gpt-4", "input_tokens": 100, "is_demo": true}\n'


@pytest.fixture
def home(tmp_path, monkeypatch):
    # An existing log can resolve from the default homes too, so move those as well.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def _demo_command(*flags):
    parser = argparse.ArgumentParser()
    _cli_core._build_demo_parser(parser.add_subparsers())
    _cli_core.cmd_demo(parser.parse_args(["demo", *flags]))


def test_clear_keeps_every_record_that_a_proxy_adds_meanwhile(home):
    log = home / "compression_events.jsonl"
    demo.seed_demo_data(count=2)

    def append_like_a_proxy():
        for _ in range(400):
            with log.open("ab") as proxy:
                proxy.write(SHUTDOWN)

    writer = threading.Thread(target=append_like_a_proxy)
    writer.start()
    while writer.is_alive():
        demo.clear_demo_data()
    writer.join()

    assert log.read_bytes() == SHUTDOWN * 400


@pytest.mark.parametrize("unreadable", [b"[]\n", b"\xff\n", b"{broken\n"])
def test_clear_leaves_every_byte_of_the_log(home, unreadable):
    log = home / "compression_events.jsonl"
    content = REAL + unreadable + SHUTDOWN
    log.write_bytes(content)
    demo.seed_demo_data(count=3)

    assert demo.clear_demo_data() == {
        "deleted_events": 3,
        "remaining_events": 3,
        "old_demo_events": 0,
    }
    assert log.read_bytes() == content
    assert demo.clear_demo_data()["deleted_events"] == 0


def test_rotated_backup_gets_no_demo_records(home, monkeypatch):
    log = home / "compression_events.jsonl"
    log.write_bytes(REAL)
    demo.seed_demo_data(count=2)
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 1)
    assert _proxy_stats.CompressionStats().flush_shutdown_record({"event": "shutdown"})

    assert log.with_suffix(".jsonl.1").read_bytes() == REAL


def test_seed_stops_at_the_size_limit(home, monkeypatch, capsys):
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 1000)
    _demo_command("--seed", "--seed-count", "50")

    size = sum(path.stat().st_size for path in home.glob("*.jsonl"))
    assert 1000 <= size < 1500
    written = ModelAnalyzer().load_from_file()
    count = sum(stats.requests for stats in written.values())
    out = capsys.readouterr().out
    assert f"Seeded {count} demo events" in out
    assert "size limit" in out
    assert demo.seed_demo_data(count=5)["events"] == 0


def test_analyzer_shows_seeded_records_until_they_are_cleared(home):
    log = home / "compression_events.jsonl"
    log.write_bytes(REAL)
    analyzer = ModelAnalyzer()
    assert demo.seed_demo_data(count=4)["total_events"] == 5
    analyzer.load_from_file()
    assert analyzer.get_summary()["total_requests"] == 5
    # Demo records never push a real one out of the window.
    assert list(analyzer.load_from_file(limit=1)) == ["gpt-4o"]

    demo.clear_demo_data()
    assert list(analyzer.load_from_file()) == ["gpt-4o"]


def test_old_demo_records_stay_in_the_log_but_are_left_out(home, capsys):
    """Older versions wrote demo records into the log and its rotated backup."""
    log = home / "compression_events.jsonl"
    backup = log.with_suffix(".jsonl.1")
    log.write_bytes(OLD_DEMO + REAL + OLD_DEMO)
    backup.write_bytes(OLD_DEMO + SHUTDOWN)
    _demo_command("--clear")

    out = capsys.readouterr().out
    assert "Cleared 0 demo events" in out
    assert "Remaining events: 1" in out
    assert "2 demo events" in out
    assert log.read_bytes() == OLD_DEMO + REAL + OLD_DEMO
    assert backup.read_bytes() == OLD_DEMO + SHUTDOWN
    analyzer = ModelAnalyzer()
    assert list(analyzer.load_from_file()) == ["gpt-4o"]
    # A log that the caller names is still read as it is.
    named = home / "copy.jsonl"
    named.write_bytes(log.read_bytes())
    assert set(ModelAnalyzer(named).load_from_file()) == {"gpt-4", "gpt-4o"}


def test_a_log_that_is_due_for_rotation_is_not_opened(home, monkeypatch, capsys):
    """On Windows an open log makes a stopping proxy drop its record."""
    log = home / "compression_events.jsonl"
    log.write_bytes(REAL)
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", len(REAL))
    opened = []
    read = demo._count_events
    monkeypatch.setattr(demo, "_count_events", lambda path: opened.append(path) or read(path))
    _demo_command("--seed", "--seed-count", "1")
    _demo_command("--clear")

    assert {path.name for path in opened} == {"demo_events.jsonl"}
    out = capsys.readouterr().out
    assert "Total events now" not in out
    assert "Remaining events" not in out
    assert "was not counted" in out


def test_clear_leaves_the_file_of_another_home_and_does_not_read_it(home, tmp_path):
    demo.seed_demo_data(count=2)
    legacy = tmp_path / ".tokenpak"
    legacy.mkdir()
    other = legacy / "demo_events.jsonl"
    other.write_bytes((home / "demo_events.jsonl").read_bytes())

    assert demo.clear_demo_data()["deleted_events"] == 2
    assert other.exists()
    assert ModelAnalyzer().load_from_file() == {}

# SPDX-License-Identifier: Apache-2.0
"""End-to-end checks for synthetic event reporting and non-destructive cleanup."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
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


# ---------------------------------------------------------------------------
# Locking, home migration, rotation and linked logs (AGENTS.md rule 10)
# ---------------------------------------------------------------------------

REAL = b'{"model":"real","n":0}\n'
LINKED = ("active", "relative", "both")
BACKUP_LINKED = ("backup", "both")


def _link(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link)
    except OSError as exc:
        if os.name == "nt":
            pytest.skip(f"Windows needs Developer Mode or admin rights for symbolic links: {exc}")
        raise


def _layout(log: Path, layout: str) -> tuple[Path, Path]:
    """Return the files that hold the active and backup records for *layout*."""
    store = log.parent / "store"
    store.mkdir(exist_ok=True)
    backup = log.with_suffix(".jsonl.1")
    active_file, backup_file = log, backup
    if layout in LINKED:
        active_file = store / "active.jsonl"
        active_file.write_bytes(b"")
        # A relative link names its target from the link's own directory.
        _link(log, Path("store", "active.jsonl") if layout == "relative" else active_file)
    if layout in BACKUP_LINKED:
        backup_file = store / "backup.jsonl"
        backup_file.write_bytes(b"")
        _link(backup, backup_file)
    return active_file, backup_file


def _assert_links(log: Path, layout: str, active_file: Path, backup_file: Path) -> None:
    backup = log.with_suffix(".jsonl.1")
    assert log.is_symlink() is (layout in LINKED)
    assert backup.is_symlink() is (layout in BACKUP_LINKED)
    if layout in LINKED:
        assert Path(os.path.realpath(log)) == Path(os.path.realpath(active_file))
    if layout in BACKUP_LINKED:
        assert Path(os.path.realpath(backup)) == Path(os.path.realpath(backup_file))
    assert not list(log.parent.rglob("*.tmp"))


def _shutdown(n: int) -> bytes:
    record = {"event": "shutdown", "session_requests": n}
    assert _proxy_stats.CompressionStats().flush_shutdown_record(record)
    # Text mode writes the platform line ending.
    return (json.dumps(record) + os.linesep).encode("utf-8")


@pytest.mark.parametrize("layout", ["plain", "active", "relative", "backup", "both"])
def test_seed_and_clear_write_through_links(log, monkeypatch, layout):
    active_file, backup_file = _layout(log, layout)
    active_file.write_bytes(REAL)
    backup_file.write_bytes(b'{"model":"archived"}\n')
    staged_in = []
    stage = demo.stage_beside

    def record_stage(target):
        staged_in.append(target.parent)
        return stage(target)

    monkeypatch.setattr(demo, "stage_beside", record_stage)
    assert demo.seed_demo_data(count=3, hours=1)["total_events"] == 4
    assert demo.demo_report()["events"] == 3
    assert demo.clear_demo_data() == {"deleted_events": 3, "remaining_events": 1}
    assert [os.path.realpath(p) for p in staged_in] == [os.path.realpath(active_file.parent)] * 2
    assert active_file.read_bytes() == REAL
    assert backup_file.read_bytes() == b'{"model":"archived"}\n'
    _assert_links(log, layout, active_file, backup_file)


@pytest.mark.parametrize("layout", ["plain", "active", "relative", "backup", "both"])
def test_rotations_in_a_row_keep_links_and_every_real_record(log, monkeypatch, layout):
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 2048)
    active_file, backup_file = _layout(log, layout)
    active_file.write_bytes(REAL)
    archived = []
    for n in range(1, 5):
        before = active_file.read_bytes()
        # Demo operations between rotations never touch measured records.
        assert demo.seed_demo_data(count=2, hours=1)["events"] == 2
        assert demo.clear_demo_data()["deleted_events"] == 2
        assert active_file.read_bytes() == before
        # A real record pushes the active log over the limit.
        real = json.dumps({"model": "real", "n": n, "pad": "x" * 2100}).encode() + b"\n"
        with log.open("ab") as append:
            append.write(real)
        rotated = before + real
        written = _shutdown(n)
        assert backup_file.read_bytes() == rotated
        assert active_file.read_bytes() == written
        archived.append(rotated)
        _assert_links(log, layout, active_file, backup_file)
    # A single backup is kept: each rotation replaces the previous one.
    assert backup_file.read_bytes() == archived[-1]


@pytest.mark.parametrize("layout", ["plain", "active", "backup", "both"])
def test_failed_rotation_keeps_records_and_still_appends(log, monkeypatch, capsys, layout):
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 16)
    active_file, backup_file = _layout(log, layout)
    active_file.write_bytes(REAL)
    backup_file.write_bytes(b'{"model":"archived"}\n')

    def full_disk(*args, **kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr(os, "replace", full_disk)
    written = _shutdown(1)
    monkeypatch.undo()
    assert "rotation skipped" in capsys.readouterr().err
    assert active_file.read_bytes() == REAL + written
    assert backup_file.read_bytes() == b'{"model":"archived"}\n'
    _assert_links(log, layout, active_file, backup_file)


@pytest.mark.parametrize("layout", ["active", "backup", "both"])
def test_rotation_stopped_after_the_backup_copy_loses_nothing(log, monkeypatch, capsys, layout):
    from tokenpak.telemetry import _event_log

    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 16)
    active_file, backup_file = _layout(log, layout)
    active_file.write_bytes(REAL)
    publish = _event_log._publish
    calls = []

    def stop_second(target, source):
        calls.append(target)
        if len(calls) == 2:
            raise OSError("interrupted")
        publish(target, source)

    monkeypatch.setattr(_event_log, "_publish", stop_second)
    written = _shutdown(1)
    assert "rotation skipped" in capsys.readouterr().err
    assert backup_file.read_bytes() == REAL
    assert active_file.read_bytes() == REAL + written
    _assert_links(log, layout, active_file, backup_file)


def test_shutdown_appends_without_a_lock_it_cannot_create(log, capsys):
    (log.parent / ".compression_events.jsonl.lock").mkdir()
    log.write_bytes(REAL)
    written = _shutdown(1)
    assert "lock unavailable" in capsys.readouterr().err
    assert log.read_bytes() == REAL + written
    # Demo changes need the lock, so they stop without touching the log.
    for operation in (lambda: demo.seed_demo_data(2, 1), demo.clear_demo_data):
        with pytest.raises(OSError, match="lock"):
            operation()
    assert log.read_bytes() == REAL + written
    assert not list(log.parent.glob("*.tmp"))


@pytest.mark.parametrize("layout", ["plain", "active", "backup", "both"])
def test_seed_that_would_rotate_more_than_once_changes_nothing(log, monkeypatch, layout):
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 300)
    active_file, backup_file = _layout(log, layout)
    active_file.write_bytes(REAL)
    backup_file.write_bytes(b'{"model":"archived"}\n')
    with pytest.raises(ValueError, match="fill"):
        demo.seed_demo_data(count=20, hours=1)
    assert active_file.read_bytes() == REAL
    assert backup_file.read_bytes() == b'{"model":"archived"}\n'
    _assert_links(log, layout, active_file, backup_file)


@pytest.mark.parametrize("layout", ["plain", "active"])
def test_shutdown_waits_for_seed_in_progress(log, monkeypatch, layout):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    active_file, backup_file = _layout(log, layout)
    active_file.write_bytes(REAL)
    staged = Event()
    publish = Event()
    real_sync = demo.os.fsync

    def pause_seed(fd):
        real_sync(fd)
        if not staged.is_set():
            staged.set()
            assert publish.wait(10)

    monkeypatch.setattr(demo.os, "fsync", pause_seed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        seeding = pool.submit(demo.seed_demo_data, 4, 1)
        assert staged.wait(10)
        shutdown = pool.submit(_shutdown, 7)
        try:
            time.sleep(0.5)
            assert not shutdown.done()
        finally:
            publish.set()
        assert seeding.result()["events"] == 4
        written = shutdown.result()
    lines = active_file.read_bytes().splitlines(keepends=True)
    assert lines[0] == REAL and lines[-1] == written
    assert [json.loads(line).get("is_demo") for line in lines[1:-1]] == [True] * 4
    _assert_links(log, layout, active_file, backup_file)


_STALLED_SEED = """
import os, sys, time
from pathlib import Path

marker = Path(sys.argv[1])
real_fsync = os.fsync

def stall(fd):
    real_fsync(fd)
    marker.write_text("staged")
    time.sleep(60)

os.fsync = stall
from tokenpak.telemetry import demo
demo.seed_demo_data(50, 1)
"""


@pytest.mark.timeout(90)
@pytest.mark.parametrize("layout", ["plain", "active"])
def test_writer_killed_mid_write_keeps_log_and_link(log, tmp_path, layout):
    active_file, _ = _layout(log, layout)
    active_file.write_bytes(REAL)
    marker = tmp_path / "staged.txt"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    env["TOKENPAK_HOME"] = str(log.parent)
    proc = subprocess.Popen(
        [sys.executable, "-c", _STALLED_SEED, str(marker)],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 60
        while not marker.exists():
            assert proc.poll() is None, proc.stderr.read() if proc.stderr else b""
            assert time.monotonic() < deadline
            time.sleep(0.05)
        proc.kill()
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
        if proc.stderr:
            proc.stderr.close()
    assert active_file.read_bytes() == REAL
    assert log.is_symlink() is (layout in LINKED)
    # The killed writer leaves at most its staging file, beside the target.
    stale = set(tmp_path.rglob("*.tmp"))
    assert all(path.parent == active_file.parent for path in stale)
    # The lock died with the writer, so the next update goes ahead.
    assert demo.seed_demo_data(count=2, hours=1)["total_events"] == 3
    assert demo.clear_demo_data() == {"deleted_events": 2, "remaining_events": 1}
    assert active_file.read_bytes() == REAL
    assert log.is_symlink() is (layout in LINKED)
    assert set(tmp_path.rglob("*.tmp")) == stale


def test_dangling_active_link_is_a_clear_error_and_changes_nothing(log, tmp_path):
    from tokenpak.telemetry._event_log import EventLogLinkError

    store = tmp_path / "store"
    store.mkdir()
    missing = store / "gone.jsonl"
    _link(log, missing)
    backup = log.with_suffix(".jsonl.1")
    backup.write_bytes(REAL)
    for operation in (lambda: demo.seed_demo_data(3, 1), demo.clear_demo_data):
        with pytest.raises(EventLogLinkError, match="missing file"):
            operation()
    assert log.is_symlink() and not missing.exists()
    assert backup.read_bytes() == REAL
    assert sorted(p.name for p in store.iterdir()) == []
    assert not list(tmp_path.rglob("*.tmp"))


def test_cli_reports_a_dangling_event_log_link(tmp_path):
    home = tmp_path / ".tpk"
    home.mkdir()
    missing = tmp_path / "gone.jsonl"
    _link(home / "compression_events.jsonl", missing)
    for flags in (("--seed", "--seed-count", "2"), ("--clear",)):
        error = json.loads(_command(tmp_path, *flags, "--json", code=1))["error"]
        assert "points to a missing file" in error
    assert not missing.exists()
    assert (home / "compression_events.jsonl").is_symlink()


def test_dangling_backup_link_skips_rotation_without_losing_records(
    log, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 16)
    store = tmp_path / "store"
    store.mkdir()
    missing = store / "gone.jsonl"
    backup = log.with_suffix(".jsonl.1")
    _link(backup, missing)
    log.write_bytes(REAL)
    written = _shutdown(1)
    assert "rotation skipped" in capsys.readouterr().err
    assert log.read_bytes() == REAL + written
    assert backup.is_symlink() and not missing.exists()
    assert not list(tmp_path.rglob("*.tmp"))


def test_backup_link_to_the_active_file_skips_rotation(log, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 16)
    backup = log.with_suffix(".jsonl.1")
    log.write_bytes(REAL)
    _link(backup, log)
    written = _shutdown(1)
    assert "same file" in capsys.readouterr().err
    assert log.read_bytes() == REAL + written
    assert backup.is_symlink()


@pytest.fixture
def default_homes(tmp_path, monkeypatch):
    from tokenpak.cli.commands import home_migrate

    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *a, **k: [])
    legacy = tmp_path / ".tokenpak"
    legacy.mkdir()
    (legacy / "config.json").write_text("{}", encoding="utf-8")
    (legacy / "compression_events.jsonl").write_bytes(REAL)
    return legacy, tmp_path / ".tpk"


def _migrate(apply=True):
    import argparse

    from tokenpak.cli.commands.home_cmd import cmd_home_migrate

    return cmd_home_migrate(argparse.Namespace(apply=apply, as_json=False))


def test_legacy_install_keeps_its_log_and_gets_no_second_home(default_homes):
    legacy, canonical = default_homes
    assert demo.seed_demo_data(count=2, hours=1)["total_events"] == 3
    written = _shutdown(1)
    assert demo.clear_demo_data() == {"deleted_events": 2, "remaining_events": 2}
    assert (legacy / "compression_events.jsonl").read_bytes() == REAL + written
    assert not canonical.exists()
    # The dry run writes nothing in either home.
    before = sorted(p.name for p in legacy.iterdir())
    assert _migrate(apply=False) == 0
    assert not canonical.exists()
    assert sorted(p.name for p in legacy.iterdir()) == before


def test_seed_waits_for_migration_and_writes_the_migrated_log(default_homes, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from tokenpak.cli.commands import home_migrate

    legacy, canonical = default_homes
    copying = Event()
    resume = Event()
    copy_file = home_migrate._copy_file

    def pause_copy(src, dest, ctx, **kwargs):
        if dest.name == "compression_events.jsonl":
            copying.set()
            assert resume.wait(10)
        return copy_file(src, dest, ctx, **kwargs)

    monkeypatch.setattr(home_migrate, "_copy_file", pause_copy)
    with ThreadPoolExecutor(max_workers=2) as pool:
        migrating = pool.submit(_migrate)
        assert copying.wait(10)
        seeding = pool.submit(demo.seed_demo_data, 5, 1)
        try:
            time.sleep(0.5)
            assert not seeding.done()
        finally:
            resume.set()
        assert migrating.result() == 0
        assert seeding.result()["total_events"] == 6
    migrated = canonical / "compression_events.jsonl"
    assert (legacy / "compression_events.jsonl").read_bytes() == REAL
    assert demo.demo_report()["events"] == 5
    assert demo.clear_demo_data() == {"deleted_events": 5, "remaining_events": 1}
    assert migrated.read_bytes() == REAL


def test_migration_waits_for_seed_and_carries_its_samples(default_homes, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    legacy, canonical = default_homes
    staged = Event()
    publish = Event()
    real_sync = demo.os.fsync

    def pause_seed(fd):
        real_sync(fd)
        if not staged.is_set():
            staged.set()
            assert publish.wait(10)

    monkeypatch.setattr(demo.os, "fsync", pause_seed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        seeding = pool.submit(demo.seed_demo_data, 5, 1)
        assert staged.wait(10)
        migrating = pool.submit(_migrate)
        try:
            time.sleep(0.5)
            assert not migrating.done()
            assert not (canonical / "compression_events.jsonl").exists()
        finally:
            publish.set()
        assert seeding.result()["total_events"] == 6
        assert migrating.result() == 0
    source = (legacy / "compression_events.jsonl").read_bytes()
    assert (canonical / "compression_events.jsonl").read_bytes() == source
    assert source.startswith(REAL) and len(source.splitlines()) == 6
    assert demo.demo_report()["events"] == 5
    assert demo.clear_demo_data() == {"deleted_events": 5, "remaining_events": 1}
    assert (canonical / "compression_events.jsonl").read_bytes() == REAL

"""Coverage for proxy compression counters, rolling averages, and shutdown logging."""

import json
import multiprocessing
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tokenpak.proxy.stats import MAX_LOG_BYTES, ROLLING_WINDOW, CompressionStats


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


def test_shutdown_appends_after_unterminated_historical_record(stats, log_path):
    log_path.parent.mkdir()
    historical = b' {"model":"historical","input_tokens":100,"output_tokens":50} '
    log_path.write_bytes(historical)

    shutdown = {"event": "shutdown"}
    assert stats.flush_shutdown_record(shutdown)
    first, second = log_path.read_bytes().splitlines()
    assert first == historical
    assert json.loads(second) == shutdown


@pytest.mark.parametrize("bytes_below_limit", [0, 1], ids=["at-limit", "cross-limit"])
def test_proxy_shutdown_rotates_compression_log(log_path, bytes_below_limit):
    from tokenpak.proxy.server import ProxyServer

    def stop_session(requests):
        proxy = ProxyServer()
        proxy._server = Mock()
        proxy.session["requests"] = requests
        proxy.stop()

    log_path.parent.mkdir(parents=True)
    legacy_event = {"model": "legacy", "input_tokens": 100, "output_tokens": 50}
    legacy_line = json.dumps(legacy_event).encode("utf-8")
    initial_size = MAX_LOG_BYTES - bytes_below_limit
    previous_log = legacy_line + b" " * (initial_size - len(legacy_line) - 2) + b"\r\n"
    log_path.write_bytes(previous_log)
    backup = log_path.with_suffix(".jsonl.1")
    previous_backup = b'{"event": "shutdown", "session_requests": 0}\r\n'
    backup.write_bytes(previous_backup)

    stop_session(1)
    if bytes_below_limit:
        assert log_path.stat().st_size > MAX_LOG_BYTES
        assert backup.read_bytes() == previous_backup
        previous_log = log_path.read_bytes()
        stop_session(2)

    assert log_path.stat().st_size < MAX_LOG_BYTES
    active_lines = log_path.read_text(encoding="utf-8").splitlines(keepends=True)
    assert len(active_lines) == 1
    assert active_lines[0].endswith("\n")
    active = json.loads(active_lines[0])
    assert active["event"] == "shutdown"
    assert active["session_requests"] == (2 if bytes_below_limit else 1)
    assert backup.read_bytes() == previous_log
    assert previous_log.endswith(b"\n")
    logs = set(log_path.parent.glob(f"{log_path.name}*"))
    assert logs == {log_path, backup, backup.with_name(backup.name + ".lock")}
    archived = [json.loads(line) for line in backup.read_text(encoding="utf-8").splitlines()]
    assert archived[0] == legacy_event
    if bytes_below_limit:
        assert len(archived) == 2
        assert archived[1]["event"] == "shutdown"
        assert archived[1]["session_requests"] == 1
    else:
        assert archived == [legacy_event]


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


@pytest.mark.parametrize("bytes_below_limit", [0, 1], ids=["at-limit", "cross-limit"])
def test_demo_seed_rotates_at_the_shared_limit(log_path, monkeypatch, bytes_below_limit):
    from tokenpak.telemetry import _proxy_stats
    from tokenpak.telemetry.demo import seed_demo_data

    real = b'{"model":"historical","input_tokens":100,"output_tokens":50}\r\n'
    log_path.parent.mkdir()
    log_path.write_bytes(real)
    backup = log_path.with_suffix(".jsonl.1")
    backup.write_bytes(b'{"model":"expired"}\n')
    limit = len(real) + bytes_below_limit
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", limit)

    result = seed_demo_data(count=1)
    archived = real
    if bytes_below_limit:
        assert backup.read_bytes() == b'{"model":"expired"}\n'
        assert log_path.stat().st_size > limit
        assert result["total_events"] == 3
        assert result["demo_events"] == 1
        archived = log_path.read_bytes()
        result = seed_demo_data(count=1)

    assert backup.read_bytes() == archived
    assert json.loads(log_path.read_bytes())["is_demo"] is True
    assert result["total_events"] == 2 + bytes_below_limit
    assert result["demo_events"] == 1 + bytes_below_limit


def test_demo_cleanup_after_proxy_shutdown_rotation(log_path, monkeypatch):
    from tokenpak.proxy.server import ProxyServer
    from tokenpak.telemetry import _proxy_stats
    from tokenpak.telemetry.demo import clear_demo_data, seed_demo_data

    seed_demo_data(count=1)
    historical = b' {"model":"historical","input_tokens":100,"output_tokens":50} \r\n'
    summary = b'{"type":"shutdown","requests_total":1}\n'
    with log_path.open("ab") as log:
        log.write(historical + summary)
    before_shutdown = log_path.read_bytes()
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", len(before_shutdown))

    proxy = ProxyServer()
    proxy._server = Mock()
    proxy.session["requests"] = 1
    proxy.stop()

    backup = log_path.with_suffix(".jsonl.1")
    assert backup.read_bytes() == before_shutdown
    shutdown = log_path.read_bytes()
    assert json.loads(shutdown)["event"] == "shutdown"
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", MAX_LOG_BYTES)
    result = seed_demo_data(count=1)

    assert result["total_events"] == 5
    assert result["demo_events"] == 2
    assert clear_demo_data() == {"deleted_events": 2, "remaining_events": 3}
    assert log_path.read_bytes() == shutdown
    assert backup.read_bytes() == historical + summary
    assert clear_demo_data() == {"deleted_events": 0, "remaining_events": 3}


def test_demo_cleanup_preserves_unclassified_records_in_backup(log_path):
    from tokenpak.telemetry.demo import clear_demo_data, seed_demo_data

    assert seed_demo_data(count=0)["total_events"] == 0
    assert clear_demo_data() == {"deleted_events": 0, "remaining_events": 0}
    assert not log_path.parent.exists()
    log_path.parent.mkdir()
    backup = log_path.with_suffix(".jsonl.1")
    opaque = (
        b'{"model":"legacy","tokens_in":100,"tokens_out":50}\r\n'
        b'{"is_demo":false}\n{"is_demo":"true"}\n{"is_demo":1}\n'
        b'{"is_demo":null}\n{"payload":{"is_demo":true}}\n'
        b'{"is_demo":false,"is_demo":true}\n'
        b'{"is_demo":true,"ratio":NaN}\n{"is_demo":true,"ratio":Infinity}\n'
        b'["is_demo",true]\n"opaque"\n0\ntrue\nnull\n'
        b'\r\n{"is_demo":true,\n\xff'
    )
    backup.write_bytes(b'{"is_demo":true}\n' + opaque)

    result = seed_demo_data(count=0)
    assert result["demo_events"] == 1
    assert result["total_events"] == 17
    assert clear_demo_data() == {"deleted_events": 1, "remaining_events": 16}
    assert backup.read_bytes() == opaque
    assert not log_path.exists()
    assert clear_demo_data() == {"deleted_events": 0, "remaining_events": 16}


def test_demo_cleanup_preserves_null_before_historical_active_request(log_path):
    from tokenpak.telemetry.demo import clear_demo_data

    kept = b'null\r\n  {"output_tokens": 50, "model": "historical", "input_tokens": 100} \n'
    log_path.parent.mkdir()
    log_path.write_bytes(b'{"is_demo":true}\n' + kept)

    result = clear_demo_data()

    assert log_path.read_bytes() == kept
    assert result == {"deleted_events": 1, "remaining_events": 2}


@pytest.mark.parametrize(
    "tail",
    [b' {"model":"historical","input_tokens":100,"output_tokens":50} ', b"\xff"],
    ids=["historical", "opaque"],
)
@pytest.mark.parametrize("rotate", [False, True], ids=["append", "rotate"])
def test_demo_seed_preserves_unterminated_tail(log_path, monkeypatch, tail, rotate):
    from tokenpak.telemetry import _proxy_stats
    from tokenpak.telemetry.demo import clear_demo_data, seed_demo_data

    log_path.parent.mkdir()
    log_path.write_bytes(tail)
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", len(tail) + (not rotate))
    backup = log_path.with_suffix(".jsonl.1")

    result = seed_demo_data(count=1)

    assert result["total_events"] == 2
    assert result["demo_events"] == 1
    assert clear_demo_data() == {"deleted_events": 1, "remaining_events": 1}
    if rotate:
        assert backup.read_bytes() == tail
        assert log_path.read_bytes() == b""
    else:
        assert log_path.read_bytes() == tail + b"\n"
        assert not backup.exists()


def _append_shutdown_in_child(log_path, limit, started, finished):
    from tokenpak.telemetry import _proxy_stats

    _proxy_stats.MAX_LOG_BYTES = limit
    writer = CompressionStats(log_path=log_path)
    started.set()
    assert writer.flush_shutdown_record({"event": "shutdown", "session_requests": 79})
    finished.set()


def _migrate_compression_log_in_child(started, finished):
    from tokenpak.cli.commands import home_migrate

    home_migrate.busy_reasons = lambda *_: []
    started.set()
    assert home_migrate.run(SimpleNamespace(apply=True)) == 0
    finished.set()


@pytest.mark.parametrize(
    "case", ["copy-vs-shutdown", "append-vs-cleanup", "linked-append-vs-cleanup", "source-rotation"]
)
def test_migration_serializes_log_mutations(tmp_path, monkeypatch, case):
    from tokenpak import _paths
    from tokenpak.cli.commands import home_migrate
    from tokenpak.telemetry import _proxy_stats, demo

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *_: [])
    legacy = _paths.legacy_home() / "compression_events.jsonl"
    active = _paths.canonical_home() / legacy.name
    for path in (legacy, active):
        path.parent.mkdir()
    migrated = b'{"model":"legacy","input_tokens":100,"output_tokens":50}'
    historical = b'{"model":"canonical","input_tokens":100,"output_tokens":50}\r\n'
    backup = active.with_suffix(".jsonl.1")
    legacy_target, active_target, backup_target = legacy, active, backup
    links = {}
    if case == "linked-append-vs-cleanup":
        for link, name in ((legacy, "legacy"), (active, "active"), (backup, "backup")):
            target = tmp_path / f"{name}.jsonl"
            try:
                link.symlink_to(target)
            except OSError as error:
                if getattr(error, "winerror", None) == 1314:
                    pytest.skip("spawned subprocess requires native symlink support")
                raise
            links[link] = (target, link.lstat().st_ino)
        legacy_target, active_target, backup_target = (
            links[p][0] for p in (legacy, active, backup)
        )
    legacy_target.write_bytes(migrated)

    ctx = multiprocessing.get_context("spawn")
    started, finished = ctx.Event(), ctx.Event()
    overlapped = []

    def start_contender():
        child.start()
        assert started.wait(15)
        overlapped.append(finished.wait(1))

    if case == "copy-vs-shutdown":
        limit = len(migrated)
        child = ctx.Process(
            target=_append_shutdown_in_child, args=(active, limit, started, finished)
        )
        replace = os.replace

        def pause_migration(source, destination):
            if destination == active:
                start_contender()
            return replace(source, destination)

        monkeypatch.setattr(os, "replace", pause_migration)
    elif case.endswith("append-vs-cleanup"):
        active_target.write_bytes(b'{"is_demo":true}\n' + historical)
        backup_target.write_bytes(b"null\n" + historical)
        child = ctx.Process(target=_migrate_compression_log_in_child, args=(started, finished))
        replace_path = Path.replace

        def pause_cleanup(source, destination):
            if destination == active_target:
                start_contender()
            return replace_path(source, destination)

        monkeypatch.setattr(Path, "replace", pause_cleanup)
    else:
        monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", len(migrated))
        child = ctx.Process(target=_migrate_compression_log_in_child, args=(started, finished))
        replace_path = Path.replace

        def pause_after_rotation(source, destination):
            result = replace_path(source, destination)
            if source == legacy:
                start_contender()
            return result

        monkeypatch.setattr(Path, "replace", pause_after_rotation)

    try:
        if case == "copy-vs-shutdown":
            assert home_migrate.run(SimpleNamespace(apply=True)) == 0
        elif case.endswith("append-vs-cleanup"):
            assert demo.clear_demo_data() == {"deleted_events": 1, "remaining_events": 3}
        else:
            assert CompressionStats(log_path=legacy).flush_shutdown_record(
                {"event": "shutdown", "session_requests": 79}
            )
        child.join(15)
        assert child.exitcode == 0
    finally:
        if child.pid is not None and child.is_alive():
            child.terminate()
            child.join(5)

    if case == "copy-vs-shutdown":
        assert legacy.read_bytes() == migrated
        assert backup.read_bytes() == migrated
        assert json.loads(active.read_bytes()) == {"event": "shutdown", "session_requests": 79}
    elif case.endswith("append-vs-cleanup"):
        assert legacy_target.read_bytes() == migrated
        assert backup_target.read_bytes() == b"null\n" + historical
        assert active_target.read_bytes() == historical + migrated + b"\n"
        assert all(
            link.readlink() == target and link.lstat().st_ino == inode
            for link, (target, inode) in links.items()
        )
    else:
        assert legacy.with_suffix(".jsonl.1").read_bytes() == migrated
        assert active.read_bytes() == legacy.read_bytes()
        assert json.loads(active.read_bytes()) == {"event": "shutdown", "session_requests": 79}
    assert overlapped == [False]


@pytest.mark.parametrize("case", ["cleanup-append", "cleanup-rotation", "seed-rotation"])
def test_demo_and_proxy_serialize_log_mutations(log_path, monkeypatch, case):
    from tokenpak.telemetry import _proxy_stats, demo

    historical = b' {"model":"historical","input_tokens":100,"output_tokens":50}' + b" " * 512
    historical += b"\r\n"
    demo_line = b'{"is_demo":true}\n'
    previous = b'{"event":"shutdown","session_requests":0}\n'
    original = historical + demo_line
    log_path.parent.mkdir()
    log_path.write_bytes(original)
    backup = log_path.with_suffix(".jsonl.1")
    backup.write_bytes(previous)
    limit = {
        "cleanup-append": len(original) + 1,
        "cleanup-rotation": len(historical),
        "seed-rotation": len(original),
    }[case]
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", limit)

    ctx = multiprocessing.get_context("spawn")
    started, finished = ctx.Event(), ctx.Event()
    child = ctx.Process(target=_append_shutdown_in_child, args=(log_path, limit, started, finished))
    replace = Path.replace
    overlapped = []

    def replace_with_contender(source, destination):
        pause = source == log_path if case == "seed-rotation" else destination == log_path
        if pause:
            child.start()
            assert started.wait(15)
            overlapped.append(finished.wait(1))
        return replace(source, destination)

    monkeypatch.setattr(Path, "replace", replace_with_contender)
    try:
        result = demo.seed_demo_data(count=1) if case == "seed-rotation" else demo.clear_demo_data()
        child.join(15)
        assert child.exitcode == 0
    finally:
        if child.pid is not None and child.is_alive():
            child.terminate()
            child.join(5)

    active_lines = log_path.read_bytes().splitlines()
    assert json.loads(active_lines[-1]) == {"event": "shutdown", "session_requests": 79}
    if case == "cleanup-append":
        assert active_lines[:-1] == [historical.rstrip(b"\r\n")]
        assert backup.read_bytes() == previous
        assert result == {"deleted_events": 1, "remaining_events": 2}
    elif case == "cleanup-rotation":
        assert len(active_lines) == 1
        assert backup.read_bytes() == historical
        assert result == {"deleted_events": 1, "remaining_events": 2}
    else:
        # This rotation retains the former active file. The contender stays
        # below its own threshold and appends to the newly active demo log.
        assert len(active_lines) == 2
        assert json.loads(active_lines[0])["is_demo"] is True
        assert backup.read_bytes() == original
        assert result["total_events"] == 3
        assert result["demo_events"] == 2
    assert overlapped == [False]


@pytest.mark.parametrize("writer", ["cleanup", "shutdown"])
def test_log_family_lock_releases_after_replace_error(log_path, stats, monkeypatch, writer):
    from tokenpak.telemetry import _proxy_stats, demo

    log_path.parent.mkdir()
    original = b'{"is_demo":true}\n{"model":"historical"}\n'
    log_path.write_bytes(original)
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", len(original))

    def fail_replace(*args):
        raise OSError("simulated replacement failure")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_replace)
        if writer == "shutdown":
            assert not stats.flush_shutdown_record({"event": "shutdown"})
        else:
            with pytest.raises(OSError, match="simulated replacement failure"):
                demo.clear_demo_data()
    assert log_path.read_bytes() == original

    ctx = multiprocessing.get_context("spawn")
    started, finished = ctx.Event(), ctx.Event()
    child = ctx.Process(
        target=_append_shutdown_in_child,
        args=(log_path, len(original), started, finished),
    )
    child.start()
    try:
        assert finished.wait(10)
        child.join(5)
        assert child.exitcode == 0
    finally:
        if child.is_alive():
            child.terminate()
            child.join(5)
    assert log_path.with_suffix(".jsonl.1").read_bytes() == original


def test_demo_finds_legacy_backup_without_active_log(log_path, tmp_path, monkeypatch):
    from tokenpak import _paths
    from tokenpak.telemetry import demo

    monkeypatch.delenv("TOKENPAK_HOME")
    legacy = tmp_path / _paths.LEGACY_DIRNAME
    legacy.mkdir()
    backup = legacy / log_path.with_suffix(".jsonl.1").name
    backup.write_bytes(b'{"is_demo":true}\n{"model":"historical"}\n')

    assert demo.seed_demo_data(count=0)["total_events"] == 2
    assert demo.clear_demo_data() == {"deleted_events": 1, "remaining_events": 1}
    assert backup.read_bytes() == b'{"model":"historical"}\n'
    assert not log_path.parent.exists()


@pytest.mark.parametrize("override", [False, True])
def test_repair_archive_only_legacy_does_not_redirect_writers(log_path, monkeypatch, override):
    from tokenpak import _paths
    from tokenpak.telemetry import demo

    legacy = _paths.legacy_home() / log_path.name
    legacy.parent.mkdir()
    archive = legacy.with_suffix(".jsonl.1")
    archive.write_bytes(b'{"model":"historical"}\n')
    if not override:
        monkeypatch.delenv("TOKENPAK_HOME")
        log_path = _paths.canonical_home() / log_path.name
        log_path.parent.mkdir()
        (log_path.parent / "config.yaml").write_text("{}", encoding="utf-8")

    assert demo.seed_demo_data(count=1)["events"] == 1
    proxy = CompressionStats()
    assert proxy.log_path == log_path
    assert proxy.flush_shutdown_record({"event": "shutdown"})
    assert len(log_path.read_bytes().splitlines()) == 2
    assert demo.clear_demo_data() == {"deleted_events": 1, "remaining_events": 1}
    assert not legacy.exists()
    assert archive.read_bytes() == b'{"model":"historical"}\n'


def test_repair_seed_rotates_at_most_once(log_path, monkeypatch):
    from tokenpak.telemetry import _proxy_stats, demo

    log_path.parent.mkdir()
    real = b'{"model":"historical","input_tokens":100,"output_tokens":50}\n' * 40
    log_path.write_bytes(real)
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 2000)

    assert demo.seed_demo_data(count=20)["total_events"] == 60
    backup = log_path.with_suffix(".jsonl.1")
    retained = (backup.read_bytes() if backup.exists() else b"") + log_path.read_bytes()
    assert retained.count(b'"model":"historical"') == 40
    assert sum(json.loads(line).get("is_demo") is True for line in retained.splitlines()) == 20
    assert demo.clear_demo_data() == {"deleted_events": 20, "remaining_events": 40}


@pytest.mark.parametrize("operation", ["seed", "cleanup"])
@pytest.mark.parametrize("has_config", [False, True], ids=["log-only", "installed"])
def test_repair_demo_resolves_home_after_migration(log_path, monkeypatch, operation, has_config):
    from tokenpak import _paths
    from tokenpak.cli.commands import home_migrate
    from tokenpak.telemetry import _proxy_stats, demo

    monkeypatch.delenv("TOKENPAK_HOME")
    legacy = _paths.legacy_home() / log_path.name
    canonical = _paths.canonical_home() / log_path.name
    legacy.parent.mkdir()
    original = b'{"model":"historical"}\n{"is_demo":true}\n'
    legacy.write_bytes(original)
    legacy.with_suffix(".jsonl.1").write_bytes(b'{"is_demo":true}\n')
    if has_config:
        (legacy.parent / "config.yaml").write_text("{}", encoding="utf-8")
    lock = getattr(_proxy_stats, "_locked_log_family", None)
    if lock is None:
        # The comparison base has no lock. Pause at its first log open.
        open_path = Path.open

        def migrate_before_open(path, *args, **kwargs):
            if path == legacy:
                monkeypatch.setattr(Path, "open", open_path)
                home_migrate.build(legacy.parent, canonical.parent, apply=True)
            return open_path(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", migrate_before_open)
    else:

        def migrate_before_lock(path, **kwargs):
            monkeypatch.setattr(_proxy_stats, "_locked_log_family", lock)
            home_migrate.build(legacy.parent, canonical.parent, apply=True)
            return lock(path, **kwargs)

        monkeypatch.setattr(_proxy_stats, "_locked_log_family", migrate_before_lock)
    if operation == "seed":
        assert demo.seed_demo_data(count=1)["events"] == 1
        assert canonical.read_bytes().startswith(original)
        assert len(canonical.read_bytes().splitlines()) == 3
    else:
        assert demo.clear_demo_data() == {"deleted_events": 1, "remaining_events": 1}
        assert canonical.read_bytes() == b'{"model":"historical"}\n'
    assert legacy.read_bytes() == original
    assert legacy.with_suffix(".jsonl.1").read_bytes() == b'{"is_demo":true}\n'


def _install_test_symlink(link, target, monkeypatch):
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Windows without symlink privileges: model the same link predicates
        # and through-link I/O, leaving replace() pointed at the link entry.
        link.touch()
        is_symlink = Path.is_symlink
        open_path = Path.open
        resolve = Path.resolve
        monkeypatch.setattr(Path, "is_symlink", lambda path: path == link or is_symlink(path))
        monkeypatch.setattr(
            Path, "resolve", lambda path, **kw: resolve(target if path == link else path, **kw)
        )
        monkeypatch.setattr(
            Path,
            "open",
            lambda path, *a, **kw: open_path(target if path == link else path, *a, **kw),
        )


@pytest.mark.parametrize("links", ["active", "backup", "both"])
def test_linked_seed_rotation_shutdown_and_cleanup(log_path, tmp_path, monkeypatch, links):
    from tokenpak.telemetry import _proxy_stats, demo

    log_path.parent.mkdir()
    backup = log_path.with_suffix(".jsonl.1")
    targets = []
    identities = {}
    for name, path in (("active", log_path), ("backup", backup)):
        target = path
        if links in (name, "both"):
            target = tmp_path / f"{name}.jsonl"
            _install_test_symlink(path, target, monkeypatch)
            identities[path] = path.lstat().st_ino
        targets.append(target)
    active_target, backup_target = targets
    real = b'null\r\n  {"model":"historical","input_tokens":100,"output_tokens":50} \r\n'
    active_target.write_bytes(real + b'{"is_demo":true}\n')
    backup_target.write_bytes(b'{"model":"expired"}\n')
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 1)

    assert demo.seed_demo_data(count=20)["total_events"] == 23
    assert backup_target.read_bytes() == real + b'{"is_demo":true}\n'
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 100_000)
    assert CompressionStats(log_path).flush_shutdown_record({"event": "shutdown"})
    assert demo.clear_demo_data() == {"deleted_events": 21, "remaining_events": 3}
    assert backup_target.read_bytes() == real
    assert active_target.read_bytes() == b'{"event": "shutdown"}' + os.linesep.encode()
    assert all(path.is_symlink() and path.lstat().st_ino == ino for path, ino in identities.items())


def test_linked_alias_refused_without_changes(log_path, tmp_path, monkeypatch):
    from tokenpak.telemetry import demo

    log_path.parent.mkdir()
    backup = log_path.with_suffix(".jsonl.1")
    target = tmp_path / "shared.jsonl"
    original = b'{"model":"historical"}\n{"is_demo":true}\n'
    target.write_bytes(original)
    for path in (log_path, backup):
        _install_test_symlink(path, target, monkeypatch)
    identities = [path.lstat().st_ino for path in (log_path, backup)]
    with pytest.raises(OSError, match="alias"):
        demo.clear_demo_data()
    assert not CompressionStats(log_path).flush_shutdown_record({"event": "shutdown"})
    assert target.read_bytes() == original
    assert [path.lstat().st_ino for path in (log_path, backup)] == identities


def test_linked_dangling_target_created_without_replacing_link(log_path, tmp_path, monkeypatch):
    from tokenpak.telemetry import demo

    log_path.parent.mkdir()
    target = tmp_path / "new.jsonl"
    _install_test_symlink(log_path, target, monkeypatch)
    identity = log_path.lstat().st_ino
    assert demo.clear_demo_data() == {"deleted_events": 0, "remaining_events": 0}
    assert demo.seed_demo_data(count=1)["demo_events"] == 1
    assert json.loads(target.read_bytes())["is_demo"] is True
    assert log_path.is_symlink() and log_path.lstat().st_ino == identity


def test_linked_cleanup_resolves_target_inside_family_lock(log_path, tmp_path, monkeypatch):
    from contextlib import contextmanager

    from tokenpak.telemetry import _proxy_stats, demo

    log_path.parent.mkdir()
    target = tmp_path / "linked.jsonl"
    target.write_bytes(b'{"is_demo":true}\n')
    _install_test_symlink(log_path, target, monkeypatch)
    resolve = Path.resolve
    lock = _proxy_stats._locked_log_family
    held = False

    @contextmanager
    def observe_lock(path, **kwargs):
        nonlocal held
        with lock(path, **kwargs) as acquired:
            held = acquired
            try:
                yield acquired
            finally:
                held = False

    def checked_resolve(path, **kwargs):
        if path == log_path:
            assert held
        return resolve(path, **kwargs)

    monkeypatch.setattr(Path, "resolve", checked_resolve)
    monkeypatch.setattr(_proxy_stats, "_locked_log_family", observe_lock)
    assert demo.clear_demo_data() == {"deleted_events": 1, "remaining_events": 0}
    assert target.read_bytes() == b""


def test_linked_rotation_staging_failure_preserves_targets(log_path, tmp_path, monkeypatch, capsys):
    from tokenpak.telemetry import _proxy_stats, demo

    log_path.parent.mkdir()
    backup = log_path.with_suffix(".jsonl.1")
    target = tmp_path / "archive.jsonl"
    _install_test_symlink(backup, target, monkeypatch)
    identity = backup.lstat().st_ino
    historical = b'{"model":"historical"}\r\n'
    archived = b'{"model":"archive"}\n'
    log_path.write_bytes(historical)
    target.write_bytes(archived)
    monkeypatch.setattr(_proxy_stats, "MAX_LOG_BYTES", 1)
    with monkeypatch.context() as patch:

        def deny_temp(*args, **kwargs):
            raise PermissionError("denied backup staging")

        patch.setattr(tempfile, "NamedTemporaryFile", deny_temp)
        with pytest.raises(PermissionError, match="denied backup staging"):
            demo.seed_demo_data(count=20)
        assert not CompressionStats(log_path).flush_shutdown_record({"event": "shutdown"})
        assert "denied backup staging" in capsys.readouterr().err
    assert log_path.read_bytes() == historical
    assert target.read_bytes() == archived
    assert backup.is_symlink() and backup.lstat().st_ino == identity
    assert CompressionStats(log_path).flush_shutdown_record({"event": "shutdown"})
    assert target.read_bytes() == historical


def test_linked_cleanup_cli_follows_selected_target(log_path, tmp_path, monkeypatch, capsys):
    from tokenpak import _cli_core

    log_path.parent.mkdir()
    target = tmp_path / "selected.jsonl"
    real = b'null\r\n{"model":"historical"}\r\n'
    target.write_bytes(real + b'{"is_demo":true}\n')
    _install_test_symlink(log_path, target, monkeypatch)
    identity = log_path.lstat().st_ino

    _cli_core.cmd_demo(SimpleNamespace(seed=True, seed_count=1, seed_hours=24))
    _cli_core.cmd_demo(SimpleNamespace(seed=False, clear=True))

    assert target.read_bytes() == real
    assert log_path.is_symlink() and log_path.lstat().st_ino == identity
    out = capsys.readouterr().out
    assert "Seeded 1 demo events" in out
    assert "Cleared 2 demo events" in out


def test_repair_migration_rechecks_source_after_lock(tmp_path, monkeypatch):
    from tokenpak.cli.commands import home_migrate
    from tokenpak.telemetry import _proxy_stats

    legacy = tmp_path / "legacy"
    legacy.mkdir()
    active = legacy / "compression_events.jsonl"
    active.write_bytes(b'{"model":"historical"}\n')
    lock = _proxy_stats._locked_log_family

    def remove_before_lock(path, **kwargs):
        active.unlink(missing_ok=True)
        return lock(path, **kwargs)

    monkeypatch.setattr(_proxy_stats, "_locked_log_family", remove_before_lock)
    canonical = tmp_path / "canonical"
    items, _ = home_migrate.build(legacy, canonical, apply=True)
    assert items == []
    assert not (canonical / active.name).exists()


def test_repair_migration_locks_aliased_homes_once(tmp_path, monkeypatch):
    from tokenpak.cli.commands import home_migrate
    from tokenpak.telemetry import _proxy_stats

    real = tmp_path / "real"
    real.mkdir()
    alias = real / ".." / real.name
    active = real / "compression_events.jsonl"
    original = b'{"model":"historical"}\n'
    active.write_bytes(original)
    lock = _proxy_stats._locked_log_family
    calls = []

    def lock_once(path, **kwargs):
        assert not calls, "duplicate family acquisition would deadlock"
        calls.append(path)
        return lock(path, **kwargs)

    monkeypatch.setattr(_proxy_stats, "_locked_log_family", lock_once)
    items, _ = home_migrate.build(real, alias, apply=True)
    assert calls == [active]
    assert [item.action for item in items] == [home_migrate.SKIP_IDENTICAL]
    assert active.read_bytes() == original


@pytest.mark.parametrize("action", ["copy", "merge"])
def test_linked_migration_preserves_canonical_symlink(tmp_path, monkeypatch, action):
    from tokenpak.cli.commands import home_migrate

    legacy = tmp_path / "legacy"
    canonical = tmp_path / "canonical"
    for home in (legacy, canonical):
        home.mkdir()
    source = legacy / "compression_events.jsonl"
    source_target = tmp_path / "source.jsonl"
    _install_test_symlink(source, source_target, monkeypatch)
    incoming = b'{"model":"legacy"}\n{"is_demo":true}\n'
    source_target.write_bytes(incoming)
    target = tmp_path / "user-owned.jsonl"
    original = b'{"model":"canonical"}\r\n'
    if action == "merge":
        target.write_bytes(original)
    link = canonical / source.name
    _install_test_symlink(link, target, monkeypatch)
    retained = link.with_suffix(".jsonl.1")
    retained_target = tmp_path / "retained.jsonl"
    _install_test_symlink(retained, retained_target, monkeypatch)
    retained_target.write_bytes(b'null\n{"is_demo":true}\n')
    identities = [path.lstat().st_ino for path in (source, link, retained)]

    plan, _ = home_migrate.build(legacy, canonical, apply=False)
    assert target.exists() == (action == "merge")
    items, backup = home_migrate.build(legacy, canonical, apply=True)
    expected = home_migrate.MERGE if action == "merge" else home_migrate.COPY
    assert [item.action for item in plan] == [item.action for item in items] == [expected]
    assert [path.lstat().st_ino for path in (source, link, retained)] == identities
    assert source_target.read_bytes() == incoming
    assert retained_target.read_bytes() == b'null\n{"is_demo":true}\n'
    if action == "merge":
        assert target.read_bytes() == original + incoming
        assert (backup / source.name).read_bytes() == original
    else:
        assert target.read_bytes() == incoming
        assert backup is None

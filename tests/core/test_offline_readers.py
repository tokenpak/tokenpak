# SPDX-License-Identifier: Apache-2.0
"""A reader never moves the ``-wal`` into the database, and never deletes it.

An ordinary connection does both when it is the last one to close, so also when no program
has the database open. The ``-shm`` is only an index of the ``-wal``: SQLite can build it again.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tokenpak import _paths
from tokenpak.cli import _impl
from tokenpak.cli.commands import cost, doctor_claude_code, pak, savings, status, telemetry
from tokenpak.companion import stream
from tokenpak.companion.journal import pak_aware
from tokenpak.dashboard.session_filter import FilterParams, SessionFilter
from tokenpak.proxy import (
    _dashboard_summary,
    cache_stats,
    forecast_endpoint,
    reroute,
    session_forecast_calibration,
    time_forecast_calibration,
)
from tokenpak.proxy.monitor import Monitor
from tokenpak.telemetry import insights, pricing_rates, recommendations
from tokenpak.telemetry._sqlite_uri import connect_readonly
from tokenpak.telemetry.metrics.prometheus import PrometheusRegistry

COUNT = "SELECT COUNT(*) FROM requests"


def add(db: sqlite3.Connection, session: str) -> None:
    db.execute(
        "INSERT INTO requests(timestamp, session_id, model, status_code, input_tokens,"
        " output_tokens, estimated_cost, latency_ms) VALUES (?, ?, 'm', 200, 10, 5, 0.01, 7)",
        (datetime.now().isoformat(), session),
    )


def writer(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA wal_autocheckpoint=0")
    Monitor._build_schema(db)
    return db


def offline(path: Path, *, shm: bool = False) -> None:
    """The files after a crash: the first row is in the database, the newest in the -wal."""
    source = path.with_name("source.db")
    with closing(writer(source)) as db:
        add(db, "old")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        add(db, "new")
        for suffix in ("", "-wal", "-shm") if shm else ("", "-wal"):
            shutil.copyfile(f"{source}{suffix}", f"{path}{suffix}")
    source.unlink()


def files(path: Path) -> dict[str, bytes]:
    found = {entry.name: entry.read_bytes() for entry in path.parent.glob(f"{path.name}*")}
    found.pop(f"{path.name}-shm", None)
    return found


def rows(connect):
    def read(path: Path) -> int:
        with closing(connect(str(path))) as conn:
            return conn.execute(COUNT).fetchone()[0]

    return read


def _candidates(path: Path) -> int:
    (entry,) = _paths.monitor_db_candidates()
    assert entry["valid"] and entry["selected"] and entry["path"] == str(path)
    return entry["rows"]


def _claude_code(_path: Path) -> int:
    message = doctor_claude_code._check_telemetry_visible()["message"]
    return int(message.split("visible")[1].split()[0])


def _savings(path: Path) -> int:
    (row,) = savings._query_by_model("7d", str(path))
    return row["requests"]


def _prometheus(path: Path) -> int:
    registry = PrometheusRegistry({}, type("Ledger", (), {"db_path": str(path)}))
    ((_, _, by_status),) = registry._query_by_model_status()
    ((_, tokens, _, _),) = registry._query_tokens_by_model()
    assert tokens == 10 * by_status
    assert registry._query_latency_histogram()[1] == by_status
    return by_status


def _sessions(path: Path) -> int:
    assert SessionFilter(path).distinct_models() == ["m"]
    return SessionFilter(path).query(FilterParams())["total"]


def _reroute_scan(path: Path) -> int:
    return reroute.scan_recent_reroute_opportunities(path)["sessions_scanned"]


def _dashboard(path: Path) -> int:
    return _dashboard_summary.window_totals(str(path), 24, 0)["window"]["requests"]


READERS = {
    "session forecast": rows(session_forecast_calibration._connect_ro),
    "time forecast": rows(time_forecast_calibration._connect_ro),
    "forecast": rows(forecast_endpoint._connect_ro),
    "candidates": _candidates,
    "status": rows(status._connect_db),
    "cost": lambda _path: cost.query_summary()["requests"],
    "fleet": rows(_impl._open_db),
    "telemetry export": rows(lambda path: telemetry._connect(Path(path))),
    "doctor claude-code": _claude_code,
    "pricing": lambda path: pricing_rates.calculate_fleet_savings(str(path))["total_requests"],
    "savings": _savings,
    "recommendations": rows(lambda path: recommendations.RecommendationsEngine(path)._open()),
    "prometheus": _prometheus,
    "cache stats": lambda path: cache_stats._get_cache_stats_by_window(24, path)["total_requests"],
    "dashboard summary": _dashboard,
    "session filter": _sessions,
    "reroute status": _reroute_scan,
}


@pytest.fixture
def ledger(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(doctor_claude_code, "_http_get", lambda *_args, **_kwargs: (0, b""))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    for name in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "monitor.db"


@pytest.mark.parametrize("shm", [False, True], ids=["wal", "wal and shm"])
@pytest.mark.parametrize("read", READERS.values(), ids=READERS)
def test_an_offline_log_stays(ledger, read, shm):
    offline(ledger, shm=shm)
    before = files(ledger)
    assert read(ledger) == 2
    assert read(ledger) == 2
    assert files(ledger) == before


@pytest.mark.parametrize("read", READERS.values(), ids=READERS)
def test_a_reader_beside_a_writer_that_makes_checkpoints(ledger, read):
    """The reader sees each new row, and the writer keeps its -wal and its locks."""
    outside = (
        "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]);"
        "print(*c.execute(sys.argv[2]).fetchone()); c.close()"
    )
    with closing(writer(ledger)) as db:
        for count in (1, 2, 3):
            add(db, f"s{count}")
            assert read(ledger) == count
            assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
            assert read(ledger) == count
        for count in (4, 5):
            add(db, "later")
            command = [sys.executable, "-c", outside, str(ledger), COUNT]
            done = subprocess.run(command, capture_output=True, text=True, timeout=60, check=True)
            assert done.stdout.split() == [str(count)]
            assert Path(f"{ledger}-wal").exists()


def test_the_cache_state_of_a_session_keeps_the_log(ledger):
    """`tokenpak reroute check --session` reads the last request, which is only in the -wal."""
    offline(ledger)
    before = files(ledger)
    assert reroute._read_session_cache_context(ledger, "new")[2:4] == (10, "m")
    assert files(ledger) == before


def test_the_notices_of_the_dashboard_keep_the_log(ledger, monkeypatch):
    pytest.importorskip("fastapi")
    from tokenpak.telemetry.dashboard import dashboard

    source = ledger.with_name("other.db")
    with closing(writer(source)) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        add(db, "s")
        add(db, "yesterday")
        db.execute("UPDATE requests SET status_code = 500, compilation_mode = 'miss'")
        yesterday = (datetime.now() - timedelta(days=1)).isoformat()
        change = "UPDATE requests SET timestamp = ?, estimated_cost = 0.001 WHERE session_id = ?"
        db.execute(change, (yesterday, "yesterday"))
        for suffix in ("", "-wal"):
            shutil.copyfile(f"{source}{suffix}", f"{ledger}{suffix}")
    before = files(ledger)
    monkeypatch.setattr(dashboard, "_NOTIFICATIONS", type(dashboard._NOTIFICATIONS)())
    assert len(dashboard._detect_cost_spike(str(ledger))) == 1
    assert len(dashboard._check_cache_miss_rate(str(ledger))) == 1
    assert len(dashboard._check_recent_errors(str(ledger))) == 1
    assert files(ledger) == before


@pytest.mark.skipif(os.name == "nt", reason="Windows removes `..` before it follows a link")
@pytest.mark.parametrize("relative", [False, True])
def test_a_path_through_a_linked_folder(tmp_path, monkeypatch, relative):
    """`link/..` is the folder above the target of the link, not the folder of the link."""
    (tmp_path / "far" / "logs").mkdir(parents=True)
    (tmp_path / "near").mkdir()
    (tmp_path / "near" / "logs").symlink_to(tmp_path / "far" / "logs")
    offline(tmp_path / "far" / "monitor.db")
    with closing(writer(tmp_path / "near" / "monitor.db")) as db:
        add(db, "wrong")
    monkeypatch.chdir(tmp_path)
    path = os.path.join("" if relative else str(tmp_path), "near", "logs", "..", "monitor.db")
    assert rows(sqlite3.connect)(path) == 2
    offline(tmp_path / "far" / "monitor.db")
    before = files(tmp_path / "far" / "monitor.db")
    assert rows(connect_readonly)(path) == 2
    assert reroute.scan_recent_reroute_opportunities(path)["sessions_scanned"] == 2
    assert files(tmp_path / "far" / "monitor.db") == before


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps the current folder of a program")
def test_a_full_path_needs_no_current_folder(ledger, tmp_path, monkeypatch):
    offline(ledger)
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    assert rows(connect_readonly)(ledger) == 2


def test_a_checkpoint_during_a_read_loses_no_row(ledger):
    with closing(writer(ledger)) as db:
        add(db, "a")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        add(db, "b")
        with closing(connect_readonly(ledger)) as look:
            assert Path(look.execute("PRAGMA database_list").fetchone()[2]).samefile(ledger)
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            assert look.execute(COUNT).fetchone() == (2,)
            add(db, "c")
            assert look.execute(COUNT).fetchone() == (3,)


def test_a_large_ledger_keeps_its_numbers(ledger, monkeypatch, capsys):
    """There is no limit of the size, and the fleet report stays one JSON document."""
    offline(ledger)
    before = files(ledger)
    monkeypatch.setattr(_paths, "_MAX_STAGED_PROBE_BYTES", 1)
    assert status._calculate_fleet_savings(str(ledger))["totals"]["requests"] == 2
    assert pricing_rates.calculate_fleet_savings(str(ledger))["total_requests"] == 2
    assert forecast_endpoint.resolve_default_session_id(ledger)[0] == "new"
    _impl.run_fleet(as_json=True, db_path=str(ledger))
    (row,) = json.loads(capsys.readouterr().out)["rows"]
    assert row["requests"] == 2
    assert files(ledger) == before


def test_a_ledger_that_this_process_wrote_before(ledger):
    Monitor(ledger)
    ledger.unlink()
    offline(ledger)
    before = files(ledger)
    assert forecast_endpoint.resolve_default_session_id(ledger)[0] == "new"
    assert files(ledger) == before


@pytest.mark.skipif(os.name != "nt", reason="a path form of Windows")
@pytest.mark.parametrize("wal", [False, True], ids=["no wal", "wal"])
def test_an_extended_length_path(ledger, wal):
    if wal:
        offline(ledger)
    else:
        with closing(sqlite3.connect(ledger, isolation_level=None)) as db:
            Monitor._build_schema(db)
            db.execute("PRAGMA journal_mode=DELETE")
            add(db, "a")
            add(db, "b")
    extended = f"\\\\?\\{ledger}"
    assert rows(status._connect_db)(extended) == 2
    assert pricing_rates.calculate_fleet_savings(extended)["total_requests"] == 2
    assert forecast_endpoint.resolve_default_session_id(extended)[0] in ("b", "new")


def test_a_clean_database_with_a_log_mode_does_not_change(ledger):
    with closing(writer(ledger)) as db:
        add(db, "s")
    before = ledger.read_bytes()
    assert not Path(f"{ledger}-wal").exists()
    assert rows(connect_readonly)(ledger) == 1
    assert ledger.read_bytes() == before
    log = Path(f"{ledger}-wal")
    assert not log.exists() or log.stat().st_size == 0
    with closing(writer(ledger)) as db:
        add(db, "later")
        assert rows(connect_readonly)(ledger) == 2


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such permission of a folder")
@pytest.mark.parametrize("sides", [(), ("-wal",), ("-wal", "-shm")], ids=str)
def test_a_folder_without_write_permission_gives_the_same_answer_as_before(tmp_path, sides):
    if os.geteuid() == 0:
        pytest.skip("root can write to each folder")
    folder = tmp_path / "folder"
    folder.mkdir()
    path = folder / "monitor.db"
    offline(path, shm=True)
    for suffix in ("-wal", "-shm"):
        if suffix not in sides:
            Path(f"{path}{suffix}").unlink()

    def answer(connect):
        try:
            return rows(connect)(path)
        except sqlite3.OperationalError as error:
            return str(error)

    before = files(path)
    folder.chmod(0o500)
    try:
        found = answer(connect_readonly)
        assert files(path) == before
        assert found == answer(sqlite3.connect)
    finally:
        folder.chmod(0o700)


def test_a_crash_in_a_transaction_without_a_log(ledger):
    """Only a connection that can write can take back the open transaction."""
    source = ledger.with_name("source.db")
    with closing(sqlite3.connect(source, isolation_level=None)) as db:
        db.execute("CREATE TABLE requests(session_id TEXT)")
        db.executemany("INSERT INTO requests VALUES (?)", [("x" * 900,)] * 200)
        db.execute("PRAGMA cache_size=1")
        db.execute("BEGIN")
        db.execute("DELETE FROM requests WHERE rowid > 1")
        for suffix in ("", "-journal"):
            shutil.copyfile(f"{source}{suffix}", f"{ledger}{suffix}")
        db.execute("ROLLBACK")
    uri = f"{ledger.as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as plain:
        with pytest.raises(sqlite3.OperationalError):
            plain.execute(COUNT).fetchone()
    assert rows(connect_readonly)(ledger) == 200


def test_a_database_without_a_log_is_read_with_locks(ledger):
    with closing(sqlite3.connect(ledger, isolation_level=None, timeout=0)) as db:
        Monitor._build_schema(db)
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        db.execute("PRAGMA busy_timeout=0")
        add(db, "s")
        with closing(connect_readonly(ledger)) as look:
            look.execute("BEGIN")
            assert look.execute(COUNT).fetchone() == (1,)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                add(db, "later")
        db.execute("BEGIN IMMEDIATE")
        add(db, "open")
        assert rows(connect_readonly)(ledger) == 1
        db.execute("COMMIT")
        assert rows(connect_readonly)(ledger) == 2
        db.execute("BEGIN EXCLUSIVE")
        with closing(connect_readonly(ledger, timeout=0.1)) as look:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                look.execute(COUNT)
            db.execute("COMMIT")
            assert look.execute(COUNT).fetchone() == (2,)


def test_the_companion_databases(tmp_path, monkeypatch):
    path = tmp_path / "journal.db"
    meta = '{"tokens_avoided": 7, "is_promotion_candidate": true}'
    with closing(writer(tmp_path / "source.db")) as db:
        db.execute(
            "CREATE TABLE entries(id INTEGER PRIMARY KEY, session_id TEXT, timestamp REAL,"
            " entry_type TEXT, content TEXT, metadata_json TEXT)"
        )
        db.execute("INSERT INTO entries VALUES (1, 's', 1, 'companion_savings', '', ?)", (meta,))
        db.execute("CREATE TABLE paks(pak_id TEXT)")
        db.execute("INSERT INTO paks VALUES ('p')")
        stream._ensure_events_table(db)
        for suffix in ("", "-wal"):
            shutil.copyfile(f"{tmp_path / 'source.db'}{suffix}", f"{path}{suffix}")
    before = files(path)
    monkeypatch.setattr(_paths, "companion_file", lambda _name: path)
    assert status._query_companion_enrichment()[0] == 7
    assert [row["pak_id"] for row in pak._query_paks(path, limit=5)] == ["p"]
    assert stream.read_provider_errors(str(path)) == []
    assert pak_aware.count_promotion_candidates(path) == 1
    assert [row.entry_id for row in pak_aware.list_promotion_candidates(path)] == [1]
    assert files(path) == before


def test_the_telemetry_server(tmp_path):
    testclient = pytest.importorskip("fastapi.testclient")
    from tokenpak.telemetry import api
    from tokenpak.telemetry.storage import TelemetryDB

    path, source = tmp_path / "telemetry.db", tmp_path / "source.db"
    TelemetryDB(str(source)).close()
    with closing(sqlite3.connect(source, isolation_level=None)) as db:
        db.execute("CREATE TABLE later(x)")
        for suffix in ("", "-wal"):
            shutil.copyfile(f"{source}{suffix}", f"{path}{suffix}")
    before = files(path)
    assert len(before) == 2
    assert insights.InsightEngine(str(path)).generate_insights() == []
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(api.router)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(api, "_get_db_path", lambda: path)
        answer = testclient.TestClient(app).get("/health").json()
    assert (answer["status"], answer["event_count"]) == ("ok", 0)
    assert files(path) == before


@pytest.mark.parametrize("damage", ["missing", "folder", "text", "text and wal"])
def test_a_missing_or_damaged_file(ledger, damage):
    if damage == "folder":
        ledger.mkdir()
    elif damage != "missing":
        ledger.write_bytes(b"this is not a database\n" * 400)
        if damage == "text and wal":
            Path(f"{ledger}-wal").write_bytes(b"nor is this a log\n" * 400)
    before = files(ledger) if damage != "folder" else {}
    for name in ("session forecast", "time forecast", "forecast"):
        with pytest.raises(sqlite3.Error):
            READERS[name](ledger)
    assert forecast_endpoint.resolve_default_session_id(ledger)[0] == ""
    assert session_forecast_calibration._corpus_for(str(ledger)) == ()
    assert pricing_rates.calculate_fleet_savings(str(ledger))["total_requests"] == 0
    if damage != "folder":
        assert "error" in status._calculate_fleet_savings(str(ledger))
        assert status._query_tip_cache_attribution(str(ledger))["available"] is False
        assert files(ledger) == before
    (entry,) = _paths.monitor_db_candidates()
    assert (entry["valid"], entry["rows"]) == (False, 0)

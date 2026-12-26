# SPDX-License-Identifier: Apache-2.0
"""``tokenpak cleanup`` and databases: no row is lost, and nothing happens beside a live program."""

from __future__ import annotations

import http.server
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import pytest

from tests.cli._cleanup_home import database, folder, ledger, picture, stamps
from tokenpak import _cli_core, _paths
from tokenpak.cli.commands import cleanup
from tokenpak.config import check
from tokenpak.core import config_loader
from tokenpak.core.runtime import _cleanup_plan, _launch_lease, lifecycle

MB = 1 << 20
FILES = ("monitor.db", "companion/journal.db", "spend_guard.db")


@pytest.fixture
def home(tmp_path, monkeypatch):
    place = tmp_path / "home"
    place.mkdir()
    for name in ("TOKENPAK_DB", "TOKENPAK_COMPANION_SESSION_DIR", "TOKENPAK_COMPANION_JOURNAL_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setenv("TOKENPAK_HOME", str(place))
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
    return place


def run(capsys, *, apply=True, older_than=None, expect=0) -> dict[tuple[str, str], dict]:
    code = cleanup.run_cleanup(apply=apply, yes=True, older_than=older_than, output_json=True)
    receipt = json.loads(capsys.readouterr().out)
    assert code == expect, receipt
    return {(item["kind"], Path(item["path"]).name): item for item in receipt["targets"]}


def files(home: Path) -> dict[str, object]:
    """The content of the databases and of the files that SQLite keeps beside them."""
    return {name: value[1] for name, value in picture(home).items() if ".db" in name}


def test_free_space_goes_and_the_rows_stay(home, capsys):
    for name in FILES:
        database(home / name, free=3 * MB, rows=500)
    sizes = {name: (home / name).stat().st_size for name in FILES}
    places = {name: (home / name).stat().st_ino for name in FILES}
    receipt = run(capsys)
    for name in FILES:
        path = home / name
        item = receipt["database", path.name]
        assert item["outcome"] == "done"
        assert item["bytes"] == sizes[name] - path.stat().st_size > 2.9 * MB
        assert path.stat().st_ino == places[name]  # A proxy finds the same file.
        with closing(sqlite3.connect(path)) as connection:
            assert connection.execute("SELECT count(*), max(text) FROM t").fetchone() == (
                500,
                "row 99",
            )
            assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert {item["state"] for item in run(capsys).values()} == {"retained"}


def after_a_crash(path: Path, *, rows: int, moved: int = 10) -> Path:
    """A database whose newest *rows* rows are only in its ``-wal`` file."""
    made = database(path.with_name("made.db"), rows=moved)
    with closing(sqlite3.connect(made, isolation_level=None)) as connection:
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.executemany(
            "INSERT INTO t(text) VALUES (?)", [("x" * 4000,) for _ in range(rows)]
        )
        for ending in ("", "-wal", "-shm"):
            shutil.copyfile(f"{made}{ending}", f"{path}{ending}")
    made.unlink()
    return path


def test_rows_in_the_wal_file_are_not_lost(home, capsys):
    path = after_a_crash(home / "spend_guard.db", rows=400)
    before = files(home)
    assert len(before["spend_guard.db-wal"]) > MB
    item = run(capsys, apply=False)["database", path.name]
    assert item["state"] == "reclaimable" and files(home) == before
    assert run(capsys)["database", path.name]["outcome"] == "done"
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT count(*) FROM t").fetchone() == (410,)
    assert "spend_guard.db-wal" not in files(home) or not files(home)["spend_guard.db-wal"]


def test_a_small_wal_file_stays(home, capsys):
    """It holds rows, so it is never deleted as a file."""
    (home / "companion").mkdir()
    path = after_a_crash(home / "companion" / "journal.db", rows=3)
    before = files(home)
    assert run(capsys)["database", path.name]["state"] == "retained"
    assert files(home) == before


# -- other programs ----------------------------------------------------------


@pytest.fixture
def full(home):
    """Three databases with free space, old requests, and a folder that can go."""
    ledger(home / FILES[0], ["2001-01-01T00:00:00"] * 3, free=3 * MB)
    for name in FILES[1:]:
        database(home / name, free=3 * MB)
    return folder(home, "launch-12345678", days=99)


def test_a_proxy_of_the_pid_file_keeps_the_databases(home, full, capsys):
    (home / "proxy.pid").write_text(str(os.getpid()))
    before = files(home)
    for apply in (False, True):
        receipt = run(capsys, apply=apply, older_than="30d")
        for key in [
            ("ledger_rows", "monitor.db"),
            *(("database", Path(name).name) for name in FILES),
        ]:
            assert receipt[key]["state"] == "busy"
            assert f"the proxy runs (PID {os.getpid()})" in receipt[key]["reason"]
        assert files(home) == before
    assert not full.exists()  # The rest is done.


@pytest.mark.parametrize(
    "answer", [{"status": "ok", "version": "1.0", "pid": 7}, None], ids=["proxy", "silent"]
)
def test_a_proxy_on_the_port_keeps_the_databases(home, full, capsys, monkeypatch, answer):
    """No pid file names it."""
    go = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if answer is None:
                go.wait(20)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(answer).encode())

        def log_message(self, *_args):
            pass

    monkeypatch.undo()
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever).start()
        monkeypatch.setenv("TOKENPAK_HOME", str(home))
        monkeypatch.delenv("TOKENPAK_DB", raising=False)
        monkeypatch.setenv("TOKENPAK_PORT", str(server.server_port))
        monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: "some program")
        before = files(home)
        try:
            receipt = run(capsys, older_than="30d")
        finally:
            go.set()
            server.shutdown()
    assert receipt["ledger_rows", "monitor.db"]["state"] == "busy"
    assert receipt["database", "monitor.db"]["state"] == "busy"
    assert files(home) == before and not full.exists()


@pytest.mark.parametrize("statement", ["SELECT count(*) FROM big", "INSERT INTO big VALUES (1)"])
def test_a_database_that_a_program_has_open_stays(home, capsys, statement):
    """An unknown program, between two of its requests."""
    for name in FILES:
        path = database(home / name, free=3 * MB)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE big(x)")
            connection.commit()
    code = (
        "import sqlite3, sys\n"
        "opened = [sqlite3.connect(path, isolation_level=None) for path in sys.argv[2:]]\n"
        "for one in opened: one.execute(sys.argv[1]).fetchall()\n"
        "print('open', flush=True); input()\n"
        "for one in opened: one.close()\n"
    )
    paths = [str(home / name) for name in FILES]
    other = subprocess.Popen(
        [sys.executable, "-c", code, statement, *paths],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert other.stdout.readline() == "open\n"
        receipt = run(capsys)
        for name in FILES:
            item = receipt["database", Path(name).name]
            assert (item["state"], item["outcome"]) == ("busy", "skipped")
            assert item["reason"] == "another program has it open"
            assert (home / name).stat().st_size > 3 * MB
    finally:
        other.communicate("\n")
    assert {item["outcome"] for item in run(capsys).values()} == {"done"}


@pytest.mark.parametrize("leased", [True, False])
def test_a_client_keeps_only_its_journal(home, full, capsys, leased):
    place = folder(home, "session-12345678")
    if leased:  # An older TokenPak makes a folder without a lease.
        _launch_lease.hold(place)
    receipt = run(capsys)
    assert receipt["launch_folder", place.name]["state"] == ("busy" if leased else "retained")
    reason = receipt["database", "journal.db"]["reason"]
    assert reason == "a client can still run and write to it"
    assert (home / FILES[1]).stat().st_size > 3 * MB
    for name in ("monitor.db", "spend_guard.db"):
        assert receipt["database", name]["outcome"] == "done"


@pytest.mark.parametrize("place", ["companion/run", "companion/run/launch-12345678"])
def test_a_folder_that_nobody_looks_into_keeps_the_journal(home, full, capsys, tmp_path, place):
    """A client can use it."""
    shutil.rmtree(home / "companion/run", ignore_errors=True)
    (tmp_path / "other").mkdir()
    (home / place).parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(tmp_path / "other"), str(home / place))
    else:
        (home / place).symlink_to(tmp_path / "other", target_is_directory=True)
    receipt = run(capsys)
    assert receipt["launch_folder", Path(place).name]["reason"] == "is a link"
    assert receipt["database", "journal.db"]["state"] == "busy"
    assert receipt["database", "monitor.db"]["outcome"] == "done"


def test_a_proxy_that_starts_after_the_look_keeps_the_databases(home, full, capsys, monkeypatch):
    remove, before = _cleanup_plan.remove_folder, files(home)

    def start_first(target, programs):
        (home / "proxy.pid").write_text(str(os.getpid()))
        remove(target, programs)

    monkeypatch.setattr(_cleanup_plan, "remove_folder", start_first)
    receipt = run(capsys, older_than="30d")
    assert {item["outcome"] for key, item in receipt.items() if key[0] != "launch_folder"} == {
        "skipped"
    }
    assert files(home) == before


def test_nobody_gets_in_during_the_work(home):
    path = database(home / "spend_guard.db")
    with _cleanup_plan._maintenance_lock(path) as connection:
        with closing(sqlite3.connect(path, timeout=0)) as other:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("SELECT * FROM t").fetchall()
            connection.execute("VACUUM")
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("INSERT INTO t(text) VALUES ('x')")
        with pytest.raises(_cleanup_plan.InUse):
            with _cleanup_plan._maintenance_lock(path):
                pass
    with closing(sqlite3.connect(path, timeout=0)) as other:
        assert other.execute("SELECT count(*) FROM t").fetchone() == (10,)


# -- old requests ------------------------------------------------------------


def test_only_old_requests_with_a_date_go(home, capsys):
    first = date.today().replace(day=1)
    kept = [
        f"{first}T00:00:00",
        str(date.today() - timedelta(days=39)) + " 12:00:00",
        "",
        None,
        "1734652800.5",
        1734652800,
        "yesterday",
        "2999-01-01T00:00:00",
        b"2001-01-01",
    ]
    old = [f"{date.today() - timedelta(days=77)}T23:59:59.9", "2001-01-01 00:00:00"]
    ledger(home / "monitor.db", [*kept, *old])
    database(home / "companion" / "journal.db")
    before = files(home)
    assert run(capsys)["database", "monitor.db"]["state"] == "retained"
    assert files(home) == before  # Without --older-than no request goes.
    assert run(capsys, apply=False, older_than="40d")["ledger_rows", "monitor.db"]["count"] == 2
    assert files(home) == before
    item = run(capsys, older_than="40d")["ledger_rows", "monitor.db"]
    assert (item["count"], item["outcome"]) == (2, "done")
    for table in ("requests", "mutation_audit", "cache_invalidator_events"):
        assert stamps(home / "monitor.db", table) == kept
    assert stamps(home / "monitor.db", "budget_alerts") == ["2001-01-01"]
    after = files(home)
    assert after[str(Path("companion/journal.db"))] == before[str(Path("companion/journal.db"))]


def test_the_space_of_old_requests_is_freed(home, capsys):
    ledger(home / "monitor.db", ["2001-01-01T00:00:00." + "0" * 1000] * 3000 + ["2999-01-01"])
    look = run(capsys, apply=False, older_than="1d")
    assert look["database", "monitor.db"]["state"] == "retained"
    receipt = run(capsys, older_than="1d")
    assert receipt["ledger_rows", "monitor.db"]["count"] == 3000
    assert receipt["database", "monitor.db"]["outcome"] == "done"
    assert receipt["database", "monitor.db"]["bytes"] > 8 * MB
    assert stamps(home / "monitor.db") == ["2999-01-01"]


@pytest.mark.parametrize(
    ("days", "today", "first"),
    [
        (30, "2026-12-20", "2026-11-20"),
        (1, "2026-12-20", "2026-12-01"),  # The monthly budget counts this month.
        (1, "2026-12-01", "2026-11-30"),
        (19, "2026-12-20", "2026-12-01"),
        (999999, "2026-12-20", "0001-01-01"),
    ],
)
def test_the_first_day_that_stays(days, today, first):
    assert _cleanup_plan.first_day_to_keep(days, 3600, date.fromisoformat(today)) == first


def test_requests_that_a_spend_limit_counts_stay(home, capsys, monkeypatch):
    month = (date.today() - date.today().replace(day=1)).days
    times = [str(date.today() - timedelta(days=month + more)) for more in (70, 50, 20)]
    ledger(home / "monitor.db", times)
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ROLLING_WINDOW_SECONDS", str((month + 60) * 86_400))
    assert run(capsys, older_than="7d")["ledger_rows", "monitor.db"]["count"] == 1
    assert stamps(home / "monitor.db") == times[1:]
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ROLLING_WINDOW_SECONDS", "9" * 30)
    assert run(capsys, older_than="7d")["ledger_rows", "monitor.db"]["state"] == "retained"


@pytest.mark.parametrize(
    ("caps", "problem"),
    [
        ("windw_seconds: 9", "windw_seconds"),
        ("window_seconds: .inf", "infinity"),
        ("window_seconds: 30 days", "rolling_caps.window_seconds: must be a whole number"),
        ("window_seconds: -1", "must be 0 or more"),
        ("window_seconds: 99999999\n  broken: [", "config.yaml"),
    ],
)
def test_settings_that_cannot_be_read_stop_the_command(home, capsys, monkeypatch, caps, problem):
    """Then nobody knows which requests a limit counts."""
    monkeypatch.setattr(config_loader, "_config", None)
    ledger(home / "monitor.db", ["2001-01-01"])
    (home / "config.yaml").write_text(f"spend_guard:\n  rolling_caps:\n    {caps}\n")
    code = cleanup.run_cleanup(apply=True, yes=True, older_than="7d", output_json=False)
    assert code == 2 and problem in capsys.readouterr().err
    assert stamps(home / "monitor.db") == ["2001-01-01"]


WINDOW = "session_window_seconds"
WRONG_NUMBERS = ["30d", "ten days", "2592000,0", "''", "[]", "true", "1.5"]


@pytest.mark.parametrize("value", WRONG_NUMBERS)
@pytest.mark.parametrize("section", ["spend_guard", "tip_spend_guard"])
def test_a_wrong_window_in_the_file_stops_the_command(home, capsys, monkeypatch, section, value):
    """The proxy takes one hour for it. But the user wanted more, so this must not count."""
    monkeypatch.setattr(config_loader, "_config", None)
    times = [str(date.today() - timedelta(days=days)) for days in (70, 40)]
    ledger(home / "monitor.db", times)
    (home / "config.yaml").write_text(f"{section}:\n  {WINDOW}: {value}\n")
    for apply in (True, False):
        code = cleanup.run_cleanup(apply=apply, yes=True, older_than="3d", output_json=False)
        said = capsys.readouterr().err
        assert code == 2 and WINDOW in said and "nothing was changed" in said
    assert stamps(home / "monitor.db") == times


@pytest.mark.parametrize("newer", [None, "profile: balanced\n"])
def test_a_wrong_window_in_the_older_file_stops_the_command(home, capsys, monkeypatch, newer):
    monkeypatch.setattr(config_loader, "_config", None)
    ledger(home / "monitor.db", ["2001-01-01"])
    (home / "config.json").write_text(json.dumps({"spend_guard": {WINDOW: "30d"}}))
    if newer:
        (home / "config.yaml").write_text(newer)
    code = cleanup.run_cleanup(apply=True, yes=True, older_than="3d", output_json=False)
    assert code == 2 and WINDOW in capsys.readouterr().err
    assert stamps(home / "monitor.db") == ["2001-01-01"]


@pytest.mark.parametrize(
    ("newer", "older"),
    [
        # A file that the variable names but that does not exist.
        (None, {WINDOW: "30d"}),
        (f"spend_guard.{WINDOW}: 2592000\nspend_guard:\n  {WINDOW}: 30d\n", None),
        (f"spend_guard.{WINDOW}: 2592000\n", {WINDOW: "30d"}),
    ],
)
def test_a_wrong_window_beside_another_setting_stops_the_command(
    home, capsys, monkeypatch, newer, older
):
    """A warning about the same name must not hide the error."""
    monkeypatch.setattr(config_loader, "_config", None)
    ledger(home / "monitor.db", ["2001-01-01"])
    if older:
        (home / "config.json").write_text(json.dumps({"spend_guard": older}))
    if newer:
        (home / "config.yaml").write_text(newer)
    else:
        monkeypatch.setenv("TOKENPAK_CONFIG", str(home / "missing.yaml"))
    code = cleanup.run_cleanup(apply=True, yes=True, older_than="3d", output_json=False)
    assert code == 2 and WINDOW in capsys.readouterr().err
    assert stamps(home / "monitor.db") == ["2001-01-01"]


@pytest.mark.parametrize("value", ["30d", "-5"])
@pytest.mark.parametrize("name", ["SESSION_WINDOW_SECONDS", "ROLLING_WINDOW_SECONDS"])
def test_a_wrong_variable_stops_the_command(home, capsys, monkeypatch, name, value):
    ledger(home / "monitor.db", ["2001-01-01"])
    monkeypatch.setenv(f"TOKENPAK_SPEND_GUARD_{name}", value)
    check._profiles_and_policy.cache_clear()
    code = cleanup.run_cleanup(apply=True, yes=True, older_than="3d", output_json=False)
    assert code == 2 and name in capsys.readouterr().err
    assert stamps(home / "monitor.db") == ["2001-01-01"]


def test_another_wrong_setting_and_a_warning_do_not_stop_it(home, capsys, monkeypatch):
    monkeypatch.setattr(config_loader, "_config", None)
    times = [str(date.today() - timedelta(days=days)) for days in (70, 40)]
    ledger(home / "monitor.db", times)
    (home / "config.yaml").write_text(
        f"profile: zzz\nreroute:\n  mode: 7\nspend_guard:\n  {WINDOW}: {50 * 86_400}\n"
        "  audit_min_cost_usd: 5\n"
    )
    assert run(capsys, older_than="3d")["ledger_rows", "monitor.db"]["count"] == 1
    assert stamps(home / "monitor.db") == times[1:]


def test_the_ledger_is_the_file_that_the_proxy_takes(home, capsys, tmp_path, monkeypatch):
    other = tmp_path / "other.db"
    database(other, free=3 * MB)
    path = ledger(home / "monitor.db", ["2001-01-01"])
    monkeypatch.setenv("TOKENPAK_DB", str(other))
    assert _cleanup_plan.ledger_file() == _paths.monitor_db("read") == path
    assert run(capsys, older_than="7d")["ledger_rows", "monitor.db"]["outcome"] == "done"


def test_a_ledger_whose_tables_are_only_in_its_wal_file(home, tmp_path, monkeypatch):
    """The proxy writes to it, so an older ledger must not lose its requests instead."""
    monkeypatch.delenv("TOKENPAK_HOME")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ledger(tmp_path / ".tokenpak" / "monitor.db", ["2001-01-01"])
    made, path = tmp_path / "made.db", tmp_path / ".tpk" / "monitor.db"
    path.parent.mkdir()
    with closing(sqlite3.connect(made, isolation_level=None)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE requests(timestamp)")
        for ending in ("", "-wal"):
            shutil.copyfile(f"{made}{ending}", f"{path}{ending}")
    assert _cleanup_plan.ledger_file() == path


@pytest.mark.parametrize("during", ["_check_without_a_change", "_check", "_aging_tables"])
def test_after_ctrl_c_no_request_is_deleted(home, capsys, monkeypatch, during):
    ledger(home / "monitor.db", ["2001-01-01"] * 9, free=3 * MB)
    (home / "monitor.db-wal").touch()
    looked, step = [], getattr(_cleanup_plan, during)

    def stopped(*given):
        result = step(*given)
        if looked:  # The plan is made, and the work has begun.
            signal.raise_signal(signal.SIGINT)
        return result

    monkeypatch.setattr(_cleanup_plan, during, stopped)
    tidy = _cleanup_plan.tidy_database
    monkeypatch.setattr(
        _cleanup_plan, "tidy_database", lambda *given: looked.append(1) or tidy(*given)
    )
    before = files(home)["monitor.db"]
    receipt = run(capsys, older_than="1d", expect=130)
    for kind in ("ledger_rows", "database"):
        item = receipt[kind, "monitor.db"]
        assert (item["outcome"], item["reason"]) == ("skipped", "stopped")
    assert (
        len(stamps(home / "monitor.db")) == len(stamps(home / "monitor.db", "mutation_audit")) == 9
    )
    assert files(home)["monitor.db"] == before


@pytest.mark.parametrize("table", ["requests", "cache_invalidator_events"])
def test_ctrl_c_during_the_delete_takes_it_back(tmp_path, table):
    path = ledger(tmp_path / "monitor.db", ["2001-01-01"] * 9)
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        with pytest.raises(_cleanup_plan.Stopped):
            _cleanup_plan._delete_old_rows(
                connection,
                "2020-01-01",
                lambda: not connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0],
            )
        assert not connection.in_transaction
    assert {len(stamps(path, name)) for name in ("requests", "cache_invalidator_events")} == {9}


@pytest.mark.parametrize("during", ["_delete_old_rows", "_worth_a_rewrite", "_rewrite_needs"])
def test_after_ctrl_c_the_receipt_is_right(home, capsys, monkeypatch, during):
    ledger(home / "monitor.db", ["2001-01-01T00:00:00." + "0" * 1000] * 3000 + ["2999-01-01"])
    database(home / "spend_guard.db", free=3 * MB)
    before, step = files(home), getattr(_cleanup_plan, during)

    def stopped(*given):
        result = step(*given)
        if during != "_worth_a_rewrite" or len(given) == 2 and given[1] > 8 * MB:
            signal.raise_signal(signal.SIGINT)
        return result

    monkeypatch.setattr(_cleanup_plan, during, stopped)
    receipt = run(capsys, older_than="1d", expect=130)
    assert receipt["ledger_rows", "monitor.db"]["outcome"] == "done"
    assert receipt["ledger_rows", "monitor.db"]["count"] == 3000
    assert stamps(home / "monitor.db") == ["2999-01-01"]
    file = receipt["database", "monitor.db"]
    if during == "_delete_old_rows":
        assert (file["outcome"], file["reason"]) == ("failed", "stopped")
    else:
        assert file["outcome"] == "done" and file["bytes"] > 8 * MB
    assert receipt["database", "spend_guard.db"]["outcome"] == ""
    assert files(home)["spend_guard.db"] == before["spend_guard.db"]


@pytest.mark.parametrize("option", [[], ["--json"]])
def test_savings_says_that_the_ledger_is_locked(home, capsys, monkeypatch, option):
    path = ledger(home / "monitor.db", ["2001-01-01"])
    monkeypatch.setattr(sys, "argv", ["tokenpak", "savings", *option])
    with _cleanup_plan._maintenance_lock(path):
        try:
            code = _cli_core.main()
        except SystemExit as ended:
            code = ended.code
    out, error = capsys.readouterr()
    if option:
        assert not code and json.loads(out)["available"] is False
    else:
        assert code == 1 and f"another program locks it: {path}" in error


def test_a_ledger_whose_last_program_ended_in_the_middle_of_a_checkpoint(home, capsys):
    """Some pages are right only in the ``-wal`` file."""
    made = ledger(home / "made.db", ["2001-01-01 " + "0" * 500] * 400 + ["2999-01-01"])
    path = home / "monitor.db"
    with closing(sqlite3.connect(made, isolation_level=None)) as connection:
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("UPDATE requests SET timestamp = timestamp || '1'")
        for ending in ("", "-wal"):
            shutil.copyfile(f"{made}{ending}", f"{path}{ending}")
    made.unlink()
    data = bytearray(path.read_bytes())
    data[4096 * 5 : 4096 * 9] = b"\xff" * 4096 * 4
    path.write_bytes(data)
    with closing(sqlite3.connect(f"{path.as_uri()}?immutable=1", uri=True)) as connection:
        with pytest.raises(sqlite3.DatabaseError, match="malformed"):
            connection.execute("SELECT count(*) FROM requests WHERE timestamp < 'x'").fetchone()
    look = run(capsys, apply=False, older_than="7d")["ledger_rows", "monitor.db"]
    assert (look["state"], look["count"]) == ("reclaimable", 400)
    assert path.read_bytes() == data
    assert run(capsys, older_than="7d")["ledger_rows", "monitor.db"]["outcome"] == "done"
    assert stamps(path) == ["2999-01-011"]


@pytest.mark.parametrize("ends", ["ABORT", "ROLLBACK"])  # SQLite or TokenPak takes it back.
def test_an_error_in_the_middle_deletes_no_request(home, capsys, ends):
    path = ledger(home / "monitor.db", ["2001-01-01"] * 5)
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute(
            "CREATE TRIGGER no BEFORE DELETE ON mutation_audit "
            f"BEGIN SELECT RAISE({ends}, 'no'); END"
        )
    item = run(capsys, older_than="30d", expect=1)["ledger_rows", "monitor.db"]
    assert (item["outcome"], item["reason"]) == ("failed", "no")
    assert len(stamps(path)) == len(stamps(path, "mutation_audit")) == 5


# -- files with a problem ----------------------------------------------------


def test_a_damaged_database_stays_as_it_is(home, capsys):
    path = database(home / "spend_guard.db", free=3 * MB, rows=5000)
    data = bytearray(path.read_bytes())
    data[4096 * 3 : 4096 * 5] = b"\xff" * 8192
    path.write_bytes(data)
    item = run(capsys, expect=1)["database", "spend_guard.db"]
    assert item["outcome"] == "failed" and path.read_bytes() == data


def test_a_damaged_database_keeps_its_wal_file(home, capsys):
    """It can have the pages for a repair."""
    path = after_a_crash(home / "spend_guard.db", rows=400, moved=5000)
    data = bytearray(path.read_bytes())
    data[4096 * 3 : 4096 * 5] = b"\xff" * 8192
    path.write_bytes(data)
    before = files(home)
    item = run(capsys, expect=1)["database", "spend_guard.db"]
    assert item["outcome"] == "failed"
    after = files(home)
    assert {name: after[name] for name in before if not name.endswith("-shm")} == {
        name: before[name] for name in before if not name.endswith("-shm")
    }


@pytest.mark.parametrize("data", [b"", b"x" * 5000, b"SQLite format 3\0"])
def test_another_file_stays(home, capsys, data):
    for name in FILES:
        (home / name).parent.mkdir(exist_ok=True)
        (home / name).write_bytes(data)
    receipt = run(capsys, older_than="30d")
    assert {key[1]: item["state"] for key, item in receipt.items()} == {
        "journal.db": "unverifiable",
        "spend_guard.db": "unverifiable",
    }
    assert set(files(home).values()) == {data}


@pytest.mark.skipif(os.name == "nt", reason="needs a special right on Windows")
def test_a_linked_database_is_not_changed(home, capsys, tmp_path):
    for name in FILES:
        path = ledger(tmp_path / "other" / name, ["2001-01-01"], free=3 * MB)
        (home / name).parent.mkdir(exist_ok=True)
        (home / name).symlink_to(path)
    before = files(tmp_path / "other")
    assert {item["state"] for item in run(capsys, older_than="30d").values()} == {"unverifiable"}
    assert files(tmp_path / "other") == before


@pytest.mark.parametrize("one_disk", [True, False])
@pytest.mark.parametrize(("free", "goes"), [(100, False), (15 * MB, True)])
def test_a_full_disk(home, capsys, monkeypatch, free, goes, one_disk):
    """With some space the requests go, the file stays large, and the command says so."""
    times = ["2001-01-01", *["2999-01-01" + "0" * 1000] * 3000]
    path = ledger(home / "monitor.db", times, free=3 * MB)
    # A rewrite needs two copies of the 9 MB of data, and a third one if the
    # folder for temporary files is on the same disk.
    assert 11 * MB < path.stat().st_size < 15 * MB
    temporary = home if one_disk else home / "missing"
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temporary))
    usage = shutil.disk_usage(home)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage._replace(free=free))
    receipt = run(capsys, older_than="30d", expect=1)
    assert receipt["ledger_rows", "monitor.db"]["outcome"] == ("done" if goes else "failed")
    item = receipt["database", "monitor.db"]
    assert item["outcome"] == "failed" and "free bytes on the disk" in item["reason"]
    assert stamps(path) == times[goes:]


def test_the_places_that_the_user_chose(home, capsys, tmp_path, monkeypatch):
    from tokenpak.proxy.tokenpak_guard import audit

    other = tmp_path / "other"
    other.mkdir()
    guard_db = other / "guard.db"
    with closing(sqlite3.connect(guard_db, isolation_level=None)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        audit._ensure_schema(connection)
        connection.execute("CREATE TABLE big(blob)")
        connection.execute("INSERT INTO big VALUES (zeroblob(?))", (3 * MB,))
        connection.execute("DROP TABLE big")
    places = {
        "TOKENPAK_DB": ledger(other / "requests.db", ["2001-01-01"], free=3 * MB),
        "TOKENPAK_SPEND_GUARD_AUDIT_DB": guard_db,
        "TOKENPAK_COMPANION_JOURNAL_DIR": database(other / "c" / "journal.db", free=3 * MB).parent,
    }
    for name in FILES:
        database(home / name, free=3 * MB)
    before = files(home)
    for name, value in places.items():
        monkeypatch.setenv(name, str(value))
    receipt = run(capsys, older_than="30d")
    assert {key[1]: item["outcome"] for key, item in receipt.items()} == {
        "requests.db": "done",
        "guard.db": "done",
        "journal.db": "done",
    }
    assert files(home) == before

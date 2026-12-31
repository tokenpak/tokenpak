# SPDX-License-Identifier: Apache-2.0
"""``uninstall --hard`` keeps the records of the user complete, and deletes only its own files."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from tests._loopback_server import LoopbackHTTPServer
from tokenpak import _cli_core
from tokenpak.cli.commands import uninstall
from tokenpak.core.runtime import _storage_safety as storage
from tokenpak.core.runtime import lifecycle


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An empty TokenPak home of a user without any client."""
    monkeypatch.setattr(Path, "home", classmethod(lambda _: tmp_path))
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tpk"))
    monkeypatch.setenv("TOKENPAK_PORT", "1")
    monkeypatch.setenv("NO_COLOR", "1")
    for name in ("_teardown_codex", "_unroute_settings"):
        monkeypatch.setattr(uninstall, name, lambda: (uninstall._OUTCOME_NOOP, ""))
    monkeypatch.setattr(uninstall, "_remove_package", lambda *_: None)
    folder = tmp_path / ".tpk"
    (folder / "companion").mkdir(parents=True)
    return folder


def run(capsys, *, code=0, **options):
    """Run ``uninstall --hard --yes --json`` and return its receipt."""
    capsys.readouterr()
    result = uninstall.run_uninstall(
        hard=True, yes=True, output_json=True, **{"dry_run": False, **options}
    )
    receipt = json.loads(capsys.readouterr().out)
    assert result == code, receipt
    return receipt


def outcomes(receipt, word):
    """The paths of all lines that start with *word*, with their result."""
    return {
        Path(line["op"].removeprefix(word)): (line["outcome"], line["detail"])
        for line in receipt["operations"]
        if line["op"].startswith(word)
    }


def stopped_in_the_middle(path, rows=3):
    """A database whose rows are only in its WAL, as after the end of a killed program."""
    path.parent.mkdir(parents=True, exist_ok=True)
    source = path.with_name("source.db")
    with closing(sqlite3.connect(source)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE entries (id INTEGER)")
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        connection.executemany("INSERT INTO entries VALUES (?)", [(n,) for n in range(rows)])
        connection.commit()
        for ending in ("", "-wal", "-shm"):
            shutil.copyfile(f"{source}{ending}", f"{path}{ending}")
    source.unlink()


def count(path):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT COUNT(*) FROM entries").fetchone()[0]


def link(path, target):
    """Make *path* a symbolic link, or a junction where this user may make no links."""
    target.mkdir(parents=True, exist_ok=True)
    (target / "mine.txt").write_text("mine")
    try:
        path.symlink_to(target, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            raise
        import _winapi

        _winapi.CreateJunction(str(target), str(path))


@pytest.mark.parametrize("name", ["companion/journal.db", "companion/budget.db", "budget.db"])
def test_committed_rows_survive(home, capsys, name):
    stopped_in_the_middle(home / name)
    marker = home / f"{name}.nonempty"
    marker.touch()
    receipt = run(capsys)
    assert marker.exists()
    assert {str(home / name), str(marker), f"{home / name}-wal"} <= set(receipt["retained"])
    assert count(home / name) == 3


def test_a_companion_that_still_writes_loses_nothing(home, capsys):
    path = home / "companion" / "journal.db"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE entries (id INTEGER)")
        writer.execute("INSERT INTO entries VALUES (1)")
        writer.commit()
        run(capsys)
        writer.execute("INSERT INTO entries VALUES (2)")
        writer.commit()
    assert count(path) == 2


@pytest.mark.parametrize("folder", ["", "companion"])
def test_copies_of_the_journal_stay(home, capsys, folder):
    names = [
        "BUDGET.DB.bak",
        "budget.db-old",
        "budget.db_2026",
        "journal.db (1)",
        "journal.db-journal",
        "journal.db.migrate-tmp",
        "journal.db_backup",
        "journal.db~",
    ]
    for name in names:
        (home / folder / name).write_text("records")
    receipt = run(capsys)
    assert {str(home / folder / name) for name in names} <= set(receipt["retained"])
    assert set(names) <= set(os.listdir(home / folder))


def test_records_stay_also_in_another_case(home, capsys):
    """Windows and macOS open ``JOURNAL.DB`` as ``journal.db``."""
    companion = home / "companion"
    stopped_in_the_middle(companion / "JOURNAL.DB")
    files = [
        companion / "Capsules" / "a.json",
        companion / "Run" / "pre-send-pending" / "line.json",
        companion / "Run" / "launch-1" / "x",
    ]
    for file in files:
        file.parent.mkdir(parents=True)
        file.write_text("{}")
    run(capsys)
    assert count(companion / "JOURNAL.DB") == 3
    assert [file.exists() for file in files] == [True, True, False]
    assert uninstall._remove_path(companion / "Run")[0] == "skip"


def test_a_journal_in_another_folder_stays(home, capsys):
    stopped_in_the_middle(home / "companion" / "work" / "today" / "journal.db")
    (home / "companion" / "titles").mkdir()
    kept = outcomes(run(capsys), "Keep ")
    reason = "records of your sessions or your budget are in it"
    assert kept == {home / "companion" / "work": ("skip", reason)}
    assert count(home / "companion" / "work" / "today" / "journal.db") == 3
    assert os.listdir(home / "companion") == ["work"]


@pytest.mark.parametrize("name", ["capsules/a.md", "Pre-Send-Pending/line.json"])
def test_records_without_a_journal_stay(home, capsys, name):
    record = home / "companion" / "work" / name
    record.parent.mkdir(parents=True)
    record.write_text("{}")
    (home / "companion" / "empty" / "capsules").mkdir(parents=True)
    run(capsys)
    assert record.exists()
    assert os.listdir(home / "companion") == ["work"]


def test_a_journal_beside_waiting_lines_stays(home, capsys):
    run_folder = home / "companion" / "run"
    stopped_in_the_middle(run_folder / "journal.db")
    stopped_in_the_middle(run_folder / "old" / "journal.db")
    for folder in ("launch-1", "pre-send-pending"):
        (run_folder / folder).mkdir()
        (run_folder / folder / "line.json").write_text("{}")
    run(capsys)
    assert not (run_folder / "launch-1").exists()
    assert (run_folder / "pre-send-pending" / "line.json").exists()
    assert count(run_folder / "journal.db") == count(run_folder / "old" / "journal.db") == 3


def test_a_deleted_database_leaves_no_files(home, capsys):
    stopped_in_the_middle(home / "monitor.db")
    stopped_in_the_middle(home / "companion" / "recall.db")
    (home / "telemetry.db-wal").write_bytes(b"left by an earlier uninstall")
    (home / "spend_guard.db-journal").write_bytes(b"x")
    (home / "spend_guard.db").write_bytes(b"x")
    copies = [home / "companion" / "recall.db.bak", home / "monitor.db.bak-2026"]
    for copy in copies:
        copy.write_bytes(b"a copy that somebody made")
    receipt = run(capsys)
    deleted = {path.name for path in outcomes(receipt, "Delete ")}
    assert deleted == {"monitor.db", "telemetry.db-wal", "spend_guard.db", "recall.db"}
    assert sorted(outcomes(receipt, "Keep ").items()) == [
        (copies[0], ("skip", "it is a copy of recall.db")),
        (copies[1], ("skip", "it is a copy of monitor.db")),
    ]
    assert sorted(os.listdir(home)) == ["companion", "monitor.db.bak-2026"]
    assert os.listdir(home / "companion") == ["recall.db.bak"]


def test_the_sidecars_stay_when_the_database_cannot_be_deleted(home, capsys, monkeypatch):
    stopped_in_the_middle(home / "monitor.db")
    real = Path.unlink

    def unlink(path, *args, **kwargs):
        if path.name == "monitor.db":
            raise PermissionError(13, "in use")
        real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    receipt = run(capsys, code=1)
    assert outcomes(receipt, "Delete ")[home / "monitor.db"][0] == "fail"
    assert count(home / "monitor.db") == 3


def test_other_databases_stay_and_the_reason_is_shown(home, capsys):
    names = ["mine.db", "mine.db-wal", "companion/mine.sqlite3", "companion/other.DB"]
    for name in names:
        (home / name).write_bytes(b"mine")
    planned = outcomes(run(capsys, dry_run=True), "Keep ")
    assert planned == outcomes(run(capsys), "Keep ")
    assert planned == {
        home / name: ("skip", "TokenPak did not make this database") for name in names
    }
    assert (home / "mine.db").read_bytes() == b"mine"


@pytest.mark.parametrize(
    "name", ["cache", "companion", "companion/run", "companion/titles", "monitor.db", "pro"]
)
def test_a_link_stays_with_what_it_points_at(home, capsys, tmp_path, name):
    shutil.rmtree(home / "companion") if name == "companion" else None
    link(home / name, tmp_path / "elsewhere")
    (tmp_path / "elsewhere" / "pre-send-pending").mkdir()
    (tmp_path / "elsewhere" / "pre-send-pending" / "line.json").write_text("{}")
    kept = outcomes(run(capsys), "Keep ")
    assert kept == {home / name: ("skip", "it is a link, which uninstall does not follow")}
    assert storage.is_link(home / name)
    assert (home / name / "mine.txt").read_text() == "mine"


def test_a_link_inside_a_folder_is_not_followed(home, capsys, tmp_path):
    (home / "cache").mkdir()
    link(home / "cache" / "big", tmp_path / "elsewhere")
    run(capsys)
    assert not (home / "cache").exists()
    assert (tmp_path / "elsewhere" / "mine.txt").read_text() == "mine"


def test_a_link_that_appears_after_the_plan_stays(home, tmp_path):
    link(home / "cache", tmp_path / "elsewhere")
    assert uninstall._remove_path(home / "cache")[0] == uninstall._OUTCOME_FAIL
    assert (home / "cache" / "mine.txt").exists()


def test_the_copies_of_the_configuration_go_too(home, capsys):
    gone = ["config.yaml", "config.yaml.bak", "config.yaml.bak2", "config.json.migrated"]
    gone += ["config.json.migrated12", ".config.yaml.lock"]
    stay = ["config.yaml.backup-of-mine", "config.yaml.bak.txt", "my-config.yaml.bak"]
    for name in gone + stay:
        (home / name).write_text("a: 1")
    run(capsys)
    assert sorted(os.listdir(home)) == sorted(["companion", *stay])


def test_lines_that_wait_for_the_journal_stay(home, capsys):
    waiting = home / "companion" / "run" / "pre-send-pending"
    waiting.mkdir(parents=True)
    (waiting / "line.json").write_text("{}")
    (home / "companion" / "run" / "launch-1").mkdir()
    receipt = run(capsys)
    assert str(waiting) in receipt["retained"]
    assert os.listdir(home / "companion" / "run") == ["pre-send-pending"]
    assert (waiting / "line.json").exists()

    # A line that comes after the plan was made.
    outcome, detail = uninstall._remove_path(home / "companion" / "run")
    assert (outcome, "wait in it" in detail) == ("skip", True)
    (waiting / "line.json").unlink()
    run(capsys)
    assert not (home / "companion" / "run").exists()


def test_a_folder_that_cannot_be_read_stays(home, capsys, monkeypatch):
    real = Path.iterdir

    def iterdir(path):
        if path.name == "companion":
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    kept = outcomes(run(capsys), "Keep ")
    assert kept == {home / "companion": ("skip", "it cannot be read: Permission denied")}


class _Answer(BaseHTTPRequestHandler):
    health: dict = {}
    #: Seconds before each byte of the answer.
    delay = 0.0

    def do_GET(self):
        body = json.dumps(self.health).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(OSError):  # The other side does not wait for ever.
            for byte in body if self.delay else ():
                time.sleep(self.delay)
                self.wfile.write(bytes([byte]))
            if not self.delay:
                self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def program(monkeypatch):
    """A program on the port of the proxy, that no PID file names."""
    with LoopbackHTTPServer(("127.0.0.1", 0), _Answer) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setenv("TOKENPAK_PORT", str(server.server_port))
        yield server.server_port
        server.shutdown()


@pytest.mark.parametrize("record", [None, "", "not a number"])
def test_a_proxy_without_a_record_stops_the_delete(home, capsys, monkeypatch, program, record):
    monkeypatch.setattr(_Answer, "health", {"status": "ok", "version": "1.0.0", "pid": 4321})
    # No HTTP proxy of the environment is asked for an address of this computer.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    (home / "monitor.db").write_bytes(b"rows")
    if record is not None:
        (home / "proxy.pid").write_text(record)
    receipt = run(capsys, code=1)
    (check,) = (line for line in receipt["operations"] if line["phase"] == "check")
    assert check["outcome"] == "fail"
    assert f"PID 4321) still runs on port {program}" in check["detail"]
    assert outcomes(receipt, "Delete ")[home / "monitor.db"][0] == "skip"
    assert (home / "monitor.db").read_bytes() == b"rows"


def test_a_proxy_that_names_no_pid_stops_the_delete(home, capsys, monkeypatch, program):
    """As versions before 1.16.0 answered."""
    health = {"status": "ok", "version": "1.0.0", "compression_ratio_avg": 0.0}
    monkeypatch.setattr(_Answer, "health", health)
    (home / "monitor.db").write_bytes(b"rows")
    receipt = run(capsys, code=1)
    (check,) = (line for line in receipt["operations"] if line["phase"] == "check")
    assert check["detail"].startswith(f"a TokenPak proxy still runs on port {program}, ")
    assert (home / "monitor.db").exists()


def test_a_program_without_a_whole_answer_stops_the_delete(home, capsys, monkeypatch, program):
    """A byte now and then never reaches the time limit of a socket."""
    monkeypatch.setattr(_Answer, "health", {"version": "x" * 200})
    monkeypatch.setattr(_Answer, "delay", 0.05)
    monkeypatch.setattr(uninstall, "_HEALTH_TIMEOUT_S", 0.4)
    (home / "monitor.db").write_bytes(b"rows")
    start = time.monotonic()
    receipt = run(capsys, code=1)
    assert time.monotonic() - start < 5
    (check,) = (line for line in receipt["operations"] if line["phase"] == "check")
    assert f"a program on port {program} does not answer" in check["detail"]
    assert (home / "monitor.db").exists()
    assert lifecycle.probe_health(program, timeout=0.2) == (False, {})


@pytest.mark.parametrize(
    "health", [{"status": "ok"}, {"status": "ok", "version": "2.3.1"}, ["version"], "version", None]
)
def test_another_program_on_the_port_stops_nothing(home, capsys, monkeypatch, program, health):
    monkeypatch.setattr(_Answer, "health", health)
    (home / "monitor.db").write_bytes(b"rows")
    run(capsys)
    assert not (home / "monitor.db").exists()


def test_a_chosen_home_leaves_the_usual_proxy_alone(home, tmp_path, monkeypatch):
    legacy = tmp_path / ".tokenpak"
    legacy.mkdir()
    (legacy / "proxy.pid").write_text("77")
    asked = []
    monkeypatch.setattr(
        lifecycle, "stop_proxy", lambda pid, _record: asked.append(pid) or "stopped"
    )
    assert uninstall._stop_proxy()[0] == "noop"
    assert asked == []
    # Without a chosen home, each record counts: the first one does not end the search.
    monkeypatch.delenv("TOKENPAK_HOME")
    (tmp_path / ".tpk" / "proxy.pid").write_text("not a number")
    assert uninstall._stop_proxy()[0] == "done"
    assert asked == [77]


def install_gemini():
    from tokenpak.companion.gemini import hooks, mcp_config

    for client in ("gemini", "antigravity"):
        mcp_config.register_mcp(client)
        hooks.install_hooks(client)


def uninstall_gemini(capsys, mode="soft"):
    """Run the real command. Return its exit code, the Gemini step and the errors."""
    args = argparse.Namespace(soft=mode == "soft", hard=mode == "hard", yes=True, json=True)
    capsys.readouterr()
    code = _cli_core.cmd_uninstall(args)
    output = capsys.readouterr()
    receipt = json.loads(output.out)
    (line,) = (line for line in receipt["operations"] if "Gemini" in line["op"])
    return code, line["outcome"], line["detail"], output.err


@pytest.mark.parametrize("mode", ["soft", "hard"])
def test_the_command_removes_the_gemini_companion(home, capsys, tmp_path, mode):
    install_gemini()
    before = [path for path in tmp_path.rglob("*.json") if "tokenpak" in path.read_text()]
    assert before
    assert uninstall_gemini(capsys, mode)[:2] == (0, "done")
    assert [path for path in before if path.exists() and "tokenpak" in path.read_text()] == []
    assert uninstall_gemini(capsys, mode) == (0, "noop", "Gemini companion not present", "")


@pytest.mark.parametrize("name", ["settings.json", "config/mcp_config.json", "config/hooks.json"])
def test_a_gemini_file_that_cannot_be_read_is_an_error(home, capsys, tmp_path, name):
    """Gemini CLI accepts comments in its settings, the removal does not."""
    install_gemini()
    file = tmp_path / ".gemini" / name
    text = "// my own note\n" + file.read_text(encoding="utf-8")
    file.write_text(text, encoding="utf-8")
    code, outcome, _, errors = uninstall_gemini(capsys)
    assert (code, outcome, str(file) in errors) == (1, "fail", True)
    assert file.read_text(encoding="utf-8") == text
    # Without an entry of TokenPak, the same file is no problem.
    file.write_text("// my own note\n{}", encoding="utf-8")
    assert uninstall_gemini(capsys)[0] == 0


@pytest.mark.parametrize("name", ["settings.json", "config/mcp_config.json", "config/hooks.json"])
def test_a_gemini_file_with_two_equal_keys_stays_as_it_is(home, capsys, tmp_path, name):
    """The program that writes the file again would keep only the last one."""
    install_gemini()
    file = tmp_path / ".gemini" / name
    text = file.read_text(encoding="utf-8").replace("{", '{"mine": 1, "mine": 2, ', 1)
    file.write_text(text, encoding="utf-8")
    code, outcome, _, errors = uninstall_gemini(capsys)
    assert (code, outcome, str(file) in errors) == (1, "fail", True)
    assert file.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("mode", ["soft", "hard"])
def test_the_receipt_names_a_settings_copy_that_stays(home, capsys, tmp_path, mode):
    """A stopped removal left a copy, and the user changed the settings after it."""
    install_gemini()
    file = tmp_path / ".gemini" / "settings.json"
    copy = file.with_name(".settings.json.abcd1234")
    copy.write_bytes(file.read_bytes())
    file.write_text(json.dumps({**json.loads(file.read_text()), "theme": "dark"}))
    code, outcome, detail, errors = uninstall_gemini(capsys, mode)
    assert (code, outcome, errors) == (0, "done", "")
    assert f"left {copy}" in detail
    assert copy.exists()
    # Without --json the report of the companion is on the screen.
    install_gemini()
    options = {"soft": mode == "soft", "hard": mode == "hard", "yes": True, "json": False}
    assert _cli_core.cmd_uninstall(argparse.Namespace(**options)) == 0
    assert f"left {copy}" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["settings.json", "GEMINI.md", "config/hooks.json"])
@pytest.mark.parametrize("text", ["", "mine", "tokenpak"])
def test_each_later_run_names_a_copy_without_a_companion(home, capsys, tmp_path, name, text):
    install_gemini()
    file = tmp_path / ".gemini" / name
    copy = file.with_name(f".{file.name}.abcd1234")
    copy.write_text(text, encoding="utf-8")
    for run in range(3):
        code, outcome, detail, errors = uninstall_gemini(capsys)
        assert (code, outcome, errors) == (0, "noop" if run else "done", "")
        assert detail.count(f"left {copy}: ") == 1
        assert ("Gemini companion not present" in detail) == bool(run)
    options = {"soft": True, "hard": False, "yes": True, "json": False}
    assert _cli_core.cmd_uninstall(argparse.Namespace(**options)) == 0
    assert f"left {copy}: " in capsys.readouterr().out
    assert copy.read_text(encoding="utf-8") == text


def test_a_user_without_the_gemini_companion_gets_no_files(home, capsys, tmp_path):
    folder = tmp_path / ".gemini"
    folder.mkdir()
    (folder / "settings.json").write_text('{"theme": "dark"} // mine')
    (folder / "GEMINI.md").write_text("My rules", encoding="utf-16")
    assert uninstall_gemini(capsys) == (0, "noop", "Gemini companion not present", "")
    assert sorted(os.listdir(folder)) == ["GEMINI.md", "settings.json"]


@pytest.mark.parametrize("result", [1, OSError("denied")])
def test_a_companion_that_stays_is_an_error(home, capsys, result):
    def remove():
        if isinstance(result, Exception):
            raise result
        return result

    other = uninstall.Companion("Other", lambda: True, remove)
    receipt = run(capsys, code=1, teardowns=[other])
    (line,) = (line for line in receipt["operations"] if "Other" in line["op"])
    assert line["outcome"] == "fail"


@pytest.mark.parametrize(
    ("name", "database"),
    [
        ("a.db", "a.db"),
        ("a.db-wal", "a.db"),
        ("A.DB-wal", "A.DB"),
        ("a.db.nonempty", "a.db"),
        ("a.b.sqlite3-shm", "a.b.sqlite3"),
        ("a.db.bak.db", "a.db"),
        ("a.dbx", None),
        ("a.json", None),
        (".db", None),
        ("db", None),
    ],
)
def test_the_database_of_a_file(name, database):
    assert storage.database_of(name) == database

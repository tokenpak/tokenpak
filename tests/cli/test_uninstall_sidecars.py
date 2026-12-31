# SPDX-License-Identifier: Apache-2.0
"""``uninstall --hard`` keeps the records of the user complete, and deletes only its own files."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from tests._loopback_server import LoopbackHTTPServer
from tokenpak import _cli_core, _paths
from tokenpak.cli.commands import uninstall
from tokenpak.core.runtime import _storage_safety as storage
from tokenpak.core.runtime import lifecycle


@pytest.fixture
def unused_port():
    """A port of this test on which no program listens, whatever else runs on this computer."""
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        yield reserved.getsockname()[1]


@pytest.fixture
def home(tmp_path, monkeypatch, unused_port):
    """An empty TokenPak home of a user without any client."""
    monkeypatch.setattr(Path, "home", classmethod(lambda _: tmp_path))
    for name in [name for name in os.environ if name.startswith("TOKENPAK_")]:
        monkeypatch.delenv(name)  # Another test file sets some for the whole run.
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tpk"))
    monkeypatch.setenv("TOKENPAK_PORT", str(unused_port))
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
        Path(line["op"].removeprefix(word).removeprefix("our files in ")): (
            line["outcome"],
            line["detail"],
        )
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


PROOF = "prf_0a1b2c3d"
COPY = "backups/home-migrate-20261230T100000Z"


def put(home, *names, text="x"):
    """Write a file for each name under *home*. Return their paths."""
    files = [home / name for name in names]
    for file in files:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(RECORD) if file.name == "req_1.json" else text)
    return files


def left(home):
    return sorted(p.relative_to(home).as_posix() for p in home.rglob("*") if p.is_file())


OWN = [
    "credentials.toml",
    "credentials.toml.tmp",
    "credentials.toml.legacy",
    "proxy-startup.log",
    f"prove/logs/{PROOF}_arm_1.log",
    f"prove/logs/{PROOF}_arm_a.log",
    f"test/logs/{PROOF}_2.log",
    "logs/proxy-2026-12-30.log",
    "logs/proxy-2026-12-29.log.2026-12-30",
    "logs/errors-2026-12-30.jsonl",
    "logs/archive/errors-2026-11-30.jsonl.gz",
    "recovery/upstream/req_1.json",
    f"{COPY}/config.yaml",
    f"{COPY}/credentials.toml.legacy",
    f"{COPY}/requests.jsonl",
    f"{COPY}/spend_guard.db",
    f"{COPY}/spend_guard.db-wal",
    f"{COPY}-ab12_x9z/companion/settings.json.legacy",
    f"{COPY}-ab12_x9z/pro/usage.sqlite3",
]
OTHERS = [
    f"{COPY}/cache/mine.txt",
    f"{COPY}/companion/mine.md",
    f"{COPY}/compression_events.jsonl",
    f"{COPY}/mine.db",
    f"{COPY}/mine.jsonl",
    f"{COPY}/notes.txt",
    f"{COPY}/skills/mine/lines.jsonl",
    f"{COPY}/spend_guard.db.legacy",
    "backups/home-migrate-mine/notes.txt",
    "backups/mine.txt",
    "compression_events.jsonl",
    "logs/archive/errors-2026-11.jsonl.gz",
    "logs/archive/errors.jsonl.gz",
    "logs/errors-2026-13-30.jsonl",
    "logs/errors.jsonl",
    "logs/mine.log",
    "logs/proxy-2026-12-30.log.1",
    "logs/proxy-2026-12-32.log",
    "logs/proxy.log",
    "notes.txt",
    f"prove/logs/copy-of-{PROOF}_arm_1.log",
    f"prove/logs/{PROOF}_1.log",
    f"prove/logs/{PROOF}_arm_0.log",
    "prove/scenarios/mine.md",
    "recovery/mine.json",
    "recovery/upstream/a name.json",
    "recovery/upstream/mine.json",
    "recovery/upstream/tmpab12_x9z",
    f"test/logs/{PROOF}_arm_1.log",
]
RECORD = {
    "request_id": "req_1",
    "recovery_status": "failed",
    "supports_hidden_replay": False,
    "continue_requires_visible_turn": True,
    "created_at": 1.5,
    "body_sha256": "a" * 64,
    "body_bytes": 5,
}


def test_keys_prompts_logs_and_copies_go(home, capsys):
    put(home, *OWN)
    planned = run(capsys, dry_run=True)
    assert left(home) == sorted(OWN)
    receipt = run(capsys)
    assert left(home) == []
    assert os.listdir(home) == ["companion"]
    assert list(outcomes(planned, "Delete ")) == list(outcomes(receipt, "Delete "))
    deleted = [path.relative_to(home).as_posix() for path in outcomes(receipt, "Delete ")]
    assert deleted[:3] == OWN[:3]
    assert sorted(deleted[3:]) == [
        "backups",
        "logs",
        "prove",
        "proxy-startup.log",
        "recovery",
        "test",
    ]
    assert outcomes(receipt, "Keep ") == {}


def test_the_plan_says_that_only_our_files_go(home, capsys):
    put(home, *OWN, "cache/a")
    planned = {line["op"] for line in run(capsys, dry_run=True)["operations"]}
    for name in ("backups", "logs", "prove", "recovery", "test"):
        assert f"Delete our files in {home / name}" in planned
    assert f"Delete {home / 'cache'}" in planned


def test_each_other_file_stays_and_is_named(home, capsys):
    put(home, *OWN, *OTHERS)
    receipt = run(capsys)
    assert left(home) == sorted(OTHERS)
    folders = ("prove/scenarios", "backups/home-migrate-mine", f"{COPY}/skills")
    expected = {home / name for name in OTHERS if not name.startswith(folders)}
    expected |= {home / name for name in folders}
    kept = outcomes(receipt, "Keep ")
    assert set(kept) == expected
    databases = {home / COPY / "mine.db", home / COPY / "spend_guard.db.legacy"}
    assert all("delete it yourself" in kept[path][1] for path in expected - databases)
    # The text shows the same paths, before and after.
    for options in ({"dry_run": True}, {"yes": True}):
        uninstall.run_uninstall(hard=True, **options)
        shown = capsys.readouterr().out
        assert [path for path in expected if f"Keep {path}\n" not in shown] == []


FOLDERS = ("cache", "cards", "dispatch", "paks", "pro", "templates")
SHARED = ("backups", COPY, "companion", "logs", "prove", "recovery/upstream")


@pytest.mark.parametrize("name", [*FOLDERS, *SHARED])
def test_a_file_with_the_name_of_a_folder_stays_and_is_named(home, capsys, name):
    (home / "companion").rmdir()
    put(home, name)
    assert set(outcomes(run(capsys), "Keep ")) == {home / name}
    assert left(home) == [name]


def test_a_file_with_the_name_of_the_run_folder_is_named(home, capsys):
    """Linux and macOS cannot look for a running proxy then, so nothing is deleted."""
    put(home, "run", "config.yaml")
    assert set(outcomes(run(capsys, dry_run=True), "Keep ")) == {home / "run"}
    uninstall.run_uninstall(hard=True, yes=True)
    assert (home / "run").read_text() == "x"


def _folder_of_the_user(path, _outside):
    put(path, "mine.txt")


def _empty_folder(path, _outside):
    path.mkdir(parents=True)


def _link_to_a_file(path, outside):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.symlink_to(put(outside, "mine.txt")[0])
    except OSError:
        pytest.skip("this user may make no links")


def _link_to_a_folder(path, outside):
    path.parent.mkdir(parents=True, exist_ok=True)
    link(path, outside)


#: Each file that ``--hard`` deletes by its name, with a database that is gone but for its WAL.
OWN_NAMES = [
    *(name for name in OWN if name.partition("/")[0] != "backups"),
    *(name for name in uninstall._HARD_PURGE_NAMES if name not in (*FOLDERS, *OWN)),
    *(name for name in uninstall._owned_databases() if name not in uninstall._HARD_PURGE_NAMES),
    ".config.yaml.lock",
    "companion/recall.db",
    "config.json.migrated",
    "config.yaml.bak2",
    "monitor.db-wal",
]


@pytest.mark.parametrize(
    "make", [_folder_of_the_user, _empty_folder, _link_to_a_file, _link_to_a_folder]
)
def test_only_a_regular_file_counts_for_an_own_name(home, capsys, tmp_path, make):
    """A folder or a link that has the name of our file stays, and is named."""
    outside = tmp_path / "elsewhere"
    names = [*OWN_NAMES, "estimate_pairs.db-shm"]
    for name in names:
        make(home / name, outside)
    kept = outcomes(run(capsys), "Keep ")
    assert {home / name for name in names} <= set(kept)
    assert [name for name in names if not os.path.lexists(home / name)] == []
    if make is _folder_of_the_user:
        assert [name for name in names if not (home / name / "mine.txt").exists()] == []
    if outside.exists():
        assert (outside / "mine.txt").exists()


def test_each_own_name_goes_as_a_regular_file(home, capsys):
    put(home, *OWN_NAMES, "vault.db")
    receipt = run(capsys)
    assert left(home) == ["vault.db"]
    assert set(outcomes(receipt, "Keep ")) == {home / "vault.db"}


@pytest.mark.parametrize("make", [_folder_of_the_user, _link_to_a_folder])
def test_a_file_that_changes_after_the_plan_stays(home, tmp_path, make):
    make(home / "monitor.db", tmp_path / "elsewhere")
    assert uninstall._remove_file(home / "monitor.db")[0] == uninstall._OUTCOME_FAIL
    assert (home / "monitor.db" / "mine.txt").exists()


@pytest.mark.parametrize("make", [_folder_of_the_user, _link_to_a_folder])
def test_only_regular_files_go_with_a_database(home, capsys, tmp_path, make):
    put(home, "monitor.db", "monitor.db-shm")
    make(home / "monitor.db-wal", tmp_path / "elsewhere")
    assert set(outcomes(run(capsys), "Keep ")) == {home / "monitor.db-wal"}
    assert not (home / "monitor.db").exists()
    assert not (home / "monitor.db-shm").exists()
    assert (home / "monitor.db-wal" / "mine.txt").exists()


def test_a_file_of_a_database_that_stays_stays_too(home, capsys, tmp_path):
    link(home / "monitor.db", tmp_path / "elsewhere")
    put(home, "monitor.db-wal")
    kept = outcomes(run(capsys), "Keep ")
    assert set(kept) == {home / "monitor.db", home / "monitor.db-wal"}
    assert kept[home / "monitor.db-wal"] == ("skip", "monitor.db stays")


def test_what_stays_in_the_run_folder_is_named(home, capsys):
    put(home, "run/proxy.lock", text="")
    put(home, "run/mine.txt")
    kept = outcomes(run(capsys), "Keep ")
    assert kept == {
        home / "run" / "mine.txt": ("skip", uninstall._NOT_DELETED),
        home / "run" / "proxy.lock": ("skip", uninstall._LOCK),
    }
    assert left(home) == ["run/mine.txt", "run/proxy.lock"]


def kinds_of_names():
    """Each name of a home with the endings that a user, SQLite or a migration can add."""
    endings = ("", ".legacy", ".bak", "-wal", ".jsonl", ".db", ".db.legacy")
    inner = ("a", "journal.db", "b/mine.sqlite3")
    folders = _paths._known_subdirs() | _paths._MIGRATION_STATE_DIRS
    files = _paths.product_state_names() | {"mine", "mine.sqlite3"}
    for name in sorted(files - folders):
        yield from (name + ending for ending in endings)
    for name in sorted(folders - {"companion"}):
        yield from (f"{name}/{one}{ending}" for one in inner for ending in endings)
    companion = ("mine", "recall.db", "mine.sqlite3", "a/mine", "b/journal.db", "capsules/a")
    for name in (*companion, "codex/sessions/a/mine"):
        yield from (f"companion/{name}{ending}" for ending in endings)


def written_by_a_migration(name):
    """A migration keeps older files of these kinds. SQLite can add two to a database."""
    main = name.removesuffix("-wal").removesuffix("-shm")
    kind = main.endswith((".legacy", ".jsonl", ".db", ".sqlite", ".sqlite3"))
    top = main.split("/")[0].removesuffix(".legacy")
    return top in _paths.product_state_names() and (kind or main == "config.yaml")


def test_an_archive_and_the_home_have_the_same_rules(home, capsys):
    """One function decides for both.

    Two kinds stay in an archive only: a name that no migration writes, and a Codex home.
    """
    names = sorted(set(kinds_of_names()) - {"proxy.pid"})
    put(home, *names)
    run(capsys)
    stayed = set(left(home))
    shutil.rmtree(home)
    put(home, *(f"{COPY}/{name}" for name in names))
    receipt = run(capsys)
    stayed_in_copy = {name.removeprefix(f"{COPY}/") for name in left(home)}
    expected = {
        name
        for name in names
        if name in stayed or not written_by_a_migration(name) or name.startswith("companion/codex/")
    }
    assert sorted(stayed_in_copy ^ expected) == []
    # Both answers occur, and each file that stays is named by itself or by its folder.
    assert not {"companion/recall.db", "config.yaml", "paks/a.jsonl"} & stayed_in_copy
    assert {"companion/mine.sqlite3", "companion/b/journal.db", "mine.db"} <= stayed_in_copy
    named = {*outcomes(receipt, "Keep "), *map(Path, receipt["retained"])}
    for name in stayed_in_copy:
        path = home / COPY / name
        assert named & {path, *path.parents}, name


def test_the_archive_of_a_real_migration_goes(home, capsys, tmp_path):
    """The names come from the code of the migration, not from this test."""
    from tokenpak.cli.commands import home_migrate

    old = tmp_path / ".tokenpak"
    for row, folder in enumerate((old, home)):
        (folder / "companion").mkdir(parents=True, exist_ok=True)
        for name in ("mine.sqlite3", "recall.db"):
            with closing(sqlite3.connect(folder / "companion" / name)) as connection:
                connection.execute("CREATE TABLE entries (id INTEGER)")
                connection.execute("INSERT INTO entries VALUES (?)", (row,))
                connection.commit()
    for folder, text in ((old, "old"), (home, "new")):
        put(folder, "credentials.toml", "routes.toml", "cache/a.txt", text=text)
        put(folder, "credentials.toml.legacy", "cache/a.txt.legacy", text=f"{text} side")
        put(folder, "requests.jsonl", text=json.dumps({"a": text}) + "\n")
        put(folder, "config.yaml", text=f"{text}: 1\n")
    home_migrate.build(old, home, apply=True)
    [archive] = (home / "backups").iterdir()
    assert left(archive) == [
        "cache/a.txt.legacy",
        "companion/mine.sqlite3",
        "companion/recall.db",
        "config.yaml",
        "credentials.toml.legacy",
        "requests.jsonl",
    ]
    put(archive, "notes.txt")
    run(capsys)
    assert left(archive) == ["companion/mine.sqlite3", "notes.txt"]
    assert count(archive / "companion" / "mine.sqlite3") == 1


def test_the_question_names_each_path(home, capsys, monkeypatch):
    put(home, "credentials.toml", "notes.txt", "companion/journal.db")
    monkeypatch.setattr("builtins.input", lambda _: "n")
    monkeypatch.setattr("tokenpak._interactive._has_terminal", lambda: True)
    assert uninstall.run_uninstall(hard=True) == 2
    shown = capsys.readouterr().out
    for name in ("credentials.toml", "notes.txt", "companion/journal.db"):
        assert str(home / name) in shown
    assert left(home) == ["companion/journal.db", "credentials.toml", "notes.txt"]


def test_a_stop_in_the_middle_leaves_no_keys(home, monkeypatch):
    put(home, *OWN, "config.yaml", "cache/a")
    real = Path.unlink

    def unlink(path, *args, **kwargs):
        if home in path.parents and path.name != "credentials.toml":
            raise KeyboardInterrupt
        real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(KeyboardInterrupt):
        uninstall.run_uninstall(hard=True, yes=True)
    assert not (home / "credentials.toml").exists()
    assert (home / "config.yaml").exists()


def test_client_settings_come_before_the_state(home, capsys, monkeypatch):
    """A client whose settings could not be restored still needs the files of TokenPak."""
    put(home, *OWN)
    seen = []

    def unroute():
        seen.append(left(home))
        return uninstall._OUTCOME_FAIL, "the settings cannot be written"

    monkeypatch.setattr(uninstall, "_unroute_settings", unroute)
    receipt = run(capsys, code=1)
    assert seen == [sorted(OWN)]
    assert left(home) == sorted(OWN)
    assert {outcome for outcome, _ in outcomes(receipt, "Delete ").values()} == {"skip"}


def test_a_copy_of_a_migration_stays_while_a_client_needs_a_recovery(home):
    copy = home / "backups"
    state = {"has_preserved": True, "protected_targets": set()}
    assert uninstall._protected_harness_path(copy, home, state)
    assert not uninstall._protected_harness_path(home / "credentials.toml", home, state)


def test_a_file_that_a_program_holds_keeps_no_other_file(home, capsys, monkeypatch):
    names = [f"prove/logs/{PROOF}_arm_{number}.log" for number in (1, 2, 3)]
    put(home, *names, "credentials.toml")
    real = Path.unlink

    def unlink(path, *args, **kwargs):
        if path.name.endswith("_arm_1.log"):
            raise PermissionError(13, "in use")
        real(path, *args, **kwargs)

    if sys.platform == "win32":
        holder = open(home / names[0])  # Windows refuses to delete an open file.
    else:
        monkeypatch.setattr(Path, "unlink", unlink)
        holder = contextlib.nullcontext()
    with holder:
        receipt = run(capsys, code=1)
    outcome, detail = outcomes(receipt, "Delete ")[home / "prove"]
    assert (outcome, str(home / names[0]) in detail) == ("fail", True)
    assert left(home) == [names[0]]


@pytest.mark.parametrize("place", ["prove", "prove/logs", "backups", COPY])
def test_a_linked_folder_of_own_files_stays(home, capsys, tmp_path, place):
    inside = {"prove": "logs/", "backups": f"{Path(COPY).name}/"}.get(place, "")
    [file] = put(tmp_path / "elsewhere", f"{inside}{PROOF}_arm_1.log")
    (home / place).parent.mkdir(exist_ok=True)
    link(home / place, tmp_path / "elsewhere")
    kept = outcomes(run(capsys), "Keep ")
    assert kept == {home / place: ("skip", "it is a link, which uninstall does not follow")}
    assert file.exists()


def test_a_linked_file_among_own_files_stays(home, capsys, tmp_path):
    [target] = put(tmp_path, "elsewhere.log")
    put(home, "logs/proxy-2026-12-30.log")
    try:
        (home / "logs" / "proxy-2026-12-31.log").symlink_to(target)
    except OSError:
        pytest.skip("this user may make no links")
    assert set(outcomes(run(capsys), "Keep ")) == {home / "logs" / "proxy-2026-12-31.log"}
    assert target.read_text() == "x"
    assert storage.is_link(home / "logs" / "proxy-2026-12-31.log")


def test_the_records_in_a_copy_of_a_migration_stay(home, capsys):
    names = ("budget.db", "companion/capsules/a.md", "companion/journal.db")
    records = [f"{COPY}/{name}" for name in names]
    put(home, *records, f"{COPY}/config.yaml", f"{COPY}/companion/recall.db")
    receipt = run(capsys)
    assert left(home) == records
    kept = [home / records[0], (home / records[1]).parent, home / records[2]]
    assert set(map(str, kept)) == set(receipt["retained"])


def test_a_codex_home_in_a_copy_of_a_migration_stays_and_is_named(home, capsys):
    settings = f"{COPY}/companion/codex/sessions/a/config.toml.legacy"
    put(home, settings, f"{COPY}/config.yaml", f"{COPY}/companion/recall.db")
    receipt = run(capsys)
    assert left(home) == [settings]
    codex = home / COPY / "companion" / "codex"
    assert outcomes(receipt, "Keep ") == {codex: ("skip", uninstall._CODEX_COPY)}


def test_a_second_name_of_the_home_is_no_other_home(home, capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("TOKENPAK_HOME")
    put(home, "config.yaml", "companion/budget.db")
    link(tmp_path / ".tokenpak", home)
    assert set(outcomes(run(capsys), "Keep ")) == {home / "mine.txt"}


def test_data_outside_the_home_stays_and_is_named(home, capsys, tmp_path, monkeypatch):
    """The other default home, and what a setting puts elsewhere."""
    monkeypatch.delenv("TOKENPAK_HOME")
    put(home, "config.yaml")
    old = tmp_path / ".tokenpak"
    put(old, "credentials.toml", "monitor.db", text="old")
    companion = tmp_path / "companion-elsewhere"
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(companion))
    put(companion, "titles/a", "journal.db")
    vault = tmp_path / "vault" / ".tokenpak"
    put(vault, "index.json")
    kept = outcomes(run(capsys), "Keep ")
    assert {path: detail for path, (_, detail) in kept.items()} == {
        old: uninstall._OTHER_HOME,
        companion: uninstall._OUTSIDE,
        vault: uninstall._OUTSIDE,
    }
    assert left(old) == ["credentials.toml", "monitor.db"]
    assert left(companion) == ["journal.db", "titles/a"]
    assert left(vault) == ["index.json"]


def policy():
    """Each store of the policy that has a place, by its ID."""
    from tokenpak.security import retention_policy

    stores = retention_policy.build_retention_redaction_policy()["stores"]
    return {store["store_id"]: store for store in stores if store["in_active_home"] is not None}


#: A file that TokenPak writes in a folder of which only its own files go.
OWN_FILE = {
    "upstream_recovery": "req_1.json",
    "proxy_logs": "proxy-2026-12-30.log",
    "prove_logs": f"{PROOF}_arm_1.log",
    "test_logs": f"{PROOF}_2.log",
}
#: Stores of which one part goes and another one stays.
IN_PARTS = {"companion_state", "task_files", "settings_and_counters"}


def test_the_policy_says_what_uninstall_does(home, capsys):
    """Each sentence on ``--hard`` for a store at its usual place, against a real run."""
    stores = {name: s for name, s in policy().items() if name not in IN_PARTS}
    assert stores.pop("vault_index")["in_active_home"] is False
    files = {}
    for name, store in stores.items():
        place = Path(store["location"])
        assert store["in_active_home"] and home in place.parents, name
        is_folder = not place.suffix
        [files[name]] = put(place, OWN_FILE.get(name, "a")) if is_folder else put(home, place)
    receipt = run(capsys)
    named = {*outcomes(receipt, "Keep "), *map(Path, receipt["retained"])}
    stays = {name for name, file in files.items() if file.exists()}
    assert stays == {"session_capsules", "agent_handoffs", "diagnostic_reports"}
    for name, store in stores.items():
        text = store["removal"]
        assert text.endswith("`tokenpak uninstall --hard` keeps it and names it.") == (
            name in stays
        ), name
        assert "`tokenpak uninstall --hard` deletes " in text or name in stays, name
        assert name not in stays or named & {files[name], *files[name].parents}, name


#: Settings with the name of a place that holds nothing of TokenPak.
NO_STORE = {
    "TOKENPAK_ANTIGRAVITY_CONFIG_DIR": "the settings of the client",
    "TOKENPAK_GEMINI_CONFIG_DIR": "the settings of the client",
    "TOKENPAK_COMPANION_SESSION_DIR": "TokenPak gives a client the folder of its launch",
    "TOKENPAK_SESSION_DIR": "TokenPak gives a client the folder of its launch",
    "TOKENPAK_HANDOFF_TRUST_FILE": "TokenPak only reads this file",
    "TOKENPAK_VECTOR_INDEX_PATH": "TokenPak only reads this file",
    "TOKENPAK_GUARD_AUDIT_DB_PATH": "a name in the code, not a setting",
    "TOKENPAK_CACHE_REGISTRY": "on or off",
    "TOKENPAK_PREFIX_REGISTRY": "on or off",
}


def path_settings():
    """The settings of the code whose names say that they give a file or a folder."""
    root, endings = Path(_paths.__file__).parent, "DB|DIR|PATH|FILE|STORE|INDEX|LOG|CONFIG|REGISTRY"
    found = {"TOKENPAK_DB"}
    for file in root.rglob("*.py"):
        if "tests" not in file.relative_to(root).parts:
            text = file.read_text(encoding="utf-8")
            found.update(re.findall(rf"\bTOKENPAK(?:_[A-Z]+)*_(?:{endings})\b", text))
    return sorted(found)


def assert_named_as_outside(place, capsys):
    """The policy says that *place* is outside, and uninstall keeps it and names it."""
    stores = [
        store
        for store in policy().values()
        if Path(store["location"]) == place or place in Path(store["location"]).parents
    ]
    assert stores
    for store in stores:
        assert store["in_active_home"] is False
        assert "outside the TokenPak home, so delete it yourself" in store["removal"]
        assert "deletes" not in store["removal"]
    file = Path(stores[0]["location"])
    if not file.exists():
        put(file.parent, file.name) if file.suffix else put(file, "a")
    before = left(place.parent)
    kept = outcomes(run(capsys), "Keep ")
    assert left(place.parent) == before
    assert [detail for path, (_, detail) in kept.items() if path in (file, *file.parents)] == [
        uninstall._OUTSIDE
    ]


@pytest.mark.parametrize("setting", [name for name in path_settings() if name not in NO_STORE])
def test_a_store_that_a_setting_moved_stays_and_the_policy_says_so(
    home, capsys, tmp_path, monkeypatch, setting
):
    """If this test fails for a new setting, give its file an entry in the policy."""
    is_folder = setting.endswith("_DIR")
    place = tmp_path / "elsewhere" / ("folder" if is_folder else "file.db")
    monkeypatch.setenv(setting, str(place))
    if setting in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB"):
        # The proxy uses the one of the home if the setting names no usage database.
        put(place.parent, place.name, text="")
        with closing(sqlite3.connect(place)) as connection:
            connection.execute("CREATE TABLE requests (timestamp TEXT)")
            connection.commit()
    assert_named_as_outside(place, capsys)


@pytest.mark.parametrize(
    "lines",
    [
        "reroute:\n  handoff_dir: '{}'\n",
        "vault:\n  index_path: '{}'\n",
        "spend_guard:\n  audit_db_path: '{}'\n",
    ],
)
def test_a_store_that_the_configuration_moved_stays_too(home, capsys, tmp_path, lines):
    place = tmp_path / "elsewhere" / ("file.db" if "db" in lines else "folder")
    (home / "config.yaml").write_text(lines.format(place))
    assert_named_as_outside(place, capsys)


def test_a_store_that_a_setting_put_into_the_home(home, capsys, monkeypatch):
    """Nobody knows without a look what happens to it, so the policy names the command."""
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_DB", str(home / "mine" / "ledger.db"))
    assert "--hard --dry-run` shows if it goes" in policy()["execution_ledger"]["removal"]


def test_a_database_of_a_project_stays_and_is_named(home, capsys, tmp_path, monkeypatch):
    project = tmp_path / "project"
    [file] = put(project, ".tokenpak/routing_ledger.db")
    monkeypatch.chdir(project)
    assert "outside the TokenPak home" in policy()["routing_ledger"]["removal"]
    assert outcomes(run(capsys), "Keep ")[file][1] == uninstall._OUTSIDE
    assert file.exists()


def test_a_store_behind_a_link_is_outside(home, capsys, tmp_path):
    (home / "companion").rmdir()
    link(home / "companion", tmp_path / "real")
    put(tmp_path / "real", "titles/a")
    assert "outside the TokenPak home" in policy()["session_titles"]["removal"]
    kept = outcomes(run(capsys), "Keep ")
    assert set(kept) == {home / "companion"}
    assert left(tmp_path / "real") == ["mine.txt", "titles/a"]

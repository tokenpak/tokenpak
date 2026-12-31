# SPDX-License-Identifier: Apache-2.0
"""``tokenpak cleanup``: which folders go, and that nothing changes without a yes."""

from __future__ import annotations

import errno
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.cli._cleanup_home import database, folder, handoff, ledger, picture
from tokenpak import _interactive
from tokenpak.cli.commands import cleanup
from tokenpak.companion.statusline import terminal
from tokenpak.core.runtime import _cleanup_plan, _launch_lease, lifecycle
from tokenpak.orchestration import handoff as module
from tokenpak.status.binding import create_launch_dir

NAMES = [f"launch-{n:08d}" for n in range(9)]


@pytest.fixture
def home(tmp_path, monkeypatch):
    place = tmp_path / "home"
    place.mkdir()
    for name in ("TOKENPAK_DB", "TOKENPAK_COMPANION_SESSION_DIR", "TOKENPAK_COMPANION_JOURNAL_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setenv("TOKENPAK_HOME", str(place))
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    return place


@pytest.fixture
def programs(monkeypatch):
    """The command lines of the running programs."""
    seen = ["some program"]
    monkeypatch.setattr(_cleanup_plan, "running_programs", lambda: seen[0])
    return seen


def run(capsys, *, apply=False, yes=False, older_than=None, expect=0) -> dict:
    code = cleanup.run_cleanup(apply=apply, yes=yes, older_than=older_than, output_json=True)
    out = capsys.readouterr().out
    assert code == expect
    return json.loads(out)


def states(receipt: dict) -> dict[str, str]:
    return {Path(item["path"]).name: item["state"] for item in receipt["targets"]}


def lease(**changes: object) -> dict[str, object]:
    """The lease of this process, with changes."""
    pid = os.getpid()
    made = {
        "version": 1,
        "pid": pid,
        "start": _launch_lease._start(pid),
        "boot": _launch_lease._boot(),
        "computer": _launch_lease._computer(),
    }
    return {**made, **changes}


def ended_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", ""])
    process.wait()
    return process.pid


# -- launch folders ----------------------------------------------------------


@pytest.mark.parametrize(
    ("days", "held", "state"),
    [
        (0, lambda: lease(), "busy"),
        (99, lambda: lease(), "busy"),
        (0, lambda: lease(start="1"), "reclaimable"),  # The number went to a new process.
        (0, lambda: lease(start=None), "busy"),
        (0, lambda: lease(pid=ended_pid()), "reclaimable"),
        (89, lambda: lease(pid=ended_pid(), computer="another"), "unverifiable"),
        (91, lambda: lease(computer="another"), "reclaimable"),
        (13, lambda: lease(pid=ended_pid(), boot="earlier"), "retained"),
        (15, lambda: lease(boot="earlier"), "reclaimable"),
        (13, lambda: None, "retained"),
        (15, lambda: None, "reclaimable"),
        (-99, lambda: None, "retained"),  # Its clock was wrong.
    ],
)
def test_which_folder_goes(home, programs, capsys, days, held, state):
    place = folder(home, NAMES[0], days=days, lease=held())
    receipt = run(capsys)
    assert states(receipt) == {NAMES[0]: state}
    assert receipt["reclaimable_bytes"] == (
        receipt["targets"][0]["bytes"] if state == "reclaimable" else 0
    )
    receipt = run(capsys, apply=True, yes=True)
    assert place.exists() == (state != "reclaimable")
    assert bool(receipt["freed_bytes"]) == (state == "reclaimable")


@pytest.mark.parametrize(
    "text",
    ["", "{", "[]", "null", "7", "{}", '{"pid": 1}', "[" * 5000, "\x00", "x" * 9000]
    + [json.dumps(lease(pid=pid)) for pid in (None, True, 0, -1, 2**31, 1.5, "7", [])],
)
def test_a_damaged_lease_counts_as_none(home, programs, capsys, text):
    folder(home, NAMES[0], days=13, lease=text)
    folder(home, NAMES[1], days=15, lease=text)
    assert states(run(capsys)) == {NAMES[0]: "retained", NAMES[1]: "reclaimable"}


def test_one_new_file_keeps_an_old_folder(home, programs, capsys):
    place = folder(home, NAMES[0], days=99)
    deep = place / "plugin" / "deep"
    deep.mkdir()
    (deep / "file").write_text("new")
    old = time.time() - 99 * 86_400
    for path in (deep, place / "plugin", place):
        os.utime(path, (old, old))
    assert states(run(capsys, apply=True, yes=True)) == {NAMES[0]: "retained"}


@pytest.mark.parametrize("held", [None, "ended"])
def test_a_program_that_names_the_folder_keeps_it(home, capsys, held):
    """Without a stand-in: the list of programs of this computer."""
    ended = held and lease(pid=ended_pid())
    for name in NAMES[:2]:
        folder(home, name, days=99, lease=ended)
    place = home / "companion" / "run" / NAMES[0]
    client = subprocess.Popen(
        [sys.executable, "-c", "input()", "--settings", str(place / "settings.json")],
        stdin=subprocess.PIPE,
    )
    try:
        receipt = run(capsys, apply=True, yes=True)
    finally:
        client.communicate()
    assert states(receipt) == {NAMES[0]: "busy", NAMES[1]: "reclaimable"}
    assert place.exists() and not place.with_name(NAMES[1]).exists()


@pytest.mark.skipif(os.name != "nt", reason="other systems show the environment")
def test_a_client_that_outlives_its_launcher_keeps_the_folder(home, capsys):
    """Antigravity does not always have the folder in its command line."""
    place = folder(home, NAMES[0])
    code = (
        "import subprocess, sys; from pathlib import Path; "
        "from tokenpak.core.runtime import _launch_lease; "
        "_launch_lease.hold(Path(sys.argv[1])); "
        "subprocess.Popen([sys.executable, '-c', 'input()'])"
    )
    launcher = subprocess.Popen([sys.executable, "-c", code, str(place)], stdin=subprocess.PIPE)
    try:
        launcher.wait()
        receipt = run(capsys, apply=True, yes=True)
        assert receipt["targets"][0]["reason"] == "its client still runs"
        assert place.exists()
    finally:
        launcher.communicate()
    for _ in range(50):
        if run(capsys)["targets"][0]["state"] == "reclaimable":
            return
        time.sleep(0.1)
    raise AssertionError("the folder of an ended client stays")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_program_with_the_folder_in_its_environment_keeps_it(home, capsys):
    place = folder(home, "session-abcd_123", days=99)
    client = subprocess.Popen(
        [sys.executable, "-c", "input()"],
        stdin=subprocess.PIPE,
        env={**os.environ, "TOKENPAK_COMPANION_SESSION_DIR": str(place)},
    )
    try:
        assert states(run(capsys)) == {place.name: "busy"}
    finally:
        client.communicate()


def test_nothing_goes_when_the_programs_are_not_visible(home, programs, capsys):
    programs[0] = None
    place = folder(home, NAMES[0], days=99)
    assert states(run(capsys, apply=True, yes=True)) == {NAMES[0]: "unverifiable"}
    assert place.exists()


def test_the_folder_of_this_session_stays(home, programs, capsys, monkeypatch):
    place = folder(home, NAMES[0], days=99)
    monkeypatch.setenv("TOKENPAK_COMPANION_SESSION_DIR", str(place))
    assert states(run(capsys, apply=True, yes=True)) == {NAMES[0]: "busy"}


def test_a_client_that_comes_back_before_the_delete_keeps_its_folder(
    home, programs, capsys, monkeypatch
):
    places = [folder(home, name, days=99) for name in NAMES[:2]]
    remove = _cleanup_plan.remove_folder

    def start_first(target, seen):
        programs[0] = NAMES[1]
        remove(target, seen)

    monkeypatch.setattr(_cleanup_plan, "remove_folder", start_first)
    receipt = run(capsys, apply=True, yes=True)
    assert [place.exists() for place in places] == [False, True]
    assert receipt["targets"][1]["outcome"] == "skipped"


def test_other_files_are_no_target(home, programs, capsys):
    place = home / "companion" / "run"
    names = ["launch-notes", "launch-ABCDEFGH", "launch-123456789", "my-launch-12345678", "pak"]
    for name in names:
        folder(home, name, days=99)
    files = ["pre-send.json", "pre-send-1.lock", "deferred-writes.log", "dropped-writes.log"]
    for name in [*files, "current-session", "launch-12345678", "session-12345678"]:
        (place / name).write_text("x")
        os.utime(place / name, (1, 1))
    (home / "cache" / "tmp").mkdir(parents=True)
    (home / "cache" / "tmp" / "old").write_text("x")
    before = picture(home)
    assert run(capsys, apply=True, yes=True)["targets"] == []
    assert picture(home) == before


@pytest.mark.parametrize("where", ["run", "companion"])
def test_a_linked_place_is_not_followed(home, programs, capsys, tmp_path, where):
    folder(tmp_path / "other", NAMES[0], days=99)
    real = tmp_path / "other" / "companion"
    if where == "run":
        (home / "companion").mkdir()
        link(home / "companion" / "run", real / "run")
    else:
        link(home / "companion", real)
    assert states(run(capsys, apply=True, yes=True)) == {where: "unverifiable"}
    assert (real / "run" / NAMES[0] / "settings.json").exists()


def test_links_inside_go_and_their_targets_stay(home, programs, capsys, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "mine").write_text("x")
    place = folder(home, NAMES[0], days=0, lease=lease(pid=ended_pid()))
    link(place / "linked", other)
    link(place.with_name(NAMES[1]), other)
    assert states(run(capsys, apply=True, yes=True)) == {
        NAMES[0]: "reclaimable",
        NAMES[1]: "unverifiable",
    }
    assert not place.exists() and (other / "mine").read_text() == "x"


def link(path: Path, target: Path) -> None:
    """A link to a folder; on Windows a junction, which needs no special right."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(path))
    else:
        path.symlink_to(target, target_is_directory=True)


def test_a_failed_delete_is_told_and_the_rest_goes_on(home, programs, capsys, monkeypatch):
    for name in NAMES[:3]:
        folder(home, name, days=99)
    delete = _cleanup_plan.delete

    def refuse(path):
        calls.append(path)
        if len(calls) == 2:
            raise PermissionError(13, "Permission denied")
        return delete(path)

    calls: list[Path] = []
    monkeypatch.setattr(_cleanup_plan, "delete", refuse)
    receipt = run(capsys, apply=True, yes=True, expect=1)
    assert [item["outcome"] for item in receipt["targets"]] == ["done", "failed", "done"]
    assert receipt["targets"][1]["reason"] == "Permission denied"
    assert receipt["targets"][1]["path"] == str(calls[1])
    # A later cleanup finds what is left.
    assert run(capsys, apply=True, yes=True)["targets"][0]["path"] == str(calls[1])
    assert not calls[1].exists()


def test_the_rest_of_a_folder_goes_at_the_next_cleanup(home, programs, capsys, monkeypatch):
    """Without its lease it would stay for 14 days, because the delete changed it."""
    folder(home, NAMES[0], lease=lease(pid=ended_pid()))
    delete = _cleanup_plan.delete

    def stop_in_the_middle(path):
        (path / ".lease.json").unlink()
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(_cleanup_plan, "delete", stop_in_the_middle)
    run(capsys, apply=True, yes=True, expect=1)
    monkeypatch.setattr(_cleanup_plan, "delete", delete)
    assert run(capsys, apply=True, yes=True)["targets"][0]["outcome"] == "done"


@pytest.mark.skipif(os.name != "nt", reason="other systems delete an open file")
def test_a_folder_with_an_open_file_stays_complete(home, programs, capsys):
    place = folder(home, NAMES[0], days=99)
    before = picture(home)
    with (place / "settings.json").open():
        assert run(capsys, apply=True, yes=True, expect=1)["freed_bytes"] == 0
    assert picture(home) == before


def test_two_cleanups_at_once_count_a_folder_once(home, programs, capsys, monkeypatch):
    place = folder(home, NAMES[0], days=99)
    look = _cleanup_plan._look_at_folder

    def then_another_one_deletes_it(path, seen):
        target = look(path, seen)
        if looks.append(path) or len(looks) == 2:
            shutil.rmtree(place)
        return target

    looks: list[Path] = []
    monkeypatch.setattr(_cleanup_plan, "_look_at_folder", then_another_one_deletes_it)
    receipt = run(capsys, apply=True, yes=True)
    assert (receipt["targets"][0]["outcome"], receipt["freed_bytes"]) == ("skipped", 0)


def test_ctrl_c_shows_what_is_done(home, programs, capsys, monkeypatch):
    places = [folder(home, name, days=99) for name in NAMES[:3]]
    remove = _cleanup_plan.remove_folder

    def stop_during_the_first(target, seen):
        signal.raise_signal(signal.SIGINT)
        remove(target, seen)

    monkeypatch.setattr(_cleanup_plan, "remove_folder", stop_during_the_first)
    handler = signal.getsignal(signal.SIGINT)
    receipt = run(capsys, apply=True, yes=True, expect=130)
    assert signal.getsignal(signal.SIGINT) is handler
    assert [item["outcome"] for item in receipt["targets"]] == ["done", "", ""]
    assert [place.exists() for place in places] == [False, True, True]
    assert receipt["freed_bytes"] == receipt["targets"][0]["bytes"] > 0


# -- leases ------------------------------------------------------------------


def test_the_launchers_make_a_lease(tmp_path):
    place = create_launch_dir(tmp_path / "run")
    assert _launch_lease.use(place)[0] == _launch_lease.RUNNING
    assert json.loads((place / ".lease.json").read_text()) == lease()


def test_the_lease_ends_with_the_process(tmp_path):
    code = (
        "import sys; from pathlib import Path; "
        "from tokenpak.status.binding import create_launch_dir; "
        "print(create_launch_dir(Path(sys.argv[1])), flush=True); input()"
    )
    client = subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    place = Path(client.stdout.readline().strip())
    assert _launch_lease.use(place)[0] == _launch_lease.RUNNING
    client.communicate("\n")
    assert _launch_lease.use(place)[0] == _launch_lease.ENDED


def test_a_client_that_outlives_its_launch_holds_the_folder(tmp_path, monkeypatch):
    place = create_launch_dir(tmp_path)
    note = place / ".lease.json"
    ended = {**lease(), "pid": 2**31 - 1}
    note.write_text(json.dumps(ended))
    assert _launch_lease.use(place) == (_launch_lease.ENDED, 2**31 - 1)
    _launch_lease.add_client(place, os.getpid())
    assert _launch_lease.use(place) == (_launch_lease.RUNNING, os.getpid())
    named = json.loads(note.read_text())
    assert ended.items() <= named.items()  # An older TokenPak reads the same as before.
    assert [path.name for path in place.iterdir()] == [".lease.json"]

    # The system gave the number to another process, or it does not say when that one started.
    note.write_text(json.dumps({**named, "client_start": "another"}))
    assert _launch_lease.use(place)[0] == _launch_lease.ENDED
    note.write_text(json.dumps(named))
    monkeypatch.setattr(_launch_lease, "_start", lambda _pid: None)
    assert _launch_lease.use(place)[0] == _launch_lease.ENDED
    note.write_text(json.dumps(ended))
    _launch_lease.add_client(place, os.getpid())
    assert json.loads(note.read_text()) == ended


@pytest.mark.parametrize("opens", [True, False])
def test_the_folder_of_a_tmux_session_goes_at_its_end(tmp_path, monkeypatch, opens):
    """It has a lease now, so it is not empty."""

    def run_tmux(command, **kwargs):
        assert (_only(tmp_path) / ".lease.json").exists()
        if not opens:
            raise subprocess.CalledProcessError(1, command)

    def attach(command):
        (_only(tmp_path) / "exit-code").write_text("7")

    monkeypatch.setattr(terminal.shutil, "which", lambda name: name)
    monkeypatch.setattr(terminal.subprocess, "run", run_tmux)
    monkeypatch.setattr(terminal.subprocess, "call", attach)
    assert terminal.launch([], tmp_path) == (7 if opens else 1)
    assert list(tmp_path.iterdir()) == []


def _only(folder: Path) -> Path:
    (found,) = folder.iterdir()
    return found


@pytest.mark.skipif(os.name == "nt", reason="Windows has no exec that keeps the process")
def test_the_lease_holds_after_an_exec(tmp_path):
    """``tokenpak claude`` becomes Claude Code."""
    code = (
        "import os, sys; from pathlib import Path; "
        "from tokenpak.status.binding import create_launch_dir; "
        "print(create_launch_dir(Path(sys.argv[1])), flush=True); os.execvp('cat', ['cat'])"
    )
    client = subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    place = Path(client.stdout.readline().strip())
    client.stdin.write("now\n")
    client.stdin.flush()
    assert client.stdout.readline() == "now\n"  # ``cat`` runs.
    assert _launch_lease.use(place)[0] == _launch_lease.RUNNING
    client.communicate()
    assert _launch_lease.use(place)[0] == _launch_lease.ENDED


def test_a_lease_that_cannot_be_written_stops_no_launch(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: 1 / 0)
    place = create_launch_dir(tmp_path)
    assert place.is_dir() and _launch_lease.use(place)[0] == _launch_lease.UNKNOWN


@pytest.mark.skipif(os.name == "nt", reason="ps")
def test_the_time_of_ps_does_not_depend_on_the_shell(monkeypatch):
    monkeypatch.setattr(Path, "read_bytes", lambda path: b"")  # as without /proc
    first = _launch_lease._start(os.getpid())
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    assert first and _launch_lease._start(os.getpid()) == first


# -- handoffs ----------------------------------------------------------------


def test_a_full_disk_leaves_the_handoff_and_is_told(home, programs, capsys, monkeypatch):
    place = handoff(home, "old", "pending", hours=-1)
    before = place.read_text()

    def full(descriptor):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    item = run(capsys, apply=True, yes=True, expect=1)["targets"][0]
    assert item["outcome"] == "failed" and item["reason"] == "1 handoff could not be changed"
    assert place.read_text() == before and len(list(place.parent.iterdir())) == 1


def test_a_link_without_a_target_does_not_stop_the_handoffs(home, programs, capsys, tmp_path):
    place = handoff(home, "old", "pending", hours=-1)
    (tmp_path / "gone").mkdir()
    link(place.with_name("link.json"), tmp_path / "gone")
    (tmp_path / "gone").rmdir()
    assert run(capsys)["targets"][0]["count"] == 1
    assert run(capsys, apply=True, yes=True)["targets"][0]["outcome"] == "done"
    assert json.loads(place.read_text())["status"] == "expired"


def test_handoffs_are_marked_and_not_deleted(home, programs, capsys):
    old = [
        handoff(home, f"old{n}", status, hours=-1)
        for n, status in enumerate(("pending", "received"))
    ]
    kept = [
        handoff(home, "new", "pending", hours=1),
        handoff(home, "used", "applied", hours=-1),
        handoff(home, "past", "expired", hours=-1),
    ]
    for name, text in (("no.json", "{"), ("list.json", "[]"), ("notes.md", "x")):
        kept.append(home / "handoffs" / name)
        kept[-1].write_text(text)
    time_as_text = handoff(home, "text", "pending", hours=-1)
    time_as_text.write_text(
        time_as_text.read_text().replace('"expires_at": ', '"expires_at": "x", "y": ')
    )
    kept.append(time_as_text)
    before = [path.read_bytes() for path in kept]
    assert run(capsys)["targets"][0]["count"] == 2
    receipt = run(capsys, apply=True, yes=True)
    assert receipt["targets"][0]["count"] == 2 and receipt["targets"][0]["outcome"] == "done"
    assert [json.loads(path.read_text())["status"] for path in old] == ["expired", "expired"]
    assert [path.read_bytes() for path in kept] == before
    assert states(run(capsys)) == {"handoffs": "retained"}


def test_a_handoff_that_ends_during_the_work_is_no_failure(home, programs, capsys, monkeypatch):
    for name in ("one", "two", "three"):
        handoff(home, name, "pending", hours=-1)
    write = module._write

    def slow(path, item):
        if path.name == "three.json":
            raise OSError(errno.ENOSPC, "No space left on device")
        write(path, item)
        handoff(home, f"after-{path.stem}", "pending", hours=-1)

    monkeypatch.setattr(module, "_write", slow)
    item = run(capsys, apply=True, yes=True, expect=1)["targets"][0]
    assert (item["outcome"], item["reason"]) == ("failed", "1 handoff could not be changed")


@pytest.mark.parametrize("value", [None, 5])
def test_a_damaged_handoff_does_not_stop_the_others(home, programs, capsys, value):
    for name in ("a", "b", "c"):
        place = handoff(home, name, "pending", hours=-1)
        if name == "b":
            place.write_text(json.dumps({**json.loads(place.read_text()), "relevant_files": value}))
    folder(home, NAMES[0], days=99)
    items = run(capsys, apply=True, yes=True, expect=1)["targets"]
    assert [item["outcome"] for item in items] == ["done", "failed"]
    assert (items[1]["count"], items[1]["reason"]) == (2, "1 handoff could not be changed")
    assert module.HandoffManager(home / "handoffs").expire_stale() == 0


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such rights")
def test_a_handoff_keeps_its_link_and_its_rights(home):
    place = handoff(home, "one", "pending", hours=1)
    target = place.rename(home / "elsewhere.json")
    place.symlink_to(target)
    for mode in (0o600, 0o664):
        target.chmod(mode)
        module.HandoffManager(place.parent).receive_handoff("one")
        assert place.is_symlink() and target.stat().st_mode & 0o777 == mode
    assert json.loads(target.read_text())["status"] == "received"


# -- the command -------------------------------------------------------------


def fill(home: Path) -> Path:
    place = folder(home, NAMES[0], days=99)
    folder(home, NAMES[1], days=1, lease=lease(computer="another"))
    handoff(home, "old", "pending", hours=-1)
    ledger(home / "monitor.db", ["2001-01-01T00:00:00", "2999-01-01"], free=3_000_000)
    database(home / "companion" / "journal.db", free=3_000_000)
    database(home / "spend_guard.db", free=3_000_000)
    return place


@pytest.mark.timeout(120)  # Many real processes: more than 30 seconds on a busy computer.
def test_a_look_changes_nothing(tmp_path):
    """The real command, in text and in JSON."""
    home = tmp_path / "home"
    fill(home)
    (home / ".seen_intro").write_text("")
    env = {**os.environ, "TOKENPAK_HOME": str(home), "TOKENPAK_PORT": "1", "PYTHONUTF8": "1"}
    env.pop("TOKENPAK_DB", None)
    before = picture(home)
    for options in ([], ["--json"], ["--older-than", "30d"], ["--yes"]):
        result = subprocess.run(
            [sys.executable, "-m", "tokenpak", "cleanup", *options],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            stdin=subprocess.DEVNULL,
        )
        assert result.returncode == 0, result.stderr
        assert picture(home) == before
        if "--json" in options:
            assert json.loads(result.stdout)["applied"] is False
        else:
            assert "a look only, nothing changes" in result.stdout
            assert "1 can go" in result.stdout and "1 stays: made on" in result.stdout
            assert "monitor.db: about 2.9 MB can be freed" in result.stdout
            assert ("--apply --older-than 30d" in result.stdout) == ("30d" in options)
            assert ("1 request from before" in result.stdout) == ("30d" in options)


@pytest.mark.parametrize("output_json", [False, True])
def test_apply_needs_a_yes(home, programs, capsys, monkeypatch, output_json):
    fill(home)
    before = picture(home)
    monkeypatch.setattr(_interactive, "_interactive_menu_allowed", lambda: output_json)
    code = cleanup.run_cleanup(apply=True, yes=False, older_than=None, output_json=output_json)
    captured = capsys.readouterr()
    assert code == 2 and picture(home) == before
    assert "--apply needs --yes here" in captured.err and captured.out == ""


@pytest.mark.parametrize(
    ("answer", "done"), [("y\n", True), ("YES\n", True), ("\n", False), ("", False), ("n\n", False)]
)
def test_the_question(home, programs, capsys, monkeypatch, answer, done):
    place = fill(home)
    before = picture(home)
    monkeypatch.setattr(_interactive, "_interactive_menu_allowed", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
    code = cleanup.run_cleanup(apply=True, yes=False, older_than="30d", output_json=False)
    out = capsys.readouterr().out
    assert (
        "Delete 1 launch folder, mark 1 handoff as expired, delete 1 request from before" in out
        and ", with the notes about them, for good, " in out
        and "make monitor.db smaller, make journal.db smaller, make spend_guard.db smaller? [y/N]"
        in out
    )
    assert code == int(not done) and place.exists() != done
    assert ("Freed: " in out) == done
    assert (picture(home) == before) != done


def test_without_a_target_there_is_no_question(home, programs, capsys):
    folder(home, NAMES[0])
    assert run(capsys, apply=True)["targets"][0]["state"] == "retained"
    assert cleanup.run_cleanup(apply=False, yes=False, older_than=None, output_json=False) == 0
    assert "There is nothing to do now." in capsys.readouterr().out


@pytest.mark.parametrize(
    "days", ["", "30", "0d", "-1d", "d", "1.5d", "30 d", "4w", "٣d", "1234567d"]
)
def test_a_wrong_number_of_days(home, capsys, days):
    fill(home)
    before = picture(home)
    code = cleanup.run_cleanup(apply=True, yes=True, older_than=days, output_json=False)
    assert code == 2 and "--older-than needs a number of days" in capsys.readouterr().err
    assert picture(home) == before


def test_an_empty_or_missing_home(home, capsys):
    assert run(capsys, apply=True)["targets"] == []
    home.rmdir()
    assert run(capsys, apply=True)["targets"] == []
    assert not home.exists()

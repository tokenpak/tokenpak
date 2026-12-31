# SPDX-License-Identifier: Apache-2.0
"""Native Windows has no private Codex homes: one clear line, and no file changes.

These tests run on every system. On Linux and macOS they only pretend to be Windows.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tokenpak.companion.codex import _private_homes, doctor, launcher, skills_installer, uninstall
from tokenpak.companion.codex import session_home as sh

PRIVATE = ("workspace", "isolated")


@pytest.fixture
def user(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A user with Codex files, an earlier TokenPak folder and skills of TokenPak."""
    home = tmp_path / "user"
    codex, tokenpak = home / ".codex", home / ".tpk"
    codex.mkdir(parents=True)
    tokenpak.mkdir(mode=0o700)
    (codex / "config.toml").write_text('model = "mine"\n', encoding="utf-8")
    (codex / "auth.json").write_text('{"test": true}\n', encoding="utf-8")
    (codex / "auth.json").chmod(0o600)
    (tokenpak / "keep.txt").write_text("mine", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("TOKENPAK_HOME", str(tokenpak))
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(home / "journal"))
    for name in ("CODEX_HOME", "TMUX", "TOKENPAK_STATUS_SURFACE", sh.ENV_SESSION_MODE):
        monkeypatch.delenv(name, raising=False)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    skills_installer.install_skills(home / ".agents" / "skills")
    return home


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_private_homes, "_WINDOWS", True)
    monkeypatch.setattr(sh, "_WINDOWS", True)


@pytest.fixture
def no_program(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*args: object, **_kwargs: object) -> None:
        raise AssertionError(f"no program may start: {args}")

    monkeypatch.setattr(launcher, "_run_codex_process", never)
    monkeypatch.setattr(subprocess, "Popen", never)


def _files(root: Path) -> dict[str, tuple[int, int, bytes]]:
    """Each file and folder below *root* with its size, its time and its bytes."""
    found = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        data = path.read_bytes() if path.is_file() else b""
        found[str(path.relative_to(root))] = (info.st_size, info.st_mtime_ns, data)
    return found


@pytest.mark.parametrize("mode", PRIVATE)
@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--install-only"],
        ["exec", "hi"],
        ["--status-surface=tmux"],
        ["--status-surface=on"],
        ["--receipt-only", "exec", "hi"],
    ],
    ids=" ".join,
)
def test_a_launch_is_refused_in_one_line_and_changes_nothing(
    user, windows, no_program, monkeypatch, tmp_path, capsys, mode, args
):
    from tokenpak.companion.statusline import launch as display

    monkeypatch.setenv(sh.ENV_SESSION_MODE, mode)
    monkeypatch.setattr(display, "interactive", lambda *_: "exec" not in args)
    before = _files(tmp_path)

    code = launcher.main(args, receipt_out=str(tmp_path / "receipt.json"), run_id="run_windows")

    out, err = capsys.readouterr()
    assert code == 2 and out == ""
    assert err == (
        f"tokenpak: Codex was not started. TOKENPAK_CODEX_SESSION_MODE={mode} does not work on "
        "Windows. Remove TOKENPAK_CODEX_SESSION_MODE to use the default mode, which can run "
        "several Codex sessions at once.\n"
    )
    assert _files(tmp_path) == before


@pytest.mark.parametrize("mode", PRIVATE)
def test_a_refused_launch_does_not_make_the_tokenpak_folder(
    user, windows, no_program, monkeypatch, tmp_path, mode
):
    missing = tmp_path / "missing"
    monkeypatch.setenv("TOKENPAK_HOME", str(missing))
    monkeypatch.setenv(sh.ENV_SESSION_MODE, mode)
    assert launcher.main(["--install-only"]) == 2
    paths = sh.select_paths(mode, tokenpak_home=missing)
    with pytest.raises(RuntimeError, match="does not work on Windows"):
        sh.SessionLease.acquire(paths)
    with pytest.raises(RuntimeError, match="does not work on Windows"):
        sh.provision(paths)
    assert not missing.exists()


def test_an_unknown_mode_keeps_its_own_message(user, windows, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(sh.ENV_SESSION_MODE, "Workspace")
    before = _files(tmp_path)
    assert launcher.main(["--install-only"]) == 2
    assert "expected shared|workspace|isolated" in capsys.readouterr().err
    assert _files(tmp_path) == before


@pytest.mark.parametrize("mode", [None, "shared"])
def test_the_default_mode_starts_without_an_unsafe_line(user, windows, monkeypatch, capsys, mode):
    if mode:
        monkeypatch.setenv(sh.ENV_SESSION_MODE, mode)
    config = (user / ".codex" / "config.toml").read_bytes()
    assert launcher.main(["--install-only"]) == 0
    err = capsys.readouterr().err
    assert "session mode: shared" in err
    assert "unsafe" not in err and "retention" not in err and "Windows" not in err
    assert (user / ".codex" / "config.toml").read_bytes() == config


def _doctor_rows() -> dict[str, tuple[object, str]]:
    token = doctor._ACTIVE_RETENTION_REPORT.set(None)
    try:
        return {
            "homes": doctor._check_orphaned_codex_homes(),
            "disk": doctor._check_codex_home_disk_usage(),
        }
    finally:
        doctor._ACTIVE_RETENTION_REPORT.reset(token)


@pytest.mark.parametrize("folder", ["missing", "empty"])
def test_the_doctor_has_no_false_alarm_in_the_default_mode(user, windows, folder):
    if folder == "empty":
        sh.sessions_root().mkdir(parents=True)
    rows = _doctor_rows()
    assert [ok for ok, _ in rows.values()] == [True, True]
    assert not any("unsafe" in detail for _, detail in rows.values())


def test_a_home_from_another_system_is_reported_and_never_removed(
    user, windows, monkeypatch, tmp_path, capsys
):
    """For example from WSL. Nothing here can prove that no Codex uses it."""
    for number in range(sh.RETENTION_MAX_HOMES + 2):
        old = sh.sessions_root() / f"old-{number}"
        old.mkdir(parents=True)
        (old / "state_5.sqlite").write_bytes(b"history")
        os.utime(old, (1, 1))
    before = _files(tmp_path)
    assert [ok for ok, _ in _doctor_rows().values()] == [doctor._WARN, doctor._WARN]
    result = sh.cleanup_isolated_homes(remove_all_orphans=True)
    assert result.removed == result.planned == ()
    assert _files(tmp_path) == before

    assert launcher.main(["--install-only"]) == 0
    assert "unsafe" not in capsys.readouterr().err
    after = _files(tmp_path)
    assert {name: after[name] for name in before if "old-" in name} == {
        name: value for name, value in before.items() if "old-" in name
    }


@pytest.mark.parametrize("mode", PRIVATE)
def test_the_doctor_says_that_the_mode_does_not_work(
    user, windows, no_program, monkeypatch, tmp_path, capsys, mode
):
    monkeypatch.setenv(sh.ENV_SESSION_MODE, mode)
    before = _files(tmp_path)
    assert doctor.run() == 2
    out, err = capsys.readouterr()
    assert out == "" and err.count("\n") == 1
    assert f"{sh.ENV_SESSION_MODE}={mode} does not work on Windows" in err
    assert _files(tmp_path) == before


def test_an_uninstall_does_not_ask_for_a_home_that_cannot_exist(
    user, windows, no_program, monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv(sh.ENV_SESSION_MODE, "isolated")
    before = _files(tmp_path)
    assert uninstall.run() == 2
    assert "does not work on Windows" in capsys.readouterr().err
    assert _files(tmp_path) == before


@pytest.mark.parametrize("peer", [False, True], ids=["alone", "beside a private home"])
def test_an_uninstall_in_the_default_mode_judges_no_mode_bits(
    user, windows, monkeypatch, capsys, peer
):
    """Windows shows 0777 for each folder. Skills that a private home uses still stay."""
    folder = sh.sessions_root() if peer else sh.codex_root()
    (folder / "wsl" if peer else folder).mkdir(parents=True)
    for part in (user / ".tpk", *(user / ".tpk").rglob("*")):
        if part.is_dir():
            part.chmod(0o777)
    monkeypatch.setattr(uninstall, "_remove_mcp_status", lambda codex_home=None: "removed")
    skills = user / ".agents" / "skills"
    own = skills / "own"
    own.mkdir()
    (own / "SKILL.md").write_text("# mine\n", encoding="utf-8")
    names = skills_installer.list_installed_skills(skills)

    assert names and uninstall.run() == 0

    assert "unsafe" not in capsys.readouterr().out
    assert skills_installer.list_installed_skills(skills) == (names if peer else [])
    assert (own / "SKILL.md").read_text(encoding="utf-8") == "# mine\n"


@pytest.mark.parametrize("mode", sh.VALID_MODES)
def test_other_systems_refuse_no_mode(monkeypatch, mode):
    monkeypatch.setattr(_private_homes, "_WINDOWS", False)
    monkeypatch.setenv(sh.ENV_SESSION_MODE, mode)
    assert _private_homes.refusal() is None
    assert _private_homes.refusal(mode) is None
    _private_homes.require(mode)

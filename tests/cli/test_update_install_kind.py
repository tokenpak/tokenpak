# SPDX-License-Identifier: Apache-2.0
"""``update`` and ``uninstall`` use the program that installed TokenPak, or say why not."""

from __future__ import annotations

import argparse
import contextlib
import importlib.metadata
import json
import os
import subprocess
import sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak import _cli_core
from tokenpak._python_spawn import python_module_command
from tokenpak.cli.commands import uninstall
from tokenpak.core import _update_check
from tokenpak.core.runtime import _installation, update_pending

MARK = "tokenpak-installed-version="
PIP = tuple(python_module_command("pip"))


class Computer:
    """A computer with these packages, where every program that starts is recorded."""

    def __init__(self, monkeypatch, prefix):
        self.monkeypatch, self.prefix = monkeypatch, prefix
        self.packages = {"tokenpak": ("1.36.1", [])}
        self.started: list[list[str]] = []
        self.options: dict = {}
        self.answer = SimpleNamespace(returncode=0, stdout="", stderr="")
        self.direct_url = None
        #: What a new process finds after the command of the package manager.
        self.found = SimpleNamespace(returncode=0, stdout="1.37.0\n", stderr="")
        prefix.mkdir(parents=True)
        monkeypatch.setattr(sys, "prefix", str(prefix))
        monkeypatch.setattr(sys, "orig_argv", [sys.executable, "-m", "tokenpak", "update"])
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(importlib.metadata, "distribution", self._distribution)
        for name in ("UV_TOOL_DIR", "PIPX_HOME", "XDG_DATA_HOME"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr("shutil.which", lambda name, *_a, **_k: name)
        monkeypatch.setattr(_installation.importlib.util, "find_spec", lambda _name: object())
        monkeypatch.setattr(subprocess, "run", self._run)
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("restart"))

    def _distribution(self, name):
        if name not in self.packages:
            raise importlib.metadata.PackageNotFoundError(name)
        version, requires = self.packages[name]
        return SimpleNamespace(
            version=version, requires=requires, read_text=lambda _name: self.direct_url
        )

    def _run(self, command, **options):
        if "version('tokenpak')" in command[-1]:
            return SimpleNamespace(**{**vars(self.found), "stdout": MARK + self.found.stdout})
        self.started.append(list(command))
        self.options = options
        return self.answer

    def uv_tool(self):
        """The record names an old version and Pro, as a real one did."""
        record = '[tool]\nrequirements = [{ name = "tokenpak", specifier = "==1.31.0" }, '
        record += '{ name = "tokenpak-paid" }]\n'
        (self.prefix / "uv-receipt.toml").write_text(record, encoding="utf-8")

    def uvx(self, folder="archive-v0/x1"):
        """uv marks its cache with this file."""
        (self.prefix / "CACHEDIR.TAG").touch()
        self.monkeypatch.setattr(sys, "prefix", str(self.prefix / folder))

    def pro(self, version, needs):
        requires = ["Other>=1", "not a requirement", "tokenpak==0.1; extra == 'old'"]
        self.packages["tokenpak-paid"] = (version, [*requires, f"tokenpak{needs}"])


@pytest.fixture
def computer(monkeypatch, tmp_path):
    return Computer(monkeypatch, tmp_path / "uv" / "tools" / "tokenpak")


def in_place(prefix):
    """uv takes settings from the current folder, such as an index. This names another one."""
    where = ("--directory", str(prefix), "--python", sys.executable)
    return ("uv", "pip", "install", *where, "--upgrade-package", "tokenpak", "tokenpak")


def test_each_manager_has_its_own_commands(computer, monkeypatch):
    def commands():
        both = _installation.update_command("1.37.0"), _installation.removal_command()
        assert {c.problem for c in both} == {""}
        return both[0].manager, both[0].command, both[1].command

    update = (*PIP, "install", "--upgrade", "tokenpak")
    assert commands() == ("pip", update, (*PIP, "uninstall", "-y", "tokenpak"))
    monkeypatch.setattr(_installation.importlib.util, "find_spec", lambda _name: None)
    update = in_place(computer.prefix)
    remove = ("uv", "pip", "uninstall", "--python", sys.executable, "tokenpak")
    assert commands() == ("uv pip", update, remove)
    (computer.prefix / "pipx_metadata.json").write_text("{}")
    pipx = ("pipx", ("pipx", "upgrade", "tokenpak"), ("pipx", "uninstall", "tokenpak"))
    assert commands() == pipx
    # `uv tool upgrade` would follow the record: back to the old version, and to a
    # public index for TokenPak Pro.
    computer.uv_tool()
    assert commands() == ("uv tool", update, ("uv", "tool", "uninstall", "tokenpak"))


@pytest.mark.parametrize("folder", ["archive-v0/x1", "environments-v2/script-1", "builds-v0/.t"])
def test_a_temporary_environment_stays_as_it_is(computer, monkeypatch, folder):
    """``uvx tokenpak@1.0`` must not run another version later."""
    computer.uvx(folder)
    result = _installation.update_command("1.37.0")
    assert (result.text, bool(result.problem)) == ("uvx tokenpak@latest", True)
    removal = _installation.removal_command()
    assert (removal.command, removal.advice, bool(removal.problem)) == ((), "", True)
    # A project in or below a folder with such a name is an ordinary one.
    monkeypatch.setattr(sys, "prefix", str(computer.prefix / folder / "project" / ".venv"))
    assert _installation.manager() == "pip"
    computer.uvx(folder)
    (computer.prefix / "CACHEDIR.TAG").unlink()
    assert _installation.manager() == "pip"


def test_a_source_folder_is_not_replaced(computer, monkeypatch, capsys):
    computer.direct_url = '{"url": "file:///code", "dir_info": {"editable": true}}'
    assert update(monkeypatch) == 1
    output = capsys.readouterr().out
    assert "source folder" in output and "Run this yourself" not in output
    assert computer.started == []
    for other in (None, "", "{", "[]", '{"url": "https://x/t.whl", "archive_info": {}}'):
        computer.direct_url = other
        assert _installation.update_command("1.37.0").problem == ""


@pytest.mark.parametrize("record", ["uv-receipt.toml", "pipx_metadata.json"])
@pytest.mark.parametrize("with_pip", [True, False])
def test_a_guest_of_another_tool_leaves_this_tool_alone(computer, monkeypatch, record, with_pip):
    other = computer.prefix.parent.parent / "pipx" / "venvs" / "other-tool"
    other.mkdir(parents=True)
    (other / record).write_text("")
    monkeypatch.setattr(sys, "prefix", str(other))
    if not with_pip:
        monkeypatch.setattr(_installation.importlib.util, "find_spec", lambda _name: None)
    commands = _installation.update_command("1.37.0"), _installation.removal_command()
    assert {command.manager for command in commands} == {"pip" if with_pip else "uv pip"}
    assert commands[1].command[-1] == "tokenpak" and "tool" not in commands[1].command


@pytest.mark.parametrize("pro", [False, True])
@pytest.mark.parametrize(
    ("record", "variable", "levels"),
    [("uv-receipt.toml", "UV_TOOL_DIR", 0), ("pipx_metadata.json", "PIPX_HOME", 1)],
)
def test_the_folder_of_this_installation(
    computer, monkeypatch, capsys, tmp_path, record, variable, levels, pro
):
    """uv and pipx take the folder of the shell, where another TokenPak can be."""
    (computer.prefix / record).write_text("")
    folder = str(computer.prefix.parents[levels])
    if pro:
        computer.pro("0.7.2", "")
    for elsewhere in (None, str(tmp_path)):
        if elsewhere:
            monkeypatch.setenv(variable, elsewhere)
        assert f"Set {variable} to {folder}. Run this" in _installation.removal_command().advice
    if not pro:
        code, _line = remove(monkeypatch, capsys, tmp_path, yes=True)
        assert (code, computer.options["env"][variable]) == (0, folder)
        assert computer.options["env"]["PATH"]
        code, line = remove(monkeypatch, capsys, tmp_path, answers=("y", "n"))
        assert f"skipped. Set {variable} to {folder}. Run `" in line["detail"]
    if variable == "PIPX_HOME":
        assert update(monkeypatch) is None
        assert computer.options["env"][variable] == folder
        computer.answer.returncode = 1
        assert update(monkeypatch) == 1
        assert f"Set {variable} to {folder}. Retry with: pipx" in capsys.readouterr().out
        if pro:
            computer.pro("0.7.2", "==1.36.1")
            assert f"Set {variable} to" in _installation.update_command("1.37.0").advice
    monkeypatch.setenv(variable, f"{folder}/../{computer.prefix.parents[levels].name}")
    assert _installation.removal_command().advice.startswith("Run this yourself")


def test_the_usual_folder_of_uv(monkeypatch, tmp_path):
    """Each line agrees with what ``uv tool dir`` says. uv does not use XDG on Windows."""
    monkeypatch.delenv("UV_TOOL_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", "/data")
    usual = partial(_installation._usual_folder, "UV_TOOL_DIR")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(_installation.os.path, "expanduser", lambda path: path)
    names = []
    for name in ("posix", "nt", "nt", "posix"):
        monkeypatch.setattr(_installation.os, "name", name)
        names.append(usual().replace("\\", "/"))
        if len(names) == 2:
            os.makedirs(os.path.join(tmp_path, "uv", "data"))
        elif len(names) == 3:
            monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.undo()
    windows = [f"{tmp_path.as_posix()}/uv/{folder}" for folder in ("tools", "data/tools")]
    assert names == ["/data/uv/tools", *windows, "~/.local/share/uv/tools"]


@pytest.mark.parametrize(
    ("command", "text", "advice"),
    [
        (("uv", "pip", "a==1"), "uv pip a==1", "Run this yourself when"),
        (("uv", "C:\\A b\\p.exe", "x>=1,<2"), 'uv "C:\\A b\\p.exe" "x>=1,<2"', "yourself when"),
        (("uv", "C:\\A&b\\p.exe"), 'uv "C:\\A&b\\p.exe"', "yourself when"),
        (("C:\\A b\\p.exe", "-P"), '& "C:\\A b\\p.exe" -P', "yourself in PowerShell when"),
    ],
)
def test_the_shown_command_works_in_a_windows_shell(monkeypatch, command, text, advice):
    shown = _installation.PackageCommand("pip", command)
    monkeypatch.setattr(_installation.os, "name", "nt")
    result = shown.text, shown.advice
    monkeypatch.undo()
    assert result[0] == text
    assert advice in result[1]


@pytest.mark.parametrize("name", ["uv tool", "uv pip", "pipx", "pip"])
@pytest.mark.parametrize(
    ("needs", "target", "problem"),
    [
        (">=1.36.0,<2.0.0", "1.37.0", ""),
        ("", "1.37.0", ""),
        ("==1.35.0", "1.37.0", "needs tokenpak==1.35.0, so it does not work with 1.37.0"),
        (">=1.36.0,<2.0.0", "2.0.0", "does not work with 2.0.0"),
        (">=1.36.0,<2.0.0", None, "PyPI did not answer"),
        ("==1.35.0", None, "Try again later"),
    ],
)
def test_an_update_never_breaks_pro(computer, monkeypatch, name, needs, target, problem):
    monkeypatch.setattr(_installation, "manager", lambda: name)
    computer.pro("0.7.1", needs)
    result = _installation.update_command(target)
    assert problem in result.problem and bool(problem) == bool(result.problem)
    if target is None:
        assert result.command == ()
    elif problem:
        assert result.command[-1] == f"tokenpak=={target}"
    # The package of Pro is not on PyPI: somebody else could publish that name there.
    assert "paid" not in result.text
    assert "Pro 0.7.1 is installed too" in _installation.removal_command().problem


@pytest.mark.parametrize("program", ["C:\\bin\\tokenpak.EXE", "C:/bin/tokenpak.exe"])
def test_windows_cannot_replace_a_program_that_runs(computer, monkeypatch, program):
    monkeypatch.setattr(sys, "platform", "win32")
    assert _installation.update_command("1.37.0").problem == ""
    monkeypatch.setattr(sys, "orig_argv", [sys.executable, program, "update"])
    assert "Windows cannot replace tokenpak.exe" in _installation.update_command("1.37.0").problem
    assert "Windows cannot remove tokenpak.exe" in _installation.removal_command().problem
    # uv has a copy of the program in another folder, so an update works. A removal also
    # deletes the Python that runs, so it never works from here.
    computer.uv_tool()
    assert _installation.update_command("1.37.0").problem == ""
    for command in ([sys.executable, program], [sys.executable, "-m", "tokenpak"]):
        with monkeypatch.context() as patch:
            patch.setattr(sys, "orig_argv", command)
            assert "cannot remove the Python" in _installation.removal_command().problem
    own = str(Path(sys.executable).with_name("tokenpak.exe"))
    monkeypatch.setattr(sys, "orig_argv", [sys.executable, own, "update"])
    assert "Windows cannot replace tokenpak.exe" in _installation.update_command("1.37.0").problem
    # Pro is the reason that matters: the command removes both.
    computer.pro("0.7.2", "")
    assert "removes both" in _installation.removal_command().problem
    monkeypatch.setattr(sys, "platform", "linux")
    assert _installation.update_command("1.37.0").problem == ""


def update(monkeypatch, latest="1.37.0", **options):
    monkeypatch.setattr(update_pending, "detect", update_pending.PendingUpdate)
    monkeypatch.setattr("tokenpak.__version__", "1.36.1")
    monkeypatch.setattr(_cli_core, "_get_proxy_version", lambda: {"error": "not running"})
    monkeypatch.setattr(_cli_core, "_write_update_cache", lambda *a, **k: None)
    monkeypatch.setattr(_cli_core, "_save_lock", lambda _lock: None)

    def ask(timeout):
        if latest is None:
            raise OSError("offline")
        return latest

    monkeypatch.setattr(_cli_core, "_fetch_latest_pypi_version", ask)
    return _cli_core.cmd_update(argparse.Namespace(**options))


def test_update_uses_uv(computer, monkeypatch, capsys):
    computer.uv_tool()
    computer.pro("0.7.2", ">=1.36.0,<2.0.0")
    command = list(in_place(computer.prefix))
    shown = _installation.update_command("1.37.0").text
    assert update(monkeypatch, dry_run=True) is None
    assert f"Would run: {shown}" in capsys.readouterr().out
    assert computer.started == []
    assert update(monkeypatch) is None
    assert computer.started == [command]
    assert computer.options["cwd"] == str(computer.prefix)
    assert "tokenpak updated with uv tool to 1.37.0" in capsys.readouterr().out
    # A failure of uv is the end. It is no reason to start pip.
    computer.started.clear()
    computer.answer.returncode, computer.answer.stderr = 2, "externally-managed-environment"
    assert update(monkeypatch) == 1
    assert computer.started == [command]
    assert f"Retry with: {shown}" in capsys.readouterr().out


@pytest.mark.parametrize("latest", ["1.37.0", None])
def test_update_changes_nothing_when_pro_would_break(computer, monkeypatch, capsys, latest):
    computer.uv_tool()
    computer.pro("0.7.1", "==1.35.0")
    assert update(monkeypatch, latest, dry_run=True) is None
    assert "Would not update" in capsys.readouterr().out
    assert update(monkeypatch, latest) == 1
    output = capsys.readouterr().out
    assert "Not updated: " in output and "Update complete" not in output
    assert ("Run this yourself" in output) == ("tokenpak==1.37.0" in output) == bool(latest)
    assert computer.started == []


def install_kind(computer, monkeypatch, kind):
    if kind == "uv tool":
        computer.uv_tool()
    elif kind == "pipx":
        (computer.prefix / "pipx_metadata.json").write_text("{}")
    elif kind == "uv pip":
        monkeypatch.setattr(_installation.importlib.util, "find_spec", lambda _name: None)
    assert _installation.manager() == kind


@pytest.fixture
def after(monkeypatch):
    """What an update does after the package manager: a lock, a cache and a restart."""
    done = SimpleNamespace(locks=[], caches=[], restarts=[])

    def run(latest="1.37.0", fetch=None, **options):
        monkeypatch.setattr(update_pending, "detect", update_pending.PendingUpdate)
        monkeypatch.setattr("tokenpak.__version__", "1.36.1")
        monkeypatch.setattr(_cli_core, "_get_proxy_version", lambda: {"version": "1.36.1"})
        monkeypatch.setattr(_cli_core, "_write_update_cache", lambda *a, **k: done.caches.append(a))
        monkeypatch.setattr(_cli_core, "_save_lock", done.locks.append)
        monkeypatch.setattr(_cli_core, "_TOKENPAK_CFG", SimpleNamespace(read_text=lambda: "{}"))
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: done.restarts.append(a))

        def ask(timeout):
            if latest is None:
                raise OSError("offline")
            return latest

        monkeypatch.setattr(_cli_core, "_fetch_latest_pypi_version", fetch or ask)
        return _cli_core.cmd_update(argparse.Namespace(**options))

    done.run = run
    done.nothing = lambda: (done.locks, done.caches, done.restarts) == ([], [], [])
    return done


@pytest.mark.parametrize("kind", ["pip", "uv pip", "uv tool", "pipx"])
@pytest.mark.parametrize("stdout", ["1.36.1\n", "1.35.0\n", "", "not a version\n"])
def test_no_success_without_the_new_version(computer, monkeypatch, capsys, after, kind, stdout):
    """Each of these programs also ends without an error when it changes nothing."""
    install_kind(computer, monkeypatch, kind)
    computer.found.stdout = stdout
    assert after.run() == 1
    output = capsys.readouterr().out
    assert len(computer.started) == 1
    assert f"{kind} ended without an error, but TokenPak" in output
    assert "✓" not in output and "Update complete" not in output
    if stdout.startswith("1."):
        command = _installation.update_command("1.37.0").text
        assert output.count(f"To see why, run: {command}\n") == 1
    assert after.nothing()


def test_no_success_when_the_version_cannot_be_read(computer, capsys, after):
    computer.found.returncode = 1
    assert after.run() == 1
    assert "cannot read which version" in capsys.readouterr().out
    assert after.nothing()


@pytest.mark.parametrize("kind", ["pip", "uv pip", "uv tool", "pipx"])
@pytest.mark.parametrize("latest", ["1.37.0", "1.38.0", None])
def test_success_names_the_installed_version(computer, monkeypatch, capsys, after, kind, latest):
    """PyPI can name a release that an index of the user does not have yet."""
    install_kind(computer, monkeypatch, kind)
    assert after.run(latest) is None
    output = capsys.readouterr().out
    assert "✓ tokenpak updated" in output and "to 1.37.0" in output
    assert [lock["proxyVersion"] for lock in after.locks] == ["1.37.0"]
    assert len(after.restarts) == 1


def test_an_unknown_newest_version_and_no_change(computer, capsys, after):
    computer.found.stdout = "1.36.1\n"
    assert after.run(None) is None
    output = capsys.readouterr().out
    assert "No change: TokenPak 1.36.1 is still installed." in output
    assert "Update complete" not in output
    assert after.nothing()


@pytest.mark.parametrize("options", [{}, {"check": True}, {"dry_run": True}])
def test_a_release_for_a_newer_python_is_named_but_not_offered(computer, capsys, after, options):
    latest = _update_check.LatestVersion("1.36.1")
    latest.newer, latest.needs = "1.40.0", ">=3.99"
    assert after.run(latest, **options) is None
    output = capsys.readouterr().out
    assert output.count("TokenPak 1.40.0 exists, but it needs Python >=3.99.") == 1
    assert "Upgrade available" not in output and "Would run" not in output
    assert computer.started == []
    assert after.nothing()


def test_the_release_that_fits_is_installed(computer, capsys, after):
    latest = _update_check.LatestVersion("1.37.0")
    latest.newer, latest.needs = "1.40.0", ">=3.99"
    assert after.run(latest) is None
    output = capsys.readouterr().out
    assert "Upgrade available: 1.36.1 → 1.37.0" in output
    assert output.count("1.40.0") == 1
    assert [lock["proxyVersion"] for lock in after.locks] == ["1.37.0"]


@pytest.mark.parametrize("latest", ["1.36.1", "1.35.0", None])
@pytest.mark.parametrize("core_only", [False, True])
def test_force_without_a_change_restarts_but_reports_no_update(
    computer, capsys, after, latest, core_only
):
    computer.found.stdout = "1.36.1\n"
    assert after.run(latest, force=True, core_only=core_only) is None
    output = capsys.readouterr().out
    assert len(computer.started) == 1
    assert len(after.restarts) == (not core_only)
    assert [lock["proxyVersion"] for lock in after.locks] == ["1.36.1"]
    assert "Update complete" not in output and "tokenpak updated" not in output
    proxy = "was not restarted" if core_only else "is restarting"
    assert f"TokenPak 1.36.1 is still installed. The proxy {proxy}." in output


def test_force_reports_a_missing_update_and_restarts(computer, capsys, after):
    computer.found.stdout = "1.36.1\n"
    assert after.run("1.37.0", force=True) == 1
    output = capsys.readouterr().out
    assert "Not updated: " in output and "Update complete" not in output
    assert "TokenPak 1.36.1 is still installed. The proxy is restarting." in output
    assert [lock["proxyVersion"] for lock in after.locks] == ["1.36.1"]
    assert len(after.restarts) == 1


@pytest.mark.parametrize("pro", [False, True])
@pytest.mark.parametrize(
    ("options", "code"), [({}, 1), ({"force": True}, 1), ({"check": True}, None)]
)
def test_no_release_for_this_python(computer, monkeypatch, capsys, after, pro, options, code):
    if pro:
        computer.pro("0.7.2", ">=1.36.0,<2.0.0")
    payload = {"info": {"version": "1.40.0", "requires_python": ">=3.99"}, "releases": {}}
    response = SimpleNamespace(
        geturl=lambda: _update_check.PYPI_VERSION_METADATA_URL,
        read=lambda _size: json.dumps(payload).encode(),
    )
    opener = SimpleNamespace(open=lambda _request, timeout: contextlib.nullcontext(response))
    monkeypatch.setattr(_update_check.urllib.request, "build_opener", lambda *_a: opener)
    monkeypatch.setattr(_cli_core, "_get_proxy_version", lambda: pytest.fail("no update"))
    fetch = _cli_core._fetch_latest_pypi_version
    assert after.run(fetch=fetch, **options) == code
    output = capsys.readouterr().out
    assert "TokenPak 1.40.0 exists, but it needs Python >=3.99." in output
    assert "PyPI has no TokenPak release for this Python" in output
    assert "Could not reach" not in output and "did not answer" not in output
    assert computer.started == []
    assert after.nothing()


@pytest.mark.parametrize(
    "noise", ["print('hello')", "import atexit; atexit.register(print, '9.9')"]
)
def test_the_installed_version_comes_from_a_new_process(monkeypatch, noise):
    """A start file of Python can also write to stdout."""
    start = _cli_core.python_code_command
    monkeypatch.setattr(_cli_core, "python_code_command", lambda code: start(f"{noise}; {code}"))
    assert _cli_core._installed_version() == importlib.metadata.version("tokenpak")


def remove(monkeypatch, capsys, tmp_path, *, answers=(), proxy=None, **options):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    for name in ("_teardown_codex", "_unroute_settings", "_stop_proxy", "_check_no_proxy"):
        monkeypatch.setattr(uninstall, name, lambda: (uninstall._OUTCOME_NOOP, ""))
    if proxy:
        monkeypatch.setattr(uninstall, "_stop_proxy", lambda: proxy)
    monkeypatch.setattr("builtins.input", lambda _text, answers=iter(answers): next(answers))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    capsys.readouterr()
    code = uninstall.run_uninstall(hard=True, output_json=True, **options)
    text = capsys.readouterr().out
    return code, json.loads(text[text.index("{") :])["operations"][-1]


def test_uninstall_uses_uv(computer, monkeypatch, capsys, tmp_path):
    computer.uv_tool()
    code, line = remove(monkeypatch, capsys, tmp_path, dry_run=True)
    assert (code, line["op"]) == (0, "uv tool uninstall tokenpak")
    assert computer.started == []
    code, line = remove(monkeypatch, capsys, tmp_path, yes=True)
    assert (code, line["outcome"]) == (0, "done")
    assert computer.started == [["uv", "tool", "uninstall", "tokenpak"]]
    computer.answer.returncode, computer.answer.stderr = 2, "first\nAccess is denied."
    code, line = remove(monkeypatch, capsys, tmp_path, yes=True)
    assert (code, line["outcome"], line["detail"]) == (1, "fail", "exit code 2: Access is denied.")
    computer.started.clear()
    code, line = remove(monkeypatch, capsys, tmp_path, answers=("y", "n"))
    assert (code, line["outcome"], computer.started) == (0, "skip", [])


@pytest.mark.parametrize("pro", [True, False])
def test_the_question_names_the_package_step(computer, monkeypatch, capsys, pro):
    if pro:
        computer.pro("0.7.2", "")
    monkeypatch.setattr("builtins.input", lambda _text: "n")
    assert uninstall._confirm_hard([], [], _installation.removal_command()) is False
    text = capsys.readouterr().out
    assert ("Leave the package installed: TokenPak Pro" in text, "Then: " in text) == (pro, not pro)


@pytest.mark.parametrize("uvx", [True, False])
def test_the_package_stays_while_the_proxy_runs(computer, monkeypatch, capsys, tmp_path, uvx):
    if uvx:
        computer.uvx()
    fails = (uninstall._OUTCOME_FAIL, "the proxy still runs")
    code, line = remove(monkeypatch, capsys, tmp_path, proxy=fails, yes=True)
    assert (code, line["outcome"], computer.started) == (1, "skip", [])
    assert line["op"] == ("Leave the package installed" if uvx else line["op"]) != ""


@pytest.mark.parametrize("yes", [True, False])
def test_uninstall_leaves_a_package_that_it_cannot_remove(
    computer, monkeypatch, capsys, tmp_path, yes
):
    """One answer: there is no question about a step that only the user can do."""
    computer.pro("0.7.2", ">=1.36.0,<2.0.0")
    code, line = remove(monkeypatch, capsys, tmp_path, dry_run=True)
    assert (code, line["outcome"], line["op"]) == (0, "skip", "Leave the package installed")
    code, line = remove(monkeypatch, capsys, tmp_path, yes=yes, answers=("y",))
    assert (code, line["outcome"]) == (1, "fail")
    assert line["op"] == "Leave the package installed"
    assert "uninstall -y tokenpak tokenpak-paid" in line["detail"]
    assert computer.started == []

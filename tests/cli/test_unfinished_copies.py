# SPDX-License-Identifier: Apache-2.0
"""A command that is ended before it can put a new text in place: its copy does not stay."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tokenpak.cli.commands import install as claude
from tokenpak.cli.commands import setup, uninstall
from tokenpak.companion.codex import agents_md, hooks, session_home, skills_installer
from tokenpak.companion.codex import uninstall as codex
from tokenpak.companion.gemini import uninstall as gemini
from tokenpak.companion.gemini._atomic_io import locked
from tokenpak.companion.gemini.mcp_config import register_mcp
from tokenpak.core.harness import EditPlanRequest, apply_edit_plan, revert_adapter_state
from tokenpak.harnesses.codex import CodexHarnessAdapter

PROXY = "http://127.0.0.1:59999"
MINE = {"theme": "dark", "env": {"MINE": "keep"}}
RULES = "# My rules\n\nKeep tests short.\n"

# The process ends before it puts its first new text in place, without any cleanup.
STOPPED = """
import os, sys
from pathlib import Path
root = os.path.realpath(sys.argv[1])
def change(event, args):
    if event != "os.rename":
        return
    # A name in an open folder has no path.
    if args[2] != -1 or os.path.realpath(os.fsdecode(args[0])).startswith(root):
        os._exit(137)
from tokenpak.cli.commands import permissions, setup, uninstall
from tokenpak.companion.codex import agents_md, hooks, session_home, skills_installer
from tokenpak.companion.codex import uninstall as codex
from tokenpak.companion.gemini import uninstall as gemini
from tokenpak.companion.gemini.mcp_config import register_mcp
from tokenpak.core.harness import EditPlanRequest, apply_edit_plan, revert_adapter_state
from tokenpak.harnesses.codex import CodexHarnessAdapter
sys.addaudithook(change)
exec(sys.argv[2])
"""

# A slow process in another container, where its number is the one of this process here.
PAUSED = STOPPED.replace("os._exit(137)", "print(flush=True); time.sleep(1)").replace(
    "import os, sys\n", f"import os, sys, time\nos.getpid = lambda: {os.getpid()}\n"
)


class Home:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.settings = root / ".claude" / "settings.json"
        self.codex = root / ".codex"
        self.agents = self.codex / "AGENTS.md"
        self.gemini = root / ".gemini" / "settings.json"
        for file in (self.settings, self.agents, self.gemini):
            file.parent.mkdir()
        self.settings.write_text(json.dumps(MINE), encoding="utf-8")
        self.gemini.write_text(json.dumps(MINE), encoding="utf-8")
        self.agents.write_bytes(RULES.encode())

    def start(self, program: str, code: str, root: Path | None = None) -> subprocess.Popen[str]:
        env = {
            **os.environ,
            "PYTHONPATH": str(Path(uninstall.__file__).parents[3]),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        args = [sys.executable, "-c", program, str(root or self.root), code]
        pipe = subprocess.PIPE
        return subprocess.Popen(args, env=env, stdout=pipe, stderr=pipe, text=True)

    def stopped(self, code: str) -> Path:
        """End a new process before its first change in a folder of a client."""
        process = self.start(STOPPED, code)
        errors = process.communicate()[1]
        assert process.returncode == 137, errors
        [copy] = self.copies()
        return copy

    def copies(self) -> list[Path]:
        """Each file of a client folder with another name than the clients use."""
        known = {"settings.json", "AGENTS.md", "hooks.json", "config.toml"}
        known |= {session_home._LEASE_GUARD_NAME}
        return [
            path
            for folder in (self.settings.parent, self.codex, self.gemini.parent)
            for path in sorted(folder.iterdir())
            if path.is_file() and path.name not in known and ".bak" not in path.name
        ]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Home:
    for name in [
        n for n in os.environ if n.startswith(("TOKENPAK_", "GEMINI_", "OPENAI_", "ANTHROPIC_"))
    ]:
        monkeypatch.delenv(name)
    root = tmp_path / "user"
    root.mkdir()
    for name, value in {
        "HOME": root,
        "USERPROFILE": root,
        "CODEX_HOME": root / ".codex",
        "TOKENPAK_HOME": tmp_path / "tpk",
        "TOKENPAK_COMPANION_JOURNAL_DIR": tmp_path / "journal",
        "PATH": "",
    }.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return Home(root)


@pytest.fixture
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tokenpak.core._parts._REST_SECONDS", 0.0, raising=False)


def _default_on() -> None:
    apply_edit_plan(CodexHarnessAdapter().plan(EditPlanRequest(PROXY)))


DEFAULT_ON = f"apply_edit_plan(CodexHarnessAdapter().plan(EditPlanRequest({PROXY!r})))"
SKILLS_ON = "skills_installer._configure_skills(Path(os.environ['CODEX_HOME'], 'config.toml'))"
CLAUDE_ON = f"setup.configure_claude_code(proxy_url={PROXY!r})"


def _claude_on() -> None:
    setup.configure_claude_code(proxy_url=PROXY)


@pytest.mark.parametrize(
    ("install", "stop", "name", "after"),
    [
        (_claude_on, "uninstall._unroute_settings()", "settings.json", "uninstall"),
        (_claude_on, "uninstall._unroute_settings()", "settings.json", "install"),
        (None, CLAUDE_ON, "settings.json", "uninstall"),
        (None, CLAUDE_ON, "settings.json", "install"),
        (agents_md.install_agents_md, "codex.clean_agents_md()", "AGENTS.md", "uninstall"),
        (agents_md.install_agents_md, "codex.clean_agents_md()", "AGENTS.md", "install"),
        (None, "agents_md.install_agents_md()", "AGENTS.md", "uninstall"),
        (None, "agents_md.install_agents_md()", "AGENTS.md", "install"),
        (_default_on, "revert_adapter_state('codex')", "AGENTS.md", "uninstall"),
        (_default_on, "revert_adapter_state('codex')", "AGENTS.md", "install"),
        (None, DEFAULT_ON, "AGENTS.md", "uninstall"),
        (hooks.install_hooks, "codex.clean_hooks_json()", "hooks.json", "uninstall"),
        (hooks.install_hooks, "codex.clean_hooks_json()", "hooks.json", "install"),
        (None, "permissions._atomic_write_codex_config('a = 1')", "config.toml", "uninstall"),
        (None, SKILLS_ON, "config.toml", "uninstall"),
        (None, SKILLS_ON, "config.toml", "skills"),
        (None, SKILLS_ON, "config.toml", "hooks feature"),
    ],
)
def test_the_next_command_removes_the_copy(home: Home, no_wait, install, stop, name, after) -> None:
    (home.codex / "hooks.json").write_text(
        '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}',
        encoding="utf-8",
    )
    if install:
        install()
    copy = home.stopped(stop)
    assert re.fullmatch(rf"\.{re.escape(name)}\.tpk-\d+-[a-z0-9_]{{8}}\.tmp", copy.name)
    if after == "skills":
        skills_installer._configure_skills(home.codex / "config.toml")
    elif after == "hooks feature":
        (home.codex / "config.toml").write_text("suppress_unstable_features_warning = true")
        hooks._suppress_unstable_warning()
    elif after == "install":
        {"settings.json": _claude_on, "hooks.json": hooks.install_hooks}.get(
            name, agents_md.install_agents_md
        )()
    elif name == "settings.json":
        assert uninstall._unroute_settings()[0] == "done"
        assert json.loads(home.settings.read_text(encoding="utf-8")) == MINE
    else:
        revert_adapter_state("codex")
        codex._run_selected(codex_home=home.codex, session_mode="shared")
        if name == "AGENTS.md":
            assert home.agents.read_bytes() == RULES.encode()
    assert home.copies() == []


def _wait(home: Home, file: Path) -> tuple[subprocess.Popen, Path]:
    """A process that still runs, and a copy of *file* with its number."""
    process = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    copy = file.with_name(f".{file.name}.tpk-{process.pid}-abcd1234.tmp")
    copy.write_text("new", encoding="utf-8")
    return process, copy


def test_the_copy_of_a_running_process_stays_until_its_end(home: Home) -> None:
    process, copy = _wait(home, home.settings)
    try:
        outcome, detail = uninstall._unroute_settings()
        assert copy.exists() and f"left {copy}: a TokenPak command can still" in detail
        assert outcome == "noop"
    finally:
        process.communicate(b"\n")
    outcome, detail = uninstall._unroute_settings()
    assert not copy.exists() and f"deleted an unfinished copy: {copy}" in detail


@pytest.mark.skipif(
    not hasattr(os, "O_DIRECTORY"), reason="Windows has no private home for a workspace"
)
@pytest.mark.parametrize("after", ["install", "uninstall"])
def test_a_private_home_does_not_keep_the_copy(home: Home, no_wait, after: str) -> None:
    (home.codex / "config.toml").write_text('model = "mine"\n', encoding="utf-8")
    paths = session_home.select_paths("workspace")
    code = "session_home.provision(session_home.select_paths('workspace'))"
    process = home.start(STOPPED, code, root=home.root.parent)
    errors = process.communicate()[1]
    assert process.returncode == 137, errors
    [copy] = paths.home.glob(".config.toml.*")
    assert re.fullmatch(r"\.config\.toml\.tpk-\d+-[a-z0-9_]{8}\.tmp", copy.name)
    if after == "install":
        session_home.provision(paths)
        assert paths.config.read_text(encoding="utf-8") == 'model = "mine"\n'
    else:
        codex._run_selected(paths=paths)
    assert not copy.exists()


OURS, UNKNOWN = os.getpid(), 2147483646


@pytest.mark.parametrize("number", [OURS, UNKNOWN], ids=["our number", "unknown number"])
def test_a_write_in_another_container_keeps_its_copy(home: Home, number: int) -> None:
    from tokenpak.core import _parts

    copy = home.agents.with_name(f".AGENTS.md.tpk-{number}-abcd1234.tmp")
    stop = threading.Event()

    def write() -> None:
        while not stop.is_set():
            with copy.open("ab") as stream:
                stream.write(b"more\n")
            os.utime(copy, (1, 1))  # As a restoration that keeps the time of the backup.
            time.sleep(0.2)

    writer = threading.Thread(target=write)
    writer.start()
    try:
        while not copy.exists():
            time.sleep(0.01)
        assert _parts.clear(home.agents) == [] and copy.exists()
    finally:
        stop.set()
        writer.join()
    start = time.monotonic()
    assert _parts.clear(home.agents) == [copy] and not copy.exists()
    assert time.monotonic() - start < 4


def test_a_write_that_ends_while_we_wait_is_complete(home: Home) -> None:
    from tokenpak.core import _parts

    copy = home.agents.with_name(f".AGENTS.md.tpk-{UNKNOWN}-abcd1234.tmp")
    copy.write_bytes(b"new\n")
    writer = threading.Timer(0.5, os.replace, (copy, home.agents))
    writer.start()
    assert _parts.clear(home.agents) == []
    writer.join()
    assert home.agents.read_bytes() == b"new\n" and home.copies() == []


def test_a_slow_command_beside_an_uninstall_completes(home: Home) -> None:
    """Its number is ours, so only the lock and the age of the copy protect it."""
    slow = home.start(PAUSED, CLAUDE_ON)
    assert slow.stdout is not None and slow.stdout.readline() == "\n"
    [copy] = home.copies()
    outcome, detail = uninstall._unroute_settings()
    assert outcome == "fail" and f"left {copy}" in detail
    errors = slow.communicate()[1]
    assert slow.returncode == 0, errors
    assert PROXY in home.settings.read_text(encoding="utf-8")
    assert uninstall._unroute_settings()[0] == "done"
    assert json.loads(home.settings.read_text(encoding="utf-8")) == MINE


@pytest.mark.parametrize("client", ["claude", "gemini"])
def test_the_copy_stays_while_another_command_has_the_lock(
    home: Home, no_wait, monkeypatch: pytest.MonkeyPatch, capsys, client: str
) -> None:
    monkeypatch.setattr("tokenpak.companion.gemini._atomic_io.LOCK_TIMEOUT_SECONDS", 0.1)
    file = home.settings if client == "claude" else home.gemini
    copy = file.with_name(f".settings.json.tpk-{UNKNOWN}-abcd1234.tmp")
    lock = claude._claude_settings_lock if client == "claude" else locked

    def remove() -> str:
        if client == "claude":
            return uninstall._unroute_settings()[1]
        gemini.run(client="gemini")
        return capsys.readouterr().out

    with lock(file):
        copy.write_text("new", encoding="utf-8")
        assert f"left {copy}" in remove() and copy.exists()
    assert f"deleted an unfinished copy: {copy}" in remove() and not copy.exists()


@pytest.mark.parametrize(
    "name",
    [
        ".settings.json.tpk-1.tmp",
        ".settings.json.tpk-x-abcd1234.tmp",
        ".settings.json.tpk-2147483646-abcd1234",
        ".other.json.tpk-2147483646-abcd1234.tmp",
        "settings.json.tpk-2147483646-abcd1234.tmp",
    ],
)
def test_only_the_exact_name_counts(home: Home, name: str) -> None:
    from tokenpak.core import _parts

    other = home.settings.with_name(name)
    other.write_text("mine", encoding="utf-8")
    folder = home.settings.with_name(".settings.json.tpk-2147483646-abcd1234.tmp")
    folder.mkdir()
    assert _parts.clear(home.settings) == []
    assert other.exists() and folder.exists()


class TestCopiesOfOlderVersions:
    """Each program can use their names, and the same text says nothing about the writer."""

    @pytest.mark.parametrize("kind", ["result", "as it is", "other", "cut"])
    def test_claude(self, home: Home, kind: str) -> None:
        _claude_on()
        installed = home.settings.read_bytes()
        assert uninstall._unroute_settings()[0] == "done"
        result = home.settings.read_bytes()
        home.settings.write_bytes(installed)
        copy = home.settings.with_name("tmpab_d1234.tmp")
        texts = {"result": result, "as it is": installed, "other": b'{"a": 1}', "cut": result[:9]}
        copy.write_bytes(texts[kind])
        for expected in ("done", "noop"):  # Also when nothing is left to remove.
            outcome, detail = uninstall._unroute_settings()
            assert outcome == expected
            assert copy.read_bytes() == texts[kind]
            assert f"left {copy}" in detail and "delete it yourself" in detail

    @pytest.mark.parametrize("kind", ["result", "as it is"])
    @pytest.mark.parametrize("ending", ["0123abcd", "0123abcd.tmp", "original", "20261230"])
    def test_codex(self, home: Home, capsys, kind: str, ending: str) -> None:
        agents_md.install_agents_md()
        copy = home.agents.with_name(f".AGENTS.md.{ending}")
        copy.write_bytes(RULES.encode() if kind == "result" else home.agents.read_bytes())
        before = copy.read_bytes()
        general = home.codex / "tmp0123abcd.tmp"
        general.write_text("model = 1", encoding="utf-8")
        for _ in range(2):
            codex._run_selected(codex_home=home.codex, session_mode="shared")
            output = capsys.readouterr().out
            assert home.agents.read_bytes() == RULES.encode()
            assert copy.read_bytes() == before and f"[--] left {copy}" in output
            assert general.exists() and f"[--] left {general}" in output

    def test_the_configuration_of_a_private_home(self, home: Home, capsys) -> None:
        copy = home.codex / f".config.toml.{'0a' * 16}.tmp"
        copy.write_text("model = 1", encoding="utf-8")
        codex._run_selected(codex_home=home.codex, session_mode="shared")
        assert copy.exists() and f"[--] left {copy}" in capsys.readouterr().out

    @pytest.mark.parametrize("ending", ["original", "20261230", "0123abcd"])
    def test_a_backup_from_before_the_default_of_codex(self, home: Home, ending: str) -> None:
        """The exact restoration makes the file equal to it."""
        copy = home.agents.with_name(f".AGENTS.md.{ending}")
        copy.write_bytes(RULES.encode())
        _default_on()
        assert [o.status for o in revert_adapter_state("codex").outcomes] == ["restored_exact"]
        assert home.agents.read_bytes() == copy.read_bytes() == RULES.encode()


def test_the_mode_of_the_file_and_the_link_stay(home: Home, no_wait) -> None:
    if os.name == "nt":
        pytest.skip("Windows has no such modes")
    real = home.root / "rules"
    home.agents.replace(real)
    home.agents.symlink_to(real)
    real.chmod(0o640)
    for command, text in (
        (agents_md.install_agents_md, agents_md.generate_agents_md()),
        (lambda: codex._run_selected(codex_home=home.codex, session_mode="shared"), ""),
    ):
        # Some writers replace the link, so a copy can be beside it too.
        copies = [
            file.with_name(f".{file.name}.tpk-2147483646-abcd1234.tmp")
            for file in (real, home.agents)
        ]
        for copy in copies:
            copy.write_text("new", encoding="utf-8")
        command()
        assert home.agents.is_symlink() and real.stat().st_mode & 0o777 == 0o640
        assert real.read_text(encoding="utf-8").split() == (RULES + text).split()
        assert not any(copy.exists() for copy in copies)


def test_gemini_removes_the_copy_of_an_ended_install(home: Home) -> None:
    """Nothing of TokenPak is in the live file or in the copy, so only its name tells it."""
    register_mcp("gemini")
    assert gemini.run(client="gemini") == 0
    copy = home.gemini.with_name(".settings.json.tpk-2147483646-abcd1234.tmp")
    copy.write_text("{}", encoding="utf-8")
    assert gemini.is_installed()
    assert gemini.run(client="gemini") == 0
    assert not copy.exists() and not gemini.is_installed()

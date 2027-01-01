# SPDX-License-Identifier: Apache-2.0
"""Launcher session selection, provisioning, retention, and supervision.

Concurrent Codex sessions against one home are supported, exactly as they
are for native ``codex``: Codex's local databases run in write-ahead-logging
mode, which coordinates readers and a serialized writer across processes.
The launcher never opens those databases, so it does not gate startup on
their lock state — see ``test_parallel_sessions_are_not_gated`` below.

Scope note: this does not exercise the ``codex mcp`` / ``codex features``
behavior — that lives in ``hooks.py`` / ``mcp_config.py``.
"""

from __future__ import annotations

import builtins
import contextlib
import errno
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.companion._private_homes import PRIVATE_MODES, needs_private_homes
from tokenpak import _cli_core
from tokenpak.companion.codex import launcher, mcp_config
from tokenpak.companion.codex import session_home as sh
from tokenpak.companion.codex.mcp_config import SERVER_NAME
from tokenpak.core.runtime import _launch_lease

# ── main() session selection, provisioning, and supervision ───────────


class _FakeConfig:
    def __init__(self, journal_dir):
        self.journal_dir = journal_dir
        self.run_dir = journal_dir / "run"
        self.hooks_enabled = False
        self.enabled = True
        self.profile = "balanced"
        self.budget_daily_usd = 0.0

    def profile_overrides(self):
        return None


# For tests of the things that each mode has. Windows has only the default mode.
MODE = "shared" if os.name == "nt" else "isolated"


def _stub_session_env(monkeypatch, tmp_path: Path) -> None:
    user_home = tmp_path / "user"
    source_home = user_home / ".codex"
    source_home.mkdir(parents=True)
    (source_home / "config.toml").write_text('model = "gpt-test"\n')
    (source_home / "auth.json").write_text('{"test": true}\n')
    (source_home / "auth.json").chmod(0o600)
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("USERPROFILE", str(user_home))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tokenpak-home"))
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", MODE)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(launcher, "_local_proxy_is_healthy", lambda *a, **kw: False)
    monkeypatch.chdir(tmp_path)


def _assert_home(env, tmp_path: Path) -> None:
    assert env["TOKENPAK_CODEX_SESSION_MODE"] == MODE
    if MODE == "shared":
        assert env.get("CODEX_HOME", str(tmp_path / "user" / ".codex")) == str(
            tmp_path / "user" / ".codex"
        )
    else:
        sessions = tmp_path / "tokenpak-home" / "companion" / "codex" / "sessions"
        assert env["CODEX_HOME"].startswith(str(sessions))


def _stub_setup(monkeypatch, tmp_path):
    """Stub the launcher's setup steps so main() reaches the launch."""
    from tokenpak.companion.codex import (
        agents_md,
        mcp_config,
        rates_snapshot,
        skills_installer,
    )

    _stub_session_env(monkeypatch, tmp_path)
    cfg = _FakeConfig(tmp_path / "journal")
    monkeypatch.setattr(launcher.CompanionConfig, "from_env", classmethod(lambda cls: cfg))
    monkeypatch.setattr(rates_snapshot, "refresh", lambda: tmp_path / "rates.json")
    monkeypatch.setattr(mcp_config, "get_env_vars", lambda config: {})
    monkeypatch.setattr(mcp_config, "_register", lambda env_vars=None, codex_home=None: True)
    monkeypatch.setattr(
        agents_md,
        "_install_agents_md",
        lambda target="global", codex_home=None: Path(codex_home) / "AGENTS.md",
    )
    monkeypatch.setattr(skills_installer, "install_skills", lambda target_dir=None: [])
    monkeypatch.setattr(
        skills_installer,
        "_configure_skills",
        lambda config_path, skills_root=None: [],
    )
    monkeypatch.setattr(launcher, "_launcher_mode_state", lambda: ("inherit", None))
    # An older Codex. No test asks a real one.
    monkeypatch.setattr(launcher._native_footer, "problem", lambda *a, **kw: "too old")
    # A test never starts Codex to ask for its sign-in.
    monkeypatch.setattr(launcher._native_footer, "sign_in", lambda **kw: "")


@pytest.mark.parametrize("platform_id", ["linux", "darwin", "win32"])
def test_shared_mode_existing_database_launches_on_every_platform(
    monkeypatch, tmp_path, platform_id
):
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    database = tmp_path / "user" / ".codex" / "state_77.sqlite"
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE records (id INTEGER)")
    connection.close()
    if platform_id == "linux" and not Path("/proc/self/stat").exists():
        # This computer has no /proc: keep its own answer for this process.
        identity = sh._proc_identity(os.getpid())
        monkeypatch.setattr(sh, "_proc_identity", lambda *_: identity)
    monkeypatch.setattr(sys, "platform", platform_id)

    assert launcher.main(["--install-only"]) == 0


@pytest.mark.parametrize("writer_failure", [False, True])
def test_display_is_bound_cleaned_up_and_cannot_change_child_exit(
    monkeypatch, tmp_path, writer_failure
):
    from tokenpak.companion.statusline import launch as display
    from tokenpak.status.binding import ENV

    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TMUX", "fixture")
    monkeypatch.setattr(display, "interactive", lambda *args: True)
    calls = []
    writer = object()

    def start_writer(env):
        calls.append(("writer", env[ENV]))
        if writer_failure:
            raise OSError("fixture unavailable")
        return writer

    def start_panel(env):
        calls.append(("panel", env[ENV]))
        return "%88"

    def child(args, env, on_start):
        calls.append(("child", env[ENV]))
        assert any(ENV in arg and json.dumps(env[ENV]) in arg for arg in args)
        return 7, launcher.empty_usage()

    monkeypatch.setattr(display, "start_writer", start_writer)
    monkeypatch.setattr(display, "start_panel", start_panel)
    monkeypatch.setattr(display, "stop_writer", lambda value: calls.append(("stop_writer", value)))
    monkeypatch.setattr(display, "stop_panel", lambda pane, env: calls.append(("stop_panel", pane)))
    monkeypatch.setattr(launcher, "_run_codex_process", child)
    assert launcher.main([]) == 7
    bound = [value for event, value in calls if event in {"writer", "panel", "child"}]
    assert len(set(bound)) == 1
    if os.name != "nt":  # Windows has no such mode bits.
        assert Path(bound[0]).stat().st_mode & 0o777 == 0o700
    assert calls[-2:] == [
        ("stop_panel", None if writer_failure else "%88"),
        ("stop_writer", None if writer_failure else writer),
    ]


def test_default_footer_opens_private_terminal_without_an_extra_flag(monkeypatch, tmp_path):
    from tokenpak.companion.statusline import launch as display
    from tokenpak.companion.statusline import terminal

    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TOKENPAK_STATUS_SURFACE", raising=False)
    monkeypatch.setattr(display, "interactive", lambda *args: True)
    monkeypatch.setattr(launcher.shutil, "which", lambda name: "/fixture/tmux")
    launched = []
    monkeypatch.setattr(
        terminal, "launch", lambda args, parent, **kw: launched.append((args, parent, kw)) or 7
    )
    assert launcher.main(["--model", "chosen"]) == 7
    assert launched[0][0] == ["--model", "chosen"]


PROVIDER = launcher._native_footer.options()[1]


def _footer_launch(monkeypatch, args, *, tmux=False):
    """Start with stand-ins. Returns what happened and the arguments of Codex."""
    from tokenpak.companion.statusline import launch as display
    from tokenpak.companion.statusline import terminal

    events, command = [], []
    monkeypatch.delenv("TOKENPAK_STATUS_SURFACE", raising=False)
    monkeypatch.setenv("TMUX", "fixture") if tmux else monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(display, "interactive", lambda args, client: "exec" not in args)
    monkeypatch.setattr(launcher.shutil, "which", lambda name: "/fixture/tmux")
    monkeypatch.setattr(terminal, "launch", lambda *a, **kw: events.append("terminal") or 0)
    monkeypatch.setattr(display, "start_writer", lambda env: events.append("writer") or "w")
    monkeypatch.setattr(display, "stop_writer", lambda writer: events.append(f"stop {writer}"))
    monkeypatch.setattr(display, "start_panel", lambda env: events.append("panel") or "%1")
    monkeypatch.setattr(display, "stop_panel", lambda panel, env: None)

    def child(argv, env, *, on_start=None):
        command[:] = argv
        assert (env.get("TOKENPAK_CODEX_STATUSLINE") == "1") is (PROVIDER in argv)
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", child)
    assert launcher.main(args) == 0
    return events, command


@pytest.mark.parametrize("tmux", [True, False])
@pytest.mark.parametrize("surface", ["on", "auto", "native"])
def test_codex_draws_the_footer_itself_if_it_can(monkeypatch, tmp_path, capsys, surface, tmux):
    _stub_setup(monkeypatch, tmp_path)
    asked = []

    def problem(args, **options):
        asked.append((args, options))
        return ""

    monkeypatch.setattr(launcher._native_footer, "problem", problem)
    events, command = _footer_launch(
        monkeypatch, [f"--status-surface={surface}", "--foo"], tmux=tmux
    )
    assert events == ["writer", "stop w"]  # No panel, and no terminal of its own.
    assert "panel" not in capsys.readouterr().err
    settings, rest = _mcp_settings(command)
    assert settings["TOKENPAK_CODEX_STATUSLINE"] == "1"
    if MODE == "shared":  # The settings of this launch are between them.
        assert rest[:3] == ["codex", "-c", "tui.terminal_title=[]"] and rest[-1] == "--foo"
        assert rest.count(PROVIDER) == 1 and rest[rest.index(PROVIDER) - 1] == "-c"
    else:
        assert rest == ["codex", "-c", "tui.terminal_title=[]", "-c", PROVIDER, "--foo"]
    ((args, options),) = asked
    assert args == ["--foo"] and options["asked"] is (surface == "native")
    # A new home gets the settings of the user later, so these count.
    assert (options["binary"], options["home"]) == ("codex", tmp_path / "user" / ".codex")


@pytest.mark.parametrize(
    "surface,tmux,expected",
    [
        ("on", False, ["terminal"]),
        ("on", True, ["writer", "panel", "stop w"]),
        ("auto", False, ["stop None"]),
        ("auto", True, ["writer", "panel", "stop w"]),
        ("native", False, ["stop None"]),
        ("native", True, ["stop None"]),
        ("tmux", False, ["terminal"]),
        ("tmux", True, ["writer", "panel", "stop w"]),
        ("off", False, ["stop None"]),
        ("off", True, ["stop None"]),
    ],
)
def test_an_older_codex_has_the_same_footer_as_before(
    monkeypatch, tmp_path, capsys, surface, tmux, expected
):
    _stub_setup(monkeypatch, tmp_path)
    events, command = _footer_launch(monkeypatch, [f"--status-surface={surface}"], tmux=tmux)
    assert events == expected
    assert PROVIDER not in command
    assert ("no footer in Codex: too old" in capsys.readouterr().err) is (surface == "native")


@pytest.mark.parametrize("surface", ["tmux", "off"])
def test_the_choice_of_the_user_counts_before_the_version(monkeypatch, tmp_path, surface):
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(
        launcher._native_footer, "problem", lambda *a, **kw: pytest.fail("not needed")
    )
    events, command = _footer_launch(monkeypatch, [f"--status-surface={surface}"], tmux=True)
    assert PROVIDER not in command and ("panel" in events) is (surface == "tmux")


@needs_private_homes
@pytest.mark.parametrize("surface", ["on", "auto", "native"])
@pytest.mark.parametrize("tmux", [True, False])
def test_without_the_server_there_is_a_reason_and_the_old_panel(
    monkeypatch, tmp_path, capsys, surface, tmux
):
    """For example, if Codex cannot write its settings file."""
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(launcher._native_footer, "problem", lambda *a, **kw: "")
    monkeypatch.setattr(mcp_config, "_register", lambda env_vars=None, codex_home=None: False)
    events, command = _footer_launch(monkeypatch, [f"--status-surface={surface}"], tmux=tmux)
    assert PROVIDER not in command
    panel = tmux and surface != "native"
    assert events == (["writer", "panel", "stop w"] if panel else ["stop None"])
    assert "no footer in Codex: the MCP server" in capsys.readouterr().err


@pytest.mark.parametrize("why", ["exec", "disabled"])
def test_codex_draws_no_footer_without_a_screen(monkeypatch, tmp_path, why):
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(launcher._native_footer, "problem", lambda *a, **kw: "")
    if why == "disabled":
        launcher.CompanionConfig.from_env().enabled = False
    events, command = _footer_launch(monkeypatch, ["exec"] if why == "exec" else [])
    assert events == ["stop None"] and PROVIDER not in command


@pytest.mark.parametrize(
    "args,environ,answer,expected",
    [
        ([], {}, "subscription", "subscription"),
        ([], {}, "api", "api"),
        ([], {}, "", None),
        # The choice of the user counts, and Codex is not asked.
        ([], {"TOKENPAK_CONNECTION": "api"}, None, "api"),
        # A route of the user can pay in another way.
        (["-c", "model_provider=mine"], {}, None, None),
    ],
)
def test_the_footer_knows_how_codex_pays(monkeypatch, tmp_path, args, environ, answer, expected):
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(launcher._native_footer, "problem", lambda *a, **kw: "")
    monkeypatch.delenv("TOKENPAK_CONNECTION", raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    asked = []

    def sign_in(*, binary, home, environ):
        assert answer is not None, "Codex was asked"
        asked.append((binary, home))
        return answer

    monkeypatch.setattr(launcher._native_footer, "sign_in", sign_in)
    _events, command = _footer_launch(monkeypatch, ["--status-surface=native", *args])
    settings, _rest = _mcp_settings(command)
    assert settings.get("TOKENPAK_CONNECTION") == expected
    assert [binary for binary, _ in asked] == ([] if answer is None else ["codex"])


def test_a_home_with_settings_is_the_one_to_ask(monkeypatch, tmp_path):
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "workspace")
    home = sh.select_paths(workspace_dir=tmp_path).home
    home.mkdir(parents=True)
    (home / "config.toml").write_text('model = "x"\n')
    asked = []
    monkeypatch.setattr(
        launcher._native_footer, "problem", lambda args, *, home, **kw: asked.append(home) or ""
    )
    assert launcher._codex_draws_footer([], "on") is True
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "wrong")
    assert launcher._codex_draws_footer([], "on") is False
    assert asked == [home]


@pytest.mark.parametrize("mode", ["off", "auto", "disabled", "missing-tmux"])
def test_footer_opt_out_and_missing_dependency_keep_native_launch(
    monkeypatch, tmp_path, mode, capsys
):
    from tokenpak.companion.statusline import launch as display
    from tokenpak.companion.statusline import terminal

    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TOKENPAK_STATUS_SURFACE", raising=False)
    monkeypatch.setattr(display, "interactive", lambda *args: True)
    monkeypatch.setattr(launcher.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        terminal, "launch", lambda *a, **kw: pytest.fail("unexpected terminal wrapper")
    )
    monkeypatch.setattr(
        display, "start_writer", lambda env: pytest.fail("unexpected footer writer")
    )
    monkeypatch.setattr(
        launcher, "_run_codex_process", lambda *a, **kw: (7, launcher.empty_usage())
    )
    if mode == "disabled":
        launcher.CompanionConfig.from_env().enabled = False
    args = [f"--status-surface={mode}"] if mode in {"off", "auto"} else []
    assert launcher.main(args) == 7
    if mode == "missing-tmux":
        assert "install tmux" in capsys.readouterr().err


def test_parallel_sessions_are_not_gated(monkeypatch, tmp_path):
    """A second session starts while the first still holds the databases.

    Native ``codex`` supports this — its local state is write-ahead-logging
    SQLite, which coordinates concurrent processes.  The launcher must not
    re-impose an exclusivity constraint that Codex itself does not have, so
    it holds an open write transaction here and still expects a clean start.
    """
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    database = tmp_path / "user" / ".codex" / "state_77.sqlite"
    holder = sqlite3.connect(database)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("CREATE TABLE records (id INTEGER)")
    holder.commit()
    # Keep a live writer attached for the whole launch, the exact condition
    # the removed preflight used to refuse on.
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("INSERT INTO records VALUES (1)")
    try:
        assert launcher.main(["--install-only"]) == 0
    finally:
        holder.rollback()
        holder.close()


def test_parallel_sessions_are_not_gated_by_the_lifecycle_lease(monkeypatch, tmp_path):
    """End-to-end guard for the second gate on the same path.

    Removing the database preflight is not sufficient on its own: the
    ``codex.pid`` lifecycle lease is a single slot, and claiming it
    exclusively refused a concurrent shared session with "already claimed by
    PID N" well after the preflight had passed. Hold a live lease on the
    shared home and require ``main()`` to launch anyway.
    """
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    paths = sh.select_paths(mode="shared", workspace_dir=tmp_path)
    held = sh.SessionLease.acquire(paths, session_id="already-running")
    try:
        assert launcher.main(["--install-only"]) == 0
        # The concurrent launch must leave the running session's lease intact.
        assert sh.read_pid_sentinel(paths.pid_sentinel) == held.sentinel
    finally:
        held.release()


def test_launcher_never_opens_codex_databases(monkeypatch, tmp_path):
    """Contention is SQLite's to resolve because the launcher is not a reader.

    This is the invariant that makes skipping the gate correct: if the
    launcher ever starts opening Codex's databases it acquires a stake in
    their lock state and this whole design has to be revisited.
    """
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    (tmp_path / "user" / ".codex" / "state_77.sqlite").write_bytes(b"")
    opened: list[object] = []
    real_connect = sqlite3.connect

    def _tracking_connect(target, *args, **kwargs):
        opened.append(target)
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _tracking_connect)

    assert launcher.main(["--install-only"]) == 0
    assert not [target for target in opened if "state_" in str(target)]


def test_retention_uncertainty_output_is_bounded(capsys, tmp_path):
    """Every uncertain home is preserved; only the report is capped.

    Salvaged from the superseded competing PR, whose diagnosis of the retention
    output was correct and independent of the launch-gate disagreement: one line
    per preserved home buries an ordinary launch once several are uncertain.
    """

    class Cleanup:
        removed = ()
        errors = tuple(f"home-{index}: uncertain" for index in range(5))

    class FakeSessionHome:
        @staticmethod
        def _generated_tokenpak_root(_home):
            return tmp_path

        @staticmethod
        def cleanup_isolated_homes(*_args, **_kwargs):
            return Cleanup()

    class Paths:
        home = tmp_path / "selected"

    launcher._run_isolated_retention(
        FakeSessionHome,
        Paths(),
        phase="pre-launch",
        preserve_home=None,
    )

    error = capsys.readouterr().err
    assert "preserved 5 uncertain home(s)" in error
    assert "home-0" in error and "home-1" in error and "home-2" in error
    assert "home-3" not in error and "home-4" not in error
    assert "... 2 more" in error


def test_invalid_mode_fails_before_any_filesystem_write(monkeypatch, tmp_path):
    _stub_session_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "automatic")

    assert launcher.main([]) == 2
    assert not (tmp_path / "tokenpak-home").exists()


def test_main_install_only_releases_lease(monkeypatch, tmp_path):
    _stub_setup(monkeypatch, tmp_path)
    rc = launcher.main(["--install-only"])
    assert rc == 0
    assert not list((tmp_path / "tokenpak-home").rglob("codex.pid"))


def test_shared_install_preserves_existing_config_and_skips_skill_refs(monkeypatch, tmp_path):
    from tokenpak.companion.codex import skills_installer

    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    config = tmp_path / "user" / ".codex" / "config.toml"
    original = config.read_bytes()
    monkeypatch.setattr(
        skills_installer,
        "_configure_skills",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("shared mode must not mutate config for skill discovery")
        ),
    )

    assert launcher.main(["--install-only"]) == 0
    assert config.read_bytes() == original


def test_shared_install_does_not_mutate_client_home_skills(monkeypatch, tmp_path):
    """Per-launch opt-in (D2b / §B): shared --install-only never writes ~/.agents/skills or deletes ~/.codex/skills."""
    from tokenpak.companion.codex import skills_installer

    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    name = "tokenpak-large-refactor-mode"
    legacy = Path.home() / ".codex" / "skills" / name
    legacy.mkdir(parents=True)
    released = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "codex"
        / "tokenpak-large-refactor-mode-v1.5.1.md"
    )
    legacy_bytes = released.read_bytes().replace(b"\r\n", b"\n")
    (legacy / "SKILL.md").write_bytes(legacy_bytes)
    monkeypatch.setattr(
        skills_installer,
        "install_skills",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("shared --install-only must not write into ~/.agents/skills")
        ),
    )

    assert launcher.main(["--install-only"]) == 0
    canonical = Path.home() / ".agents" / "skills" / name
    assert not canonical.exists()
    assert (legacy / "SKILL.md").read_bytes() == legacy_bytes


@pytest.mark.parametrize("receipt_only", [False, True], ids=["companion", "receipt-only"])
@pytest.mark.parametrize("own", [False, True], ids=["other-terminal", "own-shell"])
def test_uninstall_refuses_beside_a_shared_launch(monkeypatch, tmp_path, capsys, own, receipt_only):
    """That launch writes no ``codex.pid``. It can use the hooks of an older install."""
    from tokenpak.companion import config as companion_config
    from tokenpak.companion.codex import uninstall
    from tokenpak.companion.statusline import launch as display

    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    monkeypatch.setattr(launcher, "_local_proxy_is_healthy", lambda *a, **kw: True)
    monkeypatch.setattr(display, "interactive", lambda *a: True)
    monkeypatch.setattr(companion_config, "journal_read_dirs", lambda: [tmp_path / "journal"])
    monkeypatch.setattr(uninstall, "_remove_mcp_status", lambda _home: "absent")
    monkeypatch.setattr(uninstall, "clean_rates_snapshot", lambda: (False, "absent"))
    monkeypatch.setattr(sh, "_is_own_session", lambda pid: own and pid == os.getpid())
    paths = sh.select_paths("shared", workspace_dir=tmp_path)
    paths.agents.write_text("mine\n", encoding="utf-8")
    other = sh.select_paths("shared", selected_home=tmp_path / "other-home")
    other.home.mkdir()

    def run(selected):
        return uninstall._run_selected(paths=selected, remove_global_skills=False)

    results = []

    def child(_argv, _env, *, on_start=None):
        assert not list(paths.home.glob("*codex.pid*"))
        results.extend([run(paths), run(other)])
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", child)
    args = ["--status-surface=off"]  # Without it, the launch goes on in a real tmux.
    if receipt_only:
        args += ["--receipt-only", "login"]
        receipt = str(tmp_path / "receipt.json")
        assert launcher.main(args, receipt_out=receipt, run_id="r") == 0
        assert not list(tmp_path.rglob("session-*"))
    else:
        assert launcher.main(args) == 0
    assert results == [0 if own else 1, 0]
    refused = f"already claimed by PID {os.getpid()}" in capsys.readouterr().err
    assert refused is not own
    # The note stays after the launch. The process that made it has ended by then.
    monkeypatch.setattr(launcher._launch_lease, "use", lambda _folder: ("ended", os.getpid()))
    assert run(paths) == 0


@pytest.fixture
def older_install(monkeypatch, tmp_path):
    """The shared home with the hooks of an older install, a launch and an uninstall."""
    from tokenpak.companion.codex import hooks, uninstall

    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
    launcher.CompanionConfig.from_env().hooks_enabled = True
    monkeypatch.setattr(uninstall, "_remove_mcp_status", lambda _home: "absent")
    monkeypatch.setattr(sh, "_is_own_session", lambda _pid: False)
    paths = sh.select_paths("shared", workspace_dir=tmp_path)
    hooks._install_hooks(codex_home=paths.home)
    started = []

    def codex(argv, _env, **_kwargs):
        started.append({arg.partition("=")[0] for arg in argv if arg.startswith("hooks.")})
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", codex)

    def launch(*args):
        receipt = str(tmp_path / "receipt.json")
        return launcher.main(list(args) or ["exec", "hi"], receipt_out=receipt, run_id="r")

    def remove():
        return uninstall._run_selected(paths=paths, remove_global_skills=False)

    # What each started Codex got as its own hooks. The older hooks replace all of them.
    return SimpleNamespace(paths=paths, started=started, launch=launch, remove=remove)


@pytest.mark.parametrize("receipt_only", [False, True], ids=["companion", "receipt-only"])
def test_a_launch_during_an_uninstall_waits_for_its_end(older_install, monkeypatch, receipt_only):
    """It counted on the hooks of the older install, and then the uninstall removed them."""
    from tokenpak.companion.codex import uninstall
    from tokenpak.harnesses.codex import _HOOK_EVENTS

    # Set when the launch has seen the uninstall, or when Codex has started without that look.
    came, results = threading.Event(), []
    args = ["--receipt-only", "login"] if receipt_only else ["exec", "hi"]
    other = threading.Thread(target=lambda: results.append(older_install.launch(*args)))
    is_live, codex = sh.sentinel_is_live, launcher._run_codex_process

    def look(record):
        if threading.current_thread() is other:
            came.set()
        return is_live(record)

    def start(*args, **kwargs):
        result = codex(*args, **kwargs)
        came.set()
        return result

    def remove_mcp(_home):  # The uninstall has looked for notes. The hooks are still there.
        other.start()
        assert came.wait(30)
        assert older_install.started == []
        return "absent"

    monkeypatch.setattr(sh, "sentinel_is_live", look)
    monkeypatch.setattr(launcher, "_run_codex_process", start)
    monkeypatch.setattr(uninstall, "_remove_mcp_status", remove_mcp)
    try:
        assert older_install.remove() == 0
    finally:
        other.join(30)
    assert results == [0]
    assert not older_install.paths.hooks.exists()
    own = set() if receipt_only else {f"hooks.{event}" for event in _HOOK_EVENTS}
    assert older_install.started == [own]


def test_an_uninstall_looks_for_notes_after_it_has_the_home(older_install, monkeypatch, capsys):
    came, results, hold = threading.Event(), [], launcher._launch_lease.hold
    other = threading.Thread(target=lambda: results.append(older_install.launch()))
    acquire = sh.SessionLease.acquire

    def note(folder, codex_home=None):
        hold(folder, codex_home)
        if codex_home is not None:
            came.set()

    def acquire_and_wait(*args, **kwargs):
        lease = acquire(*args, **kwargs)
        other.start()
        assert came.wait(30)
        return lease

    monkeypatch.setattr(launcher._launch_lease, "hold", note)
    monkeypatch.setattr(sh.SessionLease, "acquire", acquire_and_wait)
    try:
        assert older_install.remove() == 1
    finally:
        other.join(30)
    assert f"already claimed by PID {os.getpid()}" in capsys.readouterr().err
    assert results == [0]
    # The launch counts on the older hooks, and they are still there.
    assert older_install.started == [set()]
    assert older_install.paths.hooks.exists()
    assert not older_install.paths.pid_sentinel.exists()


def test_a_launch_waits_only_for_an_uninstall_that_runs(older_install, monkeypatch, capsys):
    script = (
        "import sys; from pathlib import Path; "
        "from tokenpak.companion.codex import session_home as sh; "
        "paths = sh.select_paths('shared', selected_home=Path(sys.argv[1])); "
        "lease = sh.SessionLease.acquire(paths, session_id=sys.argv[2]); "
        "print('in', flush=True); input()"
    )
    monkeypatch.setattr(launcher, "_UNINSTALL_WAIT_S", 0.1, raising=False)
    home = older_install.paths.home
    for session, refused in (("another", False), ("uninstall", True)):
        with subprocess.Popen(
            [sys.executable, "-c", script, str(home), session],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, "PYTHONPATH": str(Path(launcher.__file__).parents[3])},
        ) as program:
            try:
                assert program.stdout.readline() == "in\n"
                for args in ([], ["--receipt-only", "login"]):
                    assert older_install.launch(*args) == int(refused)
                    message = f"works in {home}. Start Codex again"
                    assert (message in capsys.readouterr().err) is refused
            finally:
                program.kill()
        # Its record is still there, but the process is not.
        assert sh.read_pid_sentinel(older_install.paths.pid_sentinel).session_id == session
        assert older_install.launch() == 0
        older_install.paths.pid_sentinel.unlink()
    assert len(older_install.started) == 4


@pytest.mark.parametrize("kind", ["companion", "receipt-only", "windows"])
def test_a_codex_that_outlives_its_launcher_keeps_the_hooks(older_install, tmp_path, capsys, kind):
    """Only the launcher was ended. A real process stands in for Codex and lives on."""
    from tokenpak.platform import process

    script = """
import os, subprocess, sys
from pathlib import Path
from tokenpak.companion.codex import launcher, windows_launcher

class Program(subprocess.Popen):
    def __init__(self, command, **options):
        self.codex = Path(command[0]).stem == "codex"
        if self.codex:
            command = [sys.executable, "-c", "import sys; sys.stdin.read()"]
        super().__init__(command, **options)

    def wait(self, *args, **kwargs):
        if self.codex:  # The launcher has done all that it does after the start.
            print("started", os.getpid(), self.pid, flush=True)
        return super().wait(*args, **kwargs)

subprocess.Popen = Program
launcher._local_proxy_is_healthy = lambda *a, **kw: False
windows_launcher._endpoint.bounded_call = lambda *a: True
windows_launcher._has_mcp_server = lambda *a: True
kind, receipt = sys.argv[1:]
if kind == "windows":
    sys.exit(windows_launcher.main(["exec", "hi"]))
args = ["--receipt-only", "login"] if kind == "receipt-only" else ["exec", "hi"]
sys.exit(launcher.main(args, receipt_out=receipt, run_id="r"))
"""
    binary = tmp_path / "codex.exe"
    binary.write_text("not executed", encoding="utf-8")
    program = subprocess.Popen(
        [sys.executable, "-c", script, kind, str(tmp_path / "receipt.json")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(launcher.__file__).parents[3]),
            "TOKENPAK_CODEX_BINARY": str(binary),
        },
    )
    with program:
        try:
            word, started_by, codex = program.stdout.readline().split()
            assert word == "started"
            os.kill(int(started_by), getattr(signal, "SIGKILL", signal.SIGTERM))
            program.wait(30)
            assert process.pid_alive(int(codex))
            assert older_install.remove() == 1
            assert f"already claimed by PID {codex}" in capsys.readouterr().err
            assert older_install.paths.hooks.exists()
        finally:
            program.kill()
            program.stdin.close()  # The stand-in ends with its input.
    deadline = time.monotonic() + 30
    while process.pid_alive(int(codex)) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert older_install.remove() == 0
    assert not older_install.paths.hooks.exists()


def test_receipt_only_launch_starts_without_a_place_for_its_note(monkeypatch, tmp_path):
    _stub_session_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "file"))
    (tmp_path / "file").write_text("no folder", encoding="utf-8")
    started = []

    def run(argv, _env, **_kwargs):
        started.append(argv)
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", run)
    receipt = str(tmp_path / "receipt.json")
    assert launcher.main(["--receipt-only", "login"], receipt_out=receipt, run_id="r") == 0
    assert started == [["codex", "login"]]


def test_shared_per_launch_writes_nothing_to_codex_home_and_uses_oauth_safe_route(
    monkeypatch, tmp_path
):
    """Normal shared launch uses D2b -c overrides with zero writes to CODEX_HOME or ~/.agents."""
    from tokenpak.companion.statusline import launch as display

    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    monkeypatch.setattr(launcher, "_local_proxy_is_healthy", lambda *a, **kw: True)
    monkeypatch.setattr(display, "interactive", lambda *a: True)
    launcher.CompanionConfig.from_env().hooks_enabled = True

    codex_home = tmp_path / "user" / ".codex"
    before = {
        str(p.relative_to(codex_home)): p.read_bytes()
        for p in sorted(codex_home.rglob("*"))
        if p.is_file()
    }
    captured = {}

    def _fake_run(argv, env, *, on_start=None):
        captured["argv"] = list(argv)
        captured["env"] = dict(env)
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", _fake_run)
    assert launcher.main(["--status-surface=off", "--model", "gpt-5"]) == 0

    after = {
        str(p.relative_to(codex_home)): p.read_bytes()
        for p in sorted(codex_home.rglob("*"))
        if p.is_file()
    }
    assert after == before
    assert not (codex_home / "codex.pid").exists()
    assert not (codex_home / "hooks.state").exists()
    assert not (codex_home / "hooks.json").exists()
    assert not (codex_home / "AGENTS.md").exists()
    assert not (tmp_path / "user" / ".agents").exists()

    joined = " ".join(captured["argv"])
    assert "--no-daemon" in captured["argv"]
    assert 'model_provider="tokenpak"' in joined
    assert "model_providers.tokenpak.requires_openai_auth=true" in joined
    assert "model_providers.tokenpak.supports_websockets=false" in joined
    assert 'env_key="OPENAI_API_KEY"' not in joined
    assert "features.codex_hooks=true" in joined
    for ev in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
        assert f"hooks.{ev}=" in joined
    assert "developer_instructions" not in joined
    assert captured["env"]["TOKENPAK_CODEX_RULES_VIA_HOOK"] == "1"
    assert captured["env"]["TOKENPAK_CODEX_LAUNCH_MODE"] == "per_launch"


def test_main_supervises_when_preflight_clear(monkeypatch, tmp_path, capsys):
    _stub_setup(monkeypatch, tmp_path)
    captured = {}

    def _fake_run(argv, env, *, on_start=None):
        captured["argv"] = argv
        captured["env"] = env
        assert on_start is not None
        on_start(os.getpid())
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", _fake_run)
    assert launcher.main([]) == 0
    assert captured["argv"][0] == "codex"
    _assert_home(captured["env"], tmp_path)
    assert not list((tmp_path / "tokenpak-home").rglob("codex.pid"))
    stderr = capsys.readouterr().err
    for label in (
        "session mode:",
        "workspace:",
        "CODEX_HOME:",
        "source home:",
        "config:",
        "auth:",
        "MCP config:",
        "hooks:",
        "AGENTS.md:",
        "skills:",
        "PID sentinel:",
    ):
        assert label in stderr


@pytest.mark.parametrize("mode", ["shared", *PRIVATE_MODES])
def test_retention_sweep_precedes_selected_home_creation_for_every_mode(
    monkeypatch, tmp_path, mode
):
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", mode)
    events: list[str] = []

    class Cleanup:
        removed = ()
        errors = ()

    def cleanup(*_args, preserve_home=None, **_kwargs):
        events.append("cleanup")
        if mode in {"workspace", "isolated"}:
            assert preserve_home is not None
            assert not Path(preserve_home).exists()
        return Cleanup()

    def refuse(paths):
        events.append("acquire")
        raise RuntimeError("stop after ordering assertion")

    monkeypatch.setattr(sh, "cleanup_isolated_homes", cleanup)
    monkeypatch.setattr(sh.SessionLease, "acquire", staticmethod(refuse))

    if mode == "shared":
        # Shared mode never writes a PID lease inside ~/.codex, while still running retention.
        assert launcher.main(["--install-only"]) == 0
        assert events == ["cleanup"]
    else:
        assert launcher.main(["--install-only"]) == 1
        assert events == ["cleanup", "acquire"]


@needs_private_homes
@pytest.mark.parametrize("mode", ["shared", "workspace"])
def test_switching_modes_runs_retention_without_another_isolated_launch(
    monkeypatch, tmp_path, mode
):
    _stub_setup(monkeypatch, tmp_path)
    source = tmp_path / "user" / ".codex"
    tokenpak_home = tmp_path / "tokenpak-home"
    orphan = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id=f"orphan-before-{mode}",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(orphan)
    old = time.time() - sh.RETENTION_MAX_AGE_S - 60
    os.utime(orphan.home, (old, old))
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", mode)

    assert launcher.main(["--install-only"]) == 0
    assert not orphan.home.exists()


@needs_private_homes
def test_storage_pressure_sweep_precedes_failed_provision_retry(monkeypatch, tmp_path):
    _stub_setup(monkeypatch, tmp_path)
    source = tmp_path / "user" / ".codex"
    tokenpak_home = tmp_path / "tokenpak-home"
    orphan = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="pressure-orphan",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(orphan)
    old = time.time() - 300
    os.utime(orphan.home, (old, old))
    original = sh.provision
    calls = 0

    def no_space(paths, *, home_fd=None):
        nonlocal calls
        calls += 1
        if paths == orphan:
            return original(paths, home_fd=home_fd)
        raise OSError(errno.ENOSPC, "injected storage pressure")

    monkeypatch.setattr(sh, "provision", no_space)

    assert launcher.main(["--install-only"]) == 1
    assert calls == 2
    assert not orphan.home.exists()


@needs_private_homes
def test_storage_pressure_during_home_creation_sweeps_and_retries_once(monkeypatch, tmp_path):
    _stub_setup(monkeypatch, tmp_path)
    source = tmp_path / "user" / ".codex"
    tokenpak_home = tmp_path / "tokenpak-home"
    orphan = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="acquire-pressure-orphan",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(orphan)
    old = time.time() - 300
    os.utime(orphan.home, (old, old))
    original_acquire = sh.SessionLease.acquire
    calls = 0

    def acquire(paths):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError(errno.EDQUOT, "injected selected-home quota pressure")
        return original_acquire(paths)

    monkeypatch.setattr(sh.SessionLease, "acquire", staticmethod(acquire))

    assert launcher.main(["--install-only"]) == 0
    assert calls == 2
    assert not orphan.home.exists()


@needs_private_homes
def test_shared_mode_pre_sweep_recovers_receipted_quarantine(monkeypatch, tmp_path):
    _stub_setup(monkeypatch, tmp_path)
    source = tmp_path / "user" / ".codex"
    tokenpak_home = tmp_path / "tokenpak-home"
    orphan = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="quarantine-before-shared",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(orphan)
    old = time.time() - 300
    os.utime(orphan.home, (old, old))
    original_remove = sh._remove_tree_contents_at

    def fail_once(*_args, **_kwargs):
        raise sh.HomeInUseError("injected resumable quarantine")

    monkeypatch.setattr(sh, "_remove_tree_contents_at", fail_once)
    failed = sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)
    assert failed.errors and "injected resumable quarantine" in failed.errors[0]
    root = sh.sessions_root(tokenpak_home)
    assert any(path.name.startswith(sh._RETENTION_QUARANTINE_PREFIX) for path in root.iterdir())

    monkeypatch.setattr(sh, "_remove_tree_contents_at", original_remove)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")

    assert launcher.main(["--install-only"]) == 0
    assert not any(path.name.startswith(sh._RETENTION_QUARANTINE_PREFIX) for path in root.iterdir())
    assert '"action": "completed"' in (root / sh._RETENTION_RECEIPT_NAME).read_text(
        encoding="utf-8"
    )


@needs_private_homes
def test_post_session_sweep_removes_orphan_created_during_last_child(monkeypatch, tmp_path):
    _stub_setup(monkeypatch, tmp_path)
    source = tmp_path / "user" / ".codex"
    tokenpak_home = tmp_path / "tokenpak-home"
    created: list[sh.SessionPaths] = []

    def fake_run(_argv, _env, *, on_start=None):
        assert on_start is not None
        on_start(os.getpid())
        orphan = sh.select_paths(
            "isolated",
            workspace_dir=tmp_path,
            session_id="created-during-final-child",
            tokenpak_home=tokenpak_home,
            source_home=source,
        )
        sh.provision(orphan)
        old = time.time() - sh.RETENTION_MAX_AGE_S - 60
        os.utime(orphan.home, (old, old))
        created.append(orphan)
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", fake_run)

    assert launcher.main([]) == 0
    assert len(created) == 1
    assert not created[0].home.exists()


@needs_private_homes
def test_retention_failure_never_masks_child_exit_code(monkeypatch, tmp_path):
    _stub_setup(monkeypatch, tmp_path)
    calls = 0

    def broken_cleanup(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise KeyError("malformed governed-cleanup metadata")

    def fake_run(_argv, _env, *, on_start=None):
        assert on_start is not None
        on_start(os.getpid())
        return 7, launcher.empty_usage()

    monkeypatch.setattr(sh, "cleanup_isolated_homes", broken_cleanup)
    monkeypatch.setattr(launcher, "_run_codex_process", fake_run)

    assert launcher.main([]) == 7
    assert calls == 3


@needs_private_homes
def test_sentinel_release_failure_never_masks_child_exit_code(monkeypatch, tmp_path, capsys):
    _stub_setup(monkeypatch, tmp_path)

    def fake_run(_argv, _env, *, on_start=None):
        assert on_start is not None
        on_start(os.getpid())
        return 7, launcher.empty_usage()

    def preserve_sentinel(_self):
        _self._released = True
        if _self.home_fd is not None:
            os.close(_self.home_fd)
            _self.home_fd = None
        raise RuntimeError("injected exact-owner cleanup failure")

    monkeypatch.setattr(launcher, "_run_codex_process", fake_run)
    monkeypatch.setattr(sh.SessionLease, "release", preserve_sentinel)

    assert launcher.main([]) == 7
    assert "PID sentinel cleanup preserved for inspection" in capsys.readouterr().err


@needs_private_homes
def test_launcher_live_child_transfer_temp_is_preserved_during_concurrent_retention(
    monkeypatch, tmp_path
):
    user_home = tmp_path / "user"
    source = user_home / ".codex"
    source.mkdir(parents=True)
    tokenpak_home = tmp_path / "tokenpak-home"
    monkeypatch.setenv("HOME", str(user_home))
    paths = sh.select_paths(
        "isolated",
        workspace_dir=tmp_path,
        session_id="concurrent-live-handoff",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    sh.provision(paths)
    lease = sh.SessionLease.acquire(paths, session_id="concurrent-live-handoff")
    lease.begin_transfer()
    dead_parent = sh.PidSentinel(
        schema="tokenpak.codex.pid.v1",
        pid=2_000_000_000,
        start_time_ticks=1,
        session_id=lease.sentinel.session_id,
        mode="isolated",
        home=str(paths.home.resolve()),
    )
    paths.pid_sentinel.write_text(json.dumps(dead_parent.__dict__) + "\n", encoding="utf-8")
    paths.pid_sentinel.chmod(0o600)
    lease.sentinel = dead_parent

    transfer_temp_ready = threading.Event()
    allow_transfer = threading.Event()
    cleanup_done = threading.Event()
    release_child = tmp_path / "release-child"
    original_replace = sh.os.replace
    child_temp: list[tuple[str, sh.PidSentinel]] = []
    launch_results: list[tuple[int, dict[str, int | None]]] = []
    cleanup_results: list[sh._CleanupResult] = []
    errors: list[BaseException] = []

    def paused_replace(src, dst, *args, **kwargs):
        if isinstance(src, str) and sh._SENTINEL_TEMP_RE.fullmatch(src):
            candidate = sh.read_pid_sentinel(Path(src), dir_fd=lease.home_fd)
            assert candidate is not None
            child_temp.append((src, candidate))
            transfer_temp_ready.set()
            if not allow_transfer.wait(5):
                raise RuntimeError("timed out waiting for concurrent retention")
        return original_replace(src, dst, *args, **kwargs)

    def run_launcher_child() -> None:
        code = (
            "import pathlib,time\n"
            f"flag=pathlib.Path({str(release_child)!r})\n"
            "deadline=time.time()+10\n"
            "while not flag.exists() and time.time()<deadline: time.sleep(0.01)\n"
        )
        try:
            launch_results.append(
                launcher._run_codex_process(
                    [sys.executable, "-c", code],
                    os.environ.copy(),
                    on_start=lease.transfer_to,
                )
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    def cleanup() -> None:
        try:
            cleanup_results.append(
                sh.cleanup_isolated_homes(tokenpak_home, remove_all_orphans=True)
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)
        finally:
            cleanup_done.set()

    monkeypatch.setattr(sh.os, "replace", paused_replace)
    launch_thread = threading.Thread(target=run_launcher_child)
    cleanup_thread = threading.Thread(target=cleanup)
    try:
        launch_thread.start()
        assert transfer_temp_ready.wait(5)
        assert sh.read_pid_sentinel(paths.pid_sentinel) == dead_parent
        assert child_temp and sh.sentinel_is_live(child_temp[0][1], expected_home=paths.home)
        assert not list(paths.home.glob("*.sqlite*"))

        cleanup_thread.start()
        assert not cleanup_done.wait(0.1)
        allow_transfer.set()
        cleanup_thread.join(10)
        assert not cleanup_thread.is_alive()
        assert cleanup_results and cleanup_results[0].removed == ()
        assert paths.home.is_dir()
        current = sh.read_pid_sentinel(paths.pid_sentinel)
        assert current is not None and current.pid == child_temp[0][1].pid
    finally:
        allow_transfer.set()
        release_child.touch()
        launch_thread.join(15)
        if cleanup_thread.is_alive():
            cleanup_thread.join(15)
        lease.release()

    assert errors == []
    assert launch_results and launch_results[0][0] == 0


def _mcp_settings(argv):
    """The settings for the companion MCP server, and the other arguments."""
    table = f"mcp_servers.{SERVER_NAME}.env."
    settings, rest = {}, []
    words = iter(argv)
    for word in words:
        value = next(words) if word == "-c" else ""
        if value.startswith(table):
            key, _, text = value.partition("=")
            settings[key.removeprefix(table)] = json.loads(text)
        else:
            rest += [word, value] if word == "-c" else [word]
    return settings, rest


def _launch(monkeypatch, args):
    captured = {}

    def _fake_run(argv, env, *, on_start=None):
        captured.update(argv=list(argv), env=dict(env))
        on_start(os.getpid())
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", _fake_run)
    assert launcher.main(args) == 0
    return captured["argv"], captured["env"]


@pytest.mark.parametrize("healthy", [True, False])
def test_every_launch_gives_the_server_the_settings_of_today(monkeypatch, tmp_path, healthy):
    """Also in a home where an older budget is stored for the server."""
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(launcher, "_local_proxy_is_healthy", lambda *a, **kw: healthy)
    monkeypatch.setenv("TOKENPAK_FOOTER_PRESET", "minimal")
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:8123/")
    monkeypatch.setenv("TOKENPAK_FORECAST_ROUTING", "direct")  # Of an outer session.
    argv, env = _launch(monkeypatch, ["--foo"])
    settings, rest = _mcp_settings(argv)
    assert settings == {
        "TOKENPAK_COMPANION_SESSION_DIR": env["TOKENPAK_COMPANION_SESSION_DIR"],
        "TOKENPAK_SESSION_DIR": env["TOKENPAK_COMPANION_SESSION_DIR"],
        "TOKENPAK_COMPANION_JOURNAL_DIR": "",
        "TOKENPAK_COMPANION_PROFILE": "balanced",
        "TOKENPAK_COMPANION_BUDGET": "0",
        "TOKENPAK_PROXY_URL": "http://127.0.0.1:8123",
        "TOKENPAK_HOME": str(tmp_path / "tokenpak-home"),
        "TOKENPAK_FOOTER_PRESET": "minimal",
        "TOKENPAK_FORECAST_ROUTING": "proxy" if healthy else "unknown",
    }
    assert rest[-1] == "--foo"


@pytest.mark.parametrize("journal", ["", "own"])
def test_the_budget_and_the_profile_of_the_user_reach_the_server(monkeypatch, tmp_path, journal):
    config = launcher.CompanionConfig.from_env
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(launcher.CompanionConfig, "from_env", config)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "5")
    monkeypatch.setenv("TOKENPAK_COMPANION_PROFILE", "lean")
    chosen = str(tmp_path / journal) if journal else ""
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", chosen)
    settings, _ = _mcp_settings(_launch(monkeypatch, ["--foo"])[0])
    assert settings["TOKENPAK_COMPANION_BUDGET"] == "5.0"
    assert settings["TOKENPAK_COMPANION_PROFILE"] == "lean"
    assert settings["TOKENPAK_COMPANION_JOURNAL_DIR"] == chosen


def test_a_setting_of_the_user_stays(monkeypatch, tmp_path):
    _stub_setup(monkeypatch, tmp_path)
    mine = f'mcp_servers.{SERVER_NAME}.env.TOKENPAK_COMPANION_BUDGET="9"'
    argv, _ = _launch(monkeypatch, ["-c", mine, "--foo"])
    assert argv[-3:] == ["-c", mine, "--foo"]
    assert sum("TOKENPAK_COMPANION_BUDGET" in word for word in argv) == 1


@needs_private_homes
def test_codex_starts_without_the_server(monkeypatch, tmp_path):
    """Codex refuses a server that has settings but no command."""
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(mcp_config, "_register", lambda env_vars=None, codex_home=None: False)
    argv, _ = _launch(monkeypatch, ["--foo"])
    assert argv == ["codex", "--foo"]


def test_main_applies_launcher_default_before_launch(monkeypatch, tmp_path, capsys):
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(
        launcher,
        "_launcher_mode_state",
        lambda: ("sandbox-bypass", None),
    )
    captured = {}

    def _fake_run(argv, env, *, on_start=None):
        captured["argv"] = list(argv)
        captured["env"] = dict(env)
        assert on_start is not None
        on_start(os.getpid())
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", _fake_run)
    assert launcher.main(["--foo"]) == 0
    settings, rest = _mcp_settings(captured["argv"])
    assert (
        settings["TOKENPAK_COMPANION_SESSION_DIR"]
        == (captured["env"]["TOKENPAK_COMPANION_SESSION_DIR"])
    )
    assert rest[0] == "codex" and rest[-3:] == ["--sandbox", "danger-full-access", "--foo"]
    assert MODE == "shared" or len(rest) == 4
    stderr = capsys.readouterr().err
    assert "codex launcher mode sandbox-bypass active" in stderr
    assert "--sandbox danger-full-access" in stderr


# ── explicit no-body accounting receipt mode ───────────────────────────


def test_codex_parser_accepts_receipt_and_run_id_before_forwarded_args():
    parser = _cli_core.build_parser()
    ns = parser.parse_args(
        [
            "codex",
            "--receipt-out",
            "/tmp/receipt.json",
            "--run-id",
            "run_codex_smoke",
            "exec",
            "--version",
        ]
    )
    assert ns.receipt_out == "/tmp/receipt.json"
    assert ns.run_id == "run_codex_smoke"
    assert ns.args == ["exec", "--version"]


def test_codex_parser_accepts_receipt_only_before_forwarded_args():
    parser = _cli_core.build_parser()
    ns = parser.parse_args(
        [
            "codex",
            "--receipt-only",
            "--receipt-out",
            "/tmp/receipt.json",
            "--run-id",
            "run_codex_smoke",
            "exec",
            "--version",
        ]
    )
    assert ns.receipt_only is True
    assert ns.receipt_out == "/tmp/receipt.json"
    assert ns.run_id == "run_codex_smoke"
    assert ns.args == ["exec", "--version"]


def test_codex_accounting_flags_are_stripped_from_forwarded_args():
    forwarded, receipt_out, run_id = _cli_core._extract_codex_accounting_flags(
        [
            "exec",
            "--model",
            "gpt-5.5",
            "--receipt-out=/tmp/receipt.json",
            "--run-id",
            "run_after_subcommand",
            "prompt body",
        ]
    )
    assert receipt_out == "/tmp/receipt.json"
    assert run_id == "run_after_subcommand"
    assert forwarded == ["exec", "--model", "gpt-5.5", "prompt body"]


def test_codex_a_prompt_behind_the_separator_is_no_flag_of_tokenpak():
    prompts = ["--run-id=private", "--receipt-out=file", "--receipt-only", "--budget=5"]
    for prompt in [*prompts, "--install-only"]:
        ns = _cli_core._codex_namespace_from_tail(
            ["--receipt-out", "out.json", "exec", "--run-id", "normal", "--", prompt]
        )
        assert ns.args == ["exec", "--", prompt]
        assert (ns.receipt_out, ns.run_id) == ("out.json", "normal")
        assert (ns.receipt_only, ns.budget, ns.install_only) == (False, None, False)
        assert _cli_core._extract_codex_accounting_flags(["--", prompt])[0] == ["--", prompt]


def test_codex_receipt_only_flag_is_stripped_from_forwarded_args():
    forwarded, receipt_only = _cli_core._extract_codex_receipt_only_flag(
        ["exec", "--receipt-only", "--version"]
    )
    assert receipt_only is True
    assert forwarded == ["exec", "--version"]


def test_codex_manual_namespace_preserves_native_flag_first_invocation():
    ns = _cli_core._codex_namespace_from_tail(
        [
            "--receipt-out",
            "/tmp/receipt.json",
            "--run-id",
            "run_flag_first",
            "--version",
        ]
    )
    assert ns.receipt_out == "/tmp/receipt.json"
    assert ns.run_id == "run_flag_first"
    assert ns.args == ["--version"]


def test_codex_manual_namespace_preserves_receipt_only_flag():
    ns = _cli_core._codex_namespace_from_tail(
        [
            "--receipt-out",
            "/tmp/receipt.json",
            "--run-id",
            "run_flag_first",
            "--receipt-only",
            "--version",
        ]
    )
    assert ns.receipt_only is True
    assert ns.receipt_out == "/tmp/receipt.json"
    assert ns.run_id == "run_flag_first"
    assert ns.args == ["--version"]


@pytest.mark.parametrize("prompt", ["--receipt-only", "--install-only", "--run-id=private"])
def test_a_prompt_behind_the_separator_keeps_the_budget_and_the_hooks(
    monkeypatch, tmp_path, prompt
):
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(launcher, "_fleet_state_enabled", lambda: False)
    monkeypatch.setattr(_cli_core, "_require_companion_client", lambda _name: None)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "9")
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    launcher.CompanionConfig.from_env().hooks_enabled = True
    children = []

    def _fake_run(argv, env, *, on_start=None):
        children.append((list(argv), dict(env or {})))
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", _fake_run)
    receipt = tmp_path / "receipt.json"
    args = ["--budget", "1", "--receipt-out", str(receipt), "--run-id", "demo", "--", prompt]
    with pytest.raises(SystemExit) as done:
        _cli_core.cmd_codex(_cli_core._codex_namespace_from_tail(args))
    assert done.value.code == 0
    [(argv, env)] = children
    assert argv[-2:] == ["--", prompt]
    assert float(env["TOKENPAK_COMPANION_BUDGET"]) == 1
    assert any(word.startswith("hooks.UserPromptSubmit=") for word in argv)
    assert json.loads(receipt.read_text(encoding="utf-8"))["run_id"] == "demo"
    assert prompt not in receipt.read_text(encoding="utf-8")


def test_main_receipt_mode_runs_child_and_writes_no_body_receipt(monkeypatch, tmp_path):
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(launcher, "_fleet_state_enabled", lambda: False)
    captured = {}

    def _fake_run(argv, env, *, on_start=None):
        captured["argv"] = list(argv)
        captured["env"] = dict(env or {})
        assert on_start is not None
        on_start(os.getpid())
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", _fake_run)

    receipt_path = tmp_path / "receipt.json"
    prompt_body = "BODY_SENTINEL_PROMPT_MUST_NOT_BE_STORED"
    rc = launcher.main(
        ["exec", "-m", "gpt-5.5", prompt_body],
        receipt_out=str(receipt_path),
        run_id="run_receipt_test",
    )

    assert rc == 0
    settings, rest = _mcp_settings(captured["argv"])
    assert (
        settings["TOKENPAK_COMPANION_SESSION_DIR"]
        == (captured["env"]["TOKENPAK_COMPANION_SESSION_DIR"])
    )
    assert rest[0] == "codex" and rest[-4:] == ["exec", "-m", "gpt-5.5", prompt_body]
    assert MODE == "shared" or len(rest) == 5
    assert captured["env"]["TOKENPAK_CODEX_RUN_ID"] == "run_receipt_test"
    assert captured["env"]["TOKENPAK_CODEX_RECEIPT_OUT"] == str(receipt_path)

    raw = receipt_path.read_text(encoding="utf-8")
    assert prompt_body not in raw
    receipt = json.loads(raw)
    assert receipt["schema"] == "tokenpak.codex.accounting_receipt.v1"
    assert receipt["run_id"] == "run_receipt_test"
    assert receipt["command"]["model"] == "gpt-5.5"
    assert receipt["command"]["argv_redacted"] == [
        "codex",
        *["-c", "<redacted-value>"] * captured["argv"].count("-c"),
        "exec",
        "-m",
        "gpt-5.5",
        "<redacted-positional>",
    ]
    assert receipt["privacy"]["prompt_body_stored"] is False
    assert receipt["privacy"]["completion_body_stored"] is False
    assert receipt["privacy"]["stdout_stored"] is False
    assert receipt["privacy"]["stderr_stored"] is False
    assert receipt["attribution"]["tokenpak_mechanism_active"] is True


@pytest.mark.parametrize("value", ["1", "typo"])
@pytest.mark.parametrize(
    ("mode", "args"),
    [
        ("shared", ["--receipt-only", "exec", "hi"]),
        ("isolated", ["exec", "hi"]),
        ("workspace", ["exec", "hi"]),
    ],
)
def test_a_required_guard_refuses_launches_that_cannot_enforce_it(
    monkeypatch, tmp_path, capsys, mode, args, value
):
    _stub_session_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", mode)
    monkeypatch.setenv("TOKENPAK_CODEX_REQUIRE_GUARD", value)

    def never(*_args, **_kwargs):
        raise AssertionError("Codex must not start")

    monkeypatch.setattr(launcher, "_run_codex_process", never)
    receipt = tmp_path / "receipt.json"
    assert launcher.main(args, receipt_out=str(receipt), run_id="run_guard") == 2
    no_mode = os.name == "nt" and mode != "shared"  # Windows refuses the mode before the guard.
    reason = "does not work on Windows" if no_mode else "TOKENPAK_CODEX_REQUIRE_GUARD"
    assert reason in capsys.readouterr().err
    assert not receipt.exists()


@pytest.mark.parametrize("receipt_only", [False, True])
@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["exec", "--", "- SECRET words"], ["exec", "--", "<redacted-positional>"]),
        (["exec", "--", "-m", "SECRET"], ["exec", "--", "<redacted-positional>"]),
        (["exec", "--", "--model=SECRET"], ["exec", "--", "<redacted-positional>"]),
        (["exec", "- SECRET words"], ["exec", "- <redacted-value>"]),
        (["exec", "--SECRET words"], ["exec", "<redacted-value>"]),
        (["exec", "-ckey=SECRET", "hi"], ["exec", "-c<redacted-value>", "<redacted-positional>"]),
    ],
)
def test_no_receipt_stores_text_that_looks_like_an_option(
    monkeypatch, tmp_path, args, expected, receipt_only
):
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    monkeypatch.setattr(
        launcher, "_run_codex_process", lambda *a, **kw: (0, launcher.empty_usage())
    )
    receipt = tmp_path / "receipt.json"
    launch = ["--receipt-only", *args] if receipt_only else args
    assert launcher.main(launch, receipt_out=str(receipt), run_id="run_text") == 0
    raw = receipt.read_text(encoding="utf-8")
    assert "SECRET" not in raw
    command = json.loads(raw)["command"]
    assert command["argv_redacted"][-len(expected) :] == expected
    assert command["model"] is None


@pytest.mark.parametrize("args", [["login"], ["--receipt-only", "login"]])
@pytest.mark.parametrize("named", [False, True])
def test_shared_launch_names_a_missing_codex_home_only_if_the_user_did(
    monkeypatch, tmp_path, args, named
):
    """Codex creates its default home, and refuses a CODEX_HOME that does not exist."""
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    home = tmp_path / "user" / ".codex"
    shutil.rmtree(home, ignore_errors=True)
    if named:
        monkeypatch.setenv("CODEX_HOME", str(home))
    seen = {}

    def run(argv, env, **_kwargs):
        seen.update(env)
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", run)
    receipt = str(tmp_path / "receipt.json")
    assert launcher.main(list(args), receipt_out=receipt, run_id="run_home") == 0
    assert seen.get("CODEX_HOME") == (str(home) if named else None)
    assert not home.exists()


@needs_private_homes
@pytest.mark.parametrize("mode", ["isolated", "workspace"])
def test_selected_home_setup_installs_the_skills_its_doctor_requires(monkeypatch, tmp_path, mode):
    from tokenpak.companion.codex import doctor, skills_installer

    install, configure = skills_installer.install_skills, skills_installer._configure_skills
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(skills_installer, "install_skills", install)
    monkeypatch.setattr(skills_installer, "_configure_skills", configure)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", mode)
    receipt = tmp_path / "receipt.json"
    assert launcher.main(["--install-only"], receipt_out=str(receipt), run_id="run_skills") == 0
    setup = json.loads(receipt.read_text(encoding="utf-8"))["tokenpak_setup"]
    names = skills_installer.bundled_skill_names()
    assert names and setup["skills_installed_count"] == len(names)
    home = doctor._ACTIVE_CODEX_HOME.set(Path(setup["codex_home"]))
    active_mode = doctor._ACTIVE_SESSION_MODE.set(mode)
    try:
        assert doctor.check_skills_installed()[0] is True
        assert doctor._check_skills_config()[0] is True
    finally:
        doctor._ACTIVE_SESSION_MODE.reset(active_mode)
        doctor._ACTIVE_CODEX_HOME.reset(home)


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("mode", ["shared", *PRIVATE_MODES])
def test_each_launch_keeps_a_table_that_codex_put_between_our_markers(
    monkeypatch, tmp_path, mode, newline
):
    from tokenpak.companion.codex import skills_installer

    install, configure = skills_installer.install_skills, skills_installer._configure_skills
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(skills_installer, "install_skills", install)
    monkeypatch.setattr(skills_installer, "_configure_skills", configure)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", mode)
    config = tmp_path / "user" / ".codex" / "config.toml"
    install()
    config.write_bytes(f'model = "gpt-test"{newline}'.encode())
    configure(config)
    table = (
        '\n[mcp_servers.demo]\ncommand = "echo"\n\n[projects."example"]\ntrust_level = "trusted"\n'
    )
    table = table.replace("\n", newline)
    marker = skills_installer._SKILLS_CONFIG_END
    content = config.read_bytes().decode()
    config.write_bytes(content.replace(marker, table + marker).encode())
    source = config.read_bytes()
    receipt = tmp_path / "receipt.json"
    for run in range(3):
        arguments = {"receipt_out": str(receipt), "run_id": f"run_{run}"}
        assert launcher.main(["--install-only"], **arguments) == 0
        setup = json.loads(receipt.read_text(encoding="utf-8"))["tokenpak_setup"]
        used = Path(setup["codex_home"]) / "config.toml"
        assert (used == config) is (mode == "shared")
        assert table.encode() in used.read_bytes()
        assert config.read_bytes() == source
        paths = skills_installer._configured_skill_paths(used)
        assert [path.name for path in paths] == list(skills_installer.bundled_skill_names())


def test_receipt_only_mode_skips_companion_setup_and_writes_no_body_receipt(monkeypatch, tmp_path):
    from tokenpak.companion.codex import (
        agents_md,
        mcp_config,
        rates_snapshot,
        skills_installer,
    )

    def _setup_must_not_run(*_a, **_k):
        raise AssertionError("receipt-only mode must not run companion setup")

    _stub_session_env(monkeypatch, tmp_path)
    monkeypatch.setattr(launcher.CompanionConfig, "from_env", _setup_must_not_run)
    monkeypatch.setattr(rates_snapshot, "refresh", _setup_must_not_run)
    monkeypatch.setattr(mcp_config, "_register", _setup_must_not_run)
    monkeypatch.setattr(agents_md, "_install_agents_md", _setup_must_not_run)
    monkeypatch.setattr(skills_installer, "install_skills", _setup_must_not_run)
    monkeypatch.setattr(launcher, "_launcher_mode_state", _setup_must_not_run)
    monkeypatch.setenv("TOKENPAK_COMPANION_PROFILE", "aggressive")
    monkeypatch.setenv("TOKENPAK_MANAGED", "1")

    captured = {}

    def _fake_run(argv, env, *, on_start=None):
        captured["argv"] = list(argv)
        captured["env"] = dict(env or {})
        assert on_start is not None
        on_start(os.getpid())
        return 0, launcher.empty_usage()

    monkeypatch.setattr(launcher, "_run_codex_process", _fake_run)

    receipt_path = tmp_path / "receipt-only.json"
    prompt_body = "BODY_SENTINEL_PROMPT_MUST_NOT_BE_STORED"
    rc = launcher.main(
        ["--receipt-only", "exec", "-m", "gpt-5.5", prompt_body],
        receipt_out=str(receipt_path),
        run_id="run_receipt_only_test",
    )

    assert rc == 0
    assert captured["argv"] == ["codex", "exec", "-m", "gpt-5.5", prompt_body]
    assert captured["env"]["TOKENPAK_CODEX_RUN_ID"] == "run_receipt_only_test"
    assert captured["env"]["TOKENPAK_CODEX_RECEIPT_OUT"] == str(receipt_path)
    assert "TOKENPAK_COMPANION_PROFILE" not in captured["env"]
    assert "TOKENPAK_MANAGED" not in captured["env"]
    _assert_home(captured["env"], tmp_path)

    raw = receipt_path.read_text(encoding="utf-8")
    assert prompt_body not in raw
    receipt = json.loads(raw)
    assert receipt["schema"] == "tokenpak.codex.accounting_receipt.v1"
    assert receipt["run_id"] == "run_receipt_only_test"
    assert receipt["tokenpak_setup"]["mode"] == "receipt_only"
    assert receipt["tokenpak_setup"]["setup_completed"] is False
    assert receipt["tokenpak_setup"]["mcp_registered"] is False
    assert receipt["tokenpak_setup"]["hooks_installed"] is False
    assert receipt["tokenpak_setup"]["agents_md_installed"] is False
    assert receipt["tokenpak_setup"]["skills_installed_count"] == 0
    assert receipt["privacy"]["prompt_body_stored"] is False
    assert receipt["privacy"]["completion_body_stored"] is False
    assert receipt["privacy"]["stdout_stored"] is False
    assert receipt["privacy"]["stderr_stored"] is False
    assert receipt["attribution"]["receipt_wrapper_active"] is True
    assert receipt["attribution"]["tokenpak_mechanism_active"] is False
    assert receipt["attribution"]["tokenpak_value_mechanism_active"] is False


def test_json_receipt_mode_extracts_usage_without_storing_body(monkeypatch, tmp_path):
    _stub_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(launcher, "_fleet_state_enabled", lambda: False)

    class _FakeStdout:
        def __init__(self):
            self._lines = iter(
                [
                    '{"type":"message","text":"BODY_SENTINEL_COMPLETION"}\n',
                    (
                        '{"type":"usage","usage":{"input_tokens":10,'
                        '"cached_input_tokens":4,"output_tokens":6}}\n'
                    ),
                ]
            )

        def readline(self):
            return next(self._lines, "")

    class _FakePopen:
        stdout = _FakeStdout()
        pid = os.getpid()

        def __init__(self, *_a, **_k):
            return None

        def wait(self):
            return 0

        def poll(self):
            return None

    # Only the launcher gets the fake: without /proc, ``ps`` gives the process identity.
    fake = SimpleNamespace(**{**vars(subprocess), "Popen": _FakePopen})
    monkeypatch.setattr(launcher, "subprocess", fake)

    receipt_path = tmp_path / "json-receipt.json"
    rc = launcher.main(
        ["exec", "--json", "-m", "gpt-5.5", "BODY_SENTINEL_PROMPT"],
        receipt_out=str(receipt_path),
        run_id="run_json_usage",
    )

    assert rc == 0
    raw = receipt_path.read_text(encoding="utf-8")
    assert "BODY_SENTINEL_PROMPT" not in raw
    assert "BODY_SENTINEL_COMPLETION" not in raw
    receipt = json.loads(raw)
    assert receipt["metrics"]["input_tokens"] == 10
    assert receipt["metrics"]["cached_input_tokens"] == 4
    assert receipt["metrics"]["output_tokens"] == 6
    assert receipt["metrics"]["total_tokens"] == 16
    assert receipt["attribution"]["provider_native_caching_involved"] is True


def test_process_supervision_uses_fast_child_result_when_transfer_is_too_late(monkeypatch):
    class FastProcess:
        pid = 12345
        stdout = None
        waited = False

        def __init__(self, *_args, **_kwargs):
            pass

        def poll(self):
            return 0

        def wait(self):
            self.waited = True
            return 0

    process = FastProcess()
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_k: process)

    result, _usage = launcher._run_codex_process(
        ["codex", "--version"],
        {},
        on_start=lambda _pid: (_ for _ in ()).throw(RuntimeError("already exited")),
    )

    assert result == 0
    assert process.waited


@pytest.mark.parametrize("closed", ["", "before", "starting", "running"])
@pytest.mark.parametrize("nohup", [True, False], ids=["nohup", "terminal"])
def test_supervision_survives_the_hang_up_of_the_terminal(monkeypatch, closed, nohup):
    """Without this, the launcher ended before it removed ``codex.pid``."""
    default = signal.SIG_IGN if nohup else signal.SIG_DFL
    handlers = {1: default, signal.SIGINT: signal.SIG_DFL}
    started, sent = [], []

    def install(number, handler):
        before, handlers[number] = handlers[number], handler
        return before

    def hang_up():
        assert handlers[1] != signal.SIG_DFL, "the signal ended the launcher"
        if callable(handlers[1]):
            handlers[1](1, None)

    class Process:
        pid = 12345
        stdout = None

        def __init__(self, *_args, **_kwargs):
            # Codex inherits only "ignore": exec resets a handler to the default.
            assert (handlers[1] == signal.SIG_IGN) is nohup
            assert closed != "before" or nohup, "started Codex without a terminal"
            started.append(self)
            if closed == "starting":
                hang_up()

        def send_signal(self, number):
            sent.append(number)

        def wait(self):
            if closed == "running":
                hang_up()
            return -1 if closed and not nohup else 0

    monkeypatch.setattr(launcher.subprocess, "Popen", Process)
    monkeypatch.setattr(
        launcher,
        "signal",
        SimpleNamespace(
            SIGINT=signal.SIGINT,
            SIGHUP=1,
            SIG_IGN=signal.SIG_IGN,
            SIG_DFL=signal.SIG_DFL,
            signal=install,
            getsignal=handlers.get,
        ),
    )
    with launcher._survive_hang_up():  # From before the marker until the cleanup.
        if closed == "before":
            hang_up()
        result, _usage = launcher._run_codex_process(["codex"], {})
        assert handlers[1] != signal.SIG_DFL
    assert result == (129 if closed and not nohup else 0)
    assert len(started) == (0 if closed == "before" and not nohup else 1)
    assert sent == ([1] if closed == "starting" and not nohup else [])
    if closed:
        hang_up()  # The second signal, after the cleanup.
    else:
        assert handlers[1] == default


@pytest.mark.skipif(os.name != "nt", reason="only Windows keeps a file that somebody reads")
def test_a_launch_that_reads_the_files_stops_neither_the_release_nor_the_note(tmp_path):
    """A launch waits for an uninstall and reads ``codex.pid``. An uninstall reads the notes."""
    home, place = tmp_path / "codex-home", tmp_path / "session-1"
    home.mkdir()
    place.mkdir()
    paths = sh.select_paths("shared", selected_home=home, source_home=home)
    lease = sh.SessionLease.acquire(paths)
    with open(home / "codex.pid", "rb") as reader:
        later = threading.Timer(0.2, reader.close)
        later.start()
        assert lease.release()
        later.join()
    assert not (home / "codex.pid").exists()
    _launch_lease.hold(place, home)
    with open(place / _launch_lease.NAME, "rb") as reader:
        later = threading.Timer(0.2, reader.close)
        later.start()
        _launch_lease.add_client(place, os.getpid())
        later.join()
    note = json.loads((place / _launch_lease.NAME).read_text(encoding="utf-8"))
    assert note["client"] == os.getpid()


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGHUP")
@pytest.mark.parametrize("nohup", [False, True], ids=["terminal", "nohup"])
def test_a_hang_up_while_codex_starts_reaches_it_and_leaves_no_file(tmp_path, nohup):
    """Only the launcher gets the signal, between the marker and the start of Codex."""
    home = tmp_path / "codex-home"
    home.mkdir(mode=0o700)
    script = """
import os, signal, subprocess, sys
from pathlib import Path
from tokenpak.companion.codex import launcher, session_home as sh

home = Path(sys.argv[1])
paths = sh.select_paths("shared", selected_home=home, source_home=home)
real = subprocess.Popen

def start(command, *args, **kwargs):
    if command == child:  # macOS also starts ps, to ask for the start time of a process.
        assert list(home.glob(".codex.pid.transfer.*"))
        os.kill(os.getpid(), signal.SIGHUP)
    return real(command, *args, **kwargs)

launcher.subprocess.Popen = start
child = [
    sys.executable,
    "-c",
    "import signal, time; "
    "time.sleep(60 if signal.getsignal(signal.SIGHUP) == signal.SIG_DFL else 0)",
]
lease = sh.SessionLease.acquire(paths)
with launcher._survive_hang_up(), lease:
    lease.begin_transfer()
    code, _ = launcher._run_codex_process(child, None, on_start=lease.transfer_to)
    print("cleanup", flush=True)
    os.kill(os.getpid(), signal.SIGHUP)
sys.exit(code)
"""
    program = subprocess.run(
        [sys.executable, "-c", script, str(home)],
        stdout=subprocess.PIPE,
        text=True,
        timeout=40,
        start_new_session=True,
        preexec_fn=lambda: signal.signal(
            signal.SIGHUP, signal.SIG_IGN if nohup else signal.SIG_DFL
        ),
    )
    assert program.stdout == "cleanup\n"
    assert program.returncode == (0 if nohup else 129)
    assert not list(home.glob("*codex.pid*"))
    assert not list(home.glob(".codex.pid.*"))


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGHUP")
def test_a_closed_terminal_leaves_no_pid_file(tmp_path):
    home = tmp_path / "codex-home"
    home.mkdir(mode=0o700)
    script = """
import sys
from pathlib import Path
from tokenpak.companion.codex import launcher, session_home as sh

home = Path(sys.argv[1])
paths = sh.select_paths("shared", selected_home=home, source_home=home)
child = [sys.executable, "-c", "import time; time.sleep(60)"]
with sh.SessionLease.acquire(paths) as lease:
    lease.begin_transfer()

    def started(pid):
        lease.transfer_to(pid)
        print("ready", flush=True)

    code, _ = launcher._run_codex_process(child, None, on_start=started)
sys.exit(code)
"""
    program = subprocess.Popen(
        [sys.executable, "-c", script, str(home)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
        # A test run under nohup passes the ignored signal on, also to Codex.
        preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
    )
    try:
        assert program.stdout is not None
        assert program.stdout.readline() == "ready\n"
        assert (home / "codex.pid").exists()
        os.killpg(program.pid, signal.SIGHUP)
        assert program.wait(timeout=20) == 129
        assert not (home / "codex.pid").exists()
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(program.pid, signal.SIGKILL)
        program.communicate()


def test_json_supervision_continues_after_interrupts_and_reaps(monkeypatch, capsys):
    class InterruptingStdout:
        def __init__(self):
            self.calls = 0

        def readline(self):
            self.calls += 1
            if self.calls == 1:
                raise KeyboardInterrupt
            if self.calls == 2:
                return '{"type":"usage","usage":{"input_tokens":2,"output_tokens":3}}\n'
            return ""

    class InterruptingProcess:
        pid = 12346
        stdout = InterruptingStdout()

        def __init__(self, *_args, **_kwargs):
            self.wait_calls = 0

        def wait(self):
            self.wait_calls += 1
            if self.wait_calls == 1:
                raise KeyboardInterrupt
            return 0

    process = InterruptingProcess()
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_k: process)

    result, usage = launcher._run_codex_process(["codex", "exec", "--json"], {})

    assert result == 0
    assert usage["input_tokens"] == 2
    assert usage["output_tokens"] == 3
    assert process.wait_calls == 2
    assert '"type":"usage"' in capsys.readouterr().out


@pytest.mark.parametrize(
    "write_error",
    [
        BrokenPipeError(),
        UnicodeEncodeError("ascii", "é", 0, 1, "ordinal not in range"),
    ],
    ids=["broken-pipe", "encoding-error"],
)
def test_json_output_failure_is_drained_and_child_reaped(monkeypatch, write_error):
    class Output:
        def __init__(self):
            self.lines = iter(["one\n", "two\n", ""])
            self.read_count = 0

        def readline(self):
            self.read_count += 1
            return next(self.lines)

    class Process:
        pid = 12347
        stdout = Output()

        def __init__(self, *_args, **_kwargs):
            self.waited = False

        def wait(self):
            self.waited = True
            return 0

    class BrokenOutput:
        def write(self, _line):
            raise write_error

        def flush(self):
            raise AssertionError("flush must not follow failed write")

    process = Process()
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_k: process)
    monkeypatch.setattr(launcher.sys, "stdout", BrokenOutput())

    result, _usage = launcher._run_codex_process(["codex", "exec", "--json"], {})

    assert result == 0
    assert process.waited
    assert process.stdout.read_count == 3


# ── spend-guard bypass audit (unhealthy local proxy) ───────────────────


def test_unhealthy_local_proxy_writes_spend_guard_bypass_audit_row(monkeypatch, tmp_path):
    """Falling back off an unhealthy local proxy must leave an audit trail.

    Codex still launches (against its own configured upstream) in this
    branch, but that means the whole session gets zero spend-guard
    evaluation. That must not be silent — a queryable audit row is the
    minimum signal an operator can rely on after the fact.
    """
    from tokenpak.proxy.spend_guard.audit import query_recent

    audit_db_path = tmp_path / "spend_guard.db"
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", str(audit_db_path))
    monkeypatch.setattr(launcher, "_local_proxy_is_healthy", lambda *a, **kw: False)

    args, routed = launcher._with_tokenpak_proxy_route(
        ["exec", "hello"], session_id="test-session-unhealthy"
    )

    assert routed is False
    assert args == ["exec", "hello"]

    rows = query_recent(str(audit_db_path), session_id="test-session-unhealthy")
    assert len(rows) == 1
    assert rows[0]["event_type"] == "guard_bypassed_proxy_unhealthy"
    assert rows[0]["session_id"] == "test-session-unhealthy"


def test_explicit_route_override_does_not_write_bypass_audit_row(monkeypatch, tmp_path):
    """An operator-chosen route override is not the unhealthy-proxy bypass.

    ``_local_proxy_is_healthy`` is stubbed ``True`` here (healthy) so the
    only reason routing declines is the explicit override — that branch is
    a deliberate operator choice, not the silent failure the audit row
    exists to surface.
    """
    from tokenpak.proxy.spend_guard.audit import query_recent

    audit_db_path = tmp_path / "spend_guard.db"
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", str(audit_db_path))
    monkeypatch.setattr(launcher, "_local_proxy_is_healthy", lambda *a, **kw: True)
    explicit = ["-c", 'model_provider="company-proxy"', "exec", "hello"]

    args, routed = launcher._with_tokenpak_proxy_route(explicit, session_id="test-session-override")

    assert routed is False
    assert args == explicit
    assert not audit_db_path.exists()


def test_unhealthy_local_proxy_prefers_canonical_guard_audit_db_env_without_deprecation(
    monkeypatch, tmp_path
):
    """Canonical TOKENPAK_GUARD_AUDIT_DB takes precedence over legacy env and emits no deprecation warning."""
    import sys
    import warnings

    from tokenpak.proxy.tokenpak_guard.audit import query_recent

    canonical_db = tmp_path / "canonical_guard.db"
    legacy_db = tmp_path / "legacy_spend_guard.db"
    monkeypatch.setitem(sys.modules, "tokenpak.proxy.spend_guard.audit", None)
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(canonical_db))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", str(legacy_db))
    monkeypatch.setattr(launcher, "_local_proxy_is_healthy", lambda *a, **kw: False)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        args, routed = launcher._with_tokenpak_proxy_route(
            ["exec", "hello"], session_id="test-session-canonical-env"
        )

    assert routed is False
    assert args == ["exec", "hello"]
    dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert dep_warnings == []
    assert not legacy_db.exists()
    rows = query_recent(str(canonical_db), session_id="test-session-canonical-env")
    assert len(rows) == 1
    assert rows[0]["event_type"] == "guard_bypassed_proxy_unhealthy"
    assert rows[0]["session_id"] == "test-session-canonical-env"


def test_unhealthy_local_proxy_keeps_legacy_env_and_default_spend_guard_db(monkeypatch, tmp_path):
    """Existing users with only legacy env or default spend_guard.db keep writing to the same file,
    and launcher env resolution matches policy.load_config({}) across every env combination."""
    from tokenpak.proxy.tokenpak_guard import audit as guard_audit
    from tokenpak.proxy.tokenpak_guard.audit import query_recent, write_audit
    from tokenpak.proxy.tokenpak_guard.policy import load_config

    # Case 1: Only legacy TOKENPAK_SPEND_GUARD_AUDIT_DB set (canonical unset or empty string)
    legacy_db = tmp_path / "existing_legacy_guard.db"
    write_audit(str(legacy_db), event_type="prior_event", session_id="sess-legacy-prior")
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", str(legacy_db))
    monkeypatch.setattr(launcher, "_local_proxy_is_healthy", lambda *a, **kw: False)

    args, routed = launcher._with_tokenpak_proxy_route(
        ["exec", "hello"], session_id="sess-legacy-only"
    )
    assert routed is False
    assert args == ["exec", "hello"]

    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", "")
    launcher._with_tokenpak_proxy_route(["exec", "hello"], session_id="sess-empty-canonical")

    assert len(query_recent(str(legacy_db), session_id="sess-legacy-prior")) == 1
    assert len(query_recent(str(legacy_db), session_id="sess-legacy-only")) == 1
    assert len(query_recent(str(legacy_db), session_id="sess-empty-canonical")) == 1

    # Case 2: Neither env var set -> appends to existing <write_home>/spend_guard.db
    fake_home = tmp_path / "tpk_home"
    fake_home.mkdir()
    default_db = fake_home / "spend_guard.db"
    write_audit(str(default_db), event_type="prior_default", session_id="sess-default-prior")
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(launcher._paths, "write_home", lambda: fake_home)

    args2, routed2 = launcher._with_tokenpak_proxy_route(
        ["exec", "hello"], session_id="sess-default-path"
    )
    assert routed2 is False
    assert args2 == ["exec", "hello"]
    assert sorted(p.name for p in fake_home.glob("*.db")) == ["spend_guard.db"]
    assert len(query_recent(str(default_db), session_id="sess-default-prior")) == 1
    rows2 = query_recent(str(default_db), session_id="sess-default-path")
    assert len(rows2) == 1
    assert rows2[0]["event_type"] == "guard_bypassed_proxy_unhealthy"

    # Case 3: Both-readers parity table against policy.load_config({}) across all env combinations
    # (including verbatim non-empty whitespace-bearing paths and empty values).
    captured_paths: list[str] = []
    monkeypatch.setattr(
        guard_audit, "write_audit", lambda path, **kwargs: captured_paths.append(path)
    )
    cases = [
        {},
        {"TOKENPAK_GUARD_AUDIT_DB": str(tmp_path / "canon.db")},
        {"TOKENPAK_SPEND_GUARD_AUDIT_DB": str(tmp_path / "legacy.db")},
        {
            "TOKENPAK_GUARD_AUDIT_DB": str(tmp_path / "canon.db"),
            "TOKENPAK_SPEND_GUARD_AUDIT_DB": str(tmp_path / "legacy.db"),
        },
        {
            "TOKENPAK_GUARD_AUDIT_DB": "",
            "TOKENPAK_SPEND_GUARD_AUDIT_DB": str(tmp_path / "legacy.db"),
        },
        {"TOKENPAK_SPEND_GUARD_AUDIT_DB": ""},
        {
            "TOKENPAK_GUARD_AUDIT_DB": "   ",
            "TOKENPAK_SPEND_GUARD_AUDIT_DB": str(tmp_path / "legacy.db"),
        },
        {"TOKENPAK_SPEND_GUARD_AUDIT_DB": "  "},
        {"TOKENPAK_SPEND_GUARD_AUDIT_DB": " /x/legacy.db "},
        {"TOKENPAK_GUARD_AUDIT_DB": "/x/canon.db "},
    ]
    for env_case in cases:
        captured_paths.clear()
        monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
        monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
        for k, v in env_case.items():
            monkeypatch.setenv(k, v)
        expected = load_config({}).audit_db_path
        launcher._audit_guard_bypassed_proxy_unhealthy("sess-parity")
        assert captured_paths == [expected], f"env_case={env_case!r}"

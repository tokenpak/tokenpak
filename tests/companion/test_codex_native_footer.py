# SPDX-License-Identifier: Apache-2.0
"""When ``tokenpak codex`` lets Codex draw the TokenPak footer.

No test starts Codex. ``fake`` gives the answers that Codex 0.179.0 and an older
version gave to ``codex features list``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak.companion.codex import _native_footer, windows_launcher
from tokenpak.companion.codex.mcp_config import SERVER_NAME
from tokenpak.companion.mcp import server
from tokenpak.companion.statusline import launch

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

NEW = """\
tui_app_server                           removed            true
tui_dots                                 under development  false
tui_extensions_statusline                stable             true
tui_multi_backend                        stable             true
"""
OLD = "tui_app_server                           experimental       true\n"
OURS = f'tui.status_line_provider={{server="{SERVER_NAME}",tool="tokenpak_statusline"}}'
OWN_CHOICE = "Codex shows the status line that you chose there"
TOO_OLD = "this Codex has no status lines of MCP servers, or they are switched off"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """The Codex folder of the user. The launch is in a folder of a project."""
    folder = tmp_path / "project" / "src"
    folder.mkdir(parents=True)
    (tmp_path / "project" / ".git").mkdir()
    monkeypatch.chdir(folder)
    home = tmp_path / "codex home"
    home.mkdir()
    return home


@pytest.fixture(autouse=True)
def fake(monkeypatch):
    """What Codex answers. ``answer`` can also be an error."""
    state = SimpleNamespace(answer=(0, NEW), calls=[])

    def run(command, **options):
        state.calls.append((command, options))
        if isinstance(state.answer, BaseException):
            raise state.answer
        options["stdout"].write(state.answer[1].encode())
        return SimpleNamespace(returncode=state.answer[0])

    monkeypatch.setattr(_native_footer.subprocess, "run", run)
    return state


def problem(home, args=(), asked=False, **environ):
    return _native_footer.problem(
        list(args), binary="codex", home=home, environ=environ, asked=asked
    )


# ── The option ──────────────────────────────────────────────────────────────


def test_the_option_names_the_tool_of_the_mcp_server():
    flag, setting = _native_footer.options()
    assert (flag, setting) == ("-c", OURS)
    provider = tomllib.loads(setting)["tui"]["status_line_provider"]
    assert provider == {"server": SERVER_NAME, "tool": server._FOOTER_TOOL["name"]}
    assert _native_footer.SWITCH == server._FOOTER_SWITCH


# ── What Codex can do ───────────────────────────────────────────────────────


def test_a_codex_with_the_function_shows_the_footer(home, fake):
    assert (
        problem(home, [*["--enable", "a", "--disable=b", "--enable", "c"], "--enable-x"], PATH="p")
        == ""
    )
    ((command, options),) = fake.calls
    assert command == [
        *["codex", "--enable=a", "--enable=c", "--disable=b"],
        *["features", "list"],
    ]
    assert options["env"] == {"PATH": "p", "CODEX_HOME": str(home)}
    assert options["timeout"] <= 5 and options["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize(
    "answer",
    [
        (0, OLD),
        (0, ""),
        (1, NEW),
        (0, "tui_extensions_statusline  stable  false\n"),
        (0, "tui_extensions_statusline  removed  true\n"),
        (0, "tui_extensions_statusline\n"),
        (0, "tui_extensions_statusline_2  stable  true\n"),
        (0, "\n \n"),
        OSError("no such program"),
        subprocess.TimeoutExpired("codex", 5),
    ],
)
@pytest.mark.parametrize("asked", [True, False])
def test_every_other_answer_counts_as_a_no(home, fake, answer, asked):
    fake.answer = answer
    assert problem(home, asked=asked) == TOO_OLD


@pytest.mark.skipif(os.name != "nt", reason="a .cmd file and its child program")
def test_a_child_of_a_command_file_does_not_hold_the_start(home, monkeypatch, tmp_path):
    """The child holds the output of the command file after the time limit."""
    monkeypatch.undo()
    monkeypatch.setattr(_native_footer, "_PROBE_SECONDS", 1)
    binary = tmp_path / "codex.cmd"
    binary.write_text(f'@"{sys.executable}" -c "import time; time.sleep(6)"\n')
    start = time.perf_counter()
    assert _native_footer._supported([], str(binary), home, os.environ) is False
    assert time.perf_counter() - start < 4
    binary.write_text("@echo tui_extensions_statusline  stable  true\n")
    monkeypatch.setattr(_native_footer, "_PROBE_SECONDS", 20)
    assert _native_footer._supported([], str(binary), home, os.environ) is True


def test_the_switch_of_the_footer_counts(home, fake):
    for word in ("0", "false", " OFF ", "No"):
        assert "TOKENPAK_CODEX_STATUSLINE" in problem(home, TOKENPAK_CODEX_STATUSLINE=word)
    assert not fake.calls
    assert problem(home, TOKENPAK_CODEX_STATUSLINE="1") == ""


# ── What the user chose ─────────────────────────────────────────────────────

CHOICES = [
    '[tui]\nstatus_line_provider = "default"\n',
    '[tui.status_line_provider]\nserver = "other"\ntool = "line"\n',
    'tui = { status_line_provider = { server = "other", tool = "line" } }\n',
    f'tui.status_line_provider.server = "{SERVER_NAME}"\n',
    'tui.status_line = ["model"]\n',
    "[tui]\nstatus_line = []\n",
]
PLACES = ["user", "profile", "project", "folder"]


def write(home, place, text):
    project = home.parent / "project"
    path = {
        "user": home / "config.toml",
        "profile": home / "work.config.toml",
        "project": project / ".codex" / "config.toml",
        "folder": project / "src" / ".codex" / "config.toml",
        "above": home.parent / ".codex" / "config.toml",
    }[place]
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("text", CHOICES)
@pytest.mark.parametrize("place", PLACES)
def test_a_status_line_of_the_user_stays(home, place, text):
    write(home, place, text)
    assert problem(home, ["-p", "work"]) == OWN_CHOICE
    # ``--status-surface=native`` names the footer of TokenPak for this launch.
    assert problem(home, ["-p", "work"], asked=True) == ""


@pytest.mark.parametrize(
    "args",
    [
        ["-c", 'tui.status_line_provider="default"'],
        ["-c", "tui.status_line_provider=default"],
        ["--config", "tui.status_line=[]"],
        ["--config=tui.status_line=[]"],
        ["-ctui.status_line=[]"],
        ["-c", 'tui={status_line=["model"]}'],
        ["-c", 'tui.status_line_provider.server="other"'],
        ["-c", "tui=1", "-c", 'tui . status_line = "x"'],
    ],
)
@pytest.mark.parametrize("asked", [True, False])
def test_an_option_of_the_user_counts_before_the_footer(home, args, asked):
    assert problem(home, args, asked=asked) == OWN_CHOICE


@pytest.mark.parametrize("place", PLACES)
def test_the_footer_of_tokenpak_can_be_the_choice(home, place):
    """``/statusline`` in Codex stores it. Other lines below it do not show then."""
    write(home, "user", "[tui]\nstatus_line = ['model']\n")
    write(home, place, f"{OURS}\ntui.status_line = ['model']\n")
    assert problem(home, ["--profile=work"]) == ""
    assert problem(home, ["--profile=work", "-c", OURS]) == ""


def test_the_stronger_file_counts(home):
    write(home, "user", OURS)
    assert problem(home) == ""
    write(home, "project", 'tui.status_line_provider = "default"')
    assert problem(home) == OWN_CHOICE
    write(home, "folder", OURS)
    assert problem(home) == ""


@pytest.mark.parametrize("option", [["-p", "work"], ["-pwork"], ["--profile", "work"]])
def test_only_the_files_of_this_launch_count(home, option):
    write(home, "profile", CHOICES[0])
    write(home, "above", CHOICES[0])  # Outside the project.
    assert problem(home) == ""
    assert problem(home, ["--", *option]) == ""
    assert problem(home, option) == OWN_CHOICE


@pytest.mark.parametrize("option", [["--cd", "../other"], ["-C", "../other"], ["-C../other"]])
def test_the_project_is_the_one_of_the_launch(home, option):
    other = home.parent / "project" / "other"
    (other / ".codex").mkdir(parents=True)
    (other / ".codex" / "config.toml").write_text(CHOICES[0], encoding="utf-8")
    assert problem(home) == ""
    assert problem(home, option) == OWN_CHOICE


def test_settings_of_other_things_are_no_choice(home):
    write(home, "user", 'model = "x"\n[tui]\ntheme = "x"\nterminal_title = []\n')
    write(home, "project", "tui = 5\nmcp_servers = []\nfeatures = 'x'\n")
    assert problem(home, ["-c", "tui.theme=x", "-c", "x", "-c"]) == ""


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("asked", [True, False])
def test_what_is_switched_off_stays_off(home, place, asked):
    path = write(home, place, "features.tui_extensions_statusline = false\n")
    assert problem(home, ["-p", "work"], asked) == TOO_OLD
    path.write_text(f"mcp_servers.{SERVER_NAME}.enabled = false\n", encoding="utf-8")
    assert "switched off" in problem(home, ["-p", "work"], asked)
    path.write_text(f"mcp_servers.{SERVER_NAME}.enabled = true\n", encoding="utf-8")
    assert problem(home, ["-p", "work"], asked) == ""


@pytest.mark.parametrize(
    "content", [b"[tui\n", b"\xff\xfe", b"a = 1\na = 2\n", b"a = " + b"[" * 100_000, None]
)
@pytest.mark.parametrize("asked", [True, False])
def test_a_file_that_nobody_can_read_changes_nothing(home, fake, content, asked):
    path = home / "config.toml"
    path.mkdir() if content is None else path.write_bytes(content)
    said = problem(home, asked=asked)
    assert said.startswith("a settings file of Codex cannot be read")
    assert str(home) not in said and not fake.calls


# ── Which launches have a footer ────────────────────────────────────────────


@pytest.mark.parametrize(
    "args,expected",
    [
        (["-p", "work"], True),
        (["-p", "exec"], True),
        (["-p", "work", "exec", "task"], False),
        (["--enable", "x", "exec", "task"], False),
        (["--add-dir", "update", "fix it"], True),
        (["update"], False),
        (["fix it", "update"], True),
        (["resume", "--last"], True),
        (["-V"], False),
        (["--", "exec"], True),
    ],
)
def test_the_options_of_codex(monkeypatch, args, expected):
    monkeypatch.setattr(launch.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(launch.sys.stdout, "isatty", lambda: True)
    assert launch.interactive(args, "codex") is expected


def test_claude_code_keeps_its_options(monkeypatch):
    monkeypatch.setattr(launch.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(launch.sys.stdout, "isatty", lambda: True)
    assert not launch.interactive(["-p", "task"])
    assert launch.interactive(["update"])


def test_the_surface_can_come_from_another_environment(monkeypatch):
    monkeypatch.setenv("TOKENPAK_STATUS_SURFACE", "off")
    assert launch.options(["x"], "codex", {"TOKENPAK_STATUS_SURFACE": "native"}) == (
        ["x"],
        "native",
    )
    assert launch.options(["x"], "codex", {}) == (["x"], "on")


class _Health:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *a):
        return json.dumps({"status": "ok", "version": "test"}).encode()


@pytest.fixture
def windows(home, tmp_path, monkeypatch):
    """Run the Windows launcher with a stand-in for Codex. Returns its arguments."""
    state = tmp_path / "tpk"
    state.mkdir()
    binary = tmp_path / "codex.exe"
    binary.write_text("not executed")
    for name in [name for name in os.environ if name.startswith("TOKENPAK_")]:
        if "FOOTER" not in name:
            monkeypatch.delenv(name)
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(windows_launcher._paths, "home", lambda: state)
    monkeypatch.setattr(windows_launcher, "urlopen", lambda url, timeout: _Health())
    monkeypatch.setattr(windows_launcher, "_repair_hooks", lambda env: None)
    monkeypatch.setattr(windows_launcher._titles, "write_osc_title", lambda *a, **kw: None)

    def start(*args, registered=True, settings=None):
        calls = []
        monkeypatch.setattr(launch.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(launch.sys.stdout, "isatty", lambda: True)
        (state / "windows-env.json").write_text(json.dumps(settings or {}), encoding="utf-8")
        monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *a: registered)
        monkeypatch.setattr(
            windows_launcher.subprocess, "call", lambda args, env: calls.append((args, env)) or 0
        )
        assert windows_launcher.main(list(args)) == 0
        ((command, env),) = calls
        assert not any("status-surface" in word for word in command)
        return command, env

    return start


@pytest.mark.parametrize("surface", [None, "on", "auto", "native", "tmux", "off"])
@pytest.mark.parametrize("supported", [True, False])
def test_the_windows_launcher(windows, fake, capsys, surface, supported):
    fake.answer = (0, NEW if supported else OLD)
    command, env = windows(*([f"--status-surface={surface}"] if surface else []), "fix it")
    shown = supported and surface not in ("tmux", "off")
    assert command.count(OURS) == shown
    switch = f'mcp_servers.{SERVER_NAME}.env.TOKENPAK_CODEX_STATUSLINE="1"'
    assert command.count(switch) == shown
    assert env.get("TOKENPAK_CODEX_STATUSLINE") == ("1" if shown else None)
    said = capsys.readouterr().err
    assert ("no footer in Codex" in said) is (
        surface == "tmux" or surface == "native" and not supported
    )
    assert bool(fake.calls) is (surface not in ("tmux", "off"))


def test_the_windows_profile_can_choose_the_surface(windows):
    assert OURS not in windows(settings={"TOKENPAK_STATUS_SURFACE": "off"})[0]
    assert OURS not in windows(settings={"TOKENPAK_COMPANION_ENABLED": "0"})[0]
    assert OURS in windows(settings={"TOKENPAK_COMPANION_ENABLED": "1"})[0]


def test_the_windows_launcher_needs_the_server(windows, capsys):
    command, _ = windows("--status-surface=native", registered=False)
    assert OURS not in command
    assert "not registered" in capsys.readouterr().err
    assert OURS not in windows(registered=False)[0]
    assert not capsys.readouterr().err


@pytest.mark.parametrize("args", [["exec", "x"], ["-p", "work", "review"], ["--json"]])
def test_windows_commands_without_a_screen_have_no_footer(windows, fake, args):
    assert OURS not in windows("--status-surface=native", *args)[0]
    assert not fake.calls


def test_a_profile_is_no_command_without_a_screen(windows):
    assert OURS in windows("-p", "work")[0]


def test_the_windows_launcher_keeps_the_line_of_the_user(windows, home):
    write(home, "user", CHOICES[0])
    assert OURS not in windows()[0]
    command, _ = windows("--status-surface=native")
    assert OURS in command
    mine = ["-c", 'tui.status_line_provider="default"']
    assert OURS not in windows("--status-surface=native", *mine)[0]


def test_a_wrong_surface_stops_the_windows_launcher(windows, capsys):
    assert windows_launcher.main(["--status-surface=big"]) == 1
    assert "--status-surface supports" in capsys.readouterr().err

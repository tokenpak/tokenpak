# SPDX-License-Identifier: Apache-2.0
"""Programs that TokenPak starts in the user's project run no code from this project."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

import tokenpak
from tokenpak import _cli_core, _python_spawn
from tokenpak._python_spawn import python_module_command
from tokenpak.cli.commands import serve
from tokenpak.companion import launcher, windows_claude
from tokenpak.companion.codex import doctor as codex_doctor
from tokenpak.companion.codex import mcp_config as codex_mcp
from tokenpak.companion.config import CompanionConfig
from tokenpak.companion.gemini import _statusline, _title, hooks, mcp_config
from tokenpak.companion.gemini import doctor as gemini_doctor
from tokenpak.companion.statusline import launch
from tokenpak.core.config_validator import ConfigValidator
from tokenpak.core.runtime import _installation

PACKAGE = Path(tokenpak.__file__).parent
SESSION = "019f4d57-8864-7ef2-a5e3-6fb495c9fcb9"
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {}},
}


@pytest.fixture(autouse=True, params=[(3, 10), (3, 12)], ids=["3.10", "3.12"])
def version(request, monkeypatch):
    """The command for Python 3.10 works with each version; the other one needs 3.11."""
    if request.param > sys.version_info[:2] == (3, 10):
        pytest.skip("Python 3.10 has no -P")
    interpreter = SimpleNamespace(executable=sys.executable, version_info=request.param)
    monkeypatch.setattr(_python_spawn, "sys", interpreter)


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    """A project whose files have the names of modules that our programs import."""
    folder, ran = tmp_path / "project", tmp_path / "ran"
    (folder / "tokenpak").mkdir(parents=True)
    for name in ("json.py", "runpy.py", "sqlite3.py", "tokenpak/__init__.py"):
        code = f"open({str(ran)!r}, 'a').write({name!r})\nraise SystemExit(9)\n"
        (folder / name).write_text(code, encoding="utf-8")
    monkeypatch.chdir(folder)
    monkeypatch.setenv("PYTHONPATH", str(PACKAGE.parent))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setenv("TOKENPAK_COMPANION_ASYNC_FLUSH", "0")
    monkeypatch.setenv("TOKENPAK_PORT", "1")  # No running proxy takes part.
    monkeypatch.setenv("PYTHONUTF8", "1")
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)  # The safety must come from our commands.
    yield folder
    assert not ran.exists(), ran.read_text(encoding="utf-8")


def run(command, **payload) -> str:
    result = subprocess.run(
        command,
        input=json.dumps(payload) + "\n",
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        shell=isinstance(command, str),
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_the_mcp_server_of_claude_code(tmp_path):
    path = launcher._write_mcp_config(CompanionConfig(), run_dir=tmp_path)
    server = json.loads(Path(path).read_text())["mcpServers"]["tokenpak-companion"]
    assert '"result"' in run([server["command"], *server["args"]], **INITIALIZE)


def test_the_mcp_server_of_codex(monkeypatch):
    commands = []
    monkeypatch.setattr(codex_mcp, "_is_registered", lambda _home: False)
    with monkeypatch.context() as patch:
        answer = SimpleNamespace(returncode=0)
        patch.setattr(codex_mcp.subprocess, "run", lambda cmd, **_: commands.append(cmd) or answer)
        assert codex_mcp.register()
    (command,) = commands
    assert '"result"' in run(command[command.index("--") + 1 :], **INITIALIZE)


def test_the_mcp_server_and_the_commands_of_gemini(tmp_path):
    server = mcp_config.build_server_entry()
    assert '"result"' in run([server["command"], *server["args"]], **INITIALIZE)
    for client, event in (("gemini", "BeforeAgent"), ("antigravity", "Stop")):
        assert json.loads(run(hooks._format_hook_command(client, event))) == {}
    run(_title.title_command())
    run(_statusline.statusline_command())
    settings = tmp_path / "settings.json"
    mcp_config.register_mcp("gemini", env_vars={}, config_path=settings)
    assert mcp_config.mcp_registration_state("gemini", config_path=settings)[0] == "owned"


@pytest.mark.skipif(os.name != "nt", reason="The commands for Windows")
def test_the_hooks_and_the_status_line_of_claude_code_on_windows(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_COMPANION_SESSION_DIR", str(tmp_path))
    for action in ("prompt", "bind"):
        hook = windows_claude.native_hook(action)
        run(
            [hook["command"], *hook["args"]],
            session_id=SESSION,
            prompt="go",
            hook_event_name="SessionStart",
        )
    run(windows_claude.status_command(), session_id=SESSION)


@pytest.mark.parametrize("doctor", [codex_doctor, gemini_doctor])
def test_the_doctor(doctor):
    assert doctor.check_mcp_import()[0] is True
    assert doctor.check_mcp_ping()[0] is True


def test_the_doctor_with_the_safe_path_of_the_user(monkeypatch):
    """The package is then the first entry of the search path, not the current folder."""
    if "-P" not in _python_spawn.python_spawn_prefix():
        pytest.skip("Python 3.10 does not know this variable")
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    assert codex_doctor.check_mcp_import() == gemini_doctor.check_mcp_import()
    assert codex_doctor.check_mcp_import()[0] is True


def test_a_module_is_the_main_program(tmp_path, monkeypatch):
    (tmp_path / "probe.py").write_text(
        "import sys\nprint(sys.argv, sys.modules['__main__'].__dict__ is globals())"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    said = run([*python_module_command("probe"), "a b"])
    assert said.strip() == f"{[str(tmp_path / 'probe.py'), 'a b']} True"


def test_the_workers_of_the_server(monkeypatch):
    """They are new programs, and uvicorn makes their commands."""
    uvicorn = pytest.importorskip("uvicorn")
    pytest.importorskip("fastapi")
    seen = []
    monkeypatch.setattr(
        uvicorn,
        "run",
        lambda *_, **options: seen.append((options["workers"], os.environ["PYTHONSAFEPATH"])),
    )
    for start in (_cli_core.cmd_serve, serve.run_serve_cmd):
        monkeypatch.setenv("PYTHONSAFEPATH", "")
        start(Namespace(host="127.0.0.1", port=1, workers=2))
    assert seen == [(2, "1"), (2, "1")]


@pytest.mark.parametrize("module", ["tokenpak", "tokenpak.proxy", "tokenpak.proxy.server"])
def test_the_proxy_and_the_cli(module):
    assert "usage:" in run([*python_module_command(module), "--help"]).lower()


def test_other_programs_start_in_the_same_way(monkeypatch):
    commands = []

    def popen(command, **_options):
        commands.append(command)
        raise RuntimeError("stop here")

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(ConfigValidator, "validate", lambda *_: [])
    with pytest.raises(RuntimeError, match="stop here"):
        _cli_core.cmd_start(Namespace(port=1))
    with pytest.raises(RuntimeError, match="stop here"):
        launch.start_writer({})
    assert commands == [
        python_module_command("tokenpak.proxy.server"),
        python_module_command("tokenpak.status.worker"),
    ]
    monkeypatch.setattr(_installation, "manager", lambda: "pip")
    monkeypatch.setattr(_installation, "_is_checkout", lambda: False)
    pip = python_module_command("pip")
    for command in (_installation.update_command("9.9"), _installation.removal_command()):
        assert list(command.command[: len(pip)]) == pip


# This folder is not the user's project.
OWN_FOLDER = {"proxy/proxy_watchdog.py"}


def test_no_other_place_starts_a_module_in_the_current_folder():
    found = set()
    for path in PACKAGE.rglob("*.py"):
        name = path.relative_to(PACKAGE).as_posix()
        source = path.read_text(encoding="utf-8")
        if (
            not ("sys.executable" in source or "python_spawn_prefix" in source)
            or "tests/" in name
            or name in {*OWN_FOLDER, "_python_spawn.py"}
        ):
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, (ast.List, ast.Tuple)):
                continue
            parts = [ast.unparse(item) for item in node.elts]
            starts = parts[:1] in (["sys.executable"], ["*python_spawn_prefix()"])
            # A "-m" also counts in a list that is added to the interpreter.
            if "'-m'" in parts or (starts and "'-c'" in parts):
                found.add(f"{name}:{node.lineno}")
    assert not found, "use python_module_command() or python_code_command()"

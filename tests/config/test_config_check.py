# SPDX-License-Identifier: Apache-2.0
"""All commands that check the configuration file give the same answer."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from tokenpak import _cli_core as cli
from tokenpak.cli.commands.exec import _op_validate_config
from tokenpak.config import check
from tokenpak.config.check import check_file, check_settings, known_settings
from tokenpak.core import config_loader as loader

SECRET = "sk-synthetic-only"


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in [name for name in os.environ if name.startswith("TOKENPAK_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(loader, "_config", None)
    (tmp_path / ".tpk").mkdir()
    return tmp_path / ".tpk"


def _run(monkeypatch, *words):
    monkeypatch.setattr(sys, "argv", ["tokenpak", *words])
    monkeypatch.setattr(loader, "_config", None)
    try:
        cli.main()
    except SystemExit as stopped:
        return stopped.code or 0
    return 0


def _names(text):
    """The names of the errors and of the warnings in a configuration."""
    problems = check_settings(yaml.safe_load(text) or {})
    return (
        [problem.name for problem in problems if problem.error],
        [problem.name for problem in problems if not problem.error],
    )


RIGHT = {
    "empty": "",
    "default file": loader.generate_default_yaml(),
    "port": "port: 9000\n",
    "port of setup": "proxy: {port: 9000, host: 127.0.0.1}\n",
    "off without quotes": "reroute: {mode: off}\nvalidation: {mode: off}\n",
    "two spellings": "tip_spend_guard: {rolling_caps: {per_agent: {max_tokens_total: 5}}}\n",
    "no value": "mode:\nspend_guard:\n  warn_tokens:\n",
    "names of the user": "providers: {a: {endpoint: http://127.0.0.1:1}}\nalerts: {x: [1]}\n",
    "failover": "failover: {enabled: false, chain: [{provider: openai}]}\n",
    "old names": "meta: {configVersion: 1}\nversion: '1.0'\ncompress: true\nvault_path: ''\n",
    "port before proxy.port": "port: 9000\nproxy: {port: abc}\n",
    "one name with a dot": "metrics.enabled: true\ndebug: true\n",
}

#: Each wrong file with the name of its error.
WRONG = {
    "port: abc\n": "port",
    "port: 70000\n": "port",
    "port: true\n": "port",
    "proxy: {port: 0}\n": "proxy.port",
    "proxy: 5\n": "proxy",
    "spend_guard: {block_tokns: 5}\n": "spend_guard.block_tokns",
    "spend_guard: {block_cost_usd: '1,000'}\n": "spend_guard.block_cost_usd",
    "spend_guard: {block_cost_usd: -1}\n": "spend_guard.block_cost_usd",
    "spend_guard: {block_cost_usd: .nan}\n": "spend_guard.block_cost_usd",
    "spend_guard: {default_context_window_percent: 500}\n": "spend_guard",
    "spend_guard: [1]\n": "spend_guard",
    "tip_spend_guard: {rolling_caps: {per_fleet: {max_tokens_total: 1.5}}}\n": (
        "tip_spend_guard.rolling_caps.per_fleet.max_tokens_total"
    ),
    "profile: turbo\n": "profile",
    "mode: fast\n": "mode",
    "reroute: {mode: maybe}\n": "reroute.mode",
    "validation: {mode: 5}\n": "validation.mode",
    "features: {router: maybe}\n": "features.router",
    "features: on\n": "features",
    "compression: {max_chars: [1]}\n": "compression.max_chars",
    "compression: {max_chars: 1e400}\n": "compression.max_chars",
    "compression: {max_chars: true}\n": "compression.max_chars",
    "logging: {level: [1]}\n": "logging.level",
    "failover: {enabled: false, chain: nope}\n": "failover.chain",
    "plugins: {enabled: a.B}\n": "plugins.enabled",
    "budget: {validation_gate_cap: -1}\n": "budget.validation_gate_cap",
    "upstream: {timeout: {read: 90}}\n": "upstream.timeout",
    "compression: {cache_size: {}}\n": "compression.cache_size",
    "spend_guard: {block_tokens: {}}\n": "spend_guard.block_tokens",
    "mode: {a: 1}\n": "mode",
}


@pytest.mark.parametrize("text", RIGHT.values(), ids=RIGHT)
def test_a_right_file_has_no_problem(text):
    assert _names(text) == ([], [])


@pytest.mark.parametrize(("text", "name"), WRONG.items())
def test_a_wrong_value_is_an_error_with_its_name(text, name):
    assert _names(text) == ([name], [])


@pytest.mark.parametrize(
    ("text", "name", "words"),
    [
        ("prot: 9000\n", "prot", "Similar: port"),
        ("compression: {max_char: 5}\n", "compression.max_char", "compression.max_chars"),
        ("listen_address: 0.0.0.0\n", "listen_address", "TOKENPAK_BIND_ADDRESS"),
        ("proxy: {host: 0.0.0.0}\n", "proxy.host", "TOKENPAK_BIND_ADDRESS"),
        ("compression.enabled: false\n", "compression.enabled", "Write `enabled:` below"),
        ("capsule_builder.enabled: true\n", "capsule_builder.enabled", "Write `enabled:` below"),
    ],
)
def test_a_name_without_effect_is_a_warning(text, name, words):
    (problem,) = check_settings(yaml.safe_load(text))
    assert (problem.error, problem.name) == (False, name)
    assert words in problem.text


def test_one_name_with_a_dot_beside_the_right_one_is_a_warning():
    (problem,) = check_settings(
        {"port": 1025, "mode": "safe", "upstream.timeout": 5, "upstream": {"timeout": 6}}
    )
    assert (problem.error, problem.name) == (False, "upstream.timeout")


def test_the_errors_come_first_and_name_the_words_to_write():
    problems = check_settings({"prot": 1, "reroute": {"mode": "maybe"}, "tpy": 1})
    assert [problem.error for problem in problems] == [True, False, False]
    assert str(problems[0]) == (
        "reroute.mode: must be one of: off, advise, enforce. "
        'The unknown value "maybe" counts as advise.'
    )


def test_each_setting_is_right_with_its_default_value():
    for name, value in known_settings().items():
        data = value
        for part in reversed(name.split(".")):
            data = {part: data}
        assert check_settings(data) == [], name


def test_the_check_knows_each_setting_that_the_code_reads():
    """So that a new setting is not called unknown."""
    root = Path(check.__file__).resolve().parents[1]
    read = {}
    for path in root.rglob("*.py"):
        text = path.read_text("utf-8")
        if "config_loader" not in text or "tests" in path.relative_to(root).parts:
            continue
        nodes = list(ast.walk(ast.parse(text)))
        readers = {"_cfg"} if path.parts[-2:] == ("proxy", "config.py") else set()
        for node in nodes:
            if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("config_loader"):
                readers |= {name.asname or name.name for name in node.names if name.name == "get"}
        for node in nodes:
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.args:
                first = node.args[0]
                if node.func.id in readers and isinstance(first, ast.Constant):
                    read[first.value] = f"{path.name}:{node.lineno}"
    assert len(read) > 40
    known = known_settings()
    unknown = {name: place for name, place in read.items() if name not in known}
    assert {n: p for n, p in unknown.items() if n.split(".")[0] not in check._OPEN_SECTIONS} == {}


def _answers(monkeypatch, capsys, path):
    """The exit code and the output of each command that checks the file."""
    commands = {
        "config validate": ("config", "validate"),
        "config validate --config": ("config", "validate", "--config", str(path)),
        "validate-config": ("validate-config", str(path)),
        "config-check": ("config-check", str(path)),
        "home validate": ("home", "validate"),
        "home validate --json": ("home", "validate", "--json"),
        "config doctor": ("config", "doctor"),
        "doctor": ("doctor",),
        "diagnose": ("diagnose",),
    }
    answers = {}
    for title, words in commands.items():
        capsys.readouterr()
        code = _run(monkeypatch, *words)
        shown = capsys.readouterr()
        answers[title] = (code, shown.out + shown.err)
    monkeypatch.setattr(loader, "_config", None)
    code = _op_validate_config({}, False)
    answers["the operation validate-config"] = (code, capsys.readouterr().out)
    return answers


#: These also look at other things, for example at the proxy.
_WIDER = ("config doctor", "doctor", "diagnose")


@pytest.mark.parametrize(
    ("text", "result", "words"),
    [
        (RIGHT["default file"], "right", ""),
        ("prot: 1\n", "right", "Similar: port"),
        ("spend_guard: {block_tokns: 5}\n", "wrong", "spend_guard.block_tokns"),
        ("mode: fast\n", "wrong", "mode: must be one of"),
        ("port: 70000\n", "wrong", "port"),
        (f"api_keys:\n  x: '{SECRET}\n", "damaged", "line"),
        (f"- {SECRET}\n", "damaged", "settings"),
    ],
)
def test_all_commands_give_the_same_answer(home, monkeypatch, capsys, text, result, words):
    path = home / "config.yaml"
    path.write_text(text, encoding="utf-8")
    for title, (code, shown) in _answers(monkeypatch, capsys, path).items():
        expected = {"right": (0,), "wrong": (1,), "damaged": (1, 8)}[result]
        if title not in _WIDER:
            assert code in expected, (title, shown)
        elif result != "right":
            assert code != 0, (title, shown)
        assert SECRET not in shown, title
        if words:
            assert words in shown, title
    assert path.read_text(encoding="utf-8") == text


def test_a_guard_setting_in_one_name():
    """The guard refuses one in its section, and does not see one at the top."""
    (problem,) = check_settings({"spend_guard": {"rolling_caps.enabled": False}})
    assert (problem.error, problem.name) == (True, "spend_guard.rolling_caps.enabled")
    (problem,) = check_settings({"spend_guard.block_tokens": 5})
    assert not problem.error and "Write `block_tokens:` below `spend_guard:`" in problem.text


@pytest.mark.parametrize(
    "text",
    [
        "foo: &a {b: *a}\n",
        "features: &a {b: *a}\n",
        "spend_guard: &a {b: *a}\n",
        "mode: &a [*a]\n",
        # Each level has the one before it nine times: 9 ** 10 names.
        "a0: &a0 {x: 1}\n"
        + "".join(
            f"a{n}: &a{n} {{{', '.join(f'k{i}: *a{n - 1}' for i in range(9))}}}\n"
            for n in range(1, 11)
        )
        + "mode: *a10\nport: *a10\n",
        "\n".join(f"name{n}: 1" for n in range(6000)),
    ],
    ids=["itself", "section", "guard", "list", "many aliases", "many names"],
)
def test_a_strange_file_has_an_answer(home, monkeypatch, capsys, text):
    (home / "config.yaml").write_text(text)
    started = time.perf_counter()
    assert _run(monkeypatch, "config", "validate") in (0, 1)
    cli._print_config_problems()
    assert time.perf_counter() - started < 20
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "text",
    [
        "spend_guard: {rolling_caps: {per_agent: {max_cost_usd: 20 USD}}}\n",
        "tip_spend_guard: {block_tokens: abc}\n",
        "tip_spend_guard: {block_tokns: 5}\n",
    ],
)
@pytest.mark.parametrize("older", [None, '{"spend_guard": {"warn_tokens": 5}}'])
def test_one_wrong_value_is_one_error(home, text, older):
    path = home / "config.yaml"
    path.write_text(text)
    if older:
        (home / "config.json").write_text(older)
    (problem,) = check_file(path)
    assert problem.error and "config.json" not in problem.text


def test_a_wrong_variable_is_no_fault_of_the_file_and_shows_no_value(home):
    (home / "config.yaml").write_text("port: 9000\n")
    code = "from tokenpak.config.check import check_settings; print(*check_settings({}))"
    done = _python(code, TOKENPAK_UPSTREAM_TIMEOUT=SECRET)
    assert done.stdout.strip() == (
        "The file was not checked. TOKENPAK_UPSTREAM_TIMEOUT has a wrong value."
    )


@pytest.mark.parametrize(
    "first",
    [
        "compression: {max_chars: 70}",
        "compression: {max_chars: x}",
        "compression: {max_chars: .inf}",
        "vault: {inject_min_score: " + "9" * 400 + "}",
        "plugins: {enabled: [no.such.Thing]}",
    ],
)
def test_a_check_does_not_change_the_next_command_of_the_process(home, first):
    """`tokenpak menu` runs all commands in one process."""
    path = home / "config.yaml"
    path.write_text(first + "\n")
    code = """
import sys
from tokenpak import _cli_core as cli
from tokenpak.core import config_loader
sys.argv = ["tokenpak", "config", "validate"]
try:
    cli.main()
except SystemExit:
    pass
loaded = [name for name in sys.modules if name.startswith("tokenpak.proxy")]
config_loader.config_read_path().write_text("compression: {max_chars: 77}")
import tokenpak.proxy.config as settings
from tokenpak.proxy import config as same
from tokenpak.config.check import known_settings
print(loaded, settings.COMPACT_MAX_CHARS, same is settings, known_settings()["compression.max_chars"])
"""
    done = _python(code)
    assert done.stdout.splitlines()[-1] == "[] 77 True 120", done.stdout + done.stderr
    assert "Traceback" not in done.stderr
    assert "no.such" not in done.stderr


def _python(code, *words, **variables):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2]), **variables}
    return subprocess.run(
        [sys.executable, "-c", code, *words], env=env, capture_output=True, text=True, timeout=60
    )


def test_the_exit_codes_for_scripts(home, monkeypatch, capsys):
    path = home / "config.yaml"
    commands = (
        ("config", "validate"),
        ("config", "validate", "--config", str(path)),
        ("validate-config", str(path)),
        ("config-check", str(path)),
    )
    for text, code in ((None, 3), ("a: [\n", 8), ("port: 0\n", 1), ("prot: 1\n", 0), ("", 0)):
        if text is not None:
            path.write_text(text)
        assert [_run(monkeypatch, *words) for words in commands] == [code] * 4, text


def test_a_wrong_pair_in_two_files_is_found(home, monkeypatch, capsys):
    """The guard uses the settings of both files and refuses all requests."""
    path = home / "config.yaml"
    path.write_text("spend_guard: {hard_stop_context_window_percent: 90}\n")
    (home / "config.json").write_text('{"spend_guard": {"default_context_window_percent": 95}}')
    (problem,) = check_file(path)
    assert problem.error and "config.json" in problem.text
    monkeypatch.chdir(home)
    assert len(check_file(Path("config.yaml"))) == 1
    other = home / "other.yaml"
    other.write_text(path.read_text())
    assert check_file(other) == []


def test_set_works_beside_another_problem(home, monkeypatch, capsys):
    path = home / "config.yaml"
    path.write_text("spend_guard: {block_tokns: 5}\nmode: fast\n")
    assert _run(monkeypatch, "config", "set", "port", "9001") == 0
    assert _run(monkeypatch, "config", "set", "mode", "slow") == 1
    assert "mode: must be one of" in capsys.readouterr().err
    assert yaml.safe_load(path.read_text())["mode"] == "fast"
    assert _run(monkeypatch, "config", "set", "mode", "strict") == 0
    name = "spend_guard.default_context_window_percent"
    assert _run(monkeypatch, "config", "set", name, "500") == 1
    assert _run(monkeypatch, "config", "set", "budget.validation_gate_cap", "-1") == 1
    assert _run(monkeypatch, "config", "set", name, "80") == 0


def test_json_output_of_home_validate(home, monkeypatch, capsys):
    (home / "config.yaml").write_text("prot: 1\nmode: fast\n")
    assert _run(monkeypatch, "home", "validate", "--json") == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert [text.split(":")[0] for text in payload["issues"]] == ["mode"]
    assert [text.split(":")[0] for text in payload["warnings"]] == ["prot"]


def test_the_file_of_setup_is_right(home, monkeypatch, capsys):
    for profile in ("minimal", "safe", "balanced", "aggressive", "agentic"):
        _run(monkeypatch, "setup", "--profile", profile, "--yes")
        assert check_file(loader.config_read_path()) == [], profile


def test_off_without_quotes_is_off(home, monkeypatch):
    from tokenpak.core.validation.request_validator import get_validation_mode
    from tokenpak.proxy.reroute import load_reroute_config

    (home / "config.yaml").write_text(RIGHT["off without quotes"])
    assert load_reroute_config().mode == "off"
    assert get_validation_mode() == "off"
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setenv("TOKENPAK_REQUEST_VALIDATION", "strict")
    assert load_reroute_config().mode == "enforce"
    assert get_validation_mode() == "strict"


def test_start_names_the_problems(home, monkeypatch, capsys):
    (home / "config.yaml").write_text("prot: 1\nmode: fast\n")
    cli._print_config_problems()
    shown = capsys.readouterr().err
    assert "mode: must be one of" in shown and "prot: no setting has this name" in shown
    (home / "config.yaml").write_text("port: 9000\n")
    cli._print_config_problems()
    assert capsys.readouterr().err == ""


def test_the_check_does_not_need_a_right_file_in_effect(home, tmp_path):
    """The file in effect has a wrong value, and the check is for another file."""
    (home / "config.yaml").write_text("port: abc\ncompression: {max_chars: x}\n")
    other = tmp_path / "other.yaml"
    other.write_text("port: 9000\n")
    assert check_file(other) == []
    # In a new process the import of the proxy reads the file in effect.
    code = "from pathlib import Path; from tokenpak.config.check import check_file"
    code += f"; print(check_file(Path({str(other)!r})))"
    done = _python(code)
    assert (done.stdout.strip(), done.returncode) == ("[]", 0), done.stderr

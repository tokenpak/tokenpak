# SPDX-License-Identifier: Apache-2.0
"""Settings and variables that change nothing are named, and the list of them is right."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

import pytest
import yaml

from tests.config._reachable import LOOKALIKES, SHOW, reachable, trees
from tokenpak import _cli_core as cli
from tokenpak.cli.commands.doctor import run_doctor
from tokenpak.config.check import (
    UNUSED,
    check_file,
    check_settings,
    check_variables,
    known_settings,
    number_variables,
    variables_in_the_code,
)
from tokenpak.core import config_loader as loader

#: The first test reads each part of the package: more than 30 seconds on a busy computer.
pytestmark = pytest.mark.timeout(120)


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


# --- The list -----------------------------------------------------------------

#: Code reads these, and the program still does nothing with them.
_READ_FOR_NOTHING = {
    "db",  # The ledger's code asks for the variable alone.
    "features.cache_registry",  # It makes one object that nobody asks.
    "features.skeleton",  # See test_the_skeleton_module_is_missing.
    "logging.include_request_body",  # In a table. See test_the_log_has_no_bodies.
    "logging.include_response_body",
    "plugins.enabled",  # See test_no_code_runs_a_plugin.
}
_NOT_IN_THE_LIST = {
    "failover.chain",  # Without `failover.enabled` nobody expects an effect.
    "pro.pak_recall.enabled",  # cli/commands/pak.py goes through the levels in a loop.
}


def _is_read(name, variable):
    """Whether code that can run looks up this setting or its variable."""
    for part in reachable():
        if name in part.words or (variable and variable in part.words):
            return True
        if "." in name and set(name.split(".")) <= part.words:  # data["a"]["b"]
            return True
    return False


def test_the_list_is_the_settings_that_no_code_uses():
    variables = loader.setting_variables()
    known = {name for name in known_settings() if not name.startswith(loader.GUARD_SECTIONS)}
    assert len(known) > 80 and len(reachable()) > 5000
    unused = {name for name in known if not _is_read(name, variables.get(name))}
    listed = {name for name in UNUSED if not name.startswith("spend_guard.")}
    assert unused - _NOT_IN_THE_LIST == listed - _READ_FOR_NOTHING
    assert _READ_FOR_NOTHING <= listed


@lru_cache(maxsize=1)
def _uses():
    """For each name the functions ("" for a module) that use it in any way but a write."""
    found = defaultdict(set)
    for file, tree in trees().items():
        todo = [(tree, "")]
        while todo:
            node, function = todo.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function = node.name
            for child in ast.iter_child_nodes(node):
                todo.append((child, function))
            if isinstance(getattr(node, "ctx", None), (ast.Store, ast.Del)):
                continue
            if isinstance(node, ast.Attribute):
                found[node.attr].add((file, function))
            elif isinstance(node, ast.Name):
                found[node.id].add((file, function))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                found[node.value].add((file, function))
    return found


def _functions_with(name):
    return _uses().get(name, set())


def test_the_list_has_each_unused_setting_of_the_spend_guard():
    """The guard has its settings as fields. Loading, checking and showing them is no use."""
    policy, snapshot = "proxy/tokenpak_guard/policy.py", "proxy/guard_snapshot_endpoint.py"
    no_use = {
        (policy, ""),
        (policy, "load_config"),
        (policy, "validate_accounting_basis"),
        (snapshot, ""),
        ("config/check.py", ""),
        ("config/check.py", "_guard_settings"),
        ("proxy/config.py", ""),
        ("proxy/server.py", "do_GET"),
    }
    fields = {name.partition(".")[2] for name in known_settings() if name.count(".") == 1}
    fields &= {name.partition(".")[2] for name in known_settings() if "spend_guard." in name}
    assert len(fields) > 25
    unused = {name for name in fields if not _functions_with(name) - no_use}
    # The guard puts these names together: f"rolling_caps_per_fleet_{name}".
    unused -= {"rolling_caps_per_fleet_max_cache_read_tokens"}
    unused -= {"rolling_caps_per_fleet_max_cost_usd", "rolling_caps_per_fleet_max_tokens_total"}
    assert {f"spend_guard.{name}" for name in unused} == {
        name for name in UNUSED if name.startswith("spend_guard.")
    }


def test_only_the_table_has_the_setting_db():
    """Other code has the same word for a column, a folder or an argument."""
    look_up = re.compile(r"""(?:get|_cfg|_deep_get)\(\s*(?:\w+,\s*)?["']db["']""")
    package = Path(cli.__file__).parent
    found = {file for file in trees() if look_up.search((package / file).read_text("utf-8"))}
    assert found == {"core/config_loader.py", "cli/commands/cost.py"}  # A part of its answer.


def test_no_code_runs_a_plugin():
    for name in ("_plugin_registry", "_cache_registry"):
        assert {file for file, _ in _functions_with(name)} <= {"proxy/config.py"}, name


def test_the_log_has_no_bodies():
    """These functions make the settings. `LoggerConfig` has fields with the same names."""
    loads = {("telemetry/monitoring/request_logger.py", "_load_logging_config")}
    for name in ("include_request_body", "include_response_body"):
        assert _functions_with(name) == loads, name  # The name in the table.
        assert _functions_with(f"logging.{name}") == loads | {
            ("config/check.py", ""),
            ("core/config_loader.py", "_all_settings"),
        }


def test_the_skeleton_module_is_missing():
    assert importlib.util.find_spec("tokenpak.skeleton_extractor") is None


#: Where the package uses the names that the method passes over. None of these uses
#: gives a setting an effect.
_USES_WITHOUT_EFFECT = {
    "ProxyConfig": {("proxy/config.py", "")},
    "_build_legacy_health_payload": {("proxy/routes.py", "_route_health")},
    "_configured_validation_gate_cap": {
        ("config/check.py", "check_settings"),
        ("core/config_loader.py", "_all_settings"),
        ("proxy/config.py", ""),
    },
    "load_failover_config": {
        ("proxy/failover.py", "__init__"),
        ("proxy/failover.py", "reload_config"),
        ("proxy/failover_engine.py", ""),
        ("proxy/failover_engine.py", "__init__"),
        ("proxy/startup.py", "run_startup_checks"),
    },
    "load_settings_context": {
        ("dashboard/app.py", "api_settings_current"),
        ("dashboard/app.py", "settings_claude_code"),
    },
    "run_doctor": {
        ("_cli_core.py", "cmd_doctor"),
        ("cli/commands/config_env.py", "cmd_config_doctor"),
        ("cli/commands/doctor.py", ""),
        ("cli/commands/doctor.py", "doctor_cmd"),
        ("cli/commands/exec.py", "_op_health_check"),
    },
    "use_profile": {("proxy/server.py", "main")},
    "compact_text": {
        ("compression/extraction/extractor.py", "choose_injection"),  # EntityExtractor's
        ("compression/pipeline.py", "compact_request_body"),
        ("vault/indexer.py", "index_file"),  # EntityExtractor's
    },
    # The proxy makes no failover object.
    "FailoverManager": {("proxy/failover_engine.py", ""), ("proxy/failover_engine.py", "__init__")},
}


def test_the_names_that_the_method_passes_over_have_no_new_use():
    """A new use can give a setting an effect. Then the list of unused ones is wrong."""
    assert SHOW | {name for _, name in LOOKALIKES} <= _USES_WITHOUT_EFFECT.keys()
    for name, uses in _USES_WITHOUT_EFFECT.items():
        assert _functions_with(name) == uses, name


def test_the_method_finds_each_way_to_use_a_setting(tmp_path, monkeypatch):
    """The same search in a small package with one use of each kind."""
    from tests.config import _reachable

    def found(text):
        (tmp_path / "main.py").write_text(text)
        for cached in (_reachable.trees, _reachable.reachable):
            cached.cache_clear()
        return set().union(*(part.words for part in _reachable.reachable()))

    monkeypatch.setattr(_reachable, "ROOT", tmp_path)
    (tmp_path / "config.py").write_text("USED = read('a.b')\nclass Run:\n  def go(self): USED\n")
    try:
        assert "a.b" not in found("from tokenpak.config import USED, Run\n__all__ = ['USED']\n")
        assert "a.b" not in found("from tokenpak.config import USED\ndef nobody(): return USED\n")
        for use in (
            "from tokenpak.config import USED\nprint(USED)",
            "from tokenpak.config import USED as other\ndef f(): return other\nf()",
            "import tokenpak.config as config\nif config.USED: pass",
            "import tokenpak.config as config\nprint(getattr(config, 'USED'))",
            "from tokenpak.config import Run\nRun().go()",
            "from tokenpak.config import USED\n@app.get('/')\ndef page(): return USED",
            "import os\nprint(os.environ.get('a.b'))",
            "print(data['a.b'])",
        ):
            assert "a.b" in found(use), use
        assert "a.b" not in found("import os\nos.environ['a.b'] = '1'")
    finally:
        for cached in (_reachable.trees, _reachable.reachable):
            cached.cache_clear()


def test_the_default_file_has_no_unused_setting():
    text = loader.generate_default_yaml()
    for name in UNUSED:
        section, _, last = name.partition(".")
        assert last or not re.search(rf"^[ #]*{name}:", text, re.M), name
        part = re.search(rf"^{section}:\n((?: .*\n|\n)*)", text, re.M)
        assert part is None or not re.search(rf"^[ #]*{last}:", part[1], re.M), name


# --- The messages --------------------------------------------------------------


def test_only_a_changed_value_gives_a_warning():
    for name in UNUSED:
        value = known_settings()[name]
        section, _, last = name.partition(".")
        data = {section: {last: value}} if last else {name: value}
        assert check_settings(data) == [], name
    (problem,) = check_settings(
        {"features": {"semantic_cache": True, "trace": False}, "capsule": {"min_chars": 9}}
    )
    assert not problem.error
    (guard,) = check_settings({"tip_spend_guard": {"default_dollar_cap": 5}})
    assert str(guard) == (
        "This version does not use: "
        "spend_guard.default_dollar_cap (use spend_guard.block_cost_usd)."
    )
    assert str(problem) == (
        "This version does not use: capsule.min_chars (use features.capsule_min_chars), "
        "features.semantic_cache (not active yet), features.trace."
    )
    (problem,) = check_settings({"rate_limit_rpm": 1, "plugins": {"enabled": ["a.B"]}})
    assert "TokenPak does not limit the requests per minute" in str(problem)
    assert "plugins.enabled (the proxy loads plugins, but never runs them)" in str(problem)


def test_variables_without_effect():
    environ = {
        "TOKENPAK_SEMANTIC_CACHE": "1",
        "TOKENPAK_TRACE": "true",  # As without the variable.
        "TOKENPAK_COMPACT_MAX_CHARS": "abc",
        "TOKENPAK_CAPSULE_HOT_WINDOW": "3",
        "TOKENPAK_VALIDATION_STRICT": "1",
        "TOKENPAK_PROT": "9000",
        "TOKENPAK_UPSTREAM_ANTHROPIC": "http://127.0.0.1:1",
        "TOKENPAK_HOME": "x",
        "OTHER": "1",
    }
    unused, unknown = check_variables(environ)
    assert str(unused) == (
        "This version does not use: TOKENPAK_COMPACT_MAX_CHARS "
        "(only for programs that call compact_request_body), "
        "TOKENPAK_SEMANTIC_CACHE (not active yet), "
        "TOKENPAK_VALIDATION_STRICT (use TOKENPAK_REQUEST_VALIDATION=strict)."
    )
    assert unknown.name == "TOKENPAK_PROT" and "Similar: TOKENPAK_PORT" in unknown.text
    assert check_variables(environ, names=False) == [unused]
    assert check_variables({}) == []


def test_a_variable_that_must_be_a_number():
    """The proxy does not start with most of these, and the error had no name."""
    environ = {
        "TOKENPAK_POOL_READ_TIMEOUT": "abc",
        "TOKENPAK_POOL_MAX_CONNECTIONS": "1.5",
        "TOKENPAK_UPSTREAM_RETRIES": "",
        "TOKENPAK_POOL_CLOSE_TIMEOUT_SECS": "2.5",
        "TOKENPAK_COMPANION_BUDGET": "",  # The code allows this one to be empty.
        "TOKENPAK_AGENT": "abc",
    }
    assert [(problem.name, problem.text) for problem in check_variables(environ)] == [
        ("TOKENPAK_POOL_MAX_CONNECTIONS", "must be a whole number."),
        ("TOKENPAK_POOL_READ_TIMEOUT", "must be a number."),
        ("TOKENPAK_UPSTREAM_RETRIES", "must be a whole number."),
    ]


def test_an_empty_variable_is_wrong_only_where_the_proxy_refuses_it():
    refused = {
        "TOKENPAK_MEMORY_CEILING_MB",
        "TOKENPAK_MEMORY_CHECK_SECS",
        "TOKENPAK_POOL_READ_TIMEOUT",
        "TOKENPAK_SPEND_GUARD_CONTEXT_WINDOW_PERCENT",
        "TOKENPAK_VAULT_CACHE_PRELOAD",
        "TOKENPAK_VAULT_MEMORY_MAX",
    }
    accepted = {
        "TOKENPAK_INJECT_BUDGET",
        "TOKENPAK_INJECT_MIN_SCORE",
        "TOKENPAK_LOG_RETENTION_DAYS",
        "TOKENPAK_PORT",
        "TOKENPAK_SPEND_GUARD_ROLLING_PER_AGENT_TOKENS",
        "TOKENPAK_SPEND_GUARD_WARN_TOKENS",
        "TOKENPAK_VAULT_AUTO_REINDEX",
    }
    for empty in ("", "  "):
        found = check_variables(dict.fromkeys(refused | accepted, empty))
        assert {problem.name for problem in found} == refused


def test_the_numbers_of_the_memory_guard_are_known():
    from tokenpak.proxy.memory_guard import _MEMORY_ENV_NAMES

    numbers = {name for name in _MEMORY_ENV_NAMES if name.endswith(("_MB", "_SECS"))}
    assert len(numbers) == 5 and numbers <= number_variables().keys()
    wrong = check_variables(dict.fromkeys(numbers, "abc"))
    assert {problem.name for problem in wrong if problem.error} == numbers


def test_the_number_variables_are_the_ones_that_the_code_converts():
    """Found a second way: `int(…)` or `float(…)` around a look-up in the environment."""
    converted = {}
    for file, tree in trees().items():
        for call in ast.walk(tree) if file.startswith("proxy/") else ():
            kind = isinstance(call, ast.Call) and getattr(call.func, "id", "")
            if kind in ("int", "float"):
                for node in (inner for arg in call.args for inner in ast.walk(arg)):
                    if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "get":
                        name = getattr(node.args[0], "value", None)
                        if "environ" in ast.dump(node.func) and str(name).startswith("TOKENPAK_"):
                            converted[name] = {"int": int, "float": float}[kind]
    assert len(converted) > 40
    unused = {loader.setting_variables().get(name) for name in UNUSED}
    found = {name: kind for name, (kind, _) in number_variables().items()}
    assert converted.items() - found.items() == set() or converted.keys() - found.keys() <= unused


def test_each_variable_in_the_code_is_known():
    """Found a second way, so that the search misses no spelling."""
    names = set()
    for file, tree in trees().items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if re.fullmatch(r"TOKENPAK_[A-Z0-9_]+", node.value):
                    names.add(node.value)
    assert len(names) > 300
    found = check_variables(dict.fromkeys(names, ""))
    assert [problem for problem in found if not problem.error] == []
    assert "TOKENPAK_TELEMETRY_DB" in variables_in_the_code()


#: Variables of the test runs and of the Compose file, which the package does not read.
_NOT_FOR_THE_PACKAGE = {
    "TOKENPAK_CPU_LIMIT",
    "TOKENPAK_MEMORY_LIMIT",
    "TOKENPAK_REALCLIENT",
    "TOKENPAK_SKIP_GATE",
    "TOKENPAK_TEST_MODE",
}


#: The guides say about these that the proxy does not use them.
_EXPLAINED = {
    "TOKENPAK_COMPACT",
    "TOKENPAK_COMPACT_CACHE_SIZE",
    "TOKENPAK_COMPACT_MAX_CHARS",
    "TOKENPAK_COMPACT_THRESHOLD_TOKENS",
}


def test_the_documentation_names_only_variables_that_have_an_effect():
    root = Path(__file__).parents[2]
    looked_up = set().union(*(part.words for part in reachable()))
    settings = loader.setting_variables()
    dead = {settings[name] for name in UNUSED if name in settings} - _EXPLAINED
    dead -= {settings[name] for name in settings.keys() - UNUSED.keys()}
    dead -= {"TOKENPAK_DB"}  # The variable works, only `db` in the file does not.
    # These two places look up their variables in a loop.
    looked_up |= {"TOKENPAK_TELEMETRY_DB"} | _EXPLAINED | set(settings.values())
    files = [root / "README.md", root / ".env.example", root / "tokenpak" / ".env.example"]
    files += (root / "docs").rglob("*.md")
    for path in files:
        if "release-log" in path.parts:
            continue
        names = set(re.findall(r"\bTOKENPAK_[A-Z0-9_]*[A-Z0-9]\b", path.read_text("utf-8")))
        found = check_variables(dict.fromkeys(names - _NOT_FOR_THE_PACKAGE, ""))
        assert [problem.name for problem in found if not problem.error] == [], path
        names -= _NOT_FOR_THE_PACKAGE | looked_up - dead
        assert [
            name
            for name in names
            if "_SPEND_GUARD_" not in name and not name.startswith("TOKENPAK_GUARD_")
        ] == [], path


def test_the_commands_name_them(home, monkeypatch, capsys):
    path = home / "config.yaml"
    path.write_text("features: {semantic_cache: true}\n")
    monkeypatch.setenv("TOKENPAK_FAILURE_MEMORY", "1")
    monkeypatch.setenv("TOKENPAK_PROT", "1")
    cli._print_config_problems()
    shown = capsys.readouterr().err
    assert "features.semantic_cache (not active yet)" in shown
    assert "TOKENPAK_FAILURE_MEMORY" in shown
    assert "TOKENPAK_PROT" not in shown  # This search is too slow for the start.
    for command in (("config", "doctor", "--verbose"), ("doctor", "--verbose")):
        _run(monkeypatch, *command)
        shown = capsys.readouterr().out
        assert "features.semantic_cache (not active yet)" in shown, command
        assert "TOKENPAK_FAILURE_MEMORY" in shown and "TOKENPAK_PROT" in shown, command


@pytest.mark.parametrize(
    ("name", "words"),
    [
        ("TOKENPAK_POOL_READ_TIMEOUT", "doctor"),
        ("TOKENPAK_INJECT_BUDGET", "doctor"),
        ("TOKENPAK_WS_PORT", "doctor --json"),
        ("TOKENPAK_COMPACT_MAX_CHARS", "config doctor"),
        ("TOKENPAK_SPEND_GUARD_WARN_TOKENS", "config doctor --json"),
    ],
)
def test_the_commands_survive_a_wrong_variable(home, name, words):
    """In a new process: this one has the values of the settings already."""
    env = {**os.environ, name: "12x", "PYTHONPATH": str(Path(cli.__file__).parents[1])}
    done = subprocess.run(
        [sys.executable, "-m", "tokenpak", *words.split()],
        env={**env, "TOKENPAK_PORT": "1"},
        cwd=home,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert "Traceback" not in done.stderr and done.returncode, done.stderr
    assert re.search(rf"{name}\W.*must be a (whole )?number|not checked\. {name} has", done.stdout)
    if "--json" in words:
        json.loads(done.stdout)


def test_set_says_that_a_setting_has_no_effect(home, monkeypatch, capsys):
    assert _run(monkeypatch, "config", "set", "features.semantic_cache", "true") == 0
    shown = capsys.readouterr()
    assert "does not use features.semantic_cache (not active yet)" in shown.err
    assert "Restart" not in shown.out
    assert _run(monkeypatch, "config", "set", "port", "9000") == 0
    shown = capsys.readouterr()
    assert "Restart" in shown.out and "does not use" not in shown.err


def test_set_works_beside_an_endless_number(home, monkeypatch, capsys):
    (home / "config.yaml").write_text("upstream: {timeout: .inf}\n")
    assert _run(monkeypatch, "config", "set", "port", "9001") == 0
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("before", [None, "a: [\n"], ids=["no file", "damaged file"])
def test_doctor_fix_writes_a_file_that_all_commands_accept(home, monkeypatch, capsys, before):
    path = home / "config.yaml"
    if before:
        path.write_text(before)
    run_doctor(fix=True)
    shown = capsys.readouterr().out
    new = "" if before else "reroute:\n  handoff_mode: confirm\n"
    assert path.read_text(encoding="utf-8") == loader.generate_default_yaml() + new
    assert not (home / "config.json").exists()
    assert check_file(path) == []
    assert _run(monkeypatch, "config", "validate") == 0
    copy = home / "config.yaml.bak"
    assert (copy.read_text() if copy.exists() else None) == before
    assert ("only in that copy" in shown) == bool(before)


@pytest.mark.parametrize(
    "damaged, kept",
    [
        ("port: 9000\nprofile: safe  # mine\nspend_guard: {block_cost_usd: 5\n", ["9000", "safe"]),
        ('proxy:\r\n  host: 127.0.0.1\r\n  port: "9000"\r\na: [\r\n', ["9000"]),
        ('{"port": 9000,\n "profile": "safe",\n', ["9000", "safe"]),
        ("port: 99999\na: [\n", []),
        ("profile: unknown\na: [\n", []),
        ("# port: 9000\nupstream: http://a:9000\nport:\na: [\n", []),
        ("port: 9000 9001\nsupport: 1234\na: [\n", []),
        (b"\xff\xfeport: 9000\n\x00[", []),
    ],
)
def test_doctor_fix_keeps_the_port_and_the_profile(home, capsys, damaged, kept):
    path = home / "config.yaml"
    for _ in range(2):  # The second copy gets a name of its own.
        path.write_bytes(damaged if isinstance(damaged, bytes) else damaged.encode())
        run_doctor(fix=True)
        shown = capsys.readouterr().out
        assert ("Kept from it: port 9000" in shown) == bool(kept)
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert data["port"] == (9000 if kept else 8766)
        assert data.get("profile") == ("safe" if "safe" in kept else None)
        assert "block_cost_usd" not in data["spend_guard"] and check_file(path) == []
    assert len(list(home.glob("config.yaml.bak*"))) == 2


def test_doctor_fix_names_a_damaged_file_of_an_older_home(tmp_path, monkeypatch, capsys, home):
    old = tmp_path / ".tokenpak" / "config.yaml"
    old.parent.mkdir()
    old.write_text("spend_guard: {block_cost_usd: 1\n")
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "new"))
    run_doctor(fix=True)
    shown = capsys.readouterr().out
    assert old.read_text() == "spend_guard: {block_cost_usd: 1\n"
    assert (tmp_path / "new" / "config.yaml").exists()
    assert "Left the invalid config as it is" in shown and "not in effect now" in shown


def test_doctor_fix_without_permission_gives_a_message(home, monkeypatch, capsys):
    def refuse(*_args, **_kwargs):
        raise PermissionError("no permission")

    monkeypatch.setattr(loader, "write_default_config", refuse)
    run_doctor(fix=True)
    assert "Not repaired: no permission" in capsys.readouterr().out

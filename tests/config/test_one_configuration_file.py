# SPDX-License-Identifier: Apache-2.0
"""One configuration file: each command reads and writes the same ``config.yaml``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

from tokenpak import _cli_core as cli
from tokenpak.cli.commands.config import known_settings
from tokenpak.core import config as switches
from tokenpak.core import config_loader as loader
from tokenpak.core.config_loader import ConfigFileError
from tokenpak.proxy.spend_guard.policy import load_config as guard_config

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in [name for name in os.environ if name.startswith("TOKENPAK_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(loader, "_config", None)
    return tmp_path / ".tpk"


def _run(monkeypatch, *words):
    """Run one command in this process and return its exit code."""
    monkeypatch.setattr(sys, "argv", ["tokenpak", *words])
    monkeypatch.setattr(loader, "_config", None)
    try:
        cli.main()
    except SystemExit as stopped:
        return stopped.code or 0
    return 0


def _put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return path


def _names(folder):
    return sorted(path.name for path in folder.glob("config*"))


# ── An edit keeps the rest of the file ───────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "key", "value", "expected"),
    [
        ("", "debug", True, "debug: true\n"),
        ("# c\nmode: a  # why\nport: 1\n", "mode", "b", "# c\nmode: b  # why\nport: 1\n"),
        ("a:\n  # in\n  b: 1  # b\nc: 2", "a.b", 5, "a:\n  # in\n  b: 5  # b\nc: 2"),
        ("a:\r\n    b: 1\r\nc: 2\r\n", "a.z", 3, "a:\r\n    z: 3\r\n    b: 1\r\nc: 2\r\n"),
        ("c: 2", "a.z", "x: y", "c: 2\na:\n  z: 'x: y'\n"),
        ("a:\nc: 1\n", "a.z", 1, "a:\n  z: 1\nc: 1\n"),
        ("port:\nc: 1\n", "port", 9, "port: 9\nc: 1\n"),
        ("metrics.enabled: true\n", "metrics.enabled", False, "metrics.enabled: false\n"),
        ("p:\n  e:\n  - a\n  - b\nc: 1\n", "p.e", ["q"], None),
        ("a: {b: 1}  # x\n", "a.z", 1, None),
        ("x: &r {a: 1}\ny: *r\n", "y.a", 2, None),
        ("---\na: 1\n...\n", "debug", True, None),
        ("a: 1\na: 2\n", "a", 3, None),
    ],
)
def test_an_edit_changes_one_value(home, text, key, value, expected):
    path = _put(home / "config.yaml", text)
    before = yaml.safe_load(text) or {}
    assert loader.save_setting(key, value) == path
    new = path.read_bytes().decode()
    if expected is not None:
        assert new == expected
    after = yaml.safe_load(new)
    part = after if key in before else None
    if part is None:
        part = after
        for name in key.split(".")[:-1]:
            part = part[name]
        assert part[key.split(".")[-1]] == value
    else:
        assert part[key] == value
    for name in before:
        if name != key.split(".")[0] and name != key:
            assert after[name] == before[name]
    assert _names(home) == ["config.yaml"]


def test_a_file_in_the_code_page_of_the_computer_keeps_its_text(home, monkeypatch):
    monkeypatch.setattr("locale.getpreferredencoding", lambda *a: "cp1252")
    path = _put(home / "config.yaml", "name: Müller\n".encode("cp1252"))
    loader.save_setting("debug", True)
    assert path.read_text(encoding="utf-8") == "name: Müller\ndebug: true\n"


@pytest.mark.parametrize(
    "text", ["a: [\n", "- x\n", "plain\n", b"\xff\xfe\x00", "a: " + "[" * 5000]
)
def test_a_damaged_file_stays_as_it_is(home, monkeypatch, capsys, text):
    path = _put(home / "config.yaml", text)
    before = path.read_bytes()
    with pytest.raises(ConfigFileError):
        loader.save_setting("a.b", 1)
    for words in (("debug", "on"), ("config", "set", "port", "9000")):
        assert _run(monkeypatch, *words) == 1
        assert "cannot be read" in capsys.readouterr().err
    assert path.read_bytes() == before and _names(home) == ["config.yaml"]


def test_a_setting_below_a_value_is_refused(home):
    path = _put(home / "config.yaml", "a: 3\n")
    with pytest.raises(ConfigFileError, match="`a`"):
        loader.save_setting("a.b", 1)
    assert path.read_text() == "a: 3\n"


def test_a_failed_write_leaves_the_old_file(home, monkeypatch):
    path = _put(home / "config.yaml", "a: 3\n")

    def refuse(*_):
        raise OSError("no")

    monkeypatch.setattr(loader.os, "replace", refuse)
    with pytest.raises(OSError):
        loader.save_setting("a", 4)
    assert path.read_text() == "a: 3\n" and _names(home) == ["config.yaml"]


# ── Which file ───────────────────────────────────────────────────────────────


def _each_reader(path):
    """Write a setting for each part that reads the file, and ask each part."""
    from tokenpak.alerts import _get_config_path
    from tokenpak.core.runtime._proxy_port import selected_port
    from tokenpak.proxy.failover import load_failover_config
    from tokenpak.proxy.guard_snapshot_endpoint import _effective_config
    from tokenpak.proxy.reroute import load_reroute_config

    _put(
        path,
        "port: 19301\ndebug: true\nspend_guard: {block_tokens: 77}\nreroute: {mode: enforce}\n"
        "failover: {enabled: true, chain: [{provider: anthropic}]}\n",
    )
    loader._config = None
    return {
        "loader": loader.load_config().get("port"),
        "port": selected_port(strict=True),
        "switch": switches.get_debug_enabled(),
        "guard": _effective_config().block_tokens,
        "failover": load_failover_config().enabled,
        "reroute": load_reroute_config().mode,
        "alerts": _get_config_path(),
    }


@pytest.mark.parametrize("text", ["", " \n", "# port: 1\n\n  # more\n", "---\n{}\n", "\ufeff# x\n"])
def test_a_file_without_settings_does_not_hide_an_older_home(home, tmp_path, text):
    _put(home / "config.yaml", text)
    assert loader.config_read_path() == home / "config.yaml"
    older = _put(tmp_path / ".tokenpak" / "config.yaml", "port: 5\n")
    assert loader.config_read_path() == older
    _put(home / "config.yaml", text + "a: # b\n")
    assert loader.config_read_path() == home / "config.yaml"


@pytest.mark.parametrize("where", ["home", "sandbox", "named", "legacy", "yml", "json"])
def test_all_parts_read_the_same_file(home, tmp_path, monkeypatch, where):
    path = home / "config.yaml"
    if where == "sandbox":
        monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "box"))
        _put(home / "config.yaml", "port: 1\n")
        path = tmp_path / "box" / "config.yaml"
    elif where == "named":
        _put(home / "config.yaml", "port: 1\n")
        path = tmp_path / "other" / "mine.yaml"
        monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    elif where == "legacy":
        path = tmp_path / ".tokenpak" / "config.yaml"
    elif where == "yml":
        path = home / "config.yml"
    found = _each_reader(path)
    if where == "json":
        data = yaml.safe_load(path.read_text())
        path.unlink()
        path = _put(home / "config.json", json.dumps(data))
        found = {**found, "alerts": path}
        loader._config = None
        assert loader.load_config() == data
    assert found == {
        "loader": 19301,
        "port": 19301,
        "switch": True,
        "guard": 77,
        "failover": True,
        "reroute": "enforce",
        "alerts": path,
    }


def test_a_named_file_is_written_where_it_is(home, tmp_path, monkeypatch):
    path = _put(tmp_path / "other" / "mine.yaml", "port: 19302\n")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    assert _run(monkeypatch, "debug", "on") == 0
    assert yaml.safe_load(path.read_text()) == {"port": 19302, "debug": True}
    assert _names(home) == []


def test_no_command_writes_outside_of_the_selected_home(home, tmp_path, monkeypatch, capsys):
    """The readers also find the real file from a TOKENPAK_HOME without one."""
    real = _put(home / "config.yaml", "port: 19303\n")
    box = tmp_path / "box"
    monkeypatch.setenv("TOKENPAK_HOME", str(box))
    commands = [
        ("debug", "on"),
        ("config", "set", "mode", "safe"),
        ("config", "init", "--force"),
        ("home", "init", "--force"),
        ("setup", "--profile", "minimal", "--yes"),
    ]
    for words in commands:
        box.mkdir(exist_ok=True)
        for path in box.iterdir():
            path.unlink()
        assert _run(monkeypatch, *words) == 0, (words, capsys.readouterr())
        assert (box / "config.yaml").exists()
        assert real.read_text() == "port: 19303\n" and _names(home) == ["config.yaml"]


# ── The commands ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("command", [("config", "init"), ("home", "init")])
def test_the_default_file(home, monkeypatch, capsys, command):
    assert _run(monkeypatch, *command) == 0
    path = home / "config.yaml"
    assert path.read_bytes() == loader.generate_default_yaml().encode()
    _put(path, "port: 19304\n")
    assert _run(monkeypatch, *command) == 0
    assert "already exists" in capsys.readouterr().out
    assert path.read_text() == "port: 19304\n"
    assert _run(monkeypatch, *command, "--force") == 0
    assert path.read_bytes() == loader.generate_default_yaml().encode()
    assert (home / "config.yaml.bak").read_text() == "port: 19304\n"


_DEFAULTS = """
import json, os, sys
from dataclasses import asdict
from tokenpak.core import config_loader
asked, real = {}, config_loader.get
def get(key, default=None, env_var=None, cast=None):
    asked[key] = default
    return real(key, default, env_var, cast)
config_loader.get = get
from tokenpak.proxy import config
from tokenpak.proxy.spend_guard.policy import load_config
simple = (bool, int, float, str, type(None))
print(json.dumps({
    "defaults": asked,
    "proxy": {k: v for k, v in vars(config).items() if k.isupper() and isinstance(v, simple)},
    "profile": config.profile_settings(),
    "guard": asdict(load_config()),
    "shown": config_loader.get_all(),
}, default=str))
"""


def _proxy_settings(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    env["PYTHONPATH"] = str(ROOT)
    command = [sys.executable, "-c", _DEFAULTS]
    done = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, timeout=90)
    assert done.returncode == 0, done.stderr.decode(errors="replace")
    found = json.loads(done.stdout)
    paths = found["proxy"], found["shown"]
    for values, name in zip(paths, ("VAULT_INDEX_PATH", "vault.index_path")):
        values[name] = os.path.normpath(os.path.expanduser(values[name]))
    return found


def test_the_default_file_changes_no_setting(home, tmp_path):
    """The file of older versions switched on dollar limits, for example."""
    without = _proxy_settings(tmp_path)
    _put(home / "config.yaml", loader.generate_default_yaml())
    assert _proxy_settings(tmp_path) == without
    assert without["guard"]["block_cost_usd"] == 0


def test_config_show_has_the_defaults_of_the_proxy(home, tmp_path):
    found = _proxy_settings(tmp_path)
    known = known_settings()
    for key, default in found["defaults"].items():
        if key == "profile" or key.startswith("spend_guard."):
            continue
        assert key in known, key
        if key != "vault.index_path":
            assert found["shown"].get(key, default) == default, key


def test_config_show_has_the_values_of_the_profile(home, monkeypatch, capsys):
    from tokenpak.proxy import config

    monkeypatch.setattr(config, "ACTIVE_PROFILE", "aggressive")
    _put(home / "config.yaml", "spend_guard: {block_tokens: 77}\nfeatures: {trace: false}\n")
    assert _run(monkeypatch, "config", "show", "--json") == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["profile"] == shown["mode"] == "aggressive"
    assert shown["features.capsule_builder"] is True and shown["features.trace"] is False
    assert shown["spend_guard.block_tokens"] == 77
    _put(home / "config.yaml", "spend_guard: {nope: 1}\n")
    assert _run(monkeypatch, "config", "show", "--json") == 0
    captured = capsys.readouterr()
    assert "spend_guard.nope" in captured.err and json.loads(captured.out)["port"] == 8766


@pytest.mark.parametrize(
    ("key", "raw", "value"),
    [
        ("port", "19305", 19305),
        ("mode", "safe", "safe"),
        ("profile", "aggressive", "aggressive"),
        ("compression.enabled", "off", False),
        ("stats_footer", "1", True),
        ("vault.inject_min_score", "3", 3),
        ("vault.source_root", "2026", "2026"),
        ("plugins.enabled", "[a.B, c.D]", ["a.B", "c.D"]),
        ("spend_guard.block_cost_usd", "12.5", 12.5),
        ("spend_guard.reservations_enabled", "true", True),
        ("reroute.mode", "off", "off"),
    ],
)
def test_config_set(home, monkeypatch, capsys, key, raw, value):
    _put(home / "config.yaml", "# mine\nupstream:\n  timeout: 5\n")
    assert _run(monkeypatch, "config", "set", key, raw) == 0
    out = capsys.readouterr().out
    assert f"{key} = {value}" in out and str(home / "config.yaml") in out
    text = (home / "config.yaml").read_text()
    assert text.startswith("# mine\n")
    data = yaml.safe_load(text)
    assert data.pop("upstream") == {"timeout": 5}
    for name in key.split("."):
        data = data[name]
    assert data == value and type(data) is type(value)


@pytest.mark.parametrize(
    ("key", "raw", "code", "words"),
    [
        ("prot", "1", 2, "Similar: port"),
        ("pricing.x", "1", 2, "No setting"),
        ("spend_guard", "5", 2, "No setting"),
        ("port", "70000", 1, "port"),
        ("port", "abc", 1, "a whole number"),
        ("port", "true", 1, "a whole number"),
        ("compression.enabled", "maybe", 1, "true or false"),
        ("plugins.enabled", "x", 1, "a list"),
        ("profile", "turbo", 1, "minimal"),
        ("spend_guard.nope", "1", 1, "spend_guard.nope"),
    ],
)
def test_config_set_refuses_a_wrong_name_or_value(home, monkeypatch, capsys, key, raw, code, words):
    path = _put(home / "config.yaml", "mode: hybrid\n")
    assert _run(monkeypatch, "config", "set", key, raw) == code
    assert words in capsys.readouterr().err
    assert path.read_text() == "mode: hybrid\n"


def test_setup_keeps_a_copy_of_the_old_file(home, monkeypatch, capsys):
    _put(home / "config.json", '{"port": 19306, "alerts": {"x": 1}}')
    assert _run(monkeypatch, "setup", "--profile", "minimal", "--yes") == 0
    assert "config.json.bak" in capsys.readouterr().out
    assert _names(home) == ["config.json.bak", "config.yaml"]
    assert json.loads((home / "config.json.bak").read_text())["alerts"] == {"x": 1}
    assert yaml.safe_load((home / "config.yaml").read_text())["proxy"]["port"] == 19306


@pytest.mark.parametrize(
    "text, variable, name",
    [
        ("port: abc\n", None, "port"),
        ("compression: {max_chars: [1]}\n", None, "compression.max_chars"),
        ("", "abc", "TOKENPAK_PORT"),
    ],
)
def test_show_names_a_wrong_value(home, monkeypatch, capsys, text, variable, name):
    _put(home / "config.yaml", text)
    if variable:
        monkeypatch.setenv("TOKENPAK_PORT", variable)
    assert _run(monkeypatch, "config", "show") == 3
    assert f"✗ {name} has a wrong value" in capsys.readouterr().err


def test_no_copy_replaces_an_earlier_one(home, monkeypatch):
    for port in (1, 2, 3):
        _put(home / "config.yaml", f"port: {port}\n")
        assert _run(monkeypatch, "config", "init", "--force") == 0
    names = ["config.yaml.bak", "config.yaml.bak2", "config.yaml.bak3"]
    assert [(home / name).read_text() for name in names] == [f"port: {n}\n" for n in (1, 2, 3)]


def test_debug_stays_on_after_the_next_command(home, monkeypatch, capsys):
    """Before, each next command moved config.json away, and debug was off again."""
    assert _run(monkeypatch, "debug", "on") == 0
    for _ in range(2):
        assert _run(monkeypatch, "config", "show") == 0
        assert switches.get_debug_enabled() is True
    monkeypatch.setenv("TOKENPAK_DEBUG", "1")
    capsys.readouterr()
    assert _run(monkeypatch, "debug", "off") == 0
    assert "TOKENPAK_DEBUG" in capsys.readouterr().out
    monkeypatch.delenv("TOKENPAK_DEBUG")
    assert switches.get_debug_enabled() is False


def test_migrate_adds_only_what_is_missing(home, monkeypatch, capsys):
    old = {
        "port": 19307,
        "mode": "safe",
        "plugins": ["a.B"],
        "request_validation": "strict",
        "logging": {"level": "debug", "enabled": False},
        "api_keys": {"x": "a-secret"},
    }
    _put(home / "config.json", json.dumps(old))
    path = _put(home / "config.yaml", "# mine\nport: 19308\nlogging:\n  level: info\n")
    assert _run(monkeypatch, "config", "migrate", "--dry-run") == 0
    assert "a-secret" not in capsys.readouterr().out
    assert path.read_text().count("\n") == 4 and (home / "config.json").exists()
    assert _run(monkeypatch, "config", "migrate") == 0
    assert path.read_text().startswith("# mine\n")
    assert yaml.safe_load(path.read_text()) == {
        "port": 19308,
        "mode": "safe",
        "plugins": {"enabled": ["a.B"]},
        "validation": {"mode": "strict"},
        "logging": {"level": "info", "enabled": False},
        "api_keys": {"x": "a-secret"},
    }
    assert _names(home) == ["config.json.migrated", "config.yaml"]
    assert _run(monkeypatch, "config", "migrate") == 0
    assert "Nothing to migrate" in capsys.readouterr().out


def test_home_validate_and_explain_read_the_file_in_effect(home, monkeypatch, capsys):
    _put(home / "config.yaml", "proxy: {port: 19309}\nprofile: minimal\n")
    assert _run(monkeypatch, "home", "validate") == 0
    capsys.readouterr()
    assert _run(monkeypatch, "home", "explain", "--json") == 0
    shown = capsys.readouterr().out
    assert "19309" in shown and "minimal" in shown and "config.yaml" in shown
    _put(home / "config.yaml", "port: 70000\n")
    assert _run(monkeypatch, "home", "validate") == 1
    _put(home / "config.yaml", "port: [\n")
    assert _run(monkeypatch, "home", "validate") == 1


def test_the_guard_settings_of_the_default_file_are_the_built_in_ones():
    raw = yaml.safe_load(loader.generate_default_yaml())
    assert asdict(guard_config(raw_config=raw)) == asdict(guard_config(raw_config={}))

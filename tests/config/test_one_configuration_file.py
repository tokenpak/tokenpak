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
from tokenpak.config.check import check_file, known_settings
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
        ("a: {b: 1}  # x\n", "a.z", 1, "a: {z: 1, b: 1}  # x\n"),
        ("a: {b: {c: 1}}  # x\n", "a.b.c", "}", "a: {b: {c: '}'}}  # x\n"),
        ("a: {}  # x\nc: 1\n", "a.z.y", 1, "a:  # x\n  z:\n    y: 1\nc: 1\n"),
        ("a:\r\n  # in\r\nc: 1\r\n", "a.z", 1, "a:\r\n  z: 1\r\n  # in\r\nc: 1\r\n"),
        ("a:  # x", "a.z", 1, "a:  # x\n  z: 1"),
        ("b:\n  a: null  # x\nc: 1\n", "b.a.z", 1, "b:\n  a:  # x\n    z: 1\nc: 1\n"),
        ("a:\n  - b: 1\n\n# c\nd: 1\n", "a", [], "a:\n  []\n\n# c\nd: 1\n"),
        ("a: 1\na: 2  # x\n", "a", 3, "a: 1\na: 3  # x\n"),
        ("# x\n{}\n", "a", 1, "a: 1\n"),
        ("x: &r {a: 1}\ny: *r\n", "y.a", 2, None),
        ("---\na: 1\n...\n", "debug", True, None),
        ("a: |\n  t\nb: 1\n", "a", "u", None),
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
    lost = "#" in text and "#" not in new
    assert _names(home) == ["config.yaml", "config.yaml.bak"][: 1 + lost]


def test_comments_that_go_stay_in_a_copy(home, capsys):
    text = "# mine\nx: &r {a: 1}\ny: *r\n"
    path = _put(home / "config.yaml", text)
    loader.save_setting("y.a", 2)
    assert yaml.safe_load(path.read_text()) == {"x": {"a": 1}, "y": {"a": 2}}
    assert (home / "config.yaml.bak").read_text() == text
    assert "config.yaml.bak" in capsys.readouterr().err


@pytest.mark.timeout(120)  # Many real processes: more than 30 seconds on a busy computer.
def test_each_setting_of_the_default_file_changes_without_a_loss(home):
    """Comments, order and the other values stay."""
    default = loader.generate_default_yaml()
    comments = [line for line in default.splitlines() if line.lstrip().startswith("#")]
    for name in known_settings():
        path = _put(home / "config.yaml", default)
        loader.save_setting(name, "new")
        assert [
            x for x in path.read_text("utf-8").splitlines() if x.lstrip().startswith("#")
        ] == comments
    assert _names(home) == ["config.yaml"]


def test_two_writers_at_the_same_time_lose_no_setting(home):
    path = _put(home / "config.yaml", "a: 1\n")
    other = iter(["a: 1\nb: 2\n", "a: 1\nb: 3\nc: 4\n"])

    def write_too(_):
        if text := next(other, None):
            path.write_text(text)

    loader.save_settings([(["z"], 5)], check=write_too)
    assert yaml.safe_load(path.read_text()) == {"a": 1, "b": 3, "c": 4, "z": 5}
    assert _names(home) == ["config.yaml"]


_WRITER = """
import sys, time
from tokenpak.core.config_loader import save_setting
print("ready", flush=True)
sys.stdin.readline()
for number in range(15):
    save_setting(f"{sys.argv[1]}.n{number}", number)
"""


def test_commands_at_the_same_time_lose_no_setting(home):
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    path = _put(home / "config.yaml", "# mine\nport: 1\n")
    command = [sys.executable, "-c", _WRITER]
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    writers = [subprocess.Popen([*command, name], env=env, text=True, **pipes) for name in "abc"]
    try:
        for writer in writers:
            assert writer.stdout.readline() == "ready\n"
        for writer in writers:
            writer.stdin.write("\n")
            writer.stdin.flush()
        while any(writer.poll() is None for writer in writers):
            assert loader.read_file(path)["port"] == 1
        assert [writer.communicate(timeout=60)[1] for writer in writers] == ["", "", ""]
    finally:
        for writer in writers:
            writer.kill()
    numbers = {f"n{number}": number for number in range(15)}
    expected = {"port": 1, **dict.fromkeys("abc", numbers)}
    assert yaml.safe_load(path.read_text()) == expected
    assert sorted(entry.name for entry in home.iterdir()) == ["config.yaml"]


def test_the_lock_of_a_stopped_command_does_not_stay(home):
    path = _put(home / "config.yaml", "a: 1\n")
    lock = _put(home / ".config.yaml.lock", "")
    os.utime(lock, (1, 1))
    loader.save_setting("a", 2)
    assert path.read_text() == "a: 2\n" and not lock.exists()


def test_a_reader_of_the_file_does_not_stop_a_write(home):
    import threading

    path = _put(home / "config.yaml", "a: 1\n")
    with path.open() as reader:
        closing = threading.Timer(0.2, reader.close)
        closing.start()
        loader.save_setting("a", 2)
        closing.join()
    assert path.read_text() == "a: 2\n"


@pytest.mark.parametrize(
    "command",
    [("debug", "on"), ("config", "init", "--force"), ("setup", "--profile", "minimal", "--yes")],
)
def test_a_file_that_cannot_be_replaced_gives_a_message(home, monkeypatch, capsys, command):
    path = _put(home / "config.yaml", "a: &x {b: 1}  # mine\nc: *x\n")

    def refuse(*_):
        raise PermissionError("another program uses it")

    monkeypatch.setattr(loader.os, "replace", refuse)
    monkeypatch.setattr(loader.time, "sleep", lambda _: None)
    assert _run(monkeypatch, *command) == 1
    assert f"{path.name} cannot be replaced" in capsys.readouterr().err
    assert _names(home) == ["config.yaml"] and "# mine" in path.read_text()


def test_migrate_is_complete_when_the_older_file_cannot_move(home, monkeypatch, capsys):
    _put(home / "config.json", '{"mode": "safe"}')
    path = _put(home / "config.yaml", "port: 1\n")
    replace = os.replace

    def only_yaml(old, new):
        if "json" in str(old):
            raise PermissionError("another program uses it")
        replace(old, new)

    monkeypatch.setattr(os, "replace", only_yaml)
    assert _run(monkeypatch, "config", "migrate") == 0
    assert "config.json stays" in capsys.readouterr().out
    assert yaml.safe_load(path.read_text()) == {"port": 1, "mode": "safe"}


@pytest.mark.parametrize(
    ("variable", "key", "value"),
    [
        ("TOKENPAK_PORT", "port", "19311"),
        ("TOKENPAK_SPEND_GUARD_BLOCK_COST_USD", "tip_spend_guard.block_cost_usd", "4"),
    ],
)
def test_set_tells_when_another_value_is_in_effect(home, monkeypatch, capsys, variable, key, value):
    monkeypatch.delenv(variable, raising=False)
    assert _run(monkeypatch, "config", "set", key, value) == 0
    assert "In effect" not in capsys.readouterr().err
    monkeypatch.setenv(variable, "19312")
    assert _run(monkeypatch, "config", "set", key, value) == 0
    assert f"In effect is {key} = 19312" in capsys.readouterr().err


def test_set_tells_when_another_limit_changes_the_value(home, monkeypatch, capsys):
    """A hard stop of 0 gets the value of the hold. Any other one counts as written."""
    _put(home / "config.yaml", "spend_guard: {block_tokens: 600000, block_cost_usd: 10}\n")
    assert _run(monkeypatch, "config", "set", "spend_guard.hard_block_tokens", "0") == 0
    assert "In effect is spend_guard.hard_block_tokens = 600000" in capsys.readouterr().err
    assert _run(monkeypatch, "config", "set", "spend_guard.hard_block_cost_usd", "5") == 0
    error = capsys.readouterr().err
    assert "In effect" not in error
    assert "hard_block_cost_usd: 5.0 is below block_cost_usd (10.0)" in error
    assert "requests between the two are refused, not held" in error
    assert _run(monkeypatch, "config", "set", "spend_guard.block_cost_usd", "9") == 0
    assert "hard_block_cost_usd: 5.0 is below" in capsys.readouterr().err
    assert _run(monkeypatch, "config", "set", "spend_guard.warn_tokens", "9") == 0
    assert "is below" not in capsys.readouterr().err
    # The hold can be in the older file.
    _put(home / "config.json", '{"spend_guard": {"block_cost_usd": 10}}')
    _put(home / "config.yaml", "spend_guard: {hard_block_cost_usd: 5}\n")
    found = [str(problem) for problem in check_file(home / "config.yaml")]
    assert len([text for text in found if "counts as written" in text]) == 1
    # Alone the hard stop is below the built-in hold, but not below the one of the older file.
    _put(home / "config.json", '{"spend_guard": {"block_tokens": 200000}}')
    _put(home / "config.yaml", "spend_guard: {hard_block_tokens: 300000}\n")
    assert [str(problem) for problem in check_file(home / "config.yaml")] == []


@pytest.mark.parametrize("command", [("debug", "on"), ("config", "init", "--force")])
def test_a_command_is_complete_when_the_older_file_cannot_move(home, monkeypatch, command):
    _put(home / "config.json", '{"port": 19310}')

    def refuse(*_, **__):
        raise PermissionError("another program uses it")

    replace, unlink = os.replace, Path.unlink
    monkeypatch.setattr(
        loader.os, "replace", lambda a, b: (refuse if "json" in str(a) else replace)(a, b)
    )
    monkeypatch.setattr(
        Path, "unlink", lambda a, **k: (refuse if a.name == "config.json" else unlink)(a, **k)
    )
    assert _run(monkeypatch, *command) == 0
    assert {"config.json", "config.yaml"} <= set(_names(home))
    assert loader.config_read_path() == home / "config.yaml"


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


@pytest.mark.parametrize(
    "text",
    [
        "",
        " \n",
        "# port: 1\n\n  # more\n",
        "---\n{}\n",
        "\ufeff# x\n",
        "--- # x\n",
        "null\n",
        "~ # x\n",
        "---\n...\n---\n",
        "{ }\n",
        "%YAML 1.1\n---\n",
    ],
)
def test_a_file_without_settings_does_not_hide_an_older_home(home, tmp_path, text):
    _put(home / "config.yaml", text)
    assert loader.config_read_path() == home / "config.yaml"
    older = _put(tmp_path / ".tokenpak" / "config.yaml", "port: 5\n")
    assert loader.config_read_path() == older
    _put(home / "config.yaml", text + "a: # b\n")
    assert loader.config_read_path() == home / "config.yaml"


@pytest.mark.parametrize(
    "data, counts",
    [
        ({}, False),
        ({"debug": True, "metrics.enabled": True}, False),
        ({"capsule_builder": {"enabled": True}, "vault": {}}, False),
        ({"capsule_builder": {"enabled": True}, "port": 1}, True),
        ({"spend_guard": {"block_tokens": 1}}, True),
        ([1], False),
    ],
)
def test_only_switches_in_an_older_file_do_not_hide_an_older_home(home, tmp_path, data, counts):
    path = _put(home / "config.json", "\ufeff" + json.dumps(data))
    older = _put(tmp_path / ".tokenpak" / "config.yaml", "port: 5\n")
    assert loader.config_read_path() == (path if counts else older)


def test_a_file_that_cannot_be_read_is_not_empty(home, tmp_path, monkeypatch):
    path = _put(home / "config.yaml", "port: 1\n")
    _put(home / "config.json", '{"port": 2}')
    _put(tmp_path / ".tokenpak" / "config.yaml", "port: 3\n")
    for method in ("read_text", "read_bytes"):
        real = getattr(Path, method)

        def read(self, *args, real=real, **kwargs):
            if self == path:
                raise PermissionError("no")
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Path, method, read)
    assert loader.config_read_path() == path
    assert _run(monkeypatch, "config", "set", "port", "4") == 1
    assert _names(home) == ["config.json", "config.yaml"]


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
    new = "reroute:\n  handoff_mode: confirm\n"
    assert path.read_bytes() == (loader.generate_default_yaml() + new).encode()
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
    # A name with an underscore is no setting. It tells who chose a value, also a built-in one.
    "guard": {k: v for k, v in asdict(load_config()).items() if k[0] != "_"},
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
    # What the loader notes for itself is no setting.
    internal = {f"spend_guard.{name}" for name in ("_set_names", "explicit_limits")}
    assert not internal & (shown.keys() | known_settings().keys())
    _put(home / "config.yaml", "spend_guard: {nope: 1}\n")
    assert _run(monkeypatch, "config", "show", "--json") == 0
    captured = capsys.readouterr()
    assert "spend_guard.nope" in captured.err and json.loads(captured.out)["port"] == 8766


@pytest.mark.parametrize("text", ["port: [\n", "- a\n"])
def test_show_does_not_hide_a_damaged_file(home, monkeypatch, capsys, text):
    _put(home / "config.yaml", text)
    assert _run(monkeypatch, "config", "show") == 8
    captured = capsys.readouterr()
    assert "config.yaml cannot be read" in captured.err and "[core]" not in captured.out


SECRET = "sk-" + "synthetic-only"


@pytest.mark.parametrize(
    "text",
    [
        f'api_keys:\n  x: "{SECRET}\nport: 1\n',
        f"api_keys: {{x: {SECRET}\n",
        f"api_keys:\n  x: *{SECRET}\n",
        f"api_keys:\n  x: !{SECRET} 1\n",
        f"api_keys:\n  x: !a'{SECRET}' 1\n",
        f"api_keys:\n  x: !{SECRET}'y\n",
        f"api_keys:\n  x: !!int {SECRET}\n",
        f"api_keys:\n  x: !!bool {SECRET}\n",
        f"api_keys:\n  x: !!timestamp {SECRET}\n",
        f"api_keys:\n  x: !{SECRET}!y 1\n",
        "x: 2026-13-45\n",
        f"api_keys:\n  x: {SECRET}: 1\n",
        f"x: {SECRET}\n y: 1\n",
        f"\t{SECRET}: 1\n",
    ],
)
def test_no_message_shows_a_part_of_a_damaged_file(home, monkeypatch, capsys, text):
    _put(home / "config.yaml", text)
    commands = [
        ("config", "show"),
        ("config", "set", "port", "9000"),
        ("config", "migrate"),
        ("debug", "on"),
        ("home", "validate"),
        ("start",),
        ("diagnose",),
        ("doctor",),
    ]
    for words in commands:
        code = _run(monkeypatch, *words)
        captured = capsys.readouterr()
        assert SECRET not in captured.out + captured.err, words
        if words[0] in ("config", "start") and words[1:] != ("migrate",):
            assert code != 0 and "Traceback" not in captured.err, (words, captured)
            assert "line" in captured.err or "does not fit its type" in captured.err


@pytest.mark.parametrize(
    ("key", "raw", "value"),
    [
        ("port", "19305", 19305),
        ("port", "019305", 19305),
        ("mode", "safe", "safe"),
        ("profile", "aggressive", "aggressive"),
        ("compression.enabled", "off", False),
        ("stats_footer", "1", True),
        ("vault.inject_min_score", "3", 3),
        ("vault.source_root", "2026", "2026"),
        ("plugins.enabled", "[a.B, c.D]", ["a.B", "c.D"]),
        ("spend_guard.block_cost_usd", "12.5", 12.5),
        ("spend_guard.default_dollar_cap", "1e3", 1000.0),
        ("spend_guard.rolling_caps.per_fleet.max_tokens_total", "500000", 500000),
        ("tip_spend_guard.rolling_caps_per_agent_max_cost_usd", "0", 0),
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
        ("port", "1:30", 1, "a whole number"),
        ("listen_address", "0.0.0.0", 2, "TOKENPAK_BIND_ADDRESS"),
        ("vault.inject_min_score", "nan", 1, "a number"),
        ("spend_guard.nope", "1", 2, "spend_guard.nope"),
        ("spend_guard.rolling_caps", "1", 2, "Similar: "),
        ("spend_guard.block_cost_usd", "$10", 1, "a number"),
        ("spend_guard.block_cost_usd", "1,000", 1, "a number"),
        ("spend_guard.block_cost_usd", "-1", 1, "0 or more"),
        pytest.param("spend_guard.block_cost_usd", "9" * 400, 1, "a number", id="long number"),
        pytest.param("port", "9" * 5000, 1, "a whole number", id="longer number"),
        ("spend_guard.default_dollar_cap", "inf", 1, "a number"),
        ("spend_guard.reservations_enabled", "treu", 1, "true or false"),
        ("spend_guard.rolling_caps_per_fleet_max_tokens_total", "1e6", 1, "a whole number"),
        ("tip_spend_guard.rolling_caps.per_agent.max_tokens_total", "500k", 1, "a whole number"),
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


@pytest.mark.parametrize(
    "text, name, value",
    [
        ("port: abc\n", "port", "9000"),
        ("compression:\n  max_chars: x\n", "compression.max_chars", "9"),
    ],
)
def test_set_repairs_a_wrong_value(home, monkeypatch, text, name, value):
    path = _put(home / "config.yaml", text)
    assert _run(monkeypatch, "config", "set", name, value) == 0
    assert path.read_text() == text.replace("abc", value).replace(" x\n", f" {value}\n")


@pytest.mark.parametrize(
    "name", ["vault.inject_min_score", "spend_guard.hard_block_cost_usd", "TOKENPAK_INJECT_TOP_K"]
)
def test_a_wrong_value_that_the_proxy_reads_when_it_loads(home, tmp_path, name):
    """In a new process each time, because the modules read the value only once."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    env |= {"PYTHONPATH": str(ROOT), "PYTHONUTF8": "1"}
    text = "port: 1\n"
    if name.isupper():
        env[name] = "x,0"
    else:
        text = "{}:\n  {}: x,0\n".format(*name.split("."))
    path = _put(home / "config.yaml", text)

    def run(*words):
        command = [sys.executable, "-m", "tokenpak", "config", *words]
        done = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, timeout=90)
        assert b"Traceback" not in done.stderr, done.stderr.decode()
        return done.returncode, done.stderr.decode()

    code, words = run("show")
    assert code == 3 and f"✗ {name} has a wrong value" in words
    key = "port" if name.isupper() else name
    code, words = run("set", key, "5")
    if name.isupper():
        assert code == 1 and name in words and path.read_text() == text
    else:
        assert code == 0 and path.read_text() == text.replace("x,0", "5")


def test_a_file_with_only_comments_is_not_lost(home, tmp_path, monkeypatch, capsys):
    notes = "# my notes\n"
    box = tmp_path / "box"
    _put(home / "config.yaml", "port: 19311\n")
    path = _put(box / "config.yaml", notes)
    monkeypatch.setenv("TOKENPAK_HOME", str(box))
    for command in (("config", "init"), ("home", "init")):
        assert _run(monkeypatch, *command) == 0
        assert "already exists" in capsys.readouterr().out and path.read_text() == notes
    for command in (("config", "init", "--force"), ("setup", "--profile", "minimal", "--yes")):
        _put(path, notes)
        (box / "config.yaml.bak").unlink(missing_ok=True)
        assert _run(monkeypatch, *command) == 0
        assert (box / "config.yaml.bak").read_text() == notes
    monkeypatch.delenv("TOKENPAK_HOME")
    _put(home / "config.yaml", notes)
    _put(home / "config.json", '{"port": 19312}')
    assert _run(monkeypatch, "debug", "on") == 0
    assert (home / "config.yaml.bak").read_text() == notes
    assert loader.read_file(home / "config.yaml") == {"port": 19312, "debug": True}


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


def test_a_switch_of_an_older_file_can_be_switched_off(home, monkeypatch):
    older = {"metrics.enabled": True, "debug": True}
    _put(home / "config.json", json.dumps(older))
    _put(home / "config.yaml", "port: 19313\n")
    assert switches.get_metrics_enabled() and switches.get_debug_enabled()
    assert _run(monkeypatch, "config", "set", "metrics.enabled", "false") == 0
    assert not switches.get_metrics_enabled() and switches.get_debug_enabled()
    assert _run(monkeypatch, "config", "migrate") == 0
    assert not switches.get_metrics_enabled() and switches.get_debug_enabled()
    data = yaml.safe_load((home / "config.yaml").read_text())
    assert data == {"debug": True, "metrics": {"enabled": False}, "port": 19313}


@pytest.mark.parametrize("alias", ["spend_guard", "tip_spend_guard"])
def test_the_limits_of_an_older_file_stay(home, monkeypatch, alias):
    _put(home / "config.json", json.dumps({alias: {"block_tokens": 5, "warn_tokens": 3}}))
    for text, tokens in (("port: 1\n", 5), ("spend_guard: {block_tokens: 6}\n", 6)):
        _put(home / "config.yaml", text)
        monkeypatch.setattr(loader, "_config", None)
        assert (guard_config().block_tokens, guard_config().warn_tokens) == (tokens, 3)
        from tokenpak.proxy.guard_snapshot_endpoint import _effective_config

        assert _effective_config().block_tokens == tokens
    _put(home / "config.yaml", "spend_guard: 5\n")
    monkeypatch.setattr(loader, "_config", None)
    with pytest.raises(ValueError):
        guard_config()


def test_comments_in_a_list_that_changes_stay_in_a_copy(home, capsys):
    text = "# top\nplugins:\n  enabled:\n    - a.B  # why\n    - c.D\n"
    path = _put(home / "config.yaml", text)
    loader.save_setting("plugins.enabled", ["c.D"])
    assert path.read_text() == "# top\nplugins:\n  enabled:\n    [c.D]\n"
    assert (home / "config.yaml.bak").read_text() == text
    assert "config.yaml.bak" in capsys.readouterr().err


NAME = "per_fleet_max_tokens_total"
FLAT, NESTED = f"rolling_caps_{NAME}", "rolling_caps.per_fleet.max_tokens_total"
AGENT = "rolling_caps.per_agent.max_cost_usd"


@pytest.mark.parametrize("flat", [True, False])
@pytest.mark.parametrize(
    ("has", "new"), [("spend_guard", "tip_spend_guard"), ("tip_spend_guard", "spend_guard")]
)
def test_set_in_the_other_section_keeps_each_limit(home, monkeypatch, capsys, has, new, flat):
    """The sections have two names, and each can have a block `rolling_caps`."""
    fleet = f"{{{FLAT}: 5}}" if flat else "{rolling_caps: {per_fleet: {max_tokens_total: 5}}}"
    _put(home / "config.yaml", f"{has}: {fleet}\n")
    assert _run(monkeypatch, "config", "set", f"{new}.{AGENT}", "2") == 0
    assert "In effect" not in capsys.readouterr().err
    limits = guard_config()
    assert (getattr(limits, FLAT), limits.rolling_caps_per_agent_max_cost_usd) == (5, 2)
    assert _run(monkeypatch, "config", "set", f"{new}.{NESTED}", "6") == 0
    assert "In effect" not in capsys.readouterr().err
    assert getattr(guard_config(), FLAT) == 6


@pytest.mark.parametrize(
    ("key", "place"),
    [
        ("spend_guard.rolling_caps.window_seconds", "tip_spend_guard.rolling_caps"),
        ("spend_guard.rolling_caps_window_seconds", "spend_guard"),
        ("tip_spend_guard.rolling_caps.enabled", "tip_spend_guard.rolling_caps"),
        ("spend_guard.warn_cost_usd", "spend_guard"),
    ],
)
def test_set_writes_to_the_block_in_effect(home, monkeypatch, capsys, key, place):
    """The guard uses the switch and the window of the last block only."""
    _put(
        home / "config.yaml",
        "spend_guard: {rolling_caps: {enabled: false, window_seconds: 1}}\n"
        "tip_spend_guard: {rolling_caps: {per_fleet: {max_tokens_total: 5}}}\n",
    )
    limits = guard_config()
    assert (limits.rolling_caps_enabled, limits.rolling_caps_window_seconds) == (True, 3600)
    value = "false" if key.endswith("enabled") else "7200"
    assert _run(monkeypatch, "config", "set", key, value) == 0
    shown = capsys.readouterr()
    assert f"✔ {place}." in shown.out and "In effect" not in shown.err
    assert getattr(guard_config(), FLAT) == 5


@pytest.mark.parametrize("wrong", ["5", "[1]", "off", "''"])
def test_set_beside_a_guard_section_without_settings(home, monkeypatch, capsys, wrong):
    _put(home / "config.yaml", f"tip_spend_guard: {wrong}\n")
    assert _run(monkeypatch, "config", "set", f"spend_guard.{FLAT}", "6") == 1
    assert "tip_spend_guard: must hold settings" in capsys.readouterr().err


def test_migrate_stops_for_a_guard_section_without_settings(home, monkeypatch, capsys):
    _put(home / "config.yaml", "port: 1025\n")
    _put(home / "config.json", '{"spend_guard": [1]}')
    assert _run(monkeypatch, "config", "migrate") == 8
    assert "spend_guard holds no settings" in capsys.readouterr().out
    assert (home / "config.json").exists()


@pytest.mark.parametrize(
    ("yaml_text", "json_text"),
    [
        (
            "spend_guard: {rolling_caps: {per_fleet: {max_tokens_total: 5}}}\n"
            "tip_spend_guard: {rolling_caps: {per_agent: {max_cost_usd: 2}}}\n",
            '{"spend_guard": {"warn_cost_usd": 3}}',
        ),
        (
            f"spend_guard: {{{FLAT}: '1,000', rolling_caps_per_agent_max_cost_usd: 2}}\n",
            f'{{"spend_guard": {{"{FLAT}": 5}}}}',
        ),
    ],
    ids=["two sections", "wrong text"],
)
def test_migrate_keeps_the_limits_in_effect(home, monkeypatch, yaml_text, json_text):
    _put(home / "config.yaml", yaml_text)
    _put(home / "config.json", json_text)
    for command in (("config", "show"), ("config", "migrate")):
        assert _run(monkeypatch, *command) == 0
        limits = guard_config()
        assert (getattr(limits, FLAT), limits.rolling_caps_per_agent_max_cost_usd) == (5, 2)
    assert not (home / "config.json").exists()


@pytest.mark.parametrize("text", ["null", "5", "[1]", "{per_fleet: null}", "{per_fleet: 5}"])
def test_a_wrong_nested_limit_stays_without_effect(home, text):
    """As before: an update must not refuse all requests for it."""
    _put(home / "config.yaml", f"spend_guard: {{rolling_caps: {text}, {FLAT}: 5}}\n")
    _put(home / "config.json", '{"spend_guard": {"warn_tokens": 7}}')
    limits = guard_config()
    assert (getattr(limits, FLAT), limits.warn_tokens) == (5, 7)


def test_init_without_a_place_for_the_file_gives_a_message(home, monkeypatch, capsys):
    def refuse(*_):
        raise PermissionError("no")

    home.mkdir()
    with monkeypatch.context() as patched:
        patched.setattr(loader.os, "open", refuse)
        patched.setattr(loader.time, "sleep", lambda _: None)
        assert _run(patched, "config", "init") == 1
        assert "No file can be written" in capsys.readouterr().err
        _put(home / "config.yaml", "port: 1\n")
        assert _run(patched, "config", "init") == 0
        assert "already exists" in capsys.readouterr().out


@pytest.mark.parametrize(
    "older, newer",
    [
        ("spend_guard: {rolling_caps: {per_fleet: {max_tokens_total: 5}}}", ""),
        ("", "spend_guard: {rolling_caps: {per_fleet: {max_tokens_total: 5}}}"),
        ("", f"tip_spend_guard: {{{FLAT}: 5}}\nspend_guard: {{{FLAT}: 6}}"),
        ("", f"spend_guard: {{{FLAT}: 5}}"),
        (f"tip_spend_guard: {{{FLAT}: 5}}", "spend_guard: {warn_tokens: 1}"),
    ],
)
@pytest.mark.parametrize("key", [f"spend_guard.{FLAT}", f"tip_spend_guard.{NESTED}"])
def test_a_limit_that_set_writes_is_in_effect(home, monkeypatch, older, newer, key):
    """Also when the file has the same setting in another spelling."""
    from tokenpak.proxy.guard_snapshot_endpoint import _effective_config

    if older:
        _put(home / "config.json", json.dumps({**yaml.safe_load(older), "port": 2}))
    _put(home / "config.yaml", f"port: 1\n{newer}\n")
    for value in (7, 100):
        assert _run(monkeypatch, "config", "set", key, str(value)) == 0
        monkeypatch.setattr(loader, "_config", None)
        assert getattr(guard_config(), FLAT) == value
        assert getattr(_effective_config(), FLAT) == value


def test_set_refuses_a_limit_that_does_not_fit_to_the_older_file(home, monkeypatch, capsys):
    """Both files are in effect, and the guard refuses all requests for a wrong pair."""
    _put(home / "config.json", '{"spend_guard": {"default_context_window_percent": 95}}')
    path = _put(home / "config.yaml", "port: 1\n")
    key = "spend_guard.hard_stop_context_window_percent"
    assert _run(monkeypatch, "config", "set", key, "90") == 1
    assert "Not changed" in capsys.readouterr().err
    assert path.read_text() == "port: 1\n"
    assert _run(monkeypatch, "config", "set", key, "96") == 0


@pytest.mark.parametrize(
    "newer", [f"spend_guard: {{{FLAT}: 5}}", f"tip_spend_guard: {{{FLAT}: 5}}"]
)
def test_migrate_does_not_change_a_limit_in_effect(home, monkeypatch, newer):
    older = {"rolling_caps": {"per_fleet": {"max_tokens_total": 900000}}, "warn_tokens": 7}
    _put(home / "config.json", json.dumps({"tip_spend_guard": older}))
    path = _put(home / "config.yaml", f"{newer}\n")
    before = asdict(guard_config())
    assert before[FLAT] == 5 and before["warn_tokens"] == 7
    assert _run(monkeypatch, "config", "migrate") == 0
    monkeypatch.setattr(loader, "_config", None)
    assert asdict(guard_config()) == before
    assert _names(home) == ["config.json.migrated", "config.yaml"]
    assert yaml.safe_load(path.read_text())["spend_guard"]["warn_tokens"] == 7


def test_migrate_keeps_all_settings_of_names_with_dots(home, monkeypatch):
    old = {"a": {"b": {"c": 1}}, "a.b.d": 2, "x": 1, "x.y": 3}
    _put(home / "config.json", json.dumps(old))
    path = _put(home / "config.yaml", "port: 1\n")
    assert _run(monkeypatch, "config", "migrate") == 0
    assert yaml.safe_load(path.read_text()) == {
        "port": 1,
        "a": {"b": {"c": 1, "d": 2}},
        "x": {"y": 3},
    }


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
    assert guard_config(raw_config=raw) == guard_config(raw_config={})

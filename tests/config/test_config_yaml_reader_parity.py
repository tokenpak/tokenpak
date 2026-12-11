import argparse
import builtins
import codecs
import io
import json
import math
import sys
from pathlib import Path

import pytest
import yaml

from tokenpak import _cli_core, _paths, alerts
from tokenpak.alerts.channels import _load_channel_configs
from tokenpak.cli.commands.config_env import run_doctor
from tokenpak.cli.commands.doctor import run_doctor as run_system_doctor
from tokenpak.core import config_loader
from tokenpak.proxy.guard_snapshot_endpoint import _raw_config


@pytest.mark.parametrize("reader", ["runtime", "doctor", "rules", "channels", "migrate", "guard"])
@pytest.mark.parametrize(
    "case",
    ["mixed", "bom", "top_nan", "nested_nan", "decode", "syntax", "tag", "list", "precedence"],
)
def test_config_yaml_readers(tmp_path, monkeypatch, capsys, caplog, reader, case):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(config_loader, "_load_error", None)
    path = tmp_path / "config.yaml"
    settings = "alerts:\n  marker: café\n  channels: [{type: email}]\n"
    mixed = "7: integer\ntrue: boolean\nnull: null-key\n2.5: fractional\n"
    payload = {
        "mixed": (settings + mixed).encode(),
        "bom": codecs.BOM_UTF8 + settings.encode(),
        "top_nan": (settings + "metric: .nan\n").encode(),
        "nested_nan": (settings + "metric: {samples: [.nan]}\n").encode(),
        "decode": b"alerts: \xff",
        "syntax": b"alerts: [",
        "tag": b"alerts: !unsupported {marker: ignored}",
        "list": b"[alerts]",
        "precedence": settings.encode(),
    }[case]
    if case == "precedence":
        monkeypatch.delenv("TOKENPAK_HOME")
        other = tmp_path / ".tokenpak"
        other.mkdir()
        (other / "config.yaml").write_text("alerts: {marker: legacy}", encoding="utf-8")
        path = tmp_path / ".tpk" / "config.yaml"
        path.parent.mkdir()
    path.write_bytes(payload)
    legacy = path.with_name("config.json")
    legacy_bytes = b'{"logging":{"enabled":true},"alerts":{"channels":[{"type":"fallback"}]}}'
    legacy.write_bytes(legacy_bytes)
    invalid = case in {"decode", "syntax", "tag", "list"}

    if case == "bom":
        # Model a Windows locale even when the test runs on a UTF-8 runner.
        def locale_open(opener):
            def call(file, mode="r", *args, **kwargs):
                if file == path or file == str(path):
                    if "b" not in mode and "encoding" not in kwargs:
                        kwargs["encoding"] = "cp1252"
                return opener(file, mode, *args, **kwargs)

            return call

        monkeypatch.setattr(builtins, "open", locale_open(builtins.open))

    if reader == "runtime":
        result = config_loader.load_config()
        if invalid:
            assert result == {}
            assert config_loader.config_load_error()[0] == path
        else:
            assert result["alerts"]["marker"] == "café"
            assert all(isinstance(key, str) for key in result)
            if case == "mixed":
                config_loader.load_config()
                warnings = [r for r in caplog.records if "non-string" in r.message]
                assert len(warnings) == 1
                assert all(key in warnings[0].message for key in ("7", "True", "None", "2.5"))
    elif reader == "doctor":
        checks, _ = run_doctor()
        check = next(check for check in checks if check.id == "D2")
        assert check.status == ("fail" if invalid else "warn" if case == "mixed" else "ok")
        if case == "mixed":
            assert all(key in check.message for key in ("7", "True", "None", "2.5"))
    elif reader == "rules":
        result = alerts.load_config()
        if invalid:
            assert result["rules"][0]["name"] == "cache_drop"
        else:
            assert result["marker"] == "café"
    elif reader == "channels":
        assert _load_channel_configs() == [{"type": "fallback" if invalid else "email"}]
    elif reader == "migrate":
        assert _cli_core.cmd_config_migrate(argparse.Namespace()) is None
        if invalid:
            assert path.read_bytes() == payload
            assert legacy.read_bytes() == legacy_bytes
            assert not legacy.with_suffix(".json.bak").exists()
            assert "Could not read" in capsys.readouterr().out
        else:
            result = yaml.safe_load(path.read_bytes())
            assert result["alerts"]["marker"] == "café"
            assert result["logging"]["enabled"] is True
            assert legacy.with_suffix(".json.bak").read_bytes() == legacy_bytes
            if case == "mixed":
                assert {key: result[key] for key in (7, True, None, 2.5)} == yaml.safe_load(mixed)
    else:
        if invalid or case == "mixed":
            error = {
                "decode": UnicodeError,
                "syntax": yaml.YAMLError,
                "tag": yaml.YAMLError,
            }.get(case, ValueError)
            with pytest.raises(error):
                _raw_config()
        else:
            result = _raw_config()
            assert result["alerts"]["marker"] == "café"
        assert path.read_bytes() == payload and legacy.read_bytes() == legacy_bytes

    if case in {"top_nan", "nested_nan"} and reader in {"runtime", "migrate", "guard"}:
        metric = result["metric"]
        assert math.isnan(metric if case == "top_nan" else metric["samples"][0])


@pytest.mark.parametrize(
    ("selector", "case"),
    [
        ("override", "malformed"),
        ("override", "mixed"),
        ("override", "valid"),
        ("override", "missing"),
        ("other-home", "denied"),
        ("other-home", "missing"),
        ("other-home", "empty"),
    ],
)
def test_config_doctor_checks_resolved_home(tmp_path, monkeypatch, capsys, selector, case):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / "scoped"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    path = home / "config.yaml"
    if selector == "override":
        selected = tmp_path / "alternate.yaml"
        monkeypatch.setenv("TOKENPAK_CONFIG", str(selected))
    else:
        selected = tmp_path / ".tpk" / "config.yaml"
        selected.parent.mkdir()
        monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    selected.write_bytes(b"alternate: [" if case == "valid" else b"alternate: true\n")

    if case != "missing":
        path.write_bytes(
            {
                "malformed": b"setting: [",
                "mixed": codecs.BOM_UTF8
                + b"setting: true\n7: int\ntrue: bool\nnull: null\n2.5: float\n",
                "valid": b"setting: true\n",
                "denied": b"setting: true\n",
                "empty": b"",
            }[case]
        )
    if case == "denied":

        def deny_home_read(opener):
            def open_config(file, *args, **kwargs):
                if file == path:
                    raise PermissionError(path)
                return opener(file, *args, **kwargs)

            return open_config

        monkeypatch.setattr(builtins, "open", deny_home_read(builtins.open))
        monkeypatch.setattr(Path, "open", deny_home_read(Path.open))

    assert _paths.home() == home
    assert config_loader.config_read_path() == selected
    monkeypatch.setattr(sys, "argv", ["tokenpak", "config", "doctor", "--json"])
    with pytest.raises(SystemExit):
        _cli_core.main()
    report = json.loads(capsys.readouterr().out)
    assert report["home"]["path"] == str(home)
    check = next(check for check in report["checks"] if check["id"] == "D2")
    expected = {
        "malformed": ("fail", f"config.yaml present but unparseable ({path})"),
        "mixed": ("warn", f"Ignoring non-string top-level keys in {path}: 7, True, None, 2.5"),
        "valid": ("ok", f"config.yaml present + parses ({path})"),
        "denied": ("fail", f"config.yaml present but unparseable ({path})"),
        "missing": ("info", "no config.yaml — built-in defaults in effect"),
        "empty": ("ok", f"config.yaml present + parses ({path})"),
    }
    assert (check["status"], check["message"]) == expected[case]


@pytest.mark.parametrize("reader", ["rules", "channels", "failover-doctor", "mixed-doctor"])
def test_resolved_home_readers_keep_existing_path(tmp_path, monkeypatch, capsys, reader):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    path = tmp_path / "config.yaml"
    path.write_bytes(
        b"alerts: {marker: home, channels: [{type: email}]}\n"
        b"failover: {enabled: true, chain: [home]}\n"
        + (b"7: int\ntrue: bool\nnull: null\n2.5: float\n" if reader == "mixed-doctor" else b"")
    )
    selected = tmp_path / "alternate.yaml"
    selected.write_bytes(
        b"alerts: {marker: alternate, channels: [{type: slack}]}\nfailover: {enabled: false}\n"
    )
    monkeypatch.setenv("TOKENPAK_CONFIG", str(selected))
    assert config_loader.config_read_path() == selected

    if reader == "rules":
        assert alerts.load_config()["marker"] == "home"
    elif reader == "channels":
        assert _load_channel_configs() == [{"type": "email"}]
    else:
        run_system_doctor(output_json=True)
        out = capsys.readouterr().out
        report = json.loads(out[out.index("{") :])
        checks = report["checks"]
        rows = checks.values() if isinstance(checks, dict) else checks
        if reader == "mixed-doctor":
            check = next(check for check in rows if check["check"] == "home_config_keys")
            assert check["detail"] == f"{path}: 7, True, None, 2.5"
        else:
            check = next(check for check in rows if check["check"] == "failover_config")
            assert check["message"] == f"Failover config     {path} — 1 provider(s)"


@pytest.mark.parametrize(
    "payload", ["!unsupported scalar", "!unsupported [1]", "!unsupported {a: 1}"]
)
@pytest.mark.parametrize("nested", [False, True])
def test_collision_reader_rejects_unsupported_tags(payload, nested):
    """Regression: the collision-checking reader retains SafeLoader's tag policy."""
    text = f"setting: {payload}" if nested else payload
    with pytest.raises(yaml.constructor.ConstructorError):
        config_loader._read_config_yaml(text, reject_key_collisions=True)


@pytest.mark.parametrize(
    "keys", ["true: first\n1: second", "false: first\n0: second", "1: first\n1.0: second"]
)
@pytest.mark.parametrize("nested", [False, True])
def test_collision_reader_keeps_distinct_key_types(keys, nested):
    """Regression: changing the safe parsing API must not discard colliding keys."""
    text = "section:\n  " + keys.replace("\n", "\n  ") if nested else keys
    with pytest.raises(ValueError, match="distinct YAML key types collide"):
        config_loader._read_config_yaml(text, preserve_keys=True, reject_key_collisions=True)


@pytest.mark.parametrize(
    "text", ["value: 1", "value: [", "value: !unsupported scalar", "true: a\n1: b"]
)
def test_collision_reader_disposes_loader(monkeypatch, text):
    """Regression: the explicit safe loader releases parser state on every exit."""
    disposed = []
    original = yaml.SafeLoader.dispose

    def dispose(loader):
        disposed.append(loader)
        original(loader)

    monkeypatch.setattr(yaml.SafeLoader, "dispose", dispose)
    if text == "value: 1":
        assert config_loader._load_yaml_without_key_collisions(text) == {"value": 1}
    else:
        with pytest.raises((ValueError, yaml.YAMLError)):
            config_loader._load_yaml_without_key_collisions(text)
    assert len(disposed) == 1


@pytest.mark.parametrize("text", ["", "\ufeff", "# comment\n", "null"])
@pytest.mark.parametrize("allow_empty", [False, True])
def test_collision_reader_empty_document_policy(text, allow_empty):
    if allow_empty:
        value, ignored, _ = config_loader._read_config_yaml(
            text, reject_key_collisions=True, allow_empty=True
        )
        assert value == {} and ignored == []
    else:
        with pytest.raises(ValueError, match="config must be a mapping"):
            config_loader._read_config_yaml(text, reject_key_collisions=True, allow_empty=False)


@pytest.mark.parametrize(
    "payload",
    [b"", b"  \r\n\n   \n", b"# only a comment\n", b"null\n", codecs.BOM_UTF8],
    ids=["empty", "whitespace", "comment", "null", "bom"],
)
def test_config_migrate_treats_empty_yaml_as_mapping(tmp_path, monkeypatch, capsys, payload):
    """An empty config.yaml document is an empty mapping that migration fills."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    path = home / "config.yaml"
    path.write_bytes(payload)
    legacy = home / "config.json"
    legacy_bytes = (
        b'{"logging":{"enabled":true,"level":"debug"},'
        b'"request_validation":"strict","plugins":["alpha","beta"]}'
    )
    legacy.write_bytes(legacy_bytes)
    assert config_loader.config_read_path() == path

    monkeypatch.setattr(sys, "argv", ["tokenpak", "config", "migrate"])
    try:
        _cli_core.main()
    except SystemExit as exc:
        assert exc.code in (None, 0)
    out = capsys.readouterr().out

    assert "Could not read" not in out
    assert "Migration complete" in out
    assert yaml.safe_load(path.read_bytes()) == {
        "logging": {"enabled": True, "level": "debug"},
        "validation": {"mode": "strict"},
        "plugins": {"enabled": ["alpha", "beta"]},
    }
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(config_loader, "_load_error", None)
    runtime = config_loader.load_config()
    assert config_loader.config_load_error() is None
    assert runtime["validation"] == {"mode": "strict"}
    assert runtime["plugins"] == {"enabled": ["alpha", "beta"]}
    assert not legacy.exists()
    assert legacy.with_suffix(".json.bak").read_bytes() == legacy_bytes


def _run_config_migrate(tmp_path, monkeypatch, yaml_bytes, json_bytes):
    """Run `tokenpak config migrate` in an isolated home; return its paths and output."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    path = home / "config.yaml"
    path.write_bytes(yaml_bytes)
    legacy = home / "config.json"
    legacy.write_bytes(json_bytes)
    assert config_loader.config_read_path() == path
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "argv", ["tokenpak", "config", "migrate"])
    try:
        _cli_core.main()
    except SystemExit as exc:
        assert exc.code in (None, 0)
    return path, legacy, out.getvalue()


def _assert_no_write(path, legacy, yaml_bytes, json_bytes):
    assert path.read_bytes() == yaml_bytes
    assert legacy.read_bytes() == json_bytes
    assert not legacy.with_suffix(".json.bak").exists()


_SECTION_VALUES = ["null", "[]", "[1]", "text", "5", "5.5", "true", ".nan", "{}"]


@pytest.mark.parametrize("value", _SECTION_VALUES)
@pytest.mark.parametrize(
    ("section", "legacy_json"),
    [
        ("logging", b'{"logging":{"enabled":true}}'),
        ("validation", b'{"request_validation":"strict"}'),
        ("plugins", b'{"plugins":["alpha"]}'),
    ],
)
def test_config_migrate_refuses_non_mapping_yaml_section(
    tmp_path, monkeypatch, section, legacy_json, value
):
    yaml_bytes = f"keep: 1\n{section}: {value}\n".encode()
    path, legacy, out = _run_config_migrate(tmp_path, monkeypatch, yaml_bytes, legacy_json)
    if value == "{}":
        assert "Migration complete" in out
        result = yaml.safe_load(path.read_bytes())
        assert result["keep"] == 1 and isinstance(result[section], dict) and result[section]
        assert legacy.with_suffix(".json.bak").read_bytes() == legacy_json
    else:
        assert f"Could not read {path}: '{section}' must be a mapping" in out
        _assert_no_write(path, legacy, yaml_bytes, legacy_json)


@pytest.mark.parametrize(
    ("value", "merged"),
    [
        ("{}", {"level": "info"}),
        ('{"level": "debug", "file": "x"}', {"level": "debug", "file": "x"}),
        # dict.update accepted these before this check; they still merge.
        ("[]", {"level": "info"}),
        ('[["level", "debug"]]', {"level": "debug"}),
        ('["ab"]', {"level": "info", "a": "b"}),
        ("null", None),
        ('"x"', None),
        ('"ab"', None),
        ("5", None),
        ("5.5", None),
        ("true", None),
        ("[1]", None),
        ('[["a", 1, 2]]', None),
        ('[[["a"], 1]]', None),
    ],
)
def test_config_migrate_refuses_non_mapping_legacy_logging(tmp_path, monkeypatch, value, merged):
    yaml_bytes = b"keep: 1\nlogging: {level: info}\n"
    json_bytes = f'{{"logging":{value}}}'.encode()
    path, legacy, out = _run_config_migrate(tmp_path, monkeypatch, yaml_bytes, json_bytes)
    if merged is not None:
        assert "Migration complete" in out
        assert yaml.safe_load(path.read_bytes()) == {"keep": 1, "logging": merged}
        assert legacy.with_suffix(".json.bak").read_bytes() == json_bytes
    else:
        assert f"Could not read {legacy}: 'logging' must be a JSON object" in out
        _assert_no_write(path, legacy, yaml_bytes, json_bytes)


@pytest.mark.parametrize(
    ("json_bytes", "message"),
    [
        (b'["logging"]', "config.json must be a JSON object"),
        (b'"logging"', "config.json must be a JSON object"),
        (b"5", "config.json must be a JSON object"),
        (b"true", "config.json must be a JSON object"),
        (b"NaN", "config.json must be a JSON object"),
        (b"null", "is empty"),
        (b"[]", "is empty"),
        (b"{}", "is empty"),
        (b"0", "is empty"),
        (b"", "Could not read"),
        (codecs.BOM_UTF8, "Could not read"),
        (codecs.BOM_UTF8 + b'{"request_validation":"strict"}', "Could not read"),
        (b'{"request_validation":"\xff"}', "Could not read"),
        (b"[" * 100_000 + b"]" * 100_000, "Could not read"),
        (b'{"a":' * 100_000 + b"1" + b"}" * 100_000, "Could not read"),
        (b'{"request_validation":' + b"9" * 5000 + b"}", "Could not read"),
        (rb'{"request_validation":"\ud800"}', "'request_validation' holds text"),
        (rb'{"logging":{"level":"\ud800"}}', "'logging.level' holds text"),
        (rb'{"logging":{"\ud800":"debug"}}', "holds text UTF-8 cannot encode"),
        (rb'{"plugins":["ok","\ud800"]}', "'plugins.1' holds text"),
        (rb'{"request_validation":{"nested":["\ud800"]}}', "'request_validation.nested.0'"),
        (rb'{"logging":[["\ud800","debug"]]}', "'logging.0.0' holds text"),
        # A value that is not migrated is not checked.
        (rb'{"plugins":"\ud800","agent":"\ud800"}', "No migratable sections"),
    ],
)
def test_config_migrate_refuses_unusable_legacy_json(tmp_path, monkeypatch, json_bytes, message):
    yaml_bytes = b"keep: 1\n"
    path, legacy, out = _run_config_migrate(tmp_path, monkeypatch, yaml_bytes, json_bytes)
    assert message in out
    _assert_no_write(path, legacy, yaml_bytes, json_bytes)


def test_config_migrate_completes_on_a_legacy_code_page(tmp_path, monkeypatch):
    """A cp1252 locale neither misreads UTF-8 config.json nor stops before the rename."""
    original_read_text = Path.read_text

    def locale_read_text(self, encoding=None, errors=None):
        return original_read_text(self, encoding=encoding or "cp1252", errors=errors)

    monkeypatch.setattr(Path, "read_text", locale_read_text)
    json_bytes = '{"request_validation":"café ✓","plugins":["naïve"]}'.encode()
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    path = home / "config.yaml"
    path.write_bytes(b"")
    legacy = home / "config.json"
    legacy.write_bytes(json_bytes)
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252", errors="strict"))
    monkeypatch.setattr(sys, "argv", ["tokenpak", "config", "migrate"])
    try:
        _cli_core.main()
    except SystemExit as exc:
        assert exc.code in (None, 0)
    sys.stdout.flush()
    assert b"Migration complete" in raw.getvalue()
    assert yaml.safe_load(path.read_bytes().decode("utf-8")) == {
        "validation": {"mode": "café ✓"},
        "plugins": {"enabled": ["naïve"]},
    }
    assert legacy.with_suffix(".json.bak").read_bytes() == json_bytes


@pytest.mark.parametrize(
    ("json_bytes", "yaml_bytes", "section"),
    [
        (b'{"logging":{"a":1}}', b"validation: 5\nplugins: null\n", "logging"),
        (b'{"request_validation":"strict"}', b"logging: 5\nplugins: null\n", "validation"),
        (b'{"plugins":["p"]}', b"logging: 5\nvalidation: [1]\n", "plugins"),
        (b'{"plugins":"x","logging":{"a":1}}', b"plugins: null\nvalidation: 5\n", "logging"),
    ],
)
def test_config_migrate_keeps_sections_it_does_not_merge(
    tmp_path, monkeypatch, json_bytes, yaml_bytes, section
):
    """Only a section that migration merges into must be a mapping."""
    path, legacy, out = _run_config_migrate(tmp_path, monkeypatch, yaml_bytes, json_bytes)
    assert "Migration complete" in out
    result = yaml.safe_load(path.read_bytes())
    before = yaml.safe_load(yaml_bytes)
    assert {key: result[key] for key in before if key != section} == before
    assert isinstance(result[section], dict) and result[section]
    assert legacy.with_suffix(".json.bak").read_bytes() == json_bytes


@pytest.mark.parametrize(
    "json_bytes",
    [
        b'{"logging":{"x":' + b"[" * 500 + b"]" * 500 + b"}}",
        b'{"request_validation":' + b"[" * 500 + b"]" * 500 + b"}",
        b'{"plugins":[' + b"[" * 500 + b"]" * 500 + b"]}",
    ],
    ids=["logging", "request_validation", "plugins"],
)
def test_config_migrate_keeps_config_yaml_when_the_writer_fails(tmp_path, monkeypatch, json_bytes):
    """A value that config.json holds but YAML cannot write leaves config.yaml intact."""
    yaml_bytes = b"keep: 1\n"
    path, legacy, out = _run_config_migrate(tmp_path, monkeypatch, yaml_bytes, json_bytes)
    assert f"Could not write {path}: RecursionError" in out
    _assert_no_write(path, legacy, yaml_bytes, json_bytes)


def _symlinks_supported(tmp_path):
    try:
        (tmp_path / "probe-link").symlink_to(tmp_path / "probe-target")
    except (OSError, NotImplementedError):
        return False
    return True


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("occupant", ["file", "empty-file", "folder", "link", "dangling-link"])
def test_config_migrate_keeps_an_earlier_backup(tmp_path, monkeypatch, occupant, dry_run):
    """An earlier config.json.bak is never replaced, and nothing is written."""
    if occupant.endswith("link") and not _symlinks_supported(tmp_path):
        pytest.skip("symlinks are not available")
    if dry_run:
        monkeypatch.setattr(sys, "argv", ["tokenpak", "config", "migrate", "--dry-run"])
    home = tmp_path / "home"
    home.mkdir()
    backup = home / "config.json.bak"
    earlier = b'{"logging":{"level":"first"}}'
    target = tmp_path / "earlier.json"
    target.write_bytes(earlier)
    if occupant == "file":
        backup.write_bytes(earlier)
    elif occupant == "empty-file":
        backup.write_bytes(b"")
    elif occupant == "folder":
        backup.mkdir()
        (backup / "kept").write_bytes(earlier)
    elif occupant == "link":
        backup.symlink_to(target)
    else:
        backup.symlink_to(tmp_path / "missing.json")
    yaml_bytes = b"keep: 1\nlogging: {level: info}\n"
    json_bytes = b'{"logging":{"level":"second"}}'
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    path = home / "config.yaml"
    path.write_bytes(yaml_bytes)
    legacy = home / "config.json"
    legacy.write_bytes(json_bytes)
    assert config_loader.config_read_path() == path
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    if not dry_run:
        monkeypatch.setattr(sys, "argv", ["tokenpak", "config", "migrate"])
    try:
        _cli_core.main()
    except SystemExit as exc:
        assert exc.code in (None, 0)

    assert f"{backup} already exists from an earlier migration" in out.getvalue()
    assert path.read_bytes() == yaml_bytes
    assert legacy.read_bytes() == json_bytes
    assert target.read_bytes() == earlier
    if occupant == "file":
        assert backup.read_bytes() == earlier
    elif occupant == "empty-file":
        assert backup.read_bytes() == b""
    elif occupant == "folder":
        assert [p.name for p in backup.iterdir()] == ["kept"]
        assert (backup / "kept").read_bytes() == earlier
    else:
        assert backup.is_symlink()

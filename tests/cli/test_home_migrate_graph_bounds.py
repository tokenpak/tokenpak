"""Deterministic checks for YAML graph limits in home migration."""

import argparse
import json
from pathlib import Path

import pytest
import yaml

from tokenpak.cli.commands import doctor, home_migrate
from tokenpak.cli.commands.doctor import run_doctor, run_fleet_doctor
from tokenpak.cli.commands.home_cmd import cmd_home_migrate


def test_shared_mapping_paths_consume_comparison_budget(monkeypatch):
    canonical_leaf = {"value": 1}
    legacy_leaf = {"value": 1, "extra": 2}
    canonical = dict.fromkeys(("base", "left", "right"), canonical_leaf)
    legacy = dict.fromkeys(canonical, legacy_leaf)
    assert home_migrate._compare_settings(canonical, legacy)[0] == [
        "base.extra",
        "left.extra",
        "right.extra",
    ]
    monkeypatch.setattr(home_migrate, "_YAML_GRAPH_WORK", 8, raising=False)
    with pytest.raises(RuntimeError, match="YAML graph exceeds migration limits"):
        home_migrate._compare_settings(canonical, legacy)
    with pytest.raises(RuntimeError, match="YAML graph exceeds migration limits"):
        home_migrate._with_missing(canonical, legacy)


def test_yaml_merge_keys_charge_for_inherited_entries(monkeypatch):
    source = "base: &base {a: 1, b: 2, c: 3, d: 4, e: 5, f: 6, g: 7, h: 8}\n"
    text = source + "settings: {<<: [*base, *base, *base, *base], a: 2}\n"
    assert home_migrate._parse_mapping(text)["settings"]["a"] == 2
    # Composition and scanning fit. Copying the four inherited mappings does not.
    monkeypatch.setattr(home_migrate, "_YAML_GRAPH_WORK", 50)
    with pytest.raises(RuntimeError, match="YAML graph exceeds migration limits"):
        home_migrate._parse_mapping(text)


def test_serialization_charges_for_scalar_output(monkeypatch):
    legacy = {"description": "a" * 512}
    monkeypatch.setattr(home_migrate, "_YAML_GRAPH_WORK", 8)
    with pytest.raises(RuntimeError, match="YAML graph exceeds migration limits"):
        home_migrate._merged_text("", {}, legacy, ["description"])


@pytest.fixture
def configs(tmp_path, monkeypatch):
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.delenv("TOKENPAK_VAULT_CONFIG", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *args, **kwargs: [])
    legacy = tmp_path / ".tokenpak" / "config.yaml"
    canonical = tmp_path / ".tpk" / "config.yaml"
    for path in (legacy, canonical):
        path.parent.mkdir()
    return legacy, canonical


@pytest.mark.parametrize(
    ("legacy_text", "canonical_text", "limit", "value"),
    [
        (
            b"base: &base {value: 1, extra: 2}\nleft: *base\nright: *base\n",
            b"base: &base {value: 1}\nleft: *base\nright: *base\n",
            "_YAML_GRAPH_WORK",
            14,
        ),
        (b"a: {b: {c: {d: 1}}}\n", b"a: {}\n", "_YAML_GRAPH_DEPTH", 3),
    ],
)
def test_graph_limit_keeps_both_configs(
    configs, monkeypatch, capsys, legacy_text, canonical_text, limit, value
):
    legacy, canonical = configs
    inputs = {legacy: legacy_text, canonical: canonical_text}
    for path, content in inputs.items():
        path.write_bytes(content)

    monkeypatch.setattr(home_migrate, limit, value, raising=False)
    run_doctor(output_json=True)
    assert "tokenpak home migrate" in capsys.readouterr().out
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == 1
    report = capsys.readouterr().out
    assert json.loads(report)["outcome"] == "incomplete"
    assert "YAML graph exceeds migration limits" in report

    run_doctor(output_json=True)
    assert "migration incomplete" in capsys.readouterr().out
    for path, content in inputs.items():
        assert path.read_bytes() == content


def test_normal_recursive_alias_can_be_added(configs, capsys):
    legacy, canonical = configs
    original = b"enabled: true\nloop: &loop {self: *loop}\n"
    legacy.write_bytes(original)
    canonical.write_bytes(b"enabled: true\n")
    run_doctor(output_json=True)
    assert "Ignored settings" in capsys.readouterr().out
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "complete"
    loop = home_migrate._load_mapping(canonical)["loop"]
    assert loop["self"] is loop
    assert legacy.read_bytes() == original
    run_doctor(output_json=True)
    checks = {row["check"]: row for row in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["config_file"]["status"] == "pass"


@pytest.mark.parametrize("override", [False, True])
def test_doctor_refuses_active_yaml_without_resetting_it(configs, monkeypatch, capsys, override):
    legacy, canonical = configs
    active = legacy if override else canonical
    if override:
        monkeypatch.setenv("TOKENPAK_CONFIG", str(active))
    original = b"service: {nested: {enabled: true}}\n"
    active.write_bytes(original)
    other = canonical if override else legacy
    other.write_bytes(b"enabled: false\n")
    monkeypatch.setattr(home_migrate, "_YAML_GRAPH_DEPTH", 3)

    ordinary_yaml_loads = []
    original_load = yaml.safe_load

    def track_load(stream):
        ordinary_yaml_loads.append(stream)
        return original_load(stream)

    monkeypatch.setattr(yaml, "safe_load", track_load)
    assert run_doctor(output_json=True, fix=True, claude_code=True) == 2
    checks = {row["check"]: row for row in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["config_file"]["status"] == "fail"
    assert str(active) in checks["config_file"]["message"]
    assert "YAML graph exceeds migration limits" in checks["config_file"]["detail"]
    assert checks["custom_providers"]["status"] == "warn"
    assert checks["failover_config"]["status"] == ("pass" if override else "warn")
    assert checks["spend_guard"]["status"] == "warn"
    assert "migration limits" in checks["spend_guard"]["detail"]
    assert checks["claude_code_config"]["status"] == "warn"
    assert not ordinary_yaml_loads
    assert active.read_bytes() == original
    assert other.read_bytes() == b"enabled: false\n"
    assert not active.with_suffix(".yaml.backup").exists()


def test_doctor_fix_preserves_malformed_external_override(configs, tmp_path, monkeypatch, capsys):
    legacy, canonical = configs
    managed = b"enabled: true\n"
    canonical.write_bytes(managed)
    legacy.write_bytes(managed)
    external = tmp_path / "external" / "settings.yaml"
    external.parent.mkdir()
    malformed = b"section: [1,\r\n"
    external.write_bytes(malformed)
    original_stat = external.stat()
    monkeypatch.setenv("TOKENPAK_CONFIG", str(external))

    assert run_doctor(output_json=True, fix=True) == 2
    checks = {row["check"]: row for row in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["config_file"]["status"] == "fail"
    assert str(external) in checks["config_file"]["message"]
    assert "could not be parsed" in checks["config_file"]["message"]
    assert "Correct the selected configuration file" in checks["config_file"]["detail"]
    assert external.read_bytes() == malformed
    assert external.stat().st_ino == original_stat.st_ino
    assert list(external.parent.iterdir()) == [external]
    for path in (legacy, canonical):
        assert path.read_bytes() == managed
        assert not path.with_suffix(".yaml.backup").exists()


@pytest.mark.parametrize("override", [False, True])
def test_doctor_fix_resets_the_managed_config(configs, monkeypatch, capsys, override):
    legacy, canonical = configs
    malformed = b"section: [1,\n"
    canonical.write_bytes(malformed)
    legacy.write_bytes(b"enabled: true\n")
    if override:
        monkeypatch.setenv("TOKENPAK_CONFIG", str(canonical))

    assert run_doctor(fix=True) == 2
    assert "Backed up invalid config" in capsys.readouterr().out
    assert canonical.with_suffix(".yaml.backup").read_bytes() == malformed
    assert json.loads(canonical.read_bytes())["version"] == "1.0"
    assert legacy.read_bytes() == b"enabled: true\n"


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        (b"section: {true: first, 1: last}\r\n", {True: "last"}),
        (b"section: &section {<<: *section, enabled: true}\r\n", {"enabled": True}),
    ],
)
def test_doctor_fix_preserves_runtime_valid_config(configs, capsys, setting, expected):
    legacy, canonical = configs
    canonical.write_bytes(setting)
    legacy.write_bytes(b"enabled: false\n")
    assert home_migrate._parse_yaml(setting.decode())["section"] == expected

    run_doctor(output_json=True, fix=True)
    checks = {row["check"]: row for row in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["config_file"]["status"] == "pass"
    assert canonical.read_bytes() == setting
    assert legacy.read_bytes() == b"enabled: false\n"
    assert not canonical.with_suffix(".yaml.backup").exists()


@pytest.mark.parametrize("fix", [False, True])
def test_doctor_preserves_locale_encoded_managed_yaml(configs, monkeypatch, capsys, fix):
    _, canonical = configs
    vault = canonical.with_name("vault.yaml")
    original = b"description: Caf\xe9\r\nfailover: {enabled: true, chain: [example]}\r\n"
    vault_original = b"description: Caf\xe9\r\npaths: []\r\n"
    canonical.write_bytes(original)
    vault.write_bytes(vault_original)
    monkeypatch.setattr(doctor.locale, "getpreferredencoding", lambda _: "iso-8859-1")
    rename = Path.rename

    def guard_config_reset(path, target):
        assert path != canonical, "Doctor attempted to reset valid settings"
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", guard_config_reset)
    run_doctor(fix=fix)
    report = capsys.readouterr().out
    assert f"Config file         {canonical} — valid" in report
    assert f"Failover config     {canonical} — 1 provider(s)" in report
    assert "Vault paths        no registered paths" in report
    assert "Backed up invalid config" not in report
    assert not canonical.with_suffix(".yaml.backup").exists()
    assert canonical.read_bytes() == original
    assert vault.read_bytes() == vault_original


def test_fleet_doctor_preserves_runtime_valid_config(configs, monkeypatch, capsys):
    _, canonical = configs
    fleet = canonical.with_name("fleet.yaml")
    original = (
        b"settings: {true: first, 1: last}\r\n"
        b"agents: [&agent {<<: *agent, name: test, host: localhost, user: operator}]\r\n"
    )
    fleet.write_bytes(original)
    inspected = []

    def check_agent(agent, fix):
        inspected.append((agent, fix))
        return {**agent, "success": True, "errors": 0, "warnings": 0, "output": ""}

    monkeypatch.setattr(doctor, "_run_remote_doctor", check_agent)
    assert run_fleet_doctor() == 0
    assert inspected == [({"name": "test", "host": "localhost", "user": "operator"}, False)]
    assert "across 1 agents" in capsys.readouterr().out
    assert fleet.read_bytes() == original


@pytest.mark.parametrize("fix", [False, True])
def test_fleet_doctor_preserves_locale_encoded_config(configs, monkeypatch, fix):
    _, canonical = configs
    fleet = canonical.with_name("fleet.yaml")
    original = b"agents: [{name: caf\xe9, host: localhost, user: operator}]\r\n"
    fleet.write_bytes(original)
    monkeypatch.setattr(doctor.locale, "getpreferredencoding", lambda _: "cp1252")
    inspected = []

    def check_agent(agent, fix):
        inspected.append((agent, fix))
        return {**agent, "success": True, "errors": 0, "warnings": 0, "output": ""}

    monkeypatch.setattr(doctor, "_run_remote_doctor", check_agent)
    assert run_fleet_doctor(fix=fix) == 0
    assert inspected == [({"name": "caf\u00e9", "host": "localhost", "user": "operator"}, fix)]
    assert fleet.read_bytes() == original
    assert not fleet.with_suffix(".yaml.backup").exists()


@pytest.mark.parametrize("fix", [False, True])
def test_fleet_doctor_reports_and_preserves_undecodable_bytes(configs, monkeypatch, capsys, fix):
    _, canonical = configs
    fleet = canonical.with_name("fleet.yaml")
    original = b"agents: [\x81]\r\n"
    fleet.write_bytes(original)
    monkeypatch.setattr(doctor.locale, "getpreferredencoding", lambda _: "cp1252")

    assert run_fleet_doctor(fix=fix) == 2
    report = capsys.readouterr().out
    assert str(fleet) in report
    assert "Cannot decode file as UTF-8 or the locale encoding (cp1252)" in report
    assert fleet.read_bytes() == original
    assert not fleet.with_suffix(".yaml.backup").exists()


@pytest.mark.parametrize("original", [b"agents: [broken,\r\n", b"agents: wrong shape\r\n"])
def test_fleet_doctor_requires_fix_and_backup_before_rewrite(
    configs, monkeypatch, capsys, original
):
    from tokenpak.vault import _atomic

    _, canonical = configs
    fleet = canonical.with_name("fleet.yaml")
    backup = fleet.with_suffix(".yaml.backup")
    fleet.write_bytes(original)

    assert run_fleet_doctor() == 2
    assert "Run with --fix to repair it" in capsys.readouterr().out
    assert fleet.read_bytes() == original
    assert not backup.exists()

    atomic_write = _atomic._atomic_write

    def check_backup(path, content):
        assert fleet.read_bytes() == original
        assert backup.read_bytes() == original
        atomic_write(path, content)

    def check_agent(agent, fix):
        return {**agent, "success": True, "errors": 0, "warnings": 0, "output": ""}

    monkeypatch.setattr(_atomic, "_atomic_write", check_backup)
    monkeypatch.setattr(doctor, "_run_remote_doctor", check_agent)
    assert run_fleet_doctor(fix=True) == 0
    assert "Backed up invalid fleet config" in capsys.readouterr().out
    assert backup.read_bytes() == original
    assert fleet.read_bytes() == yaml.safe_dump(doctor.DEFAULT_FLEET_CONFIG).encode("utf-8")


def test_fleet_doctor_preserves_existing_file_if_backup_fails(configs, capsys):
    _, canonical = configs
    fleet = canonical.with_name("fleet.yaml")
    backup = fleet.with_suffix(".yaml.backup")
    original = b"agents: [broken,\r\n"
    prior_backup = b"# Previous configuration\r\n"
    fleet.write_bytes(original)
    backup.write_bytes(prior_backup)

    assert run_fleet_doctor(fix=True) == 2
    assert "Could not back up fleet config" in capsys.readouterr().out
    assert fleet.read_bytes() == original
    assert backup.read_bytes() == prior_backup


def test_fleet_doctor_creates_missing_config_only_in_fix_mode(configs, monkeypatch, capsys):
    _, canonical = configs
    fleet = canonical.with_name("fleet.yaml")

    assert run_fleet_doctor() == 2
    assert "Run with --fix to create it" in capsys.readouterr().out
    assert not fleet.exists()

    def check_agent(agent, fix):
        return {**agent, "success": True, "errors": 0, "warnings": 0, "output": ""}

    monkeypatch.setattr(doctor, "_run_remote_doctor", check_agent)
    assert run_fleet_doctor(fix=True) == 0
    assert fleet.read_bytes() == yaml.safe_dump(doctor.DEFAULT_FLEET_CONFIG).encode("utf-8")
    assert not fleet.with_suffix(".yaml.backup").exists()


def test_doctor_bounds_auxiliary_yaml_reads(configs, monkeypatch, capsys):
    _, canonical = configs
    canonical.write_bytes(b"enabled: true\n")
    vault = canonical.with_name("vault.yaml")
    fleet = canonical.with_name("fleet.yaml")
    vault.write_bytes(b"paths: [{path: /tmp, schedule: daily}]\n")
    fleet.write_bytes(b"agents: [{name: agent, host: localhost, user: operator}]\n")
    originals = {path: path.read_bytes() for path in (canonical, vault, fleet)}
    monkeypatch.setattr(home_migrate, "_YAML_GRAPH_DEPTH", 3)

    run_doctor(output_json=True)
    checks = {row["check"]: row for row in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["config_file"]["status"] == "pass"
    assert checks["vault_paths_staleness"]["status"] == "warn"
    assert "migration limits" in checks["vault_paths_staleness"]["detail"]
    assert run_fleet_doctor() == 2
    assert "migration limits" in capsys.readouterr().out
    assert run_fleet_doctor(fix=True) == 2
    assert "migration limits" in capsys.readouterr().out
    for path, original in originals.items():
        assert path.read_bytes() == original

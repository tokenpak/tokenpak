"""Deterministic checks for YAML graph limits in home migration."""

import argparse
import json
from pathlib import Path

import pytest

from tokenpak.cli.commands import home_migrate
from tokenpak.cli.commands.doctor import run_doctor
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
    # Composition visits 29 nodes and alias edges. Flattening would copy 32 entries.
    monkeypatch.setattr(home_migrate, "_YAML_GRAPH_WORK", 30)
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

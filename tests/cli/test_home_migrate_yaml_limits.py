# SPDX-License-Identifier: Apache-2.0
"""``config.yaml`` files whose aliases describe far more settings than they hold."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak.cli.commands import home_migrate
from tokenpak.cli.commands.doctor import run_doctor
from tokenpak.cli.commands.home_cmd import cmd_home_migrate
from tokenpak.cli.exit_codes import EXIT_FAILURE

LIMIT = "too many or too deeply nested YAML settings to compare"


def _doubling(leaf: str, levels: int = 40) -> str:
    """Each level names the one below twice: 2**levels paths in a few lines."""
    lines = [f"l0: &l0 {leaf}"]
    lines += [f"l{n}: &l{n} {{a: *l{n - 1}, b: *l{n - 1}}}" for n in range(1, levels)]
    return "\n".join(lines) + "\n"


def _merges(levels: int = 24) -> str:
    """Merge keys copy entries: without a bound, or a new PyYAML, 2**levels of them."""
    lines = ["m0: &m0 {a: 1, b: 2}"]
    lines += [f"m{n}: &m{n} {{<<: [*m{n - 1}, *m{n - 1}]}}" for n in range(1, levels)]
    return "\n".join(lines) + "\n"


def _wide_merges(names: int = 2000) -> str:
    entries = ", ".join(f"k{n}: {n}" for n in range(names))
    return f"base: &b {{{entries}}}\nall: {{<<: [{', '.join(['*b'] * names)}]}}\n"


def _pairs(levels: int = 40) -> str:
    lines = ["l0: &l0 [1]"]
    lines += [f"l{n}: &l{n} !!pairs [a: *l{n - 1}, b: *l{n - 1}]" for n in range(1, levels)]
    return "\n".join(lines) + "\n"


def _long_text() -> str:
    return f"text: &t {'x' * 100_000}\nsection: [{', '.join(['*t'] * 1000)}]\n"


def _deep(leaf: str, levels: int = 5000) -> str:
    return "deep: " + "{a: " * levels + leaf + "}" * levels + "\n"


FILES = {
    "mappings": (_doubling("{x: 1}"), _doubling("{x: 1, y: 2}")),
    "merge-keys": ("m0: 1\n", _merges() + _wide_merges()),
    "long-text": ("a: 1\n", _long_text()),
    "depth": ("deep: {}\n", _deep("1")),
}


def _apply_in_child(root: Path) -> subprocess.CompletedProcess[str]:
    """The base works without end; the time limit stops and reaps the process."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    code = (
        "import argparse; from tokenpak.cli.commands import home_migrate as m; "
        "m.busy_reasons = lambda *a, **k: []; "
        "raise SystemExit(m.run(argparse.Namespace(apply=True, as_json=True)))"
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        env={**env, "HOME": str(root), "USERPROFILE": str(root)},
        capture_output=True,
        text=True,
        timeout=20,
    )


@pytest.mark.parametrize("swapped", [False, True])
@pytest.mark.parametrize("kind", FILES)
def test_comparison_ends_and_keeps_both_files(tmp_path, kind, swapped):
    legacy, canonical = tmp_path / ".tokenpak", tmp_path / ".tpk"
    texts = FILES[kind][:: -1 if swapped else 1]
    for home, text in zip((canonical, legacy), texts):
        home.mkdir()
        (home / "config.yaml").write_text(text)
    (legacy / "alert_state.json").write_text("{}")
    proc = _apply_in_child(tmp_path)
    assert proc.returncode == EXIT_FAILURE, proc.stderr[-500:]
    report = json.loads(proc.stdout)
    [conflict] = report["unresolved"]
    assert conflict["path"] == "config.yaml" and LIMIT in conflict["detail"]
    assert conflict["legacy_copy"] == "config.yaml.legacy"
    assert (canonical / "config.yaml").read_text() == texts[0]
    assert (canonical / "config.yaml.legacy").read_text() == texts[1]
    assert (legacy / "config.yaml").read_text() == texts[1]
    assert (canonical / "alert_state.json").exists()


def test_shared_lists_are_compared_once_and_merge(tmp_path):
    legacy, canonical = tmp_path / ".tokenpak", tmp_path / ".tpk"
    for home, extra in ((canonical, "z: 1\n"), (legacy, "y: 2\n")):
        home.mkdir()
        (home / "config.yaml").write_text(_pairs() + extra)
    proc = _apply_in_child(tmp_path)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert (canonical / "config.yaml").read_text() == _pairs() + "z: 1\ny: 2\n"


@pytest.fixture
def configs(tmp_path, monkeypatch):
    for name in ("TOKENPAK_HOME", "TOKENPAK_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(home_migrate, "busy_reasons", lambda *a, **k: [])
    legacy, canonical = (tmp_path / name / "config.yaml" for name in (".tokenpak", ".tpk"))
    legacy.parent.mkdir()
    canonical.parent.mkdir()
    return legacy, canonical


def test_doctor_says_that_it_did_not_compare(configs, capsys):
    legacy, canonical = configs
    canonical.write_text("deep: " + "{a: " * 100 + "1" + "}" * 100 + "\n")
    legacy.write_text("b: 2\n")
    run_doctor(output_json=True)
    checks = json.loads(capsys.readouterr().out)["checks"]
    [check] = [c for c in checks if LIMIT in c["message"]]
    assert check["check"] == "home_config" and check["status"] == "warn"
    assert all(str(path.parent) in check["detail"] for path in (legacy, canonical))


def _chain(name: str, leaf: str = "0", levels: int = 1500) -> str:
    """A flat text whose last list is nested 1,500 deep through aliases."""
    lines = [f"{name}0: &{name}0 [{leaf}]"]
    lines += [f"{name}{n}: &{name}{n} [*{name}{n - 1}]" for n in range(1, levels)]
    return "\n".join(lines) + f"\nshared: *{name}{levels - 1}\n"


@pytest.mark.parametrize("apply", [False, True])
def test_lists_nested_through_aliases_do_not_exhaust_the_stack(configs, capsys, apply):
    legacy, canonical = configs
    legacy.write_text(_chain("b"))
    canonical.write_text(_chain("a"))
    before = canonical.read_text()
    code = cmd_home_migrate(argparse.Namespace(apply=apply, as_json=True))
    report = json.loads(capsys.readouterr().out)
    [item] = [i for i in report["items"] if i["path"] == "config.yaml"]
    if item["action"] == "MERGE":  # Every setting arrived.
        assert code == 0 and not report["unresolved"]
    else:
        assert code == (EXIT_FAILURE if apply else 0) and LIMIT in item["detail"]
        assert canonical.read_text() == before
    run_doctor(output_json=True)
    json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(("leaf", "same"), [("0", True), ("1", False), ("false", False)])
def test_same_compares_deep_lists_without_recursion(leaf, same):
    parsed = [home_migrate._parse_mapping(_chain("a", x))["shared"] for x in ("0", leaf)]
    assert home_migrate._same(*parsed) is same


def test_recursion_error_never_leaves_the_comparison(configs, monkeypatch, capsys):
    legacy, canonical = configs
    legacy.write_text("a: 1\nb: 2\n")
    canonical.write_text("a: 1\n")

    def exhausted(*args, **kwargs):
        raise RecursionError

    monkeypatch.setattr(home_migrate, "_compare_settings", exhausted)
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == EXIT_FAILURE
    [conflict] = json.loads(capsys.readouterr().out)["unresolved"]
    assert LIMIT in conflict["detail"] and canonical.read_text() == "a: 1\n"
    run_doctor(output_json=True)
    checks = json.loads(capsys.readouterr().out)["checks"]
    assert any(LIMIT in c["message"] and c["check"] == "home_config" for c in checks)


def test_a_large_ordinary_file_still_merges(configs):
    legacy, canonical = configs
    sections = "".join(
        f"s{n}:\n" + "".join(f"  k{k}: value {k}\n" for k in range(100)) for n in range(100)
    )
    canonical.write_text(sections)
    legacy.write_text(sections + "extra: {deep: {er: [1, 2]}}\n")
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == 0
    assert canonical.read_text().startswith(sections)
    assert home_migrate._load_mapping(canonical)["extra"] == {"deep": {"er": [1, 2]}}


def test_recursive_alias_still_merges(configs):
    legacy, canonical = configs
    legacy.write_text("on: true\nloop: &loop {self: *loop}\n")
    canonical.write_text("on: true\n")
    assert cmd_home_migrate(argparse.Namespace(apply=True, as_json=True)) == 0
    loop = home_migrate._load_mapping(canonical)["loop"]
    assert loop["self"] is loop

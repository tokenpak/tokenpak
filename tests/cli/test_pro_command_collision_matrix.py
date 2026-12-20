# SPDX-License-Identifier: Apache-2.0
"""Which commands an installed plugin gets, with real packages on the search path."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak import _cli_core
from tokenpak.cli.commands.help import print_full_help

#: The commands of TokenPak Pro 0.7.2, in three groups.
WORKS_WITHOUT_PRO = (
    "budget dashboard debug diff fingerprint last optimize prune route run savings serve "
    "template trigger vault"
).split()
ONLY_IN_PRO = (
    "compression daemon handoff maintenance metrics multipak policy pro retain sla workflow"
).split()
REPLACED = ["compliance"]


@pytest.fixture
def install(tmp_path, monkeypatch):
    """Install a package that has *commands*. Each prints its package and its words."""
    monkeypatch.setattr(_cli_core, "_plugin_commands_cache", None)

    def add(commands, name="tokenpak-paid", module="tokenpak_paid", place=None):
        site = tmp_path / (place or name)
        info = site / f"{name.replace('-', '_')}-9.9.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 9.9\n")
        lines = [f"{command} = {module}.cli:run" for command in commands]
        (info / "entry_points.txt").write_text("\n".join(["[tokenpak.commands]", *lines, ""]))
        (site / module).mkdir()
        (site / module / "__init__.py").touch()
        (site / module / "cli.py").write_text(
            f"def run(argv):\n    print({name!r}, *argv)\n    return 7\n"
        )
        monkeypatch.syspath_prepend(str(site))
        for loaded in [m for m in sys.modules if m.split(".")[0] == module]:
            monkeypatch.delitem(sys.modules, loaded)
        return site

    return add


def run(monkeypatch, *words) -> int:
    monkeypatch.setattr(sys, "argv", ["tokenpak", *words])
    monkeypatch.setattr(_cli_core, "_plugin_commands_cache", None)
    with pytest.raises(SystemExit) as end:
        _cli_core.main()
    return end.value.code or 0


def test_pro_gets_its_own_commands_and_only_one_that_is_built_in(install):
    install([*WORKS_WITHOUT_PRO, *ONLY_IN_PRO, *REPLACED, "reroute"])
    found = _cli_core._discover_plugin_commands()
    assert sorted(found) == sorted([*ONLY_IN_PRO, *REPLACED])
    assert {*WORKS_WITHOUT_PRO, *REPLACED, "reroute"} <= _cli_core._core_command_names()


@pytest.mark.parametrize("command", [*WORKS_WITHOUT_PRO, "reroute"])
def test_a_command_that_works_here_stays(install, monkeypatch, capsys, command):
    install([command])
    assert run(monkeypatch, command, "--help") == 0
    assert "usage:" in capsys.readouterr().out.lower()


def test_pro_gets_the_compliance_command(install, monkeypatch, capsys):
    install(REPLACED)
    assert run(monkeypatch, "compliance", "report", "soc2", "--help") == 7
    assert capsys.readouterr().out == "tokenpak-paid report soc2 --help\n"


def test_an_option_before_the_command_does_not_say_that_pro_is_missing(
    install, monkeypatch, capsys
):
    """TokenPak gives the words after the command to Pro only if it comes first."""
    install(REPLACED)
    assert run(monkeypatch, "--db", "x.db", "compliance") == 2
    out, error = capsys.readouterr()
    assert "does not have it" not in out
    assert "Write it directly after `tokenpak`: tokenpak compliance" in error


def test_a_new_process_gives_it_to_pro_too(install, tmp_path):
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    site = install(REPLACED)
    env["PYTHONPATH"] = os.pathsep.join([str(site), env["PYTHONPATH"]])
    done = subprocess.run(
        [sys.executable, "-m", "tokenpak", "compliance", "report", "gdpr"],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        cwd=tmp_path,
    )
    assert (done.returncode, done.stdout) == (7, "tokenpak-paid report gdpr\n"), done.stderr


@pytest.mark.parametrize("switch", ["0", "false", " OFF "])
def test_without_plugins_the_built_in_text_is_back(install, monkeypatch, capsys, switch):
    install([*REPLACED, "daemon"])
    monkeypatch.setenv("TOKENPAK_ENABLE_PLUGINS", switch)
    assert _cli_core._discover_plugin_commands() == {}
    monkeypatch.setattr(sys, "argv", ["tokenpak", "compliance"])
    _cli_core.main()
    out = capsys.readouterr().out
    assert "TokenPak Pro" in out and "TOKENPAK_ENABLE_PLUGINS=0" in out


@pytest.mark.parametrize(
    ("name", "module"),
    [
        ("other-plugin", "other_plugin"),
        ("other-plugin", "tokenpak_paid"),
        ("tokenpak-paid", "other_plugin"),
        ("tokenpak-paid-extra", "tokenpak_paid"),
    ],
)
def test_no_other_package_gets_the_compliance_command(install, capsys, monkeypatch, name, module):
    install(["compliance", "mine"], name, module)
    assert list(_cli_core._discover_plugin_commands()) == ["mine"]
    monkeypatch.setattr(sys, "argv", ["tokenpak", "compliance"])
    _cli_core.main()
    assert "TokenPak Pro" in capsys.readouterr().out


@pytest.mark.parametrize("pro_first", [True, False])
def test_pro_gets_it_also_beside_another_package(install, monkeypatch, capsys, pro_first):
    packages = [{"name": "tokenpak-paid"}, {"name": "other-plugin", "module": "other_plugin"}]
    for package in packages[:: 1 if pro_first else -1]:
        install(["compliance"], **package)
    assert run(monkeypatch, "compliance") == 7
    assert capsys.readouterr().out == "tokenpak-paid\n"


@pytest.mark.parametrize("name", ["tokenpak_paid", "Tokenpak.Paid", "TOKENPAK-PAID"])
def test_each_spelling_of_the_package_name_counts(install, name):
    install(REPLACED, name)
    assert list(_cli_core._discover_plugin_commands()) == REPLACED


def test_a_package_with_damaged_metadata_does_not_take_the_others_away(install):
    site = install(["compliance", "mine"])
    install(["theirs"], "other-plugin", "other_plugin")
    (metadata,) = Path(site).glob("*/METADATA")
    metadata.write_text("Version: 9.9\n")
    assert "theirs" in _cli_core._discover_plugin_commands()


def test_the_help_shows_the_command_in_one_place(install, capsys):
    print_full_help()
    before = capsys.readouterr().out
    assert before.count("\n    compliance ") == 1 and "Pro / plugins" not in before
    install([*REPLACED, "daemon", "fleet", "savings"])
    print_full_help()
    top, plugins = capsys.readouterr().out.split("  Pro / plugins:\n")
    assert "\n    compliance " not in top
    names = [line.split()[0] for line in plugins.splitlines() if line.startswith("    ")]
    assert names == ["compliance", "daemon"]


def test_the_audit_command_promises_nothing(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["tokenpak", "audit"])
    _cli_core.main()
    out = capsys.readouterr().out
    assert "Not implemented" in out and "Pro" not in out
    print_full_help()
    out = capsys.readouterr().out
    assert "Governance surface" not in out

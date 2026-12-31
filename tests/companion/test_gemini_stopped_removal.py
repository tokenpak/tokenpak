# SPDX-License-Identifier: Apache-2.0
"""A removal that was ended in the middle of a change: the next one leaves nothing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak.companion.gemini import _atomic_io, uninstall
from tokenpak.companion.gemini._atomic_io import OwnershipRecord
from tokenpak.companion.gemini.clients import resolve_paths
from tokenpak.companion.gemini.gemini_md import install_gemini_md
from tokenpak.companion.gemini.hooks import install_hooks
from tokenpak.companion.gemini.mcp_config import register_mcp
from tokenpak.core import atomic_config_io

SETTINGS = {"theme": "dark", "mcpServers": {"mine": {"command": "x"}}, "list": [1, 2]}
# TokenPak adds its entries inside values that the user has.
MINE = {"matcher": "*", "hooks": [{"name": "mine", "type": "command", "command": "x"}]}
SHARED = {
    "hooks": {"BeforeAgent": [MINE], "SessionStart": []},
    "mcpServers": {},
    "none": [{}, [], "", None, False, 0, 0.0],
}
RULES = "# Rules\n\nUse tabs.\n"

# The process ends before the change with the number STOP, without any cleanup.
STOPPED = """
import os, sys
stop, count, root = int(sys.argv[1]), 0, os.path.realpath(sys.argv[2])
def change(event, args):
    global count
    if event in ("os.rename", "os.remove"):
        path = os.path.realpath(os.fsdecode(args[0]))
        if path.startswith(root):
            count += 1
            if count == stop:
                os._exit(137)
from tokenpak.companion.gemini import uninstall
sys.addaudithook(change)
code = uninstall.run(client="all")
print("changes", count)
raise SystemExit(code)
"""


class Home:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root / "home"
        self.root.mkdir()
        for name in [n for n in os.environ if n.startswith(("TOKENPAK_", "GEMINI_"))]:
            monkeypatch.delenv(name)
        for name, value in {
            "HOME": self.root,
            "USERPROFILE": self.root,
            "PATH": "",
            "TOKENPAK_HOME": root / "tpk",
            "TOKENPAK_COMPANION_JOURNAL_DIR": root / "journal",
        }.items():
            monkeypatch.setenv(name, str(value))
        # Each stop leaves a new copy. Do not wait until it is at rest.
        monkeypatch.setattr("tokenpak.core._parts._REST_SECONDS", 0.0, raising=False)
        paths = resolve_paths()
        self.settings, self.rules = paths.gemini_settings, paths.gemini_md
        self.agy = (paths.antigravity_mcp_config, paths.antigravity_hooks_config)

    def install(self, settings: dict = SETTINGS, rules: str = RULES) -> None:
        for file in (self.settings, self.agy[0]):
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(json.dumps(settings), encoding="utf-8")
        self.rules.write_text(rules, encoding="utf-8")
        for client in ("gemini", "antigravity"):
            register_mcp(client)
            install_hooks(client)
        install_gemini_md()

    def names(self) -> list[str]:
        """All files but the locks."""
        found = (p for p in self.root.rglob("*") if p.is_file() and p.suffix != ".lock")
        return sorted(p.relative_to(self.root).as_posix() for p in found)

    def stopped(self, number: int) -> str:
        root = Path(uninstall.__file__).parents[3]
        env = {**os.environ, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"}
        args = [sys.executable, "-c", STOPPED, str(number), str(self.root)]
        run = subprocess.run(args, env=env, capture_output=True, text=True, encoding="utf-8")
        assert run.returncode == (137 if number else 0), run.stderr
        return run.stdout


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Home:
    return Home(tmp_path, monkeypatch)


@pytest.mark.timeout(180)  # One process for each stop.
@pytest.mark.parametrize(
    ("settings", "rules"),
    [(SETTINGS, RULES), (SHARED, RULES.rstrip())],
    ids=["separate", "shared"],
)
def test_the_next_removal_leaves_nothing_after_each_stop(
    home: Home, settings: dict, rules: str
) -> None:
    home.install(settings, rules)
    changes = int(home.stopped(0).split()[-1])
    clean = home.names()
    assert changes > 5 and not any(".tpk-companion" in name for name in clean)
    for number in range(1, changes + 1):
        home.install(settings, rules)
        home.stopped(number)
        # The top-level uninstall asks this first.
        assert uninstall.is_installed() or home.names() == clean, f"stop {number}"
        assert uninstall.run(client="all") == 0
        assert home.names() == clean, f"stop {number}"
        assert json.loads(home.settings.read_text(encoding="utf-8")) == settings
        assert home.rules.read_text(encoding="utf-8") == rules
        assert not uninstall.is_installed()


@pytest.mark.timeout(180)  # One process for each stop.
def test_nothing_is_left_after_a_stop_when_the_files_are_links(home: Home) -> None:
    """A user can keep the settings in another folder, under any name."""
    links = (home.settings, home.agy[0], home.rules)
    folder = home.root / "dotfiles"
    folder.mkdir()
    for file in links:
        file.parent.mkdir(parents=True, exist_ok=True)
        try:
            file.symlink_to(folder / f"my-{file.stem}")
        except OSError:
            pytest.skip("this user may not make links")
    home.install()
    changes = int(home.stopped(0).split()[-1])
    clean = home.names()
    for number in range(1, changes + 1):
        home.install()
        home.stopped(number)
        assert uninstall.run(client="all") == 0
        assert home.names() == clean, f"stop {number}"
        assert all(file.is_symlink() for file in links)
        assert json.loads(home.settings.read_text(encoding="utf-8")) == SETTINGS
        assert home.rules.read_text(encoding="utf-8") == RULES


def test_a_link_to_a_name_without_an_extension(home: Home, monkeypatch) -> None:
    """The same for one copy without a real link, which not each user may make."""
    real = home.settings.with_name("mine")

    def resolve(path: Path, **_: object) -> Path:
        return real if path == home.settings else path

    monkeypatch.setattr(atomic_config_io, "resolve_write_target", resolve)
    monkeypatch.setattr(_atomic_io, "_core_resolve_write_target", resolve)
    real.parent.mkdir(parents=True)
    home.settings.write_text("{}", encoding="utf-8")
    real.write_text(json.dumps(SETTINGS), encoding="utf-8")
    register_mcp("gemini")
    install_hooks("gemini")
    copy = real.with_name(".mine.tpk-2147483646-abcd1234.tmp")
    copy.write_text("{}", encoding="utf-8")
    assert uninstall.run(client="gemini") == 0
    assert not copy.exists()
    assert json.loads(real.read_text(encoding="utf-8")) == SETTINGS


def _serialized(data: dict) -> str:
    return atomic_config_io._serialize_json_object(Path("x"), data)


def _stays(home: Home, capsys, text: str) -> None:
    copy = home.settings.with_name(".settings.json.abcd1234")
    copy.write_bytes(text.encode())
    assert uninstall.run(client="all") == 0
    assert copy.read_bytes() == text.encode()
    assert f"left {copy}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "text",
    [
        _serialized(SETTINGS),
        _serialized({**SETTINGS, "only": "here"}),
        _serialized({**SETTINGS, "theme": "light"}),
        _serialized({**SETTINGS, "list": [2, 1]}),
        _serialized({"theme": {"dark": True}}),
        _serialized({"theme": "dark"}),
        _serialized(dict(reversed(SETTINGS.items()))),
        json.dumps(SETTINGS),
        "{}\n",
        "",
        "{cut",
    ],
    ids=[
        "result of the removal",
        "more",
        "other value",
        "other order",
        "other type",
        "older",
        "other order of keys",
        "other layout",
        "nothing",
        "empty",
        "cut",
    ],
)
def test_a_copy_that_can_be_of_another_program_stays(home: Home, capsys, text: str) -> None:
    """Its name is general, and no text says who wrote it."""
    home.install()
    _stays(home, capsys, text)


@pytest.mark.parametrize("ending", ["20261230", "original", "backup01"])
@pytest.mark.parametrize("which", ["settings", "servers", "hooks", "rules"])
def test_a_copy_of_the_file_as_it_is_stays(home: Home, capsys, which: str, ending: str) -> None:
    home.install()
    files = [home.settings, *home.agy, home.rules]
    file = files[["settings", "servers", "hooks", "rules"].index(which)]
    copy = file.with_name(f".{file.name}.{ending}")
    copy.write_bytes(file.read_bytes())
    before = copy.read_bytes()
    assert b"tokenpak" in before
    for _ in range(2):  # The second removal finds nothing else.
        assert uninstall.run(client="all") == 0
        assert copy.read_bytes() == before
        assert f"left {copy}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "name", [".settings.json.bak", ".settings.json.ABCD1234", "settings.json.abcd1234"]
)
def test_a_file_with_another_name_is_not_ours(home: Home, capsys, name: str) -> None:
    home.install()
    other = home.settings.with_name(name)
    other.write_text(_serialized(SETTINGS), encoding="utf-8")
    assert uninstall.run(client="all") == 0
    assert other.exists() and name not in capsys.readouterr().out


def test_a_record_stays_while_its_file_names_tokenpak(home: Home, capsys) -> None:
    home.install()
    data = json.loads(home.settings.read_text(encoding="utf-8"))
    data["mcpServers"]["tokenpak-companion"]["command"] = "mine"
    home.settings.write_text(json.dumps(data), encoding="utf-8")
    record = OwnershipRecord(home.settings).path
    assert uninstall.run(client="all") == 0
    assert record.exists() and f"left {record}" in capsys.readouterr().out
    # The user removes the entry by hand. Then nothing needs the record.
    home.settings.write_text(json.dumps(SETTINGS), encoding="utf-8")
    assert uninstall.is_installed()
    assert uninstall.run(client="all") == 0
    assert not record.exists() and not uninstall.is_installed()


def test_an_older_copy_of_the_record_stays(home: Home, capsys) -> None:
    home.install()
    record = OwnershipRecord(home.settings).path
    copy = record.with_name(f".{record.name}.abcd1234")
    copy.write_text("{}", encoding="utf-8")
    for installed in (True, False):  # A copy that always stays does not count as installed.
        assert uninstall.is_installed() is installed
        assert uninstall.run(client="all") == 0
        assert copy.exists() and not record.exists()
        assert f"left {copy}" in capsys.readouterr().out
        assert [line.startswith(f"left {copy}: ") for line in uninstall.copies()] == [True]


@pytest.mark.parametrize("client", [None, "gemini"])
def test_a_copy_beside_the_file_of_an_absent_client_is_named(home: Home, capsys, client) -> None:
    home.settings.parent.mkdir(parents=True)
    home.settings.write_text("{}", encoding="utf-8")
    home.agy[0].parent.mkdir(parents=True, exist_ok=True)
    copies = [
        file.with_name(f".{file.name}.abcd1234")
        for file in (home.agy[0], home.rules, home.settings)
    ]
    for copy in copies:
        copy.write_text("tokenpak", encoding="utf-8")
    assert not uninstall.is_installed()
    assert uninstall.run(client=client) == 0
    output = capsys.readouterr().out
    # The user asked for one client, so the files of the other one are not looked at.
    assert [f"left {copy}" in output for copy in copies] == [client is None, True, True]
    assert all(copy.exists() for copy in copies)


def test_the_rules_that_a_client_still_uses_can_have_a_copy(home: Home, capsys) -> None:
    home.install()
    copy = home.rules.with_name(".GEMINI.md.abcd1234")
    copy.write_text("mine", encoding="utf-8")
    assert uninstall.run(client="gemini") == 0
    output = capsys.readouterr().out
    assert "retained (still used by" in output and f"left {copy}" in output


def test_a_home_without_tokenpak_gets_no_file(home: Home) -> None:
    home.settings.parent.mkdir(parents=True)
    home.settings.with_name(".settings.json.abcd1234").write_text("{}", encoding="utf-8")
    before = sorted(home.root.rglob("*"))
    assert not uninstall.is_installed()
    assert sorted(home.root.rglob("*")) == before

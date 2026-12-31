# SPDX-License-Identifier: Apache-2.0
"""A problem with the guidance file of Codex stops only the removal of Codex."""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import subprocess
import sys
from functools import partial
from pathlib import Path

import pytest

from tokenpak.cli.commands import uninstall
from tokenpak.companion.codex import agents_md, hooks, skills_installer
from tokenpak.companion.codex import uninstall as codex_uninstall
from tokenpak.core.harness import (
    EditPlanRequest,
    HarnessError,
    apply_edit_plan,
    list_applied_harness_adapters,
    list_preserved_harness_entries,
    revert_adapter_state,
)
from tokenpak.core.managed_sections import CODEX_GUIDANCE
from tokenpak.core.runtime import _storage_safety
from tokenpak.harnesses.codex import CodexHarnessAdapter

PROXY = "http://127.0.0.1:59999"
RULES = "# My rules\r\n\r\nKeep tests short.\r\n"
MINE = "\r\nmy new rule\r\n"
MARKS = "tokenpak-companion:"
REAL_CODEX_STEP = uninstall._teardown_codex


class Home:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch, codex: str) -> None:
        self.calls: list[str] = []
        self.tpk = root / "tpk"
        self.agents = root / codex / "AGENTS.md"
        self.settings = root / ".claude" / "settings.json"
        for folder in (self.tpk, self.agents.parent, self.settings.parent):
            folder.mkdir(parents=True, exist_ok=True)
        self.agents.write_bytes(RULES.encode())
        env = {"HOME": root, "USERPROFILE": root, "CODEX_HOME": self.agents.parent}
        for name, value in {**env, "TOKENPAK_HOME": self.tpk}.items():
            monkeypatch.setenv(name, str(value))
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        self.settings.write_text(
            json.dumps({"theme": "dark", "env": {"ANTHROPIC_BASE_URL": PROXY}}), encoding="utf-8"
        )

        def step(name: str):
            return lambda *_: (self.calls.append(name), ("done", name))[1]

        monkeypatch.setattr(uninstall, "_unroute_settings", step("claude"))
        monkeypatch.setattr(uninstall, "_teardown_codex", step("codex"))
        monkeypatch.setattr(uninstall, "_stop_proxy", step("proxy"))
        monkeypatch.setattr(uninstall, "_routing_status", lambda **_: ("active", ""))
        monkeypatch.setattr(uninstall, "_find_local_routes", lambda: [])
        monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", ""))
        monkeypatch.setattr(uninstall._installation, "removal_command", lambda: None)
        self.default_on()

    @property
    def records(self) -> Path:
        return self.tpk / "companion" / "harnesses"

    @property
    def text(self) -> str:
        return self.agents.read_bytes().decode()

    def default_on(self) -> None:
        apply_edit_plan(CodexHarnessAdapter().plan(EditPlanRequest(PROXY)))
        assert MARKS in self.text

    def edit(self, old: str, new: str) -> None:
        assert old in self.text
        self.agents.write_bytes(self.text.replace(old, new, 1).encode())

    def remove(self, *, hard: bool = False, output_json: bool = True, **options: bool) -> int:
        self.calls.clear()
        gemini = uninstall.Companion(
            "Gemini", lambda: True, lambda: self.calls.append("gemini") or 0
        )
        return uninstall.run_uninstall(
            soft=not hard,
            hard=hard,
            yes=hard,
            output_json=output_json,
            teardowns=[gemini],
            **options,
        )


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Home:
    return Home(tmp_path, monkeypatch, ".codex")


@pytest.fixture
def inner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Home:
    """The Codex home of a workspace, which is in a folder that ``--hard`` deletes."""
    home = Home(tmp_path, monkeypatch, "tpk/companion/codex/workspaces/a1")
    (home.tpk / "config.yaml").write_text("{}", encoding="utf-8")
    return home


ALL = ["claude", "codex", "gemini", "proxy"]


def test_a_new_line_of_the_user_stays_and_the_removal_completes(home: Home) -> None:
    home.agents.write_bytes(home.agents.read_bytes() + MINE.encode())
    assert home.remove() == 0
    assert home.calls == ALL
    # The blank line before the section stays, because it can be a line of the user.
    assert home.text == RULES + "\r\n" + MINE
    assert not (home.records / "preserved.json").exists()
    assert home.remove() == 0


@pytest.mark.parametrize("place", ["before", "in the middle", "without a line end"])
def test_only_the_marked_lines_go(home: Home, place: str) -> None:
    section = home.text.removeprefix(RULES)
    text = {
        "before": MINE + RULES + section,
        "in the middle": RULES + section + "a\r\n" + MINE + "\t \x0c b\r\n",
        "without a line end": RULES + section + "caf\u00e9 \u2028 end",
    }[place]
    home.agents.write_bytes(text.encode())
    assert home.remove() == 0
    own = section[section.index("<!--") :]
    expected = text.replace(section if place == "before" else own, "")
    assert home.text == expected


def test_a_changed_section_stops_only_codex_until_the_user_removes_it(home: Home) -> None:
    home.edit("when durable", "never when durable")
    before = home.agents.read_bytes()
    for _ in range(2):
        assert home.remove() == 1
        assert home.calls == ["claude", "gemini"], "the other clients must go, the proxy must stay"
        assert home.agents.read_bytes() == before
    assert (home.records / "preserved.json").exists()

    home.agents.write_bytes((RULES + MINE).encode())  # What the message asks for.
    assert home.remove(dry_run=True) == 0
    assert (home.records / "preserved.json").exists(), "a dry run changes nothing"
    assert home.remove() == 0
    assert home.calls == ALL
    assert home.text == RULES + MINE
    assert not (home.records / "preserved.json").exists()


@pytest.mark.parametrize("action", ["section", "file"])
def test_a_user_who_removes_it_first_needs_one_run(home: Home, action: str) -> None:
    if action == "file":
        home.agents.unlink()
    else:
        home.agents.write_bytes((RULES + MINE).encode())
    assert home.remove() == 0
    assert home.calls == ALL
    assert not (home.records / "preserved.json").exists()


@pytest.mark.parametrize("rest", ["begin", "end", "heading"])
def test_a_rest_of_the_section_is_not_solved(home: Home, rest: str) -> None:
    home.edit("when durable", "never when durable")
    assert home.remove() == 1
    lines = [line for line in home.text.splitlines() if rest in line or "## TokenPak" in line]
    keep = [line for line in lines if (rest == "heading") == line.startswith("## TokenPak")]
    home.agents.write_bytes((RULES + keep[0] + "\r\n").encode())
    assert home.remove() == 1
    assert home.calls == ["claude", "gemini"]
    assert list_preserved_harness_entries() == (("codex", str(home.agents)),)


SENTENCE = CODEX_GUIDANCE.split("\n")[1]
MOVED = {
    "without marks and heading": lambda section: SENTENCE,
    "with other line breaks": lambda section: "## Tools\r\n- " + SENTENCE.replace(" ", "\r\n  "),
    "the first words": lambda section: "Use TokenPak companion MCP tools when you need them.",
    "the last words": lambda section: SENTENCE.partition("(")[2],
    "beside the section": lambda section: f"{SENTENCE}\r\n{section}",
}


@pytest.mark.parametrize("how", MOVED)
def test_a_sentence_that_the_user_moved_is_named_and_the_record_stays(
    home: Home, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    section = home.text.replace(RULES, "")
    home.agents.write_bytes((MINE + MOVED[how](section) + "\r\n" + RULES).encode())
    expected = home.text.replace(section, "")
    capsys.readouterr()
    for run in ("first", "second"):
        assert home.remove() == 1, run
        assert home.text.split() == expected.split(), run
        said = json.loads(capsys.readouterr().out)["operations"]
        [line] = [
            line for line in said if "This text of TokenPak is still in the file" in line["detail"]
        ]
        assert str(home.agents) in line["detail"] and "without its marks" in line["detail"]
        assert list_preserved_harness_entries() == (("codex", str(home.agents)),)
        assert home.remove(dry_run=True) == 0
        assert "This text of TokenPak is still in the file" in capsys.readouterr().out
    home.agents.write_bytes((RULES + MINE).encode())  # What the message asks for.
    assert home.remove() == 0
    assert home.calls == ALL and home.text == RULES + MINE
    assert list_preserved_harness_entries() == ()


# What the user did with the section. It stays, and the report says so.
STANDS = {
    "changed": lambda section: section.replace("when durable", "never when durable"),
    "without the first mark": lambda section: section.partition("\r\n")[2],
    "without the last mark": lambda section: section.rpartition("<!--")[0],
    "only the heading": lambda section: "\r\n".join(section.split("\r\n")[1:-2]) + "\r\n",
}


@pytest.mark.parametrize("moved", ["before", "under a heading", ""])
@pytest.mark.parametrize("how", STANDS)
def test_a_sentence_beside_a_section_that_stays_is_named(
    home: Home, capsys: pytest.CaptureFixture[str], how: str, moved: str
) -> None:
    section = STANDS[how](home.text.replace(RULES, "").strip("\r\n") + "\r\n")
    assert section.count("TokenPak Companion") == 1
    before = f"{SENTENCE}\r\n" if moved == "before" else ""
    after = f"\r\n# Mine\r\n{SENTENCE}\r\n" if moved == "under a heading" else "\r\n# Mine\r\n"
    home.agents.write_bytes((before + RULES + section + after).encode())
    expected = home.text
    capsys.readouterr()
    for run in ("first", "second"):
        assert home.remove() == 1, run
        assert home.text == expected
        [line] = [line for line in _receipt(capsys).values() if str(home.agents) in line["detail"]]
        assert "Rollback incomplete" in line["detail"]
        assert ("This text of TokenPak is still in the file" in line["detail"]) == bool(moved)
        assert ("section with your changes stays" in line["detail"]) == bool(moved)
        assert list_preserved_harness_entries() == (("codex", str(home.agents)),)


def test_a_file_that_is_no_text_stays(home: Home) -> None:
    home.agents.write_bytes(home.agents.read_bytes() + b"\xff\xfe\n")
    before = home.agents.read_bytes()
    assert home.remove() == 1
    assert home.agents.read_bytes() == before


def test_a_solved_file_of_an_earlier_cycle_is_cleared_after_a_new_one(home: Home) -> None:
    home.edit("when durable", "never when durable")
    assert home.remove() == 1
    home.agents.write_bytes(RULES.encode())
    home.default_on()
    result = revert_adapter_state("codex")
    assert [o.status for o in result.outcomes] == ["restored_exact"]
    assert home.text == RULES
    assert list_preserved_harness_entries() == ()


@pytest.mark.parametrize("name", ["codex", "plug-in"])
def test_an_unreadable_record_stops_only_its_client_when_that_is_certain(
    home: Home, name: str
) -> None:
    """A plug-in can write the settings of any client, so its lost record stops all."""
    record = home.records / "applied" / f"{name}.json"
    record.write_bytes(b"{cut")
    before = home.agents.read_bytes()
    if name == "codex":
        assert home.remove() == 1
        assert home.calls == ["claude", "gemini"]
        assert home.agents.read_bytes() == before
    else:
        assert home.remove() == 1
        assert home.calls == []
        assert home.text == RULES, "the record of Codex is good"
    assert record.read_bytes() == b"{cut"
    with pytest.raises(HarnessError):
        list_applied_harness_adapters()


def test_a_corrupt_list_of_kept_files_stops_all(home: Home) -> None:
    (home.records / "preserved.json").write_bytes(b"{cut")
    assert home.remove() == 1
    assert home.calls == []


@pytest.mark.parametrize("output_json", [True, False], ids=["json", "text"])
@pytest.mark.parametrize("change", ["none", "of the section"])
def test_the_copies_in_the_recorded_home_are_named(
    home: Home,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    output_json: bool,
    change: str,
) -> None:
    """Another terminal has another ``CODEX_HOME``, so the step of Codex does not see them."""
    folder = home.agents.parent
    copies = [folder / ".AGENTS.md.original", folder / f".config.toml.{'0a' * 16}.tmp"]
    for copy in copies:
        copy.write_text("mine", encoding="utf-8")
    stale = folder / ".hooks.json.tpk-2147483646-abcd1234.tmp"
    stale.write_text("{}", encoding="utf-8")
    monkeypatch.delenv("CODEX_HOME")
    if change != "none":  # Then the file stays as it is, and the step of Codex does not run.
        home.edit("when durable", "never when durable")
    assert home.remove(output_json=output_json, dry_run=True) == 0
    capsys.readouterr()
    assert stale.exists()
    assert home.remove(output_json=output_json) == (0 if change == "none" else 1)
    output = capsys.readouterr().out
    if output_json:
        output = "\n".join(line["detail"] for line in json.loads(output)["operations"])
    for copy in copies:
        assert f"left {copy}" in output and copy.read_text(encoding="utf-8") == "mine"
    assert f"deleted an unfinished copy: {stale}" in output and not stale.exists()


def _purge_line(capsys: pytest.CaptureFixture[str], folder: Path) -> tuple[str, str]:
    lines = json.loads(capsys.readouterr().out)["operations"]
    [line] = [line for line in lines if line["op"] == f"Delete {folder}"]
    return line["outcome"], line["detail"]


@pytest.mark.parametrize("change", ["line after the section", "none", "solved by the user"])
def test_hard_keeps_the_rules_of_the_user_in_a_home_of_tokenpak(
    inner: Home, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    expected = RULES
    if change == "line after the section":
        inner.agents.write_bytes(inner.agents.read_bytes() + MINE.encode())
        expected = RULES + "\r\n" + MINE
    elif change == "solved by the user":
        inner.edit("when durable", "never when durable")
        assert inner.remove() == 1
        inner.agents.write_bytes(RULES.encode())
    capsys.readouterr()
    for run in ("first", "second"):
        assert inner.remove(hard=True) == 0, run
        assert inner.calls == ALL
        assert inner.text == expected, run
        outcome, detail = _purge_line(capsys, inner.tpk / "companion" / "codex")
        assert outcome == uninstall._OUTCOME_SKIP
        assert str(inner.agents) in detail, "the report must name the file that stays"
    assert not (inner.tpk / "config.yaml").exists(), "all else must go"


HOOK = {"type": "command", "command": "echo mine"}


@pytest.fixture
def private(inner: Home, monkeypatch: pytest.MonkeyPatch) -> Home:
    """The home of a workspace that has all entries of TokenPak, and nothing of the user."""
    revert_adapter_state("codex")
    inner.agents.unlink()
    inner.default_on()
    hooks.install_hooks()
    skills_installer.install_skills()
    skills_installer._configure_skills(inner.agents.with_name("config.toml"))
    monkeypatch.setattr(uninstall, "_teardown_codex", REAL_CODEX_STEP)
    monkeypatch.setenv("PATH", "")  # Do not start Codex.
    return inner


def _receipt(capsys: pytest.CaptureFixture[str]) -> dict[str, dict]:
    """Each step of the last run, by its name."""
    lines = json.loads(capsys.readouterr().out)["operations"]
    assert len({line["op"] for line in lines}) == len(lines)
    return {line["op"]: line for line in lines}


@pytest.fixture
def unnamed(private: Home, monkeypatch: pytest.MonkeyPatch) -> Home:
    """Homes as a start makes them. No ``CODEX_HOME`` and no record names one of them."""
    folder = private.agents.parent
    assert revert_adapter_state("codex").outcomes[0].status == "deleted"
    agents_md.install_agents_md()
    hooks._suppress_unstable_warning()
    monkeypatch.delenv("CODEX_HOME")
    others = private.tpk / "companion" / "codex"
    shutil.move(folder, others / "ours")
    for place in PLACES:
        shutil.copytree(others / "ours", others / place)
    shutil.rmtree(others / "ours")
    # TokenPak did not make this one, so a start writes no skills there.
    (others / PLACES[-1] / "config.toml").write_text(OURS, encoding="utf-8")
    for name in uninstall._CODEX_HOME_FOLDERS["sessions"]:
        (others / "sessions" / name).write_text("ours", encoding="utf-8")
    return private


OURS = "suppress_unstable_features_warning = true"
PLACES = ["sessions/first", "sessions/second", "workspaces/" + "0a" * 10, "workspaces/other", "own"]
CHANGES = {
    "AGENTS.md": lambda text: "# mine\n\n" + text,
    "config.toml": lambda text: 'model = "mine"\n' + text,
    "hooks.json": lambda text: text.replace('"hooks"', '"description": "mine", "hooks"', 1),
    "sessions/2026/rollout.jsonl": lambda text: "mine",
    ".hooks.json.0123abcd": lambda text: "",
}


def test_the_folders_of_private_homes_have_these_names() -> None:
    from tokenpak.companion.codex import session_home

    names = {session_home._RETENTION_GUARD_NAME, session_home._RETENTION_RECEIPT_NAME}
    assert set(uninstall._CODEX_HOME_FOLDERS["sessions"]) == names
    folders = {session_home.sessions_root().name, session_home.workspaces_root().name}
    assert set(uninstall._CODEX_HOME_FOLDERS) == folders


@pytest.mark.parametrize("mode", ["shared", "workspace", "isolated"])
@pytest.mark.parametrize("name", CHANGES)
def test_hard_looks_at_each_home_that_is_on_the_disk(
    unnamed: Home,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    mode: str,
) -> None:
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", mode)
    root = unnamed.tpk / "companion" / "codex"
    stay = {root / place: root / place / name for place in PLACES[::2]}
    for file in stay.values():
        file.parent.mkdir(parents=True, exist_ok=True)
        text = file.read_text(encoding="utf-8") if file.exists() else ""
        file.write_text(CHANGES[name](text), encoding="utf-8")
    capsys.readouterr()
    unnamed.remove(hard=True, dry_run=True)
    said = _receipt(capsys)
    for place in PLACES:
        assert f"Delete {root / place}" in said and (root / place / "AGENTS.md").exists()

    for run in ("first", "second"):
        # Without a home for this terminal, the main step of Codex fails in this mode.
        assert unnamed.remove(hard=True) == (mode == "isolated"), run
        said = _receipt(capsys)
        for home, file in stay.items():
            assert file.exists() and (not name[0].isalpha() or "mine" in file.read_text("utf-8"))
            assert str(file) in said[f"Delete {home}"]["detail"]
            assert said[f"Delete {home}"]["outcome"] == uninstall._OUTCOME_SKIP
            left = [
                file for file in home.rglob("*") if file.is_file() and file.name != "config.toml"
            ]
            assert all("tokenpak" not in file.read_text("utf-8").casefold() for file in left), run
        assert said[f"Delete {root}"]["outcome"] == uninstall._OUTCOME_SKIP
        assert {file.parent for file in root.rglob("config.toml")} == set(stay), run
        assert not list(root.rglob(".tokenpak-retention*"))
    for file in stay.values():  # Then only our content is there.
        file.unlink()
    unnamed.remove(hard=True)
    assert not root.exists()


@pytest.mark.parametrize("this", ["none", "clean", "edited"])
@pytest.mark.parametrize("edited", [PLACES[2], "../../../user"])
@pytest.mark.parametrize("state", ["preserved now", "preserved before", "failed"])
def test_hard_cleans_the_other_homes_beside_a_preserved_file(
    unnamed: Home,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    edited: str,
    this: str,
) -> None:
    root = unnamed.tpk / "companion" / "codex"
    unnamed.agents = (root / edited).resolve() / "AGENTS.md"
    unnamed.agents.parent.mkdir(exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(unnamed.agents.parent))
    unnamed.default_on()
    unnamed.edit("when durable", "never when durable")
    if state == "preserved before":
        assert unnamed.remove() == 1
    before = {file: file.read_bytes() for file in unnamed.agents.parent.iterdir()}
    if state == "failed":
        (unnamed.records / "applied" / "codex.json").write_bytes(b"{cut")
    if this == "none":
        monkeypatch.delenv("CODEX_HOME")
    elif this == "clean":
        monkeypatch.setenv("CODEX_HOME", str(root / PLACES[0]))
    others = {place for place in PLACES if place != edited}
    global_skills = sorted(skills_installer._default_skills_root().iterdir())
    capsys.readouterr()
    unnamed.remove(hard=True, dry_run=True)
    plan = _receipt(capsys)

    assert unnamed.remove(hard=True) == 1
    said = _receipt(capsys)
    assert {file: file.read_bytes() for file in unnamed.agents.parent.iterdir()} == before
    assert sorted(skills_installer._default_skills_root().iterdir()) == global_skills
    there = {place for place in others if (root / place / "AGENTS.md").exists()}
    if state == "failed":
        assert there == others, "after a failure all stay"
        return
    assert not there and not any((root / place).exists() for place in others), "in the first run"
    for place in others - ({PLACES[0]} if this == "clean" else set()):
        step = f"Reverse Codex companion install in {root / place}"
        assert "skipped" not in said[step]["detail"] and step in plan
    main = "Reverse Codex companion install (retains journal/budget/capsules)"
    assert ("skipped" in said[main]["detail"]) == (this != "clean")
    assert (f"Skip {main}" in plan) == (this != "clean" and state == "preserved before")
    if edited in PLACES and this != "edited":
        assert "skipped" in said[f"Reverse Codex companion install in {root / edited}"]["detail"]


@pytest.mark.parametrize("mode", ["shared", "workspace"])
def test_hard_cleans_the_home_of_the_variable_in_each_mode(
    unnamed: Home, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """In the workspace mode, the project names the home and ``CODEX_HOME`` does not."""
    home = unnamed.tpk / "companion" / "codex" / PLACES[0]
    (home / "notes.md").write_text("mine", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", mode)
    monkeypatch.setenv("CODEX_HOME", str(home))
    assert unnamed.remove(hard=True) == 0
    left = {file.name for file in home.iterdir()} - {".tokenpak-codex-home.lock"}
    assert left == {"config.toml", "notes.md"}


@pytest.mark.parametrize("place", ["notes.md", "sessions/notes.md", "workspaces/a.txt"])
def test_hard_keeps_a_file_beside_the_homes(
    unnamed: Home, capsys: pytest.CaptureFixture[str], place: str
) -> None:
    root = unnamed.tpk / "companion" / "codex"
    (root / place).write_text("mine", encoding="utf-8")
    assert unnamed.remove(hard=True) == 0
    assert [file for file in root.rglob("*") if file.is_file()] == [root / place]
    assert str(root / place) in _receipt(capsys)[f"Delete {root}"]["detail"]


def test_hard_follows_no_link_to_the_sessions(
    unnamed: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sessions = unnamed.tpk / "companion" / "codex" / "sessions"
    for name in (".tokenpak-retention.lock", ".tokenpak-retention.jsonl"):
        (sessions / name).write_text("{}\n", encoding="utf-8")
    real = tmp_path / "elsewhere"
    shutil.move(sessions, real)
    before = {file: file.read_bytes() for file in real.rglob("*") if file.is_file()}
    try:
        sessions.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("this user may not make links")
    assert unnamed.remove(hard=True) == 0
    assert {file: file.read_bytes() for file in real.rglob("*") if file.is_file()} == before
    assert sessions.is_symlink() and "a link" in _receipt(capsys)[f"Keep {sessions}"]["detail"]


def test_hard_follows_no_link_to_a_home(
    unnamed: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = unnamed.tpk / "companion" / "codex"
    real = tmp_path / "elsewhere"
    shutil.move(root / "workspaces", real)
    before = {file: file.read_bytes() for file in real.rglob("*") if file.is_file()}
    try:
        (root / "workspaces").symlink_to(real, target_is_directory=True)
        (root / "sessions" / "link").symlink_to(real / "other", target_is_directory=True)
    except OSError:
        pytest.skip("this user may not make links")
    assert unnamed.remove(hard=True) == 0
    assert {file: file.read_bytes() for file in before} == before
    said = _receipt(capsys)
    for link in (root / "workspaces", root / "sessions" / "link"):
        assert link.is_symlink() and "a link" in said[f"Keep {link}"]["detail"]
    assert not (root / PLACES[0]).exists()


@pytest.mark.parametrize(
    ("text", "goes"),
    [
        (OURS, True),
        (f"\ufeff{OURS}\r\n\r\n[features]\r\nhooks = true\r\n", True),
        (f"{OURS} # mine\n", False),
        (f"{OURS}\n[features]\nhooks = false\n", False),
        (f"{OURS}\n[features]\nhooks = true\nmine = 1\n", False),
        (f"{OURS}\nmine = 1\n", False),
        (f"{OURS}\nmine =", False),
    ],
)
def test_a_config_with_only_our_settings_keeps_no_home(
    unnamed: Home, text: str, goes: bool
) -> None:
    home = unnamed.tpk / "companion" / "codex" / PLACES[0]
    (home / "config.toml").write_bytes(text.encode())
    unnamed.remove(hard=True)
    assert home.exists() is not goes
    if not goes:
        assert (home / "config.toml").read_bytes() == text.encode()


@pytest.mark.parametrize("variable", [True, False], ids=["CODEX_HOME", "record"])
@pytest.mark.parametrize("name", ["config.toml", "hooks.json", "auth.json", "log/notes.md"])
def test_hard_keeps_a_home_with_content_of_the_user(
    private: Home,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    variable: bool,
) -> None:
    folder = private.agents.parent
    mine = folder / name
    if name == "hooks.json":
        data = json.loads(mine.read_text(encoding="utf-8"))
        data["hooks"].setdefault("Stop", []).append({"hooks": [HOOK]})
        mine.write_text(json.dumps(data), encoding="utf-8")
    else:
        mine.parent.mkdir(exist_ok=True)
        before = mine.read_text(encoding="utf-8") if mine.exists() else ""
        mine.write_text('model = "mine"\n' + before, encoding="utf-8")
    if not variable:
        monkeypatch.delenv("CODEX_HOME")
    every = {file: file.read_bytes() for file in folder.rglob("*") if file.is_file()}
    target = private.tpk / "companion" / "codex"

    assert private.remove(hard=True, dry_run=True) == 0
    assert str(folder) in _purge_line(capsys, target)[1]
    assert {file: file.read_bytes() for file in every} == every, "a dry run changes nothing"

    for run in ("first", "second"):
        assert private.remove(hard=True) == 0, run
        outcome, detail = _purge_line(capsys, target)
        assert outcome == uninstall._OUTCOME_SKIP and str(mine) in detail, run
        text = mine.read_text(encoding="utf-8")
        if name == "hooks.json":
            groups = [group for event in json.loads(text)["hooks"].values() for group in event]
            assert [group["hooks"] for group in groups if group["hooks"]] == [[HOOK]]
        else:
            assert text.strip() == 'model = "mine"'
        for file in filter(Path.is_file, folder.rglob("*")):
            assert "tokenpak" not in file.read_text(encoding="utf-8").casefold(), file
        assert not private.agents.exists()


def test_soft_does_not_join_two_lines_of_the_user(private: Home) -> None:
    config = private.agents.with_name("config.toml")
    config.write_bytes(b'model = "mine"')
    skills_installer._configure_skills(config)
    with config.open("ab") as stream:
        stream.write(b'[projects."example"]\ntrust_level = "trusted"\n')
    assert private.remove() == 0
    assert config.read_bytes() == (
        b'model = "mine"\n[projects."example"]\ntrust_level = "trusted"\n'
    )


def test_a_table_that_codex_put_between_our_markers_keeps_the_home(
    private: Home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = private.agents.with_name("config.toml")
    table = '\n[mcp_servers.demo]\ncommand = "echo"\n\n[features]\nunified_exec = true\n'
    marker = skills_installer._SKILLS_CONFIG_END
    config.write_bytes(config.read_bytes().replace(marker.encode(), (table + marker).encode()))
    skills_installer._configure_skills(config)  # As the next launch does.
    assert private.remove() == 0
    assert config.read_bytes().decode() == table
    monkeypatch.setenv("CODEX_HOME", str(config.parent))  # The record is gone now.
    capsys.readouterr()
    assert private.remove(hard=True) == 0
    outcome, detail = _purge_line(capsys, private.tpk / "companion" / "codex")
    assert outcome == uninstall._OUTCOME_SKIP and str(config) in detail
    assert config.read_bytes().decode() == table


def _replace(file: Path, old: str, new: str) -> None:
    text = file.read_bytes().decode()
    assert old in text
    file.write_bytes(text.replace(old, new, 1).encode())


def _write(file: Path, text: str) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(text.encode())


def _mixed_hook(folder: Path) -> None:
    file = folder / "hooks.json"
    data = json.loads(file.read_text(encoding="utf-8"))
    ours = data["hooks"]["Stop"][0]["hooks"][0]["command"]
    data["hooks"]["Stop"].append({"hooks": [{**HOOK, "command": ours, "commandWindows": "mine"}]})
    _write(file, json.dumps(data))


OWN_MARK = skills_installer._SKILLS_CONFIG_END
THEIRS = '{"mcpServers": {"tokenpak-companion": {"command": "mine"}}}'
AGY = ".gemini/config/hooks.json"
# What the user or another program can do, and a word of the sentence that names it.
LEFTOVERS = {
    "skill": (
        lambda c, _: _replace(c / "config.toml", "enabled = true", "enabled = false"),
        "entry",
    ),
    "marker": (lambda c, _: _replace(c / "config.toml", OWN_MARK, f"{OWN_MARK} mine"), "the line"),
    "section": (lambda c, _: _replace(c / "AGENTS.md", "genuine", "mine"), "not ours"),
    "mixed hook": (lambda c, _: _mixed_hook(c), "manually"),
    "no json": (lambda c, _: _write(c / "hooks.json", "{tokenpak"), "leaving alone"),
    "old copy": (lambda c, _: _write(c / ".AGENTS.md.0123abcd", "mine"), "can be yours"),
    "new copy": (
        lambda c, _: _write(c / ".hooks.json.tpk-2147483646-abcd1234.new", "mine"),
        "delete the copy yourself",
    ),
    "gemini server": (lambda _, h: _write(h / ".gemini/settings.json", THEIRS), "not written"),
    "gemini hook": (lambda _, h: _write(h / AGY, '{"tokenpak-companion": {}}'), "not written"),
    "gemini copy": (lambda _, h: _write(h / ".gemini/.GEMINI.md.0123abcd", "mine"), "can be yours"),
}
STAYS = re.compile(
    r"\b(left|leav\w+|stays?|kept|keeps?|retain\w*|preserv\w+|skip\w*|by hand|manual\w*|yours(elf)?"
    r"|not (ours|written|deleted))\b",
    re.IGNORECASE,
)


@pytest.mark.parametrize("hard", [False, True], ids=["soft", "hard"])
@pytest.mark.parametrize("case", LEFTOVERS)
def test_the_json_receipt_says_all_that_the_text_report_says(
    private: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str, hard: bool
) -> None:
    from tokenpak.companion.gemini import uninstall as gemini

    agents_md.install_agents_md()
    change, word = LEFTOVERS[case]
    change(private.agents.parent, tmp_path)
    before = tmp_path.with_name(tmp_path.name + "-before")
    shutil.copytree(tmp_path, before)

    def run(output_json: bool) -> str:
        companion = uninstall.Companion("Gemini", lambda: True, gemini.run, gemini.copies)
        uninstall.run_uninstall(
            soft=not hard, hard=hard, yes=hard, output_json=output_json, teardowns=[companion]
        )
        return capsys.readouterr().out

    capsys.readouterr()
    text = run(output_json=False)
    shutil.rmtree(tmp_path)
    shutil.copytree(before, tmp_path)
    receipt = json.loads(run(output_json=True))

    def words(value: object) -> list[str]:
        if isinstance(value, dict):
            return [*value, *(word for item in value.values() for word in words(item))]
        return (
            [word for item in value for word in words(item)]
            if isinstance(value, list)
            else [str(value)]
        )

    said = "\n".join(words(receipt))
    # Each line starts with a sign of the text report.
    lines = [re.sub(r"^[^\w\[]+", "", line) for line in text.splitlines() if STAYS.search(line)]
    lines = [line for line in lines if not line.startswith("Retained (user data")]
    assert any(word in line for line in lines), text
    assert [line for line in lines if line not in said] == []


def _locked(monkeypatch: pytest.MonkeyPatch, call: int) -> None:
    from tokenpak.companion.codex import state_lock

    real, calls = state_lock.probe, iter(range(1, 9))

    def probe(home: Path):
        status = real(home)
        return dataclasses.replace(status, locked=True) if next(calls) == call else status

    monkeypatch.setattr(state_lock, "probe", probe)


def _error_in_gemini(monkeypatch: pytest.MonkeyPatch, _: int) -> None:
    from tokenpak.companion.gemini import uninstall as gemini

    def fail(*_: object, **__: object) -> None:
        raise OSError("busy")

    monkeypatch.setattr(gemini, "clean_gemini_md", fail)


# Why a step stops early, and a part of what it says only to stderr.
EARLY = {
    "no home": (
        lambda patch: (
            patch.delenv("CODEX_HOME"),
            patch.setenv("TOKENPAK_CODEX_SESSION_MODE", "isolated"),
        ),
        "isolated mode has no selected home",
    ),
    "no mode": (lambda patch: patch.setenv("TOKENPAK_CODEX_SESSION_MODE", "x"), "expected shared"),
    "in use": (partial(_locked, call=1), "is still in use"),
    "in use later": (partial(_locked, call=2), "is still in use"),
    "other launch": (
        lambda patch: patch.setattr(codex_uninstall, "_launcher_beside", lambda _: 4711),
        "already claimed by PID 4711",
    ),
    "error": (
        lambda patch: patch.setattr(codex_uninstall, "clean_hooks_json", lambda _: 1 / 0),
        "1 errors during uninstall",
    ),
    "gemini error": (partial(_error_in_gemini, _=0), "1 error(s) during uninstall"),
}


@pytest.mark.parametrize("why", EARLY)
def test_the_json_receipt_says_why_a_step_stopped_early(
    private: Home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], why: str
) -> None:
    from tokenpak.companion.gemini import uninstall as gemini

    companion = uninstall.Companion("Gemini", lambda: True, partial(gemini.run, client="all"))
    change, word = EARLY[why]
    revert_adapter_state("codex")
    said = {}
    for output_json in (False, True):
        with monkeypatch.context() as patch:
            change(patch)
            capsys.readouterr()
            assert uninstall.run_uninstall(
                soft=True, output_json=output_json, teardowns=[companion]
            )
        said[output_json] = capsys.readouterr()
    steps = json.loads(said[True].out)["operations"]
    [failed] = [step for step in steps if step["outcome"] == uninstall._OUTCOME_FAIL]
    assert any(word in line for line in failed["report"])
    reports = [line for step in steps for line in step.get("report", ())]
    errors = [line.strip() for line in said[False].err.splitlines() if "operation(s)" not in line]
    assert word in "\n".join(errors)
    assert [line for line in errors if line and line not in reports] == []
    # A person who reads stderr gets the same as before.
    assert all(line in said[True].err for line in errors)


def test_a_fault_is_on_stderr_only_once(capsys: pytest.CaptureFixture[str]) -> None:
    def step() -> tuple[str, str]:
        print("  [!!] config.toml: a")
        print("  [!!] hooks.json: b", file=sys.stderr)
        return "fail", ""

    _, _, report = uninstall._silenced(step)
    assert report == ["[!!] config.toml: a", "[!!] hooks.json: b"]
    said = capsys.readouterr()
    assert sorted(map(str.strip, said.err.splitlines())) == report and not said.out


def test_the_uninstall_names_the_copies_of_an_invalid_hooks_file(
    private: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    private.agents.with_name("hooks.json").write_text("mine", encoding="utf-8")
    hooks.install_hooks()
    private.remove()
    [step] = [line for line in _receipt(capsys).values() if "Codex companion" in line["op"]]
    copy = private.agents.with_name("hooks.json.invalid")
    assert copy.read_text(encoding="utf-8") == "mine"
    assert f"left {copy}: your hooks.json from before" in step["detail"]


def test_soft_keeps_the_description_of_the_hooks(private: Home) -> None:
    """The line after the section stopped all steps of Codex up to 1.40."""
    file = private.agents.with_name("hooks.json")
    data = json.loads(file.read_text(encoding="utf-8"))
    file.write_text(json.dumps({"description": "mine", **data}), encoding="utf-8")
    private.agents.write_bytes(private.agents.read_bytes() + MINE.encode())
    assert private.remove() == 0
    assert json.loads(file.read_text(encoding="utf-8")) == {"description": "mine", "hooks": {}}


def test_the_text_report_names_the_file_that_keeps_the_home(
    private: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    mine = private.agents.with_name("notes.md")
    mine.write_text("mine", encoding="utf-8")
    assert private.remove(hard=True, output_json=False) == 0
    assert f"It stays while {mine} has content" in capsys.readouterr().out
    assert mine.read_text(encoding="utf-8") == "mine"


@pytest.mark.parametrize("variable", [True, False], ids=["CODEX_HOME", "record"])
def test_hard_deletes_a_home_that_has_only_our_content(
    private: Home, monkeypatch: pytest.MonkeyPatch, variable: bool
) -> None:
    for name in ("codex.pid", ".tokenpak-codex-home.lock"):
        assert uninstall._OWN_IN_CODEX_HOME.fullmatch(name)
    (private.agents.parent / "sessions").mkdir()
    (private.agents.parent / "empty.txt").touch()
    if not variable:
        monkeypatch.delenv("CODEX_HOME")
    assert private.remove(hard=True) == 0
    assert not (private.tpk / "companion" / "codex").exists()


@pytest.mark.parametrize("variable", [True, False], ids=["CODEX_HOME", "record"])
@pytest.mark.parametrize("text", ["", " \r\n"], ids=["empty", "blank"])
@pytest.mark.parametrize("name", [".AGENTS.md.original", ".hooks.json.0123abcd", "tmp0123abcd.tmp"])
def test_hard_keeps_a_home_with_an_empty_copy(
    private: Home,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    text: str,
    variable: bool,
) -> None:
    copy = private.agents.with_name(name)
    copy.write_bytes(text.encode())
    if not variable:
        monkeypatch.delenv("CODEX_HOME")
    target = private.tpk / "companion" / "codex"
    for dry_run in (True, False):
        assert private.remove(hard=True, dry_run=dry_run) == 0
        outcome, detail = _purge_line(capsys, target)
        assert outcome == uninstall._OUTCOME_SKIP
        assert copy.read_bytes() == text.encode()
    assert detail == f"It stays while this copy is in it: {copy}. The copy can be yours."
    assert not private.agents.exists()
    copy.unlink()  # Then only our content is there.
    assert private.remove(hard=True) == 0
    assert not target.exists()


def test_hard_keeps_a_home_while_a_process_writes_in_it(
    private: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    process = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    copy = private.agents.with_name(f".config.toml.tpk-{process.pid}-abcd1234.tmp")
    copy.touch()
    try:
        assert private.remove(hard=True, output_json=False) == 0
        assert f"It stays while this copy is in it: {copy}" in capsys.readouterr().out
        assert copy.exists()
    finally:
        process.communicate(b"\n")
    assert private.remove(hard=True) == 0
    assert not (private.tpk / "companion" / "codex").exists()


def test_hard_after_soft_keeps_the_rules_of_the_user(inner: Home) -> None:
    inner.agents.write_bytes(inner.agents.read_bytes() + MINE.encode())
    assert inner.remove() == 0
    assert inner.remove(hard=True) == 0
    assert inner.text == RULES + "\r\n" + MINE


def test_hard_keeps_the_rules_without_the_variable_of_codex(
    inner: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another terminal has no ``CODEX_HOME``; the record of the change names the file."""
    inner.agents.write_bytes(inner.agents.read_bytes() + MINE.encode())
    monkeypatch.delenv("CODEX_HOME")
    assert inner.remove(hard=True) == 0
    assert inner.text == RULES + "\r\n" + MINE


def test_hard_deletes_the_folder_when_no_text_of_the_user_stays(inner: Home) -> None:
    assert revert_adapter_state("codex").outcomes[0].status == "restored_exact"
    inner.agents.unlink()
    inner.default_on()
    assert inner.remove(hard=True) == 0
    assert not (inner.tpk / "companion" / "codex").exists()


def test_a_dry_run_of_hard_says_what_can_stay(
    inner: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    before = inner.agents.read_bytes()
    assert inner.remove(hard=True, dry_run=True) == 0
    assert str(inner.agents) in _purge_line(capsys, inner.tpk / "companion" / "codex")[1]
    assert inner.agents.read_bytes() == before


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry run", "real run"])
@pytest.mark.parametrize("name", ["companion", "companion/codex", "companion/codex/workspaces"])
def test_a_file_in_place_of_a_folder_of_codex_homes_stops_nothing(
    home: Home, name: str, dry_run: bool
) -> None:
    file = home.tpk / name
    if file.is_dir():
        shutil.rmtree(file)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("mine", encoding="utf-8")
    assert home.remove(hard=True, dry_run=dry_run) == 0
    assert file.read_text(encoding="utf-8") == "mine"
    assert home.calls == ([] if dry_run else ALL)


def test_a_path_below_a_file_is_no_link(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("mine", encoding="utf-8")
    assert not _storage_safety.is_link(tmp_path / "file" / "name")

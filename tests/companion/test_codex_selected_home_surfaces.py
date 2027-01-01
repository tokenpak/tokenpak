# SPDX-License-Identifier: Apache-2.0
"""Selected-CODEX_HOME provisioning surfaces never fall back to live state."""

from __future__ import annotations

import errno
import functools
import inspect
import itertools
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tests.companion._private_homes import needs_private_homes
from tokenpak.cli.commands import uninstall as top_level_uninstall
from tokenpak.companion.codex import (
    agents_md,
    doctor,
    hooks,
    mcp_config,
    session_home,
    state_lock,
    uninstall,
)
from tokenpak.companion.codex import skills_installer as skills
from tokenpak.companion.codex.session_home import select_paths
from tokenpak.core.managed_sections import merge_managed_section

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]


@pytest.fixture(autouse=True)
def _isolated_user_home(monkeypatch, tmp_path: Path):
    home = tmp_path / "test-user-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("TOKENPAK_HOME", str(home / ".tokenpak"))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_CODEX_SESSION_MODE", raising=False)

    # Uninstall inspects managed peers and can remove skills from both roots.
    assert Path.home() == home
    assert session_home.codex_root() == home / ".tokenpak" / "companion" / "codex"
    assert skills._default_skills_root() == home / ".agents" / "skills"
    assert skills._legacy_skills_root() == home / ".codex" / "skills"


def _fake_bundled(tmp_path: Path) -> Path:
    bundled = tmp_path / "bundled"
    for name in ("alpha", "beta"):
        skill = bundled / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"# {name}\n")
    return bundled


def test_hooks_and_agents_install_into_selected_home(tmp_path: Path):
    selected = tmp_path / "selected-codex"
    other = tmp_path / "other-codex"
    other.mkdir()

    hooks_path = hooks._install_hooks(codex_home=selected)
    agents_path = agents_md._install_agents_md(codex_home=selected)

    assert hooks_path == selected / "hooks.json"
    assert agents_path == selected / "AGENTS.md"
    assert hooks_path.is_file()
    assert agents_path.is_file()
    assert list(other.iterdir()) == []


def test_selected_home_plumbing_does_not_expand_public_signatures():
    assert tuple(inspect.signature(agents_md.install_agents_md).parameters) == ("target",)
    assert tuple(inspect.signature(hooks.install_hooks).parameters) == ("target",)
    assert tuple(inspect.signature(hooks.ensure_hooks_feature_enabled).parameters) == ()
    assert tuple(inspect.signature(mcp_config.is_registered).parameters) == ()
    assert tuple(inspect.signature(mcp_config.register).parameters) == ("env_vars",)
    assert tuple(inspect.signature(mcp_config.unregister).parameters) == ()
    assert tuple(inspect.signature(uninstall.remove_mcp).parameters) == ()


def test_codex_commands_receive_selected_home(monkeypatch, tmp_path: Path):
    selected = tmp_path / "selected-codex"
    calls: list[tuple[list[str], dict[str, str]]] = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(command, **kwargs):
        calls.append((command, kwargs["env"]))
        return Result()

    monkeypatch.setattr(mcp_config.subprocess, "run", fake_run)
    monkeypatch.setattr(hooks.subprocess, "run", fake_run)
    monkeypatch.setattr(mcp_config, "_codex_executable", lambda: "codex")

    assert mcp_config._is_registered(selected)
    assert mcp_config._unregister(selected)
    assert hooks._ensure_hooks_feature_enabled(selected)

    assert calls
    assert all(env["CODEX_HOME"] == str(selected) for _, env in calls)
    assert (selected / "config.toml").is_file()


def test_mcp_registration_writes_selected_config(monkeypatch, tmp_path: Path):
    selected = tmp_path / "selected-codex"
    calls: list[tuple[list[str], dict[str, str]]] = []

    class Result:
        stdout = ""
        stderr = ""

        def __init__(self, returncode: int, stderr: str = ""):
            self.returncode = returncode
            self.stderr = stderr

    absent = f"Error: No MCP server named '{mcp_config.SERVER_NAME}' found."
    results = iter((Result(1, absent), Result(0)))

    def fake_run(command, **kwargs):
        calls.append((command, kwargs["env"]))
        return next(results)

    monkeypatch.setattr(mcp_config.subprocess, "run", fake_run)
    monkeypatch.setattr(mcp_config, "_codex_executable", lambda: "codex")

    assert mcp_config._register({"TOKENPAK_COMPANION_PROFILE": "test"}, codex_home=selected)
    assert calls[0][0][:3] == ["codex", "mcp", "get"]
    assert calls[1][0][:3] == ["codex", "mcp", "add"]
    assert all(env["CODEX_HOME"] == str(selected) for _, env in calls)


def test_skills_payload_is_global_but_selected_configs_reference_it(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(skills, "_BUNDLED_SKILLS", _fake_bundled(tmp_path))
    root = tmp_path / "home" / ".agents" / "skills"
    first = tmp_path / "selected-one" / "config.toml"
    second = tmp_path / "selected-two" / "config.toml"
    first.parent.mkdir(parents=True)
    first.write_text('model = "gpt-test"\n')

    installed = skills.install_skills(root)
    first_refs = skills._configure_skills(first, skills_root=root)
    second_refs = skills._configure_skills(second, skills_root=root)

    assert first_refs == installed
    assert second_refs == installed
    assert skills._configured_skill_paths(first) == installed
    assert skills._configured_skill_paths(second) == installed
    assert 'model = "gpt-test"' in first.read_text()
    assert all(path.parent == root for path in installed)
    assert not (first.parent / "skills").exists()
    assert not (second.parent / "skills").exists()


def test_skills_config_is_idempotent_and_excludes_runtime_files(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(skills, "_BUNDLED_SKILLS", _fake_bundled(tmp_path))
    root = tmp_path / ".agents" / "skills"
    config = tmp_path / "codex-home" / "config.toml"
    skills.install_skills(root)
    for forbidden in (
        "state_5.sqlite",
        "logs_2.sqlite",
        "state_5.sqlite-wal",
        "logs_2.sqlite-shm",
        "history.jsonl",
    ):
        (tmp_path / forbidden).write_text("must remain outside selected home")

    skills._configure_skills(config, skills_root=root)
    once = config.read_text()
    skills._configure_skills(config, skills_root=root)

    assert config.read_text() == once
    assert config.read_text().count(skills._SKILLS_CONFIG_BEGIN) == 1
    assert not any(name in config.read_text() for name in (".sqlite", "history.jsonl"))
    assert set(config.parent.iterdir()) == {config}


@pytest.mark.parametrize("original", ["", 'model = "gpt-test"', 'model = "gpt-test"\n'])
def test_skills_config_cleanup_restores_original_bytes(monkeypatch, tmp_path: Path, original: str):
    monkeypatch.setattr(skills, "_BUNDLED_SKILLS", _fake_bundled(tmp_path))
    root = tmp_path / ".agents" / "skills"
    monkeypatch.setattr(skills, "_DEFAULT_TARGET", root)
    config = tmp_path / "codex-home" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(original, encoding="utf-8")
    skills.install_skills(root)

    skills._configure_skills(config, skills_root=root)
    assert skills._clean_skills_config(config)

    assert config.read_text(encoding="utf-8") == original


@pytest.fixture
def config(monkeypatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(skills, "_BUNDLED_SKILLS", _fake_bundled(tmp_path))
    monkeypatch.setattr(skills, "_default_skills_root", lambda: tmp_path / ".agents" / "skills")
    skills.install_skills(tmp_path / ".agents" / "skills")
    path = tmp_path / "codex-home" / "config.toml"
    path.parent.mkdir()
    return path


TABLE = '[projects."example"]\ntrust_level = "trusted"\n'
OWN_SKILL = '[[skills.config]]\npath = "mine"\nenabled = false\n'


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('model = "mine"', TABLE),
        ('model = "mine"', "\n" + TABLE),
        ('model = "mine"\n', TABLE),
        ("", TABLE),
        (OWN_SKILL, OWN_SKILL + "\n# end"),
        ("[skills]\n# none", TABLE),
        ("no TOML", TABLE),
        ("a = nan\nb = 2026-12-30\n# \u201cmine\u201d", TABLE),
    ],
)
def test_skills_cleanup_keeps_each_line_of_the_user(
    config: Path, before: str, after: str, newline: str
) -> None:
    before, after = before.replace("\n", newline), after.replace("\n", newline)
    # Without a line end in the file, the installer cannot know which one the user has.
    missing = newline if newline in before else "\n"
    joined = before and not before.endswith("\n") and not after.startswith(newline)
    expected = before + (missing if joined else "") + after
    config.write_bytes(before.encode())
    skills._configure_skills(config)
    with config.open("ab") as stream:
        stream.write(after.encode())
    skills._configure_skills(config)
    assert skills._clean_skills_config(config)
    assert config.read_bytes().decode() == expected
    assert not skills._clean_skills_config(config)


SERVER = '[mcp_servers.demo]\ncommand = "echo"\nargs = ["hi"]\n'
FEATURES = "[features]\nunified_exec = true\n"
BEGIN, END = skills._SKILLS_CONFIG_BEGIN, skills._SKILLS_CONFIG_END


def _change(config: Path, old: str, new: str) -> None:
    content = config.read_bytes().decode()
    assert old in content
    config.write_bytes(content.replace(old, new, 1).encode())


def _entry(name: str, enabled: str = "true") -> str:
    path = json.dumps(str(skills._default_skills_root() / name))
    return f"[[skills.config]]\npath = {path}\nenabled = {enabled}\n"


def _of_the_user(config: Path) -> dict:
    """All settings that Codex reads, without the entries that TokenPak writes."""
    data = tomllib.loads(config.read_bytes().decode())
    paths = {str(skills._default_skills_root() / name) for name in ("alpha", "beta")}
    entries = [
        entry
        for entry in data.pop("skills", {}).get("config", [])
        if entry.keys() - {"path", "enabled"}
        or entry.get("path") not in {None, *paths}
        or entry.get("enabled") not in (None, True)
    ]
    return {**data, "entries": entries}


@pytest.mark.parametrize("launches", [0, 1, 2])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("original", ["", 'model = "mine"', 'model = "mine"\n'])
@pytest.mark.parametrize(
    "text",
    [
        SERVER,
        TABLE,
        FEATURES,
        "# mine\n",
        f"{SERVER}\n# mine\n\n{TABLE}",
        f"{FEATURES}\n{OWN_SKILL}",
        OWN_SKILL,
        FEATURES.rstrip(),
    ],
    ids=["server", "trust", "features", "comment", "two", "table-skill", "skill", "no-line-end"],
)
def test_text_before_our_end_marker_stays(
    config: Path, text: str, original: str, newline: str, launches: int
) -> None:
    """Codex adds a table there. For an editor of TOML, the marker is only the last comment."""
    original, text = (part.replace("\n", newline) for part in (original, "\n" + text))
    config.write_bytes(original.encode())
    skills._configure_skills(config)
    _change(config, END, text + END)
    settings, written = _of_the_user(config), b""
    for _ in range(launches):
        skills._configure_skills(config)
        assert text.encode() in config.read_bytes()
        assert _of_the_user(config) == settings
        assert written in (b"", config.read_bytes()), "one more launch changes nothing"
        written = config.read_bytes()
    assert uninstall._clean_selected_skills_config(config) == (
        True,
        f"removed TokenPak skill references from {config}",
    )
    assert config.read_bytes().decode() == original + text
    assert not skills._clean_skills_config(config)


@pytest.mark.parametrize("launch", [False, True])
@pytest.mark.parametrize(
    ("line", "name"),
    [
        *((line, name) for line in (TABLE, OWN_SKILL, "# mine\n") for name in ("alpha", "beta")),
        ("mine = 1\n", "alpha"),
    ],
)
def test_text_before_our_first_or_second_entry_stays(
    config: Path, line: str, name: str, launch: bool
) -> None:
    config.write_bytes(b"[projects]\n")
    skills._configure_skills(config)
    _change(config, _entry(name), line + _entry(name))
    settings = _of_the_user(config)
    if launch:
        skills._configure_skills(config)
        assert _of_the_user(config) == settings
        assert config.read_bytes().decode().count(_entry(name)) == 1
    assert skills._clean_skills_config(config)
    assert _of_the_user(config) == settings
    assert config.read_bytes().decode().replace("\n\n", "\n") == "[projects]\n" + line


@pytest.mark.parametrize("launch", [False, True])
@pytest.mark.parametrize(
    ("last", "late"),
    [
        ("enabled = false\n", ""),
        ('enabled = true\nname = "mine"\n', ""),
        ("enabled = true # mine\n", ""),
        ("enabled = true\n", 'model = "late"\n'),
        ("enabled = true\n", "[skills.config.mine]\nkey = 1\n"),
    ],
    ids=["value", "key", "comment", "late-key", "late-table"],
)
def test_our_entry_that_the_user_changed_stays_and_is_named(
    config: Path, last: str, late: str, launch: bool
) -> None:
    """A line directly after the block belongs to our last entry."""
    config.write_bytes(b"[projects]\n")
    skills._configure_skills(config)
    changed = _entry("beta").replace("enabled = true\n", last)
    _change(config, f"{_entry('beta')}{END}\n", f"{changed}{END}\n{late}")
    settings = _of_the_user(config)
    if launch:
        for _ in range(2):
            skills._configure_skills(config)
            assert _of_the_user(config) == settings
        assert [path.name for path in skills._configured_skill_paths(config)] == ["alpha", "beta"]
    for done in (True, False):
        cleaned, detail = uninstall._clean_selected_skills_config(config)
        assert cleaned is done
        left = f"\nleft in {config}, because you or Codex changed it: the entry for beta"
        assert detail.endswith(left)
        text = config.read_bytes().decode().replace("\n\n", "\n")
        assert text == f"[projects]\n{changed}{late}"


@pytest.mark.parametrize(
    "folder", ["work/project/.agents/skills", ".agents/skills/more", ".codex/skills", ""]
)
def test_a_skill_with_our_name_in_another_folder_stays(
    config: Path, tmp_path: Path, folder: str
) -> None:
    mine = str(tmp_path / folder / "alpha") if folder else "alpha"
    entry = f"[[skills.config]]\npath = {json.dumps(mine)}\nenabled = true\n"
    skills._configure_skills(config)
    _change(config, END, entry + END)
    skills._configure_skills(config)
    assert skills._clean_skills_config(config)
    assert config.read_text(encoding="utf-8") == entry


def test_a_skill_that_the_user_turned_off_in_codex_stays_off(config: Path) -> None:
    """Codex adds an entry for the file of the skill, after ours. The last one counts."""
    file = skills._default_skills_root() / "alpha" / "SKILL.md"
    off = f"[[skills.config]]\npath = {json.dumps(str(file))}\nenabled = false\n"
    skills._configure_skills(config)
    _change(config, END, "\n" + off + END)
    for _ in range(2):
        skills._configure_skills(config)
        assert skills._configured_skill_paths(config)[-1] == file
    cleaned, detail = uninstall._clean_selected_skills_config(config)
    assert cleaned and detail.endswith("you or Codex changed it: the entry for alpha")
    assert config.read_text(encoding="utf-8") == "\n" + off


@pytest.mark.parametrize("launch", [False, True])
@pytest.mark.parametrize("gone", ["begin", "end"])
def test_a_marker_that_codex_removed_stops_nothing(config: Path, gone: str, launch: bool) -> None:
    """Codex removes a table with the comments before it, so also with our marker."""
    config.write_bytes(b'model = "mine"\n')
    skills._configure_skills(config)
    complete = config.read_bytes()
    if gone == "begin":
        _change(config, f"\n{BEGIN}\n{_entry('alpha')}", "")
    else:
        _change(config, END + "\n", "")
    if launch:
        skills._configure_skills(config)
        assert config.read_bytes() == complete
    assert skills._clean_skills_config(config)
    assert config.read_bytes() == b'model = "mine"\n'


def _check_each_command(config: Path, text: str, *mine: str) -> None:
    """Two launches and an uninstall, and an uninstall alone, with *text* as the config."""
    root = skills._default_skills_root()
    once = skills._with_skill_block(text, root)
    assert once is not None, text
    assert (once.count(BEGIN), once.count(END)) == (1, 1), text
    assert skills._with_skill_block(once, root) == once, text
    for start in (text, once):
        rest = skills._without_skill_block(start)
        assert BEGIN not in rest and END not in rest, text
        assert all(part in rest for part in mine), text
        config.write_bytes(rest.encode())
        for name in ("alpha", "beta"):
            ours = json.dumps(str(root / name)) in rest
            assert (f"the entry for {name}" in skills._left_in_config(config)) is ours, text
        try:
            settings = _of_the_user(config)
        except tomllib.TOMLDecodeError:
            continue
        config.write_bytes(text.encode())
        assert settings == _of_the_user(config), text


@pytest.fixture
def quick(config: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The skills do not change during the test, so their files are read once."""
    known = functools.cache(skills._is_known_shipped_copy)
    monkeypatch.setattr(skills, "_is_known_shipped_copy", known)
    return config


@pytest.mark.parametrize("begin", [True, False], ids=["begin", "no begin"])
@pytest.mark.parametrize(
    ("before", "after", "newline"),
    [("", "", "\n"), ('model = "mine"\n', "", "\r\n"), ("", TABLE, "\n"), ("", TABLE, "\r\n")],
)
def test_each_subset_of_our_lines(
    quick: Path, before: str, after: str, newline: str, begin: bool
) -> None:
    config = quick
    ours = [BEGIN, *_entry("alpha").splitlines(), "", *_entry("beta").splitlines(), END]
    before, after = before.replace("\n", newline), after.replace("\n", newline)
    for choice in itertools.product([True, False], repeat=len(ours) - 1):
        lines = [line + newline for line, stays in zip(ours, [begin, *choice]) if stays]
        _check_each_command(config, before + newline + "".join(lines) + after, before, after)


def test_two_blocks_become_one(quick: Path) -> None:
    """Somebody can put a part of an older file into the file."""
    config = quick
    units = [f"\n{BEGIN}\n", _entry("alpha"), "\n" + _entry("beta"), END + "\n"]
    some = [
        "".join(filter(None, choice)) for choice in itertools.product(*((u, "") for u in units))
    ]
    for first, second in itertools.product(some, some):
        _check_each_command(
            config, SERVER + first + TABLE + second + FEATURES, SERVER, TABLE, FEATURES
        )


@pytest.mark.parametrize("ends", itertools.product(["\n", "\r\n"], repeat=3))
def test_each_line_of_the_user_keeps_its_end(config: Path, ends: tuple[str, ...]) -> None:
    first, second, third = (f"user{n} = {n}{end}" for n, end in enumerate(ends))
    ours = f"{BEGIN}\r\n{_entry('alpha')}\r\n{_entry('beta')}{END}\r\n"
    root = skills._default_skills_root()
    # Codex or the user can delete the blank line before the block.
    for text in (f"{first}{second}{ours}", f"{first}{second}\n{ours}"):
        once = skills._with_skill_block(text, root)
        assert once is not None and once.startswith(first + second)
        assert skills._with_skill_block(once, root) == once
    table = f"[mine]{ends[2]}{third}"
    assert skills._without_skill_block(first + second + ours + table) == first + second + table
    # This is no correct line end, but it is not ours.
    odd = f'x = "y"\r{second}{BEGIN}\n{_entry("alpha")}path = "mine"\n'
    rest = skills._without_skill_block(odd)
    assert rest.startswith(f'x = "y"\r{second}') and rest.endswith('path = "mine"\n')


def test_a_marker_with_other_text_is_a_line_of_the_user(config: Path) -> None:
    skills._configure_skills(config)
    _change(config, END, END + " mine")
    for _ in range(2):
        skills._configure_skills(config)
    assert skills._clean_skills_config(config)
    assert config.read_bytes().decode() == f"{END} mine\n"
    assert skills._left_in_config(config) == [f"the line {END + ' mine'!r}"]


@pytest.mark.parametrize("quotes", ['"""', "'''"])
def test_an_example_of_our_block_in_a_text_stays(config: Path, quotes: str) -> None:
    text = f"text = {quotes}\n{BEGIN}\n{_entry('alpha')}{END}\n{quotes}\n"
    config.write_bytes(text.encode())
    for _ in range(2):
        assert len(skills._configure_skills(config)) == 2
        content = config.read_bytes().decode()
        assert content.startswith(text) and content.count(BEGIN) == 2
    assert skills._clean_skills_config(config)
    assert config.read_bytes() == text.encode()
    assert not skills._clean_skills_config(config)
    assert skills._left_in_config(config) == []


def test_a_launch_that_keeps_the_file_says_so(config: Path, capsys, monkeypatch) -> None:
    config.write_bytes(b'model = "mine"\n')
    content = config.read_bytes()
    monkeypatch.setattr(skills, "_same_for_the_user", lambda *_: False)
    assert skills._configure_skills(config) == []
    assert config.read_bytes() == content
    assert f"{config} stays as it is, and the TokenPak skills in it can be old" in (
        capsys.readouterr().err
    )


@pytest.mark.skipif(shutil.which("codex") is None, reason="needs the Codex command")
def test_with_the_real_codex_the_file_is_as_without_tokenpak(tmp_path: Path) -> None:
    dead = dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"), "http://127.0.0.1:9")
    env = {name: value for name, value in os.environ.items() if not name.startswith("CODEX_")}
    skills.install_skills()

    def run(config: Path, *arguments: str) -> None:
        result = subprocess.run(
            [str(shutil.which("codex")), *arguments],
            env={**env, **dead, "CODEX_HOME": str(config.parent)},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
        )
        assert result.returncode == 0, arguments

    def use(config: Path, launch) -> bytes:
        config.parent.mkdir()
        config.write_bytes(b'model = "mine"\n')
        launch(config)
        run(config, "mcp", "add", "first", "--", "echo", "hi")
        run(config, "features", "enable", "unified_exec")
        launch(config)
        run(config, "mcp", "add", "second", "--", "echo", "hi")
        launch(config)
        run(config, "mcp", "remove", "first")
        launch(config)
        launch(config)
        return config.read_bytes()

    expected = use(tmp_path / "without" / "config.toml", lambda _: None)
    config = tmp_path / "with" / "config.toml"
    assert b"second" in expected and b"unified_exec" in expected
    assert use(config, skills._configure_skills) != expected
    assert len(skills._configured_skill_paths(config)) == len(skills.bundled_skill_names())
    assert skills._clean_skills_config(config)
    assert config.read_bytes() == expected


def test_skills_cleanup_replaces_the_file_in_one_step(config: Path, monkeypatch) -> None:
    config.write_text('model = "mine"\n', encoding="utf-8")
    skills._configure_skills(config)
    content = config.read_bytes()
    other = config.with_name("other.toml")
    os.link(config, other)

    def busy(*_: object) -> None:
        raise OSError(errno.EBUSY, "Device or resource busy")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", busy)
        with pytest.raises(OSError, match="busy"):
            skills._clean_skills_config(config)
    assert config.read_bytes() == content
    assert skills._clean_skills_config(config)
    assert config.read_text(encoding="utf-8") == 'model = "mine"\n'
    assert other.read_bytes() == content, "nothing is written into the file itself"
    assert sorted(item.name for item in config.parent.iterdir()) == ["config.toml", "other.toml"]


def test_skills_cleanup_keeps_a_link(config: Path, tmp_path: Path) -> None:
    real = tmp_path / "mine.toml"
    real.write_text('model = "mine"\n', encoding="utf-8")
    skills._configure_skills(real)
    try:
        config.symlink_to(real)
    except OSError:
        pytest.skip("this user may not make links")
    assert skills._clean_skills_config(config)
    assert config.is_symlink() and real.read_text(encoding="utf-8") == 'model = "mine"\n'


def test_default_skill_roots_follow_runtime_home(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(skills, "_DEFAULT_TARGET", None)
    monkeypatch.setattr(skills, "_LEGACY_TARGET", None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    assert skills._default_skills_root() == tmp_path / ".agents" / "skills"
    assert skills._legacy_skills_root() == tmp_path / ".codex" / "skills"


def test_doctor_real_checks_report_and_use_every_selected_path(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setattr(skills, "_BUNDLED_SKILLS", _fake_bundled(tmp_path))
    selected = tmp_path / "selected-codex"
    workspace = tmp_path / "project"
    paths = select_paths("workspace", workspace_dir=workspace, selected_home=selected)
    selected.mkdir(parents=True)
    hooks._install_hooks(codex_home=selected)
    agents_md._install_agents_md(codex_home=selected)
    skills.install_skills(paths.skills_root)
    skills._configure_skills(paths.config, skills_root=paths.skills_root)

    class Result:
        returncode = 0
        stdout = "hooks under development true\n"
        stderr = ""

    seen_envs = []

    def fake_run(command, **kwargs):
        seen_envs.append(kwargs["env"])
        return Result()

    monkeypatch.setattr(doctor.subprocess, "run", fake_run)
    monkeypatch.setattr(
        doctor,
        "CHECKS",
        [
            ("hooks feature", doctor.check_hooks_feature),
            ("MCP registration", doctor.check_mcp_registered),
            ("hooks.json schema", doctor.check_hooks_json),
            ("AGENTS.md", doctor.check_agents_md),
            ("skills installed", doctor.check_skills_installed),
            ("skills selected config", doctor._check_skills_config),
        ],
    )
    assert doctor._run_selected(paths=paths) == 0
    output = capsys.readouterr().out

    expected = {
        "session mode": "workspace",
        "workspace": str(paths.workspace),
        "CODEX_HOME": str(selected),
        "source home": str(paths.source_home),
        "config": str(selected / "config.toml"),
        "auth": str(selected / "auth.json"),
        "MCP config": str(selected / "config.toml"),
        "hooks": str(selected / "hooks.json"),
        "AGENTS.md": str(selected / "AGENTS.md"),
        "skills": str(paths.skills_root),
        "PID sentinel": str(selected / "codex.pid"),
    }
    for label, value in expected.items():
        assert f"{label}: {value}" in output
    assert seen_envs
    assert all(env["CODEX_HOME"] == str(selected) for env in seen_envs)
    assert not (Path.home() / ".codex").exists()


@needs_private_homes
def test_doctor_reports_isolated_orphans_and_disk_usage(monkeypatch, tmp_path: Path):
    tokenpak_home = tmp_path / "tokenpak-home"
    monkeypatch.setenv("TOKENPAK_HOME", str(tokenpak_home))
    source = Path.home() / ".codex"
    source.mkdir()
    paths = select_paths(
        "isolated",
        session_id="doctor-orphan",
        tokenpak_home=tokenpak_home,
        source_home=source,
    )
    session_home.provision(paths)
    old = time.time() - 120
    os.utime(paths.home, (old, old))
    token = doctor._ACTIVE_RETENTION_REPORT.set(None)
    try:
        orphan_status, orphan_detail = doctor._check_orphaned_codex_homes()
        disk_status, disk_detail = doctor._check_codex_home_disk_usage()
    finally:
        doctor._ACTIVE_RETENTION_REPORT.reset(token)

    assert orphan_status == doctor._WARN
    assert "orphaned=1" in orphan_detail
    assert disk_status is True
    assert "500 MB" in disk_detail


@needs_private_homes
def test_uninstall_cleans_only_selected_home_artifacts(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(skills, "_BUNDLED_SKILLS", _fake_bundled(tmp_path))
    root = Path.home() / ".agents" / "skills"
    selected = tmp_path / "selected-codex"
    other = tmp_path / "other-codex"
    paths = select_paths("workspace", selected_home=selected)
    other.mkdir(parents=True)

    hooks._install_hooks(codex_home=selected)
    agents_md._install_agents_md(codex_home=selected)
    skills.install_skills(root)
    skills._configure_skills(paths.config, skills_root=root)
    other_config = other / "config.toml"
    skills._configure_skills(other_config, skills_root=root)
    (other / "hooks.json").write_text(json.dumps({"keep": True}))
    (other / "AGENTS.md").write_text("# Keep\n")
    selected.chmod(0o700)

    monkeypatch.setattr(uninstall, "_remove_mcp_status", lambda codex_home=None: "removed")
    monkeypatch.setattr(uninstall, "clean_rates_snapshot", lambda: (False, "absent"))

    assert uninstall._run_selected(paths=paths) == 0
    assert not paths.hooks.exists()
    assert not paths.agents.exists()
    assert skills._configured_skill_paths(paths.config) == []
    assert (other / "hooks.json").is_file()
    assert (other / "AGENTS.md").is_file()
    assert skills._configured_skill_paths(other_config)
    assert all(path.is_dir() for path in skills._configured_skill_paths(other_config))


def test_explicit_global_skill_removal_preserves_unrelated_skills(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(skills, "_BUNDLED_SKILLS", _fake_bundled(tmp_path))
    canonical = Path.home() / ".agents" / "skills"
    legacy = Path.home() / ".codex" / "skills"
    skills.install_skills(canonical)
    skills.install_skills(legacy)
    unrelated = canonical / "unrelated"
    unrelated.mkdir()
    (unrelated / "SKILL.md").write_text("# unrelated\n")
    paths = select_paths("workspace", selected_home=tmp_path / "selected-codex")
    monkeypatch.setattr(uninstall, "_remove_mcp_status", lambda codex_home=None: "removed")
    monkeypatch.setattr(uninstall, "clean_rates_snapshot", lambda: (False, "absent"))

    assert uninstall._run_selected(paths=paths, remove_global_skills=True) == 0
    assert unrelated.is_dir()
    assert skills.list_installed_skills(canonical) == []
    assert skills.list_installed_skills(legacy) == []


@pytest.mark.parametrize("ours", [False, True], ids=["alone", "beside the installed text"])
def test_uninstall_says_that_the_section_of_default_on_stays(monkeypatch, tmp_path, capsys, ours):
    """Only `integrate codex --default off` has the record of this section."""
    selected = tmp_path / "selected-codex"
    paths = select_paths("shared", selected_home=selected)
    selected.mkdir(parents=True)
    selected.chmod(0o700)
    if ours:
        agents_md._install_agents_md(codex_home=selected)
    mine = paths.agents.read_text(encoding="utf-8") if ours else "# Mine\n"
    text = merge_managed_section(mine, "## TokenPak Companion\nUse the tools.\n")
    paths.agents.write_text(text, encoding="utf-8")
    monkeypatch.setattr(uninstall, "_remove_mcp_status", lambda codex_home=None: "absent")
    monkeypatch.setattr(uninstall, "clean_rates_snapshot", lambda: (False, "absent"))

    assert uninstall._run_selected(paths=paths, remove_global_skills=False) == 1
    out = capsys.readouterr().out
    assert "no TokenPak section to remove" not in out
    assert "[!!] AGENTS.md: the marked TokenPak section is still in" in out
    assert "tokenpak integrate codex --default off" in out
    left = paths.agents.read_text(encoding="utf-8")
    assert "tokenpak-companion:begin" in left and ("# Mine" in left) is not ours

    paths.agents.write_text("# Mine\n", encoding="utf-8")
    assert uninstall._run_selected(paths=paths, remove_global_skills=False) == 0
    assert "AGENTS.md: no TokenPak section to remove" in capsys.readouterr().out


def test_shared_uninstall_removes_global_skills_when_no_managed_home_references_exist(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setattr(skills, "_BUNDLED_SKILLS", _fake_bundled(tmp_path))
    canonical = Path.home() / ".agents" / "skills"
    skills.install_skills(canonical)
    assert skills.list_installed_skills(canonical) == ["alpha", "beta"]
    selected = Path.home() / ".codex"
    paths = select_paths("shared", selected_home=selected)
    monkeypatch.setattr(uninstall, "_remove_mcp_status", lambda codex_home=None: "removed")
    monkeypatch.setattr(uninstall, "clean_rates_snapshot", lambda: (False, "absent"))

    assert uninstall._run_selected(paths=paths) == 0
    assert skills.list_installed_skills(canonical) == []


@needs_private_homes
def test_shared_uninstall_preserves_global_skills_referenced_by_workspace_home(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setattr(skills, "_BUNDLED_SKILLS", _fake_bundled(tmp_path))
    canonical = Path.home() / ".agents" / "skills"
    skills.install_skills(canonical)
    tokenpak_home = Path.home() / ".tokenpak"
    workspace = select_paths(
        "workspace",
        workspace_dir=tmp_path,
        tokenpak_home=tokenpak_home,
        source_home=Path.home() / ".codex",
    )
    session_home.provision(workspace)
    selected = select_paths("shared", selected_home=Path.home() / ".codex")
    monkeypatch.setattr(uninstall, "_remove_mcp_status", lambda codex_home=None: "removed")
    monkeypatch.setattr(uninstall, "clean_rates_snapshot", lambda: (False, "absent"))

    assert uninstall._run_selected(paths=selected) == 0
    assert skills.list_installed_skills(canonical) == ["alpha", "beta"]


def test_top_level_uninstall_explicitly_requests_global_skill_removal(monkeypatch):
    calls: list[bool] = []
    monkeypatch.setattr(uninstall, "_run_global", lambda: calls.append(True) or 0)

    outcome, _detail = top_level_uninstall._teardown_codex()

    assert outcome == "done"
    assert calls == [True]


def test_doctor_and_uninstall_reject_invalid_mode_without_writes(
    monkeypatch, tmp_path: Path, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "automatic")
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tokenpak-home"))

    assert doctor.run() == 2
    assert uninstall.run() == 2
    assert "expected shared|workspace|isolated" in capsys.readouterr().err
    assert not (tmp_path / "tokenpak-home").exists()


def test_isolated_doctor_and_uninstall_require_selected_codex_home(
    monkeypatch, tmp_path: Path, capsys
):
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "isolated")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tokenpak-home"))

    assert doctor.run() == 2
    assert uninstall.run() == 2
    error = capsys.readouterr().err
    # Windows refuses the mode first: no CODEX_HOME could help there.
    windows = os.name == "nt"
    reason = "does not work on Windows" if windows else "isolated mode has no selected home"
    assert error.count(reason) == 2
    assert not (tmp_path / "tokenpak-home").exists()


def test_isolated_inspection_rejects_codex_home_outside_session_root(monkeypatch, tmp_path: Path):
    tokenpak_home = tmp_path / "tokenpak-home"
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "isolated")
    monkeypatch.setenv("TOKENPAK_HOME", str(tokenpak_home))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "outside-session"))

    assert doctor.run() == 2
    assert uninstall.run() == 2


@needs_private_homes
def test_uninstall_refuses_live_selected_home_before_any_mutation(monkeypatch, tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    paths = select_paths(
        "workspace",
        workspace_dir=tmp_path,
        selected_home=tmp_path / "selected-codex",
        source_home=source,
    )
    lease = session_home.SessionLease.acquire(paths, session_id="active-uninstall-test")
    calls: list[str] = []
    monkeypatch.setattr(
        uninstall,
        "remove_mcp",
        lambda *_a, **_k: calls.append("mcp"),
    )
    try:
        assert uninstall._run_selected(paths=paths) == 1
        assert calls == []
        assert paths.pid_sentinel.exists()
    finally:
        lease.release()


def test_uninstall_refuses_a_session_in_an_unknown_state(monkeypatch, tmp_path: Path, capsys):
    """A start goes on beside it. The removal of files does not."""
    home = tmp_path / "shared-codex"
    paths = select_paths("shared", selected_home=home, source_home=home)
    lease = session_home.SessionLease.acquire(paths, session_id="maybe-running")
    try:
        unknown = (session_home._PROCESS_UNKNOWN, None)
        monkeypatch.setattr(session_home, "_process_identity_evidence", lambda *_a, **_k: unknown)
        assert uninstall._run_selected(paths=paths) == 1
        assert "selected home is active or unsafe" in capsys.readouterr().err
    finally:
        lease.release()


def test_uninstall_reprobes_after_lease_before_mutation(monkeypatch, tmp_path: Path):
    paths = select_paths(
        "workspace",
        workspace_dir=tmp_path,
        selected_home=tmp_path / "selected-codex",
        source_home=tmp_path / "source",
    )
    paths.home.mkdir()
    clear = state_lock.LockStatus(
        home=paths.home,
        db_path=paths.home / "state_5.sqlite",
        exists=True,
        locked=False,
    )
    contended = state_lock.LockStatus(
        home=paths.home,
        db_path=paths.home / "state_5.sqlite",
        exists=True,
        locked=True,
        holder_pids=[4242],
        running_pids=[4242],
        detail="state_5.sqlite has live Codex database holder(s): PID 4242 (running)",
    )
    statuses = iter((clear, contended))
    monkeypatch.setattr(state_lock, "probe", lambda _home: next(statuses))
    calls: list[str] = []
    monkeypatch.setattr(uninstall, "_remove_mcp_status", lambda *_a, **_k: calls.append("mcp"))

    assert uninstall._run_selected(paths=paths) == 1
    assert calls == []
    assert not paths.pid_sentinel.exists()

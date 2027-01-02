# SPDX-License-Identifier: Apache-2.0
"""How TokenPak changes ``hooks.json`` and the other files that it shares with Codex."""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tokenpak.companion.codex import _files, agents_md, doctor, hooks, mcp_config, uninstall

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

EVENTS = list(hooks._TOKENPAK_HOOK_EVENTS)
STALE = r"bash C:\old\Lib\site-packages\tokenpak\companion\codex\hooks_{}.sh"
MODULE = "-m tokenpak.companion.codex.hook_runner"


class _Windows:
    """``os`` for one module, as on Windows. The paths stay those of this computer."""

    name = "nt"

    def __getattr__(self, name):
        return getattr(os, name)


@pytest.fixture
def windows(monkeypatch):
    """The commands for Windows, with the Python of this test."""
    table = {
        event: {"hooks": [{**group["hooks"][0], "command": f"{sys.executable} {MODULE} {event}"}]}
        for event, group in hooks._TOKENPAK_HOOK_EVENTS.items()
    }
    for group in table.values():
        escaped = sys.executable.replace("'", "''")
        command = group["hooks"][0]["command"].replace(sys.executable, f"& '{escaped}'")
        group["hooks"][0]["command"] = command
    monkeypatch.setattr(hooks, "_TOKENPAK_HOOK_EVENTS", table)
    monkeypatch.setattr(hooks, "os", _Windows())


@pytest.fixture
def home(tmp_path, monkeypatch):
    folder = tmp_path / "codex home"
    folder.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(folder))
    return folder


def entry(command):
    return {"type": "command", "command": command, "timeout": 3}


def group(*commands, **more):
    return {**more, "hooks": [entry(command) for command in commands]}


def put(home, events, **more):
    path = home / "hooks.json"
    path.write_text(json.dumps({**more, "hooks": events}), encoding="utf-8")
    return path


def commands(document, event):
    return [
        [handler.get("command") for handler in group["hooks"]]
        for group in document["hooks"].get(event, [])
    ]


# ── Which hooks can start ────────────────────────────────────────────────────


def test_the_hooks_that_windows_cannot_start(windows, tmp_path):
    other = shutil.which("cmd") or shutil.which("sh")
    escaped_py = sys.executable.replace("'", "''")
    assert hooks._hook_fault(f"& '{escaped_py}' -X utf8 -P {MODULE} Stop") is None
    assert hooks._hook_fault(f'& "{sys.executable}" -X utf8 -P {MODULE} Stop') is None
    assert hooks._hook_fault(f"{other} {MODULE} Stop") is None
    for command, reason in (
        (STALE.format("stop"), "WSL"),
        ("BASH.exe C:/x/tokenpak/companion/codex/hooks_stop.sh", "WSL"),
        (f'"{sys.executable}" -X utf8 -P {MODULE} Stop', "PowerShell"),
        (f"'{escaped_py}' -X utf8 -P {MODULE} Stop", "PowerShell"),
        (f"{tmp_path.as_posix()}/venv/python.exe {MODULE} Stop", "there is no program"),
        (f"& '{tmp_path}/my venv/python.exe' {MODULE} Stop", "my venv/python.exe"),
        (f'{other} "{tmp_path}/tokenpak/companion/codex/hooks_stop.sh"', "there is no file"),
    ):
        assert reason in (hooks._hook_fault(command) or ""), command
    # A command that the user changed is not judged.
    changed = ("set X=1&& python", "call python", "%VENV%\\python.exe", "@python", "py -3")
    for start in (*changed, f"{tmp_path.as_posix()}/%USERNAME%/python.exe"):
        assert hooks._hook_fault(f"{start} {MODULE} Stop") is None, start
    # Quoted executable with PowerShell `&` call operator works.
    assert hooks._hook_fault(f"& '{escaped_py}' {MODULE} Stop") is None


def test_the_windows_command_of_a_hook(windows, home):
    """Codex uses ``commandWindows`` there."""
    escaped_py = sys.executable.replace("'", "''")
    works = f"& '{escaped_py}' -u {MODULE} Stop"
    both = {**entry(STALE.format("stop")), "commandWindows": works}
    path = put(home, {"Stop": [{"hooks": [both]}]})
    assert not hooks._needs_windows_hook_refresh(path)
    broken = {**entry(f"python3 {MODULE} Stop"), "commandWindows": STALE.format("stop")}
    path = put(home, {"Stop": [{"hooks": [broken]}]})
    assert hooks._needs_windows_hook_refresh(path)


@pytest.mark.skipif(os.name == "nt", reason="the commands of Linux and macOS")
def test_a_script_that_is_gone(tmp_path):
    for event in EVENTS:
        assert hooks._hook_fault(hooks._TOKENPAK_HOOK_EVENTS[event]["hooks"][0]["command"]) is None
    script = tmp_path / "old venv" / "hooks_stop.sh"
    assert "hooks_stop.sh" in hooks._hook_fault(f"bash '{script}'")
    script.parent.mkdir()
    for command in (f"X=1 bash '{script}'", f"env X=1 bash '{script}'"):
        assert "hooks_stop.sh" in hooks._hook_fault(command)
    script.touch()
    for start in ("bash", "X=1 bash", "exec bash", "$SHELL", "/home/$USER/bin/bash", "'"):
        assert hooks._hook_fault(f"{start} '{script}'") is None, start


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        b"[]",
        b"null",
        b'{"hooks": []}',
        b'{"hooks": {"Stop": 1}}',
        b"\xff\xfe",
        b"[" * 100_000,
    ]
    + [b'{"hooks": {"Stop": [1, {"hooks": 1}, {"hooks": [1, {"command": 1}, {}]}]}}'],
)
def test_odd_files_are_not_repaired_at_a_start(windows, home, content):
    path = home / "hooks.json"
    assert hooks._needs_windows_hook_refresh(path) is False
    path.write_bytes(content)
    assert hooks._needs_windows_hook_refresh(path) is False


# ── The repair ───────────────────────────────────────────────────────────────


def test_the_repair_moves_no_other_hook(windows, home):
    """Codex stores the trust in a hook under its event and its place."""
    other = entry(r"C:\tools\other.cmd")
    path = put(
        home,
        {
            "SessionStart": [group(STALE.format("session_start")), {"hooks": [other]}],
            "UserPromptSubmit": [{"hooks": [other, entry(STALE.format("pre_send")), other]}],
            "PreToolUse": [{"matcher": "Bash", "hooks": [other]}],
            "Notification": [{"hooks": [other, {"type": "prompt", "prompt": "é"}]}],
        },
        description="mine",
    )
    before = json.loads(path.read_text(encoding="utf-8"))
    assert hooks._needs_windows_hook_refresh(path)
    hooks._install_hooks(codex_home=home, only_broken=True)
    after = json.loads(path.read_text(encoding="utf-8"))
    new = {event: hooks._TOKENPAK_HOOK_EVENTS[event]["hooks"][0] for event in EVENTS}
    assert after["description"] == "mine"
    assert after["hooks"]["SessionStart"] == [{"hooks": [new["SessionStart"]]}, {"hooks": [other]}]
    assert after["hooks"]["UserPromptSubmit"] == [
        {"hooks": [other, new["UserPromptSubmit"], other]}
    ]
    assert after["hooks"]["PreToolUse"] == [{"matcher": "Bash", "hooks": [other]}]
    assert after["hooks"]["Notification"] == before["hooks"]["Notification"]
    # The second start changes nothing, and Codex asks for nothing.
    assert not hooks._needs_windows_hook_refresh(path)

    # The setup adds the other hooks. Again, it changes nothing.
    hooks._install_hooks(codex_home=home)
    complete = json.loads(path.read_text(encoding="utf-8"))
    for event in ("PostToolUse", "Stop"):
        assert event not in after["hooks"]
        assert complete["hooks"].pop(event) == [{"hooks": [new[event]]}]
    last = complete["hooks"]["PreToolUse"].pop()
    assert last == {"hooks": [new["PreToolUse"]]}
    assert complete == after
    content, changed = path.read_bytes(), path.stat().st_mtime_ns
    hooks._install_hooks(codex_home=home)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == (content, changed)
    assert [item.name for item in home.iterdir()] == ["hooks.json"]


def test_an_empty_group_holds_the_place(windows, home):
    mine, stale = group(r"C:\tools\mine.cmd"), group(STALE.format("stop"))
    empty = {"hooks": []}
    path = put(
        home,
        {
            "Stop": [empty, mine, stale],
            "PreToolUse": [stale, stale, mine, stale],
            "SubagentStop": [stale, mine],  # TokenPak has no hook here any more.
            "PreCompact": [stale],
        },
    )
    hooks._install_hooks(codex_home=home, only_broken=True)
    after = json.loads(path.read_text(encoding="utf-8"))["hooks"]
    stop = hooks._TOKENPAK_HOOK_EVENTS["Stop"]
    assert after == {
        "Stop": [empty, mine, {"hooks": stop["hooks"]}],
        "PreToolUse": [{"hooks": hooks._TOKENPAK_HOOK_EVENTS["PreToolUse"]["hooks"]}, empty, mine],
        "SubagentStop": [empty, mine],
    }
    assert uninstall.clean_hooks_json(path)[0] is True
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after == {
        "hooks": {
            "Stop": [empty, mine],
            "PreToolUse": [empty, empty, mine],
            "SubagentStop": [empty, mine],
        }
    }
    assert uninstall.clean_hooks_json(path)[0] is False


@pytest.mark.parametrize(
    "mine",
    [
        {"description": "mine"},
        {"description": ["mine"]},
        {"version": 1},
        {"hooks": {"Stop": [{"matcher": "^mine$", "hooks": []}]}},
        {"hooks": {"Stop": [{"hooks": []}]}},
        {"hooks": {"Stop": []}},
        {"hooks": {"Stop": {"hooks": "mine"}}},
        {"hooks": {"Stop": ["mine", {"mine": 1}, {"hooks": ["mine", None]}]}},
    ],
    ids=lambda mine: json.dumps(mine)[:40],
)
def test_the_uninstall_keeps_each_part_of_the_user(home, mine):
    """Also a part that Codex does not accept: this is not the task of an uninstall."""
    own = {"hooks": [hooks._TOKENPAK_HOOK_EVENTS["PreToolUse"]["hooks"][0]]}
    document = {"hooks": {}, **mine}
    events = {**document["hooks"], "PreToolUse": [own]}
    path = put(home, events)
    path.write_text(json.dumps({**document, "hooks": events}), encoding="utf-8")
    assert uninstall.clean_hooks_json(path)[0] is True
    assert json.loads(path.read_text(encoding="utf-8")) == document


def test_a_matcher_of_the_user_stays_without_our_handler(home):
    own = hooks._TOKENPAK_HOOK_EVENTS["PreToolUse"]["hooks"][0]
    path = put(home, {"PreToolUse": [{"matcher": "^shell$", "hooks": [own]}]})
    assert uninstall.clean_hooks_json(path)[0] is True
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after == {"hooks": {"PreToolUse": [{"matcher": "^shell$", "hooks": []}]}}


@pytest.mark.parametrize("empty", [{"hooks": []}, {"matcher": "^x$", "hooks": []}])
@pytest.mark.parametrize("number", [1, 2])
@pytest.mark.parametrize("place", ["before", "between", "after", "other event"])
def test_an_empty_group_that_was_there_before_stays(home, empty, number, place):
    own = {"hooks": [hooks._TOKENPAK_HOOK_EVENTS["PreToolUse"]["hooks"][0]]}
    mine = [empty] * number
    events = {
        "before": {"PreToolUse": [*mine, own]},
        "between": {"PreToolUse": [own, *mine, own]},
        "after": {"PreToolUse": [own, *mine]},
        "other event": {"Stop": mine, "PreToolUse": [own]},
    }[place]
    path = put(home, events)
    assert uninstall.clean_hooks_json(path)[0] is True
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after == {"hooks": {"Stop" if place == "other event" else "PreToolUse": mine}}
    # With a hook of the user after it, our place stays, because the trust is by position.
    last = group("mine")
    put(home, {**events, "PreToolUse": [*events["PreToolUse"], last]})
    uninstall.clean_hooks_json(path)
    after = json.loads(path.read_text(encoding="utf-8"))["hooks"]
    assert after["PreToolUse"].index(last) == len(events["PreToolUse"])
    assert after.get("Stop", mine) == mine


def test_the_uninstall_deletes_a_file_with_only_our_handlers(home):
    path = hooks._install_hooks(codex_home=home)
    assert uninstall.clean_hooks_json(path)[0] is True
    assert not path.exists()


def test_the_uninstall_keeps_a_link(home):
    path = hooks._install_hooks(codex_home=home)
    real = path.replace(home / "mine.json")
    try:
        path.symlink_to(real)
    except OSError:
        pytest.skip("this user may not make links")
    assert uninstall.clean_hooks_json(path)[0] is True
    assert path.is_symlink() and json.loads(real.read_text(encoding="utf-8")) == {"hooks": {}}


@pytest.mark.parametrize("first", ['"description": "mine", ', '"hooks": {"Stop": []}, ', ""])
def test_the_uninstall_writes_nothing_if_a_value_would_get_lost(home, first):
    """Of two equal keys, a program that writes the file again keeps only the last one."""
    path = hooks._install_hooks(codex_home=home)
    ours = path.read_text(encoding="utf-8").strip()
    last = ', "description": "late"}' if "description" in first else ', "limit": 1e999}'
    path.write_text("{" + first + ours[1:-1] + (last if "Stop" not in first else "}"), "utf-8")
    content = path.read_bytes()
    with pytest.raises(ValueError, match="with the TokenPak hooks"):
        uninstall.clean_hooks_json(path)
    assert path.read_bytes() == content


def test_a_file_that_codex_refuses(home):
    """A byte order mark or an unknown key: Codex loads no hook of such a file."""
    path = hooks._install_hooks(codex_home=home)
    good = path.read_bytes()
    document = json.loads(good)
    for content, reason in (
        (b"\xef\xbb\xbf" + good, "BOM"),
        (json.dumps({"version": 1, **document}).encode(), "'version'"),
        (json.dumps({"$schema": "x", **document}).encode(), "'$schema'"),
    ):
        path.write_bytes(content)
        ok, text = doctor.check_hooks_json()
        assert ok is False and reason in text and "tokenpak codex --install-only" in text
        hooks._install_hooks(codex_home=home)
        assert path.read_bytes() == good
        assert doctor.check_hooks_json()[0] is True
    path.write_bytes(json.dumps({"description": "mine", **document}).encode())
    hooks._install_hooks(codex_home=home)
    assert doctor.check_hooks_json()[0] is True
    assert json.loads(path.read_bytes())["description"] == "mine"


@pytest.mark.skipif(sys.platform != "win32", reason="the code page of Windows")
def test_a_file_in_the_code_page_of_windows(home):
    path, mine = home / "hooks.json", r"C:\Users\Jürgen\hook.cmd"
    events = {"Stop": [group(mine), group(STALE.format("stop"))]}
    content = json.dumps({"hooks": events}, ensure_ascii=False).encode("mbcs")
    path.write_bytes(content)
    hooks._install_hooks(codex_home=home)
    assert commands(json.loads(path.read_bytes()), "Stop")[0] == [mine]
    assert [item.name for item in home.iterdir()] == ["hooks.json"]
    path.write_bytes(content)
    assert uninstall.clean_hooks_json(path)[0] is True
    assert commands(json.loads(path.read_bytes()), "Stop") == [[mine]]


def test_the_uninstall_leaves_a_file_that_nobody_can_read(home):
    path = home / "hooks.json"
    path.write_bytes(b'{"hooks": {"Stop": ["\x81\xff')
    assert uninstall.clean_hooks_json(path)[0] is False
    assert path.read_bytes() == b'{"hooks": {"Stop": ["\x81\xff'


def test_a_hook_that_works_stays(windows, home):
    escaped_py = sys.executable.replace("'", "''")
    other_stop = f"& '{escaped_py}' -u {MODULE} Stop"
    other_pre = f"& '{escaped_py}' -u {MODULE} PreToolUse"
    path = put(
        home,
        {
            "Stop": [group(other_stop)],
            "PreToolUse": [group(STALE.format("pre_tool_use"), other_pre)],
            "PostToolUse": [group(STALE.format("post_tool_use")), group(STALE.format("stop"))],
        },
    )
    hooks._install_hooks(codex_home=home, only_broken=True)
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["hooks"]["Stop"] == [group(other_stop)]
    # R32-B3: Stale Windows Bash slot at 0:0 becomes a disabled placeholder rather than
    # shifting the surviving approved handler at 0:1 (`other_pre` keeps index 1!).
    assert commands(after, "PreToolUse") == [["", other_pre]]
    assert after["hooks"]["PreToolUse"][0]["hooks"][0]["commandWindows"] == " "
    assert len(commands(after, "PostToolUse")) == 1
    # ``tokenpak codex --install-only`` writes the hooks of this installation.
    hooks._install_hooks(codex_home=home)
    after = json.loads(path.read_text(encoding="utf-8"))
    for event in EVENTS:
        active = [cmd for grp in commands(after, event) for cmd in grp if cmd]
        assert active == [hooks._TOKENPAK_HOOK_EVENTS[event]["hooks"][0]["command"]]


def test_a_hook_of_the_user_with_tokenpak_in_its_path_stays(home):
    mine = r"C:\projects\tokenpak\my-hook.cmd"
    path = put(home, {"Stop": [group(mine)]})
    hooks._install_hooks(codex_home=home)
    after = json.loads(path.read_text(encoding="utf-8"))
    assert commands(after, "Stop")[0] == [mine] and len(commands(after, "Stop")) == 2


@pytest.mark.parametrize("content", [b'{"hooks": {},}', b"\xff\xfe{}", b"[1]"])
def test_a_file_that_is_not_valid_stays_as_a_copy(home, content, capsys):
    path = home / "hooks.json"
    path.write_bytes(content)
    hooks._install_hooks(codex_home=home)
    assert list(json.loads(path.read_text(encoding="utf-8"))["hooks"]) == EVENTS
    assert (home / "hooks.json.invalid").read_bytes() == content
    assert "hooks.json.invalid" in capsys.readouterr().err
    path.write_bytes(b"again")
    hooks._install_hooks(codex_home=home)
    assert (home / "hooks.json.invalid").read_bytes() == content
    assert (home / "hooks.json.invalid1").read_bytes() == b"again"


@pytest.mark.parametrize(
    "first", ['"hooks": {"Stop": [{"hooks": []}]}', '"description": "mine"', '"number": 1e999']
)
def test_a_file_that_cannot_stay_as_it_is_has_a_copy(home, first, capsys):
    """Codex refuses a name that is there twice. JSON for Python keeps the last value."""
    path = home / "hooks.json"
    mine = json.dumps({"description": "last", "hooks": {"Stop": [group("mine")]}})
    path.write_text(f"{{{first}, {mine[1:]}", encoding="utf-8")
    content = path.read_bytes()
    hooks._install_hooks(codex_home=home)
    assert (home / "hooks.json.invalid").read_bytes() == content
    assert "hooks.json.invalid" in capsys.readouterr().err
    path.write_bytes(content.replace(first.encode() + b", ", b""))
    for _ in range(2):
        hooks._install_hooks(codex_home=home)
        assert ["mine"] in commands(json.loads(path.read_text(encoding="utf-8")), "Stop")
    assert not (home / "hooks.json.invalid1").exists() and not capsys.readouterr().err


# ── The files ────────────────────────────────────────────────────────────────


@pytest.fixture
def code_page(monkeypatch):
    """The default encoding of Windows, on each system."""
    for name in ("read_text", "write_text"):
        original = getattr(Path, name)

        def call(self, *args, _original=original, **options):
            if options.get("encoding") is None and len(args) < (2 if _original is WRITE else 1):
                options["encoding"] = "cp1252"
            return _original(self, *args, **options)

        monkeypatch.setattr(Path, name, call)


WRITE = Path.write_text


# The last byte of a right quote (E2 80 9D) is no character of this code page.
@pytest.mark.parametrize("text", ["# “mine” é\n".encode(), "# é\n".encode("cp1252")])
def test_other_text_stays_as_it_is(code_page, home, text):
    for name in ("config.toml", "AGENTS.md"):
        (home / name).write_bytes(text)
    hooks._suppress_unstable_warning(home)
    agents_md._install_agents_md(codex_home=home)
    assert text.strip() in (home / "config.toml").read_bytes()
    assert b"suppress_unstable_features_warning = true" in (home / "config.toml").read_bytes()
    assert (home / "AGENTS.md").read_bytes().startswith(text.strip())
    assert doctor.check_agents_md()[0] is True
    assert uninstall.clean_agents_md(home / "AGENTS.md")[0] is True
    assert (home / "AGENTS.md").read_bytes().split() == text.split()


LINES = [
    'model = "mine"\n[x]\ny = 1\n',
    'model = "mine"\r\n\r\n[x]\r\ny = 1\r\n',
    '# a\r\nmodel = "mine"\n[x]\r\ny = 1\n',
    'model = "mine"\n[x]\ny = 1',
    'model = "a\u2028b\u0085c"\r\n\r\n',
    "\n\n# only a comment",
]


@pytest.mark.parametrize("mark", [b"", b"\xef\xbb\xbf"], ids=["plain", "byte order mark"])
@pytest.mark.parametrize("text", LINES)
def test_the_setting_changes_no_line_of_the_user(home, text, mark):
    path = home / "config.toml"
    path.write_bytes(mark + text.encode())
    for _ in range(2):
        hooks._suppress_unstable_warning(home)
        rest, times = re.subn(
            rb"suppress_unstable_features_warning = true\r?\n", b"", path.read_bytes()
        )
        assert times == 1 and rest == mark + text.encode()
    left = f"left `suppress_unstable_features_warning = true` in {path}: you can have set it too"
    assert left in uninstall._clean_selected_skills_config(path)[1]
    path.write_bytes(text.encode())
    assert "left" not in uninstall._clean_selected_skills_config(path)[1]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "# one line",
        '# a\u2028b\u0085c\n# d\n\nmodel = "a\u2028b"\n[x]\ny = 1\n',
        "#:schema https://example.com/schema.json\n[x]\ny = 1\n",
        "lists = [\n  [1],\n  [2],\n]\n[x]\ny = 1",
        'text = """\n[x]\n# no comment\n"""\n',
        'text = """\nsuppress_unstable_features_warning = true\n"""\n',
        "# suppress_unstable_features_warning = true\n[x]\nsuppress_unstable_features_warning = 1\n",
    ],
)
def test_the_setting_is_at_a_correct_place(home, text):
    path = home / "config.toml"
    path.write_bytes(text.encode())
    hooks._suppress_unstable_warning(home)
    after = path.read_bytes().decode().replace("\r\n", "\n")
    expected = {**tomllib.loads(text), "suppress_unstable_features_warning": True}
    assert tomllib.loads(after) == expected
    assert after.split("\n")[0] == text.split("\n")[0] or not text.startswith("#")


@pytest.mark.parametrize("value", ["false", "true # mine"])
def test_a_setting_of_the_user_stays(home, value):
    path = home / "config.toml"
    text = f'"suppress_unstable_features_warning" = {value}\n'
    path.write_text(text, encoding="utf-8")
    hooks._suppress_unstable_warning(home)
    assert path.read_text(encoding="utf-8") == text


def test_an_example_of_the_setting_is_not_named(home):
    path = home / "config.toml"
    path.write_text(f'text = """\n{hooks._UNSTABLE_SETTING}\n"""\n', encoding="utf-8")
    assert "left" not in uninstall._clean_selected_skills_config(path)[1]
    path.write_bytes(f"{hooks._UNSTABLE_SETTING}\r\n".encode())
    assert "left `suppress" in uninstall._clean_selected_skills_config(path)[1]


def test_hooks_with_other_characters(code_page, home):
    command = "C:/Jürgen”/hook.cmd"
    path = home / "hooks.json"
    path.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps({"hooks": {"Stop": [group(command)]}}, ensure_ascii=False).encode()
    )
    hooks._install_hooks(codex_home=home)
    assert commands(json.loads(path.read_bytes()), "Stop")[0] == [command]
    assert doctor.check_hooks_json()[0] is True
    assert uninstall.clean_hooks_json(path)[0] is True
    assert commands(json.loads(path.read_bytes()), "Stop") == [[command]]


def test_a_reader_never_gets_a_part_of_the_file(tmp_path):
    path = tmp_path / "hooks.json"
    texts = [json.dumps({"n": n, "fill": "x" * 300_000}) for n in range(2)]
    _files.write_text(path, texts[0])
    seen, stop = set(), threading.Event()

    def read():
        while not stop.is_set():
            try:
                seen.add(json.loads(path.read_bytes())["n"])
            except PermissionError:
                pass  # Windows, in the moment of the change.
            except ValueError:
                seen.add("part")

    reader = threading.Thread(target=read)
    reader.start()
    try:
        for number in range(40):
            _files.write_text(path, texts[number % 2])
            time.sleep(0.005)
    finally:
        stop.set()
        reader.join(timeout=10)
    assert seen and seen <= {0, 1}
    assert [item.name for item in tmp_path.iterdir()] == ["hooks.json"]


def test_line_ends_and_the_byte_order_mark_stay(tmp_path):
    path = tmp_path / "config.toml"
    for content in (b"a\nb\n", b"a\r\nb\r\n", b"\xef\xbb\xbfa\r\nb\r\n", b"a\nb\xff\n"):
        path.write_bytes(content)
        _files.write_text(path, _files.read_text(path))
        assert path.read_bytes() == content
    _files.write_text(path, "x\n", keep_mark=False)
    assert path.read_bytes() == b"x\n"


def test_a_full_disk_keeps_the_file(tmp_path, monkeypatch):
    path = tmp_path / "AGENTS.md"
    path.write_bytes(b"old")

    def full(*_):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(_files.os, "replace", full)
    with pytest.raises(OSError, match="No space"):
        _files.write_text(path, "new")
    assert path.read_bytes() == b"old"
    assert [item.name for item in tmp_path.iterdir()] == ["AGENTS.md"]


def test_a_hard_link_stays(tmp_path):
    path, other = tmp_path / "hooks.json", tmp_path / "other.json"
    path.write_bytes(b"old")
    os.link(path, other)
    _files.write_text(path, "new")
    assert other.read_bytes() == b"new"


# The process ends at one step of a write into the file itself, without any cleanup.
STOPPED = """
import builtins, errno, io, os, sys
from pathlib import Path
from tokenpak.companion.codex import uninstall
file, step, case = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
def is_file(name):
    return not isinstance(name, int) and Path(os.fsdecode(name)) == file
class Stream:
    def __init__(self, stream):
        self.stream = stream
    def __enter__(self):
        return self
    def __exit__(self, *_):
        self.stream.close()
    def __getattr__(self, name):
        return getattr(self.stream, name)
    def write(self, data):
        if step == "half":
            self.stream.write(data[: len(data) // 2])
        else:
            self.stream.write(data)
        self.stream.flush()
        if step in ("half", "sync"):
            os._exit(137)
real_open, real_replace, real_unlink, real_rename = io.open, os.replace, os.unlink, os.rename
def stop_open(name, mode="r", *args, **more):
    stream = real_open(name, mode, *args, **more)
    if mode != "wb" or not is_file(name):
        return stream
    if step == "open":
        os._exit(137)
    return Stream(stream)
def busy(part, target):
    if case == "busy" and is_file(target):
        raise OSError(errno.EBUSY, "Device or resource busy")
    real_replace(part, target)
def stop_rename(old, new, **more):
    if step == "copy":
        os._exit(137)
    real_rename(old, new, **more)
def stop_unlink(name, **more):
    if step == "delete" and str(name).endswith(".new"):
        os._exit(137)
    real_unlink(name, **more)
builtins.open = io.open = stop_open
os.replace, os.rename, os.unlink = busy, stop_rename, stop_unlink
clean = uninstall.clean_agents_md if file.name == "AGENTS.md" else uninstall.clean_hooks_json
clean(file)
"""


def _ours_and_mine(folder, name):
    """A client file with text of the user, and the function that removes ours."""
    file = folder / name
    if name == "AGENTS.md":
        file.write_text("# My rules\n" * 50, encoding="utf-8")
        agents_md.install_agents_md(folder)
        return file, uninstall.clean_agents_md
    put(folder, {"Stop": [group("mine")]}, description="mine")
    hooks._install_hooks(codex_home=folder)
    return file, uninstall.clean_hooks_json


@pytest.mark.parametrize("step", ["copy", "open", "half", "sync", "delete"])
@pytest.mark.parametrize("case", ["hard link", "busy"])
@pytest.mark.parametrize("name", ["AGENTS.md", "hooks.json"])
def test_a_stopped_write_into_the_file_loses_nothing(tmp_path, monkeypatch, name, case, step):
    monkeypatch.setattr("tokenpak.core._parts._REST_SECONDS", 0.0)
    folder, other = tmp_path / "home", tmp_path / "other"
    folder.mkdir()
    file, clean = _ours_and_mine(folder, name)
    before = file.read_bytes()
    if case == "hard link":
        os.link(file, other)
    result = subprocess.run(
        [sys.executable, "-c", STOPPED, str(file), step, case],
        env={**os.environ, "PYTHONPATH": str(Path(uninstall.__file__).parents[3])},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 137, result.stderr
    copies = [item for item in folder.iterdir() if ".tpk-" in item.name]
    if step == "copy":
        assert file.read_bytes() == before
    else:
        [copy] = copies
        assert copy.suffix == ".new"
        complete = copy.read_bytes()
        assert file.read_bytes() == {"open": b"", "half": complete[: len(complete) // 2]}.get(
            step, complete
        )
    # The next uninstall completes the file before it reads it.
    lines = list(_files.report(file))
    assert [deleted for deleted, _ in lines] == [True]
    if step != "copy":
        assert lines[0][1] == f"completed a change of {file} that was stopped"
        assert file.read_bytes() == complete
    clean(file)
    if step != "copy":
        assert file.read_bytes() == complete
    text = file.read_text(encoding="utf-8")
    assert "tokenpak" not in text.casefold()
    assert text.count("# My rules") == 50 if name == "AGENTS.md" else "mine" in text
    assert not [item for item in folder.iterdir() if ".tpk-" in item.name]
    if case == "hard link":
        assert other.read_bytes() == file.read_bytes()


def test_a_copy_does_not_replace_a_later_change_of_the_user(tmp_path, monkeypatch):
    monkeypatch.setattr("tokenpak.core._parts._REST_SECONDS", 0.0)
    path = tmp_path / "hooks.json"
    copy = tmp_path / ".hooks.json.tpk-2147483646-abcd1234.new"
    copy.write_bytes(b"new text")
    for text in (b"mine", b"new text and mine", b"NEW"):
        path.write_bytes(text)
        [(deleted, line)] = _files.report(path)
        assert not deleted and line.startswith(f"left {copy}: a TokenPak command that was stopped")
        assert path.read_bytes() == text and copy.read_bytes() == b"new text"
    path.unlink()
    assert [deleted for deleted, _ in _files.report(path)] == [False] and copy.exists()


@pytest.mark.parametrize("case", ["later", "earlier", "at the time of the write"])
@pytest.mark.parametrize("text", [b"", b"first\n", b"first\nsec"])
def test_a_deletion_of_the_user_is_not_undone(tmp_path, monkeypatch, text, case):
    """A shorter text can be a stopped write or a change of the user: only its time says it."""
    monkeypatch.setattr("tokenpak.core._parts._REST_SECONDS", 0.0)
    path = tmp_path / "AGENTS.md"
    copy = tmp_path / ".AGENTS.md.tpk-2147483646-abcd1234.new"
    path.write_bytes(text)
    copy.write_bytes(b"first\nsecond\n")
    now = time.time_ns()
    os.utime(copy, ns=(now, now))
    after = {"later": 11, "earlier": -1}.get(case, 1) * 1_000_000_000
    os.utime(path, ns=(now + after, now + after))
    [(done, line)] = _files.report(path)
    if case == "at the time of the write":
        assert done and path.read_bytes() == b"first\nsecond\n" and not copy.exists()
    else:
        assert not done and line.startswith(f"left {copy}: a TokenPak command that was stopped")
        assert path.read_bytes() == text and copy.read_bytes() == b"first\nsecond\n"


def test_the_copy_goes_directly_after_the_file_is_safe_on_the_disk(tmp_path, monkeypatch):
    path = tmp_path / "hooks.json"
    path.write_bytes(b"old")
    streams, open_streams = [], []
    real = _files._parts._fill
    monkeypatch.setattr(
        "tokenpak.core._parts._fill", lambda *args: (streams.append(args[0]), real(*args))
    )
    unlink = Path.unlink

    def gone(self, **options):
        if self.suffix == ".new":
            open_streams.append(not streams[-1].closed)
        unlink(self, **options)

    monkeypatch.setattr(Path, "unlink", gone)
    _files._parts.write_in_place(path, b"new")
    assert open_streams == [True] and [item.name for item in tmp_path.iterdir()] == ["hooks.json"]


def test_the_copy_is_safe_on_the_disk_before_the_file_changes(tmp_path, monkeypatch):
    path = tmp_path / "hooks.json"
    path.write_bytes(b"old")
    steps = []

    def sync(number):
        folder = stat.S_ISDIR(os.fstat(number).st_mode)
        steps.append(("folder" if folder else "file", path.read_bytes()))

    monkeypatch.setattr("tokenpak.core._parts.os.fsync", sync)
    _files._parts.write_in_place(path, b"new")
    folder = [] if os.name == "nt" else [("folder", b"old")]
    assert steps == [("file", b"old"), *folder, ("file", b"new")]


@pytest.mark.parametrize("name", ["AGENTS.md", "hooks.json"])
@pytest.mark.parametrize("refused", [False, True], ids=["replace", "in place"])
def test_a_new_file_is_complete_or_has_a_complete_copy(tmp_path, monkeypatch, name, refused):
    """Up to 1.40 a stop in the first write left a part of the file, and nothing completed it."""
    monkeypatch.setattr("tokenpak.core._parts._REST_SECONDS", 0.0)
    install = {
        "AGENTS.md": lambda: agents_md._install_agents_md(codex_home=tmp_path),
        "hooks.json": lambda: hooks._install_hooks(codex_home=tmp_path),
    }[name]
    real, replace, writes = _files._parts._fill, os.replace, []

    class Stopped(BaseException):
        pass

    def stop(stream, data):
        writes.append(stream)
        if len(writes) == (3 if refused else 1):  # The two copies, and then the file itself.
            stream.write(data[: len(data) // 2])
            stream.flush()
            raise Stopped
        real(stream, data)

    def busy(part, target):
        if refused:
            raise OSError(errno.EBUSY, "Device or resource busy")
        replace(part, target)

    path = tmp_path / name
    with monkeypatch.context() as patch:
        patch.setattr("tokenpak.core._parts._fill", stop)
        patch.setattr(os, "replace", busy)
        with pytest.raises(Stopped):
            install()
    copies = [item for item in tmp_path.iterdir() if ".tpk-" in item.name]
    if refused:
        [copy] = copies
        assert copy.suffix == ".new" and copy.read_bytes().startswith(path.read_bytes())
    else:
        assert not path.exists() and not copies
    install()
    complete = path.read_bytes()
    path.unlink()
    install()
    assert path.read_bytes() == complete
    assert [item.name for item in tmp_path.iterdir()] == [name]
    if os.name != "nt":
        mask = os.umask(0)
        os.umask(mask)
        assert stat.S_IMODE(path.stat().st_mode) == 0o666 & ~mask


def test_a_new_file_needs_its_folder(tmp_path):
    with pytest.raises(FileNotFoundError):
        _files.write_bytes(tmp_path / "none" / "hooks.json", b"new")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("place", ["copy", "open", "file"])
def test_an_error_in_a_write_into_the_file(tmp_path, monkeypatch, place):
    """Without a complete copy, the file stays as it is."""
    path = tmp_path / "hooks.json"
    path.write_bytes(b"old")
    os.link(path, tmp_path / "other.json")
    calls = []

    def fail(stream, data):
        calls.append(data)
        if len(calls) == (1 if place == "copy" else 2):
            stream.write(data[:1])
            raise OSError(errno.ENOSPC, "No space left on device")
        stream.write(data)

    def denied(name, mode):
        if mode == "wb" and name == path:
            raise PermissionError(errno.EACCES, "Permission denied")
        return open(name, mode)

    if place == "open":
        monkeypatch.setattr("tokenpak.core._parts.open", denied, raising=False)
    else:
        monkeypatch.setattr("tokenpak.core._parts._fill", fail)
    with pytest.raises(OSError) as error:
        _files.write_bytes(path, b"new")
    copies = [item for item in tmp_path.iterdir() if ".tpk-" in item.name]
    if place == "file":
        assert copies[0].read_bytes() == b"new" and str(copies[0]) in str(error.value)
    else:
        assert path.read_bytes() == b"old" and not copies


@pytest.mark.skipif(
    os.name == "nt" or getattr(os, "geteuid", int)() == 0, reason="needs the rights of Linux"
)
def test_a_folder_that_takes_no_copy_keeps_the_file(tmp_path):
    folder = tmp_path / "home"
    folder.mkdir()
    path = folder / "hooks.json"
    path.write_bytes(b"old")
    folder.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            _files.write_bytes(path, b"new")
        assert path.read_bytes() == b"old"
    finally:
        folder.chmod(0o700)


def test_a_folder_without_a_place_for_the_new_file(tmp_path, monkeypatch):
    """For example ``hooks.json`` as a mount of its own in a container."""
    path = tmp_path / "hooks.json"
    path.write_text("old")

    def busy(part, _target):
        assert os.path.exists(part)
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(_files.os, "replace", busy)
    _files.write_text(path, "new")
    assert path.read_text() == "new"
    assert [item.name for item in tmp_path.iterdir()] == ["hooks.json"]


@pytest.mark.skipif(os.name == "nt", reason="the rights of Linux and macOS")
def test_the_rights_and_the_link_stay(tmp_path):
    real, link = tmp_path / "real.json", tmp_path / "hooks.json"
    real.write_text("old")
    real.chmod(0o600)
    link.symlink_to(real)
    _files.write_text(link, "new")
    assert link.is_symlink() and real.read_text() == "new"
    assert real.stat().st_mode & 0o777 == 0o600
    real.chmod(0o400)
    if os.geteuid() != 0:
        with pytest.raises(PermissionError):
            _files.write_text(link, "again")
        assert real.read_text() == "new"


# ── The Codex program ────────────────────────────────────────────────────────


def test_the_codex_program_on_windows(windows, tmp_path, monkeypatch):
    npm = tmp_path / "npm"
    starter = npm / "codex.cmd"
    native = npm / (
        "node_modules/@openai/codex/node_modules/@openai/codex-win32-x64"
        "/vendor/x86_64-pc-windows-msvc/bin/codex.exe"
    )
    native.parent.mkdir(parents=True)
    work, bin_folder = tmp_path / "work", tmp_path / "bin"
    for folder in (work, bin_folder):
        folder.mkdir()
        for name in ("codex.exe", "codex.cmd"):
            (work / name).touch()  # Programs of a project are never used.
    monkeypatch.chdir(work)
    monkeypatch.setenv("APPDATA", str(tmp_path / "none"))
    for value in ("", ".", os.pathsep, f".{os.pathsep}{bin_folder}"):
        monkeypatch.setenv("PATH", value)
        missing = hooks._resolve_codex_cli({})
        assert os.path.isabs(missing) and not os.path.exists(missing)
    for path in (starter, native):
        path.touch()
    monkeypatch.setenv("PATH", f'.{os.pathsep}"{npm}"')
    assert Path(hooks._resolve_codex_cli({})) == native
    native.unlink()
    assert hooks._resolve_codex_cli({}) == str(starter)
    native.touch()
    monkeypatch.setenv("PATH", "")
    assert Path(hooks._resolve_codex_cli({"APPDATA": str(tmp_path)})) == native
    other = bin_folder / "codex.exe"
    other.touch()
    monkeypatch.setenv("PATH", str(bin_folder))
    assert hooks._resolve_codex_cli({"APPDATA": str(tmp_path)}) == str(other)
    assert hooks._resolve_codex_cli({"TOKENPAK_CODEX_BINARY": str(starter)}) == str(starter)
    assert hooks._resolve_codex_cli({"TOKENPAK_CODEX_BINARY": "gone"}) == str(other)


@pytest.mark.skipif(os.name == "nt", reason="the launcher starts codex from PATH there")
def test_the_codex_program_on_other_systems(monkeypatch):
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", "/opt/codex")
    assert hooks._resolve_codex_cli() == "codex"


# ── The doctor ───────────────────────────────────────────────────────────────


def test_the_doctor_finds_hooks_that_cannot_start(windows, home):
    path = hooks._install_hooks(codex_home=home)
    good = json.loads(path.read_text(encoding="utf-8"))
    ok, text = doctor.check_hooks_json()
    assert ok is True and all(event in text for event in EVENTS)
    for event in EVENTS:
        broken = {"hooks": {**good["hooks"], event: [group(STALE.format("stop"))]}}
        path.write_text(json.dumps(broken), encoding="utf-8")
        ok, text = doctor.check_hooks_json()
        assert ok is False
        assert event in text and "WSL" in text and "tokenpak codex --install-only" in text
        del broken["hooks"][event]
        path.write_text(json.dumps(broken), encoding="utf-8")
        assert doctor.check_hooks_json() == (
            False,
            f"no tokenpak hook for {event} (run `tokenpak codex --install-only`)",
        )


@pytest.mark.parametrize("content", [b"{", b"[]", b'{"hooks": []}', b"\xff\xfe", b"[" * 100_000])
def test_the_doctor_with_an_odd_file(home, content):
    (home / "hooks.json").write_bytes(content)
    assert doctor.check_hooks_json()[0] is False


# ── A file that nobody can read ──────────────────────────────────────────────


@pytest.fixture
def no_codex(monkeypatch):
    monkeypatch.setattr(mcp_config, "_codex_executable", lambda: None)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_the_uninstall_ends_with_an_error_if_it_cannot_remove_our_hooks(
    home, no_codex, capsys, encoding
):
    """A mistake of an editor, or the coding that the ``>`` of Windows PowerShell writes."""
    path = hooks._install_hooks(codex_home=home)
    path.write_bytes((path.read_text("utf-8") + "}\n").encode(encoding))
    before = path.read_bytes()
    assert uninstall._run_home(home) == 1
    assert path.read_bytes() == before
    said = capsys.readouterr().out
    assert "[!!] hooks.json: invalid JSON, leaving alone" in said
    assert f"{path} still has TokenPak hooks. Remove them by hand" in said


@pytest.mark.parametrize("windows", [True, False])
def test_each_command_that_we_write_is_found_in_a_damaged_file(home, no_codex, windows):
    for event, script in COMMANDS.items():
        text = json.dumps(hooks._hook_command(event, Path(script), windows=windows))
        (home / "hooks.json").write_text('{"command": ' + text, "utf-8")
        with pytest.raises(ValueError, match="still has TokenPak hooks"):
            uninstall.clean_hooks_json(home / "hooks.json")


COMMANDS = {
    "SessionStart": "/opt/my venv/tokenpak/companion/codex/hooks_session_start.sh",
    "UserPromptSubmit": "/opt/venv/tokenpak/companion/codex/hooks_pre_send.sh",
    "PreToolUse": "/opt/venv/tokenpak/companion/codex/hooks_pre_tool_use.sh",
    "PostToolUse": "C:\\venv\\tokenpak\\companion\\codex\\hooks_post_tool_use.sh",
    "Stop": "/opt/venv/tokenpak/companion/codex/hooks_stop.sh",
}


@pytest.mark.parametrize("last", ['"hooks": {}', '"hooks": []', '"hooks": {"Stop": []}'])
def test_hooks_that_a_second_name_hides_are_an_error(home, no_codex, capsys, last):
    """For example after a merge. Python reads only the last ``hooks``."""
    path = hooks._install_hooks(codex_home=home)
    path.write_text(path.read_text("utf-8").rstrip().removesuffix("}") + f", {last}}}\n", "utf-8")
    before = path.read_bytes()
    assert uninstall._run_home(home) == 1
    assert path.read_bytes() == before
    said = capsys.readouterr().out
    assert f"[!!] hooks.json: {path} stays as it is, with the TokenPak hooks" in said


@pytest.mark.parametrize("form", ["event", "group", "list", "root"])
def test_a_hook_at_a_wrong_place_is_an_error(home, no_codex, capsys, form):
    """The file is valid JSON, but an edit took a list away. The other hooks are removed."""
    path = hooks._install_hooks(codex_home=home)
    document = json.loads(path.read_text("utf-8"))
    (stop,) = document["hooks"]["Stop"]
    if form == "event":
        document["hooks"]["Stop"] = stop
    elif form == "group":
        document["hooks"]["Stop"] = stop["hooks"]
    elif form == "list":
        stop["hooks"] = stop["hooks"][0]
    else:
        document["hooks"] = [document["hooks"]]
    path.write_text(json.dumps(document), "utf-8")
    assert uninstall._run_home(home) == 1
    said = capsys.readouterr().out
    assert f"[!!] hooks.json: {path} still has a TokenPak hook at a place where" in said
    if form != "root":
        assert list(json.loads(path.read_text("utf-8"))["hooks"]) == ["Stop"]


@pytest.mark.parametrize("command", ["mine", "bash /work/tokenpak-examples/hooks_stop.sh"])
def test_a_hook_of_the_user_at_a_wrong_place_is_no_error(home, no_codex, command):
    path = put(home, {"Stop": group(command)})
    before = path.read_bytes()
    assert uninstall._run_home(home) is None
    assert path.read_bytes() == before


def test_a_second_name_without_our_hooks_is_no_error(home, no_codex):
    path = home / "hooks.json"
    path.write_text('{"hooks": {"Stop": [{"hooks": [%s]}]}, "hooks": {}}' % MINE, "utf-8")
    before = path.read_bytes()
    assert uninstall._run_home(home) is None
    assert path.read_bytes() == before


MINE = '{"type": "command", "command": "bash /work/tokenpak-examples/hooks_stop.sh"}'


@pytest.mark.parametrize("command", ["mine", "bash /work/tokenpak-examples/hooks_stop.sh"])
def test_a_file_that_nobody_can_read_without_our_hooks_is_no_error(home, no_codex, capsys, command):
    path = put(home, {"Stop": [group(command)]})
    path.write_bytes(path.read_bytes() + b"}\n")
    before = path.read_bytes()
    assert uninstall._run_home(home) is None  # Only the registration is not checked.
    assert path.read_bytes() == before
    assert "[—] hooks.json: invalid JSON, leaving alone" in capsys.readouterr().out

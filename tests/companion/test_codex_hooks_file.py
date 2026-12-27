# SPDX-License-Identifier: Apache-2.0
"""How TokenPak changes ``hooks.json`` and the other files that it shares with Codex."""

from __future__ import annotations

import errno
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from tokenpak.companion.codex import _files, agents_md, doctor, hooks, uninstall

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
    orca = entry(r"C:\tools\codex-hook.cmd")
    path = put(
        home,
        {
            "SessionStart": [group(STALE.format("session_start")), {"hooks": [orca]}],
            "UserPromptSubmit": [{"hooks": [orca, entry(STALE.format("pre_send")), orca]}],
            "PreToolUse": [{"matcher": "Bash", "hooks": [orca]}],
            "Notification": [{"hooks": [orca, {"type": "prompt", "prompt": "é"}]}],
        },
        description="mine",
    )
    before = json.loads(path.read_text(encoding="utf-8"))
    assert hooks._needs_windows_hook_refresh(path)
    hooks._install_hooks(codex_home=home, only_broken=True)
    after = json.loads(path.read_text(encoding="utf-8"))
    new = {event: hooks._TOKENPAK_HOOK_EVENTS[event]["hooks"][0] for event in EVENTS}
    assert after["description"] == "mine"
    assert after["hooks"]["SessionStart"] == [{"hooks": [new["SessionStart"]]}, {"hooks": [orca]}]
    assert after["hooks"]["UserPromptSubmit"] == [{"hooks": [orca, new["UserPromptSubmit"], orca]}]
    assert after["hooks"]["PreToolUse"] == [{"matcher": "Bash", "hooks": [orca]}]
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


@pytest.mark.parametrize(
    "text",
    [
        "",
        "# one line",
        '# a\u2028b\u0085c\n# d\n\nmodel = "a\u2028b"\n[x]\ny = 1\n',
        "#:schema https://example.com/schema.json\n[x]\ny = 1\n",
        "lists = [\n  [1],\n  [2],\n]\n[x]\ny = 1",
        'text = """\n[x]\n# no comment\n"""\n',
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

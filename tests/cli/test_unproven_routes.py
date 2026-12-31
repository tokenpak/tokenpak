# SPDX-License-Identifier: Apache-2.0
"""Aider and Continue routes that older releases wrote without a record.

A person decides about each one. Everything runs in a temporary home.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak import _offline_repair as repair
from tokenpak import _repair_routes as routes
from tokenpak.cli.commands import uninstall

URL = "http://localhost:8766"
AIDER = (
    b"# Keep \xc3\xa9 exactly\r\nmodel: sonnet   # mine\r\n"
    b"openai-api-base: http://localhost:8766/v1\r\n"
    b"\r\nanthropic-api-base: http://localhost:8766\r\n# end, no newline"
)
AIDER_CLEAN = "# Keep é exactly\r\nmodel: sonnet   # mine\r\n\r\n# end, no newline".encode()
MINE = {"title": "Mine", "provider": "openai", "model": "m", "apiBase": "https://gateway.invalid"}
KEYS = {
    "aider": ["openai-api-base", "anthropic-api-base"],
    "continue": ["tokenpak-sonnet", "tokenpak-opus", "tokenpak-gpt4o"],
}


def entries(url=URL):
    return [
        {
            "title": title,
            "provider": provider,
            "model": model,
            "apiBase": url + "/v1" * (provider == "openai"),
        }
        for title, provider, model in (
            ("tokenpak-sonnet", "anthropic", "claude-sonnet-4-6"),
            ("tokenpak-opus", "anthropic", "claude-opus-4-7"),
            ("tokenpak-gpt4o", "openai", "gpt-4o"),
        )
    ]


def continue_file(*models, **more):
    return json.dumps({"models": list(models), **more}, indent=2).encode()  # No last newline.


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("TOKENPAK_") or name.endswith(("_BASE_URL", "_API_BASE")):
            monkeypatch.delenv(name)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    home = tmp_path / "home"
    (home / ".continue").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("TOKENPAK_HOME", str(home / ".tpk"))
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "absent"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no running proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "none"))
    package = uninstall._installation.PackageCommand("pip", ("pip", "uninstall", "tokenpak"))
    monkeypatch.setattr(uninstall._installation, "removal_command", lambda: package)
    return home


@pytest.fixture
def person(monkeypatch):
    """A terminal. The answers, or the exceptions, come from a list."""

    def start(*answers):
        asked = []
        waiting = list(answers)

        def answer(prompt=""):
            asked.append(prompt)
            reply = waiting.pop(0)
            if callable(reply) and not isinstance(reply, type):
                reply = reply()
            if isinstance(reply, type):
                raise reply
            return reply

        for stream in ("stdin", "stdout"):
            monkeypatch.setattr(f"sys.{stream}.isatty", lambda: True, raising=False)
        monkeypatch.setattr("builtins.input", answer)
        return asked

    return start


def write(client, raw):
    path = repair._paths(client)[0]
    path.write_bytes(raw)
    return path


def backups(path):
    return sorted(path.parent.glob(path.name + ".bak.*"))


def report(out):
    return json.loads(out.strip().splitlines()[-1])["routes"]


RAW = {"aider": AIDER, "continue": continue_file(MINE, *entries(), customCommands=[])}


# --- Which entries are offered -------------------------------------------------


def written(client, raw):
    return [r.key for r in routes.local_routes(client, raw) if r.written]


@pytest.mark.parametrize("client", RAW)
def test_each_released_form_is_recognized(client):
    assert written(client, RAW[client]) == KEYS[client]
    # Releases 1.39.0 and 1.39.1 still wrote the same entries.
    for url in (URL, "http://127.0.0.1:9000", "http://localhost:9000/"):
        assert sorted(written(client, routes.installed(client, b"", url, 1))) == sorted(
            KEYS[client]
        )


@pytest.mark.parametrize(
    "raw",
    [
        b"openai-api-base: http://localhost:11434/v1\n",  # Another local program.
        b"openai-api-base: 'http://localhost:8766/v1'\n",
        b"openai-api-base: http://localhost:8766/v1  # mine\n",
        b"openai-api-base:  http://localhost:8766/v1\n",
        b"openai-api-base: http://localhost:8766\n",
        b"openai-api-base: http://localhost:8766/other/v1\n",
        b"openai-api-base: http://localhost:1/v1\nanthropic-api-base: http://localhost:2\n",
    ],
)
def test_other_aider_forms_are_only_reported(raw):
    found = routes.local_routes("aider", raw)
    assert found and not any(route.written for route in found)


@pytest.mark.parametrize("line", AIDER.split(b"\r\n")[2:5:2])
def test_one_line_is_only_reported_also_with_the_default_address(home, person, capsys, line):
    """The installer always wrote both lines."""
    path = write("aider", line + b"\n")
    person()
    assert repair.main(["--client", "aider"]) == 1
    (row,) = report(capsys.readouterr().out)
    assert row["status"] == "unverified" and "check line 1" in row["edit"][0]
    assert uninstall.run_uninstall(soft=True) == 0
    assert path.read_bytes() == line + b"\n" and not backups(path)


def test_other_continue_forms_are_only_reported():
    sonnet = entries()[0]
    for changed in (
        {**sonnet, "apiKey": "mine"},
        {**sonnet, "model": "other"},
        {**sonnet, "apiBase": URL + "/v1"},
        dict(reversed(sonnet.items())),
        {**MINE, "apiBase": URL},
    ):
        (route,) = routes.local_routes("continue", continue_file(changed))
        assert not route.written
    # Another local program, and a gateway of the user, are not even reported.
    for other in (MINE, {**MINE, "apiBase": "http://localhost:11434"}):
        assert routes.local_routes("continue", continue_file(other)) == []


# --- The bytes that stay ---------------------------------------------------------


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("indent", [None, 1, 2, "\t"])
@pytest.mark.parametrize("position", range(4))
def test_only_the_continue_entry_goes(newline, indent, position):
    others = [MINE, {**MINE, "title": "Zwölf"}, {**MINE, "title": "Three"}]
    models = others[:position] + [entries()[1]] + others[position:]
    data = {"a": [1.50, {}], "models": models, "z": "é"}

    def dump(value):
        separators = (",", ": ") if indent else (",", ":")
        text = json.dumps(value, indent=indent, separators=separators, ensure_ascii=False)
        return text.replace("\n", newline).encode()

    raw = dump(data)
    (route,) = routes.local_routes("continue", raw)
    assert routes.without_route("continue", raw, route) == dump({**data, "models": others})


# --- The question ------------------------------------------------------------------


@pytest.mark.parametrize("command", ["repair", "uninstall"])
@pytest.mark.parametrize("client", RAW)
def test_yes_to_each_entry_removes_only_them(home, person, capsys, command, client):
    path = write(client, RAW[client])
    asked = person(*["y"] * len(KEYS[client]))
    if command == "repair":
        assert repair.main(["--client", client]) == 0
        out = capsys.readouterr().out
        (row,) = report(out)
        assert (row["status"], row["changes"]) == ("removed", len(KEYS[client]))
        assert "it protects only requests that still go through it" in out
        assert ("unless the variable OPENAI_API_BASE names" in out) == (client == "aider")
    else:
        assert uninstall.run_uninstall(soft=True) == 0
        out = capsys.readouterr().out
        assert "cannot connect through this address" in out
    assert len(asked) == len(KEYS[client]) and all("[y/N]" in prompt for prompt in asked)
    assert out.count("TokenPak cannot prove that it wrote this.") == len(asked)
    assert out.count("directly to the provider, without limits by TokenPak") == len(asked)
    assert str(path) in out and all(f"Key:     {key} " in out for key in KEYS[client])
    if client == "aider":
        assert path.read_bytes() == AIDER_CLEAN
    else:
        # json.dumps gives the old file, so it also gives the file without the entries.
        assert path.read_bytes() == continue_file(MINE, customCommands=[])
    assert [b.read_bytes() for b in backups(path)][0] == RAW[client]
    assert len(backups(path)) == len(asked)


@pytest.mark.parametrize("answer", ["", "n", "yes please", "1", EOFError])
def test_no_is_the_default_and_the_report_says_what_to_edit(home, person, capsys, answer):
    path = write("aider", AIDER)
    person(answer, answer)
    assert repair.main(["--client", "aider"]) == 1
    (row,) = report(capsys.readouterr().out)
    assert row["edit"] == [
        "~/.aider.conf.yml: remove the line openai-api-base: http://localhost:8766/v1",
        "~/.aider.conf.yml: remove the line anthropic-api-base: http://localhost:8766",
    ]
    assert path.read_bytes() == AIDER and not backups(path)


def test_each_entry_has_its_own_answer(home, person, capsys):
    path = write("continue", RAW["continue"])
    person("n", "y", "n")
    assert repair.main(["--client", "continue"]) == 1
    (row,) = report(capsys.readouterr().out)
    assert row["changes"] == 1 and len(row["edit"]) == 2
    kept = entries()
    assert path.read_bytes() == continue_file(MINE, kept[0], kept[2], customCommands=[])


def test_the_effect_names_the_models_that_stay(home, person, capsys):
    write("continue", continue_file(*entries()[:2], selected="tokenpak-sonnet"))
    person("y", "n")
    repair.main(["--client", "continue"])
    out = capsys.readouterr().out
    assert "1 other model stays in this file, 1 with the same local port" in out
    assert "Another setting in this file still names" in out
    assert "No model stays in this file" in out


def test_the_effect_counts_only_models_with_the_same_port(home, person, capsys):
    other = {**MINE, "apiBase": "http://localhost:11434"}
    write("continue", continue_file(entries()[0], entries("http://localhost:9000")[1], other))
    person("n", "n")
    repair.main(["--client", "continue"])
    out = capsys.readouterr().out
    assert out.count("2 other models stay in this file, none with the same local port") == 2


def test_the_anthropic_question_does_not_contradict_itself(home, person, capsys):
    write("aider", AIDER)
    person("n", "n")
    repair.main(["--client", "aider"])
    question = capsys.readouterr().out.split("local route 2 of 2")[1]
    assert question.index("Aider does not start") < question.index("Aider can start again")
    assert "If you keep it, Aider still does not start." in question


@pytest.mark.parametrize("when", ["before the backup", "after the backup"])
@pytest.mark.parametrize("what", ["owner", "mode", "link"])
def test_owner_mode_and_link_are_checked_again(home, person, capsys, monkeypatch, what, when):
    from tokenpak.cli.commands import integrate

    path = write("aider", AIDER)
    real_check = repair._checked

    def check(target, **more):
        info = real_check(target, **more)
        if target != path or info is None:
            return info
        if what == "link":
            raise ValueError("Indirect or non-regular record")
        shown = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
        if what == "owner":
            shown["st_uid"] += 1
        else:
            shown["st_mode"] ^= stat.S_IWUSR
        return SimpleNamespace(**shown)

    def change():
        monkeypatch.setattr(repair, "_checked", check)
        return "y"

    if when == "after the backup":
        real_backup = integrate._create_timestamped_backup

        def backup(target):
            made = real_backup(target)
            change()
            return made

        monkeypatch.setattr(integrate, "_create_timestamped_backup", backup)
        person("y")
    else:
        person(change)
    assert repair.main(["--client", "aider"]) == 1
    assert "was not removed" in capsys.readouterr().out
    assert path.read_bytes() == AIDER
    assert len(backups(path)) == (when == "after the backup")


@pytest.mark.skipif(os.name == "nt", reason="POSIX owners")
def test_a_file_of_another_owner_is_only_reported(home, person, capsys, monkeypatch):
    path = write("aider", AIDER)
    owner = path.stat().st_uid
    monkeypatch.setattr(os, "geteuid", lambda: owner + 1)
    person()
    assert repair.main(["--client", "aider"]) == 1
    assert "belongs to another user" in report(capsys.readouterr().out)[0]["edit"][0]
    assert path.read_bytes() == AIDER and not backups(path)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_a_real_mode_change_during_the_question_stops_the_removal(home, person, capsys):
    path = write("aider", AIDER)

    def lock():
        path.chmod(0o444)
        return "y"

    person(lock)
    assert repair.main(["--client", "aider"]) == 1
    assert "permissions of the file changed" in capsys.readouterr().out
    assert path.read_bytes() == AIDER and stat.S_IMODE(path.stat().st_mode) == 0o444


@pytest.mark.skipif(os.name == "nt", reason="POSIX links")
def test_a_real_link_during_the_question_stops_the_removal(home, person, capsys):
    path = write("aider", AIDER)

    def link():
        path.symlink_to(path.rename(home / "real.yml"))
        return "y"

    person(link)
    assert repair.main(["--client", "aider"]) == 1
    assert "was not removed" in capsys.readouterr().out
    assert path.is_symlink() and path.read_bytes() == AIDER


@pytest.mark.parametrize("change", ["file", "record", "readonly_folder"])
def test_a_change_after_the_question_stops_the_removal(home, person, capsys, monkeypatch, change):
    path = write("aider", AIDER)

    def meanwhile():
        if change == "file":
            path.write_bytes(AIDER + b"\n")
        elif change == "record":
            repair._paths("aider")[1].write_bytes(b"{}")
        else:

            def refuse(*_args):
                raise PermissionError(13, "Permission denied")

            monkeypatch.setattr(
                "tokenpak.cli.commands.integrate._create_timestamped_backup", refuse
            )
        return "y"

    asked = person(meanwhile)
    assert repair.main(["--client", "aider"]) == 1
    (row,) = report(capsys.readouterr().out)
    assert "was not removed" in row["error"] and len(row["edit"]) == 2 and len(asked) == 1
    assert path.read_bytes() == AIDER + b"\n" * (change == "file")
    assert not backups(path)


def test_a_file_that_changes_during_the_write_stays(home, person, capsys, monkeypatch):
    from tokenpak.cli.commands import integrate

    path = write("aider", AIDER)
    real = integrate._create_timestamped_backup

    def backup_then_edit(target):
        made = real(target)
        path.write_bytes(b"model: other\n")
        return made

    monkeypatch.setattr(integrate, "_create_timestamped_backup", backup_then_edit)
    person("y")
    assert repair.main(["--client", "aider"]) == 1
    assert path.read_bytes() == b"model: other\n"
    assert "Another program changed the file" in report(capsys.readouterr().out)[0]["error"]


def test_ctrl_c_in_repair_ends_the_questions(home, person, capsys):
    for client in RAW:
        write(client, RAW[client])
    asked = person("y", KeyboardInterrupt)
    assert repair.main([]) == 1
    rows = {row["client"]: row for row in report(capsys.readouterr().out)}
    assert len(asked) == 2 and rows["aider"]["changes"] == 1 and rows["aider"]["cancelled"]
    assert len(rows["continue"]["edit"]) == 3
    assert repair._paths("continue")[0].read_bytes() == RAW["continue"]


# --- Nobody is asked -----------------------------------------------------------------


def test_repair_without_a_person_changes_nothing(home, monkeypatch, capsys):
    for client in RAW:
        write(client, RAW[client])
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("asked"))
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    assert repair.main([]) == 1
    rows = report(capsys.readouterr().out)
    assert [(row["status"], len(row["edit"])) for row in rows] == [
        ("unverified", 2),
        ("unverified", 3),
    ]
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("flags", [{"yes": True}, {"output_json": True}, {"dry_run": True}, {}])
def test_uninstall_without_an_answer_changes_no_route(home, person, monkeypatch, capsys, flags):
    path = write("aider", AIDER)
    if flags:
        person()  # A terminal, but any question fails the test.
    assert uninstall.run_uninstall(soft=True, **flags) == 0
    out = capsys.readouterr().out
    assert "remove the line openai-api-base: http://localhost:8766/v1" in out
    if flags.get("yes"):
        assert "--yes is no answer for these routes" in out
    assert path.read_bytes() == AIDER and not backups(path)


@pytest.mark.parametrize("kind", ["quoted", "flow", "read_only", "symlink", "hard_link", "json5"])
def test_what_cannot_be_edited_safely_is_only_reported(home, person, capsys, kind):
    client = "continue" if kind == "json5" else "aider"
    raw = {
        "quoted": b'openai-api-base: "http://localhost:8766/v1"\n',
        "flow": b"{openai-api-base: http://localhost:8766/v1}\n",
        "json5": b"// mine\n" + RAW["continue"],
    }.get(kind, AIDER)
    path = write(client, raw)
    if kind == "read_only":
        path.chmod(stat.S_IRUSR)
    if kind == "hard_link":
        os.link(path, home / "other")
    if kind == "symlink":
        real = path.rename(home / "real.yml")
        try:
            path.symlink_to(real)
        except OSError:
            pytest.skip("no right to make links")
    person()
    try:
        assert repair.main(["--client", client]) == 1
        assert report(capsys.readouterr().out)[0]["edit"]
        assert uninstall.run_uninstall(soft=True) == 0
        assert "To do by hand:" in capsys.readouterr().out
        assert path.read_bytes() == raw and not backups(path)
    finally:
        if kind == "read_only":
            path.chmod(stat.S_IRUSR | stat.S_IWUSR)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_the_file_mode_stays(home, person):
    path = write("aider", AIDER)
    path.chmod(0o644)
    person("y", "y")
    repair.main(["--client", "aider"])
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


@pytest.mark.parametrize("name", ["CI", "TOKENPAK_NONINTERACTIVE"])
def test_an_automated_run_is_not_asked(home, person, monkeypatch, capsys, name):
    path = write("aider", AIDER)
    monkeypatch.setenv(name, "1")
    person()
    assert repair.main(["--client", "aider"]) == 1
    assert len(report(capsys.readouterr().out)[0]["edit"]) == 2
    assert uninstall.run_uninstall(soft=True) == 0
    assert "TOKENPAK_NONINTERACTIVE" in capsys.readouterr().out
    assert path.read_bytes() == AIDER


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("stream", ["stdin", "stdout"])
def test_a_missing_stream_is_no_terminal(home, monkeypatch, stream, closed):
    path = write("aider", AIDER)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("asked"))
    broken = None
    if closed:
        broken = open(os.devnull)
        broken.close()
    with monkeypatch.context() as patch:
        patch.setattr(sys, stream, broken)
        assert not repair._interactive_menu_allowed()
        assert isinstance(uninstall._use_color(), bool)
        if stream == "stdin" or not closed:  # Nothing can print to a closed file.
            assert uninstall.run_uninstall() == 2
            assert uninstall.run_uninstall(hard=True) == 2
            assert uninstall.run_uninstall(soft=True, dry_run=True) == 0
            assert uninstall.run_uninstall(soft=True) == 0
            assert repair.main(["--client", "aider"]) == 1
    assert path.read_bytes() == AIDER


@pytest.mark.parametrize("exists", [True, False])
def test_a_home_behind_a_link_needs_a_file_for_a_step(home, monkeypatch, exists):
    def refuse(*_args):
        raise ValueError("Indirect location")

    monkeypatch.setattr(repair, "_checked_ancestors", refuse)
    if exists:
        (home / ".aider.conf.yml").write_bytes(AIDER)
    found = uninstall._find_local_routes()
    assert [item.client for item in found] == ["aider"] * exists


@pytest.mark.parametrize("output_json", [True, False])
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("fault", ["claude", "preserved"])
def test_another_fault_keeps_the_instructions(
    home, person, monkeypatch, capsys, fault, dry_run, output_json
):
    path = write("aider", AIDER)
    write("continue", RAW["continue"])
    if fault == "claude":
        settings = home / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text("[]")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(settings.parent))
    else:
        (home / "kept").touch()
        monkeypatch.setattr(
            "tokenpak.core.harness.list_preserved_harness_entries",
            lambda **_: [("codex", str(home / "kept"))],
        )
    person()
    code = uninstall.run_uninstall(soft=True, dry_run=dry_run, output_json=output_json)
    assert code == (0 if dry_run else 1)
    out = capsys.readouterr().out
    if output_json:
        (line,) = [x for x in json.loads(out)["operations"] if "Aider" in x["op"]]
        out = line["detail"]
    assert "remove the line openai-api-base: http://localhost:8766/v1" in out
    assert 'remove the entry "tokenpak-gpt4o"' in out
    assert path.read_bytes() == AIDER


# --- Uninstall ---------------------------------------------------------------------------


def test_uninstall_asks_before_it_changes_or_removes_anything(home, person, monkeypatch, capsys):
    path = write("aider", AIDER)
    steps = []
    monkeypatch.setattr(
        uninstall, "_unroute_settings", lambda: steps.append("claude") or ("noop", "")
    )
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: steps.append("proxy") or ("noop", ""))
    monkeypatch.setattr(uninstall, "_remove_package", lambda *_: steps.append("package"))

    def route():
        steps.append("route")
        return "y"

    person("y", route, route, "y")
    assert uninstall.run_uninstall(hard=True) == 0
    assert steps == ["route", "route", "claude", "proxy", "package"]
    assert path.read_bytes() == AIDER_CLEAN


def test_ctrl_c_in_uninstall_leaves_the_rest_as_it_was(home, person, monkeypatch, capsys):
    path = write("aider", AIDER)
    config = home / ".tpk" / "config.json"
    config.parent.mkdir()
    config.write_text("{}")
    for step in ("_unroute_settings", "_stop_proxy", "_remove_package"):
        monkeypatch.setattr(uninstall, step, lambda *_: pytest.fail("ran after Ctrl+C"))
    person("y", KeyboardInterrupt)
    assert uninstall.run_uninstall(hard=True) == 1
    assert "you stopped the uninstall" in capsys.readouterr().out
    assert path.read_bytes() == AIDER and config.exists()


def test_uninstall_does_not_ask_about_a_recorded_route(home, person, capsys):
    from tokenpak.cli.commands import integrate

    path = write("aider", b"model: mine\n")
    assert integrate._apply_aider(URL).ok
    before = path.read_bytes()
    person()
    assert uninstall.run_uninstall(soft=True) == 0
    assert "tokenpak integrate aider --revert" in capsys.readouterr().out
    assert path.read_bytes() == before


def test_uninstall_says_nothing_without_a_local_route(home, person, capsys):
    write("aider", b"openai-api-base: https://gateway.invalid/v1\n")
    write("continue", continue_file(MINE))
    person()
    assert uninstall.run_uninstall(soft=True) == 0
    assert "Aider" not in capsys.readouterr().out


def test_a_finished_repair_does_not_explain_a_later_route(home, person, capsys):
    """A record of a finished repair owns nothing, for example after a downgrade."""
    from tokenpak.cli.commands import integrate

    path = write("aider", b"model: mine\n")
    assert integrate._apply_aider(URL).ok
    assert repair._revert_owned("aider")
    path.write_bytes(AIDER)
    capsys.readouterr()
    person("y", "y")
    assert repair.main(["--client", "aider"]) == 0
    assert path.read_bytes() == AIDER_CLEAN

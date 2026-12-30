# SPDX-License-Identifier: Apache-2.0
"""The settings that Aider really has.

Aider 0.82.3, 0.86.1 and 0.86.2 stop with "unrecognized arguments" if their
settings have ``anthropic-api-base``. They read the Anthropic address from
``ANTHROPIC_API_BASE``, also from ``set-env``.
"""

from __future__ import annotations

import io
import json
import os
from argparse import Namespace
from pathlib import Path

import pytest
import yaml

from tokenpak import _offline_repair as repair
from tokenpak import _repair_routes as routes
from tokenpak.cli.commands import integrate

URL = "http://localhost:8766"
PRIOR = b"# mine\r\nmodel: sonnet  # keep\r\n"
OLD = b"openai-api-base: http://localhost:8766/v1\r\nanthropic-api-base: http://localhost:8766\r\n"


@pytest.fixture
def conf(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("TOKENPAK_") or name.endswith(("_BASE_URL", "_API_BASE")):
            monkeypatch.delenv(name)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    for name in ("HOME", "USERPROFILE", "APPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tpk"))
    path = tmp_path / ".aider.conf.yml"
    path.write_bytes(PRIOR)
    return path


def undo():
    args = Namespace(client="aider", apply=False, all=False, revert=True, proxy_url=URL)
    return integrate.run_integrate(args)


def old_install(conf, prior=PRIOR, url=URL):
    """What 1.39.1 left behind, with its receipt."""
    backup = conf.with_name(conf.name + ".bak.1000")
    backup.write_bytes(prior)
    applied = routes.installed("aider", prior, url, 1)
    conf.write_bytes(applied)
    receipt = repair._paths("aider")[1]
    if repair._LOCAL.fullmatch(url):
        record = repair._entry("aider", backup, url, applied, form=1)
    else:
        record = {
            "client": "aider",
            "version": 1,
            "state": "custom",
            "backup": backup.name,
            "before": repair._hash(prior),
            "after": repair._hash(applied),
        }
    receipt.write_bytes(repair._json(record))
    return applied


def check_new(conf, url=URL):
    settings = yaml.safe_load(conf.read_bytes())
    assert "anthropic-api-base" not in settings
    assert settings["openai-api-base"] == url.rstrip("/") + "/v1"
    assert f"ANTHROPIC_API_BASE={url}" in settings["set-env"]
    assert integrate._verify_aider(url)[0]


@pytest.mark.parametrize("url", [URL, "http://[::1]:9000", "https://gateway.invalid/x/"])
def test_a_new_installation_uses_settings_that_aider_has(conf, url):
    assert integrate._apply_aider(url).ok
    check_new(conf, url)
    assert not integrate._apply_aider(url).changes
    assert undo() == 0
    assert conf.read_bytes() == PRIOR


@pytest.mark.parametrize(
    "own", [b"set-env:\n- A=1\n- B=2\n", b"set-env:  # mine\n   # first\n   - A=1\nmodel: x\n"]
)
def test_other_variables_in_set_env_stay(conf, own):
    conf.write_bytes(own)
    assert integrate._apply_aider(URL).ok
    check_new(conf)
    assert "A=1" in yaml.safe_load(conf.read_bytes())["set-env"]
    conf.write_bytes(conf.read_bytes() + b"later: true\n")
    assert undo() == 0
    assert conf.read_bytes() == own + b"later: true\n"


@pytest.mark.parametrize(
    "own",
    [
        b"set-env: [A=1]\n",
        b"set-env: A=1\n",
        b"set-env:\n",
        b"set-env:\n  - ANTHROPIC_API_BASE=https://mine.invalid\n",
        b"set-env:\n  - OPENAI_API_BASE=https://mine.invalid\n",
    ],
)
def test_a_set_env_that_cannot_be_extended_changes_nothing(conf, own):
    conf.write_bytes(own)
    result = integrate._apply_aider(URL)
    assert not result.ok and "set-env" in result.summary and "mine.invalid" not in result.summary
    assert "Cannot apply" in integrate._preview_aider(URL)
    assert conf.read_bytes() == own and list(conf.parent.iterdir()) == [conf]


def test_an_undo_never_leaves_an_empty_set_env(conf):
    conf.write_bytes(b"set-env:\n  - A=1\n")
    assert integrate._apply_aider(URL).ok
    edited = conf.read_bytes().replace(b"  - A=1\n", b"")
    conf.write_bytes(edited)
    assert undo() == 1
    assert conf.read_bytes() == edited


# --- A file from an older release -----------------------------------------------------


@pytest.mark.parametrize("later", [b"", b"dark-mode: true\r\n"])
@pytest.mark.parametrize("url", [URL, "https://gateway.invalid"])
def test_apply_replaces_a_recorded_old_line(conf, url, later):
    old_install(conf, url=url)
    conf.write_bytes(conf.read_bytes() + later)
    assert not integrate._verify_aider(url)[0]
    before = conf.read_bytes()
    assert "Aider does not start" in integrate._preview_aider(url)
    assert conf.read_bytes() == before
    result = integrate._apply_aider(url)
    assert result.ok, (result.summary, result.error)
    check_new(conf, url)
    assert undo() == 0
    assert conf.read_bytes() == PRIOR + later


@pytest.mark.parametrize(
    "address,apply_url", [(URL, URL), (URL, "http://localhost:9000"), ("http://localhost:9", None)]
)
def test_apply_replaces_the_exact_old_form_without_a_record(conf, address, apply_url):
    old = PRIOR + OLD.replace(URL.encode(), address.encode())
    conf.write_bytes(old)
    assert "Undo gives you the older routes back" in integrate._preview_aider(apply_url or address)
    result = integrate._apply_aider(apply_url or address)
    assert result.ok
    check_new(conf, apply_url or address)
    (backup,) = conf.parent.glob(conf.name + ".bak.*")
    assert backup.read_bytes() == old
    assert f"The file with the older routes is in the backup {backup}" in result.summary
    assert undo() == 0
    assert conf.read_bytes() == old


@pytest.mark.parametrize("later", [b"", b"later: 1\n"])
@pytest.mark.parametrize(
    "old",
    [
        OLD.replace(b"\r", b""),
        b"anthropic-api-base: http://localhost:8766\nopenai-api-base: http://localhost:8766/v1\n",
        b"set-env:\n- A=1\n" + OLD.replace(b"\r", b""),
    ],
)
def test_undo_gives_the_older_routes_back_beside_later_changes(conf, old, later):
    conf.write_bytes(old)
    assert integrate._apply_aider(URL).ok
    assert integrate._apply_aider("http://localhost:9000").ok  # The first backup stays the base.
    check_new(conf, "http://localhost:9000")
    conf.write_bytes(conf.read_bytes() + later)
    assert undo() == 0
    assert conf.read_bytes() == old + later


def guided(monkeypatch, answer, client="aider", url="http://localhost:9000"):
    monkeypatch.setattr("sys.stdin", io.StringIO(answer))
    integration = next(i for i in integrate.INTEGRATIONS if i.key == client)
    return integrate._run_guided_form(integration, url)


@pytest.mark.parametrize("answer", ["\n", "n\n", ""])
def test_guided_form_shows_older_routes_and_keeps_them_by_default(
    conf, monkeypatch, capsys, answer
):
    conf.write_bytes(PRIOR + OLD)
    assert guided(monkeypatch, answer) == 0
    out = capsys.readouterr().out
    shown = "".join(f"    {line}\n" for line in OLD.decode().splitlines())
    assert f"cannot prove that it wrote them:\n{shown}\n" in out and "[y/N]" in out
    assert conf.read_bytes() == PRIOR + OLD and list(conf.parent.iterdir()) == [conf]


def test_guided_form_replaces_older_routes_after_yes(conf, monkeypatch):
    conf.write_bytes(PRIOR + OLD)
    assert guided(monkeypatch, "y\n") == 0
    check_new(conf, "http://localhost:9000")


def test_guided_form_refuses_older_routes_that_appear_after_the_question(conf, monkeypatch):
    def confirm(_):
        conf.write_bytes(PRIOR + OLD)
        return True

    monkeypatch.setattr(integrate, "_tty_confirm", confirm)
    assert guided(monkeypatch, "") == 1
    assert conf.read_bytes() == PRIOR + OLD and list(conf.parent.iterdir()) == [conf]


@pytest.mark.parametrize("recorded", [False, True])
def test_guided_form_without_unproven_routes_stays_as_it_was(conf, monkeypatch, capsys, recorded):
    if recorded:
        old_install(conf)
    assert guided(monkeypatch, "\n", url=URL) == 0
    out = capsys.readouterr().out
    assert "Apply configuration for Aider? [Y/n]" in out and "cannot prove" not in out
    check_new(conf)


def test_guided_form_never_replaces_continue_models_without_a_record(conf, monkeypatch):
    config = conf.parent / ".continue" / "config.json"
    config.parent.mkdir()
    raw = routes.installed("continue", b"", URL, 1)
    config.write_bytes(raw)
    assert guided(monkeypatch, "y\n", "continue") == 1
    assert config.read_bytes() == raw and list(config.parent.iterdir()) == [config]


def test_undo_does_not_write_an_older_route_that_the_user_wrote_again(conf):
    conf.write_bytes(OLD)
    assert integrate._apply_aider(URL).ok
    conf.write_bytes(conf.read_bytes() + b"anthropic-api-base: https://mine.invalid\r\n")
    assert undo() == 1
    assert conf.read_bytes().count(b"anthropic-api-base") == 1


@pytest.mark.parametrize("url", [URL, "https://gateway.invalid"])
@pytest.mark.parametrize("later", [b"", b"dark-mode: true\n"])
@pytest.mark.parametrize(
    "own",
    [
        b"set-env:\n  - >-\n    ANTHROPIC_API_BASE=https://mine.invalid\n",
        b"set-env:\n- ANTHROPIC_API_BASE=a\n- ANTHROPIC_API_BASE=b\n",
        b"v: &v\n- A=1\nset-env: *v\n",
    ],
)
def test_an_old_record_is_undone_whatever_set_env_has(conf, own, later, url):
    old_install(conf, own, url)
    conf.write_bytes(conf.read_bytes() + later)
    assert undo() == 0
    assert conf.read_bytes() == own + later


@pytest.mark.parametrize(
    "own",
    [
        b"set-env: &v\n  - A=1\nmodel: sonnet\n",
        b"set-env: !!seq\n- A=1\n",
        b"v: &v\n  - A=1\nset-env: *v\n",
        b'v: &v\n  - "ANTHROPIC_API_BASE=http://localhost:8766"\nset-env: *v\n',
    ],
)
def test_an_anchor_alias_or_tag_at_set_env_changes_nothing(conf, own):
    conf.write_bytes(own)
    result = integrate._apply_aider(URL)
    assert not result.ok
    assert "anchor, alias or tag" in result.summary or "selects an existing" in result.summary
    assert conf.read_bytes() == own and list(conf.parent.iterdir()) == [conf]
    with pytest.raises(ValueError, match="anchor, alias or tag"):
        routes.installed("aider", own, URL)


@pytest.mark.parametrize(
    "after", [b"a: [\n", b"model: y\n", b"model: x\nz: 1\n", b"model: x\nset-env:\n"]
)
def test_new_settings_that_change_more_are_refused(after):
    before = b"model: x\nset-env:\n  - ANTHROPIC_API_BASE=a\n"
    with pytest.raises(ValueError, match="change more"):
        routes._only_ours(before, after)
    assert routes._only_ours(before, b"model: x\n") == b"model: x\n"


@pytest.mark.parametrize(
    "line",
    [
        b"anthropic-api-base: https://mine.invalid\n",
        b"anthropic-api-base: http://localhost:8766  # mine\n",
        b"openai-api-base: http://localhost:7/v1\nanthropic-api-base: http://localhost:7\n",
        b"openai-api-base: https://mine.invalid/v1\nanthropic-api-base: http://localhost:8766\n",
    ],
)
def test_a_line_without_proof_stays_and_the_message_shows_a_way_out(conf, line):
    conf.write_bytes(line)
    result = integrate._apply_aider(URL)
    assert not result.ok and "Nothing was changed" in result.summary
    assert "mine.invalid" not in result.summary
    assert conf.read_bytes() == line and list(conf.parent.iterdir()) == [conf]


def test_an_edited_old_route_is_not_replaced(conf):
    old_install(conf)
    edited = conf.read_bytes().replace(b"/v1", b"/v2")
    conf.write_bytes(edited)
    before = {p: p.read_bytes() for p in conf.parent.iterdir()}
    result = integrate._apply_aider(URL)
    assert not result.ok and "tokenpak-repair --client aider" in result.summary
    assert {p: p.read_bytes() for p in conf.parent.iterdir()} == before


def test_old_receipts_can_still_be_repaired_and_undone(conf, capsys):
    old_install(conf)
    assert repair.main(["--client", "aider"]) == 0
    (row,) = json.loads(capsys.readouterr().out)["routes"]
    assert row["status"] == "preview" and row["changes"] == 2
    assert "Aider does not start" in row["note"] and "integrate aider --apply" in row["note"]
    assert repair.main(["--client", "aider", "--confirm", row["confirmation"]]) == 0
    assert conf.read_bytes() == PRIOR
    old_install(conf)
    assert undo() == 0 and conf.read_bytes() == PRIOR


def test_repair_reports_the_new_form_without_a_record(conf, capsys):
    """Every release that writes this form also writes a record, so it is not offered."""
    conf.write_bytes(b'set-env: ["ANTHROPIC_API_BASE=http://localhost:8766"]\n')
    assert repair.main(["--client", "aider"]) == 1
    (row,) = json.loads(capsys.readouterr().out)["routes"]
    assert "line 1, set-env" in row["edit"][0] and "note" not in row


def test_the_question_says_that_aider_does_not_start(conf, monkeypatch, capsys):
    conf.write_bytes(PRIOR + OLD)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    for stream in ("stdin", "stdout"):
        monkeypatch.setattr(f"sys.{stream}.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda *_: "")
    repair.main(["--client", "aider"])
    out = capsys.readouterr().out
    assert "If you keep it, Aider still does not start" in out
    assert "answer No and run `tokenpak integrate aider --apply`" in out

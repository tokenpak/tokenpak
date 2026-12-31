# SPDX-License-Identifier: Apache-2.0
"""The choice of footer widgets, what each widget says, and what a redraw may touch."""

from __future__ import annotations

import datetime
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.session_economics_fixtures import learning_payload
from tokenpak.companion import _footer
from tokenpak.companion.gemini import _statusline
from tokenpak.companion.hooks import windows_native
from tokenpak.core.contracts.session_economics import SessionEconomics
from tokenpak.core.runtime import update_pending
from tokenpak.status import _footer_config as config
from tokenpak.status import _footer_state as state
from tokenpak.status import snapshot, worker
from tokenpak.status._footer_engine import (
    WIDGET_REGISTRY,
    FooterInput,
    FooterLayout,
    LimitWindow,
    _cell_width,
    _clean_text,
    _clip,
    _finite_number,
    build_footer_model,
    render_text,
)

T0 = 1_797_645_000.0
BALANCED = config.PRESETS["balanced"]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """An empty home, and no choice in a variable."""
    folder = tmp_path / "tpk"
    folder.mkdir()
    for name in (config.ITEMS_ENV, config.PRESET_ENV, "COLUMNS", "TOKENPAK_COMPANION_BUDGET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOKENPAK_HOME", str(folder))
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(folder / "companion"))
    monkeypatch.setattr(config, "_cache", None)
    return folder


def save(home, **document):
    (home / "footer.json").write_text(json.dumps(document), encoding="utf-8")


def claude(**more):
    return {
        "session_id": "sess-1234-5678",
        "model": {"id": "claude-sonnet-4-6", "display_name": "Sonnet"},
        "context_window": {
            "context_window_size": 200_000,
            "used_percentage": 50,
            "current_usage": {
                "input_tokens": 10_000,
                "cache_read_input_tokens": 90_000,
                "cache_creation_input_tokens": 0,
                "output_tokens": 500,
            },
        },
        "cost": {"total_cost_usd": 0.25},
        **more,
    }


def draw(payload=None, client="claude", **more):
    more.setdefault("environ", {})
    return _footer.format_footer(payload or claude(), client=client, now_epoch=T0, **more)


# ── Which widgets are on ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "document,environ,source,items",
    [
        (None, {}, "default", BALANCED),
        ({}, {}, "default", BALANCED),
        ({"preset": "minimal"}, {}, "preset", config.PRESETS["minimal"]),
        ({"preset": "minimal", "items": ["guard", "context"]}, {}, "items", ("guard", "context")),
        (
            {"items": ["guard"], "clients": {"claude": {"preset": "all"}}},
            {},
            "clients.claude.preset",
            config.PRESETS["all"],
        ),
        (
            {"items": ["guard"], "clients": {"claude": {"preset": "all", "items": ["context"]}}},
            {},
            "clients.claude.items",
            ("context",),
        ),
        (
            {"clients": {"claude": {"items": ["context"]}}},
            {config.PRESET_ENV: " Minimal "},
            config.PRESET_ENV,
            config.PRESETS["minimal"],
        ),
        (
            {"items": ["context"]},
            {config.PRESET_ENV: "minimal", config.ITEMS_ENV: "cache-ttl, GUARD,cache-ttl,,x"},
            config.ITEMS_ENV,
            ("cache-ttl", "guard"),
        ),
        # An empty variable says nothing, `none` switches every widget off.
        (
            {"items": ["context"]},
            {config.ITEMS_ENV: "", config.PRESET_ENV: ""},
            "items",
            ("context",),
        ),
        ({"items": ["context"]}, {config.ITEMS_ENV: "none"}, config.ITEMS_ENV, ()),
        ({"items": []}, {}, "items", ()),
        ({"clients": {"claude": {"items": []}}, "preset": "all"}, {}, "clients.claude.items", ()),
        # What nobody can use does not count.
        ({"items": ["x"], "preset": "minimal"}, {}, "preset", config.PRESETS["minimal"]),
        ({"items": "context", "preset": "x"}, {}, "default", BALANCED),
        ({"items": [1, None, "context"], "clients": []}, {}, "items", ("context",)),
        ({"preset": ["all"], "clients": {"claude": "x", "codex": {}}}, {}, "default", BALANCED),
        ({"items": ["context"]}, {config.ITEMS_ENV: "x,y"}, "items", ("context",)),
        ({"items": ["context"]}, {config.PRESET_ENV: "x"}, "items", ("context",)),
        ({"clients": {"codex": {"items": ["context"]}}}, {}, "default", BALANCED),
        # A group stands for its widgets.
        ({"items": ["rate-limits"]}, {}, "items", ("rate-5h", "rate-7d", "rate-other")),
    ],
)
def test_the_first_usable_choice_counts(home, document, environ, source, items):
    if document is not None:
        save(home, **document)
    layout = config.resolve_layout("claude", environ)
    assert (layout.source, layout.items) == (source, items)


@pytest.mark.parametrize("client", ["antigravity", "gemini", "Gemini", "agy"])
@pytest.mark.parametrize("name", ["antigravity", "gemini", "agy"])
def test_antigravity_has_one_choice_for_all_of_its_names(home, client, name):
    save(home, clients={name: {"items": ["context"]}})
    assert config.resolve_layout(client, {}).items == ("context",)
    save(home, clients={name: {"items": ["guard"]}, "antigravity": {"items": ["context"]}})
    assert config.resolve_layout(client, {}).items == ("context",)
    assert config.resolve_layout("claude", {}).items == BALANCED


@pytest.mark.parametrize(
    "rows,expected",
    [
        ([["guard"], ["context"]], (("guard",), ("context",), ("cache-ttl",))),
        ([["guard"], ["@default"]], (("guard",), ("context", "cache-ttl"))),
        ([["@default", "guard"]], (("context", "cache-ttl", "guard"),)),
        ([["guard", "@default", "context"], ["@default"]], (("guard", "cache-ttl", "context"),)),
        # A row cannot switch a widget on, and no widget comes twice.
        ([["brand", "guard", "guard"], ["guard"]], (("guard",), ("context", "cache-ttl"))),
        ([[], "x", 5, [None, 3]], (("context", "cache-ttl", "guard"),)),
        ("x", (("context", "cache-ttl", "guard"),)),
    ],
)
def test_rows_place_the_widgets_that_are_on(home, rows, expected):
    save(home, items=["context", "cache-ttl", "guard"], clients={"claude": {"rows": rows}})
    assert config.resolve_layout("claude", {}).rows == expected
    assert config.resolve_layout("codex", {}).rows == (("context", "cache-ttl", "guard"),)


def test_rows_become_lines(home):
    save(home, items=["context", "session-cost"], rows=[["context"], ["@default"]])
    assert draw() == "context 50%\nsession $0.25"


def test_modes(home):
    save(
        home,
        items=["context", "guard", "brand", "rate-limits"],
        modes={"context": "alert", "guard": "alert", "brand": "alert", "rate-5h": "x"},
        clients={"claude": {"modes": {"guard": "always", "rate-limits": "always"}}},
    )
    modes = config.resolve_layout("claude", {}).modes
    # `brand` never warns, so `alert` would hide it for ever.
    assert modes == {
        "context": "alert",
        "guard": "always",
        "rate-5h": "always",
        "rate-7d": "always",
        "rate-other": "always",
    }
    limits = {"five_hour": {"used_percentage": 12}, "seven_day": {"used_percentage": 41.2}}
    assert draw(claude(rate_limits=limits)) == "TokenPak  5h 12%  7d 41%"
    full = claude(context_window={"used_percentage": 81})
    assert draw(full, "antigravity") == "context 81%  TokenPak"


def test_a_change_of_the_file_counts_at_the_next_redraw(home, monkeypatch):
    save(home, items=["context"])
    assert draw() == "context 50%"
    with monkeypatch.context() as patch:
        patch.setattr(config, "_parse", lambda _path: pytest.fail("read again"))
        assert draw() == "context 50%"
    save(home, items=["session-cost"])
    assert draw() == "session $0.25"


BROKEN = {
    "cut": b'{"items": ["context"',
    "list": b'["context"]',
    "encoding": b'{"items": ["\xff"]}',
    "version": b'{"schema_version": 2, "items": ["context"]}',
    "true": b'{"schema_version": true, "items": ["context"]}',
    "deep": b"[" * 60_000,
    "long": b'{"items": ["context"], "x": "' + b"x" * 70_000 + b'"}',
    "padded": b'{"items": ["context"]}' + b" " * 70_000,
    "empty": b"",
}


@pytest.mark.parametrize("name", BROKEN)
def test_a_redraw_survives_a_broken_file_and_leaves_it_alone(home, name):
    path = home / "footer.json"
    default = draw()
    path.write_bytes(BROKEN[name])
    assert draw() == default != ""
    with pytest.raises(config.FooterConfigError) as error:
        config.edit_config(lambda data: data.update(items=["context"]))
    assert "context" not in str(error.value)
    assert path.read_bytes() == BROKEN[name]


def test_a_short_read_error_does_not_last(home, monkeypatch):
    save(home, items=["context"])

    def busy(_path):
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(config, "_load", busy)
        assert draw().startswith("TokenPak")
        with pytest.raises(config.FooterConfigError, match="cannot be read"):
            config.edit_config(lambda data: data.update(preset="minimal"))
    assert draw() == "context 50%"


def test_a_change_of_the_same_size_counts(home):
    save(home, items=["model"])
    assert draw() == "Sonnet"
    before = (home / "footer.json").stat()
    save(home, items=["brand"])
    later = before.st_mtime_ns + 1_000_000_000
    os.utime(home / "footer.json", ns=(later, later))
    assert (home / "footer.json").stat().st_size == before.st_size
    assert draw() == "TokenPak"


def test_the_small_presets():
    assert config.PRESETS["minimal"] == (
        "context",
        "cache-ttl",
        "connection",
        "session-cost",
        "guard",
        "proxy-status",
    )
    assert " ".join(config.PRESETS["economics"]) == (
        "brand connection session-cost proxy-cost burn-rate runway forecast cache-hit cache-ttl"
        " cache-saved guard daily-budget advisory rate-5h rate-7d rate-other request-health"
        " proxy-status"
    )


def test_a_folder_in_place_of_the_file(home):
    (home / "footer.json").mkdir()
    assert draw().startswith("TokenPak  sess-123  context 50%")
    with pytest.raises(config.FooterConfigError, match="not a regular file"):
        config.edit_config(lambda data: None)


def test_a_mark_at_the_start_of_the_file(home):
    """Windows editors write one."""
    (home / "footer.json").write_bytes(b'\xef\xbb\xbf{"items": ["context"]}')
    assert draw() == "context 50%"


# ── A change of the file ────────────────────────────────────────────────────


def test_an_edit_keeps_everything_else(home):
    save(home, note="mine", clients={"codex": {"items": ["guard"]}})

    def change(data):
        data["clients"]["claude"] = {"items": ["context"], "modes": {"rate-limits": "always"}}

    path = config.edit_config(change)
    assert path == (home / "footer.json").resolve()
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "note": "mine",
        "clients": {
            "codex": {"items": ["guard"]},
            "claude": {"items": ["context"], "modes": {"rate-limits": "always"}},
        },
        "schema_version": 1,
    }
    assert draw() == "context 50%"


def test_an_edit_starts_a_home(home, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", str(home / "new"))
    config.edit_config(lambda data: data.update(preset="minimal"))
    written = json.loads((home / "new" / "footer.json").read_text(encoding="utf-8"))
    assert written == {"schema_version": 1, "preset": "minimal"}


@pytest.mark.parametrize(
    "change",
    [
        {"items": ["context", "x"]},
        {"items": "context"},
        {"items": [["context"]]},
        {"preset": "x"},
        {"preset": ["minimal"]},
        {"modes": {"x": "always"}},
        {"modes": {"brand": "alert"}},
        {"modes": {"guard": "never"}},
        {"modes": []},
        {"rows": [["x"]]},
        {"rows": ["context"]},
        {"rows": [["@default"], ["@default"]]},
        {"clients": []},
        {"clients": {"claude": []}},
        {"clients": {"claude": {"items": ["x"]}}},
        {"clients": {"Claude": {"items": ["context"]}}},
        {"schema_version": 2},
        {"note": "x" * 66_000},
        {"note": "\ud800"},  # Half a character. No file can have it.
    ],
)
def test_an_edit_refuses_what_a_redraw_would_ignore(home, change):
    save(home, items=["context"])
    before = (home / "footer.json").read_bytes()
    with pytest.raises(config.FooterConfigError):
        config.edit_config(lambda data: data.update(change))
    assert (home / "footer.json").read_bytes() == before


def test_an_edit_keeps_readable_text(home):
    # As escapes, it would have twice the size and be too large.
    (home / "footer.json").write_text(f'{{"note": "{"東" * 20_000}"}}', encoding="utf-8")
    config.edit_config(lambda data: data.update(items=["context"]))
    assert "東".encode() in (home / "footer.json").read_bytes()
    assert draw() == "context 50%"


@pytest.mark.parametrize("state_in,file_in", [(".tokenpak", ".tpk"), (".tpk", ".tokenpak")])
def test_an_edit_counts_with_two_homes(tmp_path, monkeypatch, state_in, file_in):
    """A redraw takes the file in ``.tpk`` first, also when the older home has the state."""
    monkeypatch.delenv("TOKENPAK_HOME")
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / "user"))
    for name in (".tpk", ".tokenpak"):
        (tmp_path / "user" / name).mkdir(parents=True)
    (tmp_path / "user" / state_in / "config.json").write_text("{}")
    save(tmp_path / "user" / file_in, note="mine", preset="all")
    config.edit_config(lambda data: data.update(preset="minimal"))
    config.edit_config(lambda data: data.update(items=["context"]))
    kept = {"note": "mine", "preset": "minimal", "items": ["context"], "schema_version": 1}
    assert config.read_config() == kept
    assert json.loads((tmp_path / "user" / ".tpk" / "footer.json").read_text()) == kept
    assert draw() == "context 50%"


def test_edits_at_the_same_time_all_count(home):
    def add(name):
        config.edit_config(lambda data: data.setdefault("clients", {}).update({name: {}}))

    names = [f"c{number}" for number in range(12)]
    threads = [threading.Thread(target=add, args=(name,)) for name in names]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sorted(config.read_config()["clients"]) == sorted(names)


def test_an_edit_waits_only_a_moment_for_another_one(home, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(config, "_LOCK_SECONDS", 0.1)
        with config._locked(home):
            with pytest.raises(config.FooterConfigError, match="busy"):
                config.edit_config(lambda data: data.update(preset="minimal"))
    config.edit_config(lambda data: data.update(preset="minimal"))


def test_a_failed_write_leaves_the_old_file(home, monkeypatch):
    save(home, items=["context"])

    def refuse(_source, _target):
        raise PermissionError(13, str(home))

    monkeypatch.setattr(config.os, "replace", refuse)
    with pytest.raises(config.FooterConfigError) as error:
        config.edit_config(lambda data: data.update(preset="minimal"))
    assert str(home) not in str(error.value)
    assert json.loads((home / "footer.json").read_text()) == {"items": ["context"]}
    assert not list(home.glob("*.tmp")) and not list(home.glob(".*.tmp"))


def test_a_linked_file_stays_a_link(home, tmp_path):
    real = tmp_path / "dotfiles.json"
    real.write_text('{"items": ["guard"]}')
    try:
        (home / "footer.json").symlink_to(real)
    except OSError:
        pytest.skip("this user cannot make links")
    config.edit_config(lambda data: data.update(items=["context"]))
    assert (home / "footer.json").is_symlink()
    assert json.loads(real.read_text())["items"] == ["context"]


def test_a_file_that_nobody_can_replace_leaves_no_others(home, tmp_path):
    """On Windows, a read-only file stays as it is."""
    draw(session_dir=tmp_path)
    (clock,) = tmp_path.glob("footer_clock_*")
    clock.chmod(0o444)
    for cost in (1, 2, 3):
        assert draw(claude(cost={"total_cost_usd": cost}), session_dir=tmp_path)
    assert not list(tmp_path.glob("*.tmp"))
    clock.chmod(0o600)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such rights")
def test_the_rights_of_the_file(home):
    path = config.edit_config(lambda data: None)
    assert path.stat().st_mode & 0o777 == 0o600
    path.chmod(0o640)
    config.edit_config(lambda data: None)
    assert path.stat().st_mode & 0o777 == 0o640


# ── An empty footer ─────────────────────────────────────────────────────────


def test_nothing_to_say_is_an_empty_footer(home):
    for choice in ("none", "guard", "guard,advisory,rate-limits,proxy-status,update-pending"):
        assert draw(environ={config.ITEMS_ENV: choice}) == ""
        assert draw(client="antigravity", environ={config.ITEMS_ENV: choice}) == ""


def test_an_empty_footer_prints_no_line(monkeypatch, capsys):
    monkeypatch.setenv(config.ITEMS_ENV, "none")
    assert windows_native.handle(claude(), "status") == 0
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(claude())))
    assert _statusline.main() == 0
    assert capsys.readouterr().out == ""
    monkeypatch.setenv(config.ITEMS_ENV, "context")
    windows_native.handle(claude(), "status")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(claude())))
    assert _statusline.main() == 0
    assert capsys.readouterr().out == "context 50%\n" * 2


# ── The width ───────────────────────────────────────────────────────────────


def test_a_narrow_footer_drops_whole_widgets(home):
    choice = {config.ITEMS_ENV: "session-cost,context,brand"}
    wide = "session $0.25  context 50%  TokenPak"
    expected = {36: wide, 35: "context 50%  TokenPak", 20: "TokenPak", 8: "TokenPak", 7: ""}
    for columns, text in expected.items():
        assert draw(max_columns=columns, environ=choice) == text
    # Both have the same priority.
    for pair, left in (("model,session-cost", "Sonnet"), ("session-cost,model", "session $0.25")):
        assert draw(max_columns=20, environ={config.ITEMS_ENV: pair}) == left
    # Without the name of the product there is nothing that always fits.
    assert draw(max_columns=8, environ={config.ITEMS_ENV: "session-cost,context"}) == ""


def test_the_width_counts_cells(home):
    payload = claude(model={"display_name": "東京モデル"})
    choice = {config.ITEMS_ENV: "model,brand"}
    assert _cell_width("東京モデル  TokenPak") == 20
    assert draw(payload, max_columns=20, environ=choice) == "東京モデル  TokenPak"
    assert draw(payload, max_columns=19, environ=choice) == "TokenPak"
    assert (_cell_width("e\u0301"), _cell_width("…")) == (1, 1)


@pytest.mark.parametrize("value,columns", [("40", 40), ("x", None), ("0", None), ("²", None)])
def test_the_width_from_the_variable(value, columns):
    assert draw(environ={"COLUMNS": value}) == draw(max_columns=columns)


def test_antigravity_gives_its_own_width(home):
    payload = claude(terminal_width=30)
    short = draw(payload, "antigravity", environ={config.PRESET_ENV: "balanced"})
    assert draw(payload, "antigravity") == short
    assert 0 < len(short) <= 30
    for choice in (
        {"modes": {"guard": "always"}},
        {"rows": [["context"], ["@default"]]},
        {"rows": [["session-cost", "@default"]]},
    ):
        save(home, **choice)
        assert all(len(line) <= 30 for line in draw(payload, "antigravity").splitlines())
    (home / "footer.json").unlink()
    for wrong in (0, -5, True, "30", None, 1.5):
        payload["terminal_width"] = wrong
        shown = draw(payload, "antigravity", environ={config.PRESET_ENV: "balanced"})
        assert shown == draw(payload, "antigravity")


# ── Text and numbers of the host ────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw,clean",
    [
        ("feature/x", "feature/x"),
        ("\x1b[31mred\x1b[0m", "red"),
        ("a\x1b]0;title\x07b", "a b"),
        ("a\x1b]8;;http://x\x1b\\link", "a link"),
        ("a\x9b31mb\x90q\x9cc", "a b c"),
        ("one\r\ntwo\tthree\x00", "one two three"),
        ("a | guard allow", "a guard allow"),
        ("safe\u202etxt.exe", "safe txt.exe"),
        ("x\ud800y", "x y"),
        ("\x1b[", ""),
        (None, ""),
        (5, ""),
    ],
)
def test_text_of_the_host(raw, clean):
    assert _clean_text(raw) == clean


def test_long_text_gets_shorter():
    assert _clip("abcdef", 6) == "abcdef"
    assert (_clip("abcdefg", 6), _clip("abcdefg", 6, keep_end=True)) == ("abcde…", "…cdefg")
    assert _clip("東東東東", 6) == "東東…"


NAN, INF, HUGE = float("nan"), float("inf"), 10**400
WRONG = [NAN, INF, -INF, HUGE, -HUGE, True, "1", [], {}, None, -5]


@pytest.mark.parametrize("wrong", WRONG, ids=lambda value: str(value)[:8])
@pytest.mark.parametrize("client", ["claude", "antigravity"])
def test_wrong_numbers_show_nothing(home, tmp_path, wrong, client):
    good = claude(
        rate_limits={
            "five_hour": {"used_percentage": 85, "resets_at": T0 + 60},
            "spend_limit": {"used_percentage": 120, "period": "daily"},
        },
        quota={"gemini-weekly": {"remaining_fraction": 0.1, "reset_in_seconds": 60}},
        workspace={"current_dir": str(tmp_path)},
        prompt_cache={"ttl": "1h"},
    )
    places = []

    def collect(node, path=()):
        for key, value in node.items():
            places.append((*path, key))
            if isinstance(value, dict):
                collect(value, (*path, key))

    collect(good)
    environ = {config.PRESET_ENV: "all"}
    assert "5h 85% (1m00s)" in draw(good, client, environ=environ, session_dir=tmp_path)
    assert len(places) > 20
    for path in places:
        payload = json.loads(json.dumps(good))
        node = payload
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = wrong
        text = draw(payload, client, environ=environ, session_dir=tmp_path)
        assert text.startswith("TokenPak"), path
        # The folder of the test has the name of the number in it.
        shown = " ".join(part for part in text.split("  ") if "wrong" not in part)
        assert not any(word in shown for word in ("nan", "inf", "-5")), path


def test_finite_numbers():
    assert [_finite_number(value) for value in WRONG[:-1]] == [None] * 10
    assert (_finite_number(5), _finite_number(0.5)) == (5.0, 0.5)


def test_times_that_no_calendar_has(home, tmp_path):
    environ = {"TOKENPAK_CACHE_TTL": "99999999999d"}
    assert "Hot" in draw(environ=environ)
    assert "Cache" in draw(client="antigravity", environ=environ)
    (tmp_path / "footer_clock_sess-1234-5678.json").write_text('{"last_cache_touch": 1e300}')
    assert "Hot" in draw(session_dir=tmp_path, environ={"TOKENPAK_CONNECTION": "api"})


# ── What each widget says ───────────────────────────────────────────────────


def economics(**parts):
    """A payload that the contract accepts, with some parts replaced."""
    data = learning_payload()
    for name, part in parts.items():
        data[name] = {**(data.get(name) or {}), **part}
        data[name].pop("reason", None)
    return SessionEconomics.from_dict(data).to_dict()


def estimate(value, unit=""):
    return {"state": "estimated", "value": value, "source": "test", "unit": unit}


def band(low, high, unit):
    return {"state": "estimated", "low": low, "high": high, "source": "test", "unit": unit}


NO_VALUE = {"state": "unavailable", "value": None}
NO_BAND = {"state": "unavailable", "low": None, "high": None}


def forecast(cost):
    return {
        "status": "available",
        "remaining_tokens_likely_50": band(120_000, 1_450_000, "tokens"),
        "remaining_tokens_ceiling_90": estimate(2_000_000, "tokens"),
        "remaining_cost_usd_likely_50": band(0.35, 1.2, "usd") if cost else NO_BAND,
        "remaining_cost_usd_ceiling_90": estimate(2, "usd") if cost else NO_VALUE,
        "expected_turns": band(1, 9, "turns"),
        "coverage": {"method": "m", "observed": 0.5, "history_n": 9, "drift_state": "stable"},
        "predicted_block_probability": NO_VALUE,
    }


def cost(**value):
    """A cost without prices. The contract allows no burn in dollars then."""
    no_burn = {"state": "unavailable", "value": None}
    return {"economics": economics(facts={"cost_usd": value}, state={"burn_usd_per_turn": no_burn})}


def usage(failed, total=3):
    return {
        "requests_observed": 1,
        "requests_total": total,
        "failed_requests": failed,
        "facts": learning_payload()["facts"],
    }


def limit(kind, used, label="5h", wait=None):
    resets_at = None if wait is None else T0 + wait
    return {"limits": (LimitWindow(kind, label, used, resets_at),)}


OTHERS = (
    LimitWindow("other", "a", 10.0),
    LimitWindow("other", "b\x1b[0m", 20.0),
    LimitWindow("5h", "5h", 90.0),
)

# Nobody should write these, but a file can contain them.
PLAN_COST = {"facts": {"cost_usd": {"state": "observed", "value": 1, "basis": "subscription"}}}
TOO_MANY = {"recorded_usage": {"failed_requests": 5, "requests_total": 3}}

# widget: (facts, text, warns)
SAID = {
    "brand": [({}, "TokenPak", False)],
    "session-id": [({"session_id": "abcdefghij"}, "abcdefgh", False)],
    "model": [
        ({"model": "Opus"}, "Opus", False),
        ({"model": "m" * 40}, "m" * 31 + "…", False),
        ({"model": "\x1b[0m"}, None, False),
    ],
    "cwd": [
        ({"cwd": "~/code"}, "~/code", False),
        ({"cwd": "/a/" + "b" * 50 + "/end"}, "…" + "b" * 35 + "/end", False),
    ],
    "git-branch": [({"git_branch": "main"}, "git main", False)],
    "context": [
        ({"context_percent": 79.4}, "context 79%", False),
        ({"context_percent": 80.0}, "context 80%", True),
        ({"context_percent": 101.0}, None, False),
    ],
    "long-context": [
        ({"context_tokens": 123_000, "context_window": 200_000}, "123k/200k tokens", False),
        (
            {"context_tokens": 200_001, "context_window": 250_000},
            "long context 200k/250k tokens",
            True,
        ),
        ({"over_200k": True}, "long context >200k tokens", True),
        # In a window of a million tokens, the flag of the host comes far too early.
        (
            {"context_tokens": 749_000, "context_window": 1_000_000, "over_200k": True},
            "749k/1.0M tokens",
            False,
        ),
        (
            {"context_tokens": 750_000, "context_window": 1_000_000},
            "long context 750k/1.0M tokens",
            True,
        ),
        ({"context_tokens": 999_600}, "long context 1.0M tokens", True),
        ({"context_tokens": 512}, "512 tokens", False),
    ],
    "cache-hit": [({"cache_hit_percent": 90.04}, "Cache 90.0%", False)],
    "cache-ttl": [
        ({"cache_touched_at": T0 - 10}, "Cache Hot 4m50s", False),
        ({"cache_touched_at": T0 - 200}, "Cache Warm 1m40s", True),
        ({"cache_touched_at": T0 - 300}, "Cache Expired", True),
        ({"cache_touched_at": T0, "cache_expired": True}, "Cache Expired", True),
        ({}, None, False),
    ],
    "connection": [
        ({"connection": "subscription"}, "Sub", False),
        ({"connection": "api", "connection_detail": "Bedrock"}, "API·Bedrock", False),
        ({"connection": "unknown", "cost_usd": 0.5}, "?", False),
        ({"connection": "unknown"}, None, False),
    ],
    "cache-saved": [
        ({"cache_saved_usd": 0.243}, "provider cache saved ~$0.24 last call", False),
        ({"cache_saved_usd": 0.0012}, "provider cache saved ~$0.0012 last call", False),
        ({"cache_saved_usd": 0.0}, None, False),
        ({"cache_saved_usd": -0.5}, None, False),
    ],
    "last-sent": [({"last_sent_at": T0}, f"last-sent {_footer.format_expiry_clock(T0)}", False)],
    "session-cost": [
        ({"cost_usd": 0.25}, "session $0.25", False),
        ({"cost_usd": 0.25, "turn_cost_usd": 0.05}, "session $0.25", False),
        ({"cost_usd": 0.25, "turn_cost_usd": 0.00005}, "session $0.25", False),
    ],
    "proxy-cost": [
        ({"economics": economics()}, "proxy ~$1.23", False),
        (
            cost(state="observed", value=0, basis="provider_bill", source="bill"),
            "proxy $0.00",
            False,
        ),
        (cost(state="no_data", value=None, basis="subscription"), None, False),
        ({"economics": PLAN_COST}, None, False),
    ],
    "burn-rate": [
        ({"economics": economics()}, "burn ~$0.41/turn up", True),
        ({"economics": economics(state={"burn_slope": "flat"})}, "burn ~$0.41/turn", False),
        (
            {"economics": economics(state={"burn_usd_per_turn": NO_VALUE, "burn_slope": "down"})},
            "burn ~42k tokens/turn down",
            False,
        ),
        (
            {
                "economics": economics(
                    state={"burn_usd_per_turn": NO_VALUE, "burn_tokens_per_turn": NO_VALUE}
                )
            },
            None,
            False,
        ),
    ],
    "runway": [
        ({"economics": economics()}, "runway ~14 turns (context)", False),
        (
            {"economics": economics(runway={"turns": 1, "binding_constraint": "budget"})},
            "runway ~1 turn (budget)",
            True,
        ),
        (
            {"economics": economics(runway={"turns": 5, "binding_constraint": "rolling_cap"})},
            "runway ~5 turns (rolling cap)",
            True,
        ),
        (
            {
                "economics": economics(
                    runway={"status": "learning", "turns": None, "binding_constraint": "unknown"}
                )
            },
            None,
            False,
        ),
    ],
    "forecast": [
        ({"economics": economics()}, None, False),
        (
            {"economics": economics(forecast=forecast(cost=True))},
            "remain est $0.35-$1.20 (50%)",
            False,
        ),
        (
            {"economics": economics(forecast=forecast(cost=False))},
            "remain est 120k-1.4M tokens (50%)",
            False,
        ),
    ],
    "guard": [
        ({"guard_state": "allow"}, "guard allow", False),
        ({"guard_state": "amber"}, "guard amber", True),
        ({"guard_state": "soft_block"}, "guard soft_block", True),
        ({"guard_state": "hard_stop"}, "guard hard_stop", True),
        ({"guard_state": "unknown"}, None, False),
    ],
    "daily-budget": [
        ({"daily_spent_usd": 3.99, "daily_budget_usd": 5.0}, "today $3.99/$5.00", False),
        ({"daily_spent_usd": 4.0, "daily_budget_usd": 5.0}, "today $4.00/$5.00!", True),
        ({"daily_budget_usd": 5.0}, "cap $5.00/d", False),
        ({"daily_spent_usd": 4.0, "daily_budget_usd": 0.0}, None, False),
        ({"daily_spent_usd": 4.0}, None, False),
    ],
    "advisory": [({"advisory": "fresh recommended"}, "fresh recommended", True)],
    "rate-5h": [
        (limit("5h", 69.4), "5h 69%", False),
        (limit("5h", 70.0, wait=2400), "5h 70% (40m00s)", True),
        (limit("5h", 104.0, wait=-5), "5h 104%", True),
        (limit("7d", 90.0), None, False),
    ],
    "rate-7d": [
        (limit("7d", 41.2, "7d", 190_000), "7d 41% (2d04h)", False),
        (limit("7d", 90.0, "gemini-weekly"), "gemini-weekly 90%", True),
    ],
    "rate-other": [
        (limit("other", 120.0, "monthly spend"), "monthly spend 120%", True),
        ({"limits": OTHERS}, "b 20%", False),
    ],
    "request-health": [
        ({"economics": economics(recorded_usage=usage(0))}, "3 requests ok", False),
        ({"economics": economics(recorded_usage=usage(2))}, "2/3 requests failed", True),
        ({"economics": TOO_MANY}, None, False),
        ({"economics": economics()}, None, False),
    ],
    "proxy-status": [
        ({"routing": "direct"}, "proxy off", True),
        ({"routing": "proxy"}, "via proxy", False),
        ({"routing": "unknown"}, None, False),
    ],
    "recall": [({"memory_available": True}, "memory available", False)],
    "update-pending": [({"update_version": "1.38.0"}, "update 1.38.0 pending", True)],
}


@pytest.mark.parametrize(
    "widget,facts,text,alert",
    [(widget, *case) for widget, cases in SAID.items() for case in cases],
)
def test_the_text_of_a_widget(widget, facts, text, alert):
    data = FooterInput(now=T0, **facts)
    # Below 95 columns the expiry has no clock, which depends on the time zone here.
    always = build_footer_model(data, FooterLayout(((widget,),), {widget: "always"}), 94)
    assert render_text(always) == (text or "")
    assert [segment.is_alert for segment in always.segments] == ([alert] if text else [])
    quiet = build_footer_model(data, FooterLayout(((widget,),), {widget: "alert"}), 94)
    hidden = WIDGET_REGISTRY[widget].can_alert and not alert
    assert render_text(quiet) == ("" if hidden else text or "")


def test_every_widget_is_covered():
    # The badge comes into the presets together with the cache rules that it brings.
    assert set(SAID) == set(WIDGET_REGISTRY) == {*config.PRESETS["all"], "connection"}
    for widget, cases in SAID.items():
        assert WIDGET_REGISTRY[widget].can_alert == any(alert for _, _, alert in cases), widget
        # Without facts, only the name of the product is left.
        empty = build_footer_model(FooterInput(), FooterLayout(((widget,),), {widget: "always"}))
        assert render_text(empty) == ("TokenPak" if widget == "brand" else "")


def test_the_guide_names_every_widget_and_preset():
    guide = (Path(_footer.__file__).parent / "GUIDE.md").read_text(encoding="utf-8")
    table = guide.split("### Fields of the footer")[1].split("\n## ")[0]
    rows = [line.split("|") for line in table.splitlines() if line.startswith("| `")]
    assert {row[1].strip(" `"): row[2].strip() for row in rows} == {
        widget.id: widget.description + (" (only as a warning)" if widget.mode == "alert" else "")
        for widget in WIDGET_REGISTRY.values()
    }
    assert all(f"`{name}`" in table for name in (*config.PRESETS, *config.GROUPS, config.REST))


WRONG_ECONOMICS = [None, 5, "x", [], {"facts": 5, "state": [], "runway": "x", "forecast": None}]


@pytest.mark.parametrize("wrong", WRONG_ECONOMICS, ids=str)
def test_a_snapshot_that_breaks_the_contract(home, tmp_path, wrong):
    write_snapshot(tmp_path, wrong)
    assert draw(session_dir=tmp_path, environ={config.PRESET_ENV: "economics"}).startswith("Token")


@pytest.mark.parametrize("value", [*WRONG, 1.5], ids=lambda value: str(value)[:8])
def test_wrong_numbers_in_the_economics(value):
    data = economics(recorded_usage=usage(2), forecast=forecast(cost=True))
    layout = FooterLayout((("proxy-cost", "burn-rate", "runway", "forecast", "request-health"),))
    good = render_text(build_footer_model(FooterInput(economics=data), layout))
    assert good.count("  ") == 4
    for path in [
        ("facts", "cost_usd", "value"),
        ("state", "burn_usd_per_turn", "value"),
        ("state", "burn_tokens_per_turn", "value"),
        ("runway", "turns"),
        ("forecast", "remaining_cost_usd_likely_50", "low"),
        ("forecast", "remaining_cost_usd_likely_50", "high"),
        ("recorded_usage", "failed_requests"),
        ("recorded_usage", "requests_total"),
    ]:
        changed = json.loads(json.dumps(data))
        node = changed
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
        text = render_text(build_footer_model(FooterInput(economics=changed), layout))
        assert not any(word in text for word in ("nan", "inf", "-5", "True")), path


# ── The order and the words around the cache ────────────────────────────────


def test_the_default_footer_uses_the_same_order_with_a_send_time(home, tmp_path, monkeypatch):
    write_snapshot(tmp_path, economics(runway={"guard_state": "amber"}))
    monkeypatch.setenv(state.SESSION_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(state.time, "time", lambda: T0 - 60)
    state.record_last_sent(claude()["session_id"])
    state.record_budget_snapshot(tmp_path, daily_usd=4.2, budget_usd=5, now_epoch=T0)
    limits = {"five_hour": {"used_percentage": 85}, "seven_day": {"used_percentage": 99}}
    line = draw(
        claude(rate_limits=limits), session_dir=tmp_path, environ={"TOKENPAK_PROXY_OFFLINE": "1"}
    )
    words = [part.split(" ")[0] for part in line.split("  ")]
    assert words[:10] == "TokenPak sess-123 context Cache Hot last-sent Sub guard today 5h".split()


@pytest.mark.parametrize(
    "choice,start",
    [
        ("cache-hit,cache-ttl", "Cache 90.0%  Hot "),
        ("cache-ttl", "Cache Hot "),
        ("cache-ttl,cache-hit", "Cache Hot "),
        ("cache-hit,context,cache-ttl", "Cache 90.0%  context 50%  Cache Hot "),
    ],
)
def test_the_expiry_says_what_expires(choice, start):
    assert draw(environ={config.ITEMS_ENV: choice, "TOKENPAK_CONNECTION": "api"}).startswith(start)


def test_the_cache_clock_runs_while_no_widget_shows_it(home, tmp_path):
    hidden = {config.ITEMS_ENV: "none", "TOKENPAK_CONNECTION": "api"}
    shown = {config.ITEMS_ENV: "cache-ttl", "TOKENPAK_CONNECTION": "api"}

    def at(seconds, environ, tokens=10_000):
        payload = claude()
        payload["context_window"]["current_usage"]["input_tokens"] = tokens
        return _footer.format_footer(
            payload, environ=environ, session_dir=tmp_path, now_epoch=T0 + seconds, max_columns=80
        )

    assert at(0, hidden) == ""
    assert at(100, shown) == "Cache Hot ~3m20s"
    assert at(250, hidden, tokens=10_001) == ""
    assert at(260, shown, tokens=10_001) == "Cache Hot ~4m50s"


def test_a_session_that_goes_back_starts_a_new_turn(home, tmp_path):
    lines = [
        draw(
            claude(cost={"total_cost_usd": cost}),
            session_dir=tmp_path,
            environ={config.ITEMS_ENV: "session-cost"},
        )
        for cost in (1.0, 1.5, 0.5, 0.7)
    ]
    assert lines == [
        "session $1.00",
        "session $1.50",
        "session $0.50",
        "session $0.70",
    ]


# ── The snapshot of the status writer ───────────────────────────────────────


def test_a_new_answer_counts_more_than_an_old_status(home, tmp_path):
    """The proxy said that the cache is cold. The next answer warms it again."""

    def at(seconds, tokens):
        payload = claude()
        payload["context_window"]["current_usage"]["input_tokens"] = tokens
        environ = {config.ITEMS_ENV: "cache-ttl", "TOKENPAK_CONNECTION": "api"}
        return _footer.format_footer(
            payload, environ=environ, session_dir=tmp_path, now_epoch=T0 + seconds, max_columns=80
        )

    def cold(seconds, word="expired", **other):
        moment = datetime.datetime.fromtimestamp(T0 + seconds, datetime.timezone.utc)
        data = economics(state={"cache_state": word, "idle_seconds": NO_VALUE})
        data = {**data, "as_of": moment.isoformat(), **other}
        write_snapshot(tmp_path, data, written=T0 + seconds)

    assert at(0, 1) == "Cache Hot ~5m00s"
    cold(10)
    assert at(11, 1) == "Cache Expired"
    assert [at(seconds, 2) for seconds in (12, 13)] == ["Cache Hot 5m00s", "Cache Hot 4m59s"]
    cold(20, "warm")
    assert at(21, 2) == "Cache Hot 4m51s"
    cold(20, as_of=None)  # Nobody knows if this is from before the last answer.
    assert at(21, 2) == "Cache Hot 4m51s"
    cold(20)
    assert at(21, 2) == "Cache Expired"


def test_the_lifetime_that_the_proxy_saw(home, tmp_path):
    seen = {"cache_ttl_seconds": {"state": "observed", "value": 3600, "source": "test"}}
    write_snapshot(tmp_path, {"state": seen})
    choice = {config.ITEMS_ENV: "cache-ttl", "TOKENPAK_CONNECTION": "api"}
    assert draw(session_dir=tmp_path, environ=choice).startswith("Cache Hot 1h00m")
    # Antigravity has no documented cache window -> STOP rule keeps it unknown even with proxy TTL.
    assert draw(session_dir=tmp_path, client="antigravity", environ=choice) == "Cache unknown"
    assert draw(client="antigravity", session_dir=tmp_path / "x", environ=choice) == "Cache unknown"


def write_snapshot(folder, data, written=T0):
    (folder / "status").mkdir(exist_ok=True)
    document = {
        "session_id": "sess-1234-5678",
        "generated_at": written,
        "expires_at": written + snapshot.MAX_AGE,
        "session_economics": data,
    }
    path = folder / "status" / "sess-1234-5678.json"
    path.write_text(json.dumps(document), encoding="utf-8")


def test_the_last_snapshot_stays_until_the_writer_has_a_new_one(home, tmp_path):
    """The writer of an idle session writes every 30 seconds what is valid for 10."""
    write_snapshot(tmp_path, economics())

    def at(age):
        environ = {config.ITEMS_ENV: "runway"}
        return _footer.format_footer(
            claude(), environ=environ, session_dir=tmp_path, now_epoch=T0 + age
        )

    longest = worker.IDLE_REFRESH_SECONDS + worker.POLL_SECONDS
    for age in (0, 9, 11, 29, longest):
        assert at(age) == "runway ~14 turns (context)"
    assert at(snapshot.MAX_AGE + state.SNAPSHOT_GRACE_SECONDS + 1) == ""
    assert state.SNAPSHOT_GRACE_SECONDS <= worker.IDLE_REFRESH_SECONDS


def test_the_state_of_the_guard_comes_from_the_snapshot(home, tmp_path):
    choice = {config.ITEMS_ENV: "guard"}
    for guard, default in (("allow", ""), ("amber", "guard amber"), ("unknown", "")):
        write_snapshot(tmp_path, economics(runway={"guard_state": guard}))
        assert draw(session_dir=tmp_path, environ=choice) == default
    save(home, modes={"guard": "always"})
    write_snapshot(tmp_path, economics(runway={"guard_state": "allow"}))
    assert draw(session_dir=tmp_path, environ=choice) == "guard allow"


def test_a_budget_of_zero_is_not_a_missing_budget(home, tmp_path):
    environ = {"TOKENPAK_COMPANION_BUDGET": "5", config.ITEMS_ENV: "daily-budget"}
    assert draw(session_dir=tmp_path, environ=environ) == "cap $5.00/d"
    state.record_budget_snapshot(tmp_path, daily_usd=2, budget_usd=10, now_epoch=T0)
    assert draw(session_dir=tmp_path, environ=environ) == "today $2.00/$10.00"
    state.record_budget_snapshot(tmp_path, daily_usd=2, budget_usd=0, now_epoch=T0)
    assert draw(session_dir=tmp_path, environ=environ) == ""
    path = tmp_path / "footer_budget.json"
    data = json.loads(path.read_text())
    del data["budget_usd"]
    path.write_text(json.dumps(data))
    assert draw(session_dir=tmp_path, environ=environ) == "today $2.00/$5.00"
    path.write_text(json.dumps({**data, "date": "2020-01-01"}))
    assert draw(session_dir=tmp_path, environ=environ) == "cap $5.00/d"


# ── The limits of a plan ────────────────────────────────────────────────────

ALL_LIMITS = {config.ITEMS_ENV: "rate-limits"}


def test_the_limits_of_claude_code(home):
    save(home, modes={"rate-limits": "always"})
    limits = {
        "five_hour": {"used_percentage": 23.5, "resets_at": T0 + 3660},
        "seven_day": {"used_percentage": 41.2, "resets_at": T0 + 261_000},
        "spend_limit": {"used_percentage": 112.8, "period": "monthly"},
    }
    line = draw(claude(rate_limits=limits), environ=ALL_LIMITS)
    assert line == "5h 24% (1h01m)  7d 41% (3d00h)  monthly spend 113%"
    del limits["spend_limit"]["period"]
    assert draw(claude(rate_limits=limits), environ=ALL_LIMITS).endswith("  spend limit 113%")
    for wrong in (None, [], {"five_hour": 5, "seven_day": {}, "spend_limit": {"resets_at": 1}}):
        assert draw(claude(rate_limits=wrong), environ=ALL_LIMITS) == ""


def test_the_quota_of_antigravity(home):
    """The share that is left becomes the share that is used, under the bucket's own name."""
    save(home, modes={"rate-limits": "always"})
    buckets = {
        "gemini-weekly": {"remaining_fraction": 0.9378, "reset_in_seconds": 560_580},
        "other-weekly": {"remaining_fraction": 0.5, "reset_in_seconds": 3600},
        "gemini-5h": {"remaining_fraction": 0.4},
        "amount": {"remaining_amount": 3},
        "off": {"remaining_fraction": 0.0, "disabled": True},
        "wrong": {"remaining_fraction": 7},
        "text": "x",
    }
    line = draw(claude(quota=buckets), "antigravity", environ=ALL_LIMITS)
    assert line == "other-weekly 50% (1h00m)  gemini-5h 60%"
    del buckets["other-weekly"], buckets["gemini-5h"]
    line = draw(claude(quota=buckets), "antigravity", environ=ALL_LIMITS)
    assert line == "gemini-weekly 6% (6d11h)"
    # Claude Code has no such field, and Antigravity shows its quota itself.
    buckets["gemini-weekly"]["remaining_fraction"] = 0.0
    assert draw(claude(quota=buckets), environ=ALL_LIMITS) == ""
    (home / "footer.json").unlink()
    assert "weekly" not in draw(claude(quota=buckets), "antigravity")


def test_the_tokens_of_each_client(home):
    save(home, items=["long-context"], modes={"long-context": "always"})
    payload = claude(exceeds_200k_tokens=False)
    assert draw(payload) == draw(payload, "antigravity") == "100k/200k tokens"
    # Antigravity counts the answer too, and has the exact share.
    payload["context_window"]["used_percentage"] = 12.75
    assert (draw(payload), draw(payload, "antigravity")) == ("100k/200k tokens", "26k/200k tokens")
    del payload["context_window"]["current_usage"]
    payload["exceeds_200k_tokens"] = True
    assert draw(payload) == "long context >200k tokens"


@pytest.mark.parametrize(
    "environ,text",
    [
        ({}, ""),
        ({_footer.ROUTING_ENV_VAR: "proxy"}, "via proxy"),
        ({_footer.ROUTING_ENV_VAR: "direct"}, "proxy off"),
        ({_footer.ROUTING_ENV_VAR: "proxy", _footer.PROXY_OFFLINE_ENV_VAR: "1"}, "proxy off"),
        ({_footer.PROXY_OFFLINE_ENV_VAR: "0"}, ""),
    ],
)
def test_the_route_that_the_launcher_chose(home, environ, text):
    save(home, items=["proxy-status"], modes={"proxy-status": "always"})
    assert draw(environ=environ) == text


# ── Savings of the provider's cache ─────────────────────────────────────────


@pytest.mark.parametrize(
    "model,written,cache,saved",
    [
        # 3 USD input, 0.30 for a cache read, 3.75 and 6 for a cache write, for 1M tokens.
        ("claude-sonnet-4-6", 0, {}, "$0.24"),
        ("claude-sonnet-4-6", 100_000, {"ttl": "5m"}, "$0.17"),
        ("claude-sonnet-4-6", 50_000, {"ttl": "1h"}, "$0.09"),
        # Nobody says how long the written part lives, so the dearer price counts.
        ("claude-sonnet-4-6", 50_000, {}, "$0.09"),
        ("claude-sonnet-4-6", 100_000, {"ttl": "1h"}, None),  # It cost more than it saved.
        ("claude-sonnet-4-6[1m]", 0, {}, "$0.24"),
        ("my-own-model", 0, {}, None),
        ("", 0, {}, None),
        ("claude-opus-5-6", 0, {}, "$0.34"),
        # Not in the price list, which has models with almost the same name.
        ("claude-opus-5-99", 0, {}, None),
        ("claude-opus-4-7-fast", 0, {}, None),
    ],
)
def test_the_savings_of_the_cache_have_known_prices(model, written, cache, saved):
    payload = claude(model={"id": model}, prompt_cache=cache)
    payload["context_window"]["current_usage"]["cache_creation_input_tokens"] = written
    line = draw(payload, environ={config.ITEMS_ENV: "cache-saved"})
    assert line == (f"provider cache saved ~{saved} last call" if saved else "")


def test_a_long_prompt_has_its_own_price():
    """Haiku 5.5 costs five times as much above 100,000 tokens."""
    payload = claude(model={"id": "claude-haiku-5-5"})
    payload["context_window"]["current_usage"]["cache_read_input_tokens"] = 190_000
    line = draw(payload, environ={config.ITEMS_ENV: "cache-saved"})
    assert line == "provider cache saved ~$0.09 last call"


def test_no_cache_read_saves_nothing():
    payload = claude()
    payload["context_window"]["current_usage"]["cache_read_input_tokens"] = 0
    assert draw(payload, environ={config.ITEMS_ENV: "cache-saved"}) == ""


# ── Facts from local files ──────────────────────────────────────────────────


def make_repository(folder, head="ref: refs/heads/main\n"):
    (folder / ".git").mkdir(parents=True)
    (folder / ".git" / "HEAD").write_text(head)
    return folder


def test_the_branch_of_a_folder(tmp_path):
    root = make_repository(tmp_path / "repo")
    (root / "a" / "b").mkdir(parents=True)
    assert state.git_branch(str(root)) == state.git_branch(str(root / "a" / "b")) == "main"
    (root / ".git" / "HEAD").write_text("ref: refs/heads/feature/東\n", encoding="utf-8")
    assert state.git_branch(str(root)) == "feature/東"
    (root / ".git" / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n")
    assert state.git_branch(str(root)) == "@0123456"


def test_the_branch_of_a_linked_folder(tmp_path):
    """A work tree has an absolute path in `.git`, a submodule a relative one."""
    root = make_repository(tmp_path / "repo")
    linked = root / ".git" / "worktrees" / "w"
    linked.mkdir(parents=True)
    (linked / "HEAD").write_text("ref: refs/heads/side\n")
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / ".git").write_text(f"gitdir: {linked}\n", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / ".git").write_text("gitdir: ../.git/worktrees/w\n")
    assert state.git_branch(str(tmp_path / "w")) == state.git_branch(str(root / "sub")) == "side"
    for text in ("gitdir: ../missing\n", "../.git/worktrees/w\n", ""):
        (root / "sub" / ".git").write_text(text)
        assert state.git_branch(str(root / "sub")) == ""


@pytest.mark.parametrize(
    "head", ["", "x", "ref: refs/heads/.invalid", "ref: refs/tags/v1", "main", "a" * 5000, "ref:"]
)
def test_a_head_without_a_branch(tmp_path, head):
    assert state.git_branch(str(make_repository(tmp_path / "repo", head))) == ""


@pytest.mark.parametrize("head", [b"\xff\xfe", b"ref: refs/heads/" + b"a" * 5_000, None])
def test_a_repository_inside_another_one(tmp_path, head):
    """Without an answer for the inner one, the branch of the outer one would be wrong."""
    inner = make_repository(tmp_path / "repo") / "inner"
    make_repository(inner)
    if head is None:
        (inner / ".git" / "HEAD").unlink()
        (inner / ".git").rmdir()
        (inner / ".git").write_bytes(b"gitdir: \xff")
    else:
        (inner / ".git" / "HEAD").write_bytes(head)
    assert state.git_branch(str(inner)) == ""


@pytest.mark.parametrize("folder", ["", ".", "repo", "/no/such/folder", "x\0y"])
def test_a_folder_without_a_repository(tmp_path, monkeypatch, folder):
    make_repository(tmp_path / "repo")
    monkeypatch.chdir(tmp_path)  # A relative path is not the folder of the footer.
    assert state.git_branch(folder) == ""


def test_network_folders_are_not_touched(tmp_path, monkeypatch):
    """A folder on another computer can keep a redraw waiting."""
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / ".git").write_text("gitdir: //server/share/repo/.git/worktrees/w")
    read, touched = state._read_small, []
    with monkeypatch.context() as patch:
        patch.setattr(state, "_read_small", lambda *args: touched.append(args[0]) or read(*args))
        assert state.git_branch(str(tmp_path / "w")) == ""
    assert touched == [tmp_path / "w" / ".git"]
    monkeypatch.setattr(state, "_read_small", lambda *_args: pytest.fail("touched"))
    assert state.git_branch("//server/share/repo") == ""
    if os.name == "nt":
        assert state.git_branch(r"\\server\share\repo") == ""
        import ctypes

        monkeypatch.setattr(ctypes.windll.kernel32, "GetDriveTypeW", lambda _drive: 4)
        assert state.git_branch(str(tmp_path)) == ""


def test_the_branch_in_the_footer(tmp_path, monkeypatch):
    choice = {config.ITEMS_ENV: "git-branch"}
    root = make_repository(tmp_path / "repo")
    assert draw(claude(workspace={"current_dir": str(root)}), environ=choice) == "git main"
    assert draw(claude(cwd=str(root)), "antigravity", environ=choice) == "git main"
    # Claude Code names the branch of a session in its own work tree.
    assert draw(claude(worktree={"branch": "side"}), environ=choice) == "git side"
    monkeypatch.setattr(state, "git_branch", lambda _folder: pytest.fail("nobody wants it"))
    assert draw(claude(cwd=str(root)), environ={config.ITEMS_ENV: "context"}) == "context 50%"


def test_the_folder_in_the_footer(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "me"))
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "me"))

    def shown(folder):
        payload = claude(workspace={"current_dir": str(folder)})
        return draw(payload, environ={config.ITEMS_ENV: "cwd"})

    assert shown(tmp_path / "me" / "x") == "~" + os.sep + "x"
    assert shown(tmp_path / "me") == "~"
    assert "~" not in shown(tmp_path / "menu") and shown(tmp_path / "menu").endswith("menu")


def test_notes_and_updates(home, tmp_path, monkeypatch):
    choice = {config.ITEMS_ENV: "recall,update-pending"}
    with monkeypatch.context() as patch:
        # Its package is slow to load, and looks for the home folder of the user.
        patch.setitem(sys.modules, "tokenpak.core.runtime", None)
        assert draw(environ=choice) == ""

        def no_home(*_args):
            raise RuntimeError("Could not determine home directory.")

        patch.delenv("XDG_STATE_HOME")
        patch.setattr(Path, "home", no_home)
        patch.setattr(_footer._paths, "companion_file", no_home)
        assert draw(environ={config.ITEMS_ENV: "context,recall,update-pending"}) == "context 50%"
    assert draw(environ=choice) == ""
    (home / "companion").mkdir()
    (home / "companion" / "journal.db.nonempty").touch()
    stage_update("9999.0.1")
    assert draw(environ=choice) == "memory available  update 9999.0.1 pending"


@pytest.mark.parametrize("base", [None, "", "relative"])
def test_an_update_in_the_home_folder_of_the_user(tmp_path, monkeypatch, base):
    if base is None:
        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_STATE_HOME", base)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "me"))
    assert draw(environ={config.ITEMS_ENV: "update-pending"}) == ""
    stage_update("9999.0.1")
    assert draw(environ={config.ITEMS_ENV: "update-pending"}) == "update 9999.0.1 pending"


def stage_update(version):
    marker = update_pending.marker_path()
    marker.parent.mkdir(parents=True)
    document = {"schema": update_pending.MARKER_SCHEMA, "release": {"oss": version}}
    marker.write_text(json.dumps(document), encoding="utf-8")


# ── What a redraw may touch ─────────────────────────────────────────────────


@pytest.mark.parametrize("client", ["claude", "antigravity"])
def test_a_redraw_uses_no_network_database_or_program(home, tmp_path, monkeypatch, client):
    """It counts attempts, because a failure that somebody catches is also one."""
    attempts = []

    def count(name):
        def attempt(*_args, **_options):
            attempts.append(name)
            raise OSError(name)

        return attempt

    write_snapshot(tmp_path, economics(recorded_usage=usage(1), forecast=forecast(cost=True)))
    state.record_budget_snapshot(tmp_path, daily_usd=1, budget_usd=5, now_epoch=T0)
    (home / "companion").mkdir()
    (home / "companion" / "journal.db.nonempty").touch()
    for name in ("monitor.db", "companion/journal.db", "companion/budget.db"):
        sqlite3.connect(home / name).close()
    for name in ("connect", "connect_ex", "sendto", "bind"):
        monkeypatch.setattr(socket.socket, name, count(name))
    monkeypatch.setattr(socket, "getaddrinfo", count("getaddrinfo"))
    monkeypatch.setattr(socket, "create_connection", count("create_connection"))
    monkeypatch.setattr(sqlite3, "connect", count("sqlite3"))
    monkeypatch.setattr(subprocess, "Popen", count("Popen"))
    monkeypatch.setattr(os, "system", count("system"))
    stage_update("0.0.1")
    save(home, modes=dict.fromkeys(("guard", "rate-limits", "request-health"), "always"))
    root = make_repository(tmp_path / "repo")
    payload = claude(
        workspace={"current_dir": str(root)},
        rate_limits={"five_hour": {"used_percentage": 9}, "seven_day": {"used_percentage": 9}},
    )
    environ = {config.PRESET_ENV: "all", "COLUMNS": "999"}
    line = draw(payload, client, session_dir=tmp_path, environ=environ)
    for part in ("git main", "runway", "burn", "remain est", "memory available", "1/3 requests"):
        assert part in line
    assert attempts == []


def test_a_redraw_is_fast(home, tmp_path):
    """Much less than the second after which Claude Code starts the next one."""
    write_snapshot(tmp_path, economics())
    environ = {config.PRESET_ENV: "all"}
    draw(environ=environ, session_dir=tmp_path)
    start = time.perf_counter()
    for _ in range(20):
        draw(environ=environ, session_dir=tmp_path)
    assert (time.perf_counter() - start) / 20 < 0.25

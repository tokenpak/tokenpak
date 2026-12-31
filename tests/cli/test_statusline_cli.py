# SPDX-License-Identifier: Apache-2.0
"""Tests for ``tokenpak statusline`` CLI and cross-platform picker state machine (PR-C4b)."""

from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tokenpak import _cli_core
from tokenpak._formatting import _statusline_keys as keys
from tokenpak.cli.commands import statusline as sl
from tokenpak.status import _footer_config as cfg
from tokenpak.status import _footer_engine as eng


def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate every TokenPak home/config search path so tests never read real ~/.tpk."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    tpk = tmp_path / "tpk"
    tpk.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("TOKENPAK_HOME", str(tpk))
    monkeypatch.delenv("TOKENPAK_FOOTER_ITEMS", raising=False)
    monkeypatch.delenv("TOKENPAK_FOOTER_PRESET", raising=False)
    cfg._cache = None


def _run_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    argv: list[str],
    *,
    preserve_env: bool = False,
) -> tuple[int, str, str]:
    if not preserve_env:
        _isolate_home(monkeypatch, tmp_path)
    else:
        cfg._cache = None
    parser = _cli_core.build_parser()
    args = parser.parse_args(argv)
    out = io.StringIO()
    err = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("sys.stderr", err)
    rc = args.func(args)
    return int(rc if rc is not None else 0), out.getvalue(), err.getvalue()


def _sample_lines(out: str) -> tuple[str, str]:
    """Extract the rendered text AFTER the ``Subscription sample:`` and ``API sample:`` labels."""
    sub_line = ""
    api_line = ""
    for line in out.splitlines():
        if line.startswith("Subscription sample:"):
            sub_line = line.split(":", 1)[1].strip()
        elif line.startswith("API sample:"):
            api_line = line.split(":", 1)[1].strip()
    return sub_line, api_line


def test_list_includes_connection_widget_and_json_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rc, out, err = _run_cli(monkeypatch, tmp_path, ["statusline", "list", "--json"])
    assert rc == 0, err
    payload = json.loads(out)
    by_id = {w["id"]: w for w in payload["widgets"]}
    assert "connection" in by_id
    assert "Sub / API" in by_id["connection"]["description"]
    assert by_id["last-sent"]["enabled"] is True
    assert (
        by_id["cache-ttl"]["order"]
        < by_id["last-sent"]["order"]
        < by_id["connection"]["order"]
        < by_id["session-cost"]["order"]
    )
    assert "equivalent API cost" in by_id["session-cost"]["description"]
    assert payload["scope"] == "global"
    assert payload["client"] is None
    assert payload["source"] == "default"
    assert payload["presets"] == list(cfg.PRESETS.keys())


def test_list_canonicalizes_aliases_and_supports_gemini_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rc1, out1, _ = _run_cli(
        monkeypatch, tmp_path, ["statusline", "list", "--client", "gemini", "--json"]
    )
    rc2, out2, _ = _run_cli(
        monkeypatch, tmp_path, ["statusline", "list", "--client", "agy", "--json"]
    )
    rc3, out3, _ = _run_cli(
        monkeypatch, tmp_path, ["statusline", "list", "--client", "gemini-cli", "--json"]
    )
    assert rc1 == 0 and rc2 == 0 and rc3 == 0
    assert json.loads(out1)["client"] == "antigravity"
    assert json.loads(out2)["client"] == "antigravity"
    assert json.loads(out3)["client"] == "gemini-cli"


def test_client_and_width_flags_before_subcommand_are_preserved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """P1-1: ``statusline --client codex <subcmd>`` and ``--width 80 show`` must not be dropped."""
    _isolate_home(monkeypatch, tmp_path)
    rc, out, err = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "--client", "codex", "preset", "minimal"],
        preserve_env=True,
    )
    assert rc == 0, err
    assert "client 'codex'" in out
    doc = json.loads((tmp_path / "tpk" / "footer.json").read_text(encoding="utf-8"))
    assert "preset" not in doc  # Global scope untouched!
    assert doc["clients"]["codex"]["preset"] == "minimal"

    rc2, out2, err2 = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "--client", "codex", "enable", "brand"],
        preserve_env=True,
    )
    assert rc2 == 0, err2
    assert "client 'codex'" in out2
    doc2 = json.loads((tmp_path / "tpk" / "footer.json").read_text(encoding="utf-8"))
    assert "items" not in doc2  # Global scope still untouched!
    assert "brand" in doc2["clients"]["codex"]["items"]

    rc3, out3, err3 = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "--width", "80", "show"],
        preserve_env=True,
    )
    assert rc3 == 0, err3
    assert "width: 80" in out3
    sub_line, api_line = _sample_lines(out3)
    assert len(sub_line) <= 80
    assert len(api_line) <= 80


def test_show_respects_per_client_cache_rules_with_zero_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """P1-2: Each client's preview obeys C4d cache rules and never fabricates countdowns."""
    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_FOOTER_ITEMS", "connection,context,cache-ttl,session-cost")

    # 1. Claude Code: Sub shows reported 1h countdown (56m); API shows ~4m (never OpenAI >=30m)
    rc, out, err = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "show", "--client", "claude", "--width", "120"],
        preserve_env=True,
    )
    assert rc == 0, err
    sub_c, api_c = _sample_lines(out)
    assert "Sub" in sub_c and "56m" in sub_c
    assert "API" in api_c and "~4m" in api_c and "≥" not in api_c

    # 2. Codex: ChatGPT Sub shows "no documented expiry" (no countdown); API shows >=28m
    rc, out, err = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "show", "--client", "codex", "--width", "120"],
        preserve_env=True,
    )
    assert rc == 0, err
    sub_x, api_x = _sample_lines(out)
    assert "Sub" in sub_x and "no documented expiry" in sub_x and "til" not in sub_x
    assert "API" in api_x and "≥28m" in api_x

    # 3. Antigravity: both Sub and API show "unknown" (no fabricated countdown)
    rc, out, err = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "show", "--client", "antigravity", "--width", "120"],
        preserve_env=True,
    )
    assert rc == 0, err
    sub_a, api_a = _sample_lines(out)
    assert "Sub" in sub_a and "unknown" in sub_a and "til" not in sub_a
    assert "API" in api_a and "unknown" in api_a and "til" not in api_a

    # 4. Gemini CLI: Sub shows "unknown"; API shows "best effort" before 2027-01-12
    #    and ~>=4m (implied) on/after 2027-01-12.
    pre_cutoff = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc).timestamp()
    post_cutoff = datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc).timestamp()

    monkeypatch.setattr(sl.time, "time", lambda: pre_cutoff)
    rc, out, err = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "show", "--client", "gemini-cli", "--width", "120"],
        preserve_env=True,
    )
    assert rc == 0, err
    sub_g_pre, api_g_pre = _sample_lines(out)
    assert "Sub" in sub_g_pre and "unknown" in sub_g_pre and "til" not in sub_g_pre
    assert "API" in api_g_pre and "best effort" in api_g_pre and "til" not in api_g_pre

    monkeypatch.setattr(sl.time, "time", lambda: post_cutoff)
    rc, out, err = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "show", "--client", "gemini-cli", "--width", "120"],
        preserve_env=True,
    )
    assert rc == 0, err
    sub_g_post, api_g_post = _sample_lines(out)
    assert "Sub" in sub_g_post and "unknown" in sub_g_post
    assert "API" in api_g_post and "≥4m" in api_g_post and "implied" in api_g_post

    # Zero writes to TOKENPAK_HOME on preview.
    assert list((tmp_path / "tpk").iterdir()) == []


def test_global_scope_does_not_inherit_claude_client_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """P1-3: Global list and global picker must ignore ``clients.claude`` overrides."""
    _isolate_home(monkeypatch, tmp_path)
    footer_file = tmp_path / "tpk" / "footer.json"
    original = {"schema_version": 1, "clients": {"claude": {"preset": "minimal"}}}
    footer_file.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")

    # Global list reports default global source, never clients.claude.preset
    rc, out, err = _run_cli(
        monkeypatch, tmp_path, ["statusline", "list", "--json"], preserve_env=True
    )
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["scope"] == "global"
    assert payload["source"] == "default"
    enabled_ids = [
        w["id"]
        for w in sorted(
            (w for w in payload["widgets"] if w["enabled"]),
            key=lambda w: w["order"],
        )
    ]
    assert enabled_ids == list(cfg.PRESETS[cfg.DEFAULT_PRESET])

    # Pressing Enter with no changes in global picker leaves footer.json untouched
    actions = iter([keys.SAVE])
    buf = io.StringIO()
    rc2 = sl._run_interactive_picker(None, width=100, read_action=lambda: next(actions), out=buf)
    assert rc2 == 0
    after = json.loads(footer_file.read_text(encoding="utf-8"))
    assert after == original
    assert cfg.resolve_layout("codex").items == cfg.PRESETS[cfg.DEFAULT_PRESET]


def test_enable_disable_mode_order_preset_and_reset_roundtrip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    footer_file = tmp_path / "tpk" / "footer.json"

    rc, _, err = _run_cli(
        monkeypatch, tmp_path, ["statusline", "preset", "minimal"], preserve_env=True
    )
    assert rc == 0, err
    doc = json.loads(footer_file.read_text(encoding="utf-8"))
    assert doc["preset"] == "minimal"

    rc, _, err = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "enable", "connection", "rate-5h", "--mode", "always"],
        preserve_env=True,
    )
    assert rc == 0, err
    doc = json.loads(footer_file.read_text(encoding="utf-8"))
    assert "connection" in doc["items"]
    assert "rate-5h" in doc["items"]
    assert doc["modes"]["rate-5h"] == "always"

    rc, _, err = _run_cli(
        monkeypatch, tmp_path, ["statusline", "disable", "guard"], preserve_env=True
    )
    assert rc == 0, err
    doc = json.loads(footer_file.read_text(encoding="utf-8"))
    assert "guard" not in doc["items"]

    rc, _, err = _run_cli(
        monkeypatch, tmp_path, ["statusline", "mode", "guard", "alert"], preserve_env=True
    )
    assert rc == 0, err
    doc = json.loads(footer_file.read_text(encoding="utf-8"))
    assert doc["modes"]["guard"] == "alert"

    rc, _, err = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "order", "connection,context,cache-ttl"],
        preserve_env=True,
    )
    assert rc == 0, err
    doc = json.loads(footer_file.read_text(encoding="utf-8"))
    assert doc["items"] == ["connection", "context", "cache-ttl"]

    # Client-scoped edit preserves unrelated client configs.
    rc, _, err = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "preset", "economics", "--client", "codex"],
        preserve_env=True,
    )
    assert rc == 0, err
    rc, _, err = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "preset", "minimal", "--client", "claude"],
        preserve_env=True,
    )
    assert rc == 0, err
    doc = json.loads(footer_file.read_text(encoding="utf-8"))
    assert doc["clients"]["codex"]["preset"] == "economics"
    assert doc["clients"]["claude"]["preset"] == "minimal"

    # Resetting only claude preserves codex.
    rc, _, err = _run_cli(
        monkeypatch, tmp_path, ["statusline", "reset", "--client", "claude"], preserve_env=True
    )
    assert rc == 0, err
    doc = json.loads(footer_file.read_text(encoding="utf-8"))
    assert "claude" not in doc.get("clients", {})
    assert doc["clients"]["codex"]["preset"] == "economics"

    # Global reset clears all overrides.
    rc, _, err = _run_cli(monkeypatch, tmp_path, ["statusline", "reset"], preserve_env=True)
    assert rc == 0, err
    doc = json.loads(footer_file.read_text(encoding="utf-8"))
    assert "items" not in doc and "preset" not in doc and "clients" not in doc


def test_alias_tables_group_disable_malformed_modes_and_env_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Covers P2-2, P2-3, P2-5, P2-7, and error exit codes."""
    _isolate_home(monkeypatch, tmp_path)
    footer_file = tmp_path / "tpk" / "footer.json"

    # P2-3: alias table clients.gemini is read by edits and cleared by reset --client gemini
    footer_file.write_text(
        json.dumps({"schema_version": 1, "clients": {"gemini": {"preset": "minimal"}}}),
        encoding="utf-8",
    )
    rc, _, err = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "enable", "brand", "--client", "gemini"],
        preserve_env=True,
    )
    assert rc == 0, err
    doc = json.loads(footer_file.read_text(encoding="utf-8"))
    assert "gemini" not in doc["clients"]
    assert doc["clients"]["antigravity"]["items"] == [*cfg.PRESETS["minimal"], "brand"]

    # Resetting alias removes both canonical and alias keys
    footer_file.write_text(
        json.dumps({"schema_version": 1, "clients": {"gemini": {"preset": "minimal"}}}),
        encoding="utf-8",
    )
    rc, _, err = _run_cli(
        monkeypatch, tmp_path, ["statusline", "reset", "--client", "gemini"], preserve_env=True
    )
    assert rc == 0, err
    doc = json.loads(footer_file.read_text(encoding="utf-8"))
    assert "clients" not in doc

    # P2-5: disable rate-5h expands group name "rate-limits" in items
    footer_file.write_text(
        json.dumps({"schema_version": 1, "items": ["context", "rate-limits"]}),
        encoding="utf-8",
    )
    rc, _, err = _run_cli(
        monkeypatch, tmp_path, ["statusline", "disable", "rate-5h"], preserve_env=True
    )
    assert rc == 0, err
    doc = json.loads(footer_file.read_text(encoding="utf-8"))
    assert doc["items"] == ["context", "rate-7d", "rate-other"]

    # P2-2: malformed modes value returns exit 1 with FooterConfigError (no traceback)
    for bad_modes in ("alert", 5):
        footer_file.write_text(
            json.dumps({"schema_version": 1, "modes": bad_modes}),
            encoding="utf-8",
        )
        rc_e, _, err_e = _run_cli(
            monkeypatch,
            tmp_path,
            ["statusline", "enable", "guard", "--mode", "always"],
            preserve_env=True,
        )
        assert rc_e == 1 and "modes must be an object" in err_e
        rc_m, _, err_m = _run_cli(
            monkeypatch,
            tmp_path,
            ["statusline", "mode", "guard", "always"],
            preserve_env=True,
        )
        assert rc_m == 1 and "modes must be an object" in err_m

    # P2-7: env override emits warning on mutating write and does not pollute picker init
    footer_file.write_text(json.dumps({"schema_version": 1, "preset": "minimal"}), encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_FOOTER_ITEMS", "context,proxy-status")
    rc_w, _, err_w = _run_cli(
        monkeypatch, tmp_path, ["statusline", "preset", "balanced"], preserve_env=True
    )
    assert rc_w == 0
    assert "TOKENPAK_FOOTER_ITEMS" in err_w

    # Picker starts from file ("balanced"), NOT env ("context,proxy-status")
    footer_file.write_text(json.dumps({"schema_version": 1, "preset": "minimal"}), encoding="utf-8")
    actions = iter([keys.TOGGLE, keys.SAVE])
    buf = io.StringIO()
    rc_p = sl._run_interactive_picker(None, width=100, read_action=lambda: next(actions), out=buf)
    assert rc_p == 0
    doc_p = json.loads(footer_file.read_text(encoding="utf-8"))
    # Toggling cursor 0 ("context") off from "minimal" leaves the other 5 minimal items
    assert doc_p["items"] == list(cfg.PRESETS["minimal"][1:])


def test_invalid_inputs_and_config_io_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    tpk = tmp_path / "tpk"

    rc, _, err = _run_cli(
        monkeypatch, tmp_path, ["statusline", "enable", "no_such_widget"], preserve_env=True
    )
    assert rc == 2 and "Unknown widget ID" in err and "Valid widgets:" in err

    # connection does not support alert mode
    rc, _, err = _run_cli(
        monkeypatch, tmp_path, ["statusline", "mode", "connection", "alert"], preserve_env=True
    )
    assert rc == 2 and "do not support 'alert' mode" in err

    # Invalid client and non-positive widths (show and interactive)
    rc, _, err = _run_cli(
        monkeypatch,
        tmp_path,
        ["statusline", "list", "--client", "unknownclient"],
        preserve_env=True,
    )
    assert rc == 2 and "Unknown client" in err

    rc, _, err = _run_cli(
        monkeypatch, tmp_path, ["statusline", "show", "--width", "0"], preserve_env=True
    )
    assert rc == 2 and "positive integer" in err

    rc, _, err = _run_cli(monkeypatch, tmp_path, ["statusline", "--width", "0"], preserve_env=True)
    assert rc == 2 and "positive integer" in err
    assert sl._run_interactive_picker(None, width=0, read_action=lambda: keys.CANCEL) == 2
    assert list(tpk.iterdir()) == []

    # Corrupt/unreadable footer.json returns exit 1 cleanly
    (tpk / "footer.json").write_text("{not valid json", encoding="utf-8")
    rc, _, err = _run_cli(
        monkeypatch, tmp_path, ["statusline", "preset", "minimal"], preserve_env=True
    )
    assert rc == 1 and "not valid JSON" in err


def test_non_tty_bare_statusline_prints_summary_without_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_NONINTERACTIVE", "1")
    rc, out, err = _run_cli(monkeypatch, tmp_path, ["statusline"], preserve_env=True)
    assert rc == 0, err
    assert "TokenPak statusline (global" in out
    assert "Subcommands:" in out
    assert list((tmp_path / "tpk").iterdir()) == []


def test_picker_state_machine_first_press_mode_and_key_decoders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Windows extended keys
    assert keys.decode_windows_key("\xe0", lambda: "H") == keys.UP
    assert keys.decode_windows_key("\xe0", lambda: "P") == keys.DOWN
    assert keys.decode_windows_key("\xe0", lambda: "K") == keys.MOVE_UP
    assert keys.decode_windows_key("\xe0", lambda: "M") == keys.MOVE_DOWN
    # POSIX lone Escape cancels immediately (timeout returns b"")
    assert keys.decode_posix_escape(lambda _t: b"") == keys.CANCEL
    seq = iter([b"[", b"1", b";", b"2", b"A"])
    assert keys.decode_posix_escape(lambda _t: next(seq, b"")) == keys.MOVE_UP

    # P2-1: first 'm' press on alert-default widget ("guard") flips alert -> always immediately
    can_alert = {wid: w.can_alert for wid, w in eng.WIDGET_REGISTRY.items()}
    default_modes = {wid: w.mode for wid, w in eng.WIDGET_REGISTRY.items()}
    st = keys.make_picker_state(
        eng.WIDGET_REGISTRY.keys(),
        ["guard", "context"],
        {},
        can_alert,
        cfg.PRESETS,
        default_modes=default_modes,
    )
    assert st.current_id == "guard"
    assert default_modes["guard"] == "alert"
    keys.apply_action(st, keys.CYCLE_MODE)
    assert st.modes["guard"] == "always"
    assert "mode -> always" in st.status_note
    keys.apply_action(st, keys.CYCLE_MODE)
    assert st.modes["guard"] == "alert"
    assert "mode -> alert" in st.status_note

    # Interactive cancel writes nothing
    _isolate_home(monkeypatch, tmp_path)
    actions = iter([keys.DOWN, keys.TOGGLE, keys.CANCEL])
    buf = io.StringIO()
    rc = sl._run_interactive_picker(None, width=100, read_action=lambda: next(actions), out=buf)
    assert rc == 0
    assert "connection" in buf.getvalue()
    assert "Sub / API" in buf.getvalue()
    assert list((tmp_path / "tpk").iterdir()) == []

    # Interactive preset (first press -> minimal) + move cursor 0 down + save persists exact list
    actions_save = iter([keys.CYCLE_PRESET, keys.MOVE_DOWN, keys.SAVE])
    buf2 = io.StringIO()
    rc2 = sl._run_interactive_picker(
        "codex", width=100, read_action=lambda: next(actions_save), out=buf2
    )
    assert rc2 == 0
    assert "no documented expiry" in buf2.getvalue()
    saved = json.loads((tmp_path / "tpk" / "footer.json").read_text(encoding="utf-8"))
    expected = list(cfg.PRESETS["minimal"])
    expected[0], expected[1] = expected[1], expected[0]
    assert saved["clients"]["codex"]["items"] == expected


def test_statusline_module_declares_empty_public_all_and_no_companion_import() -> None:
    import ast

    assert sl.__all__ == []
    assert keys.__all__ == []
    tree = ast.parse(Path(sl.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("tokenpak.companion")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("tokenpak.companion")

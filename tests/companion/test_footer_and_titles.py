# SPDX-License-Identifier: Apache-2.0
"""Tests for the consistent companion footer (cache TTL + developer metrics)
and terminal window titles (📦 [Session Title]) across Claude, Gemini/Antigravity,
and Codex.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.session_economics_fixtures import learning_payload
from tokenpak.companion import _footer, _titles, launcher, windows_claude
from tokenpak.companion.codex import hook_runner as codex_hook_runner
from tokenpak.companion.codex import windows_launcher as codex_windows_launcher
from tokenpak.companion.gemini import _statusline as agy_statusline
from tokenpak.companion.gemini import _title as agy_title
from tokenpak.companion.gemini import hook_runner as gemini_hook_runner
from tokenpak.companion.hooks import pre_send, windows_native
from tokenpak.core.contracts.session_economics import SessionEconomics
from tokenpak.status import binding, display, snapshot


def _cached_payload(
    *,
    sid: str = "sess-cache-1",
    id_key: str = "session_id",
    used_pct: float = 28.0,
    input_tokens: int = 10000,
    cache_read: int = 90000,
    cache_create: int = 0,
    cost: float = 0.25,
    cost_key: str = "total_cost_usd",
    rate_limits: dict | None = None,
) -> dict:
    payload: dict = {
        id_key: sid,
        "context_window": {
            "used_percentage": used_pct,
            "current_usage": {
                "input_tokens": input_tokens,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_create,
            },
        },
        "cost": {cost_key: cost},
    }
    if rate_limits is not None:
        payload["rate_limits"] = rate_limits
    return payload


# ---------------------------------------------------------------------------
# Shared cache-expiry state machine and consistent footer formatting
# ---------------------------------------------------------------------------


class TestFooterCacheLifecycle:
    def test_parse_ttl_seconds(self):
        assert _footer.parse_ttl_seconds("5m") == 300.0
        assert _footer.parse_ttl_seconds("1h") == 3600.0
        assert _footer.parse_ttl_seconds("90s") == 90.0
        assert _footer.parse_ttl_seconds("600") == 600.0
        assert _footer.parse_ttl_seconds(1800) == 1800.0
        assert _footer.parse_ttl_seconds("invalid", default=300.0) == 300.0
        assert _footer.parse_ttl_seconds(-5, default=300.0) == 300.0
        assert _footer.parse_ttl_seconds(True, default=300.0) == 300.0

    def test_cache_tier_thresholds_5m_and_1h(self):
        # 5m TTL: >120s Hot, 1..120s Warm, <=0 Expired
        assert _footer.cache_tier(240.0, 300.0) == "Hot"
        assert _footer.cache_tier(121.0, 300.0) == "Hot"
        assert _footer.cache_tier(120.0, 300.0) == "Warm"
        assert _footer.cache_tier(5.0, 300.0) == "Warm"
        assert _footer.cache_tier(0.0, 300.0) == "Expired"
        assert _footer.cache_tier(-10.0, 300.0) == "Expired"

        # 1h TTL: >900s (15m) Hot, 1..900s Warm, <=0 Expired
        assert _footer.cache_tier(2400.0, 3600.0) == "Hot"
        assert _footer.cache_tier(901.0, 3600.0) == "Hot"
        assert _footer.cache_tier(900.0, 3600.0) == "Warm"
        assert _footer.cache_tier(60.0, 3600.0) == "Warm"
        assert _footer.cache_tier(0.0, 3600.0) == "Expired"

    def test_live_countdown_transitions_hot_warm_expired_and_resets_on_new_turn(self, tmp_path):
        t0 = 1_797_645_000.0
        p1 = _cached_payload(cost=0.10, cache_read=90000, input_tokens=10000)

        # Turn 1 observed at t0 (API connection -> 5m window with ~ fallback marker).
        api_env = {"TOKENPAK_CONNECTION": "api"}
        line0 = _footer.format_footer(
            p1, client="claude", environ=api_env, session_dir=tmp_path, now_epoch=t0
        )
        assert "TokenPak  sess-cac  context 28%  Cache 90.0%  Hot ~5m00s (til " in line0
        assert ")  API Session $0.10" in line0
        assert "(+$" not in line0

        # 45s later while idle (identical payload) -> timer ticks down live without resetting.
        line_hot = _footer.format_footer(
            p1, client="claude", environ=api_env, session_dir=tmp_path, now_epoch=t0 + 45
        )
        assert "Cache 90.0%  Hot ~4m15s (til " in line_hot

        # 200s later while idle -> 100s left -> transitions to Warm.
        line_warm = _footer.format_footer(
            p1, client="claude", environ=api_env, session_dir=tmp_path, now_epoch=t0 + 200
        )
        assert "Cache 90.0%  Warm ~1m40s (til " in line_warm

        # 305s later while idle -> Expired (cold start).
        line_exp = _footer.format_footer(
            p1, client="claude", environ=api_env, session_dir=tmp_path, now_epoch=t0 + 305
        )
        assert "Cache 90.0%  Expired (cold start)" in line_exp

        # New turn arrives at t0 + 310 with higher cost and new cache creation -> resets to Hot
        # and displays the new session total.
        p2 = _cached_payload(cost=0.18, cache_read=80000, cache_create=10000, input_tokens=10000)
        line_reset = _footer.format_footer(
            p2, client="claude", environ=api_env, session_dir=tmp_path, now_epoch=t0 + 310
        )
        assert "Cache 80.0%  Hot ~5m00s (til " in line_reset
        assert "API Session $0.18" in line_reset

    def test_cache_write_only_prefixes_cache_label_when_hit_pct_absent(self, tmp_path):
        t0 = 1_797_645_000.0
        p_create = _cached_payload(
            sid="sess-create-1",
            used_pct=12.0,
            input_tokens=5000,
            cache_read=0,
            cache_create=20000,
            cost=0.04,
        )
        line = _footer.format_footer(
            p_create,
            client="claude",
            environ={"TOKENPAK_CONNECTION": "api"},
            session_dir=tmp_path,
            now_epoch=t0,
        )
        assert "TokenPak  sess-cre  context 12%  Cache Hot ~5m00s (til " in line
        assert line.endswith("API Session $0.04")

    def test_claude_and_antigravity_stay_consistent(self, tmp_path):
        t0 = 1_797_645_000.0
        claude_dir = tmp_path / "claude"
        agy_dir = tmp_path / "agy"
        _footer.record_budget_snapshot(claude_dir, daily_usd=2.50, budget_usd=5.00, now_epoch=t0)
        _footer.record_budget_snapshot(agy_dir, daily_usd=2.50, budget_usd=5.00, now_epoch=t0)

        # 430,660 / (430,660 + 2,241) = 99.48% -> renders with 1 decimal place as 99.5%.
        claude_payload = _cached_payload(
            sid="abcd1234",
            id_key="session_id",
            cost_key="total_cost_usd",
            used_pct=87.0,
            input_tokens=2241,
            cache_read=430660,
        )
        agy_payload = _cached_payload(
            sid="abcd1234",
            id_key="conversation_id",
            cost_key="total_usd",
            used_pct=87.0,
            input_tokens=2241,
            cache_read=430660,
        )

        claude_line = _footer.format_footer(
            claude_payload,
            client="claude",
            environ={"TOKENPAK_CONNECTION": "api"},
            session_dir=claude_dir,
            now_epoch=t0,
        )
        agy_line = agy_statusline.format_status(
            agy_payload, environ={}, session_dir=agy_dir, now_epoch=t0
        )
        exp_clock = _footer.format_expiry_clock(t0 + 300.0)

        assert (
            f"TokenPak  abcd1234  context 87%  Cache 99.5%  Hot ~5m00s (til {exp_clock})"
            in claude_line
        )
        # Antigravity has no documented cache window -> reports Cache unknown instead of guessing.
        assert "TokenPak  abcd1234  context 87%  Cache 99.5%  Cache unknown  ?" in agy_line
        assert "today $2.50/$5.00" in claude_line
        assert "today $2.50/$5.00" in agy_line

        # Even with TOKENPAK_CACHE_TTL set, Antigravity obeys the STOP rule (no documented window).
        agy_override = agy_statusline.format_status(
            agy_payload,
            environ={"TOKENPAK_CACHE_TTL": "5m"},
            session_dir=agy_dir,
            now_epoch=t0,
        )
        assert "Cache unknown" in agy_override
        assert "Cache exp" not in agy_override

    def test_developer_alerts_budget_warn_proxy_offline_rate_limit_and_proxy_snapshot(
        self, tmp_path
    ):
        t0 = 1_797_645_000.0
        _footer.record_budget_snapshot(tmp_path, daily_usd=4.20, budget_usd=5.00, now_epoch=t0)

        # Seed a fresh local proxy status snapshot with 1h TTL, guard amber, and reroute advisory.
        status_dir = tmp_path / "status"
        status_dir.mkdir(parents=True)
        (status_dir / "sess-dev-1.json").write_text(
            json.dumps(
                {
                    "session_id": "sess-dev-1",
                    "expires_at": t0 + 10,
                    "session_economics": {
                        "as_of": "2026-12-19T03:50:00+00:00",
                        "state": {
                            "cache_ttl_seconds": {"state": "observed", "value": 3600},
                            "idle_seconds": {"state": "observed", "value": 60},
                            "cache_state": "warm",
                        },
                        "runway": {"guard_state": "amber"},
                        "advisory": {"action": "cold_start", "savings_usd": 0.42},
                    },
                }
            ),
            encoding="utf-8",
        )

        payload = _cached_payload(
            sid="sess-dev-1",
            used_pct=82.0,
            rate_limits={"five_hour": {"used_percentage": 85.0, "resets_at": t0 + 2400}},
        )
        line = _footer.format_footer(
            payload,
            client="claude",
            environ={"TOKENPAK_PROXY_OFFLINE": "1"},
            session_dir=tmp_path,
            now_epoch=t0,
        )
        assert "Cache 90.0%  Hot 1h00m" in line
        assert "Sub Session" in line
        assert "context 82%" in line
        assert "guard amber" in line
        assert "today API-equiv $4.20/$5.00!" in line
        assert "fresh saves ~$0.42" in line
        assert "5h 85% (40m00s)" in line
        assert "proxy off" in line

    def test_width_budget_drops_low_priority_segments_gracefully(self, tmp_path):
        t0 = 1_797_645_000.0
        payload = _cached_payload(
            sid="sess-width-1",
            used_pct=40.0,
            rate_limits={"five_hour": {"used_percentage": 80.0}},
        )
        narrow = _footer.format_footer(
            payload,
            client="claude",
            environ={"TOKENPAK_COMPANION_BUDGET": "10.0", "TOKENPAK_CONNECTION": "api"},
            session_dir=tmp_path,
            now_epoch=t0,
            max_columns=68,
        )
        assert len(narrow) <= 68
        assert "TokenPak" in narrow
        assert "Cache 90.0%  Hot ~5m00s" in narrow
        assert "5h 80%" not in narrow

    def test_posix_display_renders_cache_hot_warm_and_expired_ascii(self):
        # Hot (288s left on 300s TTL)
        hot_data = learning_payload()
        hot_data["state"]["idle_seconds"]["value"] = 12
        hot_snap = snapshot.StatusSnapshot(
            "sess-fixture-1", 0.0, "proxy", SessionEconomics.from_dict(hot_data), ""
        )
        hot_line = display.render(hot_snap, 120)
        assert "Cache Hot 4m48s" in hot_line
        assert all(32 <= ord(ch) < 127 for ch in hot_line)

        # Warm (90s left on 300s TTL)
        warm_data = learning_payload()
        warm_data["state"]["idle_seconds"]["value"] = 210
        warm_snap = snapshot.StatusSnapshot(
            "sess-fixture-1", 0.0, "proxy", SessionEconomics.from_dict(warm_data), ""
        )
        assert "Cache Warm 1m30s" in display.render(warm_snap, 120)

        # Expired
        exp_data = learning_payload()
        exp_data["state"]["cache_state"] = "expired"
        exp_data["state"]["idle_seconds"]["value"] = 400
        exp_snap = snapshot.StatusSnapshot(
            "sess-fixture-1", 0.0, "proxy", SessionEconomics.from_dict(exp_data), ""
        )
        assert "Cache Expired" in display.render(exp_snap, 120)

    def test_windows_claude_sets_live_refresh_interval(self, monkeypatch):
        from tokenpak.companion.config import CompanionConfig

        monkeypatch.delenv("TOKENPAK_STATUS_REFRESH_SECONDS", raising=False)
        settings: dict = {"hooks": {}}
        windows_claude.configure_native_settings(
            settings,
            CompanionConfig(hooks_enabled=False),
            Path("run-dir"),
            status_line=True,
            replaced_commands=set(),
        )
        assert settings["statusLine"]["refreshInterval"] == 5

        monkeypatch.setenv("TOKENPAK_STATUS_REFRESH_SECONDS", "3")
        settings2: dict = {"hooks": {}}
        windows_claude.configure_native_settings(
            settings2,
            CompanionConfig(hooks_enabled=False),
            Path("run-dir"),
            status_line=True,
            replaced_commands=set(),
        )
        assert settings2["statusLine"]["refreshInterval"] == 3

    @pytest.mark.parametrize("chosen,seconds", [(None, 5), ("30", 30), ("0", 5)])
    def test_each_system_waits_as_long_between_two_starts_of_python(
        self, tmp_path, monkeypatch, chosen, seconds
    ):
        from tokenpak.companion.config import CompanionConfig

        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        # On Windows this replaces the status line of Linux and macOS.
        monkeypatch.setattr(windows_claude, "configure_native_settings", lambda *_, **__: None)
        monkeypatch.delenv("TOKENPAK_STATUS_REFRESH_SECONDS", raising=False)
        if chosen is not None:
            monkeypatch.setenv("TOKENPAK_STATUS_REFRESH_SECONDS", chosen)
        config = CompanionConfig(journal_dir=tmp_path / "journal")
        path = launcher._write_settings(config, run_dir=tmp_path, status_line=True)
        line = json.loads(Path(path).read_text(encoding="utf-8"))["statusLine"]
        assert "native.sh" in line["command"] and line["refreshInterval"] == seconds

    def test_windows_native_status_uses_shared_cache_footer(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv(binding.ENV, str(tmp_path))
        monkeypatch.setenv("TOKENPAK_CONNECTION", "api")
        monkeypatch.delenv("TOKENPAK_COMPANION_BUDGET", raising=False)
        monkeypatch.delenv("TOKENPAK_PROXY_OFFLINE", raising=False)
        payload = _cached_payload(sid="win-sess-1", used_pct=33.0, cost=0.12)
        assert windows_native.handle(payload, "status") == 0
        out = capsys.readouterr().out.strip()
        assert out.startswith("TokenPak  win-sess  context 33%  Cache 90.0%  Hot ~5m00s (til ")
        assert "API Session $0.12" in out


# ---------------------------------------------------------------------------
# Terminal window titles: 📦 [Session Title] across Claude, Gemini, Codex
# ---------------------------------------------------------------------------


class TestTitlesEngine:
    def test_default_client_titles(self):
        assert _titles.DEFAULT_CLAUDE_TITLE == "\U0001f4e6 TokenPak Claude"
        assert _titles.DEFAULT_GEMINI_TITLE == "\U0001f4e6 TokenPak Gemini"
        assert _titles.DEFAULT_CODEX_TITLE == "\U0001f4e6 TokenPak Codex"
        assert launcher._DEFAULT_SESSION_LABEL == "\U0001f4e6 TokenPak Claude"

    def test_derive_session_title_strips_boilerplate_and_recases(self):
        assert (
            _titles.derive_session_title("Please fix the oauth token refresh bug in cli")
            == "Fix the OAuth token refresh bug in CLI"
        )
        assert (
            _titles.derive_session_title("Can you add a ttl countdown to tokenpak footer?")
            == "Add a TTL countdown to TokenPak footer"
        )
        assert _titles.derive_session_title("/clear") is None
        assert _titles.derive_session_title("ok") is None
        assert _titles.derive_session_title("   ") is None

    def test_format_prefixed_title_prevents_double_prefix_and_strips_escapes(self):
        assert (
            _titles.format_prefixed_title(
                "\U0001f4e6 \x1b[31mFix auth\x1b[0m\n", fallback=_titles.DEFAULT_GEMINI_TITLE
            )
            == "\U0001f4e6 Fix auth"
        )
        assert (
            _titles.format_prefixed_title("", fallback=_titles.DEFAULT_GEMINI_TITLE)
            == "\U0001f4e6 TokenPak Gemini"
        )

    def test_write_osc_title_emits_escape_on_stream(self):
        buf = io.StringIO()
        assert _titles.write_osc_title("\U0001f4e6 TokenPak Codex", stream=buf) is True
        assert buf.getvalue() == "\x1b]0;\U0001f4e6 TokenPak Codex\x07"


NOTIFICATION = """<task-notification>
<task-id>bdemo1234</task-id>
<output-file>C:\\Temp\\tasks\\bdemo1234.output</output-file>
<status>completed</status>
<summary>Background command "Run the tests" completed (exit code 0)</summary>
</task-notification>"""
AGENT_NOTIFICATION = """<task-notification>
<task-id>ademo5678</task-id>
<summary>Agent "Check titles" finished</summary>
<result>The line `</task-notification>` ended the block too early:

<task-notification>
<task-id>bquoted1</task-id>
</task-notification>

Fixed the parser.</result>
</task-notification>"""
# A note about a goal or a schedule has no task.
SHORT_NOTIFICATION = """<task-notification>
<summary>Goal check: the tests still run</summary>
</task-notification>"""
OUTPUT_FILE = "Read the output file to retrieve the result: /tmp/bdemo1234.output"
REMINDER = "<system-reminder>\nToday's date is Sunday.\n</system-reminder>"
SUMMARY = (
    "This session is being continued from a previous conversation that ran out of context."
    " The summary below covers the earlier portion of the conversation.\n\nFix the login page"
)
CODEX_SUMMARY = (
    "Another language model started to solve this problem and produced a summary of its thinking"
    " process. Use this to build on the work.\n\nFix the login page"
)
# Each text in the form that the client gives it.
CLIENT_FORMS = {
    "task-notification": SHORT_NOTIFICATION,
    "system-reminder": REMINDER,
    "environment_context": "<environment_context>\n  <cwd>/work</cwd>\n</environment_context>",
    "user_instructions": "<user_instructions>\n\nUse tabs here\n\n</user_instructions>",
    "turn_aborted": "<turn_aborted>\nThe user stopped the turn.\n</turn_aborted>",
    "local-command-caveat": "<local-command-caveat>These are local</local-command-caveat>",
    "local-command-stdout": "<local-command-stdout>All tests\n\npassed</local-command-stdout>",
    "local-command-stderr": "<local-command-stderr>one warning</local-command-stderr>",
    "command-name": "<command-name>/review</command-name>",
    "command-message": "<command-message>review the code</command-message>",
    "command-args": "<command-args>a.py and b.py</command-args>",
    "bash-input": "<bash-input> git status --short</bash-input>",
    "bash-stdout": "<bash-stdout>modified: a.py</bash-stdout><bash-stderr></bash-stderr>",
    "bash-stderr": "<bash-stderr>one warning</bash-stderr>",
    "user_shell_command": "<user_shell_command>\n<command>\nls\n</command>\n</user_shell_command>",
    "ide_opened_file": "<ide_opened_file>The user opened the file a.py</ide_opened_file>",
    "ide_selection": "<ide_selection>The user selected the lines 1 to 2</ide_selection>",
}


class TestClientTextNamesNoSession:
    """A client writes some prompts by itself. Only the words of the user name a session."""

    @pytest.mark.parametrize(
        "text",
        [
            *CLIENT_FORMS.values(),
            AGENT_NOTIFICATION,
            f"{NOTIFICATION}\n{NOTIFICATION}",
            f"{NOTIFICATION}\nFull transcript available at: C:\\Temp\\a b\\ademo5678.jsonl",
            f"{REMINDER}\n{NOTIFICATION}\n{OUTPUT_FILE}".replace("\n", "\r\n"),
            "<bash-stdout>modified: a.py</bash-stdout><bash-stderr>one warning</bash-stderr>",
            "<command-name>/review</command-name> <command-message>review the code"
            "</command-message>\n  <command-args>a.py and b.py</command-args>",
            "# AGENTS.md instructions for /work\n\n<INSTRUCTIONS>\nUse tabs here\n</INSTRUCTIONS>",
            "[Request interrupted by user]",
            "[Request interrupted by user for tool use]",
            SUMMARY,
            CODEX_SUMMARY,
            f"{REMINDER}\n{SUMMARY}",
            f"{REMINDER}\n/compact",
            f"{REMINDER}\nok",
        ],
    )
    def test_text_of_the_client_gives_no_title(self, text):
        assert _titles.derive_session_title(text) is None

    @pytest.mark.parametrize(
        "text,title",
        [
            (f"{REMINDER}\nPlease fix the login page", "Fix the login page"),
            (f"Please fix the login page\n{REMINDER}", "Fix the login page"),
            (f"{REMINDER}\nFix the login page\n{REMINDER}", "Fix the login page"),
            (f"{NOTIFICATION}\nFix the login page", "Fix the login page"),
            ("Explain the <system-reminder> tag", "Explain the tag"),
            ("Why does <task-notification>x</task-notification> name it?", "Why does x name it"),
            ("<task-notification> blocks become the title", "Blocks become the title"),
            ("<task-notification>Build finished</task-notification>", "Build finished"),
            (f"{NOTIFICATION}\nFix the login page\n{NOTIFICATION}", "Fix the login page"),
            (
                f"{NOTIFICATION}\nRead the output file to retrieve the result: it is empty",
                "Read the output file to retrieve",
            ),
            (f"{OUTPUT_FILE} is empty", "Read the output file to retrieve"),
            ("<bash-input>a</bash-input> is shown twice", "A is shown twice"),
            (
                "[Request interrupted by user] is shown twice",
                "Request interrupted by user] is shown twice",
            ),
            (
                "Another language model started to solve this problem but broke the login flow."
                " Please fix it.",
                "Another language model started to solve",
            ),
            (
                "This session is being continued from a previous conversation, so read the notes",
                "This session is being continued",
            ),
            (f"This text became my title:\n{NOTIFICATION}", "This text became my title"),
            ("<instructions>\nFix the login page\n</instructions>", "Fix the login page"),
        ],
    )
    def test_words_of_the_user_beside_a_tag_give_a_title(self, text, title):
        assert _titles.derive_session_title(text) == title

    @pytest.mark.parametrize("tag", CLIENT_FORMS)
    def test_a_sentence_about_a_pair_of_tags_gives_a_title(self, tag):
        text = f"<{tag}> is missing its matching </{tag}>"
        assert _titles.derive_session_title(text) == "Is missing its matching"
        assert _titles.derive_session_title(f"{text}.\n{REMINDER}") == "Is missing its matching"

    @pytest.mark.parametrize("tag", ["command-name", "command-args", "bash-input", "bash-stdout"])
    def test_a_sentence_about_a_tag_before_an_example_gives_a_title(self, tag):
        example = f"<{tag}>/review</{tag}>"
        text = f"<{tag}> is duplicated here:\n{example}\n{example}"
        assert _titles.derive_session_title(text) == "Is duplicated here"
        assert _titles.derive_session_title(f"{example}\n{example}") is None

    @pytest.mark.parametrize("tag", ["command-name", "command-message", "command-args"])
    def test_a_sentence_about_a_missing_tag_gives_a_title(self, tag):
        text = f"<{tag}> is missing from this output:\n```xml\n/review</{tag}>\n```"
        assert _titles.derive_session_title(text) == "Is missing from this output"
        assert _titles.derive_session_title(f"<{tag}>/review\nthe diff</{tag}>") is None

    @pytest.mark.parametrize("notification", [NOTIFICATION, AGENT_NOTIFICATION, SHORT_NOTIFICATION])
    @pytest.mark.parametrize(
        "order",
        [
            "notification",
            "notification output",
            "reminder notification",
            "reminder notification output",
            "notification reminder",
            "notification output reminder",
            "notification reminder output",
            "reminder notification reminder output",
            "reminder notification output notification output",
        ],
    )
    def test_no_order_of_the_blocks_gives_a_title(self, order, notification):
        parts = {"notification": notification, "output": OUTPUT_FILE, "reminder": REMINDER}
        for between in ("\n", "\n\n"):
            text = between.join(parts[name] for name in order.split())
            assert _titles.derive_session_title(text) is None
            # The words of the user behind them do.
            text += f"{between}Please fix the login page"
            assert _titles.derive_session_title(text) == "Fix the login page"

    def test_titles_know_each_block_that_a_handoff_leaves_out(self):
        from tokenpak.proxy import _handoff_seed

        assert set(_handoff_seed._CLIENT_TAGS.split("|")) <= set(CLIENT_FORMS)

    @pytest.mark.timeout(60)
    @pytest.mark.parametrize(
        "part",
        ["<task-notification>\n<task-id>", "<system-reminder>\n", "\n</task-notification>"]
        + ["<bash-input>a</bash-input>", "<bash-input>\n", "# AGENTS.md instructions \n", "\n\t"]
        + [f"{NOTIFICATION}\n", f"{REMINDER}\n", "> "],
    )
    def test_repeated_text_takes_linear_time(self, part):
        text = part * (400_000 // len(part))
        spaces = f"x</bash-input>{' ' * 400_000}x"
        for start in ("", "<task-notification>\n<task-id>"):
            for end in ("", "</bash-input> a", "\n</system-reminder>", spaces):
                _titles.derive_session_title(start + text + end)

    @pytest.mark.timeout(60)
    @pytest.mark.parametrize(
        "part",
        ["is the ", "is the key x ", "key is ", "Ab123456 is the password "]
        + ["key is Ab123456 ", "key for the ", "__"],
    )
    def test_repeated_words_about_a_key_take_linear_time(self, part):
        text = part * (300_000 // len(part))
        for whole in (text, f"{text}\nx", f"x\n{text}.", f"{text}{' ' * 300_000}x"):
            _titles.derive_session_title(whole)

    @pytest.mark.timeout(60)
    def test_many_placeholders_before_many_passwords_take_linear_time(self):
        text = "".join(f"password: {word}\n" * 10_000 for word in ("**REQUIRED**", "Test1234"))
        assert _titles.derive_session_title(f"Review configuration\n{text}") is None
        for part in ("-eyJ", "-eyJhbGciOiJI.eyJ", "-eyJ_", "a-eyJ" + "b" * 1000 + "."):
            _titles.derive_session_title(f"x{part * (300_000 // len(part))}")

    @pytest.fixture
    def journal(self, tmp_path, monkeypatch):
        session = tmp_path / "session"
        session.mkdir()
        (session / "session_title.json").write_text("{}", encoding="utf-8")
        for name in [name for name in os.environ if name.startswith("TOKENPAK_")]:
            monkeypatch.delenv(name)
        monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
        monkeypatch.setenv("TOKENPAK_COMPANION_ASYNC_FLUSH", "0")
        monkeypatch.setenv("TOKENPAK_CODEX_TITLE_MANAGED", "1")
        monkeypatch.setenv(binding.ENV, str(session))
        return tmp_path / "journal"

    @staticmethod
    def shown(capsys, prompt):
        """The title that Claude Code gets from the hook for this prompt."""
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "conv-1", "prompt": prompt}
        assert pre_send._prompt(payload) == 0
        answer = capsys.readouterr().out
        return json.loads(answer)["hookSpecificOutput"].get("sessionTitle") if answer else None

    def test_the_first_prompt_of_the_user_names_the_session(self, journal, capsys):
        both = f"{REMINDER}\n{NOTIFICATION}\n{OUTPUT_FILE}"
        for text in (NOTIFICATION, AGENT_NOTIFICATION, REMINDER, both):
            assert self.shown(capsys, text) is None
            assert not (journal / "titles").exists()
        assert self.shown(capsys, "Please fix the login page") == "\U0001f4e6 Fix the login page"
        for text in (NOTIFICATION, AGENT_NOTIFICATION, "Now update the tests"):
            assert self.shown(capsys, text) is None
            assert _titles.read_saved_title(journal, "conv-1") == "Fix the login page"

    def test_a_first_prompt_about_a_tag_names_the_session(self, journal, capsys):
        text = "<task-notification> is missing its matching </task-notification>"
        assert self.shown(capsys, text) == "\U0001f4e6 Is missing its matching"
        assert self.shown(capsys, "Please fix the login page") is None
        assert _titles.read_saved_title(journal, "conv-1") == "Is missing its matching"

    @pytest.mark.parametrize(
        "prompt",
        [
            "{} is the password for the test server",
            "Please use this: {} is my API token.\nThen fix the login page",
            "{}\nis the key for the staging database",
            "{name} = '{}' does not work on the login page",
            "Fix the login page\n\nexport DB_{NAME}={}",
            "{key} gives an error on the login page",
            "Is the login page down? {} is our admin password, by the way",
            "`{}` is the token to the build server, fix the login page",
            "The {name} is {}",
            "Fix the login page. The {name} for the test server is **{}**.",
            "My API token is: {}",
            "The key of the build server is '{}', fix the login page",
            "Fix __{short}__ on the login page",
            "Fix **{short}** on the login page",
            "Fix the login page\n\nIt has _{short}_",
            "__{short}__",
            "path/{short}more",  # Only the title, which ends after 44 characters, has a key.
        ],
    )
    def test_a_prompt_with_a_credential_gives_no_title(self, journal, capsys, prompt):
        word = "Zq7xKp2vLm9TqR4w"
        key = "-".join(("sk", "ant", "api03", word * 6))
        short = "".join(("AI", "za", "Sy", "0a1b2C3d" * 4, "e"))
        names = {"name": "password", "NAME": "PASSWORD", "short": short}
        text = prompt.format(word, key=key, **names)
        if self.shown(capsys, text):  # An assertion would print it.
            pytest.fail("a prompt with a credential gave a title")
        assert not (journal / "titles").exists()
        # The next prompt can give the title.
        assert self.shown(capsys, "Please fix the login page") == "\U0001f4e6 Fix the login page"

    @pytest.mark.parametrize(
        "sentence", ["The password is {}", "The key for the server is {} now", "{} is my password"]
    )
    @pytest.mark.parametrize("quotes", ["{}", '"{}"', "`{}`", "**{}**", "**`{}`**.", "({}),"])
    @pytest.mark.parametrize("form", ["{}_", "{}!", "{}*", "{}?", "_{}", "!{}", "*{}"])
    def test_a_mark_can_be_a_part_of_a_password(self, sentence, quotes, form):
        value = form.format("R7m" + "q9Az")  # Too short for a password without its mark.
        if _titles.derive_session_title(sentence.format(quotes.format(value))):
            pytest.fail("a prompt with a password gave a title")

    @pytest.mark.parametrize(
        "prompt",
        [
            "Fix the password field of the login page",
            "Tell me why the token is not refreshed",
            "This cache is the key part of the plan",
            "Call the hotline page " + "-".join(("555", "010", "0199")),  # No credential.
            "Where is the password reset page?",
            "What is the key for this dictionary?",
            "Where is the password validation done?",
            "What is the key to faster builds?",
            "Why is the token count too high?",
            "What is the token limit of GPT-6.3?",
            "Which column is the key of this table?",
            "Who is the key contact for the release?",
            "How is the password stored in the database?",
            "Which file is the key?",
            "Is user_id the key for the orders table?",
            "Check if order_id is the key for the join",
            "Check that README.md is the key document",
            "Say why this is our key metric",
            "Say what is my password policy",
            "The password is wrong on the login page",
            "The password for the server is missing",
            "The token is refreshed every ten minutes",
            "The key of the map is customer_id",
            "The key for the cache is computed twice",
            "Why the token is invalidated after login",
            "The password is validated in src/auth.py",
            "The password is missing!",
            "the token is expired.",
            "my key is broken?",
            "Why is my API token (still) rejected?",
            "The API key is invalid!",
            "The password is case-sensitive!",
            "The token for the build is out-of-date, why?",
            "The key of the build server is **missing**!",
            "The key of the orders table is **user_id**.",
            "The key of the orders table is `customer_id`!",
            'The password for the server is "unchanged".',
            "The key to the map is undefined...",
            "The token is read-only; change that",
            "The password is unknown\u2026",
            "The password is wrong/expired!",
            "The key is src/auth.py!",
            "The password is ********",
            "Is the password empty?!",
        ],
    )
    def test_a_prompt_about_credentials_gives_a_title(self, prompt):
        title = _titles.derive_session_title(prompt)
        assert title and prompt.lower().startswith(title.lower())

    def test_no_check_no_title(self, monkeypatch):
        monkeypatch.setattr("tokenpak.security.dlp.DLPScanner.redact", lambda *_: 1 / 0)
        assert _titles.derive_session_title("Please fix the login page") is None

    def test_a_title_that_the_user_chose_stays(self, journal, capsys):
        # `/rename` is a matter of Claude Code: the hook must give it no other title.
        assert self.shown(capsys, NOTIFICATION) is None
        _titles.save_session_title(journal, "conv-1", "My own title")
        assert self.shown(capsys, NOTIFICATION) is None
        assert _titles.read_saved_title(journal, "conv-1") == "My own title"
        # `--name` at the start.
        _titles.clear_saved_title(journal, "conv-1")
        _titles.mark_explicit_session_name(Path(os.environ[binding.ENV]))
        for text in (NOTIFICATION, "Please fix the login page", NOTIFICATION):
            assert self.shown(capsys, text) is None
            assert _titles.read_saved_title(journal, "conv-1") is None

    @pytest.mark.parametrize("client", ["codex", "antigravity"])
    def test_other_clients_follow_the_same_rule(self, journal, client):
        def send(text):
            if client == "codex":
                return codex_hook_runner.handle(
                    "UserPromptSubmit", {"session_id": "conv-1", "prompt": text}
                )
            payload = {"conversationId": "conv-1", "invocationNum": 0, "lastUserInput": text}
            return gemini_hook_runner.dispatch(client, "PreInvocation", payload)

        send(CLIENT_FORMS["environment_context"])
        send(f"{REMINDER}\n{NOTIFICATION}\n{OUTPUT_FILE}")
        assert _titles.read_saved_title(journal, "conv-1") is None
        send("Please fix the login page")
        send(NOTIFICATION)
        assert _titles.read_saved_title(journal, "conv-1") == "Fix the login page"


class TestAntigravityTitleFormatter:
    def test_format_title_prefers_conversation_title_then_saved_then_default(self, tmp_path):
        jdir = tmp_path / "journal"
        # Brand new empty session -> 📦 TokenPak Gemini
        assert (
            agy_title.format_title({"conversation_id": "conv-1"}, journal_dir=jdir)
            == "\U0001f4e6 TokenPak Gemini"
        )

        # First prompt saved by hook_runner -> immediate 📦 <Derived Title>
        _titles.save_session_title(jdir, "conv-1", "Cache expiry footer")
        assert (
            agy_title.format_title({"conversation_id": "conv-1"}, journal_dir=jdir)
            == "\U0001f4e6 Cache expiry footer"
        )

        # Once Antigravity provides conversation_title (auto-generated or /rename), it wins.
        assert (
            agy_title.format_title(
                {"conversation_id": "conv-1", "conversation_title": "Status Footer & Titles"},
                journal_dir=jdir,
            )
            == "\U0001f4e6 Status Footer & Titles"
        )

    def test_title_cli_subprocess_smoke(self):
        payload = json.dumps(
            {
                "conversation_id": "abcd1234",
                "conversation_title": "Debug proxy cache TTL",
            }
        )
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2]))
        res = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", agy_title.TITLE_MODULE],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == "\U0001f4e6 Debug proxy cache TTL"

    def test_should_inject_title_respects_user_settings_and_env(self, tmp_path):
        settings = tmp_path / "settings.json"
        assert agy_statusline.should_inject_title(
            [], settings_path=settings, environ={}, is_tty=True
        )
        assert not agy_statusline.should_inject_title(
            [], settings_path=settings, environ={"TOKENPAK_COMPANION_TITLE": "0"}, is_tty=True
        )
        assert not agy_statusline.should_inject_title(
            [], settings_path=settings, environ={}, is_tty=False
        )

        # User disabled built-in title or configured custom title -> respect it.
        settings.write_text(json.dumps({"title": False}), encoding="utf-8")
        assert not agy_statusline.should_inject_title(
            [], settings_path=settings, environ={}, is_tty=True
        )
        settings.write_text(
            json.dumps({"title": {"type": "command", "command": "./my-title.sh"}}),
            encoding="utf-8",
        )
        assert not agy_statusline.should_inject_title(
            [], settings_path=settings, environ={}, is_tty=True
        )

    def test_antigravity_hook_records_first_prompt_title_once(self, tmp_path, monkeypatch):
        jdir = tmp_path / "journal"
        sdir = tmp_path / "session"
        monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(jdir))
        monkeypatch.setenv(binding.ENV, str(sdir))
        monkeypatch.setenv("TOKENPAK_COMPANION_ASYNC_FLUSH", "0")
        monkeypatch.delenv("TOKENPAK_COMPANION_BUDGET", raising=False)

        gemini_hook_runner.dispatch(
            "antigravity",
            "PreInvocation",
            {
                "conversationId": "conv-title-1",
                "invocationNum": 0,
                "lastUserInput": "Please implement cache expiry countdown in footer",
                "modelName": "gemini-4-neon",
            },
        )
        assert _titles.read_saved_title(jdir, "conv-title-1") == (
            "Implement cache expiry countdown in footer"
        )

        # Second turn must not overwrite the established title.
        gemini_hook_runner.dispatch(
            "antigravity",
            "PreInvocation",
            {
                "conversationId": "conv-title-1",
                "invocationNum": 0,
                "lastUserInput": "Unrelated second turn text",
                "modelName": "gemini-4-neon",
            },
        )
        assert _titles.read_saved_title(jdir, "conv-title-1") == (
            "Implement cache expiry countdown in footer"
        )


class TestClaudePreSendDynamicTitle:
    def test_pre_send_py_emits_session_title_once_and_respects_explicit_name(self, tmp_path):
        jdir = tmp_path / "journal"
        sdir = tmp_path / "session"
        sdir.mkdir(parents=True)
        (sdir / "session_title.json").write_text("{}", encoding="utf-8")
        env = dict(
            os.environ,
            PYTHONPATH=str(Path(__file__).resolve().parents[2]),
            TOKENPAK_COMPANION_ENABLED="1",
            TOKENPAK_NO_THREADS="1",
            TOKENPAK_COMPANION_ASYNC_FLUSH="0",
            TOKENPAK_COMPANION_JOURNAL_DIR=str(jdir),
            TOKENPAK_COMPANION_BUDGET="0",
            TOKENPAK_COMPANION_SESSION_DIR=str(sdir),
        )
        payload = {
            "session_id": "claude-dyn-1",
            "transcript_path": "",
            "prompt": "Please add live cache expiry to the status footer",
        }
        first = subprocess.run(
            [sys.executable, "-m", "tokenpak.companion.hooks.pre_send"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        assert first.returncode == 0, first.stderr
        out = json.loads(first.stdout.strip())
        assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
        assert out["hookSpecificOutput"]["sessionTitle"] == (
            "\U0001f4e6 Add live cache expiry to the status footer"
        )

        # Second prompt in the same session emits no title override.
        second = subprocess.run(
            [sys.executable, "-m", "tokenpak.companion.hooks.pre_send"],
            input=json.dumps({**payload, "prompt": "Now update tests"}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        assert second.returncode == 0, second.stderr
        assert second.stdout.strip() == ""

        # Explicit --name marker suppresses automatic first-prompt renaming.
        _titles.mark_explicit_session_name(sdir)
        third = subprocess.run(
            [sys.executable, "-m", "tokenpak.companion.hooks.pre_send"],
            input=json.dumps({**payload, "session_id": "claude-dyn-2"}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        assert third.returncode == 0, third.stderr
        assert third.stdout.strip() == ""


class TestCodexWindowTitle:
    @pytest.fixture(autouse=True)
    def no_mcp_probe(self, monkeypatch):
        # The fake codex.exe below is a text file. Probing it can hang CreateProcess.
        monkeypatch.setattr(codex_windows_launcher, "_has_mcp_server", lambda *_: False)

    def test_windows_codex_interactive_sets_title_and_disables_codex_overwrite(
        self, tmp_path, monkeypatch
    ):
        state = tmp_path / ".tpk"
        state.mkdir()
        binary = tmp_path / "codex.exe"
        binary.write_text("stub", encoding="utf-8")
        monkeypatch.setattr(codex_windows_launcher._paths, "home", lambda: state)
        monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        monkeypatch.delenv("TOKENPAK_COMPANION_TITLE", raising=False)

        class _Health:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, *a):
                return json.dumps({"status": "ok", "version": "test"}).encode()

        captured: list[tuple[list[str], dict[str, str]]] = []
        titles_written: list[str] = []

        with (
            patch.object(codex_windows_launcher, "urlopen", lambda url, timeout: _Health()),
            patch.object(
                codex_windows_launcher._statusline_launch, "interactive", return_value=True
            ),
            patch.object(
                _titles, "write_osc_title", side_effect=lambda t, **kw: titles_written.append(t)
            ),
            patch.object(
                codex_windows_launcher,
                "_run_codex",
                side_effect=lambda args, env=None, **kw: (
                    captured.append((list(args), dict(env))) or 0
                ),
            ),
        ):
            rc = codex_windows_launcher.main([])

        assert rc == 0
        args, env = captured[0]
        assert "tui.terminal_title=[]" in args
        assert env.get("TOKENPAK_CODEX_TITLE_MANAGED") == "1"
        assert titles_written == ["\U0001f4e6 TokenPak Codex"]

    def test_windows_codex_respects_user_terminal_title_override(self, tmp_path, monkeypatch):
        state = tmp_path / ".tpk"
        state.mkdir()
        binary = tmp_path / "codex.exe"
        binary.write_text("stub", encoding="utf-8")
        monkeypatch.setattr(codex_windows_launcher._paths, "home", lambda: state)
        monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))

        class _Health:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, *a):
                return json.dumps({"status": "ok", "version": "test"}).encode()

        captured: list[tuple[list[str], dict[str, str]]] = []
        titles_written: list[str] = []

        with (
            patch.object(codex_windows_launcher, "urlopen", lambda url, timeout: _Health()),
            patch.object(
                codex_windows_launcher._statusline_launch, "interactive", return_value=True
            ),
            patch.object(
                _titles, "write_osc_title", side_effect=lambda t, **kw: titles_written.append(t)
            ),
            patch.object(
                codex_windows_launcher,
                "_run_codex",
                side_effect=lambda args, env=None, **kw: (
                    captured.append((list(args), dict(env))) or 0
                ),
            ),
        ):
            rc = codex_windows_launcher.main(["-c", 'tui.terminal_title=["project"]'])

        assert rc == 0
        args, env = captured[0]
        assert "tui.terminal_title=[]" not in args
        assert "TOKENPAK_CODEX_TITLE_MANAGED" not in env
        assert titles_written == []

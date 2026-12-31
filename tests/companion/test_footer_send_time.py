# SPDX-License-Identifier: Apache-2.0
"""The default companion row, from the send hooks to each native renderer."""

from __future__ import annotations

import datetime
import json
from types import SimpleNamespace

import pytest

from tokenpak.companion import _footer
from tokenpak.companion.budget import gate
from tokenpak.companion.codex import hook_runner as codex
from tokenpak.companion.codex._statusline import CodexFooter
from tokenpak.companion.gemini import _statusline as google
from tokenpak.companion.gemini import hook_runner as gemini
from tokenpak.companion.hooks import pre_send
from tokenpak.companion.statusline import launch as display
from tokenpak.status import _footer_config as config
from tokenpak.status import _footer_state as state
from tokenpak.status._footer_engine import (
    FooterInput,
    FooterLayout,
    build_footer_model,
    render_text,
)

SID = "12345678-abc"
SENT = datetime.datetime(2026, 1, 14, 7, 20, 23).timestamp()
CLIENTS = ("claude", "codex", "antigravity", "gemini-cli")


def test_missing_jq_only_affects_the_forecast_fallback(monkeypatch, capsys):
    monkeypatch.setattr(display.shutil, "which", lambda name: None)
    display.preflight("native")
    assert "Only the forecast fallback needs it" in capsys.readouterr().err


@pytest.fixture
def launch(tmp_path, monkeypatch):
    directory = tmp_path / "session"
    directory.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv(state.SESSION_DIR_ENV, str(directory))
    monkeypatch.setenv("TOKENPAK_COMPANION_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_COMPANION_SHOW_COST", "0")
    monkeypatch.setenv("TOKENPAK_CODEX_TITLE_MANAGED", "0")
    monkeypatch.setenv("TOKENPAK_COMPANION_DYNAMIC_TITLE", "0")
    monkeypatch.setattr(state, "time", SimpleNamespace(time=lambda: SENT))
    monkeypatch.setattr(gate, "daily_budget", lambda: (0.0, ""))
    # Real hook decisions and state I/O, without a journal or a transcript.
    for hook in (pre_send, codex, gemini):
        monkeypatch.setattr(hook, "_usage", lambda *args: (None, ""))
    for hook, name in (
        (pre_send, "_queue_pre_send"),
        (pre_send, "_journal_savings"),
        (codex, "_queue_prompt"),
        (gemini, "_queue_event"),
        (gemini, "_record_budget_block"),
        (gemini._titles, "record_first_prompt_title"),
    ):
        monkeypatch.setattr(hook, name, lambda *args, **kwargs: None)
    return directory


def send(client, sid=SID):
    payload = {"session_id": sid, "prompt": "check the current row"}
    if client == "claude":
        return pre_send._prompt(dict(payload, hook_event_name="UserPromptSubmit")) == 0
    if client == "codex":
        return codex.handle("UserPromptSubmit", payload) == 0
    if client == "gemini-cli":
        return gemini.dispatch("gemini", "BeforeAgent", payload).get("decision") != "deny"
    data = {"conversationId": sid, "lastUserInput": payload["prompt"], "invocationNum": 0}
    return "terminationBehavior" not in gemini.dispatch("antigravity", "PreInvocation", data)


def row(
    client,
    directory,
    *,
    sid=SID,
    now=SENT + 60,
    items=None,
    total=1498.8380,
    connection="subscription",
):
    env = {state.SESSION_DIR_ENV: str(directory), "TOKENPAK_CONNECTION": connection}
    if items:
        env[config.ITEMS_ENV] = items
    cost = {"total_cost_usd": total}
    if client == "codex":
        renderer = CodexFooter()
        counters = dict(
            total_input_tokens=0,
            cache_read_input_tokens=0,
            cache_write_input_tokens=0,
            output_tokens=0,
        )
        usage = {"context": {"used_percentage": 31}, "total": counters, "cost": cost}
        data = {"thread": {"id": sid, "usage": usage, "model": {"id": "gpt-5.3-codex"}}}
        renderer.render(data, environ=env, now=now - 1)
        counters.update(total_input_tokens=10000, cache_read_input_tokens=9800)
        tree = renderer.render(data, environ=env, now=now)
        if not tree:
            return ""
        assert tree["props"] == {"gap": 2, "wrap": "wrap", "rowGap": 0}
        assert all(field["type"] == "text" for field in tree["children"])
        return "  ".join(field["children"][0] for field in tree["children"])

    payload = {
        "session_id": sid,
        "context_window": {
            "used_percentage": 31,
            "current_usage": {"input_tokens": 200, "cache_read_input_tokens": 9800},
        },
        "cost": cost,
    }
    if client == "claude":
        payload["prompt_cache"] = {
            "ttl": "1h",
            "caching_observed": True,
            "warm": True,
            "expires_at": SENT + 3600,
        }
        return _footer.format_footer(payload, client=client, environ=env, now_epoch=now)
    if client == "antigravity":
        payload["conversation_id"] = payload.pop("session_id")
        payload["cost"] = {"total_usd": total, "estimated": True}
        payload["quota"] = {"gemini-weekly": {"remaining_fraction": 0.8}}
    else:
        payload["auth_type"] = "oauth-personal"
    return google.format_status(payload, environ=env, now_epoch=now)


@pytest.mark.parametrize("client", CLIENTS)
def test_default_row_after_send_and_redraw(launch, client):
    assert row(client, launch, items="last-sent") == ""
    assert send(client)
    cache = {
        "claude": "Hot 59m00s (til 8:20a)",
        "codex": "Cache no documented expiry",
        "gemini-cli": "Cache unknown",
        "antigravity": "Cache unknown",
    }[client]
    assert row(client, launch) == (
        f"TokenPak  12345678  context 31%  Cache 98.0%  {cache}  last-sent 7:20a  Sub Session $1498.84"
    )
    assert row(client, launch, now=SENT + 600, items="last-sent,session-cost", total=1498.8431) == (
        "last-sent 7:20a  Sub Session $1498.84"
    )
    assert row(client, launch, items="brand,context") == "TokenPak  context 31%"
    assert row(client, launch, items="last-sent", sid="12345678-other") == ""
    assert row(client, launch.parent / "other", items="last-sent") == ""
    assert json.loads((launch / f"footer_sent_{SID}.json").read_text()) == {
        "session_id": SID,
        "sent_at": SENT,
    }


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("connection,kind", [("subscription", "Sub"), ("api", "API")])
def test_one_session_label_with_or_without_a_price(launch, client, connection, kind):
    assert send(client)
    for total, amount in ((None, ""), (0, " $0.00"), (1498.838, " $1498.84")):
        line = row(client, launch, connection=connection, total=total)
        assert line.endswith(f"last-sent 7:20a  {kind} Session{amount}")
        assert line.split().count(kind) == 1
        assert "API-equiv" not in line


@pytest.mark.parametrize("client", CLIENTS)
def test_budget_refusal_preserves_previous_send(launch, client, monkeypatch):
    assert send(client)
    monkeypatch.setattr(state.time, "time", lambda: SENT + 650)
    monkeypatch.setattr(gate, "daily_budget", lambda: (1.0, ""))
    monkeypatch.setattr(gate, "spent_today", lambda: 2.0)
    assert not send(client)
    assert state.read_last_sent(launch, SID) == SENT


@pytest.mark.parametrize("client", CLIENTS)
def test_unwritable_marker_does_not_block_a_send(launch, client, monkeypatch):
    def full(*args, **kwargs):
        raise OSError("full disk")

    monkeypatch.setattr(state, "replace_text", full)
    assert send(client)
    assert state.read_last_sent(launch, SID) is None


def test_a_redraw_that_reads_the_marker_does_not_lose_a_send(launch, monkeypatch):
    """Windows refuses to replace a file while another program has it open."""
    assert send("claude")
    monkeypatch.setattr(state.time, "time", lambda: SENT + 600)
    replace, refused = config.os.replace, []

    def busy_once(source, target):
        if not refused and "footer_sent_" in str(target):
            refused.append(target)
            raise PermissionError(13, "in use")
        replace(source, target)

    monkeypatch.setattr(config.os, "replace", busy_once)
    assert send("claude")
    assert refused and state.read_last_sent(launch, SID) == SENT + 600


def test_agy_followups_advance_only_on_valid_invocations(launch, monkeypatch):
    assert send("antigravity")
    monkeypatch.setattr(state.time, "time", lambda: SENT + 600)
    for number in (True, -1, 0.5, [], None, "one"):
        gemini.dispatch(
            "antigravity", "PreInvocation", {"conversationId": SID, "invocationNum": number}
        )
        assert state.read_last_sent(launch, SID) == SENT
    gemini.dispatch("antigravity", "PreInvocation", {"conversationId": SID, "invocationNum": 1})
    assert row("antigravity", launch, items="last-sent", now=SENT + 610) == "last-sent 7:30a"


@pytest.mark.parametrize(
    "hour,minute,expected", [(0, 0, "12:00a"), (12, 5, "12:05p"), (23, 4, "11:04p")]
)
def test_local_clock(launch, monkeypatch, hour, minute, expected):
    now = datetime.datetime(2026, 1, 14, hour, minute, 59).timestamp()
    monkeypatch.setattr(state.time, "time", lambda: now)
    state.record_last_sent(SID)
    assert row("claude", launch, items="last-sent", now=now + 300) == f"last-sent {expected}"


def test_ignore_missing_wrong_session_malformed_and_future_markers(launch, monkeypatch):
    for sid in ("", "../other", "\ud800", "x" * 65):
        state.record_last_sent(sid)
    monkeypatch.delenv(state.SESSION_DIR_ENV)
    state.record_last_sent(SID)
    assert not list(launch.iterdir())
    marker = launch / f"footer_sent_{SID}.json"
    for data in (
        b"[]",
        b"{}",
        b"{",
        b"\xff",
        b"x" * (1024 * 1024 + 1),
        json.dumps(dict(session_id=SID.upper(), sent_at=SENT)).encode(),
    ):
        marker.write_bytes(data)
        assert row("claude", launch, items="last-sent") == ""
    for value in (
        None,
        [],
        {},
        True,
        -1,
        0,
        1e300,
        10**400,
        "7:20a",
        float("nan"),
        float("inf"),
        SENT + 3600,
    ):
        marker.write_text(json.dumps(dict(session_id=SID, sent_at=value)))
        assert row("claude", launch, items="last-sent") == ""


@pytest.mark.parametrize(
    "total,display",
    [
        (1498.8380, "1498.84"),
        (2.675, "2.68"),
        (0.005, "0.01"),
        (0.0049, "0.00"),
        (9.999, "10.00"),
        (0, "0.00"),
        (-0.0, "0.00"),
    ],
)
def test_display_rounds_only_the_total(launch, total, display):
    data = FooterInput(cost_usd=total, turn_cost_usd=0.0051, connection="api")
    model = build_footer_model(data, FooterLayout((("session-cost",),)))
    assert render_text(model) == f"API Session ${display}"
    assert data.cost_usd == total and data.turn_cost_usd == 0.0051


@pytest.mark.parametrize("label,expiry", [("claude", "Hot 59m00s"), ("antigravity", "TTL unknown")])
def test_short_expiry_keeps_the_connection_and_clock_at_eighty_columns(launch, label, expiry):
    assert send(label)
    data = {
        "session_id": SID,
        "terminal_width": 80,
        "context_window": {
            "used_percentage": 82,
            "current_usage": {"input_tokens": 7, "cache_read_input_tokens": 993},
        },
        "cost": {"total_cost_usd": 1498.838},
    }
    if label == "claude":
        data["prompt_cache"] = {
            "ttl": "1h",
            "warm": True,
            "caching_observed": True,
            "expires_at": SENT + 3600,
        }

    def at(columns):
        return _footer.format_footer(
            dict(data, terminal_width=columns),
            client=label,
            environ={"TOKENPAK_CONNECTION": "subscription"},
            session_dir=launch,
            now_epoch=SENT + 60,
        )

    expected = f"TokenPak  12345678  context 82%  Cache 99.3%  {expiry}  last-sent 7:20a  Sub"
    assert at(80) == expected
    assert at(90) == expected.replace("TTL unknown", "Cache unknown") + " Session"
    assert at(100) == expected.replace("TTL unknown", "Cache unknown") + " Session $1498.84"
    assert (
        at(120)
        == expected.replace(
            expiry, "Hot 59m00s (til 8:20a)" if label == "claude" else "Cache unknown"
        )
        + " Session $1498.84"
    )
    for width in (20, 40, 60, 76, 79, 85, 95, 110, 130):
        line = at(width)
        assert len(line) <= width
        assert not ("last-sent" in line and "last-sent 7:20a" not in line)
        assert "Hot" not in line or "Cache" in line


def test_subcent_delta_stays_in_the_clock(launch):
    row("claude", launch, total=1498.8380)
    rendered = row("claude", launch, total=1498.8431)
    assert rendered.endswith("Sub Session $1498.84") and "(+" not in rendered
    clock = json.loads((launch / f"footer_clock_{SID}.json").read_text())
    assert clock["prev_cost_usd"] == 1498.8431
    assert clock["last_turn_cost_usd"] == 0.0051

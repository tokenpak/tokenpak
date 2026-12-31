# SPDX-License-Identifier: Apache-2.0
"""The badge of the connection, and the cache rules of each way to pay.

They count only in a footer with the ``connection`` widget. Without it, each footer
shows what it showed before.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tokenpak.companion import _footer
from tokenpak.companion.gemini import _statusline as agy_statusline
from tokenpak.status import _footer_config as config
from tokenpak.status._footer_engine import (
    CacheRule,
    FooterInput,
    FooterLayout,
    PromptCache,
    build_footer_model,
    format_expiry_clock,
    render_text,
)

T0 = 1_797_645_000.0
ITEMS = "connection,cache-ttl,session-cost"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    folder = tmp_path / "tpk"
    folder.mkdir()
    for name in (config.ITEMS_ENV, config.PRESET_ENV, "COLUMNS", "TOKENPAK_COMPANION_BUDGET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOKENPAK_HOME", str(folder))
    return folder


def show(items: str = ITEMS, **facts: object) -> str:
    layout = FooterLayout((tuple(items.split(",")),), {})
    # Below 95 columns the expiry has no clock, which depends on the time zone here.
    return render_text(build_footer_model(FooterInput(now=T0, **facts), layout, 94))


# ── The badge ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "connection,detail,said",
    [
        ("subscription", "", "Sub"),
        ("subscription", "credits", "Sub·credits"),
        ("api", "", "API"),
        ("api", "Bedrock", "API·Bedrock"),
        ("api", "Vertex", "API·Vertex"),
        ("api", "Foundry", "API·Foundry"),
        ("api", "\x1b[31mBed\nrock", "API·Bed rock"),
        ("unknown", "", "?"),
        ("", "", ""),
        ("other", "", ""),
    ],
)
def test_the_badge(connection, detail, said):
    facts = {"connection": connection, "connection_detail": detail, "cost_usd": 1.0}
    assert show("connection", **facts) == said


def test_a_question_mark_needs_a_figure():
    assert show("connection", connection="unknown") == ""
    assert show("connection", connection="unknown", cache_touched_at=T0) == "?"
    assert show("connection", connection="subscription") == "Sub"


# ── The cache ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "facts,said",
    [
        # Claude Code knows the end. Its fact has no "~".
        ({"prompt_cache": PromptCache(3600.0, T0 + 1800, True, True)}, "Cache Hot 30m00s"),
        ({"prompt_cache": PromptCache(300.0, T0 + 100, True, True)}, "Cache Warm 1m40s"),
        ({"prompt_cache": PromptCache(300.0, T0 - 5, True, True)}, "Cache Expired"),
        ({"prompt_cache": PromptCache(3600.0, None, False, True)}, "Cache Expired"),
        ({"prompt_cache": PromptCache(None, None, None, False)}, "no cache seen"),
        # Without a time of its own, the rule counts.
        ({"prompt_cache": PromptCache(), "cache_rule": CacheRule(600.0)}, "Cache Hot 10m00s"),
        ({"cache_rule": CacheRule(3600.0, approximate=True)}, "Cache Hot ~1h00m"),
        ({"cache_rule": CacheRule(1800.0, is_minimum=True)}, "Cache Hot ≥30m00s"),
        ({"cache_rule": CacheRule(label="no documented expiry")}, "Cache no documented expiry"),
        ({"cache_rule": CacheRule(label="")}, "Cache unknown"),
        ({"cache_rule": CacheRule(label="x\x1b[0m" * 40)}, "Cache " + ("x " * 16)[:31] + "…"),
    ],
)
def test_the_cache_follows_the_rule(facts, said):
    touched = {"cache_touched_at": T0, "cache_ttl_seconds": 300.0}
    assert show("connection,cache-ttl", **touched, **facts) == said


def test_the_end_of_claude_code_counts_before_the_proxy():
    known = PromptCache(3600.0, T0 + 1800, True, True)
    facts = {"cache_touched_at": T0, "prompt_cache": known, "cache_expired": True}
    assert show("connection,cache-ttl", **facts) == "Cache Hot 30m00s"
    # A cold cache that Claude Code reports stays cold.
    known = PromptCache(3600.0, None, False, True)
    assert show("connection,cache-ttl", **{**facts, "prompt_cache": known}) == "Cache Expired"


def test_a_minimum_says_maybe_after_its_time():
    rule = CacheRule(1800.0, is_minimum=True)
    assert show("connection,cache-ttl", cache_touched_at=T0 - 1700, cache_rule=rule) == (
        "Cache Warm ≥1m40s"
    )
    assert show("connection,cache-ttl", cache_touched_at=T0 - 1800, cache_rule=rule) == (
        "Cache maybe cold"
    )
    # A change of the model is sure. Then the cache is cold, with or without a clock.
    for rule in (CacheRule(1800.0, is_minimum=True), CacheRule(label="unknown")):
        facts = {"cache_touched_at": T0, "cache_rule": rule, "cache_expired": True}
        assert show("connection,cache-ttl", **facts) == "Cache Expired"


def test_the_rule_keeps_the_clock_of_a_host_without_a_timer():
    rule = CacheRule(1800.0, is_minimum=True)
    facts = {"cache_touched_at": T0, "cache_rule": rule, "clock_only": True}
    assert show("connection,cache-ttl", **facts).startswith("Cache exp ≥")


def test_a_touch_after_now_gives_no_more_than_the_lifetime():
    """The clock of another program can be a little ahead. The countdown stays full."""
    for items in ("cache-ttl", "connection,cache-ttl"):
        layout = FooterLayout((tuple(items.split(",")),), {})
        data = FooterInput(now=T0, cache_touched_at=T0 + 30, cache_ttl_seconds=300.0)
        shown = render_text(build_footer_model(data, layout))
        assert shown == f"Cache Hot 5m00s (til {format_expiry_clock(T0 + 330)})"


def test_credits_are_not_api_dollars():
    facts = {"connection": "subscription", "cost_usd": 0.5, "cost_credits": 3.0}
    assert show("connection,session-cost", **facts) == "Sub Session $0.50, 3.00 credits"


@pytest.mark.parametrize(
    "connection,detail,expected",
    [("api", "Bedrock", "API·Bedrock"), ("subscription", "credits", "Sub·credits")],
)
def test_session_label_keeps_payment_details_and_custom_order(connection, detail, expected):
    facts = dict(connection=connection, connection_detail=detail, cost_usd=0.25)
    assert show("connection,session-cost", **facts) == f"{expected} Session $0.25"
    assert show("connection,brand,session-cost", **facts) == f"{expected}  TokenPak  session $0.25"
    assert show("session-cost,connection", **facts) == f"session $0.25  {expected}"
    layout = FooterLayout((("connection",), ("session-cost",)))
    assert (
        render_text(build_footer_model(FooterInput(**facts), layout))
        == f"{expected}\nsession $0.25"
    )


def test_every_preset_includes_the_connection_badge():
    assert all("connection" in widgets for widgets in config.PRESETS.values())


@pytest.mark.parametrize("connection,kind", [("subscription", "Sub"), ("api", "API")])
def test_session_price_and_label_fit_as_whole_units(connection, kind):
    layout = FooterLayout((("connection", "session-cost"),))
    model = build_footer_model(FooterInput(connection=connection, cost_usd=1498.838), layout)
    label = f"{kind} Session"
    full = f"{label} $1498.84"
    assert len(model.segments) == 1
    assert render_text(model, len(full)) == full
    assert render_text(model, len(full) - 1) == label
    assert render_text(model, len(label)) == label
    assert render_text(model, len(label) - 1) == kind
    assert render_text(model, len(kind) - 1) == ""


def test_provider_rules_still_apply_without_the_badge():
    facts = {
        "cache_touched_at": T0 - 10,
        "cache_ttl_seconds": 300.0,
        "prompt_cache": PromptCache(3600.0, T0 + 1800, True, False),
        "cache_rule": CacheRule(label="unknown"),
        "connection": "subscription",
        "cost_usd": 0.25,
    }
    assert show("cache-ttl,session-cost", **facts) == "no cache seen  Sub Session $0.25"


# ── Money ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "item,facts,said",
    [
        ("session-cost", {"cost_usd": 0.25}, "{}$0.25"),
        ("cache-saved", {"cache_saved_usd": 0.243}, "provider cache saved {}~$0.24 last call"),
        (
            "daily-budget",
            {"daily_spent_usd": 1.0, "daily_budget_usd": 5.0},
            "today {}$1.00/$5.00",
        ),
        (
            "burn-rate",
            {"economics": {"state": {"burn_usd_per_turn": {"state": "observed", "value": 0.5}}}},
            "burn {}$0.50/turn",
        ),
    ],
)
@pytest.mark.parametrize(
    "connection,label", [("subscription", "API-equiv "), ("api", ""), ("unknown", "")]
)
def test_a_plan_shows_dollars_as_what_the_api_would_cost(item, facts, said, connection, label):
    shown = show(f"connection,{item}", connection=connection, **facts)
    if item == "session-cost":
        label = {"subscription": "Sub Session ", "api": "API Session "}.get(connection, "session ")
    assert shown.split("  ")[-1] == said.format(label)
    assert show(item, connection=connection, **facts) == said.format(label)


# ── Claude Code ─────────────────────────────────────────────────────────────


def claude(**more: object) -> dict[str, object]:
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


def plan(used: float = 40.0) -> dict[str, object]:
    return {"five_hour": {"used_percentage": used}, "seven_day": {"used_percentage": 10.0}}


def draw(payload, tmp_path, items=ITEMS, **environ):
    return _footer.format_footer(
        payload,
        client="claude",
        environ={config.ITEMS_ENV: items, **environ},
        session_dir=tmp_path,
        now_epoch=T0,
        max_columns=94,
    )


@pytest.mark.parametrize(
    "payload,environ,said",
    [
        (claude(rate_limits=plan()), {}, "Sub  Cache Hot ~1h00m  session $0.25"),
        # Above the limit of the plan, Claude Code goes on with usage credits.
        (claude(rate_limits=plan(100)), {}, "Sub·credits  Cache Hot ~5m00s"),
        # A gateway with spend limits gives only these. It can be either.
        # Five minutes or one hour: the footer does not guess.
        (claude(rate_limits={"spend_limit": {"used_percentage": 3}}), {}, "?  Cache unknown"),
        (claude(), {}, "?  Cache unknown  session $0.25"),
        (claude(), {"CLAUDE_CODE_USE_BEDROCK": "1"}, "API·Bedrock  Cache Hot ~5m00s"),
        (claude(), {"CLAUDE_CODE_USE_VERTEX": "true"}, "API·Vertex  Cache Hot ~5m00s"),
        (claude(), {"CLAUDE_CODE_USE_FOUNDRY": "1"}, "API·Foundry  Cache Hot ~5m00s"),
        (claude(rate_limits=plan()), {"CLAUDE_CODE_USE_BEDROCK": "0"}, "Sub  Cache Hot ~1h00m"),
        (claude(), {"TOKENPAK_CONNECTION": "api"}, "API  Cache Hot ~5m00s"),
        (claude(), {"TOKENPAK_CONNECTION": "Subscription "}, "Sub  Cache Hot ~1h00m"),
        (claude(), {"TOKENPAK_CONNECTION": "other"}, "?  Cache unknown"),
        # A setting of Claude Code names the lifetime also without the connection.
        (claude(), {"ENABLE_PROMPT_CACHING_1H": "1"}, "?  Cache Hot ~1h00m"),
    ],
)
def test_how_claude_code_pays(tmp_path, payload, environ, said):
    assert draw(payload, tmp_path, **environ).startswith(said)


@pytest.mark.parametrize(
    "environ,said",
    [
        # The order of Claude Code: the first one that is set counts.
        ({"FORCE_PROMPT_CACHING_5M": "1", "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"}, "~5m00s"),
        ({"CLAUDE_CODE_PROMPT_CACHE_TTL": "5m", "ENABLE_PROMPT_CACHING_1H": "1"}, "~5m00s"),
        ({"CLAUDE_CODE_PROMPT_CACHE_TTL": "2h", "ENABLE_PROMPT_CACHING_1H": "1"}, "~1h00m"),
        ({"FORCE_PROMPT_CACHING_5M": "true"}, "~1h00m"),
        # The choice of the user names the lifetime, as before.
        ({"TOKENPAK_CACHE_TTL": "10m"}, "10m00s"),
    ],
)
def test_the_settings_of_claude_code_count(tmp_path, environ, said):
    assert draw(claude(rate_limits=plan()), tmp_path, **environ).startswith(
        f"Sub  Cache Hot {said}"
    )


def test_an_api_key_with_the_long_cache(tmp_path):
    environ = {"CLAUDE_CODE_USE_VERTEX": "1", "ENABLE_PROMPT_CACHING_1H": "1"}
    assert draw(claude(), tmp_path, **environ).startswith("API·Vertex  Cache Hot ~1h00m")


@pytest.mark.parametrize(
    "known,said",
    [
        (
            {"ttl": "1h", "expires_at": T0 + 1800, "warm": True, "caching_observed": True},
            "Hot 30m00s",
        ),
        ({"ttl": "5m", "expires_at": None, "warm": False, "caching_observed": True}, "Expired"),
        ({"warm": True, "caching_observed": False}, "no cache seen"),
        # What is not a fact of the right type counts as missing.
        ({"ttl": 3600, "expires_at": "soon", "warm": "yes"}, "Hot ~1h00m"),
        ({"expires_at": float("nan")}, "Hot ~1h00m"),
        # An end beyond the longest cache is no time in seconds.
        ({"ttl": "1h", "expires_at": 1e308, "warm": True}, "Hot ~1h00m"),
        ({"ttl": "5m", "expires_at": (T0 + 100) * 1000, "warm": True}, "Hot ~1h00m"),
        # Without its lifetime, the end gives the time that is left.
        ({"expires_at": T0 + 1800, "warm": True}, "Hot 30m00s"),
        ("broken", "Hot ~1h00m"),
    ],
)
def test_what_claude_code_says_of_its_cache(tmp_path, known, said):
    line = draw(
        claude(rate_limits=plan(), prompt_cache=known), tmp_path, items="cache-ttl,connection"
    )
    assert line.split("  ")[0].removeprefix("Cache ") == said


class Guarded(dict):
    """An environment that fails when code reads a secret or lists all values."""

    SECRETS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")

    def __getitem__(self, name: str) -> str:
        assert name not in self.SECRETS, name
        return super().__getitem__(name)

    def get(self, name, default=None):
        assert name not in self.SECRETS, name
        return super().get(name, default)

    def values(self):
        raise AssertionError("values")

    def items(self):
        raise AssertionError("items")

    def __iter__(self) -> Iterator[str]:
        raise AssertionError("iter")


def test_no_key_is_read(tmp_path):
    environ = Guarded({config.ITEMS_ENV: ITEMS, **{name: "sk-x" for name in Guarded.SECRETS}})
    line = _footer.format_footer(
        claude(), client="claude", environ=environ, session_dir=tmp_path, now_epoch=T0
    )
    assert line.startswith("?  Cache")


# ── Antigravity ─────────────────────────────────────────────────────────────


def agy(**more: object) -> dict[str, object]:
    return {"session_id": "abcd1234-5678", "model": {"display_name": "Gemini"}, **more}


QUOTA = {"gemini-weekly": {"remaining_fraction": 0.5}}


@pytest.mark.parametrize(
    "payload,environ,said",
    [
        (agy(quota=QUOTA), {}, "Sub"),
        (agy(), {}, ""),
        (agy(), {"TOKENPAK_CONNECTION": "api"}, "API"),
    ],
)
def test_how_antigravity_pays(tmp_path, payload, environ, said):
    environ = {config.ITEMS_ENV: "connection", **environ}
    line = agy_statusline.format_status(
        payload, environ=environ, session_dir=tmp_path, now_epoch=T0
    )
    assert line == said


def test_antigravity_has_no_documented_lifetime(tmp_path):
    payload = agy(quota=QUOTA)
    environ = {config.ITEMS_ENV: "connection,cache-ttl"}
    _footer.touch_cache_clock(tmp_path, "abcd1234-5678", now_epoch=T0 - 10)
    line = agy_statusline.format_status(
        payload, environ=environ, session_dir=tmp_path, now_epoch=T0
    )
    assert line == "Sub  Cache unknown"
    # STOP rule: neither TOKENPAK_CACHE_TTL nor hiding the connection badge fabricates a clock.
    environ["TOKENPAK_CACHE_TTL"] = "5m"
    line = agy_statusline.format_status(
        payload, environ=environ, session_dir=tmp_path, now_epoch=T0
    )
    assert line == "Sub  Cache unknown"
    environ = {config.ITEMS_ENV: "cache-ttl"}
    line = agy_statusline.format_status(
        payload, environ=environ, session_dir=tmp_path, now_epoch=T0
    )
    assert line == "Cache unknown"

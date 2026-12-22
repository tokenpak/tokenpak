# SPDX-License-Identifier: Apache-2.0
"""The footer inside Codex: its tree, its counters, and the MCP server that gives it."""

from __future__ import annotations

import io
import json
import os
import queue
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tokenpak.companion.codex import _statusline
from tokenpak.companion.codex._statusline import CodexFooter
from tokenpak.companion.mcp import server
from tokenpak.companion.mcp.tools import ToolDef
from tokenpak.status import _footer_config as config
from tokenpak.status import _footer_state
from tokenpak.status._footer_engine import (
    WIDGET_REGISTRY,
    FooterModel,
    FooterSegment,
)

T0 = 1_797_645_000.0
URI = "ui://tokenpak/footer"
STATE = "com.openai/codex-statusline-state"
CODEX = "codex-mcp-client"

# What Codex 0.179.0 sent to a status line server, with other paths, IDs and times.
DISCOVER = {
    "jsonrpc": "2.0",
    "id": 0,
    "method": "server/discover",
    "params": {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {
                "name": CODEX,
                "title": "Codex",
                "version": "0.179.0",
            },
            "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}, "url": {}}},
        }
    },
}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {
            "experimental": {"codex/auth-change": {}},
            "extensions": {"codex/connection-lease": {}},
            "elicitation": {"form": {}, "url": {}},
        },
        "clientInfo": {"name": CODEX, "title": "Codex", "version": "0.179.0"},
    },
}
#: The turns of one thread: before the first answer, one request, three, ``/compact``, one more.
RECORDED_USAGE = [
    {"context": {}},
    {
        "context": {"context_window_size": 258400, "used_tokens": 10100, "used_percentage": 0},
        "total": {
            "total_input_tokens": 10000,
            "cache_read_input_tokens": 0,
            "cache_write_input_tokens": 0,
            "other_input_tokens": 10000,
            "output_tokens": 100,
        },
    },
    {
        "context": {"context_window_size": 258400, "used_tokens": 30300, "used_percentage": 7},
        "total": {
            "total_input_tokens": 40000,
            "cache_read_input_tokens": 18000,
            "cache_write_input_tokens": 0,
            "other_input_tokens": 22000,
            "output_tokens": 400,
        },
    },
    {
        "context": {"context_window_size": 258400, "used_tokens": 12519, "used_percentage": 0},
        "total": {
            "total_input_tokens": 80000,
            "cache_read_input_tokens": 45000,
            "cache_write_input_tokens": 0,
            "other_input_tokens": 35000,
            "output_tokens": 800,
        },
    },
    {
        "context": {"context_window_size": 258400, "used_tokens": 50500, "used_percentage": 16},
        "total": {
            "total_input_tokens": 130000,
            "cache_read_input_tokens": 81000,
            "cache_write_input_tokens": 0,
            "other_input_tokens": 49000,
            "output_tokens": 1300,
        },
    },
]


def recorded(usage=None, *, thread="01a00000-aca2-79e3-9b02-71038ad5d80a", **account):
    """The state of Codex, as it stands in the ``_meta`` of each read."""
    return {
        "account": {
            "rate_limits": [
                {
                    "limit_id": "codex",
                    "limit_name": "codex",
                    "primary_limit": {
                        "used_percent": 105.0,
                        "window_minutes": 300,
                        "resets_at": int(T0) + 2523,
                    },
                    "secondary_limit": {
                        "used_percent": 41.0,
                        "window_minutes": 10080,
                        "resets_at": int(T0) + 300_000,
                    },
                }
            ],
            **account,
        },
        "app": {"cli_version": "0.179.0", "ui_extensions_version": 1, "display_mode": "standard"},
        "config": {"statusline_items": ["model-with-reasoning", "current-dir", "thread-name"]},
        "thread": {
            "id": thread,
            "name": "one",
            "agent": {"state": "ready"},
            "model": {
                "display_name": "GPT-6-Sol",
                "id": "gpt-6-sol",
                "provider": "local",
                "reasoning_level": "medium",
                "service_tier": "fast",
                "service_tier_display_name": "Fast",
            },
            "workspace": {"cwd": "C:\\work 東"},
            "usage": RECORDED_USAGE[0] if usage is None else usage,
            "approval": {"policy": "on-request", "reviewer": "user"},
            "permissions": {
                "display_name": "Read Only",
                "profile_id": ":read-only",
                "type": "managed",
                "file_system": {"type": "restricted"},
                "network": "restricted",
            },
        },
    }


def used(total, read=0, written=0, output=0, **more):
    return {
        "context": {},
        "total": {
            "total_input_tokens": total,
            "cache_read_input_tokens": read,
            "cache_write_input_tokens": written,
            "other_input_tokens": total - read - written,
            "output_tokens": output,
        },
        **more,
    }


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """An empty home, and no choice in a variable."""
    folder = tmp_path / "tpk"
    folder.mkdir()
    for name in (
        config.ITEMS_ENV,
        config.PRESET_ENV,
        "TOKENPAK_CODEX_STATUSLINE",
        "TOKENPAK_COMPANION_BUDGET",
        "TOKENPAK_COMPANION_SESSION_DIR",
        "CODEX_HOME",
        "CODEX_THREAD_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOKENPAK_HOME", str(folder))
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(folder / "companion"))
    monkeypatch.setattr(config, "_cache", None)
    return folder


# ── The rules of Codex for a tree ───────────────────────────────────────────

#: From ``ui-extensions-versioning.json`` of Codex 0.179.0, as far as this footer uses it.
PROPS = {"col": {"gap"}, "row": {"gap", "rowGap", "wrap"}, "text": {"color"}, "badge": {"color"}}
TEXT_COLORS = {"accent", "primary", "surface", "black", "red", "green", "yellow", "blue"} | {
    f"status-{name}"
    for name in "model path branch state usage limit metadata mode thread progress".split()
}
BADGE_COLORS = {"secondary", "info", "success", "warning", "danger"}


def check_tree(tree):
    """Refuse what Codex refuses. One wrong part makes it drop the whole footer."""
    nodes, leaves = 0, 0

    def walk(node, depth):
        nonlocal nodes, leaves
        nodes += 1
        assert depth <= 16
        if isinstance(node, str):
            assert node
            leaves += len(node.encode("utf-8"))  # Refuses half a character.
            return
        kind, props, children = node["type"], node.get("props", {}), node["children"]
        assert set(node) <= {"type", "props", "children"} and set(props) <= PROPS[kind]
        if kind in ("row", "col"):
            assert type(props["gap"]) is int and props["gap"] >= 0
            assert all(isinstance(child, dict) for child in children)
        if kind == "row":
            assert props["rowGap"] == 0 and props["wrap"] == "wrap"
        if kind == "text":
            assert props.get("color", "red") in TEXT_COLORS
        if kind == "badge":
            assert props["color"] in BADGE_COLORS and len(children) == 1
        for child in children:
            walk(child, depth + 1)

    if tree is not None:
        walk(tree, 0)
    assert len(json.dumps(tree)) <= 64 * 1024 and leaves <= 16 * 1024 and nodes <= 256
    return tree


def fields(tree):
    """The fields of the tree: ``(text, element, color)``."""
    if tree is None:
        return []
    if tree["type"] in ("col", "row"):
        return [field for child in tree["children"] for field in fields(child)]
    return [(tree["children"][0], tree["type"], tree.get("props", {}).get("color"))]


def texts(tree):
    return [text for text, _kind, _color in fields(tree)]


def draw(footer, state, *, now=T0, items="cache-hit,cache-ttl", **environ):
    environ = {config.ITEMS_ENV: items, "TOKENPAK_CACHE_TTL": "5m", **environ}
    return texts(check_tree(footer.render(state, environ=environ, now=now)))


# ── What Codex says about the thread ────────────────────────────────────────


def test_the_recorded_session():
    footer = CodexFooter()
    items = "model,cwd,context,cache-hit,cache-ttl,rate-5h"
    lines = [
        draw(footer, recorded(usage), now=T0 + 5 * turn, items=items, TOKENPAK_CACHE_TTL="")
        for turn, usage in enumerate(RECORDED_USAGE)
    ]
    start = ["GPT-6-Sol", "C:\\work 東"]
    assert lines[0] == [*start, "5h 105% (42m03s)"]
    assert lines[1] == [*start, "context 0%", "5h 105% (41m58s)"]
    # recorded() carries ChatGPT subscription rate_limits -> STOP rule shows no countdown.
    assert lines[2][2:] == [
        "context 7%",
        "Cache 60.0%",
        "Cache no documented expiry",
        "5h 105% (41m53s)",
    ]
    # The counters grow also through ``/compact``, where the context becomes small.
    assert lines[3][2:5] == ["context 0%", "Cache 67.5%", "Cache no documented expiry"]
    assert lines[4][2:5] == ["context 16%", "Cache 72.0%", "Cache no documented expiry"]


def test_the_context_in_tokens():
    facts = CodexFooter().facts(recorded(RECORDED_USAGE[2]), environ={}, now=T0, wanted=())
    assert (facts.context_tokens, facts.context_window) == (30300, 258400)


def test_the_share_counts_each_token_once():
    footer = CodexFooter()
    draw(footer, recorded(used(0)))
    # 8,000 read and 500 written are a part of the 10,000.
    assert draw(footer, recorded(used(10_000, 8_000, 500)))[0] == "Cache 80.0%"


def test_the_first_read_is_only_a_start():
    """A resumed thread has large sums, and nobody knows how old they are."""
    footer = CodexFooter()
    assert draw(footer, recorded(used(90_000, 80_000))) == []
    assert draw(footer, recorded(used(90_000, 80_000)), now=T0 + 1) == []


def test_a_read_without_news_changes_nothing():
    footer, api = CodexFooter(), {"TOKENPAK_CONNECTION": "api"}
    draw(footer, recorded(used(0)), **api)
    draw(footer, recorded(used(1_000, 500)), **api)
    assert draw(footer, recorded(used(1_000, 500)), now=T0 + 100, **api) == [
        "Cache 50.0%",
        "Hot ≥3m20s (override)",
    ]
    assert draw(footer, recorded(used(1_000, 500)), now=T0 + 299, **api)[1] == "Warm ≥1s (override)"
    assert "maybe cold" in draw(footer, recorded(used(1_000, 500)), now=T0 + 301, **api)[1]


def test_an_answer_alone_does_not_warm_the_cache():
    footer, api = CodexFooter(), {"TOKENPAK_CONNECTION": "api"}
    draw(footer, recorded(used(0)), **api)
    draw(footer, recorded(used(1_000, 500)), **api)
    later = recorded(used(1_000, 500, output=900, cost={"total_cost_usd": 2.0}))
    assert draw(footer, later, now=T0 + 100, **api) == ["Cache 50.0%", "Hot ≥3m20s (override)"]


def test_a_request_without_cache():
    footer, api = CodexFooter(), {"TOKENPAK_CONNECTION": "api"}
    draw(footer, recorded(used(0)), **api)
    draw(footer, recorded(used(1_000, 500)), **api)
    # No share of 0%, and the old entry runs on.
    assert draw(footer, recorded(used(3_000, 500)), now=T0 + 100, **api) == [
        "Cache Hot ≥3m20s (override)"
    ]
    # A write alone starts the time, and has no share.
    assert draw(footer, recorded(used(4_000, 500, 1_000)), now=T0 + 101, **api) == [
        "Cache Hot ≥5m00s (override)"
    ]


@pytest.mark.parametrize("back", [used(900, 500), used(2_000, 400), used(2_000, 500, 0, 9)])
def test_a_thread_that_goes_back_starts_again(back):
    footer = CodexFooter()
    draw(footer, recorded(used(0)))
    assert draw(footer, recorded(used(1_000, 500, output=10)))
    assert draw(footer, recorded(back), now=T0 + 1) == []
    total, read = back["total"]["total_input_tokens"], back["total"]["cache_read_input_tokens"]
    assert draw(footer, recorded(used(total + 100, read + 25, output=10)))[0] == "Cache 25.0%"


def test_each_thread_has_its_own_counters():
    footer, api = CodexFooter(), {"TOKENPAK_CONNECTION": "api"}
    draw(footer, recorded(used(0), thread="A"), **api)
    draw(footer, recorded(used(1_000, 500), thread="A"), **api)
    assert draw(footer, recorded(used(50_000, 49_000), thread="B"), now=T0 + 50, **api) == []
    assert (
        draw(footer, recorded(used(60_000, 58_000), thread="B"), now=T0 + 50, **api)[0]
        == "Cache 90.0%"
    )
    assert draw(footer, recorded(used(1_000, 500), thread="A"), now=T0 + 100, **api) == [
        "Cache 50.0%",
        "Hot ≥3m20s (override)",
    ]


def test_after_a_break_nobody_knows_the_age_of_the_cache():
    """Codex reads only the thread on the screen. Its last request can be long ago."""
    footer, api = CodexFooter(), {"TOKENPAK_CONNECTION": "api"}
    draw(footer, recorded(used(0), thread="A"), **api)
    warm = used(10_000, 9_000)
    assert (
        draw(footer, recorded(warm, thread="A"), now=T0 + 10, **api)[1] == "Hot ≥5m00s (override)"
    )
    draw(footer, recorded(used(0), thread="B"), now=T0 + 11, **api)
    back = recorded(used(20_000, 17_000), thread="A")
    assert draw(footer, back, now=T0 + 2_700, **api) == ["Cache 80.0%"]
    assert draw(footer, back, now=T0 + 2_701, **api) == ["Cache 80.0%"]
    following = recorded(used(30_000, 26_000), thread="A")
    assert draw(footer, following, now=T0 + 2_702, **api) == [
        "Cache 90.0%",
        "Hot ≥5m00s (override)",
    ]


def test_it_forgets_the_threads_that_were_not_read_for_the_longest_time():
    footer = CodexFooter()
    for number in range(40):
        draw(footer, recorded(used(0), thread="main"))
        draw(footer, recorded(used(0), thread=f"t{number}"))
    assert len(footer._threads) == _statusline._MAX_THREADS
    assert {"main", "t39", "t9"} <= footer._threads.keys() and "t8" not in footer._threads


@pytest.mark.parametrize(
    "broken",
    [
        {"total_input_tokens": None},
        {"total_input_tokens": True},
        {"total_input_tokens": 5_000.5},
        {"total_input_tokens": "5000"},
        {"total_input_tokens": 2**63},
        {"total_input_tokens": 10**400},
        {"output_tokens": -1},
        {"output_tokens": True},
        {"cache_write_input_tokens": 99_999},
    ],
)
def test_wrong_counters_are_not_read(broken):
    footer, api = CodexFooter(), {"TOKENPAK_CONNECTION": "api"}
    draw(footer, recorded(used(0)), **api)
    draw(footer, recorded(used(1_000, 500)), **api)
    wrong = used(5_000, 1_000)
    wrong["total"].update(broken)
    assert draw(footer, recorded(wrong), now=T0 + 100, **api) == [
        "Cache 50.0%",
        "Hot ≥3m20s (override)",
    ]
    assert draw(footer, recorded(used(2_000, 600)), now=T0 + 100, **api)[0] == "Cache 10.0%"


@pytest.mark.parametrize("thread", ["", "../../x", "a" * 65, "東", None, 5, ["a"]])
def test_a_wrong_thread_id_has_no_memory(thread, tmp_path):
    footer = CodexFooter()
    folder = {"TOKENPAK_COMPANION_SESSION_DIR": str(tmp_path)}
    draw(footer, recorded(used(0), thread=thread), **folder)
    assert draw(footer, recorded(used(1_000, 500), thread=thread), **folder) == []
    assert footer._threads == {}


@pytest.mark.parametrize(
    "model,variable,said",
    [
        ("gpt-6-sol", "", "Hot ≥30m00s"),
        ("gpt-6-sol", "10m", "Hot ≥10m00s (override)"),
        ("gpt-4o", "", "Hot ≥5m00s"),  # The price list has no lifetime for it.
        ("claude-opus-5-5", "", "Hot ≥5m00s"),  # It has two. The short one is sure.
        ("gpt-99-new", "", "Hot ≥5m00s"),
        ("", "", "Hot ≥5m00s"),
        (None, "", "Hot ≥5m00s"),
    ],
)
def test_the_lifetime_of_the_cache(model, variable, said):
    footer = CodexFooter()
    for usage in (used(0), used(1_000, 500)):
        state = recorded(usage)
        state["thread"]["model"]["id"] = model
        shown = draw(footer, state, TOKENPAK_CONNECTION="api", TOKENPAK_CACHE_TTL=variable)
    assert shown == ["Cache 50.0%", said]


def test_what_the_proxy_knows_of_the_thread(tmp_path):
    (tmp_path / "status").mkdir()
    document = {
        "session_id": "A",
        "generated_at": T0,
        "expires_at": T0 + 10,
        "session_economics": {
            "as_of": "2026-12-19T01:50:30Z",
            "state": {"cache_ttl_seconds": {"state": "observed", "value": 3600}},
            "runway": {"guard_state": "hard_stop"},
        },
    }
    (tmp_path / "status" / "A.json").write_text(json.dumps(document), encoding="utf-8")
    folder = {"TOKENPAK_COMPANION_SESSION_DIR": str(tmp_path), "TOKENPAK_CONNECTION": "api"}
    footer, items = CodexFooter(), "cache-ttl,guard"
    draw(footer, recorded(used(0), thread="A"), items=items, **folder)
    state = recorded(used(1_000, 500), thread="A")
    assert draw(footer, state, items=items, **folder) == ["Cache Hot ≥1h00m", "guard hard_stop"]
    document["session_economics"]["state"]["cache_state"] = "expired"
    (tmp_path / "status" / "A.json").write_text(json.dumps(document), encoding="utf-8")
    assert draw(footer, state, items="cache-ttl", **folder) == ["Cache Expired"]
    assert draw(footer, state, now=T0 + 30, items="cache-ttl", **folder) == ["Cache Expired"]
    # A request after that status has warmed the cache again.
    later = recorded(used(2_000, 1_500), thread="A")
    assert draw(footer, later, now=T0 + 31, items="cache-ttl", **folder) == ["Cache Hot ≥1h00m"]
    # After the snapshot expires, the TOKENPAK_CACHE_TTL="5m" override applies.
    assert draw(footer, later, now=T0 + 91, items=items, **folder) == [
        "Cache Hot ≥4m00s (override)"
    ]


@pytest.mark.parametrize(
    "cost,said",
    [
        ({"total_cost_usd": 0.4213}, ["session API-equiv $0.4213"]),
        ({"total_credits": 3.5}, ["session 3.50 credits"]),
        (
            {"total_cost_usd": 0.4213, "total_credits": 3.5},
            ["session API-equiv $0.4213, 3.50 credits"],
        ),
        ({"total_cost_usd": -1, "total_credits": "3"}, []),
        ({}, []),
        (None, []),
    ],
)
def test_credits_are_no_dollars(cost, said):
    assert draw(CodexFooter(), recorded({"cost": cost}), items="session-cost") == said


def window(used_percent, minutes, resets_at=None):
    return {"used_percent": used_percent, "window_minutes": minutes, "resets_at": resets_at}


def limits(*buckets):
    return [
        {"limit_id": name, "limit_name": None, "primary_limit": first, "secondary_limit": second}
        for name, first, second in buckets
    ]


@pytest.mark.parametrize(
    "buckets,found",
    [
        # The length of a window says what it is, not its place.
        (
            limits(("codex", window(12, 10080), window(130, 300))),
            [("7d", "7d", 12), ("5h", "5h", 130)],
        ),
        (limits(("codex", None, window(5, 300))), [("5h", "5h", 5)]),
        (limits(("codex", window(90, 43200), None)), [("other", "30d", 90)]),
        (limits(("codex", window(90, 45), None)), [("other", "45m", 90)]),
        (limits(("codex", window(90, None), None)), [("other", "limit", 90)]),
        (
            limits(("codex", window(90, 0), window(80, True))),
            [("other", "limit", n) for n in (90, 80)],
        ),
        # A limit for one model is not the limit of the plan.
        (
            limits(("codex", window(10, 300), None), ("gpt-6-sol", window(99, 300), None)),
            [("5h", "5h", 10), ("other", "gpt-6-sol 5h", 99)],
        ),
        (limits(("codex", window(None, 300), window("x", 10080))), []),
        (limits(("codex", window(-1, 300), window(float("nan"), 10080))), []),
        ([None, 5, {}, {"limit_id": "codex", "primary_limit": [1]}], []),
        ({"limit_id": "codex"}, []),
        (5, []),
        (None, []),
    ],
)
def test_the_limits_of_the_plan(buckets, found):
    facts = CodexFooter().facts(recorded(rate_limits=buckets), environ={}, now=T0, wanted=())
    assert [(limit.kind, limit.label, limit.used_percent) for limit in facts.limits] == found


def test_the_names_of_the_model_and_the_folder():
    state = recorded()
    state["thread"]["model"]["display_name"] = ""
    state["thread"]["workspace"]["cwd"] = os.path.join(os.path.expanduser("~"), "work")
    assert draw(CodexFooter(), state, items="model,cwd") == ["gpt-6-sol", f"~{os.sep}work"]


def test_a_start_without_the_proxy():
    assert draw(CodexFooter(), recorded(), items="proxy-status", TOKENPAK_PROXY_OFFLINE="1") == [
        "proxy off"
    ]


def test_a_named_limit():
    buckets = limits(("gpt-6-sol", window(99, 300, T0 + 60), None))
    buckets[0]["limit_name"] = "GPT-6-Sol"
    state = recorded(rate_limits=buckets)
    assert draw(CodexFooter(), state, items="rate-other") == ["GPT-6-Sol 5h 99% (1m00s)"]


def test_the_branch_of_a_work_tree(tmp_path):
    main, work = tmp_path / "main", tmp_path / "work"
    record = main / ".git" / "worktrees" / "work"
    record.mkdir(parents=True)
    (record / "HEAD").write_text("ref: refs/heads/feat/東\n", encoding="utf-8")
    (work / "deep").mkdir(parents=True)
    (work / ".git").write_text(f"gitdir: {record}\n", encoding="utf-8")
    state = recorded()
    state["thread"]["workspace"]["cwd"] = str(work / "deep")
    assert draw(CodexFooter(), state, items="git-branch") == ["git feat/東"]


@pytest.mark.parametrize(
    "state",
    [
        None,
        [1],
        {},
        {"account": None, "thread": None},
        {"account": [], "thread": []},
        {"thread": {"model": "x", "usage": [], "workspace": {"cwd": 5}, "id": {}}},
        {"thread": {"model": {"display_name": "\x1b[31m|\n"}, "usage": {"context": {"a": 1}}}},
        {"thread": {"usage": {"context": {"used_percentage": "7", "used_tokens": True}}}},
    ],
)
def test_a_state_without_facts(state):
    said = draw(CodexFooter(), state, items=",".join(WIDGET_REGISTRY))
    assert said == ["TokenPak"]


def test_the_hooks_of_codex_give_the_spend_of_today(tmp_path):
    _footer_state.record_budget_snapshot(tmp_path, daily_usd=1.5, budget_usd=5.0, now_epoch=T0)
    folder = {"TOKENPAK_COMPANION_SESSION_DIR": str(tmp_path)}
    assert draw(CodexFooter(), recorded(), items="daily-budget", **folder) == [
        "today API-equiv $1.50/$5.00"
    ]


# ── The tree ────────────────────────────────────────────────────────────────


def test_one_row_wraps_and_more_rows_stand_below_each_other(home):
    footer, usage = CodexFooter(), RECORDED_USAGE[2]
    one = check_tree(footer.render(recorded(usage), environ={}, now=T0))
    assert one["type"] == "row"
    (home / "footer.json").write_text(
        json.dumps(
            {"clients": {"codex": {"preset": "all", "rows": [["model", "cwd"], ["@default"]]}}}
        ),
        encoding="utf-8",
    )
    two = check_tree(footer.render(recorded(usage), environ={}, now=T0))
    assert two["type"] == "col" and [row["type"] for row in two["children"]] == ["row", "row"]
    assert texts(two["children"][0]) == ["GPT-6-Sol", "C:\\work 東"]


def test_an_empty_footer_is_null():
    assert CodexFooter().render(recorded(), environ={config.ITEMS_ENV: "git-branch"}) is None
    assert _statusline._tree(FooterModel(())) is None


TONES = "neutral accent model path branch state usage limit ok warn danger new".split()


@pytest.mark.parametrize("alert", [False, True])
@pytest.mark.parametrize("name", WIDGET_REGISTRY)
def test_codex_knows_each_widget_in_each_tone(name, alert):
    segments = tuple(FooterSegment(name, "a", 1, tone, alert) for tone in TONES)
    tree = check_tree(_statusline._tree(FooterModel((segments,))))
    kinds = {child["type"] for child in tree["children"]}
    badge = alert and name in _statusline._BADGES or name in _statusline._ALWAYS_BADGES
    assert kinds == {"badge" if badge else "text"}


def test_a_warning_has_a_color():
    segments = (
        FooterSegment("guard", "guard blocked", 1, "danger", True),
        FooterSegment("rate-5h", "5h 80%", 1, "warn", True),
        FooterSegment("recall", "memory available", 1, "neutral", False),
    )
    assert fields(_statusline._tree(FooterModel((segments,)))) == [
        ("guard blocked", "badge", "danger"),
        ("5h 80%", "text", "yellow"),
        ("memory available", "text", None),
    ]


def test_the_largest_footer_stays_in_the_limits():
    rows = tuple(
        (FooterSegment(name, "\U0001f600" * 5_000, 1, "danger", True),) for name in WIDGET_REGISTRY
    )
    check_tree(_statusline._tree(FooterModel(rows)))


def test_long_texts_of_the_client():
    state = recorded({"cost": {"total_cost_usd": 1e300}})
    marks = "e\u0301" + "\u0301" * 9_000
    state["thread"]["workspace"]["cwd"] = state["thread"]["model"]["display_name"] = marks
    state["account"]["rate_limits"] = limits((marks, window(1e300, 10**30), None))
    said = draw(CodexFooter(), state, items=",".join(WIDGET_REGISTRY))
    assert len(said) == 7 and max(map(len, said)) == _statusline._MAX_TEXT
    assert "Sub" in said


def test_a_read_uses_no_network_database_or_program(home, tmp_path, monkeypatch):
    """It counts attempts, because a failure that somebody catches is also one."""
    attempts = []

    def count(name):
        def attempt(*_args, **_options):
            attempts.append(name)
            raise OSError(name)

        return attempt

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
    monkeypatch.setenv("TOKENPAK_COMPANION_SESSION_DIR", str(tmp_path))
    monkeypatch.setenv(config.ITEMS_ENV, ",".join(WIDGET_REGISTRY))
    connection, sent = connect(monkeypatch)
    for number, usage in enumerate(RECORDED_USAGE, 1):
        ask(connection, "resources/read", number, uri=URI, _meta={STATE: recorded(usage)})
    assert [answer["id"] for answer in sent] == [1, 2, 3, 4, 5] and attempts == []
    last = texts(json.loads(sent[4]["result"]["contents"][0]["text"]))
    assert "memory available" in last and "Cache 72.0%" in last


# ── The MCP server ──────────────────────────────────────────────────────────


def connect(monkeypatch, client=CODEX, **params):
    """A connection, and the list of what it sends."""
    sent = []
    monkeypatch.setattr(server, "_send", sent.append)
    connection = server._Connection(server.CompanionState())
    if client is not None:
        ask(connection, "initialize", 1, clientInfo={"name": client}, **params)
        sent.clear()
    return connection, sent


def ask(connection, method, number=7, **params):
    request = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
    connection.receive(json.dumps(request).encode())


@pytest.mark.parametrize(
    "client,switch,offered",
    [
        (CODEX, None, True),
        (CODEX, "1", True),
        (CODEX, "0", False),
        (CODEX, " OFF ", False),
        (CODEX, "no", False),
        (CODEX, "False", False),
        (CODEX, "auto", True),
        ("codex-next", None, False),
        ("codex-next", "true", True),
        ("claude-code", None, False),
        ("claude-code", "1", False),
        ("antigravity", "on", False),
        (None, None, False),
        (None, "yes", True),
        (None, "0", False),
        (5, None, False),
        (5, "1", True),
    ],
)
def test_only_codex_gets_the_footer(monkeypatch, client, switch, offered):
    # These two stand also in the environment of a Claude Code that runs inside Codex.
    monkeypatch.setenv("CODEX_HOME", "/codex")
    monkeypatch.setenv("CODEX_THREAD_ID", "01a00000")
    if switch is not None:
        monkeypatch.setenv("TOKENPAK_CODEX_STATUSLINE", switch)
    connection, sent = connect(monkeypatch, None)
    ask(connection, "initialize", **({} if client is None else {"clientInfo": {"name": client}}))
    ask(connection, "tools/list")
    ask(connection, "resources/list")
    ask(connection, "resources/templates/list")
    ask(connection, "resources/read", uri=URI)
    capabilities, tools = sent[0]["result"]["capabilities"], sent[1]["result"]["tools"]
    footers = [tool for tool in tools if tool["name"] == "tokenpak_statusline"]
    if offered:
        assert capabilities == {"tools": {}, "resources": {}}
        assert footers == [tools[-1]] and footers[0]["title"]
        (entry,) = footers[0]["_meta"]["openai/ui"]["entrypoints"]
        assert entry == {"type": "statusline", "resourceUri": URI}
        assert [item["uri"] for item in sent[2]["result"]["resources"]] == [URI]
        assert sent[3]["result"] == {"resourceTemplates": []}
        (content,) = sent[4]["result"]["contents"]
        assert content["uri"] == URI and content["mimeType"] == "application/json"
    else:
        assert capabilities == {"tools": {}} and footers == []
        assert [answer["error"]["code"] for answer in sent[2:]] == [-32601] * 3
    assert "tokenpak_statusline" not in {tool.name for tool in server.TOOLS}


def test_the_last_initialize_counts(monkeypatch):
    connection, sent = connect(monkeypatch)
    ask(connection, "initialize", clientInfo={"name": "claude-code"})
    ask(connection, "resources/list")
    assert "resources" not in sent[0]["result"]["capabilities"] and "error" in sent[1]


@pytest.mark.parametrize(
    "wanted,version",
    [
        ("2025-06-18", "2025-06-18"),
        ("2024-11-05", "2024-11-05"),
        ("2099-01-01", "2024-11-05"),
        (None, "2024-11-05"),
        ([], "2024-11-05"),
    ],
)
def test_the_version_of_the_protocol(monkeypatch, wanted, version):
    connection, sent = connect(monkeypatch, None)
    ask(connection, "initialize", protocolVersion=wanted)
    assert sent[0]["result"]["protocolVersion"] == version


def test_the_start_of_the_recorded_session(monkeypatch):
    connection, sent = connect(monkeypatch, None)
    for message in (
        DISCOVER,
        INITIALIZE,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {"_meta": {"progressToken": 0}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "resources/read",
            "params": {
                "_meta": {STATE: recorded(RECORDED_USAGE[1]), "progressToken": 1},
                "uri": URI,
            },
        },
    ):
        connection.receive(json.dumps(message).encode())
    assert [answer["id"] for answer in sent] == [0, 1, 2, 3]
    assert sent[0]["error"]["code"] == -32601  # Then Codex goes on with ``initialize``.
    assert sent[1]["result"]["protocolVersion"] == "2025-06-18"
    assert "context 0%" in texts(check_tree(json.loads(sent[3]["result"]["contents"][0]["text"])))


@pytest.mark.parametrize(
    "line,number,code",
    [
        (b"[]", None, -32600),
        (b'[{"id": 1, "method": "ping"}]', None, -32600),
        (b"5", None, -32600),
        (b"null", None, -32600),
        (b'{"id": null, "method": "ping"}', None, -32600),
        (b'{"id": true, "method": "ping"}', None, -32600),
        (b'{"id": [1], "method": "ping"}', None, -32600),
        (b'{"id": 1}', 1, -32600),
        (b'{"id": 1, "method": 5}', 1, -32600),
        (b'{"id": 1, "method": "ping", "params": [1]}', 1, -32602),
        (b'{"id": 1, "method": "ping", "params": "x"}', 1, -32602),
        (b'{"id": 1, "method": "nothing"}', 1, -32601),
        (b'{"id": 1, "method": "tools/call", "params": null}', 1, -32602),
        (b'{"id": 1, "method": "tools/call", "params": {"name": ["a"]}}', 1, -32602),
        (b'{"id": 1, "method": "tools/call", "params": {"name": "a", "arguments": []}}', 1, -32602),
        (b'{"id": 1, "method": "resources/read", "params": null}', 1, -32602),
        (b'{"id": 1, "method": "resources/read", "params": {"uri": "ui://x"}}', 1, -32602),
        (
            b'{"id": 1, "method": "resources/read", "params": {"uri": "%s/"}}' % URI.encode(),
            1,
            -32602,
        ),
    ],
)
def test_a_wrong_request_gets_an_error(monkeypatch, line, number, code):
    connection, sent = connect(monkeypatch)
    connection.receive(line)
    assert [(answer["id"], answer["error"]["code"]) for answer in sent] == [(number, code)]
    ask(connection, "ping")
    assert sent[1] == {"jsonrpc": "2.0", "id": 7, "result": {}}


@pytest.mark.parametrize("number", [0, -3, "", "a-1", "東"])
def test_each_id_comes_back(monkeypatch, number):
    connection, sent = connect(monkeypatch)
    ask(connection, "ping", number)
    assert sent == [{"jsonrpc": "2.0", "id": number, "result": {}}]


def test_a_notification_never_gets_an_answer(monkeypatch):
    ran = tool(monkeypatch, lambda _state, _args: "done")
    connection, sent = connect(monkeypatch)
    for method in ("initialize", "ping", "tools/list", "tools/call", "resources/read", "x", None):
        request = {"jsonrpc": "2.0", "method": method, "params": {"name": "slow", "uri": URI}}
        connection.receive(json.dumps(request).encode())
    connection.receive(b'{"method": "ping", "params": [1]}')
    connection.close()
    assert sent == [] and ran == []


def test_null_for_no_parameters(monkeypatch):
    connection, sent = connect(monkeypatch)
    for method in ("initialize", "ping", "tools/list"):
        connection.receive(json.dumps({"id": 1, "method": method, "params": None}).encode())
    assert len(sent) == 3 and all("result" in answer for answer in sent)


@pytest.mark.parametrize("meta", [None, [], {}, {STATE: None}, {STATE: [1]}])
def test_a_read_without_state_shows_the_local_fields(monkeypatch, meta):
    monkeypatch.setenv(config.ITEMS_ENV, "brand,model")
    connection, sent = connect(monkeypatch)
    ask(connection, "resources/read", uri=URI, _meta=meta)
    assert texts((json.loads(sent[0]["result"]["contents"][0]["text"]))) == ["TokenPak"]


def test_an_empty_footer_is_the_text_null(monkeypatch):
    monkeypatch.setenv(config.ITEMS_ENV, "model")
    connection, sent = connect(monkeypatch)
    ask(connection, "resources/read", uri=URI)
    assert sent[0]["result"]["contents"][0]["text"] == "null"


def test_an_unexpected_error_does_not_end_the_server(monkeypatch, capsys):
    def fail(*_args, **_kwargs):
        raise RuntimeError("private text")

    connection, sent = connect(monkeypatch)
    monkeypatch.setattr(CodexFooter, "render", fail)
    ask(connection, "resources/read", uri=URI)
    ask(connection, "ping", 8)
    assert sent[0]["error"] == {"code": -32603, "message": "Internal error"}
    assert sent[1]["id"] == 8 and "private" not in "".join(capsys.readouterr())


# ── Tools on their own thread ───────────────────────────────────────────────


def tool(monkeypatch, handler):
    """Put a tool with the name ``slow`` into the server. Returns the arguments of its calls."""
    ran = []

    def run(state, args):
        ran.append(args)
        return handler(state, args)

    monkeypatch.setattr(server, "TOOLS", [ToolDef("slow", "", {}, run)])
    return ran


def test_a_slow_tool_does_not_hold_the_footer(monkeypatch):
    go = threading.Event()
    ran = tool(monkeypatch, lambda _state, args: str(go.wait(30)) + args.get("n", ""))
    connection, sent = connect(monkeypatch)
    try:
        ask(connection, "tools/call", 1, name="slow", arguments={"n": "a"})
        ask(connection, "tools/call", 2, name="slow", arguments={"n": "b"})
        ask(connection, "tools/call", 3, name="slow", arguments=None)
        ask(connection, "resources/read", 4, uri=URI, _meta={STATE: recorded()})
        ask(connection, "ping", 5)
        ask(connection, "tools/list", 6)
        ask(connection, "tools/call", 7, name="tokenpak_statusline")
        assert [answer["id"] for answer in sent] == [4, 5, 6, 7]
        assert URI in sent[3]["result"]["content"][0]["text"]
    finally:
        go.set()
        connection.close()
    # The end of the input waits for the open calls. They keep their order.
    assert [answer["id"] for answer in sent[4:]] == [1, 2, 3]
    assert [answer["result"]["content"][0]["text"] for answer in sent[4:]] == [
        "Truea",
        "Trueb",
        "True",
    ]
    assert ran == [{"n": "a"}, {"n": "b"}, {}]


def test_a_tool_that_is_interrupted_does_not_stop_the_next_one(monkeypatch):
    def stop_once(_state, args):
        if args:
            raise KeyboardInterrupt
        return "fine"

    tool(monkeypatch, stop_once)
    connection, sent = connect(monkeypatch)
    ask(connection, "tools/call", 1, name="slow", arguments={"a": 1})
    ask(connection, "tools/call", 2, name="slow")
    connection.close()
    assert sent[0]["error"]["code"] == -32603
    assert sent[1]["result"]["content"][0]["text"] == "fine"


@pytest.mark.parametrize("end", [SystemExit(3), ValueError("wrong"), RecursionError()])
def test_a_tool_that_fails_does_not_stop_the_next_one(monkeypatch, end):
    def fail_once(_state, args):
        if args:
            raise end
        return "fine"

    tool(monkeypatch, fail_once)
    connection, sent = connect(monkeypatch)
    ask(connection, "tools/call", 1, name="slow", arguments={"a": 1})
    ask(connection, "tools/call", 2, name="slow")
    ask(connection, "tools/call", 3, name="tokenpak_nothing")
    connection.close()
    texts = [answer["result"]["content"][0]["text"] for answer in sent[:2]]
    assert json.loads(texts[0]) == {"error": str(end)} and texts[1] == "fine"
    assert sent[2]["error"] == {"code": -32601, "message": "Unknown tool: tokenpak_nothing"}


def test_a_result_that_is_no_json(monkeypatch, capsys):
    tool(monkeypatch, lambda _state, args: object() if args else "fine")
    connection = server._Connection(server.CompanionState())
    ask(connection, "tools/call", 1, name="slow", arguments={"a": 1})
    ask(connection, "tools/call", 2, name="slow")
    connection.close()
    answers = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [answer["id"] for answer in answers] == [1, 2]
    assert answers[0]["error"]["code"] == -32603 and "result" in answers[1]


def test_a_client_that_is_gone(monkeypatch):
    """Each answer fails. The thread of the tools must still come to its end."""

    class Closed(io.StringIO):
        def write(self, _text):
            raise BrokenPipeError

    ran = tool(monkeypatch, lambda _state, _args: "x")
    monkeypatch.setattr(sys, "stdout", Closed())
    connection = server._Connection(server.CompanionState())
    for number in (1, 2):
        ask(connection, "tools/call", number, name="slow")
    connection.close()
    assert len(ran) == 2
    with pytest.raises(BrokenPipeError):
        ask(connection, "ping")


def test_one_answer_at_a_time(monkeypatch):
    held = []

    class Output(io.StringIO):
        def write(self, text):
            held.append(server._stdout_lock.locked())
            return super().write(text)

        def flush(self):
            held.append(server._stdout_lock.locked())

    output = Output()
    monkeypatch.setattr(sys, "stdout", output)
    server._send({"a": "東"})
    assert held == [True, True] and output.getvalue() == '{"a": "\\u6771"}\n'
    assert not server._stdout_lock.locked()


# ── The server as its own process ───────────────────────────────────────────

SLOW_SERVER = """
import os, sys, time
from tokenpak.companion.mcp import server, tools

def slow(state, args):
    while not os.path.exists(args["until"]):
        time.sleep(0.02)
    return args["say"]

server.TOOLS.append(tools.ToolDef("slow", "", {}, slow))
server.main()
"""


def test_the_process_answers_while_a_tool_runs(tmp_path):
    """Real pipes. On Windows their text mode would not read UTF-8."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("TOKENPAK_")}
    env.pop("PYTHONIOENCODING", None)
    env.pop("PYTHONUTF8", None)
    env |= {
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "PYTHONPATH": str(Path(server.__file__).parents[3]),
        "TOKENPAK_HOME": str(tmp_path / "tpk"),
        "TOKENPAK_COMPANION_JOURNAL_DIR": str(tmp_path / "tpk" / "companion"),
        config.ITEMS_ENV: "cwd",
    }
    process = subprocess.Popen(
        [sys.executable, "-c", SLOW_SERVER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=tmp_path,
        env=env,
    )
    answers: queue.Queue[bytes] = queue.Queue()

    def read():
        for line in process.stdout:
            answers.put(line)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    def send(message):
        process.stdin.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        process.stdin.flush()

    def answer():
        return json.loads(answers.get(timeout=60))

    release = tmp_path / "東"
    call = {"name": "slow", "arguments": {"until": str(release), "say": "café 東"}}
    look = {"uri": URI, "_meta": {STATE: recorded()}}
    try:
        send(INITIALIZE)
        assert answer()["id"] == 1
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": call})
        send({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": look})
        first = answer()
        assert first["id"] == 3
        assert texts((json.loads(first["result"]["contents"][0]["text"]))) == ["C:\\work 東"]
        send({"jsonrpc": "2.0", "id": 4, "method": "ping"})
        assert answer()["id"] == 4
        release.touch()
        process.stdin.close()  # The open call still gets its answer.
        last = answer()
        assert last["id"] == 2 and last["result"]["content"][0]["text"] == "café 東"
        assert process.wait(60) == 0
        reader.join(60)
        assert answers.empty()
        errors = process.stderr.read().decode()
        assert errors.count("\n") == 1 and errors.rstrip().endswith("ready")
    finally:
        process.kill()
        process.wait(60)
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()


def test_the_footer_does_not_slow_the_start_of_the_server():
    """No other client needs the footer, and Codex asks for it after the start."""
    code = (
        "import sys, tokenpak.companion.mcp.server\n"
        "print([name for name in sys.modules if 'footer' in name or 'statusline' in name])"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        env=os.environ | {"PYTHONPATH": str(Path(server.__file__).parents[3])},
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    assert done.stdout.strip() == "[]"


# ── How Codex pays, and the cache rules of each way ─────────────────────────


def paid(footer, *steps, items="connection,cache-ttl", account=None, **environ):
    """Draw each step: (seconds after T0, usage, changes of the model).

    The counters of Codex are sums. A time between two changes above 10 seconds is a
    break, which gives no time.
    """
    environ.setdefault("TOKENPAK_CACHE_TTL", "")
    shown = []
    for seconds, usage, model in steps:
        state = recorded(usage, **(account or {}))
        state["thread"]["model"].update(model)
        shown.append(draw(footer, state, now=T0 + seconds, items=items, **environ))
    return shown


def test_a_chatgpt_sign_in_has_no_clock():
    steps = [(0, used(0), {}), (5, used(1_000, 500), {})]
    assert paid(CodexFooter(), *steps)[-1] == ["Sub", "Cache no documented expiry"]


def test_an_api_key_keeps_the_cache_at_least_30_minutes():
    footer, api = CodexFooter(), {"TOKENPAK_CONNECTION": "api"}
    steps = [(0, used(0), {}), (5, used(1_000, 500), {}), (605, used(1_000, 500), {})]
    shown = paid(footer, *steps, **api)
    assert shown[1:] == [["API", "Cache Hot ≥30m00s"], ["API", "Cache Hot ≥20m00s"]]
    # A read moves the end.
    steps = [(610, used(2_000, 1_400), {}), (2_410, used(2_000, 1_400), {})]
    assert paid(footer, *steps, **api) == [
        ["API", "Cache Hot ≥30m00s"],
        ["API", "Cache maybe cold"],
    ]


def test_a_cache_of_12_hours_counts_from_its_write():
    footer, api = CodexFooter(), {"TOKENPAK_CONNECTION": "api", "TOKENPAK_CACHE_TTL": "12h"}
    write, read = used(1_000, 0, 1_000), used(2_000, 1_000, 1_000)
    steps = [(0, used(0), {}), (5, write, {}), (3_600, write, {}), (3_605, read, {})]
    assert paid(footer, *steps, **api)[-1] == ["API", "Cache Hot ≥11h00m (override)"]


def test_a_read_keeps_a_cache_of_12_hours_30_minutes():
    footer, api = CodexFooter(), {"TOKENPAK_CONNECTION": "api", "TOKENPAK_CACHE_TTL": "12h"}
    write, read = used(1_000, 0, 1_000), used(2_000, 1_000, 1_000)
    steps = [(0, used(0), {}), (5, write, {}), (42_595, write, {}), (42_600, read, {})]
    steps.append((43_300, read, {}))
    # The write ends at 43,205 seconds, the read at 44,400.
    assert paid(footer, *steps, **api)[-1] == ["API", "Cache Hot ≥18m20s (override)"]


def test_a_cache_of_12_hours_that_the_footer_saw_only_read():
    footer, api = CodexFooter(), {"TOKENPAK_CONNECTION": "api", "TOKENPAK_CACHE_TTL": "12h"}
    steps = [(0, used(1_000, 0, 1_000), {}), (5, used(2_000, 1_000, 1_000), {})]
    assert paid(footer, *steps, **api)[-1] == ["API", "Cache Hot ≥30m00s (override)"]


@pytest.mark.parametrize("first,then", [("", "gpt-6-sol"), ("gpt-6-sol", "")])
def test_a_model_that_codex_does_not_name_is_no_change(first, then):
    footer, api = CodexFooter(), {"TOKENPAK_CONNECTION": "api"}
    steps = [(0, used(0), {"id": first}), (5, used(1_000, 500), {"id": first})]
    steps.append((10, used(1_000, 500), {"id": then}))
    assert paid(footer, *steps, **api)[-1][1].startswith("Cache Hot")


def test_without_plan_limits_nobody_knows():
    steps = [(0, used(0), {}), (5, used(1_000, 500), {})]
    shown = paid(CodexFooter(), *steps, account={"rate_limits": []})
    assert shown[-1] == ["?", "Cache unknown"]
    assert paid(CodexFooter(), (0, used(0), {}), account={"rate_limits": []}) == [[]]


@pytest.mark.parametrize("change", [{"id": "gpt-6-mini"}, {"reasoning_level": "high"}])
def test_a_new_model_or_effort_makes_the_cache_cold(change):
    footer, api = CodexFooter(), {"TOKENPAK_CONNECTION": "api"}
    steps = [(0, used(0), {}), (5, used(1_000, 500), {}), (10, used(1_000, 500), change)]
    assert paid(footer, *steps, **api)[-1] == ["API", "Cache Expired"]
    # The cache of the first model is still there.
    assert paid(footer, (15, used(1_000, 500), {}), **api) == [["API", "Cache Hot ≥29m50s"]]
    assert paid(footer, (16, used(1_000, 500), change), **api) == [["API", "Cache Expired"]]
    # The next request writes a new cache.
    assert paid(footer, (20, used(2_000, 500, 900), {}), **api) == [["API", "Cache Hot ≥30m00s"]]


def test_chat_gpt_sign_in_keeps_stop_rule_without_the_badge():
    steps = [(0, used(0), {}), (5, used(1_000, 500), {})]
    assert paid(CodexFooter(), *steps, items="cache-ttl")[-1] == ["Cache no documented expiry"]

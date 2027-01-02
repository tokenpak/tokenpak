# SPDX-License-Identifier: Apache-2.0
"""What the web dashboard says about a number that is unknown, not complete or old.

An unknown number is never shown as 0, a count that is not complete says so, and no
number stays on the page under the name of another time window.
"""

from __future__ import annotations

import json
import re

import pytest

from tests.proxy.test_dashboard_claims import CACHE, RECORDS, _cache, _page, _summary
from tests.proxy.test_dashboard_claims_stores import GUARD, HOUR, _events, audit, server
from tests.proxy.test_dashboard_new_routes import _get
from tests.proxy.test_dashboard_polling import needs_node, run_page
from tokenpak.dashboard import DASHBOARD_DIR

__all__ = ["HOUR", "audit", "server"]  # The two fixtures are used by name.

SUMMARY = "/v1/dashboard/summary"

# JSON has no NaN. A number that is too large for a float, such as 1e999 or an integer
# with 401 digits, becomes Infinity in the page.
NO_NUMBER = {
    "null": None,
    "bool": True,
    "text": "3",
    "negative": -1,
    "NaN": float("nan"),
    "infinity": float("inf"),
    "huge": 10**400,
    "list": [3],
    "object": {},
}
NO_COUNT = {**NO_NUMBER, "fraction": 2.5}


def _cases(values):
    return [pytest.param(value, id=name) for name, value in values.items()]


# Everything that the script wrote, one part for each element.
ALL = 'const all = [...elements.keys()].map(text).join(" | ");'


# ── a. Errors ────────────────────────────────────────────────────────────────


@needs_node
@pytest.mark.parametrize("value", _cases(NO_COUNT))
def test_an_unknown_number_of_ledger_errors_is_not_zero(value):
    _page(
        {SUMMARY: _summary(errors=value)},
        """
        assert.match(text("kpi-errors-pill"), /unknown/i);
        assert.ok(!/\\d/.test(text("kpi-errors-pill")), text("kpi-errors-pill"));
        assert.ok(!/\\b(ok|danger)\\b/.test(element("kpi-errors-pill").className));
        """,
    )


@needs_node
@pytest.mark.parametrize(
    "failed",
    [
        *(
            pytest.param({"retry_boundary_records": value, "complete": True}, id=name)
            for name, value in NO_COUNT.items()
        ),
        pytest.param({}, id="missing"),
        pytest.param(None, id="no part"),
        pytest.param({"retry_boundary_records": None, "complete": False}, id="no folder"),
    ],
)
def test_an_unknown_number_of_records_is_not_zero(failed):
    _page(
        {SUMMARY: {**_summary(), "failed_sends": failed}},
        f"""
        {ALL}
        const line = all.split(" | ").find(part => part.includes({json.dumps(RECORDS)})) ?? "";
        assert.match(line, /{RECORDS}: unknown/i);
        assert.ok(!/\\d/.test(line), line);
        """,
    )


@needs_node
@pytest.mark.parametrize("complete", [pytest.param(True, id="control"), False, None])
def test_a_count_of_records_that_is_not_complete_says_so(complete):
    failed = {"retry_boundary_records": 3, "complete": complete}
    _page(
        {SUMMARY: {**_summary(), "failed_sends": failed}},
        f"""
        {ALL}
        assert.match(all, /{RECORDS}: {"3" if complete else "at least 3"}\\b/i);
        """,
    )


# ── b. Cost ──────────────────────────────────────────────────────────────────


@needs_node
@pytest.mark.parametrize("value", _cases(NO_NUMBER))
def test_an_unknown_part_of_the_cost_is_not_zero(value):
    _page(
        {SUMMARY: _summary(subscription_usd=value)},
        """
        assert.equal(text("kpi-spend-value"), "$10.00");
        assert.match(text("kpi-spend-sub"), /unknown/i);
        assert.ok(!text("kpi-spend-sub").includes("$0.00"), text("kpi-spend-sub"));
        """,
    )


@needs_node
def test_the_part_of_a_subscription_is_a_lower_bound():
    """Only Codex traffic has the mark. So the page never says that the rest is billed."""
    _page(
        {SUMMARY: _summary(subscription_usd=4.0)},
        """
        const sub = text("kpi-spend-sub");
        assert.match(sub, /\\$4\\.00 marked as subscription use, billed cost unknown/);
        assert.match(sub, /lower bound: only Codex traffic/);
        """,
    )


# ── c. Cache ─────────────────────────────────────────────────────────────────


@needs_node
@pytest.mark.parametrize(
    "reads",
    [
        pytest.param(None, id="none"),
        pytest.param({}, id="empty"),
        pytest.param({"proxy": None, "client": 5, "provider_auto": 0, "unknown": 0}, id="null"),
        pytest.param({"proxy": 0}, id="only one"),
    ],
)
def test_unknown_cache_reads_of_tokenpak_are_not_zero(reads):
    _page(
        {
            "/v1/cache-audit": _cache(reads),
            SUMMARY: _summary(),
        },
        """
        assert.equal(text("cache-origin-pill"), "Origin unknown");
        """,
    )


# The answers are for one window. The script can select another one.
def _window(answers, script) -> None:
    run_page(
        f"""
        const answers = {json.dumps(answers)};
        const give = async (url) => ({{
            ok: true, status: 200, json: async () => answers[url.split("?")[0]] ?? {{}},
        }});
        answer = give;
        context.setTimeout = () => 0;  // No answer is waited for.
        const text = id => String(element(id).textContent ?? "");
        const select = async (hours) => {{
            vm.runInContext(`activeHours = "${{hours}}"; refreshAll()`, context);
            await settle();
        }};
        vm.runInContext(js, context);
        await settle();
        {script}
        """
    )


@needs_node
def test_requests_in_flight_are_unknown_when_the_proxy_stops():
    status = {"version": "1"}
    _window(
        {"/health": {"in_flight_requests": 1}, SUMMARY: {**_summary(), "status": status}},
        """
        const refused = async () => { throw new TypeError("refused"); };
        const shown = () => [text("status-label"), text("status-inflight")];
        assert.equal(shown()[1], "In-flight: 1");
        answer = refused;
        await select("24");
        assert.deepEqual(shown(), ["Offline", "In-flight: unknown"]);
        answer = give;
        await select("24");
        assert.equal(shown()[1], "In-flight: 1");
        """,
    )


@needs_node
@pytest.mark.parametrize("hours", ["1", "24", "168", "all"])
def test_each_window_names_an_unknown_origin(hours):
    reads = {"proxy": 0, "client": 0, "provider_auto": 0, "unknown": 500}
    _window(
        {
            "/v1/cache-audit": _cache(reads),
            SUMMARY: _summary(),
        },
        f"""
        await select("{hours}");
        assert.equal(text("cache-origin-pill"), "TokenPak 0 · origin unknown 500");
        """,
    )


@needs_node
@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (None, "Unknown"),
        ("3", "Unknown"),
        (float("inf"), "Unknown"),
        (-2.5, "-$2.50"),
        (0, "$0.00"),
    ],
)
def test_an_unknown_net_value_is_not_zero(value, shown):
    """With more writes than reads, the net value is negative."""
    model = {"model": "m", "requests": 3, "net_cache_savings_usd": value}
    summary = {**CACHE["summary"], "net_cache_savings_usd": value}
    _page(
        {"/v1/cache-audit": {**CACHE, "summary": summary, "models": [model]}},
        f"""
        assert.equal(text("kpi-cache-value"), "{shown}");
        assert.ok(text("cache-models-wrap").includes('<td class="num">{shown}</td>'));
        """,
    )


# ── d. Handoffs ──────────────────────────────────────────────────────────────


def _handoffs(count, omitted=0):
    items = [{"title": f"t{i}", "pak_id": str(i), "seed_prompt": "s"} for i in range(count)]
    for item in items[:omitted]:
        item["omitted"] = "a reason"
    return {"/v1/paks/handoffs": {"handoffs": items, "count": count - omitted}}


@needs_node
def test_a_full_list_with_hidden_handoffs_is_not_the_total():
    """Of the newest 12, two have no text. There can be more than ten."""
    _page(
        _handoffs(12, omitted=2),
        "assert.ok(!/^\\(\\d+\\)$/.test(text('paks-count-badge')), text('paks-count-badge'));",
    )


@needs_node
@pytest.mark.parametrize("count", [pytest.param(3, id="control"), 11, 12])
def test_the_table_has_each_handoff_that_the_badge_counts(count):
    _page(
        _handoffs(count),
        f"""
        const rows = text("handoff-paks-wrap").match(/<tr>/g).length - 1;
        assert.equal(rows, {count});
        """,
    )


# ── e. Guard ─────────────────────────────────────────────────────────────────


@needs_node
def test_the_guard_card_counts_each_kind_of_block(server, audit):
    """A rolling cap, a durable cap and a limit that cannot be measured also hold a request."""
    kinds = ["block", "hard_block", "rolling_cap_block", "reservation_block", "limit_unmeasurable"]
    _events(audit, *((1, kind) for kind in kinds))
    _page(
        {"/v1/guard/summary": _get(server, GUARD + "24")},
        """
        assert.equal(text("kpi-guard-value"), "5 blocked");
        """,
    )


# ── f. Reroute ───────────────────────────────────────────────────────────────


@needs_node
@pytest.mark.parametrize("complete", [pytest.param(True, id="control"), False])
def test_a_scan_of_a_part_names_the_period(complete):
    scan = {"sessions_scanned": 1307, "reroute_candidates": 1, "sessions": []}
    if not complete:
        scan.update(complete=False, scanned_from="2026-12-01T10:00:00")
    _window(
        {"/v1/reroute/scan": {"config": {"enabled": True}, "scan": scan}},
        f"""
        await select("all");
        assert.equal(/2026-12-01/.test(text("kpi-reroute-sub")), {json.dumps(not complete)});
        """,
    )


@needs_node
def test_a_scan_without_a_known_period_says_so():
    scan = {"sessions_scanned": 2, "sessions": [], "complete": False, "scanned_from": None}
    _window(
        {"/v1/reroute/scan": {"config": {"enabled": True}, "scan": scan}},
        """
        await select("all");
        assert.match(text("kpi-reroute-sub"), /since an unknown time/);
        """,
    )


# ── g. Top Sessions ──────────────────────────────────────────────────────────


def _session(**values):
    return {"session_id": "old-session", "cost": 2.0, "request_count": 1, **values}


@needs_node
@pytest.mark.parametrize("value", _cases(NO_NUMBER))
def test_an_unknown_cost_of_a_session_is_not_zero(value):
    _page(
        {SUMMARY: _summary(), "/metrics/dashboard": {"sessions": [_session(cost=value)]}},
        """
        const list = text("sessionsBody");
        assert.match(list, /old-session/);
        assert.ok(!list.includes("$"), list);
        """,
    )


@needs_node
def test_a_list_that_cannot_be_read_is_not_an_empty_list():
    _page(
        {SUMMARY: _summary(), "/metrics/dashboard": {"sessions": [], "sessions_available": False}},
        'assert.match(text("sessionsBody"), /unavailable/i);',
    )


@needs_node
def test_the_list_names_its_limit_and_its_window():
    _page(
        {SUMMARY: _summary(), "/metrics/dashboard": {"sessions": [_session()]}},
        f"""
        {ALL}
        assert.match(all, /top 20 [^|]*cost[^|]*24h/i);
        """,
    )


# ── All panels ───────────────────────────────────────────────────────────────


@needs_node
def test_no_number_of_the_old_window_stays_under_the_new_one():
    failed = {"retry_boundary_records": 41, "complete": True}
    _window(
        {
            SUMMARY: {**_summary(errors=43), "failed_sends": failed},
            "/metrics/dashboard": {"sessions": [_session()]},
        },
        f"""
        const said = () => {{ {ALL} return all; }};
        assert.match(said(), /old-session/);
        answer = () => new Promise(() => {{}});  // The new answers take a while.
        await select("1");
        assert.ok(!/\\b4[13]\\b/.test(said()), said());
        assert.ok(!said().includes("old-session"), "sessions");
        """,
    )


def test_the_page_has_no_result_before_the_first_answer():
    """The first text of a card is on the screen until the proxy answers."""
    html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    cards = html[html.index('id="kpi-strip"') : html.index('id="control-plane-workspace"')]
    texts = [text.replace("(24h)", "") for text in re.findall(r">([^<>]+)<", cards)]
    assert not [text for text in texts if re.search(r"\d", text)]
    assert "pill ok" not in cards

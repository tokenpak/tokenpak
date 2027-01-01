# SPDX-License-Identifier: Apache-2.0
"""What the dashboard says when it can count only a part.

A request without a valid price makes the cost a lower bound. A request without a valid
count of cached tokens makes the cache card incomplete. An earlier ledger that nobody can
read makes all numbers doubtful. And the numbers of one answer are from one state of the
ledger.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.proxy.test_dashboard_claims import _page, _requests
from tests.proxy.test_dashboard_claims_stores import (
    GUARD,
    SCAN,
    SESSIONS,
    SUMMARY,
    _events,
    _sessions,
    audit,
    server,
)
from tests.proxy.test_dashboard_new_routes import _fake_handler, _get
from tests.proxy.test_dashboard_polling import needs_node
from tokenpak.core._usage_facts import ORIGINS
from tokenpak.proxy import _dashboard_summary, config, reroute
from tokenpak.proxy import server as proxy_server
from tokenpak.proxy.cache_audit import run_cache_audit
from tokenpak.proxy.monitor import Monitor
from tokenpak.telemetry._sqlite_uri import begin_read, connect_readonly

__all__ = ["audit", "server"]  # The two fixtures are used by name.

SUBSCRIPTION = {"cost_basis": "subscription_billed_cost_unknown"}
NO_PRICE = [
    pytest.param(None, id="none"),
    pytest.param("unknown", id="text"),
    pytest.param(-5, id="negative"),
    pytest.param(float("inf"), id="infinite"),
    pytest.param(float("-inf"), id="minus infinite"),
    pytest.param(b"5", id="bytes"),
    pytest.param(1e300, id="huge"),
]
WINDOWS = ["1", "24", "168", "all"]


def _show(ps, script, hours="24"):
    """Run *script* in the page, with the answers that the server gives for the window."""
    _page(
        {
            SUMMARY.split("?")[0]: _get(ps, SUMMARY + hours),
            "/v1/cache-audit": _get(ps, f"/v1/cache-audit?hours={hours}"),
            GUARD.split("?")[0]: _get(ps, GUARD + hours),
            SCAN.split("?")[0]: _get(ps, SCAN + hours),
            SESSIONS: _sessions(ps, hours),
        },
        f"""
        vm.runInContext('activeHours = "{hours}"; refreshAll()', context);
        await settle();
        {script}
        """,
    )


# ── A price that nobody knows ────────────────────────────────────────────────


@pytest.mark.parametrize("cost", NO_PRICE)
def test_the_cost_has_only_known_prices_in_it(server, cost):
    rows = [(1, "part", 2.5, SUBSCRIPTION), (1, "part", cost, SUBSCRIPTION), (1, "none", cost, {})]
    _requests(server.monitor.db_path, rows)
    window = _get(server, SUMMARY + "24")["window"]
    assert window["available"] is True and window["requests"] == 3
    assert (window["spend_usd"], window["unpriced_requests"]) == (2.5, 2)
    assert window["subscription_usd"] == 2.5
    assert window["burn_usd_per_hr"] == pytest.approx(2.5 / 24, abs=1e-4)
    shown = [
        (s["session_id"], s["cost"], s["unpriced_requests"]) for s in _sessions(server)["sessions"]
    ]
    assert shown == [("part", 2.5, 1), ("none", None, 1)]


@pytest.mark.parametrize("cost", NO_PRICE)
@pytest.mark.parametrize("free", [0, 1])
def test_a_cost_without_any_price_is_unknown(server, cost, free):
    """A failed request costs 0. With only such ones, the sum says nothing either."""
    rows = [(1, "s", cost, SUBSCRIPTION)] + [(1, "s", 0.0, {"status_code": 429})] * free
    _requests(server.monitor.db_path, rows)
    window = _get(server, SUMMARY + "24")["window"]
    assert window["available"] is True
    assert (window["requests"], window["unpriced_requests"]) == (1 + free, 1)
    assert window["spend_usd"] is window["burn_usd_per_hr"] is window["subscription_usd"] is None
    (session,) = _sessions(server)["sessions"]
    assert (session["cost"], session["unpriced_requests"]) == (None, 1)


# The cells of Recent Requests: input, cache read, cache write, output, price and latency.
CELLS = """
    const cells = [...element("recentBody").innerHTML.matchAll(/<td[^>]*>([^<]*)<\\/td>/g)];
    const shown = cells.map(cell => cell[1]).slice(2, 8);
"""
COUNTS = ("input_tokens", "cache_read_tokens", "cache_creation_tokens", "output_tokens")


def _recent(ps, script):
    """Run *script* in the page, with the list of requests that the server gives."""
    summary = _get(ps, SUMMARY + "24")
    answers = {SUMMARY.split("?")[0]: summary, "/recent": _get(ps, "/recent?limit=20")}
    _page(answers, CELLS + script)


@needs_node
@pytest.mark.parametrize("cost", [case for case in NO_PRICE if case.id != "bytes"])
def test_a_request_without_a_valid_price_has_an_unknown_one(server, cost):
    """The same rule as in the cost card and in Top Sessions."""
    _requests(server.monitor.db_path, [(1, "s", cost, {})])
    _recent(server, 'assert.equal(shown[4], "Unknown");')


@needs_node
@pytest.mark.parametrize("value", [None, "unknown", -5])
def test_a_request_without_a_count_or_a_time_has_an_unknown_one(server, value):
    row = dict.fromkeys((*COUNTS, "latency_ms"), value)
    _requests(server.monitor.db_path, [(1, "s", 0.25, row)])
    _recent(
        server,
        """
        const unknown = "Unknown";
        assert.deepEqual(shown, [unknown, unknown, unknown, unknown, "$0.25", unknown]);
        """,
    )


@needs_node
@pytest.mark.parametrize(
    ("value", "latency", "cost", "said"),
    [
        (0, 0, 0.0, ["0", "0", "0", "0", "$0.00", "0ms"]),
        (12_345, 1_500, 1e12, ["12.3k"] * 4 + ["$1,000,000,000,000.00", "1.50s"]),
    ],
)
def test_a_known_value_of_a_request_stays(server, value, latency, cost, said):
    row = dict.fromkeys(COUNTS, value) | {"latency_ms": latency}
    _requests(server.monitor.db_path, [(1, "s", cost, row)])
    _recent(server, f"assert.deepEqual(shown, {json.dumps(said)});")


@needs_node
@pytest.mark.parametrize(
    ("value", "count", "latency"),
    [(None, "Unknown", "Unknown"), ("unknown", "Unknown", "Unknown"), (0, "0", "0ms")],
)
def test_a_session_without_a_count_or_a_time_has_an_unknown_one(server, value, count, latency):
    row = dict.fromkeys((*COUNTS, "latency_ms"), value)
    _requests(server.monitor.db_path, [(1, "s", 0.25, row)])
    _page(
        {
            SUMMARY.split("?")[0]: _get(server, SUMMARY + "24"),
            "/metrics/dashboard": _get(server, "/metrics/dashboard?hours=24"),
        },
        f"""
        const cells = text("sessionsBody").match(/<td[^>]*>[^<]*/g).map((c) => c.replace(/<[^>]*>/, ""));
        const count = {json.dumps(count)};
        assert.deepEqual(cells.slice(1, 7), ["1", count, count, count, "$0.25", {json.dumps(latency)}]);
        """,
    )


@needs_node
@pytest.mark.parametrize(("health", "said"), [({}, "unknown"), ({"in_flight_requests": 0}, "0")])
def test_requests_in_flight_are_unknown_without_an_answer(server, health, said):
    _page(
        {
            "/health": health,
            SUMMARY.split("?")[0]: _get(server, SUMMARY + "24") | {"status": {"version": "1"}},
            GUARD.split("?")[0]: _get(server, GUARD + "24"),
        },
        f"""
        assert.equal(text("status-inflight"), "In-flight: {said}");
        assert.ok(text("kpi-guard-sub").endsWith(" · {said} in-flight"), text("kpi-guard-sub"));
        """,
    )


def test_known_prices_make_no_lower_bound(server):
    _requests(server.monitor.db_path, [(1, "s", 2.0, {}), (1, "s", 0.0, {"status_code": 500})])
    window = _get(server, SUMMARY + "24")["window"]
    assert (window["spend_usd"], window["unpriced_requests"]) == (2.0, 0)
    assert window["subscription_usd"] == 0.0
    (session,) = _sessions(server)["sessions"]
    assert (session["cost"], session["unpriced_requests"]) == (2.0, 0)


def test_the_part_of_a_subscription_stays_known(server):
    """Only the other requests have no price."""
    _requests(server.monitor.db_path, [(1, "s", None, {}), (1, "s", 1.0, {})])
    assert _get(server, SUMMARY + "24")["window"]["subscription_usd"] == 0.0


@pytest.mark.parametrize("cost", NO_PRICE)
def test_an_unknown_cost_ranks_after_all_known_ones(server, cost):
    """Also after a cost of 0, and it takes no place in the list from a known one."""
    known = [(1, f"known-{n:02}", float(n), {}) for n in range(20)]
    _requests(
        server.monitor.db_path,
        [*[(1, "unknown", cost, {})] * 5, (1, "free", cost, {}), (1, "free", 0.0, {}), *known],
    )
    names = [session["session_id"] for session in _sessions(server)["sessions"]]
    assert names == [f"known-{n:02}" for n in reversed(range(20))]
    with closing(sqlite3.connect(server.monitor.db_path)) as conn, conn:
        conn.execute("DELETE FROM requests WHERE session_id BETWEEN 'known-01' AND 'known-18'")
    shown = [(session["session_id"], session["cost"]) for session in _sessions(server)["sessions"]]
    assert shown == [("known-19", 19.0), ("known-00", 0.0), ("free", None), ("unknown", None)]


@needs_node
@pytest.mark.parametrize("cost", NO_PRICE)
def test_the_page_shows_the_least_cost(server, cost):
    _requests(server.monitor.db_path, [(1, "a", 2.5, {}), (1, "a", cost, {}), (1, "b", cost, {})])
    _show(
        server,
        """
        assert.equal(text("kpi-spend-value"), "At least $2.50");
        assert.match(text("kpi-spend-sub"), /^3 requests, 2 without a price · /);
        const body = element("sessionsBody").innerHTML;
        assert.ok(body.includes(">At least $2.50</td>"), body);
        assert.ok(body.includes(">Unknown</td>"), body);
        """,
    )


@needs_node
@pytest.mark.parametrize("cost", NO_PRICE)
def test_the_page_shows_no_amount_without_a_price(server, cost):
    _requests(server.monitor.db_path, [(1, "s", cost, {})])
    _show(
        server,
        """
        assert.equal(text("kpi-spend-value"), "Unknown");
        assert.match(text("kpi-spend-sub"), /^1 requests, 1 without a price · /);
        assert.ok(element("sessionsBody").innerHTML.includes(">Unknown</td>"));
        """,
    )


@needs_node
def test_the_page_shows_an_ordinary_cost_as_before(server):
    _requests(server.monitor.db_path, [(1, "s", 2.5, {})])
    _show(
        server,
        """
        assert.equal(text("kpi-spend-value"), "$2.50");
        assert.match(text("kpi-spend-sub"), /^1 requests · /);
        assert.ok(element("sessionsBody").innerHTML.includes(">$2.50</td>"));
        """,
    )


# ── The origin of cached tokens ──────────────────────────────────────────────


@needs_node
@pytest.mark.parametrize("hours", WINDOWS)
def test_the_page_names_the_origins_in_each_window(server, hours):
    rows = [
        (0.5, "s", 1.0, {"cache_read_tokens": tokens, "cache_origin": origin})
        for origin, tokens in {"client": 20, "provider_auto": 300, "unknown": 400}.items()
    ]
    _requests(server.monitor.db_path, rows)
    _show(
        server,
        """
        assert.equal(text("cache-origin-pill"),
            "TokenPak 0 · client 20 · provider 300 · origin unknown 400");
        """,
        hours,
    )


@needs_node
@pytest.mark.parametrize("hours", WINDOWS)
@pytest.mark.parametrize("failed", [0, 1])
def test_a_window_without_requests_has_no_hit_rate(server, hours, failed):
    _requests(server.monitor.db_path, [(0.5, "s", 0.0, {"status_code": 500})] * failed)
    during = {"1": " in 1h", "24": " in 24h", "168": " in 7d", "all": ""}[hours]
    _show(
        server,
        f"""
        assert.equal(text("kpi-cache-hit-pill"), "No data");
        assert.equal(text("kpi-cache-sub"), "No completed requests{during}");
        assert.equal(text("cache-origin-pill"), "TokenPak 0 · no completed requests{during}");
        assert.match(text("cache-models-wrap"), /^No completed requests/);
        """,
        hours,
    )


OBSERVED = {"provider_usage_source": "provider_usage_object", "provider_usage_provider": "openai"}


def _mixed(path):
    """Requests of each window, with each way in which the ledger can say or not say a count."""
    good = {
        "proxy": {"cache_read_tokens": 1, "cache_origin": "proxy"},
        "client": {"cache_read_tokens": 20, "cache_origin": "client", "status_code": None}
        | {"provider_usage_source": "estimate", "provider_cache_read_tokens": 900},
        "provider_auto": {"cache_read_tokens": 300, "cache_origin": "provider_auto"},
        # The count of the provider comes first, and 0 is one.
        "unknown": {**OBSERVED, "cache_read_tokens": 7, "provider_cache_read_tokens": 4000},
    }
    zero = {**OBSERVED, "cache_read_tokens": 9, "provider_cache_read_tokens": 0}
    same = {**OBSERVED, "cache_read_tokens": 50_000, "cache_origin": "other"}
    bad = [
        {"cache_read_tokens": value, "cache_origin": "client"} for value in (None, -10, "x", 5.5)
    ]
    bad += [{**OBSERVED, "cache_read_tokens": 5, "provider_cache_read_tokens": -3}]
    failed = {"cache_read_tokens": 600_000, "cache_origin": "proxy", "status_code": 500}
    rows = [*good.values(), zero, same, *bad, failed]
    for hours in (0.5, 5, 100, 800):
        _requests(path, [(hours, "s", 1.0, row) for row in rows])
    # A time with a space is UTC.
    with closing(sqlite3.connect(path)) as conn, conn:
        for age in ("-30 minutes", "-2 days"):
            conn.execute(
                "INSERT INTO requests (timestamp, model, cache_read_tokens, cache_origin)"
                " VALUES (datetime('now', ?), 'm', 7000000, 'client')",
                (age,),
            )


@pytest.mark.parametrize(("hours", "times", "utc"), list(zip(WINDOWS, (1, 2, 3, 4), (1, 1, 2, 2))))
def test_all_cards_count_the_same_cache_reads(server, hours, times, utc):
    """The card, its label and the two boxes of the compaction tab."""
    _mixed(server.monitor.db_path)
    audit = _get(server, f"/v1/cache-audit?hours={hours}")["summary"]
    savings = _get(server, SUMMARY + hours)["savings"]
    reads = {
        "proxy": times,
        "client": 20 * times + 7_000_000 * utc,
        "provider_auto": 300 * times,
        "unknown": 54_000 * times,
    }
    assert audit["cache_read_by_origin_detail"] == reads
    assert audit["cache_read_tokens"] == sum(reads.values())
    assert savings["proxy_cache"]["tokens"] == reads["proxy"]
    assert savings["other_cache"]["tokens"] == sum(reads.values()) - reads["proxy"]
    assert (audit["requests"], audit["skipped_requests"]) == (6 * times + utc, 5 * times)


def test_an_old_ledger_has_only_its_own_counts(server):
    _requests(server.monitor.db_path, [(1, "s", 1.0, {"cache_read_tokens": 5})] * 2)
    with closing(sqlite3.connect(server.monitor.db_path)) as conn, conn:
        conn.execute("ALTER TABLE requests DROP COLUMN provider_cache_read_tokens")
        conn.execute("ALTER TABLE requests DROP COLUMN cache_origin")
    audit = _get(server, "/v1/cache-audit?hours=24")["summary"]
    assert audit["cache_read_by_origin_detail"] == dict.fromkeys(ORIGINS, 0) | {"unknown": 10}
    assert _get(server, SUMMARY + "24")["savings"]["other_cache"]["tokens"] == 10


@needs_node
@pytest.mark.parametrize("hours", WINDOWS)
def test_the_label_has_the_reads_that_only_the_provider_counted(server, hours):
    rows = [{**OBSERVED, "provider_cache_read_tokens": tokens} for tokens in (80, 8)]
    _requests(server.monitor.db_path, [(0.5, "s", 1.0, row) for row in rows])
    _show(
        server,
        """
        assert.equal(text("cache-origin-pill"), "TokenPak 0 · origin unknown 88");
        const boxes = element("compaction-grid").innerHTML;
        assert.match(boxes, /Other Cache Reads[^]*· 88 tokens/);
        """,
        hours,
    )


@needs_node
def test_the_label_has_no_part_of_a_skipped_request(server):
    rows = [{"cache_read_tokens": tokens, "cache_origin": "client"} for tokens in (50, -10)]
    _requests(server.monitor.db_path, [(0.5, "s", 1.0, row) for row in rows])
    _show(
        server,
        """
        assert.equal(text("cache-origin-pill"), "Incomplete: TokenPak 0 · client 50");
        """,
    )


# ── An audit that skipped requests ───────────────────────────────────────────

NO_COUNT = [pytest.param(None, id="none"), pytest.param(-1, id="negative"), "x"]


@pytest.mark.parametrize("read", NO_COUNT)
@pytest.mark.parametrize("good", [0, 1])
def test_the_audit_counts_the_requests_that_it_skipped(server, read, good):
    rows = [(1, "s", 1.0, {"cache_read_tokens": read})] * 2
    _requests(server.monitor.db_path, rows + [(1, "s", 1.0, {"cache_read_tokens": 5})] * good)
    answer = run_cache_audit(server.monitor.db_path)
    assert (answer["summary"]["requests"], answer["summary"]["skipped_requests"]) == (good, 2)
    text = " ".join(answer["recommendations"])
    assert "Skipped 2 requests without a valid cache-read count." in text
    assert "No matching completed requests" not in text


def test_an_audit_without_skipped_requests(server, tmp_path):
    for path in (server.monitor.db_path, str(tmp_path / "none.db")):
        assert run_cache_audit(path)["summary"]["skipped_requests"] == 0
    assert run_cache_audit(server.monitor.db_path)["recommendations"] == [
        "No matching completed requests in the selected window."
    ]


@needs_node
@pytest.mark.parametrize("read", NO_COUNT)
def test_a_window_with_only_skipped_requests_is_not_empty(server, read):
    _requests(server.monitor.db_path, [(1, "s", 1.0, {"cache_read_tokens": read})])
    _show(
        server,
        """
        assert.equal(text("kpi-cache-hit-pill"), "Incomplete");
        assert.equal(text("kpi-cache-value"), "Unknown");
        assert.equal(text("kpi-cache-sub"), "1 request without a valid cache-read count");
        assert.equal(text("cache-origin-pill"), "Origin unknown");
        assert.ok(element("cache-findings-wrap").innerHTML.includes("Skipped 1 requests"));
        const all = [...elements.keys()].map(text).join(" | ");
        assert.ok(!/No completed requests|No matching/.test(all), all);
        """,
    )


@needs_node
def test_a_window_with_some_skipped_requests_is_incomplete(server):
    more = {"input_tokens": 100, "cache_read_tokens": 50, "cache_origin": "client"}
    rows = [(1, "s", 1.0, more)] + [(1, "s", 1.0, {"cache_read_tokens": None})] * 2
    _requests(server.monitor.db_path, rows)
    _show(
        server,
        """
        assert.equal(text("kpi-cache-hit-pill"), "Incomplete");
        assert.ok(!/\\b(ok|danger)\\b/.test(element("kpi-cache-hit-pill").className));
        assert.match(text("kpi-cache-value"), /^-?\\$/);
        assert.match(text("kpi-cache-sub"), / · 2 requests without a valid cache-read count$/);
        assert.equal(text("cache-origin-pill"), "Incomplete: TokenPak 0 · client 50");
        """,
    )


# ── An earlier ledger that cannot be read ────────────────────────────────────


@pytest.fixture
def doubtful(tmp_path, monkeypatch):
    """A proxy that records in its home, because the ledger of ``TOKENPAK_DB`` is damaged."""
    home, damaged = tmp_path / "home", tmp_path / "damaged.db"
    home.mkdir()
    damaged.write_bytes(b"no database " * 100)
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_DB", str(damaged))
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delitem(config.__dict__, "MONITOR_DB", raising=False)
    ps = proxy_server.ProxyServer(host="127.0.0.1", port=0)
    assert ps._ledger_doubt == damaged
    yield ps
    assert ps.monitor.stop(timeout=5)


ANSWERS = [SUMMARY + "24", SESSIONS + "?hours=24", SCAN + "24"]
READERS = [
    (_dashboard_summary, "window_totals"),
    (_dashboard_summary, "top_sessions"),
    (reroute, "scan_recent_reroute_opportunities"),
]


@pytest.mark.parametrize(("address", "reader"), list(zip(ANSWERS, READERS)))
def test_an_answer_says_what_was_true_when_it_read_the_ledger(
    doubtful, tmp_path, monkeypatch, address, reader
):
    """The ledger of the user comes back while the answer is made from the other one."""
    good = tmp_path / "good.db"
    assert Monitor(db_path=str(good)).stop(timeout=5)
    _requests(good, [(1, "s", 5.0, {})])
    real, read = getattr(*reader), []

    def read_then_repair(path, *args, **kwargs):
        answer = real(path, *args, **kwargs)
        read.append(path)
        good.replace(tmp_path / "damaged.db")
        doubtful._recheck_ledger()
        return answer

    monkeypatch.setattr(*reader, read_then_repair)
    other = doubtful.monitor.db_path
    assert _get(doubtful, address)["earlier_ledger_unreadable"] is True
    assert read == [str(other)] and doubtful.monitor.db_path != other
    monkeypatch.setattr(*reader, real)
    assert _get(doubtful, address)["earlier_ledger_unreadable"] is False


def test_the_proxy_cannot_change_the_ledger_between_the_two_reads(doubtful):
    class Lock:
        def __enter__(self):
            doubtful._ledger_doubt = None  # The change of another thread is complete.

        def __exit__(self, *error):
            pass

    doubtful._ledger_lock = Lock()
    _, path, doubt = proxy_server._ledger_now(doubtful)
    assert (path, doubt) == (str(doubtful.monitor.db_path), False)


def test_without_a_monitor_all_cards_read_the_same_ledger(server, monkeypatch):
    _requests(server.monitor.db_path, [(1, "s", 5.0, {})])
    monkeypatch.setattr(config, "MONITOR_DB", server.monitor.db_path, raising=False)
    monkeypatch.setattr(server, "monitor", None)
    summary, sessions, scan = (_get(server, address) for address in ANSWERS)
    assert summary["window"]["requests"] == 1
    assert [row["session_id"] for row in sessions["sessions"]] == ["s"]
    assert scan["scan"]["sessions_scanned"] == 1


@pytest.mark.parametrize("address", ANSWERS)
def test_an_earlier_ledger_that_cannot_be_read_is_no_secret(doubtful, tmp_path, address):
    answer = _get(doubtful, address)
    assert answer["earlier_ledger_unreadable"] is True
    assert "damaged.db" not in json.dumps(answer)  # The answer has no path in it.


@pytest.mark.parametrize("address", ANSWERS)
def test_an_ordinary_ledger_has_no_earlier_one(server, address):
    assert _get(server, address)["earlier_ledger_unreadable"] is False


@needs_node
def test_the_page_of_such_a_proxy_has_a_note(doubtful):
    _show(doubtful, "assert.equal(element('ledger-note').hidden, false);")


@needs_node
@pytest.mark.parametrize("said", [True, False, None])
def test_the_page_says_that_an_earlier_ledger_cannot_be_read(said):
    _page(
        {SUMMARY.split("?")[0]: {"earlier_ledger_unreadable": said}},
        f"assert.equal(element('ledger-note').hidden, {json.dumps(said is not True)});",
    )


# ── A store that cannot answer ───────────────────────────────────────────────


@pytest.fixture
def without_times(server):
    """An old or foreign ledger, which cannot say what was in a window."""
    _requests(server.monitor.db_path, [(1, "a", 1.0, {}), (1, "b", 1.0, {})])
    with closing(sqlite3.connect(server.monitor.db_path)) as conn, conn:
        conn.execute("DROP INDEX IF EXISTS idx_ts")
        conn.execute("ALTER TABLE requests DROP COLUMN timestamp")
    return server


@pytest.mark.parametrize("hours", WINDOWS)
def test_a_ledger_without_times_knows_no_window(without_times, hours):
    scan = _get(without_times, SCAN + hours)["scan"]
    audit = _get(without_times, f"/v1/cache-audit?hours={hours}")
    if hours == "all":
        assert (scan["available"], scan["sessions_scanned"]) == (True, 2)
        assert audit["summary"]["requests"] == 2
        return
    assert (scan["available"], scan["complete"]) == (False, False)
    assert scan["reason"] == "no_request_times"
    assert scan["sessions"] == [] and set(audit) == {"error"}


@needs_node
@pytest.mark.parametrize("hours", WINDOWS[:-1])
def test_the_page_shows_no_zero_for_a_ledger_without_times(without_times, hours):
    _show(
        without_times,
        """
        for (const card of ["spend", "cache", "reroute"]) {
            assert.equal(text(`kpi-${card}-value`), "Unavailable", card);
        }
        assert.ok(!/TokenPak 0|completed/.test(text("cache-origin-pill")));
        """,
        hours,
    )


@pytest.mark.parametrize("hours", ["24", "all"])
def test_a_ledger_that_is_a_folder_is_not_empty(server, tmp_path, hours):
    folder = tmp_path / "folder"
    folder.mkdir()
    server.monitor.db_path = str(folder)
    assert _get(server, SUMMARY + hours)["window"]["available"] is False
    assert _sessions(server, hours)["sessions_available"] is False
    assert _get(server, SCAN + hours)["scan"]["available"] is False
    assert set(_get(server, f"/v1/cache-audit?hours={hours}")) == {"error"}
    assert _get(server, GUARD + hours)["model_limits"] is None


@needs_node
def test_a_guard_store_that_is_a_folder_is_not_empty(server, audit):
    audit.unlink(missing_ok=True)
    answer = _get(server, GUARD + "24")
    assert answer["audit_available"] is True and set(answer["counts"].values()) == {0}
    audit.mkdir()
    answer = _get(server, GUARD + "24")
    assert answer["audit_available"] is False and set(answer["counts"].values()) == {None}
    assert answer["recent_events"] == []
    _show(server, """assert.equal(text("guard-events-wrap"), "Guard events unavailable.");""")


@pytest.fixture
def refuse(monkeypatch):
    """Let the system answer each question about a file with an error.

    ``Path.exists`` is that of Python 3.14, which says "no" for each error.
    """
    errors, real = {}, os.stat

    def stat(path, *args, **kwargs):
        if str(path) in errors:
            raise errors[str(path)]
        return real(path, *args, **kwargs)

    def exists(path, **_):
        try:
            os.stat(path)
        except (OSError, ValueError):
            return False
        return True

    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(Path, "exists", exists)
    return lambda path, error: errors.update({str(path): error})


@pytest.mark.parametrize(
    ("error", "absent"),
    [
        (PermissionError(13, "no"), False),
        (OSError(5, "no"), False),
        (FileNotFoundError(2, "no"), True),
        (NotADirectoryError(20, "no"), True),
    ],
    ids=lambda value: type(value).__name__,
)
def test_only_a_missing_file_is_empty(server, audit, refuse, error, absent):
    """A file about which the system says nothing can hold all requests and events."""
    for path in (audit, Path(server.monitor.db_path)):
        path.write_bytes(b"no database " * 100)
        refuse(path, error)
    guard = _get(server, GUARD + "24")
    assert guard["audit_available"] is absent
    assert set(guard["counts"].values()) == {0 if absent else None}
    assert guard["model_limits"] == ([] if absent else None)
    assert _get(server, SUMMARY + "24")["window"]["available"] is absent
    assert _sessions(server)["sessions_available"] is absent
    assert _get(server, SCAN + "24")["scan"]["available"] is absent
    assert (set(_get(server, "/v1/cache-audit?hours=24")) != {"error"}) is absent


@needs_node
@pytest.mark.parametrize("state", ["good", "busy", "closed"])
def test_a_list_of_requests_that_cannot_be_read_is_not_empty(server, monkeypatch, state):
    _requests(server.monitor.db_path, [(1, "a", 1.0, {})])
    summary = _get(server, SUMMARY + "24")
    if state == "busy":
        locked = Mock(side_effect=sqlite3.OperationalError("database is locked"))
        monkeypatch.setattr(server.monitor, "recent", locked)
    elif state == "closed":
        monkeypatch.setattr(server, "monitor", None)
    answer = _get(server, "/recent?limit=20")
    assert answer.get("available", True) is (state == "good")
    shown = "Recent requests unavailable." if state != "good" else ">a<"
    _page(
        {SUMMARY.split("?")[0]: summary, "/recent": answer},
        f"""
        const list = element("recentBody").innerHTML;
        assert.ok(list.includes("{shown}"), list);
        """,
    )


@needs_node
@pytest.mark.parametrize("state", ["missing", "no folder"])
def test_handoffs_that_cannot_be_read_are_not_none(server, tmp_path, monkeypatch, state):
    if state != "missing":
        (tmp_path / "checked").write_text("")
    cfg = reroute.RerouteConfig(handoff_dir=str(tmp_path))
    monkeypatch.setattr(reroute, "load_reroute_config", lambda: cfg)
    answer = _get(server, "/v1/paks/handoffs?limit=12")
    shown = "No saved Handoff Paks" if state == "missing" else "Saved paks unavailable."
    _page(
        {"/v1/paks/handoffs": answer},
        f"""
        assert.equal(text("paks-count-badge"), "");
        const wrap = element("handoff-paks-wrap").innerHTML;
        assert.ok(wrap.includes("{shown}"), wrap);
        """,
    )


# ── One state of the ledger ──────────────────────────────────────────────────


def _write_before(monkeypatch, module, part, write, name="connect_readonly"):
    """Let another program commit when the first query with *part* in it starts."""
    real, done = getattr(module, name), []

    def connect(*args, **kwargs):
        conn = real(*args, **kwargs)

        def trace(sql):
            if part in sql and not done:
                done.append(sql)
                write()

        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(module, name, connect)
    return done


def test_the_burn_rate_is_that_of_the_counted_requests(server, monkeypatch):
    path = server.monitor.db_path
    _requests(path, [(100, "s", 10.0, {})])
    late = [(10_000, "late", 1000.0, {})]
    done = _write_before(
        monkeypatch, _dashboard_summary, "MIN(timestamp)", lambda: _requests(path, late)
    )
    window = _get(server, SUMMARY + "all")["window"]
    assert done and window["spend_usd"] == 10.0
    assert window["burn_usd_per_hr"] == pytest.approx(0.1, abs=0.001)


def test_the_latency_is_that_of_the_counted_requests(server, monkeypatch):
    path = server.monitor.db_path
    _requests(path, [(1, "s", 1.0, {"latency_ms": 100})])
    late = [(1, "s", 1.0, {"latency_ms": 90_000})] * 2
    done = _write_before(
        monkeypatch,
        _dashboard_summary,
        "SELECT session_id, latency_ms",
        lambda: _requests(path, late),
    )
    (session,) = _sessions(server)["sessions"]
    assert done and (session["request_count"], session["latency_p50"]) == (1, 100)


@pytest.mark.parametrize("before", ["LIMIT 2 OFFSET", "BETWEEN"])
@pytest.mark.parametrize("mode", ["WAL", "DELETE"])
def test_a_scan_has_no_request_that_came_later(server, monkeypatch, before, mode):
    """Without WAL, the upper ID alone keeps the limit."""
    monkeypatch.setattr(reroute, "_SCANNED_REQUESTS", 3)
    path = server.monitor.db_path
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"PRAGMA journal_mode = {mode}")
    _requests(path, [(n + 1, f"s{n}", 0.1, {}) for n in range(3)])
    done = _write_before(
        monkeypatch, reroute, before, lambda: _requests(path, [(0, "late", 9.0, {})])
    )
    scan = _get(server, SCAN + "all")["scan"]
    assert done and (scan["complete"], scan["sessions_scanned"]) == (True, 3)


def test_a_scan_keeps_the_requests_that_it_named(server, monkeypatch):
    """Another program deletes old requests while the scan runs."""
    monkeypatch.setattr(reroute, "_SCANNED_REQUESTS", 2)
    path = server.monitor.db_path
    _requests(path, [(3 - n, f"s{n}", 0.1, {}) for n in range(3)])

    def clean():
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("DELETE FROM requests")

    done = _write_before(monkeypatch, reroute, "BETWEEN", clean)
    scan = _get(server, SCAN + "all")["scan"]
    assert done and (scan["complete"], scan["sessions_scanned"]) == (False, 2)


def test_the_list_of_guard_events_is_a_part_of_the_counted_ones(server, audit, monkeypatch):
    _events(audit, *[(1, "block")] * 2)
    with closing(sqlite3.connect(audit)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")  # As the guard does it.
    late = [(0, "warn")] * 3
    done = _write_before(
        monkeypatch, sqlite3, "LIMIT 20", lambda: _events(audit, *late), name="connect"
    )
    answer = _get(server, GUARD + "24")
    assert done and answer["counts"]["total"] == len(answer["recent_events"]) == 2


ROUTES = [SUMMARY + "all", SESSIONS + "?hours=all", SCAN + "all"]


@pytest.mark.parametrize("address", ROUTES)
def test_a_page_that_reads_stops_no_writer(server, monkeypatch, address):
    """In WAL mode, a request is recorded while the page reads the ledger."""
    path, waited = server.monitor.db_path, []
    _requests(path, [(1, "s", 1.0, {})])
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)

    def write():
        started = time.monotonic()
        with closing(sqlite3.connect(path, timeout=0)) as conn, conn:
            conn.execute("UPDATE requests SET estimated_cost = 2.0")
        waited.append(time.monotonic() - started)

    for module in (_dashboard_summary, reroute):
        _write_before(monkeypatch, module, "FROM requests", write)
    _get(server, address)
    assert len(waited) == 1


@pytest.mark.parametrize(("mode", "one_state"), [("WAL", True), ("DELETE", False)])
def test_only_wal_gets_one_transaction_for_all_queries(server, mode, one_state):
    """In another mode, a writer would wait for all of them together."""
    path = server.monitor.db_path
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute(f"PRAGMA journal_mode = {mode}").fetchone() == (mode.lower(),)
    with closing(connect_readonly(path)) as conn:
        begin_read(conn)
        assert conn.in_transaction is one_state
        assert conn.execute("SELECT COUNT(*) FROM requests").fetchone() == (0,)
        _requests(path, [(0, "late", 1.0, {})])
        (seen,) = conn.execute("SELECT COUNT(*) FROM requests").fetchone()
        assert seen == (0 if one_state else 1)


@pytest.mark.parametrize("address", ROUTES)
@pytest.mark.parametrize("state", ["good", "damaged"])
def test_no_read_lock_stays_after_an_answer(server, address, state):
    """Without WAL, a read that stays open stops each writer. So every read has an end."""
    path = server.monitor.db_path
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("PRAGMA journal_mode = DELETE").fetchone() == ("delete",)
    _requests(path, [(1, "s", 1.0, {})])
    if state == "damaged":
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("ALTER TABLE requests RENAME COLUMN session_id TO other")
            conn.execute("ALTER TABLE requests RENAME COLUMN estimated_cost TO price")
    handler = _fake_handler(server, address)
    proxy_server._ProxyHandler.do_GET(handler)
    assert handler._status == 200 or state == "damaged"
    with closing(sqlite3.connect(path, timeout=0)) as conn, conn:
        conn.execute("UPDATE requests SET model = 'm'")


# ── Guard events ─────────────────────────────────────────────────────────────


@needs_node
@pytest.mark.parametrize(
    ("kind", "colour"),
    [("limit_unmeasurable", "danger"), ("block", "danger"), ("warn", "warn"), ("allow", "ok")],
)
def test_a_request_that_was_stopped_has_the_colour_of_a_stop(server, audit, kind, colour):
    _events(audit, (1, kind))
    _show(
        server,
        f"""
        const wrap = element("guard-events-wrap").innerHTML;
        assert.ok(wrap.includes('<span class="pill {colour}">{kind}</span>'), wrap);
        """,
    )

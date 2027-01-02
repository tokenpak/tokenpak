# SPDX-License-Identifier: Apache-2.0
"""What the web dashboard asks the proxy for, how often, and with which token.

The page runs in Node.js with a small stand-in for the browser.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from tokenpak.dashboard import DASHBOARD_DIR
from tokenpak.proxy._dashboard_access import TOKEN_HEADER
from tokenpak.proxy._dashboard_summary import window_hours, window_totals
from tokenpak.proxy.monitor import Monitor

NODE = shutil.which("node")
SUMMARY = "/v1/dashboard/summary"

# ── The page ─────────────────────────────────────────────────────────────────

BROWSER = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const html = fs.readFileSync(process.argv[1], "utf8");
const js = html.split("<script>")[1].split("</script>")[0];
const elements = new Map();
function element(id) {
    if (!elements.has(id)) elements.set(id, {
        style: {}, events: {}, classList: { add() {}, remove() {} },
        addEventListener(name, call) { this.events[name] = call; },
        // Both names change the same content.
        get textContent() { return this.innerHTML; },
        set textContent(value) { this.innerHTML = value; },
    });
    return elements.get(id);
}
const tick = () => new Promise(resolve => setImmediate(resolve));
let now = 1e12;
class Clock extends Date { static now() { return now; } }
let timer;
const PAGE = "http://127.0.0.1:8766//dashboard?mode=cli";
const asked = [];
const kept = new Map();
const addresses = [];
const empty = { window: { available: true } };
let answer = async () => ({ ok: true, status: 200, json: async () => empty });
const context = vm.createContext({
    AbortController, URLSearchParams, clearTimeout, setTimeout, Date: Clock, window: {},
    setInterval(call, ms) { timer = { call, ms }; },
    document: { hidden: false, getElementById: element, querySelectorAll: () => [] },
    location: { hash: process.argv[2] || "", href: PAGE + (process.argv[2] || "") },
    history: { replaceState(_state, _title, url) {
        addresses.push(url);
        context.location.hash = "";
    } },
    sessionStorage: {
        getItem: name => kept.has(name) ? kept.get(name) : null,
        setItem: (name, value) => kept.set(name, value),
    },
    fetch: (url, options) => {
        asked.push({ path: url.split("?")[0], headers: options.headers });
        return answer(url, options);
    },
});
async function settle() { for (let i = 0; i < 20; i++) await tick(); }
const locked = () => element("access-form").hidden === false;
const HEADER = "X-TokenPak-Dashboard-Token";
"""


def run_page(script, *arguments):
    end = "run().catch(err => { console.error(err); process.exitCode = 1; });"
    command = [NODE, "-e", f"{BROWSER}\nasync function run() {{{script}}}\n{end}"]
    command += [str(DASHBOARD_DIR / "index.html"), *arguments]
    done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout


needs_node = pytest.mark.skipif(NODE is None, reason="Dashboard JavaScript requires Node.js")


@needs_node
def test_the_requests_of_one_minute():
    script = """
        vm.runInContext(js, context);
        await settle();
        const all = new Set(asked.map(a => a.path));
        assert.ok(all.has("/metrics/dashboard") && all.has("/v1/cache-audit"));
        asked.length = 0;
        // One minute of a visible page.
        for (let i = 0; i < 6; i++) { now += timer.ms; timer.call(); await settle(); }
        const count = {};
        for (const a of asked) count[a.path] = (count[a.path] || 0) + 1;
        console.log(JSON.stringify(count));
        // A hidden page asks nothing, and refreshes as soon as somebody looks at it.
        asked.length = 0;
        context.document.hidden = true;
        for (let i = 0; i < 6; i++) { now += timer.ms; timer.call(); await settle(); }
        assert.equal(asked.length, 0);
        context.document.hidden = false;
        context.document.onvisibilitychange();
        await settle();
        assert.ok(asked.some(a => a.path === "/v1/cache-audit"));
        // A slow answer does not start a second cycle.
        asked.length = 0;
        let release;
        answer = () => new Promise(resolve => { release = () => resolve({ ok: false }); });
        now += timer.ms; timer.call(); await settle();
        const first = asked.length;
        now += timer.ms; timer.call(); await settle();
        assert.equal(asked.length, first);
    """
    count = json.loads(run_page(script))
    assert count.pop("/health") == count.pop(SUMMARY) == count.pop("/recent") == 6
    assert set(count.values()) == {2} and "/metrics/dashboard" in count
    assert sum(count.values()) + 18 <= 30  # It was 132.


@needs_node
@pytest.mark.parametrize("fault", ["stopped", "500", "no JSON", "locked ledger"])
def test_no_panel_keeps_old_numbers(fault):
    run_page(
        """
        const fault = process.argv[2];
        let broken = false;
        const times = [];
        const row = { session_id: "old-session", total_cost: 1, requests: 1 };
        const body = {
            config: { enabled: true }, recent_events: [], counts: {}, window: { available: true, requests: 1, spend_usd: 5 },
            summary: { requests: 3, cache_hit_requests: 3 }, sessions: [row], requests: [row],
        };
        answer = async (url) => {
            if (url.startsWith("/v1/cache-audit")) times.push(now);
            if (!broken) return { ok: true, status: 200, json: async () => body };
            if (fault === "stopped") throw Error("no connection");
            if (fault === "500") return { ok: false, status: 500 };
            const bad = { window: { available: false }, sessions: [], requests: [] };
            return { ok: true, status: 200, json: async () => {
                if (fault === "no JSON") throw SyntaxError("x");
                return bad;
            } };
        };
        const cycle = async () => { now += timer.ms; timer.call(); await settle(); };
        const texts = () => [
            element("guard-events-wrap").textContent, element("kpi-cache-value").textContent,
            element("recentBody").innerHTML, element("sessionsBody").innerHTML,
        ];
        vm.runInContext(js, context);
        await settle();
        assert.ok(texts().every(t => !/unavailable/i.test(t)), texts().join());
        assert.match(element("sessionsBody").innerHTML, /old-session/);
        broken = true;
        // The page never says "none", also not for a moment.
        const said = [];
        for (const id of ["recentBody", "sessionsBody"]) {
            let html = element(id).innerHTML;
            Object.defineProperty(element(id), "innerHTML", {
                get: () => html, set: value => { html = value; said.push(value); },
            });
        }
        await cycle();
        assert.ok(said.length && said.every(t => /unavailable/i.test(t)), said.join());
        assert.ok(texts().every(t => /unavailable/i.test(t)), texts().join());
        // All panels are back with the first good answer.
        broken = false;
        times.length = 0;
        await cycle();
        assert.equal(times.length, 1);
        assert.ok(texts().every(t => !/unavailable/i.test(t)), texts().join());
        """,
        fault,
    )


@needs_node
def test_slow_panels_do_not_wait_longer_than_30_seconds():
    run_page("""
        const times = [];
        answer = async (url) => {
            if (url.startsWith("/v1/cache-audit")) { times.push(now); now += 4000; }
            const body = { window: { available: true, spend_usd: 5 } };
            return { ok: true, status: 200, json: async () => body };
        };
        let clock = now;
        vm.runInContext(js, context);
        await settle();
        for (let i = 0; i < 6; i++) {
            clock += timer.ms; now = clock; timer.call(); await settle();
        }
        assert.deepEqual(times.map(t => (t - times[0]) / 1000), [0, 30, 60]);
    """)


@needs_node
def test_the_page_shows_that_it_needs_a_token():
    run_page("""
        const right = "synthetic-token";
        answer = async (url, options) => {
            const open = url === "/health" || options.headers[HEADER] === right;
            return { ok: open, status: open ? 200 : 401, json: async () => ({ version: "1" }) };
        };
        vm.runInContext(js, context);
        await settle();
        assert.ok(locked());
        assert.equal(element("status-label").textContent, "Locked");
        assert.match(element("access-message").textContent, /needs its access token/);
        for (const id of ["recentBody", "sessionsBody", "handoff-paks-wrap"]) {
            assert.match(element(id).innerHTML, /unavailable/, id);
        }
        assert.ok(asked.every(a => !(HEADER in a.headers)));
        // It waits for the token and does not ask again.
        asked.length = 0;
        now += 60000; timer.call(); await settle();
        assert.equal(asked.length, 0);
        const submit = async value => {
            element("access-token").value = value;
            element("access-form").events.submit({ preventDefault() {} });
            assert.equal(element("access-token").value, "");
            await settle();
        };
        for (const wrong of ["wrong", "é", "a b"]) {
            await submit(wrong);
            assert.ok(locked(), wrong);
            assert.match(element("access-message").textContent, /not the access token/);
        }
        await submit("  " + right + " ");
        assert.ok(!locked());
        assert.notEqual(element("status-label").textContent, "Locked");
        assert.equal(kept.get(HEADER), right);
    """)


@needs_node
@pytest.mark.parametrize("storage", [True, False])
def test_a_token_in_the_address_is_taken_out_of_it(storage):
    blocked = "Object.defineProperty(context, 'sessionStorage', { get() { throw Error('x'); } });"
    run_page(
        ("" if storage else blocked)
        + """
        vm.runInContext(js, context);
        await settle();
        assert.deepEqual(addresses, [PAGE]);
        assert.ok(asked.length && asked.every(a => a.headers[HEADER] === "synthetic-token"));
        assert.ok(asked.every(a => !a.path.includes("synthetic")));
        context.location.hash = "#token=second";
        asked.length = 0;
        context.window.onhashchange();
        await settle();
        assert.equal(addresses.length, 2);
        assert.ok(asked.length && asked.every(a => a.headers[HEADER] === "second"));
        """,
        "#token=synthetic-token",
    )


@needs_node
def test_the_page_names_who_caused_the_cache_reads():
    run_page("""
        const reads = { proxy: 0, client: 5, provider_auto: 12000, unknown: 7 };
        const body = {
            summary: { requests: 3, cache_hit_requests: 3, cache_read_by_origin_detail: reads },
        };
        answer = async () => ({ ok: true, status: 200, json: async () => body });
        vm.runInContext(js, context);
        await settle();
        assert.equal(element("cache-origin-pill").textContent,
            "TokenPak 0 · client 5 · provider 12.0k · origin unknown 7");
    """)


def test_the_page_and_the_proxy_use_the_same_header():
    page = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    assert f"TOKEN_HEADER = '{TOKEN_HEADER}'" in page
    assert "localStorage" not in page


# ── The totals ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("query", "hours"),
    [("", 24), ("?hours=1", 1), ("?hours=all", None), ("?hours=0", None), ("?hours=-5", 1)]
    + [("?hours=9999999", None), (f"?hours={'9' * 400}", None)]
    + [(f"?hours={bad}", 24) for bad in ("x", "", "1.5", "nan", "9" * 5_000)],
)
def test_the_hours_of_an_address(query, hours):
    assert window_hours(SUMMARY + query) == hours


@pytest.fixture
def ledger(tmp_path):
    path = str(tmp_path / "monitor.db")
    monitor = Monitor(db_path=path)
    # Hours ago, cost, status, origin, cached tokens, tokens removed by compression.
    rows = [
        (0, 1.0, 200, "proxy", 1_000_000, 0),
        (0, 1.0, 200, "client", 2_000_000, 500_000),
        (2, 1.0, None, "provider_auto", 3_000_000, 0),
        (2, 0.0, 429, "proxy", 4_000_000, 700_000),
        (100, 7.0, 200, "unknown", 5_000_000, 0),
    ]
    assert monitor.stop(timeout=5)
    with closing(sqlite3.connect(path)) as conn, conn:
        for hours, cost, status, origin, read, removed in rows:
            conn.execute(
                "INSERT INTO requests (timestamp, model, estimated_cost, status_code,"
                " cache_origin, cache_read_tokens, proxy_compressed_tokens)"
                " VALUES (?, 'claude-fable-5-2', ?, ?, ?, ?, ?)",
                (
                    (datetime.now() - timedelta(hours=hours, minutes=1)).isoformat(),
                    *(cost, status, origin, read, removed),
                ),
            )
    return path


def test_the_totals_are_for_one_window(ledger):
    last_hour = window_totals(ledger, 1, time.time())
    assert last_hour["window"] == {
        "available": True,
        "requests": 2,
        "spend_usd": 2.0,
        "unpriced_requests": 0,
        "subscription_usd": 0.0,
        "burn_usd_per_hr": 2.0,
        "errors": 0,
    }
    # 8 USD for a million input tokens, 0.20 for cached ones.
    assert last_hour["savings"] == {
        "compression": {"tokens": 500_000, "usd": 4.0},
        "proxy_cache": {"tokens": 1_000_000, "usd": 7.8},
        "other_cache": {"tokens": 2_000_000, "usd": 15.6},
    }
    day = window_totals(ledger, 24, time.time())
    assert day["window"]["requests"] == 4 and day["window"]["errors"] == 1
    assert day["window"]["burn_usd_per_hr"] == 0.125
    assert day["savings"]["proxy_cache"]["tokens"] == 1_000_000
    assert day["savings"]["other_cache"]["tokens"] == 5_000_000


def test_the_burn_rate_of_all_requests_starts_with_the_first_one(ledger):
    """The proxy started a moment ago, and the ledger is 100 hours old."""
    total = window_totals(ledger, None, time.time())
    assert total["window"]["spend_usd"] == 10.0
    assert total["window"]["burn_usd_per_hr"] == pytest.approx(0.1, abs=0.001)
    with closing(sqlite3.connect(ledger)) as conn, conn:
        insert = "INSERT INTO requests (timestamp, model) VALUES (?, 'm')"
        conn.executemany(insert, [("",), ("0000",), ("1970-01-01T00:00:00",)])
    total = window_totals(ledger, None, time.time())
    assert total["window"]["burn_usd_per_hr"] == pytest.approx(0.1, abs=0.001)
    # Without a time that it can read, it takes the start of the proxy.
    with closing(sqlite3.connect(ledger)) as conn, conn:
        conn.execute("UPDATE requests SET timestamp = ''")
    started = time.time() - 20 * 3600
    assert window_totals(ledger, None, started)["window"]["burn_usd_per_hr"] == 0.5


def test_a_ledger_without_the_origin_of_cache_reads(ledger):
    with closing(sqlite3.connect(ledger)) as conn, conn:
        conn.execute("ALTER TABLE requests DROP COLUMN cache_origin")
    total = window_totals(ledger, None, time.time())
    assert total["window"]["spend_usd"] == 10.0
    assert total["savings"]["proxy_cache"]["tokens"] == 0
    assert total["savings"]["other_cache"]["tokens"] == 11_000_000


def test_no_ledger_and_a_damaged_one(tmp_path):
    missing = window_totals(str(tmp_path / "none.db"), 24, time.time())
    assert missing["window"]["available"] is True and missing["window"]["requests"] == 0
    assert not list(tmp_path.iterdir())
    damaged = tmp_path / "monitor.db"
    damaged.write_bytes(b"no database " * 100)
    answer = window_totals(str(damaged), None, time.time())
    assert answer["window"].pop("available") is False and answer["savings"] is None
    assert len(answer["window"]) == 6 and set(answer["window"].values()) == {None}
    damaged.write_bytes(b"")
    assert window_totals(str(damaged), 24, time.time())["window"]["available"] is False


def test_the_routes_give_the_same_totals(recording_proxy, ledger):
    recording_proxy.monitor.db_path = ledger
    for query in ("", "?hours=1", "?hours=all"):
        answers = [
            json.loads(recording_proxy.send("GET", path + query).body)
            for path in (SUMMARY, "/v1/spend-guard/summary")
        ]
        assert answers[0]["window"] == answers[1]["window"]
        assert answers[0]["window_hours"] == answers[1]["window_hours"]
        assert answers[0]["window"]["requests"] > 0
        assert answers[0]["status"]["providers"]

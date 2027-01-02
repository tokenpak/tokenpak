"""Check the dashboard's real refresh callbacks against reordered local responses."""

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest

from tokenpak import dashboard
from tokenpak.dashboard import DASHBOARD_DIR

NODE = shutil.which("node")


def test_dashboard_is_utf8_on_non_utf8_systems(monkeypatch, tmp_path):
    page = "<title>TokenPak — cache hits</title>"
    (tmp_path / "index.html").write_text(page, encoding="utf-8")
    monkeypatch.setattr(dashboard, "DASHBOARD_DIR", tmp_path)
    read = Path.read_text

    def windows_default(path, encoding=None, **kwargs):
        return read(path, encoding=encoding or "cp1252", **kwargs)

    monkeypatch.setattr(Path, "read_text", windows_default)
    result = asyncio.run(dashboard.serve_dashboard_file("/"))
    assert result is not None and result[0] == page


@pytest.mark.skipif(NODE is None, reason="Dashboard JavaScript requires Node.js")
def test_refresh_order_and_unavailable_summaries():
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const html = fs.readFileSync(process.argv[1], "utf8");
const js = html.split("<script>")[1].split("</script>")[0];
const elements = new Map();
function element(id) {
    if (!elements.has(id)) elements.set(id, {
        style: {}, classList: { add() {}, remove() {} }, addEventListener() {},
    });
    return elements.get(id);
}
const context = vm.createContext({
    AbortController, clearTimeout, setTimeout, setInterval() {}, window: {},
    document: { getElementById: element, querySelectorAll: () => [] },
    fetch: async () => ({ ok: false }),
});
const text = id => element(id).textContent;
const tick = () => new Promise(resolve => setImmediate(resolve));

async function run() {
    vm.runInContext(js, context);
    await tick(); // Let initial setup finish before controlling the responses.
    let mode = "ok";
    let release;
    const delayed = new Promise(resolve => { release = resolve; });
    context.fetch = async url => {
        const route = new URL(url, "http://localhost");
        const hours = route.searchParams.get("hours");
        const value = hours === "1" ? 2 : 175;
        if (route.pathname === "/stats/session") {
            return {ok: true, json: async () => ({total_cost: 4})};
        }
        if (!hours) return {ok: true, json: async () => ({})};
        if (mode === "outage") return {ok: false};
        if (mode === "partial") return {ok: true, json: async () => ({
            config: {enabled: true}, window: {available: false, spend_usd: null},
            audit_available: false, scan: {error: "unavailable"},
        })};
        // Deliberately return an old result even if its request was cancelled.
        if (hours === "1") await delayed;
        return {ok: true, json: async () => ({
            config: {enabled: true}, window: {spend_usd: value, requests: 4, errors: 0},
            summary: {requests: mode === "empty" ? 0 : 4, cache_hit_requests: 2,
                      cache_read_share: 0.75, share_samples: 3,
                      input_mix: {cache_read_tokens: 75, cache_creation_tokens: 5, uncached_input_tokens: 20},
                      net_cache_savings_usd: value, cache_read_tokens: value},
            models: [{model: "example", requests: 4, cache_hit_rate: 0.5,
                      cache_read_share: 0.75, median_cache_read_share: 0.95}],
            scan: {estimated_saveable_usd: value, sessions_scanned: 4},
        })};
    };
    const refresh = hours => vm.runInContext("activeHours = '" + hours + "'; refreshAll()", context);
    await refresh(24);
    const sameWindow = refresh(24);
    assert.equal(text("kpi-spend-value"), "$175.00");
    await sameWindow;
    assert.match(text("kpi-cache-sub"), /75.0% input reused/);
    assert.equal(element("mix-read").style.width, "75%");
    assert.match(element("mix-legend").innerHTML, /3 of 4 requests/);
    assert.match(element("cache-models-wrap").innerHTML, /75.0%/);
    assert.doesNotMatch(element("cache-models-wrap").innerHTML, /95.0%/);
    const old = refresh(1);
    for (const field of ["spend", "reroute", "cache", "guard"]) {
        assert.equal(text("kpi-" + field + "-value"), "Loading…", field);
    }
    assert.match(text("kpi-spend-label"), /1h/);
    assert.match(text("kpi-cache-label"), /1h/);
    assert.equal(text("reroute-radar-wrap"), "Loading…");
    assert.equal(text("compaction-grid"), "Loading…");
    assert.equal(element("mix-read").style.width, "0%");
    assert.match(text("last-update"), /Loading/);
    await refresh(168);
    assert.equal(text("kpi-spend-value"), "$175.00");
    assert.match(text("kpi-spend-label"), /7d/);
    element("last-update").textContent = "newest";
    release();
    await old;
    for (const field of ["spend", "reroute", "cache"]) {
        assert.equal(text("kpi-" + field + "-value"), "$175.00", field);
    }
    assert.equal(text("last-update"), "newest");
    mode = "empty";
    await refresh(24);
    assert.equal(text("kpi-cache-value"), "$0.00");
    assert.equal(element("mix-read").style.width, "0%");
    assert.doesNotMatch(text("cache-origin-pill"), /2 \/ 4/);
    mode = "partial";
    await refresh(24);
    assert.equal(text("kpi-reroute-value"), "Unavailable");
    assert.equal(text("kpi-spend-value"), "Unavailable");
    assert.equal(text("kpi-guard-sub"), "Guard events unavailable.");
    assert.equal(text("guard-events-wrap"), "Guard events unavailable.");
    mode = "outage";
    await refresh("all");
    for (const field of ["spend", "reroute", "cache"]) {
        assert.equal(text("kpi-" + field + "-value"), "Unavailable", field);
    }
    assert.notEqual(text("kpi-guard-pill"), "ACTIVE");
    mode = "ok";
    await refresh(168);
    assert.equal(text("kpi-spend-value"), "$175.00");
}
const timer = setTimeout(() => { throw Error("No dashboard result"); }, 8000);
run().catch(err => { console.error(err); process.exitCode = 1; }).finally(() => clearTimeout(timer));
"""
    subprocess.run(
        [NODE, "-e", script, str(DASHBOARD_DIR / "index.html")],
        check=True,
        timeout=30,
    )

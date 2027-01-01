# SPDX-License-Identifier: Apache-2.0
"""What the web dashboard says must be what the stores hold.

No total comes from a list that has a limit, and a number that covers less than
its name says so. Each control passes with few records, so a failure of the other
case is about the limit and not about the setup.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from tests.proxy.test_dashboard_new_routes import _fake_handler, _get, _make_server
from tests.proxy.test_dashboard_polling import needs_node, run_page
from tokenpak.core import config_loader
from tokenpak.proxy import server as proxy_server
from tokenpak.proxy.tokenpak_guard.audit import write_audit
from tokenpak.proxy.upstream_retry import persist_failed_request_metadata

HOUR = 3600.0
RECORDS = "Retry-boundary failure records"


def _requests(db_path, rows) -> None:
    """Rows of the ledger: hours ago, session, cost and other columns."""
    with closing(sqlite3.connect(str(db_path))) as conn, conn:
        for hours, session, cost, more in rows:
            values = {
                "timestamp": (datetime.now() - timedelta(hours=hours)).isoformat(),
                "session_id": session,
                "estimated_cost": cost,
                "model": "claude-sonnet-4-6",
                "status_code": 200,
                **more,
            }
            marks = ", ".join("?" * len(values))
            conn.execute(
                f"INSERT INTO requests ({', '.join(values)}) VALUES ({marks})",
                tuple(values.values()),
            )


# The page with one answer for every address. The script reads the elements after it.
def _page(answers, script) -> None:
    run_page(
        f"""
        const answers = {json.dumps(answers)};
        answer = async (url) => ({{
            ok: true, status: 200, json: async () => answers[url.split("?")[0]] ?? {{}},
        }});
        vm.runInContext(js, context);
        await settle();
        const text = id => String(element(id).textContent ?? "");
        {script}
        """
    )


def _cache(reads):
    """An answer of the cache audit with the origins *reads*."""
    return {**CACHE, "summary": {**CACHE["summary"], "cache_read_by_origin_detail": reads}}


def _summary(**window):
    window = {
        "available": True,
        **{"requests": 4, "spend_usd": 10.0, "burn_usd_per_hr": 1.0, "errors": 0},
        **window,
    }
    return {"window_hours": 24, "window": window, "savings": None}


# ── a. Errors ────────────────────────────────────────────────────────────────


def test_a_failed_send_without_a_ledger_row_is_in_the_summary(tmp_path, monkeypatch):
    folder = tmp_path / "recovery"
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(folder))
    for name in ("new-1", "new-2", "old"):
        saved = persist_failed_request_metadata(
            request_id=name,
            tip_plan_id="",
            target_url="https://example.invalid/v1",
            method="POST",
            headers={},
            body=b"{}",
            stream_started=False,
            recovery_status="terminally_failed",
            error_type="TimeoutError",
            error_message="synthetic",
        )
        assert saved is not None
    record = json.loads((folder / "old.json").read_text(encoding="utf-8"))
    record["created_at"] = time.time() - 48 * HOUR
    (folder / "old.json").write_text(json.dumps(record), encoding="utf-8")
    os.utime(folder / "old.json", (record["created_at"],) * 2)

    ps = _make_server(tmp_path)
    body = _get(ps, "/v1/dashboard/summary?hours=24")
    assert body["window"]["errors"] == 0  # The ledger has none of them.
    assert body["failed_sends"]["retry_boundary_records"] == 2
    body = _get(ps, "/v1/dashboard/summary?hours=all")
    assert body["failed_sends"]["retry_boundary_records"] == 3


@needs_node
def test_the_page_shows_failed_sends_apart_from_ledger_errors():
    summary = {**_summary(errors=1), "failed_sends": {"retry_boundary_records": 3}}
    _page(
        {"/v1/dashboard/summary": summary},
        f"""
        const all = [...elements.keys()].map(text).join(" | ");
        assert.ok(all.includes({json.dumps(RECORDS)}), "names the records");
        assert.match(all, /{RECORDS}[^|]*\\b3\\b|\\b3\\b[^|]*{RECORDS}/i);
        assert.ok(!/\\b4 (errors|failures)/.test(all), "never one sum");
        """,
    )


@needs_node
def test_no_errors_is_not_a_good_result():
    """Failures can be missing from the ledger, so a zero is no assurance."""
    _page(
        {"/v1/dashboard/summary": _summary()},
        """
        assert.match(text("kpi-errors-pill"), /\\b0\\b/);
        assert.ok(!/\\bok\\b/.test(element("kpi-errors-pill").className));
        """,
    )


# ── b. Cost ──────────────────────────────────────────────────────────────────


def test_the_summary_has_the_part_with_an_unknown_billed_cost(tmp_path):
    ps = _make_server(tmp_path)
    _requests(
        ps.monitor.db_path,
        [
            (1, "s", 3.0, {"cost_basis": "subscription_billed_cost_unknown"}),
            (1, "s", 5.0, {"cost_basis": "estimated"}),
            (1, "s", 2.0, {"cost_basis": ""}),  # A row of an older version.
        ],
    )
    window = _get(ps, "/v1/dashboard/summary?hours=24")["window"]
    assert window["spend_usd"] == 10.0
    assert window["subscription_usd"] == 3.0


@needs_node
def test_the_page_does_not_call_an_estimate_spend():
    _page(
        {"/v1/dashboard/summary": _summary(subscription_usd=10.0)},
        """
        assert.match(text("kpi-spend-label"), /^Estimated cost at API list rates/i);
        assert.match(text("kpi-spend-sub"), /billed cost unknown/i);
        """,
    )


# ── c. Cache ─────────────────────────────────────────────────────────────────

CACHE = {
    "summary": {
        **{"requests": 3, "cache_hit_requests": 3, "cache_hit_rate": 1.0},
        **{"net_cache_savings_usd": 34.5, "cache_write_overhead_usd": 0.5},
    },
    "models": [{"model": "m", "requests": 3, "cache_hit_rate": 1, "net_cache_savings_usd": 34.5}],
}


@needs_node
def test_the_page_names_unknown_origins_and_its_own_zero():
    reads = {"proxy": 0, "client": 5, "provider_auto": 12000, "unknown": 7}
    _page(
        {
            "/v1/cache-audit": _cache(reads),
            "/v1/dashboard/summary": _summary(),
        },
        """
        const pill = text("cache-origin-pill");
        assert.match(pill, /client 5\\b/);
        assert.match(pill, /TokenPak 0\\b/);
        assert.match(pill, /unknown 7\\b/i);
        """,
    )


@needs_node
def test_the_page_claims_no_saving_that_tokenpak_did_not_make():
    _page(
        {"/v1/cache-audit": CACHE},
        """
        assert.ok(!/saved/i.test(text("cache-models-wrap")), "column");
        const card = html.match(/<div class="([^"]*)" id="kpi-cache-value"/)[1];
        assert.ok(!card.includes("signal-gold"), "colour");
        """,
    )


# ── d. Handoffs ──────────────────────────────────────────────────────────────


@needs_node
@pytest.mark.parametrize("saved", [pytest.param(3, id="control"), 12])
def test_the_badge_does_not_present_a_limit_as_the_total(saved):
    items = [{"title": "t", "pak_id": str(i), "seed_prompt": "s", "pak": {}} for i in range(saved)]
    wanted = r"/^\(3\)$/" if saved == 3 else r"/newest 12|12\+/"
    _page(
        {"/v1/paks/handoffs": {"handoffs": items, "count": saved}},
        f"assert.match(text('paks-count-badge'), {wanted});",
    )


# ── e. Guard ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("warnings", [pytest.param(20, id="control"), 300])
@pytest.mark.parametrize("hours", ["24", "all"])
def test_the_guard_counts_every_event_of_the_window(tmp_path, monkeypatch, warnings, hours):
    config, audit = tmp_path / "config.yaml", str(tmp_path / "guard.db")
    config.write_text(f"tokenpak_guard: {{audit_db_path: {json.dumps(audit)}}}\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))
    monkeypatch.setattr(config_loader, "_config", None)
    config_loader.load_config()
    write_audit(audit, event_type="block", session_id="s", decision_str="block")
    write_audit(audit, event_type="hard_block", session_id="s", decision_str="block")
    with closing(sqlite3.connect(audit)) as conn, conn:
        # The two blocks are older than each warning, and inside the window.
        conn.execute("UPDATE spend_guard_audit SET ts = ?", (time.time() - HOUR,))
        conn.executemany(
            "INSERT INTO spend_guard_audit (ts, event_type) VALUES (?, 'warn')",
            [(time.time() - 60,)] * warnings,
        )
    body = _get(_make_server(tmp_path), f"/v1/guard/summary?hours={hours}")
    counts = body["counts"]
    assert (counts["blocks"], counts["hard_blocks"]) == (1, 1)
    assert (counts["warns"], counts["total"]) == (warnings, warnings + 2)
    assert len(body["recent_events"]) <= 20


# ── f. Reroute ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("older", [pytest.param(20, id="control"), 2_050])
def test_a_scan_of_all_time_has_the_newest_session(tmp_path, older):
    ps = _make_server(tmp_path)
    tokens = {"input_tokens": 90_000}
    _requests(ps.monitor.db_path, [(500, "old", 0.1, tokens)] * older + [(1, "new", 0.1, tokens)])
    day = _get(ps, "/v1/reroute/scan?hours=24")["scan"]
    scan = _get(ps, "/v1/reroute/scan?hours=all")["scan"]
    assert day["sessions_scanned"] == 1
    # Or the answer says that it does not cover the period.
    assert scan["sessions_scanned"] == 2 or scan.get("complete") is False


# ── g. Top Sessions ──────────────────────────────────────────────────────────


def _top_sessions(ps, hours) -> list[str]:
    handler = _fake_handler(ps, f"/metrics/dashboard?hours={hours}")
    proxy_server._ProxyHandler.do_GET(handler)
    if handler._status == 404:  # A server that knows no window for this list.
        body = _get(ps, "/metrics/dashboard")
    else:
        assert handler._status == 200
        body = json.loads(handler.wfile.getvalue().decode())
    return [session["session_id"] for session in body["sessions"]]


@pytest.mark.parametrize("others", [pytest.param(5, id="control"), 25])
def test_the_most_expensive_session_is_a_top_session(tmp_path, others):
    ps = _make_server(tmp_path)
    rows = [(1, f"cheap-{i}", 0.01, {}) for i in range(others) for _ in range(3)]
    _requests(ps.monitor.db_path, [*rows, (1, "dear", 99.0, {})])
    assert "dear" in _top_sessions(ps, "24")


def test_top_sessions_are_those_of_the_selected_window(tmp_path):
    ps = _make_server(tmp_path)
    _requests(ps.monitor.db_path, [(1, "today", 1.0, {}), (500, "last-month", 9.0, {})])
    assert set(_top_sessions(ps, "all")) == {"today", "last-month"}
    assert _top_sessions(ps, "24") == ["today"]


@needs_node
def test_the_page_asks_for_the_sessions_of_the_window():
    run_page("""
        const urls = [];
        answer = async (url) => {
            urls.push(url);
            return { ok: true, status: 200, json: async () => empty };
        };
        vm.runInContext(js, context);
        await settle();
        const asked = urls.filter(url => url.startsWith("/metrics/dashboard"));
        assert.ok(asked.length && asked.every(url => /[?&]hours=24\\b/.test(url)), asked.join());
    """)

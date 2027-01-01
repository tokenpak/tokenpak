# SPDX-License-Identifier: Apache-2.0
"""Structural and contract tests for the TIP Control-Plane Mission Control dashboard
(`tokenpak/dashboard/index.html`).

Asserts the Mission Control information hierarchy, four executive KPIs, OAuth-aware
status strip, live cache forensics & invalidation wiring, reroute radar + handoff Paks,
flight recorder tabs, non-blocking per-panel refresh budget (5s), and zero external URLs.
No live proxy or network access is required — the file is read directly from disk.
"""

from __future__ import annotations

import re

import pytest

from tokenpak.dashboard import DASHBOARD_DIR

INDEX_HTML = DASHBOARD_DIR / "index.html"


@pytest.fixture(scope="module")
def html() -> str:
    assert INDEX_HTML.exists(), f"dashboard index.html not found at {INDEX_HTML}"
    return INDEX_HTML.read_text(encoding="utf-8")


class TestFileExists:
    def test_index_html_exists(self):
        assert INDEX_HTML.exists()


class TestMissionControlHierarchy:
    """Top-to-bottom order matches the TIP Control-Plane Mission Control layout."""

    def test_blocks_appear_in_order(self, html):
        markers = [
            ("topbar", 'id="topbar"'),
            ("status_strip", 'id="status-strip"'),
            ("kpi_strip", 'id="kpi-strip"'),
            ("workspace", 'id="control-plane-workspace"'),
            ("cache_forensics", 'id="cache-forensics-panel"'),
            ("reroute_panel", 'id="reroute-panel"'),
            ("flight_recorder", 'id="flight-recorder-panel"'),
            ("quick_actions", 'id="quick-actions"'),
        ]
        positions = []
        for name, marker in markers:
            idx = html.find(marker)
            assert idx != -1, f"missing block marker for {name}: {marker}"
            positions.append((name, idx))
        ordered = [name for name, _ in positions]
        sorted_by_position = [name for name, _ in sorted(positions, key=lambda p: p[1])]
        assert ordered == sorted_by_position, f"blocks out of order: {ordered}"

    def test_time_window_selector_present(self, html):
        assert 'id="window-selector"' in html
        for win in ("1", "24", "168", "all"):
            assert f'data-hours="{win}"' in html


class TestExecutiveKPIs:
    def test_four_executive_kpi_cards_present(self, html):
        for card_id in (
            "kpi-spend-card",
            "kpi-cache-card",
            "kpi-guard-card",
            "kpi-reroute-card",
        ):
            assert f'id="{card_id}"' in html

    def test_brand_signal_value_and_accent_tokens_present(self, html):
        assert "--tp-signal-value" in html
        assert "#EDE085" in html
        assert "--tp-accent" in html
        assert "#00B4AA" in html

    def test_no_bare_em_dash_placeholders_in_kpi_strip(self, html):
        kpi_block = html[html.find('id="kpi-strip"') : html.find('id="control-plane-workspace"')]
        assert "—</div>" not in kpi_block


class TestGuardTab:
    def test_shows_the_token_limits_of_each_model(self, html):
        tab = html[html.find('id="main-tab-guard"') :]
        assert 'id="guard-model-limits"' in tab
        assert "sg.model_limits" in html
        assert "esc(m.model)" in html and "esc(m.text)" in html
        assert "Could not read the guard settings or the request ledger." in html


class TestStatusStripOAuthAware:
    def test_all_four_signal_states_styled(self, html):
        for state in ("healthy", "idle", "degraded", "error"):
            assert f".status-dot.{state}" in html

    def test_status_strip_is_single_combined_element(self, html):
        assert html.count('id="status-strip"') == 1

    def test_status_strip_carries_live_runtime_facts(self, html):
        for elem_id in (
            "status-dot",
            "status-label",
            "status-auth",
            "status-last-request",
            "status-inflight",
            "status-uptime",
        ):
            assert f'id="{elem_id}"' in html

    def test_oauth_passthrough_recognized_as_healthy_when_traffic_flows(self, html):
        # Active Claude Code / Codex proxies authenticate via client OAuth headers
        # rather than static env API keys — must not raise a false-alarm Error badge.
        assert "client OAuth" in html
        assert "routing active" in html


class TestCacheForensicsTruth:
    def test_wired_to_cache_audit_and_the_origins_of_the_window(self, html):
        assert "/v1/cache-audit" in html
        assert "cache_read_by_origin_detail" in html
        assert "/cache-stats" not in html  # It knows only the last 24 hours.

    def test_token_mix_bar_and_breakdown_containers_present(self, html):
        for elem_id in (
            "mix-read",
            "mix-write",
            "mix-uncached",
            "cache-models-wrap",
            "cache-invalidations-wrap",
            "cache-findings-wrap",
        ):
            assert f'id="{elem_id}"' in html

    def test_no_stray_uptime_derived_cache_hit_rate_formula(self, html):
        assert not re.search(r"uptime_hours\s*\|\|\s*0\s*\)\s*/\s*24", html)


class TestRerouteAndHandoffsPanel:
    def test_wired_to_reroute_scan_and_handoff_endpoints(self, html):
        assert "/v1/reroute/scan" in html
        assert "/v1/paks/handoffs" in html

    def test_radar_and_paks_tabs_with_copy_actions(self, html):
        assert 'id="rr-tab-radar"' in html
        assert 'id="rr-tab-paks"' in html
        assert "__copySeed" in html
        assert "__copyRrCmd" in html


class TestFlightRecorderTabs:
    def test_recent_table_columns_and_endpoint(self, html):
        table_block = html[html.find('id="recentTable"') : html.find('id="recentTable"') + 1600]
        for column in (
            "Time",
            "Model",
            "Uncached In",
            "Cache Read",
            "Cache Write",
            "Out",
            "Cost",
            "Latency",
            "Origin",
            "Session",
        ):
            assert f">{column}<" in table_block
        assert "/recent?limit=20" in html

    def test_sessions_guard_and_compaction_tabs_present(self, html):
        assert 'id="sessionsTable"' in html
        assert 'id="guard-policy-grid"' in html
        assert 'id="compaction-grid"' in html
        assert "/metrics/dashboard" in html
        assert "/v1/guard/summary" in html

    def test_tpk_directive_chips_present(self, html):
        for directive in (
            "[TPK: allow=once]",
            "[TPK: reroute=skip]",
            "[TPK: max=$5]",
            "[TPK: estimate=on]",
            "[TPK: cancel]",
        ):
            assert directive in html


class TestPerformanceAndIsolation:
    def test_refresh_interval_is_10s_and_pauses_when_hidden(self, html):
        match = re.search(r"REFRESH_INTERVAL\s*=\s*(\d+)", html)
        assert match, "REFRESH_INTERVAL not found"
        assert int(match.group(1)) == 10000
        assert "document.hidden" in html

    def test_non_blocking_fetches_with_abort_timeout(self, html):
        assert "AbortController" in html
        # Heavy /metrics/dashboard fetch must stay isolated from KPI/audit/reroute renders
        assert "withTotals(pDash).then(" in html
        assert "Promise.all([pHealth, pStatus, pStats, pCacheStats, pDash" not in html

    def test_no_external_resource_references(self, html):
        assert "http://" not in html
        assert "https://" not in html

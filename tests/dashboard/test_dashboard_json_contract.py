# SPDX-License-Identifier: Apache-2.0
"""Dashboard v2 JSON contract and compatibility tests."""

from __future__ import annotations

import json

import pytest

from tokenpak.cli.commands import dashboard
from tokenpak.platform.capabilities import _detect_dashboard_capabilities
from tokenpak.proxy import server


def test_dashboard_json_contract_reports_unavailable_sources_as_unknown(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setattr(dashboard, "_http_get", lambda *args, **kwargs: None)

    payload = dashboard.collect_dashboard_snapshot()

    assert payload["schema_version"] == dashboard.SCHEMA_VERSION
    for key in (
        "generated_at",
        "capabilities",
        "sources",
        "summary",
        "dispatch",
        "companion",
        "spend",
        "debug",
        "warnings",
    ):
        assert key in payload

    assert payload["summary"]["proxy"]["state"] == "unknown"
    assert payload["summary"]["requests"] == {
        "state": "not_measured",
        "value": None,
        "source": "proxy_stats",
        "unit": "count",
    }
    assert payload["spend"]["saved_usd"]["state"] == "not_measured"
    assert payload["spend"]["saved_usd"]["value"] is None
    assert payload["capabilities"]["fleet_projection"]["default_enabled"] is False
    assert payload["debug"]["tokenpak_home"] == str(tmp_path)
    assert payload["layout"]["name"] == "home"
    assert payload["layout"]["read_only"] is True
    assert payload["layout"]["mutation_controls"] == []


def test_dashboard_json_contract_preserves_measured_zero(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))

    responses = {
        "/health": {"status": "ok"},
        "/stats": {
            "requests": 0,
            "errors": 0,
            "saved_tokens": 0,
            "saved_dollars": 0.0,
            "compression_ratio": 0.5,
        },
        "/stats/session": None,
        "/degradation": {"recent_events": []},
    }
    monkeypatch.setattr(
        dashboard,
        "_http_get",
        lambda path, *args, **kwargs: responses.get(path),
    )

    payload = dashboard.collect_dashboard_snapshot()

    assert payload["summary"]["proxy"]["state"] == "running"
    assert payload["summary"]["requests"]["state"] == "measured"
    assert payload["summary"]["requests"]["value"] == 0
    assert payload["spend"]["saved_usd"]["state"] == "measured"
    assert payload["spend"]["saved_usd"]["value"] == 0.0
    assert payload["spend"]["compression_percent"]["value"] == 50.0


def live(**counters):
    """What a running proxy answers on ``/stats`` and on ``/stats/session``."""
    proxy = server.ProxyServer(host="127.0.0.1", port=0)
    proxy.session.update(counters)
    return {"/stats": proxy.stats(), "/stats/session": proxy.session_stats()}


@pytest.mark.parametrize("path", ["/stats", "/stats/session"])
def test_the_counters_of_a_running_proxy(monkeypatch, tmp_path, capsys, path) -> None:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    answer = live(
        requests=90,
        errors=10,
        prompt_tokens=30_000,
        input_tokens=4_000,
        sent_input_tokens=3_000,
        saved_tokens=10_000,
        output_tokens=70,
        cost=1.25,
        cost_saved=0.5,
    )[path]
    answers = {"/health": {"status": "ok"}, path: answer}
    monkeypatch.setattr(dashboard, "_http_get", lambda path, *a, **k: answers.get(path))

    payload = dashboard.collect_dashboard_snapshot()
    values = {**payload["summary"], **payload["spend"]}
    expected = {
        "requests": 90,
        "errors": 10,
        "tokens_in": 30_000,
        "tokens_out": 70,
        "saved_tokens": 10_000,
        "cost_usd": 1.25,
        "saved_usd": 0.5,
        "compression_percent": 25.0,
    }
    assert {name: values[name]["value"] for name in expected} == expected
    assert {values[name]["state"] for name in expected} == {"measured"}
    # A failed request is not in "requests", so 10 of 100 failed.
    view = dashboard.collect_local_data()
    assert view["error_rate_pct"] == 10.0
    pytest.importorskip("rich")
    dashboard._render_dashboard(view)
    screen = capsys.readouterr().out
    assert "Since the proxy started" in screen and "Last Hour" not in screen
    assert "10 (10.0%)" in screen


@pytest.mark.parametrize(
    ("requests", "errors", "rate"), [(0, 0, 0.0), (0, 4, 100.0), (3, None, None), (3, "x", None)]
)
def test_the_error_rate_of_few_requests(monkeypatch, tmp_path, requests, errors, rate) -> None:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    answers = {"/stats": live(requests=requests, errors=errors)["/stats"]}
    monkeypatch.setattr(dashboard, "_http_get", lambda path, *a, **k: answers.get(path))
    view = dashboard.collect_local_data()
    assert view["error_rate_pct"] == rate
    assert view["compression_mode"] == answers["/stats"]["compilation_mode"]
    assert view["compression_pct"] == "not measured"


@pytest.mark.parametrize("bad", ["many", True, -1, 10**400, float("nan"), float("inf"), [], {}])
def test_damaged_counters_are_not_measured(monkeypatch, tmp_path, capsys, bad) -> None:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    names = ("requests", "errors", "input_tokens", "prompt_tokens", "saved_tokens")
    names += ("cost", "cost_saved")
    damaged = live()["/stats"]
    damaged["session"] = {**damaged["session"], **dict.fromkeys(names, bad)}
    # An older version had the same names one level higher.
    for answer in (damaged, damaged["session"], {**damaged, "avg_compression_ratio": bad}):
        answers = {"/health": {"status": "ok"}, "/stats": answer}
        monkeypatch.setattr(dashboard, "_http_get", lambda path, *a, **k: answers.get(path))
        payload = dashboard.collect_dashboard_snapshot()
        measures = [payload["summary"][name] for name in ("requests", "errors", "tokens_in")]
        measures += [payload["spend"][name] for name in ("cost_usd", "saved_usd", "saved_tokens")]
        measures.append(payload["spend"]["compression_percent"])
        assert [(m["value"], m["state"]) for m in measures] == [(None, "not_measured")] * 7
        json.dumps(payload, allow_nan=False)
        pytest.importorskip("rich")
        dashboard._render_dashboard(dashboard.collect_local_data())
        assert "Since the proxy started" in capsys.readouterr().out


def test_dashboard_paths_follow_tokenpak_home(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))

    assert dashboard._auth_profiles_file() == tmp_path / "auth-profiles.json"
    assert dashboard._fleet_config_file() == tmp_path / "fleet.yaml"
    assert dashboard._proxy_pid_file() == tmp_path / "proxy.pid"


def test_dashboard_capability_detection_has_cross_platform_fallback(tmp_path) -> None:
    capabilities = _detect_dashboard_capabilities(
        stdout_is_tty=False,
        os_name="nt",
        sys_platform="win32",
        proc_path=tmp_path / "missing-proc",
    )

    assert capabilities["terminal_ui"]["state"] == "not_interactive"
    assert capabilities["process_inspection"]["state"] == "unsupported"
    assert capabilities["fleet_projection"]["state"] == "not_configured"


def test_dashboard_layout_json_contracts_are_read_only(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setattr(dashboard, "_http_get", lambda *args, **kwargs: None)

    for layout in dashboard.LAYOUTS:
        payload = dashboard.collect_dashboard_snapshot(layout=layout)

        assert payload["layout"]["name"] == layout
        assert payload["layout"]["read_only"] is True
        assert payload["layout"]["mutation_controls"] == []
        assert payload["layout"]["sections"]
        assert all(
            command["executes_mutation"] is False for command in payload["layout"]["next_commands"]
        )


def test_dashboard_rejects_unknown_layout(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))

    try:
        dashboard.collect_dashboard_snapshot(layout="dispatch-tui")
    except ValueError as exc:
        assert "unknown dashboard layout" in str(exc)
    else:
        raise AssertionError("unknown layouts must fail closed")

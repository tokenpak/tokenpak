"""
tokenpak dashboard — Real-time TUI health dashboard.

Phase 3 Deliverable 5.

Shows:
  - Proxy status (running/stopped, uptime)
  - Request stats since the proxy started
  - Compression stats
  - Auth profile status
  - Recent errors

Refreshes every 5 seconds. Press 'q' or Ctrl-C to quit.

Usage:
    tokenpak dashboard              # local TUI
    tokenpak dashboard --fleet      # fleet-wide summary
    tokenpak dashboard --json       # JSON export (non-interactive)
"""

from __future__ import annotations

import json
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, cast
from urllib.error import HTTPError
from urllib.parse import urlsplit

from tokenpak import _json_output, _paths
from tokenpak._proxy_url import proxy_base_url
from tokenpak.core._usage_facts import measurement as _measurement
from tokenpak.platform.capabilities import _detect_dashboard_capabilities

from ._ssh_target import ssh_target

PROXY_PORT = 8766  # The default port.

SCHEMA_VERSION = "dashboard.v2.0"
REFRESH_INTERVAL = 5  # seconds
LAYOUTS = ("home", "dispatch", "spend", "debug", "fleet")

__all__ = [
    "LAYOUTS",
    "PROXY_PORT",
    "REFRESH_INTERVAL",
    "collect_fleet_data",
    "collect_local_data",
    "run_dashboard",
]


def _proxy_port() -> int:
    from tokenpak.core.runtime._proxy_port import selected_port

    try:
        port = urlsplit(proxy_base_url()).port
    except ValueError:
        port = None
    return port or selected_port(strict=False)


def _base(port: int | None) -> str:
    """Address of the proxy; *port* names another one on this computer."""
    return proxy_base_url() if port in (None, _proxy_port()) else f"http://127.0.0.1:{port}"


def _auth_profiles_file() -> Path:
    return _paths.under("auth-profiles.json")


def _fleet_config_file() -> Path:
    return _paths.under("fleet.yaml")


def _proxy_pid_file() -> Path:
    return _paths.under("proxy.pid")


def _dispatch_runs_db() -> Path:
    return _paths.under("dispatch", "runs.db")


def _companion_journal_db() -> Path:
    return _paths.under("companion", "journal.db")


# ---------------------------------------------------------------------------
# Data collection helpers
# ---------------------------------------------------------------------------


def _http_get(path: str, port: int | None = None, timeout: float = 3.0) -> Optional[Dict[str, Any]]:
    """Fetch JSON from proxy management endpoint. Returns None on failure."""
    try:
        url = f"{_base(port)}{path}"
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            payload = json.loads(resp.read())
            if isinstance(payload, dict):
                return payload
            return None
    except Exception:
        return None


def _http_post(
    path: str, body: Dict[str, Any], port: int | None = None, timeout: float = 3.0
) -> Optional[Dict[str, Any]]:
    """POST JSON to a proxy endpoint. Returns the JSON object, ``proxy_busy`` or None."""
    try:
        url = f"{_base(port)}{path}"
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read())
            if isinstance(payload, dict):
                return payload
            return None
    except HTTPError as exc:
        from tokenpak.status.snapshot import is_busy

        with exc:
            return {"proxy_busy": True} if is_busy(exc) else None
    except Exception:
        return None


def _collect_session_economics(port: int) -> Dict[str, Any]:
    """Fetch + validate the session-economics contract; honest absence otherwise.

    Thin adapter over the proxy-owned endpoint and the shared contract —
    no duplicate calculation, no rival ledger query. The returned value is
    either the canonical validated contract dict or an explicit
    ``{"unavailable": true, "reason": ...}``.
    """
    payload = _http_post("/v1/messages/session-economics", {}, port=port)
    if payload is None:
        return {"unavailable": True, "reason": "proxy not reachable"}
    if payload.get("proxy_busy") is True:
        return {"unavailable": True, "reason": "proxy is busy, try again later"}
    try:
        from tokenpak.core.contracts.session_economics import SessionEconomics

        return SessionEconomics.from_dict(payload).to_dict()
    except Exception as exc:
        return {"unavailable": True, "reason": f"payload failed contract validation: {exc}"}


def _session_economics_display_enabled() -> bool:
    """Default human dashboard display gate (config-off hides display only)."""
    try:
        from tokenpak.cli.commands.status import _session_economics_enabled

        return _session_economics_enabled()
    except Exception:
        return True


def _proxy_start_time() -> Optional[float]:
    """Best-effort proxy start time from the canonical pid-file mtime."""
    pid_file = _proxy_pid_file()
    if pid_file.exists():
        try:
            return pid_file.stat().st_mtime
        except Exception:
            pass
    return None


def _uptime_str(start_time: Optional[float]) -> str:
    if not start_time:
        return "unknown"
    elapsed = int(time.time() - start_time)
    h, rem = divmod(elapsed, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m {s:02d}s"


def _load_auth_profiles() -> Dict[str, Any]:
    auth_profiles_file = _auth_profiles_file()
    if not auth_profiles_file.exists():
        return {}
    try:
        data = json.loads(auth_profiles_file.read_text())
        if isinstance(data, dict):
            return data
        return {}
    except Exception:
        return {}


def _profile_status(profile: Dict[str, Any]) -> tuple[str, str]:
    """Return (icon, description) for a profile."""
    now = time.time()
    expires_at = profile.get("expires_at", 0)
    cooldown_until = profile.get("cooldownUntil", 0)

    if cooldown_until and cooldown_until > now:
        remaining = int(cooldown_until - now)
        return "⚠", f"in cooldown ({remaining}s remaining)"
    if expires_at:
        remaining = expires_at - now
        if remaining < 0:
            return "❌", "expired — run: tokenpak auth login"
        h = remaining / 3600
        return "✓", f"valid ({h:.0f}h left)"
    return "✓", "active (no expiry)"


def _source(kind: str, ref: str, *, available: bool, detail: str | None = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "kind": kind,
        "ref": ref,
        "state": "available" if available else "unavailable",
    }
    if detail:
        payload["detail"] = detail
    return payload


def _measure(
    value: Any,
    *,
    state: str,
    source: str,
    unit: str | None = None,
    detail: str | None = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"state": state, "value": value, "source": source}
    if unit:
        payload["unit"] = unit
    if detail:
        payload["detail"] = detail
    return payload


def _layout_item(
    label: str,
    *,
    state: str,
    source: str,
    value: Any = None,
    unit: str | None = None,
    detail: str | None = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"label": label, "state": state, "value": value, "source": source}
    if unit:
        payload["unit"] = unit
    if detail:
        payload["detail"] = detail
    return payload


def _measure_item(label: str, measure: Dict[str, Any]) -> Dict[str, Any]:
    return _layout_item(
        label,
        state=str(measure.get("state", "unknown")),
        value=measure.get("value"),
        source=str(measure.get("source", "unknown")),
        unit=measure.get("unit"),
        detail=measure.get("detail"),
    )


def _source_item(label: str, source: Dict[str, Any]) -> Dict[str, Any]:
    return _layout_item(
        label,
        state=str(source.get("state", "unknown")),
        value=source.get("ref"),
        source=str(source.get("kind", "source")),
        detail=source.get("detail"),
    )


def _session_economics_items(economics: Dict[str, Any]) -> list[Dict[str, Any]]:
    """Project the validated contract dict into read-only layout items.

    Presentation only — values come straight from the contract; the one-line
    text is the shared renderer's, so status and dashboard cannot diverge.
    """
    if economics.get("unavailable"):
        return [
            _layout_item(
                "Session economics",
                state="unavailable",
                source="session_economics",
                detail=str(economics.get("reason", "")),
            )
        ]
    try:
        from tokenpak.core.contracts.session_economics import SessionEconomics
        from tokenpak.core.contracts.session_economics_renderer import render_line

        line = render_line(SessionEconomics.from_dict(economics))
    except Exception:
        line = "session economics: unavailable (render failed)"
    runway = economics.get("runway", {})
    forecast = economics.get("forecast", {})
    return [
        _layout_item(
            "Trip computer",
            state="measured",
            source="session_economics",
            value=line,
        ),
        _layout_item(
            "Guard state",
            state="measured",
            source="session_economics",
            value=str(runway.get("guard_state", "unknown")),
        ),
        _layout_item(
            "Forecast",
            state="measured",
            source="session_economics",
            value=str(forecast.get("status", "unknown")),
        ),
    ]


def _layout_section(name: str, title: str, items: list[Dict[str, Any]]) -> Dict[str, Any]:
    return {"name": name, "title": title, "items": items}


def _read_only_commands(layout: str) -> list[Dict[str, Any]]:
    peers = [name for name in LAYOUTS if name != layout]
    return [
        {
            "label": f"{name.title()} JSON",
            "command": f"tokenpak dashboard --layout {name} --json",
            "executes_mutation": False,
        }
        for name in peers[:4]
    ]


#: The names of a counter in ``/stats``, in ``/stats/session`` and in older versions.
_REQUESTS = ("requests", "session_requests", "total_requests")
_ERRORS = ("errors", "total_errors")
_TOKENS_IN = ("tokens_in", "prompt_tokens", "input_tokens", "tokens_raw")
_TOKENS_OUT = ("tokens_out", "completion_tokens", "output_tokens")
_TOKENS_SAVED = ("saved_tokens", "tokens_saved")
_COST = ("cost_usd", "estimated_cost", "total_cost_usd", "cost", "total_cost")
_COST_SAVED = (
    "saved_dollars",
    "cost_saved_usd",
    "saved_usd",
    "cost_saved",
    "session_total_saved",
)


def _field_measure(
    data: Dict[str, Any] | None,
    keys: tuple[str, ...],
    *,
    source: str,
    unit: str | None = None,
    missing_state: str = "not_measured",
) -> Dict[str, Any]:
    """The first of *keys* with a value. One with a unit must be a number."""
    for key in keys:
        value = (data or {}).get(key)
        # A counter of the proxy is a finite number of 0 or more.
        if (_measurement(value) if unit else value) is not None:
            return _measure(value, state="measured", source=source, unit=unit)
    return _measure(None, state=missing_state, source=source, unit=unit)


def _proxy_counters(
    stats: Dict[str, Any] | None, session: Dict[str, Any] | None
) -> Dict[str, Any] | None:
    """The counters of the proxy since its start, in one flat object.

    ``/stats`` has them below ``session``. ``/stats/session`` is flat, with other names.
    """
    counters = (stats or {}).get("session")
    if isinstance(counters, dict):
        return {**(stats or {}), **counters}
    return stats or session


def _compression_percent(data: Dict[str, Any] | None) -> Dict[str, Any]:
    if not data:
        return _measure(None, state="not_measured", source="proxy_stats", unit="percent")
    ratio = _measurement(data.get("avg_compression_ratio", data.get("compression_ratio")))
    total, saved = (
        _field_measure(data, keys, source="proxy_stats", unit="tokens")["value"]
        for keys in (_TOKENS_IN, _TOKENS_SAVED)
    )
    if not ratio and total and saved is not None:
        # The whole prompts are counted after compression, the other names before it.
        ratio = saved / (total + saved if "prompt_tokens" in data else total)
        if ratio == 0:
            return _measure(0.0, state="measured", source="proxy_stats", unit="percent")
    if not ratio:
        return _measure(None, state="not_measured", source="proxy_stats", unit="percent")
    if ratio > 1.0:
        value = (1.0 - 1.0 / ratio) * 100
    else:
        value = ratio * 100
    return _measure(round(value, 1), state="measured", source="proxy_stats", unit="percent")


def _normalize_layout(layout: str | None) -> str:
    name = (layout or "home").strip().lower()
    if name not in LAYOUTS:
        raise ValueError(
            f"unknown dashboard layout {layout!r}; expected one of {', '.join(LAYOUTS)}"
        )
    return name


def _build_layout_payload(snapshot: Dict[str, Any], layout: str) -> Dict[str, Any]:
    summary = snapshot["summary"]
    sources = snapshot["sources"]
    spend = snapshot["spend"]
    capabilities = snapshot["capabilities"]
    dispatch = snapshot["dispatch"]
    companion = snapshot["companion"]

    if layout == "dispatch":
        title = "Dispatch Cockpit"
        sections = [
            _layout_section(
                "dispatch_state",
                "Dispatch State",
                [
                    _layout_item(
                        "Dispatch runtime",
                        state=dispatch["state"],
                        source=dispatch["source"],
                        value="read-only",
                        detail="Dispatch jobs and receipts are projected when the runtime DB exists.",
                    ),
                    _source_item("Dispatch runs DB", sources["dispatch_runs"]),
                    _layout_item(
                        "Decision Inbox",
                        state="not_measured",
                        source="dispatch_runs",
                        value=None,
                        detail="No Decision Inbox read model is exposed in the current source contract.",
                    ),
                ],
            ),
            _layout_section(
                "freshness",
                "Freshness",
                [
                    _measure_item("Recent errors", summary["recent_errors"]),
                    _measure_item("Proxy start time", summary["proxy_start_time"]),
                ],
            ),
        ]
    elif layout == "spend":
        title = "Spend Cockpit"
        sections = [
            _layout_section(
                "spend",
                "Measured Spend",
                [
                    _measure_item("Cost", spend["cost_usd"]),
                    _measure_item("Saved dollars", spend["saved_usd"]),
                    _measure_item("Saved tokens", spend["saved_tokens"]),
                    _measure_item("Compression", spend["compression_percent"]),
                    _measure_item("Compression mode", spend["compression_mode"]),
                ],
            ),
            _layout_section(
                "traffic",
                "Traffic",
                [
                    _measure_item("Requests", summary["requests"]),
                    _measure_item("Tokens in", summary["tokens_in"]),
                    _measure_item("Tokens out", summary["tokens_out"]),
                ],
            ),
        ]
    elif layout == "debug":
        title = "Debug Cockpit"
        sections = [
            _layout_section(
                "capabilities",
                "Capabilities",
                [
                    _layout_item(
                        "Terminal UI",
                        state=capabilities["terminal_ui"]["state"],
                        source=capabilities["terminal_ui"]["source"],
                        value=capabilities["terminal_ui"].get("rich"),
                        detail=capabilities["terminal_ui"].get("detail"),
                    ),
                    _layout_item(
                        "Process inspection",
                        state=capabilities["process_inspection"]["state"],
                        source=capabilities["process_inspection"]["source"],
                        detail=capabilities["process_inspection"].get("detail"),
                    ),
                    _layout_item(
                        "Service status source",
                        state=capabilities["service_control"]["state"],
                        source=capabilities["service_control"]["source"],
                        detail=capabilities["service_control"].get("detail"),
                    ),
                ],
            ),
            _layout_section(
                "sources",
                "Source Availability",
                [_source_item(label, source) for label, source in sources.items()],
            ),
        ]
    elif layout == "fleet":
        title = "Fleet Cockpit"
        fleet_capability = capabilities["fleet_projection"]
        sections = [
            _layout_section(
                "fleet",
                "Fleet Projection",
                [
                    _layout_item(
                        "Fleet config",
                        state=fleet_capability["state"],
                        source=fleet_capability["source"],
                        value="opt-in",
                        detail=fleet_capability.get("detail"),
                    ),
                    _source_item("fleet.yaml", sources["fleet_config"]),
                    _layout_item(
                        "Default behavior",
                        state="disabled",
                        source="dashboard_policy",
                        value=False,
                        detail="The local dashboard never assumes fleet mode by default.",
                    ),
                ],
            )
        ]
    else:
        title = "Home Cockpit"
        sections = [
            _layout_section(
                "status",
                "Status",
                [
                    _layout_item(
                        "Proxy",
                        state=summary["proxy"]["state"],
                        source=summary["proxy"]["source"],
                        value=summary["proxy"]["status"],
                        detail=f"port {summary['proxy']['port']}",
                    ),
                    _measure_item("Requests", summary["requests"]),
                    _measure_item("Auth profiles", summary["auth_profiles"]),
                ],
            ),
            _layout_section(
                "value",
                "Local Value",
                [
                    _measure_item("Saved dollars", spend["saved_usd"]),
                    _measure_item("Saved tokens", spend["saved_tokens"]),
                    _measure_item("Compression", spend["compression_percent"]),
                ],
            ),
            *(
                [
                    _layout_section(
                        "session_economics",
                        "Session Economics",
                        _session_economics_items(snapshot["session_economics"]),
                    )
                ]
                if _session_economics_display_enabled()
                else []
            ),
            _layout_section(
                "state_sources",
                "State Sources",
                [
                    _layout_item(
                        "Dispatch",
                        state=dispatch["state"],
                        source=dispatch["source"],
                        value="read-only",
                    ),
                    _layout_item(
                        "Companion",
                        state=companion["state"],
                        source=companion["source"],
                        value="read-only",
                    ),
                    _source_item("monitor.db", sources["monitor_db"]),
                ],
            ),
        ]

    return {
        "name": layout,
        "title": title,
        "read_only": True,
        "default": layout == "home",
        "sections": sections,
        "warnings": snapshot["warnings"],
        "next_commands": _read_only_commands(layout),
        "mutation_controls": [],
    }


def collect_dashboard_snapshot(layout: str = "home") -> Dict[str, Any]:
    """Return the stable read-only ``tokenpak dashboard --json`` contract."""
    layout = _normalize_layout(layout)
    port = _proxy_port()
    health = _http_get("/health", port=port)
    stats = _http_get("/stats", port=port)
    stats_session = _http_get("/stats/session", port=port)
    degradation = _http_get("/degradation", port=port)
    req_data = _proxy_counters(stats, stats_session)

    auth_profiles_path = _auth_profiles_file()
    fleet_config_path = _fleet_config_file()
    dispatch_runs_db = _dispatch_runs_db()
    companion_journal_db = _companion_journal_db()
    monitor_db = _paths.monitor_db(mode="read")

    sources: Dict[str, Any] = {
        "proxy_health": _source("http", "/health", available=health is not None),
        "proxy_stats": _source(
            "http",
            "/stats" if stats is not None else "/stats/session",
            available=req_data is not None,
        ),
        "proxy_degradation": _source("http", "/degradation", available=degradation is not None),
        "auth_profiles": _source(
            "file",
            "tokenpak-home/auth-profiles.json",
            available=auth_profiles_path.exists(),
        ),
        "monitor_db": _source(
            "sqlite",
            "tokenpak._paths.monitor_db(mode='read')",
            available=monitor_db is not None,
        ),
        "dispatch_runs": _source(
            "sqlite",
            "tokenpak-home/dispatch/runs.db",
            available=dispatch_runs_db.exists(),
        ),
        "companion_journal": _source(
            "sqlite",
            "tokenpak-home/companion/journal.db",
            available=companion_journal_db.exists(),
        ),
        "fleet_config": _source(
            "file",
            "tokenpak-home/fleet.yaml",
            available=fleet_config_path.exists(),
        ),
    }

    session_economics = _collect_session_economics(port)

    sources["session_economics"] = _source(
        "http",
        "/v1/messages/session-economics",
        available=not session_economics.get("unavailable", False),
    )

    warnings: list[str] = []
    if health is None:
        warnings.append("proxy health unavailable; proxy state is unknown")
    if req_data is None:
        warnings.append("proxy stats unavailable; spend and request values are not measured")
    if monitor_db is None:
        warnings.append("monitor.db unavailable; historical receipt values are not measured")

    proxy_status = health.get("status") if isinstance(health, dict) else None
    if proxy_status in {"ok", "degraded"}:
        proxy_state = "running"
    elif proxy_status:
        proxy_state = str(proxy_status)
    else:
        proxy_state = "unknown"

    recent_errors: List[str] = []
    if isinstance(degradation, dict):
        for ev in degradation.get("recent_events", [])[:3]:
            recent_errors.append(ev.get("detail", str(ev))[:80])

    profiles = _load_auth_profiles()
    capabilities = _detect_dashboard_capabilities(
        monitor_db_available=monitor_db is not None,
        dispatch_state_available=dispatch_runs_db.exists(),
        companion_state_available=companion_journal_db.exists(),
        fleet_config_exists=fleet_config_path.exists(),
    )

    proxy_start_time = _proxy_start_time()

    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "capabilities": capabilities,
        "sources": sources,
        "summary": {
            "proxy": {
                "state": proxy_state,
                "status": proxy_status or "unknown",
                "source": "proxy_health",
                "port": port,
            },
            "requests": _field_measure(req_data, _REQUESTS, source="proxy_stats", unit="count"),
            "errors": _field_measure(req_data, _ERRORS, source="proxy_stats", unit="count"),
            "avg_latency_ms": _field_measure(
                req_data, ("avg_latency_ms", "latency_avg_ms"), source="proxy_stats", unit="ms"
            ),
            "tokens_in": _field_measure(req_data, _TOKENS_IN, source="proxy_stats", unit="tokens"),
            "tokens_out": _field_measure(
                req_data,
                _TOKENS_OUT,
                source="proxy_stats",
                unit="tokens",
            ),
            "auth_profiles": _measure(
                len(profiles) if auth_profiles_path.exists() else None,
                state="measured" if auth_profiles_path.exists() else "not_configured",
                source="auth_profiles",
                unit="count",
            ),
            "recent_errors": _measure(
                recent_errors,
                state="measured" if degradation is not None else "unknown",
                source="proxy_degradation",
            ),
            "proxy_start_time": _measure(
                datetime.fromtimestamp(proxy_start_time, timezone.utc).isoformat()
                if proxy_start_time
                else None,
                state="inferred" if proxy_start_time else "unknown",
                source="tokenpak-home/proxy.pid.mtime",
            ),
        },
        "dispatch": {
            "state": "available" if dispatch_runs_db.exists() else "not_configured",
            "source": "dispatch_runs",
            "read_only": True,
        },
        "companion": {
            "state": "available" if companion_journal_db.exists() else "not_configured",
            "source": "companion_journal",
            "read_only": True,
        },
        "spend": {
            "cost_usd": _field_measure(
                req_data,
                _COST,
                source="proxy_stats",
                unit="usd",
            ),
            "saved_tokens": _field_measure(
                req_data, _TOKENS_SAVED, source="proxy_stats", unit="tokens"
            ),
            "saved_usd": _field_measure(
                req_data,
                _COST_SAVED,
                source="proxy_stats",
                unit="usd",
            ),
            "compression_percent": _compression_percent(req_data),
            "compression_mode": _field_measure(
                req_data,
                ("compression_mode", "compilation_mode"),
                source="proxy_stats",
                missing_state="unknown",
            ),
        },
        "session_economics": session_economics,
        "debug": {
            "tokenpak_home": str(_paths.home()),
            "legacy_home_active": _paths.is_legacy(),
            "proxy_pid_file": "tokenpak-home/proxy.pid",
            "fleet_default_enabled": False,
        },
        "warnings": warnings,
    }
    snapshot["layout"] = _build_layout_payload(snapshot, layout)
    return snapshot


def _legacy_value(measure: Dict[str, Any], fallback: Any = "not measured") -> Any:
    return measure.get("value") if measure.get("state") in {"measured", "inferred"} else fallback


def _legacy_view_from_snapshot(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    summary = snapshot["summary"]
    spend = snapshot["spend"]
    requests = _legacy_value(summary["requests"], None)
    errors = _legacy_value(summary["errors"], None)
    error_rate_pct: Any = None
    if isinstance(requests, (int, float)) and isinstance(errors, (int, float)):
        # The proxy counts a request that fails only as an error, not as a request too.
        tried = requests + errors
        error_rate_pct = errors / tried * 100 if tried > 0 else 0.0
    compression_pct = _legacy_value(spend["compression_percent"], None)
    return {
        "proxy_running": summary["proxy"]["state"] == "running",
        "proxy_status": summary["proxy"]["status"],
        "proxy_port": summary["proxy"]["port"],
        "start_time": None,
        "requests": requests,
        "errors": errors,
        "error_rate_pct": error_rate_pct,
        "avg_latency_ms": _legacy_value(summary["avg_latency_ms"], None),
        "tokens_in": _legacy_value(summary["tokens_in"], None),
        "tokens_out": _legacy_value(summary["tokens_out"], None),
        "saved_tokens": _legacy_value(spend["saved_tokens"], None),
        "saved_dollars": _legacy_value(spend["saved_usd"], None),
        "compression_pct": f"{compression_pct:.0f}%"
        if isinstance(compression_pct, (int, float))
        else "not measured",
        "compression_mode": _legacy_value(spend["compression_mode"], "unknown"),
        "auth_profiles": _load_auth_profiles(),
        "recent_errors": _legacy_value(summary["recent_errors"], []),
        "timestamp": snapshot["generated_at"],
    }


def collect_local_data() -> Dict[str, Any]:
    """Gather all data for the local dashboard view."""
    return _legacy_view_from_snapshot(collect_dashboard_snapshot())


def collect_fleet_data() -> List[Dict[str, Any]]:
    """Gather data from configured hosts via SSH."""
    import concurrent.futures
    import subprocess

    fleet_config_file = _fleet_config_file()
    if not fleet_config_file.exists():
        return [collect_local_data()]

    try:
        import yaml

        with open(fleet_config_file) as f:
            fleet_cfg = yaml.safe_load(f)
    except Exception:
        return [collect_local_data()]

    agents = fleet_cfg.get("agents", [])
    if not agents:
        return [collect_local_data()]

    def _fetch_remote(agent: dict[str, str]) -> Dict[str, Any]:
        name = agent.get("name", "?")
        try:
            target = ssh_target(agent.get("host"), agent.get("user"))
            result = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "ConnectTimeout=5",
                    "-o",
                    "BatchMode=yes",
                    "--",
                    target,
                    "tokenpak dashboard --json",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode == 0:
                data = json.loads(result.stdout)
                if not isinstance(data, dict):
                    raise ValueError("remote dashboard returned a non-object payload")
                if data.get("schema_version") == SCHEMA_VERSION:
                    data = _legacy_view_from_snapshot(data)
                data["agent_name"] = name
                return cast(Dict[str, Any], data)
        except Exception:
            pass
        return {
            "agent_name": name,
            "proxy_running": False,
            "proxy_status": "unreachable",
            "proxy_port": _proxy_port(),
            "requests": None,
            "errors": None,
            "error_rate_pct": None,
            "avg_latency_ms": None,
            "tokens_in": None,
            "tokens_out": None,
            "saved_dollars": None,
            "compression_pct": "not measured",
            "auth_profiles": {},
            "recent_errors": ["SSH unreachable"],
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(agents)) as ex:
        return list(ex.map(_fetch_remote, agents))


# ---------------------------------------------------------------------------
# Rendering (rich-based)
# ---------------------------------------------------------------------------


def _fmt_count(value: Any) -> str:
    return f"{int(value):,}" if isinstance(value, (int, float)) else "not measured"


def _fmt_ms(value: Any) -> str:
    return f"{float(value):.0f}ms" if isinstance(value, (int, float)) else "not measured"


def _fmt_cost(value: Any) -> str:
    return f"${float(value):.2f}" if isinstance(value, (int, float)) else "not measured"


def _fmt_error_rate(value: Any) -> str:
    return f"{float(value):.1f}%" if isinstance(value, (int, float)) else "not measured"


def _render_dashboard(data: Dict[str, Any]) -> None:
    """Print a single dashboard frame using rich."""
    try:
        from rich import box
        from rich.columns import Columns  # noqa: F401  # availability check
        from rich.console import Console
        from rich.panel import Panel  # noqa: F401  # availability check
        from rich.table import Table
        from rich.text import Text  # noqa: F401  # availability check
    except ImportError:
        _render_plain(data)
        return

    console = Console()
    now_str = datetime.now().strftime("%H:%M:%S")

    # Header
    console.print(f"[bold cyan]TokenPak Dashboard[/bold cyan]  [dim]{now_str}[/dim]")
    console.print("─" * 50)

    # Proxy status line
    proxy_icon = "[green]✓ running[/green]" if data["proxy_running"] else "[red]✗ stopped[/red]"
    uptime = _uptime_str(data.get("start_time"))
    console.print(
        f"Proxy: {proxy_icon} on :{data['proxy_port']} "
        f"[dim](uptime: {uptime})[/dim]  "
        f"Compression: [yellow]{data.get('compression_mode', 'hybrid')}[/yellow] | "
        f"[green]{data.get('compression_pct', 'n/a')}[/green] avg savings"
    )
    console.print()

    # Stats table
    stats_table = Table(box=box.ROUNDED, expand=True, title="Since the proxy started")
    stats_table.add_column("Metric", style="bold")
    stats_table.add_column("Value", justify="right")

    err_rate = data.get("error_rate_pct", 0)
    if isinstance(err_rate, (int, float)):
        err_color = "red" if err_rate > 5 else "yellow" if err_rate > 1 else "green"
    else:
        err_color = "yellow"
    stats_table.add_row("Requests", _fmt_count(data.get("requests")))
    stats_table.add_row(
        "Errors",
        f"[{err_color}]{_fmt_count(data.get('errors'))} "
        f"({_fmt_error_rate(err_rate)})[/{err_color}]",
    )
    stats_table.add_row("Avg Latency", _fmt_ms(data.get("avg_latency_ms")))
    stats_table.add_row("Tokens in", _fmt_count(data.get("tokens_in")))
    stats_table.add_row("Tokens out", _fmt_count(data.get("tokens_out")))
    stats_table.add_row("Saved tokens", f"[green]{_fmt_count(data.get('saved_tokens'))}[/green]")
    stats_table.add_row("Saved $", f"[green]{_fmt_cost(data.get('saved_dollars'))}[/green]")
    console.print(stats_table)
    console.print()

    # Auth profiles
    profiles = data.get("auth_profiles", {})
    if profiles:
        auth_table = Table(box=box.ROUNDED, expand=True, title="Auth Profiles")
        auth_table.add_column("Profile")
        auth_table.add_column("Status", justify="right")
        for name, profile in profiles.items():
            icon, desc = _profile_status(profile)
            color = "green" if icon == "✓" else "yellow" if icon == "⚠" else "red"
            auth_table.add_row(name, f"[{color}]{icon} {desc}[/{color}]")
        console.print(auth_table)
        console.print()

    # Recent errors
    recent_errors = data.get("recent_errors", [])
    if recent_errors:
        console.print("[yellow]Recent errors:[/yellow]")
        for err in recent_errors:
            console.print(f"  [red]•[/red] {err}")
        console.print()


def _render_fleet_dashboard(fleet_data: List[Dict[str, Any]]) -> None:
    """Print fleet-wide summary."""
    try:
        from rich import box
        from rich.console import Console
        from rich.table import Table
    except ImportError:
        for d in fleet_data:
            _render_plain(d)
        return

    console = Console()
    now_str = datetime.now().strftime("%H:%M:%S")
    console.print(f"[bold cyan]TokenPak Fleet Dashboard[/bold cyan]  [dim]{now_str}[/dim]")
    console.print("─" * 60)

    t = Table(box=box.ROUNDED, expand=True)
    t.add_column("Agent")
    t.add_column("Status")
    t.add_column("Requests", justify="right")
    t.add_column("Errors", justify="right")
    t.add_column("Latency", justify="right")
    t.add_column("Saved $", justify="right")

    for d in fleet_data:
        name = d.get("agent_name", "?")
        running = d.get("proxy_running", False)
        status_str = "[green]✓ running[/green]" if running else "[red]✗ down[/red]"
        err_rate = d.get("error_rate_pct")
        if isinstance(err_rate, (int, float)):
            err_color = "red" if err_rate > 5 else "yellow" if err_rate > 1 else "green"
        else:
            err_color = "yellow"
        t.add_row(
            name,
            status_str,
            _fmt_count(d.get("requests")),
            f"[{err_color}]{_fmt_count(d.get('errors'))}[/{err_color}]",
            _fmt_ms(d.get("avg_latency_ms")),
            f"[green]{_fmt_cost(d.get('saved_dollars'))}[/green]",
        )

    console.print(t)


def _display_value(item: Dict[str, Any]) -> str:
    value = item.get("value")
    if value is None:
        return str(item.get("state", "unknown"))
    unit = item.get("unit")
    return f"{value} {unit}" if unit else str(value)


def _render_layout_snapshot(snapshot: Dict[str, Any]) -> None:
    """Print one read-only cockpit layout frame."""
    layout = snapshot["layout"]
    try:
        from rich import box
        from rich.console import Console
        from rich.table import Table
    except ImportError:
        _render_layout_plain(snapshot)
        return

    console = Console()
    console.print(f"[bold cyan]TokenPak {layout['title']}[/bold cyan]")
    console.print("[dim]read-only dashboard layout[/dim]")
    console.print()

    for section in layout["sections"]:
        table = Table(box=box.ROUNDED, expand=True, title=section["title"])
        table.add_column("Signal", style="bold")
        table.add_column("State")
        table.add_column("Value")
        table.add_column("Source", style="dim")
        for item in section["items"]:
            table.add_row(
                str(item["label"]),
                str(item["state"]),
                _display_value(item),
                str(item["source"]),
            )
        console.print(table)
        console.print()

    if layout["warnings"]:
        console.print("[yellow]Warnings[/yellow]")
        for warning in layout["warnings"]:
            console.print(f"  - {warning}")


def _render_layout_plain(snapshot: Dict[str, Any]) -> None:
    layout = snapshot["layout"]
    print(f"\nTokenPak {layout['title']}")
    print("read-only dashboard layout")
    print("-" * 50)
    for section in layout["sections"]:
        print(f"\n{section['title']}")
        for item in section["items"]:
            print(
                f"  {item['label']}: {_display_value(item)} "
                f"({item['state']}; source={item['source']})"
            )
    if layout["warnings"]:
        print("\nWarnings")
        for warning in layout["warnings"]:
            print(f"  - {warning}")


def _render_plain(data: Dict[str, Any]) -> None:
    """Fallback plain-text render (no rich)."""
    now_str = datetime.now().strftime("%H:%M:%S")
    print(f"\nTokenPak Dashboard  [{now_str}]")
    print("─" * 50)
    proxy_status = "running" if data.get("proxy_running") else "stopped"
    print(f"Proxy: {proxy_status} on :{data.get('proxy_port', _proxy_port())}")
    print(f"Requests: {_fmt_count(data.get('requests'))}  Errors: {_fmt_count(data.get('errors'))}")
    print(
        f"Tokens in: {_fmt_count(data.get('tokens_in'))}  "
        f"Tokens out: {_fmt_count(data.get('tokens_out'))}"
    )
    print(f"Saved: {_fmt_cost(data.get('saved_dollars'))}")


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def run_dashboard(fleet: bool = False, json_export: bool = False, layout: str = "home") -> None:
    """Run the dashboard (interactive TUI or one-shot JSON)."""
    layout = _normalize_layout(layout)
    if json_export:
        data = collect_dashboard_snapshot(layout=layout)
        print(_json_output.dumps(data, indent=2, sort_keys=True))
        return

    if fleet:
        # Fleet mode — non-interactive summary, refreshes in loop
        try:
            while True:
                _clear_screen()
                fleet_data = collect_fleet_data()
                _render_fleet_dashboard(fleet_data)
                print(f"\n[Refreshing every {REFRESH_INTERVAL}s — Ctrl-C to quit]")
                time.sleep(REFRESH_INTERVAL)
        except KeyboardInterrupt:
            print("\nDashboard closed.")
        return

    if layout != "home":
        try:
            while True:
                _clear_screen()
                data = collect_dashboard_snapshot(layout=layout)
                _render_layout_snapshot(data)
                print(f"[Refreshing every {REFRESH_INTERVAL}s — press Ctrl-C to quit]")
                time.sleep(REFRESH_INTERVAL)
        except KeyboardInterrupt:
            print("\nDashboard closed.")
        return

    # Local TUI mode
    try:
        while True:
            _clear_screen()
            data = collect_local_data()
            _render_dashboard(data)
            print(f"[Refreshing every {REFRESH_INTERVAL}s — press Ctrl-C to quit]")
            time.sleep(REFRESH_INTERVAL)
    except KeyboardInterrupt:
        print("\nDashboard closed.")


def _clear_screen() -> None:
    """Clear terminal screen."""
    print("\033[2J\033[H", end="", flush=True)


# ---------------------------------------------------------------------------
# Click command
# ---------------------------------------------------------------------------

try:
    import click

    @click.command("dashboard")
    @click.option(
        "--fleet", is_flag=True, help="Show fleet-wide summary from all registered agents"
    )
    @click.option(
        "--json",
        "json_export",
        is_flag=True,
        help="Export dashboard data as JSON (non-interactive)",
    )
    @click.option(
        "--layout",
        type=click.Choice(LAYOUTS),
        default="home",
        show_default=True,
        help="Select the read-only dashboard layout",
    )
    def dashboard_cmd(fleet: bool, json_export: bool, layout: str) -> None:
        """Real-time TokenPak health dashboard.

        Shows proxy status, request stats, compression savings, and auth profiles.
        Refreshes every 5 seconds. Press Ctrl-C to quit.

        Examples:

        \\b
          tokenpak dashboard            # local TUI
          tokenpak dashboard --layout spend --json
          tokenpak dashboard --fleet    # fleet-wide summary
          tokenpak dashboard --json     # one-shot JSON export
        """
        run_dashboard(fleet=fleet, json_export=json_export, layout=layout)

except ImportError:

    def dashboard_cmd(*args, **kwargs):  # type: ignore[misc, no-untyped-def]  # fallback stub redefines the click command with an untyped signature when click is not installed
        print("click not installed; dashboard command unavailable")

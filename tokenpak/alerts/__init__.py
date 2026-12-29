# SPDX-License-Identifier: Apache-2.0
"""TokenPak Alert Rules and Health Monitoring

Alert system for TokenPak proxy health with rule evaluation,
cooldown management, and persistent state tracking.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional, cast

from tokenpak._proxy_url import proxy_base_url
from tokenpak.core._usage_facts import measurement

if TYPE_CHECKING:
    from tokenpak.alerts.channels import _Delivery

AlertPayload = dict[str, object]


class _ProxyHealthAnswer(dict[str, object]):
    """A JSON object answer, including an empty object rather than a failed read."""


@dataclass
class AlertRule:
    """Single alert rule definition."""

    name: str
    condition: str  # Simple threshold condition (e.g., "cache_hit_rate < 0.80")
    message: str  # Message template (can use {value} placeholder)
    cooldown_minutes: int = 30


@dataclass
class AlertRuleState:
    """Tracks state for a single alert rule (cooldown enforcement)."""

    name: str
    last_fired: Optional[float] = None
    last_value: Optional[float] = None
    fired_count: int = 0

    def should_fire(self, cooldown_minutes: int) -> bool:
        """Check if enough time has passed since last fire."""
        if self.last_fired is None:
            return True
        elapsed_minutes = (time.time() - self.last_fired) / 60
        return elapsed_minutes >= cooldown_minutes

    def update_fired(self, value: float = 0.0) -> None:
        """Record that this alert fired."""
        self.last_fired = time.time()
        self.last_value = value
        self.fired_count += 1

    def to_dict(self) -> AlertPayload:
        """Serialize alert to a plain dictionary."""
        return cast(AlertPayload, asdict(self))


def _get_config_path() -> Path:
    """Return path to config file (canonical home-directory layout)."""
    from tokenpak.core.config_loader import config_read_path

    return config_read_path()


def _get_state_path() -> Path:
    """Return path to alert state file (canonical home-directory layout)."""
    from tokenpak import _paths

    return _paths.under("alert_state.json")


def _get_default_rules() -> list[AlertRule]:
    """Get default alert rules."""
    return [
        AlertRule(
            name="cache_drop",
            condition="cache_hit_rate < 0.80",
            message="⚠️ Cache hit rate dropped to {value:.0f}%",
            cooldown_minutes=30,
        ),
        AlertRule(
            name="error_spike",
            condition="error_rate > 0.05",
            message="🔴 Error rate at {value:.1f}% — check proxy health",
            cooldown_minutes=15,
        ),
        AlertRule(
            name="provider_down",
            condition="provider_unavailable",
            message="🔴 A provider failed again and again — the proxy now refuses requests to it",
            cooldown_minutes=15,
        ),
        AlertRule(
            name="proxy_down",
            condition="proxy_unreachable",
            message="❌ TokenPak proxy is down!",
            cooldown_minutes=5,
        ),
    ]


def load_config() -> AlertPayload:
    """Load alert configuration from ~/.tokenpak/config.yaml.

    Returns config with 'alerts' key containing rules and settings.
    Creates default config if file doesn't exist.
    """
    from tokenpak.core.config_loader import read_file

    config_path = _get_config_path()

    # Load existing config if available
    if config_path.exists():
        try:
            alerts = read_file(config_path).get("alerts")
            if isinstance(alerts, dict):
                return cast(AlertPayload, alerts)
        except Exception:
            pass

    # Return defaults if no config found
    return {"enabled": True, "rules": [asdict(r) for r in _get_default_rules()]}


def load_state() -> dict[str, AlertRuleState]:
    """Load alert state from ~/.tokenpak/alert_state.json.

    Returns dict mapping rule name -> AlertRuleState.
    """
    state_path = _get_state_path()

    if not state_path.exists():
        return {}

    try:
        with open(state_path, "r") as f:
            loaded: object = json.load(f)
        if not isinstance(loaded, dict):
            return {}
        data = cast(dict[str, dict[str, object]], loaded)
        return {
            name: AlertRuleState(
                name=name,
                last_fired=cast(Optional[float], entry.get("last_fired")),
                last_value=cast(Optional[float], entry.get("last_value")),
                fired_count=cast(int, entry.get("fired_count", 0)),
            )
            for name, entry in data.items()
        }
    except Exception:
        return {}


def save_state(state: dict[str, AlertRuleState]) -> None:
    """Persist alert state to ~/.tokenpak/alert_state.json."""
    state_path = _get_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)

    data = {name: rule_state.to_dict() for name, rule_state in state.items()}
    with open(state_path, "w") as f:
        json.dump(data, f, indent=2)


def _get_proxy_stats() -> AlertPayload:
    """Fetch live stats from proxy."""
    import urllib.request as _urlreq

    try:
        resp = _urlreq.urlopen(f"{proxy_base_url()}/stats", timeout=2)
        loaded: object = json.loads(resp.read())
        return cast(AlertPayload, loaded) if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _get_proxy_health() -> AlertPayload:
    """Fetch a health object from proxy, or return a plain empty dict on failure."""
    import urllib.request as _urlreq

    try:
        resp = _urlreq.urlopen(f"{proxy_base_url()}/health", timeout=2)
        loaded: object = json.loads(resp.read())
        return _ProxyHealthAnswer(loaded) if isinstance(loaded, dict) else {}
    except Exception:
        return {}


#: A rate of fewer requests than this says nothing, such as after a start of the proxy.
_MIN_REQUESTS = 20


def _counter(stats: AlertPayload, name: str) -> float:
    """A counter of the proxy, or 0 if it is missing or not a number."""
    return measurement(stats.get(name)) or 0.0


def _tried_and_failed(stats: AlertPayload) -> tuple[float, float]:
    """The requests since the start of the proxy, and how many of them failed.

    ``/stats`` has the counters below ``session``. There a request counts in
    ``requests`` when the provider answered, also with a refusal such as 429, and in
    ``errors`` when there was no answer to pass on. No request is in both.
    An older, flat payload has the failed requests in ``requests`` too.
    """
    session = stats.get("session")
    if isinstance(session, dict):
        errors = _counter(session, "errors")
        return _counter(session, "requests") + errors, errors
    errors = _counter(stats, "errors")
    return max(_counter(stats, "requests"), errors), errors


def evaluate_rule(
    rule: AlertRule,
    stats: AlertPayload,
    health: AlertPayload,
) -> tuple[bool, Optional[float]]:
    """Evaluate a single alert rule against current stats.

    Args:
        rule: AlertRule to evaluate
        stats: Stats dict from proxy /stats endpoint
        health: Health dict from proxy /health endpoint

    Returns:
        (fired: bool, value: Optional[float])
    """
    cond = rule.condition

    # Parse simple conditions
    if "cache_hit_rate" in cond:
        cache_stats = _get_proxy_cache_stats() or {}
        hits = _counter(cache_stats, "cache_hits")
        total = hits + _counter(cache_stats, "cache_misses")
        value = (hits / total * 100) if total > 0 else 0.0
        if total < _MIN_REQUESTS:
            return (False, value)

        if "< " in cond:
            threshold = float(cond.split("< ")[1]) * 100  # Convert to percent
            return (value < threshold, value)
        elif "<=" in cond:
            threshold = float(cond.split("<= ")[1]) * 100
            return (value <= threshold, value)

    elif "error_rate" in cond:
        tried, errors = _tried_and_failed(stats)
        value = (errors / tried * 100) if tried > 0 else 0.0
        if tried < _MIN_REQUESTS:
            return (False, value)

        if "> " in cond:
            threshold = float(cond.split("> ")[1]) * 100  # Convert to percent
            return (value > threshold, value)
        elif ">=" in cond:
            threshold = float(cond.split(">= ")[1]) * 100
            return (value >= threshold, value)

    elif cond == "provider_unavailable":
        # Requests that an open circuit breaker refuses are in no counter. A breaker
        # without requests stays open, but its time until the next try ends.
        breakers = health.get("circuit_breakers")
        if not isinstance(breakers, dict) or breakers.get("enabled") is False:
            return (False, None)
        providers = breakers.get("providers")
        found = providers.values() if isinstance(providers, dict) else ()
        waits = [
            p for p in found if isinstance(p, dict) and _counter(p, "time_until_probe_seconds")
        ]
        return (bool(waits), None)

    elif cond == "proxy_unreachable":
        # Plain empty dicts retain the failed-read sentinel used by callers.
        return (not health and not isinstance(health, _ProxyHealthAnswer), None)

    elif "health" in cond:
        health_status = health.get("status", "unknown")
        if "!=" in cond:
            expected = cond.split("!= ")[1].strip("'\"")
            return (health_status != expected, None)
        else:
            return (health_status == "ok", None)

    return (False, None)


def _get_proxy_cache_stats() -> AlertPayload:
    """Fetch cache stats from proxy."""
    import urllib.request as _urlreq

    try:
        resp = _urlreq.urlopen(f"{proxy_base_url()}/cache-stats", timeout=2)
        loaded: object = json.loads(resp.read())
        return cast(AlertPayload, loaded) if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def check_alerts(
    _deliveries: Optional[list[_Delivery]] = None,
) -> list[tuple[AlertRule, Optional[float]]]:
    """Evaluate all alert rules and return list of fired alerts.

    The alerts go out in the background. A program that ends after this call gets them in
    the list *_deliveries*, to wait for them.

    Returns:
        List of (AlertRule, value) tuples for alerts that fired
    """
    config = load_config()
    if not config.get("enabled", True):
        return []

    rules_config = cast(list[dict[str, object]], config.get("rules", []))
    if not rules_config:
        rules_config = [asdict(r) for r in _get_default_rules()]

    # Load current state
    state = load_state()

    # Fetch live data
    stats = _get_proxy_stats()
    health = _get_proxy_health()

    # Evaluate rules
    fired: list[tuple[AlertRule, Optional[float]]] = []
    for rule_dict in rules_config:
        rule = AlertRule(
            name=cast(str, rule_dict["name"]),
            condition=cast(str, rule_dict["condition"]),
            message=cast(str, rule_dict["message"]),
            cooldown_minutes=cast(int, rule_dict.get("cooldown_minutes", 30)),
        )

        # Check if rule should fire
        should_check = True
        rule_state = state.get(rule.name)
        if rule_state:
            should_check = rule_state.should_fire(rule.cooldown_minutes)

        # Evaluate
        if should_check:
            triggered, value = evaluate_rule(rule, stats, health)
            if triggered:
                # Update state
                if not rule_state:
                    rule_state = AlertRuleState(name=rule.name)
                    state[rule.name] = rule_state
                rule_state.update_fired(value or 0.0)
                fired.append((rule, value))

    # Save updated state
    save_state(state)

    # Dispatch fired alerts to configured delivery channels (fire-and-forget)
    if fired:
        from .channels import dispatch

        for rule, value in fired:
            try:
                msg = rule.message
                if value is not None and "{value" in msg:
                    msg = msg.format(value=value)
                started = dispatch(
                    event=rule.name,
                    severity="warning",
                    message=msg,
                    rule=rule.name,
                    value=value,
                )
                if _deliveries is not None:
                    _deliveries.extend(started)
            except Exception:
                pass  # Never let channel errors affect alert evaluation or another rule

    return fired


__all__ = ["channels"]

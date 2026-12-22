# SPDX-License-Identifier: Apache-2.0
"""The status footer of ``tokenpak claude`` and ``tokenpak gemini``.

Claude Code uses it on Windows, and on Linux and macOS when the user chose the fields of
the footer (``footer.json``, ``TOKENPAK_FOOTER_ITEMS`` or ``TOKENPAK_FOOTER_PRESET``).

This module turns the JSON that a client gives to its status line into the facts of
:class:`tokenpak.status._footer_engine.FooterInput`. The engine there says what each
widget shows, ``tokenpak.status._footer_config`` which widgets are on, and
``tokenpak.status._footer_state`` keeps the local files. Without a ``footer.json`` the
footer has these segments:

- **Context usage**: ``context 87%``.
- **Cache hit % + expiry**: ``Cache 99.5% | Hot 4m57s (til 8:36p)`` on Claude
  Code (where ``refreshInterval`` ticks the countdown live while idle through
  ``Hot`` -> ``Warm`` -> ``Expired (cold start)``), and
  ``Cache 99.5% | exp ~8:36p`` on Antigravity ``agy`` (event-driven redraws,
  where a wall-clock expiry stays truthful while idle instead of freezing on
  ``Hot``). When cache hit % is unavailable yet, prefixes ``Cache`` directly
  onto the expiry segment (``Cache Hot ...`` / ``Cache exp ~...``).
- **Session spend + turn delta**: ``session $0.4213 (+$0.05)``.
- **Daily budget / guard**: ``today $1.42/$5.00`` (populated from hook budget
  snapshots, zero SQLite on redraw) or ``cap $5.00/d``, plus ``guard <state>``
  only when non-allow.
- **Actionable alerts (quiet when healthy)**: cold-start reroute advisory
  (when proxy snapshot reports one), Claude 5h rate-limit pressure (>= 70%),
  and ``proxy off`` when routing is degraded.

A redraw uses no network, no database and no other program.
"""

from __future__ import annotations

import datetime
import os
import re
import time
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from tokenpak import _paths
from tokenpak.status import _footer_engine, _footer_state
from tokenpak.status._footer_config import DEFAULT_PRESET, PRESETS, resolve_layout
from tokenpak.status._footer_engine import (
    API,
    DEFAULT_CACHE_TTL_SECONDS,
    SUBSCRIPTION,
    UNKNOWN,
    CacheRule,
    FooterInput,
    FooterLayout,
    LimitWindow,
    PromptCache,
    _amount,
    _finite_number,
)
from tokenpak.status.binding import valid_session

__all__: list[str] = []

# Hooks and tests use these from here.
parse_ttl_seconds = _footer_engine.parse_ttl_seconds
cache_tier = _footer_engine.cache_tier
format_countdown = _footer_engine.format_countdown
format_expiry_clock = _footer_engine.format_expiry_clock
format_cache_segment = _footer_engine.format_cache_segment
record_budget_snapshot = _footer_state.record_budget_snapshot
touch_cache_clock = _footer_state.touch_cache_clock

CACHE_TTL_ENV_VAR = "TOKENPAK_CACHE_TTL"
BUDGET_ENV_VAR = "TOKENPAK_COMPANION_BUDGET"
PROXY_OFFLINE_ENV_VAR = "TOKENPAK_PROXY_OFFLINE"
ROUTING_ENV_VAR = "TOKENPAK_FORECAST_ROUTING"
#: ``subscription`` or ``api``, when the launcher knows how the client pays.
CONNECTION_ENV_VAR = "TOKENPAK_CONNECTION"

_ON = ("1", "true", "yes", "on")
#: Claude Code on a cloud of another company pays with that account.
_CLOUDS = (
    ("CLAUDE_CODE_USE_BEDROCK", "Bedrock"),
    ("CLAUDE_CODE_USE_VERTEX", "Vertex"),
    ("CLAUDE_CODE_USE_FOUNDRY", "Foundry"),
)
_LIFETIMES = {"5m": 300.0, "1h": 3600.0}
_CLAUDE_MIN_PREFIX = 512
_GEMINI_MIN_PREFIX = 4096
_GEMINI_MIN_TURN_ADDITION = 2050
_GEMINI_DATED_TTL_CACHE: dict[str, tuple[float | None, float | None]] = {}


def _extract_payload_model(payload: Mapping[str, Any]) -> str:
    """Extract a model identifier string from a status-line payload, or ``""``."""
    raw = payload.get("model")
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, Mapping):
        for key in ("id", "name", "display_name"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


_DATED_SUFFIX_RE = re.compile(r"-\d{8}$")


def _gemini_dated_cache_window(model: str) -> tuple[float | None, float | None]:
    """Read *model*'s dated cache window effective epoch and TTL from ``seed_catalog.json``.

    Data-driven: resolves the exact catalog model (or dated ``-YYYYMMDD`` snapshot
    of that model) instead of letting arbitrary prefix matches inherit Gemini 4's
    dated cutoff. Returns ``(None, None)`` for unknown or older Gemini models.
    """
    key = (model or "").strip().lower()
    if not key:
        return None, None
    if key in _GEMINI_DATED_TTL_CACHE:
        return _GEMINI_DATED_TTL_CACHE[key]
    try:
        from tokenpak.models import get_registry
        from tokenpak.models._pricing import parse_pricing_timestamp

        info = get_registry().resolve(key)
        canonical = (info.model_id or "").strip().lower()
        base_key = key
        m = _DATED_SUFFIX_RE.search(key)
        if m:
            try:
                datetime.datetime.strptime(m.group(0)[1:], "%Y%m%d")
                base_key = key[: m.start()]
            except ValueError:
                base_key = key
        known_names = {canonical, *(a.strip().lower() for a in info.aliases)}
        if info.source == "seed" and (key in known_names or base_key in known_names):
            for band in info.rate_bands:
                if band.effective_from and band.cache_ttl_seconds:
                    eff_epoch = parse_pricing_timestamp(band.effective_from).timestamp()
                    result = (eff_epoch, float(band.cache_ttl_seconds))
                    _GEMINI_DATED_TTL_CACHE[key] = result
                    return result
    except Exception:
        pass
    _GEMINI_DATED_TTL_CACHE[key] = (None, None)
    return None, None


def _gemini_cli_connection(
    payload: Mapping[str, Any], environ: Mapping[str, str]
) -> tuple[str, str]:
    """Detect Gemini CLI auth mode from env-var presence and payload auth_type only.

    Never reads, strips, stores, or logs ``GEMINI_API_KEY``'s value.
    """
    auth_type = _text(payload.get("auth_type")).strip().lower()
    if (environ.get("GOOGLE_GENAI_USE_VERTEXAI") or "").strip().lower() in _ON or (
        auth_type == "vertex-ai"
    ):
        return API, "Vertex"
    if chosen := chosen_connection(environ):
        return chosen, ""
    if auth_type == "oauth-personal":
        return SUBSCRIPTION, ""
    if auth_type == "gemini-api-key" or any(k == "GEMINI_API_KEY" for k in environ):
        return API, ""
    return UNKNOWN, ""


def _gemini_cli_rule(
    payload: Mapping[str, Any],
    connection: str,
    detail: str,
    now: float,
) -> tuple[CacheRule, bool]:
    """Return ``(CacheRule, forced_cold)`` for Gemini CLI (data-driven effective date)."""
    if connection != API or detail == "Vertex":
        return CacheRule(label="unknown", min_prefix_tokens=_GEMINI_MIN_PREFIX), False
    if payload.get("thinking_level_changed") is True or payload.get("tools_changed") is True:
        return CacheRule(window_seconds=300.0, min_prefix_tokens=_GEMINI_MIN_PREFIX), True
    added = _finite_number(payload.get("turn_added_tokens"))
    if added is not None and added < _GEMINI_MIN_TURN_ADDITION:
        return CacheRule(label="no cache", min_prefix_tokens=_GEMINI_MIN_PREFIX), False
    eff_epoch, ttl_s = _gemini_dated_cache_window(_extract_payload_model(payload))
    if eff_epoch is not None and ttl_s is not None and now >= eff_epoch:
        return (
            CacheRule(
                window_seconds=ttl_s,
                is_minimum=True,
                refresh_on_hit=True,
                approximate=True,
                refresh_implied=True,
                min_prefix_tokens=_GEMINI_MIN_PREFIX,
            ),
            False,
        )
    return CacheRule(label="best effort", min_prefix_tokens=_GEMINI_MIN_PREFIX), False


def _table(source: object, key: str) -> Mapping[str, Any]:
    value = source.get(key) if isinstance(source, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _columns(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _short_path(path: str) -> str:
    """The path with ``~`` for the home folder of the user."""
    home = os.path.expanduser("~").rstrip("/\\")
    inside = os.path.normcase(path + os.sep).startswith(os.path.normcase(home + os.sep))
    return "~" + path[len(home) :] if home and inside else path


def _claude_limits(payload: Mapping[str, Any]) -> list[LimitWindow]:
    found = []
    limits = _table(payload, "rate_limits")
    period = _text(_table(limits, "spend_limit").get("period"))
    for name, kind, label in (
        ("five_hour", "5h", "5h"),
        ("seven_day", "7d", "7d"),
        ("spend_limit", "other", f"{period} spend" if period else "spend limit"),
    ):
        window = _table(limits, name)
        used = _amount(window.get("used_percentage"))
        if used is not None:
            found.append(LimitWindow(kind, label, used, _finite_number(window.get("resets_at"))))
    return found


def chosen_connection(environ: Mapping[str, str]) -> str:
    """What the launcher found out, or an empty text."""
    word = (environ.get(CONNECTION_ENV_VAR) or "").strip().lower()
    return word if word in (SUBSCRIPTION, API) else ""


def _claude_connection(payload: Mapping[str, Any], environ: Mapping[str, str]) -> tuple[str, str]:
    """A plan or an API key. Only names of variables and fields are read, never a key.

    Claude Code gives ``rate_limits`` only to subscribers and behind a gateway with
    spend limits, and only after the first answer.
    """
    for variable, cloud in _CLOUDS:
        if (environ.get(variable) or "").strip().lower() in _ON:
            return API, cloud
    if chosen := chosen_connection(environ):
        return chosen, ""
    limits = _table(payload, "rate_limits")
    plan = [_table(limits, name) for name in ("five_hour", "seven_day") if name in limits]
    if not plan:
        # An API key, a gateway (it gives only ``spend_limit``), or before the first answer.
        return UNKNOWN, ""
    # Above the limit of the plan, Claude Code uses usage credits, and those are billed.
    full = any((_amount(window.get("used_percentage")) or 0.0) >= 100.0 for window in plan)
    return SUBSCRIPTION, "credits" if full else ""


def _prompt_cache(payload: Mapping[str, Any]) -> PromptCache | None:
    """Claude Code's own data about the cache of its main conversation (2.1.251 and later)."""
    known = _table(payload, "prompt_cache")
    if not known:
        return None

    def flag(name: str) -> bool | None:
        value = known.get(name)
        return value if isinstance(value, bool) else None

    expires = _amount(known.get("expires_at"))
    return PromptCache(
        ttl_seconds=_LIFETIMES.get(_text(known.get("ttl"))),
        expires_at=expires or None,
        warm=flag("warm"),
        caching_observed=flag("caching_observed"),
    )


def _claude_rule(environ: Mapping[str, str], connection: str, detail: str) -> CacheRule:
    """The lifetime that Claude Code asks for, from its settings.

    The order is that of Claude Code. Its setting ``promptCacheTtl`` is in a file that a
    redraw does not read, so the answer stays a guess.
    """
    if (environ.get("FORCE_PROMPT_CACHING_5M") or "").strip() == "1":
        lifetime = 300.0
    elif (asked := _text(environ.get("CLAUDE_CODE_PROMPT_CACHE_TTL")).strip()) in _LIFETIMES:
        lifetime = _LIFETIMES[asked]
    elif (environ.get("ENABLE_PROMPT_CACHING_1H") or "").strip() == "1":
        lifetime = 3600.0
    elif connection == SUBSCRIPTION:
        lifetime = 300.0 if detail == "credits" else 3600.0
    elif connection == API:
        lifetime = 300.0
    else:
        return CacheRule(
            label="unknown", min_prefix_tokens=_CLAUDE_MIN_PREFIX
        )  # Five minutes or one hour: no guess.
    return CacheRule(lifetime, approximate=True, min_prefix_tokens=_CLAUDE_MIN_PREFIX)


def _antigravity_limits(payload: Mapping[str, Any], now: float) -> list[LimitWindow]:
    """The quota buckets. Each keeps the name that Antigravity gives it, ``gemini-weekly``.

    A bucket says which share is left. An amount that is left says nothing without the
    total, so it gives no limit.
    """
    found = []
    for name, bucket in _table(payload, "quota").items():
        left = _amount(bucket.get("remaining_fraction")) if isinstance(bucket, Mapping) else None
        if left is None or left > 1.0 or bucket.get("disabled") is True:
            continue
        wait = _amount(bucket.get("reset_in_seconds"))
        resets_at = (
            now + wait if wait is not None else _footer_state._epoch(bucket.get("reset_time"))
        )
        kind = "7d" if str(name).endswith("-weekly") else "other"
        found.append(LimitWindow(kind, str(name), (1.0 - left) * 100.0, resets_at))
    return found


def _cache_saved(payload: Mapping[str, Any], usage: Mapping[str, Any]) -> float | None:
    """What cache reads saved on the last request, less what its cache writes cost more.

    Only a model with its own prices in the catalog has an answer, at list prices.
    """
    read = _amount(usage.get("cache_read_input_tokens"))
    written = _amount(usage.get("cache_creation_input_tokens"))
    uncached = _amount(usage.get("input_tokens"))
    if not read or uncached is None:
        return None
    from tokenpak.models import get_registry
    from tokenpak.models._cache_pricing import model_rates

    # ``resolve`` would give a new model the prices of the one with the most similar name.
    name = _text(_table(payload, "model").get("id"))
    model = get_registry()._resolve(name, require_source_match=True)
    if (
        model.source == "inferred"
        or model.cache_read_per_mtok is None
        or model.cache_write_per_mtok is None
    ):
        return None
    tokens = [int(uncached), int(read), int(written or 0)]
    rates = model_rates(model, sum(tokens))
    lifetime = _table(payload, "prompt_cache").get("ttl")
    # Without the lifetime of the written part, the dearer one keeps this from being too much.
    write_rate = {"5m": rates.write_5m, "1h": rates.write_1h}.get(
        _text(lifetime), max(rates.write, rates.write_1h)
    )
    saved = tokens[1] * (rates.input - rates.read) - tokens[2] * (write_rate - rates.input)
    return saved / 1_000_000


def _pending_update() -> str:
    """The version of a staged update. It asks no proxy."""
    try:
        # Where `update_pending.marker_path` says. That module is slow to load, and each
        # redraw is a new process.
        base = os.environ.get("XDG_STATE_HOME", "").strip()
        state = Path(base) if os.path.isabs(base) else Path.home() / ".local" / "state"
        if not (state / "tokenpak" / "pending-release.json").is_file():
            return ""
        from tokenpak.core.runtime import update_pending

        found = update_pending.detect(probe=False)
    except (OSError, RuntimeError):  # RuntimeError: this user has no home folder.
        return ""
    return found.target or "" if found.pending else ""


def _memory_available() -> bool:
    try:
        return _paths.companion_file("journal.db.nonempty") is not None
    except (OSError, RuntimeError):
        return False


def _local_facts(
    *,
    environ: Mapping[str, str],
    session_dir: Path | None,
    snapshot: dict[str, Any] | None,
    hints: Mapping[str, Any],
    now: float,
    wanted: Collection[str],
) -> dict[str, Any]:
    """The facts that do not come from the client. They are the same for each of them."""
    offline = (environ.get(PROXY_OFFLINE_ENV_VAR) or "").strip().lower() in ("1", "true", "yes")
    routing = (environ.get(ROUTING_ENV_VAR) or "").strip().lower()
    budget = None
    if raw_budget := (environ.get(BUDGET_ENV_VAR) or "").strip():
        try:
            budget = _amount(float(raw_budget))
        except ValueError:
            budget = None
    spent, budget = _footer_state.read_budget(session_dir, budget, now)
    return {
        "daily_spent_usd": spent,
        "daily_budget_usd": budget,
        "guard_state": _text(hints.get("guard_state")),
        "advisory": _text(hints.get("advisory")),
        "economics": _table(snapshot, "session_economics"),
        "routing": "direct" if offline else routing,
        "update_version": _pending_update() if "update-pending" in wanted else "",
        "memory_available": "recall" in wanted and _memory_available(),
    }


def _footer_input(
    payload: Mapping[str, Any],
    *,
    client: str,
    environ: Mapping[str, str],
    session_dir: Path | None,
    now: float,
    wanted: Collection[str],
) -> FooterInput:
    """Read the host's JSON and the local files. *wanted* are the widgets that are on.

    The cache clock runs on also while no widget shows it, so that a widget that comes
    back does not start with a wrong time.
    """
    raw_sid = payload.get("conversation_id") or payload.get("session_id")
    sid = str(raw_sid) if valid_session(raw_sid) else ""
    snapshot = _footer_state._read_proxy_snapshot(session_dir, sid, now) if sid else None
    hints = _footer_state._extract_proxy_hints(snapshot, now)
    default_ttl = parse_ttl_seconds(
        environ.get(CACHE_TTL_ENV_VAR), default=DEFAULT_CACHE_TTL_SECONDS
    )
    ttl = float(hints.get("ttl_seconds") or default_ttl)
    # What the proxy saw, then the choice of the user, then the rules of the provider.
    has_env_override = bool((environ.get(CACHE_TTL_ENV_VAR) or "").strip())
    has_proxy_ttl = "ttl_seconds" in hints
    forced_cold = False
    if client == "gemini-cli":
        connection, detail = _gemini_cli_connection(payload, environ)
        base_rule, forced_cold = _gemini_cli_rule(payload, connection, detail, now)
        if has_proxy_ttl and base_rule.window_seconds is not None and not forced_cold:
            rule = CacheRule(ttl, min_prefix_tokens=_GEMINI_MIN_PREFIX)
        elif has_env_override and base_rule.window_seconds is not None and not forced_cold:
            # Never show a countdown on undocumented-window modes (pre-cutoff
            # Gemini, Vertex, or Google sign-in) even when TOKENPAK_CACHE_TTL is set.
            rule = CacheRule(default_ttl, is_override=True, min_prefix_tokens=_GEMINI_MIN_PREFIX)
        else:
            rule = base_rule
        known = None
    elif client == "antigravity":
        # Antigravity gives quota buckets only to a signed-in plan.
        quota = bool(_table(payload, "quota"))
        connection = chosen_connection(environ) or (SUBSCRIPTION if quota else UNKNOWN)
        detail = ""
        # Google documents no cache window for Antigravity — never fabricate a
        # countdown from proxy hints or TOKENPAK_CACHE_TTL (STOP rule).
        rule = CacheRule(label="unknown")
        known = None
    else:
        connection, detail = _claude_connection(payload, environ)
        if has_proxy_ttl:
            rule = CacheRule(ttl, min_prefix_tokens=_CLAUDE_MIN_PREFIX)
        elif has_env_override:
            rule = CacheRule(default_ttl, is_override=True, min_prefix_tokens=_CLAUDE_MIN_PREFIX)
        else:
            rule = _claude_rule(environ, connection, detail)
        known = _prompt_cache(payload)

    context = _table(payload, "context_window")
    usage = _table(context, "current_usage")
    read = _finite_number(usage.get("cache_read_input_tokens"))
    written = _finite_number(usage.get("cache_creation_input_tokens"))
    uncached = _finite_number(usage.get("input_tokens"))
    hit_percent: float | None = None
    if (
        read is not None
        and read > 0.0
        and uncached is not None
        and uncached >= 0.0
        and (written is None or written >= 0.0)
    ):
        hit_percent = read / (uncached + read + (written or 0.0)) * 100.0

    costs = _table(payload, "cost")
    cost = _finite_number(costs.get("total_usd"))
    if cost is None:
        cost = _finite_number(costs.get("total_cost_usd"))
    cost = _amount(cost)

    clock = _footer_state.update_clock(
        session_dir,
        sid,
        usage=(uncached, read, written, _finite_number(usage.get("output_tokens"))),
        cache_active=bool((read or 0.0) > 0.0 or (written or 0.0) > 0.0),
        cost_usd=cost,
        proxy_touch=_finite_number(hints.get("proxy_cache_touch")),
        ttl_seconds=ttl,
        now=now,
    )

    percent = _amount(context.get("used_percentage"))
    window = _amount(context.get("context_window_size")) or None
    tokens: float | None = None
    if client == "antigravity":
        # Its percentage has decimals and counts also the answer.
        if percent is not None and window is not None:
            tokens = window * percent / 100.0
    elif usage:
        tokens = sum(value for value in (uncached, read, written) if value and value > 0.0) or None

    model = _table(payload, "model")
    folder = _text(_table(payload, "workspace").get("current_dir")) or _text(payload.get("cwd"))
    branch = ""
    if "git-branch" in wanted:
        branch = _footer_state.git_branch(folder) or _text(
            _table(payload, "worktree").get("branch")
        )

    limits = _claude_limits(payload)
    if client == "antigravity":
        limits += _antigravity_limits(payload, now)

    return FooterInput(
        now=now,
        session_id=sid,
        model=_text(model.get("display_name")) or _text(model.get("id")),
        cwd=_short_path(folder),
        git_branch=branch,
        context_percent=percent,
        context_tokens=tokens,
        context_window=window,
        over_200k=payload.get("exceeds_200k_tokens") is True,
        cache_hit_percent=hit_percent,
        cache_touched_at=clock.cache_touched_at,
        cache_ttl_seconds=ttl,
        cache_ttl_approximate=client == "antigravity" and "ttl_seconds" not in hints,
        connection=connection,
        connection_detail=detail,
        prompt_cache=known,
        cache_rule=rule,
        # A later answer of the client has made the cache warm again.
        cache_expired=forced_cold
        or ("expired_at" in hints and hints["expired_at"] >= (clock.cache_touched_at or 0.0)),
        clock_only=client == "antigravity",
        cache_saved_usd=_cache_saved(payload, usage) if "cache-saved" in wanted else None,
        cost_usd=cost,
        turn_cost_usd=clock.turn_cost_usd,
        limits=tuple(limits),
        **_local_facts(
            environ=environ,
            session_dir=session_dir,
            snapshot=snapshot,
            hints=hints,
            now=now,
            wanted=wanted,
        ),
    )


def layout_chosen(client: str, environ: Mapping[str, str] | None = None) -> bool:
    """True when the user chose the footer of *client*: a variable or ``footer.json``.

    A file only for another client, a file that cannot be read and an unknown preset
    choose nothing. Rows or modes that change the default count as a choice.
    """
    layout = resolve_layout(client, os.environ if environ is None else environ)
    return layout.source != "default" or layout != FooterLayout((PRESETS[DEFAULT_PRESET],))


def format_footer(
    payload: Mapping[str, Any],
    *,
    client: str = "claude",
    environ: Mapping[str, str] | None = None,
    session_dir: Path | None = None,
    now_epoch: float | None = None,
    max_columns: int | None = None,
) -> str:
    """Render a consistent developer status footer for Claude, Gemini CLI, or Antigravity.

    Parameters
    ----------
    payload:
        Host-supplied stdin JSON payload (Claude Code, Gemini CLI, or Antigravity ``agy``).
    client:
        ``"claude"``, ``"gemini-cli"``, or ``"antigravity"``. It selects the fields of
        the payload, the table in ``footer.json``, and for Antigravity the expiry as a
        wall-clock time.
    environ:
        Environment mapping (defaults to ``os.environ``).
    session_dir:
        Per-launch directory used for the local cache clock & budget snapshots.
    now_epoch:
        Override wall-clock epoch seconds (for deterministic testing).
    max_columns:
        Optional width bound; if omitted, uses ``COLUMNS`` env var when set
        (otherwise unbounded so the host CLI handles final rendering).

    The answer is empty when no widget is on or has something to say.
    """
    env = os.environ if environ is None else environ
    now = time.time() if now_epoch is None else now_epoch
    layout = resolve_layout(client, env)
    if max_columns is None:
        raw_columns = (env.get("COLUMNS") or "").strip()
        if raw_columns.isdecimal() and len(raw_columns) < 10:
            max_columns = _columns(int(raw_columns))
        elif layout != FooterLayout((PRESETS[DEFAULT_PRESET],)):
            # Antigravity gives its width here. The footer of users who did not choose
            # one stays as it was.
            max_columns = _columns(payload.get("terminal_width"))
    data = _footer_input(
        payload,
        client=client,
        environ=env,
        session_dir=_footer_state._resolve_session_dir(session_dir, env),
        now=now,
        wanted=layout.items,
    )
    return _footer_engine.render_text(
        _footer_engine.build_footer_model(data, layout, max_columns), max_columns
    )

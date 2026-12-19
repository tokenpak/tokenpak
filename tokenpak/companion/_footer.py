# SPDX-License-Identifier: Apache-2.0
"""Shared status-footer engine for ``tokenpak claude`` and ``tokenpak gemini``.

Keeps the footer format, cache-expiry state machine, and developer telemetry
consistent across both Antigravity CLI (``agy``) and Claude Code while staying
strictly stdlib-only with zero network calls or SQLite scans on redraw:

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
"""

from __future__ import annotations

import contextlib
import datetime
import json
import math
import os
import re
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tokenpak.status.binding import ENV as SESSION_DIR_ENV
from tokenpak.status.binding import valid_session

__all__: list[str] = []

DEFAULT_CACHE_TTL_SECONDS = 300.0
CACHE_TTL_ENV_VAR = "TOKENPAK_CACHE_TTL"
BUDGET_ENV_VAR = "TOKENPAK_COMPANION_BUDGET"
PROXY_OFFLINE_ENV_VAR = "TOKENPAK_PROXY_OFFLINE"
ROUTING_ENV_VAR = "TOKENPAK_FORECAST_ROUTING"

_RATE_LIMIT_WARN_THRESHOLD = 70.0
_BUDGET_WARN_RATIO = 0.80
_TTL_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)
_TTL_UNITS: dict[str, float] = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_BUDGET_SNAPSHOT_NAME = "footer_budget.json"


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def parse_ttl_seconds(
    raw: object,
    *,
    default: float = DEFAULT_CACHE_TTL_SECONDS,
) -> float:
    """Parse a TTL string/number (e.g. ``'5m'``, ``'1h'``, ``300``) to seconds."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        fval = float(raw)
        return fval if math.isfinite(fval) and fval > 0.0 else default
    if isinstance(raw, str):
        match = _TTL_DURATION_RE.match(raw)
        if match:
            amount = float(match.group(1))
            unit = match.group(2).lower()
            seconds = amount * _TTL_UNITS[unit]
            if math.isfinite(seconds) and seconds > 0.0:
                return seconds
    return default


def cache_tier(remaining_seconds: float, ttl_seconds: float) -> str:
    """Classify remaining cache TTL into ``Hot``, ``Warm``, or ``Expired``."""
    if not math.isfinite(remaining_seconds) or remaining_seconds <= 0.0:
        return "Expired"
    ttl = ttl_seconds if math.isfinite(ttl_seconds) and ttl_seconds > 0.0 else 300.0
    warm_cutoff = ttl * 0.40 if ttl <= 600.0 else min(900.0, ttl * 0.25)
    if remaining_seconds <= warm_cutoff:
        return "Warm"
    return "Hot"


def format_countdown(seconds: float, *, approximate: bool = False) -> str:
    """Format remaining seconds as ``4m15s``, ``45s``, or ``1h00m``."""
    whole = max(0, int(math.ceil(seconds))) if math.isfinite(seconds) else 0
    if whole >= 3600:
        body = f"{whole // 3600}h{(whole % 3600) // 60:02d}m"
    elif whole >= 60:
        body = f"{whole // 60}m{whole % 60:02d}s"
    else:
        body = f"{whole}s"
    return f"~{body}" if approximate else body


def format_expiry_clock(expires_epoch: float) -> str:
    """Format an epoch timestamp as a compact local clock time like ``6:09p``."""
    dt = datetime.datetime.fromtimestamp(expires_epoch).astimezone()
    hour = dt.hour % 12 or 12
    suffix = "a" if dt.hour < 12 else "p"
    return f"{hour}:{dt.minute:02d}{suffix}"


def format_cache_segment(
    remaining_seconds: float,
    ttl_seconds: float,
    *,
    expires_epoch: float | None = None,
    approximate: bool = False,
    include_clock: bool = True,
    include_cold_hint: bool = True,
    prefix_cache: bool = False,
    clock_only: bool = False,
) -> str:
    """Format the cache warmth/expiry segment consistently across surfaces.

    When *clock_only* is True (for event-driven hosts without an idle refresh
    timer such as Antigravity ``agy``), emits ``exp ~8:36p`` instead of a
    countdown that would freeze while idle; still reports ``Expired`` if a
    redraw occurs after the TTL has elapsed.
    """
    tier = cache_tier(remaining_seconds, ttl_seconds)
    lead = "Cache " if prefix_cache else ""
    if tier == "Expired":
        return f"{lead}Expired (cold start)" if include_cold_hint else f"{lead}Expired"
    if clock_only and expires_epoch is not None and math.isfinite(expires_epoch):
        approx = "~" if approximate else ""
        return f"{lead}exp {approx}{format_expiry_clock(expires_epoch)}"
    countdown = format_countdown(remaining_seconds, approximate=approximate)
    clock = (
        f" (til {format_expiry_clock(expires_epoch)})"
        if include_clock and expires_epoch is not None and math.isfinite(expires_epoch)
        else ""
    )
    return f"{lead}{tier} {countdown}{clock}"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".footer-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, separators=(",", ":"))
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def _resolve_session_dir(
    session_dir: Path | None,
    environ: Mapping[str, str],
) -> Path | None:
    if session_dir is not None:
        return session_dir
    raw = (environ.get(SESSION_DIR_ENV) or "").strip()
    return Path(raw) if raw else None


def _clock_path(session_dir: Path | None, session_id: str) -> Path | None:
    if session_dir is None or not valid_session(session_id):
        return None
    return session_dir / f"footer_clock_{session_id}.json"


def record_budget_snapshot(
    session_dir: Path | None,
    *,
    daily_usd: float,
    budget_usd: float,
    now_epoch: float | None = None,
) -> None:
    """Persist today's daily spend from pre-send hooks for zero-SQLite footer reads."""
    if session_dir is None:
        return
    if not (math.isfinite(daily_usd) and daily_usd >= 0.0):
        return
    if not (math.isfinite(budget_usd) and budget_usd >= 0.0):
        return
    now = time.time() if now_epoch is None else now_epoch
    today = datetime.date.fromtimestamp(now).isoformat()
    _atomic_write_json(
        session_dir / _BUDGET_SNAPSHOT_NAME,
        {
            "date": today,
            "daily_usd": round(daily_usd, 6),
            "budget_usd": round(budget_usd, 6),
            "updated_at": round(now, 3),
        },
    )


def touch_cache_clock(
    session_dir: Path | None,
    session_id: str,
    *,
    ttl_seconds: float | None = None,
    now_epoch: float | None = None,
) -> None:
    """Refresh a session's local cache-activity timestamp from a lifecycle hook."""
    path = _clock_path(session_dir, session_id)
    if path is None:
        return
    now = time.time() if now_epoch is None else now_epoch
    existing = _read_json_dict(path) or {}
    ttl = (
        ttl_seconds
        if ttl_seconds is not None and math.isfinite(ttl_seconds) and ttl_seconds > 0.0
        else _finite_number(existing.get("ttl_seconds")) or DEFAULT_CACHE_TTL_SECONDS
    )
    existing["session_id"] = session_id
    existing["last_cache_touch"] = round(now, 3)
    existing["ttl_seconds"] = ttl
    _atomic_write_json(path, existing)


def _read_proxy_snapshot(
    session_dir: Path | None,
    session_id: str,
    now_epoch: float,
) -> dict[str, Any] | None:
    """Read an optional pre-written local status snapshot (zero network I/O)."""
    if session_dir is None or not valid_session(session_id):
        return None
    snap = _read_json_dict(session_dir / "status" / f"{session_id}.json")
    if snap is None:
        return None
    if snap.get("session_id") != session_id:
        return None
    expires_at = _finite_number(snap.get("expires_at"))
    if expires_at is not None and now_epoch >= expires_at:
        return None
    return snap


def _extract_proxy_hints(
    snapshot: dict[str, Any] | None,
    now_epoch: float,
) -> dict[str, Any]:
    hints: dict[str, Any] = {}
    if snapshot is None:
        return hints
    econ = snapshot.get("session_economics")
    if not isinstance(econ, dict):
        return hints

    state = econ.get("state")
    if isinstance(state, dict):
        ttl_obj = state.get("cache_ttl_seconds")
        if isinstance(ttl_obj, dict) and ttl_obj.get("state") == "observed":
            ttl_val = _finite_number(ttl_obj.get("value"))
            if ttl_val is not None and ttl_val > 0.0:
                hints["ttl_seconds"] = ttl_val
        idle_obj = state.get("idle_seconds")
        if isinstance(idle_obj, dict) and idle_obj.get("state") == "observed":
            idle_val = _finite_number(idle_obj.get("value"))
            if idle_val is not None and idle_val >= 0.0:
                as_of_raw = econ.get("as_of")
                anchor_base = now_epoch
                if isinstance(as_of_raw, str) and as_of_raw.strip():
                    with contextlib.suppress(ValueError):
                        parsed = datetime.datetime.fromisoformat(
                            as_of_raw.strip().replace("Z", "+00:00")
                        )
                        if parsed.tzinfo is not None:
                            anchor_base = parsed.timestamp()
                hints["proxy_cache_touch"] = anchor_base - idle_val
        cstate = state.get("cache_state")
        if isinstance(cstate, str) and cstate in ("warm", "expired"):
            hints["proxy_cache_state"] = cstate

    runway = econ.get("runway")
    if isinstance(runway, dict):
        gstate = runway.get("guard_state")
        if isinstance(gstate, str) and gstate in ("amber", "soft_block", "hard_stop"):
            hints["guard_state"] = gstate

    advisory = econ.get("advisory")
    if isinstance(advisory, dict):
        action = str(advisory.get("action") or advisory.get("recommendation") or "").lower()
        savings = _finite_number(advisory.get("savings_usd") or advisory.get("net_savings_usd"))
        if action in ("reroute", "cold_start", "fresh", "start_fresh"):
            if savings is not None and savings > 0.0:
                hints["advisory"] = f"fresh saves ~${savings:.2f}"
            else:
                hints["advisory"] = "fresh recommended"
    return hints


def _format_rate_limit(payload: Mapping[str, Any], now_epoch: float) -> str | None:
    limits = payload.get("rate_limits")
    if not isinstance(limits, Mapping):
        return None
    five_hour = limits.get("five_hour")
    if not isinstance(five_hour, Mapping):
        return None
    used = _finite_number(five_hour.get("used_percentage"))
    if used is None or used < _RATE_LIMIT_WARN_THRESHOLD or used > 100.0:
        return None
    resets_at = _finite_number(five_hour.get("resets_at"))
    if resets_at is not None and resets_at > now_epoch:
        rem = format_countdown(resets_at - now_epoch)
        return f"5h {used:.0f}% ({rem})"
    return f"5h {used:.0f}%"


def _format_budget_segment(
    session_dir: Path | None,
    environ: Mapping[str, str],
    now_epoch: float,
) -> str | None:
    env_budget = 0.0
    raw_budget = (environ.get(BUDGET_ENV_VAR) or "").strip()
    if raw_budget:
        try:
            parsed = float(raw_budget)
            if math.isfinite(parsed) and parsed > 0.0:
                env_budget = parsed
        except ValueError:
            env_budget = 0.0

    today = datetime.date.fromtimestamp(now_epoch).isoformat()
    if session_dir is not None:
        snap = _read_json_dict(session_dir / _BUDGET_SNAPSHOT_NAME)
        if snap is not None and snap.get("date") == today:
            daily = _finite_number(snap.get("daily_usd"))
            cap = _finite_number(snap.get("budget_usd")) or env_budget
            if daily is not None and daily >= 0.0 and cap > 0.0:
                warn = "!" if (daily / cap) >= _BUDGET_WARN_RATIO else ""
                return f"today ${daily:.2f}/${cap:.2f}{warn}"

    if env_budget > 0.0:
        return f"cap ${env_budget:.2f}/d"
    return None


def _fit_segments(
    segments: list[tuple[int, str]],
    max_columns: int | None,
) -> str:
    """Join segments in display order, dropping lowest-priority items if over width."""
    if not segments:
        return "TokenPak"
    if max_columns is None or max_columns <= 0:
        return " | ".join(text for _, text in segments)

    active = list(range(len(segments)))
    while True:
        line = " | ".join(segments[idx][1] for idx in active)
        if len(line) <= max_columns or len(active) <= 1:
            return line if len(line) <= max_columns else ("TokenPak" if max_columns >= 8 else "")
        # Drop the highest priority number (lowest importance); ties drop rightmost.
        drop_idx = max(active, key=lambda idx: (segments[idx][0], idx))
        active.remove(drop_idx)


def format_footer(
    payload: Mapping[str, Any],
    *,
    client: str = "claude",
    environ: Mapping[str, str] | None = None,
    session_dir: Path | None = None,
    now_epoch: float | None = None,
    max_columns: int | None = None,
) -> str:
    """Render a consistent single-line developer status footer for Claude or Antigravity.

    Parameters
    ----------
    payload:
        Host-supplied stdin JSON payload (Claude Code or Antigravity ``agy``).
    client:
        ``"claude"`` or ``"antigravity"`` (affects only whether implicit TTL is
        marked approximate with ``~``).
    environ:
        Environment mapping (defaults to ``os.environ``).
    session_dir:
        Per-launch directory used for the local cache clock & budget snapshots.
    now_epoch:
        Override wall-clock epoch seconds (for deterministic testing).
    max_columns:
        Optional width bound; if omitted, uses ``COLUMNS`` env var when set
        (otherwise unbounded so the host CLI handles final rendering).
    """
    env = os.environ if environ is None else environ
    now = time.time() if now_epoch is None else now_epoch
    sdir = _resolve_session_dir(session_dir, env)

    if max_columns is None:
        raw_cols = (env.get("COLUMNS") or "").strip()
        if raw_cols.isdigit():
            parsed_cols = int(raw_cols)
            if parsed_cols > 0:
                max_columns = parsed_cols

    sid_raw = payload.get("conversation_id") or payload.get("session_id")
    sid = str(sid_raw) if valid_session(sid_raw) else ""

    proxy_snap = _read_proxy_snapshot(sdir, sid, now) if sid else None
    proxy_hints = _extract_proxy_hints(proxy_snap, now)

    default_ttl = parse_ttl_seconds(env.get(CACHE_TTL_ENV_VAR), default=DEFAULT_CACHE_TTL_SECONDS)
    ttl_seconds = float(proxy_hints.get("ttl_seconds") or default_ttl)
    approximate_ttl = client == "antigravity" and "ttl_seconds" not in proxy_hints

    # Extract host context + usage + cost metrics defensively.
    ctx = payload.get("context_window")
    used_pct: float | None = None
    cache_read: float | None = None
    cache_create: float | None = None
    input_toks: float | None = None
    output_toks: float | None = None
    hit_pct: float | None = None
    has_cache_activity = False

    if isinstance(ctx, Mapping):
        used = _finite_number(ctx.get("used_percentage"))
        if used is not None and 0.0 <= used <= 100.0:
            used_pct = used
        usage = ctx.get("current_usage")
        if isinstance(usage, Mapping):
            cache_read = _finite_number(usage.get("cache_read_input_tokens"))
            cache_create = _finite_number(usage.get("cache_creation_input_tokens"))
            input_toks = _finite_number(usage.get("input_tokens"))
            output_toks = _finite_number(usage.get("output_tokens"))
            cr_pos = cache_read is not None and cache_read > 0.0
            cc_pos = cache_create is not None and cache_create > 0.0
            if cr_pos or cc_pos:
                has_cache_activity = True
            if (
                cr_pos
                and input_toks is not None
                and input_toks >= 0.0
                and (cache_create is None or cache_create >= 0.0)
            ):
                denom = input_toks + (cache_read or 0.0) + (cache_create or 0.0)
                if denom > 0.0:
                    hit_pct = ((cache_read or 0.0) / denom) * 100.0

    cost_usd: float | None = None
    cost_obj = payload.get("cost")
    if isinstance(cost_obj, Mapping):
        raw_cost = _finite_number(cost_obj.get("total_usd"))
        if raw_cost is None:
            raw_cost = _finite_number(cost_obj.get("total_cost_usd"))
        if raw_cost is not None and raw_cost >= 0.0:
            cost_usd = raw_cost

    # Maintain session-local cache clock & last-turn cost delta in O(1).
    last_cache_touch: float | None = None
    last_turn_cost: float | None = None

    clock_file = _clock_path(sdir, sid)
    clock_state = _read_json_dict(clock_file) if clock_file is not None else None
    prior_sig = clock_state.get("last_usage_sig") if isinstance(clock_state, dict) else None
    prior_touch = (
        _finite_number(clock_state.get("last_cache_touch"))
        if isinstance(clock_state, dict)
        else None
    )
    prior_cost = (
        _finite_number(clock_state.get("prev_cost_usd")) if isinstance(clock_state, dict) else None
    )
    prior_delta = (
        _finite_number(clock_state.get("last_turn_cost_usd"))
        if isinstance(clock_state, dict)
        else None
    )

    usage_sig: list[float | None] | None = None
    if has_cache_activity or cost_usd is not None:
        usage_sig = [
            input_toks,
            cache_read,
            cache_create,
            output_toks,
            round(cost_usd, 6) if cost_usd is not None else None,
        ]

    state_dirty = False
    if has_cache_activity:
        if prior_touch is None or (usage_sig is not None and usage_sig != prior_sig):
            last_cache_touch = now
            state_dirty = True
        else:
            last_cache_touch = prior_touch
    elif prior_touch is not None:
        last_cache_touch = prior_touch

    # If the proxy observed a newer or authoritative cache timestamp, incorporate it.
    proxy_touch = _finite_number(proxy_hints.get("proxy_cache_touch"))
    if proxy_touch is not None:
        if last_cache_touch is None or proxy_touch > last_cache_touch:
            last_cache_touch = proxy_touch

    # Track last-turn cost delta (only once cost advances beyond the first observation).
    if cost_usd is not None:
        if prior_cost is None:
            prior_cost = cost_usd
            state_dirty = True
        elif cost_usd > prior_cost + 1e-7:
            last_turn_cost = cost_usd - prior_cost
            prior_cost = cost_usd
            state_dirty = True
        elif cost_usd < prior_cost - 1e-7:
            # Session reset / rewind
            prior_cost = cost_usd
            last_turn_cost = None
            state_dirty = True
        else:
            last_turn_cost = prior_delta

    if clock_file is not None and (state_dirty or (clock_state is None and usage_sig is not None)):
        _atomic_write_json(
            clock_file,
            {
                "session_id": sid,
                "last_cache_touch": round(last_cache_touch, 3)
                if last_cache_touch is not None
                else None,
                "ttl_seconds": ttl_seconds,
                "last_usage_sig": usage_sig,
                "prev_cost_usd": round(prior_cost, 6) if prior_cost is not None else None,
                "last_turn_cost_usd": round(last_turn_cost, 6)
                if last_turn_cost is not None
                else None,
            },
        )

    # Assemble priority-ranked segments: lower priority number stays longer on narrow screens.
    segments: list[tuple[int, str]] = [(0, "TokenPak")]
    if sid:
        segments.append((1, sid[:8]))

    if used_pct is not None:
        segments.append((2, f"context {used_pct:.0f}%"))

    has_hit_segment = hit_pct is not None and math.isfinite(hit_pct)
    if has_hit_segment:
        segments.append((2, f"Cache {hit_pct:.1f}%"))

    # Cache warmth + expiry timer (live countdown on Claude; truthful clock-only
    # expiry on Antigravity where statusLine redraws are event-driven, not timed).
    if last_cache_touch is not None:
        remaining = max(0.0, ttl_seconds - max(0.0, now - last_cache_touch))
        if proxy_hints.get("proxy_cache_state") == "expired" and not state_dirty:
            remaining = 0.0
        expires_epoch = last_cache_touch + ttl_seconds
        compact_cache = max_columns is not None and max_columns < 95
        cache_seg = format_cache_segment(
            remaining,
            ttl_seconds,
            expires_epoch=expires_epoch,
            approximate=approximate_ttl,
            include_clock=not compact_cache,
            include_cold_hint=not compact_cache,
            prefix_cache=not has_hit_segment,
            clock_only=(client == "antigravity"),
        )
        segments.append((1, cache_seg))

    if cost_usd is not None:
        if last_turn_cost is not None and last_turn_cost >= 0.0001:
            delta_str = (
                f"+${last_turn_cost:.2f}" if last_turn_cost >= 0.01 else f"+${last_turn_cost:.4f}"
            )
            segments.append((3, f"session ${cost_usd:.4f} ({delta_str})"))
        else:
            segments.append((3, f"session ${cost_usd:.4f}"))

    guard_state = proxy_hints.get("guard_state")
    if isinstance(guard_state, str) and guard_state:
        segments.append((2, f"guard {guard_state}"))

    budget_seg = _format_budget_segment(sdir, env, now)
    if budget_seg:
        segments.append((4, budget_seg))

    advisory_seg = proxy_hints.get("advisory")
    if isinstance(advisory_seg, str) and advisory_seg:
        segments.append((3, advisory_seg))

    rate_seg = _format_rate_limit(payload, now)
    if rate_seg:
        segments.append((5, rate_seg))

    proxy_offline = (env.get(PROXY_OFFLINE_ENV_VAR, "") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    ) or (env.get(ROUTING_ENV_VAR, "") or "").strip().lower() == "direct"
    if proxy_offline:
        segments.append((2, "proxy off"))

    return _fit_segments(segments, max_columns)

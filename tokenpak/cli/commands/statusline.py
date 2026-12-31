# SPDX-License-Identifier: Apache-2.0
"""``tokenpak statusline`` — interactive and scriptable companion footer customizer.

Imports ONLY neutral status/formatting/path modules (never ``tokenpak.companion``)
to preserve ``.importlinter`` sibling isolation. Declares ``__all__ = []`` so
internal helpers do not drift the public API snapshot.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from tokenpak._formatting import _statusline_keys as _keys
from tokenpak._interactive import _interactive_menu_allowed
from tokenpak.status import _footer_config as _cfg
from tokenpak.status import _footer_engine as _eng

__all__: list[str] = []

_VALID_CLIENTS = ("claude", "codex", "antigravity", "gemini", "agy", "gemini-cli")
_VALID_MODES = (_eng.ALWAYS, _eng.ALERT)

# Provider cache rule constants (matching live companion footer rules).
_CLAUDE_MIN_PREFIX = 1024
_OPENAI_MIN_PREFIX = 1024
_GEMINI_MIN_PREFIX = 1024
# Effective UTC timestamp for Gemini 4 dated implicit cache window (2027-01-12T00:00:00Z).
_GEMINI_4_CACHE_CUTOFF_EPOCH = datetime(2027, 1, 12, tzinfo=timezone.utc).timestamp()


def _normalize_client(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if cleaned not in _VALID_CLIENTS:
        print(
            f"Unknown client '{raw}'. Valid clients: claude, codex, antigravity (gemini/agy), gemini-cli.",
            file=sys.stderr,
        )
        return "__INVALID__"
    return _cfg.canonical_client(cleaned)


def _client_aliases(client: str) -> tuple[str, ...]:
    """Return canonical + alias keys in precedence order for ``clients.<name>``."""
    return _cfg._CLIENT_NAMES.get(client, (client,))


def _scope_label(client: str | None) -> str:
    return f"client '{client}'" if client else "global"


def _warn_env_overrides() -> None:
    """Warn on stderr when environment variables will override ``footer.json``."""
    active = [var for var in (_cfg.ITEMS_ENV, _cfg.PRESET_ENV) if os.environ.get(var, "").strip()]
    if active:
        names = ", ".join(active)
        print(
            f"Warning: {names} set in environment; it overrides footer.json until unset.",
            file=sys.stderr,
        )


def _expand_and_validate_ids(raw_ids: list[str]) -> list[str] | None:
    """Validate widget IDs (allowing defined groups). Returns None after printing error."""
    valid_ids = tuple(_eng.WIDGET_REGISTRY.keys())
    valid_groups = tuple(_cfg.GROUPS.keys())
    resolved: list[str] = []
    seen: set[str] = set()
    unknown: list[str] = []

    for token in raw_ids:
        for part in token.split(","):
            name = part.strip().lower()
            if not name:
                continue
            if name in _cfg.GROUPS:
                for member in _cfg.GROUPS[name]:
                    if member not in seen:
                        seen.add(member)
                        resolved.append(member)
            elif name in _eng.WIDGET_REGISTRY:
                if name not in seen:
                    seen.add(name)
                    resolved.append(name)
            else:
                unknown.append(part.strip())

    if unknown:
        print(
            f"Unknown widget ID(s): {', '.join(unknown)}.\n"
            f"Valid widgets: {', '.join(valid_ids)}\n"
            f"Valid groups: {', '.join(valid_groups)}",
            file=sys.stderr,
        )
        return None
    if not resolved:
        print(
            f"No widget IDs provided.\nValid widgets: {', '.join(valid_ids)}",
            file=sys.stderr,
        )
        return None
    return resolved


def _read_modes_dict(table: dict[str, Any], where: str) -> dict[str, Any]:
    """Validate and copy ``modes`` from a table, raising ``FooterConfigError`` if malformed."""
    raw = table.get("modes")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _cfg.FooterConfigError(f"{_cfg.FILE_NAME}: {where}modes must be an object")
    return dict(raw)


def _target_table(data: dict[str, Any], client: str | None) -> dict[str, Any]:
    """Return the mutable dict (global or ``clients.<client>``) to edit.

    Consolidates any non-canonical alias tables (e.g., ``gemini`` / ``agy``
    into ``antigravity``) and removes duplicate alias keys so future edits
    never leave stale overrides behind.
    """
    if client is None:
        return data
    clients = data.setdefault("clients", {})
    if not isinstance(clients, dict):
        raise _cfg.FooterConfigError(f"{_cfg.FILE_NAME}: clients must be an object")

    aliases = _client_aliases(client)
    merged: dict[str, Any] = {}
    # Apply lowest-precedence alias first, canonical key last.
    for name in reversed(aliases):
        entry = clients.get(name)
        if entry is None:
            continue
        if not isinstance(entry, dict):
            raise _cfg.FooterConfigError(f"{_cfg.FILE_NAME}: clients.{name} must be an object")
        for key, value in entry.items():
            if key == "modes" and isinstance(value, dict) and isinstance(merged.get("modes"), dict):
                merged["modes"] = {**merged["modes"], **value}
            else:
                merged[key] = value
    for alias in aliases:
        if alias != client:
            clients.pop(alias, None)
    clients[client] = merged
    return merged


def _expand_item_list(raw_items: list[Any]) -> list[str]:
    """Expand group names inside an existing ``items`` list while preserving order."""
    expanded: list[str] = []
    seen: set[str] = set()
    for entry in raw_items:
        if not isinstance(entry, str):
            continue
        key = entry.strip().lower()
        for member in _cfg.GROUPS.get(key, (key,)):
            if member in _eng.WIDGET_REGISTRY and member not in seen:
                seen.add(member)
                expanded.append(member)
    return expanded


def _current_items_for_edit(data: dict[str, Any], client: str | None) -> list[str]:
    """Resolve current effective enabled item list before applying a relative edit.

    Checks canonical and alias client tables in precedence order, expanding any
    group names (such as ``rate-limits``) so relative ``disable`` / ``enable``
    edits operate on individual widgets cleanly.
    """
    if client is not None:
        clients = data.get("clients")
        if isinstance(clients, dict):
            for name in _client_aliases(client):
                table = clients.get(name)
                if not isinstance(table, dict):
                    continue
                if isinstance(table.get("items"), list):
                    return _expand_item_list(table["items"])
                preset_name = table.get("preset")
                if isinstance(preset_name, str) and preset_name in _cfg.PRESETS:
                    return list(_cfg.PRESETS[preset_name])
    if isinstance(data.get("items"), list):
        return _expand_item_list(data["items"])
    preset_name = data.get("preset")
    if isinstance(preset_name, str) and preset_name in _cfg.PRESETS:
        return list(_cfg.PRESETS[preset_name])
    return list(_cfg.PRESETS[_cfg.DEFAULT_PRESET])


def _resolve_scope_layout(
    client: str | None,
    *,
    include_env: bool = True,
    environ: Mapping[str, str] | None = None,
) -> _eng.FooterLayout:
    """Resolve effective layout for *client* or pure global scope.

    Unlike ``resolve_layout("claude")``, global scope (``client is None``) reads
    ONLY top-level settings and default preset — never ``clients.claude`` — so
    global inspection and interactive edits never leak Claude-specific overrides
    into other clients.
    """
    if client is not None:
        return _cfg.resolve_layout(client, environ={} if not include_env else environ)

    env = {} if not include_env else (os.environ if environ is None else environ)
    data = _cfg.read_config()
    names = [name.strip() for name in env.get(_cfg.ITEMS_ENV, "").split(",") if name.strip()]
    nothing = [name.lower() for name in names] == ["none"]
    choices = [
        (_cfg.ITEMS_ENV, _cfg._widget_ids([] if nothing else names) if names else None),
        (_cfg.PRESET_ENV, _cfg._preset(env.get(_cfg.PRESET_ENV))),
        ("items", _cfg._widget_ids(data.get("items"))),
        ("preset", _cfg._preset(data.get("preset"))),
        ("default", _cfg.PRESETS[_cfg.DEFAULT_PRESET]),
    ]
    source, items = next((where, found) for where, found in choices if found is not None)
    modes = _cfg._modes(data.get("modes"))
    rows = data.get("rows")
    return _eng.FooterLayout(_cfg._project(items or (), rows), modes, source)


def _sample_inputs(
    client: str | None = None,
    *,
    now: float | None = None,
) -> tuple[_eng.FooterInput, _eng.FooterInput]:
    """Build isolated in-memory Subscription & API samples obeying per-client cache rules.

    Never fabricates a countdown for paths without a documented cache window
    (Codex ChatGPT sign-in, Antigravity, Gemini CLI Google sign-in or pre-cutoff
    Gemini API).
    """
    sample_now = time.time() if now is None else float(now)
    target = _cfg.canonical_client(client) if client else "claude"

    if target == "codex":
        sub_sample = _eng.FooterInput(
            now=sample_now,
            session_id="sub94a21",
            model="gpt-5.3-codex",
            cwd="/workspace/tokenpak",
            git_branch="main",
            context_percent=42.0,
            context_tokens=84_000,
            context_window=200_000,
            cache_hit_percent=91.0,
            cache_touched_at=sample_now - 120.0,
            last_sent_at=sample_now - 120.0,
            cache_saved_usd=0.35,
            cost_usd=1.18,
            daily_spent_usd=4.50,
            daily_budget_usd=25.0,
            guard_state="ok",
            economics={"session_cost_usd": 1.18, "burn_rate_usd_per_turn": 0.14},
            limits=(
                _eng.LimitWindow("5h", "5h", 34.0, sample_now + 7200.0),
                _eng.LimitWindow("7d", "7d", 18.0, sample_now + 3 * 86400.0),
            ),
            routing="proxy",
            connection="subscription",
            cache_rule=_eng.CacheRule(label="no documented expiry"),
            memory_available=True,
        )
        api_sample = _eng.FooterInput(
            now=sample_now,
            session_id="api71c08",
            model="gpt-5.3-codex",
            cwd="/workspace/tokenpak",
            git_branch="main",
            context_percent=58.0,
            context_tokens=116_000,
            context_window=200_000,
            cache_hit_percent=88.0,
            cache_touched_at=sample_now - 120.0,
            last_sent_at=sample_now - 120.0,
            cache_ttl_seconds=1800.0,
            cache_saved_usd=0.19,
            cost_usd=0.84,
            daily_spent_usd=6.20,
            daily_budget_usd=25.0,
            guard_state="ok",
            economics={"session_cost_usd": 0.84, "burn_rate_usd_per_turn": 0.11},
            routing="proxy",
            connection="api",
            cache_rule=_eng.CacheRule(
                window_seconds=1800.0,
                is_minimum=True,
                refresh_on_hit=True,
                approximate=False,
                min_prefix_tokens=_OPENAI_MIN_PREFIX,
            ),
            memory_available=True,
        )
        return sub_sample, api_sample

    if target == "antigravity":
        sub_sample = _eng.FooterInput(
            now=sample_now,
            session_id="sub94a21",
            model="gemini-3-pro",
            cwd="/workspace/tokenpak",
            git_branch="main",
            context_percent=42.0,
            context_tokens=84_000,
            context_window=200_000,
            cache_hit_percent=82.0,
            cache_touched_at=sample_now - 120.0,
            last_sent_at=sample_now - 120.0,
            clock_only=True,
            cache_saved_usd=0.22,
            cost_usd=0.95,
            daily_spent_usd=4.50,
            daily_budget_usd=25.0,
            guard_state="ok",
            economics={"session_cost_usd": 0.95, "burn_rate_usd_per_turn": 0.12},
            limits=(
                _eng.LimitWindow("5h", "5h", 26.0, sample_now + 7200.0),
                _eng.LimitWindow("7d", "7d", 14.0, sample_now + 3 * 86400.0),
            ),
            routing="proxy",
            connection="subscription",
            cache_rule=_eng.CacheRule(label="unknown"),
            memory_available=True,
        )
        api_sample = _eng.FooterInput(
            now=sample_now,
            session_id="api71c08",
            model="gemini-3-pro",
            cwd="/workspace/tokenpak",
            git_branch="main",
            context_percent=58.0,
            context_tokens=116_000,
            context_window=200_000,
            cache_hit_percent=80.0,
            cache_touched_at=sample_now - 120.0,
            last_sent_at=sample_now - 120.0,
            clock_only=True,
            cache_saved_usd=0.18,
            cost_usd=0.72,
            daily_spent_usd=6.20,
            daily_budget_usd=25.0,
            guard_state="ok",
            economics={"session_cost_usd": 0.72, "burn_rate_usd_per_turn": 0.09},
            routing="proxy",
            connection="api",
            cache_rule=_eng.CacheRule(label="unknown"),
            memory_available=True,
        )
        return sub_sample, api_sample

    if target == "gemini-cli":
        post_cutoff = sample_now >= _GEMINI_4_CACHE_CUTOFF_EPOCH
        gemini_api_rule = (
            _eng.CacheRule(
                window_seconds=300.0,
                is_minimum=True,
                refresh_on_hit=True,
                approximate=True,
                refresh_implied=True,
                min_prefix_tokens=_GEMINI_MIN_PREFIX,
            )
            if post_cutoff
            else _eng.CacheRule(label="best effort", min_prefix_tokens=_GEMINI_MIN_PREFIX)
        )
        sub_sample = _eng.FooterInput(
            now=sample_now,
            session_id="sub94a21",
            model="gemini-4-pro" if post_cutoff else "gemini-2.5-pro",
            cwd="/workspace/tokenpak",
            git_branch="main",
            context_percent=42.0,
            context_tokens=84_000,
            context_window=200_000,
            cache_hit_percent=85.0,
            cache_touched_at=sample_now - 120.0,
            last_sent_at=sample_now - 120.0,
            cache_saved_usd=0.25,
            cost_usd=0.90,
            daily_spent_usd=4.50,
            daily_budget_usd=25.0,
            guard_state="ok",
            economics={"session_cost_usd": 0.90, "burn_rate_usd_per_turn": 0.10},
            routing="proxy",
            connection="subscription",
            cache_rule=_eng.CacheRule(label="unknown", min_prefix_tokens=_GEMINI_MIN_PREFIX),
            memory_available=True,
        )
        api_sample = _eng.FooterInput(
            now=sample_now,
            session_id="api71c08",
            model="gemini-4-pro" if post_cutoff else "gemini-2.5-pro",
            cwd="/workspace/tokenpak",
            git_branch="main",
            context_percent=58.0,
            context_tokens=116_000,
            context_window=200_000,
            cache_hit_percent=88.0,
            cache_touched_at=sample_now - 60.0,
            last_sent_at=sample_now - 60.0,
            cache_ttl_seconds=300.0,
            cache_saved_usd=0.19,
            cost_usd=0.84,
            daily_spent_usd=6.20,
            daily_budget_usd=25.0,
            guard_state="ok",
            economics={"session_cost_usd": 0.84, "burn_rate_usd_per_turn": 0.11},
            routing="proxy",
            connection="api",
            cache_rule=gemini_api_rule,
            memory_available=True,
        )
        return sub_sample, api_sample

    # Claude Code (default sample): reported 1h prompt cache on Subscription,
    # and ~5m approximate API default on API key (never an OpenAI >=30m rule).
    sub_sample = _eng.FooterInput(
        now=sample_now,
        session_id="sub94a21",
        model="claude-opus-5-5",
        cwd="/workspace/tokenpak",
        git_branch="main",
        context_percent=42.0,
        context_tokens=84_000,
        context_window=200_000,
        cache_hit_percent=94.5,
        cache_touched_at=sample_now - 240.0,
        last_sent_at=sample_now - 240.0,
        cache_ttl_seconds=3600.0,
        cache_saved_usd=0.42,
        cost_usd=1.18,
        daily_spent_usd=4.50,
        daily_budget_usd=25.0,
        guard_state="ok",
        economics={"session_cost_usd": 1.18, "burn_rate_usd_per_turn": 0.14},
        limits=(
            _eng.LimitWindow("5h", "5h", 34.0, sample_now + 7200.0),
            _eng.LimitWindow("7d", "7d", 18.0, sample_now + 3 * 86400.0),
        ),
        routing="proxy",
        connection="subscription",
        prompt_cache=_eng.PromptCache(
            ttl_seconds=3600.0,
            expires_at=sample_now + 3360.0,
            warm=True,
            caching_observed=True,
        ),
        memory_available=True,
    )
    api_sample = _eng.FooterInput(
        now=sample_now,
        session_id="api71c08",
        model="claude-opus-5-5",
        cwd="/workspace/tokenpak",
        git_branch="main",
        context_percent=58.0,
        context_tokens=116_000,
        context_window=200_000,
        cache_hit_percent=88.0,
        cache_touched_at=sample_now - 60.0,
        last_sent_at=sample_now - 60.0,
        cache_ttl_seconds=300.0,
        cache_saved_usd=0.19,
        cost_usd=0.84,
        daily_spent_usd=6.20,
        daily_budget_usd=25.0,
        guard_state="ok",
        economics={"session_cost_usd": 0.84, "burn_rate_usd_per_turn": 0.11},
        routing="proxy",
        connection="api",
        cache_rule=_eng.CacheRule(
            window_seconds=300.0,
            approximate=True,
            min_prefix_tokens=_CLAUDE_MIN_PREFIX,
        ),
        memory_available=True,
    )
    return sub_sample, api_sample


def _render_picker_screen(
    state: _keys.PickerState,
    client: str | None,
    width: int,
) -> str:
    """Render the interactive picker screen (pure string, no terminal side effects)."""
    scope = f"client: {client}" if client else "global (all clients)"
    lines = [
        f"TokenPak Statusline Customizer [{scope}]",
        "Keys: Up/Down or j/k move | Space toggle | Left/Right or u/d reorder | m mode | p preset | Enter save | Esc cancel",
        "",
    ]
    for idx, wid in enumerate(state.order):
        widget = _eng.WIDGET_REGISTRY[wid]
        pointer = ">" if idx == state.cursor else " "
        mark = "x" if wid in state.enabled else " "
        mode = state.modes.get(wid, widget.mode) if widget.can_alert else _eng.ALWAYS
        mode_tag = f"[{mode:6s}]"
        lines.append(f" {pointer} [{mark}] {wid:16s} {mode_tag} {widget.description}")

    active = tuple(state.active_items())
    layout = _eng.FooterLayout(rows=(active,) if active else (), modes=state.active_modes())
    sub_sample, api_sample = _sample_inputs(client)
    sub_preview = _eng.render_text(_eng.build_footer_model(sub_sample, layout, width), width)
    api_preview = _eng.render_text(_eng.build_footer_model(api_sample, layout, width), width)
    sample_label = client or "claude"
    lines.extend(
        [
            "",
            f"Preview ({sample_label} Sub, {width} cols): {sub_preview or '(empty)'}",
            f"Preview ({sample_label} API, {width} cols): {api_preview or '(empty)'}",
        ]
    )
    if state.status_note:
        lines.append(f"Note: {state.status_note}")
    return "\n".join(lines)


def _run_interactive_picker(
    client: str | None,
    width: int = 120,
    read_action: Callable[[], str] | None = None,
    out: Any = None,
) -> int:
    """Run the interactive statusline picker loop; save only on Enter after changes."""
    if width <= 0:
        print("Error: --width must be a positive integer.", file=sys.stderr)
        return 2
    stream = sys.stdout if out is None else out
    reader = _keys.read_key_action if read_action is None else read_action
    # Initialize picker from file state of the exact target scope (ignoring env
    # overrides and never inheriting clients.claude into global scope).
    layout = _resolve_scope_layout(client, include_env=False)
    can_alert = {wid: w.can_alert for wid, w in _eng.WIDGET_REGISTRY.items()}
    default_modes = {wid: w.mode for wid, w in _eng.WIDGET_REGISTRY.items()}
    state = _keys.make_picker_state(
        all_widget_ids=_eng.WIDGET_REGISTRY.keys(),
        enabled_items=layout.items,
        modes=layout.modes,
        can_alert=can_alert,
        presets=_cfg.PRESETS,
        default_modes=default_modes,
    )

    while not state.saved and not state.cancelled:
        if stream.isatty():
            stream.write("\033[2J\033[H")
        stream.write(_render_picker_screen(state, client, width) + "\n")
        stream.flush()
        action = reader()
        _keys.apply_action(state, action)

    if state.cancelled:
        print("Cancelled; no changes written.")
        return 0

    if not state.modified:
        print("No changes made; footer.json left unchanged.")
        return 0

    def _mutate(data: dict[str, Any]) -> None:
        table = _target_table(data, client)
        table["items"] = state.active_items()
        table.pop("preset", None)
        modes = state.active_modes()
        if modes:
            table["modes"] = modes
        else:
            table.pop("modes", None)

    try:
        path = _cfg.edit_config(_mutate)
    except _cfg.FooterConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    _warn_env_overrides()
    print(f"Saved {_scope_label(client)} statusline configuration to {path}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    client = _normalize_client(getattr(args, "client", None))
    if client == "__INVALID__":
        return 2
    layout = _resolve_scope_layout(client, include_env=True)
    enabled_order = {wid: idx for idx, wid in enumerate(layout.items)}
    rows = []
    for wid, widget in _eng.WIDGET_REGISTRY.items():
        enabled = wid in enabled_order
        mode = layout.modes.get(wid, widget.mode) if widget.can_alert else _eng.ALWAYS
        rows.append(
            {
                "id": wid,
                "description": widget.description,
                "enabled": enabled,
                "order": enabled_order.get(wid),
                "mode": mode,
                "can_alert": widget.can_alert,
            }
        )
    payload = {
        "client": client,
        "scope": client or "global",
        "source": layout.source,
        "config_path": str(_cfg.config_path()) if _cfg.config_path() is not None else None,
        "presets": list(_cfg.PRESETS.keys()),
        "widgets": rows,
    }
    if getattr(args, "as_json", False):
        print(json.dumps(payload, indent=2))
        return 0

    print(f"Statusline widgets ({payload['scope']}, source: {layout.source})")
    for row in rows:
        mark = "on " if row["enabled"] else "off"
        ord_str = f"#{row['order'] + 1:<2d}" if row["order"] is not None else "   "
        print(f"  [{mark}] {ord_str} {row['id']:16s} ({row['mode']:6s})  {row['description']}")
    print(f"\nPresets: {', '.join(_cfg.PRESETS.keys())}")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    client = _normalize_client(getattr(args, "client", None))
    if client == "__INVALID__":
        return 2
    width = getattr(args, "width", 120)
    if width is not None and width <= 0:
        print("Error: --width must be a positive integer.", file=sys.stderr)
        return 2
    layout = _resolve_scope_layout(client, include_env=True)
    sample_client = client or "claude"
    sub_sample, api_sample = _sample_inputs(sample_client)
    sub_line = _eng.render_text(_eng.build_footer_model(sub_sample, layout, width), width)
    api_line = _eng.render_text(_eng.build_footer_model(api_sample, layout, width), width)
    scope = client or f"global ({sample_client} sample)"
    print(f"Scope: {scope} (source: {layout.source}, width: {width})")
    print(f"Subscription sample: {sub_line or '(empty)'}")
    print(f"API sample:          {api_line or '(empty)'}")
    return 0


def _cmd_enable(args: argparse.Namespace) -> int:
    client = _normalize_client(getattr(args, "client", None))
    if client == "__INVALID__":
        return 2
    ids = _expand_and_validate_ids(list(args.widgets))
    if ids is None:
        return 2
    mode = getattr(args, "mode", None)
    if mode is not None and mode not in _VALID_MODES:
        print(f"Invalid mode '{mode}'. Valid modes: always, alert.", file=sys.stderr)
        return 2
    if mode == _eng.ALERT:
        non_alert = [wid for wid in ids if not _eng.WIDGET_REGISTRY[wid].can_alert]
        if non_alert:
            print(
                f"Widget(s) do not support 'alert' mode: {', '.join(non_alert)}.",
                file=sys.stderr,
            )
            return 2

    def _mutate(data: dict[str, Any]) -> None:
        items = _current_items_for_edit(data, client)
        for wid in ids:
            if wid not in items:
                items.append(wid)
        table = _target_table(data, client)
        table["items"] = items
        table.pop("preset", None)
        if mode is not None:
            where = f"clients.{client}." if client else ""
            modes = _read_modes_dict(table, where)
            for wid in ids:
                modes[wid] = mode
            table["modes"] = modes

    try:
        path = _cfg.edit_config(_mutate)
    except _cfg.FooterConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    _warn_env_overrides()
    print(f"Enabled {', '.join(ids)} ({_scope_label(client)}) in {path}")
    return 0


def _cmd_disable(args: argparse.Namespace) -> int:
    client = _normalize_client(getattr(args, "client", None))
    if client == "__INVALID__":
        return 2
    ids = _expand_and_validate_ids(list(args.widgets))
    if ids is None:
        return 2
    drop = set(ids)

    def _mutate(data: dict[str, Any]) -> None:
        items = [wid for wid in _current_items_for_edit(data, client) if wid not in drop]
        table = _target_table(data, client)
        table["items"] = items
        table.pop("preset", None)

    try:
        path = _cfg.edit_config(_mutate)
    except _cfg.FooterConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    _warn_env_overrides()
    print(f"Disabled {', '.join(ids)} ({_scope_label(client)}) in {path}")
    return 0


def _cmd_mode(args: argparse.Namespace) -> int:
    client = _normalize_client(getattr(args, "client", None))
    if client == "__INVALID__":
        return 2
    ids = _expand_and_validate_ids([args.widget])
    if ids is None:
        return 2
    mode = (args.mode or "").strip().lower()
    if mode not in _VALID_MODES:
        print(f"Invalid mode '{args.mode}'. Valid modes: always, alert.", file=sys.stderr)
        return 2
    if mode == _eng.ALERT:
        non_alert = [wid for wid in ids if not _eng.WIDGET_REGISTRY[wid].can_alert]
        if non_alert:
            print(
                f"Widget(s) do not support 'alert' mode: {', '.join(non_alert)}.",
                file=sys.stderr,
            )
            return 2

    def _mutate(data: dict[str, Any]) -> None:
        table = _target_table(data, client)
        where = f"clients.{client}." if client else ""
        modes = _read_modes_dict(table, where)
        for wid in ids:
            modes[wid] = mode
        table["modes"] = modes

    try:
        path = _cfg.edit_config(_mutate)
    except _cfg.FooterConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    _warn_env_overrides()
    print(f"Set mode for {', '.join(ids)} to '{mode}' ({_scope_label(client)}) in {path}")
    return 0


def _cmd_order(args: argparse.Namespace) -> int:
    client = _normalize_client(getattr(args, "client", None))
    if client == "__INVALID__":
        return 2
    ids = _expand_and_validate_ids([args.widgets])
    if ids is None:
        return 2

    def _mutate(data: dict[str, Any]) -> None:
        table = _target_table(data, client)
        table["items"] = ids
        table.pop("preset", None)

    try:
        path = _cfg.edit_config(_mutate)
    except _cfg.FooterConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    _warn_env_overrides()
    print(f"Set enabled widgets to {', '.join(ids)} ({_scope_label(client)}) in {path}")
    return 0


def _cmd_preset(args: argparse.Namespace) -> int:
    client = _normalize_client(getattr(args, "client", None))
    if client == "__INVALID__":
        return 2
    name = (args.name or "").strip().lower()
    if name not in _cfg.PRESETS:
        print(
            f"Unknown preset '{args.name}'. Valid presets: {', '.join(_cfg.PRESETS.keys())}.",
            file=sys.stderr,
        )
        return 2

    def _mutate(data: dict[str, Any]) -> None:
        table = _target_table(data, client)
        table["preset"] = name
        table.pop("items", None)

    try:
        path = _cfg.edit_config(_mutate)
    except _cfg.FooterConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    _warn_env_overrides()
    print(f"Set preset '{name}' ({_scope_label(client)}) in {path}")
    return 0


def _cmd_reset(args: argparse.Namespace) -> int:
    client = _normalize_client(getattr(args, "client", None))
    if client == "__INVALID__":
        return 2

    def _mutate(data: dict[str, Any]) -> None:
        if client is None:
            data.pop("items", None)
            data.pop("preset", None)
            data.pop("modes", None)
            data.pop("rows", None)
            data.pop("clients", None)
        else:
            clients = data.get("clients")
            if isinstance(clients, dict):
                for alias in _client_aliases(client):
                    clients.pop(alias, None)
                if not clients:
                    data.pop("clients", None)

    try:
        path = _cfg.edit_config(_mutate)
    except _cfg.FooterConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    _warn_env_overrides()
    print(f"Reset {_scope_label(client)} statusline configuration in {path}")
    return 0


def _cmd_statusline(args: argparse.Namespace) -> int:
    action = getattr(args, "statusline_action", None)
    if action is None:
        client = _normalize_client(getattr(args, "client", None))
        if client == "__INVALID__":
            return 2
        width = getattr(args, "width", 120)
        if width is not None and width <= 0:
            print("Error: --width must be a positive integer.", file=sys.stderr)
            return 2
        if _interactive_menu_allowed():
            return _run_interactive_picker(client, width=width)
        # Deterministic non-TTY summary with zero writes.
        layout = _resolve_scope_layout(client, include_env=True)
        print(f"TokenPak statusline ({client or 'global'}, source: {layout.source})")
        print(f"Enabled ({len(layout.items)}): {', '.join(layout.items) or '(none)'}")
        print(
            "Subcommands: list | show | enable <id...> | disable <id...> | "
            "mode <id> always|alert | order <id1,id2,...> | "
            f"preset {'|'.join(_cfg.PRESETS.keys())} | reset"
        )
        return 0

    handlers = {
        "list": _cmd_list,
        "show": _cmd_show,
        "enable": _cmd_enable,
        "disable": _cmd_disable,
        "mode": _cmd_mode,
        "order": _cmd_order,
        "preset": _cmd_preset,
        "reset": _cmd_reset,
    }
    handler = handlers.get(action)
    if handler is None:
        print(f"Unknown statusline action: {action}", file=sys.stderr)
        return 2
    return handler(args)


def _add_client_arg(parser: argparse.ArgumentParser, *, suppress_default: bool = False) -> None:
    kwargs: dict[str, Any] = {
        "help": "Target client override (claude, codex, antigravity, gemini, gemini-cli)",
    }
    kwargs["default"] = argparse.SUPPRESS if suppress_default else None
    parser.add_argument("--client", **kwargs)


def build_statusline_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register ``tokenpak statusline`` and its subcommands on the root CLI parser."""
    p = subparsers.add_parser(
        "statusline",
        help="Customize companion footer widgets, ordering, modes, and presets",
    )
    _add_client_arg(p, suppress_default=False)
    p.add_argument(
        "--width",
        type=int,
        default=120,
        help="Preview width in columns for interactive or show output",
    )
    p.set_defaults(func=_cmd_statusline, statusline_action=None)

    sp = p.add_subparsers(dest="statusline_action", required=False)

    p_list = sp.add_parser("list", help="List available footer widgets and active state")
    _add_client_arg(p_list, suppress_default=True)
    p_list.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    p_list.set_defaults(func=_cmd_list)

    p_show = sp.add_parser(
        "show",
        help="Preview current layout with isolated Subscription and API samples",
    )
    _add_client_arg(p_show, suppress_default=True)
    p_show.add_argument(
        "--width",
        type=int,
        default=argparse.SUPPRESS,
        help="Preview width in columns",
    )
    p_show.set_defaults(func=_cmd_show)

    p_enable = sp.add_parser("enable", help="Enable one or more footer widgets")
    p_enable.add_argument("widgets", nargs="+", help="Widget ID(s) or group name")
    p_enable.add_argument("--mode", choices=["always", "alert"], default=None)
    _add_client_arg(p_enable, suppress_default=True)
    p_enable.set_defaults(func=_cmd_enable)

    p_disable = sp.add_parser("disable", help="Disable one or more footer widgets")
    p_disable.add_argument("widgets", nargs="+", help="Widget ID(s) or group name")
    _add_client_arg(p_disable, suppress_default=True)
    p_disable.set_defaults(func=_cmd_disable)

    p_mode = sp.add_parser("mode", help="Set display mode (always|alert) for a widget")
    p_mode.add_argument("widget", help="Widget ID or group name")
    p_mode.add_argument("mode", choices=["always", "alert"], help="Display mode")
    _add_client_arg(p_mode, suppress_default=True)
    p_mode.set_defaults(func=_cmd_mode)

    p_order = sp.add_parser(
        "order",
        help="Replace enabled widget list with an explicit comma-separated order (omitted widgets are disabled)",
    )
    p_order.add_argument("widgets", help="Comma-separated widget IDs (e.g. context,cache-ttl)")
    _add_client_arg(p_order, suppress_default=True)
    p_order.set_defaults(func=_cmd_order)

    p_preset = sp.add_parser("preset", help="Apply a built-in footer preset")
    p_preset.add_argument("name", help="Preset name (minimal, balanced, economics, all)")
    _add_client_arg(p_preset, suppress_default=True)
    p_preset.set_defaults(func=_cmd_preset)

    p_reset = sp.add_parser("reset", help="Reset footer customization to defaults")
    _add_client_arg(p_reset, suppress_default=True)
    p_reset.set_defaults(func=_cmd_reset)

    return p

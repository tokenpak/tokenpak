# SPDX-License-Identifier: Apache-2.0
"""Shared terminal UI formatting and live split-pane HUD helpers for TokenPak CLI.

Design invariants:
  - Pure standard library (zero extra dependencies, fast CLI startup).
  - Respects ``NO_COLOR``, ``TERM=dumb``, and non-TTY stdout (pipes & ``--json``
    never receive ANSI escapes).
  - Legacy-encoding safe: falls back from Unicode box-drawing/glyphs to plain
    ASCII on non-UTF-8 terminals (e.g. Windows cp1252).
"""

from __future__ import annotations

import codecs
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Sequence

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_CODES: dict[str, str] = {
    "reset": "\x1b[0m",
    "bold": "\x1b[1m",
    "dim": "\x1b[2m",
    "accent": "\x1b[36m",
    "ok": "\x1b[32m",
    "warn": "\x1b[33m",
    "danger": "\x1b[31m",
    "bold_ok": "\x1b[1;32m",
    "bold_warn": "\x1b[1;33m",
    "bold_danger": "\x1b[1;31m",
    "bold_accent": "\x1b[1;36m",
}


def color_enabled(stream: Any = None) -> bool:
    """Return True only when *stream* is an interactive color-capable TTY."""
    out = stream if stream is not None else sys.stdout
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    try:
        return bool(out.isatty())
    except Exception:
        return False


def unicode_safe(stream: Any = None) -> bool:
    """Return True when *stream* can encode UTF-8 box-drawing characters."""
    out = stream if stream is not None else sys.stdout
    enc = (getattr(out, "encoding", None) or "").lower().replace("_", "-")
    return "utf" in enc


_PLAIN_GLYPHS = str.maketrans(
    {
        "─": "-",
        "│": "|",
        "┌": "+",
        "┐": "+",
        "└": "+",
        "┘": "+",
        "├": "+",
        "┤": "+",
        "→": "->",
        "⚡": "*",
        "ℹ": "i",
        "✖": "x",
        "💰": "$",
        "✓": "OK",
        "✗": "x",
        "⚠": "!",
        "✅": "OK",
        "❌": "x",
        "⬜": "-",
        "🔁": "-",
        "✂": "-",
        "\ufe0f": "",
        "•": "*",
        "·": "-",
        "—": "-",
        "…": "...",
    }
)


def console_text(text: str) -> str:
    """Keep readable Unicode intact, substituting glyphs only when needed."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        return text.translate(_PLAIN_GLYPHS).encode(encoding, "backslashreplace").decode(encoding)
    return text


def utf8_argument(value: str) -> str:
    """Accept a command-line filter only if UTF-8 can encode it.

    A lone surrogate reaches ``sys.argv`` from bytes the platform cannot
    decode. No stored request can match it, and SQLite cannot bind it.
    """
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        import argparse

        raise argparse.ArgumentTypeError("expected UTF-8 text") from None
    return value


def _plain_text_error(error: UnicodeError) -> tuple[str, int]:
    if not isinstance(error, UnicodeEncodeError):
        raise error
    missing = error.object[error.start : error.end]
    plain = missing.translate(_PLAIN_GLYPHS).encode("ascii", "backslashreplace")
    return plain.decode("ascii"), error.end


@contextmanager
def console_output(*, machine: bool) -> Iterator[None]:
    """Keep human-readable CLI output usable on legacy pipes and consoles.

    Only change a strict, non-Unicode standard stream for the lifetime of the
    command. Never re-encode structured data, redirected buffers or raw bytes.
    """
    out = sys.stdout
    if (
        machine
        or not isinstance(out, io.TextIOWrapper)
        or unicode_safe(out)
        or out.errors != "strict"
    ):
        yield
        return
    codecs.register_error("tokenpak_console", _plain_text_error)
    out.reconfigure(errors="tokenpak_console")
    try:
        yield
    finally:
        if not out.closed:
            out.reconfigure(errors="strict")


def visible_len(text: str) -> int:
    """Display length of *text* ignoring ANSI escape sequences."""
    return len(_ANSI_RE.sub("", text))


def style(text: str, role: str, *, use_color: bool | None = None) -> str:
    """Wrap *text* in an ANSI role sequence when color is enabled."""
    enabled = color_enabled() if use_color is None else use_color
    if not enabled or role not in _CODES:
        return text
    return f"{_CODES[role]}{text}{_CODES['reset']}"


def badge(label: str, role: str = "accent", *, use_color: bool | None = None) -> str:
    """Render a compact uppercase status pill like ``[REROUTE]``."""
    return style(
        f"[{label}]", f"bold_{role}" if f"bold_{role}" in _CODES else role, use_color=use_color
    )


def fmt_usd(value: float, *, signed: bool = False, exact: bool = False) -> str:
    """Format USD cleanly with thousands commas and no awkward space after ``$``."""
    v = float(value or 0.0)
    sign = ""
    if signed:
        sign = "+" if v > 0 else ("-" if v < 0 else "")
    elif v < 0:
        sign = "-"
    mag = abs(v)
    if exact or (0.0 < mag < 0.01):
        return f"{sign}${mag:,.4f}"
    return f"{sign}${mag:,.2f}"


def fmt_tokens(n: int | float) -> str:
    """Compact human token count (e.g. ``1.2M``, ``36.5k``, ``840``)."""
    v = float(n or 0)
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    if v >= 10_000:
        return f"{v / 1_000:.1f}k"
    return f"{int(round(v)):,}"


def section_header(title: str, subtitle: str = "", *, width: int = 68) -> list[str]:
    """Return a clean two-line header with ASCII fallback on legacy encodings."""
    use_color = color_enabled()
    rule_ch = "─" if unicode_safe() else "-"
    head = style(title, "bold", use_color=use_color)
    if subtitle:
        head = f"{head}  {style(subtitle, 'dim', use_color=use_color)}"
    return [head, style(rule_ch * width, "dim", use_color=use_color)]


def render_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    alignments: Sequence[str] | None = None,
    indent: int = 2,
) -> list[str]:
    """Render a cleanly aligned table that preserves ANSI styling inside cells."""
    use_color = color_enabled()
    rule_ch = "─" if unicode_safe() else "-"
    ncols = len(headers)
    align = list(alignments) if alignments else ["l"] * ncols
    widths = [visible_len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row[:ncols]):
            widths[i] = max(widths[i], visible_len(str(cell)))

    def _pad(text: str, w: int, mode: str) -> str:
        gap = max(0, w - visible_len(text))
        return (" " * gap + text) if mode == "r" else (text + " " * gap)

    pad_prefix = " " * indent
    hdr_cells = [
        style(_pad(h, widths[i], align[i]), "dim", use_color=use_color)
        for i, h in enumerate(headers)
    ]
    out = [
        pad_prefix + "  ".join(hdr_cells),
        pad_prefix + style(rule_ch * (sum(widths) + 2 * (ncols - 1)), "dim", use_color=use_color),
    ]
    for row in rows:
        cells = [
            _pad(str(row[i]) if i < len(row) else "", widths[i], align[i]) for i in range(ncols)
        ]
        out.append(pad_prefix + "  ".join(cells))
    return out


def next_steps(items: Sequence[tuple[str, str]], *, title: str = "Next steps:") -> list[str]:
    """Render consistent, actionable next-command hints at the bottom of CLI views."""
    if not items:
        return []
    use_color = color_enabled()
    arrow = "→" if unicode_safe() else "->"
    max_cmd = max(len(cmd) for cmd, _ in items)
    lines = ["", style(title, "dim", use_color=use_color)]
    for cmd, desc in items:
        lines.append(
            f"  {style(cmd.ljust(max_cmd), 'accent', use_color=use_color)}  "
            f"{style(arrow, 'dim', use_color=use_color)} {desc}"
        )
    return lines


def _fetch_json(
    url: str, *, method: str = "GET", body: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    data = json.dumps(dict(body)).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    token = os.environ.get("TOKENPAK_PROXY_AUTH_TOKEN", "").strip()
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def render_watch_frame(
    proxy_url: str,
    *,
    session_id: str = "",
    use_color: bool | None = None,
) -> str:
    """Build one compact TIP Control-Plane HUD frame for ``tokenpak status --watch``."""
    base = proxy_url.rstrip("/")
    health = _fetch_json(f"{base}/health")
    col = color_enabled() if use_color is None else use_color
    rule_ch = "─" if unicode_safe() else "-"
    ts = time.strftime("%H:%M:%S")

    if health is None:
        lines = [
            f"{style('TokenPak TIP HUD', 'bold', use_color=col)}  {badge('OFFLINE', 'danger', use_color=col)}  {style(ts, 'dim', use_color=col)}",
            style(rule_ch * 60, "dim", use_color=col),
            f"  Proxy unreachable at {base}",
            f"  Start it with: {style('tokenpak start', 'accent', use_color=col)}",
        ]
        return "\n".join(lines)

    status_label = str(health.get("status", "ok")).upper()
    status_role = (
        "ok" if status_label == "OK" else ("warn" if status_label == "DEGRADED" else "danger")
    )

    econ = (
        _fetch_json(
            f"{base}/v1/messages/session-economics",
            method="POST",
            body={"session_id": session_id} if session_id else {},
        )
        or {}
    )
    audit = _fetch_json(f"{base}/v1/cache-audit?hours=24")
    if audit is None:
        try:
            from tokenpak import _paths as _tp_paths
            from tokenpak.proxy.cache_audit import run_cache_audit

            db = _tp_paths.monitor_db()
            audit = run_cache_audit(db, hours=24) if db is not None else {}
        except Exception:
            audit = {}
    handoffs = _fetch_json(f"{base}/v1/paks/handoffs?limit=3") or {}

    summary = audit.get("summary") or {}
    hit_rate = float(summary.get("cache_hit_rate") or 0.0)
    net_cache = float(summary.get("net_cache_savings_usd") or 0.0)
    reqs_24h = int(summary.get("requests") or 0)
    hit_role = "ok" if hit_rate >= 0.75 else ("warn" if hit_rate >= 0.4 else "danger")

    spent = econ.get("spent") or {}
    guard = econ.get("guard") or {}
    sess_usd = float(spent.get("cost_usd") or 0.0)
    sess_turns = int(spent.get("turns") or 0)
    guard_state = str(guard.get("state") or "ok").upper()
    guard_role = (
        "ok"
        if guard_state in ("OK", "ALLOW", "ACTIVE")
        else ("warn" if "WARN" in guard_state else "danger")
    )

    handoff_cnt = int(handoffs.get("count") or 0)
    in_flight = int(health.get("in_flight_requests") or 0)
    inv_list = audit.get("invalidations") or []
    top_inv = inv_list[0]["event_type"] if inv_list else "none"
    reuse = summary.get("cache_read_share")
    reuse_label = (
        f" · {reuse:.1%} input reused"
        if isinstance(reuse, (int, float)) and not isinstance(reuse, bool) and 0 <= reuse <= 1
        else ""
    )
    cache_status = (
        f"{style(f'{hit_rate * 100:.1f}% hit', f'bold_{hit_role}', use_color=col)}{reuse_label}  "
        f"({reqs_24h:,} reqs/24h · {fmt_usd(net_cache)} net saved)"
        if reqs_24h
        else "No requests in 24h"
        if summary.get("requests") == 0
        else "Unavailable"
    )

    lines = [
        f"{style('TokenPak TIP HUD', 'bold', use_color=col)}  {badge(status_label, status_role, use_color=col)}  "
        f"{style(f'{base} · {ts}', 'dim', use_color=col)}",
        style(rule_ch * 64, "dim", use_color=col),
        f"  Spend Guard    {badge(guard_state, guard_role, use_color=col)}  "
        f"session {fmt_usd(sess_usd)} ({sess_turns} turns) · in-flight {in_flight}",
        f"  Prompt Cache   {cache_status}",
        f"  Invalidations  top cause: {style(top_inv, 'warn' if inv_list else 'dim', use_color=col)}  "
        f"· saved Handoff Paks: {handoff_cnt}",
        style(rule_ch * 64, "dim", use_color=col),
        style(
            "  Ctrl-C to exit · tokenpak reroute status · tokenpak cache-audit",
            "dim",
            use_color=col,
        ),
    ]
    return console_text("\n".join(lines))


def run_status_watch(
    proxy_url: str,
    *,
    session_id: str = "",
    interval: float = 2.0,
    once: bool = False,
) -> None:
    """Continuously refresh the compact TIP Control-Plane HUD until Ctrl-C."""
    is_tty = color_enabled()
    step = max(0.5, float(interval))
    try:
        while True:
            frame = render_watch_frame(proxy_url, session_id=session_id, use_color=is_tty)
            if is_tty and not once:
                sys.stdout.write("\x1b[2J\x1b[H" + frame + "\n")
                sys.stdout.flush()
            else:
                print(frame, flush=True)
            if once:
                return
            time.sleep(step)
    except KeyboardInterrupt:
        return

"""Local request receipts for the CLI and the legacy Click proxy client."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from tokenpak import _json_output, _paths
from tokenpak.cli._ui import console_text, fmt_usd
from tokenpak.cli.exit_codes import EXIT_FAILURE, EXIT_NO_DATA, EXIT_OK
from tokenpak.proxy._monitor_usage import (
    REMOVED_COLUMNS,
    USAGE_COLUMNS,
    count,
    estimated_cost,
    history_db,
    measurement,
    metadata_rows,
    recorded_usage,
    removed_tokens,
)
from tokenpak.telemetry._sqlite_uri import readonly_uri

__all__ = ["HAS_CLICK", "run", "run_last"]

_RECEIPT_COLUMNS = (
    "id",
    "timestamp",
    "status_code",
    "model",
    "latency_ms",
    "ttfb_ms",
    "estimated_cost",
    "cost_basis",
    *REMOVED_COLUMNS,
    *USAGE_COLUMNS,
)


def _label(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return "".join(c if c.isprintable() else "?" for c in value)
    return None


def _receipt(row: dict[str, Any], verbose: bool) -> dict[str, Any]:
    usage = recorded_usage(row)
    status = count(row.get("status_code"))
    basis = _label(row.get("cost_basis"))
    result = {
        "id": count(row.get("id")),
        "timestamp": _label(row.get("timestamp")),
        "model": _label(row.get("model")),
        "status_code": status if status is not None and 100 <= status <= 599 else None,
        "input_tokens": usage.input_tokens,
        "input_source": usage.input_source,
        "output_tokens": usage.output_tokens,
        "output_source": usage.output_source,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_creation_tokens": usage.cache_creation_tokens,
        "compressed_tokens": removed_tokens(row),
        "latency_ms": measurement(row.get("latency_ms")),
        "ttfb_ms": measurement(row.get("ttfb_ms")),
        "estimated_cost_usd": estimated_cost(row),
        "cost_basis": basis,
    }
    if verbose:
        result["session_id"] = _label(row.get("session_id"))
        result["provider"] = _label(row.get("provider_usage_provider"))
    return result


def _recent(path: Path, args: argparse.Namespace) -> list[dict[str, Any]]:
    # Select metadata only, even on installations with request-body logging.
    uri = readonly_uri(path)
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        allowed = _RECEIPT_COLUMNS + (("session_id",) if args.verbose else ())
        rows = metadata_rows(
            conn, "requests", allowed, model=args.model, session_id=args.session, latest=args.limit
        )
        return [_receipt(dict(row), args.verbose) for row in rows]


def _render(r: dict[str, Any], *, one_line: bool, verbose: bool) -> str:
    def number(key: str, unit: str = "") -> str:
        value = r[key]
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return "n/a" if value is None else f"{value:,}{unit}"

    cost = r["estimated_cost_usd"]
    estimate = fmt_usd(cost) if cost is not None else "n/a"
    model = r["model"] or "unknown model"
    title = f"{model}  |  HTTP {number('status_code')}  |  {number('latency_ms', ' ms')}"
    if one_line:
        details = (
            f"  |  {r['provider'] or 'n/a'}  |  session {r['session_id'] or 'n/a'}"
            if verbose
            else ""
        )
        return (
            f"{title}  |  {number('input_tokens')} in / {number('output_tokens')} out"
            f"  |  {number('cache_read_tokens')} cache read  |  est. {estimate}{details}"
        )
    lines = [
        f"#{number('id')}  {r['timestamp'] or 'unknown time'}  |  {title}",
        f"  Tokens       {number('input_tokens')} in ({r['input_source']})"
        f"  /  {number('output_tokens')} out ({r['output_source']})",
        f"  Cache        {number('cache_read_tokens')} read  /  {number('cache_creation_tokens')} written",
        f"  Compression  {number('compressed_tokens')} tokens removed",
        f"  First byte   {number('ttfb_ms', ' ms')}  |  Est. cost  {estimate}",
    ]
    if verbose:
        lines.append(
            f"  Provider     {r['provider'] or 'n/a'}  |  Cost basis  {r['cost_basis'] or 'n/a'}"
        )
        lines.append(f"  Session      {r['session_id'] or 'n/a'}")
    return "\n".join(lines)


def run_last(args: argparse.Namespace) -> int:
    """Read the local monitor without starting the proxy or contacting a provider."""
    receipts: list[dict[str, Any]] = []
    try:
        # A path the user selected must exist. A default ledger that exists
        # but cannot be read is an error too. Only an absent one is no data.
        path = (
            Path(args.monitor_db).expanduser()
            if args.monitor_db is not None
            else history_db(_paths.monitor_db())
        )
        if path is not None:
            receipts = _recent(path, args)
    except (OSError, RuntimeError, sqlite3.Error, ValueError):
        message = (
            "Cannot read request history. Check --db, file permissions and database availability."
        )
        state, code = "error", EXIT_FAILURE
    else:
        if receipts:
            message, state, code = "", "ok", EXIT_OK
        elif path is not None and (args.session is not None or args.model is not None):
            message = "No matching requests. Try tokenpak last without filters."
            state, code = "no_data", EXIT_NO_DATA
        else:
            message = "No requests recorded yet. Run tokenpak serve, then send a request through the proxy."
            state, code = "no_data", EXIT_NO_DATA

    if args.json:
        print(
            json.dumps({"state": state, "requests": receipts, "message": message}, allow_nan=False)
        )
    elif message:
        print(message, file=sys.stderr if code == EXIT_FAILURE else sys.stdout)
    else:
        separator = "\n" if args.one_line else "\n\n"
        print(
            console_text(
                separator.join(
                    _render(r, one_line=args.one_line, verbose=args.verbose) for r in receipts
                )
            )
        )
    return code


try:
    import click

    HAS_CLICK = True
except ImportError:
    HAS_CLICK = False


def run(
    proxy_base: str = "http://127.0.0.1:8766",
    oneline: bool = False,
    json_output: bool = False,
    no_session: bool = False,
) -> None:
    """Print last request stats to stdout."""
    import urllib.request

    SEP = "────────────────────────"

    try:
        with urllib.request.urlopen(f"{proxy_base}/stats/last", timeout=5) as r:
            data = json.loads(r.read())
    except Exception:
        print(f"✖ Proxy unreachable at {proxy_base}")
        sys.exit(1)

    request = data.get("request")
    session = data.get("session", {})

    if json_output:
        print(_json_output.dumps(data, indent=2))
        return

    if not request:
        print("⚠ No requests captured yet")
        return

    tokens_saved = request.get("tokens_saved", 0)
    percent_saved = request.get("percent_saved", 0)
    cost_saved = request.get("cost_saved", 0)
    request_id = request.get("request_id", "unknown")
    timestamp = request.get("timestamp", "")

    if oneline:
        # Format: ⚡ TokenPak: -312 tokens (18%) | $0.003 saved | Session: $1.24 total
        if tokens_saved == 0:
            footer = "⚡ TokenPak: 0 tokens saved"
        else:
            footer = f"⚡ TokenPak: -{tokens_saved:,} tokens ({percent_saved:.0f}%) | ${cost_saved:.3f} saved"

        if not no_session and session:
            session_total = session.get("session_total_cost_saved", 0)
            footer += f" | Session: ${session_total:.2f} total"

        print(footer)
        return

    # Full format
    print("TOKENPAK  |  Last Request")
    print(f"{SEP}")
    print()
    print(f"Request ID:              {request_id}")
    if timestamp:
        # Parse ISO timestamp for display
        try:
            dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            print(f"Time:                    {dt.strftime('%H:%M:%S')}")
        except Exception:
            print(f"Time:                    {timestamp}")
    print()

    # Tokens section
    input_raw = request.get("input_tokens_raw", 0)
    input_sent = request.get("input_tokens_sent", 0)

    print("Tokens:")
    print(f"  Raw Input:             {input_raw:,}")
    print(f"  Sent:                  {input_sent:,}")
    print(f"  Saved:                 {tokens_saved:,} ({percent_saved:.1f}%)")
    print()

    # Cost section
    print("Cost:")
    print(f"  This Request:          ${cost_saved:.3f} saved")

    if session:
        session_total = session.get("session_total_cost_saved", 0)
        print(f"  Session Total:         ${session_total:.2f} saved")

    print()

    # Session stats
    if session and not no_session:
        requests = session.get("session_requests", 0)
        print(f"Requests This Session:   {requests}")


if HAS_CLICK:
    import click

    __all__.append("last_cmd")

    @click.command("last")
    @click.option("--proxy", default="http://127.0.0.1:8766", envvar="TOKENPAK_PROXY_URL")
    @click.option("--oneline", is_flag=True, help="Output single-line footer format")
    @click.option("--json", "json_output", is_flag=True, help="Output raw JSON")
    @click.option("--no-session", is_flag=True, help="Omit session totals")
    def last_cmd(proxy: str, oneline: bool, json_output: bool, no_session: bool) -> None:
        """Show last request stats with compression/cost savings.

        Default shows detailed breakdown. Use --oneline for single-line footer.
        """
        run(proxy_base=proxy, oneline=oneline, json_output=json_output, no_session=no_session)

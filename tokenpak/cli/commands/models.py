# SPDX-License-Identifier: Apache-2.0
"""Per-model reporting over successful requests from the local monitor."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tokenpak.cli._ui import console_text, fmt_usd, render_table
from tokenpak.proxy._monitor_usage import (
    USAGE_COLUMNS,
    InputMix,
    Usage,
    count,
    estimated_cost,
    history_db,
    measurement,
    metadata_rows,
    recorded_usage,
)
from tokenpak.telemetry._sqlite_uri import readonly_uri
from tokenpak.telemetry.query_dsl import _date_window

__all__ = ["run_models"]

_COLUMNS = (
    "model",
    "status_code",
    "compressed_tokens",
    "estimated_cost",
    "cost_basis",
    "latency_ms",
    *USAGE_COLUMNS,
)


def _add(total: int | None, amount: int | None) -> int | None:
    return None if total is None or amount is None else total + amount


@dataclass
class _Totals:
    model: str
    requests: int = 0
    input_tokens: int | None = 0
    output_tokens: int | None = 0
    compressed: int | None = 0
    cache_read: int | None = 0
    cost: float | None = 0.0
    avg_latency: float = 0.0
    latency_samples: int = 0
    mix: InputMix = field(default_factory=InputMix)

    def add(self, row: dict[str, Any], usage: Usage) -> None:
        self.requests += 1
        self.input_tokens = _add(self.input_tokens, usage.input_tokens)
        self.output_tokens = _add(self.output_tokens, usage.output_tokens)
        self.compressed = _add(self.compressed, count(row.get("compressed_tokens")))
        self.cache_read = _add(self.cache_read, usage.cache_read_tokens)
        # An unknown cost on any one request makes the total unknown.
        amount = estimated_cost(row)
        if amount is None or self.cost is None or not math.isfinite(self.cost + amount):
            self.cost = None
        else:
            self.cost += amount
        latency = measurement(row.get("latency_ms"))
        if latency is not None:
            self.latency_samples += 1
            self.avg_latency += (latency - self.avg_latency) / self.latency_samples
        self.mix.add(usage)

    def as_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "requests": self.requests,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read": self.cache_read,
            "cache_read_share": self.mix.share,
            "share_samples": self.mix.samples,
            "cost": self.cost,
            "compressed": self.compressed,
            "avg_latency": self.avg_latency if self.latency_samples else None,
        }


def _aggregate(path: Path | None, target: str) -> tuple[list[_Totals], _Totals]:
    overall = _Totals("TOTAL")
    if path is None:
        return [], overall
    if not path.is_file():
        raise FileNotFoundError("request history not found")
    by_model: dict[str, _Totals] = {}
    # The monitor writes local timestamps. Count the same local dates as the
    # other reports: today and the 29 dates before it, and no later dates.
    start, stop = _date_window(30)
    with closing(sqlite3.connect(readonly_uri(path), uri=True, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        for record in metadata_rows(conn, "requests", _COLUMNS, cutoff=start, before=stop):
            row = dict(record)
            status = count(row.get("status_code"))
            if "status_code" in row and (status is None or not 200 <= status < 300):
                continue
            model = str(row.get("model") or "unknown").strip() or "unknown"
            if target and target.casefold() not in model.casefold():
                continue
            usage = recorded_usage(row)
            if model not in by_model:
                by_model[model] = _Totals(model)
            by_model[model].add(row, usage)
            overall.add(row, usage)
    return sorted(by_model.values(), key=lambda r: (-r.requests, r.model)), overall


def _number(value: int | None) -> str:
    return "n/a" if value is None else f"{value:,}"


def _row(r: _Totals) -> list[str]:
    return [
        "".join(c if c.isprintable() else "?" for c in r.model),
        _number(r.requests),
        _number(r.input_tokens),
        _number(r.output_tokens),
        _number(r.cache_read),
        f"{r.mix.share:.1%}" if r.mix.share is not None else "n/a",
        _number(r.compressed),
        f"{r.avg_latency:,.0f} ms" if r.latency_samples else "n/a",
        fmt_usd(r.cost) if r.cost is not None else "n/a",
    ]


def run_models(args: argparse.Namespace, path: Path | None) -> int:
    target = args.model or ""
    try:
        # A damaged default ledger is a read error, not an empty history.
        models, total = _aggregate(history_db(path), target)
    except (OSError, RuntimeError, sqlite3.Error, ValueError):
        message = "Cannot read model usage. Check monitor.db and try again."
        if args.raw:
            print(json.dumps({"state": "error", "message": message}))
        else:
            print(message, file=sys.stderr)
        return 1

    if args.raw:
        print(json.dumps([m.as_dict() for m in models], indent=2, allow_nan=False))
    elif not models:
        print(
            "No matching models. Try tokenpak models without a filter."
            if target
            else "No model data yet. Send a request through tokenpak serve, then try tokenpak last."
        )
    else:
        print("TokenPak Models  |  Successful requests over the last 30 days")
        rows = [_row(m) for m in models]
        if len(rows) > 1:
            rows.append(_row(total))
        for line in render_table(
            [
                "Model",
                "Reqs",
                "Input",
                "Output",
                "Cache read",
                "Reused",
                "Removed",
                "Avg latency",
                "Est. cost",
            ],
            rows,
            alignments=["l"] + ["r"] * 8,
        ):
            print(console_text(line))
        print(
            f"Input reuse covers {total.mix.samples:,} of {total.requests:,} requests. "
            "Removed counts explicit compression."
        )
        if total.cost is None:
            print("Est. cost is unavailable where any request lacks a price.")
    return 0

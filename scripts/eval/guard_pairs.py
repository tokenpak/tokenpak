# SPDX-License-Identifier: Apache-2.0
"""Report how far TokenPakGuard estimates were from the input that the provider counted.

Reads ``estimate_pairs.db``, which the proxy writes only with ``estimate_pairs.enabled``.
It changes nothing, sends nothing and cannot enable a route.

    python scripts/eval/guard_pairs.py [--db PATH]
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.eval.guard_cases import CODEX_OBSERVATIONS
from tokenpak import _paths
from tokenpak.proxy._estimate_pairs import FILE
from tokenpak.proxy.tokenpak_guard.policy import RiskEstimate, decide, load_config
from tokenpak.telemetry._sqlite_uri import connect_readonly

FEWEST = 20
FEW = "too few"
TARGETS = {
    "provider": ("Requests to a provider", ""),
    "loopback": (
        "Test data (loopback)",
        "TEST DATA from a server on this computer, not evidence about real use. ",
    ),
    "other": (
        "Other targets, not evidence",
        "Another server than the provider's own gave these counts or earlier ones of the same "
        "session and model, not evidence. ",
    ),
}
METHODS = {
    "estimate": "used by the guard",
    "standalone": "the request alone",
    "anchored": "last provider count + new part",
}
BANDS = {"block": "hold", "hard_block": "hard stop"}
SIZES = ((10_000, "under 10K"), (100_000, "10K to 100K"), (400_000, "100K to 400K"))
Row = dict[str, Any]


def read(path: Path) -> list[Row]:
    with closing(connect_readonly(path)) as conn:
        rows = conn.execute("SELECT estimator, data FROM estimate_pairs ORDER BY id").fetchall()
    return [{"estimator": version, **json.loads(data)} for version, data in rows]


def size(row: Row) -> str:
    return next((name for most, name in SIZES if row["provider_input"] < most), "400K and more")


def conditions(row: Row) -> Iterator[str]:
    yield f"history {row['history']}"
    yield f"cache {row['cache']}"
    for name in ("rewritten_prefix", "model_change"):
        if row[name]:
            yield name.replace("_", " ")
    if row["compaction"]:
        yield f"compaction {row['compaction']}"
    if row["new_opaque"]:
        yield "new opaque item"


def band(row: Row, tokens: int, config: Any, *, real: bool = False) -> str:
    """What the present token limits do with this input, and the output allowance."""
    risk = RiskEstimate(row["model"], 0, tokens, tokens, row["output_allowance"], 0.0, 0.0)
    if not real:
        risk.unreadable_input_tokens = min(tokens, row["estimate_allowance"])
        risk.encrypted_reasoning_tokens = min(
            tokens - risk.unreadable_input_tokens, row["estimate_encrypted"]
        )
    decision = decide(risk, config, model_max_context_tokens=row["window"]).decision
    return BANDS.get(decision, "send")


def spread(rows: list[Row], method: str) -> str:
    """The errors in percent of the provider count. Plus is an estimate that is too high."""
    errors = sorted(
        100 * (row[method] - row["provider_input"]) / row["provider_input"]
        for row in rows
        if row[method] is not None
    )
    if len(errors) < FEWEST:
        return FEW

    def at(share: float) -> str:
        return f"{errors[math.ceil(len(errors) * share) - 1]:+.0f}"

    low = sum(error < 0 for error in errors)
    mean = sum(map(abs, errors)) / len(errors)
    return f"{at(0.05)} / {at(0.5)} / {at(0.95)}; mean {mean:.0f}; too low {low} of {len(errors)}"


def table(title: str, note: str, head: list[str], lines: Iterable[list[object]]) -> list[str]:
    out = [f"### {title}", "", note, "", "| " + " | ".join(head) + " |"]
    out.append("|" + " --- |" * len(head))
    out += ["| " + " | ".join(map(str, line)) + " |" for line in lines]
    return [*out, ""]


def errors(
    title: str, rows: list[Row], note: str, names: Callable[[Row], Iterable[str]]
) -> list[str]:
    groups: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for row in rows:
        for name in names(row):
            groups[row["route"], name].append(row)
    return table(
        title,
        note,
        ["Route", "Group", "Pairs", *(f"{name} ({what})" for name, what in METHODS.items())],
        (
            [route, name, FEW, "—", "—", "—"]
            if len(group) < FEWEST
            else [route, name, len(group), *(spread(group, method) for method in METHODS)]
            for (route, name), group in sorted(groups.items())
        ),
    )


def crossings(rows: list[Row], note: str, config: Any) -> list[str]:
    groups: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for row in rows:
        groups[row["route"], row["shape"]].append(row)

    def cells(group: list[Row]) -> Iterator[str]:
        for method in METHODS:
            found = [row for row in group if row[method] is not None]
            if len(found) < FEWEST:
                yield FEW
                continue
            count = Counter(
                (
                    band(row, row["provider_input"], config, real=True),
                    band(row, row[method], config),
                )
                for row in found
            )
            other = [f"{a} → {b}: {n}" for (a, b), n in sorted(count.items()) if a != b]
            yield "; ".join(other) or f"none of {len(found)}"

    return table(
        "Crossings of the present token limits (real count → estimate)",
        note,
        ["Route", "Shape", "Pairs", *METHODS],
        (
            [route, shape, FEW, "—", "—", "—"]
            if len(group) < FEWEST
            else [route, shape, len(group), *cells(group)]
            for (route, shape), group in sorted(groups.items())
        ),
    )


def section(rows: list[Row], config: Any) -> list[str]:
    pairs = [row for row in rows if not row["missing_usage"]]
    missing = len(rows) - len(pairs)
    skipped = sum(row["skipped_before"] for row in rows)
    changed = sum(not row["sent_as_measured"] for row in rows)
    note = "One user's sample."
    if missing or skipped:
        note += " PARTIAL: "
        if len(pairs) < FEWEST:
            note += "some requests have no complete provider count or were not measured."
        else:
            note += f"{missing} without a complete provider count, {skipped} not measured."
    note = TARGETS[rows[0]["target"]][1] + note
    total = f"{len(pairs)}. Sent other than measured: {changed}" if len(pairs) >= FEWEST else FEW
    out = [f"Pairs: {total}. {note}", ""]
    out += errors("Error by route and shape", pairs, note, lambda row: [row["shape"]])
    out += errors("Error by route and size", pairs, note, lambda row: [size(row)])
    out += errors("Error by route and condition", pairs, note, conditions)
    out += crossings(pairs, note, config)
    counts = Counter((row["route"], row["model"]) for row in rows)
    return out + table(
        "Rows by model",
        note,
        ["Route", "Model", "Rows"],
        (
            [route, model, number if number >= FEWEST else FEW]
            for (route, model), number in sorted(counts.items())
        ),
    )


def observations() -> list[str]:
    note = (
        "One user's sample. PARTIAL: six held requests on 1.37.0, one model. The real input is "
        "that of the last request before the hold. That of the held request is not known, so "
        "these rows are in no error above."
    )
    return table(
        "Live observations, 21 to 23 December 2026",
        note,
        ["Case", "Projected input", "Input before", "Ratio", "Encrypted characters"],
        (
            [
                f"obs_{one.observation}",
                f"{one.projected_input:,}",
                f"{one.previous_request_input:,}",
                f"{one.projected_input / one.previous_request_input:.1f}",
                f"{one.opaque_chars:,}",
            ]
            for one in CODEX_OBSERVATIONS
        ),
    )


def report(rows: list[Row], config: Any) -> str:
    out = [
        "# TokenPakGuard estimates and provider counts",
        "",
        "Errors are percent of the input that the provider counted: 5th percentile / median / "
        "95th percentile, and the mean without the sign. The crossings use the token limits "
        "that are set now, with the output allowance of the request. Dollar limits are not in "
        f"them. A group under {FEWEST} rows has no numbers.",
        "",
        "Only requests that were sent and answered can be here. A request that the guard held "
        "and nobody approved has no provider count, so the largest estimates can be missing.",
        "",
    ]
    known = [row for row in rows if "target" in row]
    if len(known) < len(rows):
        out += ["Rows of an earlier version, which do not say who counted, are skipped.", ""]
    rows = known
    groups: dict[tuple[str, int], list[Row]] = defaultdict(list)
    for row in rows:
        groups[row["target"], row["estimator"]].append(row)
    if not rows:
        out += ["No rows.", ""]
    for target, (kind, _) in TARGETS.items():
        for version in sorted(version for of, version in groups if of == target):
            out += [f"## {kind}, estimator version {version}", ""]
            out += section(groups[target, version], config)
    return "\n".join([*out, *observations()])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--db", type=Path, help=f"default: {FILE} in the TokenPak home")
    path = parser.parse_args().db or _paths.write_home() / FILE
    if not path.is_file():
        print(f"No file {path}. Set estimate_pairs.enabled and restart the proxy.", file=sys.stderr)
        return 1
    try:
        rows = read(path)
    except (sqlite3.Error, ValueError) as exc:
        print(f"Cannot read {path}: {exc}", file=sys.stderr)
        return 1
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(report(rows, load_config()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

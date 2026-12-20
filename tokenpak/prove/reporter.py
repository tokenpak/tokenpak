# SPDX-License-Identifier: Apache-2.0
"""Format and display the prove comparison report.

Supports N-arm matrix comparisons.  The first arm is used as the
baseline for delta calculations.  Works for 2 arms (legacy A/B)
or any number of arms (matrix mode).  Only arms that finished every turn
are compared, and only by numbers that the provider sent.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Optional

from tokenpak import _paths

from . import _comparison as _compare
from .adapter import ArmResult
from .adapter import TurnResult as _Turn

# ═══════════════════════════════════════════════════════════════════════
# Matrix report (N arms)
# ═══════════════════════════════════════════════════════════════════════


def format_matrix_report(
    arms: list[ArmResult],
    scenario_name: str,
    proof_id: str,
) -> str:
    """Format the comparison report for N arms."""
    if not arms:
        return "  No results to display.\n"

    lines: list[str] = []
    w = 16  # column width for values

    lines.append("")
    lines.append(f'  TokenPak Value Proof — "{scenario_name}"')
    lines.append("  " + "=" * 70)

    n_turns = max((len(a.turns) for a in arms), default=0)
    lines.append(f"  Arms: {len(arms)}  |  Turns: {n_turns}  |  Proof: {proof_id}")
    lines.append("")

    # Column names (arm names, truncated)
    max_name = w - 2
    names = [a.arm_name[:max_name] for a in arms]

    # ── Summary header row ──────────────────────────────────
    label_w = 22
    versus = f"[{len(arms)}] vs [1]" if len(arms) > 1 else ""
    hdr = f"  {'':>{label_w}s}" + "".join(f"{n:>{w}s}" for n in names)
    lines.append(hdr + (f"{versus:>{w}s}" if versus else ""))
    rule = "  " + "-" * (label_w + w * len(arms) + (w if versus else 0))
    lines.append(rule)

    def text_row(label: str, values: Sequence[str]) -> str:
        return f"  {label:>{label_w}s}" + "".join(f"{v[:max_name]:>{w}s}" for v in values)

    problems = _compare.problems(arms)
    lines.append(text_row("platform/provider", [f"{a.platform}/{a.provider}" for a in arms]))
    lines.append(text_row("model", [a.model for a in arms]))
    lines.append(text_row("result", ["NOT COMPLETE" if p else "complete" for p in problems]))
    lines.append("")

    # ── Aggregate metrics ───────────────────────────────────
    # The last arm against the first one. There is no difference to a broken arm.
    compared = len(arms) > 1 and not problems[0] and not problems[-1]

    def total_row(
        label: str, values: Sequence[int | float | None], fmt: str, delta: bool = True
    ) -> str:
        return _metric_row(label, values, compared and delta, label_w, w, fmt, problems)

    cached = [a.total_cache_read_tokens if _compare.usage_known(a) else None for a in arms]
    lines.append(total_row("Prompt tokens", [_compare.total_prompt(a) for a in arms], "int"))
    lines.append(total_row("of these, cache reads", cached, "int", delta=False))
    lines.append(total_row("Output tokens", [_compare.total_output(a) for a in arms], "int"))
    lines.append(total_row("Total cost", [_compare.total_cost(a) for a in arms], "usd"))
    lines.append(total_row("Total time", [_compare.total_time(a) for a in arms], "time"))
    lines.append(rule)

    # ── Per-turn breakdown ──────────────────────────────────
    lines.append("")
    lines.append("  Per-turn breakdown:")

    for t_idx in range(n_turns):
        turn_data = [a.turns[t_idx] if t_idx < len(a.turns) else None for a in arms]
        label = next((t.label for t in turn_data if t), f"Turn {t_idx + 1}")
        lines.append(f"\n  Turn {t_idx + 1}: {label}")

        def turn_row(
            label: str,
            value: Callable[[ArmResult, _Turn], int | float | None],
            fmt: str,
            delta: bool = True,
            turns: Sequence[_Turn | None] = tuple(turn_data),
        ) -> str:
            values = [value(a, t) if t and not t.error else None for a, t in zip(arms, turns)]
            return _metric_row(f"  {label}", values, compared and delta, label_w, w, fmt, problems)

        lines.append(turn_row("Prompt", _compare.turn_prompt, "int"))
        if any(t and t.cache_read_tokens for t in turn_data):
            lines.append(
                turn_row(
                    "Cache reads",
                    lambda _a, t: t.cache_read_tokens if t.usage_known else None,
                    "int",
                    delta=False,
                )
            )
        lines.append(
            turn_row("Output", lambda _a, t: t.output_tokens if t.usage_known else None, "int")
        )
        lines.append(turn_row("Cost", lambda _a, t: _compare.turn_cost(t), "usd"))
        lines.append(turn_row("Time", lambda _a, t: t.latency_s, "time"))

    # ── What the numbers say ────────────────────────────────
    if any(problems):
        lines += ["", "  Not complete, so not compared (*):"]
        lines += [f"    {a.arm_name}: {p}" for a, p in zip(arms, problems) if p]
    if len(arms) > 1:
        lines += ["", "  Compared with the first arm:"]
        lines += _differences(arms, problems)
        cheapest = _compare.best(arms, _compare.total_cost, _COST_DIGITS)
        fastest = _compare.best(arms, _compare.total_time, _TIME_DIGITS)
        lines.append(f"  Lowest cost:   {cheapest.arm_name if cheapest else 'no arm'}")
        lines.append(f"  Shortest time: {fastest.arm_name if fastest else 'no arm'}")
        lines += [
            "",
            "  The arms ran one after the other. A later arm can read what an earlier one",
            "  wrote to the cache of the provider, so a difference can come from the order.",
        ]
    if any(_compare.total_cost(a) is None for a in arms):
        lines += ["", "  n/a: the provider sent no token counts, or the model has no price here."]

    # ── Footer ──────────────────────────────────────────────
    lines.append("")
    lines.append(f"  Proof ID: {proof_id}")
    lines.append("")

    return "\n".join(lines)


_COST_DIGITS = 6  # as in the saved result
_TIME_DIGITS = 2


def _differences(arms: list[ArmResult], problems: list[str]) -> list[str]:
    """How the other complete arms differ from the first one."""
    lines: list[str] = []
    for arm, reason in zip(arms[1:], problems[1:]):
        if reason or problems[0]:
            continue
        said: list[str] = []
        unknown: list[str] = []
        for name, total in (
            ("prompt tokens", _compare.total_prompt),
            ("output tokens", _compare.total_output),
            ("cost", _compare.total_cost),
        ):
            base, value = total(arms[0]), total(arm)
            if base is None or value is None:
                unknown.append(name)
            elif change := round(value - base, _COST_DIGITS):
                amount, less, more = f"{abs(change):,} ", "fewer ", "more "
                if name == "cost":
                    amount, less, more, name = f"${abs(change):.4f} ", "less", "more", ""
                share = f" ({abs(change) / base * 100:.1f}%)" if base else ""
                said.append(f"{amount}{less if change < 0 else more}{name}{share}")
        if unknown:
            said.append(f"not known: {', '.join(unknown)}")
        lines += [f"    {arm.arm_name}: {text}" for text in said or ["the same tokens and cost"]]
    return lines or ["    nothing to compare"]


# ── Legacy 2-arm wrapper (backwards compat) ─────────────────────────


def format_report(arm_a: ArmResult, arm_b: ArmResult, scenario_name: str, proof_id: str) -> str:
    return format_matrix_report([arm_a, arm_b], scenario_name, proof_id)


# ═══════════════════════════════════════════════════════════════════════
# Save results
# ═══════════════════════════════════════════════════════════════════════


def save_result(
    arms: list[ArmResult] | ArmResult,
    scenario_name: str,
    proof_id: str,
    output_dir: Optional[Path] = None,
) -> Path:
    """Save proof result as JSON."""
    if isinstance(arms, ArmResult):
        arms = [arms]

    if output_dir is None:
        output_dir = _paths.write_home() / "prove" / "results"
    output_dir.mkdir(parents=True, exist_ok=True)

    path = output_dir / f"{proof_id}.json"

    cheapest = _compare.best(arms, _compare.total_cost, _COST_DIGITS)
    fastest = _compare.best(arms, _compare.total_time, _TIME_DIGITS)
    result = {
        "proof_id": proof_id,
        "scenario": scenario_name,
        "arms": [_arm_to_dict(a, p) for a, p in zip(arms, _compare.problems(arms))],
        "summary": {
            "arm_count": len(arms),
            "baseline": arms[0].arm_name if arms else "",
            # Without two complete arms, or with a tie, there is no best one.
            "best_cost": cheapest.total_cost_usd if cheapest else None,
            "best_cost_arm": cheapest.arm_name if cheapest else "",
            "best_time": fastest.total_latency_s if fastest else None,
            "best_time_arm": fastest.arm_name if fastest else "",
        },
    }

    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return path


# ═══════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════


def _rounded(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


def _arm_to_dict(arm: ArmResult, problem: str) -> dict[str, object]:
    """The arm for the saved result. ``null`` means that the number is not known."""
    known = _compare.usage_known(arm)
    return {
        "arm_name": arm.arm_name,
        "platform": arm.platform,
        "provider": arm.provider,
        "model": arm.model,
        "via_tokenpak": arm.via_tokenpak,
        "complete": not problem,
        "problem": problem,
        "total_prompt_tokens": _compare.total_prompt(arm),
        "total_input_tokens": arm.total_input_tokens if known else None,
        "total_output_tokens": _compare.total_output(arm),
        "total_cache_read_tokens": arm.total_cache_read_tokens if known else None,
        "total_cost_usd": _rounded(_compare.total_cost(arm), _COST_DIGITS),
        "total_latency_s": _rounded(_compare.total_time(arm), _TIME_DIGITS),
        "error": arm.error,
        "turns": [_turn_to_dict(arm, turn) for turn in arm.turns],
    }


def _turn_to_dict(arm: ArmResult, turn: _Turn) -> dict[str, object]:
    def known(tokens: int) -> int | None:
        return tokens if turn.usage_known else None

    return {
        "turn": turn.turn_number,
        "label": turn.label,
        "prompt_tokens": _compare.turn_prompt(arm, turn),
        "input_tokens": known(turn.input_tokens),
        "output_tokens": known(turn.output_tokens),
        "cache_read_tokens": known(turn.cache_read_tokens),
        "cache_creation_tokens": known(turn.cache_creation_tokens),
        "cache_creation_1h_tokens": known(turn.cache_creation_1h_tokens),
        "latency_s": round(turn.latency_s, _TIME_DIGITS),
        "cost_usd": _rounded(_compare.turn_cost(turn), _COST_DIGITS),
        "stop_reason": turn.stop_reason,
        "error": turn.error,
    }


def _metric_row(
    label: str,
    values: Sequence[int | float | None],
    delta: bool,
    label_w: int,
    col_w: int,
    fmt: str,
    problems: Sequence[str] = (),
) -> str:
    """Build one row of the comparison table. *delta*: compare the last with the first."""
    cells = []
    for value in values:
        if value is None:
            cells.append("n/a")
        elif fmt == "usd":
            cells.append(f"${value:.4f}")
        elif fmt == "time":
            cells.append(f"{value:.1f}s")
        else:
            cells.append(f"{int(value):,d}")
    for index, reason in enumerate(problems):
        if reason and values[index] is not None:
            cells[index] += "*"
    if delta and values[0] and values[-1] is not None:
        diff = (values[-1] - values[0]) / values[0] * 100
        cells.append("0.0%" if abs(diff) < 0.1 else f"{diff:+.1f}%")
    return f"  {label:>{label_w}s}" + "".join(f"{cell:>{col_w}s}" for cell in cells)

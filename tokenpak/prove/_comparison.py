# SPDX-License-Identifier: Apache-2.0
"""Which arms of a proof can be compared, and what is known about them.

An arm that failed has few tokens and a low cost, so it must never look like the
better one. A comparison needs arms that finished every turn, and numbers that the
provider sent.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .adapter import ArmResult, TurnResult

#: How the providers say that an answer is complete. Every other reason is a cut.
_COMPLETE = {"", "end_turn", "stop_sequence", "tool_use", "stop", "tool_calls", "function_call"}


def prompt_tokens(format_name: str, turn: TurnResult) -> int:
    """All tokens of the prompt. Anthropic counts the cached ones apart."""
    if format_name == "anthropic":
        return turn.input_tokens + turn.cache_read_tokens + turn.cache_creation_tokens
    return turn.input_tokens


def turn_prompt(arm: ArmResult, turn: TurnResult) -> int | None:
    return prompt_tokens(arm.format or arm.provider, turn) if turn.usage_known else None


def turn_cost(turn: TurnResult) -> float | None:
    return turn.cost_usd if turn.cost_known else None


def usage_known(arm: ArmResult) -> bool:
    return bool(arm.turns) and all(turn.usage_known for turn in arm.turns)


def total_prompt(arm: ArmResult) -> int | None:
    if not usage_known(arm):
        return None
    return sum(prompt_tokens(arm.format or arm.provider, turn) for turn in arm.turns)


def total_output(arm: ArmResult) -> int | None:
    return arm.total_output_tokens if usage_known(arm) else None


def total_cost(arm: ArmResult) -> float | None:
    if not arm.turns or not all(turn.cost_known for turn in arm.turns):
        return None
    return arm.total_cost_usd


def total_time(arm: ArmResult) -> float | None:
    return arm.total_latency_s if arm.turns else None


def problem(arm: ArmResult, turns: int = 0) -> str:
    """Why this arm cannot be compared, or nothing if each turn has a whole answer.

    *turns* is the number of turns of the scenario, if the arm does not know it.
    """
    if arm.error:
        return arm.error
    for turn in arm.turns:
        if turn.error:
            return f"Turn {turn.turn_number}: {turn.error}"
        if turn.stop_reason.lower() not in _COMPLETE:
            return f"Turn {turn.turn_number}: the answer was cut ({turn.stop_reason})"
        if not turn.response_text.strip():
            return f"Turn {turn.turn_number}: the answer has no text"
    expected = arm.expected_turns or turns
    if not arm.turns or len(arm.turns) < expected:
        return f"{len(arm.turns)} of {expected} turns ran"
    return ""


def problems(arms: Sequence[ArmResult]) -> list[str]:
    """The problem of each arm, in their order."""
    turns = max((len(arm.turns) for arm in arms), default=0)
    return [problem(arm, turns) for arm in arms]


def best(
    arms: Sequence[ArmResult], value: Callable[[ArmResult], float | None], digits: int
) -> ArmResult | None:
    """The arm with the lowest value. None for a tie, or if there is nothing to compare."""
    values = [
        (round(number, digits), index)
        for index, (arm, reason) in enumerate(zip(arms, problems(arms)))
        if not reason and (number := value(arm)) is not None
    ]
    values.sort()
    if len(values) < 2 or values[0][0] == values[1][0]:
        return None
    return arms[values[0][1]]


def turn_summary(format_name: str, turn: TurnResult) -> str:
    """One line about a finished turn."""
    tokens = "tokens not known"
    if turn.usage_known:
        cached = f" ({turn.cache_read_tokens:,} cached)" if turn.cache_read_tokens else ""
        tokens = f"{prompt_tokens(format_name, turn):,} in{cached} / {turn.output_tokens:,} out"
    cost = f"${turn.cost_usd:.4f}" if turn.cost_known else "cost not known"
    cut = turn.stop_reason.lower() not in _COMPLETE
    return f"{tokens} / {turn.latency_s:.1f}s / {cost}" + (
        f" / answer cut ({turn.stop_reason})" if cut else ""
    )

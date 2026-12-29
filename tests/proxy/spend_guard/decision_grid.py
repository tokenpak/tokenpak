"""Guard decisions for models that had a context window before GPT-5 and GPT-6 got one.

``python decision_grid.py FILE`` writes the results of the TokenPak on ``PYTHONPATH``.
The fixture ``tests/fixtures/guard_decisions_c3465925.json`` has those of commit
c3465925, the last one without these windows.
"""

from __future__ import annotations

import json
import os
import sys
import warnings
from itertools import product
from unittest import mock

MODELS = (
    "claude-sonnet-4-5",
    "claude-sonnet-4-5[1m]",
    "anthropic/claude-haiku-4-5",
    "claude-opus-4-8",
    "claude-opus-5-5-20270101",  # a date
    "claude-opus-5-9",  # a window by prefix
    "gemini-3.6-flash",
    "gemini-2.0-pro",
    "gemini-2.5-pro-preview",  # a window by prefix
    "gpt-4o",
    "gpt-4.1-2025-04-14",
    "o3",
)
_LIMITS = (
    {"block_tokens": 100_000},
    {"hard_block_tokens": 600_000},
    {"block_tokens": 100_000, "hard_block_tokens": 150_000},
    {"block_tokens": 500_000, "hard_block_tokens": 1_000_000},
)
_DOLLARS = (
    {},
    {"block_cost_usd": 0.5},
    {"hard_block_cost_usd": 1.0},
    {"session_block_cost_usd": 3.0},
)
_APPROVALS = ("none", "request", "context", "tip_once", "tip_session", "tip_max")
_INPUTS = (
    90_000, 115_200, 128_000, 179_999, 180_000, 199_999, 200_000, 500_000, 899_999, 900_000,
    999_999, 1_000_000, 1_048_576, 1_800_000, 2_000_000,
)  # fmt: skip
# Input, output and the allowance for a file.
SIZES = tuple((tokens, *rest) for tokens in _INPUTS for rest in ((4_096, 0), (100_000, 60_000)))


def _sources():
    yield "none", {}, {}
    for number, limits in enumerate(_LIMITS):
        for section in ("tokenpak_guard", "spend_guard"):
            yield f"file:{section}:{number}", {section: limits}, {}
        for prefix in ("TOKENPAK_GUARD_", "TOKENPAK_SPEND_GUARD_"):
            env = {prefix + name.upper(): str(value) for name, value in limits.items()}
            yield f"env:{prefix}:{number}", {}, env


def _approval(name):
    from tokenpak.proxy.tokenpak_guard.contracts import TIPDirective

    return {
        "none": {},
        "request": {"request_soft_approved": True},
        "context": {"context_soft_approved": True},
        "tip_once": {"tip": TIPDirective(allow_scope="once")},
        "tip_session": {"tip": TIPDirective(allow_scope="session")},
        "tip_max": {"tip": TIPDirective(allow_scope="once", max_tokens=400_000)},
    }[name]


def _config(section, env):
    from tokenpak.proxy.tokenpak_guard.policy import load_config

    clean = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    with mock.patch.dict(os.environ, {**clean, **env}, clear=True), warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return load_config(section)


def _show(verdict):
    names = ("decision", "reason", "requires_approval", "approved", "threshold_hit")
    return [getattr(verdict, name) for name in names]


def case_names():
    """In the order of ``cases``: source of the limits, dollars, model and approval."""
    names = [source for source, _, _ in _sources()]
    return list(product(names, range(len(_DOLLARS)), MODELS, _APPROVALS))


def decisions():
    """The decision for each size. ``cases`` has a row for each of :func:`case_names`."""
    from tokenpak.proxy.tokenpak_guard._context_window import get_model_max_context
    from tokenpak.proxy.tokenpak_guard.estimator import InputSize, _priced
    from tokenpak.proxy.tokenpak_guard.policy import decide

    risks = {
        model: [
            _priced({"max_tokens": output}, model, InputSize(fresh=tokens, unreadable=unreadable))
            for tokens, output, unreadable in SIZES
        ]
        for model in MODELS
    }
    outcomes, rows, cases = {}, {}, []
    for (_, section, env), dollars in product(_sources(), _DOLLARS):
        merged = {name: {**limits, **dollars} for name, limits in section.items()}
        config = _config(merged or {"tokenpak_guard": dollars}, env)
        for model, approval in product(MODELS, _APPROVALS):
            row = tuple(
                outcomes.setdefault(json.dumps(_show(verdict)), len(outcomes))
                for verdict in (
                    decide(
                        risk,
                        config,
                        session_running_cost_usd=1.0,
                        model_max_context_tokens=get_model_max_context(model),
                        **_approval(approval),
                    )
                    for risk in risks[model]
                )
            )
            cases.append(rows.setdefault(row, len(rows)))
    return {
        "outcomes": [json.loads(text) for text in outcomes],
        "rows": [list(row) for row in rows],
        "cases": cases,
    }


def _bodies():
    reasoning = {"type": "reasoning", "summary": [], "encrypted_content": "E" * 3_000_000}
    question = {"role": "user", "content": "word " * 40_000}
    thinking = {"type": "thinking", "thinking": "t" * 400_000, "signature": "S" * 9_000}
    redacted = {"type": "redacted_thinking", "data": "D" * 500_000}
    url = {"type": "document", "source": {"type": "url", "url": "https://example.invalid/a.pdf"}}
    yield (
        "claude thinking",
        "claude-sonnet-4-5",
        {"messages": [question, {"role": "assistant", "content": [thinking, redacted]}, question]},
    )
    yield (
        "claude document",
        "claude-opus-4-8",
        {"messages": [{"role": "user", "content": [url, {"type": "text", "text": "read"}]}]},
    )
    for model in ("claude-sonnet-4-5", "gemini-3.6-flash"):
        yield f"{model} responses", model, {"input": [question, reasoning]}
    signed = {"text": "x" * 200_000, "thoughtSignature": "S" * 3_000_000}
    yield (
        "gemini signature",
        "gemini-3.6-flash",
        {
            "contents": [
                {"role": "user", "parts": [{"text": "word " * 40_000}]},
                {"role": "model", "parts": [signed]},
                {"role": "user", "parts": [{"text": "go on"}]},
            ]
        },
    )


def estimates():
    """Estimate and decision of whole requests, alone and after a provider count."""
    from tokenpak.proxy.tokenpak_guard import usage_anchor
    from tokenpak.proxy.tokenpak_guard._context_window import get_model_max_context
    from tokenpak.proxy.tokenpak_guard.estimator import estimate
    from tokenpak.proxy.tokenpak_guard.policy import decide

    config = _config({"tokenpak_guard": {"block_tokens": 1_000, "hard_block_tokens": 2_000}}, {})
    found = {}
    for name, model, body in _bodies():
        field = next(key for key in ("messages", "input", "contents") if key in body)
        first = json.dumps({**body, field: body[field][:1]}).encode()
        raw = json.dumps(body).encode()
        usage = {"input_tokens": 70_000}
        for counted in (False, True):
            usage_anchor.reset_for_testing()
            if counted:
                usage_anchor.record_completed(
                    first, model, "s", usage, provider="openai", started_at=1.0
                )
            risk = estimate(raw, model, projection=usage_anchor.project(raw, model, "s"))
            verdict = decide(risk, config, model_max_context_tokens=get_model_max_context(model))
            found[f"{name}, counted={counted}"] = [
                risk.projected_input_tokens,
                risk.unreadable_input_tokens,
                risk.projected_cost_usd,
                *_show(verdict),
            ]
    usage_anchor.reset_for_testing()
    return found


def reasoning_examples():
    """(model, body): a valid request, whose encrypted reasoning looks larger than it is."""
    for model, visible, encrypted in (
        ("gpt-5.3-codex", 90_000, 1_080_000),
        ("gpt-6.3-astra", 400_000, 2_200_000),
    ):
        items = [
            {"role": "user", "content": "x" * (4 * visible)},
            {"type": "reasoning", "summary": [], "encrypted_content": "E" * encrypted},
            {"role": "user", "content": "go on"},
        ]
        yield model, {"model": model, "input": items}
        image = {"type": "input_image", "image_url": "https://example.invalid/a.png"}
        yield model, {"model": model, "input": [*items, {"role": "user", "content": [image]}]}


def dollar_limits():
    """What ``hard_block_cost_usd`` does to the examples, alone and after a provider count."""
    from tokenpak.proxy.tokenpak_guard import usage_anchor
    from tokenpak.proxy.tokenpak_guard._context_window import get_model_max_context
    from tokenpak.proxy.tokenpak_guard.estimator import estimate
    from tokenpak.proxy.tokenpak_guard.policy import decide

    found = []
    for (model, body), counted in product(reasoning_examples(), (0, 1, 2)):
        raw = json.dumps(body).encode()
        usage_anchor.reset_for_testing()
        if counted:
            first = json.dumps({**body, "input": body["input"][:counted]}).encode()
            usage = {"input_tokens": 100_000}
            usage_anchor.record_completed(
                first, model, "s", usage, provider="openai", started_at=1.0
            )
        risk = estimate(raw, model, projection=usage_anchor.project(raw, model, "s"))
        refused = {}
        for limit in (0.1, 0.25, 0.5, 1, 2, 4, 6, 8, 10, 12, 16, 20):
            config = _config({"tokenpak_guard": {"hard_block_cost_usd": limit}}, {})
            verdict = decide(risk, config, model_max_context_tokens=get_model_max_context(model))
            refused[str(limit)] = verdict.reason == "projected_cost_exceeds_hard_block"
        found.append(
            [
                risk.projected_input_tokens,
                risk.unreadable_input_tokens,
                risk.projected_cost_usd,
                risk._readable_cost_usd,
                refused,
            ]
        )
    usage_anchor.reset_for_testing()
    return found


def everything():
    return {
        "decisions": decisions(),
        "estimates": estimates(),
        "dollar_limits": dollar_limits(),
    }


if __name__ == "__main__":
    result = everything()
    with open(sys.argv[1], "w", encoding="utf-8", newline="\n") as out:
        out.write(json.dumps(result, separators=(",", ":")) + "\n")

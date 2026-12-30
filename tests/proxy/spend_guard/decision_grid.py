"""Guard decisions to compare with those before GPT-6 and GPT-5.6 got a context window.

``python decision_grid.py FILE`` writes the results of the TokenPak on ``PYTHONPATH``.
The fixture ``tests/fixtures/guard_decisions_c3465925.json`` has those of commit
c3465925, the last one without these windows: a grid for the models that had a window,
and a long session for the models without one and for one with a new window.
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


def windowed_reasoning():
    """Encrypted reasoning for the OpenAI models that had a window before."""
    from tokenpak.proxy.tokenpak_guard._context_window import get_model_max_context
    from tokenpak.proxy.tokenpak_guard.estimator import estimate
    from tokenpak.proxy.tokenpak_guard.policy import decide

    config, found = _config({}, {}), {}
    for model, visible, reasoning in product(
        ("o3", "o4-mini", "gpt-4o", "gpt-4.1", "openai/gpt-4.1-mini"),
        (0.5, 0.95, 1.05),
        (0, 0.1, 0.42, 0.7),
    ):
        window = get_model_max_context(model)
        items = [{"role": "user", "content": "x" * int(4 * window * visible)}]
        if reasoning:
            encrypted = "E" * int(4 * window * reasoning)
            items.append({"type": "reasoning", "summary": [], "encrypted_content": encrypted})
        risk = estimate(json.dumps({"model": model, "input": items}).encode(), model)
        verdict = decide(risk, config, model_max_context_tokens=window)
        found[f"{model}, visible={visible}, reasoning={reasoning}"] = _show(verdict)
    return found


# Every GPT-5 or later model of the catalog that has no window, and names it does not know.
FIXED_MODELS = tuple(
    "gpt-5.6-cyber gpt-5.5 gpt-5.5-pro gpt-5.4 gpt-5.4-pro gpt-5.4-mini gpt-5.4-nano gpt-5.3 "
    "gpt-5.3-chat-latest gpt-5.3-codex gpt-5.3-codex-spark gpt-5.2 gpt-5.2-pro gpt-5.2-codex "
    "gpt-5.2-chat-latest gpt-5.1 gpt-5.1-chat-latest gpt-5 gpt-5-pro gpt-5-mini gpt-5-nano "
    "gpt-5-chat-latest gpt-5-codex openai/gpt-5.3-codex gpt-unlisted codex unlisted-model".split()
)
NEW_WINDOW = "gpt-6.3-astra"
# Characters of encrypted reasoning for each token that the provider counts.
REASONING_SHARES = (0, 0.6, 1.2, 2.4, 4.8)
SESSION_LIMITS = {"default": {}, "user": {"block_tokens": 200_000, "hard_block_tokens": 300_000}}


def session(model, share, configs, *, stop=244_800, step=20_000):
    """(real tokens, risk, a decision for each config) for each request of a tool loop.

    Each step adds *step* tokens of visible text and *share* times as many characters of
    encrypted reasoning. The provider's count of each request is its visible text.
    """
    from tokenpak.proxy.tokenpak_guard import usage_anchor
    from tokenpak.proxy.tokenpak_guard._context_window import get_model_max_context
    from tokenpak.proxy.tokenpak_guard.estimator import estimate
    from tokenpak.proxy.tokenpak_guard.policy import decide

    usage_anchor.reset_for_testing()
    window = get_model_max_context(model)
    items = [{"role": "user", "content": "x" * 60_000}]
    real, number = 15_000, 0
    while real < stop:
        number += 1
        body = json.dumps({"model": model, "input": items}).encode()
        risk = estimate(body, model, projection=usage_anchor.project(body, model, "s"))
        yield real, risk, [decide(risk, c, model_max_context_tokens=window) for c in configs]
        usage_anchor.record_completed(
            body, model, "s", {"input_tokens": real}, provider="openai", started_at=float(number)
        )
        call = {"type": "function_call", "call_id": f"c{number}", "name": "shell"}
        output = {"type": "function_call_output", "call_id": f"c{number}"}
        encrypted = "E" * int(step * share)
        items += [
            {"type": "reasoning", "summary": [], "encrypted_content": encrypted},
            {**call, "arguments": "a" * 600},
            {**output, "output": "o" * (4 * step - 600)},
        ]
        real += step
    usage_anchor.reset_for_testing()


def sessions():
    """``model, limits, share`` to the decision for each request, with the real tokens."""
    configs = [_config({"tokenpak_guard": limits}, {}) for limits in SESSION_LIMITS.values()]
    outcomes, found = {}, {}
    plans = [(model, {}) for model in FIXED_MODELS]
    plans += [("gpt-5.3-codex", {"step": 2_000}), (NEW_WINDOW, {"stop": 922_000})]
    for (model, plan), share in product(plans, REASONING_SHARES):
        for real, _, verdicts in session(model, share, configs, **plan):
            for name, verdict in zip(SESSION_LIMITS, verdicts):
                key = f"{model}, step={plan.get('step', 20_000)}, limits={name}, share={share}"
                number = outcomes.setdefault(json.dumps(_show(verdict)), len(outcomes))
                runs = found.setdefault(key, [])
                if not runs or runs[-1][1] != number:
                    runs.append([real, number])
    return {"outcomes": [json.loads(text) for text in outcomes], "first_at": found}


def everything():
    return {
        "decisions": decisions(),
        "estimates": estimates(),
        "dollar_limits": dollar_limits(),
        "sessions": sessions(),
        "windowed_reasoning": windowed_reasoning(),
    }


if __name__ == "__main__":
    result = everything()
    with open(sys.argv[1], "w", encoding="utf-8", newline="\n") as out:
        out.write(json.dumps(result, separators=(",", ":")) + "\n")

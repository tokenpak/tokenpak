# SPDX-License-Identifier: Apache-2.0
"""What durable admission reserves for a request, to compare with an earlier commit.

``python reservation_grid.py FILE`` writes the results of the TokenPak on ``PYTHONPATH``.
The fixture ``tests/fixtures/guard_reservations_e0efae90.json`` has those of commit
e0efae90, the last one before GPT-6 and GPT-5.6 got a maximum input.
"""

from __future__ import annotations

import json
import sys
from itertools import product
from types import SimpleNamespace

# Not in the catalog, or only a name of another entry.
MORE_MODELS = (
    "gpt-5.6",
    "openai/gpt-6.3-astra",
    "gpt-6.3-astra-2026-12-01",
    "gpt-5.6-cyber",
    "gpt-unlisted",
    "claude-sonnet-4-5",
    "gemini-3.6-flash",
)
_FILE = {"type": "input_file", "file_url": "https://example.invalid/a.pdf"}
_INPUTS = {
    "100": [("x" * 400, 0)],
    "300,000 (long context)": [("x" * 1_200_000, 0)],
    "900,000": [("x" * 3_600_000, 0)],
    "921,000": [("x" * 3_684_000, 0)],
    "300,000 with 700,000 of encrypted reasoning": [("x" * 1_200_000, 2_800_000)],
    "100 with files of unknown size": [("x" * 400, _FILE)],
}
# The declared output limit of an answer and the number of answers.
_OUTPUTS = ((None, 1), (None, 3), (5_000, 1), (128_000, 3))


def models():
    from tokenpak.models import get_registry

    registry = get_registry()
    registry.resolve("gpt-5")
    names = {info.model_id for info in registry.all_models() if info.source == "seed"}
    return sorted(name for name in names if name.startswith(("gpt-", "codex"))) + [*MORE_MODELS]


def _items(content):
    for text, more in content:
        yield {"role": "user", "content": text}
        if isinstance(more, dict):
            yield {"role": "user", "content": [more] * 3}
        elif more:
            yield {"type": "reasoning", "summary": [], "encrypted_content": "E" * more}


def reserve(raw, model, **settings):
    """[input, output, dollars] of the reservation, or why there is none."""
    from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig
    from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting
    from tokenpak.proxy.tokenpak_guard.reservation import ReservationUnavailable

    found = []

    def keep(*, projection, **_):
        found.append([projection.input_tokens, projection.output_tokens, projection.cost_usd])
        return None, None

    accounting = RequestAccounting(SimpleNamespace(_guard_serving_basis=None), {})
    accounting.config = TokenPakGuardConfig(reservations_enabled=True, **settings)
    accounting.store, accounting.owner_id = SimpleNamespace(reserve=keep), "owner"
    try:
        refusal = accounting.admit(raw, model, "request", {})
    except ReservationUnavailable:
        return "unavailable"
    return found[0] if refusal is None else refusal.decision.reason


def reservations():
    """``model`` to ``case`` to the reservation."""
    from tokenpak.proxy.tokenpak_guard.estimator import _CREATES_BATCH

    bodies = {}
    for (name, content), (limit, answers) in product(_INPUTS.items(), _OUTPUTS):
        body = {"input": list(_items(content))}
        if limit is not None:
            body["max_output_tokens"] = limit
        if answers > 1:
            body["n"] = answers
        bodies[f"input {name}, output {limit}, answers {answers}"] = json.dumps(body).encode()
    found = {}
    for model in models():
        cases = found[model] = {name: reserve(raw, model) for name, raw in bodies.items()}
        messages = [{"role": "user", "content": "x" * 1_200_000}]
        requests = [
            {"params": {"model": model, "messages": messages, "max_tokens": limit}}
            for limit in (5_000, 128_000)
        ]
        token = _CREATES_BATCH.set(True)
        try:
            cases["batch"] = reserve(json.dumps({"requests": requests}).encode(), "")
        finally:
            _CREATES_BATCH.reset(token)
        cases["provider tokens"] = reserve(
            bodies["input 100, output 5000, answers 1"],
            model,
            accounting_basis="provider_tokens",
        )
    return found


if __name__ == "__main__":
    import tokenpak

    result = reservations()
    with open(sys.argv[1], "w", encoding="utf-8", newline="\n") as out:
        out.write(json.dumps(result, separators=(",", ":")) + "\n")
    print(tokenpak.__file__)

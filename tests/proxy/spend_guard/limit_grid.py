"""What each limit does to example requests, to compare with commit 588bfb8e.

``python limit_grid.py FILE`` writes the results of the TokenPak on ``PYTHONPATH``. The
fixture ``tests/fixtures/guard_limits_588bfb8e.json`` has those of commit 588bfb8e, the
last one before unusable values stopped replacing valid ones.

Each limit gets each kind of value in each source, alone and over a valid value in each
source below it, and with and without a second limit that the first one can change.
"""

from __future__ import annotations

import json
import math
import os
import sys
import warnings
from itertools import product
from unittest import mock

SOURCES = ("old name", "new name", "old variable", "new variable")
_SECTIONS = dict(zip(SOURCES, ("spend_guard", "tokenpak_guard")))
_PREFIXES = {"old variable": "TOKENPAK_SPEND_GUARD_", "new variable": "TOKENPAK_GUARD_"}

#: The limit, its variable, the value in a source below, a valid later one, the second limit.
LIMITS = {
    "default_context_window_percent": ("CONTEXT_WINDOW_PERCENT", 30, 40, ("hard_stop", 60)),
    "hard_stop_context_window_percent": ("HARD_STOP_CONTEXT_WINDOW_PERCENT", 60, 70, None),
    "block_tokens": ("BLOCK_TOKENS", 300_000, 400_000, ("hard_block_tokens", 200_000)),
    "hard_block_tokens": ("HARD_BLOCK_TOKENS", 600_000, 700_000, ("block_tokens", 900_000)),
    "block_cost_usd": ("BLOCK_COST_USD", 2.0, 4.0, ("hard_block_cost_usd", 1.0)),
    "hard_block_cost_usd": ("HARD_BLOCK_COST_USD", 5.0, 7.0, ("block_cost_usd", 9.0)),
    "session_block_cost_usd": ("SESSION_BLOCK_COST_USD", 5.0, 7.0, None),
    "session_window_seconds": (
        "SESSION_WINDOW_SECONDS",
        86_400,
        7_200,
        ("session_block_cost_usd", 5.0),
    ),
    "rolling_caps_window_seconds": (
        "ROLLING_WINDOW_SECONDS",
        86_400,
        7_200,
        ("rolling_caps_per_fleet_max_cost_usd", 5.0),
    ),
    "rolling_caps_per_agent_max_cost_usd": ("ROLLING_PER_AGENT_COST_USD", 2.0, 4.0, None),
    "rolling_caps_per_agent_max_tokens_total": ("ROLLING_PER_AGENT_TOKENS", 200, 400, None),
    "rolling_caps_per_agent_max_cache_read_tokens": (
        "ROLLING_PER_AGENT_CACHE_READ",
        200,
        400,
        None,
    ),
    "rolling_caps_per_fleet_max_cost_usd": ("ROLLING_PER_FLEET_COST_USD", 2.0, 4.0, None),
    "rolling_caps_per_fleet_max_tokens_total": ("ROLLING_PER_FLEET_TOKENS", 200, 400, None),
    "rolling_caps_per_fleet_max_cache_read_tokens": (
        "ROLLING_PER_FLEET_CACHE_READ",
        200,
        400,
        None,
    ),
}
KINDS = {
    "false": False,
    "true": True,
    "0.5": 0.5,
    "inf": math.inf,
    "nan": math.nan,
    "-1": -1,
    "text": "many",
    "$0.01": "$0.01",
    "empty": "",
    "0": 0,
    "valid": None,
}


def cases():
    """The limit, the kind of value, its source, the source of the earlier value, a partner."""
    for name, kind, (at, source) in product(LIMITS, KINDS, enumerate(SOURCES)):
        for earlier in (None, *SOURCES[:at]):
            for partner in (False, True) if LIMITS[name][3] else (False,):
                yield name, kind, source, earlier, partner


def configured(name, kind, source, earlier, partner):
    """The file and the environment of a case."""
    variable, before, valid, second = LIMITS[name]
    file: dict[str, dict[str, object]] = {"spend_guard": {}, "tokenpak_guard": {}}
    environ = {}
    value = valid if kind == "valid" else KINDS[kind]
    for place, set_to in ((earlier, before), (source, value)):
        if place in _SECTIONS:
            file[_SECTIONS[place]][name] = set_to
        elif place:
            environ[_PREFIXES[place] + variable] = str(set_to)
    if partner:
        other = "hard_stop_context_window_percent" if second[0] == "hard_stop" else second[0]
        file["spend_guard"][other] = second[1]
    return file, environ


#: Age in seconds, dollars, tokens and cached tokens of earlier requests.
_HISTORY = ((30, 3.0, 300, 300), (5_000, 3.0, 300, 300))
_WINDOWS = (("some-model", None), ("gpt-6.3-astra", 922_000), ("claude-opus-5-5", 1_000_000))
SENT, HELD, REFUSED = "012"


def _used(window, column):
    return sum(row[column] for row in _HISTORY if row[0] <= window)


def _rolling(cfg, durable, tagged):
    """The rule of the guard for rolling limits; the durable store refuses a wrong number."""
    names = ("max_cost_usd", "max_tokens_total", "max_cache_read_tokens")
    caps = [cfg.fleet_cap(name, tagged=tagged) for name in names]
    if tagged:
        caps += [getattr(cfg, f"rolling_caps_per_agent_{name}") for name in names]
    window = cfg.rolling_caps_window_seconds
    if durable and not all(0 <= number < math.inf for number in (*caps, window)):
        return REFUSED
    used = [_used(window, column) for column in (1, 2, 3)] * 2
    over = any(cap > 0 and amount >= cap for cap, amount in zip(caps, used))
    return REFUSED if over else SENT


def outcomes(case):
    """One digit for each example request: sent, held or refused."""
    from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate
    from tokenpak.proxy.tokenpak_guard.policy import decide, load_config

    file, environ = configured(*case)
    clean = {key: value for key, value in os.environ.items() if "_GUARD_" not in key}
    with mock.patch.dict(os.environ, {**clean, **environ}, clear=True):
        try:
            cfg = load_config(file)
        except (OverflowError, ValueError):
            return REFUSED  # The guard refuses each request.

    def verdict(model, window, tokens, cost, spent):
        risk = RiskEstimate(model, tokens, tokens, tokens, 1_000, cost, 0.0)
        result = decide(
            risk, cfg, session_running_cost_usd=spent, model_max_context_tokens=window
        ).decision
        return {"block": HELD, "hard_block": REFUSED}.get(result, SENT)

    found = [
        verdict(model, window, tokens, 0.0, 0.0)
        for model, window in _WINDOWS
        for tokens in (10, 250_000, 350_000, 450_000, 650_000, 750_000, 910_000, 1_100_000)
    ]
    spent = _used(cfg.session_window_seconds, 1)
    found += [
        verdict("some-model", None, 10, cost, paid)
        for paid in (0.0, spent)
        for cost in (0.005, 1.5, 3.0, 6.0, 8.0, 10.0)
    ]
    found += [_rolling(cfg, *how) for how in product((False, True), repeat=2)]
    return "".join(found)


def grid():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        found = [outcomes(case) for case in cases()]
    kinds = sorted(set(found))
    return {"outcomes": kinds, "cases": [kinds.index(result) for result in found]}


if __name__ == "__main__":
    with open(sys.argv[1], "w", encoding="utf-8", newline="\n") as target:
        target.write(json.dumps(grid(), separators=(",", ":")) + "\n")

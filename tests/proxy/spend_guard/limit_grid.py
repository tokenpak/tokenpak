"""What each limit does to example requests, to compare with commit 588bfb8e.

``python limit_grid.py FILE`` writes the results of the TokenPak on ``PYTHONPATH``. The
fixture ``tests/fixtures/guard_limits_588bfb8e.json`` has those of commit 588bfb8e, the
last one before unusable values stopped replacing valid ones.

Each limit gets each kind of value in each source, alone and over a valid value in each
source below it, and with and without a second limit that the first one can change.

``live_cases`` have a damaged value in a configuration file, with an earlier valid value in
each place, at the start of the proxy and as a change of the file of a running one.
"""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import warnings
from itertools import product
from pathlib import Path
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
_HISTORY = ((30, 3.0, 300, 300), (5_000, 3.0, 300, 300), (10_000, 3.0, 300, 300))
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
    from tokenpak.proxy.tokenpak_guard.policy import load_config

    file, environ = configured(*case)
    clean = {key: value for key, value in os.environ.items() if "_GUARD_" not in key}
    with mock.patch.dict(os.environ, {**clean, **environ}, clear=True):
        try:
            cfg = load_config(file)
        except (OverflowError, ValueError):
            return REFUSED  # The guard refuses each request.
    return _requests(cfg)


def _requests(cfg):
    from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate
    from tokenpak.proxy.tokenpak_guard.policy import decide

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


#: The places of an earlier value. The damaged one is in ``tokenpak_guard``.
PLACES = (
    "flat",
    "nested",
    "older section",
    "older section, nested",
    "older file",
    "only the older file",
)
#: Three valid values of each limit: a strict one, a weaker one and 0. The weaker fixed ones
#: are above the built-in limits.
LEVELS = {
    "block_tokens": (300_000, 900_000, 0),
    "hard_block_tokens": (600_000, 1_200_000, 0),
    "block_cost_usd": (2.0, 7.0, 0),
    "hard_block_cost_usd": (2.0, 7.0, 0),
    "session_block_cost_usd": (2.0, 5.0, 0),
    "session_window_seconds": (86_400, 7_200, 0),
    "rolling_caps_window_seconds": (86_400, 7_200, 0),
    **{
        f"rolling_caps_per_{who}_max_{what}": levels
        for who in ("agent", "fleet")
        for what, levels in (
            ("cost_usd", (2.0, 5.0, 0)),
            ("tokens_total", (200, 500, 0)),
            ("cache_read_tokens", (200, 500, 0)),
        )
    },
}
DAMAGED = {kind: KINDS[kind] for kind in ("text", "false", "-1", "inf", "nan")}


#: Valid values of the other token limit, because a hard stop of 0 gets the value of the hold.
OTHER_TOKENS = {
    "block_tokens": ("hard_block_tokens", (None, 600_000, 2_000_000)),
    "hard_block_tokens": ("block_tokens", (None, 0, 900_000)),
}


def live_cases():
    """The limit, the damage, the place and value before it, the value from the start.

    Then the value of the other token limit.
    """
    for name, kind in product(LEVELS, DAMAGED):
        rolling = name.startswith("rolling_caps_")
        for place in (None, *PLACES):
            if rolling or place in (None, "older section", *PLACES[-2:]):
                for earlier in (0, 1, 2) if place else (None,):
                    for start in (None, 0, 1, 2):  # None: the file is damaged at the start.
                        for other in OTHER_TOKENS.get(name, ("", (None,)))[1]:
                            yield name, kind, place, earlier, start, other


def _nested(name, value):
    """``rolling_caps_per_fleet_x`` as ``rolling_caps: {per_fleet: {x: …}}``."""
    rest = name.removeprefix("rolling_caps_")
    for who in ("per_agent", "per_fleet"):
        if rest.startswith(who):
            return {"rolling_caps": {who: {rest.removeprefix(f"{who}_"): value}}}
    return {"rolling_caps": {rest: value}}


def _files(name, place, earlier, last, other=None):
    """The content of ``config.yaml`` and of the older ``config.json``."""
    # The last value is the nested one, if that is the way to have it after the earlier one.
    nested = place in ("flat", "nested", "older section, nested")
    new = _nested(name, last) if nested else {name: last}
    file, older = {"spend_guard": {}, "tokenpak_guard": new}, {}
    if place == "flat":
        file["tokenpak_guard"] = {name: earlier, **new}
    elif place in ("nested", "older section, nested"):
        section = "tip_spend_guard" if place == "nested" else "spend_guard"
        file[section] = _nested(name, earlier)
    elif place in ("older section", "only the older file"):
        file["spend_guard"][name] = earlier
    elif place:
        older = {"spend_guard": {name: earlier}}
    if other is not None:
        file["spend_guard"][OTHER_TOKENS[name][0]] = other
    if name == "session_window_seconds":
        file["spend_guard"]["session_block_cost_usd"] = 8.0
    elif name == "rolling_caps_window_seconds":
        file["spend_guard"]["rolling_caps_per_fleet_max_cost_usd"] = 8.0
        file["spend_guard"]["rolling_caps_per_fleet_max_tokens_total"] = 500
    # Without a config.yaml, the config.json is both the file and the older one.
    return ({}, file) if place == "only the older file" else (file, older)


def live_outcomes(case, home):
    """The outcome after a start with these files, or after a change of a running proxy."""
    from tokenpak.core import config_loader
    from tokenpak.proxy.guard_snapshot_endpoint import _effective_config
    from tokenpak.proxy.tokenpak_guard.policy import load_config

    name, kind, place, earlier, start, other = case
    before = None if place is None else LEVELS[name][earlier]

    def write(last):
        files = _files(name, place, before, last, other)
        for file, data in zip(("config.yaml", "config.json"), files):
            (home / file).unlink(missing_ok=True)
            if data:
                (home / file).write_text(json.dumps(data), encoding="utf-8")

    write(DAMAGED[kind] if start is None else LEVELS[name][start])
    with mock.patch.object(config_loader, "_config", None):
        try:
            if start is None:
                return _requests(load_config())
            config_loader.load_config()
            write(DAMAGED[kind])
            return _requests(_effective_config())
        except (OverflowError, ValueError):
            return REFUSED


def _table(found):
    kinds = sorted(set(found))
    return {"outcomes": kinds, "cases": [kinds.index(result) for result in found]}


def grid():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _table([outcomes(case) for case in cases()])


def live_grid():
    clean = {
        key: value
        for key, value in os.environ.items()
        if "_GUARD_" not in key and key != "TOKENPAK_CONFIG"
    }
    with tempfile.TemporaryDirectory() as home, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with mock.patch.dict(os.environ, {**clean, "TOKENPAK_HOME": home}, clear=True):
            return _table([live_outcomes(case, Path(home)) for case in live_cases()])


if __name__ == "__main__":
    with open(sys.argv[1], "w", encoding="utf-8", newline="\n") as target:
        both = {"start": grid(), "live": live_grid()}
        target.write(json.dumps(both, separators=(",", ":")) + "\n")

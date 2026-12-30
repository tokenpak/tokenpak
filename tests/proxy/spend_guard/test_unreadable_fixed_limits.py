# SPDX-License-Identifier: Apache-2.0
"""A fixed limit that is not a number never makes the guard weaker."""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path

import pytest

from tests.proxy.spend_guard import limit_grid
from tokenpak.config.check import check_settings, check_variables
from tokenpak.core import config_loader
from tokenpak.proxy import guard_snapshot_endpoint
from tokenpak.proxy._guard_limit_rules import model_limits
from tokenpak.proxy.tokenpak_guard import policy
from tokenpak.proxy.tokenpak_guard._context_window import get_model_max_context
from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate

LARGE = "gpt-6.3-astra"  # A window of 922,000 tokens.
VALID = {
    "block_tokens": 300_000,
    "hard_block_tokens": 600_000,
    "block_cost_usd": 2.0,
    "hard_block_cost_usd": 5.0,
    "session_block_cost_usd": 5.0,
    "session_window_seconds": 86_400,
}
NO_NUMBERS = [
    "600,000",
    "$5",
    "",
    None,
    [],
    math.nan,
    "nan",
    True,
    False,
    math.inf,
    "inf",
    -1,
    "-1",
]


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in VALID:
        for prefix in ("TOKENPAK_GUARD_", "TOKENPAK_SPEND_GUARD_"):
            monkeypatch.delenv(prefix + name.upper(), raising=False)
    monkeypatch.setattr(policy, "_REPORTED_CAPS", set())


def verdict(cfg, tokens, model=LARGE):
    risk = RiskEstimate(model, tokens, tokens, tokens, 1_000, 0.0, 0.0)
    return policy.decide(risk, cfg, model_max_context_tokens=get_model_max_context(model)).decision


@pytest.mark.parametrize("bad", NO_NUMBERS)
@pytest.mark.parametrize("name", VALID)
def test_a_value_that_is_no_number_keeps_the_valid_one(monkeypatch, name, bad):
    old = {"spend_guard": {name: VALID[name]}}
    found = [policy.load_config({**old, "tokenpak_guard": {name: bad}})]
    found.append(policy.load_config(config_loader.with_guard_settings({}, old)))
    found.append(
        policy.load_config(config_loader.with_guard_settings({"tokenpak_guard": {name: bad}}, old))
    )
    if isinstance(bad, str):
        monkeypatch.setenv(f"TOKENPAK_GUARD_{name.upper()}", bad)
        found.append(policy.load_config(old))
    for cfg in found:
        assert getattr(cfg, name) == VALID[name]
        assert not cfg.fixed_limit_unreadable
        if name.endswith("_tokens"):
            assert getattr(cfg, f"user_{name}") == VALID[name]


def test_a_later_number_still_replaces_the_earlier_one():
    both = {"spend_guard": VALID, "tokenpak_guard": dict.fromkeys(VALID, 0)}
    cfg = policy.load_config(both)
    assert [getattr(cfg, name) for name in ("block_tokens", "hard_block_cost_usd")] == [0, 0]
    assert cfg.user_hard_block_tokens == 0


def test_the_hard_stop_of_an_earlier_section_still_refuses():
    raw = {
        "spend_guard": {"hard_block_tokens": 600_000},
        "tokenpak_guard": {"hard_block_tokens": "600,000"},
    }
    assert verdict(policy.load_config(raw), 610_000) == "hard_block"


@pytest.mark.parametrize("place", ["file", "environment"])
@pytest.mark.parametrize("name", ["block_tokens", "hard_block_tokens"])
def test_without_a_valid_value_the_built_in_limits_count(monkeypatch, caplog, name, place):
    """As before these models had a window. Other settings that are valid still count."""
    raw = {"tokenpak_guard": {name: "600,000"}} if place == "file" else {}
    if place == "environment":
        monkeypatch.setenv(f"TOKENPAK_GUARD_{name.upper()}", "600,000")
    with caplog.at_level(logging.WARNING):
        cfg = policy.load_config(raw)
        policy.load_config(raw)
    assert [verdict(cfg, n) for n in (490_000, 610_000, 1_000_000)] == [
        "allow",
        "block",
        "hard_block",
    ]
    assert len([r for r in caplog.records if name in r.getMessage()]) == 1
    limits = model_limits(cfg, LARGE)
    assert "500,000 input + output tokens (default fixed limit)" in limits["text"]
    assert limits["rules"] == ["window_percent", "default_fixed_limit"]
    # A limit of the user has priority over the built-in one.
    other = "hard_block_tokens" if name == "block_tokens" else "block_tokens"
    raw = {"tokenpak_guard": {**raw.get("tokenpak_guard", {}), other: 550_000}}
    cfg = policy.load_config(raw)
    assert verdict(cfg, 560_000) == ("hard_block" if other == "hard_block_tokens" else "block")
    # No change for a model whose window alone counts.
    assert verdict(cfg, 610_000, "claude-opus-5-5") == "allow"


@pytest.mark.parametrize("name", ["block_tokens", "hard_block_tokens"])
def test_an_infinite_token_limit_does_not_stop_the_load(name):
    cfg = policy.load_config({"tokenpak_guard": {name: float("inf")}})
    assert cfg.fixed_limit_unreadable and verdict(cfg, 610_000) == "block"


@pytest.mark.parametrize("empty", [None, "", " "])
def test_an_empty_value_sets_no_limit(empty):
    cfg = policy.load_config({"tokenpak_guard": {"hard_block_tokens": empty}})
    assert not cfg.fixed_limit_unreadable and verdict(cfg, 610_000) == "allow"


def test_the_check_still_names_the_value_that_is_ignored():
    raw = {
        "spend_guard": {"hard_block_tokens": 600_000},
        "tokenpak_guard": {"hard_block_tokens": "600,000"},
    }
    assert [p.name for p in check_settings(raw) if p.error] == ["tokenpak_guard.hard_block_tokens"]


def test_a_damaged_limit_in_the_file_keeps_the_one_from_the_start(monkeypatch, tmp_path):
    """With durable reservations each request reads the file again."""
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    monkeypatch.setattr(config_loader, "_config", None)
    path.write_text("tokenpak_guard: {hard_block_tokens: 600000}\n", encoding="utf-8")
    config_loader.load_config()
    for value, expected in (('"600,000"', 600_000), ("700000", 700_000)):
        path.write_text(f"tokenpak_guard: {{hard_block_tokens: {value}}}\n", encoding="utf-8")
        cfg = guard_snapshot_endpoint._effective_config()
        assert cfg.user_hard_block_tokens == expected
    path.write_text("{}\n", encoding="utf-8")  # A removed line still removes this limit.
    assert guard_snapshot_endpoint._effective_config().user_hard_block_tokens is None


def test_only_an_unreadable_limit_changes_the_digest_of_the_policy():
    def digest(guard):
        return guard_snapshot_endpoint._effective_policy(policy.load_config(guard))[1]

    assert digest({}) == digest({"tokenpak_guard": {"hard_block_tokens": None}})
    assert digest({}) != digest({"tokenpak_guard": {"hard_block_tokens": "600,000"}})


def test_a_fraction_is_no_limit_in_tokens():
    raw = {
        "spend_guard": {"hard_block_tokens": 3_000},
        "tokenpak_guard": {"hard_block_tokens": 0.5},
    }
    assert verdict(policy.load_config(raw), 4_000) == "hard_block"
    assert policy.load_config({"tokenpak_guard": {"block_tokens": 4e5}}).block_tokens == 400_000


@pytest.mark.parametrize("bad", ["$0.01", False, math.inf])
def test_a_hold_that_comes_back_raises_no_hard_stop(bad):
    raw = {
        "spend_guard": {"block_cost_usd": 0.10},
        "tokenpak_guard": {"block_cost_usd": bad, "hard_block_cost_usd": 0.05},
    }
    cfg = policy.load_config(raw)
    assert (cfg.block_cost_usd, cfg.hard_block_cost_usd) == (0.10, 0.05)
    risk = RiskEstimate("gpt-4o", 10, 10, 10, 6_000, 0.06, 0.0)
    assert policy.decide(risk, cfg, model_max_context_tokens=128_000).decision == "hard_block"


@pytest.mark.parametrize("name", ["session_window_seconds", "rolling_caps_window_seconds"])
def test_a_short_window_does_not_come_back(name):
    raw = {"spend_guard": {name: 60}, "tokenpak_guard": {name: "many"}}
    assert getattr(policy.load_config(raw), name) == 3_600
    assert getattr(policy.load_config({"spend_guard": {name: 60}}), name) == 60


def test_the_log_names_a_value_that_an_earlier_one_beats_once(caplog, monkeypatch):
    monkeypatch.setattr(config_loader, "REPORTED_LIMITS", config_loader.REPORTED_LIMITS)
    config_loader.REPORTED_LIMITS.clear()
    raw = {"spend_guard": {"block_tokens": 7}, "tokenpak_guard": {"block_tokens": "7,5"}}
    for _ in range(2):
        policy.load_config(raw)
    assert len([r for r in caplog.records if "'7,5'" in r.getMessage()]) == 1


@pytest.mark.parametrize("name", [name for name in limit_grid.LIMITS if "percent" not in name])
@pytest.mark.parametrize("kind", limit_grid.KINDS)
def test_the_check_refuses_what_the_guard_ignores(name, kind):
    variable, _, valid, _ = limit_grid.LIMITS[name]
    value = valid if kind == "valid" else limit_grid.KINDS[kind]
    usable = config_loader.limit_number(name, value) is not None
    assert usable == (kind in ("0", "valid") or (kind == "0.5" and name.endswith("_usd")))
    assert (not [p for p in check_settings({"tokenpak_guard": {name: value}}) if p.error]) == usable
    if kind != "empty":  # An empty variable sets nothing.
        found = check_variables({f"TOKENPAK_GUARD_{variable}": str(value)}, names=False)
        assert (not [p for p in found if p.error]) == usable


#: Where a request that commit 588bfb8e held or refused is sent now, and why that is right.
WANTED = {
    "A hold of false, true, 0.5 or -1 tokens was 0 or 1 and held each request. Now the earlier "
    "hold counts, or else the built-in one.": lambda name, kind, earlier: (
        name == "block_tokens" and kind in ("false", "true", "0.5", "-1")
    ),
    "The guard could not load an endless whole number, and refused each request. Now the "
    "earlier value counts, or else the built-in one.": lambda name, kind, earlier: (
        name in ("block_tokens", "hard_block_tokens", "session_window_seconds") and kind == "inf"
    ),
    "true was a limit of 1 dollar. Now the earlier limit counts, or else none.": (
        lambda name, kind, earlier: (
            name in ("block_cost_usd", "hard_block_cost_usd", "session_block_cost_usd")
            and kind == "true"
        )
    ),
    "The durable store refused each request with a negative window. Now the earlier window "
    "counts.": lambda name, kind, earlier: (
        name == "rolling_caps_window_seconds" and kind == "-1" and earlier
    ),
}


#: Where a refusal of commit 588bfb8e is a hold now, which an approval can release.
WANTED_HOLDS = {
    "A hard stop of false, true, 0.5 or -1 tokens became as low as the hold. Now the built-in "
    "one counts.": lambda name, kind, earlier: (
        name == "hard_block_tokens" and kind in ("false", "true", "0.5", "-1") and not earlier
    ),
    "The guard could not load an endless whole number.": lambda name, kind, earlier: (
        name in ("block_tokens", "hard_block_tokens", "session_window_seconds") and kind == "inf"
    ),
    "true was a hard stop of 1 dollar.": lambda name, kind, earlier: (
        name == "hard_block_cost_usd" and kind == "true"
    ),
}


def _only_the_weaker(earlier, start):
    """Whether each valid value before the damaged one is the weaker one of the table."""
    return {earlier, start} - {None} == {1}


def _no_strict_one(earlier, start):
    """Whether there is a valid value, but only the weaker one or a 0, which is off."""
    return {earlier, start} - {None} and 0 not in (earlier, start)


_ABOVE = (
    "A valid earlier {} above the built-in one stays: the user set it. Before, the "
    "damaged value brought the built-in one back."
)
_ENDLESS = (
    "The guard could not load an endless whole number from JSON, and refused each request.",
    lambda name, kind, earlier, start: (
        name in ("block_tokens", "hard_block_tokens", "session_window_seconds") and kind == "inf"
    ),
)
#: The same for a damaged value in a file, at the start and in a running proxy.
WANTED_LIVE = {
    _ENDLESS[0]: _ENDLESS[1],
    "A hold of false or -1 tokens was 0 and held each request.": (
        lambda name, kind, earlier, start: name == "block_tokens" and kind in ("false", "-1")
    ),
    _ABOVE.format("block_tokens"): lambda name, kind, earlier, start: (
        name == "block_tokens"
        and kind in ("text", "inf", "nan")
        and _only_the_weaker(earlier, start)
    ),
    "The durable store refused each request with a later negative cap or window. Now "
    "the earlier one counts.": lambda name, kind, earlier, start: (
        name.startswith("rolling_caps_") and kind == "-1" and _no_strict_one(earlier, start)
    ),
}
WANTED_LIVE_HOLDS = {
    _ENDLESS[0]: _ENDLESS[1],
    "A hard stop of false or -1 tokens became as low as the hold. Now the earlier one "
    "counts, or else the built-in one.": lambda name, kind, earlier, start: (
        name == "hard_block_tokens" and kind in ("false", "-1") and 0 not in (earlier, start)
    ),
    _ABOVE.format("hard_block_tokens"): lambda name, kind, earlier, start: (
        name == "hard_block_tokens" and _only_the_weaker(earlier, start)
    ),
}


@pytest.fixture(scope="module")
def tables():
    path = Path(__file__).parents[2] / "fixtures" / "guard_limits_588bfb8e.json"
    before = json.loads(path.read_text(encoding="utf-8"))
    return before, {"start": limit_grid.grid(), "live": limit_grid.live_grid()}


@pytest.mark.timeout(180)  # The first one computes both tables.
@pytest.mark.parametrize(
    ("table", "before_was", "now_is", "wanted"),
    [
        ("start", "12", "0", WANTED),
        ("start", "2", "1", WANTED_HOLDS),
        ("live", "12", "0", WANTED_LIVE),
        ("live", "2", "1", WANTED_LIVE_HOLDS),
    ],
    ids=["sent now", "only held now", "live, sent now", "live, only held now"],
)
def test_no_other_request_is_treated_weaker(tables, table, before_was, now_is, wanted):
    """Each limit, source and kind of value, compared with commit 588bfb8e."""
    assert (limit_grid.SENT, limit_grid.HELD, limit_grid.REFUSED) == ("0", "1", "2")
    before, now = (result[table] for result in tables)
    cases = list(limit_grid.cases() if table == "start" else limit_grid.live_cases())
    assert len(cases) == len(before["cases"]) == len(now["cases"])
    used, wrong = set(), []
    for case, *found in zip(cases, before["cases"], now["cases"]):
        old, new = before["outcomes"][found[0]], now["outcomes"][found[1]]
        size = max(len(old), len(new))  # One digit: the same for each request.
        old, new = (text * size if len(text) == 1 else text for text in (old, new))
        if any(a in before_was and b == now_is for a, b in zip(old, new)):
            name, kind, _, *rest = case
            where = rest[:1] if table == "start" else rest[:2]
            reasons = [why for why, applies in wanted.items() if applies(name, kind, *where)]
            used.update(reasons)
            if not reasons:
                wrong.append(case)
    assert wrong == []
    assert used == set(wanted)


def _nested_window(seconds):
    return {"rolling_caps": {"window_seconds": seconds}}


CAP, WINDOW = "rolling_caps_per_fleet_max_cost_usd", "rolling_caps_window_seconds"


@pytest.mark.parametrize(
    ("name", "start", "later", "expected"),
    [
        # The section with the earlier value, then the last one: at the start and later.
        (WINDOW, (_nested_window(7_200), _nested_window(86_400)), _nested_window("1d"), 86_400),
        (CAP, ({CAP: 5}, {CAP: 50}), {CAP: "$50"}, 5),
        (WINDOW, ({WINDOW: 86_400}, {WINDOW: 7_200}), {WINDOW: "2h"}, 86_400),
        (CAP, ({CAP: 50}, {CAP: 40}), ({CAP: 5}, {CAP: "$40"}), 5),
        (
            "hard_block_cost_usd",
            ({"hard_block_cost_usd": 5}, {"hard_block_cost_usd": 50}),
            {"hard_block_cost_usd": "$50"},
            5,
        ),
        # A valid value counts before one that is negative or endless.
        (CAP, ({CAP: 5}, {CAP: 50}), ({CAP: -1}, {CAP: "$50"}), 50),
        # A 0 switches a limit off, so it is the weakest one, but not as a hold in tokens.
        (CAP, ({CAP: 0}, {CAP: 50}), {CAP: "$50"}, 50),
        ("block_tokens", ({"block_tokens": 0}, {"block_tokens": 9}), {"block_tokens": "9k"}, 0),
        (
            "hard_block_tokens",
            ({"hard_block_tokens": 0}, {"hard_block_tokens": 2_000_000}),
            {"hard_block_tokens": "2,000,000"},
            1_000_000,  # A 0 counts as the built-in one.
        ),
        (
            "hard_block_tokens",
            ({"hard_block_tokens": 0}, {"hard_block_tokens": 600_000}),
            {"hard_block_tokens": "600,000"},
            600_000,
        ),
        (
            "hard_block_tokens",
            ({"warn_tokens": 5}, {"hard_block_tokens": 2_000_000}),
            {"hard_block_tokens": "2,000,000"},
            2_000_000,
        ),
    ],
)
def test_the_strictest_value_counts_until_the_file_is_repaired(
    monkeypatch, tmp_path, name, start, later, expected
):
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    monkeypatch.setattr(config_loader, "_config", None)
    names = ("spend_guard", "tokenpak_guard")
    path.write_text(json.dumps(dict(zip(names, start))), encoding="utf-8")
    config_loader.load_config()
    later = later if isinstance(later, tuple) else (start[0], later)
    path.write_text(json.dumps(dict(zip(names, later))), encoding="utf-8")
    assert getattr(guard_snapshot_endpoint._effective_config(), name) == expected


@pytest.mark.parametrize("start", [1_000_000, 600_000, 0])
def test_an_earlier_hard_stop_of_0_does_not_switch_a_damaged_one_off(monkeypatch, tmp_path, start):
    """With a hold of 0, a hard stop of 0 is off: each request can be approved."""
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    monkeypatch.setattr(config_loader, "_config", None)
    raw = {"spend_guard": {"block_tokens": 0, "hard_block_tokens": 0}}
    path.write_text(json.dumps({**raw, "tokenpak_guard": {"hard_block_tokens": start}}))
    config_loader.load_config()
    path.write_text(json.dumps({**raw, "tokenpak_guard": {"hard_block_tokens": "1,000,000"}}))
    cfg = guard_snapshot_endpoint._effective_config()
    assert (cfg.block_tokens, cfg.hard_block_tokens) == (0, start or 1_000_000)
    assert verdict(cfg, 1_100_000, "unknown-model") == "hard_block"
    assert verdict(cfg, 10, "unknown-model") == "block"


def test_a_damaged_variable_leaves_the_value_of_the_file(monkeypatch):
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_TOKENS", "many")
    for value, expected in ((0, 500_000), (2_000_000, 2_000_000)):  # A 0 gets the hold.
        cfg = policy.load_config({"spend_guard": {"hard_block_tokens": value}})
        assert cfg.hard_block_tokens == expected


def test_the_built_in_hard_stop_has_one_value():
    assert policy.TokenPakGuardConfig().hard_block_tokens == config_loader.HARD_BLOCK_TOKENS


@pytest.mark.parametrize("empty", [None, ""])
@pytest.mark.parametrize("name", VALID)
def test_a_damaged_value_over_an_empty_one_is_not_a_missing_one(monkeypatch, tmp_path, name, empty):
    """At the start the built-in token limits count, later the value from the start."""
    raw = {"spend_guard": {name: empty}, "tokenpak_guard": {name: "$5"}}
    assert config_loader.guard_settings(raw)[name] == "$5"
    assert policy.load_config(raw).fixed_limit_unreadable == name.endswith("_tokens")
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    monkeypatch.setattr(config_loader, "_config", None)
    path.write_text(json.dumps({**raw, "tokenpak_guard": {name: VALID[name]}}), encoding="utf-8")
    config_loader.load_config()
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert getattr(guard_snapshot_endpoint._effective_config(), name) == VALID[name]


def _window(seconds, nested=True):
    """A section with a rolling window; "none" is a block without one."""
    if seconds == "none":
        return {"rolling_caps": {"per_fleet": {"max_cost_usd": 5}}}
    if nested:
        return {"rolling_caps": {"window_seconds": seconds}}
    return {"rolling_caps_window_seconds": seconds}


@pytest.mark.parametrize("nested", [True, False])
@pytest.mark.parametrize("bad", ["1d", False, 0.5, -1, math.nan])
def test_instead_of_a_damaged_rolling_window_the_longest_valid_one_counts(monkeypatch, bad, nested):
    def seconds(*sections, older=None):
        data = dict(zip(config_loader.GUARD_SECTIONS, sections))
        if older:
            data = config_loader.with_guard_settings(data, {"spend_guard": older})
        return policy.load_config(data).rolling_caps_window_seconds

    day, wrong = _window(86_400), _window(bad, nested)
    assert seconds(day, wrong) == seconds(day, {}, wrong) == seconds({}, day, wrong) == 86_400
    assert seconds(_window(86_400, False), {}, wrong) == 86_400
    assert seconds(day, _window(7_200), wrong) == seconds(_window(7_200), day, wrong) == 86_400
    assert seconds(wrong, older=day) == 86_400
    assert seconds(_window(60), {}, wrong) == 3_600
    # Alone, a negative one stays: the durable store refuses each request with it.
    alone = -1 if bad == -1 and not nested else 3_600
    assert seconds(wrong, _window("none")) == alone
    # Valid ones count as before: the last block alone.
    assert seconds(day, _window(7_200)) == seconds(wrong, _window(7_200)) == 7_200
    # A damaged one in a block that does not count changes nothing.
    assert seconds(wrong, _window(600)) == 600
    assert seconds(day, wrong, _window("none")) == (3_600 if nested else 86_400)
    flat = {**_window(7_200, False), **_window(bad)}
    assert seconds(flat, _window("none")) == 7_200
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_WINDOW_SECONDS", str(bad))
    assert seconds(day) == 86_400
    assert seconds(_window(60)) == 3_600


def test_a_negative_cap_stays_when_no_value_is_valid(monkeypatch):
    """The durable store refuses each request with it."""
    name = "rolling_caps_per_fleet_max_cost_usd"
    for pair in ((-1, "many"), ("many", -1)):
        raw = {"spend_guard": {name: pair[0]}, "tokenpak_guard": {name: pair[1]}}
        assert getattr(policy.load_config(raw), name) == -1
    window = "rolling_caps_window_seconds"
    # A valid one counts before it, also from a block that is not used.
    raw = {
        "spend_guard": _window(7_200),
        "tip_spend_guard": _window(-1, False),
        "tokenpak_guard": _window("many"),
    }
    assert policy.load_config(raw).rolling_caps_window_seconds == 7_200
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_WINDOW_SECONDS", "many")
    assert getattr(policy.load_config({"spend_guard": {window: -1}}), window) == -1


LOW = "counts as written: requests between the two are refused, not held."


def test_the_check_says_when_a_hard_stop_is_below_the_hold(monkeypatch):
    def low(guard):
        return [(p.name, p.error) for p in check_settings(guard) if LOW in p.text]

    dollars = {"block_cost_usd": 10, "hard_block_cost_usd": 5}
    assert low({"spend_guard": dollars}) == [("spend_guard.hard_block_cost_usd", False)]
    # The built-in hold is 500,000.
    tokens = {"tokenpak_guard": {"hard_block_tokens": 300_000}}
    assert low(tokens) == [("tokenpak_guard.hard_block_tokens", False)]
    assert low({"tokenpak_guard": {"hard_block_tokens": 0, "block_cost_usd": 10}}) == []
    assert low({"tokenpak_guard": {"block_tokens": 7, "hard_block_tokens": 7}}) == []
    assert low({"tokenpak_guard": {"block_tokens": 2_000_000}}) == []

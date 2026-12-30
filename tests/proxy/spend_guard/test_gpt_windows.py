# SPDX-License-Identifier: Apache-2.0
"""GPT-5 and later models: their windows, encrypted reasoning, and the user's fixed limits."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from itertools import product
from pathlib import Path

import pytest

from tokenpak.proxy._guard_limit_rules import model_limits, recent_model_limits
from tokenpak.proxy.tokenpak_guard import orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard._context_window import get_model_max_context
from tokenpak.proxy.tokenpak_guard.contracts import _readable_micros
from tokenpak.proxy.tokenpak_guard.estimator import _CREATES_BATCH, InputSize, _priced, estimate
from tokenpak.proxy.tokenpak_guard.pending import PendingStore
from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig, decide, load_config

from . import decision_grid

SMALL, LARGE = "gpt-5.3-codex", "gpt-6.3-astra"  # fixed limits, and a window of 922,000
WINDOW_HOLD = "projected_exceeds_context_window_percent"
WINDOW_STOP = "projected_exceeds_context_window_hard_stop"
FIXED_HOLD, FIXED_STOP = "projected_tokens_exceeded", "projected_tokens_exceed_hard_block"
SENT = ("allow", "warn")
USER_STOP = (300_000, 250_000, FIXED_STOP)
DOLLAR_STOP = "projected_cost_exceeds_hard_block"
HEADERS = {"X-TokenPak-Agent": "fixture"}
FIXTURE = Path(__file__).parents[2] / "fixtures" / "guard_decisions_c3465925.json"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for prefix in ("TOKENPAK_GUARD_", "TOKENPAK_SPEND_GUARD_"):
        for name in ("BLOCK_TOKENS", "HARD_BLOCK_TOKENS"):
            monkeypatch.delenv(prefix + name, raising=False)
    usage_anchor.reset_for_testing()
    yield
    usage_anchor.reset_for_testing()


@pytest.fixture
def cfg(tmp_path):
    return TokenPakGuardConfig(audit_db_path=str(tmp_path / "guard.db"), rolling_caps_enabled=False)


def wire(body):
    return json.dumps(body).encode()


def reasoning(chars):
    return {"type": "reasoning", "summary": [], "encrypted_content": "E" * chars}


def body(model, visible, encrypted=0, **more):
    items = [{"role": "user", "content": "x" * (4 * visible)}]
    if encrypted:
        items.append(reasoning(encrypted))
    return {"model": model, "input": [*items, {"role": "user", "content": "go on"}], **more}


def run(request, cfg, session="s"):
    return orchestrator.evaluate(
        wire(request),
        request["model"],
        session,
        HEADERS,
        target_url="https://example.invalid/v1/responses",
        config=cfg,
    )


def verdict(request, cfg=None, **more):
    model = request["model"]
    raw = wire(request)
    risk = estimate(raw, model, projection=usage_anchor.project(raw, model, "s"))
    window = get_model_max_context(model)
    return decide(risk, cfg or TokenPakGuardConfig(), model_max_context_tokens=window, **more)


def counted(request, items, tokens):
    """The provider counted the first items of the request."""
    usage_anchor.record_completed(
        wire({**request, "input": request["input"][:items]}),
        request["model"],
        "s",
        {"input_tokens": tokens},
        provider="openai",
        started_at=1.0,
    )


# -- 5a: encrypted reasoning asks, and never refuses by tokens ---------------------------


@pytest.mark.parametrize("approval", ["yes", "[TPK: allow=once]"])
@pytest.mark.parametrize(
    "request_body, reason",
    [
        (body(LARGE, 400_000, 2_200_000), WINDOW_HOLD),
        (body(SMALL, 90_000, 4_400_000), FIXED_HOLD),
    ],
)
def test_encrypted_reasoning_above_the_hard_stop_is_a_hold_that_yes_releases(
    cfg, request_body, reason, approval
):
    held = run(request_body, cfg)
    assert (held.kind, held.decision.reason) == ("block", reason)
    assert held.decision.requires_approval and held.decision.held_by_encrypted_reasoning
    error = json.loads(held.response_body)["error"]
    tokens = held.decision.risk.encrypted_reasoning_tokens
    assert error["input_breakdown"]["encrypted_reasoning_tokens"] == tokens
    assert f"{tokens:,} tokens for encrypted reasoning" in error["message"]
    assert "Without them, the request stays below the limit that holds it." in error["message"]
    sent = run({"model": request_body["model"], "input": approval}, cfg)
    assert (sent.kind, sent.body) == ("replay", wire(request_body))
    assert PendingStore(cfg.audit_db_path).get_by_id(held.pending_id).status == "consumed"


@pytest.mark.parametrize("model", ["gpt-5.5", "gpt-unlisted"])
def test_encrypted_reasoning_does_not_reach_the_fixed_hard_stop_either(model):
    result = verdict(body(model, 90_000, 4_400_000))
    assert (result.decision, result.reason) == ("block", FIXED_HOLD)
    assert result.requires_approval and result.held_by_encrypted_reasoning


def test_an_earlier_provider_count_does_not_turn_the_hold_into_a_refusal():
    request = body(LARGE, 400_000, 2_200_000)
    counted(request, 2, 450_000)
    result = verdict(request)
    assert (result.decision, result.requires_approval) == ("block", True)
    # The provider has counted this reasoning. Its real size is in the 450,000.
    known = result.risk.projected_input_tokens - result.risk.encrypted_reasoning_tokens
    assert 450_000 < known < 450_010


def test_new_reasoning_behind_a_provider_count_is_uncertain():
    request = body(LARGE, 700_000, 1_000_000)
    counted(request, 1, 700_000)
    result = verdict(request)
    assert result.risk.encrypted_reasoning_tokens == 250_000
    assert (result.decision, result.requires_approval) == ("block", True)


def test_reasoning_behind_stored_or_rewritten_history_is_uncertain():
    counted(body(LARGE, 700_000), 1, 700_000)
    stored = {**body(LARGE, 10, 1_000_000), "previous_response_id": "resp_1"}
    result = verdict(stored)
    assert result.risk.encrypted_reasoning_tokens == 250_000
    assert (result.decision, result.requires_approval) == ("block", True)
    other = body(LARGE, 20_000, 3_720_000)  # not a continuation
    result = verdict(other)
    assert result.risk.encrypted_reasoning_tokens > 0
    assert (result.decision, result.requires_approval) == ("block", True)


@pytest.mark.parametrize(
    "model, limits, over, below, reason",
    [
        (LARGE, {}, 922_000, 921_900, WINDOW_STOP),
        (SMALL, {}, 1_000_000, 900_000, FIXED_STOP),
        ("gpt-unlisted", {}, 1_000_000, 900_000, FIXED_STOP),
        (SMALL, {"block_tokens": 100_000, "hard_block_tokens": 300_000}, *USER_STOP),
        (LARGE, {"user_block_tokens": 100_000, "user_hard_block_tokens": 300_000}, *USER_STOP),
        (LARGE, {"user_hard_block_tokens": 300_000}, *USER_STOP),
    ],
)
@pytest.mark.parametrize("encrypted", [0, 400_000])
def test_a_visible_overrun_is_still_refused(cfg, model, limits, over, below, reason, encrypted):
    for name, value in limits.items():
        setattr(cfg, name, value)
    refused = run(body(model, over, encrypted), cfg)
    assert (refused.kind, refused.decision.reason) == ("hard_block", reason)
    assert refused.decision.requires_approval is False
    message = json.loads(refused.response_body)["error"]["message"]
    assert ("reaches the hard limit even without them" in message) is bool(encrypted)
    assert run({"model": model, "input": "[TPK: allow=once] go"}, cfg).kind != "replay"
    # Below it, a "yes" can send the request.
    if encrypted or len(limits) != 1:  # without a hold of the user, 200,000 tokens are sent
        assert verdict(body(model, below, encrypted), cfg).requires_approval


def test_a_provider_count_above_the_window_is_refused_whatever_the_reasoning_is():
    request = body(LARGE, 90_000, 800_000)
    counted(request, 2, 923_000)
    assert verdict(request).reason == WINDOW_STOP


def test_the_same_shape_in_a_tool_result_is_text():
    output = {"type": "function_call_output", "call_id": "c", "output": [reasoning(4_000_000)]}
    request = {"model": LARGE, "input": [{"role": "user", "content": "go"}, output]}
    result = verdict(request)
    assert result.risk.encrypted_reasoning_tokens == 0
    assert result.reason == WINDOW_STOP


@pytest.mark.parametrize("value", [None, 7, ["x"], {"a": "b"}, ""])
def test_a_malformed_reasoning_item_is_no_reasoning(value):
    request = body(SMALL, 10)
    request["input"].append({"type": "reasoning", "encrypted_content": value})
    assert verdict(request).risk.encrypted_reasoning_tokens == 0


def test_reasoning_counts_in_the_limit_of_a_directive():
    from tokenpak.proxy.tokenpak_guard.contracts import TIPDirective

    tip = TIPDirective(allow_scope="once", max_tokens=150_000)
    result = verdict(body(SMALL, 90_000, 400_000), tip=tip)
    assert (result.reason, result.requires_approval) == ("projected_exceeds_tip_ceiling", True)
    assert result.held_by_encrypted_reasoning


def test_a_batch_leaves_reasoning_out_of_its_hard_stops_only():
    requests = [{"params": body(LARGE, 400_000, 2_200_000)}, {"params": body(LARGE, 10)}]
    token = _CREATES_BATCH.set(True)
    try:
        risk = estimate(wire({"requests": requests}), "")
    finally:
        _CREATES_BATCH.reset(token)
    assert risk.encrypted_reasoning_tokens == 550_000
    result = decide(risk, TokenPakGuardConfig(block_tokens=9_000_000, hard_block_tokens=9_000_000))
    assert (result.reason, result.requires_approval) == (WINDOW_HOLD, True)


# -- 5b: the hard dollar limit is as strong as before ------------------------------------


@pytest.mark.parametrize("request_body", [r for _, r in decision_grid.reasoning_examples()])
def test_reasoning_alone_over_the_hard_dollar_limit_is_refused_for_good(cfg, request_body):
    risk = verdict(request_body).risk
    rate = risk.rates["input"]
    without = risk._readable_cost_usd - risk.encrypted_reasoning_tokens * rate / 1_000_000
    cfg.hard_block_cost_usd = (without + risk._readable_cost_usd) / 2
    # Its tokens alone: a hold for the window, nothing for the fixed limits.
    assert verdict(request_body).requires_approval is (request_body["model"] == LARGE)
    refused = run(request_body, cfg)
    assert (refused.kind, refused.decision.reason) == ("hard_block", DOLLAR_STOP)
    assert refused.decision.requires_approval is False and refused.pending_id is None
    assert "This dollar limit counts them." in json.loads(refused.response_body)["error"]["message"]
    for approval in ("yes", "[TPK: allow=once] go on", "[TPK: bypass=on] go on"):
        first = {**request_body, "input": [*request_body["input"][:-1]]}
        first["input"].append({"role": "user", "content": approval})
        assert run(first, cfg).kind == "hard_block"


def test_the_examples_have_the_same_cost_and_hard_dollar_result_as_before():
    before = json.loads(FIXTURE.read_text(encoding="utf-8"))["dollar_limits"]
    now = json.loads(json.dumps(decision_grid.dollar_limits()))
    assert now == before
    assert {hit for *_, refused in now for hit in refused.values()} == {True, False}


def test_the_allowance_for_unreadable_content_is_the_same_field_as_before():
    request = body(SMALL, 90_000, 400_000)
    url = {"type": "input_image", "image_url": "https://example.invalid/a.png"}
    request["input"].append({"role": "user", "content": [url]})
    risk = verdict(request).risk
    alone = verdict({**request, "input": [request["input"][-1]]}).risk
    assert risk.unreadable_input_tokens == alone.unreadable_input_tokens > 0
    assert risk.encrypted_reasoning_tokens == 100_000
    assert _readable_micros(risk) < round(risk.projected_cost_usd * 1_000_000)


# -- 5c: other models are as before ------------------------------------------------------


@pytest.mark.parametrize("part", ["decisions", "estimates"])
def test_models_that_had_a_window_get_the_decisions_of_the_last_commit_before(part):
    before = json.loads(FIXTURE.read_text(encoding="utf-8"))[part]
    now = json.loads(json.dumps(getattr(decision_grid, part)()))
    if part == "decisions":
        names = decision_grid.case_names()
        assert len(names) == len(before["cases"]) == len(now["cases"])
        for case, old_row, new_row in zip(names, before["cases"], now["cases"]):
            old = [before["outcomes"][n] for n in before["rows"][old_row]]
            new = [now["outcomes"][n] for n in now["rows"][new_row]]
            assert new == old, case
        kinds = {outcome[0] for outcome in now["outcomes"]}
        assert kinds == {"allow", "warn", "block", "hard_block"}
    else:
        assert now == before


# -- 5c: a long session ------------------------------------------------------------------


@pytest.fixture(scope="module")
def sessions():
    """Before and now: the decision for each request of a session, by its real tokens."""
    before = json.loads(FIXTURE.read_text(encoding="utf-8"))["sessions"]
    now = json.loads(json.dumps(decision_grid.sessions()))
    assert before["first_at"].keys() == now["first_at"].keys()
    for found in (before, now):
        for key, runs in found["first_at"].items():
            found["first_at"][key] = [(real, *found["outcomes"][n]) for real, n in runs]
    return before["first_at"], now["first_at"]


def fixed_keys(sessions, limits, share):
    end = f"limits={limits}, share={share}"
    models = (*decision_grid.FIXED_MODELS, SMALL)
    keys = [k for k in sessions[0] if k.split(",")[0] in models and k.endswith(end)]
    assert len(keys) == len(models)
    return keys


def test_the_sessions_have_each_gpt_model_of_the_catalog_without_a_window():
    from tokenpak.models import get_registry

    names = {info.model_id for info in get_registry().all_models()}
    newer = {name for name in names if name.startswith(("gpt-5", "gpt-6"))}
    without = {name for name in newer if get_model_max_context(name) is None}
    assert without and without <= set(decision_grid.FIXED_MODELS)
    assert not any(get_model_max_context(name) for name in decision_grid.FIXED_MODELS)


@pytest.mark.timeout(600)  # The fixture compares many thousand requests.
@pytest.mark.parametrize("share", decision_grid.REASONING_SHARES)
def test_a_session_on_fixed_limits_has_the_decisions_of_the_last_commit_before(sessions, share):
    before, now = sessions
    for key in fixed_keys(sessions, "default", share):
        assert now[key] == before[key], key
        assert "hard_block" not in {decision for _, decision, *_ in now[key]}


@pytest.mark.timeout(600)  # The fixture compares many thousand requests.
@pytest.mark.parametrize("share", decision_grid.REASONING_SHARES)
def test_only_a_hard_stop_by_encrypted_reasoning_becomes_a_hold(sessions, share):
    """With a hold of the user at 200,000 and a hard stop at 300,000 tokens."""
    before, now = sessions
    changed = set()
    for key in fixed_keys(sessions, "user", share):
        if now[key] == before[key]:
            continue
        changed.add(key.split(",")[0])
        *same, (_, refused, reason, *_) = before[key]
        assert (refused, reason) == ("hard_block", FIXED_STOP), key
        # The hold in front of it goes on.
        assert now[key] == same and same[-1][1:4] == ("block", FIXED_HOLD, True), key
    openai = set(decision_grid.FIXED_MODELS) - {"codex", "unlisted-model"}
    assert changed == (openai if share >= 1.2 else set())


@pytest.mark.timeout(600)
@pytest.mark.parametrize(
    "share, before_at, now_at",
    [
        (0, 515_000, 835_000),
        (0.6, 435_000, 735_000),
        (1.2, 395_000, 655_000),
        (2.4, 335_000, 535_000),
        (4.8, 235_000, 395_000),
    ],
)
def test_a_new_window_holds_a_session_later_and_does_not_refuse_it(
    sessions, share, before_at, now_at
):
    key = f"{decision_grid.NEW_WINDOW}, step=20000, limits=default, share={share}"
    first = [
        next(real for real, decision, *_ in found[key] if decision not in SENT)
        for found in sessions
    ]
    assert first == [before_at, now_at]
    assert "hard_block" not in {decision for _, decision, *_ in sessions[1][key]}


# -- Point 3: the fixed limits of the user -----------------------------------------------


def configured(monkeypatch, source, **limits):
    if source.startswith("TOKENPAK"):
        for name, value in limits.items():
            monkeypatch.setenv(source + name.upper(), str(value))
        return load_config({})
    return load_config({source: limits})


SOURCES = ["tokenpak_guard", "spend_guard", "TOKENPAK_GUARD_", "TOKENPAK_SPEND_GUARD_"]


@pytest.mark.parametrize("source", SOURCES)
def test_a_fixed_limit_of_the_user_counts_input_and_output(monkeypatch, source):
    config = configured(monkeypatch, source, block_tokens=300_000, hard_block_tokens=600_000)
    small = body(LARGE, 290_000, max_output_tokens=5_000)
    assert verdict(small, config).decision in SENT
    held = verdict({**small, "max_output_tokens": 20_000}, config)
    assert (held.reason, held.requires_approval) == (FIXED_HOLD, True)
    assert held.threshold_hit == "block_tokens>=300000 max_context=922000"
    refused = verdict({**small, "max_output_tokens": 310_000}, config)
    assert (refused.reason, refused.requires_approval) == (FIXED_STOP, False)


@pytest.mark.parametrize("source", SOURCES)
def test_each_fixed_limit_counts_only_if_the_user_set_it(monkeypatch, source):
    """Also when the value is the built-in one."""
    above_hold, above_stop = body(LARGE, 510_000), body(LARGE, 100, max_output_tokens=1_000_000)
    assert verdict(above_hold, load_config({})).decision in SENT
    assert verdict(above_stop, load_config({})).decision in SENT
    hold = configured(monkeypatch, source, block_tokens=500_000)
    assert (hold.user_block_tokens, hold.user_hard_block_tokens) == (500_000, None)
    assert verdict(above_hold, hold).reason == FIXED_HOLD
    assert verdict(above_stop, hold).requires_approval  # held, not refused
    for prefix in ("TOKENPAK_GUARD_", "TOKENPAK_SPEND_GUARD_"):
        monkeypatch.delenv(prefix + "BLOCK_TOKENS", raising=False)
    stop = configured(monkeypatch, source, hard_block_tokens=1_000_000)
    assert (stop.user_block_tokens, stop.user_hard_block_tokens) == (None, 1_000_000)
    assert verdict(above_hold, stop).decision in SENT
    assert verdict(above_stop, stop).reason == FIXED_STOP


def test_the_built_in_hold_does_not_raise_a_lower_hard_stop_of_the_user():
    config = load_config({"tokenpak_guard": {"hard_block_tokens": 300_000}})
    refused = verdict(body(LARGE, 310_000), config)
    assert (refused.reason, refused.requires_approval) == (FIXED_STOP, False)
    # Reasoning that reaches it asks.
    result = verdict(body(LARGE, 200_000, 600_000), config)
    assert (result.reason, result.requires_approval) == (FIXED_HOLD, True)
    assert result.threshold_hit.startswith("hard_block_tokens>=300000")
    assert verdict(body(LARGE, 200_000, 600_000), config, request_soft_approved=True).approved
    assert verdict(body(SMALL, 310_000), config).reason == FIXED_STOP


VALUES = (None, 0, 100_000, 300_000, 500_000, 700_000, 1_000_000, 1_200_000)


@pytest.mark.parametrize("hold_from", ["file", "env"])
@pytest.mark.parametrize("stop_from", ["file", "env"])
@pytest.mark.parametrize("name", ["new", "old"])
def test_both_fixed_limits_in_each_order_and_from_each_source(
    monkeypatch, name, hold_from, stop_from
):
    """Each number as written. Without a window, a stop that is off or not set follows the hold."""
    section, prefix = {
        "new": ("tokenpak_guard", "TOKENPAK_GUARD_"),
        "old": ("spend_guard", "TOKENPAK_SPEND_GUARD_"),
    }[name]
    for hold, stop in product(VALUES, VALUES):
        file = {}
        for key, value, source in (
            ("block_tokens", hold, hold_from),
            ("hard_block_tokens", stop, stop_from),
        ):
            monkeypatch.delenv(prefix + key.upper(), raising=False)
            if value is not None and source == "env":
                monkeypatch.setenv(prefix + key.upper(), str(value))
                file[key] = 7  # The environment wins.
            elif value is not None:
                file[key] = value
        config = load_config({section: file})
        case = (hold, stop)
        assert (config.user_block_tokens, config.user_hard_block_tokens) == case
        old_hold = 500_000 if hold is None else hold
        old_stop = stop or max(1_000_000 if stop is None else 0, old_hold)
        assert (config.block_tokens, config.hard_block_tokens) == (old_hold, old_stop), case
        for tokens in (50_000, 200_000, 400_000, 600_000, 800_000):
            expected = {
                LARGE: _verdict(tokens, hold, stop),
                SMALL: _verdict(tokens, old_hold, old_stop),
            }
            for model, wanted in expected.items():
                result = decide(
                    _risk(model, tokens),
                    config,
                    model_max_context_tokens=get_model_max_context(model),
                )
                shown = "sent" if result.decision in SENT else result.decision
                assert shown == wanted, (model, tokens, case)


def _verdict(tokens, hold, stop):
    total = tokens + 1_000
    if stop and total >= stop:  # A hard stop of 0 is off.
        return "hard_block"
    return "block" if hold is not None and total >= hold else "sent"


def _risk(model, tokens):
    return _priced({"max_output_tokens": 1_000}, model, InputSize(fresh=tokens))


def test_a_hard_stop_below_the_hold_refuses():
    """The example of the documentation: the hold is the built-in number, but written."""
    limits = {"block_tokens": 500_000, "hard_block_tokens": 300_000}
    config = load_config({"tokenpak_guard": limits})
    refused = verdict(body(LARGE, 310_000), config)
    assert (refused.reason, refused.requires_approval) == (FIXED_STOP, False)
    assert refused.threshold_hit == "hard_block_tokens>=300000"
    # Only encrypted reasoning reaches it: a hold, at the lower one of the two numbers.
    asked = verdict(body(LARGE, 200_000, 600_000), config)
    assert (asked.reason, asked.requires_approval) == (FIXED_HOLD, True)
    assert asked.threshold_hit.startswith("hard_block_tokens>=300000")
    assert [entry["tokens"] for entry in model_limits(config, LARGE)["hard_stop"]] == [
        922_000,
        300_000,
    ]


@pytest.mark.parametrize("value", ["many", None, "", [], "1.5"])
def test_a_value_that_is_no_number_is_not_a_limit_of_the_user(value):
    config = load_config({"tokenpak_guard": {"block_tokens": value, "hard_block_tokens": value}})
    assert (config.user_block_tokens, config.user_hard_block_tokens) == (None, None)
    # A damaged value counts the built-in limits, an empty one is not set.
    expected = SENT if value in (None, "") else ("block",)
    assert verdict(body(LARGE, 510_000), config).decision in expected


def test_the_environment_wins_over_the_file_and_the_new_name_over_the_old(monkeypatch):
    file = {"tokenpak_guard": {"block_tokens": 1}}
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_BLOCK_TOKENS", "200000")
    assert load_config(file).user_block_tokens == 200_000
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "300000")
    assert load_config(file).user_block_tokens == 300_000
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "many")
    assert load_config(file).user_block_tokens == 200_000


@pytest.mark.parametrize("model", ["claude-opus-4-8", "gemini-3.6-flash", "gpt-4.1", "o3"])
def test_other_models_with_a_window_still_ignore_the_fixed_limits(model):
    config = load_config({"tokenpak_guard": {"block_tokens": 1, "hard_block_tokens": 2}})
    request = {"model": model, "messages": [{"role": "user", "content": "x" * 40_000}]}
    assert verdict(request, config).decision == "allow"


def test_the_stricter_of_window_and_fixed_limit_wins():
    config = load_config({"tokenpak_guard": {"block_tokens": 400_000}})
    assert verdict(body(LARGE, 900_000), config).reason == WINDOW_HOLD
    assert verdict(body(LARGE, 410_000), config).reason == FIXED_HOLD
    assert verdict(body(LARGE, 922_000), config).reason == WINDOW_STOP
    # A lasting grant is for the window only, as for a model without a window.
    assert verdict(body(LARGE, 410_000), config, context_soft_approved=True).reason == FIXED_HOLD
    assert verdict(body(LARGE, 410_000), config, request_soft_approved=True).approved


def test_a_batch_checks_the_request_with_the_largest_sum_too():
    requests = [
        {"params": body(LARGE, 50_000, max_output_tokens=1_000)},
        {"params": body(LARGE, 40_000, max_output_tokens=128_000)},
    ]
    config = load_config({"tokenpak_guard": {"block_tokens": 160_000}})
    token = _CREATES_BATCH.set(True)
    try:
        risk = estimate(wire({"requests": requests}), "")
    finally:
        _CREATES_BATCH.reset(token)
    risk._whole = None  # the sum over the batch is another check
    assert decide(risk, config).reason == FIXED_HOLD


# -- Point 4: which rule applies ---------------------------------------------------------


def test_the_rules_of_a_model():
    default = load_config({})
    limits = model_limits(default, LARGE)
    assert limits["rules"] == ["window_percent"]
    assert limits["hold"] == [{"rule": "window_percent", "tokens": 829_800, "counts": "input"}]
    assert limits["text"] == (
        "hold at 829,800 input tokens (90% of the window); "
        "hard stop at 922,000 input tokens (100% of the window)"
    )
    limits = model_limits(default, "gpt-5.5")
    assert (limits["context_window"], limits["rules"]) == (None, ["default_fixed_limit"])
    user = load_config({"tokenpak_guard": {"block_tokens": 300_000}})
    limits = model_limits(user, LARGE)
    assert limits["rules"] == ["window_percent", "user_fixed_limit"]
    assert [entry["tokens"] for entry in limits["hold"]] == [829_800, 300_000]
    assert [entry["tokens"] for entry in limits["hard_stop"]] == [922_000]
    assert "hold at 300,000 input + output tokens (your fixed limit)" in limits["text"]
    limits = model_limits(user, "gpt-5.5")
    assert limits["rules"] == ["user_fixed_limit", "default_fixed_limit"]
    assert model_limits(user, "claude-opus-4-8")["rules"] == ["window_percent"]


def test_the_limit_list_names_the_hard_stop_that_the_user_wrote():
    """Without a window, a hard stop of 0 gets the value of the hold."""
    config = load_config({"tokenpak_guard": {"hard_block_tokens": 0}})
    limits = model_limits(config, "gpt-5.5")
    assert [entry["tokens"] for entry in limits["hard_stop"]] == [500_000]
    assert limits["text"].endswith(
        "hard stop at 500,000 input + output tokens (your fixed limit of 0, raised to block_tokens)"
    )
    assert "raised" not in model_limits(config, LARGE)["text"]
    config = load_config({"tokenpak_guard": {"hard_block_tokens": 600_000}})
    assert "raised" not in model_limits(config, "gpt-5.5")["text"]


def ledger(path, models):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE requests (timestamp TEXT, model TEXT)")
        conn.executemany("INSERT INTO requests VALUES ('2026-12-29', ?)", [(m,) for m in models])
        conn.commit()
    return path


def test_a_secret_in_the_name_of_a_model_is_hidden_and_the_rule_is_that_of_the_name(tmp_path):
    secret = "AKIA" + "QZ7RTYLK3MNBV8WX"
    names = [f"claude-sonnet-4-5-{secret}", secret]
    found = recent_model_limits(load_config({}), ledger(tmp_path / "a.db", names), None)
    assert not any(secret in str(entry) for entry in found)
    assert [entry["context_window"] for entry in found] == [None, 200_000]
    assert found[1]["model"].startswith("claude-sonnet-4-5-[REDACTED")


def test_names_that_become_equal_do_not_hide_a_stricter_rule(tmp_path, monkeypatch):
    from tokenpak.proxy import _guard_limit_rules

    first, second = ("AKIA" + "QZ7RTYLK3MNBV8W" + last for last in "XY")
    windows = {first: 1_000_000, second: 200_000}
    monkeypatch.setattr(_guard_limit_rules, "get_model_max_context", windows.get)
    same = ["AKIA" + "QZ7RTYLK3MNBV8" + last for last in ("AA", "AB", "AC")]
    path = ledger(tmp_path / "a.db", ["gpt-5.5", second, first, *same])
    found = recent_model_limits(load_config({}), path, None, most=4)
    # The three without a window are one entry and do not take the place of the others.
    assert [entry["context_window"] for entry in found] == [None, 1_000_000, 200_000, None]
    assert len({entry["model"] for entry in found[:3]}) == 1
    assert found[3]["model"] == "gpt-5.5"


def test_a_ledger_that_cannot_be_read_is_not_one_without_requests(tmp_path):
    path = tmp_path / "monitor.db"
    assert recent_model_limits(load_config({}), path, 24) == []
    path.write_bytes(b"no database")
    assert recent_model_limits(load_config({}), path, 24) is None


# -- Older OpenAI models with a window ---------------------------------------------------


def test_reasoning_alone_holds_an_older_openai_model_with_a_window_too():
    before = json.loads(FIXTURE.read_text(encoding="utf-8"))["windowed_reasoning"]
    now = json.loads(json.dumps(decision_grid.windowed_reasoning()))
    assert now.keys() == before.keys()
    changed = set()
    for case, old in before.items():
        if now[case] != old:
            changed.add(case.split(", ", 1)[1])
            assert old[:3] == ["hard_block", WINDOW_STOP, False], case
            assert now[case][:3] == ["block", WINDOW_HOLD, True], case
    # In windows. A visible overrun (1.05) stays refused.
    assert changed == {
        "visible=0.5, reasoning=0.7",
        *(f"visible=0.95, reasoning={share}" for share in (0.1, 0.42, 0.7)),
    }


def test_a_rolling_cap_refuses_an_estimate_without_the_new_field(cfg):
    from types import SimpleNamespace

    from tokenpak.proxy.tokenpak_guard.rolling_caps import CapBreach

    risk = SimpleNamespace(
        projected_cost_usd=1.0,
        projected_input_tokens=10,
        projected_output_tokens=1,
        unreadable_input_tokens=0,
    )
    breach = CapBreach("per_fleet_tokens_total", "", 3600, 1, 1, 11, 60)
    refused = orchestrator._refuse_rolling_cap(cfg, "s", breach, risk, None)
    assert (refused.kind, refused.http_status) == ("block", 402)

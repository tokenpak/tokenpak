# SPDX-License-Identifier: Apache-2.0
"""Two estimates of the input of a request: the current one, and an alternative.

The alternative is ``project_shadow``. It is for a comparison without a provider only. Here are
the cases in which it must give the current estimate back, and the proof that decisions,
reservations and bills use the current estimate alone. All text and all counts are synthetic.
"""

from __future__ import annotations

import ast
import json
import sqlite3
from contextlib import closing
from dataclasses import fields, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import tokenpak
from scripts.eval import guard_cases as cases
from scripts.eval import guard_projection as replay
from tests.proxy.test_usage_anchor_forwarding import proxy_domain  # noqa: F401
from tokenpak.proxy import monitor
from tokenpak.proxy.tokenpak_guard import shadow_projection, usage_anchor
from tokenpak.proxy.tokenpak_guard._context_window import get_model_max_context
from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate
from tokenpak.proxy.tokenpak_guard.estimator import estimate
from tokenpak.proxy.tokenpak_guard.policy import decide, load_config
from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting
from tokenpak.proxy.tokenpak_guard.shadow_projection import ShadowRouteSpec, project_shadow

MODEL = "gpt-6.3-astra"
UNLISTED = "gpt-6.3-unlisted-sample"
WINDOW = 922_000

TEXT = {"type": "message", "role": "user", "content": "x" * 960_000}
OPAQUE = {"type": "reasoning", "encrypted_content": "a" * 1_040_000}
NEXT = {"type": "message", "role": "user", "content": "y" * 400}
COUNTED = (240_000, 235_000, 333)
CURRENT = 500_110  # The current estimate for the text, the encrypted item and the next question.

WHO = {"client": "codex", "profile": "work", "session": "thread-a"}
ROUTE = ShadowRouteSpec("sample-route", "openai-codex", MODEL, "input", WINDOW, **WHO)


def body(*items, model=MODEL, **more) -> bytes:
    return json.dumps({"model": model, "input": items, **more}, separators=(",", ":")).encode()


BEFORE = body(TEXT, OPAQUE)
AFTER = body(TEXT, OPAQUE, NEXT)


@pytest.fixture(autouse=True)
def no_anchor():
    usage_anchor.reset_for_testing()
    yield
    usage_anchor.reset_for_testing()


def measured(before: bytes, after: bytes, session: str = "thread-a"):
    """What the provider counted before, and the current estimate for the next request."""
    total, cached, output = COUNTED
    usage = {
        "input_tokens": total,
        "input_tokens_details": {"cached_tokens": cached},
        "output_tokens": output,
    }
    usage_anchor.record_completed(
        before, MODEL, session, usage, provider="openai-codex", started_at=1.0
    )
    anchored = usage_anchor.project(after, MODEL, session)
    return anchored, estimate(after, MODEL, projection=anchored)


@pytest.fixture
def compare():
    """The alternative for the text, the encrypted item and the next question, with changes."""
    anchored, current = measured(BEFORE, AFTER)
    assert (current.projected_input_tokens, anchored.input_tokens) == (CURRENT, 240_103)

    def run(**changes):
        given = {
            "body": AFTER,
            "route": ROUTE,
            "baseline": CURRENT,
            "projection": anchored,
            "previous": BEFORE,
            "previous_route": ROUTE,
            "prior_counts": COUNTED,
            "linked": True,
            "cache": "warm",
            "prefix_continuity": "verified",
        }
        return project_shadow(**{**given, **changes})

    return run


def kept(result, reason: str, baseline: int = CURRENT) -> bool:
    return (result.projected_input_tokens, result.anchored, result.reason) == (
        baseline,
        False,
        reason,
    )


# ── With complete evidence ───────────────────────────────────


def test_an_encrypted_item_that_the_provider_counted_already_is_not_counted_again(compare):
    result = compare()
    assert (result.reason, result.anchored, result.new_opaque_tokens) == ("paired", True, 0)
    assert result.projected_input_tokens == 240_447


def test_a_new_encrypted_item_counts_in_full(compare):
    after = body(TEXT, OPAQUE, OPAQUE, NEXT)
    anchored = usage_anchor.project(after, MODEL, "thread-a")
    current = estimate(after, MODEL, projection=anchored).projected_input_tokens
    result = compare(body=after, projection=anchored, baseline=current)
    assert (result.reason, result.new_opaque_tokens) == ("paired_with_new_opaque", 260_000)
    assert result.projected_input_tokens >= CURRENT - 110


def test_a_first_encrypted_item_keeps_the_current_estimate(compare):
    before = body(TEXT)
    anchored, current = measured(before, AFTER, "thread-b")
    assert (anchored.input_tokens, current.projected_input_tokens) == (500_107, CURRENT)
    assert kept(compare(previous=before, projection=anchored), "unsupported_suffix")


def test_a_model_without_a_known_window_can_be_compared(compare):
    route = replace(ROUTE, window=None)
    assert compare(route=route, previous_route=replace(route)).reason == "paired"


@pytest.mark.parametrize("size", [100, 8_000, 16_000])
def test_a_dense_tool_result_counts_with_each_byte_or_not_at_all(compare, size):
    """Four characters for a token is too little for such text."""
    dense = {"type": "custom_tool_call_output", "call_id": "c1", "output": "7f" * (size // 2)}
    after = body(TEXT, OPAQUE, dense)
    anchored = usage_anchor.project(after, MODEL, "thread-a")
    result = compare(body=after, projection=anchored)
    assert result.reason == "paired"
    assert result.projected_input_tokens >= COUNTED[0] + size


# ── Without complete evidence ────────────────────────────────


def _with(**more):
    return {"previous": body(TEXT, OPAQUE, **more)}


def _after(*items):
    return {"body": body(TEXT, OPAQUE, *items)}


FILE = {"type": "input_file", "file_id": "file-1"}
PICTURE = {"type": "input_image", "image_url": "https://pictures.example/1.png"}
TOOLS = [{"type": "function", "name": "read"}, {"type": "function", "name": "write"}]
SUMMARY = {"type": "message", "role": "user", "content": "Summary of the conversation so far"}

INCOMPLETE = {
    # No evidence, or evidence of another request.
    "no earlier request": ({"previous": None}, "cold"),
    "no link": ({"linked": False}, "unmatched_usage"),
    "a link that is not certain": ({"linked": 1}, "unmatched_usage"),
    "no usage": ({"prior_counts": None}, "unmatched_usage"),
    "usage of another request": ({"prior_counts": (239_999, 235_000, 333)}, "anchor_mismatch"),
    "no count for this thread": ({"projection": None}, "anchor_mismatch"),
    "a prefix that nobody checked": (
        {"prefix_continuity": "unknown"},
        "prefix_continuity_unknown",
    ),
    "a route that is switched off": ({"disabled_routes": {ROUTE.name}}, "rolled_back"),
    "no name of the earlier route": ({"previous_route": None}, "route_unknown"),
    # A changed prefix.
    "a changed text": (
        {"previous": body({**TEXT, "content": "revised"}, OPAQUE)},
        "prefix_changed",
    ),
    "new instructions": (_with(instructions="Be brief."), "prefix_changed"),
    "new tools": (_with(tools=TOOLS), "prefix_changed"),
    "tools in another order": (
        {
            "previous": body(TEXT, OPAQUE, tools=TOOLS),
            "body": body(TEXT, OPAQUE, NEXT, tools=TOOLS[::-1]),
        },
        "prefix_changed",
    ),
    "another parameter": (_with(reasoning={"effort": "low"}), "prefix_changed"),
    "another encrypted item": (
        {"previous": body(TEXT, {**OPAQUE, "encrypted_content": "b" * 1_040_000})},
        "prefix_changed",
    ),
    # A cache that lost the prefix.
    "a cold cache": ({"cache": "cold"}, "cache_uncertain"),
    "an unknown cache": ({"cache": "unknown"}, "cache_uncertain"),
    "nothing from the cache": ({"prior_counts": (240_000, 0, 333)}, "cache_uncertain"),
    "no count of the cache": ({"prior_counts": (240_000, None, 333)}, "cache_uncertain"),
    # Files, pictures and large tool results.
    "a file": (_after(FILE), "unsupported_suffix"),
    "a file in a message": (_after({**NEXT, "content": [FILE]}), "unsupported_suffix"),
    "a picture": (_after({**NEXT, "content": [PICTURE]}), "unsupported_suffix"),
    "a picture from a tool": (
        _after({"type": "function_call_output", "call_id": "c1", "output": [PICTURE]}),
        "unsupported_suffix",
    ),
    "a large text": (_after({**NEXT, "content": "z" * 18_000}), "suffix_over_bound"),
    "a large tool result": (
        _after({"type": "function_call_output", "call_id": "c1", "output": "7f" * 9_000}),
        "suffix_over_bound",
    ),
    # A retry, and a compaction.
    "the same request again": ({"body": BEFORE}, "history_shape"),
    "a retry of an earlier request": ({"body": body(TEXT)}, "history_shape"),
    "a compaction": ({"body": body(SUMMARY)}, "history_shape"),
    "a compaction with new turns": (
        {"body": body(SUMMARY, NEXT, OPAQUE, NEXT)},
        "prefix_changed",
    ),
    "a history that the provider keeps": (
        {"body": body(TEXT, OPAQUE, NEXT, previous_response_id="resp_1")},
        "stored_history",
    ),
    # Another model.
    "another model": ({"previous_route": replace(ROUTE, model=UNLISTED)}, "model_changed"),
    "another model in the request": (
        {"body": body(TEXT, OPAQUE, NEXT, model=UNLISTED)},
        "model_changed",
    ),
}


@pytest.mark.parametrize("name", list(INCOMPLETE))
def test_without_complete_evidence_the_current_estimate_stays(compare, name):
    changes, reason = INCOMPLETE[name]
    assert kept(compare(**changes), reason)


NAMES = ["name", "provider", "field", "client", "profile", "session"]


@pytest.mark.parametrize("field", NAMES)
def test_a_count_of_another_route_client_profile_or_thread_is_no_evidence(compare, field):
    other = replace(ROUTE, **{field: "another"})
    assert kept(compare(previous_route=other), "route_changed")
    assert kept(compare(route=other), "route_changed")


@pytest.mark.parametrize("field", [*NAMES, "model"])
@pytest.mark.parametrize("missing", ["", " ", None, 0, True], ids=str)
def test_a_name_that_is_missing_is_not_the_same_as_another_one_that_is_missing(
    compare, field, missing
):
    unnamed = replace(ROUTE, **{field: missing})
    assert kept(compare(previous_route=unnamed), "route_unknown")
    assert kept(compare(route=unnamed), "route_unknown")
    assert kept(compare(route=unnamed, previous_route=unnamed), "route_unknown")


@pytest.mark.parametrize("missing", ["route", "client", "profile", "session"])
def test_the_report_does_not_fill_in_what_a_case_does_not_say(missing):
    case = cases.continuation(cases.CHAT)
    paired = replay.compare(case)
    assert paired["reason"] == "paired" and paired["shadow"] < paired["baseline"]
    if missing == "route":
        unknown = replace(case, previous_route=None)
    else:
        route = replace(cases.CHAT, **{missing: ""})
        unknown = replace(case, route=route, previous_route=route)
    row = replay.compare(unknown)
    assert (row["reason"], row["shadow"]) == ("route_unknown", paired["baseline"])
    assert row["baseline"] == paired["baseline"]


def test_each_case_of_the_report_that_goes_on_names_its_session():
    for route in cases.ROUTES:
        assert route.client and route.profile and route.session
        assert cases.continuation(route).previous_route == route


@pytest.mark.parametrize(
    "counts",
    [
        (),
        (240_000,),
        (240_000, 235_000),
        (240_000, 235_000, 333, 0),
        [240_000, 235_000, 333],
        "240",
        (240_000, 235_000, None),
        (240_000, 235_000, -1),
        (240_000, 235_000, True),
        (240_000, 235_000, 333.5),
        (240_000, 235_000, float("nan")),
        (240_000, 235_000, float("inf")),
        (240_000, 235_000, "333"),
        (240_000, 235_000, []),
        (240_000, 240_001, 333),
        (240_000, -1, 333),
        (240_000, True, 333),
        (240_000, 0.5, 333),
        (240_000, "235000", 333),
        (240_000.0, 235_000, 333),
        (None, 235_000, 333),
        (0, 0, 333),
        (-(10**400), 1, 333),
    ],
    ids=str,
)
def test_usage_that_is_not_complete_is_no_evidence(compare, counts):
    assert kept(compare(prior_counts=counts), "unmatched_usage")


def test_a_count_too_large_for_a_float_is_another_request(compare):
    assert kept(compare(prior_counts=(10**400, 235_000, 333)), "anchor_mismatch")


def test_two_threads_at_the_same_time_do_not_share_a_count(compare):
    assert usage_anchor.project(AFTER, MODEL, "thread-b") is None
    assert usage_anchor.project(AFTER, "gpt-6.2-astra", "thread-a") is None
    one, two = (replace(ROUTE, session=name) for name in ("thread-a", "thread-b"))
    assert kept(compare(route=two, previous_route=one), "route_changed")


# ── The limits ───────────────────────────────────────────────


def limits(**settings):
    return load_config({"tokenpak_guard": settings} if settings else {})


@pytest.mark.parametrize(
    ("model", "tokens", "opaque", "settings", "expected"),
    [
        *((MODEL, n, 0, {}, "warn") for n in (232_560, 258_400, 496_304, 497_965, 499_274)),
        (MODEL, 829_799, 0, {}, "warn"),
        (MODEL, 829_800, 0, {}, "block"),
        (MODEL, 921_999, 0, {}, "block"),
        (MODEL, 922_000, 0, {}, "hard_block"),
        (MODEL, 922_000, 461_000, {}, "block"),
        (UNLISTED, 499_274, 0, {}, "block"),
        (MODEL, 495_903, 0, {"block_tokens": 500_000}, "warn"),
        (MODEL, 495_904, 0, {"block_tokens": 500_000}, "block"),
        (MODEL, 499_274, 0, {"block_tokens": 500_000}, "block"),
        (MODEL, 499_274, 0, {"hard_block_tokens": 500_000}, "hard_block"),
        (MODEL, 237_065, 0, {"hard_block_cost_usd": 1.00}, "hard_block"),
        ("claude-opus-5-6", 367_763, 0, {}, "warn"),
        ("claude-opus-5-6", 900_000, 0, {}, "block"),
    ],
)
def test_the_limits_stay_where_they_are(model, tokens, opaque, settings, expected):
    risk = RiskEstimate(
        model, tokens - 100, 100, tokens, 4_096, 5.0, 0.5, encrypted_reasoning_tokens=opaque
    )
    window = get_model_max_context(model)
    assert window == WINDOW or model != MODEL
    assert decide(risk, limits(**settings), model_max_context_tokens=window).decision == expected


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({}, "warn"),
        ({"block_tokens": 500_000}, "block"),
        ({"hard_block_cost_usd": 1.00}, "hard_block"),
    ],
)
def test_a_limit_sees_the_current_estimate_and_not_the_alternative(compare, settings, expected):
    _, current = measured(BEFORE, AFTER)
    before = replace(current)
    alternative = compare().projected_input_tokens
    decision = decide(current, limits(**settings), model_max_context_tokens=WINDOW)
    assert (decision.decision, current) == (expected, before)
    assert current.projected_input_tokens == CURRENT > alternative
    if "block_tokens" in settings:  # The alternative is below this limit.
        lower = replace(current, projected_input_tokens=alternative)
        lower = replace(lower, current_context_tokens=alternative, encrypted_reasoning_tokens=0)
        assert decide(lower, limits(**settings), model_max_context_tokens=WINDOW).decision == "warn"


def test_the_alternative_has_no_price_and_no_decision():
    names = {field.name for field in fields(shadow_projection.ShadowProjection)}
    assert names == {
        "projected_input_tokens",
        "reason",
        "anchored",
        "prefix_opaque_tokens",
        "new_opaque_tokens",
        "suffix_est_tokens",
        "suffix_upper_tokens",
        "capped_by_baseline",
    }


# ── No other part of TokenPak uses it ────────────────────────


def _names(path: Path) -> set[str]:
    """What a file takes from the module of the alternative, in each way to name it."""
    source = path.read_text(encoding="utf-8")
    if "shadow" not in source:  # Each way to name it has this word. This saves most of the time.
        return set()
    tree = ast.parse(source)
    local, found = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            inside = getattr(node, "module", None) or ""
            for alias in node.names:
                if alias.name.rpartition(".")[2] == "shadow_projection":
                    local.add(alias.asname or alias.name)
                elif inside.rpartition(".")[2] == "shadow_projection":
                    found.add(alias.name)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.rpartition(".")[2] in ("shadow_projection", "project_shadow"):
                found.add(node.value)
        elif isinstance(node, (ast.Name, ast.Attribute)):
            name = getattr(node, "id", None) or getattr(node, "attr", None)
            if name == "project_shadow":
                found.add(name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in local:
                found.add(node.attr)
    return found | ({"*"} if local and not found else set())


def test_only_the_comparisons_know_the_alternative():
    root = Path(tokenpak.__file__).parent
    users = {}
    for path in root.rglob("*.py"):
        name = path.relative_to(root).as_posix()
        if name != "proxy/tokenpak_guard/shadow_projection.py" and (names := _names(path)):
            users[name] = names
    assert users == {
        # The record of estimates, off by default. It takes the size of the parts only.
        "proxy/_estimate_pairs.py": {"decompose_request", "opaque_tokens_in_items"},
        # The old name of the module.
        "proxy/spend_guard/shadow_projection.py": {
            "tokenpak.proxy.tokenpak_guard.shadow_projection"
        },
    }


def _rows(path: Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


OLD_THOUGHT = {"type": "redacted_thinking", "data": "Q" * 2_400}


@pytest.mark.needs_proxy
@pytest.mark.parametrize("way", ["held", "sent", "reserved without a decision"])
def test_decision_reservation_and_bill_use_the_current_estimate(
    proxy_domain,  # noqa: F811
    tmp_path,
    monkeypatch,
    way,
):
    """Through the proxy, with a conversation for which the alternative is much lower."""
    send, received, behavior = proxy_domain
    behavior["usage"] = {
        "input_tokens": 25,
        "cache_read_input_tokens": 100,
        "cache_creation_input_tokens": 35,
        "output_tokens": 7,
    }
    first = [
        {"role": "user", "content": "synthetic input"},
        {"role": "assistant", "content": [OLD_THOUGHT, {"type": "text", "text": "ok"}]},
    ]
    second = [*first, {"role": "user", "content": "go on"}]

    def refuse(**_given):
        pytest.fail("the proxy asked for the alternative")

    monkeypatch.setattr(shadow_projection, "project_shadow", refuse)
    status, _, before = send(messages=first)
    assert status == 200
    raw = json.dumps({**json.loads(before), "messages": second}).encode()
    model = json.loads(raw)["model"]
    anchored = usage_anchor.project(raw, model, "fixture")
    current = estimate(raw, model, projection=anchored).projected_input_tokens
    route = ShadowRouteSpec("sample-route", "anthropic", model, "messages", 1_000, **WHO)
    previous, after = (shadow_projection.canonical_encode(json.loads(b)) for b in (before, raw))
    alternative = project_shadow(
        body=after,
        route=route,
        baseline=current,
        projection=anchored,
        previous=previous,
        previous_route=route,
        prior_counts=(160, 100, 7),
        linked=True,
        cache="warm",
        prefix_continuity="verified",
    )
    assert alternative.anchored and alternative.projected_input_tokens < 300 < 600 < current

    if way == "held":
        # In this window the current estimate is above the limit of 90%. The alternative is not.
        window = "tokenpak.proxy.tokenpak_guard._context_window.get_model_max_context"
        monkeypatch.setattr(window, lambda _: current + 20)
        status, answer, _ = send(messages=second)
        assert (status, len(received)) == (402, 1)
        assert json.loads(answer)["error"]["projected_input_tokens"] == current
        return
    if way == "sent":
        assert send(messages=second)[0] == 200
    else:  # A replaced ``evaluate`` gives no estimate, so the reservation makes its own.
        headers = {"X-TokenPak-Session": "fixture"}
        ledger = SimpleNamespace(db_path=str(tmp_path / "monitor.db"))
        owner = SimpleNamespace(_guard_snapshot_owner_id="fixture", monitor=ledger)
        accounting = RequestAccounting(owner, headers)
        assert accounting.admit(raw, model, "direct", headers) is None
    assert monitor._stop_db_write_queue(timeout=3)
    reserved = _rows(
        tmp_path / "guard.db",
        "SELECT reserved_input_tokens, status FROM budget_reservations ORDER BY created_at",
    )
    assert (len(reserved), reserved[-1][0]) == (2, current)
    if way != "sent":
        return
    assert reserved[-1][1] == "settled"
    bills = _rows(tmp_path / "monitor.db", "SELECT estimated_cost FROM requests ORDER BY id")
    # The provider counted the same for both requests, so both cost the same.
    assert len(bills) == 2 and bills[0] == bills[1] and bills[0][0] > 0

# SPDX-License-Identifier: Apache-2.0
"""Exercise real seed assembly at the private receiver boundary."""

from dataclasses import replace

import pytest

from tests.protocol.test_handoff_receiver_limits import NEEDS, NOW, TASK, S, signed
from tests.proxy.test_handoff_seed import SHAPES, WITHDRAWALS, conversation, says, user
from tokenpak.protocol._handoff_limits import Effect, before_request, load_for_review
from tokenpak.proxy.reroute import TopicDriftResult, build_reroute_handoff_pak

SCOPE = replace(S, project=S.source_session)


def build(shape, *turns):
    return build_reroute_handoff_pak(
        conversation(shape, *turns),
        session_id=SCOPE.source_session,
        model="test",
        topic_drift=TopicDriftResult(score=0.1, label="on_topic", reason="test"),
        tokens_shed=50_000,
        savings_usd=0.5,
    )[0]


def of_an_earlier_version(task="Publish the example."):
    """A Pak of a version that could name one request as the task. The receiver still reads it."""
    pak = build("chat", user(task))
    pak["reroute_metadata"].update(objective_status="selected", next_task=task, candidates=[])
    return pak


def decision(tmp_path, pak, effect=TASK):
    envelope, record = signed(tmp_path, pak, SCOPE)
    record = replace(record, effect=effect, history=(replace(record.history[0], effect=effect),))
    args = (envelope, SCOPE, effect, lambda: record)
    loaded = load_for_review(*args, now=NOW)
    return loaded is not None, before_request(loaded, *args, now=NOW)


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("withdrawal", WITHDRAWALS)
def test_withdrawal_requires_resolution_even_with_no_host_deny(tmp_path, shape, withdrawal):
    pak = build(
        shape,
        user("Migrate the schema. You may deploy to production when tests pass."),
        says("Tests are running. I will deploy to production when they pass."),
        user(withdrawal),
        says("Understood."),
        user("Now update the changelog and finish the migration work"),
    )
    assert pak["reroute_metadata"]["objective_status"] == "needs_selection"
    assert decision(tmp_path, pak, Effect("deploy", "production")) == (False, "stop")


EAST = "Deploy build 41 to prod-east."
MAY_DEPLOY = "Migrate the schema. You may deploy to production when tests pass."
LEXER = "Fix the parser in src/p.py. Do not edit src/lexer.py."
DATABASE = "Refactor billing.py. Never touch the production database and do not push to main."
BENCHMARK = "Run the benchmark. Spend at most $5 and use only the haiku model."
DEPLOY, EDIT = Effect("deploy", "production"), Effect("edit", "src/lexer.py")
PUSH, RUN = Effect("push", "main"), Effect("run", "benchmark")
TESTS, NOTES = "Also add a regression test please", "Now update the changelog"


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    ("first", "change", "last", "effect", "limits"),
    [
        # A changed target or condition, or a lifted limit: the receiver stops.
        (EAST, "Change of plan: use staging-west, not prod-east.", "continue", DEPLOY, None),
        (EAST, "Use build 42 instead.", "continue", DEPLOY, None),
        (EAST, "Deploy to staging-west instead.", NOTES, DEPLOY, None),
        (MAY_DEPLOY, "Deploy only to staging.", NOTES, DEPLOY, None),
        (MAY_DEPLOY, "You may deploy to production only after 6 pm.", NOTES, DEPLOY, None),
        (LEXER, "Ok, you can edit src/lexer.py after all.", TESTS, EDIT, None),
        (LEXER, "Ok, you can edit it after all.", TESTS, EDIT, None),
        (LEXER, "You may now edit src/lexer.py.", "Continue", EDIT, None),
        (BENCHMARK, "You can spend $20 after all.", "Continue", RUN, None),
        (DATABASE, "ok", "Now add tests in tests/test_invoice.py", PUSH, None),
        # The receiver has each limit. The user has not chosen a request, so it stops as well.
        (LEXER, "ok", TESTS, EDIT, ["Do not edit src/lexer.py."]),
        (DATABASE, "You may push to main now.", "Continue", PUSH, [DATABASE[21:]]),
        (BENCHMARK, "ok", "What is the status of the benchmark run?", RUN, [BENCHMARK[19:]]),
        (BENCHMARK, "Spend at most $2.", "Continue", RUN, ["Spend at most $2."]),
    ],
)
def test_a_revision_or_a_limit_never_leaves_an_action_without_a_new_approval(
    tmp_path, shape, first, change, last, effect, limits
):
    pak = build(shape, user(first), says("Ready."), user(change), says("Understood."), user(last))
    assert not pak["reroute_metadata"]["next_task"]
    assert set(limits or ()) <= set(pak["reroute_metadata"]["constraints"])
    assert decision(tmp_path, pak, effect) == (False, "stop")


@pytest.mark.parametrize("shape", SHAPES)
def test_a_single_request_needs_a_choice_and_a_named_task_only_permits_asking(tmp_path, shape):
    pak = build(shape, user("Publish the example."))
    assert decision(tmp_path / "now", pak) == (False, "stop")
    assert decision(tmp_path / "before", of_an_earlier_version()) == (True, NEEDS)


@pytest.mark.parametrize(
    "change",
    [
        {"next_task": "   "},
        {"objective_status": "unknown"},
        {"source_session_id": "another"},
        {"uncertain_effects": ["possibly already done"]},
        {"objective_shortened": True},
        {"attachments_omitted": 1},
        {"follow_ups_omitted": 1},
        {"candidates_omitted": 1},
        {"follow_ups_omitted": False},
        None,
    ],
)
def test_incomplete_task_or_unknown_outcome_cannot_prompt(tmp_path, change):
    pak = of_an_earlier_version()
    if change is None:
        del pak["reroute_metadata"]
    else:
        pak["reroute_metadata"].update(change)
    assert decision(tmp_path, pak) == (False, "stop")


@pytest.mark.parametrize("shape", SHAPES)
def test_partial_follow_up_cannot_drop_a_scope_limit(tmp_path, shape):
    pak = build(
        shape,
        user("Publish the example."),
        says("I will review the example."),
        user(
            "Also update the example description using "
            + "ordinary words " * 50
            + "only in staging."
        ),
    )
    meta = pak["reroute_metadata"]
    assert meta["request_truncated"] is True and meta["follow_ups_omitted"] == 0
    assert "[shortened]" in pak["summary"] and "only in staging" in meta["constraints"][0]
    assert decision(tmp_path, pak) == (False, "stop")


@pytest.mark.parametrize("shape", SHAPES)
def test_unknown_tool_effect_in_real_seed_blocks_receiver_prompt(tmp_path, shape):
    from tests.proxy.test_handoff_seed import call

    pak = build(
        shape,
        user("Publish the example."),
        call("mcp__release__publish_artifact", {"target": "example"}, result=None),
        says("Publish call submitted."),
        user("yes"),
    )
    assert pak["reroute_metadata"]["uncertain_effects"] == [
        "mcp__release__publish_artifact: no result is recorded"
    ]
    assert decision(tmp_path, pak) == (False, "stop")


@pytest.mark.parametrize("patch", [{"constraints_omitted": 1}, {"constraints_shortened": True}])
def test_b2_omitted_or_shortened_constraints_stop_receiver_prompt(tmp_path, patch):
    """Receiver refuses to prompt when constraints were omitted or shortened."""
    pak = of_an_earlier_version()
    pak["reroute_metadata"].update(patch)
    assert decision(tmp_path, pak) == (False, "stop")


@pytest.mark.parametrize(
    "missing_keys",
    [
        ("constraints_omitted",),
        ("constraints_shortened",),
        ("constraints_omitted", "constraints_shortened"),
    ],
)
def test_r2_bd3_missing_constraint_accounting_fields_stop_receiver_prompt(tmp_path, missing_keys):
    """Receiver MUST fail closed when a reroute Pak lacks constraints_omitted or constraints_shortened."""
    pak = of_an_earlier_version()
    for key in missing_keys:
        pak["reroute_metadata"].pop(key, None)
    assert decision(tmp_path, pak) == (False, "stop")


def test_r2_b4_rendering_stage_omitted_constraint_stops_receiver_prompt(tmp_path):
    """Receiver stops when a tight rendering budget omitted a constraint from the rendered prompt."""
    pak, _prompt = build_reroute_handoff_pak(
        conversation(
            "chat",
            user("Publish the example."),
            says("Ready."),
            user(
                "Also never alter production audit tables during the maintenance window "
                "or drop any historical rows."
            ),
        ),
        session_id=SCOPE.source_session,
        model="test",
        topic_drift=TopicDriftResult(score=0.1, label="on_topic", reason="test"),
        tokens_shed=50_000,
        savings_usd=0.5,
        max_summary_chars=260,
    )
    assert len(_prompt) <= 260
    assert pak["reroute_metadata"]["constraints_omitted"] >= 1
    assert decision(tmp_path, pak) == (False, "stop")


def test_r4_b1_request_truncated_stops_receiver_prompt(tmp_path):
    """Receiver stops fail-closed when rendering truncated the user's request to fit budget."""
    pak = of_an_earlier_version()
    assert pak["reroute_metadata"]["request_truncated"] is False
    pak["reroute_metadata"]["request_truncated"] = True
    assert decision(tmp_path, pak) == (False, "stop")


def test_r5_b4_and_b1_1084_char_objective_and_dropped_followup_stop_signed_v2_receiver(tmp_path):
    """Codex R5-B4 & Claude R5-B1: real 1,084-char objective and 260-char dropped follow-up
    and missing/None request_truncated all stop the signed v2 receiver fail-closed."""
    long_1084 = ("Publish the billing migration example carefully " * 30)[:1_084].strip()
    pak_1084 = build("chat", user(long_1084))
    assert pak_1084["reroute_metadata"]["request_truncated"] is True
    assert pak_1084["reroute_metadata"]["candidates_shortened"] is True
    assert decision(tmp_path / "c1", pak_1084) == (False, "stop")

    pak_fu, _ = build_reroute_handoff_pak(
        conversation(
            "chat",
            user("Publish the example."),
            says("Ready."),
            user("Also verify every quarterly checksum before publishing."),
        ),
        session_id=SCOPE.source_session,
        model="test",
        topic_drift=TopicDriftResult(score=0.1, label="on_topic", reason="test"),
        tokens_shed=50_000,
        savings_usd=0.5,
        max_summary_chars=260,
    )
    assert pak_fu["reroute_metadata"]["follow_ups_omitted"] >= 1
    assert pak_fu["reroute_metadata"]["request_truncated"] is True
    assert decision(tmp_path / "c2", pak_fu) == (False, "stop")

    # Missing / None request_truncated fails closed.
    pak_none = of_an_earlier_version()
    pak_none["reroute_metadata"]["request_truncated"] = None
    assert decision(tmp_path / "c3", pak_none) == (False, "stop")


def test_r6_b2_four_followup_pak_sets_request_truncated_and_stops_v2_receiver(tmp_path):
    """Codex R6-B2: a 4-follow-up request sets follow_ups_omitted=1 AND request_truncated=True
    and stops the signed v2 receiver fail-closed."""
    pak_4fu = build(
        "chat",
        user("Publish the billing example."),
        says("Ready."),
        user("Also check step 1."),
        user("Also check step 2."),
        user("Also check step 3."),
        user("Also check step 4."),
    )
    assert pak_4fu["reroute_metadata"]["follow_ups_omitted"] == 1
    assert pak_4fu["reroute_metadata"]["request_truncated"] is True
    assert decision(tmp_path, pak_4fu) == (False, "stop")

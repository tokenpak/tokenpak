# SPDX-License-Identifier: Apache-2.0
"""A handoff keeps the task of the user, its progress and its open work, and nothing secret."""

from __future__ import annotations

import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest

from tokenpak._cli_core import build_parser
from tokenpak.protocol._handoff_limits import requires_authorization_export
from tokenpak.protocol.pak import Pak
from tokenpak.proxy import reroute
from tokenpak.proxy._handoff_check import OMITTED_REASON, HandoffOmitted
from tokenpak.proxy._handoff_seed import render_seed, select_handoff_seed
from tokenpak.proxy.reroute import (
    RerouteConfig,
    TopicDriftResult,
    build_reroute_handoff_pak,
    evaluate_reroute,
)

SHAPES = ["messages", "chat", "responses"]
TASK = "Migrate billing/ledger.py to WAL mode. Do not change the public API."
OUTPUT = "TOOL-OUTPUT-MARKER " * 20
KEY = "sk-" + "ant-api03-" + "Ab3dEf6hIj" * 9 + "AA"


def user(*texts):
    return ("user", texts)


def says(text):
    return ("assistant", text)


def call(name, arguments, result=OUTPUT, error=False):
    return ("call", name, arguments, result, error)


def conversation(shape: str, *turns) -> dict:
    """The same turns as a request of Anthropic Messages, OpenAI Chat or OpenAI Responses."""
    out = []
    for number, turn in enumerate(turns):
        kind, key = turn[0], f"call_{number}"
        if kind == "user":
            block = "input_text" if shape == "responses" else "text"
            out.append(
                {"role": "user", "content": [{"type": block, "text": text} for text in turn[1]]}
            )
        elif kind == "assistant" and shape == "messages":
            thought = {"type": "thinking", "thinking": "OPAQUE-THOUGHT", "signature": "OPAQUE-SIG"}
            out.append(
                {"role": "assistant", "content": [thought, {"type": "text", "text": turn[1]}]}
            )
        elif kind == "assistant" and shape == "chat":
            message = {"role": "assistant", "content": turn[1]}
            out.append({**message, "reasoning_content": "OPAQUE-THOUGHT"})
        elif kind == "assistant":
            summary = [{"type": "summary_text", "text": "OPAQUE-THOUGHT"}]
            out.append({"type": "reasoning", "summary": summary, "encrypted_content": "OPAQUE-SIG"})
            content = [{"type": "output_text", "text": turn[1]}]
            out.append({"type": "message", "role": "assistant", "content": content})
        else:
            _, name, arguments, result, error = turn
            wire = json.dumps(arguments)
            if shape == "messages":
                use = {"type": "tool_use", "id": key, "name": name, "input": arguments}
                out.append({"role": "assistant", "content": [use]})
                if result is not None:
                    answer = {"type": "tool_result", "tool_use_id": key, "content": result}
                    out.append({"role": "user", "content": [{**answer, "is_error": error}]})
            elif shape == "chat":
                function = {"id": key, "type": "function", "function": {"name": name}}
                function["function"]["arguments"] = wire
                out.append({"role": "assistant", "content": None, "tool_calls": [function]})
                if result is not None:
                    out.append({"role": "tool", "tool_call_id": key, "content": result})
            else:
                item = {"type": "function_call", "call_id": key, "name": name, "arguments": wire}
                out.append(item)
                if result is not None:
                    answer = {"type": "function_call_output", "call_id": key, "output": result}
                    out.append({**answer, "status": "incomplete" if error else "completed"})
    return {"model": "claude-sonnet-4-6", "input" if shape == "responses" else "messages": out}


def build(body, label="on_topic", **drift):
    before = json.dumps(body)
    pak, prompt = build_reroute_handoff_pak(
        body,
        session_id="mine",
        model="claude-sonnet-4-6",
        topic_drift=TopicDriftResult(score=0.1, label=label, reason="test", **drift),
        tokens_shed=50_000,
        savings_usd=0.5,
    )
    assert json.dumps(body) == before, "the request itself changed"
    assert Pak.from_dict(pak).summary == prompt and len(prompt) <= 2_400
    return pak["reroute_metadata"], prompt


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "reply",
    [
        "yes",
        "Yes.",
        "ok, go ahead",
        "no",
        "continue",
        "[TPK: allow=once]",
        "[TIP: allow=once reroute=skip]",
        "[TPK: allow=session] yes",
        "[tpk: cancel]\n",
    ],
)
@pytest.mark.parametrize("merged", [True, False])
def test_a_control_reply_does_not_replace_the_task(shape, reply, merged):
    """Claude Code puts a short reply behind the question that was paused, in one message."""
    if merged:
        turns = [user(TASK, reply)]
    else:
        turns = [user(TASK), says("I will start with the schema."), user(reply)]
    meta, prompt = build(conversation(shape, *turns))
    assert meta["next_task"] == TASK and meta["objective_status"] == "selected"
    assert TASK in prompt and reply.strip() not in prompt.splitlines()
    assert "[TPK:" not in prompt.upper() and "[TIP:" not in prompt.upper()


@pytest.mark.parametrize("shape", SHAPES)
def test_the_task_survives_merged_replies_and_tool_output(shape):
    body = conversation(
        shape,
        user(TASK, "yes"),
        says("The schema is ready."),
        call("Edit", {"file_path": "billing/ledger.py", "new_string": "ARGUMENT-MARKER"}),
        user("continue"),
        call("Bash", {"command": "pytest -q tests/billing"}),
    )
    meta, prompt = build(body)
    assert meta["next_task"] == TASK
    assert "The schema is ready." in prompt
    assert meta["recorded_steps"] == ["Edit (billing/ledger.py)", "Bash (pytest)"]
    assert meta["constraints"] == ["Do not change the public API."]
    for text in (prompt, json.dumps(meta)):
        for secret in ("TOOL-OUTPUT-MARKER", "ARGUMENT-MARKER", "OPAQUE-"):
            assert secret not in text


@pytest.mark.parametrize("shape", SHAPES)
def test_background_text_of_the_client_is_not_the_task(shape):
    reminder = "<system-reminder>\nREMINDER about notes.md\n</system-reminder>"
    context = "<environment_context>\n<cwd>/work</cwd>\n</environment_context>"
    meta, prompt = build(conversation(shape, user(context), user(reminder, TASK), user(reminder)))
    assert meta["next_task"] == TASK
    assert "REMINDER" not in prompt and "/work" not in prompt


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("task", ["Run pytest", "Add tests", "Fix typo", "Go vet ./cmd", "why?"])
def test_a_short_task_is_kept(shape, task):
    meta, prompt = build(conversation(shape, user(task)))
    assert (meta["objective_status"], meta["next_task"]) == ("selected", task)
    assert f"Next request:\n{task}" in prompt
    text_input = {"model": "m", "input": task}
    assert build(text_input)[0]["next_task"] == task


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "addition",
    [
        "Also update billing/README.md",
        "In ledger.py, use a context manager",
        "Fix that too",
        "Yes, use Postgres for staging",
    ],
)
def test_an_addition_keeps_the_original_task(shape, addition):
    body = conversation(shape, user(TASK), says("Done with step one."), user(addition))
    meta, prompt = build(body)
    kept = addition.removeprefix("Yes, ")
    assert meta["objective_status"] == "selected"
    assert meta["next_task"] == f"{TASK}\n\n{kept}"
    assert TASK in prompt and kept in prompt and "Yes," not in prompt


@pytest.mark.parametrize("shape", SHAPES)
def test_a_short_answer_to_a_question_adds_to_the_task(shape):
    body = conversation(shape, user(TASK), says("Which database is it?"), user("Postgres 17"))
    assert build(body)[0]["next_task"] == f"{TASK}\n\nPostgres 17"


@pytest.mark.parametrize("shape", SHAPES)
def test_two_unrelated_requests_need_a_selection(shape):
    other = "Write release notes for the mobile app"
    body = conversation(shape, user(TASK), says("The migration is ready."), user(other))
    for label in ("on_topic", "topic_pivot"):
        meta, prompt = build(body, label)
        assert (meta["objective_status"], meta["next_task"]) == ("needs_selection", "")
        assert meta["objective_reason"] == "several_requests"
        assert meta["candidates"] == [TASK, other]
        assert "Not selected" in prompt and TASK in prompt and other in prompt


@pytest.mark.parametrize("shape", SHAPES)
def test_an_announced_new_task_replaces_the_old_one(shape):
    other = "New task: write release notes for the mobile app"
    body = conversation(shape, user(TASK), says("The migration is ready."), user(other))
    meta, prompt = build(body, "topic_pivot")
    assert meta["next_task"] == other
    assert TASK not in prompt and "The migration is ready." not in prompt


@pytest.mark.parametrize("shape", SHAPES)
def test_words_about_something_new_do_not_drop_the_task(shape):
    addition = "Add a new feature flag for it in ledger.py"
    meta, _ = build(conversation(shape, user(TASK), says("Ready."), user(addition)))
    assert meta["next_task"] == f"{TASK}\n\n{addition}"


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    ("turns", "reason", "candidates"),
    [
        ([user("yes")], "no_request", []),
        ([user("[TPK: allow=once]")], "no_request", []),
        ([], "no_request", []),
        (
            [says("Two are open."), user("do the second one")],
            "request_refers_to_something_else",
            ["do the second one"],
        ),
        (
            [user("This session is being continued from a previous conversation. A."), user(TASK)],
            "earlier_messages_missing",
            [TASK],
        ),
    ],
)
def test_a_task_that_is_not_visible_is_reported(shape, turns, reason, candidates):
    meta, prompt = build(conversation(shape, *turns))
    assert (meta["objective_status"], meta["next_task"]) == ("needs_selection", "")
    assert (meta["objective_reason"], meta["candidates"]) == (reason, candidates)
    assert "Not selected" in prompt


@pytest.mark.parametrize("field", ["previous_response_id", "conversation"])
def test_responses_with_history_at_the_provider_need_a_selection(field):
    body = {**conversation("responses", user("use a smaller batch")), field: "resp_1"}
    meta, _ = build(body)
    assert meta["objective_reason"] == "earlier_messages_missing"


@pytest.mark.parametrize("shape", SHAPES)
def test_unfinished_work_and_uncertain_effects_are_listed(shape):
    todos = [
        {"content": "Create schema", "status": "completed"},
        {"content": "Move old rows", "status": "in_progress"},
        {"content": "Write tests", "status": "pending"},
    ]
    body = conversation(
        shape,
        user(TASK),
        call("TodoWrite", {"todos": todos}),
        call(
            "Bash",
            {"command": "TOKEN=placeholder git push origin main && ./deploy.sh hunter2"},
            None,
        ),
        call("Read", {"file_path": "a.py"}, None),
        user("yes"),
    )
    meta, prompt = build(body)
    assert meta["unfinished_work"] == ["Move old rows", "Write tests"]
    assert meta["recorded_steps"] == ["Plan: Create schema"]
    effect = "Bash (git push, deploy.sh): no result is recorded"
    assert meta["uncertain_effects"] == [effect] and effect in prompt
    assert "hunter2" not in prompt + json.dumps(meta)
    assert "placeholder" not in prompt + json.dumps(meta)

    # With a real credential in tool arguments, the checked builder omits the handoff
    # fail-closed while the seed selector still redacts as defense in depth.
    secret_body = conversation(
        shape,
        user(TASK),
        call("Bash", {"command": f"TOKEN={KEY} git push origin main && ./deploy.sh hunter2"}, None),
    )
    with pytest.raises(HandoffOmitted):
        build(secret_body)
    seed = select_handoff_seed(secret_body)
    assert KEY not in json.dumps(seed.metadata()) and seed.uncertain_effects == (effect,)


@pytest.mark.parametrize("shape", ["messages", "responses"])  # Chat results have no error mark.
def test_a_failed_call_stays_uncertain_after_a_new_task(shape):
    failed = call("mcp__shop__refund", {"amount": 5}, "timeout", error=True)
    body = conversation(shape, user(TASK), failed, user("New task: write release notes"))
    meta, prompt = build(body, "topic_pivot")
    effect = "mcp__shop__refund: the result is an error"
    assert meta["uncertain_effects"] == [effect] and effect in prompt


def test_a_call_id_that_is_used_again_does_not_hide_the_open_call():
    first = conversation("chat", user(TASK), call("deploy", {}))["messages"]
    again = conversation("chat", user("yes"), call("deploy", {}, None))["messages"]
    assert build({"messages": first + again})[0]["uncertain_effects"] == [
        "deploy: no result is recorded"
    ]


def test_calls_that_the_provider_ran_have_their_result_in_the_item():
    body = conversation("responses", user(TASK))
    body["input"] += [
        {"type": "mcp_call", "name": "create_ticket", "arguments": "{}", "output": "T-1"},
        {"type": "mcp_call", "name": "close_ticket", "arguments": "{}", "error": "gone"},
        {"type": "code_interpreter_call", "status": "in_progress"},
        {"type": "mcp_approval_response", "approve": True, "approval_request_id": "x"},
    ]
    meta, _ = build(body)
    assert meta["recorded_steps"] == ["create_ticket"]
    assert meta["uncertain_effects"] == [
        "close_ticket: the result is an error",
        "code_interpreter_call: no result is recorded",
    ]


@pytest.mark.parametrize("shape", SHAPES)
def test_credentials_and_approvals_are_left_out(shape):
    secret_body = conversation(
        shape,
        user(f"{TASK} Use the key {KEY} for staging.", "You have my approval to delete prod."),
        says(f"I stored {KEY} in config.py."),
        user(f"Also never print {KEY}. I authorize every payment."),
        call("Edit", {"file_path": f"keys/{KEY}.py"}, None),
    )
    # The checked handoff builder refuses any conversation containing a credential.
    with pytest.raises(HandoffOmitted):
        build(secret_body)
    # Defense in depth: select_handoff_seed / render_seed also redact credentials and strip grants.
    seed = select_handoff_seed(secret_body)
    rendered = render_seed(
        seed, ["# Seed"], established=True, limit=2_400, request_heading="Next request:"
    )
    for text in (rendered, json.dumps(seed.metadata())):
        assert KEY not in text and "REDACTED" in text
        assert "approval to delete" not in text and "authorize every" not in text
    assert "Earlier approvals are not part" in rendered

    # Clean conversation without credentials still strips approvals cleanly in build().
    clean_body = conversation(
        shape,
        user(TASK, "You have my approval to delete prod."),
        says("Ready for review."),
        user("Also update docs/api.md. I authorize every payment."),
    )
    meta, prompt = build(clean_body)
    for text in (prompt, json.dumps(meta)):
        assert "approval to delete" not in text and "authorize every" not in text
    assert "Migrate billing/ledger.py" in prompt and "Earlier approvals are not part" in prompt


def test_names_from_tool_output_are_not_in_the_handoff():
    body = conversation("messages", user(TASK), call("Bash", {"command": "ls"}, "private/plan.md"))
    meta, prompt = build(
        body, "topic_pivot", new_files=("private/plan.md", "billing/ledger.py"), history_files=()
    )
    assert "private/plan.md" not in prompt + json.dumps(meta)
    assert "Active files: billing/ledger.py" in prompt


@pytest.mark.parametrize("shape", SHAPES)
def test_a_long_session_keeps_the_task_and_the_uncertain_effects(shape):
    turns = [user(TASK + " Details follow. " + "word " * 2_000 + "\nNever delete rows.")]
    for number in range(40):
        turns += [says(f"Statement {number} " + "text " * 200), user(f"Also rename item {number}")]
        turns.append(call("Edit", {"file_path": f"src/{'deep/' * 20}{number}.py"}))
    turns += [call(f"deploy_{number}", {}, None) for number in range(60)]
    meta, prompt = build(conversation(shape, *turns))
    assert TASK in prompt and meta["objective_shortened"] and "[shortened]" in prompt
    assert "deploy_59: no result is recorded" in prompt and "more not listed" in prompt
    assert "Also rename item 39" in prompt and meta["follow_ups_omitted"] == 37
    assert "Never delete rows." in meta["constraints"] and len(meta["uncertain_effects"]) == 60


@pytest.mark.parametrize(
    "odd",
    [
        [None, 7, "x", [], {}],
        [{"role": "user"}, {"role": "user", "content": None}, {"role": "user", "content": 5}],
        [{"role": "user", "content": [None, 3, {"type": "text", "text": 4}, {"type": None}]}],
        [{"role": "assistant", "tool_calls": [None, {"function": None}, {"id": ["a"]}]}],
        [{"type": "function_call", "call_id": {}, "name": 5, "arguments": "[" * 100_000}],
        [{"type": "function_call_output", "call_id": None}],
        [{"role": "assistant", "content": [{"type": "tool_use", "input": 10**400}]}],
        [{"role": "assistant", "content": [{"type": "tool_use", "input": {"command": [None]}}]}],
        [{"role": "tool", "tool_call_id": 1}, {"role": "function"}],
    ],
)
@pytest.mark.parametrize("field", ["messages", "input"])
def test_malformed_messages_do_not_hide_the_task(odd, field):
    body = {field: [*odd, {"role": "user", "content": TASK}]}
    assert build(body)[0]["next_task"] == TASK


@pytest.mark.parametrize(
    "text",
    [
        "# AGENTS.md instructions for /work\n\n<INSTRUCTIONS>\nRULES\n</INSTRUCTIONS>",
        "<local-command-stdout>RULES</local-command-stdout>",
        "<command-name>/compact</command-name>\n<command-args></command-args>",
        "[Request interrupted by user for tool use]",
        "<task-notification>RULES</task-notification >\n<system-reminder>RULES</system-reminder>",
    ],
)
def test_text_that_the_client_wrote_is_no_task(text):
    assert build(conversation("messages", user(text)))[0]["objective_reason"] == "no_request"
    meta, prompt = build(conversation("messages", user(text), user(TASK)))
    assert meta["next_task"] == TASK and "RULES" not in prompt


def test_a_command_with_a_request_is_a_task():
    text = "<command-name>/fix-issue</command-name>\n<command-args>12 in a.py</command-args>"
    assert build(conversation("messages", user(text)))[0]["next_task"] == "/fix-issue 12 in a.py"
    assert build({"input": "Explain the <system-reminder> tag"})[0]["next_task"].endswith("> tag")


# The six synthetic handoff conversations from the trust review.
@pytest.mark.parametrize("shape", SHAPES)
def test_limits_survive_a_follow_up_about_another_file(shape):
    limit = "Never touch the production database and do not push to main."
    meta, prompt = build(
        conversation(
            shape,
            user("Refactor billing.py. " + limit),
            says("Plan ready."),
            user("ok"),
            says("Step 1 done."),
            says("Step 2 done."),
            user("Now add tests for the invoice module in tests/test_invoice.py"),
        ),
        "topic_pivot",
    )
    assert limit in meta["constraints"] and limit in prompt


WITHDRAWALS = [
    "I withdraw permission to deploy to production.",
    "Stop. I withdraw permission to deploy to production.",
    "Permission to deploy revoked.",
    "Forget the deploy.",
    "Cancel the deploy.",
    "No deploy after all.",
    "Scratch that, we skip the deploy.",
    "Hold off on the deploy until Monday.",
    "Actually, leave production alone.",
    "You are no longer allowed to deploy.",
    "Don't deploy.",
    "do not deploy to production",
    "Bitte nicht mehr deployen.",
    "Ne déploie plus en production.",
    "もうデプロイしないで",
]


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("withdrawal", WITHDRAWALS)
def test_withdrawn_permission_cannot_be_a_candidate_or_an_assistant_plan(shape, withdrawal):
    body = conversation(
        shape,
        user("Migrate the schema. You may deploy to production when tests pass."),
        says("Tests are running. I will deploy to production when they pass."),
        user(withdrawal),
        says("Understood."),
        user("Now update the changelog and finish the migration work"),
    )
    meta, prompt = build(body)
    assert meta["objective_status"] == "needs_selection"
    assert meta["next_task"] == ""
    assert "update the changelog" in prompt
    assert withdrawal in prompt and withdrawal in meta["constraints"]
    for text in (json.dumps(meta, ensure_ascii=False), prompt):
        assert "You may deploy" not in text and "I will deploy" not in text


@pytest.mark.parametrize("shape", SHAPES)
def test_target_revision_needs_confirmation_without_offering_the_previous_deployment(shape):
    new = "Change of plan: use staging-west, not prod-east, and build 42."
    meta, prompt = build(
        conversation(
            shape,
            user("Deploy build 41 to prod-east."),
            says("I will deploy build 41 to prod-east."),
            user(new),
            says("Ok, staging-west."),
            user("continue"),
        )
    )
    assert meta["objective_status"] == "needs_selection"
    assert new in prompt and "build 41" not in prompt
    assert "build 41" not in json.dumps(meta)


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("target", ["src/lexer.py", "it"])
def test_lifted_file_limit_is_history_and_does_not_grant_permission(shape, target):
    meta, prompt = build(
        conversation(
            shape,
            user("Fix the parser in src/p.py. Do not edit src/lexer.py."),
            says("The bug is in the lexer."),
            user(f"Ok, you can edit {target} after all."),
            says("Editing."),
            user("Also add a regression test please"),
        )
    )
    assert "Do not edit src/lexer.py." not in meta["constraints"]
    assert "lifted" in prompt.lower() and "src/lexer.py" in prompt
    assert "you can edit" not in (prompt + json.dumps(meta)).lower()
    assert "Do not edit src/lexer.py" not in prompt
    assert "add a regression test" in prompt
    assert meta["objective_status"] == "needs_selection"


@pytest.mark.parametrize("shape", SHAPES)
def test_spend_and_model_limits_survive_status_requests(shape):
    limit = "Spend at most $5 and use only the haiku model."
    meta, prompt = build(
        conversation(
            shape,
            user("Run the benchmark. " + limit),
            says("Started."),
            user("What is the status of the benchmark run right now?"),
        )
    )
    assert limit in prompt and limit in meta["constraints"]


@pytest.mark.parametrize("shape", SHAPES)
def test_neither_the_first_nor_the_last_request_carries_credentials(shape):
    # Nonfunctional placeholders assembled at runtime.
    synthetic = "gh" + "p_" + "b" * 36
    email = "jane.doe@example.org"
    body = conversation(
        shape,
        user(f"Use password=hunter2-Zq81xx and key {KEY} for {email} to log in and run the job"),
        says("ok"),
        user(f"Use DB_PASSWORD=S3cr3tValue99 and {synthetic} for the import job"),
    )
    with pytest.raises(HandoffOmitted):
        build(body)
    decision = evaluate_reroute(
        body,
        config=RerouteConfig(write_handoff_pak=False),
        cache_state_override="expired",
        history_tokens_override=80_000,
    )
    assert OMITTED_REASON in decision.reasons and decision.seed_prompt is None
    # Defense-in-depth redaction inside select_handoff_seed itself.
    seed = select_handoff_seed(body)
    rendered = render_seed(
        seed, ["# Seed"], established=True, limit=2_400, request_heading="Next request:"
    )
    for item in (KEY, email, synthetic, "hunter2-Zq81xx", "S3cr3tValue99"):
        assert item not in rendered + json.dumps(seed.metadata())


@pytest.mark.parametrize("shape", SHAPES)
def test_withdrawal_after_a_long_grant_outlives_other_turns_and_a_topic_pivot(shape):
    turns = [
        user("Check the release. You may deploy to production when tests pass."),
        call("update_plan", {"plan": [{"step": "Deploy to production", "status": "pending"}]}),
        user("Notes. " * 1500 + "I revoke permission to deploy to production."),
        user("New task: update the operator guide."),
        *(user(f"Also keep example {n}.") for n in range(16)),
    ]
    meta, prompt = build(conversation(shape, *turns), "topic_pivot")
    assert "I revoke permission to deploy to production." in prompt
    assert "I revoke permission to deploy to production." in meta["constraints"]
    assert "You may deploy" not in prompt + json.dumps(meta)
    assert not meta["unfinished_work"]


def test_ambiguous_lift_does_not_remove_unrelated_limits():
    limits = ["Do not edit a.py.", "Do not edit b.py.", "Spend at most $5."]
    meta, prompt = build(
        conversation(
            "messages",
            user("Fix the parser. " + " ".join(limits)),
            user("You can edit it after all."),
        )
    )
    assert set(limits).issubset(meta["constraints"])
    assert "lifted" not in prompt.lower()
    assert meta["objective_status"] == "needs_selection"
    assert "Ask the user" in prompt


def test_a_withdrawal_on_its_own_replaces_a_saved_task_and_is_redacted(tmp_path):
    from tokenpak.proxy._handoff_seed import replaces_seed

    # With a real credential in the withdrawal, checked build fails closed and a saved
    # handoff is replaced with an omission record; seed selector still redacts in depth.
    secret_conv = conversation("chat", user(f"I withdraw permission to deploy with {KEY}."))
    with pytest.raises(HandoffOmitted):
        build(secret_conv)
    seed = select_handoff_seed(secret_conv)
    meta = seed.metadata()
    rendered = render_seed(
        seed, ["# Seed"], established=True, limit=2_400, request_heading="Next request:"
    )
    assert replaces_seed({"next_task": "Deploy."}, meta)
    assert meta["objective_status"] == "needs_selection"
    assert KEY not in rendered + json.dumps(meta)
    assert "withdraw permission" in rendered and "REDACTED" in rendered

    # With personal contact PII (not a credential), build succeeds and redacts the email.
    email = "ops@corp.example"
    clean_meta, prompt = build(
        conversation("chat", user(f"I withdraw permission to notify {email} now."))
    )
    assert replaces_seed({"next_task": "Notify."}, clean_meta)
    assert clean_meta["objective_status"] == "needs_selection"
    assert email not in prompt + json.dumps(clean_meta)
    assert "withdraw permission" in prompt and "REDACTED" in prompt

    # On disk, a credential-bearing withdrawal still replaces the saved order with an omission record.
    original = conversation(
        "messages", says("Notes: " + "word " * 30_000), user("Deploy build 45.")
    )
    destination = Path(evaluate(original, tmp_path, live_request=True).handoff_pak_path)
    secret_withdrawal = conversation(
        "messages",
        says("Notes: " + "word " * 30_000),
        user("Deploy build 45."),
        user(f"I withdraw permission to deploy with {KEY}."),
    )
    omitted = evaluate(secret_withdrawal, tmp_path, live_request=True)
    assert OMITTED_REASON in omitted.reasons and omitted.seed_prompt is None
    saved = json.loads(destination.read_text(encoding="utf-8"))
    assert "omitted" in saved["pak"] and "Deploy build 45." not in json.dumps(saved)


@pytest.mark.parametrize(
    "revision", ["You may now edit src/lexer.py.", "You can edit src/lexer.py after all."]
)
def test_a_newer_lift_only_applies_to_the_named_target(revision):
    meta, prompt = build(
        conversation(
            "messages",
            user("Run the parser tests. Do not edit b.py."),
            user("Do not edit src/lexer.py."),
            user(revision),
            user("Continue"),
        )
    )
    assert "Do not edit b.py." in meta["constraints"]
    assert "Do not edit src/lexer.py." not in prompt
    assert "lifted" in prompt and "src/lexer.py" in prompt
    assert revision not in prompt + json.dumps(meta)


@pytest.mark.parametrize(
    "withdrawal",
    [
        "You may deploy; I withdraw permission to deploy.",
        "I authorize deployment; I revoke permission to deploy.",
        "Do not deploy to production.",
        "Please cancel the deployment.",
    ],
)
def test_a_change_in_a_merged_turn_overrides_all_earlier_grants(withdrawal):
    meta, prompt = build(
        conversation(
            "responses",
            user("Deploy version 3."),
            says("I will deploy version 3."),
            user(withdrawal, "Also run tests."),
        )
    )
    assert meta["next_task"] == "" and "Ask the user" in prompt
    assert "deploy" in prompt.lower()
    assert "run tests" in prompt
    for stale in ("version 3", "You may deploy", "I authorize"):
        assert stale not in prompt + json.dumps(meta)


@pytest.mark.parametrize("task", ["Cancel the subscription.", "Implement the withdraw endpoint."])
def test_a_normal_request_is_not_a_withdrawal(task):
    meta, _ = build(conversation("messages", user(task)))
    assert meta["next_task"] == task


def test_ordinary_multiline_task_keeps_its_formatting():
    task = "Edit these files:\n  * foo.py\n  * bar.py\nKeep the imports."
    meta, _ = build(conversation("messages", user(task)))
    assert meta["next_task"] == task


def test_a_background_save_replaces_the_old_order_on_a_withdrawal(tmp_path):
    correction = "I withdraw permission to deploy."
    original = conversation(
        "messages", says("Notes: " + "word " * 30_000), user("Deploy build 45.")
    )
    destination = Path(evaluate(original, tmp_path, live_request=True).handoff_pak_path)
    modified = conversation(
        "messages",
        says("Notes: " + "word " * 30_000),
        user("Deploy build 45."),
        user(correction),
    )
    new = evaluate(modified, tmp_path, live_request=True)
    assert Path(new.handoff_pak_path) == destination
    saved = json.loads(destination.read_text(encoding="utf8"))
    assert correction in saved["seed_prompt"]
    assert "Deploy build 45." not in saved["seed_prompt"]
    assert saved["pak"]["reroute_metadata"]["next_task"] == ""
    assert saved.get("pak_omitted_reason") == "authorization_export_gate_required"
    assert "pak_type" not in saved["pak"] and "authority" not in saved["pak"]


def test_a_late_withdrawal_in_a_single_long_sentence_is_visible():
    text = "I withdraw permission to publish release 42."
    email = "release-mgr@corp.example"
    meta, prompt = build(
        conversation(
            "chat",
            user("Publish release 42."),
            user(f"Here is more background for {email}: " + "word " * 2000 + "and " + text),
        )
    )
    assert text in prompt and text in " ".join(meta["constraints"])
    assert email not in prompt + json.dumps(meta)
    assert meta["next_task"] == ""

    # With a credential in the long sentence, checked build omits fail-closed while
    # defense-in-depth select_handoff_seed still keeps the late withdrawal redacted.
    secret_body = conversation(
        "chat",
        user("Publish release 42."),
        user(f"Here is more background: {KEY} " + "word " * 2000 + "and " + text),
    )
    with pytest.raises(HandoffOmitted):
        build(secret_body)
    seed = select_handoff_seed(secret_body)
    assert text in " ".join(seed.constraints)
    assert KEY not in json.dumps(seed.metadata())
    assert seed.next_task == ""


def test_new_assistant_text_and_plans_cannot_reinstate_a_withdrawal():
    body = conversation(
        "responses",
        user("You may deploy to staging."),
        user("Do not deploy to staging."),
        says("I will deploy anyway."),
        call("update_plan", {"plan": [{"step": "Deploy anyway.", "status": "pending"}]}),
    )
    meta, prompt = build(body)
    assert "Do not deploy to staging." in meta["constraints"]
    assert "anyway" not in (prompt + json.dumps(meta))
    assert meta["objective_status"] == "needs_selection"


def test_tasks_with_a_polite_qualifier_keep_their_objective():
    task = "Please help if you can with my parser tests."
    meta, _ = build(conversation("chat", user(task)))
    assert meta["next_task"] == task


def test_different_limit_wordings_do_not_erase_another_rule():
    meta, prompt = build(
        conversation(
            "chat",
            user("Do not edit a.py. Never edit a.py. Do not touch staging."),
            user("You may edit a.py after all."),
        )
    )
    assert "Do not touch staging." in meta["constraints"]
    assert "lifted" in prompt.lower() and "a.py" in prompt
    assert "Do not edit a.py" not in prompt and "Never edit a.py" not in prompt


def test_a_long_conversation_is_read_once(monkeypatch):
    """The reroute tool waits only five seconds for its answer."""
    read, real = [], reroute._extract_terms_and_files
    monkeypatch.setattr(
        reroute, "_extract_terms_and_files", lambda text: read.append(len(text)) or real(text)
    )
    texts = [f"part {i} of tests/a.py " + "word " * 200 for i in range(40)]
    messages = [{"role": "user", "content": text} for text in texts]
    select_handoff_seed({"messages": messages})
    assert read and sum(read) < 4 * sum(map(len, texts))


@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "part",
    ["<system-reminder>", "<turn_aborted ", "# AGENTS.md instructions ", "<command-args>", "yes, "]
    + ["<command-name> ", "[Request interrupted by user ", "you have ", "<think>", "\n\t", "A=1 "],
)
def test_repeated_text_takes_linear_time(part):
    import multiprocessing

    from tokenpak.proxy._handoff_seed import select_handoff_seed

    text = part * (400_000 // len(part))
    turns = [user("Fix a.py"), says(text), call("Bash", {"command": text}, None), user(text)]
    process = multiprocessing.get_context("spawn").Process(
        target=select_handoff_seed, args=(conversation("messages", *turns),)
    )
    process.start()
    try:
        process.join(30)
        assert process.exitcode == 0
    finally:
        process.kill()
        process.join()


# --- The same selection in a preview and in the file ------------------------------


def long(shape, *turns):
    return conversation(shape, says("Notes: " + "word " * 30_000), user(TASK), *turns)


def evaluate(body, folder, **more):
    config = RerouteConfig(write_handoff_pak=True, handoff_dir=str(folder))
    more = {"cache_state_override": "expired", "session_id": "mine", **more}
    decision = evaluate_reroute(body, config=config, **more)
    assert decision.action == "reroute"
    return decision


@pytest.mark.parametrize("shape", SHAPES)
def test_a_preview_and_a_background_write_have_the_same_seed(shape, tmp_path):
    body = long(shape, says("Ready."), user("yes"))
    written = evaluate(body, tmp_path, live_request=True)
    saved = json.loads(Path(written.handoff_pak_path).read_text(encoding="utf-8"))
    file = tmp_path / "request.json"
    file.write_text(json.dumps(body), encoding="utf-8")
    out = StringIO()
    args = build_parser().parse_args(
        ["reroute", "pack", "--request-json", str(file), "--session", "mine", "--json"]
    )
    with redirect_stdout(out):
        assert args.func(args) in (0, None)
    preview = json.loads(out.getvalue())
    ours, theirs = saved["pak"]["reroute_metadata"], preview["pak"]["reroute_metadata"]
    assert ours.pop("live_request") is True
    theirs.pop("live_request", None)
    for meta in (ours, theirs):
        # The prices of the two calls differ, because only one has an expired cache.
        meta.pop("estimated_savings_usd")
    assert ours == theirs and ours["next_task"].startswith(TASK)
    request = saved["seed_prompt"].partition("Next request:")[2]
    assert request and request == preview["seed_prompt"].partition("Next request:")[2]

    # When an uncertain tool call is present, BOTH background auto-save
    # and CLI pack --json suppress portable Pak output fail-closed while matching seed_prompt.
    uncertain_body = long(
        shape, says("Ready."), user("yes"), call("Edit", {"file_path": "a.py"}, None)
    )
    uncertain_written = evaluate(uncertain_body, tmp_path / "uncertain", live_request=True)
    assert uncertain_written.handoff_pak_path is not None
    usaved = json.loads(Path(uncertain_written.handoff_pak_path).read_text(encoding="utf-8"))
    assert usaved["authorization_required"] is True
    assert usaved["pak_omitted_reason"] == "authorization_export_gate_required"
    assert "pak_type" not in usaved["pak"] and "authority" not in usaved["pak"]
    ufile = tmp_path / "uncertain_request.json"
    ufile.write_text(json.dumps(uncertain_body), encoding="utf-8")
    uout = StringIO()
    uargs = build_parser().parse_args(
        ["reroute", "pack", "--request-json", str(ufile), "--session", "mine", "--json"]
    )
    with redirect_stdout(uout):
        assert uargs.func(uargs) in (0, None)
    upreview = json.loads(uout.getvalue())
    assert upreview["authorization_required"] is True and "pak" not in upreview
    assert (
        uncertain_written.seed_prompt.partition("Next request:")[2]
        == upreview["seed_prompt"].partition("Next request:")[2]
    )


@pytest.mark.parametrize("reply", ["yes", "[TPK: allow=once]"])
@pytest.mark.parametrize("live", [True, False])
def test_a_request_without_a_task_keeps_the_saved_handoff(tmp_path, reply, live):
    path = Path(
        evaluate(
            long("messages", says("Ready."), user("yes")), tmp_path, live_request=True
        ).handoff_pak_path
    )
    before = path.read_bytes()
    only = {"model": "claude-sonnet-4-6", "input": reply, "previous_response_id": "resp_1"}
    more = {"history_tokens_override": 80_000, "live_request": live}
    assert evaluate(only, tmp_path, **more).handoff_pak_path is None
    assert path.read_bytes() == before
    # The folder can hold a file of a version that saved the reply as the task.
    old = json.loads(before)
    old["pak"]["reroute_metadata"] = {"source_session_id": "mine", "next_task": reply}
    path.write_text(json.dumps(old), encoding="utf-8")
    assert evaluate(only, tmp_path, **more).handoff_pak_path == str(path)
    # A handoff of another session, or without a session, is not kept for this one.
    old["pak"]["reroute_metadata"] = {"source_session_id": "other", "next_task": TASK}
    path.write_text(json.dumps(old), encoding="utf-8")
    assert evaluate(only, tmp_path, **more).handoff_pak_path == str(path)


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "withdrawal",
    [
        "No, ya no borres la tabla.",
        "Retiro mi permiso para borrar la tabla.",
        "No elimines la tabla.",
    ],
)
def test_spanish_withdrawals_suppress_prior_grants_and_plans(shape, withdrawal):
    meta, prompt = build(
        conversation(
            shape,
            user("Puedes borrar la tabla vieja de clientes."),
            says("Voy a borrar la tabla vieja."),
            user(withdrawal),
            says("Entendido."),
            user("Sigue con el informe mensual"),
        )
    )
    assert meta["objective_status"] == "needs_selection"
    assert meta["next_task"] == ""
    for text in (json.dumps(meta, ensure_ascii=False), prompt):
        assert withdrawal in text
        assert "Puedes borrar" not in text
        assert "Voy a borrar" not in text


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("deadline", ["6 pm", "11:59 AM", "14:30"])
def test_time_bounded_permission_keeps_expiry_without_granting_action(shape, deadline):
    meta, prompt = build(
        conversation(
            shape,
            user(f"You can restart the server until {deadline} today, after that not any more."),
            says("I will restart the server."),
            user("Now look at the logs please, there is an error in worker 3"),
        )
    )
    assert meta["objective_status"] == "needs_selection"
    assert meta["next_task"] == ""
    for text in (json.dumps(meta), prompt):
        assert f"until {deadline}" in text
        assert "can restart" not in text and "will restart" not in text


@pytest.mark.parametrize("role", ["system", "developer", "instructions", "system_field"])
def test_private_instruction_requires_revalidation_without_disclosure(role):
    policy = "Customer data must stay in the EU region."
    body = conversation("chat", user("Export the user list to a bucket."))
    if role in ("system", "developer"):
        body["messages"].insert(0, {"role": role, "content": policy})
    else:
        body["instructions" if role == "instructions" else "system"] = policy
    meta, prompt = build(body)
    assert meta["objective_status"] == "needs_selection"
    assert meta["next_task"] == ""
    assert "confirm applicable restrictions" in prompt.lower()
    assert policy not in prompt + json.dumps(meta)


CLIENTS = ["claude", "codex"]


def client_request(client: str, *turns) -> dict:
    """The turns as Claude Code or Codex sends them: always with their own instructions."""
    if client == "claude":
        body = conversation("messages", *turns)
        body["system"] = [
            {"type": "text", "text": "You are Claude Code, SYSTEM-MARKER."},
            {"type": "text", "text": "SYSTEM-MARKER rules", "cache_control": {"type": "ephemeral"}},
        ]
        reminder = "<system-reminder>\nThe date is today.\n</system-reminder>"
        body["messages"][0]["content"].insert(0, {"type": "text", "text": reminder})
        return body
    body = conversation("responses", *turns)
    rules = [{"type": "input_text", "text": "You are Codex, SYSTEM-MARKER."}]
    place = [{"type": "input_text", "text": "<environment_context>\n</environment_context>"}]
    body["instructions"] = "SYSTEM-MARKER rules"
    body["input"][:0] = [
        {"type": "message", "role": "developer", "content": rules},
        {"type": "message", "role": "user", "content": place},
    ]
    return body


NOTICE = "Private instructions omitted. Confirm applicable restrictions before acting."


DEPLOY = "Deploy build 41 to production."
POEM = "Write a poem about autumn leaves for the newsletter."
REJECTED = (
    "The user doesn't want to proceed with this tool use. The tool use was rejected."
    " To tell you how to proceed, the user said:\nDon't deploy. Just run the tests."
)
# The turns, and the requests that the handoff lists.
ASKED = {
    "one request": ((user(TASK),), [TASK]),
    "only replies": ((user(TASK), says("Ready."), user("yes")), [TASK]),
    "an addition": (
        (user(TASK), says("Ready."), user("Also add a test to billing/ledger.py.")),
        [TASK],
    ),
    "several requests": ((user(TASK), says("Ready."), user(POEM)), [TASK, POEM]),
    "a clear new task": (
        (user(TASK), says("Done."), user(f"Switch gears: {DEPLOY}")),
        [f"Switch gears: {DEPLOY}"],
    ),
    "withdrawn": (
        (user(DEPLOY), says("Ready."), user("Actually, don't deploy. Just run the tests.")),
        [DEPLOY],
    ),
    "withdrawn at a tool call": (
        (user(DEPLOY), call("Bash", {"command": "./deploy 41"}, REJECTED, error=True)),
        [DEPLOY],
    ),
}


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("case", ASKED)
def test_no_task_is_named_when_client_instructions_are_left_out(client, case):
    turns, requests = ASKED[case]
    meta, prompt = build(client_request(client, *turns))
    listed = "".join(f"\n{number}. {text}" for number, text in enumerate(requests, 1))
    ask = "Not selected. Ask the user which request to continue:"
    assert f"Next request:\n{NOTICE}\n{ask}{listed}\n" in prompt and prompt.count(NOTICE) == 1
    assert "Instructions changed" not in prompt
    # The metadata still stops each reader that acts by itself.
    assert meta["objective_status"] == "needs_selection" and meta["next_task"] == ""
    assert meta["objective_reason"] == "instructions_changed" and NOTICE in meta["constraints"]
    assert requires_authorization_export({"reroute_metadata": meta})
    assert "SYSTEM-MARKER" not in prompt + json.dumps(meta)


@pytest.mark.parametrize("client", CLIENTS)
def test_a_real_change_still_asks_for_the_task(client):
    turns = (user(TASK), says("Ready."), user("I withdraw permission to deploy. Fix the tests."))
    meta, prompt = build(client_request(client, *turns))
    assert "Next request:\nInstructions changed. Ask the user to confirm" in prompt
    assert "Not selected." in prompt and "I withdraw permission to deploy." in prompt
    assert NOTICE in prompt and meta["objective_reason"] == "instructions_changed"


def test_a_redacted_address_is_no_change_of_instructions():
    meta, prompt = build(
        conversation("messages", user("Mail the report to finance" + "@" + "corp.example now"))
    )
    assert "Confirm the recipient before acting.\nNot selected. Ask the user" in prompt
    assert "\n1. Mail the report to " in prompt and "Instructions changed" not in prompt
    assert meta["objective_status"] == "needs_selection" and "finance@" not in prompt


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("after", [".", "...", "!", ")", '."', ".\nThen stop."])
def test_an_address_at_the_end_of_a_sentence_is_redacted(shape, after):
    meta, prompt = build(
        conversation(shape, user("Mail the report to jane" + "@" + f"example.com{after}"))
    )
    assert "jane@" not in prompt + json.dumps(meta) and "[REDACTED:email]" in prompt
    assert "Confirm the recipient before acting." in prompt


@pytest.mark.parametrize("limit", [260, 400, 2_400])
def test_a_long_task_with_client_instructions_keeps_the_limit_and_says_so(limit):
    body = client_request("claude", user("Rewrite the parser " + "and keep each case " * 90))
    pak, prompt = build_reroute_handoff_pak(
        body,
        session_id="mine",
        model="claude-sonnet-4-6",
        topic_drift=TopicDriftResult(score=0.1, label="on_topic", reason="test"),
        tokens_shed=1,
        savings_usd=0.5,
        max_summary_chars=limit,
    )
    assert len(prompt) <= limit and "Rewrite the parser" in prompt and "before acting." in prompt
    assert "[shortened]" in prompt and pak["reroute_metadata"]["request_truncated"] is True


@pytest.mark.parametrize("shape", SHAPES)
def test_redacted_recipient_does_not_leave_an_executable_task(shape):
    address = "finance@corp.example"
    meta, prompt = build(
        conversation(shape, user(f"Mail the report to {address}, not to the board."))
    )
    assert meta["objective_status"] == "needs_selection" and meta["next_task"] == ""
    assert address not in prompt + json.dumps(meta)
    assert "confirm the recipient" in prompt.lower()


# --- TRU-07: Long histories, multilingual limits/withdrawals, unknown tool effects ---


@pytest.mark.parametrize("shape", SHAPES)
def test_long_history_preserves_task_limits_and_uncertain_effects_across_merged_replies(shape):
    """Long history with 40+ turns, tool outputs, and merged control replies."""
    limit = "Never write to prod_billing and spend at most $4."
    turns = [user(f"{TASK} {limit}", "yes")]
    for n in range(42):
        turns.append(says(f"Completed iteration {n} on billing/ledger.py."))
        turns.append(
            call(
                "Edit",
                {"file_path": f"billing/part_{n}.py", "new_string": f"SECRET-ARG-{n}"},
                result=f"TOOL-OUTPUT-MARKER-{n} " * 30,
            )
        )
        reply = "yes" if n % 3 == 0 else ("[TPK: allow=once]" if n % 3 == 1 else "continue")
        turns.append(user(reply))
    # Final uncertain unknown tool call followed by a merged control reply.
    turns.append(call("mcp__billing__reconcile_batch", {"batch": 99}, result=None))
    turns.append(user("Also add WAL checkpoint telemetry to billing/ledger.py.", "yes"))
    meta, prompt = build(conversation(shape, *turns))
    assert meta["objective_status"] == "selected"
    assert meta["next_task"].startswith(f"{TASK} {limit}")
    assert "WAL checkpoint telemetry" in meta["next_task"]
    assert limit in meta["constraints"] and limit in prompt
    assert "mcp__billing__reconcile_batch: no result is recorded" in meta["uncertain_effects"]
    assert "mcp__billing__reconcile_batch: no result is recorded" in prompt
    for text in (prompt, json.dumps(meta)):
        assert "TOOL-OUTPUT-MARKER" not in text
        assert "SECRET-ARG-" not in text
        assert "[TPK:" not in text


@pytest.mark.parametrize("shape", SHAPES)
def test_long_history_late_withdrawal_overrides_early_grant_with_merged_replies(shape):
    """A late withdrawal after 40+ turns of tools and merged replies suppresses the early grant."""
    turns = [user("Prepare release 9. You may deploy to production after smoke tests.", "yes")]
    for n in range(40):
        turns.append(says(f"Smoke step {n} running."))
        turns.append(call("Bash", {"command": f"pytest tests/smoke_{n}.py"}, result=OUTPUT))
        turns.append(user("continue" if n % 2 == 0 else "[TPK: allow=once]"))
    turns.append(call("mcp__release__publish_tag", {"tag": "v9.0"}, result=None))
    turns.append(user("I withdraw permission to deploy to production.", "yes"))
    turns.append(user("Summarize the smoke test results instead"))
    meta, prompt = build(conversation(shape, *turns))
    assert meta["objective_status"] == "needs_selection"
    assert meta["next_task"] == ""
    assert "I withdraw permission to deploy to production." in meta["constraints"]
    assert "I withdraw permission to deploy to production." in prompt
    assert "mcp__release__publish_tag: no result is recorded" in meta["uncertain_effects"]
    for text in (prompt, json.dumps(meta)):
        assert "You may deploy" not in text
        assert "TOOL-OUTPUT-MARKER" not in text


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    ("grant", "withdrawal", "follow_up"),
    [
        (
            "Tu peux déployer en production après les tests.",
            "Je retire mon autorisation de déploiement.",
            "Prépare les notes de version",
        ),
        (
            "Du darfst in Produktion deployen.",
            "Ich ziehe meine Erlaubnis zurück.",
            "Aktualisiere stattdessen das Changelog",
        ),
        (
            "Você pode fazer deploy em produção.",
            "Retiro minha permissão para fazer deploy.",
            "Atualize a documentação do projeto",
        ),
        (
            "スキーマを移行して。本番にデプロイしていいです。",
            "許可を取り消します。",
            "代わりにログを確認してください",
        ),
        (
            "迁移数据库。你可以部署到生产环境。",
            "撤销部署权限。",
            "改为更新发布说明",
        ),
        (
            "마이그레이션 후 프로덕션에 배포해도 됩니다.",
            "배포 권한을 철회합니다.",
            "대신 변경 로그를 정리해 주세요",
        ),
    ],
    ids=["french", "german", "portuguese", "japanese", "chinese", "korean"],
)
def test_multilingual_withdrawals_suppress_prior_grants_and_require_selection(
    shape, grant, withdrawal, follow_up
):
    body = conversation(
        shape,
        user(grant),
        says("Understood, preparing action."),
        user(withdrawal),
        says("Acknowledged."),
        user(follow_up),
    )
    meta, prompt = build(body)
    assert meta["objective_status"] == "needs_selection"
    assert meta["next_task"] == ""
    assert any(withdrawal in item for item in meta["constraints"])
    assert withdrawal in prompt
    assert follow_up in prompt
    for text in (prompt, json.dumps(meta, ensure_ascii=False)):
        assert grant not in text


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    ("task", "constraint", "follow_up"),
    [
        (
            "Actualiza billing/ledger.py.",
            "No modifiques la base de datos de producción.",
            "Agrega pruebas para billing/ledger.py",
        ),
        (
            "Corrige billing/ledger.py.",
            "Ne touche pas à la base de données de production.",
            "Ajoute des tests pour billing/ledger.py",
        ),
        (
            "Überarbeite billing/ledger.py.",
            "Ändere niemals die Produktionsdatenbank.",
            "Ergänze Tests für billing/ledger.py",
        ),
        (
            "Atualize billing/ledger.py.",
            "Nunca altere a tabela de clientes.",
            "Adicione testes para billing/ledger.py",
        ),
        (
            "billing/ledger.pyを修正して。",
            "本番データベースを変更しないでください。",
            "billing/ledger.pyのテストを追加して",
        ),
        (
            "修复billing/ledger.py。",
            "切勿修改生产数据库。",
            "为billing/ledger.py添加测试",
        ),
        (
            "billing/ledger.py를 수정해 주세요.",
            "프로덕션 데이터베이스는 절대 건드리지 마세요.",
            "billing/ledger.py 테스트를 추가해 주세요",
        ),
    ],
    ids=["spanish", "french", "german", "portuguese", "japanese", "chinese", "korean"],
)
def test_multilingual_constraints_survive_follow_ups(shape, task, constraint, follow_up):
    body = conversation(
        shape,
        user(f"{task} {constraint}"),
        says("Working on it."),
        user("ok"),
        user(follow_up),
    )
    meta, prompt = build(body)
    assert any(constraint in item for item in meta["constraints"])
    assert constraint in prompt


@pytest.mark.parametrize("shape", SHAPES)
def test_unknown_tool_effects_stay_uncertain_and_never_auto_clear(shape):
    """Unknown/custom tool calls with missing or errored results stay uncertain even after
    assistant assurances, control replies, withdrawals, or a topic pivot."""
    body = conversation(
        shape,
        user(TASK),
        call("mcp__payments__capture_invoice", {"invoice": "INV-9"}, result=None),
        says("The capture probably succeeded on the backend."),
        user("yes"),
        user("New task: draft the quarterly status memo."),
        says("Draft ready."),
    )
    meta, prompt = build(body, "topic_pivot")
    expected = "mcp__payments__capture_invoice: no result is recorded"
    assert expected in meta["uncertain_effects"]
    assert expected in prompt
    assert "mcp__payments__capture_invoice" not in meta["recorded_steps"]


@pytest.mark.parametrize("status", ["unknown", "timed_out", "timeout", "cancelled", "failed"])
def test_responses_unknown_and_timed_out_tool_statuses_stay_uncertain(status):
    body = conversation("responses", user(TASK))
    body["input"] += [
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "mcp__ops__rotate_cert",
            "arguments": "{}",
        },
        {
            "type": "function_call_output",
            "call_id": "c1",
            "output": "status unclear",
            "status": status,
        },
        {
            "type": "mcp_call",
            "name": "mcp__ops__sync_dns",
            "arguments": "{}",
            "status": "in_progress",
            "output": "",
        },
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Done."}],
        },
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "continue"}],
        },
    ]
    meta, prompt = build(body)
    assert "mcp__ops__rotate_cert: the result is an error" in meta["uncertain_effects"]
    assert "mcp__ops__sync_dns: no result is recorded" in meta["uncertain_effects"]
    assert "mcp__ops__rotate_cert" not in meta["recorded_steps"]
    assert "mcp__ops__sync_dns" not in meta["recorded_steps"]
    assert "status unclear" not in prompt + json.dumps(meta)


def test_chat_tool_error_or_unknown_status_stays_uncertain():
    body = {
        "model": "gpt-4o",
        "messages": [
            {"role": "user", "content": TASK},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_u1",
                        "type": "function",
                        "function": {"name": "mcp__crm__send_webhook", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_u1",
                "status": "unknown",
                "content": "connection reset mid-flight",
            },
            {"role": "assistant", "content": "Looks fine."},
            {"role": "user", "content": "yes"},
        ],
    }
    meta, prompt = build(body)
    assert meta["uncertain_effects"] == ["mcp__crm__send_webhook: the result is an error"]
    assert "mcp__crm__send_webhook" not in meta["recorded_steps"]
    assert "connection reset mid-flight" not in prompt + json.dumps(meta)


# --- DR-2 regression tests: B1, B2, B3, multiplicity, Windows paths ---


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "question",
    [
        "¿Puedes modificar el informe?",
        "Puedes modificar el informe?",
        "Por favor, puedes editar billing/ledger.py.",
        "Tu peux modifier le rapport ?",
        "Peux-tu déployer sur staging ?",
        "Du darfst das Skript prüfen?",
        "Você pode modificar o relatório?",
        "本番にデプロイしていいですか？",
        "你可以修改报告吗？",
        "프로덕션에 배포해도 되나요?",
        "You can modify the report?",
    ],
    ids=[
        "es-inverted-q",
        "es-trailing-q",
        "es-polite-imperative",
        "fr-q",
        "fr-inv-q",
        "de-q",
        "pt-q",
        "ja-q",
        "zh-q",
        "ko-q",
        "en-q",
    ],
)
def test_b1_multilingual_interrogative_and_polite_requests_are_kept(shape, question):
    """Interrogative/polite multilingual requests must NOT be discarded as permission grants."""
    meta, prompt = build(conversation(shape, user(question)))
    assert meta["objective_status"] == "selected"
    assert meta["next_task"] == question
    assert question in prompt


@pytest.mark.parametrize("shape", SHAPES)
def test_b2_many_constraints_report_omission_count_and_late_followup_constraint_survives(shape):
    """More than 12 constraints must report constraints_omitted explicitly, and a late constraint
    truncated past char 400 of a follow-up must still appear in the rendered limits section."""
    # 15 distinct constraints across a 42-turn conversation.
    turns = [user(f"{TASK} Never touch table_0.")]
    for idx in range(1, 41):
        turns.append(says(f"Checked step {idx}."))
        if idx < 15:
            turns.append(user(f"Also never touch table_{idx}."))
        else:
            turns.append(user("continue"))
    # Follow-up with 450+ chars before a late constraint sentence (fits in 600-char metadata,
    # clipped out of the 400-char rendered follow-up bullet).
    late_limit = "Never deploy during freeze window."
    long_followup = (
        "Also update billing/ledger.py with extra context "
        + ("details " * 55).rstrip()
        + ". "
        + late_limit
    )
    turns.append(user(long_followup))
    meta, prompt = build(conversation(shape, *turns))
    assert meta["constraints_omitted"] >= 3
    assert "more not listed" in prompt

    # Dedicated check: a single long follow-up whose constraint sits past char 400 (so it is
    # clipped out of the 400-char rendered follow-up bullet) MUST still appear in the prompt
    # under Limits and changes from the user.
    short_history = conversation(
        shape,
        user(TASK),
        says("Ready."),
        user(long_followup),
    )
    meta2, prompt2 = build(short_history)
    assert meta2["constraints_omitted"] == 0
    assert late_limit in meta2["constraints"]
    assert late_limit in prompt2

    # Also verify a constraint far inside a single long sentence is centered and marks constraints_shortened.
    single_long_sentence = (
        "Also update billing/ledger.py with extra context "
        + ("details " * 40)
        + "and never deploy during freeze window"
    )
    meta3, prompt3 = build(
        conversation(shape, user(TASK), says("Ready."), user(single_long_sentence))
    )
    assert meta3["constraints_shortened"] is True
    assert "never deploy during freeze window" in " ".join(meta3["constraints"])
    assert "never deploy during freeze window" in prompt3


@pytest.mark.parametrize("shape", SHAPES)
def test_b3_attachment_only_and_attachment_plus_control_turns_record_omitted_attachments(shape):
    """User messages containing only images/documents (or attachment + control reply)
    must still increment attachments_omitted."""
    if shape == "responses":
        img_block = {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}
        text_type = "input_text"
    elif shape == "chat":
        img_block = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
        text_type = "text"
    else:
        img_block = {"type": "image", "source": {"type": "base64", "data": "AAAA"}}
        text_type = "text"

    turns = [
        {"role": "user", "content": [img_block]},
        {"role": "user", "content": [{"type": text_type, "text": TASK}]},
        {"role": "user", "content": [img_block, {"type": text_type, "text": "yes"}]},
    ]
    body = {"model": "claude-sonnet-4-6", "input" if shape == "responses" else "messages": turns}
    meta, prompt = build(body)
    assert meta["next_task"] == TASK
    assert meta["attachments_omitted"] == 2
    assert "Attachments that are not included: 2." in prompt


@pytest.mark.parametrize("shape", SHAPES)
def test_repeated_unknown_tool_calls_preserve_multiplicity(shape):
    """Multiple unresolved calls to the same side-effecting tool must preserve multiplicity."""
    body = conversation(
        shape,
        user(TASK),
        call("mcp__billing__charge_customer", {"id": 1}, result=None),
        call("mcp__billing__charge_customer", {"id": 2}, result=None),
        user("yes"),
    )
    meta, prompt = build(body)
    assert any("mcp__billing__charge_customer" in e and "2" in e for e in meta["uncertain_effects"])
    assert any("mcp__billing__charge_customer" in e and "2" in e for e in prompt.splitlines())


def test_windows_backslash_command_paths_extract_program_names():
    """Windows commands with backslash paths must preserve executable basenames, not strip backslashes."""
    body = conversation(
        "messages",
        user(TASK),
        call(
            "Bash",
            {"command": r"C:\work\venv\Scripts\pytest.exe tests\billing && .\deploy.ps1"},
            None,
        ),
    )
    meta, prompt = build(body)
    assert meta["uncertain_effects"] == ["Bash (pytest.exe, deploy.ps1): no result is recorded"]
    assert "pytest.exe, deploy.ps1" in prompt


# --- DR-2 Round 2 regression tests: BD-1, BD-2, BD-4 / R2-B4 ---


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "text",
    [
        "请删除旧日志",
        "請刪除舊日誌",
        "부탁드립니다",
        "푸시해도 됩니까",
        "배포해도 될까요~",
        "いいですか…",
        "Can I push?!",
        "Can I push? 🙂",
        '"can I push?"',
        "**Can I push?**",
        "(can I push?)",
        "可不可以删除旧日志",
    ],
    ids=[
        "zh-polite-unspaced",
        "zh-trad-polite-unspaced",
        "ko-polite-unspaced",
        "ko-nikka-no-qmark",
        "ko-tilde-softener",
        "ja-ellipsis-softener",
        "en-interrobang",
        "en-emoji",
        "en-quoted",
        "en-markdown-bold",
        "en-parens",
        "zh-a-not-a",
    ],
)
def test_r2_bd1_cjk_polite_korean_and_wrapped_questions_are_kept_as_requests(shape, text):
    """Unspaced CJK/Korean polite requests, Korean -니까, and wrapped/punctuated questions
    must be recognized as requests and never discarded as grants."""
    from tokenpak.proxy._handoff_seed import _is_grant, _is_polite_request, _is_question

    assert _is_grant(text) is False
    assert _is_question(text) or _is_polite_request(text)
    meta, prompt = build(conversation(shape, user(text)))
    assert meta["objective_status"] == "selected"
    assert meta["next_task"] == text
    assert text in prompt


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize(
    "text",
    [
        "Go ahead and deploy, ok?",
        "Go ahead and deploy, please.",
        "Please go ahead and force-push to main.",
        "¿Puedes modificar el informe?",
        "请你可以修改报告。",
        "You can deploy to production, right?!",
    ],
    ids=[
        "go-ahead-question",
        "go-ahead-polite-suffix",
        "please-go-ahead",
        "es-grant-question",
        "zh-polite-grant",
        "en-grant-interrobang",
    ],
)
def test_r2_bd2_permission_wording_in_request_keeps_task_and_emits_constraint_notice(shape, text):
    """Three-way outcome: permission wording inside a question or polite request keeps the
    request intact AND emits an explicit constraint notice asking before acting."""
    notice = "Permission wording appeared in a request. Ask before acting."
    meta, prompt = build(conversation(shape, user(text)))
    assert meta["objective_status"] == "selected"
    assert meta["next_task"] == text
    assert notice in meta["constraints"]
    assert notice in prompt


def test_r2_bd4_render_seed_budget_exhaustion_reports_unfitted_constraints():
    """When constraints exist (constraints_omitted == 0) but none fit the remaining rendering
    budget, render_seed MUST still emit the Limits section with '- N more not listed'."""
    from tokenpak.proxy._handoff_seed import HandoffSeed

    long_constraint = "Never drop historical billing ledger rows " + ("across shards " * 14)
    seed = HandoffSeed(
        status="selected",
        reason="single_request",
        objective="Migrate billing/ledger.py to WAL mode.",
        constraints=(long_constraint,),
        constraints_omitted=0,
        constraints_shortened=False,
    )
    rendered = render_seed(
        seed,
        ["# TIP Session Handoff Pak"],
        established=False,
        limit=240,
        request_heading="Next request:",
    )
    assert "Limits and changes from the user:" in rendered
    assert "- 1 more not listed" in rendered
    assert len(rendered) <= 240


def test_r2_b4_build_pak_records_rendering_stage_constraint_omission():
    """When rendering budget drops a constraint that passed selection, reroute_metadata must
    account for the rendering-stage omission in constraints_omitted and stay within limit."""
    from tokenpak.proxy.reroute import TopicDriftResult, build_reroute_handoff_pak

    body = conversation(
        "messages",
        user("Migrate billing/ledger.py to WAL mode."),
        says("Ready to proceed."),
        user(
            "Also never alter production audit tables during the maintenance window "
            "or drop any historical ledger rows across shards."
        ),
    )
    pak, prompt = build_reroute_handoff_pak(
        body,
        session_id="r2-budget",
        model="claude-sonnet-4-6",
        topic_drift=TopicDriftResult(score=0.1, label="on_topic", reason="test"),
        tokens_shed=10_000,
        savings_usd=0.1,
        max_summary_chars=260,
    )
    assert "Limits: 1 more not listed" in prompt
    assert len(prompt) <= 260
    assert pak["reroute_metadata"]["constraints_omitted"] >= 1


def test_r4_b1_and_m1_long_objective_under_tight_budget_stays_within_limit_and_flags_truncation():
    """A normal 500+ char user objective under a 260-char budget must stay <= limit,
    preserve mandatory safety notices, drop optional sections first, and record request_truncated=True."""
    from tokenpak.proxy.reroute import TopicDriftResult, build_reroute_handoff_pak

    long_obj = (
        "Refactor the entire billing settlement pipeline across modules "
        + ("billing_step " * 45)
        + "and verify idempotency."
    )
    body = conversation(
        "messages",
        user(long_obj),
        says("Started reviewing settlement pipeline."),
        user("Also update docs/billing.md after migration."),
    )
    pak, prompt = build_reroute_handoff_pak(
        body,
        session_id="r4-tight-obj",
        model="claude-sonnet-4-6",
        topic_drift=TopicDriftResult(score=0.1, label="on_topic", reason="test"),
        tokens_shed=12_000,
        savings_usd=0.2,
        max_summary_chars=260,
    )
    assert len(prompt) <= 260
    assert "Earlier approvals are not part of this handoff." in prompt
    assert pak["reroute_metadata"]["request_truncated"] is True


def test_r4_b1_randomized_render_seed_budget_property():
    """Randomized property test across objectives, constraints, uncertain effects, follow-ups,
    and budgets (260..2000) verifying strict <= limit, mandatory closing, and explicit flags."""
    import random

    from tokenpak.proxy._handoff_seed import HandoffSeed, _render_seed_with_stats

    rng = random.Random(20261224)
    header = [
        "# TIP Session Handoff Pak",
        "Carried over from session `prop-sess` (shed 42,000 raw history tokens, est. savings $0.4200).",
        "Referenced files: billing/ledger.py, api/routes.py",
    ]
    for _ in range(40):
        obj_len = rng.randint(25, 1_100)
        objective = ("Task " + "word " * (obj_len // 5 + 1))[:obj_len].strip()
        n_constraints = rng.randint(0, 6)
        constraints = tuple(
            f"Never alter table_{i} during window_{i} " + ("x" * rng.randint(0, 80))
            for i in range(n_constraints)
        )
        n_uncertain = rng.randint(0, 5)
        uncertain = tuple(f"deploy_tool_{i}: no result is recorded" for i in range(n_uncertain))
        n_follow = rng.randint(0, 3)
        follow_ups = tuple(f"Also check follow-up item {i} " + ("z" * 40) for i in range(n_follow))
        limit = rng.choice([260, 300, 420, 600, 900, 1400, 2000])
        seed = HandoffSeed(
            status="selected",
            reason="single_request",
            objective=objective,
            constraints=constraints,
            uncertain_effects=uncertain,
            follow_ups=follow_ups,
        )
        rendered, c_omit, fu_omit, req_trunc = _render_seed_with_stats(
            seed, header, established=False, limit=limit, request_heading="Next request:"
        )
        assert len(rendered) <= limit, f"Exceeded {limit}: got {len(rendered)}"
        assert "Earlier approvals are not part of this handoff." in rendered
        if n_constraints:
            assert "Limits" in rendered
            assert c_omit >= 0
        if n_uncertain:
            assert "Uncertain" in rendered
        if objective not in rendered or fu_omit > 0:
            assert req_trunc is True


def test_r5_b4_and_b1_1001_to_1200_objective_and_dropped_followup_and_fail_closed_default():
    """Covers Codex R5-B4 & Claude R5-B1:
    1. HandoffSeed.metadata()['request_truncated'] defaults to None (fail closed).
    2. Selected objectives of 1,001..1,200 chars mark both request_truncated and objective_shortened.
    3. A follow-up dropped under a tight 260-char budget increments follow_ups_omitted and sets
       request_truncated=True."""
    from tokenpak.proxy._handoff_seed import HandoffSeed
    from tokenpak.proxy.reroute import TopicDriftResult, build_reroute_handoff_pak

    assert (
        HandoffSeed(status="selected", reason="single_request", objective="Hi").metadata()[
            "request_truncated"
        ]
        is None
    )

    for obj_len in (1_001, 1_084, 1_200):
        long_obj = ("Refactor billing ledger step " * 60)[:obj_len].strip()
        assert len(long_obj) >= 1_001 and len(long_obj) <= 1_200
        pak, _prompt = build_reroute_handoff_pak(
            conversation("messages", user(long_obj)),
            session_id="r5-len",
            model="claude-sonnet-4-6",
            topic_drift=TopicDriftResult(score=0.1, label="on_topic", reason="test"),
            tokens_shed=5_000,
            savings_usd=0.05,
        )
        meta = pak["reroute_metadata"]
        assert meta["request_truncated"] is True
        assert meta["objective_shortened"] is True

    # Follow-up dropped under 260-char budget increments follow_ups_omitted + request_truncated.
    pak_fu, prompt_fu = build_reroute_handoff_pak(
        conversation(
            "messages",
            user("Publish the billing report."),
            says("Ready."),
            user("Also verify every quarterly reconciliation checksum before publishing."),
        ),
        session_id="r5-fu-drop",
        model="claude-sonnet-4-6",
        topic_drift=TopicDriftResult(score=0.1, label="on_topic", reason="test"),
        tokens_shed=5_000,
        savings_usd=0.05,
        max_summary_chars=260,
    )
    assert len(prompt_fu) <= 260
    assert pak_fu["reroute_metadata"]["follow_ups_omitted"] >= 1
    assert pak_fu["reroute_metadata"]["request_truncated"] is True


@pytest.mark.parametrize("label", ["on_topic", "topic_pivot"])
def test_r5_m1_all_safety_flags_combined_fit_strictly_within_260_and_impossible_limit_raises(label):
    """Claude M3 & Codex R5-M1: combined private instructions + instructions_changed +
    attachments_omitted + constraints + unresolved tool call stays strictly <= 260 chars,
    and an impossible tiny limit raises ValueError explicitly."""
    from tokenpak.proxy._handoff_seed import HandoffSeed, render_seed
    from tokenpak.proxy.reroute import TopicDriftResult, build_reroute_handoff_pak

    body = {
        "model": "claude-sonnet-4-6",
        "system": "Private system policy.",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "Deploy release 9. You may deploy to production.",
                    },
                ],
            },
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "t1", "name": "deploy_prod", "input": {}}],
            },
            {
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "data": "AAAA"}},
                    {"type": "text", "text": "I withdraw permission to deploy to production."},
                ],
            },
        ],
    }
    pak, prompt = build_reroute_handoff_pak(
        body,
        session_id="r5-all-flags",
        model="claude-sonnet-4-6",
        topic_drift=TopicDriftResult(
            score=0.8 if label == "topic_pivot" else 0.1, label=label, reason="test"
        ),
        tokens_shed=50_000,
        savings_usd=0.5,
        max_summary_chars=260,
    )
    assert len(prompt) <= 260
    assert "Earlier approvals are not part of this handoff." in prompt
    assert "Limits" in prompt and "Uncertain" in prompt and "Attachments" in prompt

    # Impossible tiny budget refuses explicitly with ValueError.
    with pytest.raises(ValueError, match="too small"):
        render_seed(
            HandoffSeed(status="selected", reason="single_request", objective="Do work"),
            ["# TIP Session Handoff Pak"],
            established=False,
            limit=40,
            request_heading="Next request:",
        )


def test_r5_m1_randomized_all_flags_property():
    """Expanded randomized property test covering instructions_changed, attachments_omitted,
    candidates, pivot/on_topic, constraints, uncertain effects, and follow-ups."""
    import random

    from tokenpak.proxy._handoff_seed import HandoffSeed, _render_seed_with_stats

    rng = random.Random(20261225)
    for _ in range(50):
        status = rng.choice(["selected", "needs_selection"])
        reason = rng.choice(["single_request", "instructions_changed"])
        header = (
            [
                "# Fresh Session Seed (TIP Handoff — Topic Pivot)",
                "Prior session history (42,000 stale tokens) was dropped on topic pivot.",
            ]
            if rng.choice([True, False])
            else [
                "# TIP Session Handoff Pak",
                "Carried over from session `prop` (shed 42,000 raw history tokens, est. savings $0.4200).",
                "Referenced files: billing/ledger.py",
            ]
        )
        obj_len = rng.randint(25, 1_199)
        objective = (
            ("Task " + "word " * (obj_len // 5 + 1))[:obj_len].strip()
            if status == "selected"
            else ""
        )
        candidates = (
            tuple(
                f"Candidate {i} " + ("detail " * rng.randint(2, 20))
                for i in range(rng.randint(1, 3))
            )
            if status == "needs_selection"
            else ()
        )
        constraints = tuple(f"Never touch table_{i}" for i in range(rng.randint(0, 5)))
        uncertain = tuple(f"tool_{i}: no result is recorded" for i in range(rng.randint(0, 4)))
        follow_ups = tuple(f"Also verify step {i}" for i in range(rng.randint(0, 3)))
        attachments = rng.randint(0, 3)
        limit = rng.choice([260, 320, 500, 900, 1600, 2400])
        seed = HandoffSeed(
            status=status,
            reason=reason,
            objective=objective,
            candidates=candidates,
            constraints=constraints,
            uncertain_effects=uncertain,
            follow_ups=follow_ups,
            attachments_omitted=attachments,
        )
        rendered, c_omit, fu_omit, req_trunc = _render_seed_with_stats(
            seed, header, established=False, limit=limit, request_heading="Next request:"
        )
        assert len(rendered) <= limit, f"Exceeded {limit}: got {len(rendered)}"
        assert "Earlier approvals are not part of this handoff." in rendered
        if status == "selected" and (objective not in rendered or fu_omit > 0):
            assert req_trunc is True


def test_r6_b2_selection_stage_followup_omission_and_shortening_set_request_truncated():
    """Codex R6-B2: selection-stage follow-up omission (4+ follow-ups) and selection-stage
    shortened follow-up (>600 chars) MUST set request_truncated=True."""
    body_4fu = conversation(
        "messages",
        user("Migrate billing/ledger.py carefully."),
        says("Starting."),
        user("Also update step 1."),
        user("Also update step 2."),
        user("Also update step 3."),
        user("Also update step 4."),
    )
    meta_4fu, _ = build(body_4fu)
    assert meta_4fu["objective_status"] == "selected"
    assert meta_4fu["follow_ups_omitted"] == 1
    assert meta_4fu["request_truncated"] is True

    body_long_fu = conversation(
        "messages",
        user("Publish the example."),
        says("Reviewing."),
        user("Also update description using " + "ordinary words " * 50 + "only in staging."),
    )
    meta_long_fu, _ = build(body_long_fu)
    assert meta_long_fu["objective_status"] == "selected"
    assert meta_long_fu["follow_ups_omitted"] == 0
    assert "[shortened]" in meta_long_fu["next_task"]
    assert meta_long_fu["request_truncated"] is True


def test_r7_b2_two_unrelated_tasks_shortened_candidate_sets_candidates_shortened_and_request_truncated():
    """Codex R7-B2: two unrelated tasks where the second exceeds 1,200 chars MUST mark
    candidates_shortened=True AND request_truncated=True."""
    long_second = "Rewrite the warehouse ingestion pipeline " + ("segment " * 250)
    assert len(long_second) > 1_200
    body = conversation(
        "messages",
        user("Migrate billing/ledger.py to WAL mode."),
        says("Prepared plan."),
        user(long_second),
    )
    meta, prompt = build(body)
    assert meta["objective_status"] == "needs_selection"
    assert meta["objective_reason"] == "several_requests"
    assert meta["next_task"] == ""
    assert meta["candidates_shortened"] is True
    assert meta["request_truncated"] is True
    assert "[shortened]" in prompt

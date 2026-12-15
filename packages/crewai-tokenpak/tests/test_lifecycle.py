"""Exercise the public hook as an integrator would, without a provider account."""

from types import SimpleNamespace

import pytest
from crewai_tokenpak import AgentContextConfig, TokenPakContext, TokenPakCrew, TokenPakCrewAIHook


def task(role="writer", **kwargs):
    return SimpleNamespace(agent=SimpleNamespace(role=role), name="draft", **kwargs)


def test_global_limit_is_shared_across_latest_agent_contexts():
    hook = TokenPakCrewAIHook(
        total_budget=6,
        per_agent_budget=5,
        agent_overrides={"writer": AgentContextConfig(budget=70)},
        shared_context="x" * 20,
    )
    assert hook.build_context(task(), []) == "x" * 20
    assert hook.build_context(task("reader"), []) == "xxxx"
    assert hook.build_context(task("manager"), []) == ""
    assert hook.context_manager.remaining_budget() == 0
    assert hook.build_context(task(), []) == "x" * 20
    hook.reset_reports()
    assert hook.last_report is None
    assert hook.context_manager.get_usage() == {}


def test_direct_context_resolves_the_default_and_respects_explicit_opt_out():
    hook = TokenPakCrewAIHook()
    outputs = [SimpleNamespace(raw="  def f():\n    pass\n\n")]
    assert hook.build_context(task(), outputs) == outputs[0].raw
    assert hook.build_context(task(context=[]), outputs) == ""
    assert hook.build_context(task(context=False), outputs) == ""


def test_hook_delegates_crew_formatting_exactly_once_and_restores_inheritance():
    class Crew:
        calls = 0

        def _get_context(self, task, task_outputs):
            self.calls += 1
            return "if ok:\n    do()\n    do()\n"

    crew = Crew()
    hook = TokenPakCrewAIHook(shared_context="rules")
    hook.apply_to_crew(crew)
    hook.apply_to_crew(crew)
    assert crew._get_context(task(), []) == "rules\n\nif ok:\n    do()\n    do()\n"
    assert crew.calls == 1
    with pytest.raises(ValueError, match="hook"):
        TokenPakCrewAIHook().apply_to_crew(crew)
    hook.restore_crew(crew)
    hook.restore_crew(crew)
    assert "_get_context" not in vars(crew)
    assert crew._get_context(task(), []) == "if ok:\n    do()\n    do()\n"


def test_patching_an_empty_object_is_reversible():
    hook = TokenPakCrewAIHook(shared_context="prior")
    crew = SimpleNamespace()
    for _ in range(2):
        hook.apply_to_crew(crew)
        assert crew._get_context(task(), []) == "prior"
        hook.restore_crew(crew)
        assert vars(crew) == {}


@pytest.mark.parametrize("bad", [True, -1, 1.25, 2**53])
def test_invalid_limits_are_detected_before_kickoff(bad):
    with pytest.raises(ValueError, match="budget"):
        TokenPakContext(total_budget=bad)
    with pytest.raises(ValueError, match="budget"):
        TokenPakContext(per_agent_budget=bad)
    with pytest.raises(ValueError, match="budget"):
        TokenPakContext(agent_overrides={"writer": AgentContextConfig(budget=bad)})
    with pytest.raises(ValueError, match="budget"):
        TokenPakContext().compress_text("x", budget=bad)


def test_zero_budget_emits_no_text():
    ctx = TokenPakContext(total_budget=0, per_agent_budget=0)
    assert ctx.allocate_budget("writer") == 0
    assert ctx.compress_text("text", budget=0).text == ""


@pytest.mark.asyncio
async def test_async_kickoff_api_and_run_isolation():
    class Crew:
        async def kickoff_async(self, **kwargs):
            return self._get_context(task(kwargs["role"]), [])

    wrapped = TokenPakCrew(
        Crew(), TokenPakCrewAIHook(shared_context="ready", total_budget=2, per_agent_budget=2)
    )
    assert await wrapped.akickoff(role="reader") == "ready"
    assert await wrapped.akickoff(role="writer") == "ready"


def test_create_crew_from_native_factory_and_detached_reports(monkeypatch):
    import sys

    from crewai_tokenpak import CompletionHook

    monkeypatch.setitem(sys.modules, "crewai", SimpleNamespace(Crew=SimpleNamespace))
    wrapped = TokenPakCrew.create(agents=("a",), tasks=("plan",), verbose=False)
    assert (
        wrapped.crew.agents == ["a"] and wrapped.crew.tasks == ["plan"] and not wrapped.crew.verbose
    )
    with pytest.raises(NotImplementedError):
        CompletionHook().apply_to_crew(wrapped.crew)
    hook = TokenPakCrewAIHook(total_budget=8, per_agent_budget=6)
    hook.build_context(task(), [], base_context="ab " * 200)
    report = hook.last_report
    assert report.savings_tokens == report.original_tokens - report.compressed_tokens > 0
    assert report.savings_percent == round(100 * report.savings_tokens / report.original_tokens, 2)
    hook.reports.clear()
    assert hook.reports == [report]
    result = hook.context_manager.compress_text("a" * 100, budget=6)
    assert result.savings_tokens > 0
    assert result.savings_ratio == result.savings_tokens / result.original_tokens


def test_evidence_and_state_fit_the_rendered_wire_or_no_record_is_created(tmp_path):
    from crewai_tokenpak import TokenPakHandoff

    from tokenpak.orchestration.handoff import HandoffBlock, HandoffManager

    mgr = HandoffManager(tmp_path, allowed_agents=["writer", "reviewer"])
    h = TokenPakHandoff(budget=30, manager=mgr)
    extra = [HandoffBlock(type="evidence", id="run", content="2 tests failed")]
    wire = h.prepare_handoff(
        {"notes": "a" * 500}, "writer", "reviewer", extra_blocks=extra, whats_next="review"
    )
    result = h.receive_handoff_wire(wire)
    assert "2 tests failed" in result["prompt"] and "..." in result["prompt"]
    assert len(result["prompt"]) <= 120
    assert result["metadata"]["whats_next"] == "review"
    assert len(mgr.list_handoffs()) == 1
    with pytest.raises(ValueError, match="budget"):
        h.prepare_handoff({"n": [1] * 500}, "writer", "reviewer", extra_blocks=extra)
    with pytest.raises(ValueError, match="budget"):
        h.prepare_handoff(
            {}, "writer", "reviewer", extra_blocks=[HandoffBlock("evidence", "big", "1" * 120)]
        )
    assert len(mgr.list_handoffs()) == 1


def test_hand_off_nested_state_does_not_alias_the_caller():
    from crewai_tokenpak import TokenPakHandoff

    h = TokenPakHandoff(budget=30)
    state = {"history": "too old " * 95, "active": {"tests": [1, 2]}}
    sent = h.prepare_handoff_dict(state)
    received = h.receive_handoff(sent)
    assert "history" not in sent
    received["active"]["tests"].append(3)
    sent["active"]["tests"].append(4)
    assert state["active"]["tests"] == [1, 2]
    assert sent["active"]["tests"] == [1, 2, 4]
    assert received["active"]["tests"] == [1, 2, 3]


def test_large_history_reserves_current_task_and_suffix_or_refuses_before_recording():
    hook = TokenPakCrewAIHook(
        total_budget=40,
        per_agent_budget=40,
        task_context={"draft": "Run cart tests"},
        agent_overrides={"writer": AgentContextConfig(prefix="Keep refunds", suffix="Show diff")},
        strict_instructions=True,
    )
    text = hook.build_context(
        task(), [], base_context="debug output " * 400 + "assert cart([]) == 0"
    )
    assert text.startswith("Keep refunds")
    assert text.endswith("assert cart([]) == 0\n\nRun cart tests\n\nShow diff")
    assert len(text) <= 160 and hook.last_report.compressed_tokens <= 40
    hook.task_context["draft"] = "required" * 200
    with pytest.raises(ValueError, match="budget"):
        hook.build_context(task(), [])
    assert len(hook.reports) == 1


def test_preserves_fenced_source_and_omits_dropped_sections():
    hook = TokenPakCrewAIHook(total_budget=20, per_agent_budget=20)
    block = "```py\nassert cart([]) == 0\n```"
    assert block in hook.build_context(task(), [], base_context="log\n" * 100 + block)
    hook.shared_context = "x" * 80
    assert hook.build_context(task(), [], base_context="y" * 70) == "x" * 80
    assert hook.last_report.injected_sections == ("shared",)


def test_native_kickoff_keywords_restore_on_error_and_never_retry():
    calls = []

    class Native:
        def kickoff(self, inputs=None, input_files=None):
            calls.append((inputs, input_files, self._get_context(task(), [])))
            raise TypeError("application error")

    native = Native()
    wrapper = TokenPakCrew(native, TokenPakCrewAIHook(shared_context="keep"))
    with pytest.raises(TypeError, match="application"):
        wrapper.kickoff(file="cart.py", input_files={})
    assert calls == [({"file": "cart.py"}, {}, "keep")]
    assert not hasattr(native, "_get_context")
    wrapper.hook.apply_to_crew(native)
    with pytest.raises(TypeError):
        wrapper.kickoff(inputs={"file": "cart.py"})
    assert calls[-1][0] == {"file": "cart.py"}
    assert native._get_context(task(), []) == "keep"

    def external(*args):
        return "external"

    native._get_context = external
    wrapper.hook.restore_crew(native)
    assert native._get_context is external


@pytest.mark.asyncio
async def test_async_fallback_and_background_crew():
    class Native:
        stream = True

        def kickoff(self, inputs):
            return inputs, self._get_context(task(), [])

    native = Native()
    wrapper = TokenPakCrew(native, TokenPakCrewAIHook(shared_context="keep"))
    assert await wrapper.akickoff() == ({}, "keep")
    assert native._get_context(task(), []) == "keep"
    wrapper.hook.restore_crew(native)
    assert not hasattr(native, "_get_context")


@pytest.mark.parametrize("bad", [True, 1.5, float("nan"), 2**53])
def test_invalid_usage_does_not_corrupt_a_shared_budget(bad):
    ctx = TokenPakContext(total_budget=10)
    with pytest.raises(ValueError):
        ctx.record_usage("editor", bad)
    assert ctx.remaining_budget() == 10

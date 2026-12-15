# SPDX-License-Identifier: Apache-2.0
"""Prove the installed CrewAI scheduler receives a compact second task."""

import asyncio

import pytest
from crewai_tokenpak import TokenPakCrew, TokenPakCrewAIHook


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_offline_crew_round_trip(mode, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    for key, folder in [("APPDATA", "Roaming"), ("LOCALAPPDATA", "Local")]:
        path = tmp_path / "AppData" / folder
        path.mkdir(parents=True)
        monkeypatch.setenv(key, str(path))
    monkeypatch.setenv("CREWAI_DISABLE_TELEMETRY", "true")
    monkeypatch.setenv("CREWAI_DISABLE_TRACKING", "true")
    monkeypatch.setenv("CREWAI_TRACING_ENABLED", "false")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("CREWAI_TESTING", "true")
    pytest.importorskip("crewai", minversion="1.15.0")
    from crewai import Agent, BaseLLM, Crew, Task

    calls = []

    class OfflineLLM(BaseLLM):
        def call(self, messages, *args, **kwargs):
            calls.append(str(messages))
            return "Final Answer: " + (
                ("waiting for fixture\n" * 150 + "assert cart([]) == 0")
                if len(calls) == 1
                else "checked"
            )

        async def acall(self, messages, *args, **kwargs):
            return self.call(messages, **kwargs)

    llm = OfflineLLM(model="offline-sdk-test")
    tester = Agent(
        role="tester",
        goal="Test",
        backstory="Local",
        llm=llm,
        allow_delegation=False,
        verbose=False,
    )
    first = Task(name="run", agent=tester, description="Run {file}", expected_output="local test")
    second = Task(
        name="check",
        agent=tester,
        description="Review results",
        expected_output="report",
        context=[first],
    )
    crew = Crew(agents=[tester], tasks=[first, second], verbose=False, cache=False, memory=False)
    original = crew._get_context
    hook = TokenPakCrewAIHook(
        total_budget=72,
        per_agent_budget=64,
        shared_context="Keep refunds",
        task_context={"check": "Inspect failing cart assertion"},
        strict_instructions=True,
    )
    wrap = TokenPakCrew(crew, hook)
    result = (
        wrap.kickoff(file="cart.py")
        if mode == "sync"
        else asyncio.run(wrap.akickoff(inputs={"file": "cart.py"}))
    )
    assert len(calls) == 2 and "cart.py" in calls[0]
    assert all(
        t in calls[-1]
        for t in ["Keep refunds", "Inspect failing cart assertion", "assert cart([]) == 0"]
    )
    assert calls[-1].count("waiting for fixture") < 14
    assert result.raw == "checked" and hook.last_report.was_compressed
    assert hook.last_report.compressed_tokens <= 64 and crew._get_context == original

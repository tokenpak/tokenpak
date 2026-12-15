# SPDX-License-Identifier: Apache-2.0
"""Preview a task with a test log, a constraint and a next action."""

from types import SimpleNamespace

from crewai_tokenpak import TokenPakCrewAIHook


def main():
    task = SimpleNamespace(name="review", agent=SimpleNamespace(role="editor"))
    hook = TokenPakCrewAIHook(
        total_budget=128,
        per_agent_budget=48,
        shared_context="Keep refunds working.",
        task_context={"review": "Reproduce the empty cart failure."},
        strict_instructions=True,
    )
    log = "waiting for fixture\n" * 150 + "assert cart([]) == 0"
    text = hook.build_context(task, [], base_context=log)
    assert "assert cart([]) == 0" in text and "Keep refunds" in text
    assert text.endswith("Reproduce the empty cart failure.")
    assert hook.last_report.compressed_tokens <= 48
    print(text, hook.compression_report())


if __name__ == "__main__":
    main()

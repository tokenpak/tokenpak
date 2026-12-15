# SPDX-License-Identifier: Apache-2.0
"""Optional native AgentChat integration. The model client never sends requests."""

import asyncio

import pytest
from autogen_tokenpak import AgentContextConfig, TokenPakConversationHook


def test_agentchat_observes_selected_messages_and_keeps_full_history():
    pytest.importorskip("autogen_agentchat")
    from autogen_agentchat.agents import AssistantAgent
    from autogen_core import FunctionCall
    from autogen_core.model_context import UnboundedChatCompletionContext
    from autogen_core.models import (
        AssistantMessage,
        CreateResult,
        FunctionExecutionResult,
        FunctionExecutionResultMessage,
        RequestUsage,
        SystemMessage,
        UserMessage,
    )

    calls = []

    class LocalClient:
        model_info = dict(
            vision=False,
            function_calling=True,
            json_output=True,
            family="unknown",
            structured_output=False,
        )

        async def create(self, messages, **kwargs):
            calls.append(messages)
            return CreateResult(
                finish_reason="stop",
                content="ok",
                cached=False,
                usage=RequestUsage(prompt_tokens=100, completion_tokens=1),
            )

    async def run():
        original = [
            SystemMessage(content="keep lint"),
            UserMessage(source="worker", content="irrelevant " * 600),
            AssistantMessage(
                content=[FunctionCall(id="step1", name="run", arguments="{}")], source="reviewer"
            ),
            FunctionExecutionResultMessage(
                content=[
                    FunctionExecutionResult(call_id="step1", content="test broken", name="run")
                ]
            ),
        ]
        context = UnboundedChatCompletionContext(initial_messages=original[:])
        agent = AssistantAgent(
            name="reviewer",
            model_client=LocalClient(),
            model_context=context,
            system_message="keep API",
        )
        hook = TokenPakConversationHook()
        hook.compress_agent(agent, AgentContextConfig(max_tokens=175, preserve_recent_messages=2))
        try:
            result = await agent.run(task="fix test")
            assert result.messages[-1].content == "ok"
            assert len(calls) == 1
            assert calls[0][0].content == "keep API"
            assert calls[0][1:-1] == [original[0], original[2], original[3]]
            assert calls[0][-1].content == "fix test"
            assert hook.get_report("reviewer").compressed_tokens <= 175
        finally:
            hook.restore_agent(agent)
        assert (await context.get_messages())[:4] == original

    asyncio.run(run())

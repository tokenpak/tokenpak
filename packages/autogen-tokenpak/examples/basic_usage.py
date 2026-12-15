# SPDX-License-Identifier: Apache-2.0
"""Attach a reversible compression hook to a context provider."""

from types import SimpleNamespace

from autogen_tokenpak import AgentContextConfig, TokenPakConversationHook


def main():
    history = [
        {"role": "system", "content": "Keep refunds working."},
        {"role": "assistant", "content": "stale log " * 100},
        {"role": "user", "content": "Fix test_empty_cart."},
    ]
    agent = SimpleNamespace(name="editor", get_context=lambda: {"messages": history})
    hook = TokenPakConversationHook()
    hook.compress_agent(agent, AgentContextConfig(max_tokens=48, preserve_recent_messages=1))
    try:
        messages = agent.get_context()["messages"]
        assert messages == [history[0], history[2]]
        print(hook.get_report("editor"))
    finally:
        hook.restore_agent(agent)
    assert len(agent.get_context()["messages"]) == 3


if __name__ == "__main__":
    main()

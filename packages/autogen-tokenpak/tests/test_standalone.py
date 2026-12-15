# SPDX-License-Identifier: Apache-2.0
"""The standalone API works with or without the separate agents distribution."""

from unittest.mock import Mock

from autogen_tokenpak import TokenPakAssistant

from tokenpak.orchestration.handoff import TokenPak


def test_delegate_and_handoff_implement_the_same_api_in_both_installations():
    agent = Mock()
    agent.generate_reply.return_value = "ran"
    sender = TokenPakAssistant("review", agent=agent, manager=Mock())
    sender.receive_message("Inspect change", sender_name="author")
    assert sender.generate_reply("Run tests") == "ran"
    agent.generate_reply.assert_called_once()
    wire = sender.prepare_handoff("author", whats_next="Merge results")
    reader = TokenPakAssistant("author")
    pack = reader.apply_handoff_wire(wire)
    assert isinstance(pack, TokenPak)
    assert "Merge results" in reader.get_messages()[0]["content"]
    assert "Inspect change" in pack.to_prompt()

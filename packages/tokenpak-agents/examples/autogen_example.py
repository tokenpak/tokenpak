# SPDX-License-Identifier: Apache-2.0
"""Transfer the current test with disposable tracking and no model call."""

from tempfile import TemporaryDirectory

from tokenpak_agents.autogen import TokenPakAssistant

from tokenpak.orchestration.handoff import HandoffManager


def main():
    with TemporaryDirectory() as folder:
        manager = HandoffManager(folder)
        author = TokenPakAssistant("author", budget=48, manager=manager)
        author.receive_message("debug " * 200, sender_name="build")
        author.receive_message("assert cart([]) == 0", sender_name="tester")
        wire = author.prepare_handoff("reviewer", whats_next="Run test_cart.py")
        reviewer = TokenPakAssistant("reviewer", manager=manager)
        prompt = reviewer.apply_handoff_wire(wire).to_prompt()
        assert "cart([])" in prompt and "Run test_cart.py" in prompt
        assert "debug" not in prompt and len(prompt) <= 48 * 4
        print(prompt)


if __name__ == "__main__":
    main()

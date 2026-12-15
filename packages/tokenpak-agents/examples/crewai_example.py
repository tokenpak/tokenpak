# SPDX-License-Identifier: Apache-2.0
"""Move the latest test result between roles with a shared allowance."""

from tempfile import TemporaryDirectory

from tokenpak_agents.crewai import TokenPakContext, TokenPakHandoff

from tokenpak.orchestration.handoff import HandoffManager


def main():
    context = TokenPakContext(total_budget=96, per_agent_budget=64)
    context.record_usage("tester", 48)
    with TemporaryDirectory() as folder:
        handoff = TokenPakHandoff(
            budget=context.allocate_budget("editor"), manager=HandoffManager(folder)
        )
        wire = handoff.prepare_handoff(
            state={"log": "waiting " * 100, "failure": "assert cart([]) == 0"},
            from_agent="tester",
            to_agent="editor",
            what_was_done="Reproduced the failure",
            whats_next="Fix cart.py",
        )
        received = handoff.receive_handoff_wire(wire)
        assert "cart([])" in received["prompt"] and "waiting" not in received["prompt"]
        assert received["metadata"]["whats_next"] == "Fix cart.py"
        print(received["prompt"], received["summary"])


if __name__ == "__main__":
    main()

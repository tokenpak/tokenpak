"""The examples in the guides of the bundled adapters fit the code they import."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SDK = Path(__file__).resolve().parents[2] / "tokenpak" / "sdk"


class _Agent(SimpleNamespace):
    def initiate_chat(self, recipient, message, **kwargs):
        return recipient, message


@pytest.mark.parametrize(
    ("adapter", "marker"),
    [
        ("autogen", "compress_messages(messages"),
        ("autogen", "TokenPakAssistant(agent"),
        ("autogen", "TokenPakGroupChat("),
        ("llamaindex", "TokenPakIndex("),
        ("crewai", "TokenPakContext("),
    ],
)
def test_the_example_runs(monkeypatch, adapter, marker):
    text = (SDK / adapter / "README.md").read_text(encoding="utf-8")
    code = next(c for c in re.findall(r"```python\n(.*?)```", text, re.S) if marker in c)
    code = code.replace("messages=[], ...", "messages=[]")
    agent = _Agent(name="agent", messages=[])
    framework = SimpleNamespace(AssistantAgent=lambda **_: agent)
    monkeypatch.setitem(sys.modules, "autogen", framework)
    index = SimpleNamespace(as_query_engine=lambda **_: None, as_retriever=lambda **_: None)
    names = {
        "agent1": agent,
        "agent2": agent,
        "manager": agent,
        "recipient": agent,
        "your_index": index,
        "GroupChat": lambda agents, messages: SimpleNamespace(agents=agents, messages=messages),
    }
    exec(compile(code, adapter, "exec"), names)

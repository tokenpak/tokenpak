"""Fast, deterministic contracts for the CLI and two provider payload formats."""

from __future__ import annotations

import json

import pytest

from tokenpak.cli.commands.compress_cmd import compress
from tokenpak.proxy.adapters.anthropic_adapter import AnthropicAdapter
from tokenpak.proxy.adapters.openai_chat_adapter import OpenAIChatAdapter

# Release jobs also collect tests under the slim installation shape.
pytest.importorskip("hypothesis", reason="Install tests/ci/requirements-properties.txt")
from hypothesis import given, settings
from hypothesis import strategies as st

TEXT = st.one_of(
    st.text(max_size=100),
    st.sampled_from(
        ["\ufeff", "\u2028", "é", "e\u0301", "東京", "👩‍💻", "\x00", "\\", '"', "\r\n"]
    ),
)
PROPERTIES = settings(max_examples=500, derandomize=True, database=None, deadline=None)
VALUES = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(-(2**64), 2**64), TEXT),
    lambda children: st.one_of(
        st.lists(children, max_size=4), st.dictionaries(TEXT, children, max_size=4)
    ),
    max_leaves=10,
)


@PROPERTIES
@given(TEXT, VALUES)
def test_default_compression_preserves_unicode_and_values(text, value):
    document = {"text": text, "data": value}
    source = "\ufeff" + json.dumps(document, ensure_ascii=False, indent=2)
    report = compress(source)
    assert report.lossless and report.lost_lines == report.dedup_turns_removed == 0
    assert report.compressed == json.dumps(document, ensure_ascii=False, separators=(",", ":"))
    assert compress(report.compressed).compressed == report.compressed
    assert report.compressed_tokens <= report.original_tokens


@PROPERTIES
@given(TEXT, st.integers(0, 10_000))
def test_incomplete_document_stays_intact(text, cut):
    data = json.dumps({"messages": [{"role": "user", "content": text}]}, ensure_ascii=False)
    partial = data[: cut % len(data)]
    assert compress(partial).compressed == partial
    raw = data.encode()
    truncated = raw[: cut % len(raw)]
    assert AnthropicAdapter().inject_system_context(truncated, "context") == truncated
    for adapter in (AnthropicAdapter(), OpenAIChatAdapter()):
        with pytest.raises(ValueError):
            adapter.normalize(truncated)


@PROPERTIES
@given(TEXT, TEXT, st.booleans())
def test_chat_tool_calls_keep_arguments_and_order(prompt, argument, stream):
    args = json.dumps({"query": argument}, ensure_ascii=False)
    function = {"name": "lookup", "arguments": args}
    call = {"id": "tool1", "type": "function", "function": function}
    request = {
        "model": "example",
        "messages": [
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "tool1", "content": argument},
        ],
        "tools": [{"type": "function", "function": {"name": "lookup"}}],
        "stream": stream,
    }
    adapter = OpenAIChatAdapter()
    canonical = adapter.normalize(json.dumps(request).encode())
    assert json.loads(adapter.denormalize(canonical)) == request


@PROPERTIES
@given(TEXT, VALUES, st.booleans())
def test_message_content_blocks_preserve_their_tool_input(prompt, argument, stream):
    block = {"type": "tool_use", "id": "tool1", "name": "lookup", "input": {"item": argument}}
    request = {
        "model": "example",
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": prompt}]},
            {"role": "assistant", "content": [block]},
        ],
        "tools": [{"name": "lookup", "input_schema": {"type": "object"}}],
        "max_tokens": 128,
        "stream": stream,
    }
    adapter = AnthropicAdapter()
    canonical = adapter.normalize(json.dumps(request).encode())
    assert json.loads(adapter.denormalize(canonical)) == request

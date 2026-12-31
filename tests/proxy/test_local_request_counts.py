# SPDX-License-Identifier: Apache-2.0
"""A local count and either forecast should describe the same text."""

import io
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace

import pytest

from tokenpak.proxy import config, token_cache
from tokenpak.proxy import forecast_endpoint as forecast
from tokenpak.proxy.reroute import RerouteConfig, decompose_request_tokens, evaluate_reroute
from tokenpak.proxy.server import ForwardProxyHandler


def invoke(method, data, status=200):
    payload = json.dumps(data).encode()
    headers = {}
    statuses = []
    req = SimpleNamespace(
        headers={"Content-Length": str(len(payload))},
        rfile=io.BytesIO(payload),
        wfile=io.BytesIO(),
        send_response=statuses.append,
        send_header=headers.__setitem__,
        end_headers=lambda: None,
        _reroute_subagent=lambda: "",
    )
    method(req)
    body = req.wfile.getvalue()
    assert int(headers["Content-Length"]) == len(body)
    assert statuses == [status]
    return json.loads(body), headers


def test_handler_tool_calls_results_and_cache_marks(tmp_path, monkeypatch):
    db = tmp_path / "unused #資料.db"
    monkeypatch.setattr(config, "MONITOR_DB", db)
    monkeypatch.setattr(token_cache, "count_tokens", len)
    monkeypatch.setattr(token_cache, "counter_name", lambda: "test-estimate")
    marker = {"type": "ephemeral"}
    system = [{"type": "text", "text": "S", "cache_control": marker}]
    body = {
        "system": system,
        "messages": [
            {"role": "user", "content": "Hi"},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "name": "get", "input": {"k": "東京"}}],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "A",
                        "cache_control": marker,
                        "content": [
                            {"type": "text", "text": "é"},
                            {"type": "image", "source": {"type": "base64", "data": "x" * 4000}},
                            {"type": "document", "source": {"type": "text", "data": "note"}},
                        ],
                    }
                ],
            },
        ],
        "tools": [{"name": "get", "description": "find", "input_schema": {"type": "object"}}],
        "model": "claude-sonnet-4-6",
    }
    expected = len("SHi" + 'get{"k":"東京"}' + "énote" + 'getfind{"type":"object"}')
    count, first = invoke(ForwardProxyHandler._handle_count_tokens, body)
    report, second = invoke(ForwardProxyHandler._handle_cost_forecast, body)
    calibrated = forecast.build_calibrated_request_forecast(body, db)
    reroute, third = invoke(ForwardProxyHandler._handle_session_reroute, body)
    assert third["X-TokenPak-Token-Counter"] == "test-estimate"
    assert reroute["tokens"]["total_input"] == expected
    assert decompose_request_tokens(body) == (
        len('Sgetfind{"type":"object"}'),
        len('Higet{"k":"東京"}'),
        len("énote"),
        True,
    )
    assert count == {"input_tokens": expected}
    assert (
        first["X-TokenPak-Token-Counter"] == second["X-TokenPak-Token-Counter"] == "test-estimate"
    )
    for result in [report, calibrated]:
        assert result["input_tokens"] == result["breakdown"]["input_tokens"] == expected
        # The last message has the last marker, so the provider writes all of the input.
        assert result["breakdown"]["cache_creates_estimate"] == expected
    assert not db.exists()


def test_null_optional_fields_and_non_text_blocks(monkeypatch):
    monkeypatch.setattr(token_cache, "count_tokens", len)
    req = {
        "messages": [
            {
                "content": [
                    None,
                    {"type": "image", "data": "a" * 500},
                    {"type": "text", "text": "ok"},
                ]
            }
        ],
        "tools": None,
        "system": None,
    }
    assert forecast.count_request_tokens(req) == 2
    req["tools"] = [None, {"name": None, "description": 42, "input_schema": None}]
    assert forecast.count_request_tokens(req) == 2


def test_missing_history_has_no_filesystem_side_effects(tmp_path):
    db = tmp_path / "file.db"
    assert forecast.resolve_default_session_id(db)[0] == ""
    assert forecast.estimate_cache_hit_likelihood("a", db) == 0
    assert not list(tmp_path.iterdir())


def test_history_reads_are_query_only_even_for_unusual_filenames(tmp_path):
    db = tmp_path / "usage #99% 記事.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TABLE requests(id INTEGER PRIMARY KEY, timestamp TEXT, "
            "session_id TEXT, status_code INTEGER)"
        )
        conn.execute("INSERT INTO requests VALUES(1, '2026-01-01', 'a', 200)")
        conn.commit()
    assert forecast.resolve_default_session_id(db)[0] == "a"
    conn, _ = forecast._open_history_ro(db)
    with closing(conn):
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO requests DEFAULT VALUES")


def test_responses_items_count_tools_and_ignore_opaque_content(tmp_path, monkeypatch):
    db = tmp_path / "missing.db"
    monkeypatch.setattr(config, "MONITOR_DB", db)
    monkeypatch.setattr(token_cache, "count_tokens", len)
    params = {"type": "object", "title": "資料"}
    body = {
        "model": "gpt-4o",
        "instructions": "Look up weather.",
        "input": [
            {"role": "developer", "content": "Use Celsius."},
            {"role": "user", "content": [{"type": "input_text", "text": "Hello."}]},
            {"type": "reasoning", "encrypted_content": "A" * 5000},
            {"type": "function_call", "name": "get", "arguments": '{"city": "東京"}'},
            {
                "type": "function_call_output",
                "output": [
                    {"type": "input_text", "text": "18°C"},
                    {"type": "input_image", "image_url": "data:image/png;base64," + "Z" * 8000},
                ],
            },
            {"role": "assistant", "content": [{"type": "output_text", "text": "Mild."}]},
            {"role": "user", "content": [{"type": "input_text", "text": "And Paris?"}]},
        ],
        "tools": [
            {"type": "function", "name": "get", "description": "Lookup", "parameters": params}
        ],
        "max_output_tokens": 17,
    }
    original = deepcopy(body)
    expected = (
        len('Look up weather.Use Celsius.getLookup{"type":"object","title":"資料"}'),
        len('Hello.get{"city": "東京"}18°CMild.'),
        len("And Paris?"),
    )
    assert decompose_request_tokens(body) == (*expected, False)
    total = sum(expected)
    decision = evaluate_reroute(body, config=RerouteConfig(), include_handoff=False)
    assert decision.total_input_tokens == total
    assert decision.output_tokens_p50 == 17
    assert decision.topic_drift.reason != "insufficient_history"
    count, _ = invoke(ForwardProxyHandler._handle_count_tokens, body)
    report, _ = invoke(ForwardProxyHandler._handle_cost_forecast, body)
    reroute, _ = invoke(ForwardProxyHandler._handle_session_reroute, body)
    assert (
        report["input_tokens"] == count["input_tokens"] == reroute["tokens"]["total_input"] == total
    )
    assert report["breakdown"]["output_estimate"] == reroute["tokens"]["output_p50"] == 17
    details = forecast.build_calibrated_request_forecast(body, db)
    assert details["input_tokens"] == total
    assert details["output_tokens_p90"] == 17
    assert body == original
    assert not db.exists()


def test_chat_tools_are_counted_once_and_system_is_fixed(tmp_path, monkeypatch):
    monkeypatch.setattr(token_cache, "count_tokens", len)
    req = {
        "messages": [
            {"role": "system", "content": "Rules"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"type": "function", "function": {"name": "get", "arguments": '{"x":1}'}},
                    {"type": "function", "function": {"name": "save", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "content": "ok"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get",
                    "description": "look",
                    "parameters": {"type": "object"},
                },
            }
        ],
        "max_completion_tokens": 31,
    }
    counts = (len('Rulesgetlook{"type":"object"}'), len('get{"x":1}save{}'), 2)
    assert decompose_request_tokens(req) == (*counts, False)
    report = forecast.build_forecast_response(req, tmp_path / "missing.db")
    assert report["input_tokens"] == sum(counts)
    assert report["breakdown"]["output_estimate"] == 31


@pytest.mark.parametrize(
    "data,expected",
    [
        ({"input": "Hi"}, (0, 0, 2)),
        (
            {
                "input": [
                    {"type": "custom_tool_call", "name": "sh", "input": "pwd"},
                    {"type": "custom_tool_call_output", "output": "/tmp"},
                ]
            },
            (0, 5, 4),
        ),
        ({"messages": [{"role": "user", "content": "abc"}], "input": "ignored"}, (0, 0, 3)),
        (
            {
                "messages": [
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "step", "signature": "T" * 2000},
                            {"type": "redacted_thinking", "data": "T" * 3000},
                            {
                                "type": "document",
                                "source": {
                                    "type": "content",
                                    "content": [
                                        {"type": "text", "text": "note"},
                                        {"type": "image", "data": "T" * 3000},
                                    ],
                                },
                            },
                        ],
                    }
                ]
            },
            (0, 0, 8),
        ),
    ],
)
def test_supported_request_shapes(data, expected, monkeypatch):
    monkeypatch.setattr(token_cache, "count_tokens", len)
    assert decompose_request_tokens(data) == (*expected, False)
    count, _ = invoke(ForwardProxyHandler._handle_count_tokens, data)
    assert count["input_tokens"] == sum(expected)


@pytest.mark.parametrize("data", [None, {}, {"input": 2}, {"messages": "bad", "input": "ignored"}])
@pytest.mark.parametrize(
    "method",
    [
        ForwardProxyHandler._handle_count_tokens,
        ForwardProxyHandler._handle_cost_forecast,
        ForwardProxyHandler._handle_session_reroute,
    ],
)
def test_request_shape_errors_remain_local(method, data):
    result, _ = invoke(method, data, status=400)
    assert result["error"]["type"] == "invalid_request_error"
    assert "messages" in result["error"]["message"]
    assert "input" in result["error"]["message"]


_MARK = {"type": "ephemeral"}
# Blocks that carry no counted text, and blocks that do. origin/main found a
# marker on each of them when it sat in a system list, a tool or message content.
_MARKER_BLOCKS = {
    "text": {"type": "text", "text": "hello"},
    "empty text": {"type": "text", "text": ""},
    "image": {"type": "image", "source": {"type": "base64", "data": "AAAA"}},
    "image url": {"type": "image", "source": {"type": "url", "url": "https://example.invalid/a"}},
    "pdf": {"type": "document", "source": {"type": "base64", "data": "AAAA"}},
    "text document": {"type": "document", "source": {"type": "text", "data": "doc"}},
    "empty tool result": {"type": "tool_result", "tool_use_id": "t"},
    "empty string result": {"type": "tool_result", "tool_use_id": "t", "content": ""},
    "empty list result": {"type": "tool_result", "tool_use_id": "t", "content": []},
    "image result": {
        "type": "tool_result",
        "tool_use_id": "t",
        "content": [{"type": "image", "source": {"type": "base64", "data": "AAAA"}}],
    },
    "tool result": {"type": "tool_result", "tool_use_id": "t", "content": "out"},
    "tool use": {"type": "tool_use", "id": "t", "name": "get", "input": {"k": 1}},
    "empty tool use": {"type": "tool_use", "id": "t", "name": "", "input": {}},
    "empty thinking": {"type": "thinking", "thinking": "", "signature": "s"},
    "redacted thinking": {"type": "redacted_thinking", "data": "opaque"},
    "container upload": {"type": "container_upload", "file_id": "f"},
    "unknown": {"type": "something_new"},
    "no type": {},
    "mcp tool use": {"type": "mcp_tool_use", "id": "m", "name": "echo", "input": {"q": "x"}},
    "mcp tool result": {
        "type": "mcp_tool_result",
        "tool_use_id": "m",
        "content": [{"type": "text", "text": "res"}],
    },
    "empty mcp tool result": {"type": "mcp_tool_result", "tool_use_id": "m", "content": []},
    "web search result": {"type": "web_search_tool_result", "tool_use_id": "w", "content": []},
}


def _main_has_cache_markers(body):
    """origin/main's marker check in decompose_request_tokens, kept as the reference."""
    found = False
    system = body.get("system", "")
    if isinstance(system, list):
        for block in system:
            if isinstance(block, dict) and block.get("cache_control"):
                found = True
    for tool in body.get("tools") or []:
        if isinstance(tool, dict) and tool.get("cache_control"):
            found = True
    for msg in body.get("messages") or []:
        content = msg.get("content", "") if isinstance(msg, dict) else ""
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("cache_control"):
                    found = True
    return found


def _unmarked(value):
    if isinstance(value, dict):
        return {k: _unmarked(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_unmarked(v) for v in value]
    return value


def _marker_bodies(block):
    marked = {**block, "cache_control": _MARK}
    return {
        "system": {"system": [marked], "messages": [{"role": "user", "content": "q"}]},
        "history": {
            "messages": [
                {"role": "user", "content": [marked]},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "next"},
            ]
        },
        "current": {
            "messages": [{"role": "user", "content": [{"type": "text", "text": "a"}, marked]}]
        },
        "unmarked": {"messages": [{"role": "user", "content": [block]}]},
        "falsy marker": {
            "messages": [{"role": "user", "content": [{**block, "cache_control": {}}]}]
        },
    }


@pytest.mark.parametrize("place", ["system", "history", "current", "unmarked", "falsy marker"])
@pytest.mark.parametrize("name", list(_MARKER_BLOCKS))
def test_cache_markers_are_found_as_on_main_whether_or_not_a_block_has_text(
    name, place, tmp_path, monkeypatch
):
    monkeypatch.setattr(token_cache, "count_tokens", len)
    body = _marker_bodies(_MARKER_BLOCKS[name])[place]
    *_, marked = decompose_request_tokens(body)
    assert marked is _main_has_cache_markers(body)
    assert marked is (place in ("system", "history", "current"))
    # A marker adds no text: the count and the forecast match the unmarked request.
    plain = _unmarked(body)
    assert not _main_has_cache_markers(plain)
    assert forecast.count_request_tokens(body) == forecast.count_request_tokens(plain)
    report = forecast.build_forecast_response(body, tmp_path / "missing.db")
    assert report["input_tokens"] == forecast.count_request_tokens(plain)


@pytest.mark.parametrize(
    "tool,expected",
    [
        ({"name": "t", "cache_control": _MARK}, True),
        ({"cache_control": _MARK}, True),
        ({"name": None, "description": None, "input_schema": None, "cache_control": _MARK}, True),
        ({"type": "function", "function": {"name": "t"}, "cache_control": _MARK}, True),
        ({"type": "function", "function": "t", "cache_control": _MARK}, True),
        ({"function": None, "cache_control": _MARK}, True),
        ({"type": "function", "function": "t"}, False),
        ({"name": "t"}, False),
        ({"name": "t", "cache_control": None}, False),
    ],
)
def test_tool_markers_are_found_as_on_main(tool, expected, monkeypatch):
    monkeypatch.setattr(token_cache, "count_tokens", len)
    body = {"tools": [tool], "messages": []}
    assert _main_has_cache_markers(body) is expected
    assert decompose_request_tokens(body)[3] is expected


def _main_message_count(body, count=len):
    """origin/main's count of message content in count_request_tokens."""
    total = 0
    for msg in body["messages"]:
        content = msg.get("content", "")
        if isinstance(content, str):
            total += count(content)
        else:
            for block in content:
                total += count(str(block.get("text") or block.get("content") or ""))
    return total


def _mcp_conversation(result, kinds=("mcp_tool_use", "mcp_tool_result")):
    call = {"type": kinds[0], "id": "m1", "name": "fetch", "input": {"url": "u"}}
    if kinds[0] == "mcp_tool_use":
        call["server_name"] = "docs"
    return {
        "messages": [
            {"role": "user", "content": "Read it."},
            {
                "role": "assistant",
                "content": [
                    call,
                    {"type": kinds[1], "tool_use_id": "m1", "content": result},
                    {"type": "text", "text": "Done."},
                ],
            },
            {"role": "user", "content": "next"},
        ]
    }


@pytest.mark.parametrize(
    "result",
    [
        # Words, not one 64,000-character run: the reroute handoff scans message
        # text for file paths, and that scan is slow on one very long word.
        ("Z" * 99 + " ") * 640,
        [{"type": "text", "text": "Z" * 64_000}],
        [{"type": "text", "text": "Z" * 32_000}, {"type": "image", "source": {"data": "A" * 9}}]
        + [{"type": "text", "text": "Z" * 32_000}],
    ],
    ids=["string", "text blocks", "text and image"],
)
def test_mcp_tool_blocks_count_like_tool_use_and_tool_result(result, tmp_path, monkeypatch):
    monkeypatch.setattr(token_cache, "count_tokens", len)
    mcp = _mcp_conversation(result)
    plain = _mcp_conversation(result, ("tool_use", "tool_result"))
    history = len("Read it.") + len('fetch{"url":"u"}') + 64_000 + len("Done.")
    assert (
        decompose_request_tokens(mcp) == decompose_request_tokens(plain) == (0, history, 4, False)
    )
    total = history + len("next")
    assert forecast.count_request_tokens(mcp) == forecast.count_request_tokens(plain) == total
    count, _ = invoke(ForwardProxyHandler._handle_count_tokens, mcp)
    report, _ = invoke(ForwardProxyHandler._handle_cost_forecast, mcp)
    reroute, _ = invoke(ForwardProxyHandler._handle_session_reroute, mcp)
    assert count["input_tokens"] == report["input_tokens"] == total
    assert reroute["tokens"]["total_input"] == total
    # origin/main read a block's text or content, so it counted the result but
    # not the tool input. A string result counts the same; text blocks no
    # longer count their JSON framing.
    arguments = len('fetch{"url":"u"}')
    if isinstance(result, str):
        assert total == _main_message_count(mcp) + arguments
    else:
        assert 64_000 + arguments < total < _main_message_count(mcp) + arguments


BIG = "invoice 4471 reconciled; " * 2560  # 64,000 characters


def _result(kind, content):
    return {"type": kind, "tool_use_id": "t", "content": content}


def _executed(kind, result):
    return _result(kind, {"stderr": "", "return_code": 0, "content": [], **result})


# Each content block type with a large payload, and how this branch's count
# compares with origin/main's: "same"; "more", where it also reads tool input,
# thinking or a text document that main left out; or "text", nested text
# without the JSON framing main counted with it (a search result also counts
# its source and title).
BLOCK_TYPES = {
    "text": ({"type": "text", "text": BIG}, "same"),
    "image": ({"type": "image", "source": {"type": "base64", "data": BIG}}, "same"),
    "pdf": ({"type": "document", "source": {"type": "base64", "data": BIG}}, "same"),
    "text document": ({"type": "document", "source": {"type": "text", "data": BIG}}, "more"),
    "search result": (
        {
            "type": "search_result",
            "source": "https://example.org/ledger",
            "title": "Ledger export",
            "content": [{"type": "text", "text": BIG}],
        },
        "text",
    ),
    "tool use": ({"type": "tool_use", "id": "t", "name": "get", "input": {"q": BIG}}, "more"),
    "server tool use": (
        {"type": "server_tool_use", "id": "s", "name": "web_search", "input": {"query": BIG}},
        "more",
    ),
    "mcp tool use": (
        {
            "type": "mcp_tool_use",
            "id": "m",
            "name": "fetch",
            "server_name": "d",
            "input": {"q": BIG},
        },
        "more",
    ),
    "tool result": (_result("tool_result", BIG), "same"),
    "tool result blocks": (_result("tool_result", [{"type": "text", "text": BIG}]), "text"),
    "mcp tool result": (_result("mcp_tool_result", BIG), "same"),
    "mcp tool result blocks": (_result("mcp_tool_result", [{"type": "text", "text": BIG}]), "text"),
    "web search result": (
        _result(
            "web_search_tool_result",
            [{"type": "web_search_result", "url": "u", "title": "t", "encrypted_content": BIG}],
        ),
        "same",
    ),
    "web fetch result": (
        _result(
            "web_fetch_tool_result",
            {
                "type": "web_fetch_result",
                "url": "u",
                "content": {"type": "document", "source": {"type": "text", "data": BIG}},
            },
        ),
        "same",
    ),
    "code execution result": (
        _executed("code_execution_tool_result", {"type": "code_execution_result", "stdout": BIG}),
        "same",
    ),
    "bash code execution result": (
        _executed(
            "bash_code_execution_tool_result", {"type": "bash_code_execution_result", "stdout": BIG}
        ),
        "same",
    ),
    "text editor code execution result": (
        _result(
            "text_editor_code_execution_tool_result",
            {"type": "text_editor_code_execution_view_result", "file_type": "text", "content": BIG},
        ),
        "same",
    ),
    "tool search result": (
        _result(
            "tool_search_tool_result",
            {
                "type": "tool_search_tool_search_result",
                "tool_references": [
                    {"type": "tool_reference", "tool_name": f"tool_{i}"} for i in range(1600)
                ],
            },
        ),
        "same",
    ),
    "container upload": ({"type": "container_upload", "file_id": "f"}, "same"),
    "thinking": ({"type": "thinking", "thinking": BIG, "signature": "s"}, "more"),
    "redacted thinking": ({"type": "redacted_thinking", "data": BIG}, "same"),
    "Chat image": (
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + BIG}},
        "same",
    ),
    "Chat audio": ({"type": "input_audio", "input_audio": {"data": BIG, "format": "wav"}}, "same"),
    "unknown with content": ({"type": "future_block", "content": BIG}, "same"),
    "unknown with text": ({"type": "future_block", "text": BIG}, "same"),
    "unknown with blocks": (
        {"type": "future_block", "content": [{"type": "text", "text": BIG}]},
        "same",
    ),
}


def block_conversation(block):
    return {
        "model": "claude-sonnet-4-6",
        "max_tokens": 1024,
        "messages": [
            {"role": "user", "content": "Read it."},
            {"role": "assistant", "content": [block, {"type": "text", "text": "Done."}]},
            {"role": "user", "content": "next"},
        ],
    }


@pytest.mark.parametrize("name", list(BLOCK_TYPES))
def test_every_block_type_counts_as_on_main_or_more(name, monkeypatch):
    monkeypatch.setattr(token_cache, "count_tokens", len)
    block, relation = BLOCK_TYPES[name]
    body = block_conversation(block)
    main = _main_message_count(body)
    total = forecast.count_request_tokens(body)
    assert decompose_request_tokens(body) == (0, total - len("next"), len("next"), False)
    count, _ = invoke(ForwardProxyHandler._handle_count_tokens, body)
    report, _ = invoke(ForwardProxyHandler._handle_cost_forecast, body)
    assert count["input_tokens"] == report["input_tokens"] == total
    if relation == "same":
        assert total == main
    elif relation == "more":
        assert total >= main + len(BIG)
    else:
        # Only the JSON framing of the nested blocks is left out.
        billed = len(BIG) + len(block.get("source", "")) + len(block.get("title", ""))
        assert total == main - len(str(block["content"])) + billed


def search_result_session(source, title, kind="tool_result"):
    """100 search results with 324 characters of text each in one tool result."""
    results = [
        {
            "type": "search_result",
            "source": source.format(i=i),
            "title": title.format(i=i),
            "content": [{"type": "text", "text": "The invoice has been paid. " * 12}],
        }
        for i in range(100)
    ]
    call = {
        "type": "tool_use",
        "id": "mcptoolu_1",
        "name": "ledger_export",
        "input": {"month": "2026-11"},
    }
    return {
        "model": "claude-sonnet-4-6",
        "max_tokens": 1024,
        "messages": [
            {"role": "user", "content": "Reconcile the open invoices."},
            {"role": "assistant", "content": [call]},
            {
                "role": "user",
                "content": [
                    {
                        "type": kind,
                        "tool_use_id": "mcptoolu_1",
                        "is_error": False,
                        "content": results,
                    }
                ],
            },
            {"role": "assistant", "content": [{"type": "text", "text": "The export is loaded."}]},
            {"role": "user", "content": "List the invoices that still need review."},
        ],
    }


def _quarter(text):
    return len(text) // 4


def test_nested_search_results_leave_out_only_the_framing_main_counted(monkeypatch):
    """The Codex re-check case on 56a2f32c, which counted only the result text.

    origin/main counted the Python repr of the result list. This branch counts
    the text, source and title the provider bills, and the tool input. History
    tokens at chars/4: origin/main 12,982, this branch 10,519 (56a2f32c 8,119).
    """
    body = search_result_session(
        "https://example.org/ledger/invoice/reconciliation/item-{i}",
        "Invoice reconciliation report: account {i}",
    )
    results = body["messages"][2]["content"][0]["content"]
    current = body["messages"][-1]["content"]
    tool_input = len('ledger_export{"month":"2026-11"}')
    # The repr with every billed string emptied: keys, quotes, braces and commas.
    empty = {"source": "", "title": "", "content": [{"type": "text", "text": ""}]}
    framing = len(str([{**result, **empty} for result in results]))
    billed = sum(len(r["source"]) + len(r["title"]) + len(r["content"][0]["text"]) for r in results)
    assert len(str(results)) == framing + billed

    monkeypatch.setattr(token_cache, "count_tokens", len)
    main = _main_message_count(body) - len(current)
    history = decompose_request_tokens(body)[1]
    assert history == main - framing + tool_input
    assert (main, history, framing) == (51_929, 42_261, 9_700)
    assert forecast.count_request_tokens(body) == history + len(current)

    monkeypatch.setattr(token_cache, "count_tokens", _quarter)
    main = _main_message_count(body, _quarter) - _quarter(current)
    assert (main, decompose_request_tokens(body)[1]) == (12_982, 10_519)


def _search_result_places(result):
    in_user = [result]
    tool_result = [{"type": "tool_result", "tool_use_id": "t", "content": [result]}]
    mcp_result = [{"type": "mcp_tool_result", "tool_use_id": "m", "content": [result]}]
    return {
        "user content": [in_user, "ok"],
        "tool result": [tool_result, "ok"],
        "mcp tool result": ["q", mcp_result],
        "tool result list": [[{**tool_result[0], "content": [[result]]}], "ok"],
    }


@pytest.mark.parametrize(
    "place", ["user content", "tool result", "mcp tool result", "tool result list"]
)
def test_search_results_count_source_and_title_wherever_they_sit(place, monkeypatch):
    monkeypatch.setattr(token_cache, "count_tokens", len)
    source, title = "https://example.org/ledger/a", "Ledger export A"
    result = {
        "type": "search_result",
        "source": source,
        "title": title,
        "content": [{"type": "text", "text": "paid"}],
        "citations": {"enabled": True},
    }

    def body(block):
        first, second = _search_result_places(block)[place]
        return {
            "messages": [
                {"role": "user", "content": first},
                {"role": "assistant", "content": second},
                {"role": "user", "content": "next"},
            ]
        }

    full = body(result)
    blank = body({**result, "source": "", "title": ""})
    added = len(source) + len(title)
    assert decompose_request_tokens(full)[1] == decompose_request_tokens(blank)[1] + added
    assert forecast.count_request_tokens(full) == forecast.count_request_tokens(blank) + added


def test_cited_text_is_not_counted_as_on_main(monkeypatch):
    """The provider does not bill cited_text that is passed back in later turns."""
    monkeypatch.setattr(token_cache, "count_tokens", len)
    citation = {
        "type": "search_result_location",
        "source": "https://example.org/ledger/a",
        "title": "Ledger export A",
        "cited_text": "The invoice has been paid.",
        "search_result_index": 0,
        "start_block_index": 0,
        "end_block_index": 1,
    }
    body = {
        "messages": [
            {"role": "user", "content": "q"},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "Paid.", "citations": [citation]}],
            },
            {"role": "user", "content": "next"},
        ]
    }
    assert decompose_request_tokens(body)[1] == len("qPaid.") == _main_message_count(body) - 4

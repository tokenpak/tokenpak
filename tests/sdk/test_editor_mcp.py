"""Exercise Claude Code's SDK entry point with synthetic project files."""

import io
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tokenpak.sdk.integrations.claude_code import mcp_server as server


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
    folder = tmp_path / ".tokenpak"
    (folder / "blocks").mkdir(parents=True)
    blocks = {}
    for i in range(12):
        blocks[str(i)] = {"source_path": f"src/item-{i}.py", "raw_tokens": 150}
        text = (
            "Unrelated file."
            if i
            else (
                "def retry_export():\n    pass\nDecided: support offline exports. "
                "Deadline: 2026-12-18. GET /api/v1/export\n" + "retry_export " * 5
            )
        )
        (folder / "blocks" / f"{i}.txt").write_text(text, encoding="utf-8")
    (folder / "index.json").write_text(json.dumps({"blocks": blocks}), encoding="utf-8")
    return folder


def _call(name, **args):
    request = {"id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}}
    result = json.loads(server._dispatch(request))
    assert "result" in result, result
    return json.loads(result["result"]["content"][0]["text"])


def test_stdio_preserves_protocol_and_returns_real_project_context(corpus):
    requests = [
        {"id": 1, "method": "initialize"},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "ping"},
        {"id": 3, "method": "tools/list"},
        {
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "build_context_pack",
                "arguments": {"query": "retry_export"},
            },
        },
    ]
    result = subprocess.run(
        [sys.executable, "-m", server.__name__],
        input="".join(json.dumps({"jsonrpc": "2.0", **r}) + "\n" for r in requests),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        env={**os.environ, "PYTHONUTF8": "1"},
    )
    assert result.returncode == 0, result.stderr
    replies = [json.loads(line) for line in result.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4]
    assert replies[1]["result"] == {}
    assert len(replies[2]["result"]["tools"]) == 5
    packet = json.loads(replies[3]["result"]["content"][0]["text"])
    assert packet["status"] == "ok"
    assert packet["corpus_hits"][0]["source_path"] == "src/item-0.py"
    assert packet["related_issues"][0]["source_path"] == "src/item-0.py"
    assert packet["summary"]["key_facts"]


@pytest.mark.parametrize("tool", ["prepare_review_packet", "build_context_pack"])
def test_one_search_per_composite_call_without_posix_modules(corpus, monkeypatch, tool):
    from tokenpak.vault.retrieval.vault_index import VaultIndex

    calls = []
    original = VaultIndex.search

    def tracked(self, query, **options):
        calls.append(query)
        return original(self, query, **options)

    monkeypatch.setattr(VaultIndex, "search", tracked)
    monkeypatch.setitem(sys.modules, "fcntl", None)
    packet = _call(tool, query="retry_export", diff="+retry_export\n-old", branch="feature")
    assert len(calls) == 1
    assert packet["corpus_hits"] and packet["related_issues"]
    if tool == "prepare_review_packet":
        assert packet["diff_summary"] == "+1/-1 lines"
        assert packet["compacted_context"]


def test_shared_lock_yields_once_and_never_retries_body_io_errors(corpus, monkeypatch):
    operations = []
    fake = SimpleNamespace(LOCK_SH=1, LOCK_UN=2, flock=lambda f, op: operations.append(op))
    monkeypatch.setitem(sys.modules, "fcntl", fake)
    with pytest.raises(OSError, match="read failed"):
        with server._shared_index_lock(str(corpus)):
            raise OSError("read failed")
    assert operations == [1, 2]


def test_missing_project_and_missing_index_are_distinct(monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.delenv("TOKENPAK_VAULT_ROOT", raising=False)
    assert _call("search_corpus", query="retry")["status"] == "no-corpus"
    file = tmp_path / "settings.json"
    file.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(file))
    assert server._resolve_vault_root() is None
    monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
    for tool in (
        "search_corpus",
        "summarize_related_issues",
        "build_context_pack",
        "prepare_review_packet",
    ):
        assert _call(tool, query="retry")["status"] == "no-index"


def test_atomic_tools_and_context_without_related(corpus):
    assert _call("search_corpus", query="retry_export", top_k=1)["results"][0]["block_id"] == "0"
    assert _call("summarize_related_issues", query="retry_export")["related"]
    result = _call(
        "extract_structured_fields",
        text="Deadline: 2026-12-18. GET /api/v1/test",
        types=["deadline"],
    )
    assert set(result["entities"]) == {"deadlines"}
    assert (
        _call("build_context_pack", query="retry_export", include_related=False)["related_issues"]
        == []
    )


def test_invalid_requests_do_not_terminate_the_connection(monkeypatch):
    source = io.StringIO(
        'not-json\nnull\n{"id":1,"method":"tools/call","params":[]}\n'
        '{"id":2,"method":"tools/list"}\n'
    )
    target = io.StringIO()
    monkeypatch.setattr(sys, "stdin", source)
    monkeypatch.setattr(sys, "stdout", target)
    server.main([])
    replies = [json.loads(line) for line in target.getvalue().splitlines()]
    assert [r["error"]["code"] for r in replies[:3]] == [-32700, -32600, -32602]
    assert len(replies[-1]["result"]["tools"]) == 5


@pytest.mark.parametrize(
    "bad", [False, None, "2", [], {}, -1, 1.5, float("inf"), float("nan"), 10**400]
)
def test_bad_top_k_rejected_before_search(corpus, bad):
    for name in ("search_corpus", "summarize_related_issues", "build_context_pack"):
        request = {
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": name,
                "input": {"query": "retry", "top_k": bad},
            },
        }
        error = json.loads(server._dispatch(request))["error"]
        assert error["code"] == -32602 and "top_k" in error["message"]


@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("search_corpus", "query"),
        ("build_context_pack", "query"),
        ("summarize_related_issues", "query"),
        ("extract_structured_fields", "text"),
        ("prepare_review_packet", "diff"),
        ("prepare_review_packet", "file"),
        ("prepare_review_packet", "branch"),
    ],
)
def test_bad_unicode_in_tool_input_identifies_field(corpus, name, field):
    request = {
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": name,
            "arguments": {field: "\ud800"},
        },
    }
    error = json.loads(server._dispatch(request))["error"]
    assert error["code"] == -32602 and field in error["message"]

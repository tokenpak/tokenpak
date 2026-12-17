# SPDX-License-Identifier: Apache-2.0
"""Exercise the CLI and all five vault tools through the same pipes an MCP client uses."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

MODULE = "tokenpak.sdk.integrations.claude_code.mcp_server"
ROOT = Path(__file__).resolve().parents[2]


def _run(vault: Path, args: list[str], data: bytes = b"", *, legacy: bool = False, code: int = 0):
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    home = vault.parent / "home"
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TOKENPAK_HOME=str(home / ".tpk"),
        TOKENPAK_VAULT_ROOT=str(vault),
        TOKENPAK_NO_UPDATE_CHECK="1",
        TOKENPAK_NONINTERACTIVE="1",
        PYTHONUTF8="0" if legacy else "1",
        PYTHONIOENCODING="cp1252" if legacy else "utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-m", *args],
        cwd=ROOT,
        env=env,
        input=data,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    assert b"Traceback" not in result.stderr
    return result.stdout


def _index(vault, *options, **kwargs):
    return _run(vault, ["tokenpak", "index", str(vault), "--mcp", *options], **kwargs)


def _wire(*messages):
    return b"".join(
        json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode("utf-8") + b"\n"
        for message in messages
    )


def _call(ident, tool, **arguments):
    return {"id": ident, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}


def _session(vault, *messages, legacy=False):
    raw = _run(vault, [MODULE], _wire(*messages), legacy=legacy)
    return [json.loads(line) for line in raw.splitlines()]


def _payload(response):
    return json.loads(response["result"]["content"][0]["text"])


@pytest.mark.parametrize("legacy", [False, True])
def test_cli_to_real_tools_without_protocol_noise(tmp_path, legacy):
    vault = tmp_path / "project notes"
    vault.mkdir()
    doc = "Decision: PaymentGateway keeps refunds for seven days. Café 東京."
    (vault / "retours.md").write_text(doc, encoding="utf-8")
    (vault / "other.md").write_text("Weekly sprint schedule.", encoding="utf-8")
    assert b"Indexed 2 files" in _index(vault, legacy=legacy)
    assert b"2 files" in _index(vault, "--status", legacy=legacy)

    responses = _session(
        vault,
        {"id": 0, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"method": "notifications/initialized"},
        {"method": "notifications/cancelled", "params": {"requestId": 901}},
        {"id": "online", "method": "ping"},
        {"id": 2, "method": "tools/list"},
        _call(3, "search_corpus", query="PaymentGateway"),
        _call(4, "extract_structured_fields", text=doc),
        _call(5, "summarize_related_issues", query="PaymentGateway"),
        _call(6, "build_context_pack", query="PaymentGateway"),
        _call(7, "prepare_review_packet", diff="+ PaymentGateway"),
        _call(8, "search_corpus", query="unrelatedUniqueWord"),
        legacy=legacy,
    )
    assert [reply["id"] for reply in responses] == [0, "online", 2, 3, 4, 5, 6, 7, 8]
    assert responses[1]["result"] == {}
    assert len(responses[2]["result"]["tools"]) == 5
    search, extract, related, pack, review, missed = map(_payload, responses[3:])
    assert search["results"][0]["source_path"] == "retours.md"
    assert search["results"][0]["snippet"] == doc
    assert "東京" in str(extract["entities"])
    assert related["related"][0]["snippet"] == doc
    assert pack["corpus_hits"][0]["snippet"] == review["corpus_hits"][0]["snippet"] == doc
    assert missed["results"] == []


def test_index_is_isolated_incremental_and_honors_ignores(tmp_path):
    vault = tmp_path / "docs"
    for subdir in ("team", "private", "ignored", ".tokenpak"):
        (vault / subdir).mkdir(parents=True)
    legacy = vault / ".tokenpak" / "index.json"
    legacy.write_text('{"blocks":{}}', encoding="utf-8")
    (vault / ".tokenpakignore").write_text("ignored/\nteam/*.txt\n", encoding="utf-8")
    for name in (
        ".local.md",
        "private/draft.md",
        "config.json",
        "ignored/info.md",
        "team/test.txt",
    ):
        (vault / name).write_text("ExcludedText", encoding="utf-8")
    (vault / "team" / "plan.md").write_text("OldPlan", encoding="utf-8")
    (vault / "team.plan.md").write_text("KeepMe", encoding="utf-8")
    _index(vault)
    store = vault / ".tokenpak" / "mcp"
    manifest = store / "index.json"
    blocks = json.loads(manifest.read_text(encoding="utf-8"))["blocks"]
    assert sorted(row["source_path"] for row in blocks.values()) == ["team.plan.md", "team/plan.md"]
    assert (store / ".gitignore").read_text().strip() == "*"
    assert len(list((store / "blocks").glob("*.txt"))) == 2
    before = _session(vault, _call(1, "search_corpus", query="OldPlan"))
    assert _payload(before[0])["results"][0]["source_path"] == "team/plan.md"
    (vault / "team" / "plan.md").write_text("NewPlan", encoding="utf-8")
    _index(vault)
    after = _session(
        vault,
        _call(1, "search_corpus", query="OldPlan"),
        _call(2, "search_corpus", query="NewPlan"),
    )
    assert _payload(after[0])["results"] == []
    assert _payload(after[1])["results"][0]["source_path"] == "team/plan.md"
    assert len(list((store / "blocks").glob("*.txt"))) == 2
    assert legacy.read_text(encoding="utf-8") == '{"blocks":{}}'
    assert not (vault / ".tokenpak" / "registry.db").exists()


def test_legacy_vault_and_invalid_messages(tmp_path):
    vault = tmp_path / "legacy"
    index = vault / ".tokenpak"
    (index / "blocks").mkdir(parents=True)
    (index / "blocks" / "one.txt").write_text("Gateway status", encoding="utf-8")
    (index / "index.json").write_text(
        '{"blocks":{"one":{"source_path":"file.md"}}}', encoding="utf-8"
    )
    raw = _run(
        vault,
        [MODULE],
        b"bad json\n\xff\n[]\n"
        + _wire(
            {"id": 1, "method": "tools/call", "params": []},
            _call(2, "search_corpus", query="Gateway", top_k=-1),
            _call(3, "search_corpus", query="Gateway"),
            {"id": 4, "method": "ping"},
        ),
    )
    replies = [json.loads(line) for line in raw.splitlines()]
    assert [reply["error"]["code"] for reply in replies[:5]] == [
        -32700,
        -32700,
        -32600,
        -32602,
        -32602,
    ]
    assert _payload(replies[5])["results"][0]["snippet"] == "Gateway status"
    assert replies[6]["id"] == 4 and replies[6]["result"] == {}


def test_invalid_directory_and_status_do_not_build_an_index(tmp_path):
    missing = tmp_path / "missing"
    _index(missing, code=1)
    assert not missing.exists()
    vault = tmp_path / "notes"
    vault.mkdir()
    assert b"No MCP index" in _index(vault, "--status")
    _index(vault, "--watch", code=2)
    assert not (vault / ".tokenpak").exists()


@pytest.mark.parametrize("configured", [False, True])
def test_real_self_test_keeps_stdio_clean(tmp_path, configured):
    vault = tmp_path / "notes"
    if configured:
        vault.mkdir()
        (vault / "project.md").write_text("A test of this project.", encoding="utf-8")
        _index(vault)
    assert _run(vault, [MODULE, "--self-test"], legacy=True) == b""


def test_short_only_hit_after_eight_absent_terms_is_in_all_excerpts(tmp_path, monkeypatch):
    from tokenpak.compression.core import index_directory
    from tokenpak.sdk.integrations.claude_code import mcp_server as server

    monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
    (tmp_path / "choice.md").write_text("intro\n" * 100 + "Decision: use API.", encoding="utf-8")
    index_directory(tmp_path, for_mcp=True)
    query = "architecture planning retention customer tracking incident workflow deployment API"
    search = server._handle_search_corpus({"query": query})
    pack = server._handle_build_context_pack({"query": query})
    for hit in (search["results"][0], pack["corpus_hits"][0]):
        assert "Decision: use API." in hit["snippet"]
        assert hit["start_line"] + hit["snippet"].count("\n") == 101


def test_context_reader_refreshes_and_shows_matching_source_lines(tmp_path, monkeypatch):
    from tokenpak.compression.core import index_directory
    from tokenpak.sdk.integrations.claude_code import mcp_server as server

    vault = tmp_path / "project"
    vault.mkdir()
    monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(vault))
    note = vault / "design.md"
    note.write_text(
        "The project is discussed here.\n" * 70 + "Decision: enable SendReceipt.\n",
        encoding="utf-8",
    )
    built = index_directory(vault, for_mcp=True)
    index = server._reader(str(built.tokenpak_dir))
    first = server._handle_build_context_pack({"query": "the SendReceipt"})
    hit = first["corpus_hits"][0]
    assert "SendReceipt" in hit["snippet"]
    assert len(hit["snippet"]) <= 400
    assert hit["start_line"] + hit["snippet"].count("\n") == 71
    assert first["related_issues"][0]["snippet"] == hit["snippet"]
    assert server._reader(str(built.tokenpak_dir)) is index

    note.write_text("Decision: use SendInvoice instead.", encoding="utf-8")
    index_directory(vault, for_mcp=True)
    assert not server._handle_search_corpus({"query": "SendReceipt"})["results"]
    assert (
        "SendInvoice"
        in server._handle_search_corpus({"query": "SendInvoice"})["results"][0]["snippet"]
    )
    note.unlink()
    index_directory(vault, for_mcp=True)
    assert server._handle_search_corpus({"query": "SendInvoice"})["status"] == "no-index"
    assert not list((built.tokenpak_dir / "blocks").glob("*.txt"))


def test_noop_and_interrupted_refresh_preserve_the_published_files(tmp_path, monkeypatch):
    from tokenpak.compression import core

    note = tmp_path / "project.md"
    note.write_text("First draft", encoding="utf-8")
    built = core.index_directory(tmp_path, for_mcp=True)
    index = built.tokenpak_dir / "index.json"
    block = built.tokenpak_dir / "blocks" / f"{next(iter(built.blocks))}.txt"
    before = index.read_bytes(), block.read_bytes()
    publish = core._atomic_write

    def stop_publish(path, content):
        if path == index:
            raise OSError("write interrupted")
        publish(path, content)

    monkeypatch.setattr(core, "_atomic_write", stop_publish)
    core.index_directory(tmp_path, for_mcp=True)
    note.write_text("Second draft", encoding="utf-8")
    with pytest.raises(OSError, match="write interrupted"):
        core.index_directory(tmp_path, for_mcp=True)
    assert (index.read_bytes(), block.read_bytes()) == before
    assert list((built.tokenpak_dir / "blocks").glob("*.txt")) == [block]
    monkeypatch.setattr(core, "_atomic_write", publish)
    core.index_directory(tmp_path, for_mcp=True)
    assert not block.exists()
    assert len(list((built.tokenpak_dir / "blocks").glob("*.txt"))) == 1


def test_concurrent_publishers_do_not_share_an_index(tmp_path):
    from tokenpak.compression import core

    (tmp_path / "file.md").write_text("Hello", encoding="utf-8")
    built = core.index_directory(tmp_path, for_mcp=True)
    with core._mcp_writer(built.tokenpak_dir):
        _index(tmp_path, code=1)
    assert b"Indexed 1 files" in _index(tmp_path)


def test_malformed_manifest_is_not_silently_overwritten(tmp_path):
    from tokenpak.compression import core

    store = tmp_path / ".tokenpak" / "mcp"
    store.mkdir(parents=True)
    index = store / "index.json"
    for malformed in ('{"blocks":[]}', '{"blocks":{"old":null}}', "not json"):
        index.write_text(malformed, encoding="utf-8")
        with pytest.raises(ValueError, match="move .tokenpak/mcp aside"):
            core.index_directory(tmp_path, for_mcp=True)
        assert index.read_text(encoding="utf-8") == malformed


def test_document_tokens_never_fill_the_query_cache(tmp_path, monkeypatch):
    from tokenpak.compression.core import index_directory
    from tokenpak.vault.retrieval import vault_index

    monkeypatch.setattr(vault_index, "VAULT_CACHE_MAX_BYTES", 0)
    monkeypatch.setattr(vault_index, "VAULT_CACHE_PRELOAD", 0)
    for i in range(35):
        (tmp_path / f"note{i}.md").write_text(
            f"ReceiptService{i} refund refund\n" * 100, encoding="utf-8"
        )
    built = index_directory(tmp_path, for_mcp=True)
    before = vault_index._bm25_tokenize.cache_info()
    reader = vault_index.VaultIndex(str(built.tokenpak_dir))
    reader.maybe_reload()
    assert vault_index._bm25_tokenize.cache_info() == before
    assert not reader._content_cache
    results = reader.search("ReceiptService34", min_score=0.0)
    assert len(results) == 1
    block, score = results[0]
    assert block["source_path"] == "note34.md"
    assert reader._block_tfs[block["block_id"]]["refund"] == 200
    assert reader._block_dl[block["block_id"]] == 300
    assert reader._df["refund"] == 35
    assert score > 0
    cached = vault_index.VaultIndex(str(built.tokenpak_dir))
    cached.maybe_reload()
    assert cached.search("ReceiptService34", min_score=0.0) == results


@pytest.mark.parametrize(
    "options",
    [{"query": None}, {"types": [1]}, {"include_related": "yes"}, {"top_k": True}],
)
def test_invalid_arguments_report_parameter_errors(options):
    from tokenpak.sdk.integrations.claude_code import mcp_server as server

    reply = json.loads(server._dispatch(_call(9, "build_context_pack", **options)))
    assert reply["id"] == 9
    assert reply["error"]["code"] == -32602

# SPDX-License-Identifier: Apache-2.0
"""Exercise the CLI and all five vault tools through the same pipes an MCP client uses."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

MODULE = "tokenpak.sdk.integrations.claude_code.mcp_server"
ROOT = Path(__file__).resolve().parents[2]


def _run(vault: Path, args: list[str], data: bytes = b"", *, legacy: bool = False, code: int = 0):
    result = _process(vault, args, data, legacy=legacy)
    assert result.returncode == code, (result.stdout, result.stderr)
    assert b"Traceback" not in result.stderr
    return result.stdout


def _process(vault: Path, args: list[str], data: bytes = b"", *, legacy: bool = False):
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
    return subprocess.run(
        [sys.executable, "-m", *args],
        cwd=ROOT,
        env=env,
        input=data,
        capture_output=True,
        timeout=60,
    )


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


# ---------------------------------------------------------------------------
# Retiring old copies, ignore-file decoding and readers during a rebuild
# ---------------------------------------------------------------------------


def _block_file(built, source):
    """Return the copy that a build made of one source file."""
    (bid,) = [bid for bid, row in built.blocks.items() if row["source_path"] == source]
    return built.tokenpak_dir / "blocks" / f"{bid}.txt"


_GENERATED = re.compile(r"mcp-[0-9a-f]{32}\.txt")


def _generated(store):
    """Names of generated copies. Windows globs ignore case, so match exactly."""
    return {p.name for p in (store / "blocks").iterdir() if _GENERATED.fullmatch(p.name)}


def _bystanders(store):
    """Files in blocks/ that the MCP index did not generate. Every one must survive."""
    names = ("my-notes.txt", "MCP-" + "A" * 32 + ".txt", "mcp-" + "a" * 31 + ".txt")
    for name in names:
        (store / "blocks" / name).write_text("keep", encoding="utf-8")
    return [store / "blocks" / name for name in names]


def _warm_cache(store):
    from tokenpak.vault.retrieval.vault_index import VaultIndex

    VaultIndex(str(store)).maybe_reload()
    assert (store / ".bm25_cache.json").exists()


def test_failed_removal_after_publish_warns_and_next_build_retries(tmp_path, monkeypatch):
    from tokenpak.compression import core

    (tmp_path / "a.md").write_text("Alpha secret v1", encoding="utf-8")
    (tmp_path / "b.md").write_text("Bravo v1", encoding="utf-8")
    built = core.index_directory(tmp_path, for_mcp=True)
    store = built.tokenpak_dir
    cache = store / ".bm25_cache.json"
    _warm_cache(store)
    old = [_block_file(built, "a.md"), _block_file(built, "b.md")]
    keep = _bystanders(store)
    (tmp_path / "a.md").write_text("Alpha v2", encoding="utf-8")
    (tmp_path / "b.md").unlink()
    unlink = Path.unlink

    def in_use(path, *args, **kwargs):
        if path in old or path == cache:
            raise PermissionError(13, "in use by another program", str(path))
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", in_use)
    rebuilt = core.index_directory(tmp_path, for_mcp=True)
    (warning,) = rebuilt.warnings
    assert "index was published" in warning and "run the command again" in warning
    for name in [p.name for p in old] + [".bm25_cache.json"]:
        assert name in warning
    manifest = json.loads((store / "index.json").read_text(encoding="utf-8"))
    assert [row["source_path"] for row in manifest["blocks"].values()] == ["a.md"]
    assert all(path.exists() for path in [*old, cache])

    monkeypatch.setattr(Path, "unlink", unlink)
    current = core.index_directory(tmp_path, for_mcp=True)
    assert current.warnings == []
    assert not any(path.exists() for path in [*old, cache])
    assert all(path.read_text(encoding="utf-8") == "keep" for path in keep)
    assert _generated(store) == {f"{bid}.txt" for bid in current.blocks}


def test_open_old_copy_and_cache_do_not_fail_the_build(tmp_path):
    """Windows cannot delete a file that another program holds open."""
    from tokenpak.compression import core

    note = tmp_path / "plan.md"
    note.write_text("Old plan with a secret", encoding="utf-8")
    built = core.index_directory(tmp_path, for_mcp=True)
    store = built.tokenpak_dir
    _warm_cache(store)
    old = _block_file(built, "plan.md")
    keep = _bystanders(store)
    note.write_text("New plan", encoding="utf-8")
    with old.open("rb"), (store / ".bm25_cache.json").open("rb"):
        rebuilt = core.index_directory(tmp_path, for_mcp=True)
    assert list(rebuilt.blocks) != list(built.blocks)
    assert _block_file(rebuilt, "plan.md").read_text(encoding="utf-8") == "New plan"
    if os.name == "nt":
        assert old.exists() and len(rebuilt.warnings) == 1
    assert core.index_directory(tmp_path, for_mcp=True).warnings == []
    assert not old.exists() and not (store / ".bm25_cache.json").exists()
    assert all(path.exists() for path in keep)


def test_cli_exits_0_and_names_the_published_index_when_a_copy_is_open(tmp_path):
    vault = tmp_path / "notes"
    vault.mkdir()
    note = vault / "plan.md"
    note.write_text("Old plan", encoding="utf-8")
    _index(vault)
    store = vault / ".tokenpak" / "mcp"
    (old,) = [store / "blocks" / name for name in _generated(store)]
    note.write_text("New plan", encoding="utf-8")
    with old.open("rb"):
        result = _process(vault, ["tokenpak", "index", str(vault), "--mcp"])
    assert result.returncode == 0, result.stderr
    assert b"Indexed 1 files" in result.stdout
    assert b"Traceback" not in result.stderr
    if os.name == "nt":
        assert b"Warning: The MCP index was published" in result.stderr
        assert old.name.encode() in result.stderr
    blocks = json.loads((store / "index.json").read_text(encoding="utf-8"))["blocks"]
    assert old.stem not in blocks
    _index(vault)
    assert not old.exists()
    assert len(_generated(store)) == 1


def test_stop_between_publish_and_removal_is_cleaned_by_the_next_build(tmp_path, monkeypatch):
    from tokenpak.compression import core

    note = tmp_path / "plan.md"
    note.write_text("Old plan with a secret", encoding="utf-8")
    built = core.index_directory(tmp_path, for_mcp=True)
    old = _block_file(built, "plan.md")
    keep = _bystanders(built.tokenpak_dir)
    note.write_text("New plan", encoding="utf-8")
    unlink = Path.unlink

    def stop_at_removal(path, *args, **kwargs):
        if path == old:
            raise KeyboardInterrupt  # the process ends here
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", stop_at_removal)
    with pytest.raises(KeyboardInterrupt):
        core.index_directory(tmp_path, for_mcp=True)
    monkeypatch.setattr(Path, "unlink", unlink)
    manifest = json.loads((built.tokenpak_dir / "index.json").read_text(encoding="utf-8"))
    assert old.stem not in manifest["blocks"] and old.exists()

    rebuilt = core.index_directory(tmp_path, for_mcp=True)
    assert not old.exists()
    assert rebuilt.warnings == []
    assert all(path.exists() for path in keep)
    assert len(_generated(built.tokenpak_dir)) == 1


def test_no_op_build_keeps_the_current_cache_and_removes_another(tmp_path):
    from tokenpak.compression import core

    (tmp_path / "plan.md").write_text("Plan", encoding="utf-8")
    built = core.index_directory(tmp_path, for_mcp=True)
    cache = built.tokenpak_dir / ".bm25_cache.json"
    _warm_cache(built.tokenpak_dir)
    current = cache.read_bytes()
    assert core.index_directory(tmp_path, for_mcp=True).warnings == []
    assert cache.read_bytes() == current
    for other in (current.replace(b'"manifest":"', b'"manifest":"0', 1), b'{"mtime":1}'):
        cache.write_bytes(other)
        core.index_directory(tmp_path, for_mcp=True)
        assert not cache.exists()


@pytest.mark.parametrize(
    "encoded",
    [
        "café.md\n".encode("utf-8"),
        "\ufeffcafé.md\n".encode("utf-8"),
        "café.md\r\n".encode("utf-16"),
        b"\xfe\xff" + "café.md\n".encode("utf-16-be"),
        "café.md\n".encode("utf-32"),
        "café.md\n".encode("cp1252"),
    ],
    ids=["utf-8", "utf-8-bom", "utf-16-le-bom", "utf-16-be-bom", "utf-32-bom", "cp1252-locale"],
)
@pytest.mark.parametrize("for_mcp", [True, False])
def test_ignore_file_encodings_keep_excluding(tmp_path, monkeypatch, encoded, for_mcp):
    import locale

    from tokenpak.compression import core

    # Earlier releases read the file in the locale encoding, such as CP1252 on Windows.
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: "cp1252")
    (tmp_path / ".tokenpakignore").write_bytes(encoded)
    (tmp_path / "café.md").write_text("PrivateDraft", encoding="utf-8")
    (tmp_path / "public.md").write_text("PublicNote", encoding="utf-8")
    built = core.index_directory(tmp_path, for_mcp=for_mcp)
    sources = {row["source_path"] for row in built.blocks.values()}
    assert "public.md" in sources and "café.md" not in sources


@pytest.mark.parametrize(
    ("encoded", "locale_encoding"),
    [
        (b"caf\xe9.md\n", "utf-8"),
        (b"\x81secret.md\n", "cp1252"),
        (b"\xff\xfe" + "café.md\n".encode("utf-16-le")[:-1], "cp1252"),
        (b"\xff\xfe\x00\xd8.\x00m\x00d\x00", "cp1252"),
    ],
    ids=["latin-1-on-utf-8-locale", "undefined-cp1252", "odd-utf-16", "lone-surrogate-utf-16"],
)
def test_undecodable_ignore_file_stops_the_mcp_build(
    tmp_path, monkeypatch, encoded, locale_encoding
):
    import locale

    from tokenpak.compression import core

    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: locale_encoding)
    (tmp_path / ".tokenpakignore").write_bytes(encoded)
    (tmp_path / "café.md").write_text("PrivateDraft", encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot read .tokenpakignore"):
        core.index_directory(tmp_path, for_mcp=True)
    assert not (tmp_path / ".tokenpak" / "mcp" / "index.json").exists()
    # The proxy-format index keeps its earlier behavior and replaces bad characters.
    assert core.index_directory(tmp_path).blocks


def test_cli_refuses_an_undecodable_ignore_file(tmp_path):
    vault = tmp_path / "notes"
    vault.mkdir()
    (vault / ".tokenpakignore").write_bytes(b"caf\xe9.md\n")
    (vault / "café.md").write_text("PrivateDraft", encoding="utf-8")
    result = _process(vault, ["tokenpak", "index", str(vault), "--mcp"])
    assert result.returncode == 1 and b"Traceback" not in result.stderr
    assert b"Cannot read .tokenpakignore. Save it as UTF-8" in result.stderr
    assert not (vault / ".tokenpak" / "mcp" / "index.json").exists()


def _retrieval_hits(server, query):
    pack = server._handle_build_context_pack({"query": query})
    return [
        *server._handle_search_corpus({"query": query})["results"],
        *server._handle_summarize_related_issues({"query": query})["related"],
        *pack["corpus_hits"],
        *pack["related_issues"],
    ]


@pytest.fixture
def disk_reader(monkeypatch):
    """Read every hit from disk, as for a document outside the preload."""
    from tokenpak.sdk.integrations.claude_code import mcp_server as server
    from tokenpak.vault.retrieval import vault_index

    monkeypatch.setattr(vault_index, "VAULT_CACHE_PRELOAD", 0)
    monkeypatch.setattr(vault_index, "VAULT_CACHE_MAX_BYTES", 0)
    server._snapshot.cache_clear()
    yield server
    server._snapshot.cache_clear()


@pytest.mark.parametrize("rebuilds", [1, 99])
def test_rebuild_between_ranking_and_reading_searches_the_current_index(
    tmp_path, monkeypatch, disk_reader, rebuilds
):
    from tokenpak.compression import core
    from tokenpak.vault.retrieval import vault_index

    monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
    note = tmp_path / "plan.md"
    note.write_text("Decision: ship RefundLedger.\n", encoding="utf-8")
    core.index_directory(tmp_path, for_mcp=True)
    search = vault_index.VaultIndex.search
    edits = iter(range(1, rebuilds + 1))

    def rebuild_after_ranking(self, *args, **kwargs):
        ranked = search(self, *args, **kwargs)
        edit = next(edits, None)
        if edit is not None:
            lines = "filler line\n" * (60 + edit)
            note.write_text(lines + "Decision: ship RefundLedger.\n", encoding="utf-8")
            core.index_directory(tmp_path, for_mcp=True)
        return ranked

    monkeypatch.setattr(vault_index.VaultIndex, "search", rebuild_after_ranking)
    hits = disk_reader._handle_search_corpus({"query": "RefundLedger"})["results"]
    assert all("Decision: ship RefundLedger." in hit["snippet"] for hit in hits)
    if rebuilds == 1:
        # The second search read the manifest that the rebuild published.
        (hit,) = hits
        assert hit["start_line"] + hit["snippet"].count("\n") == 62
    else:
        # Rebuilds after every search: the reader stops and shows no stale text.
        assert hits == []


def test_hit_whose_copy_is_gone_or_changed_is_left_out(tmp_path, monkeypatch, disk_reader):
    from tokenpak.compression import core

    monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
    (tmp_path / "one.md").write_text("RefundLedger one", encoding="utf-8")
    (tmp_path / "two.md").write_text("RefundLedger two", encoding="utf-8")
    built = core.index_directory(tmp_path, for_mcp=True)
    assert len(disk_reader._handle_search_corpus({"query": "RefundLedger"})["results"]) == 2
    _block_file(built, "one.md").unlink()
    hits = _retrieval_hits(disk_reader, "RefundLedger")
    assert hits and {hit["source_path"] for hit in hits} == {"two.md"}
    assert all(hit["snippet"] == "RefundLedger two" for hit in hits)


def test_legacy_copy_rewritten_after_loading_is_left_out(tmp_path, monkeypatch, disk_reader):
    monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
    index = tmp_path / ".tokenpak"
    (index / "blocks").mkdir(parents=True)
    block = index / "blocks" / "one.txt"
    block.write_text("Gateway status", encoding="utf-8")
    (index / "index.json").write_text('{"blocks":{"one":{"source_path":"a.md"}}}', encoding="utf-8")
    assert disk_reader._handle_search_corpus({"query": "Gateway"})["results"]
    block.write_text("Unrelated words now", encoding="utf-8")
    assert _retrieval_hits(disk_reader, "Gateway") == []


def test_reader_saves_no_cache_from_a_replaced_manifest(tmp_path, monkeypatch):
    from tokenpak.compression import core
    from tokenpak.vault.retrieval import vault_index

    monkeypatch.setattr(vault_index, "VAULT_CACHE_PRELOAD", 0)
    (tmp_path / "keep.md").write_text("KeepNote", encoding="utf-8")
    (tmp_path / "secret.md").write_text("ZebraSecret", encoding="utf-8")
    built = core.index_directory(tmp_path, for_mcp=True)
    store = built.tokenpak_dir
    index = store / "index.json"
    first = index.stat().st_mtime_ns
    counts = vault_index._document_counts
    removed = []

    def rebuild_while_loading(text):
        if not removed:
            removed.append(True)
            (tmp_path / "secret.md").unlink()
            core.index_directory(tmp_path, for_mcp=True)
        return counts(text)

    monkeypatch.setattr(vault_index, "_document_counts", rebuild_while_loading)
    reader = vault_index.VaultIndex(str(store))
    reader.maybe_reload()
    monkeypatch.setattr(vault_index, "_document_counts", counts)
    cache = store / ".bm25_cache.json"
    assert not cache.exists() or b"zebrasecret" not in cache.read_bytes()
    # Coarse timestamps can give the new manifest the old one's time.
    os.utime(index, ns=(first, first))
    fresh = vault_index.VaultIndex(str(store))
    fresh.maybe_reload()
    assert fresh.search("ZebraSecret", min_score=0.0) == []
    reader.maybe_reload()
    assert reader.search("ZebraSecret", min_score=0.0) == []
    assert b"zebrasecret" not in cache.read_bytes()


class _Unreadable:
    """Make a file unreadable to other handles: a byte lock on Windows, mode 000 elsewhere."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        if os.name == "nt":
            import msvcrt

            self.fd = os.open(self.path, os.O_RDWR)
            msvcrt.locking(self.fd, msvcrt.LK_NBLCK, self.path.stat().st_size)
        else:
            if os.geteuid() == 0:
                pytest.skip("root can read a file with mode 000")
            self.mode = self.path.stat().st_mode
            self.path.chmod(0)
        return self

    def __exit__(self, *exc):
        if os.name == "nt":
            import msvcrt

            os.lseek(self.fd, 0, os.SEEK_SET)
            msvcrt.locking(self.fd, msvcrt.LK_UNLCK, self.path.stat().st_size)
            os.close(self.fd)
        else:
            self.path.chmod(self.mode)


def test_block_unreadable_during_first_search_is_found_later(tmp_path, monkeypatch, disk_reader):
    from tokenpak.compression import core

    monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
    (tmp_path / "alpha.md").write_text("AlphaNote", encoding="utf-8")
    (tmp_path / "bravo.md").write_text("BravoNote", encoding="utf-8")
    built = core.index_directory(tmp_path, for_mcp=True)
    cache = built.tokenpak_dir / ".bm25_cache.json"
    with _Unreadable(_block_file(built, "bravo.md")):
        assert disk_reader._handle_search_corpus({"query": "BravoNote"})["results"] == []
        assert disk_reader._handle_search_corpus({"query": "AlphaNote"})["results"]
    assert not cache.exists()

    found = disk_reader._handle_search_corpus({"query": "BravoNote"})["results"]
    assert [hit["snippet"] for hit in found] == ["BravoNote"]
    assert core.index_directory(tmp_path, for_mcp=True).warnings == []
    disk_reader._snapshot.cache_clear()  # a restarted server
    found = disk_reader._handle_search_corpus({"query": "BravoNote"})["results"]
    assert [hit["snippet"] for hit in found] == ["BravoNote"]


def test_moved_vault_reads_copies_from_its_new_place(tmp_path, monkeypatch, disk_reader):
    from tokenpak.compression import core
    from tokenpak.vault.retrieval import vault_index

    first = tmp_path / "first"
    first.mkdir()
    (first / "plan.md").write_text("Decision: ship RefundLedger.", encoding="utf-8")
    core.index_directory(first, for_mcp=True)
    _warm_cache(first / ".tokenpak" / "mcp")
    moved = first.rename(tmp_path / "moved")
    monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(moved))
    reader = vault_index.VaultIndex(str(moved / ".tokenpak" / "mcp"))
    reader.maybe_reload()
    assert all(str(moved) in row["_content_file"] for row in reader.blocks.values())
    hits = _retrieval_hits(disk_reader, "RefundLedger")
    assert hits and all(hit["snippet"] == "Decision: ship RefundLedger." for hit in hits)

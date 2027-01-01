"""Unit tests for tokenpak.sdk.integrations.claude_code.mcp_server."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tokenpak.core.registry import Block, BlockRegistry
from tokenpak.sdk.integrations.claude_code.mcp_server import (
    HANDLERS,
    TOOLS,
    _build_summary,
    _dispatch,
    _handle_build_context_pack,
    _handle_extract_structured_fields,
    _handle_prepare_review_packet,
    _handle_search_corpus,
    _handle_summarize_related_issues,
    _no_corpus_response,
    _resolve_vault_root,
    _shared_index_lock,
)
from tokenpak.vault.walker import MAX_FILE_SIZE

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_index_mock(available: bool = True, search_results=None):
    """Return a VaultIndex-like mock."""
    m = MagicMock()
    m.available = available
    m.maybe_reload.return_value = None
    m.search.return_value = search_results or []
    m._get_content.return_value = "mock snippet content"
    return m


def _make_block(block_id="blk1", source_path="docs/file.md"):
    return {"block_id": block_id, "source_path": source_path}


# ---------------------------------------------------------------------------
# _resolve_vault_root
# ---------------------------------------------------------------------------


class TestResolveVaultRoot:
    def test_returns_none_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("TOKENPAK_VAULT_ROOT", raising=False)
        monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
        assert _resolve_vault_root() is None

    def test_returns_path_when_env_valid(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        result = _resolve_vault_root()
        assert result == str(tmp_path)

    def test_returns_none_when_env_path_nonexistent(self, monkeypatch):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", "/nonexistent/path/xyz")
        assert _resolve_vault_root() is None

    def test_returns_none_when_env_empty_string(self, monkeypatch):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", "   ")
        monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
        assert _resolve_vault_root() is None

    def test_plugin_config_path(self, monkeypatch, tmp_path):
        # Build a settings.json at the expected path:
        # plugin_root/../../../settings.json
        # i.e. tmp_path/a/b/c is plugin_root, settings.json at tmp_path/a/settings.json
        plugin_root = tmp_path / "a" / "b" / "c"
        plugin_root.mkdir(parents=True)
        vault_dir = tmp_path / "myvault"
        vault_dir.mkdir()
        settings = plugin_root.parent.parent.parent / "settings.json"
        settings.write_text(
            json.dumps({"pluginConfigs": {"tokenpak-claude-code": {"vault_root": str(vault_dir)}}})
        )
        monkeypatch.delenv("TOKENPAK_VAULT_ROOT", raising=False)
        monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
        result = _resolve_vault_root()
        assert result == str(vault_dir)

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
    def test_plugin_config_is_utf8(self, monkeypatch, tmp_path, encoding):
        plugin_root = tmp_path / "a" / "b" / "c"
        plugin_root.mkdir(parents=True)
        vault_dir = tmp_path / "caf\u00e9"
        vault_dir.mkdir()
        config = {"pluginConfigs": {"tokenpak-claude-code": {"vault_root": str(vault_dir)}}}
        (tmp_path / "settings.json").write_text(
            json.dumps(config, ensure_ascii=False), encoding=encoding
        )
        monkeypatch.delenv("TOKENPAK_VAULT_ROOT", raising=False)
        monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
        assert _resolve_vault_root() == str(vault_dir)

    def test_plugin_config_invalid_vault_path(self, monkeypatch, tmp_path):
        plugin_root = tmp_path / "a" / "b" / "c"
        plugin_root.mkdir(parents=True)
        settings = plugin_root.parent.parent.parent / "settings.json"
        settings.write_text(
            json.dumps(
                {"pluginConfigs": {"tokenpak-claude-code": {"vault_root": "/does/not/exist"}}}
            )
        )
        monkeypatch.delenv("TOKENPAK_VAULT_ROOT", raising=False)
        monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
        assert _resolve_vault_root() is None


# ---------------------------------------------------------------------------
# _no_corpus_response
# ---------------------------------------------------------------------------


class TestNoCorpusResponse:
    def test_structure(self):
        resp = _no_corpus_response("search_corpus")
        assert resp["status"] == "no-corpus"
        assert resp["tool"] == "search_corpus"
        assert "hint" in resp

    def test_tool_name_propagated(self):
        resp = _no_corpus_response("build_context_pack")
        assert resp["tool"] == "build_context_pack"


# ---------------------------------------------------------------------------
# _shared_index_lock
# ---------------------------------------------------------------------------


class TestSharedIndexLock:
    def test_yields_without_error(self, tmp_path):
        with _shared_index_lock(str(tmp_path)) as result:
            assert result is None

    def test_yields_when_dir_missing(self):
        """Should not raise even if dir doesn't exist."""
        with _shared_index_lock("/nonexistent/path/abc"):
            pass  # must not raise

    def test_yields_once_without_fcntl(self, monkeypatch, tmp_path):
        """Windows has no fcntl. The reader goes on without a lock and makes no lock file."""
        monkeypatch.setitem(sys.modules, "fcntl", None)
        with _shared_index_lock(str(tmp_path)):
            pass
        assert not (tmp_path / ".index.lock").exists()
        with pytest.raises(OSError, match="reader failed"):
            with _shared_index_lock(str(tmp_path)):
                raise OSError("reader failed")

    @pytest.mark.parametrize("acquired", [True, False])
    def test_reader_error_comes_out(self, monkeypatch, tmp_path, acquired):
        """Only an error of the lock itself leads to a read without a lock."""
        fcntl = MagicMock(LOCK_SH=1, LOCK_UN=8)
        if not acquired:
            fcntl.flock.side_effect = OSError("no locks here")
        monkeypatch.setitem(sys.modules, "fcntl", fcntl)
        with pytest.raises(OSError, match="reader failed"):
            with _shared_index_lock(str(tmp_path)):
                raise OSError("reader failed")
        calls = [call.args for call in fcntl.flock.call_args_list]
        assert [how for _, how in calls] == ([1, 8] if acquired else [1])
        assert calls[0][0].closed


def _env(tmp_path, **extra):
    """An empty home for a process of its own."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TOKENPAK_", "CLAUDE_"))}
    env.pop("PYTHONUTF8", None)
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[2]),
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        TOKENPAK_HOME=str(tmp_path / "home"),
        TOKENPAK_COMPANION_JOURNAL_DIR=str(tmp_path / "journal"),
        **extra,
    )
    return env


SERVER = ["-m", "tokenpak.sdk.integrations.claude_code.mcp_server"]


def _serve(tmp_path, lines, *, args=SERVER, **extra):
    """Send *lines* (bytes) to a real server process and return its replies."""
    done = subprocess.run(
        [sys.executable, *args],
        input=b"".join(line + b"\n" for line in lines),
        env=_env(tmp_path, **extra),
        cwd=tmp_path,
        capture_output=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return [json.loads(line) for line in done.stdout.decode("utf-8").splitlines()]


def test_requests_are_utf8_whatever_the_code_page(tmp_path):
    query = "caf\u00e9 \u201cquoted\u201d \U0001f4da"
    call = {"name": "search_corpus", "arguments": {"query": query}}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    replies = _serve(
        tmp_path,
        [json.dumps(request, ensure_ascii=False).encode("utf-8"), b"\xff", b'{"id": 2}'],
        PYTHONIOENCODING="cp1252:surrogateescape",
        TOKENPAK_VAULT_ROOT=str(tmp_path),
    )
    assert json.loads(replies[0]["result"]["content"][0]["text"])["query"] == query
    assert replies[1]["error"]["code"] == -32700  # A wrong line does not end the server.
    assert replies[2]["id"] == 2


def test_notifications_get_no_reply(tmp_path):
    replies = _serve(
        tmp_path,
        [
            b'{"jsonrpc": "2.0", "method": "notifications/initialized"}',
            b'{"jsonrpc": "2.0", "method": "no/such/method"}',
            b'{"jsonrpc": "2.0", "id": 7, "method": "tools/list"}',
        ],
    )
    assert [reply["id"] for reply in replies] == [7]


def test_stdio_server_searches_the_vault(tmp_path):
    """A real server process, on every system: it starts, lists, searches and ends."""
    vault = tmp_path / "vault"
    blocks = vault / ".tokenpak" / "blocks"
    blocks.mkdir(parents=True)
    texts = {"one": "Gateway status is green", "two": "Billing ledger", "three": "Sprint plan"}
    for name, text in texts.items():
        (blocks / f"{name}.txt").write_text(text, encoding="utf-8")
    manifest = {name: {"block_id": name, "source_path": f"{name}.md"} for name in texts}
    (vault / ".tokenpak" / "index.json").write_text(
        json.dumps({"blocks": manifest}), encoding="utf-8"
    )
    call = {"name": "search_corpus", "arguments": {"query": "gateway status green"}}
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": call},
    ]
    lines = [json.dumps(request).encode() for request in requests]
    started, listed, found = _serve(tmp_path, lines, TOKENPAK_VAULT_ROOT=str(vault))
    assert started["result"]["serverInfo"]["name"] == "tokenpak-claude-code"
    assert len(listed["result"]["tools"]) == 5
    assert "error" not in found, found
    result = json.loads(found["result"]["content"][0]["text"])
    assert result["status"] == "ok"
    assert result["results"][0]["source_path"] == "one.md"


def _ask(tmp_path, folder, query="PaymentGateway"):
    """Search *folder* with a real server process."""
    call = {"name": "search_corpus", "arguments": {"query": query}}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    (reply,) = _serve(tmp_path, [json.dumps(request).encode()], TOKENPAK_VAULT_ROOT=str(folder))
    return json.loads(reply["result"]["content"][0]["text"])


def _index(tmp_path, *folders):
    """Run `tokenpak index` for each folder as a user does."""
    for folder in folders:
        done = subprocess.run(
            [sys.executable, "-m", "tokenpak", "index", str(folder)],
            env=_env(tmp_path, PYTHONIOENCODING="utf-8"),
            cwd=tmp_path,
            capture_output=True,
            timeout=60,
        )
        assert done.returncode == 0, done.stderr


def _notes(folder, **texts):
    folder.mkdir(parents=True)
    for name, text in texts.items():
        (folder / f"{name}.md").write_text(text, encoding="utf-8")
    return folder


def _link(path, target):
    try:
        path.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"No right to make a link: {exc!r}")


@pytest.fixture
def found(monkeypatch, tmp_path):
    """The names of the files that a search of a folder gives, in this process."""
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))

    def search(folder, query="PaymentGateway"):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(folder))
        result = _handle_search_corpus({"query": query, "top_k": 50})
        return sorted(hit["source_path"] for hit in result["results"])

    return search


REFUNDS = "Decision: PaymentGateway keeps refund receipts for seven days."


@pytest.mark.timeout(180)  # Several processes on a busy computer
def test_search_finds_what_tokenpak_index_stored(tmp_path):
    """The hint of the server names a command. After that command the search works."""
    notes = _notes(tmp_path / "my notes", refunds=REFUNDS, sprint="Plan of the sprint")
    before = _ask(tmp_path, notes)
    assert before["status"] == "no-index"
    _index(tmp_path, notes)
    after = _ask(tmp_path, notes)
    assert after["status"] == "ok", after
    assert [(hit["source_path"], hit["snippet"]) for hit in after["results"]] == [
        ("refunds.md", REFUNDS)
    ]
    assert f'tokenpak index "{notes}"' in before["hint"]


@pytest.mark.timeout(180)
def test_each_tool_reads_the_index_of_tokenpak_index(monkeypatch, tmp_path):
    notes = _notes(tmp_path / "notes", refunds=REFUNDS, sprint="Plan of the sprint")
    _index(tmp_path, notes)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(notes))
    question = {"query": "PaymentGateway", "diff": "+ PaymentGateway.keep()"}
    for tool, hits in {
        "search_corpus": "results",
        "summarize_related_issues": "related",
        "build_context_pack": "corpus_hits",
        "prepare_review_packet": "corpus_hits",
    }.items():
        assert [hit["source_path"] for hit in HANDLERS[tool](question)[hits]] == ["refunds.md"]


@pytest.mark.timeout(180)
def test_a_link_that_leaves_the_folder_is_not_searched(tmp_path, found):
    """The index of the parent folder takes the link, because it does not leave the parent."""
    notes = _notes(tmp_path / "work/notes", own=REFUNDS)
    _notes(tmp_path / "work/private", plan=REFUNDS)
    _link(notes / "plan.md", tmp_path / "work/private/plan.md")
    _index(tmp_path, tmp_path / "work")
    assert os.path.join("notes", "plan.md") in found(tmp_path / "work")
    assert found(notes) == ["own.md"]


@pytest.mark.timeout(180)
def test_a_file_that_became_a_link_is_not_searched(tmp_path, found):
    notes = _notes(tmp_path / "notes", own=REFUNDS, plan=REFUNDS)
    private = _notes(tmp_path / "private", plan=REFUNDS)
    _index(tmp_path, notes)
    assert found(notes) == ["own.md", "plan.md"]
    (notes / "plan.md").unlink()
    _link(notes / "plan.md", private / "plan.md")
    assert found(notes) == ["own.md"]


@pytest.mark.timeout(180)
def test_an_ignored_folder_with_its_own_index_is_not_searched(tmp_path, found):
    project = _notes(tmp_path / "project", own=REFUNDS)
    private = _notes(project / "private", plan=REFUNDS)
    (project / ".gitignore").write_text("private/\n", encoding="utf-8")
    _index(tmp_path, project, private)
    assert found(private) == ["plan.md"]
    assert found(project) == ["own.md"]


@pytest.mark.timeout(180)
def test_a_deleted_file_is_not_searched(tmp_path, found):
    notes = _notes(tmp_path / "notes", own=REFUNDS, plan=REFUNDS)
    _index(tmp_path, notes)
    (notes / "plan.md").unlink()
    assert found(notes) == ["own.md"]


@pytest.mark.timeout(180)
@pytest.mark.parametrize("size", [0, MAX_FILE_SIZE + 1], ids=["empty", "too_large"])
def test_a_file_that_the_index_skips_now_is_not_searched(tmp_path, found, size):
    """`tokenpak index` skips a file of this size, and its old text stays in the registry."""
    notes = _notes(tmp_path / "notes", own=REFUNDS, plan=REFUNDS)
    _index(tmp_path, notes)
    os.truncate(notes / "plan.md", size)
    assert found(notes) == ["own.md"]
    _index(tmp_path, notes)
    assert found(notes) == ["own.md"]
    os.truncate(notes / "plan.md", MAX_FILE_SIZE)
    assert found(notes) == ["own.md", "plan.md"]


def _store(tmp_path, *paths):
    """Put files into the registry, also those that `tokenpak index` of today leaves out."""
    (tmp_path / "home").mkdir(exist_ok=True)
    with BlockRegistry(str(tmp_path / "home" / "registry.db")) as registry:
        for path in paths:
            registry.add_block(Block(str(path), "0", 1, "text", 9, 9, REFUNDS))


def test_search_has_only_files_of_its_folder(monkeypatch, tmp_path, found):
    """The registry holds each folder that the user indexed. The server is for one of them."""
    notes = _notes(tmp_path / "notes", refunds=REFUNDS)
    _notes(notes / "old", refunds=REFUNDS)
    _notes(notes / ".hidden", refunds=REFUNDS)
    _notes(tmp_path / "notes-private", refunds=REFUNDS)
    for name in (".env", "credentials.json"):  # From an older version
        (notes / name).write_text(REFUNDS, encoding="utf-8")
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    monkeypatch.chdir(tmp_path)
    _store(tmp_path, *files, os.path.join("notes", "refunds.md"))  # Relative to an unknown folder
    assert found(notes) == [os.path.join("old", "refunds.md"), "refunds.md"]


def test_a_name_that_is_not_utf8_does_not_break_the_reply(tmp_path, found):
    notes = _notes(tmp_path / "notes")
    path = notes / "refunds\udcff.md"
    try:
        path.write_text(REFUNDS, encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        pytest.skip(f"The file system refuses this name: {exc!r}")
    _store(tmp_path, path)
    assert found(notes) == [r"refunds\udcff.md"]


def test_the_memory_limit_ends_the_search(monkeypatch, tmp_path, found, capsys):
    notes = _notes(tmp_path / "notes", a=REFUNDS, b=REFUNDS, c=REFUNDS)
    _store(tmp_path, *notes.iterdir())
    limit = "tokenpak.vault.retrieval.vault_index.VAULT_CACHE_MAX_BYTES"
    monkeypatch.setattr(limit, 2 * len(REFUNDS))
    assert found(notes) == ["a.md", "b.md"]
    assert "no search in c.md" in capsys.readouterr().out
    monkeypatch.setattr(limit, 3 * len(REFUNDS))
    assert found(notes) == ["a.md", "b.md", "c.md"]


def _index_json(folder, text):
    (folder / ".tokenpak").mkdir()
    (folder / ".tokenpak" / "index.json").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("text", ['{"blocks": {}}', "", '{"blocks"', "unreadable"], ids=str.__len__)
def test_an_index_file_without_files_stays_the_index(monkeypatch, tmp_path, text):
    notes = _notes(tmp_path / "notes", refunds=REFUNDS)
    _store(tmp_path, notes / "refunds.md")
    _index_json(notes, text)
    if text == "unreadable":
        (notes / ".tokenpak" / "index.json").chmod(0)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(notes))
    result = _handle_search_corpus({"query": "PaymentGateway"})
    assert (result["status"], result["results"]) == ("no-index", [])
    hint = f"No .tokenpak index found at {notes / '.tokenpak'}. Run 'tokenpak index' first."
    assert result["hint"] == hint


@pytest.mark.parametrize("registry", [False, True], ids=["index_json", "registry"])
def test_search_finds_a_word_such_as_get(tmp_path, found, registry):
    """The rule for an explicit search drops common words. HTTP methods are among them."""
    words = "POST PUT PATCH DELETE HEAD TRACE OPTIONS CONNECT LINK MOVE COPY GET".split()
    texts = {word.lower(): f"The {word} method of the service" for word in words}
    notes = _notes(tmp_path / "notes", **texts)
    if registry:
        (tmp_path / "home").mkdir()
        with BlockRegistry(str(tmp_path / "home" / "registry.db")) as store:
            for name, text in texts.items():
                store.add_block(Block(str(notes / f"{name}.md"), "0", 1, "text", 9, 9, text))
    else:
        blocks = {name: {"block_id": name, "source_path": f"{name}.md"} for name in texts}
        _index_json(notes, json.dumps({"blocks": blocks}))
        (notes / ".tokenpak" / "blocks").mkdir()
        for name, text in texts.items():
            (notes / ".tokenpak" / "blocks" / f"{name}.txt").write_text(text, encoding="utf-8")
    assert found(notes, "GET") == ["get.md"]


def test_a_damaged_registry_is_an_error_and_not_a_missing_index(tmp_path):
    notes = _notes(tmp_path / "notes")
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "registry.db").write_bytes(b"no database" * 200)
    call = {"name": "search_corpus", "arguments": {"query": "PaymentGateway"}}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    line = json.dumps(request).encode()
    replies = _serve(tmp_path, [line, line], TOKENPAK_VAULT_ROOT=str(notes))
    assert ["not a database" in reply["error"]["message"] for reply in replies] == [True, True]


# ---------------------------------------------------------------------------
# Claude Code plugin
# ---------------------------------------------------------------------------

PLUGIN = Path(__file__).resolve().parents[2] / "tokenpak/sdk/integrations/claude_code/plugin"


@pytest.mark.parametrize("name", [".mcp.json", "mcp.json"])
def test_plugin_entry_starts_the_server(tmp_path, name):
    (server,) = json.loads((PLUGIN / name).read_text(encoding="utf-8"))["mcpServers"].values()
    (reply,) = _serve(
        tmp_path, [b'{"jsonrpc": "2.0", "id": 1, "method": "initialize"}'], args=server["args"]
    )
    assert reply["result"]["serverInfo"]["name"] == "tokenpak-claude-code"
    # Claude Code puts the option of the user here. It does not know ${pluginConfigs...}.
    assert server["env"] == {"TOKENPAK_VAULT_ROOT": "${user_config.vault_root}"}


def test_claude_code_accepts_the_plugin_files():
    """Claude Code loads nothing of a plugin when one of these has another form."""
    manifest = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    assert manifest["author"] == {"name": "tokenpak"}
    options = manifest["userConfig"]
    assert list(options) == ["tokenpak_proxy_url", "vault_root", "license_key"]
    assert all(option["title"] for option in options.values())
    # The hooks never ran. None may start with the repair of the form.
    hooks = json.loads((PLUGIN / "hooks/hooks.json").read_text(encoding="utf-8"))
    assert hooks == {"hooks": {}}


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------


class TestToolDefinitions:
    def test_five_tools_defined(self):
        assert len(TOOLS) == 5

    def test_tool_names(self):
        names = [t["name"] for t in TOOLS]
        assert names == [
            "search_corpus",
            "extract_structured_fields",
            "summarize_related_issues",
            "build_context_pack",
            "prepare_review_packet",
        ]

    def test_each_tool_has_required_fields(self):
        for tool in TOOLS:
            assert "name" in tool
            assert "description" in tool
            assert "inputSchema" in tool

    def test_handlers_match_tools(self):
        tool_names = {t["name"] for t in TOOLS}
        handler_names = set(HANDLERS.keys())
        assert tool_names == handler_names


# ---------------------------------------------------------------------------
# _dispatch
# ---------------------------------------------------------------------------


class TestDispatch:
    def test_tools_list(self):
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        resp = json.loads(_dispatch(req))
        assert resp["jsonrpc"] == "2.0"
        assert resp["id"] == 1
        tools = resp["result"]["tools"]
        assert len(tools) == 5

    def test_initialize(self):
        req = {"jsonrpc": "2.0", "id": 99, "method": "initialize"}
        resp = json.loads(_dispatch(req))
        result = resp["result"]
        assert result["protocolVersion"] == "2024-11-05"
        assert "capabilities" in result
        assert "serverInfo" in result

    def test_unknown_method(self):
        req = {"jsonrpc": "2.0", "id": 5, "method": "bogus/method"}
        resp = json.loads(_dispatch(req))
        assert "error" in resp
        assert resp["error"]["code"] == -32601

    def test_tools_call_unknown_tool(self):
        req = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "nonexistent_tool", "input": {}},
        }
        resp = json.loads(_dispatch(req))
        assert "error" in resp
        assert resp["error"]["code"] == -32601

    def test_tools_call_extract_no_vault(self):
        """extract_structured_fields works without vault; test via dispatch."""
        req = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "extract_structured_fields",
                "input": {"text": "Decided: use BM25. GET /api/v1/search"},
            },
        }
        resp = json.loads(_dispatch(req))
        content_text = resp["result"]["content"][0]["text"]
        result = json.loads(content_text)
        assert result["status"] == "ok"

    def test_tools_call_search_no_corpus(self, monkeypatch):
        monkeypatch.delenv("TOKENPAK_VAULT_ROOT", raising=False)
        monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
        req = {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "search_corpus", "input": {"query": "test"}},
        }
        resp = json.loads(_dispatch(req))
        content_text = resp["result"]["content"][0]["text"]
        result = json.loads(content_text)
        assert result["status"] == "no-corpus"

    def test_tools_call_handler_exception_returns_error(self, monkeypatch):
        """If a handler raises, dispatch returns a JSON-RPC error."""

        def boom(_params):
            raise RuntimeError("handler exploded")

        with patch.dict(HANDLERS, {"search_corpus": boom}):
            req = {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "search_corpus", "input": {"query": "q"}},
            }
            resp = json.loads(_dispatch(req))
        assert "error" in resp
        assert resp["error"]["code"] == -32000
        assert "handler exploded" in resp["error"]["message"]

    def test_tools_call_uses_arguments_key(self):
        """params.arguments is accepted as fallback for params.input."""
        req = {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "extract_structured_fields",
                "arguments": {"text": "Hello world"},
            },
        }
        resp = json.loads(_dispatch(req))
        result = json.loads(resp["result"]["content"][0]["text"])
        assert result["status"] == "ok"


# ---------------------------------------------------------------------------
# _handle_search_corpus
# ---------------------------------------------------------------------------


class TestHandleSearchCorpus:
    def test_no_corpus_when_vault_unset(self, monkeypatch):
        monkeypatch.delenv("TOKENPAK_VAULT_ROOT", raising=False)
        monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
        result = _handle_search_corpus({"query": "hello"})
        assert result["status"] == "no-corpus"
        assert result["tool"] == "search_corpus"

    def test_error_on_empty_query(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        result = _handle_search_corpus({"query": ""})
        assert result["status"] == "error"
        assert "query" in result["error"].lower()

    def test_no_index_when_index_unavailable(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        mock_index = _make_index_mock(available=False)
        with patch("tokenpak.vault.retrieval.vault_index.VaultIndex", return_value=mock_index):
            result = _handle_search_corpus({"query": "test"})
        assert result["status"] == "no-index"
        assert result["results"] == []

    def test_returns_results_when_index_available(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        block = _make_block()
        mock_index = _make_index_mock(search_results=[(block, 0.95)])
        with patch("tokenpak.vault.retrieval.vault_index.VaultIndex", return_value=mock_index):
            result = _handle_search_corpus({"query": "search term", "top_k": 3})
        assert result["status"] == "ok"
        assert result["query"] == "search term"
        assert result["top_k"] == 3
        assert len(result["results"]) == 1
        hit = result["results"][0]
        assert hit["block_id"] == "blk1"
        assert hit["source_path"] == "docs/file.md"
        assert hit["score"] == 0.95
        assert "snippet" in hit

    def test_default_top_k_is_five(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        mock_index = _make_index_mock(search_results=[])
        with patch("tokenpak.vault.retrieval.vault_index.VaultIndex", return_value=mock_index):
            result = _handle_search_corpus({"query": "test"})
        assert result["top_k"] == 5


# ---------------------------------------------------------------------------
# _handle_extract_structured_fields
# ---------------------------------------------------------------------------


class TestHandleExtractStructuredFields:
    def test_error_on_empty_text(self):
        result = _handle_extract_structured_fields({"text": ""})
        assert result["status"] == "error"

    def test_returns_ok_with_entities(self):
        text = "Decided: use BM25. Deadline: 2026-04-15. GET /api/v1/search"
        result = _handle_extract_structured_fields({"text": text})
        assert result["status"] == "ok"
        assert "entities" in result
        assert result["source_len"] == len(text)

    def test_type_filter_limits_entity_keys(self):
        text = "Decided: use BM25. GET /api/v1/search"
        result = _handle_extract_structured_fields({"text": text, "types": ["decision"]})
        assert result["status"] == "ok"
        entities = result["entities"]
        # Only "decisions" key should survive
        for key in entities:
            assert key == "decisions", f"Unexpected key: {key}"

    def test_type_filter_api_endpoint(self):
        text = "GET /api/v1/search POST /api/v1/ingest"
        result = _handle_extract_structured_fields({"text": text, "types": ["api_endpoint"]})
        assert result["status"] == "ok"
        assert "api_endpoints" in result["entities"]
        # No other keys
        for k in result["entities"]:
            assert k == "api_endpoints"

    def test_source_len_matches_input(self):
        text = "Hello world"
        result = _handle_extract_structured_fields({"text": text})
        assert result["source_len"] == len(text)


# ---------------------------------------------------------------------------
# _handle_summarize_related_issues
# ---------------------------------------------------------------------------


class TestHandleSummarizeRelatedIssues:
    def test_no_corpus_when_vault_unset(self, monkeypatch):
        monkeypatch.delenv("TOKENPAK_VAULT_ROOT", raising=False)
        monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
        result = _handle_summarize_related_issues({"query": "test"})
        assert result["status"] == "no-corpus"

    def test_error_on_empty_query(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        result = _handle_summarize_related_issues({"query": ""})
        assert result["status"] == "error"

    def test_no_index_returns_empty_related(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        mock_index = _make_index_mock(available=False)
        with patch("tokenpak.vault.retrieval.vault_index.VaultIndex", return_value=mock_index):
            with patch("tokenpak.vault.search.extract_must_hit_terms", return_value=[]):
                result = _handle_summarize_related_issues({"query": "test"})
        assert result["status"] == "no-index"
        assert result["related"] == []

    def test_returns_related_with_symbols(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        block = _make_block(block_id="b1", source_path="issues/TICKET-1.md")
        mock_index = _make_index_mock(search_results=[(block, 0.8)])
        mock_index._get_content.return_value = "BM25 retrieval decision"

        with patch("tokenpak.vault.retrieval.vault_index.VaultIndex", return_value=mock_index):
            with patch(
                "tokenpak.vault.search.extract_must_hit_terms",
                return_value=["BM25"],
            ):
                result = _handle_summarize_related_issues({"query": "BM25 search"})

        assert result["status"] == "ok"
        assert len(result["related"]) == 1
        hit = result["related"][0]
        assert hit["source_path"] == "issues/TICKET-1.md"
        assert hit["score"] == 0.8
        assert "BM25" in hit["symbols"]


# ---------------------------------------------------------------------------
# _build_summary
# ---------------------------------------------------------------------------


class TestBuildSummary:
    def test_empty_inputs_return_empty_lists(self):
        summary = _build_summary([], {}, [])
        assert summary["key_facts"] == []
        assert summary["risks"] == []
        assert summary["constraints"] == []
        assert summary["links"] == []
        assert summary["next_actions"] == []

    def test_decisions_appear_in_key_facts(self):
        entities = {"decisions": ["Use BM25", "Keep it simple"]}
        summary = _build_summary([], entities, [])
        assert "Use BM25" in summary["key_facts"]

    def test_deadlines_appear_in_risks(self):
        entities = {"deadlines": ["2026-04-15"]}
        summary = _build_summary([], entities, [])
        assert any("2026-04-15" in r for r in summary["risks"])

    def test_api_endpoints_appear_in_links(self):
        entities = {"api_endpoints": ["GET /api/v1/search"]}
        summary = _build_summary([], entities, [])
        assert "GET /api/v1/search" in summary["links"]

    def test_file_paths_appear_in_constraints(self):
        entities = {"file_paths": ["/etc/config.json"]}
        summary = _build_summary([], entities, [])
        assert "/etc/config.json" in summary["constraints"]

    def test_related_source_paths_in_next_actions(self):
        related = [{"source_path": "docs/ticket.md", "score": 0.9, "snippet": "abc", "symbols": []}]
        summary = _build_summary([], {}, related)
        assert any("docs/ticket.md" in a for a in summary["next_actions"])

    def test_corpus_snippets_in_key_facts(self):
        hits = [{"snippet": "First line.\nSecond line.", "source_path": "docs/a.md", "score": 0.9}]
        summary = _build_summary(hits, {}, [])
        assert any("First line." in kf for kf in summary["key_facts"])

    def test_capped_at_limits(self):
        entities = {"decisions": [f"decision-{i}" for i in range(20)]}
        summary = _build_summary([], entities, [])
        assert len(summary["key_facts"]) <= 8

    def test_risks_capped(self):
        entities = {"deadlines": [f"2026-04-{i:02d}" for i in range(1, 15)]}
        summary = _build_summary([], entities, [])
        assert len(summary["risks"]) <= 5


# ---------------------------------------------------------------------------
# _handle_build_context_pack
# ---------------------------------------------------------------------------


class TestHandleBuildContextPack:
    def test_no_corpus_when_vault_unset(self, monkeypatch):
        monkeypatch.delenv("TOKENPAK_VAULT_ROOT", raising=False)
        monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
        result = _handle_build_context_pack({"query": "test"})
        assert result["status"] == "no-corpus"

    def test_error_on_empty_query(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        result = _handle_build_context_pack({"query": ""})
        assert result["status"] == "error"

    def test_returns_full_structure(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        block = _make_block()
        mock_index = _make_index_mock(search_results=[(block, 0.7)])
        mock_index._get_content.return_value = "Some relevant snippet"

        with patch("tokenpak.vault.retrieval.vault_index.VaultIndex", return_value=mock_index):
            with patch(
                "tokenpak.vault.search.extract_must_hit_terms",
                return_value=[],
            ):
                result = _handle_build_context_pack({"query": "vault search"})

        assert result["status"] == "ok"
        assert result["query"] == "vault search"
        assert "corpus_hits" in result
        assert "entities" in result
        assert "related_issues" in result
        assert "summary" in result

    def test_include_related_false_skips_related(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        mock_index = _make_index_mock(search_results=[])
        with patch("tokenpak.vault.retrieval.vault_index.VaultIndex", return_value=mock_index):
            result = _handle_build_context_pack({"query": "vault search", "include_related": False})
        assert result.get("related_issues") == []


# ---------------------------------------------------------------------------
# _handle_prepare_review_packet
# ---------------------------------------------------------------------------


class TestHandlePrepareReviewPacket:
    def test_no_corpus_when_vault_unset(self, monkeypatch):
        monkeypatch.delenv("TOKENPAK_VAULT_ROOT", raising=False)
        monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
        result = _handle_prepare_review_packet({"branch": "main"})
        assert result["status"] == "no-corpus"

    def test_returns_full_structure(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        block = _make_block()
        mock_index = _make_index_mock(search_results=[(block, 0.6)])
        mock_index._get_content.return_value = "Corpus block snippet"

        mock_policy = MagicMock()
        mock_policy.compact_block.return_value = "compacted text"
        mock_policy.to_dict.return_value = {"compaction": {"mode": "balanced"}}

        with patch("tokenpak.vault.retrieval.vault_index.VaultIndex", return_value=mock_index):
            with patch(
                "tokenpak.vault.search.extract_must_hit_terms",
                return_value=[],
            ):
                with patch("tokenpak.compression.budgets.policy.CompactionPolicy") as MockCP:
                    MockCP.default.return_value = mock_policy
                    result = _handle_prepare_review_packet({"branch": "feature/abc"})

        assert result["status"] == "ok"
        assert result["branch"] == "feature/abc"
        assert "corpus_hits" in result
        assert "entities" in result
        assert "related_issues" in result
        assert "compacted_context" in result
        assert "summary" in result
        assert "policy" in result

    def test_diff_summary_computed_from_diff(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        mock_index = _make_index_mock(search_results=[])
        mock_policy = MagicMock()
        mock_policy.compact_block.return_value = ""
        mock_policy.to_dict.return_value = {"compaction": {}}
        diff_text = "+added line\n-removed line\n--- old\n+++ new"

        with patch("tokenpak.vault.retrieval.vault_index.VaultIndex", return_value=mock_index):
            with patch(
                "tokenpak.vault.search.extract_must_hit_terms",
                return_value=[],
            ):
                with patch("tokenpak.compression.budgets.policy.CompactionPolicy") as MockCP:
                    MockCP.default.return_value = mock_policy
                    result = _handle_prepare_review_packet({"diff": diff_text})

        assert "+1/-1" in result["diff_summary"]

    def test_empty_params_default_branch_head(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        mock_index = _make_index_mock(search_results=[])
        mock_policy = MagicMock()
        mock_policy.compact_block.return_value = ""
        mock_policy.to_dict.return_value = {"compaction": {}}

        with patch("tokenpak.vault.retrieval.vault_index.VaultIndex", return_value=mock_index):
            with patch(
                "tokenpak.vault.search.extract_must_hit_terms",
                return_value=[],
            ):
                with patch("tokenpak.compression.budgets.policy.CompactionPolicy") as MockCP:
                    MockCP.default.return_value = mock_policy
                    result = _handle_prepare_review_packet({})

        assert result["branch"] == "HEAD"

    def test_file_param_used_as_query(self, monkeypatch, tmp_path):
        """When only file= is given, it becomes the BM25 query."""
        monkeypatch.setenv("TOKENPAK_VAULT_ROOT", str(tmp_path))
        mock_index = _make_index_mock(search_results=[])
        mock_policy = MagicMock()
        mock_policy.compact_block.return_value = ""
        mock_policy.to_dict.return_value = {"compaction": {}}

        with patch("tokenpak.vault.retrieval.vault_index.VaultIndex", return_value=mock_index):
            with patch(
                "tokenpak.vault.search.extract_must_hit_terms",
                return_value=[],
            ):
                with patch("tokenpak.compression.budgets.policy.CompactionPolicy") as MockCP:
                    MockCP.default.return_value = mock_policy
                    result = _handle_prepare_review_packet({"file": "src/core.py"})

        assert result["file"] == "src/core.py"
        assert result["status"] == "ok"

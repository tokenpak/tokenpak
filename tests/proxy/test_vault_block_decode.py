# SPDX-License-Identifier: Apache-2.0
"""The routes of the proxy that read a vault block and the journal."""

import json
import os
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from tests.proxy.test_app_endpoint_dispatch import _fake_handler
from tokenpak.companion import _sqlite
from tokenpak.companion.journal.store import JournalStore
from tokenpak.companion.mcp import tools as mcp_tools
from tokenpak.proxy import app_endpoints, server, vault_bridge

ROUTE = "/tpk/v1/vault/block/"
TEXTS = {
    "guide.md#1a2b": "plain",
    "docs/a b/größe+1.md#ff": "Grüße 東京\n",
    "100%25.md#1": "a name with an escape",
    "100%.md#1": "a name with a percent sign",
    "what?.md#1": "a name with a question mark",
}


def get(path):
    handler = _fake_handler(path)
    server._ProxyHandler.do_GET(handler)
    return handler._status, json.loads(handler.wfile.getvalue())


@pytest.fixture
def index(tmp_path, monkeypatch):
    """An index with the texts. Windows has no file name with a question mark."""
    blocks = tmp_path / "index" / "blocks"
    blocks.mkdir(parents=True)
    (tmp_path / "index" / "secret.txt").write_text("outside", encoding="utf-8")
    (tmp_path / "index" / "blocks-old").mkdir()
    (tmp_path / "index" / "blocks-old" / "x.txt").write_text("outside", encoding="utf-8")
    for name, text in TEXTS.items():
        file = blocks / f"{name}.txt"
        file.parent.mkdir(parents=True, exist_ok=True)
        try:
            file.write_text(text, encoding="utf-8")
        except OSError:
            continue
    entries = {name: {"path": name.partition("#")[0], "tokens": 3} for name in TEXTS}
    found = SimpleNamespace(available=True, blocks=entries, tokenpak_dir=str(blocks.parent))
    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: found)
    return found


@pytest.mark.parametrize("block_id", TEXTS)
def test_an_encoded_id_gives_its_block(index, block_id):
    status, body = get(ROUTE + quote(block_id, safe=""))
    assert (status, body["block_id"]) == (200, block_id)
    if "?" not in block_id or os.name != "nt":
        assert body["content"] == TEXTS[block_id]


def test_a_block_of_a_real_index_has_its_path_and_size(index):
    index.blocks["guide.md#1a2b"] = {"source_path": "guide.md", "raw_tokens": 7}
    status, body = get(ROUTE + "guide.md%231a2b")
    assert (status, body["path"], body["tokens"]) == (200, "guide.md", 7)


def test_the_tool_reads_a_block_through_a_real_proxy(recording_proxy, index, monkeypatch):
    monkeypatch.setenv("TOKENPAK_PROXY_URL", f"http://127.0.0.1:{recording_proxy.port}")
    monkeypatch.delenv("TOKENPAK_PROXY_KEY", raising=False)
    block_id = "docs/a b/größe+1.md#ff"
    result = mcp_tools._handle_vault_retrieve(None, {"block_id": block_id})
    assert json.loads(result).get("content") == TEXTS[block_id], result


OUTSIDE = [
    "../secret",
    "docs/../../secret",
    "..\\secret",
    "../blocks-old/x",
    "/etc/passwd",
    "C:/Windows/win.ini",
    "Z:secret",
    "//server/share/x",
    "a\x00b",
    "x\ud800",
]


@pytest.mark.parametrize("block_id", OUTSIDE)
def test_an_id_that_leaves_the_folder_is_refused(index, block_id):
    """Also when the index itself has the ID."""
    path = ROUTE + quote(block_id.encode("utf-8", "surrogatepass"), safe="")
    assert get(path)[0] == 404
    index.blocks[block_id] = {"path": "x", "tokens": 1}
    status, body = get(path)
    assert "outside" not in body.get("content", "")
    if os.name == "nt" or not ("\\" in block_id or ":" in block_id):  # Usual signs on Linux.
        assert status == 404


def test_an_id_is_decoded_once(index):
    for text in ("..%2fsecret", "%2e%2e%2fsecret"):
        status, body = get(ROUTE + quote(text, safe=""))
        assert (status, body["error"]) == (404, "block_not_found")
        index.blocks[text] = {"path": "x", "tokens": 1}
        status, body = get(ROUTE + quote(text, safe=""))
        assert (status, body["block_id"], body["content"]) == (200, text, "")


# The journal


@pytest.fixture
def journal(tmp_path, monkeypatch):
    folder = tmp_path / "companion"
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(folder))
    monkeypatch.delenv("TOKENPAK_PROXY_KEY", raising=False)
    return folder / "journal.db"


ROUTES = ["/tpk/v1/journal/sessions", "/tpk/v1/journal/session-1"]


def rows(body):
    return body["sessions"] if "sessions" in body else body["entries"]


@pytest.mark.parametrize("path", ROUTES)
def test_a_get_makes_no_journal(journal, path):
    status, body = get(path)
    assert (status, rows(body)) == (200, [])
    assert not journal.exists()


@pytest.mark.parametrize("path", ROUTES)
def test_a_get_does_not_change_the_journal(journal, path, monkeypatch):
    store = JournalStore(journal)
    store.start_session("session-1", project_dir="p")
    store.add_entry("session-1", "user", "Grüße")

    def refused(*_args, **_kwargs):
        raise AssertionError("the route opened the journal for writing")

    monkeypatch.setattr(app_endpoints, "_get_journal_store", refused)
    status, body = get(path)
    assert status == 200 and len(rows(body)) == 1
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        JournalStore(journal, read_only=True).add_entry("session-1", "user", "x")


@pytest.mark.parametrize("path", ROUTES)
def test_a_get_works_while_another_program_writes(journal, path):
    JournalStore(journal).add_entry("session-1", "user", "before")
    with closing(sqlite3.connect(journal, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("DELETE FROM entries")
        status, body = get(path)
        writer.execute("ROLLBACK")
    assert status == 200 and len(rows(body)) == (path == ROUTES[1])


def test_a_waiting_line_does_not_stop_a_get(journal):
    """The line of the prompt hook goes in when no other program writes."""
    JournalStore(journal).add_entry("session-1", "user", "before")
    _sqlite.queue_pre_send_event(
        journal.parent,
        session_id="session-1",
        timestamp=time.time(),
        date="2026-01-01",
        entry_type="auto",
        content="waiting",
        metadata_json="{}",
        tokens_est=1,
        cost_est=0.0,
    )
    with closing(sqlite3.connect(journal, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        status, body = get(ROUTES[1])
        assert time.monotonic() - started < 4  # A tool waits 5 seconds for the answer.
        writer.execute("ROLLBACK")
    assert (status, [row["content"] for row in rows(body)]) == (200, ["before"])
    assert {row["content"] for row in rows(get(ROUTES[1])[1])} == {"before", "waiting"}


@pytest.mark.parametrize("path", ROUTES)
def test_a_get_reads_an_empty_database(journal, path):
    """Another program made the file, but no table yet."""
    journal.parent.mkdir(parents=True)
    journal.touch()
    status, body = get(path)
    assert (status, rows(body)) == (200, [])


def test_a_damaged_journal_gives_an_error(journal):
    journal.parent.mkdir(parents=True)
    journal.write_bytes(b"no database " * 1000)
    status, body = get(ROUTES[0])
    assert (status, body["error"]) == (500, "journal_unavailable")

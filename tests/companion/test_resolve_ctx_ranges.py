# SPDX-License-Identifier: Apache-2.0
"""The tool ``resolve_ctx`` reads a large shared object in parts."""

from __future__ import annotations

import base64
import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from tests.companion.test_mcp_tools import _make_state
from tokenpak import _paths
from tokenpak.companion.mcp import server
from tokenpak.companion.mcp.tools import TOOLS, _handle_resolve_ctx
from tokenpak.context.store import ContextStore

MAX = 16_384


@pytest.fixture
def store(tmp_path, monkeypatch) -> ContextStore:
    monkeypatch.setenv("TOKENPAK_CTX_STORE", str(tmp_path / "ctx.db"))
    return ContextStore(tmp_path / "ctx.db")


@pytest.fixture
def read(tmp_path):
    def call(digest, session="worker-a", **args):
        state = _make_state(tmp_path, session_id=session)
        return json.loads(_handle_resolve_ctx(state, {"sha256": digest, **args}))

    return call


def put(store: ContextStore, data: bytes, **options) -> str:
    return store.put(data, writer="planner", recipients=["worker-a"], **options).sha256


def content(answer) -> bytes:
    if answer["encoding"] == "base64":
        return base64.b64decode(answer["content"], validate=True)
    return answer["content"].encode("utf-8")


def all_parts(read, digest, **args) -> list[dict]:
    parts, offset = [], 0
    while offset is not None:
        parts.append(read(digest, offset=offset, **args))
        assert parts[-1]["offset"] == offset and len(parts) < 400
        assert parts[-1]["bytes"] == len(content(parts[-1])) > 0
        assert parts[-1]["eof"] is (parts[-1]["next_offset"] is None)
        offset = parts[-1]["next_offset"]
    return parts


def test_without_a_range_nothing_changes(store, read):
    digest = put(store, b"a\r\nb")
    expected = {"sha256": digest, "bytes": 4, "encoding": "utf-8", "content": "a\r\nb"}
    assert read(digest) == read(digest, max_bytes=4, offset=None, length=None) == expected
    binary = put(store, b"\xff\x00")
    assert read(binary) == {"sha256": binary, "bytes": 2, "encoding": "base64", "content": "/wA="}
    large = put(store, b"x" * (MAX + 1))
    assert read(large)["error"] == "exceeds_max_bytes"
    assert read(large, max_bytes=MAX + 1)["bytes"] == MAX + 1


@pytest.mark.parametrize(
    "data",
    [
        b"line\r\n" * 10_000,
        "Grüße 東京 🚀\n".encode() * 2_000,
        bytes(range(256)) * 200,
        b"text\n" * 3_000 + b"\xff\xfe" + b"text\n" * 3_000,
        "é".encode() * 10 + b"\xc3",
        b"\x00\x1b\x7f" * 6_000,
        b"x" * MAX,
        b"x" * (MAX + 1),
    ],
    ids=["crlf", "not-ascii", "binary", "mixed", "cut", "control", "one-part", "two-parts"],
)
@pytest.mark.parametrize("length", [MAX, 997, None])
def test_all_parts_are_the_exact_object(store, read, data, length):
    parts = all_parts(read, put(store, data), **({"length": length} if length else {}))
    assert b"".join(map(content, parts)) == data
    assert {part["total_bytes"] for part in parts} == {len(data)}
    assert all(part["bytes"] <= (length or MAX) for part in parts)


def test_text_stays_text(store, read):
    """Text is much shorter for a model than base64."""
    parts = all_parts(read, put(store, "東京 ".encode() * 5_000), length=1_000)
    assert {part["encoding"] for part in parts} == {"utf-8"}
    assert {part["bytes"] for part in parts[:-1]} <= {998, 999, 1_000}


def test_parts_shorter_than_a_character(store, read):
    data = "é🚀a".encode()
    for length in (1, 2, 3, 4):
        parts = all_parts(read, put(store, data), length=length)
        assert b"".join(map(content, parts)) == data


def test_the_end_and_after_it(store, read):
    digest = put(store, b"0123456789")
    assert read(digest, offset=8, length=5)["content"] == "89"
    middle = read(digest, offset=3, length=4)
    assert (middle["content"], middle["next_offset"], middle["eof"]) == ("3456", 7, False)
    end = read(digest, offset=10)
    assert (end["content"], end["bytes"], end["next_offset"], end["eof"]) == ("", 0, None, True)
    for offset in (11, 10**6, 2**63 - 1, 2**63, 10**400):
        assert read(digest, offset=offset)["error"] == "invalid_range"
    assert read(digest, offset=0, max_bytes=4)["bytes"] == 4  # The smaller one counts.
    empty = read(put(store, b""), offset=0)
    assert (empty["total_bytes"], empty["eof"], empty["content"]) == (0, True, "")


@pytest.mark.parametrize("value", [-1, True, False, 1.0, "5", [], {}, float("nan"), float("inf")])
@pytest.mark.parametrize("key", ["offset", "length"])
def test_a_wrong_range_is_refused(store, read, key, value):
    answer = read(put(store, b"body"), **{key: value})
    assert (answer["error"], "content" in answer) == ("invalid_range", False)


@pytest.mark.parametrize("length", [0, MAX + 1, 10**400])
def test_a_wrong_length_is_refused(store, read, length):
    assert read(put(store, b"body"), length=length)["error"] == "invalid_range"


def test_who_must_not_read_learns_nothing(store, read, monkeypatch, tmp_path):
    """The same answer for each object, with any offset, and without a store."""
    digest = put(store, b"secret text")
    expected = {
        "error": "not_resolvable",
        "detail": "not_resolvable: artifact unavailable or unauthorized",
    }
    for args in ({"offset": 0}, {"offset": 2**63 - 1}, {"length": 4}, {}):
        assert read(digest, "worker-b", **args) == read("a" * 64, "worker-b", **args) == expected
    with monkeypatch.context() as patch:
        patch.setenv("TOKENPAK_CTX_STORE", str(tmp_path / "none.db"))
        assert read(digest, "worker-b") == read(digest, "worker-b", offset=0) == expected
        none = read(digest, "worker-b", offset=2**63)
    assert none == read(digest, "worker-b", offset=2**63) and none["error"] == "invalid_range"
    assert read(digest, "", offset=0)["error"] == "session_unavailable"
    assert read(digest, offset=0, recipient="worker-a")["error"] == "invalid_recipient"
    assert read(digest, offset=0, store_path="x")["error"] == "invalid_store_path"


def test_the_permission_ends_between_two_parts(store, read):
    digest = put(store, b"x" * 100)
    following = read(digest, offset=0, length=10)["next_offset"]
    store.revoke(digest, writer="planner")
    assert read(digest, offset=following)["error"] == "not_resolvable"
    gone = put(store, b"y" * 100, ttl_s=1, now=time.time() - 10)
    assert read(gone, offset=0)["error"] == "not_resolvable"


def test_damage_outside_the_part(store, read):
    digest = put(store, b"x" * 40_000)
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("UPDATE ctx_objects SET body=?", (b"x" * 39_999 + b"y",))
    answer = read(digest, offset=0, length=10)
    assert (answer["error"], "content" in answer) == ("hash_mismatch", False)


# ── Where the store is ───────────────────────────────────────────────────────


@pytest.fixture
def homes(tmp_path, monkeypatch) -> tuple[Path, Path, Path]:
    """The two default homes and one of the operator. None has a store."""
    monkeypatch.delenv("TOKENPAK_CTX_STORE", raising=False)
    monkeypatch.delenv(_paths.ENV_VAR, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    new, old = tmp_path / _paths.CANONICAL_DIRNAME, tmp_path / _paths.LEGACY_DIRNAME
    for folder in (new, old, tmp_path / "chosen"):
        folder.mkdir()
    (new / "config.json").write_text("{}")  # This home holds state.
    return new, old, tmp_path / "chosen"


def test_a_store_in_the_old_home_is_found(homes, read):
    new, old, _ = homes
    digest = put(ContextStore(old / "ctx_store.db"), b"old")
    assert read(digest)["content"] == read(digest, offset=0)["content"] == "old"
    newer = put(ContextStore(new / "ctx_store.db"), b"new")
    assert read(newer)["content"] == "new"
    assert read(digest)["error"] == "not_resolvable"


def test_the_active_home_comes_first(homes, read):
    """The old home is active, because only it has a ``config.json``."""
    new, old, _ = homes
    (new / "config.json").rename(old / "config.json")
    newer = put(ContextStore(new / "ctx_store.db"), b"new")
    assert read(newer)["content"] == "new"
    older = put(ContextStore(old / "ctx_store.db"), b"old")
    assert read(older)["content"] == read(older, offset=0)["content"] == "old"
    assert read(newer)["error"] == "not_resolvable"


def test_a_chosen_home_counts_alone(homes, read, monkeypatch):
    new, old, chosen = homes
    digests = [put(ContextStore(home / "ctx_store.db"), b"body") for home in (new, old)]
    before = {path: path.read_bytes() for home in (new, old) for path in home.iterdir()}
    monkeypatch.setenv(_paths.ENV_VAR, str(chosen))
    assert [read(digest)["error"] for digest in digests] == ["not_resolvable"] * 2
    assert {path: path.read_bytes() for path in before} == before
    assert list(chosen.iterdir()) == []


def test_a_lookup_creates_no_store(homes, read, monkeypatch, tmp_path):
    for args in ({}, {"offset": 0}):
        assert read("a" * 64, **args)["error"] == "not_resolvable"
    monkeypatch.setenv("TOKENPAK_CTX_STORE", str(tmp_path / "none" / "ctx.db"))
    assert read("a" * 64, offset=0)["error"] == "not_resolvable"
    assert not list(tmp_path.rglob("ctx*"))


@pytest.mark.parametrize("line", ["1" * 5_000, "[" * 100_000, "[1]", "5", "null", '"x"'])
def test_a_wrong_line_does_not_end_the_server(monkeypatch, capsys, line):
    ask = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
    in_a_call = f'{{"id": 6, "method": "tools/call", "params": {{"arguments": {{"a": {line}}}}}}}'
    lines = [line, in_a_call, ask] if len(line) > 9 else [line, ask]
    monkeypatch.setattr(sys, "stdin", lines)
    server.main()
    out, err = capsys.readouterr()
    assert [json.loads(answer)["id"] for answer in out.splitlines()] == [7]
    assert err.count("JSON parse error") == len(lines) - 1 and line not in err


def test_the_description_says_how_to_read_a_large_object():
    tool = {tool.name: tool for tool in TOOLS}["resolve_ctx"]
    assert "offset 0" in tool.description and "next_offset" in tool.description
    assert tool.input_schema["required"] == ["sha256"]
    # A default would make clients send a range with each call.
    assert not any(
        "default" in tool.input_schema["properties"][key] for key in ("offset", "length")
    )

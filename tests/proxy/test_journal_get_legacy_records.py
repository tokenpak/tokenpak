# SPDX-License-Identifier: Apache-2.0
"""Exercise legacy journal records through the proxy's GET dispatcher."""

import json
import sqlite3
import sys
from contextlib import closing
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from tests.json_strict import loads_strict
from tests.proxy.test_app_endpoint_dispatch import _fake_handler
from tokenpak.companion.journal.store import JournalStore
from tokenpak.companion.mcp import tools as mcp_tools
from tokenpak.proxy import app_endpoints, server

PATH = "/tpk/v1/journal/session"


def _get(path=PATH):
    handler = _fake_handler(path)
    server._ProxyHandler.do_GET(handler)
    body = handler.wfile.getvalue()
    return handler._status, loads_strict(body.decode("utf-8")), body


@pytest.fixture
def journal(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path))
    path = tmp_path / "journal.db"
    store = JournalStore(path)
    store.start_session("session", project_dir="project")
    return store, path


def _insert(path, *, metadata="{}", content="entry", entry_type="user", timestamp=2, as_text=False):
    content_sql = "CAST(? AS TEXT)" if as_text else "?"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            f"""INSERT INTO entries (session_id, timestamp, entry_type, content, metadata_json)
                VALUES ('session', ?, {content_sql}, {content_sql}, ?)""",
            (timestamp, entry_type, content, metadata),
        )


def _entry(timestamp=2, content="entry", entry_type="user", metadata=None):
    return {
        "timestamp": float(timestamp),
        "type": entry_type,
        "content": content,
        "metadata": {} if metadata is None else metadata,
    }


@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), float("-inf")], ids=["nan", "inf", "-inf"]
)
@pytest.mark.parametrize("nested", [False, True], ids=["field", "nested"])
def test_nonfinite_metadata(journal, value, nested):
    store, _ = journal
    store.add_entry("session", "user", "entry", {"value": [{"nested": value}] if nested else value})
    status, payload, _ = _get()
    assert (status, payload.get("error")) == (200, None), payload
    (entry,) = payload["entries"]
    assert entry == {**_entry(entry["timestamp"]), "unavailable": {"metadata": "not_finite"}}


@pytest.mark.parametrize(
    "metadata",
    [{"value": "\ud800"}, {"\ud800": "value"}, {"list": ["\ud800"]}, {"list": [{"\ud800": 0}]}],
    ids=["value", "key", "nested-value", "nested-key"],
)
def test_surrogate_metadata(journal, metadata):
    store, _ = journal
    store.add_entry("session", "user", "entry", metadata)
    status, payload, _ = _get()
    assert (status, payload.get("error")) == (200, None), payload
    (entry,) = payload["entries"]
    assert entry == {**_entry(entry["timestamp"]), "unavailable": {"metadata": "invalid_text"}}


@pytest.mark.parametrize(
    "raw,reason",
    [
        pytest.param('{"cut":', "not_json", id="cut-off"),
        pytest.param("", "not_json", id="empty"),
        pytest.param(b'{"value":"\xff"}', "not_json", id="invalid-metadata-bytes"),
        pytest.param("null", "not_object", id="null"),
        pytest.param("[]", "not_object", id="list"),
        pytest.param("123", "not_object", id="number"),
        pytest.param('"value"', "not_object", id="string"),
        pytest.param("true", "not_object", id="boolean"),
        pytest.param("NaN", "not_finite", id="root-nan"),
        pytest.param("Infinity", "not_finite", id="root-inf"),
        pytest.param("-Infinity", "not_finite", id="root-negative-inf"),
        pytest.param('"\\ud800"', "invalid_text", id="root-surrogate"),
        pytest.param('{"number":1e10000}', "not_finite", id="float-overflow"),
        pytest.param('{"number":' + "9" * 5000 + "}", "not_json", id="integer-over-decoder-limit"),
        pytest.param(
            '{"x":' + "[" * 100_000 + "0" + "]" * 100_000 + "}", "too_deep", id="decode-depth"
        ),
    ],
)
def test_invalid_raw_metadata(journal, raw, reason):
    _, path = journal
    _insert(path, metadata=raw)
    status, payload, _ = _get()
    assert (status, payload) == (
        200,
        {"session_id": "session", "entries": [{**_entry(), "unavailable": {"metadata": reason}}]},
    )


@pytest.mark.parametrize("field", ["content", "entry_type"])
@pytest.mark.parametrize(
    "raw",
    [b"\xff", b"\xed\xa0\x80"],
    ids=["invalid-text", "surrogate-text"],
)
def test_invalid_entry_text(journal, field, raw):
    _, path = journal
    _insert(path, as_text=True, **{field: raw})
    status, payload, _ = _get()
    expected = _entry(**{field: ""})
    assert (status, payload) == (
        200,
        {
            "session_id": "session",
            "entries": [{**expected, "unavailable": {field: "invalid_text"}}],
        },
    )


@pytest.mark.parametrize("field", ["content", "entry_type"])
@pytest.mark.parametrize(
    "raw", ["café".encode(), b"", b"\xff"], ids=["valid-utf8", "empty", "invalid-utf8"]
)
def test_entry_blob(journal, field, raw):
    _, path = journal
    _insert(path, timestamp=3, metadata='{"keep":true}', **{field: raw})
    status, payload, _ = _get()
    expected = _entry(3, metadata={"keep": True}, **{field: ""})
    assert (status, payload) == (
        200,
        {
            "session_id": "session",
            "entries": [{**expected, "unavailable": {field: "invalid_text"}}],
        },
    )


@pytest.mark.parametrize("field", ["content", "entry_type"])
@pytest.mark.parametrize("value", ["café", ""], ids=["non-ascii", "empty"])
def test_entry_text(journal, field, value):
    _, path = journal
    _insert(path, **{field: value})
    status, payload, _ = _get()
    assert (status, payload) == (
        200,
        {"session_id": "session", "entries": [_entry(**{field: value})]},
    )


def test_metadata_at_first_unrenderable_depth(journal, monkeypatch):
    _, path = journal
    metadata = {"x": 0}
    original_get = app_endpoints._handle_journal_get
    # Use the standard library's Python encoder to exercise its call-depth
    # boundary on interpreters whose C encoder has an independent stack limit.
    monkeypatch.setattr(json.encoder, "c_make_encoder", None)

    def probe(handler, session_id, qs):
        app_endpoints._send_json(
            handler, 200, {"session_id": session_id, "entries": [_entry(metadata=metadata)]}
        )
        # The probe tests encoding. Keep its successful body shallow so
        # decoding it in the harness cannot limit the candidate depth.
        handler.wfile.seek(0)
        handler.wfile.truncate()
        handler.wfile.write(b"{}")

    # Find the first depth rejected by the actual full response serializer at
    # the production handler's stack depth, independently of the entry check.
    monkeypatch.setattr(app_endpoints, "_handle_journal_get", probe)
    lower, upper = 0, sys.getrecursionlimit()
    while lower < upper:
        depth = (lower + upper) // 2
        value = 0
        for _ in range(depth):
            value = [value]
        metadata = {"x": value}
        status, payload, _ = _get()
        if status == 500:
            assert payload == {
                "error": "app_endpoint_dispatch_failed",
                "detail": "RecursionError",
            }
            upper = depth
        else:
            assert status == 200
            lower = depth + 1
    assert lower < sys.getrecursionlimit(), "full response accepted every candidate depth"

    monkeypatch.setattr(app_endpoints, "_handle_journal_get", original_get)
    _insert(path, metadata='{"x":' + "[" * lower + "0" + "]" * lower + "}")
    status, payload, _ = _get()
    assert (status, payload) == (
        200,
        {
            "session_id": "session",
            "entries": [{**_entry(), "unavailable": {"metadata": "too_deep"}}],
        },
    )


def test_mixed_session_keeps_order_filter_and_limit(journal, monkeypatch):
    _, path = journal
    _insert(path, timestamp=4, entry_type="auto", content="filtered")
    _insert(path, timestamp=3, content="newest user")
    _insert(path, timestamp=2, content="bad metadata", metadata="{")
    _insert(path, timestamp=1, content="oldest user")

    status, payload, _ = _get(PATH + "?limit=3&entry_type=user")
    expected = [
        _entry(3, "newest user"),
        {**_entry(2, "bad metadata"), "unavailable": {"metadata": "not_json"}},
        _entry(1, "oldest user"),
    ]
    assert (status, payload) == (200, {"session_id": "session", "entries": expected})
    status, payload, _ = _get(PATH + "?limit=2&entry_type=user")
    assert (status, payload) == (200, {"session_id": "session", "entries": expected[:2]})
    status, payload, _ = _get("/tpk/v1/journal/sessions")
    assert status == 200
    assert payload["sessions"][0]["entry_count"] == 4

    def proxy_get(path, params=None):
        status, payload, _ = _get(f"{path}?{urlencode(params or {})}")
        return status, payload

    monkeypatch.setattr(mcp_tools, "_proxy_get", proxy_get)
    state = SimpleNamespace(session_id="session")
    output = mcp_tools._handle_journal_read(state, {"entry_type": "user", "limit": 3})
    assert loads_strict(output) == {"session_id": "session", "entries": expected}

    def proxy_capsule(path, params=None):
        if path.startswith("/tpk/v1/capsules/"):
            return 200, {"content": "capsule"}
        return proxy_get(path, params)

    monkeypatch.setattr(mcp_tools, "_proxy_get", proxy_capsule)
    output = mcp_tools._handle_load_capsule(
        state, {"session_id": "session", "include_journal": True}
    )
    journal_section = output.split("[Journal: session]\n", 1)[1].splitlines()[0]
    assert loads_strict(journal_section)["entries"][2] == expected[1]


def test_valid_session_preserves_response_bytes(journal):
    store, path = journal
    metadata = {"nested": {"items": [[], {}, True, False, None, "é"]}, "large": 10**400, "": 1}
    store.add_entry("session", "user", "café", metadata)
    store.add_entry("session", "auto", "empty")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE entries SET timestamp = CASE entry_type WHEN 'user' THEN 2 ELSE 1 END")
    expected = {
        "session_id": "session",
        "entries": [_entry(2, "café", metadata=metadata), _entry(1, "empty", "auto")],
    }
    status, payload, body = _get()
    assert (status, payload) == (200, expected)
    assert body == json.dumps(expected, allow_nan=False, ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize("open_error", [False, True], ids=["query", "open"])
def test_store_errors_still_return_500(journal, monkeypatch, open_error):
    store, path = journal
    if open_error:
        monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(path))
    else:
        monkeypatch.setattr(app_endpoints, "_get_journal_store", lambda: store)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("DROP TABLE entries")
    status, payload, _ = _get()
    assert (status, payload["error"]) == (500, "journal_unavailable")

import hashlib
import http.client
import json
import sqlite3
import uuid
from contextlib import closing

import pytest

from tokenpak.proxy import config, router
from tokenpak.proxy.server import ProxyServer

pytestmark = pytest.mark.needs_proxy

SHARED_SYSTEM = "You are a test assistant. " * 12


def test_proxy_persists_cache_invalidation_on_legacy_db(tmp_path, monkeypatch, stub_upstream):
    db_path = tmp_path / "monitor.db"
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_DB", str(db_path))
    monkeypatch.setenv("TOKENPAK_CAPSULE_BUILDER", "0")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.setattr(config, "MONITOR_DB", db_path)
    monkeypatch.setitem(
        router.PROVIDER_URLS, "anthropic", f"http://127.0.0.1:{stub_upstream.server_port}"
    )

    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("""
            CREATE TABLE requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                model TEXT NOT NULL,
                request_type TEXT,
                input_tokens INTEGER, output_tokens INTEGER,
                estimated_cost REAL, latency_ms INTEGER, status_code INTEGER,
                endpoint TEXT, compilation_mode TEXT, protected_tokens INTEGER,
                compressed_tokens INTEGER, injected_tokens INTEGER DEFAULT 0,
                injected_sources TEXT DEFAULT '', cache_read_tokens INTEGER DEFAULT 0,
                cache_creation_tokens INTEGER DEFAULT 0, would_have_saved INTEGER DEFAULT 0
            )
        """)
        conn.execute(
            "INSERT INTO requests (timestamp, model) VALUES ('2020-01-01T00:00:00', 'legacy-model')"
        )

    session_id = uuid.uuid4().hex
    proxy = ProxyServer(
        port=0, compilation_mode="hybrid", intercept_hosts=router.INTERCEPT_HOSTS | {"127.0.0.1"}
    )
    proxy.start(blocking=False)
    try:
        # A shared opening keeps both requests on one tracking key
        # (session, model, system prefix); only the tail changes.
        for system in (SHARED_SYSTEM + "before", SHARED_SYSTEM + "after"):
            payload = json.dumps(
                {
                    "model": "claude-sonnet-4-6",
                    "max_tokens": 32,
                    "system": system,
                    "messages": [{"role": "user", "content": "hello"}],
                }
            )
            with closing(
                http.client.HTTPConnection("127.0.0.1", proxy._server.server_port, timeout=10)
            ) as conn:
                conn.request(
                    "POST",
                    "/v1/messages",
                    payload,
                    {
                        "Content-Type": "application/json",
                        "x-api-key": "test-key",
                        "anthropic-version": "2023-06-01",
                        "X-Claude-Code-Session-Id": session_id,
                    },
                )
                response = conn.getresponse()
                body = response.read()
                assert response.status == 200, body
    finally:
        proxy.stop()

    assert stub_upstream.request_count == 2
    event_query = (
        "SELECT session_id, event_type, before_value, after_value FROM cache_invalidator_events"
    )
    legacy_query = "SELECT timestamp, model FROM requests WHERE id = 1"
    with closing(sqlite3.connect(db_path)) as conn:
        events = conn.execute(event_query).fetchall()
        assert [row[:2] for row in events] == [(session_id, "system_changed")]
        before, after = (json.loads(value) for value in events[0][2:])
        for value, text in ((before, SHARED_SYSTEM + "before"), (after, SHARED_SYSTEM + "after")):
            raw = json.dumps(text).encode()
            assert value == {
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
                "tokens_est": (len(raw) + 3) // 4,
                "blocks": None,
                "changed_block_index": None,
            }
        assert "before" not in events[0][2] and "after" not in events[0][3]
        legacy = conn.execute(legacy_query).fetchall()
        assert legacy == [("2020-01-01T00:00:00", "legacy-model")]
        indexes = conn.execute("PRAGMA index_list(cache_invalidator_events)").fetchall()
        assert {row[1] for row in indexes} == {"idx_cie_session", "idx_cie_ts"}

    restarted = ProxyServer(port=0, compilation_mode="hybrid")
    restarted.start(blocking=False)
    restarted.stop()
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute(event_query).fetchall() == events
        assert conn.execute(legacy_query).fetchall() == legacy

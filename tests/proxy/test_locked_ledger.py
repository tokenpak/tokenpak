# SPDX-License-Identifier: Apache-2.0
"""A proxy that starts while ``tokenpak cleanup`` rewrites the ledger."""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from tokenpak import _paths
from tokenpak.core.runtime._cleanup_plan import _maintenance_lock
from tokenpak.proxy import monitor, server


def make_ledger(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    monitor.Monitor(path)
    assert monitor._stop_db_write_queue(timeout=5)
    return path


def rows(path: Path) -> int:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT count(*) FROM requests").fetchone()[0]


def wait_for(found) -> bool:
    end = time.monotonic() + 15
    while not found() and time.monotonic() < end:
        time.sleep(0.02)
    return bool(found())


def retries() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == "tokenpak-ledger-retry"]


def test_a_proxy_records_as_soon_as_the_ledger_is_free(
    forwarding_proxy, tmp_path, monkeypatch, caplog
):
    path = make_ledger(tmp_path / "monitor.db")
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(path))
    monkeypatch.setattr(server, "_LEDGER_RETRY_S", 0.01)
    with _maintenance_lock(path):
        proxy = forwarding_proxy()
        assert proxy.monitor is None
        assert "does not record requests until this works" in caplog.text
        proxy._connection_pool._make_client = lambda: httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))
        )
        proxy.start(blocking=False)

        def ask() -> int:
            url = f"http://127.0.0.1:{proxy.port}/v1/messages"
            body = {"model": "claude-sonnet-4-6", "max_tokens": 5, "messages": []}
            return httpx.post(url, json=body, headers={"x-api-key": "k"}, timeout=20).status_code

        try:
            assert ask() == 200
            assert len(retries()) == 1
        except BaseException:
            proxy.stop()
            raise
    try:
        assert wait_for(lambda: proxy.monitor is not None)
        assert wait_for(lambda: not retries())
        assert rows(path) == 0
        assert ask() == 200 and wait_for(lambda: rows(path) == 1)
    finally:
        proxy.stop()
        monitor._stop_db_write_queue(timeout=3)


def test_no_request_waits_while_the_ledger_is_opened(forwarding_proxy, monkeypatch):
    opening, free = threading.Event(), threading.Event()

    def locked(path):
        if threading.current_thread().name == "tokenpak-ledger-retry":
            opening.set()
            free.wait(20)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(server, "_DbMonitor", locked)
    monkeypatch.setattr(server, "_LEDGER_RETRY_S", 0.01)
    proxy = forwarding_proxy()
    proxy._connection_pool._make_client = lambda: httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    )
    proxy.start(blocking=False)
    try:
        assert opening.wait(10)
        url = f"http://127.0.0.1:{proxy.port}/v1/messages"
        body = {"model": "claude-sonnet-4-6", "max_tokens": 5, "messages": []}
        assert httpx.post(url, json=body, headers={"x-api-key": "k"}, timeout=5).status_code == 200
        assert not free.is_set()
    finally:
        free.set()
        proxy.stop()


def test_a_stop_ends_the_retry(forwarding_proxy, monkeypatch):
    def locked(path):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(server, "_DbMonitor", locked)
    monkeypatch.setattr(server, "_LEDGER_RETRY_S", 0.01)
    proxy = forwarding_proxy()
    proxy.start(blocking=False)
    assert len(retries()) == 1
    proxy.stop()
    assert wait_for(lambda: not retries())


def test_a_ledger_that_opens_after_the_stop_is_not_used(forwarding_proxy, monkeypatch, caplog):
    tries = []

    def opens_late(path):
        tries.append(path)
        if len(tries) == 1:
            raise sqlite3.OperationalError("database is locked")
        proxy.stop()
        return object()

    monkeypatch.setattr(server, "_DbMonitor", opens_late)
    monkeypatch.setattr(server, "_LEDGER_RETRY_S", 0.01)
    proxy = forwarding_proxy()
    proxy.start(blocking=False)
    assert wait_for(lambda: not retries())
    assert proxy.monitor is None and "records requests again" not in caplog.text


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    config = tmp_path / "config.json"
    config.write_text('{"spend_guard": {"enabled": false}}')
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))


@pytest.mark.parametrize("mode", ["read", "write"])
def test_an_older_ledger_does_not_take_the_place_of_a_locked_one(tmp_path, monkeypatch, mode):
    for name in ("TOKENPAK_HOME", "TOKENPAK_DB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = make_ledger(tmp_path / ".tpk" / "monitor.db")
    old = make_ledger(tmp_path / ".tokenpak" / "monitor.db")
    with _maintenance_lock(path):
        assert _paths.monitor_db(mode) == path
    path.write_bytes(b"no database" * 50)
    assert _paths.monitor_db("read") == old

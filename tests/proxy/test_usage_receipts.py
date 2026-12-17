# SPDX-License-Identifier: Apache-2.0
"""Observe ingest through the actual handler, its compatibility API and JSONL."""

import http.client
import io
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from tokenpak.proxy._usage_ingest import _read_usage, _save_usage
from tokenpak.proxy.routes import ProxyRoutesMixin
from tokenpak.proxy.server import _ProxyHandler
from tokenpak.vault import _entries

DAY = "2026-03-04"
EVENT = {
    "model": "café 東京",
    "tokens": 25,
    "cost": 0.125,
    "timestamp": DAY + "T18:11:09Z",
    "extra": {"cache_tokens": 10, "labels": ["文", True]},
}


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_ENTRIES_DIR", raising=False)
    return SimpleNamespace(
        _session_lock=threading.Lock(),
        session={"ingest_entries": 0},
        shutdown=SimpleNamespace(is_shutting_down=False),
    )


def _rows(folder):
    return [json.loads(line) for line in (folder / f"{DAY}.jsonl").read_bytes().splitlines()]


def test_receipts_round_trip_through_the_actual_proxy(state, tmp_path):
    with ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler) as server:
        server.proxy_server = state
        runner = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        runner.start()

        def post(path, value, expected=200):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                raw = (
                    value
                    if isinstance(value, bytes)
                    else json.dumps(value, ensure_ascii=False).encode()
                )
                conn.request("POST", path, raw, {"Content-Type": "application/json"})
                response = conn.getresponse()
                assert response.status == expected
                assert response.getheader("Content-Type").startswith("application/json")
                return json.loads(response.read())
            finally:
                conn.close()

        try:
            assert post("/ingest", {"events": []}) == {"status": "ok", "ids": []}
            assert "error" in post("/ingest", b"{", 400)
            assert "error" in post("/ingest", b"\xff", 400)
            assert not (tmp_path / "entries").exists()
            one = post("/ingest", dict(EVENT, id="client-supplied"))
            assert one == {"status": "ok", "ids": ["client-supplied"]}
            two = post("/ingest/batch", [EVENT, EVENT])
            three = post("/ingest/batch?local=true", {"events": [EVENT]})
            four = post("/ingest", {"events": [EVENT]})
            rejected = post("/ingest/batch", [EVENT, dict(EVENT, tokens=-1)], 422)
            assert rejected["failed_index"] == 1
        finally:
            server.shutdown()
            runner.join(5)
            assert not runner.is_alive()
    ids = one["ids"] + two["ids"] + three["ids"] + four["ids"]
    stored = _rows(tmp_path / "entries")
    assert [entry["id"] for entry in stored] == ids
    assert len(set(ids)) == state.session["ingest_entries"] == 5
    for entry in stored:
        assert {k: entry[k] for k in EVENT} == EVENT


@pytest.mark.parametrize(
    "size,raw,status",
    [
        ("bad", b"", 400),
        ("-1", b"", 400),
        ("0", b"", 400),
        ("5", b"{}", 400),
        (str(1024 * 1024 + 1), b"", 413),
    ],
)
def test_unreadable_or_oversize_body(state, tmp_path, size, raw, status):
    headers = Message()
    headers["Content-Length"] = size
    assert _read_usage(state, "/ingest", headers, io.BytesIO(raw))[0] == status
    assert not (tmp_path / "entries").exists()


@pytest.mark.parametrize(
    "value",
    [None, [], [EVENT] * 1001, {}, {"events": []}, {"events": None}, dict(EVENT, events=[EVENT])],
)
def test_batch_shapes_are_checked_before_writing(state, tmp_path, value):
    assert _save_usage(state, "/ingest/batch", value)[0] == 400
    assert not (tmp_path / "entries").exists()


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        [],
        "text",
        {"tokens": 0, "cost": 0},
        *[dict(EVENT, model=value) for value in (False, None, " ", "\ud800", [])],
        *[dict(EVENT, tokens=value) for value in (None, True, -1, 1.5, "1", 10**400)],
        *[
            dict(EVENT, cost=value)
            for value in (None, True, -1, "1", float("inf"), float("nan"), 10**400)
        ],
        *[dict(EVENT, id=value) for value in (None, 2, "  ")],
        dict(EVENT, timestamp=0),
        dict(EVENT, timestamp="invalid"),
        dict(EVENT, extra=[]),
        dict(EVENT, agent={}),
        dict(EVENT, provider=1),
        dict(EVENT, session_id=False),
        dict(EVENT, extra={"cache_tokens": True}),
        dict(EVENT, extra={"compression_pct": []}),
        dict(EVENT, extra={"compression_ratio": "2"}),
        dict(EVENT, extra={"\ud800": True}),
        dict(EVENT, more=[{"number": float("nan")}]),
        dict(EVENT, more=["\ud800"]),
    ],
)
def test_invalid_tail_never_leaves_a_valid_prefix_on_disk(state, tmp_path, bad):
    status, result = _save_usage(state, "/ingest/batch", [EVENT, bad])
    assert status == 422 and result["failed_index"] == 1
    assert state.session["ingest_entries"] == 0
    assert not (tmp_path / "entries").exists()


def test_legacy_routes_share_the_counter_and_destination(state, tmp_path):
    class Legacy(ProxyRoutesMixin):
        _ps = state
        headers = Message()

        def _send_json(self, data, *, status=200):
            assert status == 200
            received.extend(data["ids"])

    received = []
    legacy = Legacy()
    legacy._ingest_single(EVENT)
    legacy._ingest_batch({"events": [EVENT, EVENT]})
    body = json.dumps([EVENT]).encode()
    legacy.rfile = io.BytesIO(body)
    legacy.headers["Content-Length"] = str(len(body))
    legacy._ingest("/ingest/batch")
    assert [entry["id"] for entry in _rows(tmp_path / "entries")] == received
    assert len(received) == state.session["ingest_entries"] == 4


def test_partial_write_does_not_swallow_the_next_receipt(tmp_path):
    folder = tmp_path / "entries"
    complete = dict(EVENT, id="complete")
    confirmed = dict(EVENT, id="confirmed")

    def tear_second_record(entry, stream):
        if entry is complete:
            return _entries.write_line(entry, stream)
        stream.write(b'{"id":"to')
        raise OSError("simulated partial write")

    status, failed = _entries.save([complete, EVENT], folder, tear_second_record)
    assert status == 500 and failed["ids"] == ["complete"] and failed["failed_index"] == 1
    status, saved = _entries.save([confirmed], folder)
    assert status == 200 and saved["ids"] == ["confirmed"]
    lines = next(folder.glob("*.jsonl")).read_bytes().splitlines()
    assert json.loads(lines[0]) == complete
    assert lines[1] == b'{"id":"to'
    assert json.loads(lines[2]) == confirmed


def test_stop_at_unconfirmed_write_and_release_lock(state, tmp_path, monkeypatch):
    written = dict(EVENT, id="written")
    broken = dict(EVENT, timestamp="2026-03-05T01:02:00Z")
    folder = tmp_path / "entries"
    folder.mkdir()
    (folder / "2026-03-05.jsonl").mkdir()
    status, result = _save_usage(state, "/ingest/batch", [written, broken, EVENT])
    assert status == 500 and result["status"] == "partial"
    assert result["ids"] == ["written"] and result["failed_index"] == 1
    assert str(tmp_path) not in str(result)
    assert _rows(folder) == [written]
    assert state.session["ingest_entries"] == 1

    def failed_sync(fd):
        raise OSError("private storage detail")

    with monkeypatch.context() as patch:
        patch.setattr(_entries.os, "fsync", failed_sync)
        status, result = _save_usage(state, "/ingest", EVENT)
        assert status == 500 and result["ids"] == []
        assert "private" not in str(result)
    assert state.session["ingest_entries"] == 1
    assert _save_usage(state, "/ingest", EVENT)[0] == 200
    assert state.session["ingest_entries"] == 2


def test_concurrent_processes_preserve_complete_large_records(state, tmp_path):
    folder = tmp_path / "entries"
    folder.mkdir()
    (folder / f"{DAY}.jsonl").write_bytes(b'{"id":"existing"}')
    child = """
from tokenpak.vault import _entries
import json,sys
event = json.loads(sys.argv[1])
for i in range(6):
    record = dict(event, id=f'{sys.argv[2]}-{i}', note='x'*20000)
    _entries.append(record, _entries.directory())
"""

    def worker(index):
        subprocess.run(
            [sys.executable, "-c", child, json.dumps(EVENT), str(index)], check=True, timeout=40
        )

    with ThreadPoolExecutor(max_workers=3) as executor:
        list(executor.map(worker, range(3)))
    original, *rows = _rows(folder)
    assert original == {"id": "existing"}
    assert len(rows) == 18
    assert {row["id"] for row in rows} == {f"{i}-{j}" for i in range(3) for j in range(6)}
    assert all(row["note"] == "x" * 20000 for row in rows)


def test_lock_open_failure_preserves_existing_records_and_next_writer(state, tmp_path):
    folder = tmp_path / "entries"
    folder.mkdir()
    original = b'{"id":"earlier"}\n'
    logfile = folder / f"{DAY}.jsonl"
    logfile.write_bytes(original)
    blocked = folder / ".ingest.lock"
    blocked.mkdir()
    status, result = _save_usage(state, "/ingest", EVENT)
    assert status == 500 and result["ids"] == []
    assert logfile.read_bytes() == original
    blocked.rmdir()
    assert _save_usage(state, "/ingest", EVENT)[0] == 200
    assert _rows(folder)[0] == {"id": "earlier"}


def test_day_file_symlink_keeps_its_target(state, tmp_path):
    folder = tmp_path / "entries"
    folder.mkdir()
    original = tmp_path / "history"
    original.write_bytes(b'{"id":"earlier"}\n')
    logfile = folder / f"{DAY}.jsonl"
    try:
        logfile.symlink_to(original)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows user cannot create symlinks")
        raise
    status, result = _save_usage(state, "/ingest", EVENT)
    assert status == 200 and logfile.is_symlink()
    assert [entry["id"] for entry in _rows(folder)] == ["earlier", *result["ids"]]
    assert logfile.read_bytes() == original.read_bytes()


def test_full_batch_syncs_once_and_counts_all_receipts(state, tmp_path, monkeypatch):
    calls = []
    original = _entries.os.fsync

    def track(fd):
        calls.append(fd)
        original(fd)

    with monkeypatch.context() as patch:
        patch.setattr(_entries.os, "fsync", track)
        status, result = _save_usage(state, "/ingest/batch", [EVENT] * 1000)
    assert status == 200
    assert len(calls) == 1 and len(set(result["ids"])) == 1000
    assert [row["id"] for row in _rows(tmp_path / "entries")] == result["ids"]
    assert state.session["ingest_entries"] == 1000


def test_sync_failure_withholds_the_entire_unconfirmed_day(state, tmp_path, monkeypatch):
    first = dict(EVENT, id="one")
    next_day = dict(EVENT, timestamp="2026-03-05T12:00:00Z")
    calls = []
    original = _entries.os.fsync

    def fail_second(fd):
        calls.append(fd)
        if len(calls) == 2:
            raise OSError("write failed")
        original(fd)

    with monkeypatch.context() as patch:
        patch.setattr(_entries.os, "fsync", fail_second)
        status, result = _save_usage(state, "/ingest/batch", [first, next_day, next_day, EVENT])
    assert status == 500 and result["status"] == "partial"
    assert result["ids"] == ["one"] and result["failed_index"] == 1
    assert result["unconfirmed"] == 2 and state.session["ingest_entries"] == 1
    assert _rows(tmp_path / "entries") == [first]


def test_recheck_the_tail_after_an_external_append(state, tmp_path):
    folder = tmp_path / "entries"
    assert _save_usage(state, "/ingest", dict(EVENT, id="first"))[0] == 200
    with (folder / f"{DAY}.jsonl").open("ab") as stream:
        stream.write(b'{"id":"external"}')
    assert _save_usage(state, "/ingest", dict(EVENT, id="last"))[0] == 200
    assert [row["id"] for row in _rows(folder)] == ["first", "external", "last"]

# SPDX-License-Identifier: Apache-2.0
"""Observe ingest through the actual handler, its compatibility API and JSONL."""

import http.client
import io
import json
import subprocess
import sys
import threading
import time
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


def _chain(folder):
    """Every directory that holds a day file in ``folder``, outermost first."""
    return [*reversed(folder.parents), folder]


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
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            chunks = iter([b'{"events":', b"[]}"])
            kind = {"Content-Type": "application/json"}
            conn.request("POST", "/ingest", chunks, kind, encode_chunked=True)
            assert conn.getresponse().status == 200
            conn.close()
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
    headers["Content-Type"] = "application/json"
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
    legacy.headers["Content-Type"] = "application/json"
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


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_a_busy_process_does_not_keep_the_lock_from_others(state, tmp_path):
    """``LK_LOCK`` looks once per second, so one process wrote 1,734 entries and the other 1."""
    child = """
import json,sys,time
from tokenpak.vault import _entries
event, end, count = json.loads(sys.argv[1]), time.monotonic() + 3, 0
while time.monotonic() < end:
    _entries.append(event, _entries.directory())
    count += 1
print(count)
"""
    command = [sys.executable, "-c", child, json.dumps(EVENT)]
    runs = [subprocess.Popen(command, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    written = [int(run.communicate(timeout=60)[0]) for run in runs]
    assert min(written) > 5 and sum(written) == len(_rows(tmp_path / "entries"))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_a_lock_that_stays_taken_is_an_error(state, tmp_path, monkeypatch):
    import msvcrt

    monkeypatch.setattr(_entries, "_LOCK_SECONDS", 0.2)
    folder = tmp_path / "entries"
    folder.mkdir()
    with (folder / ".ingest.lock").open("a+b") as other:
        other.seek(0)
        msvcrt.locking(other.fileno(), msvcrt.LK_NBLCK, 1)
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=5) as executor:
            answers = list(executor.map(lambda _: _save_usage(state, "/ingest", EVENT), range(5)))
        # All wait at the same time, not one after the other.
        assert time.monotonic() - started < 0.9
        assert [(status, result["ids"]) for status, result in answers] == [(500, [])] * 5
        other.seek(0)
        msvcrt.locking(other.fileno(), msvcrt.LK_UNLCK, 1)
    assert _save_usage(state, "/ingest", EVENT)[0] == 200


def test_whole_numbers_can_have_a_point(state, tmp_path):
    entry = dict(EVENT, tokens=25.0, extra={"cache_tokens": 10.0})
    assert _save_usage(state, "/ingest", entry)[0] == 200
    (row,) = _rows(tmp_path / "entries")
    assert repr((row["tokens"], row["extra"])) == "(25, {'cache_tokens': 10})"


def test_a_home_of_an_unknown_user_is_a_plain_folder(monkeypatch):
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", "~no-such-user/entries")
    if sys.platform != "win32":  # Windows makes a path beside the own home
        assert str(_entries.directory()) == "~no-such-user/entries"
    assert _entries.directory().name == "entries"
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", "~/entries")
    assert _entries.directory() == _entries.Path.home() / "entries"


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

    directories = []
    with monkeypatch.context() as patch:
        # Directory syncs also call os.fsync on POSIX; count the file syncs alone.
        patch.setattr(_entries, "_sync_directory", directories.append)
        patch.setattr(_entries.os, "fsync", track)
        status, result = _save_usage(state, "/ingest/batch", [EVENT] * 1000)
    assert status == 200
    assert len(calls) == 1 and len(set(result["ids"])) == 1000
    assert directories == _chain(tmp_path / "entries")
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
        # Fail the second file sync on every platform, not a directory sync.
        patch.setattr(_entries, "_sync_directory", lambda folder: None)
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


def _serve(state):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
    server.proxy_server = state
    runner = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    runner.start()
    return server, runner


def _raw_post(port, path, body, headers):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("POST", path, body, {**headers, "Content-Length": str(len(body))})
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


REFUSED = [
    # A cross-origin "simple" request needs no preflight, so the Origin header decides.
    ({"Content-Type": "text/plain;charset=UTF-8", "Origin": "https://evil.example"}, 403),
    ({"Content-Type": "application/json", "Origin": "https://evil.example"}, 403),
    ({"Content-Type": "application/json", "Origin": "null"}, 403),
    ({"Content-Type": "application/json", "Origin": ""}, 403),
    ({"Content-Type": "application/x-www-form-urlencoded"}, 415),
    ({"Content-Type": "multipart/form-data; boundary=x"}, 415),
    ({"Content-Type": "text/plain"}, 415),
    ({"Content-Type": "application/jsonl"}, 415),
    ({}, 415),
]


@pytest.mark.parametrize("path", ["/ingest", "/ingest/batch", "/ingest/batch?x=1"])
def test_browser_origins_and_other_media_types_never_write(state, tmp_path, path):
    body = json.dumps([EVENT] if "batch" in path else EVENT).encode()
    server, runner = _serve(state)
    try:
        for headers, expected in REFUSED:
            status, result = _raw_post(server.server_port, path, body, headers)
            assert (status, "ids" in result) == (expected, False), headers
        assert not (tmp_path / "entries").exists()
        assert state.session["ingest_entries"] == 0
        for media in ("application/json; charset=utf-8", "Application/JSON"):
            status, result = _raw_post(server.server_port, path, body, {"Content-Type": media})
            assert status == 200 and len(result["ids"]) == 1
    finally:
        server.shutdown()
        server.server_close()
        runner.join(5)
    assert len(_rows(tmp_path / "entries")) == state.session["ingest_entries"] == 2


@pytest.mark.parametrize(("headers", "expected"), REFUSED)
def test_legacy_route_refuses_browser_origins_and_other_media_types(
    state, tmp_path, headers, expected
):
    sent = []

    class Legacy(ProxyRoutesMixin):
        _ps = state

        def _send_json(self, data, *, status=200):
            sent.append((status, data))

    legacy = Legacy()
    body = json.dumps(EVENT).encode()
    legacy.headers = Message()
    for key, value in {**headers, "Content-Length": str(len(body))}.items():
        legacy.headers[key] = value
    legacy.rfile = io.BytesIO(body)
    legacy._ingest("/ingest")
    assert [status for status, _ in sent] == [expected]
    assert not (tmp_path / "entries").exists()


def _depth(levels):
    value = 1
    for _ in range(levels):
        value = [value]
    return value


def test_nesting_limit_is_checked_before_any_write(state, tmp_path):
    # The entry object is level 1 and extra is level 2.
    allowed = dict(EVENT, extra={"labels": _depth(_entries.MAX_DEPTH - 2)})
    for levels in (_entries.MAX_DEPTH - 1, 100, 900):
        deep = dict(EVENT, extra={"labels": _depth(levels)})
        status, result = _save_usage(state, "/ingest/batch", [EVENT, deep])
        assert status == 422 and result["failed_index"] == 1, levels
        assert "nest" in result["error"]
        assert not (tmp_path / "entries").exists()
    deep_unknown_field = dict(EVENT, more={"a": _depth(_entries.MAX_DEPTH)})
    assert _save_usage(state, "/ingest", deep_unknown_field)[0] == 422
    assert _save_usage(state, "/ingest", allowed)[0] == 200
    assert _rows(tmp_path / "entries")[0]["extra"] == allowed["extra"]


def test_final_byte_is_checked_even_when_size_and_times_match(state, tmp_path):
    """An external rewrite can keep the size and modification time of the log."""
    import os

    folder = tmp_path / "entries"
    assert _save_usage(state, "/ingest", dict(EVENT, id="first"))[0] == 200
    logfile = folder / f"{DAY}.jsonl"
    before = os.stat(logfile)
    with logfile.open("r+b") as stream:
        stream.seek(-1, os.SEEK_END)
        stream.write(b" ")
    os.utime(logfile, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(logfile)
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert _save_usage(state, "/ingest", dict(EVENT, id="second"))[0] == 200
    assert [row["id"] for row in _rows(folder)] == ["first", "second"]


def test_new_directory_entries_are_synced_before_receipts(state, tmp_path, monkeypatch):
    synced = []
    monkeypatch.setattr(_entries, "_sync_directory", synced.append)
    folder = tmp_path / "a" / "b" / "entries"
    assert _entries.save([EVENT], folder)[0] == 200
    # Each created directory is recorded in its parent; the new day file in its folder.
    assert synced == _chain(folder)
    synced.clear()
    assert _entries.save([EVENT, EVENT], folder)[0] == 200
    assert synced == []
    next_day = dict(EVENT, timestamp="2026-03-05T00:00:00Z")
    assert _entries.save([EVENT, next_day], folder)[0] == 200
    assert synced == _chain(folder)


def test_directory_sync_failure_withholds_receipts_until_a_later_sync(state, tmp_path, monkeypatch):
    synced = []

    def fail_once(folder):
        synced.append(folder)
        if len(synced) == 1:
            raise OSError("directory sync failed")

    monkeypatch.setattr(_entries, "_sync_directory", fail_once)
    folder = tmp_path / "entries"
    status, result = _save_usage(state, "/ingest", dict(EVENT, id="unconfirmed"))
    assert status == 500 and result["ids"] == [] and result["unconfirmed"] == 1
    assert state.session["ingest_entries"] == 0
    # The next writer repeats the syncs before it confirms anything.
    status, result = _save_usage(state, "/ingest", dict(EVENT, id="confirmed"))
    assert status == 200 and result["ids"] == ["confirmed"]
    assert synced == [_chain(folder)[0], *_chain(folder)]
    assert [row["id"] for row in _rows(folder)] == ["unconfirmed", "confirmed"]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no directory fsync")
def test_directory_sync_uses_the_real_directory_on_posix(tmp_path):
    _entries._sync_directory(tmp_path)
    with pytest.raises(OSError):
        _entries._sync_directory(tmp_path / "missing")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_directory_sync_is_skipped_on_windows(tmp_path):
    # Opening a directory as a file fails on Windows, so a real attempt would raise.
    _entries._sync_directory(tmp_path / "missing")


def test_failed_sync_for_one_profile_does_not_block_another(state, tmp_path, monkeypatch):
    first, second = tmp_path / "first" / "entries", tmp_path / "second" / "entries"
    synced = []

    def sync(folder):
        synced.append(folder)
        if folder == first:
            raise OSError("directory sync failed")

    monkeypatch.setattr(_entries, "_sync_directory", sync)
    assert _entries.save([dict(EVENT, id="a1")], first)[0] == 500
    synced.clear()
    assert _entries.save([dict(EVENT, id="b1")], second) == (200, {"status": "ok", "ids": ["b1"]})
    assert synced == _chain(second)
    synced.clear()
    # The failed profile repeats its own sync; the healthy one needs none.
    assert _entries.save([dict(EVENT, id="a2")], first)[0] == 500
    assert synced == _chain(first)
    synced.clear()
    assert _entries.save([dict(EVENT, id="b2")], second)[0] == 200
    assert synced == []
    assert [row["id"] for row in _rows(first)] == ["a1", "a2"]
    assert [row["id"] for row in _rows(second)] == ["b1", "b2"]


_WORKER = """
import json, sys
from pathlib import Path
from tokenpak.vault import _entries
folder, mode, event = Path(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
synced = []
def sync(directory):
    synced.append(directory)
    if mode == "fail" and directory == folder:
        raise OSError("directory sync failed")
_entries._sync_directory = sync
results = []
for index in range(2):
    status, _ = _entries.save([dict(event, id=f"{mode}-{sys.argv[4]}-{index}")], folder)
    results.append([status, synced.count(folder)])
    synced.clear()
print(json.dumps(results))
"""


def test_each_worker_syncs_directories_before_its_first_receipt(tmp_path):
    folder = tmp_path / "entries"
    folder.mkdir()

    def worker(mode, name):
        done = subprocess.run(
            [sys.executable, "-c", _WORKER, str(folder), mode, json.dumps(EVENT), name],
            capture_output=True,
            check=True,
            text=True,
            timeout=60,
        )
        return json.loads(done.stdout)

    # Worker A creates the day file and cannot sync its directory.
    assert worker("fail", "a") == [[500, 1], [500, 1]]
    # Worker B finds the file and still syncs before its first receipt.
    assert worker("fail", "b") == [[500, 1], [500, 1]]
    # Once the sync works, a new worker syncs once and then reuses that success.
    assert worker("ok", "c") == [[200, 1], [200, 0]]
    rows = [row["id"] for row in _rows(folder)]
    assert rows == ["fail-a-0", "fail-a-1", "fail-b-0", "fail-b-1", "ok-c-0", "ok-c-1"]


def test_a_replaced_day_file_is_synced_again(state, tmp_path, monkeypatch):
    synced = []
    monkeypatch.setattr(_entries, "_sync_directory", synced.append)
    folder = tmp_path / "entries"
    assert _entries.save([EVENT], folder)[0] == 200
    assert _entries.save([EVENT], folder)[0] == 200
    assert synced == _chain(folder)
    synced.clear()
    # Another program moves the log away; the next write creates a new file.
    (folder / f"{DAY}.jsonl").rename(folder / "moved.jsonl")
    assert _entries.save([dict(EVENT, id="new")], folder)[0] == 200
    assert synced == _chain(folder)
    assert [row["id"] for row in _rows(folder)] == ["new"]


def test_directories_this_process_cannot_open_above_the_destination(state, tmp_path, monkeypatch):
    folder = tmp_path / "entries"
    denied = {tmp_path.parent}
    synced = []

    def sync(directory):
        synced.append(directory)
        if directory in denied:
            raise PermissionError("cannot open directory")

    monkeypatch.setattr(_entries, "_sync_directory", sync)
    # A directory above the destination that this process cannot open is skipped.
    assert _entries.save([EVENT], folder)[0] == 200
    assert synced == _chain(folder)
    # The destination itself must sync, so the same error withholds the receipt.
    denied.add(folder)
    next_day = dict(EVENT, timestamp="2026-03-05T00:00:00Z")
    assert _entries.save([next_day], folder)[0] == 500


@pytest.mark.parametrize("route", ["/ingest", "/ingest/batch"])
def test_null_compression_ratio_is_accepted_through_the_proxy(state, tmp_path, route):
    unmeasured = dict(EVENT, extra={"compression_ratio": None})
    body = unmeasured if route == "/ingest" else [EVENT, unmeasured]
    status, result = _save_usage(state, route, body)
    assert status == 200
    assert _rows(tmp_path / "entries")[-1]["extra"] == {"compression_ratio": None}

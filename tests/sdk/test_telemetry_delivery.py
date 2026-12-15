# SPDX-License-Identifier: Apache-2.0
"""A synthetic event stream, including restarts and partial acknowledgements."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest
import requests
from watchdog.events import DirModifiedEvent, FileCreatedEvent, FileModifiedEvent

from tokenpak import CompletionTracker, TelemetryCollector
from tokenpak.telemetry.collector import CollectorConfig, _FileEventHandler, create_collector
from tokenpak.telemetry.cost_tracker import estimate_cost


@pytest.fixture
def delivered(monkeypatch):
    batches = []

    def ingest(url, json, timeout):
        assert 0 < timeout <= 30
        events = json["events"]
        batches.append(events)
        results = [{"index": i, "success": True} for i in range(len(events))]
        return Reply({"success": True, "results": results})

    monkeypatch.setattr(requests, "post", ingest)
    return batches


class Reply:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


def make_file(path, count):
    path.write_text("".join(json.dumps({"i": n}) + "\n" for n in range(count)), encoding="utf-8")


def test_backfill_drains_batches_and_resume_ignores_own_state_file(tmp_path, delivered):
    path = tmp_path / "sample.jsonl"
    state = tmp_path / "state.json"
    make_file(path, 37)
    collector = create_collector([str(tmp_path)], state_file=str(state))
    collector.backfill()
    collector.stop()
    assert [len(b) for b in delivered] == [10, 10, 10, 7]
    assert [e for b in delivered for e in b] == [{"i": n} for n in range(37)]
    assert collector.file_states[str(path)].events_sent == 37
    with path.open("a", encoding="utf-8") as out:
        out.write('{"i":"new 🐍"}\n')
    delivered.clear()
    create_collector([str(tmp_path)], state_file=str(state)).backfill()
    assert delivered == [[{"i": "new 🐍"}]]


def test_failed_delivery_never_checkpoints_past_unsent_input(tmp_path, monkeypatch, delivered):
    path = tmp_path / "events.jsonl"
    make_file(path, 7)
    state = tmp_path / "state.json"
    config = CollectorConfig(watch_paths=[tmp_path], batch_size=3, state_file=state)
    collector = TelemetryCollector(config)
    post = requests.post

    def fail_second_batch(*args, **kwargs):
        if delivered:
            raise requests.ConnectionError("synthetic outage")
        return post(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(requests, "post", fail_second_batch)
        collector.backfill()
        collector.stop()
    assert collector.file_states[str(path)].events_sent == 3
    assert len(collector.pending_events) <= 3
    assert '"i":' not in state.read_text(encoding="utf-8")
    resumed = TelemetryCollector(config)
    resumed.backfill()
    assert [e["i"] for b in delivered for e in b] == list(range(7))
    assert resumed.file_states[str(path)].events_sent == 7


def test_partial_success_retries_only_failed_events_in_process(tmp_path, monkeypatch, delivered):
    path = tmp_path / "events.jsonl"
    make_file(path, 3)
    collector = create_collector([str(tmp_path)])
    response = Reply(
        {
            "success": False,
            "results": [
                {"index": 1, "success": False},
                {"index": 0, "success": True},
                {"index": 2, "success": True},
            ],
        }
    )
    with monkeypatch.context() as patch:
        patch.setattr(requests, "post", lambda *a, **kw: response)
        collector.backfill()
    assert collector.file_states[str(path)].events_sent == 2
    collector.stop()
    assert delivered == [[{"i": 1}]]


def test_incomplete_last_line_rotation_and_pretty_json(tmp_path, delivered):
    collector = create_collector([str(tmp_path)])
    path = tmp_path / "one.jsonl"
    path.write_bytes(b'bad json\n42\n{"i":"first"}\n{"i":"par')
    handler = _FileEventHandler(collector._on_file_change)
    handler.on_created(FileCreatedEvent(str(path)))
    handler.on_modified(DirModifiedEvent(str(tmp_path)))
    with path.open("ab") as out:
        out.write(b'tial"}\n')
    handler.on_modified(FileModifiedEvent(str(path)))
    path.write_text('{"i":3}\n', encoding="utf-8")
    handler.on_modified(FileModifiedEvent(str(path)))
    pretty = tmp_path / "data.json"
    pretty.write_text(json.dumps({"i": 4}, indent=2), encoding="utf-8")
    handler.on_modified(FileModifiedEvent(str(pretty)))
    handler.on_modified(FileModifiedEvent(str(tmp_path / "other.txt")))
    collector.stop()
    assert [e["i"] for b in delivered for e in b] == ["first", "partial", 3, 4]


def test_background_mode_flushes_partial_batches_on_timeout(tmp_path, monkeypatch):
    done = threading.Event()

    def receive(*args, **kwargs):
        done.set()
        return Reply({"success": True})

    monkeypatch.setattr(requests, "post", receive)
    collector = TelemetryCollector(
        CollectorConfig(watch_paths=[tmp_path], batch_timeout_seconds=0.05)
    )
    collector.start(blocking=False)
    try:
        make_file(tmp_path / "stream.jsonl", 1)
        assert done.wait(timeout=4)
        with pytest.raises(RuntimeError, match="running"):
            collector.start(blocking=False)
    finally:
        collector.stop()
    assert not collector.pending_events


@pytest.mark.parametrize("size", [0, -1, 1.5, True, 101])
def test_batch_size_must_fit_ingest_contract(size):
    with pytest.raises(ValueError, match="batch_size"):
        TelemetryCollector(CollectorConfig(batch_size=size))


@pytest.mark.parametrize("bad", [0, -1, float("inf"), float("nan"), True])
def test_no_busy_wait_on_invalid_timeouts(bad):
    with pytest.raises(ValueError, match="batch_timeout_seconds"):
        TelemetryCollector(CollectorConfig(batch_timeout_seconds=bad))


@pytest.mark.parametrize("in_memory", [True, False])
def test_parallel_agents_share_one_summary(tmp_path, in_memory):
    tracker = CompletionTracker(":memory:" if in_memory else tmp_path / "costs.db")

    def record(i):
        tracker.record_request(f"synthetic-{i % 2}", 7, 3)
        return tracker.get_summary("all")["total_requests"]

    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            counts = list(pool.map(record, range(80)))
        assert max(counts) == 80
        assert tracker.get_summary("all")["total_tokens"] == 800
        assert [r["requests"] for r in tracker.get_by_model("all")] == [40, 40]
    finally:
        tracker.close()


def test_report_periods_exclude_future_dates():
    tracker = CompletionTracker()
    try:
        today = date.today()
        for delta in [-32, -6, 0, 1]:
            ts = (today + timedelta(days=delta)).isoformat()
            tracker.record_request("synthetic", 1, 1, timestamp=ts)
        assert tracker.get_summary("day")["total_requests"] == 1
        assert tracker.get_summary("week")["total_requests"] == 2
        assert tracker.get_summary("month")["total_requests"] == 1 + int(today.day > 6)
        assert tracker.get_summary("all")["total_requests"] == 4
        with pytest.raises(ValueError, match="period"):
            tracker.get_by_model("weeek")
    finally:
        tracker.close()


@pytest.mark.parametrize("bad", [-1, True, 1.5, 2**53])
def test_bad_token_counts_do_not_distort_costs(bad):
    tracker = CompletionTracker()
    try:
        with pytest.raises(ValueError, match="prompt_tokens"):
            estimate_cost("synthetic", bad, 1)
        with pytest.raises(ValueError, match="completion_tokens"):
            tracker.record_request("synthetic", 1, bad, http_status=429)
        assert tracker.get_summary()["total_requests"] == 0
    finally:
        tracker.close()


def test_explicit_databases_stay_separate_and_reopen_after_close(tmp_path):
    from tokenpak.telemetry.cost_tracker import get_cost_tracker

    first = get_cost_tracker(tmp_path / "one.db")
    second = get_cost_tracker(tmp_path / "two.db")
    try:
        assert get_cost_tracker(tmp_path / "one.db") is first
        first.record_request("synthetic", 7, 2)
        first.close()
        assert first.get_summary("all")["total_tokens"] == 9
        assert second.get_summary("all")["total_tokens"] == 0
        with pytest.raises(ValueError, match="timestamp"):
            first.record_request("synthetic", 1, 1, timestamp="yesterday")
    finally:
        first.close()
        second.close()

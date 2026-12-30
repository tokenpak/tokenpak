"""Budget admission and actual monitor commits share durable identities."""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import stat
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from tokenpak.proxy import monitor as monitor_module
from tokenpak.proxy.monitor import Monitor
from tokenpak.proxy.spend_guard.reservation import (
    Projection,
    ReservationStore,
    ReservationUnavailable,
    _private_connection,
    pessimistic_output_reservation,
)
from tokenpak.proxy.spend_guard.rolling_caps import RollingCapsConfig


def _caps(**overrides):
    values = dict(
        per_agent_max_cost_usd=0,
        per_agent_max_tokens_total=0,
        per_agent_max_cache_read_tokens=0,
        per_fleet_max_cost_usd=0,
        per_fleet_max_tokens_total=0,
        per_fleet_max_cache_read_tokens=0,
    )
    values.update(overrides)
    return RollingCapsConfig(**values)


def _reserve(store, projection=None, **kwargs):
    args = dict(
        session_id="session-a",
        agent_id="agent-a",
        owner_instance_id="instance-a",
        request_id="request-a",
        projection=projection or Projection(4.0, 3, 2, 1),
        caps=_caps(per_fleet_max_cost_usd=10),
    )
    args.update(kwargs)
    return store.reserve(**args)


def _process_admit(audit, monitor, start, result):
    start.wait(10)
    ref, breach = _reserve(ReservationStore(audit, monitor))
    result.put(bool(ref) and breach is None)


#: Seconds for the rows of a test on a slow disk. Less than the limit of a test, 30
#: seconds, so that a writer that hangs still gives its own message.
WRITER_WAIT = 20


@pytest.fixture
def domain(tmp_path):
    assert monitor_module._stop_db_write_queue(timeout=WRITER_WAIT)
    monitor = Monitor(tmp_path / "monitor.db")
    store = ReservationStore(tmp_path / "spend_guard.db", monitor.db_path)
    yield store, monitor
    assert monitor.stop(timeout=WRITER_WAIT)
    with monitor_module._DB_LOCK:
        if monitor_module._DB_CONNECTION is not None:
            monitor_module._DB_CONNECTION.close()
        monitor_module._DB_CONNECTION = None
        monitor_module._DB_CONNECTION_PATH = None


def _assert_monitor_flushed(monitor, timeout=WRITER_WAIT):
    if monitor.flush(timeout=timeout):
        return

    diagnostics = [f"Monitor.flush(timeout={timeout}) returned False"]
    try:
        # Release the generation lock before inspecting the queue or counter.
        with monitor_module._DB_QUEUE_LOCK:
            queue = monitor_module._DB_WRITE_QUEUE
            writer = monitor_module._DB_BACKGROUND_THREAD
        diagnostics.append(
            f"writer exists={writer is not None}, alive={writer is not None and writer.is_alive()}"
        )
        unfinished = queue.unfinished_tasks if queue is not None else None
        size = queue.qsize() if queue is not None else None
        diagnostics.append(f"queue unfinished_tasks={unfinished}, qsize()={size}")
        diagnostics.append(f"dropped_row_count()={monitor.dropped_row_count()}")
    except Exception as exc:
        diagnostics.append(f"Could not read writer state: {exc!r}")

    try:
        names = {thread.ident: thread.name for thread in threading.enumerate()}
        for ident, frame in sys._current_frames().items():
            diagnostics.append(f"Thread {names.get(ident, '<unknown>')} ({ident})")
            diagnostics.append("".join(traceback.format_stack(frame)).rstrip())
    except Exception as exc:
        diagnostics.append(f"Could not capture thread stacks: {exc!r}")

    pytest.fail("\n".join(diagnostics), pytrace=False)


def _log(monitor, ref, cost=4.0, complete=True, flush_timeout=WRITER_WAIT):
    from .pricing_fixtures import synthetic_price

    monitor.log(
        model="test-model",
        input_tokens=3,
        output_tokens=2,
        cost=cost,
        cache_read_tokens=1,
        latency_ms=1,
        status_code=200,
        endpoint="/v1/messages",
        session_id="session-a",
        agent_id="agent-a",
        reservation_ref=ref,
        guard_usage_complete=complete,
        guard_price_json=synthetic_price(cost).to_json(),
    )
    _assert_monitor_flushed(monitor, flush_timeout)


def test_flush_timeout_reports_live_writer(domain, monkeypatch):
    _, monitor = domain
    received = threading.Event()
    release = threading.Event()
    write_row = monitor_module._write_row

    def stalled_write(*args):
        received.set()
        release.wait()
        write_row(*args)

    monkeypatch.setattr(monitor_module, "_write_row", stalled_write)
    dropped_rows = monitor.dropped_row_count()
    try:
        monitor.log(
            model="test-model",
            input_tokens=3,
            output_tokens=2,
            cost=4.0,
            latency_ms=1,
            status_code=200,
            endpoint="/v1/messages",
        )
        assert received.wait(3)
        with pytest.raises(pytest.fail.Exception) as failure:
            _assert_monitor_flushed(monitor, timeout=0.05)
        message = str(failure.value)
        assert "Thread TokenPak-DB-Writer" in message
        assert "in stalled_write" in message
        assert "writer exists=True, alive=True" in message
        assert "queue unfinished_tasks=1, qsize()=0" in message
        assert f"dropped_row_count()={dropped_rows}" in message
    finally:
        release.set()


def test_flush_timeout_reports_absent_writer(domain, monkeypatch):
    _, monitor = domain
    assert monitor.stop(timeout=WRITER_WAIT)
    monkeypatch.setattr(monitor, "flush", lambda timeout: False)

    with pytest.raises(pytest.fail.Exception) as failure:
        _assert_monitor_flushed(monitor)
    message = str(failure.value)
    assert f"Monitor.flush(timeout={WRITER_WAIT}) returned False" in message
    assert "writer exists=False, alive=False" in message
    assert "queue unfinished_tasks=None, qsize()=None" in message
    assert f"dropped_row_count()={monitor.dropped_row_count()}" in message
    assert "in test_flush_timeout_reports_absent_writer" in message


def _rows(store):
    with sqlite3.connect(store.path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute("SELECT * FROM budget_reservations")]


def test_store_lifecycle_without_posix_apis(domain, monkeypatch):
    monkeypatch.delattr(os, "getuid", raising=False)
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    store, monitor = domain
    with closing(_private_connection(store.path, write=True, create=True)) as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    ref, breach = _reserve(store)
    assert ref is not None and breach is None
    assert store.read_active("agent-a")["fleet_cost_usd"] == 4.0
    _log(monitor, ref, cost=1.0)
    assert _rows(store)[0]["status"] == "settled"
    assert store.read_active("agent-a")["fleet_cost_usd"] == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX ownership and mode bits require Linux")
def test_store_posix_owner_and_modes(tmp_path, monkeypatch):
    path = tmp_path / "store.db"
    _private_connection(path, write=True, create=True).close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.chmod(0o644)
    with pytest.raises(ReservationUnavailable, match="not private"):
        _private_connection(path, write=False)
    _private_connection(path, write=True, create=True).close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    monkeypatch.setattr(os, "getuid", lambda: path.stat().st_uid + 1)
    with pytest.raises(ReservationUnavailable, match="owned regular file"):
        _private_connection(path, write=True, create=True)


@pytest.mark.parametrize("no_follow_available", [True, False])
@pytest.mark.parametrize("target_exists", [True, False], ids=["existing", "dangling"])
def test_store_rejects_symlink(tmp_path, monkeypatch, no_follow_available, target_exists):
    target = tmp_path / "target.db"
    original_bytes = b"unchanged"
    if target_exists:
        target.write_bytes(original_bytes)
    path = tmp_path / "store.db"
    try:
        path.symlink_to(target, target_is_directory=False)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows file symlink creation requires privilege (WinError 1314)")
        raise
    if not no_follow_available:
        monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    with pytest.raises(ReservationUnavailable, match="owned regular file"):
        _private_connection(path, write=True, create=True)
    if target_exists:
        assert target.read_bytes() == original_bytes
    else:
        assert not target.exists()


@pytest.mark.parametrize(
    "dimension",
    [
        "per_agent_max_cost_usd",
        "per_agent_max_tokens_total",
        "per_agent_max_cache_read_tokens",
        "per_fleet_max_cost_usd",
        "per_fleet_max_tokens_total",
        "per_fleet_max_cache_read_tokens",
    ],
)
def test_each_dimension_denies_without_inserting(domain, dimension):
    store, _ = domain
    projection = Projection(4.0, 2, 2, 4)
    caps = _caps(**{dimension: 7})
    assert _reserve(store, projection, caps=caps)[0]
    ref, breach = _reserve(store, projection, caps=caps)
    assert ref is None and breach.reserved_active == 4 and breach.settled_used == 0
    assert len(_rows(store)) == 1


def test_threads_enforce_joint_cap(domain):
    store, _ = domain
    # This test isolates concurrent cap admission from first-use schema I/O.
    # Schema migration and bounded lock refusal have their own checks below.
    warmup = store.begin_request("setup-session", "instance-a")
    store.finish_request(warmup)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: _reserve(store), range(8)))
    assert sum(ref is not None for ref, _ in results) == 2
    assert len(_rows(store)) == 2


def test_contended_store_refuses_within_busy_timeout_without_reserving(domain):
    store, _ = domain
    warmup = store.begin_request("setup-session", "instance-a")
    store.finish_request(warmup)
    with sqlite3.connect(store.path) as blocker, ThreadPoolExecutor(max_workers=1) as pool:
        blocker.execute("BEGIN IMMEDIATE")
        pending = pool.submit(_reserve, store)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            pending.result(timeout=6)
        blocker.rollback()
    assert _rows(store) == []


def test_current_schema_does_not_require_a_writer_lock(domain):
    from tokenpak.proxy.spend_guard.reservation import _schema

    store, _ = domain
    coverage = store.begin_request("setup-session", "instance-a")
    store.finish_request(coverage)
    with sqlite3.connect(store.path) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with sqlite3.connect(store.path.as_uri() + "?mode=rw", uri=True, timeout=0.1) as checker:
            _schema(checker)
        writer.rollback()


def test_existing_domain_binding_does_not_require_a_writer_lock(domain):
    store, monitor = domain
    coverage = store.begin_request("setup-session", "instance-a")
    store.finish_request(coverage)
    with sqlite3.connect(monitor.db_path) as writer:
        writer.execute("BEGIN IMMEDIATE")
        store._bind_domain()
        writer.rollback()


def test_processes_enforce_joint_cap(domain):
    store, monitor = domain
    # Match the initialized request lifecycle used by the native send path.
    warmup = store.begin_request("setup-session", "instance-a")
    store.finish_request(warmup)
    assert monitor.stop(timeout=WRITER_WAIT)
    context = multiprocessing.get_context("spawn")
    start, result = context.Event(), context.Queue()
    workers = [
        context.Process(
            target=_process_admit, args=(str(store.path), str(monitor.db_path), start, result)
        )
        for _ in range(4)
    ]
    for worker in workers:
        worker.start()
    start.set()
    try:
        assert sum(result.get(timeout=20) for _ in workers) == 2
        for worker in workers:
            worker.join(timeout=10)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=3)


@pytest.mark.parametrize("synchronous", [False, True])
def test_actual_commit_settles_full_hold(domain, synchronous):
    store, monitor = domain
    if synchronous:
        assert monitor.stop(timeout=WRITER_WAIT)
    ref, _ = _reserve(store)
    with pytest.raises(ReservationUnavailable, match="matching committed"):
        store.settle_after_commit(ref, Projection(1.0, 3, 2, 1))
    _log(monitor, ref, cost=1.0)
    (row,) = _rows(store)
    assert row["status"] == "settled" and row["actual_cost_usd"] == 1.0
    assert store.read_active("agent-a")["fleet_cost_usd"] == 0
    assert _reserve(store, caps=_caps(per_fleet_max_cost_usd=5))[0]


def test_commit_before_notification_neither_undercounts_nor_doubles(domain, monkeypatch):
    store, monitor = domain
    ref, _ = _reserve(store)
    monkeypatch.setattr(monitor_module, "_notify_durable_guard_commit", lambda *_: None)
    _log(monitor, ref, cost=6.0)
    assert _rows(store)[0]["status"] == "active"
    assert _reserve(store, caps=_caps(per_fleet_max_cost_usd=10))[0]
    assert _reserve(store, caps=_caps(per_fleet_max_cost_usd=10))[1]


def test_failed_commit_keeps_hold(domain, monkeypatch):
    store, monitor = domain
    ref, _ = _reserve(store)
    monkeypatch.setattr(
        monitor_module,
        "_write_row",
        lambda *_: (_ for _ in ()).throw(sqlite3.OperationalError("injected write failure")),
    )
    _log(monitor, ref)
    assert _rows(store)[0]["status"] == "active"
    assert _reserve(store, caps=_caps(per_fleet_max_cost_usd=7))[1]


@pytest.mark.parametrize("notified", [True, False])
def test_incomplete_usage_counts_its_row_and_is_no_evidence(domain, monkeypatch, notified):
    store, monitor = domain
    if not notified:
        monkeypatch.setattr(monitor_module, "_notify_durable_guard_commit", lambda *_: None)
    coverage = store.begin_request("session-a", "instance-a")
    ref, _ = _reserve(store)
    store.attempted_send(coverage, ref)
    _log(monitor, ref, cost=1.0, complete=False)
    store.finish_request(coverage)
    assert _rows(store)[0]["status"] == ("settled" if notified else "active")
    assert _reserve(store, caps=_caps(per_fleet_max_cost_usd=5))[0]
    breach = _reserve(store, caps=_caps(per_fleet_max_cost_usd=5))[1]
    assert (breach.settled_used, breach.reserved_active) == (1, 4)
    with pytest.raises(ReservationUnavailable, match="incomplete"):
        store.snapshot("session-a", 3600)
    with sqlite3.connect(store.path) as conn:
        states = conn.execute("SELECT state FROM budget_guard_coverage").fetchall()
    assert ("recorded",) not in states


def test_expiry_preserves_uncertainty_and_late_commit_resolves(domain):
    store, monitor = domain
    ref, _ = _reserve(store)
    expired = time.time() - 1
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE budget_reservations SET expires_at=?", (expired,))
    with pytest.raises(ReservationUnavailable, match="expired"):
        store.read_active("agent-a")
    # Its projection does not stop the next request, and its row counts when it comes.
    other, _ = _reserve(store, caps=_caps(per_fleet_max_cost_usd=7))
    store.release_unsent(other)
    _log(monitor, ref)
    row = next(row for row in _rows(store) if row["reservation_id"] == ref.reservation_id)
    assert row["expires_at"] == expired and row["settled_at"] > expired
    assert row["status"] == "settled"
    assert _reserve(store, caps=_caps(per_fleet_max_cost_usd=7))[1]
    assert _reserve(store)[0]


@pytest.mark.parametrize("settled", ["before_the_ledger_read", "after_the_ledger_read"])
@pytest.mark.parametrize("cap,refused", [(10, False), (7, True)])
def test_preview_counts_a_hold_once_during_its_settlement(
    domain, monkeypatch, settled, cap, refused
):
    """A hold that settles between the two reads neither goes missing nor counts twice."""
    store, monitor = domain
    ref, _ = _reserve(store)
    with closing(sqlite3.connect(store.path)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    recorded = store._recorded

    def interleaved(*args, **kwargs):
        # The preview holds the store, so the writer first waits for its lock to time out.
        if settled == "before_the_ledger_read":
            _log(monitor, ref, flush_timeout=30)
            return recorded(*args, **kwargs)
        usage = recorded(*args, **kwargs)
        _log(monitor, ref, flush_timeout=30)
        return usage

    monkeypatch.setattr(store, "_recorded", interleaved)
    before = _rows(store)
    _, breach = _reserve(store, caps=_caps(per_fleet_max_cost_usd=cap), preview=True)
    assert _rows(store) == before
    assert (breach is not None) is refused
    assert breach is None or breach.used == 4


@pytest.mark.parametrize("cap", [10, 1])
def test_preview_is_the_admission_without_a_result(domain, monkeypatch, cap):
    """Nobody can end or add a reservation during it, and nothing stays."""
    store, _ = domain
    first, _ = _reserve(store)
    recorded = store._recorded
    tried = []

    def other_process(*args, **kwargs):
        with closing(sqlite3.connect(store.path, timeout=0, isolation_level=None)) as conn:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                conn.execute("BEGIN IMMEDIATE")
        tried.append(1)
        return recorded(*args, **kwargs)

    monkeypatch.setattr(store, "_recorded", other_process)
    with closing(sqlite3.connect(store.path)) as conn:
        before = list(conn.iterdump())
    ref, previewed = _reserve(store, caps=_caps(per_fleet_max_cost_usd=cap), preview=True)
    with closing(sqlite3.connect(store.path)) as conn:
        assert list(conn.iterdump()) == before
    assert (ref, tried) == (None, [1])
    assert previewed == _reserve(store, caps=_caps(per_fleet_max_cost_usd=cap))[1]
    assert (previewed is not None) is (cap == 1)


def test_read_and_missing_settlement_never_provision(domain, tmp_path):
    store, _ = domain
    with pytest.raises(FileNotFoundError):
        store.read_active("agent-a")
    assert not store.path.exists()
    ref, _ = _reserve(store)
    original = store.path.read_bytes()
    assert store.read_active("agent-a")["fleet_cost_usd"] == 4
    assert store.path.read_bytes() == original
    store.path.rename(tmp_path / "saved.db")
    with pytest.raises(ReservationUnavailable):
        store.settle_after_commit(ref, Projection(4.0, 3, 2, 1))
    assert not store.path.exists()


def test_monitor_domains_are_separate(domain, tmp_path):
    store, _ = domain
    assert _reserve(store)[0]
    second_monitor = Monitor(tmp_path / "second-monitor.db")
    try:
        second = ReservationStore(store.path, second_monitor.db_path)
        assert _reserve(second, caps=_caps(per_fleet_max_cost_usd=4))[0]
        assert _reserve(store, caps=_caps(per_fleet_max_cost_usd=7))[1]
    finally:
        assert second_monitor.stop(timeout=WRITER_WAIT)


@pytest.mark.parametrize("value", [True, -1, float("nan"), float("inf"), "4", 10**400])
def test_invalid_projection_writes_nothing(domain, value):
    store, _ = domain
    with pytest.raises(ValueError):
        _reserve(store, Projection(value, 3, 2, 1))
    assert not store.path.exists()


def test_invalid_rows_cannot_cancel_each_other_in_sums(domain):
    store, _ = domain
    _reserve(store)
    _reserve(store)
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE budget_reservations SET reserved_cost_usd=-1 "
            "WHERE rowid=(SELECT MIN(rowid) FROM budget_reservations)"
        )
    with pytest.raises(ValueError):
        _reserve(store)


def test_one_monitor_cannot_split_admissions_across_stores(domain, tmp_path):
    store, monitor = domain
    assert _reserve(store)[0]
    competing = ReservationStore(tmp_path / "other-guard.db", monitor.db_path)
    with pytest.raises(ReservationUnavailable, match="another reservation store"):
        _reserve(competing)
    assert not competing.path.exists()


def test_replaced_monitor_generation_refuses_old_store_object(domain):
    store, monitor = domain
    _reserve(store)
    with sqlite3.connect(monitor.db_path) as conn:
        conn.execute("UPDATE guard_accounting_domain SET ledger_id=?", ("f" * 32,))
    with pytest.raises(ReservationUnavailable, match="generation"):
        _reserve(store)


def test_fresh_recorded_baseline_is_read_after_serialization(domain):
    store, monitor = domain
    ref, _ = _reserve(store)
    store.release_unsent(ref)
    with sqlite3.connect(store.path) as blocker, ThreadPoolExecutor(max_workers=1) as pool:
        blocker.execute("BEGIN IMMEDIATE")
        pending = pool.submit(_reserve, store)
        # Record the competing spend while the caller waits for the guard
        # write lock. A baseline frozen before the lock would admit it.
        _log(monitor, None, cost=7)
        blocker.commit()
        new_ref, breach = pending.result(timeout=5)
    assert new_ref is None and breach.settled_used == 7


def test_legacy_reservations_are_preserved_and_cannot_be_assumed_scoped(domain):
    store, _ = domain
    with sqlite3.connect(store.path) as conn:
        conn.execute("""CREATE TABLE budget_reservations (
            reservation_id TEXT PRIMARY KEY, session_id TEXT, fleet_id TEXT, agent_id TEXT,
            created_at REAL, expires_at REAL, reserved_input_tokens INTEGER,
            reserved_output_tokens INTEGER, reserved_cost_usd REAL, status TEXT,
            actual_cost_usd REAL, actual_tokens INTEGER)""")
        conn.execute(
            "INSERT INTO budget_reservations VALUES "
            "('legacy', 'session-a', '', 'agent-a', ?, ?, 1, 2, 3, 'active', NULL, NULL)",
            (time.time(), time.time() + 600),
        )
    with pytest.raises(ReservationUnavailable, match="legacy"):
        _reserve(store)
    assert _rows(store)[0]["reservation_id"] == "legacy"


@pytest.mark.parametrize("include_workload", [False, True])
def test_snapshot_fence_detects_intervening_request(domain, monkeypatch, include_workload):
    store, monitor = domain
    coverage = store.begin_request("session-a", "instance-a")
    ref, _ = _reserve(store)
    store.attempted_send(coverage, ref)
    _log(monitor, ref)
    store.finish_request(coverage)
    assert store.snapshot("session-a", 3600)["guard_evidence_eligible"]
    calls = 0
    original = store._read_generation

    def race(conn):
        nonlocal calls
        calls += 1
        if calls == 2:
            store.begin_request("another-session", "instance-b")
        return original(conn)

    monkeypatch.setattr(store, "_read_generation", race)
    with pytest.raises(ReservationUnavailable, match="changed during observation"):
        store.snapshot("session-a", 3600, include_workload=include_workload)


@pytest.mark.parametrize("include_workload", [False, True])
def test_readonly_snapshot_does_not_prune_or_write(domain, monkeypatch, include_workload):
    store, monitor = domain
    coverage = store.begin_request("session-a", "instance-a")
    ref, _ = _reserve(store)
    store.attempted_send(coverage, ref)
    _log(monitor, ref)
    store.finish_request(coverage)
    original = sqlite3.connect
    connections = []

    def read_connection(path, *args, **kwargs):
        assert "mode=ro" in path
        conn = original(path, *args, **kwargs)
        connections.append(path)
        denied = {
            sqlite3.SQLITE_INSERT,
            sqlite3.SQLITE_DELETE,
            sqlite3.SQLITE_UPDATE,
            sqlite3.SQLITE_CREATE_TABLE,
            sqlite3.SQLITE_ALTER_TABLE,
        }
        conn.set_authorizer(
            lambda action, *_: sqlite3.SQLITE_DENY if action in denied else sqlite3.SQLITE_OK
        )
        return conn

    monkeypatch.setattr(sqlite3, "connect", read_connection)
    assert store.snapshot("session-a", 3600, include_workload=include_workload)[
        "guard_evidence_eligible"
    ]
    assert len(connections) == 3


def test_history_prunes_only_old_completed_rows_during_writes(domain):
    store, _ = domain
    ref, _ = _reserve(store)
    store.release_unsent(ref)
    unresolved, _ = _reserve(store)
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE budget_reservations SET created_at=0, settled_at=0")
    store.begin_request("session-a", "instance-a")
    assert [row["reservation_id"] for row in _rows(store)] == [unresolved.reservation_id]


def test_an_unresolved_hold_is_kept_after_the_time_of_the_history(domain):
    store, _ = domain
    store.history_seconds = 90_000
    _reserve(store)
    store.begin_request("session-a", "instance-a")  # and a request without an end
    for age in (80_000, 95_000, 95_000_000):
        old = (time.time() - age,)
        with sqlite3.connect(store.path) as conn:
            conn.execute("UPDATE budget_reservations SET created_at=0, expires_at=?", old)
            conn.execute("UPDATE budget_guard_coverage SET started_at=?", old)
        _reserve(store)
        store.begin_request("session-b", "instance-a")
        with sqlite3.connect(store.path) as conn:
            for table in ("budget_reservations", "budget_guard_coverage"):
                (left,) = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE "  # noqa: S608
                    + ("expires_at" if table.endswith("reservations") else "started_at")
                    + " = ?",
                    old,
                ).fetchone()
                assert left == 1, table
            conn.execute("DELETE FROM budget_reservations WHERE expires_at != ?", old)
            conn.execute("DELETE FROM budget_guard_coverage WHERE started_at != ?", old)


@pytest.mark.parametrize(
    "status,used",
    [
        (200, 13),
        (None, 13),
        ("unknown", 13),
        ("no column", 13),
        (0, 13),
        (302, 0),
        (429, 0),
        (503, 0),
    ],
)
def test_admission_counts_all_input_of_answered_requests(domain, status, used):
    """Cached input counts too, because the projection has it. A refused request used nothing."""
    store, monitor = domain
    monitor.log(
        model="test-model",
        input_tokens=13,
        output_tokens=0,
        cache_read_tokens=9,
        cost=0,
        latency_ms=1,
        status_code=200,
        endpoint="/v1/messages",
    )
    _assert_monitor_flushed(monitor)
    with sqlite3.connect(monitor.db_path) as conn:
        conn.execute(
            "UPDATE requests SET status_code=?, provider_usage_source='provider_usage_object', "
            "provider_usage_provider='anthropic', provider_input_tokens=4, "
            "provider_cache_read_tokens=9, provider_cache_creation_tokens=0",
            (None if status == "no column" else status,),
        )
        if status == "no column":
            conn.execute("ALTER TABLE requests DROP COLUMN status_code")
    _, breach = _reserve(store, caps=_caps(per_fleet_max_tokens_total=1))
    assert breach.used == used


def test_negative_counts_in_the_ledger_refuse_an_admission(domain):
    """Their sum with other rows can look correct."""
    store, monitor = domain
    for _ in range(2):
        _log(monitor, _reserve(store)[0])
    with sqlite3.connect(monitor.db_path) as conn:
        conn.execute("UPDATE requests SET output_tokens=-1 WHERE id=1")
        conn.execute("UPDATE requests SET output_tokens=9 WHERE id=2")
    with pytest.raises(ReservationUnavailable):
        _reserve(store, caps=_caps(per_fleet_max_tokens_total=1_000))


def test_token_mode_needs_caps_that_are_on(domain, tmp_path):
    _, monitor = domain
    store = ReservationStore(
        tmp_path / "tokens.db", monitor.db_path, accounting_basis="provider_tokens"
    )
    with pytest.raises(ReservationUnavailable, match="requires token caps"):
        _reserve(store, caps=_caps(enabled=False, per_fleet_max_tokens_total=1_000))


def test_the_snapshot_never_forgets_a_hold_past_its_time_limit(domain):
    """An admission stops to count it, but the snapshot must not say that all is known."""
    store, monitor = domain
    lost = store.begin_request("session-a", "instance-a")
    store.attempted_send(lost, _reserve(store)[0])
    store.finish_request(lost)
    coverage = store.begin_request("session-a", "instance-a")
    ref, _ = _reserve(store)
    store.attempted_send(coverage, ref)
    _log(monitor, ref)
    store.finish_request(coverage)
    old = time.time() - 5_000  # before the window
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE budget_reservations SET expires_at=? WHERE status='active'", (old,))
        conn.execute(
            "UPDATE budget_guard_coverage SET started_at=?, ended_at=? WHERE coverage_id=?",
            (old, old, lost),
        )
    with pytest.raises(ReservationUnavailable, match="expired"):
        store.snapshot("session-a", 3600)
    assert _reserve(store, caps=_caps(per_fleet_max_cost_usd=8))[0]


def test_a_window_longer_than_the_history_keeps_its_records(domain):
    store, _ = domain
    store.history_seconds = 3600
    caps = _caps(per_fleet_max_cost_usd=100, window_seconds=86_400)
    _reserve(store, caps=caps)
    old = time.time() - 80_000
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE budget_reservations SET status='settled', expires_at=?, settled_at=?",
            (old, old),
        )
    _reserve(store, caps=caps)
    assert len(_rows(store)) == 2
    _reserve(store, caps=_caps(per_fleet_max_cost_usd=100))
    assert len(_rows(store)) == 2


def test_caps_that_are_off_only_record_the_hold(domain):
    store, _ = domain
    assert _reserve(store, caps=_caps(enabled=False, per_fleet_max_cost_usd=1))[0]
    assert store.read_active("agent-a")["fleet_cost_usd"] == 4


@pytest.mark.parametrize("state", ["released", "settled"])
def test_a_full_store_first_gives_up_what_no_cap_needs(domain, state):
    store, _ = domain
    store.max_records = 3
    for _ in range(3):
        assert _reserve(store, caps=_caps(per_fleet_max_cost_usd=100))[0]
    old = time.time() - 90_000  # after the window of the caps, in the time of the history
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE budget_reservations SET status=?, expires_at=?, settled_at=? "
            "WHERE reservation_id IN (SELECT reservation_id FROM budget_reservations LIMIT 2)",
            (state, old, old),
        )
    for _ in range(2):
        assert _reserve(store, caps=_caps(per_fleet_max_cost_usd=100))[0]
    assert len(_rows(store)) == 3
    with sqlite3.connect(store.path) as conn:  # the snapshot needs all of the window
        conn.execute(
            "UPDATE budget_reservations SET status='released', settled_at=?", (time.time() - 60,)
        )
    with pytest.raises(ReservationUnavailable, match="capacity"):
        _reserve(store)


def test_a_lowered_limit_removes_all_old_records_at_once(domain):
    store, _ = domain
    _reserve(store)
    old = time.time() - 90_000
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE budget_reservations SET status='released', expires_at=?, settled_at=?",
            (old, old),
        )
        names = [row[1] for row in conn.execute("PRAGMA table_info(budget_reservations)")]
        values = [f"{name} || '-' || n" if name == "reservation_id" else name for name in names]
        conn.execute(
            "WITH RECURSIVE count(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM count WHERE n < 2500) "
            f"INSERT INTO budget_reservations ({', '.join(names)}) "  # noqa: S608
            f"SELECT {', '.join(values)} FROM budget_reservations, count"
        )
    store.max_records = 10
    assert _reserve(store)[0]
    assert len(_rows(store)) < 10


def test_the_records_of_another_ledger_do_not_fill_the_store(domain):
    store, _ = domain
    for _ in range(2):
        _reserve(store)
        store.begin_request("session-a", "instance-a")
    store.max_records = 2
    with sqlite3.connect(store.path) as conn:
        for table in ("budget_reservations", "budget_guard_coverage"):
            conn.execute(f"UPDATE {table} SET ledger_key='another'")  # noqa: S608
    assert _reserve(store)[0]
    store.begin_request("session-a", "instance-a")


def test_the_age_of_a_finished_request_starts_at_its_end(domain):
    store, _ = domain
    store.begin_request("session-a", "instance-a")
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE budget_guard_coverage SET started_at=0, ended_at=?", (time.time(),))
    store.begin_request("session-a", "instance-a")
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM budget_guard_coverage").fetchone() == (2,)


def test_capacity_refuses_without_discarding_unresolved_history(domain):
    store, _ = domain
    store.max_records = 2
    _reserve(store)
    _reserve(store)
    with pytest.raises(ReservationUnavailable, match="capacity"):
        _reserve(store)
    with sqlite3.connect(store.path) as conn:  # its age does not matter
        conn.execute("UPDATE budget_reservations SET created_at=0, expires_at=0")
    with pytest.raises(ReservationUnavailable, match="capacity"):
        _reserve(store)
    assert len(_rows(store)) == 2


def test_monitor_claim_without_request_lifecycle_is_not_eligible(domain):
    store, monitor = domain
    ref, _ = _reserve(store)
    _log(monitor, ref)
    snapshot = store.snapshot("session-a", 3600)
    assert not snapshot["guard_evidence_eligible"]
    assert "ledger_coverage_incomplete" in snapshot["reason_codes"]


def test_changed_monitor_attribution_cannot_settle_or_lower_agent_spend(domain, monkeypatch):
    store, monitor = domain
    ref, _ = _reserve(store)
    monkeypatch.setattr(monitor_module, "_notify_durable_guard_commit", lambda *_: None)
    _log(monitor, ref)
    with sqlite3.connect(monitor.db_path) as ledger:
        ledger.execute("UPDATE requests SET agent_id='different-agent'")
    with pytest.raises(ReservationUnavailable, match="attribution"):
        store.settle_after_commit(ref, Projection(4.0, 3, 2, 1))
    with pytest.raises(ReservationUnavailable, match="attribution"):
        _reserve(store)


@pytest.mark.parametrize(
    "declared,context,expected",
    [(100, 1000, 100), (None, 1000, 900), (None, 100000, 32000), (None, None, 32000)],
)
def test_output_reservation(declared, context, expected):
    assert pessimistic_output_reservation(declared, context, 100) == expected


def _record_workload(domain):
    from tests.proxy.spend_guard.test_request_workload import response
    from tokenpak.proxy.spend_guard.request_pricing import price_request

    store, monitor = domain
    observed = response()
    coverage = store.begin_request("session-a", "instance-a")
    ref, _ = _reserve(store)
    store.attempted_send(coverage, ref, workload=observed)
    monitor.log(
        model=observed.model,
        input_tokens=33,
        output_tokens=7,
        cache_read_tokens=20,
        cache_creation_tokens=3,
        cost=price_request(observed).cost_usd,
        latency_ms=1,
        status_code=200,
        endpoint="/v1/messages",
        session_id="session-a",
        agent_id="agent-a",
        reservation_ref=ref,
        guard_usage_complete=True,
        guard_price_json=price_request(observed).to_json(),
    )
    _assert_monitor_flushed(monitor)
    store.finish_request(coverage)
    return coverage, observed


def test_workload_snapshot_binds_only_requested_session_and_exact_committed_counts(domain):
    store, _ = domain
    _, observed = _record_workload(domain)
    ordinary = store.snapshot("session-a", 3600)
    assert "workload_observation" not in ordinary
    result = store.snapshot("session-a", 3600, include_workload=True)
    evidence = result.pop("workload_observation")
    assert result["accounting_generation"] == ordinary["accounting_generation"]
    assert evidence["available"] and evidence["reason_codes"] == []
    assert evidence["workload"] == observed.to_dict()
    import hashlib

    assert evidence["request_id_sha256"] == hashlib.sha256(b"request-a").hexdigest()
    other = store.snapshot("private-other-session", 3600, include_workload=True)
    assert other["workload_observation"]["workload"] is None
    assert "request-a" not in str(other)


def test_workload_snapshot_refuses_newer_unresolved_send_and_ledger_mismatch(domain):
    store, monitor = domain
    _record_workload(domain)
    with sqlite3.connect(monitor.db_path) as ledger:
        ledger.execute("UPDATE requests SET cache_creation_tokens=2")
    evidence = store.snapshot("session-a", 3600, include_workload=True)["workload_observation"]
    assert not evidence["available"] and "workload_ledger_mismatch" in evidence["reason_codes"]
    newest = store.begin_request("session-a", "instance-a")
    store.attempted_send(newest, None)
    evidence = store.snapshot("session-a", 3600, include_workload=True)["workload_observation"]
    assert not evidence["available"] and evidence["workload"] is None


def test_overlapping_session_requests_do_not_claim_a_single_current_workload(domain):
    store, _ = domain
    first, _ = _record_workload(domain)
    second, _ = _record_workload(domain)
    with sqlite3.connect(store.path) as conn:
        started, ended = conn.execute(
            "SELECT started_at, ended_at FROM budget_guard_coverage WHERE coverage_id=?", (second,)
        ).fetchone()
        # Synthetic completed requests with overlapping lifecycle intervals.
        conn.execute(
            "UPDATE budget_guard_coverage SET ended_at=? WHERE coverage_id=?",
            (started + (ended - started) / 2, first),
        )
    snapshot = store.snapshot("session-a", 3600, include_workload=True)
    assert snapshot["guard_evidence_eligible"]
    evidence = snapshot["workload_observation"]
    assert not evidence["available"] and evidence["workload"] is None
    assert evidence["reason_codes"] == ["session_request_order_ambiguous"]


def test_workload_read_preserves_legacy_schema_and_write_adds_column_without_loss(domain):
    store, _ = domain
    _record_workload(domain)
    with sqlite3.connect(store.path) as conn:
        conn.execute("ALTER TABLE budget_guard_coverage DROP COLUMN workload_json")
    evidence = store.snapshot("session-a", 3600, include_workload=True)["workload_observation"]
    assert not evidence["available"]
    with sqlite3.connect(store.path) as conn:
        assert "workload_json" not in {
            r[1] for r in conn.execute("PRAGMA table_info(budget_guard_coverage)")
        }
        assert conn.execute("SELECT count(*) FROM budget_guard_coverage").fetchone()[0] == 1
    store.begin_request("session-b", "instance-a")
    with sqlite3.connect(store.path) as conn:
        assert "workload_json" in {
            r[1] for r in conn.execute("PRAGMA table_info(budget_guard_coverage)")
        }
        assert conn.execute("SELECT count(*) FROM budget_guard_coverage").fetchone()[0] == 2


def test_stored_workload_corruption_is_not_returned_as_content(domain):
    store, _ = domain
    _record_workload(domain)
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE budget_guard_coverage SET workload_json=?", ('{"prompt":"private"}',))
    with pytest.raises(ValueError, match="workload fields"):
        store.snapshot("session-a", 3600, include_workload=True)

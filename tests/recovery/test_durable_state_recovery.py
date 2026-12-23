# SPDX-License-Identifier: Apache-2.0
"""Durable state survives a killed process, a restart and a change of release.

A child process does one step and is killed at a known point. The parent then
opens the same files, as a restarted proxy does. No step is timed: the child
reports that it reached its point, and only then is it killed.

``fixtures/state_schema_v1_37_0.json`` is the schema that release 1.37.0
creates. It guards the way back: that release must be able to write to a store
that the current code created.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import fields
from pathlib import Path

import pytest

from tokenpak.context.codec import HandoffCodecError
from tokenpak.context.store import ContextStore
from tokenpak.proxy import execution_ledger, held_route, reroute
from tokenpak.proxy import monitor as monitor_module
from tokenpak.proxy.monitor import Monitor
from tokenpak.proxy.tokenpak_guard import orchestrator, reservation
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals
from tokenpak.proxy.tokenpak_guard.pending import PendingStore
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig
from tokenpak.proxy.tokenpak_guard.rolling_caps import RollingCapsConfig

# A child process imports the package again, which takes long on a busy computer.
pytestmark = pytest.mark.timeout(180)

MODEL = "claude-sonnet-4-6"
WORK = {"role": "user", "content": "work\n" + "word " * 30_000}
ANSWER = {"role": "assistant", "content": "ok"}
PRIOR = json.loads(
    (Path(__file__).parent / "fixtures" / "state_schema_v1_37_0.json").read_text(encoding="utf-8")
)
WAIT = 60
SPAWN = multiprocessing.get_context("spawn")


def ask(db, *replies, session="session"):
    """Send the held work, or the held work and ``replies``, through the guard."""
    cfg = SpendGuardConfig(audit_db_path=str(db), rolling_caps_enabled=False)
    cfg.default_context_window_percent = 1  # A small request is enough for a hold.
    messages = [WORK]
    for reply in replies:
        messages += [ANSWER, {"role": "user", "content": reply}]
    body = json.dumps({"model": MODEL, "max_tokens": 16, "messages": messages}).encode()
    return orchestrator.evaluate(body, MODEL, session, {}, config=cfg)


def sql(db, query, *args):
    with closing(sqlite3.connect(db)) as conn, conn:
        return conn.execute(query, args).fetchall()


def statuses(db):
    return [row[0] for row in sql(db, "SELECT status FROM pending_requests ORDER BY created_at")]


def killed_at_its_point(step, *args):
    """Run ``step(reached, *args)`` in a process and kill it where it reports."""
    receive, send = SPAWN.Pipe(duplex=False)
    child = SPAWN.Process(target=step, args=(send, *args), daemon=True)
    child.start()
    send.close()  # A child that fails closes the last writer, and recv() raises.
    try:
        assert receive.poll(WAIT), "the child did not reach its point"
        return receive.recv()
    finally:
        child.kill()
        child.join(WAIT)
        receive.close()


def stop_here(reached, value=None):
    reached.send(value)
    time.sleep(2 * WAIT)  # The parent kills this process before the end.


# --- Holds and approvals ----------------------------------------------------


def _approve_together(barrier, results, db, reply, owner, name):
    consume = getattr(owner, name)

    def together(self, *args, **kwargs):
        barrier.wait(WAIT)  # Each process has read the hold as pending.
        return consume(self, *args, **kwargs)

    setattr(owner, name, together)
    results.put(ask(db, reply).kind)


@pytest.mark.parametrize(
    "reply, owner, name",
    [
        ("yes", ContextApprovals, "consume_held"),
        ("[TPK: allow=once]", ContextApprovals, "consume_held"),
    ],
)
def test_processes_use_one_hold_once(tmp_path, reply, owner, name):
    db = tmp_path / "guard.db"
    assert ask(db).kind == "block"
    barrier, results = SPAWN.Barrier(3), SPAWN.Queue()
    workers = [
        SPAWN.Process(
            target=_approve_together, args=(barrier, results, db, reply, owner, name), daemon=True
        )
        for _ in range(3)
    ]
    try:
        for worker in workers:
            worker.start()
        kinds = [results.get(timeout=WAIT) for _ in workers]
    finally:
        for worker in workers:
            worker.join(30)
            worker.kill()
    assert kinds.count("replay") == 1
    assert not {"forward", "forward_modified"} & set(kinds)


def test_the_same_turn_of_another_process_is_no_added_text(tmp_path, monkeypatch):
    """The other process records the turn between the two reads of this one."""
    store, other = (ContextApprovals(str(tmp_path / "guard.db")) for _ in range(2))
    read = store.reply_used

    def read_then_other_writes(key, reply_hash):
        found = read(key, reply_hash)
        other.text_added(key, "turn", "whole")
        return found

    monkeypatch.setattr(store, "reply_used", read_then_other_writes)
    assert not store.text_added_readonly("key", "turn", "whole")
    assert store.text_added_readonly("key", "turn", "whole and more")


def _killed_inside_the_approval(reached, db):
    # The hold is already marked in the open transaction when the grant is saved.
    ContextApprovals._insert_grant_in_tx = lambda *a, **k: stop_here(reached)
    ask(db, "[TPK: allow=session]")


def test_a_kill_before_the_commit_keeps_the_hold_usable_once(tmp_path):
    db = tmp_path / "guard.db"
    ask(db)
    killed_at_its_point(_killed_inside_the_approval, db)
    assert statuses(db) == ["pending"]
    assert sql(db, "SELECT count(*) FROM context_approvals") == [(0,)]
    assert ask(db, "yes").kind == "replay"
    assert ask(db, "yes").kind == "block"


def _killed_after_the_approval(reached, db):
    stop_here(reached, ask(db, "yes").kind)


def test_a_kill_after_the_commit_keeps_the_approval_used(tmp_path):
    """The send of this approval is unknown. The same reply must not send again."""
    db = tmp_path / "guard.db"
    ask(db)
    assert killed_at_its_point(_killed_after_the_approval, db) == "replay"
    assert statuses(db) == ["consumed"]
    assert ask(db, "yes").kind == "block"
    assert statuses(db) == ["consumed", "pending"]


def _killed_after_a_grant(reached, db):
    stop_here(reached, ask(db, "[TPK: allow=session]").kind)


def test_a_grant_survives_a_kill_and_ends_with_a_cancel(tmp_path):
    db = tmp_path / "guard.db"
    ask(db)
    assert killed_at_its_point(_killed_after_a_grant, db) == "replay"
    assert ask(db, "next").kind == "forward"
    assert ask(db, "next", "[TPK: cancel]").kind == "cancel"
    assert sql(db, "SELECT count(*) FROM context_approvals") == [(0,)]
    assert ask(db, "another").kind == "block"


def test_a_canceled_hold_is_never_sent(tmp_path):
    db = tmp_path / "guard.db"
    pending = ask(db).pending_id
    assert ask(db, "[TPK: cancel]").kind == "cancel"
    assert statuses(db) != ["pending"]
    assert not PendingStore(str(db)).consume(pending)


def test_an_expired_grant_gives_no_access(tmp_path):
    db = tmp_path / "guard.db"
    ask(db)
    ask(db, "[TPK: allow=15m]")
    assert ask(db, "next").kind == "forward"
    sql(db, "UPDATE context_approvals SET expires_at = ?", time.time() - 1)
    assert ask(db, "another").kind == "block"


@pytest.mark.parametrize(
    "reply, write",
    [
        ("yes", "UPDATE ON pending_requests"),
        ("[TPK: allow=session]", "INSERT ON context_approvals"),
    ],
)
def test_a_failed_write_does_not_use_the_hold(tmp_path, reply, write):
    db = tmp_path / "guard.db"
    ask(db)
    sql(db, f"CREATE TRIGGER full BEFORE {write} BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    # The entry point of the proxy turns this error into a refusal.
    with pytest.raises(sqlite3.Error, match="disk full"):
        ask(db, reply)
    assert statuses(db) == ["pending"]
    assert sql(db, "SELECT count(*) FROM context_approvals") == [(0,)]
    sql(db, "DROP TRIGGER full")
    assert ask(db, "yes").kind == "replay"
    assert ask(db, "yes").kind == "block"


# --- Reservations and accounting --------------------------------------------


NO_CAPS = {field.name: 0 for field in fields(RollingCapsConfig) if field.name.startswith("per_")}


def reserve(folder, cost=4.0, guard="guard.db"):
    store = reservation.ReservationStore(folder / guard, folder / "monitor.db")
    return store.reserve(
        session_id="s",
        agent_id="a",
        owner_instance_id="o",
        request_id="r",
        projection=reservation.Projection(cost, 3, 2, 1),
        caps=RollingCapsConfig(**{**NO_CAPS, "per_agent_max_cost_usd": 10}),
        ttl_seconds=600,
    )


@pytest.fixture
def monitor(tmp_path):
    assert monitor_module._stop_db_write_queue(timeout=30)
    monitor = Monitor(tmp_path / "monitor.db")
    yield monitor
    assert monitor.stop(timeout=30)
    with monitor_module._DB_LOCK:
        if monitor_module._DB_CONNECTION is not None:
            monitor_module._DB_CONNECTION.close()
        monitor_module._DB_CONNECTION = None
        monitor_module._DB_CONNECTION_PATH = None


def record(monitor, ref, cost):
    monitor.log(
        model="m",
        input_tokens=3,
        output_tokens=2,
        cost=cost,
        cache_read_tokens=1,
        latency_ms=1,
        status_code=200,
        endpoint="/v1/messages",
        session_id="s",
        agent_id="a",
        reservation_ref=ref,
    )
    assert monitor.flush(timeout=30)


def _killed_while_it_sends(reached, folder):
    ref, _ = reserve(folder, cost=8.0)
    stop_here(reached, ref)


def test_an_unknown_send_keeps_its_budget_until_one_late_result(tmp_path, monitor):
    ref = killed_at_its_point(_killed_while_it_sends, tmp_path)
    denied, breach = reserve(tmp_path)
    assert denied is None and breach.reserved_active == 8.0

    record(monitor, ref, 1.0)
    record(monitor, ref, 1.0)  # The same result again, for example after a restart.
    query = "SELECT count(*), sum(estimated_cost) FROM requests"
    assert sql(tmp_path / "monitor.db", query) == [(1, 1.0)]
    query = "SELECT status FROM budget_reservations"
    assert sql(tmp_path / "guard.db", query) == [("settled",)]
    admitted, breach = reserve(tmp_path)
    assert admitted is not None and breach is None


def test_a_result_that_could_not_be_written_is_written_later_once(tmp_path, monitor):
    """Until then the reservation holds the budget, also for a restarted proxy."""
    ledger = tmp_path / "monitor.db"
    ref, _ = reserve(tmp_path, cost=8.0)
    sql(
        ledger,
        "CREATE TRIGGER full BEFORE INSERT ON requests BEGIN SELECT RAISE(ABORT, 'disk full'); END",
    )
    record(monitor, ref, 1.0)
    assert monitor_module.recording_fault(ledger) is not None
    assert sql(ledger, "SELECT count(*) FROM requests") == [(0,)]
    denied, breach = reserve(tmp_path)
    assert denied is None and breach.reserved_active == 8.0

    sql(ledger, "DROP TRIGGER full")
    assert [monitor_module.recording_fault(ledger) for _ in range(2)] == [None, None]
    query = "SELECT count(*), sum(estimated_cost) FROM requests"
    assert sql(ledger, query) == [(1, 1.0)]
    assert sql(tmp_path / "guard.db", "SELECT status FROM budget_reservations") == [("settled",)]


def _killed_after_the_plan(reached, _folder):
    execution_ledger.begin_plan("plan", request_id="r")
    stop_here(reached)


def test_a_killed_plan_is_reported_once_and_not_sent(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_DB", str(tmp_path / "ledger.db"))
    execution_ledger._SCHEMA_READY.clear()
    killed_at_its_point(_killed_after_the_plan, tmp_path)
    assert [p["tip_plan_id"] for p in execution_ledger.recover_orphaned_plans()] == ["plan"]
    assert execution_ledger.recover_orphaned_plans() == []
    assert execution_ledger.check_restart_recovered_failure("plan") is not None
    assert execution_ledger.check_restart_recovered_failure("plan") is None


# --- Context store ----------------------------------------------------------


def publish(db):
    return ContextStore(db).put_batch_atomic(
        [(b"one", "k", "s"), (b"two", "k", "s")], writer="w", recipients=["r"], grant_id="m"
    )


def _killed_between_two_objects(reached, db):
    insert, done = ContextStore._insert_scoped_one_in_tx, []

    def one_then_stop(self, *args, **kwargs):
        if done:
            stop_here(reached)
        done.append(1)
        return insert(self, *args, **kwargs)

    ContextStore._insert_scoped_one_in_tx = one_then_stop
    publish(db)


def test_a_killed_publication_leaves_no_part(tmp_path):
    db = tmp_path / "ctx.db"
    ContextStore(db).put(b"before", writer="w", recipients=["r"])
    killed_at_its_point(_killed_between_two_objects, db)
    for table in ("ctx_manifests", "ctx_scoped_grants", "ctx_scoped_blobs"):
        assert sql(db, f"SELECT count(*) FROM {table}") == [(0,)]
    assert ContextStore(db).verify_audit_chain()
    assert len(publish(db)) == 2  # The same identity is still free.


def _killed_after_a_revoke(reached, db):
    stop_here(reached, ContextStore(db).revoke_grant("m", writer="w"))


def test_a_revoked_grant_stays_revoked_after_a_kill(tmp_path):
    db = tmp_path / "ctx.db"
    digests = [entry.sha256 for entry in publish(db)]
    store = ContextStore(db)
    claim = dict(parent_grant_id="m", recipient="r", claim_recipient="session")
    store.claim_grants_atomic(digests, **claim)
    read = dict(recipient="session", require_claim=True)
    assert store.resolve_chunk(digests[0], **read) == b"one"

    killed_at_its_point(_killed_after_a_revoke, db)
    with pytest.raises(HandoffCodecError):
        store.resolve_chunk(digests[0], **read)
    with pytest.raises(HandoffCodecError):
        store.claim_grants_atomic(digests, **claim)
    with pytest.raises(HandoffCodecError, match="already exists"):
        publish(db)  # A revoked identity is not used again.
    assert store.verify_audit_chain()


# --- Handoff files ----------------------------------------------------------


def handoff(folder, summary):
    config = reroute.RerouteConfig(handoff_dir=str(folder))
    return reroute.persist_handoff_pak({"summary": summary}, "seed", config, "session")


def _killed_before_the_file_is_replaced(reached, folder):
    os.replace = lambda *a, **k: stop_here(reached)
    handoff(folder, "new")


def test_a_killed_handoff_keeps_the_older_file_whole(tmp_path):
    saved = Path(handoff(tmp_path, "old"))
    before = saved.read_bytes()
    killed_at_its_point(_killed_before_the_file_is_replaced, tmp_path)
    assert saved.read_bytes() == before
    assert handoff(tmp_path, "new") == str(saved)
    assert json.loads(saved.read_text(encoding="utf-8"))["pak"] == {"summary": "new"}


# --- Change of release ------------------------------------------------------

# What the current code adds to a table of the prior release. Only a column with a
# default fits, and only if the prior release names its columns when it inserts.
ADDED = {"pending_requests": {"held_route": ("TEXT", True, "''", 0)}}


def create_prior(path, name):
    with closing(sqlite3.connect(path)) as conn, conn:
        for statement in PRIOR[name]["sql"]:
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {PRIOR[name]['user_version']}")


def shape(path):
    """The columns, unique keys, triggers and version that limit an older writer."""
    with closing(sqlite3.connect(path)) as conn:
        names = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        tables = {}
        for name in names:
            columns = {
                row[1]: (row[2].upper(), bool(row[3]), row[4], row[5])
                for row in conn.execute(f"PRAGMA table_info({name})")
            }
            unique = {
                tuple(column[2] for column in conn.execute(f"PRAGMA index_info({index[1]})"))
                for index in conn.execute(f"PRAGMA index_list({name})")
                if index[2]
            }
            triggers = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (name,)
            ).fetchall()
            tables[name] = (columns, unique, set(triggers))
        return tables, conn.execute("PRAGMA user_version").fetchone()[0]


def _create_guard(folder):
    ask(folder / "spend_guard.db")
    ask(folder / "spend_guard.db", "[TPK: allow=session]")
    Monitor(folder / "monitor.db")
    assert reserve(folder, guard="spend_guard.db")[0] is not None
    return folder / "spend_guard.db"


def _create_monitor(folder):
    _create_guard(folder)
    return folder / "monitor.db"


def _create_plans(folder):
    execution_ledger._SCHEMA_READY.clear()
    execution_ledger.begin_plan("plan")
    return folder / "execution_ledger.db"


def _create_context(folder):
    publish(folder / "ctx_store.db")
    return folder / "ctx_store.db"


def _create_runs(folder):
    pytest.importorskip("pydantic")
    from tokenpak.orchestration.dispatch.ledger.db import RunLedger

    RunLedger(folder / "runs.db").close()
    return folder / "runs.db"


CREATE = {
    "spend_guard": _create_guard,
    "monitor": _create_monitor,
    "execution_ledger": _create_plans,
    "ctx_store": _create_context,
    "runs": _create_runs,
}


@pytest.mark.parametrize("upgraded", [False, True], ids=["new store", "upgraded store"])
@pytest.mark.parametrize("name", CREATE)
def test_the_prior_release_can_write_to_a_current_store(tmp_path, monkeypatch, name, upgraded):
    """After a rollback, each statement of the prior release must still fit."""
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_DB", str(tmp_path / "execution_ledger.db"))
    if upgraded:
        create_prior(tmp_path / f"{name}.db", name)
    current, version = shape(CREATE[name](tmp_path))
    create_prior(tmp_path / "prior.db", name)
    prior, prior_version = shape(tmp_path / "prior.db")

    assert version == prior_version
    for table, (columns, unique, triggers) in prior.items():
        now_columns, now_unique, now_triggers = current[table]
        # Some statements of the prior release name no columns, so a new one breaks them.
        assert now_columns == {**columns, **ADDED.get(table, {})}, table
        assert now_unique == unique, table
        assert now_triggers == triggers, table


def copy_as_prior(source, db):
    """Copy the holds and used replies of ``source``, as the prior release writes them."""
    for table in ("pending_requests", "expired_approval_uses"):
        with closing(sqlite3.connect(db)) as conn, conn:
            names = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
            names = ", ".join(name for name in names if name not in ADDED.get(table, {}))
            for row in sql(source, f"SELECT {names} FROM {table}"):
                marks = ",".join("?" * len(row))
                conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", row)


@pytest.mark.parametrize("store", ["prior", "current"])
def test_a_waiting_hold_of_the_prior_release_is_dropped_and_not_sent(tmp_path, store):
    """It does not say where it was going. Its request gets a new hold, used once.

    The current store is one that went back to the prior release and came again.
    """
    source, db = tmp_path / "source.db", tmp_path / "spend_guard.db"
    ask(source)
    if store == "prior":
        create_prior(db, "spend_guard")
    else:
        ask(db)
        sql(db, "DELETE FROM pending_requests")
    copy_as_prior(source, db)
    assert statuses(db) == ["pending"]

    ((pending,),) = sql(db, "SELECT pending_id FROM pending_requests")
    guard = PendingStore(str(db))
    assert not guard.consume(pending)
    for reply in ("yes", "[TPK: allow=once]", "[TPK: allow=session]"):
        assert ask(db, reply).kind not in ("replay", "forward", "forward_modified")
        assert sql(db, "SELECT count(*) FROM context_approvals") == [(0,)]
    assert statuses(db) == ["pending"]

    # The proxy asks this before each replay.
    route = held_route.describe("/v1/messages", "https://api.anthropic.com/v1/messages", {})
    refused = held_route.refuse_other_route(guard.get_by_id(pending), route, str(db))
    assert refused.kind == "block"
    assert statuses(db) == ["retired"]
    assert ask(db).kind == "block"
    assert statuses(db) == ["retired", "pending"]
    assert [ask(db, "yes").kind for _ in range(3)] == ["replay", "block", "block"]


def test_a_used_hold_of_the_prior_release_stays_used(tmp_path):
    source, db = tmp_path / "source.db", tmp_path / "spend_guard.db"
    ask(source)
    ask(source, "yes")
    create_prior(db, "spend_guard")
    copy_as_prior(source, db)
    assert statuses(db) == ["consumed"]
    assert [ask(db, "yes").kind for _ in range(3)] == ["block"] * 3

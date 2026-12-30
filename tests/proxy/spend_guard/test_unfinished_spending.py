# SPDX-License-Identifier: Apache-2.0
"""Only a confirmed cleanup deletes unfinished spending records, and only old ones."""

import io
import json
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime

import httpx
import pytest

from tokenpak import _interactive
from tokenpak.cli.commands import cleanup
from tokenpak.proxy.tokenpak_guard import _historical, reservation
from tokenpak.proxy.tokenpak_guard.reservation import (
    Projection,
    ReservationStore,
    ReservationUnavailable,
    _ReservationStoreFull,
)

from .test_durable_reservations import _caps, _reserve

DAY = 24 * 3600
RESERVATIONS, COVERAGE = "budget_reservations", "budget_guard_coverage"
#: The deletion of 1.39.1, for a store that both versions use.
DELETE_1_39 = (
    "DELETE FROM budget_reservations WHERE reservation_id IN "
    "(SELECT reservation_id FROM budget_reservations WHERE ledger_key=? "
    "AND CASE WHEN status IN ('settled', 'released') THEN settled_at "
    "ELSE expires_at END < ? LIMIT 1000)",
    "DELETE FROM budget_guard_coverage WHERE coverage_id IN "
    "(SELECT coverage_id FROM budget_guard_coverage WHERE ledger_key=? "
    "AND COALESCE(ended_at, started_at) < ? LIMIT 1000)",
)


@pytest.fixture
def store(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    for name in ("TOKENPAK_CONFIG", "TOKENPAK_GUARD_AUDIT_DB", "TOKENPAK_SPEND_GUARD_AUDIT_DB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOKENPAK_DB", str(tmp_path / "monitor.db"))
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)
    return ReservationStore(home / "spend_guard.db", ledger(tmp_path / "monitor.db"))


def ledger(path):
    from tokenpak.proxy import monitor as module

    assert module._stop_db_write_queue(timeout=3)
    monitor = module.Monitor(path)
    assert monitor.stop(timeout=3)
    return monitor.db_path


def sql(store, text, *values):
    with closing(sqlite3.connect(store.path)) as db, db:
        return db.execute(text, values).fetchall()


def request(store, days, *, cost=4.0, ended=True):
    """A request that was sent *days* ago and has no usage."""
    coverage = store.begin_request("session-a", "instance-a")
    ref, breach = _reserve(store, Projection(cost, 3, 2, 1), caps=_caps())
    assert breach is None
    store.attempted_send(coverage, ref)
    if ended:
        store.finish_request(coverage)
    then = time.time() - days * DAY
    sql(
        store,
        f"UPDATE {RESERVATIONS} SET created_at=?, expires_at=? WHERE reservation_id=?",
        then,
        then,
        ref.reservation_id,
    )
    sql(
        store,
        f"UPDATE {COVERAGE} SET started_at=?, ended_at=? WHERE coverage_id=?",
        then,
        then if ended else None,
        coverage,
    )
    return coverage, ref


def left(store):
    return (
        {key for (key,) in sql(store, f"SELECT coverage_id FROM {COVERAGE}")},
        {key for (key,) in sql(store, f"SELECT reservation_id FROM {RESERVATIONS}")},
    )


def keys(*requests):
    return {coverage for coverage, _ in requests}, {ref.reservation_id for _, ref in requests}


def run(capsys, expect=0, **options):
    options = {"apply": False, "yes": False, "older_than": None, "output_json": False, **options}
    assert cleanup.run_cleanup(**options) == expect
    return "".join(capsys.readouterr())


def answer(monkeypatch, text):
    monkeypatch.setattr(_interactive, "_interactive_menu_allowed", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))


def test_the_list_shows_the_number_and_the_sum_and_deletes_nothing(store, capsys):
    both = [request(store, 31, cost=1.25), request(store, 400, cost=2.5, ended=False)]
    both += [request(store, 29, cost=50)]
    before = left(store)
    text = "2 unfinished spending records older than 30 days, estimated $3.75 in total"
    offer = run(capsys)
    assert f"{text}: no change: select with --unfinished-spending" in offer
    assert "--apply --unfinished-spending" not in offer
    shown = run(capsys, unfinished_spending=True)
    assert f"{text}: can be deleted" in shown
    assert "To do this: tokenpak cleanup --apply --unfinished-spending" in shown
    assert left(store) == before == keys(*both)


@pytest.mark.parametrize("options", [{}, {"older_than": "90d"}, {"scrub_guard": True}])
def test_no_other_cleanup_deletes_them(store, capsys, options):
    old = request(store, 400)
    run(capsys, apply=True, yes=True, **options)
    assert left(store) == keys(old)


def test_only_a_yes_deletes_them(store, capsys, monkeypatch):
    old, young = request(store, 30.1), request(store, 29.9)
    select = {"unfinished_spending": True, "apply": True}
    for text in ("", "n\n"):
        answer(monkeypatch, text)
        out = run(capsys, 1, **select)
        assert (
            "Delete 1 unfinished spending record older than 30 days, estimated $4.00 in total"
        ) in out
        assert str(store.path) in out and "Nothing was changed" in out
    monkeypatch.setattr(_interactive, "_interactive_menu_allowed", lambda: False)
    assert "--apply needs --yes" in run(capsys, 2, **select)
    assert left(store) == keys(old, young)
    answer(monkeypatch, "y\n")
    assert "deleted" in run(capsys, **select)
    assert left(store) == keys(young)


def test_yes_as_a_flag_deletes_them_and_gives_a_receipt(store, capsys):
    request(store, 31)
    request(store, 31, ended=False)
    sql(store, f"UPDATE {RESERVATIONS} SET status='settled', settled_at=?", time.time())
    request(store, 31)
    ((generation,),) = sql(store, "SELECT generation FROM budget_reservation_generation")
    receipt = json.loads(
        run(capsys, unfinished_spending=True, apply=True, yes=True, output_json=True)
    )
    (target,) = receipt["targets"]
    assert (target["kind"], target["outcome"], target["count"]) == (
        "unfinished_spending",
        "done",
        2,
    )
    # The request without an end has a finished reservation, so it has no open amount.
    assert (target["estimated_cost_usd"], target["without_amount"]) == (4.0, 1)
    assert target["older_than_days"] == 30
    coverage, reservations = left(store)
    # The third request already deleted the coverage of the first one, which is finished.
    assert coverage == set() and len(reservations) == 2
    assert sql(store, "SELECT generation FROM budget_reservation_generation") == [(generation + 1,)]


def test_the_coverage_goes_and_stays_with_its_open_reservation(store, capsys):
    coverage, ref = request(store, 29)
    sql(store, f"UPDATE {COVERAGE} SET started_at=0, ended_at=NULL")
    run(capsys, unfinished_spending=True, apply=True, yes=True)
    assert left(store) == keys((coverage, ref))
    sql(store, f"UPDATE {RESERVATIONS} SET expires_at=0")
    sql(store, f"UPDATE {COVERAGE} SET ended_at=1")
    run(capsys, unfinished_spending=True, apply=True, yes=True)
    assert left(store) == (set(), set())


def test_records_of_other_shapes(store, capsys):
    """An unknown status is unfinished. An age that is no number is not old."""
    odd = [request(store, 31) for _ in range(4)]
    for (_, ref), change in zip(
        odd, ("status='new'", "status='expired'", "expires_at='x'", "reserved_cost_usd=-1")
    ):
        sql(store, f"UPDATE {RESERVATIONS} SET {change} WHERE reservation_id=?", ref.reservation_id)
    out = run(capsys, unfinished_spending=True, apply=True, yes=True)
    assert "3 unfinished" in out and "$8.00 in total (1 without an amount)" in out
    assert left(store) == keys(odd[2])


def test_a_longer_window_of_a_limit_keeps_them(store, capsys, monkeypatch):
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ROLLING_WINDOW_SECONDS", str(60 * DAY))
    request(store, 61)
    young = request(store, 59)
    out = run(capsys, unfinished_spending=True, apply=True, yes=True)
    assert "1 unfinished spending record older than 60 days" in out
    assert left(store) == keys(young)


@pytest.mark.parametrize(
    "other",
    [
        {"older_than": "90d"},
        {"recovery_records": ["a.json"]},
        {"guard_records": ["tpg_0"]},
        {"scrub_guard": True},
        {"show_policy": True},
    ],
)
def test_it_is_a_choice_of_its_own(store, capsys, other):
    old = request(store, 31)
    out = run(capsys, 2, unfinished_spending=True, apply=True, yes=True, **other)
    assert "Use --unfinished-spending on its own" in out
    assert left(store) == keys(old)


def test_a_running_proxy_stops_it(store, capsys, monkeypatch):
    old = request(store, 31)
    answers = [None, "the proxy runs"]  # it starts after the look
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: answers.pop(0) if answers else "it runs")
    for _ in range(2):
        out = run(capsys, 1, unfinished_spending=True, apply=True, yes=True)
        assert "no change: " in out and "runs" in out
    assert left(store) == keys(old)


def test_another_process_can_change_the_store_after_the_look(store):
    """Two cleanups, or a request that got its result late: the second one deletes nothing."""
    old = request(store, 31), request(store, 31)
    before = time.time() - 30 * DAY
    found = _historical.find_unfinished(store.path, before)
    with pytest.raises(ValueError, match="confirm"):
        _historical.delete_unfinished(store.path, before, found.fingerprint)
    with closing(sqlite3.connect(store.path)) as other:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(_historical.GuardStoreError, match="another program uses it"):
            _historical.delete_unfinished(store.path, before, found.fingerprint, confirmed=True)
        other.rollback()
    assert left(store) == keys(*old)
    assert store.release_unsent(old[0][1])
    with pytest.raises(_historical.SelectionChanged):
        _historical.delete_unfinished(store.path, before, found.fingerprint, confirmed=True)
    assert left(store) == keys(*old)


CHANGES = {
    "its request ends": "UPDATE {} SET ended_at=2, state='awaiting_usage'",
    "its workload is recorded": "UPDATE {} SET workload_json='changed'",
    "its request goes": "DELETE FROM {}",
}


@pytest.mark.parametrize("change", CHANGES)
def test_a_change_of_the_linked_request_changes_the_list(store, change):
    """Every row that goes is compared, not only those that are counted."""
    request(store, 31, ended=False)
    before = time.time() - 30 * DAY
    found = _historical.find_unfinished(store.path, before)
    sql(store, CHANGES[change].format(COVERAGE))
    now = left(store)
    with pytest.raises(_historical.SelectionChanged):
        _historical.delete_unfinished(store.path, before, found.fingerprint, confirmed=True)
    assert left(store) == now


def test_a_request_that_ends_after_the_list(store):
    coverage, ref = request(store, 31, ended=False)
    before = time.time() - 30 * DAY
    found = _historical.find_unfinished(store.path, before)
    store.finish_request(coverage)
    with pytest.raises(_historical.SelectionChanged):
        _historical.delete_unfinished(store.path, before, found.fingerprint, confirmed=True)
    assert left(store) == keys((coverage, ref))


def commit(store, ref, days):
    """The usage is in the ledger, but the proxy died before the settlement."""
    then = datetime.fromtimestamp(time.time() - days * DAY).isoformat()
    with closing(sqlite3.connect(store.monitor_path)) as db, db:
        db.execute(
            "INSERT INTO requests (timestamp, model, request_type, guard_reservation_id, "
            "guard_ledger_key) VALUES (?, 'm', 'chat', ?, ?)",
            (then, ref.reservation_id, store.ledger_key),
        )


@pytest.mark.parametrize("status", ["active", "settled"])
def test_recorded_usage_inside_the_window_keeps_its_records(store, capsys, status):
    """The time limit ended before the window. The usage has a time inside it."""
    kept, gone = request(store, 30.001, ended=False), request(store, 33, ended=False)
    commit(store, kept[1], 29.999)
    commit(store, gone[1], 32)
    sql(store, f"UPDATE {RESERVATIONS} SET status=?, settled_at=?", status, time.time())
    run(capsys, unfinished_spending=True, apply=True, yes=True)
    coverage, reservations = left(store)
    assert coverage == keys(kept)[0]
    assert reservations == keys(*([kept] if status == "active" else [kept, gone]))[1]


def test_a_request_that_ended_inside_the_window_keeps_its_hold(store, capsys):
    kept = request(store, 40)
    sql(store, f"UPDATE {COVERAGE} SET ended_at=?", time.time() - 29 * DAY)
    assert "can still need" in run(capsys, unfinished_spending=True, apply=True, yes=True)
    assert left(store) == keys(kept)


def test_without_their_ledger_they_stay_for_a_second_window(store, capsys, monkeypatch):
    """Nothing tells then whether usage was recorded after the time limit."""
    kept, _ = request(store, 59.99), request(store, 60.01)
    monkeypatch.setenv("TOKENPAK_DB", str(store.path.with_name("other.db")))
    assert "1 unfinished" in run(capsys, unfinished_spending=True, apply=True, yes=True)
    assert left(store) == keys(kept)


def test_a_store_of_another_home_is_only_listed(store, capsys, monkeypatch, tmp_path):
    """Its limits can look back for longer than those of the present home."""
    old = request(store, 400)
    select = {"unfinished_spending": True, "guard_store": str(store.path)}
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "other"))
    for options in (select, {**select, "apply": True, "yes": True}):
        out = run(capsys, 1 if options.get("apply") else 0, **options)
        assert "1 unfinished" in out and "TOKENPAK_HOME set to the home that uses it" in out
    assert "select with" not in run(capsys, guard_store=str(store.path)).split("nfinished")[1]
    assert left(store) == keys(old)
    monkeypatch.setenv("TOKENPAK_HOME", str(store.path.parent))
    run(capsys, **select, apply=True, yes=True)
    assert left(store) == (set(), set())


def _old_home(tmp_path, monkeypatch):
    """A user folder where ~/.tokenpak has an old record with usage, and a window of 45 days."""
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    for name in ("TOKENPAK_HOME", "TOKENPAK_DB", "TOKENPAK_MONITOR_DB"):
        monkeypatch.delenv(name, raising=False)
    old = _home(tmp_path / ".tokenpak", 45)
    record = request(old, 35, ended=False)
    commit(old, record[1], 34)
    return old, record


def _home(folder, days):
    folder.mkdir()
    limits = {"rolling_caps_window_seconds": days * DAY}
    (folder / "config.yaml").write_text(json.dumps({"spend_guard": limits}))
    return ReservationStore(folder / "spend_guard.db", ledger(folder / "monitor.db"))


@pytest.mark.parametrize("named", [False, True])
def test_only_the_store_that_the_settings_use_is_cleaned(
    store, tmp_path, monkeypatch, capsys, named
):
    """~/.tokenpak beside ~/.tpk is found, but only its own settings know its limits."""
    old, record = _old_home(tmp_path, monkeypatch)
    present = _home(tmp_path / ".tpk", 1)
    request(present, 35)
    select = {"unfinished_spending": True, "apply": True, "yes": True}
    if named:
        select["guard_store"] = str(old.path)
    out = run(capsys, int(named), **select)
    assert "TOKENPAK_HOME set to" in out and left(old) == keys(record)
    assert (left(present) == (set(), set())) == (not named)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tokenpak"))
    assert "none is older than 45 days" in run(capsys, unfinished_spending=True)
    # Old enough for its own window, the record goes with the settings of its home.
    sql(old, f"UPDATE {RESERVATIONS} SET expires_at=1")
    sql(old, f"UPDATE {COVERAGE} SET started_at=1")
    with closing(sqlite3.connect(old.monitor_path)) as db, db:
        db.execute("UPDATE requests SET timestamp='2001-01-01T00:00:00'")
    run(capsys, **select)
    assert left(old) == (set(), set())


def test_a_user_with_the_old_folder_only_can_clean_it(store, tmp_path, monkeypatch, capsys):
    old, record = _old_home(tmp_path, monkeypatch)
    gone = request(old, 50)
    run(capsys, unfinished_spending=True, apply=True, yes=True)
    assert left(old) == keys(record) and gone[0] not in left(old)[0]
    assert not (tmp_path / ".tpk").exists()


def test_a_store_that_the_settings_no_longer_use_after_the_question_stays(
    store, capsys, monkeypatch, tmp_path
):
    old = request(store, 31)
    other = str(tmp_path / "other.db")
    monkeypatch.setattr(
        cleanup, "_ask", lambda *_: monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", other) or True
    )
    monkeypatch.setattr(_interactive, "_interactive_menu_allowed", lambda: True)
    out = run(capsys, 1, unfinished_spending=True, apply=True)
    assert "nothing was deleted" in out and left(store) == keys(old)


def test_a_ledger_that_cannot_be_read_stops_the_cleanup(store, capsys):
    old = request(store, 31)
    store.monitor_path.write_bytes(b"no database" * 1000)
    out = run(capsys, 1, unfinished_spending=True, apply=True, yes=True)
    assert "request ledger" in out and left(store) == keys(old)


def test_usage_that_is_recorded_after_the_question_keeps_them(store, capsys, monkeypatch):
    old = request(store, 31, ended=False)
    monkeypatch.setattr(cleanup, "_ask", lambda *_: commit(store, old[1], 1) or True)
    monkeypatch.setattr(_interactive, "_interactive_menu_allowed", lambda: True)
    out = run(capsys, 1, unfinished_spending=True, apply=True)
    assert "nothing was deleted" in out and left(store) == keys(old)


@pytest.mark.parametrize("name", ["ROLLING", "SESSION", "file"])
def test_a_longer_window_after_the_question_keeps_them(store, capsys, monkeypatch, name):
    old = request(store, 31)
    config = store.path.with_name("config.json")
    config.write_text("{}")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))

    def ask(*_):
        if name == "file":
            limit = {"rolling_caps_window_seconds": 60 * DAY}
            config.write_text(json.dumps({"spend_guard": limit}))
        else:
            variable = f"TOKENPAK_SPEND_GUARD_{name}_WINDOW_SECONDS"
            monkeypatch.setenv(variable, str(60 * DAY))
        return True

    monkeypatch.setattr(cleanup, "_ask", ask)
    monkeypatch.setattr(_interactive, "_interactive_menu_allowed", lambda: True)
    out = run(capsys, 1, unfinished_spending=True, apply=True)
    assert "nothing was deleted" in out and "60 days" in out
    assert left(store) == keys(old)


def test_a_wrong_setting_is_named_in_the_list(store, capsys, monkeypatch):
    old = request(store, 31)
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ROLLING_WINDOW_SECONDS", "soon")
    assert "TOKENPAK_SPEND_GUARD_ROLLING_WINDOW_SECONDS" in run(capsys)
    assert "ROLLING_WINDOW" in run(capsys, 1, unfinished_spending=True, apply=True, yes=True)
    assert left(store) == keys(old)


def test_a_store_of_an_unknown_layout_stays(store, capsys):
    old = request(store, 31)
    sql(store, "CREATE TABLE other (id)")
    assert "does not know" in run(capsys, 1, unfinished_spending=True, apply=True, yes=True)
    assert left(store) == keys(old)


@pytest.mark.parametrize("days", [2, 31])
def test_a_store_full_of_unfinished_records_names_the_cleanup(
    recording_proxy, tmp_path, monkeypatch, capsys, days
):
    path = tmp_path / "home" / "spend_guard.db"
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(path))
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_WINDOW_SECONDS", "3600")
    from tokenpak.proxy.tokenpak_guard import request_accounting

    class Small(ReservationStore):
        limit = 100

        def __init__(self, *args, **options):
            super().__init__(*args, **options | {"max_records": self.limit})

    monkeypatch.setattr(request_accounting, "ReservationStore", Small)
    recording_proxy.answer = lambda _: httpx.Response(200, json={})  # an answer without usage
    body = {"model": "claude-sonnet-4-6", "max_tokens": 16}
    body["messages"] = [{"role": "user", "content": "Synthetic question."}]

    def send():
        return recording_proxy.send("POST", "/v1/messages", body, {"x-api-key": "synthetic"})

    assert [send().status for _ in range(2)] == [200, 200]
    assert recording_proxy.monitor.flush(timeout=5)
    with closing(sqlite3.connect(path)) as db, db:
        then = (time.time() - days * DAY,)
        db.execute(
            f"UPDATE {RESERVATIONS} SET status='active', settled_at=NULL, expires_at=?", then
        )
        db.execute(f"UPDATE {COVERAGE} SET ended_at=?, state='awaiting_usage'", then)
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as db, db:
        sent = datetime.fromtimestamp(time.time() - (days + 2) * DAY).isoformat()
        db.execute("UPDATE requests SET timestamp=?", (sent,))
    monkeypatch.setenv("TOKENPAK_DB", str(tmp_path / "monitor.db"))
    monkeypatch.setattr(Small, "limit", 2)
    refused = send()
    assert refused.status == 402 and len(recording_proxy.received) == 2
    error = json.loads(refused.body)["error"]
    assert "tokenpak cleanup --unfinished-spending --apply" in error["message"]
    assert "internal error" not in error["message"]
    assert any("--unfinished-spending" in action for action in error["recovery_actions"])
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)
    monkeypatch.setattr(cleanup, "_busy_now", lambda: None)  # The proxy is in this process.
    out = run(capsys, unfinished_spending=True, apply=True, yes=True)
    assert ("none is older" if days == 2 else "2 unfinished") in out
    with closing(sqlite3.connect(path)) as db:
        for table in (RESERVATIONS, COVERAGE):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (
                2 if days == 2 else 0,
            )
    assert send().status == (402 if days == 2 else 200)


def test_an_old_open_reservation_has_no_effect_on_a_cap(store, monkeypatch):
    """As before 1.40, a hold counts until its time limit. It now stays in the store longer."""
    request(store, 400, cost=100)
    request(store, 1, cost=100)
    read = []
    number = reservation._number
    monkeypatch.setattr(
        reservation, "_number", lambda v, name, **kw: read.append(name) or number(v, name, **kw)
    )
    assert _reserve(store, caps=_caps(per_fleet_max_cost_usd=4))[0]
    assert read.count("expires_at") == 1  # An admission does not read the oldest one.
    _, breach = _reserve(store, caps=_caps(per_fleet_max_cost_usd=4))
    assert breach.used == breach.reserved_active == 4
    with pytest.raises(ReservationUnavailable, match="unresolved expired"):
        store.read_active("agent-a")


def test_token_accounting_refuses_until_the_cleanup(store, capsys):
    """This accounting never admits beside an unresolved hold. Before 1.40 the hold went alone."""
    tokens = ReservationStore(store.path, store.monitor_path, accounting_basis="provider_tokens")
    caps = _caps(per_fleet_max_tokens_total=1_000)
    assert _reserve(tokens, caps=caps)[0]
    sql(store, f"UPDATE {RESERVATIONS} SET expires_at=?", time.time() - 31 * DAY)
    with pytest.raises(ReservationUnavailable, match="unresolved expired"):
        _reserve(tokens, caps=caps)
    run(capsys, unfinished_spending=True, apply=True, yes=True)
    assert _reserve(tokens, caps=caps)[0]


def test_an_earlier_version_on_the_same_store_still_deletes_them(store):
    old, young = request(store, 31), request(store, 1)
    assert store.begin_request("session-a", "instance-a")
    assert keys(old)[1] < left(store)[1]
    for statement in DELETE_1_39:
        sql(store, statement, store.ledger_key, time.time() - 30 * DAY)
    assert left(store)[1] == keys(young)[1]
    assert _reserve(store)[0] and not store.release_unsent(old[1])


def test_many_unfinished_records_do_not_stop_the_deletion_of_finished_ones(store):
    open_ones = [request(store, 400) for _ in range(3)]
    done, ref = request(store, 400)
    sql(
        store,
        f"UPDATE {RESERVATIONS} SET status='settled', settled_at=1 WHERE reservation_id=?",
        ref.reservation_id,
    )
    store.max_records = 4
    store.begin_request("session-a", "instance-a")
    coverage, reservations = left(store)
    assert keys(*open_ones)[0] < coverage and done not in coverage
    assert reservations == keys(*open_ones)[1]
    with pytest.raises(_ReservationStoreFull):
        store.begin_request("session-a", "instance-a")


@pytest.mark.parametrize("days", [2, 31])
@pytest.mark.parametrize("table", [RESERVATIONS, COVERAGE])
def test_a_full_table_keeps_unfinished_records_of_any_age(store, table, days):
    """Both steps of the deletion: after the history, and at capacity after the window."""
    for _ in range(2):
        request(store, days, ended=False)
    if table == COVERAGE:  # so that this table alone refuses
        sql(store, f"DELETE FROM {RESERVATIONS}")
    before = left(store)
    store.max_records = 2
    with pytest.raises(_ReservationStoreFull):
        store.begin_request("session-a", "instance-a", 3600)
    if table == RESERVATIONS:
        with pytest.raises(_ReservationStoreFull):
            _reserve(store, caps=_caps(window_seconds=3600))
    assert left(store) == before

"""Actual proxy entrypoints with confined HTTPX synthetic upstream transport."""

from __future__ import annotations

import contextlib
import http.client
import json
import socket
import sqlite3
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from pathlib import Path

import httpx
import pytest

from tokenpak.proxy import circuit_breaker as breaker_module
from tokenpak.proxy import monitor as monitor_module
from tokenpak.proxy import server as server_module
from tokenpak.proxy.spend_guard._context_window import get_model_max_context

pytestmark = [
    pytest.mark.needs_proxy,
    pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning"),
]
MODEL = "claude-sonnet-4-6"
URL = "https://api.anthropic.com/v1/messages"


@pytest.fixture
def domain(tmp_path, monkeypatch, request, forwarding_proxy):
    # Each synthetic server owns its provider health; one refusal fixture must
    # not pre-open the next server's circuit. Multi-request behavior is tested
    # explicitly within a single domain below.
    monkeypatch.setattr(breaker_module, "_registry", breaker_module.CircuitBreakerRegistry())
    assert monitor_module._stop_db_write_queue(timeout=3)
    options = getattr(request, "param", {})
    audit, db, config = tmp_path / "guard.db", tmp_path / "monitor.db", tmp_path / "config.json"
    if options.get("config_location") == "default":
        config = tmp_path / "state" / "config.yaml"
        config.parent.mkdir()
    config.write_text(
        json.dumps(
            {
                options.get("section", "tip_spend_guard"): {
                    "enabled": True,
                    "reservations_enabled": True,
                    "accounting_basis": "provider_tokens",
                    "audit_db_path": str(audit),
                    "rolling_caps_per_agent_max_cost_usd": 0,
                    "rolling_caps_per_fleet_max_cost_usd": 0,
                    "rolling_caps_per_fleet_max_tokens_total": get_model_max_context(MODEL) + 32,
                    "rolling_caps_per_agent_max_tokens_total": get_model_max_context(MODEL) + 32,
                }
            }
        )
    )
    for key, value in {
        "TOKENPAK_CONFIG": str(config),
        "TOKENPAK_PROXY_KEY": "local-test-key",
        "TOKENPAK_HOME": str(tmp_path / "state"),
        "TOKENPAK_PASSTHROUGH": "1",
        "TOKENPAK_CAPSULE_BUILDER": "0",
        "TOKENPAK_UPSTREAM_RETRIES": "1",
        "TOKENPAK_CREDS_ROUTER_ENABLED": "0",
    }.items():
        monkeypatch.setenv(key, value)
    if options.get("config_location") == "default":
        monkeypatch.delenv("TOKENPAK_CONFIG")
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(db))
    received = []
    entered, release = threading.Event(), threading.Event()
    release.set()
    behavior = {}

    def transport(request):
        assert str(request.url) in (URL, URL + "?beta=true")
        received.append((bytes(request.content), dict(request.headers)))
        entered.set()
        assert release.wait(10)
        if behavior.get("not_reached"):
            raise httpx.ConnectError("not reached")
        if behavior.get("status"):
            return httpx.Response(behavior["status"], json={"error": "synthetic refusal"})
        usage = {
            "input_tokens": 8,
            "output_tokens": 2,
            "cache_read_input_tokens": 4,
            "cache_creation_input_tokens": 3,
        }
        if behavior.get("missing_usage"):
            usage.pop("cache_creation_input_tokens")
        envelope = {
            "id": "msg_synthetic",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": [],
            "usage": usage,
            "stop_reason": "end_turn",
            "stop_sequence": None,
        }
        if json.loads(request.content).get("stream"):
            events = [
                {
                    "type": "message_start",
                    "message": {
                        **envelope,
                        "stop_reason": None,
                        "usage": {**usage, "output_tokens": 0},
                    },
                },
                {
                    "type": "message_delta",
                    "usage": {"output_tokens": 2},
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                },
            ]
            if not behavior.get("partial"):
                events.append({"type": "message_stop"})
            content = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
            return httpx.Response(
                200, stream=httpx.ByteStream(content), headers={"Content-Type": "text/event-stream"}
            )
        return httpx.Response(200, json=envelope)

    proxy = forwarding_proxy()
    proxy._connection_pool._make_client = lambda: httpx.Client(
        transport=httpx.MockTransport(transport)
    )
    allowed_ports = set()
    original_connect = socket.socket.connect

    def confined_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            assert address[0] in ("127.0.0.1", "::1") and address[1] in allowed_ports, (
                "unexpected real network destination"
            )
        return original_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", confined_connect)
    proxy.start(blocking=False)
    allowed_ports.add(proxy.port)
    yield proxy, audit, config, received, entered, release, behavior
    release.set()
    proxy.stop()
    assert monitor_module._stop_db_write_queue(timeout=3)
    with monitor_module._DB_LOCK:
        if monitor_module._DB_CONNECTION is not None:
            monitor_module._DB_CONNECTION.close()
        monitor_module._DB_CONNECTION = None
        monitor_module._DB_CONNECTION_PATH = None


def send(domain, *, stream=False, headers=None, body=None, url=URL, raw_body=None):
    request = body or {
        "model": MODEL,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "synthetic work"}],
        "stream": stream,
    }
    combined = {
        "Content-Type": "application/json",
        "Authorization": "Bearer synthetic-private",
        "X-TokenPak-Session": "session-a",
        "X-TokenPak-Agent": "agent-a",
    }
    combined.update(headers or {})
    conn = http.client.HTTPConnection("127.0.0.1", domain[0].port, timeout=15)
    try:
        conn.request(
            "POST", url, json.dumps(request).encode() if raw_body is None else raw_body, combined
        )
        result = conn.getresponse()
        return result.status, result.read()
    finally:
        conn.close()


def snapshot(domain, *, endpoint="token-snapshot", payload=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", domain[0].port, timeout=5)
    try:
        conn.request(
            "POST",
            "/tpk/v1/sessions/" + endpoint,
            json.dumps({"session_id": "session-a"} if payload is None else payload).encode(),
            {"Content-Type": "application/json", "X-TPK-Key": "local-test-key", **(headers or {})},
        )
        result = conn.getresponse()
        return result.status, dict(result.headers), json.loads(result.read())
    finally:
        conn.close()


def settled(domain):
    assert domain[0].monitor.flush(timeout=3)
    until = time.monotonic() + 3
    while time.monotonic() < until:
        result = snapshot(domain)
        if result[0] == 200 and result[2]["token_coverage_complete"]:
            return result
        time.sleep(0.02)
    return result


@pytest.mark.parametrize(
    "switch", ["TOKENPAK_SPEND_GUARD_ENABLED", "TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED"]
)
@pytest.mark.parametrize("explicit_basis", [False, True])
@pytest.mark.parametrize(
    "domain",
    [
        {"config_location": location, "section": section}
        for location in ("explicit", "default")
        for section in ("tip_spend_guard", "spend_guard")
    ],
    indirect=True,
)
def test_actual_owner_token_intent_survives_both_disable_switches(
    domain, monkeypatch, switch, explicit_basis
):
    assert domain[0]._guard_serving_basis.accounting_basis == "provider_tokens"
    if explicit_basis:
        monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ACCOUNTING_BASIS", "provider_tokens")
    monkeypatch.setenv(switch, "false")
    status, _ = send(domain)
    assert status == 402
    assert domain[3] == []


def test_actual_owner_refuses_file_basis_change_and_snapshot_reinterpretation(domain):
    config = json.loads(domain[2].read_text())
    config["tip_spend_guard"]["accounting_basis"] = "priced_usage"
    domain[2].write_text(json.dumps(config))
    assert send(domain)[0] == 402
    assert domain[3] == []
    assert snapshot(domain)[0] == 503


@pytest.mark.parametrize(
    "switch", ["TOKENPAK_SPEND_GUARD_ENABLED", "TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED"]
)
def test_switch_changed_after_reservation_still_refuses_before_transport(
    domain, monkeypatch, switch
):
    from tokenpak.proxy.spend_guard.request_accounting import RequestAccounting

    original = RequestAccounting.admit

    def admit_then_disable(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        monkeypatch.setenv(switch, "false")
        return result

    monkeypatch.setattr(RequestAccounting, "admit", admit_then_disable)
    assert send(domain)[0] == 402
    assert domain[3] == []


@pytest.mark.parametrize("stream", [False, True])
def test_actual_forward_and_commit_yield_observed_tokens_with_null_money(domain, stream):
    assert send(domain, stream=stream)[0] == 200
    status, headers, result = settled(domain)
    assert status == 200 and result["token_coverage_complete"], result
    assert headers["Cache-Control"] == "no-store"
    observation = result["token_observation"]
    assert observation["available"], observation
    facts = observation["observation"]
    assert (facts["input_tokens"], facts["output_tokens"]) == (15, 2)
    assert facts["cache_creation_tokens"] == 3
    assert facts["actual_cost_usd"] is None
    assert facts["authentication_kind"] == "forwarded_bearer_unclassified"
    assert facts["comparison_reason_codes"] == ["feature_profile_unclassified"]
    import hashlib

    assert facts["body_sha256"] == hashlib.sha256(domain[3][0][0]).hexdigest()
    assert snapshot(domain, endpoint="guard-snapshot")[0] == 503
    assert snapshot(domain, endpoint="workload-snapshot")[0] == 503
    for secret in ("synthetic-private", "synthetic work", URL, str(domain[1])):
        assert secret not in json.dumps(result)
    with sqlite3.connect(domain[1]) as conn:
        assert conn.execute(
            "SELECT status, actual_cost_usd FROM budget_reservations"
        ).fetchone() == ("settled", None)


@pytest.mark.parametrize(
    "headers,status", [({"X-TPK-Key": "wrong"}, 401), ({"Origin": "https://browser.invalid"}, 403)]
)
def test_authentication_refuses_before_store_or_provider(domain, headers, status):
    assert snapshot(domain, headers=headers)[0] == status
    assert not domain[1].exists()
    assert domain[3] == []


def test_missing_key_and_invalid_explicit_session_are_read_only(domain, monkeypatch):
    assert snapshot(domain, payload={"session_id": "session-a", "now": 1})[0] == 400
    assert snapshot(domain, headers={"thread-id": "other"})[0] == 400
    monkeypatch.delenv("TOKENPAK_PROXY_KEY")
    assert snapshot(domain)[0] == 503
    assert not domain[1].exists() and domain[3] == []


def test_unavailable_native_usage_stays_unsettled(domain):
    domain[6]["missing_usage"] = True
    assert send(domain)[0] == 200
    assert domain[0].monitor.flush(timeout=3)
    result = snapshot(domain)
    assert result[0] == 503 or not result[2]["token_coverage_complete"]
    with sqlite3.connect(domain[1]) as conn:
        assert conn.execute(
            "SELECT status, actual_cost_usd FROM budget_reservations"
        ).fetchone() == ("active", None)


def _lose_the_result(domain, *days):
    """Requests without usage, whose holds ended that many days ago."""
    domain[6]["missing_usage"] = True
    assert send(domain)[0] == 200
    assert domain[0].monitor.flush(timeout=3)
    del domain[6]["missing_usage"]
    with contextlib.closing(sqlite3.connect(domain[0].monitor.db_path)) as conn, conn:
        conn.execute("UPDATE requests SET timestamp='2000-01-01T00:00:00'")  # before the window
    with contextlib.closing(sqlite3.connect(domain[1])) as conn, conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(budget_reservations)")]
        row = dict(zip(columns, conn.execute("SELECT * FROM budget_reservations").fetchone()))
        conn.execute("UPDATE budget_guard_coverage SET started_at=1, ended_at=1")
        conn.execute("DELETE FROM budget_reservations")
        for number, age in enumerate(days):
            if number:
                row["reservation_id"] = f"tpr_{number:032x}"
            row["expires_at"] = time.time() - age * 86_400
            marks = ",".join("?" * len(columns))
            conn.execute(f"INSERT INTO budget_reservations VALUES ({marks})", list(row.values()))


def test_the_shown_time_is_never_too_early(domain):
    domain[6]["missing_usage"] = True
    for second in (0, 1, 59):
        end = (time.time() - 86_400) // 60 * 60 + second
        with contextlib.suppress(sqlite3.OperationalError):  # no store yet
            with contextlib.closing(sqlite3.connect(domain[1])) as conn, conn:
                conn.execute("DELETE FROM budget_reservations")
        _lose_the_result(domain, 1)
        with contextlib.closing(sqlite3.connect(domain[1])) as conn, conn:
            conn.execute("UPDATE budget_reservations SET expires_at=?", (end,))
        shown = _refusal(domain)[0].split(" days, from ")[1].split(" on.")[0]
        at = time.mktime(time.strptime(shown, "%Y-%m-%d %H:%M"))
        assert 0 < at - (end + 30 * 86_400) <= 60


def test_the_shown_time_counts_the_end_of_the_request(domain, monkeypatch):
    """As the cleanup does: a request can end long after its time limit."""
    _lose_the_result(domain, 40)
    ended = time.time() - 86_400
    with contextlib.closing(sqlite3.connect(domain[1])) as conn, conn:
        conn.execute(
            "UPDATE budget_reservations SET reservation_id=(SELECT reservation_id "
            "FROM budget_guard_coverage WHERE reservation_id != '')"
        )
        conn.execute("UPDATE budget_guard_coverage SET ended_at=?", (ended,))
    message, _ = _refusal(domain)
    day = time.strftime("%Y-%m-%d", time.localtime(ended + 30 * 86_400 + 60))
    assert "ended 40 days ago" in message and f"from {day}" in message
    assert "remove it now" not in message


def test_a_far_time_limit_does_not_break_the_message(domain):
    _lose_the_result(domain, 1)
    for far in (1e18, 1e300):
        with contextlib.closing(sqlite3.connect(domain[1])) as conn, conn:
            conn.execute("UPDATE budget_reservations SET status='expired', expires_at=?", (far,))
        message, actions = _refusal(domain)
        assert (
            "after at least 30 days" in message
            and "from" not in message.split("after at least 30 days")[1][:9]
        )
        assert any("--unfinished-spending" in action for action in actions)


@pytest.mark.parametrize("name", ["session", "rolling_caps"])
def test_every_reader_names_the_days_of_the_longest_window(domain, monkeypatch, name):
    from tokenpak.core import config_loader
    from tokenpak.proxy.tokenpak_guard.reservation import ReservationStore, ReservationUnavailable

    _lose_the_result(domain, 31)
    config = json.loads(domain[2].read_text())
    config["tip_spend_guard"][f"{name}_window_seconds"] = 45 * 86_400
    domain[2].write_text(json.dumps(config))
    monkeypatch.setattr(config_loader, "_config", None)  # as at the start of a proxy
    path = domain[0].monitor.db_path
    store = ReservationStore(domain[1], path, accounting_basis="provider_tokens")
    for read in (
        lambda: store.read_active(""),
        lambda: store.token_snapshot("session-a", 3600, owner_instance_id="instance-a"),
    ):
        with pytest.raises(ReservationUnavailable) as refused:
            read()
        assert "after at least 45 days" in refused.value.message
    assert "after at least 45 days" in _refusal(domain)[0]


def test_recorded_tokens_inside_the_window_keep_their_records(domain, monkeypatch):
    """The proxy died between the ledger and the settlement. The next check needs both."""
    config = json.loads(domain[2].read_text())
    guard = config["tip_spend_guard"]
    guard["rolling_caps_window_seconds"] = 30 * 86_400
    for scope in ("fleet", "agent"):
        guard[f"rolling_caps_per_{scope}_max_tokens_total"] *= 2
    domain[2].write_text(json.dumps(config))
    assert send(domain)[0] == 200
    settled(domain)
    start = time.time() - 30 * 86_400 - 60

    def change(path, statement, *values):
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            return conn.execute(statement, values).fetchall()

    def recorded_at(second):
        then = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(second))
        change(domain[0].monitor.db_path, "UPDATE requests SET timestamp=?", then)

    def records():
        tables = ("budget_reservations", "budget_guard_coverage")
        return [change(domain[1], f"SELECT COUNT(*) FROM {name}")[0][0] for name in tables]

    change(
        domain[1],
        "UPDATE budget_reservations SET status='active', settled_at=NULL, actual_tokens=NULL, "
        "actual_cache_read_tokens=NULL, expires_at=?",
        start,
    )
    change(
        domain[1],
        "UPDATE budget_guard_coverage SET state='sending', started_at=?, ended_at=NULL",
        start - 1,
    )
    recorded_at(start + 180)
    assert _confirmed_cleanup(monkeypatch, domain) == 0
    assert records() == [1, 1]
    assert send(domain)[0] == 200
    recorded_at(start - 3 * 86_400)
    assert _confirmed_cleanup(monkeypatch, domain) == 0
    assert records() == [1, 1]


@pytest.mark.parametrize("window", [1, 45])
@pytest.mark.parametrize("last", ["limit", "end", "usage"])
def test_the_cleanup_accepts_the_record_at_the_shown_time(domain, monkeypatch, window, last):
    """The refusal and the cleanup have one rule, and this looks at both sides of its border."""
    from tokenpak.core import config_loader

    config = json.loads(domain[2].read_text())
    config["tip_spend_guard"]["rolling_caps_window_seconds"] = window * 86_400
    domain[2].write_text(json.dumps(config))
    monkeypatch.setattr(config_loader, "_config", None)
    days = max(30, window)
    _lose_the_result(domain, 100)
    with contextlib.closing(sqlite3.connect(domain[1])) as conn, conn:
        ((name,),) = conn.execute(
            "SELECT reservation_id FROM budget_guard_coverage WHERE reservation_id != ''"
        ).fetchall()
        conn.execute("UPDATE budget_reservations SET reservation_id=?", (name,))

    def records():
        with contextlib.closing(sqlite3.connect(domain[1])) as conn:
            return conn.execute("SELECT COUNT(*) FROM budget_reservations").fetchone()[0]

    # Too young by five minutes, then old enough by five minutes.
    for early in (300, -300):
        then = time.time() - (days + (last == "usage")) * 86_400 + early
        with contextlib.closing(sqlite3.connect(domain[1])) as conn, conn:
            if last == "limit":
                conn.execute("UPDATE budget_reservations SET expires_at=?", (then,))
            elif last == "end":
                conn.execute("UPDATE budget_guard_coverage SET ended_at=?", (then,))
        if last == "usage":
            text = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(then))
            with contextlib.closing(sqlite3.connect(domain[0].monitor.db_path)) as conn, conn:
                conn.execute("UPDATE requests SET timestamp=?", (text,))
        message, _ = _refusal(domain)
        assert ("You can remove it now" in message) == (early < 0)
        if early > 0:
            shown = message.split(" days, from ")[1].split(" on.")[0]
            at = time.mktime(time.strptime(shown, "%Y-%m-%d %H:%M"))
            assert abs(at - time.time() - early) < 100
        assert _confirmed_cleanup(monkeypatch, domain) == 0
        assert records() == (early > 0)


def _refusal(domain):
    sent = len(domain[3])
    status, raw = send(domain)
    assert (status, len(domain[3])) == (402, sent)
    error = json.loads(raw)["error"]
    for text in ("unresolved expired reservation", "internal error"):
        assert text not in raw.decode()
    assert "reservations_enabled: false" in error["message"]
    return error["message"], error["recovery_actions"]


def _confirmed_cleanup(monkeypatch, domain):
    from tokenpak.cli.commands import cleanup

    monkeypatch.setenv("TOKENPAK_DB", str(domain[0].monitor.db_path))
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)
    monkeypatch.setattr(cleanup, "_busy_now", lambda: None)  # The proxy is in this process.
    options = {"apply": True, "yes": True, "older_than": None, "output_json": False}
    return cleanup.run_cleanup(**options, unfinished_spending=True)


def test_an_old_open_record_refuses_with_the_way_out(domain, monkeypatch):
    _lose_the_result(domain, 31)
    message, actions = _refusal(domain)
    assert "1 earlier request has no known token count" in message
    assert "31 days ago" in message and "You can remove it now" in message
    assert "`tokenpak cleanup --unfinished-spending --apply`" in message
    assert any("remove the old records" in action for action in actions)
    assert _confirmed_cleanup(monkeypatch, domain) == 0
    assert send(domain)[0] == 200


def test_a_young_open_record_refuses_with_the_time_of_the_way_out(domain, monkeypatch):
    _lose_the_result(domain, 1)
    message, _ = _refusal(domain)
    assert "24 hours ago" in message and "remove it now" not in message
    end = time.strftime("%Y-%m-%d", time.localtime(time.time() + 29 * 86_400))
    assert f"can remove it after at least 30 days, from {end}" in message
    assert _confirmed_cleanup(monkeypatch, domain) == 0
    _refusal(domain)


def test_old_and_young_open_records_are_told_apart(domain, monkeypatch):
    _lose_the_result(domain, 40, 31, 2)
    message, _ = _refusal(domain)
    assert "3 earlier requests have no known token count" in message
    assert "The oldest time limit ended 40 days ago" in message
    assert "You can remove 2 of them now" in message and "can remove the last one after" in message
    assert _confirmed_cleanup(monkeypatch, domain) == 0
    message, _ = _refusal(domain)
    assert "1 earlier request has" in message and "2 days ago" in message


def test_the_named_settings_switch_token_accounting_off(domain):
    from tokenpak.proxy.tokenpak_guard.serving_basis import capture_serving_basis

    _lose_the_result(domain, 1)
    _refusal(domain)
    config = json.loads(domain[2].read_text())
    config["tip_spend_guard"] |= {"reservations_enabled": False, "accounting_basis": "priced_usage"}
    domain[2].write_text(json.dumps(config))
    domain[0]._guard_serving_basis = capture_serving_basis()  # as at the start of a proxy
    assert send(domain)[0] == 200


def test_conservative_context_reservation_blocks_concurrent_send(domain):
    domain[5].clear()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(send, domain)
        assert domain[4].wait(8)
        second = pool.submit(send, domain)
        assert second.result(timeout=8)[0] == 402
        assert len(domain[3]) == 1
        domain[5].set()
        assert first.result(timeout=8)[0] == 200
    assert settled(domain)[2]["token_coverage_complete"]


def test_unpriced_mode_cannot_silently_use_engaged_dollar_cap(domain):
    path = Path(domain[2])
    data = json.loads(path.read_text())
    data["tip_spend_guard"]["rolling_caps_per_fleet_max_cost_usd"] = 1
    path.write_text(json.dumps(data))
    assert send(domain)[0] >= 400
    assert domain[3] == []


def test_opaque_or_custom_routes_never_send_in_token_mode(domain):
    assert send(domain, url="https://custom.invalid/v1/messages")[0] >= 400
    assert domain[3] == []


def test_retry_budget_does_not_reuse_one_token_reservation(domain, monkeypatch):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "2")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRY_BASE_WAIT", "0")
    domain[6]["status"] = 503
    assert send(domain)[0] >= 400
    assert len(domain[3]) == 1
    result = snapshot(domain)
    assert result[0] == 503 or not result[2]["token_coverage_complete"]


def test_a_failed_connection_ends_the_request_and_keeps_its_hold(domain):
    domain[6]["not_reached"] = True
    assert send(domain)[0] >= 500
    deadline = time.monotonic() + 5
    with sqlite3.connect(domain[1]) as conn:
        # The request ends behind its answer.
        while not conn.execute(
            "SELECT 1 FROM budget_guard_coverage WHERE ended_at IS NOT NULL"
        ).fetchall():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert conn.execute("SELECT status FROM budget_reservations").fetchall() == [("active",)]


def test_partial_native_stream_cannot_complete_token_coverage(domain):
    domain[6]["partial"] = True
    assert send(domain, stream=True)[0] == 200
    assert domain[0].monitor.flush(timeout=3)
    result = snapshot(domain)
    assert result[0] == 503 or not result[2]["token_coverage_complete"]


def _work(directive):
    messages = [{"role": "user", "content": directive + " synthetic work"}]
    return {"model": MODEL, "max_tokens": 16, "messages": messages}


def test_token_mode_refuses_a_dollar_limit_before_upstream(domain):
    assert send(domain, body=_work("[TIP: max=$1]"))[0] >= 400
    assert domain[3] == []


@pytest.mark.parametrize("directive", ["[TIP: bypass]", "[TIP: allow=once]", "[TIP: allow=15m]"])
def test_token_mode_keeps_its_caps_with_a_directive(domain, directive):
    """The projection is the whole window, so the cap admits one request at a time."""
    domain[5].clear()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(send, domain, body=_work(directive))
        assert domain[4].wait(8)
        second = pool.submit(send, domain, body=_work(directive))
        assert second.result(timeout=8)[0] == 402
        domain[5].set()
        assert first.result(timeout=8)[0] == 200
    assert len(domain[3]) == 1


def test_token_mode_asks_about_a_dollar_limit(domain):
    """It counts no money. Each message that the client merged behind it was refused too."""

    def merged(*texts):
        blocks = [{"type": "text", "text": text} for text in ("[TIP: max=$5] work", *texts)]
        content = {"messages": [{"role": "user", "content": blocks}]}
        return send(domain, body={"model": MODEL, "max_tokens": 16, **content})

    status, raw = merged()
    error = json.loads(raw)["error"]
    assert (status, error["reason"]) == (402, "tip_dollar_limit_unavailable")
    assert "Use max=Nk_tokens" in error["message"] and error["requires_approval"] is True
    assert merged("no")[0] == 200  # the notice of the cancelled hold
    assert domain[3] == []
    assert merged("no", "more")[0] == 402
    assert merged("no", "more", "[TIP: max=$1] yes")[0] == 402
    assert domain[3] == []
    assert merged("no", "more", "[TIP: max=$1] yes", "yes")[0] == 200
    assert len(domain[3]) == 1
    tokens = {"messages": [{"role": "user", "content": "[TIP: max=1_tokens] work"}]}
    raw = send(domain, body={"model": MODEL, "max_tokens": 16, **tokens})[1]
    assert json.loads(raw)["error"]["reason"] == "projected_exceeds_tip_ceiling"


@pytest.mark.parametrize("failure", [RuntimeError, ImportError])
def test_token_mode_proxy_hook_failure_never_sends(domain, monkeypatch, failure):
    from tokenpak.proxy.spend_guard.request_accounting import RequestAccounting

    def fail(*_):
        raise failure("synthetic preflight failure")

    monkeypatch.setattr(RequestAccounting, "preflight_config", property(fail))
    assert send(domain)[0] == 402
    assert domain[3] == []


def test_coverage_writer_contention_refuses_before_upstream(domain):
    from tokenpak.proxy.spend_guard.reservation import ReservationStore

    store = ReservationStore(
        domain[1], domain[0].monitor.db_path, accounting_basis="provider_tokens"
    )
    seed = store.begin_request("seed", "seed-owner")
    store.finish_request(seed)
    with sqlite3.connect(domain[1]) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        status, raw = send(domain)
        payload = json.loads(raw)
        # A held lock is transient: still refused before upstream, but as a
        # retryable 503 rather than a final 402.
        assert status == 503
        assert payload["error"]["type"] == "tokenpak_spend_guard_unavailable"
        assert payload["error"]["failure_kind"] == "spend_guard_state_busy"
        assert payload["error"]["retryable"] is True
        assert domain[3] == []
        assert blocker.execute("SELECT COUNT(*) FROM budget_reservations").fetchone()[0] == 0
        blocker.rollback()


@pytest.mark.parametrize("stream", [False, True])
def test_reconstructed_native_no_tools_shape_preserves_final_bytes(domain, stream):
    import hashlib

    from tokenpak.proxy.passthrough import _classify_route

    from .spend_guard.native_text_fixtures import BETA, native_text_body

    # The captured output bound is larger than the minimal fixture's cap.
    # Raise only this test domain's explicit cap to fit that conservative hold.
    policy_path = Path(domain[2])
    policy = json.loads(policy_path.read_text())
    for scope in ("agent", "fleet"):
        policy["tip_spend_guard"][f"rolling_caps_per_{scope}_max_tokens_total"] = (
            get_model_max_context(MODEL) + 32000
        )
    policy_path.write_text(json.dumps(policy))
    body = native_text_body(stream=stream)
    raw = json.dumps(body, indent=1).encode() + b"\n"
    native_headers = {"anthropic-beta": BETA, "X-Claude-Code-Session-Id": "session-a"}
    assert _classify_route(URL, native_headers) == "claude-code"
    assert (
        send(
            domain,
            body=body,
            raw_body=raw,
            url=URL + "?beta=true",
            headers=native_headers,
        )[0]
        == 200
    )
    assert len(domain[3]) == 1 and domain[3][0][0] == raw
    assert domain[3][0][1]["x-claude-code-session-id"] == "session-a"
    facts = settled(domain)[2]["token_observation"]["observation"]
    assert facts["token_usage_complete"] and facts["response_complete"]
    assert facts["body_sha256"] == hashlib.sha256(raw).hexdigest()
    assert (facts["input_tokens"], facts["output_tokens"]) == (15, 2)
    assert facts["feature_profile_status"] == "unclassified"
    assert facts["comparison_reason_codes"] == ["feature_profile_unclassified"]
    assert facts["actual_cost_usd"] is None and facts["billing_semantics"] == "unestablished"


@pytest.mark.parametrize("change", ["context", "tools", "block", "query"])
def test_native_shape_mutations_refuse_before_upstream(domain, change):
    from .spend_guard.native_text_fixtures import BETA, native_text_body

    body = native_text_body(max_tokens=16)
    url = URL + "?beta=true"
    if change == "context":
        body["context_management"]["edits"][0]["keep"] = True
    elif change == "tools":
        body["tools"] = [{"name": "synthetic", "input_schema": {"type": "object"}}]
    elif change == "block":
        body["messages"][0]["content"] = [{"type": "image", "source": {}}]
    else:
        url += "&beta=true"
    assert (
        send(
            domain,
            body=body,
            url=url,
            headers={"anthropic-beta": BETA, "X-Claude-Code-Session-Id": "session-a"},
        )[0]
        >= 400
    )
    assert domain[3] == []


def test_native_no_tools_shape_cannot_expand_the_token_cap(domain):
    from .spend_guard.native_text_fixtures import BETA, native_text_body

    assert (
        send(
            domain,
            body=native_text_body(),
            url=URL + "?beta=true",
            headers={"anthropic-beta": BETA, "X-Claude-Code-Session-Id": "session-a"},
        )[0]
        == 402
    )
    assert domain[3] == []


@pytest.mark.parametrize("stream", [False, True])
def test_repeated_local_native_refusals_do_not_mark_provider_unhealthy(domain, stream):
    from .spend_guard.native_text_fixtures import BETA, native_text_body

    body = native_text_body(max_tokens=16, stream=stream)
    body["context_management"] = None
    native_headers = {"anthropic-beta": BETA, "X-Claude-Code-Session-Id": "session-a"}
    registry = breaker_module.get_circuit_breaker_registry()
    for refusal_count in range(1, 7):
        status, raw = send(domain, body=body, url=URL + "?beta=true", headers=native_headers)
        payload = json.loads(raw)
        assert status == 402, payload
        assert "failure_kind" in payload["error"], payload
        assert payload["error"]["failure_kind"] == "spend_guard_internal_error", payload
        assert domain[3] == []
        health = registry.all_statuses()["anthropic"]
        assert health["total_failures"] == 0 and health["state"] == "closed"
        # Read immediately: a client-visible refusal must already have released
        # its unsent reservation and finished its coverage audit record.
        with sqlite3.connect(domain[1]) as conn:
            assert conn.execute(
                "SELECT status, COUNT(*) FROM budget_reservations GROUP BY status"
            ).fetchall() == [("released", refusal_count)]
            assert conn.execute(
                "SELECT state, attempts, ended_at IS NOT NULL, COUNT(*) "
                "FROM budget_guard_coverage GROUP BY state, attempts, ended_at IS NOT NULL"
            ).fetchall() == [("unsent", 0, 1, refusal_count)]
    assert (
        send(
            domain,
            body=native_text_body(max_tokens=16, stream=stream),
            url=URL + "?beta=true",
            headers=native_headers,
        )[0]
        == 200
    )
    assert len(domain[3]) == 1
    assert settled(domain)[2]["token_coverage_complete"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("cleanup", ["release_unsent", "finish_request"])
def test_local_refusal_settles_its_holds_before_the_client_can_read_it(
    domain, monkeypatch, stream, cleanup
):
    # A refusal is the request's final answer. If a client could read it before
    # the request released its unsent reservation and half-open probe, an
    # immediate retry could be refused by the hold it was just refused for (a
    # 402 without `failure_kind`), or find the probe still taken.
    from tokenpak.proxy.spend_guard.reservation import ReservationStore

    from .spend_guard.native_text_fixtures import BETA, native_text_body

    registry = breaker_module.CircuitBreakerRegistry(
        breaker_module.CircuitBreakerConfig(failure_threshold=1, recovery_timeout=0)
    )
    monkeypatch.setattr(breaker_module, "_registry", registry)
    registry.record_failure("anthropic")  # Synthetic health setup; no provider request.
    cleanup_started, may_finish = threading.Event(), threading.Event()
    original_cleanup = getattr(ReservationStore, cleanup)

    def held_cleanup(store, ref):
        cleanup_started.set()
        assert may_finish.wait(10)
        return original_cleanup(store, ref)

    monkeypatch.setattr(ReservationStore, cleanup, held_cleanup)
    body = native_text_body(max_tokens=16, stream=stream)
    body["context_management"] = None
    headers = {"anthropic-beta": BETA, "X-Claude-Code-Session-Id": "session-a"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        refused = pool.submit(send, domain, body=body, url=URL + "?beta=true", headers=headers)
        try:
            assert cleanup_started.wait(8)
            with pytest.raises(FutureTimeoutError):
                refused.result(timeout=0.3)  # Cleanup is pending, so no refusal is readable.
        finally:
            may_finish.set()
        status, raw = refused.result(timeout=8)
    assert status == 402
    assert json.loads(raw)["error"]["failure_kind"] == "spend_guard_internal_error"
    assert domain[3] == []
    with sqlite3.connect(domain[1]) as conn:
        assert conn.execute(
            "SELECT state, attempts, ended_at IS NOT NULL FROM budget_guard_coverage"
        ).fetchall() == [("unsent", 0, 1)]
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM budget_reservations WHERE status='active'"
            ).fetchone()[0]
            == 0
        )
    owner = object()
    assert registry.allow_request("anthropic", probe_owner=owner)  # The probe is free again.
    assert registry.release_probe("anthropic", owner)


def test_actual_provider_failure_still_counts_for_token_requests(domain):
    domain[6]["status"] = 503
    assert send(domain)[0] == 503
    assert len(domain[3]) == 1
    health = breaker_module.get_circuit_breaker_registry().all_statuses()["anthropic"]
    assert health["total_failures"] == 1 and health["total_successes"] == 0


@pytest.mark.parametrize("refusal", ["invalid_shape", "cap"])
def test_local_refusal_releases_own_half_open_probe_for_next_request(domain, monkeypatch, refusal):
    from .spend_guard.native_text_fixtures import BETA, native_text_body

    registry = breaker_module.CircuitBreakerRegistry(
        breaker_module.CircuitBreakerConfig(failure_threshold=1, recovery_timeout=0)
    )
    monkeypatch.setattr(breaker_module, "_registry", registry)
    registry.record_failure("anthropic")  # Synthetic health setup; no provider request.
    body = native_text_body(max_tokens=32000 if refusal == "cap" else 16)
    if refusal == "invalid_shape":
        body["context_management"] = None
    headers = {"anthropic-beta": BETA, "X-Claude-Code-Session-Id": "session-a"}
    assert send(domain, body=body, url=URL + "?beta=true", headers=headers)[0] == 402
    assert domain[3] == []
    health = registry.all_statuses()["anthropic"]
    assert health["state"] == "half_open" and health["total_failures"] == 1
    assert (
        send(domain, body=native_text_body(max_tokens=16), url=URL + "?beta=true", headers=headers)[
            0
        ]
        == 200
    )
    assert len(domain[3]) == 1 and settled(domain)[2]["token_coverage_complete"]
    health = registry.all_statuses()["anthropic"]
    assert health["state"] == "closed"
    assert (health["total_failures"], health["total_successes"]) == (1, 1)


@pytest.mark.parametrize("missing_usage", [False, True])
def test_client_disconnect_after_attempt_settles_known_usage_and_releases_only_probe(
    domain, monkeypatch, missing_usage
):
    from tokenpak.proxy.spend_guard.request_accounting import RequestAccounting

    from .spend_guard.native_text_fixtures import BETA, native_text_body

    registry = breaker_module.CircuitBreakerRegistry(
        breaker_module.CircuitBreakerConfig(failure_threshold=1, recovery_timeout=0)
    )
    monkeypatch.setattr(breaker_module, "_registry", registry)
    registry.record_failure("anthropic")  # Synthetic health setup only.
    finished, terminal = threading.Event(), threading.Event()
    original_finish = RequestAccounting.finish

    def finish(accounting):
        try:
            original_finish(accounting)
        finally:
            finished.set()

    def log_request(**kwargs):
        if kwargs.get("extra", {}).get("outcome") == "client_disconnect":
            terminal.set()

    monkeypatch.setattr(RequestAccounting, "finish", finish)
    monkeypatch.setattr(server_module, "log_request", log_request)
    domain[6]["missing_usage"] = missing_usage
    domain[5].clear()
    raw_body = json.dumps(native_text_body(stream=False, max_tokens=16)).encode()
    request = (
        f"POST {URL}?beta=true HTTP/1.1\r\n"
        "Host: api.anthropic.com\r\n"
        "Content-Type: application/json\r\n"
        "Authorization: Bearer synthetic-private\r\n"
        "X-TokenPak-Session: session-a\r\n"
        "X-TokenPak-Agent: agent-a\r\n"
        "X-Claude-Code-Session-Id: session-a\r\n"
        f"anthropic-beta: {BETA}\r\n"
        f"Content-Length: {len(raw_body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode() + raw_body
    with socket.create_connection(("127.0.0.1", domain[0].port), timeout=10) as client:
        client.sendall(request)
        assert domain[4].wait(8), "synthetic upstream was not attempted"
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    domain[5].set()
    assert terminal.wait(10) and finished.wait(10)
    assert len(domain[3]) == 1
    health = registry.all_statuses()["anthropic"]
    assert (health["total_failures"], health["total_successes"]) == (1, 0)
    assert health["state"] == "half_open"
    owner = object()
    assert registry.allow_request("anthropic", probe_owner=owner)
    assert registry.release_probe("anthropic", owner)
    assert domain[0].monitor.flush(timeout=3)
    with sqlite3.connect(domain[0].monitor.db_path) as conn:
        assert conn.execute(
            "SELECT status_code, output_tokens, cost_basis, estimated_cost > 0 FROM requests"
        ).fetchall() == [(200, 2, "provider_usage_rate_estimate", 1)]
    # The answer arrived whole. Its complete counts end the hold, as for a client
    # that stayed. Without the count of the cache the hold stays.
    with sqlite3.connect(domain[1]) as conn:
        assert conn.execute(
            "SELECT attempts, state, ended_at IS NOT NULL FROM budget_guard_coverage"
        ).fetchall() == [(1, "awaiting_usage" if missing_usage else "recorded", 1)]
        assert conn.execute("SELECT status, actual_tokens FROM budget_reservations").fetchall() == [
            ("active", None) if missing_usage else ("settled", 17)
        ]


def test_cancel_pending_token_request_does_not_mark_provider_failure(domain):
    from tokenpak.proxy.spend_guard.pending import PendingStore

    from .spend_guard.native_text_fixtures import BETA, native_text_body

    body = native_text_body(max_tokens=16)
    pending = PendingStore(str(domain[1]))
    pending.store(
        session_id="session-a",
        body=json.dumps(body).encode(),
        headers={},
        target_url=URL,
        provider="anthropic",
        model=MODEL,
        projected_tokens=16,
        projected_cost_usd=0,
    )
    registry = breaker_module.get_circuit_breaker_registry()
    registry.get_state("anthropic")
    body["messages"][0]["content"][0]["text"] = "[TIP: cancel] synthetic work"
    assert (
        send(
            domain,
            body=body,
            url=URL + "?beta=true",
            headers={"anthropic-beta": BETA, "X-Claude-Code-Session-Id": "session-a"},
        )[0]
        == 200
    )
    assert pending.get_by_session("session-a") is None and domain[3] == []
    assert registry.all_statuses()["anthropic"]["total_failures"] == 0
    with sqlite3.connect(domain[1]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM budget_reservations").fetchone()[0] == 0


@pytest.mark.parametrize("text", ["[TIP: cancel] synthetic work", "no"])
@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("failure", ["estimator", "reservation"])
def test_pending_cancellation_never_admits_a_provider_request(
    domain, monkeypatch, text, expired, legacy, failure
):
    """Regression: cancellation resolves before admission, even for legacy holds."""
    from tokenpak.proxy.spend_guard import orchestrator
    from tokenpak.proxy.spend_guard.pending import PendingStore
    from tokenpak.proxy.spend_guard.reservation import ReservationStore, ReservationUnavailable
    from tokenpak.proxy.streaming import iter_sse_events

    from .spend_guard.native_text_fixtures import BETA, native_text_body

    body = native_text_body(max_tokens=16)
    pending = PendingStore(str(domain[1]))
    held = pending.store(
        session_id="session-a",
        body=json.dumps(body).encode(),
        headers={} if legacy else {"X-TokenPak-Agent": "agent-a"},
        target_url=URL,
        provider="anthropic",
        model=MODEL,
        projected_tokens=16,
        projected_cost_usd=0,
    )
    if expired:
        with sqlite3.connect(domain[1]) as conn:
            conn.execute(
                "UPDATE pending_requests SET expires_at=0 WHERE pending_id=?", (held.pending_id,)
            )
    calls = []

    def unavailable(*args, **kwargs):
        calls.append(failure)
        raise ReservationUnavailable("synthetic admission failure")

    if failure == "estimator":
        monkeypatch.setattr(orchestrator, "run_estimate", unavailable)
    else:
        monkeypatch.setattr(ReservationStore, "reserve", unavailable)
    registry = breaker_module.get_circuit_breaker_registry()
    registry.get_state("anthropic")
    body["messages"][0]["content"] = [{"type": "text", "text": text}]
    headers = {"anthropic-beta": BETA, "X-Claude-Code-Session-Id": "session-a"}
    status, response = send(domain, body=body, url=URL + "?beta=true", headers=headers)
    assert status == 200
    # A streamed request gets its answer as a stream.
    events = list(iter_sse_events(response))
    assert "cancelled the held request" in events[2]["delta"]["text"]
    assert events[-1]["type"] == "message_stop"
    assert pending.get_by_id(held.pending_id).status == "discarded"
    assert calls == [] and domain[3] == []
    assert registry.all_statuses()["anthropic"]["total_failures"] == 0
    with sqlite3.connect(domain[1]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM budget_reservations").fetchone()[0] == 0

    # The same fault must still block work that would actually be forwarded.
    next_body = native_text_body(max_tokens=16)
    next_body["messages"][0]["content"][-1]["text"] = "different synthetic work"
    status, response = send(domain, body=next_body, url=URL + "?beta=true", headers=headers)
    assert status == 402
    assert json.loads(response)["error"]["reason"] == "spend_guard_state_unavailable"
    assert calls == [failure] and domain[3] == []

# SPDX-License-Identifier: Apache-2.0
"""Doctor describes observed database state without inferring its age or migrating it."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from tokenpak.cli.commands import doctor
from tokenpak.proxy.monitor import Monitor


@pytest.fixture
def monitor_db(tmp_path, monkeypatch):
    # Space and hash exercise URI escaping while remaining valid on Windows.
    home = tmp_path / "home #"
    state = home / ".tpk"
    state.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("TOKENPAK_HOME", str(state))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.setattr(doctor, "_route_state", lambda: ("not routed", None))
    monkeypatch.setattr(doctor, "_update_state", lambda: ("unknown", None))
    monkeypatch.setattr(doctor, "_proxy_state", lambda: "stopped")
    monkeypatch.setattr(doctor, "_proxy_owned", lambda: False)
    monkeypatch.setattr(doctor, "_proxy_get", lambda *_a, **_k: None)
    monkeypatch.setattr("tokenpak.creds.doctor.run", lambda *_a, **_k: [])

    def no_network(*_args, **_kwargs):
        raise OSError("network disabled for isolated doctor fixture")

    monkeypatch.setattr(doctor.socket, "socket", no_network)
    monkeypatch.setattr(doctor.urllib.request, "urlopen", no_network)
    return state / "monitor.db"


def _initialize(db_path, kind, populated):
    if kind == "current":
        # Exercise the actual initializer, including its optional-migration
        # behavior; a fabricated modern schema would miss this regression.
        monitor = Monitor(db_path)
        assert monitor.stop()
    else:
        # Historical requests-only layout, also used by the legacy migration
        # fixtures. Never run Monitor on it: that would upgrade away the case.
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "CREATE TABLE requests (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "timestamp TEXT NOT NULL, model TEXT NOT NULL, input_tokens INTEGER, "
                "output_tokens INTEGER, estimated_cost REAL, session_id TEXT DEFAULT '')"
            )
            conn.commit()
    with closing(sqlite3.connect(db_path)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert "schema_version" not in tables
        assert ("budget_alerts" in tables) == (kind == "current")
        if populated:
            conn.execute(
                "INSERT INTO requests (timestamp, model, input_tokens, output_tokens, "
                "estimated_cost) VALUES ('2026-01-01T12:00:00', 'test-model', 10, 2, 0.01)"
            )
            conn.commit()


def _snapshot(db_path):
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as conn:
        dump = tuple(conn.iterdump())
    return db_path.read_bytes(), dump


def _run_unchanged(db_path, output_json, capsys):
    before = _snapshot(db_path)
    capsys.readouterr()
    doctor.run_doctor(output_json=output_json)
    output = capsys.readouterr().out
    assert _snapshot(db_path) == before, "doctor must not change database bytes, schema, or rows"
    return output


@pytest.mark.parametrize("kind", ["current", "legacy"])
@pytest.mark.parametrize("populated", [False, True], ids=["empty", "populated"])
@pytest.mark.parametrize("output_json", [False, True], ids=["human", "json"])
def test_unversioned_database_description_is_factual_and_read_only(
    monitor_db, kind, populated, output_json, capsys
):
    _initialize(monitor_db, kind, populated)

    output = _run_unchanged(monitor_db, output_json, capsys)

    assert "legacy DB" not in output
    schema_message = "DB schema version   not recorded (no schema_version table)"
    budget_message = (
        "Budget controller   0 alert rows, 0 triggered"
        if kind == "current"
        else "Budget controller   alert history unavailable (no budget_alerts table)"
    )
    if output_json:
        checks = {check["check"]: check for check in json.loads(output)["checks"]}
        assert checks["db_rowcount"]["status"] == "pass"
        assert checks["db_rowcount"]["detail"].endswith(f"rows={int(populated)}")
        assert checks["db_schema_version"]["message"] == schema_message
        assert checks["db_schema_version"]["status"] == "warn"
        assert checks["budget_controller"]["message"] == budget_message
        assert checks["budget_controller"]["status"] == ("pass" if kind == "current" else "warn")
    else:
        assert schema_message in output
        assert budget_message in output
        assert f"{int(populated)} rows" in output


@pytest.mark.parametrize("versioned", [False, True], ids=["empty-version-table", "versioned"])
@pytest.mark.parametrize("triggered", [0, 1], ids=["inactive-alert", "triggered-alert"])
def test_recorded_version_and_alert_status_remain_read_only(
    monitor_db, versioned, triggered, capsys
):
    _initialize(monitor_db, "current", False)
    with closing(sqlite3.connect(monitor_db)) as conn:
        conn.execute(
            "CREATE TABLE schema_version (version INTEGER, applied_at TEXT, description TEXT)"
        )
        if versioned:
            conn.execute("INSERT INTO schema_version VALUES (3, '2026-01-01', 'test migration')")
        conn.execute(
            "INSERT INTO budget_alerts (timestamp, triggered) VALUES ('2026-01-01', ?)",
            (triggered,),
        )
        conn.commit()

    output = _run_unchanged(monitor_db, True, capsys)
    checks = {check["check"]: check for check in json.loads(output)["checks"]}

    schema = checks["db_schema_version"]
    assert schema["status"] == ("pass" if versioned else "warn")
    assert schema["message"] == (
        "DB schema version   v3 — applied 2026-01-01"
        if versioned
        else "DB schema version   schema_version table empty"
    )
    budget = checks["budget_controller"]
    assert budget["status"] == ("warn" if triggered else "pass")
    assert budget["message"] == f"Budget controller   1 alert rows, {triggered} triggered"


def test_token_savings_leave_refused_requests_out(monitor_db, capsys):
    _initialize(monitor_db, "current", False)
    with closing(sqlite3.connect(monitor_db)) as conn, conn:
        conn.executemany(
            "INSERT INTO requests (timestamp, model, input_tokens, compressed_tokens, "
            "cache_origin, status_code) VALUES (datetime('now'), 'm', ?, ?, 'proxy', ?)",
            [(1000, 250, 200), (9000, 7000, 429), (9000, 900, 529), (9000, 900, 0)],
        )
    doctor.run_doctor()
    out = capsys.readouterr().out
    assert "250 saved (25.0%) — 1 reqs" in out
    assert "3/4 errors" in out  # the error rate still counts them


@pytest.mark.parametrize(
    ("rows", "summary"),
    [
        ([(1000, 0, "proxy"), (500, 0, "client")], "0 saved (0.0%) — 2 reqs"),
        ([(1000, 250, "proxy")], "250 saved (25.0%) — 1 reqs"),
        ([(1000, 250, "provider_auto")], "250 saved (25.0%) — 1 reqs"),
        ([(1000, -40, "proxy"), (1000, 100, "proxy")], "100 saved (5.0%) — 2 reqs"),
        # `status` credits only a change that the proxy made.
        ([(1000, 400, "client"), (1000, 400, "unknown"), (1000, 400, None)], "0 saved (0.0%)"),
        ([(1000, None, "proxy")], "no compressed request data yet"),
    ],
)
def test_token_savings_are_the_tokens_compression_removed(monitor_db, capsys, rows, summary):
    _initialize(monitor_db, "current", False)
    with closing(sqlite3.connect(monitor_db)) as conn:
        conn.executemany(
            "INSERT INTO requests (timestamp, model, input_tokens, compressed_tokens, cache_origin)"
            " VALUES ('2026-01-01T12:00:00', 'test-model', ?, ?, ?)",
            rows,
        )
        conn.commit()
    doctor.run_doctor()
    line = next(x for x in capsys.readouterr().out.splitlines() if "Token savings" in x)
    assert summary in line

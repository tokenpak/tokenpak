# SPDX-License-Identifier: Apache-2.0
"""A synthetic secret in a name must not leave in a command export.

The handoff commands have their own markers in ``tests/proxy/test_handoff_check.py`` and
``tests/proxy/test_transfer_cli.py``.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sqlite3
from contextlib import closing
from datetime import date

import pytest

from tokenpak import _cli_core
from tokenpak.cli.commands import cost as cost_command
from tokenpak.cli.commands.telemetry import _FIELDS, cmd_telemetry_export
from tokenpak.proxy import _retention_policy
from tokenpak.security import retention_policy
from tokenpak.telemetry.models import Cost, TelemetryEvent, Usage
from tokenpak.telemetry.storage import TelemetryDB

AWS = "AKIA" + "QZ7RTYLK3MNBV8WX"
GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
# Names that people use. The telephone number is not a high-confidence finding.
CLEAN = [
    "claude-sonnet-4-6",
    "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-opus-4-1-20250805-v1:0",
    "ft:gpt-4o-mini-2024-07-18:team::9XyZabCD",
    'агент "7", 用户\nnext',
    "call 555-123-4567",
    "7f3c1a52-0b9e-4a41-9a51-3f6f0c1d2e3f",
    "=1+2",
    "",
]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "TOKENPAK_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("TOKENPAK_DB", "TOKENPAK_MONITOR_DB", "TOKENPAK_BUDGET_DB"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(_cli_core, "_proxy_get", lambda *args: None)
    return tmp_path


@pytest.fixture(params=["redact", "warn", "block", "off"])
def dlp(request, monkeypatch):
    """The setting for provider traffic does not change an export."""
    if request.param == "off":
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    else:
        monkeypatch.setenv("TOKENPAK_DLP_MODE", request.param)


def telemetry(tmp_path, capsys, names, fmt, trace="trace", provider=None):
    path = tmp_path / "telemetry.db"
    path.unlink(missing_ok=True)
    db = TelemetryDB(str(path))
    for number, name in enumerate(names):
        key = f"{trace}-{number}"
        event = TelemetryEvent(
            trace_id=key,
            request_id=key,
            ts=1_700_000_000.0 + number,
            provider=name,
            model=name,
            agent_id=name,
            status=name,
        )
        usage = Usage(trace_id=key, input_billed=5551234567, output_billed=1)
        db.insert_trace(event, usage, Cost(trace_id=key, cost_total=0.0015), [])
    db.close()
    cmd_telemetry_export(
        argparse.Namespace(format=fmt, since=None, until=None, provider=provider, _db_path=path)
    )
    return capsys.readouterr().out


def requests_db(tmp_path, names):
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as conn, conn:
        conn.execute(
            "CREATE TABLE requests(id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT, "
            "estimated_cost REAL, status_code INTEGER, cost_basis TEXT, input_tokens INTEGER, "
            "output_tokens INTEGER, agent_id TEXT)"
        )
        conn.executemany(
            "INSERT INTO requests(timestamp, model, estimated_cost, status_code, cost_basis, "
            "input_tokens, output_tokens, agent_id) VALUES(?, ?, 0.25, 200, '', 5551234567, 2, ?)",
            [(date.today().isoformat(), name, name) for name in names],
        )


def cost(capsys, *options):
    parser = argparse.ArgumentParser()
    _cli_core._build_cost_parser(parser.add_subparsers())
    args = parser.parse_args(["cost", "--export-csv", *options])
    args.func(args)
    return capsys.readouterr().out


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_telemetry_export_hides_a_secret(tmp_path, capsys, dlp, fmt):
    out = telemetry(tmp_path, capsys, [AWS, f"bot {GITHUB} x"], fmt)
    assert AWS not in out and GITHUB not in out
    if fmt == "json":
        rows = json.loads(out)["data"]
    else:
        rows = list(csv.DictReader(io.StringIO(out.split("# summary")[0])))
    for row, name in zip(
        rows, ["[REDACTED:aws-access-key]", "bot [REDACTED:github-token] x"], strict=True
    ):
        assert {row[key] for key in ("provider", "model", "agent_id", "status")} == {name}
        assert int(row["input_tokens"]) == 5551234567 and float(row["cost_usd"]) == 0.0015
    assert [row["trace_id"] for row in rows] == ["trace-0", "trace-1"]


@pytest.mark.parametrize("rule", ["slack-token", "url-password", "password", "ssn"])
def test_each_high_confidence_severity_counts(rule):
    text = {
        "slack-token": "xoxb-" + "123456789012-123456789012-AbCdEfGhIjKlMnOpQrStUvWx",
        "url-password": "https://bot:" + "s3cr3tPassw0rdX@example.com",
        "password": "password=" + "Tr0ub4dor9xQz",
        "ssn": "123-45-" + "6789",
    }[rule]
    assert f"[REDACTED:{rule}]" in retention_policy._redact_export_text(f"bot {text}")


def test_the_filter_in_the_telemetry_header_is_a_name_too(tmp_path, capsys):
    out = telemetry(tmp_path, capsys, [AWS], "json", provider=AWS)
    assert AWS not in out and len(json.loads(out)["data"]) == 1


def test_the_filter_is_hidden_also_without_a_database(tmp_path, capsys):
    cmd_telemetry_export(
        argparse.Namespace(
            format="json", since=None, until=None, provider=AWS, _db_path=tmp_path / "none.db"
        )
    )
    out = capsys.readouterr().out
    assert json.loads(out)["meta"]["filters"]["provider"] == "[REDACTED:aws-access-key]"


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_telemetry_export_never_changes_an_id(tmp_path, capsys, fmt):
    """Two records with one redacted ID could not be told apart."""
    out = telemetry(tmp_path, capsys, ["m"], fmt, trace=AWS)
    assert f"{AWS}-0" in out and "REDACTED" not in out


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_a_clean_telemetry_export_is_byte_identical(tmp_path, capsys, monkeypatch, fmt):
    monkeypatch.setattr("tokenpak.cli.commands.telemetry.datetime", _Clock)
    out = telemetry(tmp_path, capsys, CLEAN, fmt)
    monkeypatch.setattr(_retention_policy, "_redact_export_row", lambda row: row)
    assert telemetry(tmp_path, capsys, CLEAN, fmt) == out and "555-123-4567" in out


class _Clock:
    @staticmethod
    def now(zone):
        return _Clock

    @staticmethod
    def isoformat():
        return "2026-01-01T00:00:00+00:00"


@pytest.mark.parametrize("options", [(), ("--by-model",)], ids=["entries", "by-model"])
def test_cost_export_hides_a_secret(home, capsys, dlp, options):
    requests_db(home, [AWS, f"bot {GITHUB} x"])
    out = cost(capsys, *options)
    assert AWS not in out and GITHUB not in out
    rows = list(csv.DictReader(io.StringIO(out)))
    assert {row["model"] for row in rows} == {
        "[REDACTED:aws-access-key]",
        "bot [REDACTED:github-token] x",
    }
    assert all(row["tokens_input"] == "5551234567" for row in rows)
    if not options:
        assert {row["agent"] for row in rows} == {row["model"] for row in rows}


def test_the_other_cost_export_hides_a_secret(home):
    requests_db(home, [AWS, "claude"])
    lines = cost_command.export_csv_data("today").splitlines()
    today = date.today().isoformat()
    assert lines[1:] == [
        f"{today},[REDACTED:aws-access-key],5551234567,2,0.25",
        f"{today},claude,5551234567,2,0.25",
    ]


@pytest.mark.parametrize("options", [(), ("--by-model",), None], ids=["entries", "by-model", "old"])
def test_a_clean_cost_export_is_byte_identical(home, capsys, monkeypatch, options):
    def export():
        return cost_command.export_csv_data() if options is None else cost(capsys, *options)

    requests_db(home, CLEAN)
    out = export()
    monkeypatch.setattr(_retention_policy, "_redact_export_row", lambda row: row)
    assert export() == out and "555-123-4567" in out


def test_every_column_is_either_a_name_or_left_alone():
    """A new column needs a decision here."""
    from tokenpak.telemetry._spend_report import COLUMNS

    names = retention_policy._EXPORT_NAME_FIELDS
    assert set(_FIELDS) - names == {
        "trace_id",
        "ts",
        "ts_iso",
        "duration_ms",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cost_usd",
    }
    assert set(COLUMNS) - names == {
        "request_id",
        "timestamp",
        "cost_usd",
        "tokens_input",
        "tokens_output",
    }


def test_the_policy_names_the_message_store(capsys):
    policy = retention_policy.build_retention_redaction_policy()
    (store,) = [s for s in policy["stores"] if s["store_id"] == "task_message_store"]
    assert store["exists"] is None and "host chooses" in store["location"]
    assert "30 days" in store["retention"] and "Off:" in store["purpose"]
    assert "plain text" in store["redaction"]
    shown = retention_policy.format_retention_redaction_policy(policy)
    assert "Task message store (companion pilot) [unknown (the host chooses the path)]" in shown


def test_the_policy_and_the_message_store_give_the_same_time():
    from tokenpak.companion import _task_capture

    assert _task_capture._KEPT_SECONDS == 30 * 24 * 3600

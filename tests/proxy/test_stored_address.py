# SPDX-License-Identifier: Apache-2.0
"""The ledgers store the address of a request without its query."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.cli.commands import status
from tokenpak.proxy import execution_ledger, monitor, url_credentials

ANTHROPIC = "https://api.anthropic.com/v1/messages"
GOOGLE = "https://generativelanguage.googleapis.com/v1beta/models/m:streamGenerateContent"
#: Each address with the part of it that is stored.
STORED = {
    ANTHROPIC: ANTHROPIC,
    f"{ANTHROPIC}?beta=true": f"{ANTHROPIC}?beta=true",
    f"{ANTHROPIC}?beta=true&note=private-word": ANTHROPIC,
    f"{ANTHROPIC}?note=private-word&beta=true": ANTHROPIC,
    f"{GOOGLE}?alt=sse&note=private-word": GOOGLE,
    f"{GOOGLE}?key=private-word": GOOGLE,
    "https://api.openai.com/v1/responses#private-word": "https://api.openai.com/v1/responses",
    "http://127.0.0.1:9/v1/chat/completions?private-word": "http://127.0.0.1:9/v1/chat/completions",
    "@".join(("https://name:private-word", "h.test:8443/x?a=b")): "https://h.test:8443/x",
    "https://[bad/x?a=private-word": "https://[bad/x",
    "": "",
}


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_DB", str(tmp_path / "execution_ledger.db"))
    return tmp_path


def log(path: Path) -> monitor.Monitor:
    ledger = monitor.Monitor(str(path))
    for address in STORED:
        ledger.log("m", 10, 5, 0.1, 100, 200, address)
    assert ledger.flush()
    return ledger


def test_both_ledgers_store_no_query(home: Path) -> None:
    log(home / "monitor.db")
    for number, address in enumerate(STORED):
        execution_ledger.begin_plan(f"plan-{number}", target_url=address)
    with closing(sqlite3.connect(home / "monitor.db")) as conn:
        rows = [row[0] for row in conn.execute("SELECT endpoint FROM requests ORDER BY id")]
    plans = [execution_ledger.lookup_plan(f"plan-{number}") for number in range(len(STORED))]
    assert rows == [plan["target_url"] for plan in plans] == list(STORED.values())
    for path in home.rglob("*"):
        assert not path.is_file() or b"private-word" not in path.read_bytes(), path.name


def test_the_reports_count_the_same_requests(home: Path, monkeypatch) -> None:
    log(home / "new.db")
    monkeypatch.setattr(monitor, "stored_address", url_credentials.without_credentials)
    log(home / "old.db")
    for group in (status._SOURCE_CASE, status._PROVIDER_CASE):
        new, old = (
            {name: part.requests for name, part in status._query_breakdown(str(home / db), group)}
            for db in ("new.db", "old.db")
        )
        assert new == old and sum(new.values()) == len(STORED)
        assert group == status._PROVIDER_CASE or new["Claude Code"] == 1

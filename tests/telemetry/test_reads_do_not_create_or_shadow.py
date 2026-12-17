# SPDX-License-Identifier: Apache-2.0
"""Reading telemetry must not create state, and must not read someone else's.

Two defects with one visible symptom — `tokenpak leaderboard` on a fresh
install printing a raw `sqlite3.OperationalError: no such table: requests`
traceback:

1. ``_get_conn`` used ``sqlite3.connect``, which *creates* the file when it is
   absent. A read materialised an empty database at the ambient umask and
   then failed on the first query. Read paths must not create state.

2. The resolver could prefer a database sitting somewhere other than the
   user's own home. An isolated HOME with no monitor store must still answer
   "no data" rather than reading a stale file the user never created and
   could not see.

"Nothing recorded yet" is a normal condition with a defined representation.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

_PROBE = """
import json, os
from pathlib import Path
from tokenpak.telemetry import query_dsl as q

resolved = q._default_db_path()
existed_before = resolved.exists() if resolved is not None else False
out = {
    "resolved": (str(resolved) if resolved is not None else None),
    "existed_before": existed_before,
}
try:
    q._get_conn()
    out["raised"] = None
except q.TelemetryUnavailable as exc:
    out["raised"] = "TelemetryUnavailable"
except Exception as exc:
    out["raised"] = type(exc).__name__
out["created"] = resolved is not None and resolved.exists() and not existed_before
out["usage"] = q.get_model_usage()
out["events"] = q.get_recent_events()
report = q.get_savings_report()
out["savings_available"] = report.available
out["savings_observations"] = report.observations
print(json.dumps(out))
"""


def _probe_environment(home: Path) -> dict[str, str]:
    return {
        **{k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
        "HOME": str(home),
        "USERPROFILE": str(home),
        "PYTHONUTF8": "1",
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    }


def _probe(home: Path, cwd: Path) -> dict:
    import json

    result = subprocess.run(
        [sys.executable, "-c", _PROBE],
        capture_output=True,
        encoding="utf-8",
        cwd=str(cwd),
        env=_probe_environment(home),
        timeout=180,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    (tmp_path / ".tpk").mkdir(parents=True)
    return tmp_path


def test_reading_an_absent_store_creates_nothing(home: Path) -> None:
    out = _probe(home, REPO_ROOT)

    assert out["raised"] == "TelemetryUnavailable", (
        f"expected the typed unavailable signal, got {out['raised']}"
    )
    assert out["resolved"] is None, f"expected no monitor store to resolve, got {out['resolved']}"
    assert not out["created"], f"a read created {out['resolved']}"
    assert not (home / ".tpk" / "monitor.db").exists()


def test_readers_degrade_instead_of_raising(home: Path) -> None:
    """The symptom users actually hit: a traceback out of a query helper."""
    out = _probe(home, REPO_ROOT)

    assert out["usage"] == []
    assert out["events"] == []
    # available=False is "could not read the store", distinct from a healthy
    # store with zero observations. It must never be rendered as measured 0.
    assert out["savings_available"] is False
    assert out["savings_observations"] == 0


def _seed_monitor_db(path: Path) -> None:
    """Create a minimally valid monitor.db: a ``requests`` table only."""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE requests ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, model TEXT, "
        "input_tokens INTEGER, output_tokens INTEGER, estimated_cost REAL, "
        "status_code INTEGER, compressed_tokens INTEGER, cache_read_tokens INTEGER, "
        "cache_origin TEXT DEFAULT 'unknown')"
    )
    conn.commit()
    conn.close()


def test_savings_legacy_columns_and_escaped_path(tmp_path: Path) -> None:
    from tokenpak.telemetry.query_dsl import get_savings_report

    path = tmp_path / "report #1 %20.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""CREATE TABLE requests (
            timestamp TEXT, model TEXT, status_code INT, estimated_cost REAL,
            input_tokens INT, cache_read_tokens INT, compressed_tokens INT)""")
        conn.executemany(
            """INSERT INTO requests VALUES (
                datetime('now', 'localtime'), 'gpt-4o', 200, 0.01, 1000, ?, 0)""",
            [(900,), (0,), (None,), ("bad",), (-1,)],
        )
        conn.commit()
        conn.execute("INSERT INTO requests SELECT * FROM requests")
        pending = get_savings_report(path)
        assert pending.available and pending.observations == 5
        assert pending.cache_hit_rate == 0.5
        assert pending.savings_amount > 0
        conn.commit()
    committed = get_savings_report(path, days=10**100)
    assert committed.observations == 10
    assert committed.cache_hit_rate == 0.5
    assert committed.savings_amount == 2 * pending.savings_amount


def test_a_database_in_the_source_tree_does_not_shadow_the_home(home: Path, tmp_path: Path) -> None:
    """Resolution must answer to HOME, not to an unrelated file elsewhere on disk."""
    fake_repo = tmp_path / "checkout"
    fake_repo.mkdir()
    decoy = fake_repo / "monitor.db"
    _seed_monitor_db(decoy)

    real = home / ".tpk" / "monitor.db"
    _seed_monitor_db(real)

    out = _probe(home, REPO_ROOT)
    assert str(decoy) != out["resolved"]
    assert out["resolved"] == str(real), (
        f"resolved to {out['resolved']}, expected the user's home store {real}"
    )


@pytest.mark.parametrize("verb", ["leaderboard", "compare"])
def test_telemetry_verbs_report_no_data_instead_of_a_traceback(home: Path, verb: str) -> None:
    (home / ".tpk" / ".seen_intro").touch()
    result = subprocess.run(
        [sys.executable, "-m", "tokenpak.cli", verb],
        capture_output=True,
        encoding="utf-8",
        cwd=str(REPO_ROOT),
        env={
            **_probe_environment(home),
            "NO_COLOR": "1",
            "TERM": "dumb",
            "TOKENPAK_PORT": "8899",
        },
        timeout=180,
    )
    combined = result.stdout + result.stderr
    assert "Traceback" not in combined, f"`{verb}` still crashes:\n{combined}"
    assert "no such table" not in combined, combined
    assert result.returncode == 0, f"`{verb}` exited {result.returncode}:\n{combined}"

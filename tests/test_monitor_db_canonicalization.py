"""Tests for monitor.db reader canonicalization.

Verifies that the previously-hardcoded readers now resolve the monitor DB
through ``tokenpak._paths`` instead of literal legacy paths, so every reader
agrees on the same store and none defaults to the pre-dot ``~/tokenpak/``
location.
"""

from __future__ import annotations

import importlib
import sqlite3
from pathlib import Path

import pytest


def _make_monitor_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, timestamp TEXT, model TEXT)")
    conn.execute("INSERT INTO requests (timestamp, model) VALUES ('2026-06-01T00:00:00', 'm')")
    conn.commit()
    conn.close()


def test_canonical_resolves_to_tpk(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    canonical = tmp_path / ".tpk" / "monitor.db"
    _make_monitor_db(canonical)

    from tokenpak import _paths

    importlib.reload(_paths)
    resolved = _paths.monitor_db(mode="read")
    assert resolved is not None
    assert resolved.resolve() == canonical.resolve()


def test_impl_resolver_no_legacy_predot_default(tmp_path, monkeypatch):
    # With no DB anywhere, the resolver default must be canonical ~/.tpk, never
    # the legacy ~/tokenpak/monitor.db that the hardcoded reader used to return.
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.delenv("TOKENPAK_DB", raising=False)

    from tokenpak.cli import _impl

    importlib.reload(_impl)
    resolved = _impl._resolve_db_path()
    assert Path(resolved) == tmp_path / ".tpk" / "monitor.db"


def test_impl_resolver_finds_canonical_db(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    canonical = tmp_path / ".tpk" / "monitor.db"
    _make_monitor_db(canonical)

    from tokenpak import _paths
    from tokenpak.cli import _impl

    importlib.reload(_paths)
    importlib.reload(_impl)
    assert _impl._resolve_db_path() == str(canonical)


@pytest.mark.parametrize(
    "modname",
    [
        "tokenpak.cli.commands.budget",
        "tokenpak.cli.commands.optimize",
    ],
)
def test_command_default_monitor_db_is_canonical(modname, tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.delenv("TOKENPAK_DB", raising=False)

    mod = importlib.import_module(modname)
    # No reload. These resolve at call time, so the current environment is
    # what they must answer to; reloading first was how the old import-time
    # constant was made to look dynamic.
    resolved = mod._monitor_db()
    # No legacy ~/.tokenpak/data default; resolver-backed canonical instead.
    assert Path(resolved) == tmp_path / ".tpk" / "monitor.db"


def test_command_monitor_db_respects_env_override(tmp_path, monkeypatch):
    # Reports follow the proxy writer, which uses an override only when it names
    # a usable monitor. Keep a profile monitor too, so the override must win.
    profile = tmp_path / "profile"
    _make_monitor_db(profile / "monitor.db")
    monkeypatch.setenv("TOKENPAK_HOME", str(profile))
    custom = tmp_path / "custom.db"
    _make_monitor_db(custom)
    monkeypatch.setenv("TOKENPAK_DB", str(custom))

    import tokenpak.cli.commands.budget as budget
    import tokenpak.cli.commands.optimize as optimize

    # Imported once, before the env var was read by anything: a call-time
    # resolver must still see it. This used to reload the module, which meant
    # the assertion could not fail for the reason it existed to catch.
    assert budget._monitor_db() == str(custom)
    assert optimize._monitor_db() == str(custom)

    # And it must track a *change* to the environment, not just its value at
    # first call.
    second = tmp_path / "second.db"
    _make_monitor_db(second)
    monkeypatch.setenv("TOKENPAK_DB", str(second))
    assert budget._monitor_db() == str(second)


def test_doctor_claude_code_paths_are_canonical(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.delenv("TOKENPAK_DB", raising=False)

    from tokenpak import _paths
    from tokenpak.cli.commands import doctor_claude_code as dcc

    importlib.reload(_paths)
    importlib.reload(dcc)
    # No active DB -> canonical fresh-install path, not legacy ~/.tokenpak.
    assert Path(dcc._monitor_db_path()) == tmp_path / ".tpk" / "monitor.db"
    # pid path follows the resolved home (canonical when no legacy exists)
    assert Path(dcc._proxy_pid_path()) == tmp_path / ".tpk" / "proxy.pid"

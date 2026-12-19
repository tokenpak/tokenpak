# SPDX-License-Identifier: Apache-2.0
"""Regression tests for Gemini/Antigravity doctor targeting, companion cost
model persistence across Python/bash readers, and MCP cache_audit timeouts.
"""

from __future__ import annotations

import datetime
import http.server
import json
import os
import re
import socket
import sqlite3
import threading
import time
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

from tokenpak.companion import _sqlite
from tokenpak.companion.budget.tracker import BudgetTracker
from tokenpak.companion.gemini import clients, doctor, hook_runner, launcher, uninstall
from tokenpak.companion.hooks import pre_send
from tokenpak.companion.mcp import tools as mcp_tools

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _fake_binary(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\necho 1.6.0\n", encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o755)
    return path


def _isolated_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir(parents=True, exist_ok=True)
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "PATH": str(empty_bin),
        "LOCALAPPDATA": str(tmp_path / "localappdata"),
        "APPDATA": str(tmp_path / "appdata"),
        "TOKENPAK_HOME": str(tmp_path / "tpk"),
        "TOKENPAK_COMPANION_JOURNAL_DIR": str(tmp_path / "tpk" / "companion"),
    }
    env.update(extra)
    return env


def _apply_env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for key in (
        "TOKENPAK_GEMINI_CLIENT",
        "TOKENPAK_ANTIGRAVITY_BINARY",
        "TOKENPAK_GEMINI_BINARY",
        "TOKENPAK_ANTIGRAVITY_CONFIG_DIR",
        "TOKENPAK_GEMINI_CONFIG_DIR",
        "GEMINI_CLI_HOME",
        "TOKENPAK_PROXY_URL",
        "TOKENPAK_COMPANION_BUDGET",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


# ---------------------------------------------------------------------------
# 1. tokenpak gemini doctor auto-target filtering & IDE-only Antigravity
# ---------------------------------------------------------------------------


class TestGeminiDoctorTargetSelection:
    def test_auto_skips_unrelated_gemini_settings_when_antigravity_installed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        agy = _fake_binary(tmp_path / "bin" / ("agy.exe" if os.name == "nt" else "agy"))
        env = _isolated_env(tmp_path, TOKENPAK_ANTIGRAVITY_BINARY=str(agy))
        _apply_env(monkeypatch, env)

        # Third-party tool (e.g. aws-cli) created ~/.gemini/settings.json, but
        # Gemini CLI is not installed and TokenPak was only configured for Antigravity.
        paths = clients.resolve_paths(env)
        paths.gemini_settings.parent.mkdir(parents=True, exist_ok=True)
        paths.gemini_settings.write_text(
            json.dumps({"mcpServers": {"aws-mcp": {"command": "uvx", "args": []}}}),
            encoding="utf-8",
        )
        assert launcher.main([], client="antigravity", install_only=True) == 0

        # detect_available_clients parity with `tokenpak integrate` stays intact.
        assert clients.detect_available_clients(env, include_config_only=True) == [
            "antigravity",
            "gemini",
        ]

        with (
            patch.object(doctor, "_local_proxy_is_healthy", return_value=True),
            patch.object(doctor, "check_mcp_ping", return_value=(True, "MCP initialize OK")),
        ):
            rc = doctor.run(client=None, environ=env)
        out = capsys.readouterr().out
        assert rc == 0
        assert "clients: Antigravity" in out
        assert "skipped (not installed): Gemini CLI" in out
        assert "Gemini CLI binary" not in out

        # Explicit --client gemini, --client all, or TOKENPAK_GEMINI_CLIENT=gemini
        # are never skipped.
        with (
            patch.object(doctor, "_local_proxy_is_healthy", return_value=True),
            patch.object(doctor, "check_mcp_ping", return_value=(True, "MCP initialize OK")),
        ):
            assert doctor.run(client="gemini", environ=env) == 1
            assert doctor.run(client="all", environ=env) == 1
            env_forced = {**env, "TOKENPAK_GEMINI_CLIENT": "gemini"}
            assert doctor.run(client=None, environ=env_forced) == 1

    @pytest.mark.parametrize(
        "corrupt_bytes",
        [b'{"x": NaN}', b'{"x": 1e400}', b"{not json"],
        ids=["NaN", "1e400", "syntax"],
    )
    def test_auto_does_not_skip_corrupt_gemini_settings(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        corrupt_bytes: bytes,
    ) -> None:
        agy = _fake_binary(tmp_path / "bin" / ("agy.exe" if os.name == "nt" else "agy"))
        env = _isolated_env(tmp_path, TOKENPAK_ANTIGRAVITY_BINARY=str(agy))
        _apply_env(monkeypatch, env)
        assert launcher.main([], client="antigravity", install_only=True) == 0

        paths = clients.resolve_paths(env)
        paths.gemini_settings.write_bytes(corrupt_bytes)

        with (
            patch.object(doctor, "_local_proxy_is_healthy", return_value=True),
            patch.object(doctor, "check_mcp_ping", return_value=(True, "MCP initialize OK")),
        ):
            rc = doctor.run(client=None, environ=env)
        assert rc == 1
        assert paths.gemini_settings.read_bytes() == corrupt_bytes

    def test_auto_keeps_user_owned_tokenpak_entry_and_tracks_install_uninstall_cycle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agy = _fake_binary(tmp_path / "bin" / ("agy.exe" if os.name == "nt" else "agy"))
        gem = _fake_binary(tmp_path / "bin" / ("gemini.exe" if os.name == "nt" else "gemini"))
        env = _isolated_env(
            tmp_path,
            TOKENPAK_ANTIGRAVITY_BINARY=str(agy),
            TOKENPAK_GEMINI_BINARY=str(gem),
        )
        _apply_env(monkeypatch, env)

        paths = clients.resolve_paths(env)
        paths.gemini_settings.parent.mkdir(parents=True, exist_ok=True)
        paths.gemini_settings.write_text(
            json.dumps({"mcpServers": {"aws-mcp": {"command": "uvx"}}}),
            encoding="utf-8",
        )
        assert launcher.main([], client="all", install_only=True) == 0

        # Remove gemini binary while TokenPak config is still in settings.json:
        # doctor must still inspect Gemini CLI because TokenPak is configured there.
        gem.unlink()
        targets, skipped = doctor._select_doctor_targets(None, environ=env)
        assert targets == ["antigravity", "gemini"]
        assert skipped == []

        # Uninstall TokenPak from Gemini CLI (aws-mcp remains in settings.json):
        # doctor --client auto now skips Gemini CLI and passes for Antigravity.
        assert uninstall.run(client="gemini", environ=env) == 0
        assert (
            "aws-mcp" in json.loads(paths.gemini_settings.read_text(encoding="utf-8"))["mcpServers"]
        )
        with (
            patch.object(doctor, "_local_proxy_is_healthy", return_value=True),
            patch.object(doctor, "check_mcp_ping", return_value=(True, "MCP initialize OK")),
        ):
            assert doctor.run(client=None, environ=env) == 0

        # A user-owned tokenpak-companion entry in settings.json is still inspected.
        paths.gemini_settings.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "aws-mcp": {"command": "uvx"},
                        "tokenpak-companion": {"command": "custom-mcp"},
                    }
                }
            ),
            encoding="utf-8",
        )
        targets_user, skipped_user = doctor._select_doctor_targets(None, environ=env)
        assert targets_user == ["antigravity", "gemini"]
        assert skipped_user == []

    def test_ide_only_antigravity_warns_on_missing_cli_binary_and_passes_when_configured(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env = _isolated_env(tmp_path)
        _apply_env(monkeypatch, env)

        paths = clients.resolve_paths(env)
        paths.antigravity_config_dir.mkdir(parents=True, exist_ok=True)

        # Before install, doctor fails (MCP, hooks, skills, GEMINI.md missing).
        with (
            patch.object(doctor, "_local_proxy_is_healthy", return_value=True),
            patch.object(doctor, "check_mcp_ping", return_value=(True, "MCP initialize OK")),
        ):
            assert doctor.run(client=None, environ=env) == 1

        # After --install-only, doctor passes with WARN on missing `agy` binary.
        assert launcher.main([], client="antigravity", install_only=True) == 0
        capsys.readouterr()
        with (
            patch.object(doctor, "_local_proxy_is_healthy", return_value=True),
            patch.object(doctor, "check_mcp_ping", return_value=(True, "MCP initialize OK")),
        ):
            rc = doctor.run(client=None, environ=env)
        out = capsys.readouterr().out
        assert rc == 0
        assert "[WARN] Antigravity binary" in out
        assert "IDE/app config at" in out


# ---------------------------------------------------------------------------
# 2. companion_costs.model persistence & Python/Bash reader parity
# ---------------------------------------------------------------------------


def _extract_bash_daily_spend_queries(script_path: Path) -> tuple[str, str]:
    """Extract the primary and fallback sqlite3 queries from a bash hook."""
    text = script_path.read_text(encoding="utf-8")
    matches = re.findall(
        r'"(SELECT COALESCE\(SUM\(session_spend\), 0\) FROM \(.*?\);)"', text, re.S
    )
    assert len(matches) == 2, f"expected 2 daily spend queries in {script_path.name}"
    return matches[0], matches[1]


class TestCompanionCostModelPersistence:
    def test_antigravity_and_gemini_hooks_persist_model_in_budget_db(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path))
        monkeypatch.setenv("TOKENPAK_COMPANION_SHOW_COST", "0")
        monkeypatch.delenv("TOKENPAK_COMPANION_BUDGET", raising=False)
        monkeypatch.setattr(_sqlite, "request_async_pre_send_flush", lambda _d: False)

        hook_runner.handle_antigravity_event(
            "PreInvocation",
            {
                "conversationId": "agy-model-sess",
                "invocationNum": 0,
                "lastUserInput": "check companion status please",
                "modelName": "gemini-4-neon-xhigh",
            },
        )
        hook_runner.handle_gemini_event(
            "BeforeAgent",
            {
                "session_id": "gem-model-sess",
                "prompt": "check gemini cli status please",
                "model": "gemini-2.5-pro",
            },
        )
        assert _sqlite.flush_pre_send_events(tmp_path) == 2

        conn = sqlite3.connect(str(tmp_path / "budget.db"))
        try:
            rows = dict(conn.execute("SELECT session_id, model FROM companion_costs").fetchall())
            kinds = dict(conn.execute("SELECT session_id, kind FROM companion_costs").fetchall())
        finally:
            conn.close()
        assert rows == {
            "agy-model-sess": "gemini-4-neon-xhigh",
            "gem-model-sess": "gemini-2.5-pro",
        }
        assert kinds == {"agy-model-sess": "estimate", "gem-model-sess": "estimate"}

    def test_claude_pre_send_hook_persists_model_and_sanitizes_surrogates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path))
        monkeypatch.setenv("TOKENPAK_COMPANION_SHOW_COST", "0")
        monkeypatch.delenv("TOKENPAK_COMPANION_BUDGET", raising=False)
        monkeypatch.setattr(_sqlite, "request_async_pre_send_flush", lambda _d: False)

        payload = {
            "session_id": "claude-model-sess",
            "prompt": "hello world",
            "model": "claude-opus-5-5",
        }
        monkeypatch.setattr(
            pre_send.sys, "stdin", type("S", (), {"read": lambda self: json.dumps(payload)})()
        )
        assert pre_send.main() == 0

        bad_payload = {
            "session_id": "claude-surrogate-sess",
            "prompt": "hello world",
            "model": "bad\ud800model",
        }
        monkeypatch.setattr(
            pre_send.sys,
            "stdin",
            type("S", (), {"read": lambda self: json.dumps(bad_payload)})(),
        )
        assert pre_send.main() == 0
        assert _sqlite.flush_pre_send_events(tmp_path) == 2

        conn = sqlite3.connect(str(tmp_path / "budget.db"))
        try:
            rows = dict(conn.execute("SELECT session_id, model FROM companion_costs").fetchall())
        finally:
            conn.close()
        assert rows["claude-model-sess"] == "claude-opus-5-5"
        assert rows["claude-surrogate-sess"] == "bad?model"

    @pytest.mark.parametrize("bad_model", [None, 123, True, 1.5, [], {}, "bad\ud800model"])
    def test_queue_pre_send_rejects_invalid_model_arg(
        self, tmp_path: Path, bad_model: object
    ) -> None:
        with pytest.raises(ValueError, match="cost model"):
            _sqlite.queue_pre_send_event(
                tmp_path,
                session_id="bad-model-sess",
                timestamp=100.0,
                date="2026-12-18",
                entry_type="auto",
                content="pre-send",
                metadata_json="{}",
                tokens_est=10,
                cost_est=0.001,
                model=bad_model,  # type: ignore[arg-type]
            )

    def test_legacy_v1_pending_event_without_model_and_invalid_model_quarantine(
        self, tmp_path: Path
    ) -> None:
        pending_dir = _sqlite._pre_send_pending_dir(tmp_path)
        pending_dir.mkdir(parents=True, exist_ok=True)

        # Older v1 pending record without cost.model must flush cleanly.
        legacy_id = "00000000000000000100-1-0"
        (pending_dir / f"{legacy_id}.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "event_id": legacy_id,
                    "timestamp": 100.0,
                    "date": "2026-12-18",
                    "session_id": "legacy-v1",
                    "journal": {
                        "entry_type": "auto",
                        "content": "pre-send",
                        "metadata_json": "{}",
                    },
                    "cost": {"input_tokens": 50, "estimated_cost": 0.005},
                }
            ),
            encoding="utf-8",
        )

        # Malformed cost.model values must be quarantined, not crash flush.
        for idx, bad_val in enumerate([None, 42, True, ["m"], "lone\ud800surrogate"]):
            bad_id = f"0000000000000000020{idx}-1-0"
            (pending_dir / f"{bad_id}.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "event_id": bad_id,
                        "timestamp": 200.0 + idx,
                        "date": "2026-12-18",
                        "session_id": f"bad-{idx}",
                        "journal": {
                            "entry_type": "auto",
                            "content": "pre-send",
                            "metadata_json": "{}",
                        },
                        "cost": {
                            "input_tokens": 50,
                            "estimated_cost": 0.005,
                            "model": bad_val,
                        },
                    }
                ),
                encoding="utf-8",
            )

        assert _sqlite.flush_pre_send_events(tmp_path) == 1
        invalid_files = list((pending_dir / "invalid").glob("*.invalid"))
        assert len(invalid_files) == 5

        conn = sqlite3.connect(str(tmp_path / "budget.db"))
        try:
            rows = conn.execute("SELECT session_id, model, kind FROM companion_costs").fetchall()
        finally:
            conn.close()
        assert rows == [("legacy-v1", "", "estimate")]

    @pytest.mark.parametrize(
        "script_rel",
        [
            "tokenpak/companion/hooks/pre_send.sh",
            "tokenpak/companion/codex/hooks_pre_send.sh",
            "tokenpak/companion/codex/hooks_pre_tool_use.sh",
        ],
    )
    def test_python_and_bash_budget_readers_agree_on_modeled_estimates_and_legacy_dbs(
        self, tmp_path: Path, script_rel: str
    ) -> None:
        script_path = _REPO_ROOT / script_rel
        assert b"\r\n" not in script_path.read_bytes(), f"{script_rel} must use LF line endings"
        primary_sql, fallback_sql = _extract_bash_daily_spend_queries(script_path)
        today = datetime.date.today().isoformat()

        # 1) Migrated DB (has `kind` column):
        #    - sess-both has modeled estimate ($0.50) AND actual ($0.25) -> actual $0.25 wins.
        #    - sess-est has modeled estimate ($0.40) only -> $0.40 counts once.
        #    - sess-legacy-est has kind=NULL, model='' ($0.10) -> $0.10.
        #    Expected total = 0.25 + 0.40 + 0.10 = 0.75.
        migrated_db = tmp_path / "migrated" / "budget.db"
        migrated_db.parent.mkdir(parents=True)
        conn = _sqlite.connect(migrated_db)
        try:
            with _sqlite._write_transaction(conn):
                _sqlite.ensure_costs_schema(conn)
                conn.execute(
                    _sqlite.COSTS_ESTIMATE_UPSERT_SQL,
                    (100.0, today, "sess-both", "gemini-4-neon-xhigh", 400_000, 0.50),
                )
                conn.execute(
                    "INSERT INTO companion_costs "
                    "(timestamp, date, session_id, model, input_tokens, cached_tokens, "
                    "output_tokens, estimated_cost, kind) "
                    "VALUES (?, ?, ?, ?, ?, 0, 0, ?, 'actual')",
                    (110.0, today, "sess-both", "gemini-4-neon-xhigh", 200_000, 0.25),
                )
                conn.execute(
                    _sqlite.COSTS_ESTIMATE_UPSERT_SQL,
                    (120.0, today, "sess-est", "gemini-2.5-pro", 320_000, 0.40),
                )
                conn.execute(
                    "INSERT INTO companion_costs "
                    "(timestamp, date, session_id, model, input_tokens, cached_tokens, "
                    "output_tokens, estimated_cost, kind) "
                    "VALUES (?, ?, ?, '', 1000, 0, 0, ?, NULL)",
                    (130.0, today, "sess-legacy-est", 0.10),
                )
            sql_total = conn.execute(_sqlite.DAILY_SPEND_SQL, (today,)).fetchone()[0]
            bash_total = conn.execute(primary_sql.replace("$TODAY", today)).fetchone()[0]
        finally:
            conn.close()

        py_total = _sqlite.daily_spend_with_pending(migrated_db, migrated_db.parent, today)
        tracker_total = BudgetTracker(db_path=migrated_db)._get_daily_total()
        assert sql_total == pytest.approx(0.75)
        assert py_total == pytest.approx(0.75)
        assert tracker_total == pytest.approx(0.75)
        assert bash_total == pytest.approx(0.75)

        # 2) Legacy DB (no `kind` column): primary SQL fails -> fallback SQL matches Python.
        legacy_db = tmp_path / "legacy" / "budget.db"
        legacy_db.parent.mkdir(parents=True)
        lconn = sqlite3.connect(str(legacy_db))
        try:
            lconn.execute(
                "CREATE TABLE companion_costs ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp REAL NOT NULL, "
                "date TEXT NOT NULL, session_id TEXT NOT NULL DEFAULT '', "
                "model TEXT NOT NULL DEFAULT '', input_tokens INTEGER NOT NULL DEFAULT 0, "
                "cached_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, "
                "estimated_cost REAL NOT NULL DEFAULT 0.0)"
            )
            lconn.execute(
                "INSERT INTO companion_costs (timestamp, date, session_id, model, estimated_cost) "
                "VALUES (100.0, ?, 'leg-1', '', 0.30)",
                (today,),
            )
            lconn.execute(
                "INSERT INTO companion_costs (timestamp, date, session_id, model, estimated_cost) "
                "VALUES (110.0, ?, 'leg-1', 'sonnet', 0.20)",
                (today,),
            )
            lconn.commit()
            with pytest.raises(sqlite3.OperationalError, match="no such column: kind"):
                lconn.execute(primary_sql.replace("$TODAY", today)).fetchone()
            legacy_bash = lconn.execute(fallback_sql.replace("$TODAY", today)).fetchone()[0]
        finally:
            lconn.close()
        legacy_py = _sqlite.daily_spend_with_pending(legacy_db, legacy_db.parent, today)
        assert legacy_bash == pytest.approx(0.20)
        assert legacy_py == pytest.approx(0.20)


# ---------------------------------------------------------------------------
# 3. MCP cache_audit timeout & proxy_timeout vs proxy_unreachable distinction
# ---------------------------------------------------------------------------


class TestMcpProxyTimeoutHandling:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, 20.0),
            ("", 20.0),
            ("  ", 20.0),
            ("15", 15.0),
            ("30.5", 30.5),
            ("0.25", 0.25),
            ("999", 300.0),
            ("0", 20.0),
            ("-5", 20.0),
            ("nan", 20.0),
            ("inf", 20.0),
            ("-inf", 20.0),
            ("1e400", 20.0),
            ("abc", 20.0),
            ("true", 20.0),
        ],
    )
    def test_cache_audit_timeout_env_parsing(
        self, monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float
    ) -> None:
        if raw is None:
            monkeypatch.delenv(mcp_tools._CACHE_AUDIT_TIMEOUT_ENV, raising=False)
        else:
            monkeypatch.setenv(mcp_tools._CACHE_AUDIT_TIMEOUT_ENV, raw)
        assert mcp_tools._cache_audit_timeout() == pytest.approx(expected)

    def test_cache_audit_passes_configured_timeout_to_proxy_get(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(mcp_tools._CACHE_AUDIT_TIMEOUT_ENV, "42.5")
        seen: dict[str, object] = {}

        def fake_get(path: str, params=None, *, timeout: float = 5.0):
            seen["path"] = path
            seen["params"] = params
            seen["timeout"] = timeout
            return 200, {"window_hours": 24, "summary": {"requests": 0}}

        monkeypatch.setattr(mcp_tools, "_proxy_get", fake_get)
        state = mcp_tools.CompanionState()
        result = json.loads(mcp_tools._handle_cache_audit(state, {"hours": 24}))
        assert result["window_hours"] == 24
        assert seen["path"] == "/v1/cache-audit"
        assert seen["timeout"] == pytest.approx(42.5)

    @pytest.mark.parametrize(
        "exc",
        [
            TimeoutError("timed out"),
            socket.timeout("timed out"),
            urllib.error.URLError(TimeoutError("read timed out")),
        ],
        ids=["TimeoutError", "socket.timeout", "URLError(TimeoutError)"],
    )
    def test_timeout_surfaces_as_proxy_timeout_across_mcp_tools(
        self, monkeypatch: pytest.MonkeyPatch, exc: Exception
    ) -> None:
        def raise_timeout(_req, timeout=5.0):
            raise exc

        monkeypatch.setattr(mcp_tools._url_req, "urlopen", raise_timeout)
        state = mcp_tools.CompanionState(session_id="sess-timeout")

        for raw in (
            mcp_tools._handle_cache_audit(state, {"hours": 24}),
            mcp_tools._handle_check_budget(state, {}),
            mcp_tools._handle_estimate_tokens(state, {"text": "hello"}),
            mcp_tools._handle_session_economics(state, {"session_id": "sess-timeout"}),
            mcp_tools._handle_vault_search(state, {"query": "test"}),
            mcp_tools._handle_journal_read(state, {"session_id": "sess-timeout"}),
        ):
            parsed = json.loads(raw)
            assert parsed["error"] == "proxy_timeout"
            assert "timed out" in parsed["detail"]

        info = json.loads(mcp_tools._handle_session_info(state, {}))
        assert info["proxy"]["error"] == "proxy_timeout"

    def test_connection_refused_remains_proxy_unreachable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def raise_refused(_req, timeout=5.0):
            raise urllib.error.URLError(ConnectionRefusedError("connection refused"))

        monkeypatch.setattr(mcp_tools._url_req, "urlopen", raise_refused)
        state = mcp_tools.CompanionState()
        parsed = json.loads(mcp_tools._handle_cache_audit(state, {"hours": 24}))
        assert parsed["error"] == "proxy_unreachable"

    def test_live_slow_loopback_cache_audit_returns_proxy_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release = threading.Event()

        class _SlowHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                release.wait(timeout=2.0)
                try:
                    body = b'{"summary":{"requests":0}}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, _fmt: str, *_args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            monkeypatch.setenv("TOKENPAK_PROXY_URL", f"http://127.0.0.1:{port}")
            monkeypatch.setenv(mcp_tools._CACHE_AUDIT_TIMEOUT_ENV, "0.15")
            state = mcp_tools.CompanionState()
            t0 = time.monotonic()
            parsed = json.loads(mcp_tools._handle_cache_audit(state, {"hours": 24}))
            elapsed = time.monotonic() - t0
            assert parsed["error"] == "proxy_timeout"
            assert "0.15s" in parsed["detail"]
            assert elapsed < 2.0
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

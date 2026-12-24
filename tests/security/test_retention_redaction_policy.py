# SPDX-License-Identifier: Apache-2.0
"""Unified retention and redaction policy, fail-closed DLP mode rejection, and transfer gates."""

from __future__ import annotations

import asyncio
import http.client
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tokenpak.cli.commands import cleanup
from tokenpak.config import check as config_check
from tokenpak.core import config_loader, config_schema_validator
from tokenpak.debug._diagnostic_report import sanitize_diagnostic_report
from tokenpak.proxy import config as proxy_config
from tokenpak.proxy.tokenpak_guard import _historical, reservation
from tokenpak.proxy.tokenpak_guard.pending import PendingStore, reset_schema_cache_for_testing
from tokenpak.security.dlp import (
    DEFAULT_DLP_MODE,
    DLPScanner,
    InvalidDLPModeError,
    normalize_dlp_mode,
    resolve_dlp_mode,
)
from tokenpak.security.retention_policy import (
    OUTSIDE_MANAGED_STORAGE_DISCLOSURES,
    POLICY_SCHEMA_VERSION,
    build_retention_redaction_policy,
    check_transfer_allowed,
    format_retention_redaction_policy,
)

# Synthetic high-confidence secrets assembled at runtime to avoid literal token shapes.
SYNTH_AWS_KEY = "AKIA" + "Q3EXAMPLE7KEYZ2W"
SYNTH_GH_TOKEN = "ghp_" + "a8Kd93LmQpR7sTuVwX2yZbC4eFgH5jN6kP1q"
SYNTH_ANTHROPIC = "sk-ant-" + "api03-exampleNotRealValue0000000000000000"
SYNTH_PEM = (
    "-----BEGIN "
    + "RSA PRIVATE KEY-----\n"
    + ("MIIE" + "abCD12" * 10 + "\n") * 4
    + "-----END "
    + "RSA PRIVATE KEY-----"
)
ANTHROPIC_HEADERS = {"x-api-key": "synthetic-api-cred", "anthropic-version": "2023-06-01"}
OPENAI_HEADERS = {"Authorization": "Bearer " + "sk-" + "synthetic-not-a-key"}


@pytest.fixture
def recording_proxy(tmp_path, monkeypatch):
    """Self-contained loopback proxy with in-memory upstream transport."""
    from tokenpak.core import config as core_config
    from tokenpak.proxy import circuit_breaker, monitor, server

    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"spend_guard": {"enabled": False}}), encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    assert monitor._stop_db_write_queue(timeout=3)

    settings = core_config.get_config()
    auth = dict(settings.get("auth") or {})
    auth.update(oauth_auto_refresh=False, auto_clear_cooldowns=False)
    with monkeypatch.context() as local:
        local.setattr(core_config, "get_config", lambda: {**settings, "auth": auth})
        proxy = server.ProxyServer(host="127.0.0.1", port=0)

    proxy.received = []
    proxy.answer = lambda request: httpx.Response(200, json={})

    def upstream(request):
        request.read()
        proxy.received.append(request)
        return proxy.answer(request)

    monkeypatch.setattr(
        proxy._connection_pool,
        "_make_client",
        lambda: httpx.Client(transport=httpx.MockTransport(upstream), trust_env=False),
    )
    proxy.start(blocking=False)

    def send(method, url, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=20)
        data = body if body is None or isinstance(body, bytes) else json.dumps(body).encode()
        req_headers = {"Content-Type": "application/json", **(headers or {})}
        connection.request(method, url, data, req_headers)
        response = connection.getresponse()
        response.body = response.read()
        connection.close()
        return response

    proxy.send = send
    yield proxy
    proxy.stop()
    monitor._stop_db_write_queue(timeout=3)
    with monitor._DB_LOCK:
        if monitor._DB_CONNECTION is not None:
            monitor._DB_CONNECTION.close()
        monitor._DB_CONNECTION = None
        monitor._DB_CONNECTION_PATH = None


UNKNOWN_MODES = (
    "bogus",
    "off",
    "disabled",
    "none",
    "allow",
    "silent",
    "log",
    "true",
    "1",
    "",
    "   ",
)


# ---------------------------------------------------------------------------
# 1. Fail-closed rejection of unknown scanner modes across every entry point
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_mode", UNKNOWN_MODES)
def test_normalize_and_resolve_dlp_mode_reject_unknown_values(bad_mode: str) -> None:
    with pytest.raises(InvalidDLPModeError):
        normalize_dlp_mode(bad_mode)
    with pytest.raises(InvalidDLPModeError):
        resolve_dlp_mode(bad_mode)
    with pytest.raises(InvalidDLPModeError):
        resolve_dlp_mode(env={"TOKENPAK_DLP_MODE": bad_mode})
    with pytest.raises(InvalidDLPModeError):
        resolve_dlp_mode(env={}, config={"security": {"dlp_mode": bad_mode}})
    with pytest.raises(InvalidDLPModeError):
        DLPScanner(mode=bad_mode)


@pytest.mark.parametrize("bad_non_str", [123, True, False, [], {}])
def test_normalize_dlp_mode_rejects_non_string_values(bad_non_str: object) -> None:
    with pytest.raises(InvalidDLPModeError):
        normalize_dlp_mode(bad_non_str)
    with pytest.raises(InvalidDLPModeError):
        resolve_dlp_mode(env={}, config={"security": {"dlp_mode": bad_non_str}})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("block", "block"),
        (" BLOCK ", "block"),
        ("\tRedact\n", "redact"),
        ("  WaRn", "warn"),
    ],
)
def test_valid_dlp_modes_normalize_case_and_whitespace(raw: str, expected: str) -> None:
    assert normalize_dlp_mode(raw) == expected
    assert resolve_dlp_mode(env={"TOKENPAK_DLP_MODE": raw}) == expected
    assert DLPScanner(mode=raw).mode == expected


@pytest.mark.parametrize("bad_mode", ["unknown", "off", "disabled", "", "   "])
@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        (
            "POST",
            "/v1/messages",
            {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hello"}]},
        ),
        ("POST", "/v1/embeddings", {"input": "hello"}),
        ("GET", "/v1/models", None),
    ],
)
def test_http_proxy_rejects_unknown_dlp_mode_fail_closed_before_transfer(
    recording_proxy, monkeypatch, bad_mode: str, method: str, path: str, payload: object
) -> None:
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", bad_mode)
    response = recording_proxy.send(method, path, payload, ANTHROPIC_HEADERS)
    assert response.status == 403
    assert recording_proxy.received == []
    err = json.loads(response.body)["error"]
    assert err["type"] == "dlp_invalid_mode"


def test_http_proxy_rejects_unknown_config_file_dlp_mode_fail_closed(
    recording_proxy, tmp_path, monkeypatch
) -> None:
    cfg_path = tmp_path / "bad_dlp_config.yaml"
    cfg_path.write_text("security:\n  dlp_mode: silent\n", encoding="utf-8")
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg_path))
    response = recording_proxy.send(
        "POST",
        "/v1/messages",
        {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hello"}]},
        ANTHROPIC_HEADERS,
    )
    assert response.status == 403
    assert recording_proxy.received == []
    assert json.loads(response.body)["error"]["type"] == "dlp_invalid_mode"


@pytest.mark.parametrize("bad_mode", ["unknown", "off", "   "])
def test_websocket_proxy_rejects_unknown_dlp_mode_fail_closed(monkeypatch, bad_mode: str) -> None:
    from tokenpak.proxy import websocket

    sent: list[bytes] = []
    closed: list[tuple[int, str]] = []

    class _FailConn:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("upstream connection must never open on invalid DLP mode")

    class _Socket:
        request = SimpleNamespace(path="/ws", headers=dict(ANTHROPIC_HEADERS))

        async def recv(self) -> str:
            return json.dumps({"model": "claude-sonnet-4-6", "messages": [{"content": "clean"}]})

        async def send(self, _data: object) -> None:
            raise AssertionError("nothing should be sent")

        async def close(self, code: int = 1000, reason: str = "") -> None:
            closed.append((code, reason))

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", bad_mode)
    monkeypatch.setattr(websocket.http.client, "HTTPSConnection", _FailConn)
    asyncio.run(websocket._ws_handler(_Socket(), lambda body: (body, 0, 0, 0)))
    assert sent == []
    assert closed == [(1008, "Invalid DLP mode (fail-closed)")]


def test_async_proxy_rejects_unknown_dlp_mode_fail_closed(monkeypatch) -> None:
    from tokenpak.proxy import server_async

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "not-a-mode")

    async def _empty_receive() -> dict[str, object]:
        return {
            "type": "http.request",
            "body": b'{"messages":[{"role":"user","content":"hi"}]}',
            "more_body": False,
        }

    req = server_async.Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/messages",
            "headers": [(b"content-type", b"application/json")],
            "query_string": b"",
        },
        _empty_receive,
    )
    response = asyncio.run(
        server_async._forward_request(req, "https://api.anthropic.com/v1/messages")
    )
    assert response.status_code == 403
    assert json.loads(response.body)["error"]["type"] == "dlp_invalid_mode"


def test_config_loader_validators_proxy_config_and_cli_reject_unknown_dlp_mode(
    tmp_path, monkeypatch, capsys
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cfg_file = home / "config.yaml"
    cfg_file.write_text("security:\n  dlp_mode: bogus\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg_file))
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)

    # 1. config_loader.get / get_all fail closed
    with pytest.raises(InvalidDLPModeError):
        config_loader.get("security.dlp_mode", "block", "TOKENPAK_DLP_MODE", str)
    with pytest.raises(InvalidDLPModeError):
        config_loader.get_all()

    # 2. proxy.config.get_dlp_mode fails closed
    with pytest.raises(InvalidDLPModeError):
        proxy_config.get_dlp_mode()

    # 3. config.check.check_settings & check_variables report error
    settings_problems = config_check.check_settings({"security": {"dlp_mode": "bogus"}})
    assert any(p.error and p.name == "security.dlp_mode" for p in settings_problems)
    var_problems = config_check.check_variables({"TOKENPAK_DLP_MODE": "bogus"}, names=False)
    assert any(p.error and p.name == "TOKENPAK_DLP_MODE" for p in var_problems)

    # 4. config_schema_validator rejects unknown security.dlp_mode
    valid, errors = config_schema_validator.validate_config_dict(
        {"security": {"dlp_mode": "bogus"}}
    )
    assert valid is False
    assert any(e["path"] == "security.dlp_mode" for e in errors)

    # 5. CLI `tokenpak cleanup --policy` fails closed (exit code 2)
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "bogus")
    rc = cleanup.run_cleanup(
        apply=False, yes=False, older_than=None, output_json=True, show_policy=True
    )
    assert rc == 2
    assert "Unknown DLP mode" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 2. High-confidence secrets blocked by default; explicit warn/off preserved
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "secret"),
    [
        ("aws-access-key", SYNTH_AWS_KEY),
        ("github-token", SYNTH_GH_TOKEN),
        ("anthropic-api-key", SYNTH_ANTHROPIC),
        ("private-key-block", SYNTH_PEM),
        ("password", "DB_PASSWORD=SuperSecretPass99!"),
    ],
)
def test_default_policy_blocks_high_confidence_secrets_over_http(
    recording_proxy, monkeypatch, label: str, secret: str
) -> None:
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)
    assert DEFAULT_DLP_MODE == "block"
    assert DLPScanner().mode == "block"

    payload = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": f"Use {secret}"}],
    }
    response = recording_proxy.send("POST", "/v1/messages", payload, ANTHROPIC_HEADERS)
    assert response.status == 403, f"expected default block for {label}"
    assert recording_proxy.received == []
    body = json.loads(response.body)["error"]
    assert body["type"] == "dlp_block"
    assert secret not in json.dumps(body)


def test_default_policy_allows_clean_request_and_honors_explicit_warn_and_off(
    recording_proxy, monkeypatch
) -> None:
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)

    clean_payload = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "Explain how WAL checkpoints work."}],
    }
    assert (
        recording_proxy.send("POST", "/v1/messages", clean_payload, ANTHROPIC_HEADERS).status == 200
    )
    assert len(recording_proxy.received) == 1

    secret_payload = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": f"Key={SYNTH_AWS_KEY}"}],
    }
    # Explicit warn mode permits transfer.
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    assert (
        recording_proxy.send("POST", "/v1/messages", secret_payload, ANTHROPIC_HEADERS).status
        == 200
    )
    # Explicit disabled permits transfer.
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    assert (
        recording_proxy.send("POST", "/v1/messages", secret_payload, ANTHROPIC_HEADERS).status
        == 200
    )


def test_default_policy_blocks_high_confidence_secret_over_websocket(monkeypatch) -> None:
    from tokenpak.proxy import websocket

    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)
    closed: list[tuple[int, str]] = []

    class _FailConn:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("upstream must not be called when blocked by default")

    class _Socket:
        request = SimpleNamespace(path="/ws", headers=dict(ANTHROPIC_HEADERS))

        async def recv(self) -> str:
            return json.dumps(
                {"model": "claude-sonnet-4-6", "messages": [{"content": SYNTH_AWS_KEY}]}
            )

        async def send(self, _data: object) -> None:
            raise AssertionError("nothing should be sent")

        async def close(self, code: int = 1000, reason: str = "") -> None:
            closed.append((code, reason))

    monkeypatch.setattr(websocket.http.client, "HTTPSConnection", _FailConn)
    asyncio.run(websocket._ws_handler(_Socket(), lambda body: (body, 0, 0, 0)))
    assert closed == [(1008, "Blocked by DLP policy")]


# ---------------------------------------------------------------------------
# 3. Unified retention & redaction policy module and CLI surface
# ---------------------------------------------------------------------------


def test_policy_module_and_cli_cover_legacy_homes_retention_removal_and_disclosures(
    tmp_path, monkeypatch, capsys
) -> None:
    fake_home = tmp_path / "userhome"
    canonical = fake_home / ".tpk"
    legacy = fake_home / ".tokenpak"
    canonical.mkdir(parents=True)
    legacy.mkdir(parents=True)
    (canonical / "config.yaml").write_text("port: 8766\n", encoding="utf-8")
    sentinel_legacy = "LEGACY-PROMPT-NEVER-PRINTED"
    (legacy / "spend_guard.db").write_bytes(sentinel_legacy.encode())

    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    policy = build_retention_redaction_policy()
    assert policy["schema_version"] == POLICY_SCHEMA_VERSION
    assert policy["redaction"]["mode"] == "block"
    assert policy["redaction"]["default_mode"] == "block"
    assert policy["redaction"]["unknown_mode_behavior"] == "fail_closed_reject_before_transfer"
    assert "aws-access-key" in policy["redaction"]["high_confidence_rules"]

    # Legacy home metadata inventoried without printing stored content.
    assert policy["homes"]["legacy_exists"] is True
    assert "spend_guard.db" in policy["homes"]["legacy_entries"]
    assert sentinel_legacy not in json.dumps(policy)

    # Every store documents purpose, location, retention, redaction, and removal.
    store_ids = {s["store_id"] for s in policy["stores"]}
    assert {
        "tokenpak_guard_db",
        "upstream_recovery",
        "monitor_ledger",
        "handoffs",
        "paks",
    } <= store_ids
    for store in policy["stores"]:
        for field in ("purpose", "location", "retention", "redaction", "removal"):
            assert store[field], f"missing {field} on {store['store_id']}"
    guard_store = next(s for s in policy["stores"] if s["store_id"] == "tokenpak_guard_db")
    assert guard_store["legacy_exists"] is True

    # Explicit outside-managed-storage disclosures cover backups, exports, external copies.
    outside_cats = {item["category"] for item in policy["outside_managed_storage"]}
    assert {
        "backups",
        "exports",
        "external_copies",
        "storage_and_snapshot_remnants",
    } <= outside_cats
    assert all(item["managed_by_cleanup"] is False for item in policy["outside_managed_storage"])
    assert len(OUTSIDE_MANAGED_STORAGE_DISCLOSURES) >= 4

    # Human text and JSON CLI views both succeed and never leak stored content.
    rc = cleanup.run_cleanup(
        apply=False, yes=False, older_than=None, output_json=True, show_policy=True
    )
    assert rc == 0
    json_out = capsys.readouterr().out
    assert sentinel_legacy not in json_out
    assert json.loads(json_out)["schema_version"] == POLICY_SCHEMA_VERSION

    rc = cleanup.run_cleanup(
        apply=False, yes=False, older_than=None, output_json=False, show_policy=True
    )
    assert rc == 0
    text_out = capsys.readouterr().out
    assert sentinel_legacy not in text_out
    assert "Outside managed storage" in text_out
    assert "Legacy home" in text_out
    assert format_retention_redaction_policy(policy) in text_out


# ---------------------------------------------------------------------------
# 4. Sentinel markers after cleanup & across unauthorized destinations/exports
# ---------------------------------------------------------------------------


def test_transfer_and_export_controls_block_unauthorized_destinations_and_secrets() -> None:
    sentinel_secret = f"Deploy credentials: {SYNTH_AWS_KEY} and {SYNTH_GH_TOKEN}"

    # 1. Unknown mode raises fail-closed before any destination or scan check.
    with pytest.raises(InvalidDLPModeError):
        check_transfer_allowed("clean", destination="https://api.openai.com", mode="bogus")

    # 2. Unauthorized destination is denied even for clean content.
    denied_dest = check_transfer_allowed(
        "clean text",
        destination="https://rogue.example.invalid/v1/messages",
        allowed_destinations={"https://api.anthropic.com/v1/messages"},
    )
    assert denied_dest.allowed is False
    assert denied_dest.action == "deny_destination"

    # 3. local_only records cannot leave to external exports / recipients / workspaces.
    for scope in (
        "external_export",
        "external_recipient",
        "unauthorized_workspace",
        "backup_export",
    ):
        denied_priv = check_transfer_allowed(
            "internal note",
            destination="external-share",
            recipient_scope=scope,
            privacy_class="local_only",
        )
        assert denied_priv.allowed is False
        assert denied_priv.action == "deny_privacy_class"

    # 4. High-confidence sentinel secret is blocked in exports/backups/handoffs even under warn/off.
    for scope in ("export", "backup", "handoff"):
        blocked = check_transfer_allowed(
            sentinel_secret,
            destination="local-bundle.json",
            recipient_scope=scope,
            privacy_class="team_shared",
            env={"TOKENPAK_DLP_ENABLED": "0", "TOKENPAK_DLP_MODE": "warn"},
        )
        assert blocked.allowed is False
        assert blocked.action == "block"
        assert "aws-access-key" in blocked.rule_ids

        # When redaction is explicitly permitted on export, sentinel markers are scrubbed.
        scrubbed = check_transfer_allowed(
            sentinel_secret,
            destination="local-bundle.json",
            recipient_scope=scope,
            privacy_class="team_shared",
            may_redact=True,
            env={"TOKENPAK_DLP_MODE": "warn"},
        )
        assert scrubbed.allowed is True
        assert scrubbed.action == "redact"
        assert scrubbed.redacted_text is not None
        assert SYNTH_AWS_KEY not in scrubbed.redacted_text
        assert SYNTH_GH_TOKEN not in scrubbed.redacted_text

    # 5. Sanitized diagnostic report export strips sentinel secrets and raw prompt fields.
    report = sanitize_diagnostic_report(
        {
            "runtime": {"tokenpak_version": "1.37.1"},
            "logs": [f"failed with {SYNTH_AWS_KEY} and {SYNTH_GH_TOKEN}"],
            "prompt": f"raw prompt {SYNTH_AWS_KEY}",
        }
    )
    rendered = json.dumps(report)
    assert SYNTH_AWS_KEY not in rendered
    assert SYNTH_GH_TOKEN not in rendered
    assert "raw prompt" not in rendered


def test_end_to_end_sentinel_markers_removed_from_managed_stores_and_external_backup_disclosed(
    tmp_path, monkeypatch, capsys
) -> None:
    home = tmp_path / "home"
    recovery_dir = home / "recovery" / "upstream"
    recovery_dir.mkdir(parents=True)
    external_backup = tmp_path / "outside_backup.txt"

    sentinel_guard = "SENTINEL-MANAGED-GUARD-991"
    sentinel_recovery = "SENTINEL-MANAGED-RECOVERY-992"
    sentinel_live = "SENTINEL-LIVE-HOLD-993"
    sentinel_external = "SENTINEL-EXTERNAL-BACKUP-994"
    external_backup.write_text(sentinel_external, encoding="utf-8")

    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)

    # Seed legacy terminal Guard hold + live hold + unsettled reservation.
    db_path = home / "spend_guard.db"
    store = PendingStore(str(db_path))
    try:
        legacy_body = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "messages": [{"role": "user", "content": f"secret {sentinel_guard} " * 40}],
            }
        ).encode()
        old_hold = store.store(
            session_id="legacy-sess",
            body=legacy_body,
            headers={"X-TokenPak-Agent": "a", "x-note": sentinel_guard},
            target_url=f"https://example.test/{sentinel_guard}",
            provider="anthropic",
            model="claude-sonnet-4-6",
            projected_tokens=100,
            projected_cost_usd=0.1,
            block_response_builder=lambda _: sentinel_guard.encode(),
        )
        live_hold = store.store(
            session_id="live-sess",
            body=json.dumps(
                {
                    "model": "claude-sonnet-4-6",
                    "messages": [{"role": "user", "content": sentinel_live}],
                }
            ).encode(),
            headers={"X-TokenPak-Agent": "a"},
            target_url="https://example.test/live",
            provider="anthropic",
            model="claude-sonnet-4-6",
            projected_tokens=100,
            projected_cost_usd=0.1,
        )
        with closing(sqlite3.connect(db_path)) as db, db:
            reservation._schema(db)
            db.execute(
                "UPDATE pending_requests SET status='consumed' WHERE pending_id=?",
                (old_hold.pending_id,),
            )
            db.execute(
                "INSERT INTO budget_reservations(reservation_id,session_id,created_at,expires_at,status)"
                " VALUES ('tpr_keep_e2e','other-sess',1,9999999999,'active')"
            )
    finally:
        reset_schema_cache_for_testing()

    # Seed legacy failed recovery preview.
    import hashlib
    import time

    rec_path = recovery_dir / "req-legacy.json"
    rec_path.write_text(
        json.dumps(
            {
                "request_id": "req-legacy",
                "tip_plan_id": sentinel_recovery,
                "target_url": f"https://example.test/{sentinel_recovery}",
                "method": "POST",
                "headers": {"Content-Type": "application/json", "x-bad": sentinel_recovery},
                "body_bytes": len(sentinel_recovery),
                "body_sha256": hashlib.sha256(sentinel_recovery.encode()).hexdigest(),
                "body_preview_utf8": sentinel_recovery,
                "stream_started": True,
                "recovery_status": "terminally_failed",
                "error_type": "ReadError",
                "error_message": sentinel_recovery,
                "created_at": time.time(),
                "supports_hidden_replay": False,
                "continue_requires_visible_turn": True,
            }
        ),
        encoding="utf-8",
    )

    # Confirm disposal of both selected legacy records.
    assert (
        cleanup.run_cleanup(
            apply=True,
            yes=True,
            older_than=None,
            output_json=True,
            guard_records=[old_hold.pending_id],
        )
        == 0
    )
    capsys.readouterr()
    assert (
        cleanup.run_cleanup(
            apply=True,
            yes=True,
            older_than=None,
            output_json=True,
            recovery_records=["req-legacy.json"],
        )
        == 0
    )
    capsys.readouterr()

    # Managed stores have ZERO residual sentinel_guard or sentinel_recovery bytes (including WAL/SHM).
    for path in home.rglob("*"):
        if path.is_file():
            raw = path.read_bytes()
            assert sentinel_guard.encode() not in raw, f"guard sentinel leaked in {path}"
            assert sentinel_recovery.encode() not in raw, f"recovery sentinel leaked in {path}"

    # Live hold and unsettled reservation remain intact.
    reopened = PendingStore(str(db_path))
    try:
        assert sentinel_live.encode() in reopened.get_by_id(live_hold.pending_id).raw_request_blob
    finally:
        reset_schema_cache_for_testing()
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT reservation_id, status FROM budget_reservations").fetchall() == [
            ("tpr_keep_e2e", "active")
        ]

    # External backup is untouched and explicitly disclosed by policy.
    assert external_backup.read_text(encoding="utf-8") == sentinel_external
    policy = build_retention_redaction_policy()
    assert any(
        d["category"] == "backups" and d["managed_by_cleanup"] is False
        for d in policy["outside_managed_storage"]
    )

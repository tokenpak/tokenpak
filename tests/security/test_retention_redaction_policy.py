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
        (" Block-Keys ", "block-keys"),
        ("\tRedact\n", "redact"),
        ("  WaRn", "warn"),
    ],
)
def test_valid_dlp_modes_normalize_case_and_whitespace(raw: str, expected: str) -> None:
    assert normalize_dlp_mode(raw) == expected
    assert resolve_dlp_mode(env={"TOKENPAK_DLP_MODE": raw}) == expected
    assert DLPScanner(mode=raw).mode == expected


def test_the_mode_has_one_place_in_the_settings():
    """`config check` says that a flat name has no effect, and `config show` ignores it."""
    flat = {"security.dlp_mode": "warn"}
    assert resolve_dlp_mode(env={}, config=flat) == "block-keys"
    assert resolve_dlp_mode(env={}, config={"security": {"dlp_mode": "warn"}, **flat}) == "warn"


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
    assert closed == [(1008, "Invalid or empty DLP mode (fail-closed)")]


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
# 2. Complete keys blocked by default; explicit block/warn/off preserved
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
@pytest.mark.parametrize("mode", [None, "block"])
def test_default_policy_blocks_keys_and_block_every_secret_over_http(
    recording_proxy, monkeypatch, label: str, secret: str, mode: str | None
) -> None:
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)
    assert DEFAULT_DLP_MODE == "block-keys"
    assert DLPScanner().mode == "block-keys"
    if mode:
        monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)

    payload = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": f"Use {secret}"}],
    }
    response = recording_proxy.send("POST", "/v1/messages", payload, ANTHROPIC_HEADERS)
    if mode is None and label == "password":
        assert (response.status, len(recording_proxy.received)) == (200, 1)
        return
    assert response.status == 403, f"expected a refusal for {label}"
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
    [(code, reason)] = closed
    assert code == 1008 and "aws-access-key" in reason and "nothing sent" in reason
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    asyncio.run(websocket._ws_handler(_Socket(), lambda body: (body, 0, 0, 0)))
    assert closed[1:] == [(1008, "Blocked by DLP policy")]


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
    assert policy["redaction"]["mode"] == "block-keys"
    assert policy["redaction"]["default_mode"] == "block-keys"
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


# ---------------------------------------------------------------------------
# 5. DR-2 Regression Tests: B4/B5, V1, V4, V5, V6, and check_transfer_allowed
# ---------------------------------------------------------------------------


def test_policy_legacy_inventory_is_bounded_and_honest(tmp_path, monkeypatch) -> None:
    """B4/B5: legacy inspection never calls iterdir(), reports errors, and covers capsules/telemetry."""
    from tokenpak.security.retention_policy import managed_stores

    fake_home = tmp_path / "userhome"
    canonical = fake_home / ".tpk"
    legacy = fake_home / ".tokenpak"
    canonical.mkdir(parents=True)
    legacy.mkdir(parents=True)
    (legacy / "spend_guard.db").write_bytes(b"")
    (legacy / "unrelated_giant_file.bin").write_bytes(b"x")

    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    real_iterdir = Path.iterdir

    def forbid_legacy_iterdir(self: Path):
        if self == legacy:
            raise AssertionError("legacy home inspection must not call iterdir()")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", forbid_legacy_iterdir)

    policy = build_retention_redaction_policy()
    assert policy["inventory_scope"] == "primary_managed_stores"
    assert policy["homes"]["legacy_entries"] == ["spend_guard.db"]
    assert policy["homes"]["legacy_inspection_errors"] == []

    # Reconciled stores include capsules/ and telemetry.db.
    store_ids = {s.store_id for s in managed_stores()}
    assert {"session_capsules", "telemetry_db"} <= store_ids

    # Honest policy descriptions match runtime behavior.
    assert (
        policy["redaction"]["default_block_scope"]
        == "complete_provider_keys_and_private_key_blocks"
    )
    shown = format_retention_redaction_policy(policy)
    assert "personal data only give a warning (TOKENPAK_DLP_MODE=block refuses them)" in shown
    assert "runtime_enforcement" in policy["transfer_and_export_controls"]
    assert "programmatic_policy_helper" in policy["transfer_and_export_controls"]

    # Distinguishes stat permission errors from absent entries.
    real_lstat = Path.lstat

    def fail_one_stat(self: Path):
        if self == legacy / "monitor.db":
            raise PermissionError("access denied")
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", fail_one_stat)
    policy_err = build_retention_redaction_policy()
    assert policy_err["homes"]["legacy_inspection_errors"] == [
        {"name": "monitor.db", "error": "PermissionError"}
    ]


def test_check_transfer_allowed_fails_closed_on_unknown_class_scope_and_unredacted_secret(
    monkeypatch,
) -> None:
    """Unknown privacy_class/recipient_scope fail closed; unredacted secrets never pass as Clean."""
    # Unknown privacy_class fails closed.
    bad_class = check_transfer_allowed(
        "clean text",
        destination="https://api.anthropic.com/v1/messages",
        privacy_class="confidential_unknown",
    )
    assert bad_class.allowed is False
    assert bad_class.action == "deny_privacy_class"

    # Unknown recipient_scope fails closed.
    bad_scope = check_transfer_allowed(
        "clean text",
        destination="https://api.anthropic.com/v1/messages",
        recipient_scope="mystery_sink",
        privacy_class="public",
    )
    assert bad_scope.allowed is False
    assert bad_scope.action == "deny_destination"

    # Provider redact mode when _redact_request_text returns unchanged text still scans & blocks.
    monkeypatch.setattr(DLPScanner, "_redact_request_text", lambda self, text: text)
    blocked_provider = check_transfer_allowed(
        f"secret={SYNTH_AWS_KEY}",
        destination="https://api.anthropic.com/v1/messages",
        recipient_scope="external_provider",
        mode="redact",
        may_redact=True,
    )
    assert blocked_provider.allowed is False
    assert blocked_provider.action == "block"
    assert "aws-access-key" in blocked_provider.rule_ids

    # Artifact export may_redact=True blocks when active findings remain after redaction.
    blocked_artifact = check_transfer_allowed(
        "SSN: 123-45-6789",
        destination="bundle.json",
        recipient_scope="export",
        privacy_class="team_shared",
        may_redact=True,
    )
    assert blocked_artifact.allowed is False
    assert blocked_artifact.action == "block"


def test_check_transfer_allowed_in_the_default_mode() -> None:
    """A provider gets what is no complete key. A file never gets a secret."""

    def check(text: str, scope: str = "external_provider"):
        return check_transfer_allowed(
            text,
            destination="https://api.anthropic.com/v1/messages",
            recipient_scope=scope,
            privacy_class="public",
            env={},
        )

    mixed = check(f"password=SuperSecretPass99! {SYNTH_AWS_KEY}")
    assert (mixed.allowed, mixed.mode, mixed.rule_ids) == (
        False,
        "block-keys",
        ("aws-access-key",),
    )
    password = check("password=SuperSecretPass99!")
    assert (password.allowed, password.rule_ids) == (True, ("password",))
    assert "block-keys" in password.reason
    assert check("password=SuperSecretPass99!", "export").allowed is False


def test_async_proxy_scans_body_and_honors_config_dlp_mode(tmp_path, monkeypatch) -> None:
    """V1: server_async scans outbound bodies and honors security.dlp_mode from config file."""
    from tokenpak.proxy import server_async

    forwarded: list[bytes] = []

    class _FakeResp:
        status_code = 200
        headers = httpx.Headers({"content-type": "application/json"})
        content = b'{"ok":true}'

        async def aread(self) -> bytes:
            return self.content

        async def aclose(self) -> None:
            return None

    class _FakeStreamCM:
        def __init__(self, body: bytes) -> None:
            self._body = body

        async def __aenter__(self) -> _FakeResp:
            forwarded.append(self._body)
            return _FakeResp()

        async def __aexit__(self, *_args: object) -> None:
            return None

    class _FakeClient:
        def stream(self, method: str, url: str, content: bytes = b"", **_kwargs: object):
            return _FakeStreamCM(content)

    fake_ps = SimpleNamespace(
        request_hook=None,
        telemetry_events=[],
        _session_lock=SimpleNamespace(__enter__=lambda s: None, __exit__=lambda s, *a: None),
        session={
            "requests": 0,
            "errors": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "saved_tokens": 0,
        },
        traces=[],
        _traces_lock=SimpleNamespace(__enter__=lambda s: None, __exit__=lambda s, *a: None),
        monitor=None,
    )
    monkeypatch.setattr(server_async, "_ps", lambda: fake_ps)
    monkeypatch.setattr(server_async, "_client", lambda: _FakeClient())
    monkeypatch.setattr(server_async, "_record_telemetry", lambda *a, **k: None)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)

    def make_req(payload: dict[str, object]) -> server_async.Request:
        raw = json.dumps(payload).encode()

        async def _recv() -> dict[str, object]:
            return {"type": "http.request", "body": raw, "more_body": False}

        return server_async.Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/v1/messages",
                "headers": [(b"content-type", b"application/json")],
                "query_string": b"",
            },
            _recv,
        )

    secret_payload = {
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": f"key={SYNTH_AWS_KEY}"}],
    }

    # 1. Default mode (block-keys) blocks a key before upstream send.
    cfg = tmp_path / "async_cfg.yaml"
    cfg.write_text("port: 8766\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))
    resp_block = asyncio.run(
        server_async._forward_request(
            make_req(secret_payload), "https://api.anthropic.com/v1/messages"
        )
    )
    assert resp_block.status_code == 403
    assert json.loads(resp_block.body)["error"]["type"] == "dlp_block"
    assert forwarded == []

    # 2. Config file security.dlp_mode: redact scrubs secret before upstream send.
    cfg.write_text("security:\n  dlp_mode: redact\n", encoding="utf-8")
    resp_redact = asyncio.run(
        server_async._forward_request(
            make_req(secret_payload), "https://api.anthropic.com/v1/messages"
        )
    )
    assert resp_redact.status_code == 200
    assert len(forwarded) == 1
    assert SYNTH_AWS_KEY.encode() not in forwarded[0]

    # 3. Config file security.dlp_mode: warn permits transfer.
    forwarded.clear()
    cfg.write_text("security:\n  dlp_mode: warn\n", encoding="utf-8")
    resp_warn = asyncio.run(
        server_async._forward_request(
            make_req(secret_payload), "https://api.anthropic.com/v1/messages"
        )
    )
    assert resp_warn.status_code == 200
    assert len(forwarded) == 1

    # 4. Config file security.dlp_mode: bogus fails closed 403.
    forwarded.clear()
    cfg.write_text("security:\n  dlp_mode: bogus\n", encoding="utf-8")
    resp_bad = asyncio.run(
        server_async._forward_request(
            make_req(secret_payload), "https://api.anthropic.com/v1/messages"
        )
    )
    assert resp_bad.status_code == 403
    assert json.loads(resp_bad.body)["error"]["type"] == "dlp_invalid_mode"
    assert forwarded == []

    # 5. Gzip-compressed body with secret is decoded BEFORE DLP scan (block & redact) and 415 on unsupported encoding.
    import gzip

    def make_raw_req(raw: bytes, headers: list[tuple[bytes, bytes]]) -> server_async.Request:
        async def _recv() -> dict[str, object]:
            return {"type": "http.request", "body": raw, "more_body": False}

        return server_async.Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/v1/messages",
                "headers": headers,
                "query_string": b"",
            },
            _recv,
        )

    gz_secret = gzip.compress(json.dumps(secret_payload).encode())
    cfg.write_text("security:\n  dlp_mode: block\n", encoding="utf-8")
    forwarded.clear()
    resp_gz_block = asyncio.run(
        server_async._forward_request(
            make_raw_req(
                gz_secret,
                [(b"content-type", b"application/json"), (b"content-encoding", b"gzip")],
            ),
            "https://api.anthropic.com/v1/messages",
        )
    )
    assert resp_gz_block.status_code == 403
    assert json.loads(resp_gz_block.body)["error"]["type"] == "dlp_block"
    assert forwarded == []

    cfg.write_text("security:\n  dlp_mode: redact\n", encoding="utf-8")
    forwarded.clear()
    resp_gz_redact = asyncio.run(
        server_async._forward_request(
            make_raw_req(
                gz_secret,
                [(b"content-type", b"application/json"), (b"content-encoding", b"gzip")],
            ),
            "https://api.anthropic.com/v1/messages",
        )
    )
    assert resp_gz_redact.status_code == 200
    assert len(forwarded) == 1
    assert SYNTH_AWS_KEY.encode() not in forwarded[0]

    resp_bad_enc = asyncio.run(
        server_async._forward_request(
            make_raw_req(
                b"compressed-bytes",
                [(b"content-type", b"application/json"), (b"content-encoding", b"br")],
            ),
            "https://api.anthropic.com/v1/messages",
        )
    )
    assert resp_bad_enc.status_code == 415
    assert json.loads(resp_bad_enc.body)["error"]["type"] == "unsupported_request_encoding"

    # 6. Invalid UTF-8 bytes in redact mode fail closed (403) rather than corrupting via replacement.
    forwarded.clear()
    resp_bad_utf8 = asyncio.run(
        server_async._forward_request(
            make_raw_req(
                b"\xff\xfeinvalid-utf8-" + SYNTH_AWS_KEY.encode(),
                [(b"content-type", b"application/octet-stream")],
            ),
            "https://api.anthropic.com/v1/messages",
        )
    )
    assert resp_bad_utf8.status_code == 403
    assert json.loads(resp_bad_utf8.body)["error"]["type"] == "dlp_block"
    assert forwarded == []


def test_guard_approval_replay_rejects_invalid_dlp_mode_fail_closed(
    recording_proxy, tmp_path, monkeypatch
) -> None:
    """V4: a DLP mode that becomes invalid after a Guard hold still fails closed on approval replay."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    db_path = home / "spend_guard.db"
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "spend_guard": {
                    "enabled": True,
                    "dollar_cap_enabled_by_default": True,
                    "block_cost_usd": 0.01,
                    "audit_db_path": str(db_path),
                    "rolling_caps_enabled": False,
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")

    try:
        headers = {
            **ANTHROPIC_HEADERS,
            "X-TokenPak-Session": "v4-replay-sess",
        }
        # 1. Trigger a TokenPakGuard hold under valid warn mode.
        held_payload = {
            "model": "claude-sonnet-4-6",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "Review this architecture note. " * 1500}],
        }
        r1 = recording_proxy.send("POST", "/v1/messages", held_payload, headers)
        assert r1.status in (200, 402)
        assert recording_proxy.received == []
        store = PendingStore(str(db_path))
        assert store.get_by_session("v4-replay-sess") is not None

        # 2. Corrupt DLP mode BEFORE user sends approval reply -> must refuse 403 dlp_invalid_mode!
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "bogus-after-hold")
        reply_payload = {
            "model": "claude-sonnet-4-6",
            "max_tokens": 16,
            "messages": [
                *held_payload["messages"],
                {"role": "assistant", "content": "Approval needed."},
                {"role": "user", "content": "yes"},
            ],
        }
        r2 = recording_proxy.send("POST", "/v1/messages", reply_payload, headers)
        assert r2.status == 403
        assert json.loads(r2.body)["error"]["type"] == "dlp_invalid_mode"
        assert recording_proxy.received == []
    finally:
        reset_schema_cache_for_testing()


@pytest.mark.timeout(120)  # Many real processes: more than 30 seconds on a busy computer.
def test_cli_diagnostics_report_invalid_dlp_mode_without_traceback(tmp_path) -> None:
    """V5: config check/show/doctor/status handle invalid security.dlp_mode cleanly; security is known."""
    import os
    import subprocess
    import sys

    assert "security" in config_schema_validator._KNOWN_TOP_KEYS
    # Mixed case passes check_settings; boolean false and bogus values fail.
    assert not any(
        p.error for p in config_check.check_settings({"security": {"dlp_mode": "Block"}})
    )
    assert any(
        p.error and p.name == "security.dlp_mode"
        for p in config_check.check_settings({"security": {"dlp_mode": False}})
    )
    # Invalid TOKENPAK_DLP_MODE reported exactly once (no double report).
    var_probs = [
        p
        for p in config_check.check_variables({"TOKENPAK_DLP_MODE": "bogus"}, names=False)
        if p.name == "TOKENPAK_DLP_MODE"
    ]
    assert len(var_probs) == 1 and var_probs[0].error

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("security:\n  dlp_mode: bogus\n", encoding="utf-8")
    env = {**os.environ, "TOKENPAK_HOME": str(home), "TOKENPAK_PORT": "1", "PYTHONUTF8": "1"}
    env.pop("TOKENPAK_CONFIG", None)
    env.pop("TOKENPAK_DLP_MODE", None)
    for cmd, expect_nonzero in (
        (["config", "validate"], True),
        (["config", "show"], True),
        (["doctor"], True),
        (["status"], False),
    ):
        res = subprocess.run(
            [sys.executable, "-m", "tokenpak", *cmd],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert "Traceback" not in (res.stdout + res.stderr), f"traceback in {cmd}: {res.stderr}"
        if expect_nonzero:
            assert res.returncode != 0

    # `config set` can repair an invalid security.dlp_mode cleanly without traceback.
    repair = subprocess.run(
        [sys.executable, "-m", "tokenpak", "config", "set", "security.dlp_mode", "block"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert repair.returncode == 0, repair.stderr
    assert "Traceback" not in (repair.stdout + repair.stderr)
    recheck = subprocess.run(
        [sys.executable, "-m", "tokenpak", "config", "validate"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert recheck.returncode == 0


def test_policy_resolves_config_overrides_readonly_monitor_and_unreadable_stores(
    tmp_path, monkeypatch
) -> None:
    """P2: policy reads YAML guard DB, telemetry override, companion/capsules, read-only monitor, and reports OSError."""
    from tokenpak import _paths
    from tokenpak.security.retention_policy import managed_stores

    home = tmp_path / "home"
    home.mkdir()
    custom_guard = tmp_path / "custom_guard.db"
    custom_telem = tmp_path / "custom_telem.db"
    monitor_path = home / "monitor.db"
    with closing(sqlite3.connect(monitor_path)) as db, db:
        db.execute("CREATE TABLE requests(timestamp TEXT)")

    cfg = home / "config.yaml"
    cfg.write_text(f"spend_guard:\n  audit_db_path: {custom_guard.as_posix()}\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(cfg))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.setenv("TOKENPAK_TELEMETRY_DB", str(custom_telem))
    monkeypatch.setattr(config_loader, "_config", None)

    # Verify monitor.db probe uses strictly read-only SQLite URI (?mode=ro).
    connect_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    real_connect = _paths.sqlite3.connect

    def spy_connect(*args: object, **kwargs: object):
        connect_calls.append((args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(_paths.sqlite3, "connect", spy_connect)

    stores = {s.store_id: s for s in managed_stores()}
    assert Path(stores["tokenpak_guard_db"].location) == custom_guard
    assert Path(stores["telemetry_db"].location) == custom_telem
    assert Path(stores["session_capsules"].location) == home / "companion" / "capsules"
    assert "delete spend_guard.db" in stores["tokenpak_guard_db"].removal
    assert connect_calls, "expected read-only probe of monitor.db"
    for args, kwargs in connect_calls:
        assert kwargs.get("uri") is True
        assert "mode=ro" in str(args[0])

    # Unreadable store reports exists=None and exists_error rather than False ("not created").
    real_lstat = Path.lstat

    def fail_guard_stat(self: Path):
        if self == custom_guard:
            raise PermissionError("denied")
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", fail_guard_stat)
    policy = build_retention_redaction_policy()
    guard_entry = next(s for s in policy["stores"] if s["store_id"] == "tokenpak_guard_db")
    assert guard_entry["exists"] is None
    assert guard_entry["exists_error"] == "PermissionError"
    rendered = format_retention_redaction_policy(policy)
    assert "[unknown (PermissionError)]" in rendered


def test_check_transfer_allowed_honors_supplied_pii_env_deterministically(monkeypatch) -> None:
    """P2: check_transfer_allowed honors supplied env PII setting instead of ambient os.environ."""
    email_text = "Reach out to alice@example.com for details."

    monkeypatch.setenv("TOKENPAK_DLP_PII_EMAIL", "1")
    allow_when_off = check_transfer_allowed(
        email_text,
        destination="https://api.anthropic.com/v1/messages",
        recipient_scope="external_provider",
        mode="block",
        env={"TOKENPAK_DLP_PII_EMAIL": "0"},
    )
    assert allow_when_off.allowed is True

    allow_export_off = check_transfer_allowed(
        email_text,
        destination="bundle.json",
        recipient_scope="export",
        privacy_class="team_shared",
        may_redact=False,
        env={"TOKENPAK_DLP_PII_EMAIL": "0"},
    )
    assert allow_export_off.allowed is True

    monkeypatch.setenv("TOKENPAK_DLP_PII_EMAIL", "0")
    block_when_on = check_transfer_allowed(
        email_text,
        destination="https://api.anthropic.com/v1/messages",
        recipient_scope="external_provider",
        mode="block",
        env={"TOKENPAK_DLP_PII_EMAIL": "1"},
    )
    assert block_when_on.allowed is False
    assert "email" in block_when_on.rule_ids

    block_export_on = check_transfer_allowed(
        email_text,
        destination="bundle.json",
        recipient_scope="export",
        privacy_class="team_shared",
        may_redact=False,
        env={"TOKENPAK_DLP_PII_EMAIL": "1"},
    )
    assert block_export_on.allowed is False
    assert "email" in block_export_on.rule_ids


def test_policy_handles_telemetry_permission_error_and_wal_only_monitor_without_creating_shm(
    tmp_path, monkeypatch, capsys
) -> None:
    """Codex P2: telemetry PermissionError degrades to exists=None; WAL-only monitor creates no -shm."""
    import shutil

    from tokenpak import _paths

    fake_home = tmp_path / "userhome"
    canonical = fake_home / ".tpk"
    canonical.mkdir(parents=True)
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.delenv("TOKENPAK_TELEMETRY_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_DB_PATH", raising=False)
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # 1. WAL-present, SHM-absent monitor.db with `requests` only in -wal must NOT create -shm.
    made = tmp_path / "made_monitor.db"
    monitor_path = canonical / "monitor.db"
    with closing(sqlite3.connect(made, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE requests(timestamp TEXT)")
        conn.execute("INSERT INTO requests VALUES ('2026-12-24T00:00:00')")
        for suffix in ("", "-wal"):
            shutil.copyfile(f"{made}{suffix}", f"{monitor_path}{suffix}")
    shm_path = canonical / "monitor.db-shm"
    assert not shm_path.exists()
    assert _paths._is_valid_monitor_db(monitor_path) is True
    assert _paths._is_unreadable_monitor_db(monitor_path) is False
    assert _paths.monitor_db(mode="read") == monitor_path
    assert not shm_path.exists(), "read-only monitor probe created -shm side file"

    # 2. PermissionError from resolve_existing("telemetry.db") degrades cleanly in cleanup --policy.
    telem_path = canonical / "telemetry.db"
    real_resolve = _paths.resolve_existing
    real_lstat = Path.lstat

    def deny_telem_resolve(name: str):
        if name == "telemetry.db":
            raise PermissionError("denied")
        return real_resolve(name)

    def deny_telem_lstat(self: Path):
        if self == telem_path:
            raise PermissionError("denied")
        return real_lstat(self)

    monkeypatch.setattr(_paths, "resolve_existing", deny_telem_resolve)
    monkeypatch.setattr(Path, "lstat", deny_telem_lstat)

    rc = cleanup.run_cleanup(
        apply=False, yes=False, older_than=None, output_json=True, show_policy=True
    )
    assert rc == 0
    policy = json.loads(capsys.readouterr().out)
    telem_entry = next(s for s in policy["stores"] if s["store_id"] == "telemetry_db")
    assert telem_entry["exists"] is None
    assert telem_entry["exists_error"] == "PermissionError"
    assert not shm_path.exists()


def test_monitor_db_wal_validation_matches_sqlite_schema_without_side_files(
    tmp_path, monkeypatch
) -> None:
    """R4-B2: WAL-only monitor DB validation uses real SQLite (no -shm created, safeguards intact)."""
    import shutil

    from tokenpak import _paths
    from tokenpak.proxy.tokenpak_guard import session_state

    def make_wal_only(name: str, setup_sql: list[str], *, checkpoint_first: list[str] = ()) -> Path:
        src = tmp_path / f"src_{name}.db"
        dst_dir = tmp_path / f"dir_{name}"
        dst_dir.mkdir()
        dst = dst_dir / "monitor.db"
        with closing(sqlite3.connect(src, isolation_level=None)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            for stmt in checkpoint_first:
                conn.execute(stmt)
            if checkpoint_first:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            for stmt in setup_sql:
                conn.execute(stmt)
            for suffix in ("", "-wal"):
                src_part = Path(f"{src}{suffix}")
                if src_part.exists():
                    shutil.copyfile(src_part, Path(f"{dst}{suffix}"))
        assert not Path(f"{dst}-shm").exists()
        return dst

    # 1. `notes` table containing literal "two requests" in WAL -> MUST be Invalid (False).
    notes_db = make_wal_only(
        "notes_literal",
        [
            "CREATE TABLE notes(text TEXT)",
            "INSERT INTO notes VALUES ('two requests')",
        ],
    )
    assert _paths._is_valid_monitor_db(notes_db) is False
    assert _paths._is_unreadable_monitor_db(notes_db) is False
    assert not notes_db.with_name("monitor.db-shm").exists()

    # 2. Checkpointed `requests` table subsequently dropped in WAL -> MUST be Invalid (False).
    dropped_db = make_wal_only(
        "dropped_requests",
        ["DROP TABLE requests"],
        checkpoint_first=["CREATE TABLE requests(timestamp TEXT)"],
    )
    assert _paths._is_valid_monitor_db(dropped_db) is False
    assert _paths._is_unreadable_monitor_db(dropped_db) is False
    assert not dropped_db.with_name("monitor.db-shm").exists()

    # 3. UTF-16 `requests` table created in WAL -> MUST be Valid (True).
    utf16_db = make_wal_only(
        "utf16_requests",
        [
            "PRAGMA encoding = 'UTF-16le'",
            "CREATE TABLE requests(timestamp TEXT)",
        ],
    )
    assert _paths._is_valid_monitor_db(utf16_db) is True
    assert _paths._is_unreadable_monitor_db(utf16_db) is False
    assert not utf16_db.with_name("monitor.db-shm").exists()

    # 4. Malformed DB with intact 16-byte header + intact WAL magic -> unreadable & require_recording raises.
    bad_home = tmp_path / "bad_home"
    bad_home.mkdir()
    bad_db = bad_home / "monitor.db"
    # Valid SQLite header + garbage body; valid WAL magic + garbage frames.
    bad_db.write_bytes(b"SQLite format 3\0" + b"\xff" * 8192)
    bad_db.with_name("monitor.db-wal").write_bytes(b"\x37\x7f\x06\x82" + b"\xff" * 4096)

    monkeypatch.setenv("TOKENPAK_HOME", str(bad_home))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    assert _paths._is_valid_monitor_db(bad_db) is False
    assert _paths._is_unreadable_monitor_db(bad_db) is True
    with pytest.raises(sqlite3.DatabaseError):
        session_state.require_recording()
    assert not bad_db.with_name("monitor.db-shm").exists()

    # 5. Inconclusive oversized WAL-only DB (no -shm) fails closed and preserves require_recording().
    monkeypatch.setattr(_paths, "_MAX_STAGED_PROBE_BYTES", 1)
    monkeypatch.setenv("TOKENPAK_HOME", str(utf16_db.parent))
    assert _paths._is_valid_monitor_db(utf16_db) is False
    assert _paths._is_unreadable_monitor_db(utf16_db) is True
    with pytest.raises(sqlite3.DatabaseError):
        session_state.require_recording()
    assert not utf16_db.with_name("monitor.db-shm").exists()


def test_monitor_db_staging_failure_corrupt_data_page_and_shm_immutability(
    tmp_path, monkeypatch, capsys
) -> None:
    """R5-B1, R5-B2, P2-1: staging errors fail closed, corrupt data pages fail integrity, -shm untouched."""
    import hashlib
    import shutil

    from tokenpak import _paths
    from tokenpak.proxy.tokenpak_guard import session_state

    # 1. R5-B1: Staging FileNotFoundError (broken tempdir) is treated as unreadable, never absent!
    pref_dir = tmp_path / "preferred"
    fallback_home = tmp_path / "fallback_home"
    pref_dir.mkdir()
    fallback_home.mkdir()
    pref_db = pref_dir / "monitor.db"
    fallback_db = fallback_home / "monitor.db"

    with closing(sqlite3.connect(fallback_db, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE requests(timestamp TEXT)")

    src_pref = tmp_path / "src_pref.db"
    with closing(sqlite3.connect(src_pref, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE requests(timestamp TEXT)")
        conn.execute("INSERT INTO requests VALUES ('2026-12-24T00:00:00')")
        for suffix in ("", "-wal"):
            shutil.copyfile(f"{src_pref}{suffix}", f"{pref_db}{suffix}")

    monkeypatch.setenv("TOKENPAK_HOME", str(fallback_home))
    monkeypatch.setenv("TOKENPAK_DB", str(pref_db))
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)

    def broken_tempdir(*args: object, **kwargs: object):
        raise FileNotFoundError("No usable temporary directory found")

    with monkeypatch.context() as mp:
        mp.setattr(_paths.tempfile, "TemporaryDirectory", broken_tempdir)
        assert _paths._is_valid_monitor_db(pref_db) is False
        assert _paths._is_unreadable_monitor_db(pref_db) is True
        with pytest.raises(sqlite3.DatabaseError):
            session_state.require_recording()

    # 2. R5-B2: Intact sqlite_master + damaged `requests` data page + committed WAL fails closed!
    corrupt_home = tmp_path / "corrupt_home"
    corrupt_home.mkdir()
    corrupt_db = corrupt_home / "monitor.db"
    with closing(sqlite3.connect(corrupt_db, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE requests(id INTEGER PRIMARY KEY, timestamp TEXT, payload TEXT)")
        conn.executemany(
            "INSERT INTO requests(timestamp, payload) VALUES (?, ?)",
            [("2026-12-24T00:00:00", "x" * 2000) for _ in range(20)],
        )
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("INSERT INTO requests(timestamp, payload) VALUES ('2026-12-25', 'live')")
        # Copy WAL before closing so a committed WAL stays present.
        wal_bytes = corrupt_db.with_name("monitor.db-wal").read_bytes()
    # Overwrite a `requests` B-tree data page (page 3, leaving page 1 sqlite_master intact!).
    raw = bytearray(corrupt_db.read_bytes())
    assert len(raw) >= 4096 * 4
    raw[4096 * 2 : 4096 * 3] = b"\xff" * 4096
    corrupt_db.write_bytes(raw)
    corrupt_db.with_name("monitor.db-wal").write_bytes(wal_bytes)
    corrupt_db.with_name("monitor.db-shm").unlink(missing_ok=True)

    monkeypatch.setenv("TOKENPAK_HOME", str(corrupt_home))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    assert _paths._is_valid_monitor_db(corrupt_db) is False
    assert _paths._is_unreadable_monitor_db(corrupt_db) is True
    with pytest.raises(sqlite3.DatabaseError):
        session_state.require_recording()
    assert not corrupt_db.with_name("monitor.db-shm").exists()

    # 3. P2-1: Oversized WAL+SHM DB never mutates existing -shm bytes during read-only cleanup --policy!
    shm_home = tmp_path / "shm_home"
    shm_home.mkdir()
    shm_db = shm_home / "monitor.db"
    src_shm = tmp_path / "src_shm.db"
    with closing(sqlite3.connect(src_shm, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE requests(timestamp TEXT)")
        conn.execute("INSERT INTO requests VALUES ('2026-12-24T00:00:00')")
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{src_shm}{suffix}", f"{shm_db}{suffix}")

    before_hashes = {
        suffix: hashlib.sha256(Path(f"{shm_db}{suffix}").read_bytes()).hexdigest()
        for suffix in ("", "-wal", "-shm")
    }
    monkeypatch.setenv("TOKENPAK_HOME", str(shm_home))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.setattr(_paths, "_MAX_STAGED_PROBE_BYTES", 1)

    rc = cleanup.run_cleanup(
        apply=False, yes=False, older_than=None, output_json=True, show_policy=True
    )
    assert rc == 0
    capsys.readouterr()

    after_hashes = {
        suffix: hashlib.sha256(Path(f"{shm_db}{suffix}").read_bytes()).hexdigest()
        for suffix in ("", "-wal", "-shm")
    }
    assert after_hashes == before_hashes, "read-only policy inspection mutated source DB/-wal/-shm"


def test_retention_policy_never_creates_directories(tmp_path, monkeypatch, capsys) -> None:
    """V6: policy inspection and `cleanup --policy` never create TOKENPAK_HOME or subdirectories."""
    from tokenpak.security.retention_policy import managed_stores

    missing_root = tmp_path / "never-created-root"
    missing_home = missing_root / "home"
    monkeypatch.setenv("TOKENPAK_HOME", str(missing_home))
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)

    policy = build_retention_redaction_policy()
    assert policy["schema_version"] == POLICY_SCHEMA_VERSION
    assert managed_stores()
    assert (
        cleanup.run_cleanup(
            apply=False, yes=False, older_than=None, output_json=True, show_policy=True
        )
        == 0
    )
    capsys.readouterr()
    assert not missing_root.exists()


def test_proxy_open_ledger_transient_staging_failure_preserves_doubt_and_never_reports_zero_spend(
    tmp_path, monkeypatch
) -> None:
    """R6-B1: one transient staging FileNotFoundError preserves ledger doubt so spend never reads $0."""
    import shutil
    from datetime import datetime

    from tokenpak import _paths
    from tokenpak.proxy import config as proxy_cfg
    from tokenpak.proxy import monitor as proxy_monitor
    from tokenpak.proxy.server import ProxyServer
    from tokenpak.proxy.tokenpak_guard import session_state

    pref_dir = tmp_path / "preferred"
    fallback_home = tmp_path / "fallback_home"
    pref_dir.mkdir()
    fallback_home.mkdir()
    pref_db = pref_dir / "monitor.db"
    fallback_db = fallback_home / "monitor.db"

    # Build a valid empty fallback ledger and a WAL preferred ledger with $23 of session spend.
    proxy_monitor.Monitor(fallback_db)
    src_pref = tmp_path / "src_pref.db"
    proxy_monitor.Monitor(src_pref)
    now_iso = datetime.now().isoformat()
    with closing(sqlite3.connect(src_pref, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            "INSERT INTO requests(timestamp, session_id, estimated_cost, model) VALUES (?, ?, ?, ?)",
            (now_iso, "sess-23", 23.0, "claude-sonnet-4-6"),
        )
        for suffix in ("", "-wal"):
            shutil.copyfile(f"{src_pref}{suffix}", f"{pref_db}{suffix}")

    monkeypatch.setenv("TOKENPAK_HOME", str(fallback_home))
    monkeypatch.setenv("TOKENPAK_DB", str(pref_db))
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    # Ensure production atomic _resolve_monitor_db_for_write() path runs (no patched MONITOR_DB).
    monkeypatch.delitem(proxy_cfg.__dict__, "MONITOR_DB", raising=False)

    real_tempdir = _paths.tempfile.TemporaryDirectory
    attempts = 0

    def fail_once_tempdir(*args: object, **kwargs: object):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FileNotFoundError("transient tempdir unavailability")
        return real_tempdir(*args, **kwargs)

    monkeypatch.setattr(_paths.tempfile, "TemporaryDirectory", fail_once_tempdir)

    ps = ProxyServer(port=0)
    try:
        assert attempts == 1, "destination and doubt must be resolved in ONE probe"
        assert ps.monitor is not None
        assert Path(ps.monitor.db_path) == fallback_db
        assert ps._ledger_doubt == pref_db
        assert ps._recording_fault() is not None

        # While pointing at fallback, require_recording() MUST fail closed (never allow $0 spend!).
        with session_state.using_ledger(ps.monitor.db_path, ps._recording_fault):
            with pytest.raises(sqlite3.DatabaseError):
                session_state.require_recording()

        # Once the transient failure clears and _recheck_ledger() runs, proxy switches to preferred ($23).
        ps._recheck_ledger()
        assert ps._ledger_doubt is None
        assert Path(ps.monitor.db_path) == pref_db
        with session_state.using_ledger(ps.monitor.db_path, ps._recording_fault):
            session_state.require_recording()
            assert session_state.session_cumulative_cost("sess-23") == pytest.approx(23.0)
    finally:
        with proxy_monitor._DB_LOCK:
            proxy_monitor._close_db_connection()


def test_oversized_healthy_wal_shm_ledger_selects_preferred_operationally_while_policy_stays_immutable(
    tmp_path, monkeypatch, capsys
) -> None:
    """R6-B2: oversized WAL+SHM preferred ledger stays preferred operationally while policy keeps files immutable."""
    import hashlib
    import shutil

    from tokenpak import _paths
    from tokenpak.proxy import config as proxy_cfg
    from tokenpak.proxy import monitor as proxy_monitor
    from tokenpak.proxy.server import ProxyServer

    fake_home = tmp_path / "userhome"
    canonical = fake_home / ".tpk"
    legacy = fake_home / ".tokenpak"
    canonical.mkdir(parents=True)
    legacy.mkdir(parents=True)

    pref_db = canonical / "monitor.db"
    fallback_db = legacy / "monitor.db"
    proxy_monitor.Monitor(fallback_db)

    src_pref = tmp_path / "src_large.db"
    proxy_monitor.Monitor(src_pref)
    with closing(sqlite3.connect(src_pref, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            "INSERT INTO requests(timestamp, session_id, estimated_cost, model) VALUES (?, ?, ?, ?)",
            ("2026-12-24T00:00:00", "sess-large", 23.0, "claude-sonnet-4-6"),
        )
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{src_pref}{suffix}", f"{pref_db}{suffix}")

    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delitem(proxy_cfg.__dict__, "MONITOR_DB", raising=False)
    monkeypatch.setattr(_paths, "_MAX_STAGED_PROBE_BYTES", 1)

    # 1. Immutable policy inspection reports preferred DB AND leaves .db/-wal/-shm byte-identical!
    before_hashes = {
        suffix: hashlib.sha256(Path(f"{pref_db}{suffix}").read_bytes()).hexdigest()
        for suffix in ("", "-wal", "-shm")
    }
    rc = cleanup.run_cleanup(
        apply=False, yes=False, older_than=None, output_json=True, show_policy=True
    )
    assert rc == 0
    policy = json.loads(capsys.readouterr().out)
    ledger_store = next(s for s in policy["stores"] if s["store_id"] == "monitor_ledger")
    assert Path(ledger_store["location"]) == pref_db
    after_hashes = {
        suffix: hashlib.sha256(Path(f"{pref_db}{suffix}").read_bytes()).hexdigest()
        for suffix in ("", "-wal", "-shm")
    }
    assert after_hashes == before_hashes, "immutable policy inspection mutated oversized WAL+SHM"

    # 2. Operational read, write, and ProxyServer._open_ledger() all select the preferred ledger!
    assert _paths.monitor_db(mode="read") == pref_db
    assert _paths._resolve_monitor_db_for_write() == (pref_db, None)
    ps = ProxyServer(port=0)
    try:
        assert ps.monitor is not None
        assert Path(ps.monitor.db_path) == pref_db
        assert ps._ledger_doubt is None
    finally:
        with proxy_monitor._DB_LOCK:
            proxy_monitor._close_db_connection()


def test_concurrent_ledger_recovery_does_not_let_inflight_fallback_request_read_zero_spend(
    tmp_path, monkeypatch
) -> None:
    """R7-B1: an in-flight request bound to fallback stays bound to its doubt snapshot after another request recovers."""
    import shutil
    import threading
    from datetime import datetime

    from tokenpak import _paths
    from tokenpak.proxy import config as proxy_cfg
    from tokenpak.proxy import monitor as proxy_monitor
    from tokenpak.proxy.server import ProxyServer
    from tokenpak.proxy.tokenpak_guard import session_state

    pref_dir = tmp_path / "preferred"
    fallback_home = tmp_path / "fallback_home"
    pref_dir.mkdir()
    fallback_home.mkdir()
    pref_db = pref_dir / "monitor.db"
    fallback_db = fallback_home / "monitor.db"

    proxy_monitor.Monitor(fallback_db)
    src_pref = tmp_path / "src_pref.db"
    proxy_monitor.Monitor(src_pref)
    now_iso = datetime.now().isoformat()
    with closing(sqlite3.connect(src_pref, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            "INSERT INTO requests(timestamp, session_id, estimated_cost, model) VALUES (?, ?, ?, ?)",
            (now_iso, "sess-race", 23.0, "claude-sonnet-4-6"),
        )
        for suffix in ("", "-wal"):
            shutil.copyfile(f"{src_pref}{suffix}", f"{pref_db}{suffix}")

    monkeypatch.setenv("TOKENPAK_HOME", str(fallback_home))
    monkeypatch.setenv("TOKENPAK_DB", str(pref_db))
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delitem(proxy_cfg.__dict__, "MONITOR_DB", raising=False)

    real_tempdir = _paths.tempfile.TemporaryDirectory
    staging_broken = threading.Event()
    staging_broken.set()

    def flaky_tempdir(*args: object, **kwargs: object):
        if staging_broken.is_set():
            raise FileNotFoundError("transient tempdir outage")
        return real_tempdir(*args, **kwargs)

    monkeypatch.setattr(_paths.tempfile, "TemporaryDirectory", flaky_tempdir)

    ps = ProxyServer(port=0)
    try:
        assert ps.monitor is not None
        assert Path(ps.monitor.db_path) == fallback_db
        assert ps._ledger_doubt == pref_db

        a_bound = threading.Event()
        b_recovered = threading.Event()
        results: dict[str, object] = {}

        def request_a() -> None:
            ps._recheck_ledger()
            ledger_a, fault_a = ps._ledger_snapshot()
            with session_state.using_ledger(ledger_a, fault_a):
                try:
                    session_state.require_recording()
                    results["a_before"] = "allowed"
                except sqlite3.DatabaseError:
                    results["a_before"] = "refused"
                a_bound.set()
                assert b_recovered.wait(timeout=10.0)
                # Request B has now recovered preferred ledger and cleared ps._ledger_doubt.
                # Request A is still bound to fallback_db and MUST STILL refuse (never read $0!).
                try:
                    session_state.require_recording()
                    results["a_after"] = session_state.session_cumulative_cost("sess-race")
                except sqlite3.DatabaseError:
                    results["a_after"] = "refused"

        def request_b() -> None:
            assert a_bound.wait(timeout=10.0)
            staging_broken.clear()
            ps._recheck_ledger()
            ledger_b, fault_b = ps._ledger_snapshot()
            with session_state.using_ledger(ledger_b, fault_b):
                session_state.require_recording()
                results["b_cost"] = session_state.session_cumulative_cost("sess-race")
            b_recovered.set()

        t_a = threading.Thread(target=request_a)
        t_b = threading.Thread(target=request_b)
        t_a.start()
        t_b.start()
        t_a.join(timeout=15.0)
        t_b.join(timeout=15.0)
        assert not t_a.is_alive() and not t_b.is_alive()

        assert results["a_before"] == "refused"
        assert results["b_cost"] == pytest.approx(23.0)
        assert results["a_after"] == "refused", f"in-flight request leaked spend: {results}"

        # Fresh Request C after recovery measures $23 on the preferred ledger.
        ledger_c, fault_c = ps._ledger_snapshot()
        assert Path(str(ledger_c)) == pref_db
        with session_state.using_ledger(ledger_c, fault_c):
            session_state.require_recording()
            assert session_state.session_cumulative_cost("sess-race") == pytest.approx(23.0)
    finally:
        with proxy_monitor._DB_LOCK:
            proxy_monitor._close_db_connection()


def test_transient_recheck_lock_failure_preserves_fallback_and_recovers_on_next_request(
    tmp_path, monkeypatch
) -> None:
    """R8-B1: transient SQLite lock error during _recheck_ledger keeps fallback/doubt and retries on next request."""
    import shutil
    from datetime import datetime

    from tokenpak import _paths
    from tokenpak.proxy import config as proxy_cfg
    from tokenpak.proxy import monitor as proxy_monitor
    from tokenpak.proxy import server as proxy_server
    from tokenpak.proxy.server import ProxyServer
    from tokenpak.proxy.tokenpak_guard import session_state

    pref_dir = tmp_path / "preferred"
    fallback_home = tmp_path / "fallback_home"
    pref_dir.mkdir()
    fallback_home.mkdir()
    pref_db = pref_dir / "monitor.db"
    fallback_db = fallback_home / "monitor.db"

    proxy_monitor.Monitor(fallback_db)
    src_pref = tmp_path / "src_pref.db"
    proxy_monitor.Monitor(src_pref)
    now_iso = datetime.now().isoformat()
    with closing(sqlite3.connect(src_pref, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            "INSERT INTO requests(timestamp, session_id, estimated_cost, model) VALUES (?, ?, ?, ?)",
            (now_iso, "sess-lock-retry", 23.0, "claude-sonnet-4-6"),
        )
        for suffix in ("", "-wal"):
            shutil.copyfile(f"{src_pref}{suffix}", f"{pref_db}{suffix}")

    monkeypatch.setenv("TOKENPAK_HOME", str(fallback_home))
    monkeypatch.setenv("TOKENPAK_DB", str(pref_db))
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.delitem(proxy_cfg.__dict__, "MONITOR_DB", raising=False)

    real_tempdir = _paths.tempfile.TemporaryDirectory
    staging_outage = True

    def flaky_tempdir(*args: object, **kwargs: object):
        if staging_outage:
            raise FileNotFoundError("transient staging failure")
        return real_tempdir(*args, **kwargs)

    monkeypatch.setattr(_paths.tempfile, "TemporaryDirectory", flaky_tempdir)

    ps = ProxyServer(port=0)
    try:
        assert ps.monitor is not None
        assert Path(ps.monitor.db_path) == fallback_db
        assert ps._ledger_doubt == pref_db

        # Clear staging outage, but inject ONE transient SQLite lock error during reopen of pref_db.
        staging_outage = False
        real_db_monitor = proxy_server._DbMonitor
        reopen_attempts = 0

        def lock_once_monitor(db_path: str):
            nonlocal reopen_attempts
            if Path(db_path) == pref_db:
                reopen_attempts += 1
                if reopen_attempts == 1:
                    raise sqlite3.OperationalError("database is locked")
            return real_db_monitor(db_path)

        monkeypatch.setattr(proxy_server, "_DbMonitor", lock_once_monitor)

        # Request 2: _recheck_ledger hits transient lock -> MUST preserve fallback + doubt (not None!).
        ps._recheck_ledger()
        assert reopen_attempts == 1
        assert ps.monitor is not None
        assert Path(ps.monitor.db_path) == fallback_db
        assert ps._ledger_doubt == pref_db
        ledger_2, fault_2 = ps._ledger_snapshot()
        with session_state.using_ledger(ledger_2, fault_2):
            with pytest.raises(sqlite3.DatabaseError):
                session_state.require_recording()

        # Request 3: _recheck_ledger retries automatically and recovers preferred ($23) ledger!
        ps._recheck_ledger()
        assert reopen_attempts == 2
        assert ps.monitor is not None
        assert Path(ps.monitor.db_path) == pref_db
        assert ps._ledger_doubt is None
        ledger_3, fault_3 = ps._ledger_snapshot()
        with session_state.using_ledger(ledger_3, fault_3):
            session_state.require_recording()
            assert session_state.session_cumulative_cost("sess-lock-retry") == pytest.approx(23.0)
    finally:
        with proxy_monitor._DB_LOCK:
            proxy_monitor._close_db_connection()


def test_live_proxy_request_on_wal_ledger_never_stages_or_reprobes_monitor_db(
    tmp_path, monkeypatch
) -> None:
    """Cross-packet fix: handling proxied model requests uses open ledger without per-request WAL staging."""
    import threading
    from contextlib import contextmanager
    from http.client import HTTPConnection
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit

    from tokenpak import _paths
    from tokenpak.proxy import config as proxy_cfg
    from tokenpak.proxy import monitor as proxy_monitor
    from tokenpak.proxy.server import ProxyServer

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_MONITOR_DB", raising=False)
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_CAPSULE_BUILDER", "0")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    monkeypatch.delitem(proxy_cfg.__dict__, "MONITOR_DB", raising=False)
    from tokenpak.core.config import get_config

    monkeypatch.setitem(
        get_config(), "auth", {"oauth_auto_refresh": False, "auto_clear_cooldowns": False}
    )

    reply_body = b'{"id":"msg_ok","type":"message","content":[{"type":"text","text":"ok"}]}'

    class StubUpstream(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply_body)))
            self.end_headers()
            self.wfile.write(reply_body)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), StubUpstream)
    up_thread = threading.Thread(
        target=lambda: upstream.serve_forever(poll_interval=0.01), daemon=True
    )
    up_thread.start()

    # Pre-seed WAL monitor.db with a non-empty -wal file so any accidental monitor_db() call would stage it!
    mon_db = home / "monitor.db"
    proxy_monitor.Monitor(mon_db)
    wal_holder = sqlite3.connect(mon_db, isolation_level=None)
    wal_holder.execute("PRAGMA wal_autocheckpoint=0")
    wal_holder.execute(
        "INSERT INTO requests(timestamp, session_id, estimated_cost, model) VALUES (?, ?, ?, ?)",
        ("2026-12-25T00:00:00", "sess-live-wal", 1.0, "claude-sonnet-4-6"),
    )
    assert mon_db.with_name("monitor.db-wal").stat().st_size > 0

    proxy = ProxyServer(host="127.0.0.1", port=0)
    pool = proxy._connection_pool

    class LocalPool:
        def request(self, method: str, url: str, **kwargs: object):
            local = f"http://127.0.0.1:{upstream.server_port}{urlsplit(url).path}"
            return pool.request(method, local, **kwargs)

        @contextmanager
        def stream(self, method: str, url: str, **kwargs: object):
            local = f"http://127.0.0.1:{upstream.server_port}{urlsplit(url).path}"
            with pool.stream(method, local, **kwargs) as resp:
                yield resp

        def __getattr__(self, name: str):
            return getattr(pool, name)

    proxy._connection_pool = LocalPool()
    proxy.start(blocking=False)
    try:
        assert proxy.monitor is not None
        assert Path(proxy.monitor.db_path) == mon_db

        # Spy AFTER startup: handling requests MUST make 0 staging/re-probe calls!
        staged_calls: list[object] = []
        resolve_calls: list[object] = []
        real_staged = _paths._staged_sqlite_readonly
        real_resolve = _paths._resolve_monitor_db_for_write

        def spy_staged(*args: object, **kwargs: object):
            staged_calls.append(args)
            return real_staged(*args, **kwargs)

        def spy_resolve(*args: object, **kwargs: object):
            resolve_calls.append(args)
            return real_resolve(*args, **kwargs)

        monkeypatch.setattr(_paths, "_staged_sqlite_readonly", spy_staged)
        monkeypatch.setattr(_paths, "_resolve_monitor_db_for_write", spy_resolve)

        payload = json.dumps(
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hello world"}],
            }
        ).encode()
        headers = {
            "Content-Type": "application/json",
            "x-api-key": "test-key",
            "anthropic-version": "2023-06-01",
            "X-TokenPak-Session": "sess-live-wal",
        }
        conn = HTTPConnection("127.0.0.1", proxy.port, timeout=5)
        try:
            conn.request("POST", "/v1/messages", payload, headers)
            resp = conn.getresponse()
            body = resp.read()
        finally:
            conn.close()

        assert resp.status == 200, body
        assert staged_calls == [], f"per-request WAL staging occurred: {staged_calls}"
        assert resolve_calls == [], f"per-request monitor DB re-probe occurred: {resolve_calls}"
    finally:
        proxy.stop()
        wal_holder.close()
        upstream.shutdown()
        upstream.server_close()
        up_thread.join(timeout=2)
        with proxy_monitor._DB_LOCK:
            proxy_monitor._close_db_connection()

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import threading
import time
from pathlib import Path

import httpx
import pytest

from tokenpak.proxy import upstream_retry
from tokenpak.proxy.handlers.rate_limit import RateLimitBackoff
from tokenpak.proxy.upstream_retry import (
    UpstreamRetryPolicy,
    build_terminal_recovery_payload,
    extract_tip_plan_id,
    persist_failed_request_metadata,
    request_is_deterministic,
    response_has_truncated_json,
)


def _policy(max_attempts: int = 3) -> UpstreamRetryPolicy:
    return UpstreamRetryPolicy(
        max_attempts=max_attempts,
        backoff=RateLimitBackoff(base_wait=0.01, max_wait=60.0, jitter_factor=0.0),
    )


@pytest.mark.parametrize(
    ("error", "retried", "reason"),
    [
        (httpx.ConnectError, True, "ConnectError"),
        (httpx.ReadError, False, "outcome_unknown"),
    ],
)
def test_dropped_pre_stream_connection_retries_only_an_unsent_request(
    error, retried, reason
) -> None:
    policy = _policy(max_attempts=2)

    decision = policy.retry_for_exception(error("dropped"), 0, stream_started=False)

    assert decision.should_retry is retried
    assert decision.reason == reason


def test_dropped_mid_stream_connection_fails_visibly_with_recovery_status() -> None:
    policy = _policy(max_attempts=2)

    decision = policy.retry_for_exception(
        httpx.ReadError("upstream connection dropped mid-stream"),
        0,
        stream_started=True,
    )
    payload = build_terminal_recovery_payload(
        request_id="req-123",
        tip_plan_id="tip-456",
        error_type="upstream_stream_terminal_failure",
        message="stream already started",
        stream_started=True,
    )

    assert decision.should_retry is False
    assert decision.reason == "client_output_already_started"
    assert payload["error"]["request_id"] == "req-123"
    assert payload["error"]["tip_plan_id"] == "tip-456"
    assert payload["error"]["recovery_status"] == "terminally_failed"
    assert payload["error"]["stream_started"] is True


def test_non_streaming_retry_succeeds_before_response_bytes_are_sent() -> None:
    policy = _policy(max_attempts=3)
    calls = 0
    sleeps: list[float] = []
    result = None

    for attempt in range(policy.max_attempts):
        try:
            calls += 1
            if calls == 1:
                raise httpx.ConnectError("connection refused")
            result = b'{"ok": true}'
            break
        except policy.retryable_exceptions as exc:
            decision = policy.retry_for_exception(exc, attempt, stream_started=False)
            assert decision.should_retry is True
            sleeps.append(decision.delay_seconds)

    assert result == b'{"ok": true}'
    assert calls == 2
    assert sleeps == [0.01]


def test_429_honors_retry_after() -> None:
    policy = _policy(max_attempts=2)

    decision = policy.retry_for_response(
        429,
        {"Retry-After": "9"},
        0,
        stream_started=False,
    )

    assert decision.should_retry is True
    assert decision.delay_seconds == 9
    assert decision.reason == "http_429"


def test_deterministic_mode_never_retries() -> None:
    body = json.dumps(
        {"messages": [{"role": "user", "content": "[TIP: deterministic=on] run eval"}]}
    ).encode()
    policy = UpstreamRetryPolicy.from_env(
        body=body,
        headers={"Content-Type": "application/json"},
    )

    assert request_is_deterministic(body, {"Content-Type": "application/json"}) is True
    response_decision = policy.retry_for_response(
        429,
        {"Retry-After": "1"},
        0,
        stream_started=False,
    )
    assert response_decision.should_retry is False
    assert response_decision.reason == "deterministic_mode"
    assert (
        policy.retry_for_exception(
            httpx.ConnectTimeout("timeout"),
            0,
            stream_started=False,
        ).should_retry
        is False
    )


def test_truncated_upstream_json_is_retryable_before_output() -> None:
    assert response_has_truncated_json(
        200,
        {"Content-Type": "application/json"},
        b'{"message": "unterminated',
    )
    assert not response_has_truncated_json(
        400,
        {"Content-Type": "application/json"},
        b'{"message": "unterminated',
    )
    assert not response_has_truncated_json(
        200,
        {"Content-Type": "application/json", "Content-Encoding": "gzip"},
        b"\x1f\x8bcompressed",
    )


def test_extract_tip_plan_id_prefers_headers_then_body() -> None:
    assert extract_tip_plan_id({"X-TIP-Plan-ID": "from-header"}, b"{}", "req") == "from-header"
    assert (
        extract_tip_plan_id({}, b'{"metadata":{"tip_plan_id":"from-body"}}', "req") == "from-body"
    )
    assert extract_tip_plan_id({}, b"{}", "req") == "tip-plan-req"


_INVALID_RECOVERY_IDS = (
    "",
    ".",
    "..",
    "../outside",
    r"..\outside",
    "/outside",
    "nested/record",
    "record:extra",
    "record with spaces",
    "récord",
    "record\n",
    "a" * 129,
    "NUL.record",
)
_VALID_RECOVERY_IDS = ("abc123", "550e8400-e29b-41d4-a716-446655440000", "Req_1.2", "a" * 128)


@pytest.mark.parametrize("request_id", _INVALID_RECOVERY_IDS)
def test_recovery_request_id_rejects_invalid_names(request_id) -> None:
    assert not upstream_retry._valid_recovery_request_id(request_id)


@pytest.mark.parametrize("request_id", _VALID_RECOVERY_IDS)
def test_recovery_request_id_accepts_valid_names(request_id) -> None:
    assert upstream_retry._valid_recovery_request_id(request_id)


@pytest.mark.parametrize("request_id", _INVALID_RECOVERY_IDS)
def test_invalid_recovery_request_id_does_not_access_recovery_directory(
    tmp_path, monkeypatch, request_id
) -> None:
    recovery_dir = tmp_path / "recovery"
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(recovery_dir))

    def unexpected_directory_lookup():
        pytest.fail("Invalid request IDs must be rejected before looking up the directory")

    monkeypatch.setattr(upstream_retry, "_recovery_dir", unexpected_directory_lookup)
    assert (
        persist_failed_request_metadata(
            request_id=request_id,
            tip_plan_id="tip-1",
            target_url="https://example.test",
            method="POST",
            headers=None,
            body=None,
            stream_started=False,
            recovery_status="terminally_failed",
            error_type="ReadError",
            error_message="connection closed",
        )
        is None
    )
    assert not list(tmp_path.iterdir())


def test_recovery_record_must_resolve_inside_recovery_directory(tmp_path, monkeypatch) -> None:
    recovery_dir = tmp_path / "recovery"
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(recovery_dir))
    outside_path = tmp_path / "outside.json"
    path_type = type(tmp_path)
    resolve = path_type.resolve

    def resolve_record(path, *args, **kwargs):
        if path == recovery_dir / "abc123.json":
            return outside_path
        return resolve(path, *args, **kwargs)

    def unexpected_directory_preparation(path):
        pytest.fail("The record path must be checked before preparing the recovery directory")

    monkeypatch.setattr(path_type, "resolve", resolve_record)
    monkeypatch.setattr(upstream_retry, "_prepare_recovery_dir", unexpected_directory_preparation)
    assert (
        persist_failed_request_metadata(
            request_id="abc123",
            tip_plan_id="tip-1",
            target_url="https://example.test",
            method="POST",
            headers=None,
            body=None,
            stream_started=False,
            recovery_status="terminally_failed",
            error_type="ReadError",
            error_message="connection closed",
        )
        is None
    )
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="POSIX recovery record replacement")
def test_recovery_record_replacement_preserves_existing_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path))
    existing = tmp_path / "existing.json"
    existing.write_text("{}")
    record = tmp_path / "abc123.json"
    record.symlink_to(existing)

    def unexpected_direct_write(*args, **kwargs):
        pytest.fail("Recovery records must be written through a staging file")

    monkeypatch.setattr(type(record), "write_text", unexpected_direct_write)
    assert (
        persist_failed_request_metadata(
            request_id="abc123",
            tip_plan_id="tip-1",
            target_url="https://example.test",
            method="POST",
            headers=None,
            body=None,
            stream_started=False,
            recovery_status="terminally_failed",
            error_type="ReadError",
            error_message="connection closed",
        )
        == record
    )
    assert not record.is_symlink()
    assert json.loads(record.read_text())["request_id"] == "abc123"
    assert existing.read_text() == "{}"


@pytest.mark.parametrize("request_id", _VALID_RECOVERY_IDS)
def test_failed_request_metadata_persists_redacted_recovery_record(
    tmp_path, monkeypatch, request_id
) -> None:
    recovery_dir = tmp_path / "recovery"
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(recovery_dir))

    path = persist_failed_request_metadata(
        request_id=request_id,
        tip_plan_id="tip-1",
        target_url="https://api.example.test/v1/messages",
        method="POST",
        headers={"Authorization": "Bearer secret", "Content-Type": "application/json"},
        body=b'{"messages":[{"role":"user","content":"continue"}]}',
        stream_started=True,
        recovery_status="terminally_failed",
        error_type="ReadError",
        error_message="dropped",
    )

    assert path is not None
    assert recovery_dir.is_dir()
    assert path == recovery_dir / f"{request_id}.json"
    assert path.is_file()
    data = json.loads(path.read_text())
    assert "Authorization" not in data["headers"]
    assert data["headers"]["Content-Type"] == "application/json"
    assert data["continue_requires_visible_turn"] is True
    assert data["supports_hidden_replay"] is False
    assert "body_utf8" not in data
    assert data["body_sha256"]
    if os.name == "posix":
        assert recovery_dir.stat().st_mode & 0o777 == 0o700
        assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("enabled", [None, "", "0", "true", "yes", " 1 ", "2"])
def test_recovery_keeps_no_preview_or_echo_of_request(tmp_path, monkeypatch, enabled):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path))
    if enabled is None:
        monkeypatch.delenv("TOKENPAK_RETRY_PERSIST_BODY", raising=False)
    else:
        monkeypatch.setenv("TOKENPAK_RETRY_PERSIST_BODY", enabled)
    marker = "private-synthetic-request"
    body = marker.encode() * 300
    path = persist_failed_request_metadata(
        request_id="minimal",
        tip_plan_id=marker,
        target_url=f"https://example.test/{marker}",
        method="POST",
        headers={"X-Note": marker, "Content-Type": "application/json; " + marker},
        body=body,
        stream_started=True,
        recovery_status="terminally_failed",
        error_type="ReadError",
        error_message=marker,
    )
    assert path is not None
    assert marker not in path.read_text()
    data = json.loads(path.read_text())
    assert data["body_sha256"] == hashlib.sha256(body).hexdigest()
    assert data["body_bytes"] == len(body)
    assert "body_preview_utf8" not in data and "body_utf8" not in data
    assert data["supports_hidden_replay"] is False


def test_legacy_body_recording_flag_cannot_restore_request_text(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_RETRY_PERSIST_BODY", "1")

    path = persist_failed_request_metadata(
        request_id="req-body",
        tip_plan_id="tip-body",
        target_url="https://api.example.test/v1/messages",
        method="POST",
        headers={"Content-Type": "application/json"},
        body=b'{"messages":[{"role":"user","content":"continue"}]}',
        stream_started=False,
        recovery_status="terminally_failed",
        error_type="ReadError",
        error_message="dropped",
    )

    assert path is not None
    data = json.loads(path.read_text())
    assert "body_utf8" not in data and "body_preview_utf8" not in data
    assert '"messages"' not in path.read_text()


@pytest.mark.skipif(os.name != "nt", reason="requires Windows filesystem ACLs")
@pytest.mark.parametrize("configured", [False, True])
def test_windows_recovery_discards_broad_read_grants(
    tmp_path, monkeypatch, caplog, configured
) -> None:
    def powershell(script: str) -> None:
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$ErrorActionPreference = 'Stop'; " + script,
            ],
            check=True,
            cwd=tmp_path,
        )

    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    monkeypatch.delenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", raising=False)
    relative_dir = ".tpk/recovery/upstream"
    if configured:
        relative_dir = "configured"
        monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path / relative_dir))

    powershell("""
        $world = [System.Security.Principal.SecurityIdentifier]::new('S-1-1-0')
        $rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
            $world, 'ReadAndExecute', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        $acl = [System.IO.Directory]::GetAccessControl([Environment]::CurrentDirectory)
        $acl.SetAccessRuleProtection($true, $true)
        $acl.AddAccessRule($rule)
        [System.IO.Directory]::SetAccessControl([Environment]::CurrentDirectory, $acl)
    """)
    recovery_dir = tmp_path / relative_dir
    recovery_dir.mkdir(parents=True)
    path = recovery_dir / "req-acl.json"
    path.write_text(
        json.dumps(
            {
                "request_id": "req-acl",
                "supports_hidden_replay": False,
                "continue_requires_visible_turn": False,
                "recovery_status": "terminally_failed",
                "created_at": 1,
                "body_sha256": "",
                "body_preview_utf8": "",
            }
        )
    )
    powershell(f"""
        foreach ($path in @('{relative_dir}', '{relative_dir}/req-acl.json')) {{
            $acl = [System.IO.File]::GetAccessControl([System.IO.Path]::GetFullPath($path))
            $rules = $acl.GetAccessRules($false, $true,
                [System.Security.Principal.SecurityIdentifier])
            if (-not ($rules | Where-Object {{ $_.IdentityReference.Value -eq 'S-1-1-0' }})) {{
                throw 'Missing inherited Everyone access'
            }}
        }}
        $path = '{relative_dir}/req-acl.json'
        $world = [System.Security.Principal.SecurityIdentifier]::new('S-1-1-0')
        $rule = [System.Security.AccessControl.FileSystemAccessRule]::new($world, 'Read', 'Allow')
        $acl = [System.IO.File]::GetAccessControl([System.IO.Path]::GetFullPath($path))
        $acl.AddAccessRule($rule)
        [System.IO.File]::SetAccessControl([System.IO.Path]::GetFullPath($path), $acl)
    """)
    request = dict(
        request_id="req-acl",
        tip_plan_id="tip-acl",
        target_url="https://api.example.test",
        method="POST",
        headers=None,
        body=None,
        stream_started=False,
        recovery_status="terminally_failed",
        error_type="ReadError",
        error_message="dropped",
    )
    original = path.read_bytes()
    identity = path.stat()
    assert persist_failed_request_metadata(**request) is None
    assert "Could not publish recovery record" in caplog.text
    assert path.read_bytes() == original
    assert os.path.samestat(identity, path.stat())
    assert json.loads(path.read_text())["request_id"] == "req-acl"
    powershell(f"""
        $writer = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        foreach ($path in @('{relative_dir}', '{relative_dir}/req-acl.json')) {{
            $acl = [System.IO.File]::GetAccessControl([System.IO.Path]::GetFullPath($path))
            $rules = $acl.GetAccessRules($true, $true,
                [System.Security.Principal.SecurityIdentifier])
            if (-not $acl.AreAccessRulesProtected -or ($rules | Where-Object {{
                $_.IsInherited -or $_.IdentityReference.Value -notin @($writer, 'S-1-5-18', 'S-1-5-32-544')
            }})) {{
                throw 'Recovery path still permits broad access'
            }}
        }}
    """)
    set_acl = upstream_retry._set_windows_recovery_acl

    def deny_staging_acl(target, sddl, *, directory=False):
        if directory or target == path:
            return set_acl(target, sddl, directory=directory)
        assert target.stat().st_size == 0
        raise PermissionError("synthetic ACL failure")

    monkeypatch.setattr(upstream_retry, "_set_windows_recovery_acl", deny_staging_acl)
    assert persist_failed_request_metadata(**(request | {"request_id": "req-new"})) is None
    assert "Could not protect staged recovery record" in caplog.text
    assert path.read_bytes() == original
    assert list(recovery_dir.iterdir()) == [path]
    assert persist_failed_request_metadata(**(request | {"request_id": "../outside"})) is None
    assert not recovery_dir.with_name("outside.json").exists()
    assert "Could not validate recovery record name" in caplog.text
    assert "../outside" not in caplog.text


def test_high_concurrency_sends_queue_and_bound_correctly(monkeypatch) -> None:
    from tokenpak.proxy import server as proxy_server

    monkeypatch.setattr(proxy_server, "_UPSTREAM_CONCURRENCY", 1)
    proxy_server._upstream_semaphores.clear()
    proxy_server._upstream_inflight.clear()
    sem = proxy_server._get_upstream_semaphore("openai", "session-a")

    assert sem.acquire(timeout=0)
    events: list[object] = []

    def waiter() -> None:
        events.append("waiting")
        acquired = sem.acquire(timeout=0.5)
        events.append(acquired)
        if acquired:
            sem.release()

    thread = threading.Thread(target=waiter)
    thread.start()
    time.sleep(0.05)
    assert events == ["waiting"]

    sem.release()
    thread.join(timeout=1)
    assert events == ["waiting", True]


def test_max_upstream_retries_compat_alias() -> None:
    """The deprecated server-module alias stays importable and sane.

    MAX_UPSTREAM_RETRIES is retained for import compatibility only; it is
    non-authoritative (retry behavior comes from UpstreamRetryPolicy's own
    read of TOKENPAK_UPSTREAM_RETRIES). This pin keeps the alias from being
    dropped again outside an explicit major/minor API decision.
    """
    from tokenpak.proxy.server import MAX_UPSTREAM_RETRIES

    assert isinstance(MAX_UPSTREAM_RETRIES, int)
    assert MAX_UPSTREAM_RETRIES >= 1


def _persist_windows_fixture(request_id="new-record"):
    return persist_failed_request_metadata(
        request_id=request_id,
        tip_plan_id="fixture",
        target_url="https://example.test",
        method="POST",
        headers=None,
        body=b"synthetic private preview",
        stream_started=False,
        recovery_status="terminally_failed",
        error_type="ReadError",
        error_message="fixture",
    )


@pytest.fixture
def windows_acl(tmp_path):
    def run(script):
        return subprocess.check_output(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$ErrorActionPreference = 'Stop'; "
                "function acl($path) { [System.IO.File]::GetAccessControl("
                "[System.IO.Path]::GetFullPath($path)) }; " + script,
            ],
            cwd=tmp_path,
            text=True,
        ).strip()

    return run


@pytest.mark.skipif(os.name != "nt", reason="requires Windows filesystem ACLs")
def test_windows_protects_existing_recognized_records(tmp_path, monkeypatch, windows_acl):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path))
    record_bytes = _persist_windows_fixture("old-record").read_bytes()
    recovery = tmp_path / "legacy"
    recovery.mkdir()
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(recovery))
    original = recovery / "old-record.json"
    unrelated = recovery / "unrelated.json"
    unrelated.write_text('{"request_id": "unrelated"}')
    windows_acl("""
        $world = [System.Security.Principal.SecurityIdentifier]::new('S-1-1-0')
        $rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
            $world, 'ReadAndExecute', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        $path = [System.IO.Path]::GetFullPath("legacy")
        $acl = [System.IO.Directory]::GetAccessControl($path)
        $acl.AddAccessRule($rule)
        [System.IO.Directory]::SetAccessControl($path, $acl)
    """)
    original.write_bytes(record_bytes)
    assert (
        windows_acl("""
        (acl legacy/old-record.json).GetAccessRules(
            $false, $true, [System.Security.Principal.SecurityIdentifier]
        ).IdentityReference.Value -contains 'S-1-1-0'
    """)
        == "True"
    )
    unrelated_acl = windows_acl("(acl legacy/unrelated.json).Sddl")
    assert _persist_windows_fixture() is not None
    assert windows_acl("(acl legacy/old-record.json).AreAccessRulesProtected") == "True"
    assert ";;;WD)" not in windows_acl("(acl legacy/old-record.json).Sddl")
    assert original.read_bytes() == record_bytes
    assert unrelated.read_text() == '{"request_id": "unrelated"}'
    assert windows_acl("(acl legacy/unrelated.json).Sddl") == unrelated_acl
    assert _persist_windows_fixture("unrelated") is None
    assert unrelated.read_text() == '{"request_id": "unrelated"}'
    assert windows_acl("(acl legacy/unrelated.json).Sddl") == unrelated_acl


@pytest.mark.skipif(os.name != "nt", reason="requires Windows directory junctions")
@pytest.mark.parametrize("parent_junction", [False, True])
def test_windows_rejects_configured_junction(tmp_path, monkeypatch, windows_acl, parent_junction):
    target = tmp_path / "target"
    target.mkdir()
    junction = tmp_path / "junction"
    subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", "junction", "target"], cwd=tmp_path, check=True
    )
    snapshot = "(acl target).Sddl; icacls.exe junction /L"
    try:
        before = windows_acl(snapshot)
        configured = junction / "nested" / "recovery" if parent_junction else junction
        monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(configured))
        assert _persist_windows_fixture() is None
        assert list(target.iterdir()) == []
        assert windows_acl(snapshot) == before
        assert junction.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    finally:
        junction.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="requires Windows filesystem ACLs")
@pytest.mark.parametrize(
    "operation", ["protect recovery directory", "protect staged recovery record"]
)
def test_windows_logs_failed_recovery_write(tmp_path, monkeypatch, caplog, operation):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path))
    set_acl = upstream_retry._set_windows_recovery_acl

    def deny_acl(target, sddl, *, directory=False):
        if target == tmp_path and operation == "protect staged recovery record":
            return set_acl(target, sddl, directory=directory)
        if target != tmp_path:
            assert target.stat().st_size == 0
        raise PermissionError("synthetic private preview")

    monkeypatch.setattr(upstream_retry, "_set_windows_recovery_acl", deny_acl)
    assert _persist_windows_fixture() is None
    assert not list(tmp_path.iterdir())
    assert operation in caplog.text
    assert "synthetic private preview" not in caplog.text


@pytest.mark.skipif(os.name != "nt", reason="requires Windows hard links")
@pytest.mark.parametrize("alias_is_destination", [False, True])
def test_windows_does_not_modify_hardlinked_record(
    tmp_path, monkeypatch, windows_acl, alias_is_destination
):
    recovery = tmp_path / "recovery"
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path))
    request_id = "new-record" if alias_is_destination else "old-record"
    target = _persist_windows_fixture(request_id)
    windows_acl(f"""
        $world = [System.Security.Principal.SecurityIdentifier]::new('S-1-1-0')
        $rule = [System.Security.AccessControl.FileSystemAccessRule]::new($world, 'Read', 'Allow')
        $acl = acl {target.name}
        $acl.AddAccessRule($rule)
        [System.IO.File]::SetAccessControl([System.IO.Path]::GetFullPath('{target.name}'), $acl)
    """)
    before = target.read_bytes(), windows_acl(f"(acl {target.name}).Sddl")
    recovery.mkdir()
    alias = recovery / target.name
    os.link(target, alias)
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(recovery))
    result = _persist_windows_fixture()
    assert (result is None) == alias_is_destination
    assert alias.samefile(target)
    assert (target.read_bytes(), windows_acl(f"(acl {target.name}).Sddl")) == before


@pytest.mark.skipif(os.name != "nt", reason="requires Windows no-replace rename semantics")
def test_windows_publication_preserves_file_created_at_boundary(
    tmp_path, monkeypatch, windows_acl, caplog
):
    recovery = tmp_path / "recovery"
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(recovery))
    prior = _persist_windows_fixture("prior-record")
    prior_state = prior.stat(), prior.read_bytes()
    prior_acl = windows_acl("(acl recovery/prior-record.json).Sddl")
    directory_acl = windows_acl("(acl recovery).Sddl")
    fixture = tmp_path / "unrelated.json"
    fixture.write_bytes(b"unrelated file")
    # Keep the fixture's ACL independent of inheritance at its temporary location.
    windows_acl("""
        $acl = acl unrelated.json
        $acl.SetAccessRuleProtection($true, $true)
        [System.IO.File]::SetAccessControl([System.IO.Path]::GetFullPath('unrelated.json'), $acl)
    """)
    fixture_state = fixture.stat(), fixture.read_bytes()
    fixture_acl = windows_acl("(acl unrelated.json).Sddl")
    destination = recovery / "new-record.json"
    rename = Path.rename

    def publish_with_occupied_destination(staged, target):
        assert target == destination
        assert staged.is_file()
        assert not destination.exists()
        rename(fixture, destination)
        return rename(staged, target)

    monkeypatch.setattr(Path, "rename", publish_with_occupied_destination)
    assert _persist_windows_fixture() is None
    assert os.path.samestat(fixture_state[0], destination.stat())
    assert destination.read_bytes() == fixture_state[1]
    assert windows_acl("(acl recovery/new-record.json).Sddl") == fixture_acl
    assert os.path.samestat(prior_state[0], prior.stat())
    assert prior.read_bytes() == prior_state[1]
    assert windows_acl("(acl recovery/prior-record.json).Sddl") == prior_acl
    assert windows_acl("(acl recovery).Sddl") == directory_acl
    assert set(recovery.iterdir()) == {prior, destination}
    assert [message for message in caplog.messages if "recovery" in message] == [
        "Could not publish recovery record"
    ]

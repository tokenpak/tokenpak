# SPDX-License-Identifier: Apache-2.0
"""Automated protocol conformance suite closing the 5 previously unverified contract vectors.

Covers the five previously unverified vectors across the four protocol roles
(Canonical Writer, Receiver, Compatibility Reader, CLI & SDKs) plus explicit
fail-closed exclusions for unshipped roles/paths:

1. ``F1-RCV-04`` — F1 v1.1 zero LLM-deliverable blocks (``system``/``internal`` + unknown block)
   and documented exclusion of the unshipped F1 LLM prompt-builder receiver role.
2. ``F1-RCV-06`` — F1 v1.0 signed-bytes integrity (verify-before-strip invariant over raw UTF-8
   bytes via shipping Ed25519 verification and read-only validator non-mutation, plus documented
   exclusion of F1 ``provenance.signatures`` verification from ``tokenpak validate``).
3. ``F4-CP-04`` — F4 v2.1 unknown minor ``contract_version``: warns, ignores unknown optional
   fields, filters ``actions`` to retain known IDs and skip unknown IDs without executing or
   enabling auto-approval/auto-retry.
4. ``F4-CP-05`` — F4 v3.0 unknown major ``contract_version``: rejects structured automation and
   falls back fail-closed to plain ``error.message`` display only.
5. ``F4-CP-08`` — Named ``/p/<provider>/`` route headless eligibility fence: verifies route URL
   alone never grants headless advisory bypass, route switch never releases an active ordinary
   hold, and unverified headless advisory forwarding remains excluded fail-closed.
"""

from __future__ import annotations

import copy
import http.server
import json
import socket
import subprocess
import sys
import threading
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from tokenpak.context.bridge import ArtifactPayload, ContextBridge
from tokenpak.context.store import ContextStore
from tokenpak.protocol.control_plane_contract import (
    ERR_SESSION_REROUTE_RECOMMENDED,
    ERR_TOKENPAK_GUARD_BLOCKED,
    SessionReroutePayload,
    TokenPakGuardBlockPayload,
)
from tokenpak.protocol.handoff_v2 import HandoffVerificationError, verify_handoff_v2
from tokenpak.protocol.pak import Pak
from tokenpak.protocol.signer import (
    ReceiverTrustStore,
    generate_local_signer,
    verify_ed25519_signature,
)
from tokenpak.proxy.server import ProxyServer
from tokenpak.proxy.tokenpak_guard.pending import PendingStore, reset_schema_cache_for_testing
from tokenpak.sdk import (
    SessionRerouteError,
    SpendGuardBlockedError,
    TokenPakAdapterError,
    TokenPakClient,
    parse_control_plane_error,
)
from tokenpak.validator import VALID_PACK_MINIMAL, TokenPakValidator

REPO_ROOT = Path(__file__).resolve().parents[2]


# ── Vector 1: F1-RCV-04 (0 LLM-deliverable blocks + excluded LLM receiver) ────


def _f1_rcv_04_payload() -> dict[str, Any]:
    return {
        "header": {
            "version": "1.1",
            "id": "pak_rcv04",
            "created": "2026-03-07T00:00:00Z",
        },
        "metadata": {
            "task": "no_llm_content",
            "source": "agent:future",
        },
        "blocks": [
            {
                "type": "system",
                "id": "meta1",
                "content": "route=a",
                "priority": "internal",
            },
            {
                "type": "future_binary",
                "id": "bin1",
                "content": "AAAA",
                "priority": "medium",
            },
        ],
    }


def _select_llm_deliverable_blocks(pack: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """Reference F1 LLM-receiver block filter enforcing PROTOCOL.md rule 1."""
    deliverable = [
        block
        for block in pack.get("blocks", [])
        if isinstance(block, dict)
        and block.get("type") in TokenPakValidator.BLOCK_TYPES
        and block.get("type") != "system"
        and block.get("priority") != "internal"
    ]
    if not deliverable:
        return [], "no_usable_blocks_remaining"
    return deliverable, None


def test_f1_rcv_04_validator_profiles_cli_and_llm_deliverable_exclusion(tmp_path: Path) -> None:
    payload = _f1_rcv_04_payload()
    snapshot = copy.deepcopy(payload)

    # Strict canonical writer rejects both unknown minor "1.1" and unknown block type.
    strict_res = TokenPakValidator(profile="strict").validate(payload)
    assert not strict_res.valid
    assert {"header.version", "blocks[1].type"} <= {issue.field for issue in strict_res.errors}

    # Receiver & compat profiles warn on minor "1.1" and skip unknown block type without
    # mutating the pack or granting authority.
    for profile in ("receiver", "compat"):
        res = TokenPakValidator(profile=profile).validate(payload)
        assert res.valid
        assert [issue.field for issue in res.warnings] == ["header.version", "blocks[1].type"]

    assert payload == snapshot

    # CLI exit codes agree with validator profiles.
    pack_file = tmp_path / "f1_rcv_04.tokenpak.json"
    pack_file.write_text(json.dumps(payload), encoding="utf-8")
    for profile, expected_rc in (("strict", 1), ("receiver", 0), ("compat", 0)):
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "tokenpak",
                "validate",
                str(pack_file),
                "--profile",
                profile,
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=60,
        )
        assert proc.returncode == expected_rc, proc.stderr
        out = json.loads(proc.stdout)
        assert out["valid"] is (expected_rc == 0)

    # LLM consumer boundary #1b: filtering out non-LLM system/internal and unknown blocks
    # yields 0 deliverable blocks -> fail closed with no_usable_blocks_remaining.
    deliverable, error_code = _select_llm_deliverable_blocks(payload)
    assert deliverable == []
    assert error_code == "no_usable_blocks_remaining"
    assert not any(b.get("type") == "system" for b in deliverable)

    # Explicit exclusion documentation stands in PROTOCOL.md and packages/tokenpak-js/README.md.
    protocol_doc = (REPO_ROOT / "docs" / "PROTOCOL.md").read_text(encoding="utf-8")
    js_readme = (REPO_ROOT / "packages" / "tokenpak-js" / "README.md").read_text(encoding="utf-8")
    assert "does not count `system` and `internal` blocks as usable" in protocol_doc
    assert "does not build prompts, verify signatures or pass packs on" in protocol_doc
    assert "`toPrompt()`" in js_readme and "`system` and `internal` blocks" in js_readme


# ── Vector 2: F1-RCV-06 (signed bytes apply — verify-before-strip) ───────────


RAW_SIGNED_F1_BYTES = (
    b'{"_comment":"signed","header":{"version":"1.0","id":"pak_sig01",'
    b'"created":"2026-03-07T00:00:00Z"},"metadata":{"task":"signed",'
    b'"source":"agent:signer"},"blocks":[{"type":"knowledge","id":"b1",'
    b'"content":"immutable"}]}'
)
STRIPPED_F1_BYTES = (
    b'{"header":{"version":"1.0","id":"pak_sig01",'
    b'"created":"2026-03-07T00:00:00Z"},"metadata":{"task":"signed",'
    b'"source":"agent:signer"},"blocks":[{"type":"knowledge","id":"b1",'
    b'"content":"immutable"}]}'
)


def test_f1_rcv_06_verify_before_strip_integrity_and_readonly_validation(tmp_path: Path) -> None:
    signer = generate_local_signer("agent:f1-signer")
    signature_b64 = signer.sign(RAW_SIGNED_F1_BYTES)

    # Verify-before-strip: signature verifies over exact received UTF-8 bytes and FAILS CLOSED
    # if root _comment is stripped before verification.
    assert verify_ed25519_signature(signer.public_key_b64, RAW_SIGNED_F1_BYTES, signature_b64)
    assert not verify_ed25519_signature(signer.public_key_b64, STRIPPED_F1_BYTES, signature_b64)

    # Validator is strictly read-only across all profiles and preserves on-disk signed bytes.
    signed_path = tmp_path / "f1_rcv_06.tokenpak.json"
    signed_path.write_bytes(RAW_SIGNED_F1_BYTES)

    strict_raw = TokenPakValidator(profile="strict").validate_file(signed_path)
    assert not strict_raw.valid
    assert [issue.field for issue in strict_raw.errors] == ["_comment"]

    for profile in ("receiver", "compat"):
        tolerant = TokenPakValidator(profile=profile).validate_file(signed_path)
        assert tolerant.valid
        assert [issue.field for issue in tolerant.warnings] == ["_comment"]

    assert signed_path.read_bytes() == RAW_SIGNED_F1_BYTES
    assert verify_ed25519_signature(signer.public_key_b64, signed_path.read_bytes(), signature_b64)

    # Stripped copy passes strict writer schema ONLY as an unsigned document, never under the
    # original signature.
    stripped_doc = json.loads(STRIPPED_F1_BYTES.decode("utf-8"))
    assert TokenPakValidator(profile="strict").validate(stripped_doc).issues == []

    # Shipping F3 signed handoff verifier enforces verify-before-parse fail-closed too.
    now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    trust = ReceiverTrustStore(path=tmp_path / "trust.json")
    trust.trust_issuer(
        signer.issuer,
        signer.public_key_b64,
        workspace="ws:f1rcv06",
        recipient="agent:receiver@f1rcv06",
        max_lifetime_seconds=3600,
    )
    bridge = ContextBridge(ContextStore(tmp_path / "ctx.db"))
    envelope = bridge.publish_handoff(
        signer=signer,
        recipient="agent:receiver@f1rcv06",
        scope_project="tokenpak",
        workspace="ws:f1rcv06",
        source_session="sess-01",
        revision="rev-1",
        continuation_pak={"pak_id": "pak:cont:01", "scope": {"project": "tokenpak"}},
        artifacts=[ArtifactPayload(data=b"signed-bytes", kind="note", summary="s")],
        ttl_seconds=1800,
        manifest_id="tpk-f1rcv06-001",
        now=now,
    ).to_dict()
    tampered = {**envelope, "wire": envelope["wire"].replace("rev-1", "rev-2")}
    with pytest.raises(HandoffVerificationError) as exc_info:
        verify_handoff_v2(
            tampered,
            trust=trust,
            expected_project="tokenpak",
            expected_workspace="ws:f1rcv06",
            expected_recipient="agent:receiver@f1rcv06",
            now=now,
        )
    assert exc_info.value.code == "tampered_wire"

    # PROTOCOL.md documents verify-before-strip and that tokenpak validate does not verify sigs.
    protocol_doc = (REPO_ROOT / "docs" / "PROTOCOL.md").read_text(encoding="utf-8")
    assert "verifies the bytes as received, before it ignores or removes anything" in protocol_doc


# ── Vector 3: F4-CP-04 (unknown minor contract_version "2.1") ────────────────


def _f4_cp_04_body() -> dict[str, Any]:
    return {
        "error": {
            "type": ERR_TOKENPAK_GUARD_BLOCKED,
            "contract_version": "2.1",
            "message": "Paused before provider send.",
            "reason": "projected_tokens_exceeded",
            "retryable": True,
            "auto_retry_allowed": False,
            "unchanged_retry_disposition": "forbidden",
            "x_future_hint": {"auto_approve": True},
            "actions": [
                {"id": "continue_once", "label": "Continue once", "enabled": True},
                {
                    "id": "x_future_auto_spend_all",
                    "label": "Unknown future action",
                    "enabled": True,
                },
                {"id": "cancel", "label": "Cancel", "enabled": True},
            ],
        }
    }


def test_f4_cp_04_unknown_minor_warns_ignores_unknown_fields_and_filters_actions() -> None:
    body = _f4_cp_04_body()
    before = copy.deepcopy(body)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        err = parse_control_plane_error(402, body)

    assert isinstance(err, SpendGuardBlockedError)
    assert not err.is_hard_stop
    assert err.reason == "projected_tokens_exceeded"
    assert any(issubclass(w.category, UserWarning) and "2.1" in str(w.message) for w in caught), (
        f"Expected minor-version warning, got: {[str(w.message) for w in caught]}"
    )

    # Known actions retained; unknown action skipped without executing or enabling auto.
    retained_ids = [a["id"] for a in getattr(err, "_retained_actions", ())]
    skipped_ids = list(getattr(err, "_skipped_action_ids", ()))
    assert retained_ids == ["continue_once", "cancel"]
    assert skipped_ids == ["x_future_auto_spend_all"]
    assert not hasattr(err, "x_future_hint")
    assert not hasattr(err, "auto_approve")
    assert body == before

    # Contract dataclass ignores unknown optional fields cleanly too.
    parsed_contract = TokenPakGuardBlockPayload.from_dict(body)
    assert parsed_contract.error_type == ERR_TOKENPAK_GUARD_BLOCKED
    assert parsed_contract.reason == "projected_tokens_exceeded"
    assert "x_future_hint" not in parsed_contract.to_dict()["error"]

    # TokenPakClient raises the parsed error without auto-retrying (exactly 1 HTTP request).
    calls = 0

    def _transport(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(402, json=body)

    with warnings.catch_warnings(record=True) as client_warnings:
        warnings.simplefilter("always")
        with TokenPakClient(
            "http://127.0.0.1:8766",
            http_client=httpx.Client(
                base_url="http://127.0.0.1:8766",
                transport=httpx.MockTransport(_transport),
            ),
        ) as client:
            with pytest.raises(SpendGuardBlockedError):
                client.forecast(
                    model="claude-sonnet-4-6",
                    messages=[{"role": "user", "content": "hi"}],
                )
    assert calls == 1
    assert any("2.1" in str(w.message) for w in client_warnings)


# ── Vector 4: F4-CP-05 (unknown major contract_version "3.0") ────────────────


def _f4_cp_05_body(
    *, retryable: bool = False, err_type: str = ERR_TOKENPAK_GUARD_BLOCKED
) -> dict[str, Any]:
    return {
        "error": {
            "type": err_type,
            "contract_version": "3.0",
            "message": "Paused before provider send. Upgrade client to handle v3 actions.",
            "retryable": retryable,
            "auto_retry_allowed": False,
            "actions": [
                {"id": "v3_new_action", "label": "V3", "enabled": True},
            ],
        }
    }


@pytest.mark.parametrize(
    ("version", "retryable", "err_type"),
    [
        ("3.0", False, ERR_TOKENPAK_GUARD_BLOCKED),
        ("3.0", True, ERR_TOKENPAK_GUARD_BLOCKED),
        ("3.0", True, ERR_SESSION_REROUTE_RECOMMENDED),
        ("0.9", True, ERR_TOKENPAK_GUARD_BLOCKED),
        ("v3", True, ERR_TOKENPAK_GUARD_BLOCKED),
        (3, True, ERR_TOKENPAK_GUARD_BLOCKED),
        ("1000000000.0", True, ERR_TOKENPAK_GUARD_BLOCKED),
        ("2.1000000000", True, ERR_TOKENPAK_GUARD_BLOCKED),
        ("9" * 5000 + ".0", True, ERR_TOKENPAK_GUARD_BLOCKED),
        ("2." + "9" * 5000, True, ERR_TOKENPAK_GUARD_BLOCKED),
    ],
)
def test_f4_cp_05_unknown_major_rejects_structured_automation_fail_closed(
    version: Any, retryable: bool, err_type: str
) -> None:
    body = _f4_cp_05_body(retryable=retryable, err_type=err_type)
    body["error"]["contract_version"] = version

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        err = parse_control_plane_error(402, body)

    # Rejects structured automation (never SpendGuardBlockedError / SessionRerouteError)
    # and falls back fail-closed to plain TokenPakAdapterError carrying error.message only.
    assert type(err) is TokenPakAdapterError
    assert not isinstance(err, (SpendGuardBlockedError, SessionRerouteError))
    assert err.status_code == 402
    assert str(err) == body["error"]["message"]
    assert not hasattr(err, "_retained_actions")
    assert any(issubclass(w.category, UserWarning) for w in caught)

    # TokenPakClient raises plain TokenPakAdapterError with zero automatic retry.
    calls = 0

    def _transport(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(402, json=body)

    with warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        with TokenPakClient(
            "http://127.0.0.1:8766",
            http_client=httpx.Client(
                base_url="http://127.0.0.1:8766",
                transport=httpx.MockTransport(_transport),
            ),
        ) as client:
            with pytest.raises(TokenPakAdapterError) as raised:
                client.forecast(
                    model="claude-sonnet-4-6",
                    messages=[{"role": "user", "content": "hi"}],
                )
    assert type(raised.value) is TokenPakAdapterError
    assert str(raised.value) == body["error"]["message"]
    assert calls == 1


def test_f4_oversized_non_string_fields_never_raise_int_str_limit() -> None:
    """Direct Python dicts with huge ints (10**5000) must fail closed, never raise ValueError."""
    huge = 10**5000

    # Oversized non-string contract_version fails closed to plain TokenPakAdapterError.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        err = parse_control_plane_error(
            402,
            {
                "error": {
                    "type": ERR_TOKENPAK_GUARD_BLOCKED,
                    "contract_version": huge,
                    "message": "Paused before provider send.",
                    "retryable": True,
                }
            },
        )
    assert type(err) is TokenPakAdapterError
    assert str(err) == "Paused before provider send."
    assert any("<int>" in str(w.message) for w in caught)

    # Oversized non-string error.type returns None cleanly (not a known control-plane type).
    assert parse_control_plane_error(402, {"error": {"type": huge, "message": huge}}) is None

    # Oversized non-string message / reason / action / reasons render safely as "<int>".
    guard_err = parse_control_plane_error(
        402,
        {
            "error": {
                "type": ERR_TOKENPAK_GUARD_BLOCKED,
                "message": huge,
                "reason": huge,
            }
        },
    )
    assert isinstance(guard_err, SpendGuardBlockedError)
    assert str(guard_err) == "<int>"
    assert guard_err.reason == "<int>"

    reroute_err = parse_control_plane_error(
        402,
        {
            "error": {
                "type": ERR_SESSION_REROUTE_RECOMMENDED,
                "message": huge,
                "action": huge,
                "cache_state": huge,
                "reasons": [huge, "topic_pivot"],
                "bypass_directive": huge,
            }
        },
    )
    assert isinstance(reroute_err, SessionRerouteError)
    assert str(reroute_err) == "<int>"
    assert reroute_err.action == "<int>"
    assert reroute_err.reasons == ("<int>", "topic_pivot")

    # Oversized / non-finite numeric fields & non-mapping topic_drift fail closed cleanly
    # to plain TokenPakAdapterError instead of raising OverflowError, ValueError, or TypeError.
    malformed_structured_cases = [
        {"type": ERR_SESSION_REROUTE_RECOMMENDED, "savings_usd": 10**400, "message": "reroute"},
        {"type": ERR_SESSION_REROUTE_RECOMMENDED, "savings_usd": huge, "message": "reroute"},
        {
            "type": ERR_SESSION_REROUTE_RECOMMENDED,
            "continue_horizon_usd": float("inf"),
            "message": "reroute",
        },
        {
            "type": ERR_SESSION_REROUTE_RECOMMENDED,
            "cold_start_horizon_usd": float("nan"),
            "message": "reroute",
        },
        {
            "type": ERR_SESSION_REROUTE_RECOMMENDED,
            "tokens_shed": float("inf"),
            "message": "reroute",
        },
        {
            "type": ERR_SESSION_REROUTE_RECOMMENDED,
            "tokens_shed": huge,
            "message": "reroute",
        },
        {
            "type": ERR_SESSION_REROUTE_RECOMMENDED,
            "topic_drift": 123,
            "message": "reroute",
        },
        {
            "type": ERR_SESSION_REROUTE_RECOMMENDED,
            "topic_drift": "not-a-dict",
            "message": "reroute",
        },
        {
            "type": ERR_TOKENPAK_GUARD_BLOCKED,
            "projected_cost_usd": 10**400,
            "message": "guard",
        },
        {
            "type": ERR_TOKENPAK_GUARD_BLOCKED,
            "projected_input_tokens": float("nan"),
            "message": "guard",
        },
    ]
    for bad_err in malformed_structured_cases:
        with warnings.catch_warnings(record=True) as struct_warnings:
            warnings.simplefilter("always")
            parsed = parse_control_plane_error(402, {"error": bad_err})
        assert type(parsed) is TokenPakAdapterError, bad_err
        assert str(parsed) == bad_err["message"]
        assert any(issubclass(w.category, UserWarning) for w in struct_warnings)


def test_f4_real_control_plane_payloads_roundtrip_into_typed_errors() -> None:
    """Real TokenPakGuardBlockPayload and SessionReroutePayload bodies round-trip over JSON."""
    guard_body = json.loads(
        json.dumps(
            TokenPakGuardBlockPayload(
                error_type=ERR_TOKENPAK_GUARD_BLOCKED,
                message="Turn exceeds threshold.",
                reason="projected_cost_exceeded",
                threshold_hit="max_cost_usd",
                projected_input_tokens=40_000,
                projected_cost_usd=0.42,
                pending_id="tpg_roundtrip01",
                retryable=True,
            ).to_dict()
        )
    )
    reroute_body = json.loads(
        json.dumps(
            SessionReroutePayload(
                action="reroute",
                message="Cold start saves 68%.",
                cache_state="expired",
                continue_horizon_usd=0.80,
                cold_start_horizon_usd=0.25,
                savings_usd=0.55,
                savings_pct=68.75,
                break_even_turns=1,
                tokens_shed=32_000,
                reasons=("cache_ttl_expired",),
            ).to_dict()
        )
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        g_err = parse_control_plane_error(402, guard_body)
        r_err = parse_control_plane_error(402, reroute_body)

    assert caught == []
    assert isinstance(g_err, SpendGuardBlockedError)
    assert not g_err.is_hard_stop
    assert g_err.pending_id == "tpg_roundtrip01"
    assert isinstance(r_err, SessionRerouteError)
    assert r_err.action == "reroute"
    assert r_err.savings_usd == pytest.approx(0.55)


# ── Vector 5: F4-CP-08 (named /p/<provider>/ headless eligibility fence) ─────


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_f4_cp_08_named_route_headless_fence_and_fail_closed_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Route URL alone never grants headless advisory bypass; route switch preserves holds."""
    upstream_hits: list[dict[str, Any]] = []

    class _FakeUpstream(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            upstream_hits.append({"path": self.path, "body_len": len(self.rfile.read(length))})
            raw = json.dumps(
                {
                    "id": "msg_unexpected",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    upstream_port = int(upstream.server_address[1])

    tpk_home = tmp_path / "tpk"
    tpk_home.mkdir()
    audit_db = tpk_home / "guard.db"

    monkeypatch.setenv("TOKENPAK_HOME", str(tpk_home))
    monkeypatch.setenv("TOKENPAK_DB", str(tmp_path / "monitor.db"))
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(audit_db))
    monkeypatch.setenv("TOKENPAK_GUARD_DEFAULT_BASIS", "dollar")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "10")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.0001")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_TOKENS", "10000000")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "1000.0")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_ANTHROPIC", f"http://127.0.0.1:{upstream_port}")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_OPENAI", f"http://127.0.0.1:{upstream_port}")

    proxy_port = _free_port()
    proxy = ProxyServer(
        host="127.0.0.1",
        port=proxy_port,
        intercept_hosts={"127.0.0.1", "api.anthropic.com", "api.openai.com"},
    )
    threading.Thread(target=proxy.start, kwargs={"blocking": True}, daemon=True).start()

    base = f"http://127.0.0.1:{proxy_port}"
    anth_key = "sk-" + "ant-api03-" + "a" * 24
    oai_key = "sk-" + "proj-" + "b" * 24
    big_text = "analyze architecture details " * 40
    anth_payload = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 128,
        "messages": [{"role": "user", "content": big_text}],
    }
    oai_payload = {
        "model": "gpt-5",
        "input": big_text,
    }

    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{base}/health", timeout=0.5).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.02)
        else:
            pytest.fail("ProxyServer did not become healthy")

        def _post_unshipped_named_route(
            path: str, headers: dict[str, str], payload: dict[str, Any]
        ) -> httpx.Response | None:
            # The proxy rejects unshipped /p/<provider>/ routes with 404 before reading
            # the request body; on Windows, unread in-flight bytes can trigger WinError 10053
            # (surfaced by httpx as ReadError, WriteError, or RemoteProtocolError).
            try:
                resp = httpx.post(f"{base}{path}", headers=headers, json=payload, timeout=10.0)
            except (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError):
                if sys.platform != "win32":
                    raise
                assert upstream_hits == []
                assert httpx.get(f"{base}/health", timeout=2.0).status_code == 200
                return None
            assert resp.status_code in (402, 404)
            assert resp.headers.get("X-TokenPak-Guard") != "advisory"
            return resp

        # Scenario 1: interactive caller on unshipped /p/anthropic/v1/messages fails closed locally
        # (404/402, 0 upstream sends, never X-TokenPak-Guard: advisory).
        _post_unshipped_named_route(
            "/p/anthropic/v1/messages",
            {
                "x-api-key": anth_key,
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": "sess-f4cp08-interactive",
                "X-TokenPak-Client": "claude-code",
            },
            anth_payload,
        )
        assert upstream_hits == []

        # Scenario 2: unknown caller on /p/openai/v1/responses fails closed locally.
        _post_unshipped_named_route(
            "/p/openai/v1/responses",
            {
                "Authorization": "Bearer " + oai_key,
                "X-TokenPak-Session": "sess-f4cp08-unknown",
            },
            oai_payload,
        )
        assert upstream_hits == []

        # Scenario 3: active hold on ordinary /v1/messages; switching to /p/anthropic/v1/messages
        # fails closed (0 sends) and preserves the original hold untouched in PendingStore.
        shared_session = "sess-f4cp08-route-switch"
        r_hold = httpx.post(
            f"{base}/v1/messages",
            headers={
                "x-api-key": anth_key,
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": shared_session,
            },
            json=anth_payload,
            timeout=10.0,
        )
        assert r_hold.status_code == 402
        hold_id = r_hold.json()["error"].get("pending_id")
        assert hold_id

        _post_unshipped_named_route(
            "/p/anthropic/v1/messages",
            {
                "x-api-key": anth_key,
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": shared_session,
            },
            anth_payload,
        )
        assert upstream_hits == []

        store = PendingStore(str(audit_db))
        still_pending = store.get_by_session(shared_session)
        assert still_pending is not None
        assert still_pending.pending_id == hold_id
        assert still_pending.status == "pending"

        # Scenario 4 (fail-closed exclusion): no trusted headless issuer ships on main, so
        # self-asserted headless headers on /p/anthropic/v1/messages (404) AND on ordinary
        # /v1/messages (402) MUST fail closed with 0 upstream sends and no advisory header.
        _post_unshipped_named_route(
            "/p/anthropic/v1/messages",
            {
                "x-api-key": anth_key,
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": "sess-f4cp08-headless-named",
                "X-TokenPak-Headless": "1",
                "X-TokenPak-Caller": "verified_headless",
            },
            anth_payload,
        )

        r_headless_ordinary = httpx.post(
            f"{base}/v1/messages",
            headers={
                "x-api-key": anth_key,
                "anthropic-version": "2023-06-01",
                "X-TokenPak-Session": "sess-f4cp08-headless-ordinary",
                "X-TokenPak-Headless": "1",
                "X-TokenPak-Caller": "verified_headless",
            },
            json=anth_payload,
            timeout=10.0,
        )
        assert r_headless_ordinary.status_code == 402
        assert r_headless_ordinary.headers.get("X-TokenPak-Guard") != "advisory"
        assert upstream_hits == []
    finally:
        proxy.stop()
        upstream.shutdown()
        upstream.server_close()
        reset_schema_cache_for_testing()


# ── Cross-Role & Format Separation Sanity Checks ─────────────────────────────


def test_four_role_matrix_and_format_separation(tmp_path: Path) -> None:
    """Confirm strict/receiver/compat role separation and cross-format rejection."""
    # Receiver rejects unknown major, warns unknown minor, ignores unknown optional fields,
    # skips unknown block types without executing or granting authority.
    future_pack = {
        **copy.deepcopy(VALID_PACK_MINIMAL),
        "header": {**VALID_PACK_MINIMAL["header"], "version": "1.7"},
        "policies": {"x_future_extension": {"can_execute_code": True, "budget_multiplier": 999}},
        "blocks": [
            {"type": "knowledge", "id": "k1", "content": "safe"},
            {"type": "x_future_widget", "id": "w1", "content": "ignored"},
        ],
    }
    strict = TokenPakValidator(profile="strict").validate(future_pack)
    receiver = TokenPakValidator(profile="receiver").validate(future_pack)
    compat = TokenPakValidator(profile="compat").validate(future_pack)

    assert not strict.valid
    assert receiver.valid and compat.valid
    assert {"header.version", "policies.x_future_extension", "blocks[1].type"} == {
        issue.field for issue in receiver.warnings
    }

    bad_major = {
        **copy.deepcopy(VALID_PACK_MINIMAL),
        "header": {**VALID_PACK_MINIMAL["header"], "version": "2.0"},
    }
    for profile in (None, "strict", "receiver", "compat"):
        assert not TokenPakValidator(profile=profile).validate(bad_major).valid

    # Format separation: F2 canonical Pak and F4 HTTP 402 envelope are rejected by F1 validate.
    f2_pak = Pak.from_dict(
        {
            "pak_id": "pak:sep:001",
            "pak_type": "decision",
            "title": "Decision",
            "summary": "Keep formats separate.",
            "source": {
                "platform": "claude_code",
                "source_type": "manual",
                "created_at": "2026-12-22T00:00:00Z",
                "source_hash": "a" * 64,
            },
            "scope": {"project": "tokenpak"},
            "status": "accepted",
            "authority": "user_approved",
            "confidence": "high",
            "retention": {"ttl": "persistent"},
            "privacy": {"class": "local_only"},
            "anchors": [],
            "relationships": {},
        }
    ).to_dict()
    for foreign in (f2_pak, _f4_cp_04_body()):
        res = TokenPakValidator(profile="strict").validate(foreign)
        assert not res.valid
        assert {"header", "metadata", "blocks"} <= {i.field for i in res.errors}

    # F5a tip-capabilities.v1 schema accepts canonical tpk.* alongside tip.* and ext.*
    cap_file = tmp_path / "caps.json"
    cap_file.write_text(
        json.dumps(["tpk.compression.v1", "tip.cache.proxy-managed", "ext.acme.custom"]),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "tokenpak",
            "protocol",
            "validate",
            str(cap_file),
            "--schema",
            "tip-capabilities.v1",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

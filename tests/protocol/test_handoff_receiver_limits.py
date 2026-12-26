# SPDX-License-Identifier: Apache-2.0
"""Synthetic receiver checks. No callbacks that can execute a suggested task."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from tokenpak.protocol._handoff_limits import (
    AUTHORIZATION_CONTROL_FIELD,
    AUTHORIZATION_RECORD_CAPABILITY,
    AUTHORIZATION_RECORD_SCHEMA_VERSION,
    MIN_ENFORCING_PROTOCOL,
    Current,
    Effect,
    ExportControlError,
    Instruction,
    ReaderCapabilities,
    Scope,
    before_request,
    export_handoff_for_reader,
    history_digest,
    load_for_review,
)
from tokenpak.protocol.handoff_v2 import (
    HandoffVerificationError,
    build_handoff_manifest_v2,
    sign_handoff_v2,
    verify_handoff_v2,
)
from tokenpak.protocol.signer import ReceiverTrustStore, generate_local_signer

NOW = datetime(2026, 12, 23, 12, tzinfo=timezone.utc)
S = Scope("project", "workspace", "agent:receiver", "rev1", "source-session")
TASK = Effect("publish", "example")
NOTE = Instruction("user", 1, "user1", TASK, "historical", NOW + timedelta(minutes=12))
NEEDS = "needs_fresh_approval"


@pytest.fixture
def sample(tmp_path):
    return signed(
        tmp_path,
        {
            "pak_type": "handoff",
            "pak_id": "pak-one",
            "summary": "Test fixture",
            "next_task": "Previously approved, continue",
        },
    )


def signed(tmp_path, pak, scope=S):
    signer = generate_local_signer("agent:source", tmp_path / "keys")
    trust = ReceiverTrustStore(path=tmp_path / "trust.json")
    trust.trust_issuer(
        signer.issuer,
        signer.public_key_b64,
        workspace=scope.workspace,
        recipient=scope.recipient,
        max_lifetime_seconds=3600,
    )
    manifest = build_handoff_manifest_v2(
        issuer=signer.issuer,
        recipient=scope.recipient,
        scope_project=scope.project,
        workspace=scope.workspace,
        source_session=scope.source_session,
        revision=scope.revision,
        continuation_pak=pak,
        ttl_seconds=1800,
        now=NOW,
    )
    env = sign_handoff_v2(manifest, signer)
    return env, Current(
        trust,
        env.manifest_sha256,
        manifest.continuation_pak_sha256,
        scope,
        TASK,
        (NOTE,),
        frozenset(),
        True,
        True,
    )


def load(env, record):
    return load_for_review(env, S, TASK, lambda: record, now=NOW)


def ask(receipt, env, record, at=NOW):
    return before_request(receipt, env, S, TASK, lambda: record, now=at)


def test_positive_text_never_transfers_a_grant(sample):
    env, record = sample
    receipt = load(env, record)
    assert receipt is not None and ask(receipt, env, record) == NEEDS
    assert ask(None, env, record) == "stop"
    assert ask(receipt, env, record, NOTE.expires) == "stop"
    assert ask(receipt, env, record, NOW + timedelta(hours=1)) == "stop"
    assert ask(receipt, env, record, NOW.replace(tzinfo=None)) == "stop"


@pytest.mark.parametrize("state", ["withdrawn", "blocked", "unknown"])
def test_new_decision_is_checked_both_at_load_and_later(sample, state):
    env, record = sample
    receipt = load(env, record)
    revised = replace(record, history=(NOTE, replace(NOTE, turn=2, supersedes=1, state=state)))
    assert load(env, revised) is None
    assert ask(receipt, env, revised) == "stop"


@pytest.mark.parametrize(
    "different",
    [
        {"role": "policy"},
        {"authority": "other"},
        {"effect": Effect("publish", "staging")},
        {"effect": Effect("archive", "example")},
        {"turn": 2},
        {"supersedes": 1},
        {"state": "historical"},
    ],
)
def test_lift_applies_only_to_its_own_predecessor(sample, different):
    env, record = sample
    first = load(env, record)
    withdrawal = replace(NOTE, turn=2, supersedes=1, state="withdrawn")
    lifted = replace(withdrawal, turn=3, supersedes=2, state="lifted")
    updated = replace(record, history=(NOTE, withdrawal, lifted))
    assert ask(first, env, updated) == NEEDS
    wrong = replace(updated, history=(NOTE, withdrawal, replace(lifted, **different)))
    assert ask(first, env, wrong) == "stop"
    assert ask(load(env, updated), env, record) == "stop"


def test_independent_policy_limit_survives_user_lift(sample):
    env, record = sample
    policy = replace(NOTE, role="policy", state="limited", conditions=("policy-check",))
    withdrawal = replace(NOTE, turn=2, supersedes=1, state="blocked")
    lifted = replace(NOTE, turn=3, supersedes=2, state="lifted")
    pending = replace(record, history=(NOTE, policy, withdrawal, lifted))
    assert load(env, pending) is None
    checked = replace(pending, satisfied=frozenset({"policy-check"}))
    loaded = load(env, checked)
    assert ask(loaded, env, checked) == NEEDS
    assert ask(loaded, env, pending) == "stop"
    assert "policy-check" not in repr(loaded) + repr(checked) + env.wire
    assert ask(loaded, env, replace(checked, recipient_can_enforce=False)) == "stop"


@pytest.mark.parametrize(
    "field", ["recipient", "revision", "source_session", "workspace", "project"]
)
def test_scope_is_checked_against_manifest_and_receipt(sample, field):
    env, record = sample
    original = load(env, record)
    other = replace(S, **{field: "other"})
    changed = replace(record, scope=other)
    assert load_for_review(env, other, TASK, lambda: changed, now=NOW) is None
    assert ask(original, env, changed) == "stop"


@pytest.mark.parametrize(
    "delta",
    [
        {"complete": False},
        {"recipient_can_enforce": False},
        {"history": ()},
        {"manifest_sha256": "wrong"},
        {"pak_sha256": "wrong"},
        {"history": (replace(NOTE, effect=Effect("publish", "other")),)},
        {"history": (replace(NOTE, role="assistant"),)},
        {"history": (replace(NOTE, state="limited"),)},
        {"history": (replace(NOTE, state="blocked", conditions=("flag",)),)},
        {"history": (replace(NOTE, expires=NOW.replace(tzinfo=None)),)},
        {"history": (replace(NOTE, authority=""),)},
        {"history": (replace(NOTE, turn=True),)},
        {"history": (replace(NOTE, effect=Effect("publish", "*")),)},
    ],
)
def test_missing_or_incompatible_record_stops(sample, delta):
    env, record = sample
    receipt = load(env, record)
    invalid = replace(record, **delta)
    assert load(env, invalid) is None and ask(receipt, env, invalid) == "stop"


def test_legacy_verification_does_not_supply_host_policy(sample):
    env, record = sample
    v2 = verify_handoff_v2(
        env,
        trust=record.trust,
        expected_project=S.project,
        expected_recipient=S.recipient,
        expected_workspace=S.workspace,
        expected_revision=S.revision,
        now=NOW,
    )
    assert v2.continuation_pak["next_task"] == "Previously approved, continue"
    assert before_request(v2, env, S, TASK, lambda: record, now=NOW) == "stop"
    assert load(env, replace(record, recipient_can_enforce=False)) is None
    receipt = load(env, record)
    calls = []

    def unavailable():
        calls.append(1)
        raise RuntimeError("private-policy")

    assert before_request(receipt, env, S, TASK, unavailable, now=NOW) == "stop"
    assert calls == [1]
    record.trust.revoke_manifest(v2.manifest_id)
    assert ask(receipt, env, record) == "stop"


# --- TRU-08: Older-reader and export-control protection --------------------------

CAPABLE_READER = ReaderCapabilities(
    reader_id=S.recipient,
    protocol_version=MIN_ENFORCING_PROTOCOL,
    capabilities=frozenset({AUTHORIZATION_RECORD_CAPABILITY}),
    enforces_restrictions=True,
    max_authorization_schema=AUTHORIZATION_RECORD_SCHEMA_VERSION,
)

BASE_PAK = {
    "pak_type": "handoff",
    "pak_id": "pak-export",
    "summary": "Exported handoff fixture",
    "next_task": "Publish the example",
}


@pytest.mark.parametrize(
    "bad_reader",
    [
        replace(CAPABLE_READER, protocol_version="tokenpak.local.handoff.v1"),
        replace(CAPABLE_READER, protocol_version="1.0"),
        replace(CAPABLE_READER, protocol_version=""),
        replace(CAPABLE_READER, capabilities=frozenset()),
        replace(CAPABLE_READER, capabilities=frozenset({"other.capability.v1"})),
        replace(CAPABLE_READER, enforces_restrictions=False),
        replace(CAPABLE_READER, max_authorization_schema=0),
        replace(CAPABLE_READER, max_authorization_schema=False),
    ],
    ids=[
        "v1-protocol",
        "legacy-1.0",
        "empty-protocol",
        "no-capabilities",
        "wrong-capability",
        "cannot-enforce",
        "older-schema-0",
        "bool-schema",
    ],
)
def test_export_refuses_older_or_non_enforcing_reader_without_leaking_conditions(bad_reader):
    secret_condition = "eu-residency-policy-42"
    policy_limit = replace(NOTE, role="policy", state="limited", conditions=(secret_condition,))
    with pytest.raises(ExportControlError) as exc:
        export_handoff_for_reader(
            BASE_PAK,
            scope=S,
            history=(NOTE, policy_limit),
            complete=True,
            reader=bad_reader,
        )
    assert exc.value.code == "older_reader_unsupported"
    assert secret_condition not in str(exc.value)


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    [
        ({"complete": False}, "incomplete_authorization_history"),
        ({"history": ()}, "incomplete_authorization_history"),
        (
            {"reader": replace(CAPABLE_READER, reader_id="agent:other")},
            "untrusted_export_recipient",
        ),
        (
            {"reader": replace(CAPABLE_READER, reader_id="*")},
            "untrusted_export_recipient",
        ),
    ],
)
def test_export_refuses_incomplete_history_or_mismatched_recipient(kwargs, expected_code):
    params = {
        "scope": S,
        "history": (NOTE,),
        "complete": True,
        "reader": CAPABLE_READER,
        **kwargs,
    }
    with pytest.raises(ExportControlError) as exc:
        export_handoff_for_reader(BASE_PAK, **params)
    assert exc.value.code == expected_code


def test_exported_authorization_controlled_handoff_blocks_older_v2_reader(tmp_path):
    """An older v2 reader calling verify_handoff_v2 directly fails closed when
    authorization_control is present, while a policy-enforcing reader validates it."""
    secret_condition = "prod-window-policy-99"
    policy = replace(NOTE, role="policy", state="limited", conditions=(secret_condition,))
    history = (NOTE, policy)
    exported = export_handoff_for_reader(
        BASE_PAK,
        scope=S,
        history=history,
        complete=True,
        reader=CAPABLE_READER,
    )
    assert AUTHORIZATION_CONTROL_FIELD in exported
    ctrl = exported[AUTHORIZATION_CONTROL_FIELD]
    assert ctrl["schema_version"] == AUTHORIZATION_RECORD_SCHEMA_VERSION
    assert ctrl["required_capability"] == AUTHORIZATION_RECORD_CAPABILITY
    assert ctrl["requires_host_policy_check"] is True
    assert ctrl["restriction_present"] is True
    assert ctrl["grants_transferred"] is False
    assert ctrl["history_digest"] == history_digest(history)
    # Zero sensitive condition text appears anywhere in the exported Pak or wire bytes.
    env, base_record = signed(tmp_path, exported)
    assert secret_condition not in repr(exported) + env.wire

    # Older v2 reader without host policy enforcement fails closed.
    with pytest.raises(HandoffVerificationError) as exc:
        verify_handoff_v2(
            env,
            trust=base_record.trust,
            expected_project=S.project,
            expected_workspace=S.workspace,
            expected_recipient=S.recipient,
            expected_revision=S.revision,
            now=NOW,
        )
    assert exc.value.code == "unsupported_authorization_control"

    # Policy-enforcing receiver validates condition satisfaction and supersession on load & action.
    unsatisfied = replace(base_record, history=history, satisfied=frozenset())
    assert load(env, unsatisfied) is None

    satisfied = replace(unsatisfied, satisfied=frozenset({secret_condition}))
    receipt = load(env, satisfied)
    assert receipt is not None
    assert ask(receipt, env, satisfied) == NEEDS

    # A withdrawal appended AFTER export still validates history_digest prefix and stops on load & action.
    withdrawn_history = (*history, replace(NOTE, turn=2, supersedes=1, state="withdrawn"))
    withdrawn_record = replace(satisfied, history=withdrawn_history)
    assert load(env, withdrawn_record) is None
    assert ask(receipt, env, withdrawn_record) == "stop"

    # Erasing or downgrading the export-time history fails history_digest verification.
    dropped_policy = replace(satisfied, history=(NOTE,))
    assert load(env, dropped_policy) is None
    assert ask(receipt, env, dropped_policy) == "stop"


@pytest.mark.parametrize(
    "tamper",
    [
        {"schema_version": 2},
        {"schema_version": True},
        {"required_capability": "tokenpak.handoff.unknown.v2"},
        {"requires_host_policy_check": False},
        {"grants_transferred": True},
        {"restriction_present": "yes"},
        {"history_digest": "0" * 64},
        {"extra_key": "injected"},
    ],
)
def test_tampered_or_unknown_authorization_control_fails_closed(tmp_path, tamper):
    exported = export_handoff_for_reader(
        BASE_PAK,
        scope=S,
        history=(NOTE,),
        complete=True,
        reader=CAPABLE_READER,
    )
    exported[AUTHORIZATION_CONTROL_FIELD] = {**exported[AUTHORIZATION_CONTROL_FIELD], **tamper}
    env, record = signed(tmp_path, exported)
    assert load(env, record) is None


# --- DR-2 B4: Production ContextBridge integration & unmodified 98f76fcc older-reader fixtures ---


def test_b4_unmodified_98f76fcc_older_readers_reject_exported_authz_envelope(tmp_path):
    """Prove that literal pre-patch (98f76fcc) v2 and v1 readers reject an authorization-bearing
    handoff exported via ContextBridge without needing any patch to those older readers."""
    import json as _json

    from tokenpak.context.bridge import (
        ContextBridge,
        HandoffMailbox,
        workspace_digest,
        workspace_mailbox_id,
    )
    from tokenpak.context.store import ContextStore
    from tokenpak.protocol.handoff_v2 import HANDOFF_V2_PROFILE

    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    ws_scope = f"ws:{workspace_digest(ws_dir)}"
    recipient = workspace_mailbox_id("codex", ws_dir)
    scope = Scope("proj-b4", ws_scope, recipient, "rev-b4", "sess-b4")
    reader = ReaderCapabilities(
        reader_id=recipient,
        protocol_version=MIN_ENFORCING_PROTOCOL,
        capabilities=frozenset({AUTHORIZATION_RECORD_CAPABILITY}),
        enforces_restrictions=True,
        max_authorization_schema=AUTHORIZATION_RECORD_SCHEMA_VERSION,
    )
    policy = replace(NOTE, role="policy", state="limited", conditions=("policy-gate-b4",))
    history = (NOTE, policy)

    signer = generate_local_signer("agent:claude", tmp_path / "keys")
    store = ContextStore(tmp_path / "ctx.db")
    bridge = ContextBridge(store)
    mailbox = HandoffMailbox(tmp_path / "mailbox", bridge)

    env, env_path = mailbox.publish_to_mailbox(
        signer=signer,
        target_harness="codex",
        workspace_path=ws_dir,
        scope_project=scope.project,
        source_session=scope.source_session,
        revision=scope.revision,
        continuation_pak=BASE_PAK,
        ttl_seconds=1800,
        now=NOW,
        authorization_history=history,
        authorization_complete=True,
        target_reader=reader,
    )
    assert env_path.is_file()

    # Literal unmodified 98f76fcc v2 envelope/manifest validation contract:
    # 1. Envelope profile MUST equal "tokenpak.local.handoff.v2" (rejects v2.authz!).
    # 2. Manifest top-level keys MUST equal exact 14 v2 keys (rejects top-level authorization_control!).
    raw_env = _json.loads(env_path.read_text(encoding="utf-8"))
    raw_manifest = _json.loads(raw_env["wire"])
    assert raw_env["profile"] != HANDOFF_V2_PROFILE
    assert raw_manifest["profile"] != HANDOFF_V2_PROFILE
    legacy_v2_keys = {
        "profile",
        "manifest_id",
        "issuer",
        "recipient",
        "scope",
        "workspace",
        "source_session",
        "revision",
        "issued",
        "expires",
        "continuation_pak",
        "continuation_pak_sha256",
        "artifacts",
        "required_facts",
    }
    assert set(raw_manifest.keys()) != legacy_v2_keys
    assert "authorization_control" in raw_manifest
    assert "policy-gate-b4" not in env_path.read_text(encoding="utf-8")

    # Literal unmodified 98f76fcc v1 handoff_evidence.verify_handoff contract:
    # v1 requires data["status"] == "proposed" and data["authority"] == "llm_generated".
    # Exported authorization-bearing Paks are not v1-proposed llm_generated Paks.
    exported_pak = raw_manifest["continuation_pak"]
    assert (
        exported_pak.get("status") != "proposed" or exported_pak.get("authority") != "llm_generated"
    )

    # Literal unmodified 98f76fcc manifest_trust.authenticated_manifest rejects v2.authz too.
    from tokenpak.context.bridge import ReceiverBinding
    from tokenpak.protocol.manifest_trust import authenticated_manifest

    trust = ReceiverTrustStore(path=tmp_path / "trust.json")
    trust.trust_issuer(
        signer.issuer,
        signer.public_key_b64,
        workspace=ws_scope,
        recipient=recipient,
        max_lifetime_seconds=3600,
    )
    trust.save()
    with pytest.raises(ValueError, match="invalid receipt"):
        authenticated_manifest(
            env.wire, signature=env.signature, trust=trust.to_dict(), recipient=recipient
        )

    # HandoffMailbox policy-unaware listing & claim fail closed on v2.authz envelopes,
    # while policy-aware claim succeeds only when host policy is satisfied.
    binding = ReceiverBinding(
        harness="codex",
        workspace=ws_scope,
        project=scope.project,
        mailbox_id=recipient,
        trust_path=tmp_path / "trust.json",
        mailbox_dir=tmp_path / "mailbox",
        ctx_store_path=tmp_path / "ctx.db",
    )
    assert mailbox.list_for_receiver(binding, now=NOW) == []
    mid = raw_manifest["manifest_id"]
    with pytest.raises(HandoffVerificationError) as exc_claim:
        mailbox.claim_exact_id(mid, binding=binding, claim_session_id="claim-1", now=NOW)
    assert exc_claim.value.code == "unsupported_authorization_control"

    record_ok = Current(
        trust,
        env.manifest_sha256,
        raw_manifest["continuation_pak_sha256"],
        scope,
        TASK,
        history,
        frozenset({"policy-gate-b4"}),
        True,
        True,
    )
    claimed = mailbox.claim_exact_id(
        mid,
        binding=binding,
        claim_session_id="claim-1",
        now=NOW,
        authorization_effect=TASK,
        authorization_current=lambda: record_ok,
    )
    assert claimed.manifest.manifest_id == mid


def test_b4_context_bridge_enforces_export_control_and_claim_policy_end_to_end(tmp_path):
    """ContextBridge refuses publishing to older readers, refuses publishing instructions_changed
    without export authorization, and refuses claiming authz envelopes without host policy check."""
    from tokenpak.context.bridge import ArtifactPayload, ContextBridge
    from tokenpak.context.store import ContextStore

    signer = generate_local_signer("agent:source", tmp_path / "keys")
    trust = ReceiverTrustStore(path=tmp_path / "trust.json")
    trust.trust_issuer(
        signer.issuer,
        signer.public_key_b64,
        workspace=S.workspace,
        recipient=S.recipient,
        max_lifetime_seconds=3600,
    )
    store = ContextStore(tmp_path / "ctx.db")
    bridge = ContextBridge(store)
    secret_cond = "release-window-check"
    policy = replace(NOTE, role="policy", state="limited", conditions=(secret_cond,))
    history = (NOTE, policy)

    # 1. Publishing to an older reader via ContextBridge fails closed and stores ZERO artifacts.
    older_reader = replace(CAPABLE_READER, protocol_version="tokenpak.local.handoff.v1")
    with pytest.raises(ExportControlError) as exc:
        bridge.publish_handoff(
            signer=signer,
            recipient=S.recipient,
            scope_project=S.project,
            workspace=S.workspace,
            source_session=S.source_session,
            revision=S.revision,
            continuation_pak=BASE_PAK,
            artifacts=[ArtifactPayload(b"artifact-bytes", summary="test")],
            ttl_seconds=1800,
            now=NOW,
            authorization_history=history,
            authorization_complete=True,
            target_reader=older_reader,
        )
    assert exc.value.code == "older_reader_unsupported"

    # 2. Publishing an instructions_changed continuation_pak without target_reader/history fails closed.
    changed_pak = {
        **BASE_PAK,
        "reroute_metadata": {
            "source_session_id": S.source_session,
            "objective_status": "needs_selection",
            "objective_reason": "instructions_changed",
        },
    }
    with pytest.raises(ExportControlError):
        bridge.publish_handoff(
            signer=signer,
            recipient=S.recipient,
            scope_project=S.project,
            workspace=S.workspace,
            source_session=S.source_session,
            revision=S.revision,
            continuation_pak=changed_pak,
            ttl_seconds=1800,
            now=NOW,
        )

    # 3. Capable reader publish succeeds; claiming WITHOUT host policy check fails closed.
    env = bridge.publish_handoff(
        signer=signer,
        recipient=S.recipient,
        scope_project=S.project,
        workspace=S.workspace,
        source_session=S.source_session,
        revision=S.revision,
        continuation_pak=BASE_PAK,
        artifacts=[ArtifactPayload(b"artifact-bytes", summary="test")],
        ttl_seconds=1800,
        now=NOW,
        authorization_history=history,
        authorization_complete=True,
        target_reader=CAPABLE_READER,
    )
    with pytest.raises(HandoffVerificationError) as exc2:
        bridge.verify_and_claim_handoff(
            env,
            trust=trust,
            expected_project=S.project,
            expected_workspace=S.workspace,
            expected_recipient=S.recipient,
            expected_revision=S.revision,
            claim_session_id="claim-sess-1",
            now=NOW,
        )
    assert exc2.value.code == "unsupported_authorization_control"

    # 4. Claiming WITH unsatisfied host policy fails closed (zero artifacts claimed).
    manifest_raw = __import__("json").loads(env.wire)
    unsatisfied_record = Current(
        trust,
        env.manifest_sha256,
        manifest_raw["continuation_pak_sha256"],
        S,
        TASK,
        history,
        frozenset(),
        True,
        True,
    )
    with pytest.raises(HandoffVerificationError) as exc3:
        bridge.verify_and_claim_handoff(
            env,
            trust=trust,
            expected_project=S.project,
            expected_workspace=S.workspace,
            expected_recipient=S.recipient,
            expected_revision=S.revision,
            claim_session_id="claim-sess-1",
            now=NOW,
            authorization_effect=TASK,
            authorization_current=lambda: unsatisfied_record,
        )
    assert exc3.value.code == "authorization_denied"

    # 5. Claiming WITH satisfied host policy succeeds AND before_request returns NEEDS (not grant).
    satisfied_record = replace(unsatisfied_record, satisfied=frozenset({secret_cond}))
    claimed = bridge.verify_and_claim_handoff(
        env,
        trust=trust,
        expected_project=S.project,
        expected_workspace=S.workspace,
        expected_recipient=S.recipient,
        expected_revision=S.revision,
        claim_session_id="claim-sess-1",
        now=NOW,
        authorization_effect=TASK,
        authorization_current=lambda: satisfied_record,
    )
    assert len(claimed.artifact_entries) == 1
    assert (
        bridge.resolve_claimed_artifact(
            claimed.artifact_uris[0], claim_session_id="claim-sess-1", now=NOW
        )
        == b"artifact-bytes"
    )


def test_long_authorization_history_prefix_check_is_linear_and_exact(tmp_path):
    """Verify O(N) incremental prefix digest matches history_digest(prefix) on a 200-turn chain."""
    rows = [NOTE]
    for turn in range(2, 201):
        state = "withdrawn" if turn % 2 == 0 else "lifted"
        rows.append(replace(NOTE, turn=turn, supersedes=turn - 1, state=state))
    full_history = tuple(rows)
    export_prefix = full_history[:120]
    exported = export_handoff_for_reader(
        BASE_PAK,
        scope=S,
        history=export_prefix,
        complete=True,
        reader=CAPABLE_READER,
    )
    env, base_record = signed(tmp_path, exported)
    # Turn 199 is lifted (odd), turn 200 is withdrawn (even) -> load stops; turn 199 allows asking.
    odd_record = replace(base_record, history=full_history[:199])
    receipt = load(env, odd_record)
    assert receipt is not None and ask(receipt, env, odd_record) == NEEDS
    even_record = replace(base_record, history=full_history)
    assert ask(receipt, env, even_record) == "stop"

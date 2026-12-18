# SPDX-License-Identifier: Apache-2.0
"""Unit tests for tokenpak.context.codec (codebook, schemas, HybridPak, EnvelopeGuard, Fraction accounting)."""

from __future__ import annotations

from fractions import Fraction

import pytest

from tokenpak.context.codec import (
    Codebook,
    DecisionSchema,
    EnvelopeGuard,
    HandoffCodecError,
    HybridPak,
    UsageRecord,
    break_even_fanout,
    canonical_json,
    content_sha256,
    full_count_cost,
    make_ulid,
    token_efficiency_gain,
)


def test_canonical_json_and_ulid() -> None:
    assert canonical_json({"b": 1, "a": 2}) == b'{"a":2,"b":1}'
    assert content_sha256({"b": 1, "a": 2}) == content_sha256({"a": 2, "b": 1})
    with pytest.raises(HandoffCodecError) as exc:
        canonical_json({"x": float("nan")})
    assert exc.value.code == "malformed_json"
    u1 = make_ulid(1_700_000_000_000)
    u2 = make_ulid(1_700_000_000_000)
    assert len(u1) == 26 and len(u2) == 26 and u1 != u2


def test_codebook_pack_unpack_round_trip_all_types() -> None:
    cb = Codebook.load()
    h1_fields = {
        "task_kind": "implement",
        "write_scope": "scoped",
        "deliverable_named": "yes",
        "acceptance_present": "yes",
        "approval_required": "no",
        "landing_rule": "auto_after_checks",
        "dependencies_count": "1",
        "risk_flags": ["credentials", "agent_control_code"],
    }
    refs = [
        {"kind": "task", "value": "item/42"},
        {"kind": "file", "value": "tokenpak/context/codec.py"},
    ]
    packed = cb.pack("H1", h1_fields, refs)
    assert packed.startswith("c0.1/H1:")
    htype, unpacked_fields, unpacked_refs = cb.unpack(packed)
    assert htype == "H1"
    assert unpacked_fields == h1_fields
    assert unpacked_refs == refs


def test_codebook_rejects_invalid_slot_and_flags() -> None:
    cb = Codebook.load()
    with pytest.raises(HandoffCodecError) as exc:
        cb.pack("H2", {"outcome": "invalid_val"})
    assert exc.value.code == "invalid_field_value"
    with pytest.raises(HandoffCodecError) as exc2:
        cb.unpack("c0.1/H2:1.2")
    assert exc2.value.code == "slot_count_mismatch"


def test_decision_schema_validation() -> None:
    ds = DecisionSchema.load()
    valid = {
        "verdict_route": {
            "top": "repair",
            "p": {"land": 0.1, "repair": 0.7, "ask_owner": 0.15, "re_qa": 0.05},
        },
        "blocking_issue": {"top": "tests", "p": {"tests": 0.8, "correctness": 0.2}},
    }
    norm = ds.validate("H4", valid)
    assert norm["blocking_issue"]["p"]["none"] == 0.0
    assert norm["verdict_route"]["top"] == "repair"

    bad_sum = {
        "verdict_route": {"top": "land", "p": {"land": 0.5, "repair": 0.2}},
        "blocking_issue": {"top": "none", "p": {"none": 1.0}},
    }
    with pytest.raises(HandoffCodecError) as exc:
        ds.validate("H4", bad_sum)
    assert exc.value.code == "distribution_sum_invalid"

    bad_mode = {
        "verdict_route": {"top": "land", "p": {"land": 0.2, "repair": 0.8}},
        "blocking_issue": {"top": "none", "p": {"none": 1.0}},
    }
    with pytest.raises(HandoffCodecError) as exc2:
        ds.validate("H4", bad_mode)
    assert exc2.value.code == "top_not_mode"


def test_hybrid_pak_build_render_and_bounds() -> None:
    cb = Codebook.load()
    hp = HybridPak.build(
        cb,
        "H2",
        {
            "outcome": "failed",
            "tests": "failed",
            "changes": "commit",
            "blocker_class": "code_defect",
            "open_items": "1",
        },
        refs=[{"kind": "pr", "value": "710"}],
        salient_spans=["AssertionError: expected 200, got 422 on /v1/eval"],
        artifact_refs=[
            {
                "sha256": "a" * 64,
                "kind": "pytest_log",
                "bytes": 4096,
                "summary": "failing test trace",
            }
        ],
    )
    rendered = hp.render_prompt_block(cb)
    assert "[TPK/H2]" in rendered
    assert "outcome=failed" in rendered
    assert "delta_1: AssertionError:" in rendered
    assert "ctx_manifest: pytest_log#aaaaaaaaaaaa(4096B)" in rendered

    with pytest.raises(HandoffCodecError) as exc:
        HybridPak.build(cb, "H2", {}, salient_spans=["a", "b", "c"])
    assert exc.value.code == "too_many_spans"
    with pytest.raises(HandoffCodecError) as exc2:
        HybridPak.build(cb, "H2", {}, salient_spans=["x" * 241])
    assert exc2.value.code == "span_too_large"


def test_envelope_guard_sign_verify_replay_tamper_ttl_and_revoke() -> None:
    guard = EnvelopeGuard(sender_keys={"sender_a": b"test-signing-material-001"})
    now = 1_750_000_000.0
    env = guard.sign(
        sender="sender_a",
        receiver="receiver_b",
        payload={"pack": "c0.1/H2:1.1.3.1.1"},
        ttl_s=300,
        now=now,
    )
    assert env["codec"] == "0.1"
    assert env["type"] == "ADVISORY"
    verified = guard.verify(env, expected_receiver="receiver_b", now=now + 10)
    assert verified == {"pack": "c0.1/H2:1.1.3.1.1"}
    assert guard.verify_audit_chain() is True

    # Replay must fail
    with pytest.raises(HandoffCodecError) as exc_replay:
        guard.verify(env, expected_receiver="receiver_b", now=now + 11)
    assert exc_replay.value.code == "replayed_nonce"

    # Tamper must fail
    env2 = guard.sign(
        sender="sender_a",
        receiver="receiver_b",
        payload={"pack": "c0.1/H2:1.1.3.1.1"},
        ttl_s=300,
        now=now,
    )
    tampered = dict(env2)
    tampered["payload"] = {"pack": "c0.1/H2:2.1.3.1.1"}
    with pytest.raises(HandoffCodecError) as exc_tamper:
        guard.verify(tampered, expected_receiver="receiver_b", now=now + 1)
    assert exc_tamper.value.code == "bad_signature"

    # Expired TTL must fail
    with pytest.raises(HandoffCodecError) as exc_exp:
        guard.verify(env2, expected_receiver="receiver_b", now=now + 500)
    assert exc_exp.value.code == "expired"

    # Sender revocation must block
    env3 = guard.sign(
        sender="sender_a",
        receiver="receiver_b",
        payload={"pack": "c0.1/H2:1.1.3.1.1"},
        ttl_s=300,
        now=now,
    )
    with pytest.raises(HandoffCodecError) as exc_rev_auth:
        guard.revoke(env3["msg_id"], requester="other_agent", original_sender="sender_a")
    assert exc_rev_auth.value.code == "revoke_not_sender"
    guard.revoke(env3["msg_id"], requester="sender_a", original_sender="sender_a")
    with pytest.raises(HandoffCodecError) as exc_rev:
        guard.verify(env3, expected_receiver="receiver_b", now=now + 1)
    assert exc_rev.value.code == "revoked"
    assert guard.verify_audit_chain() is True


def test_exact_fraction_accounting_and_token_efficiency_gain() -> None:
    recs = [
        UsageRecord(role="encode", items=4, input_tokens=4000, output_tokens=1000),  # 1250/item
        UsageRecord(
            role="main", items=4, input_tokens=2000, output_tokens=400, cache_read_tokens=200
        ),  # 650/item
    ]
    e, d, c1 = full_count_cost(recs, fanout=1)
    _, _, c5 = full_count_cost(recs, fanout=5)
    assert e == Fraction(1250)
    assert d == Fraction(650)
    assert c1 == Fraction(1900)
    assert c5 == Fraction(900)
    assert break_even_fanout(e, d, Fraction(1500)) == Fraction(1250, 850)
    assert break_even_fanout(Fraction(0), Fraction(650), Fraction(1500)) == Fraction(1)
    assert break_even_fanout(e, Fraction(1600), Fraction(1500)) is None
    gain = token_efficiency_gain(Fraction(80), Fraction(30), Fraction(500))
    assert gain == Fraction(100)

# SPDX-License-Identifier: Apache-2.0
"""Private, receiver-local checks for proposed actions from a v2 handoff.

The host supplies current trust and an independently maintained policy history
for the exact manifest, Pak and effect. No fields in the Pak establish authority.
The host must retain the complete history and deny exports to older readers.
The only possible outcomes are to stop or to request a new approval.
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Mapping

from tokenpak.protocol.handoff_v2 import (
    HANDOFF_V2_PROFILE,
    SignedHandoffEnvelopeV2,
    _verify_handoff_v2_envelope,
)
from tokenpak.protocol.signer import ReceiverTrustStore

AUTHORIZATION_RECORD_SCHEMA_VERSION = 1
AUTHORIZATION_RECORD_CAPABILITY = "tokenpak.handoff.authorization_record.v1"
AUTHORIZATION_CONTROL_FIELD = "authorization_control"
MIN_ENFORCING_PROTOCOL = HANDOFF_V2_PROFILE

_CONTROL_KEYS = frozenset(
    {
        "schema_version",
        "required_capability",
        "requires_host_policy_check",
        "restriction_present",
        "grants_transferred",
        "history_digest",
    }
)


class ExportControlError(ValueError):
    """Fail-closed refusal when exporting an authorization-bearing handoff."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = message


@dataclass(frozen=True, repr=False)
class ReaderCapabilities:
    """Authenticated capabilities of a target reader, supplied by the host."""

    reader_id: str
    protocol_version: str
    capabilities: frozenset[str] = frozenset()
    enforces_restrictions: bool = False
    max_authorization_schema: int = 0


@dataclass(frozen=True)
class Scope:
    project: str
    workspace: str
    recipient: str
    revision: str
    source_session: str


@dataclass(frozen=True)
class Effect:
    action: str
    target: str


@dataclass(frozen=True, repr=False)
class Instruction:
    """Host record of one scoped decision. Conditions are opaque host references."""

    role: Literal["user", "policy"]
    turn: int
    authority: str
    effect: Effect
    state: Literal["withdrawn", "blocked", "limited", "lifted", "historical"]
    expires: datetime
    conditions: tuple[str, ...] = ()
    supersedes: int | None = None


@dataclass(frozen=True, repr=False)
class Current:
    """A trusted local lookup result, never supplied by the receiving model."""

    trust: ReceiverTrustStore
    manifest_sha256: str
    pak_sha256: str
    scope: Scope
    effect: Effect
    history: tuple[Instruction, ...]
    satisfied: frozenset[str]
    complete: bool = False
    recipient_can_enforce: bool = False


def _identifier(value: str) -> bool:
    return (
        type(value) is str
        and bool(value)
        and value == value.strip()
        and value.isprintable()
        and "*" not in value
    )


def _validate_history(
    history: tuple[Instruction, ...],
) -> dict[tuple[str, str, Effect], Instruction] | None:
    """Validate an append-only host authorization history and return active rows per key."""
    active: dict[tuple[str, str, Effect], Instruction] = {}
    if type(history) is not tuple or not history:
        return None
    for row in history:
        if (
            type(row) is not Instruction
            or row.role not in ("user", "policy")
            or not _identifier(row.authority)
            or type(row.turn) is not int
            or row.turn < 1
            or type(row.effect) is not Effect
            or not _identifier(row.effect.action)
            or not _identifier(row.effect.target)
            or type(row.conditions) is not tuple
            or not all(map(_identifier, row.conditions))
            or row.state not in ("withdrawn", "blocked", "limited", "lifted", "historical")
            or (row.state == "limited") != bool(row.conditions)
            or not isinstance(row.expires, datetime)
            or row.expires.tzinfo is None
            or row.expires.utcoffset() is None
        ):
            return None
        key = (row.role, row.authority, row.effect)
        previous = active.get(key)
        if previous is None:
            if row.supersedes is not None or row.state == "lifted":
                return None
        elif (
            type(row.supersedes) is not int
            or row.supersedes != previous.turn
            or row.turn <= previous.turn
            or (row.state == "historical" and previous.state != "historical")
        ):
            return None
        active[key] = row
    return active


def _serialize_instruction(row: Instruction) -> str:
    """Canonical JSON encoding of one validated Instruction row."""
    item = [
        row.role,
        row.turn,
        row.authority,
        row.effect.action,
        row.effect.target,
        list(row.conditions),
        row.expires.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        row.state,
        row.supersedes,
    ]
    return json.dumps(item, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def history_digest(history: tuple[Instruction, ...]) -> str:
    """Canonical SHA-256 digest binding a validated host authorization history without disclosure."""
    if _validate_history(history) is None:
        raise ExportControlError(
            "invalid_authorization_history",
            "Authorization history is incomplete or malformed.",
        )
    hasher = hashlib.sha256(b"[")
    for idx, row in enumerate(history):
        if idx:
            hasher.update(b",")
        hasher.update(_serialize_instruction(row).encode("utf-8"))
    hasher.update(b"]")
    return hasher.hexdigest()


def _is_reroute_pak(pak: Mapping[str, Any]) -> bool:
    """Return True if *pak* is a TokenPak reroute handoff in either form."""
    source = pak.get("source")
    return "reroute_metadata" in pak or (
        isinstance(source, Mapping) and source.get("platform") == "tokenpak_reroute"
    )


def requires_authorization_export(pak: Mapping[str, Any]) -> bool:
    """Whether *pak* carries authorization or omission/truncation controls requiring reader gating.

    Strict superset of every condition that causes :func:`_usable_task` to stop
    fail-closed so pre-patch v1 readers can never accept an ungated Pak that v2
    would refuse (including ``needs_selection``, shortened candidates/follow-ups,
    omitted counts, uncertain effects, or legacy Paks missing ``request_truncated``).
    """
    if not isinstance(pak, Mapping):
        return False
    if (
        AUTHORIZATION_CONTROL_FIELD in pak
        or pak.get("authorization_required") is True
        or pak.get("local_seed_only") is True
    ):
        return True
    if not _is_reroute_pak(pak):
        if "next_task" in pak:
            nt = pak.get("next_task")
            if type(nt) is not str or not nt.strip() or "[shortened]" in nt:
                return True
        return False

    meta = pak.get("reroute_metadata")
    if not isinstance(meta, Mapping):
        return True
    if meta.get("objective_status") != "selected":
        return True
    if meta.get("objective_reason") == "instructions_changed":
        return True
    if meta.get("instructions_changed") not in (None, False):
        return True
    if (
        meta.get("request_truncated") is not False
        or meta.get("objective_shortened") is not False
        or meta.get("constraints_shortened") is not False
        or meta.get("candidates_shortened") not in (None, False)
    ):
        return True
    next_task = meta.get("next_task")
    if type(next_task) is not str or not next_task.strip() or "[shortened]" in next_task:
        return True
    uncertain = meta.get("uncertain_effects")
    if type(uncertain) is not list or len(uncertain) > 0:
        return True
    for count_key in (
        "follow_ups_omitted",
        "constraints_omitted",
        "attachments_omitted",
        "candidates_omitted",
    ):
        val = meta.get(count_key)
        if type(val) is not int or val != 0:
            return True
    for list_key in ("candidates", "constraints", "follow_ups"):
        items = meta.get(list_key)
        if isinstance(items, (list, tuple)) and any(
            isinstance(item, str) and "[shortened]" in item for item in items
        ):
            return True
    return False


def export_handoff_for_reader(
    pak: Mapping[str, Any],
    *,
    scope: Scope,
    history: tuple[Instruction, ...],
    complete: bool,
    reader: ReaderCapabilities,
) -> dict[str, Any]:
    """Gate handoff export against older or non-enforcing readers.

    Refuses export fail-closed whenever the host history is incomplete or malformed,
    or whenever *reader* lacks v2 policy-enforcement capability. Emits only a
    non-leaking ``authorization_control`` compatibility marker; never copies
    host conditions, policy text, or positive grants into the Pak.
    """
    if not isinstance(pak, Mapping):
        raise ExportControlError("invalid_handoff", "Only handoff Paks may be exported.")
    try:
        pak_snapshot = copy.deepcopy(dict(pak))
    except Exception as exc:
        raise ExportControlError(
            "invalid_handoff", f"Handoff Pak could not be snapshotted: {exc}"
        ) from None
    if pak_snapshot.get("pak_type") != "handoff" or pak_snapshot.get("local_seed_only") is True:
        raise ExportControlError("invalid_handoff", "Only handoff Paks may be exported.")
    if type(scope) is not Scope or not all(
        _identifier(v)
        for v in (
            scope.project,
            scope.workspace,
            scope.recipient,
            scope.revision,
            scope.source_session,
        )
    ):
        raise ExportControlError("invalid_scope", "Export requires a complete non-wildcard scope.")
    if _is_reroute_pak(pak_snapshot):
        pak_meta = pak_snapshot.get("reroute_metadata")
        if not isinstance(pak_meta, Mapping):
            raise ExportControlError(
                "source_session_required",
                "Reroute handoff export requires mapping pak.reroute_metadata with exact source_session_id.",
            )
        pak_session = pak_meta.get("source_session_id")
        if (
            not isinstance(pak_session, str)
            or not pak_session
            or pak_session != pak_session.strip()
        ):
            raise ExportControlError(
                "source_session_required",
                "Reroute handoff export requires an exact, non-empty string pak.reroute_metadata.source_session_id.",
            )
        if pak_session != scope.source_session:
            raise ExportControlError(
                "source_session_mismatch",
                "Pak reroute_metadata.source_session_id does not match authorization scope source_session.",
            )
    if complete is not True or _validate_history(history) is None:
        raise ExportControlError(
            "incomplete_authorization_history",
            "Complete host authorization history is required before export.",
        )
    if (
        type(reader) is not ReaderCapabilities
        or not _identifier(reader.reader_id)
        or reader.reader_id != scope.recipient
    ):
        raise ExportControlError(
            "untrusted_export_recipient",
            "Target reader identity does not match the authorized handoff recipient.",
        )
    if (
        reader.protocol_version != MIN_ENFORCING_PROTOCOL
        or reader.enforces_restrictions is not True
        or type(reader.capabilities) is not frozenset
        or AUTHORIZATION_RECORD_CAPABILITY not in reader.capabilities
        or type(reader.max_authorization_schema) is not int
        or reader.max_authorization_schema < AUTHORIZATION_RECORD_SCHEMA_VERSION
    ):
        raise ExportControlError(
            "older_reader_unsupported",
            "Target reader does not enforce handoff authorization records; export refused.",
        )

    exported = pak_snapshot
    # Mark authority as host-policy-gated so pre-patch v1 handoff_evidence readers
    # (which require authority == "llm_generated") also fail closed without updates.
    exported["authority"] = "host_policy_gated"
    exported[AUTHORIZATION_CONTROL_FIELD] = {
        "schema_version": AUTHORIZATION_RECORD_SCHEMA_VERSION,
        "required_capability": AUTHORIZATION_RECORD_CAPABILITY,
        "requires_host_policy_check": True,
        "restriction_present": any(
            row.state in ("withdrawn", "blocked", "limited") for row in history
        ),
        "grants_transferred": False,
        "history_digest": history_digest(history),
    }
    return exported


def _check_authorization_control(
    pak: Mapping[str, Any],
    history: tuple[Instruction, ...],
    manifest_ctrl: Mapping[str, Any] | None = None,
) -> bool:
    """Verify wire-level ``authorization_control`` in O(N) against append-only host history."""
    pak_ctrl = pak.get(AUTHORIZATION_CONTROL_FIELD)
    if manifest_ctrl is None and pak_ctrl is None:
        return True
    if manifest_ctrl is not None and not isinstance(manifest_ctrl, Mapping):
        return False
    if pak_ctrl is not None and not isinstance(pak_ctrl, Mapping):
        return False
    if manifest_ctrl is not None and pak_ctrl is not None and dict(manifest_ctrl) != dict(pak_ctrl):
        return False
    ctrl = manifest_ctrl if manifest_ctrl is not None else pak_ctrl
    if not isinstance(ctrl, Mapping) or set(ctrl.keys()) != _CONTROL_KEYS:
        return False
    if (
        type(ctrl["schema_version"]) is not int
        or ctrl["schema_version"] != AUTHORIZATION_RECORD_SCHEMA_VERSION
        or ctrl["required_capability"] != AUTHORIZATION_RECORD_CAPABILITY
        or ctrl["requires_host_policy_check"] is not True
        or ctrl["grants_transferred"] is not False
        or type(ctrl["restriction_present"]) is not bool
        or type(ctrl["history_digest"]) is not str
    ):
        return False
    if _validate_history(history) is None:
        return False
    expected = ctrl["history_digest"]
    hasher = hashlib.sha256(b"[")
    saw_restriction = False
    for idx, row in enumerate(history):
        if idx:
            hasher.update(b",")
        hasher.update(_serialize_instruction(row).encode("utf-8"))
        if row.state in ("withdrawn", "blocked", "limited"):
            saw_restriction = True
        snapshot = hasher.copy()
        snapshot.update(b"]")
        if snapshot.hexdigest() == expected:
            if ctrl["restriction_present"] != saw_restriction:
                return False
            return True
    return False


def _may_request(current: Current, now: datetime) -> bool:
    """A lift affects only an identified decision from the same authority."""
    active = _validate_history(current.history)
    if active is None:
        return False
    if type(current.satisfied) is not frozenset or not all(map(_identifier, current.satisfied)):
        return False

    applicable = [r for r in active.values() if r.effect == current.effect]
    return bool(applicable) and all(
        r.expires.astimezone(timezone.utc) > now
        and r.state not in ("blocked", "withdrawn")
        and current.satisfied.issuperset(r.conditions)
        for r in applicable
    )


@dataclass(frozen=True, repr=False)
class Loaded:
    """Host-private receipt. Never pass the history, trust or conditions to a client."""

    scope: Scope
    effect: Effect
    manifest_sha256: str
    history: tuple[Instruction, ...] = field(repr=False)


def _usable_task(pak: Mapping[str, Any], scope: Scope) -> bool:
    if pak.get("pak_type") != "handoff":
        return False
    source = pak.get("source", {})
    if not isinstance(source, Mapping):
        return False

    def complete(task: Any) -> bool:
        # A partially clipped follow-up is still counted as present and does
        # not set objective_shortened. Its trailing conditions can be missing.
        return type(task) is str and bool(task.strip()) and "[shortened]" not in task

    if "reroute_metadata" not in pak:
        if source.get("platform") == "tokenpak_reroute":
            return False
        return complete(pak.get("next_task"))
    data = pak["reroute_metadata"]
    if not isinstance(data, Mapping):
        return False
    task = data.get("next_task")
    return (
        data.get("source_session_id") == scope.source_session
        and data.get("objective_status") == "selected"
        and data.get("objective_shortened") is False
        and data.get("request_truncated") is False
        and data.get("candidates_shortened") is not True
        and complete(task)
        and data.get("uncertain_effects") == []
        and data.get("constraints_shortened") is False
        and all(
            type(data.get(key)) is int and data[key] == 0
            for key in (
                "candidates_omitted",
                "attachments_omitted",
                "follow_ups_omitted",
                "constraints_omitted",
            )
        )
    )


def load_for_review(
    envelope: SignedHandoffEnvelopeV2,
    scope: Scope,
    effect: Effect,
    current: Callable[[], Current],
    *,
    now: datetime | None = None,
) -> Loaded | None:
    """Verify a signed handoff and its independently supplied restriction history.

    A successful check has no spend, transfer or execution rights. The host
    must use its own authenticated scope, current clock and exact effect.
    """
    try:
        record = current()
        at = now if now is not None else datetime.now(timezone.utc)
        if (
            type(record) is not Current
            or record.complete is not True
            or record.recipient_can_enforce is not True
            or record.scope != scope
            or record.effect != effect
            or at.tzinfo is None
            or at.utcoffset() is None
            or record.manifest_sha256 != envelope.manifest_sha256
        ):
            return None
        at = at.astimezone(timezone.utc)
        manifest = _verify_handoff_v2_envelope(
            envelope,
            trust=record.trust,
            expected_project=scope.project,
            expected_workspace=scope.workspace,
            expected_recipient=scope.recipient,
            expected_revision=scope.revision,
            now=at,
            allow_authorization_control=True,
        )
        if (
            manifest.source_session != scope.source_session
            or manifest.continuation_pak_sha256 != record.pak_sha256
            or not _usable_task(manifest.continuation_pak, scope)
            or not _check_authorization_control(
                manifest.continuation_pak, record.history, manifest.authorization_control
            )
            or not _may_request(record, at)
        ):
            return None
        return Loaded(scope, effect, envelope.manifest_sha256, record.history)
    except Exception:
        # A failed lookup, invalid clock or rejected envelope has one opaque result.
        return None


def before_request(
    receipt: Loaded | None,
    envelope: SignedHandoffEnvelopeV2,
    scope: Scope,
    effect: Effect,
    current: Callable[[], Current],
    *,
    now: datetime | None = None,
) -> Literal["stop", "needs_fresh_approval"]:
    """Recheck immediately before requesting a new approval for this exact effect."""
    if type(receipt) is not Loaded:
        return "stop"
    updated = load_for_review(envelope, scope, effect, current, now=now)
    if (
        updated is None
        or receipt.scope != scope
        or receipt.effect != effect
        or receipt.manifest_sha256 != updated.manifest_sha256
        or not receipt.history
        or updated.history[: len(receipt.history)] != receipt.history
    ):
        return "stop"
    return "needs_fresh_approval"

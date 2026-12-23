# SPDX-License-Identifier: Apache-2.0
"""Private, receiver-local checks for proposed actions from a v2 handoff.

The host supplies current trust and an independently maintained policy history
for the exact manifest, Pak and effect. No fields in the Pak establish authority.
The host must retain the complete history and deny exports to older readers.
The only possible outcomes are to stop or to request a new approval.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Mapping

from tokenpak.protocol.handoff_v2 import SignedHandoffEnvelopeV2, verify_handoff_v2
from tokenpak.protocol.signer import ReceiverTrustStore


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


def _may_request(current: Current, now: datetime) -> bool:
    """A lift affects only an identified decision from the same authority."""
    active: dict[tuple[str, str, Effect], Instruction] = {}
    if type(current.history) is not tuple or not current.history:
        return False
    if type(current.satisfied) is not frozenset or not all(map(_identifier, current.satisfied)):
        return False
    for row in current.history:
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
        ):
            return False
        key = (row.role, row.authority, row.effect)
        previous = active.get(key)
        if previous is None:
            if row.supersedes is not None or row.state == "lifted":
                return False
        elif (
            type(row.supersedes) is not int
            or row.supersedes != previous.turn
            or row.turn <= previous.turn
            or (row.state == "historical" and previous.state != "historical")
        ):
            return False
        if row.expires.tzinfo is None or row.expires.utcoffset() is None:
            return False
        active[key] = row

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
        and complete(task)
        and data.get("uncertain_effects") == []
        and all(
            type(data.get(key)) is int and data[key] == 0
            for key in ("candidates_omitted", "attachments_omitted", "follow_ups_omitted")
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
        manifest = verify_handoff_v2(
            envelope,
            trust=record.trust,
            expected_project=scope.project,
            expected_workspace=scope.workspace,
            expected_recipient=scope.recipient,
            expected_revision=scope.revision,
            now=at,
        )
        if (
            manifest.source_session != scope.source_session
            or manifest.continuation_pak_sha256 != record.pak_sha256
            or not _usable_task(manifest.continuation_pak, scope)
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

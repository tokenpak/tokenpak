# SPDX-License-Identifier: Apache-2.0
"""Opt-in local evidence transfer from a private, host-owned v2 mailbox."""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping
from dataclasses import astuple, dataclass
from hashlib import sha256

from tokenpak.context.bridge import (
    _MAX_ENVELOPE_BYTES,
    ContextBridge,
    HandoffMailbox,
    ReceiverBinding,
    _is_link_or_junction,
)
from tokenpak.context.store import ContextStore
from tokenpak.protocol.handoff_v2 import SignedHandoffEnvelopeV2, verify_handoff_v2
from tokenpak.protocol.signer import ReceiverTrustStore

from ._task_access import Actor, Task
from ._task_events import Draft, TaskMailbox, _event_id
from ._task_messages import load_request

__all__: list[str] = []

_MAX_BYTES = 16_384


def evidence_facts(draft: Draft) -> dict[str, str]:
    """The sender signs the complete immutable draft, including the exact recipient."""
    if draft.revision is None:
        raise ValueError("Missing evidence revision")
    wire = json.dumps(astuple(draft), separators=(",", ":")).encode("ascii")
    return {"task_message_v1": sha256(wire).hexdigest()}


def local_destination(binding: ReceiverBinding) -> str:
    """The policy names an opaque destination for this exact workspace mailbox."""
    return sha256(binding.mailbox_id.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EvidencePin:
    """Host-approved identity and complete provenance, in signed manifest order."""

    manifest_sha256: str
    artifact: str
    sources: tuple[str, ...]

    def __post_init__(self) -> None:
        if type(self.sources) is not tuple or len(self.sources) > 8:
            raise ValueError("Invalid source list")
        for digest in (self.manifest_sha256, self.artifact, *self.sources):
            _event_id(digest)
        if len({self.artifact, *self.sources}) != len(self.sources) + 1:
            raise ValueError("Repeated evidence digest")


class TaskEvidence:
    """Only a trusted host supplies this receiver, its private storage and pins."""

    def __init__(
        self, task: Task, actor: Actor, binding: ReceiverBinding, pins: Mapping[str, EvidencePin]
    ) -> None:
        if (
            binding.harness != actor.client
            or binding.project != task.project
            or not binding.workspace.startswith("ws:")
            or binding.mailbox_id != f"agent:{actor.client}@{binding.workspace[3:]}"
            or not all(
                p.is_absolute()
                for p in (binding.trust_path, binding.mailbox_dir, binding.ctx_store_path)
            )
        ):
            raise ValueError("Invalid local evidence receiver")
        self._task, self._actor, self._binding = task, actor, binding
        self._pins = dict(pins)
        for event_id, pin in self._pins.items():
            _event_id(event_id)
            if type(pin) is not EvidencePin:
                raise ValueError("Invalid evidence pin")
        # Claims never use a public task ID, a real client session or a shared namespace.
        self._namespace = secrets.token_bytes(32)

    def read(self, mailbox: TaskMailbox, event_id: str) -> dict:
        draft = mailbox.evidence_target(event_id)
        pin = self._pins.get(event_id)
        if pin is None or (draft.task, draft.recipient) != (self._task, self._actor):
            raise PermissionError("Evidence unavailable")
        body = mailbox.session.read_evidence(
            draft.sender,
            local_destination(self._binding),
            (pin.artifact, *pin.sources),
            lambda: self._resolve(draft, pin),
        )
        return {
            "event_id": event_id,
            "revision": draft.revision,
            "sha256": pin.artifact,
            "body": body,
            "untrusted": True,
            "independently_resolved": None,
        }

    def _resolve(self, draft: Draft, pin: EvidencePin) -> str:
        binding = self._binding
        event_id = draft.event_id
        path = HandoffMailbox(binding.mailbox_dir).discover_exact_id(event_id)
        if path is None or any(
            not p.is_file() or _is_link_or_junction(p)
            for p in (binding.ctx_store_path, binding.trust_path)
        ):
            raise PermissionError("Evidence unavailable")
        # Verify and claim the same immutable bytes. A second file lookup between
        # these checks could claim an unapproved manifest with the same name.
        with path.open("rb") as stream:
            raw = stream.read(_MAX_ENVELOPE_BYTES + 1)
        if len(raw) > _MAX_ENVELOPE_BYTES:
            raise PermissionError("Evidence unavailable")
        envelope = SignedHandoffEnvelopeV2.from_dict(load_request(raw.decode("utf-8")))
        if envelope.manifest_sha256 != pin.manifest_sha256:
            raise PermissionError("Evidence unavailable")
        expected = dict(
            expected_project=binding.project,
            expected_workspace=binding.workspace,
            expected_recipient=binding.mailbox_id,
            expected_revision=draft.revision,
        )
        trust = ReceiverTrustStore.load(binding.trust_path)
        manifest = verify_handoff_v2(envelope, trust=trust, **expected)
        if (
            manifest.manifest_id != event_id
            or manifest.issuer != draft.sender.principal
            or manifest.source_session != draft.sender.session
            or manifest.required_facts != evidence_facts(draft)
            or tuple(a.sha256 for a in manifest.artifacts) != (pin.artifact, *pin.sources)
            or not 0 < manifest.artifacts[0].bytes_len <= _MAX_BYTES
        ):
            raise PermissionError("Evidence unavailable")
        bridge = ContextBridge(ContextStore(binding.ctx_store_path))
        claim = sha256(self._namespace + pin.manifest_sha256.encode("ascii")).hexdigest()

        def claim_all() -> None:
            bridge.verify_and_claim_handoff(
                envelope,
                trust=ReceiverTrustStore.load(binding.trust_path),
                expected_manifest_id=event_id,
                claim_session_id=claim,
                **expected,
            )

        claim_all()
        body = bridge.resolve_claimed_artifact(
            pin.artifact, claim_session_id=claim, max_bytes=_MAX_BYTES
        )
        if len(body) != manifest.artifacts[0].bytes_len or sha256(body).hexdigest() != pin.artifact:
            raise PermissionError("Evidence unavailable")
        # Include source withdrawals and trust changes during the bounded pull.
        claim_all()
        return body.decode("utf-8")

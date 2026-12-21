# SPDX-License-Identifier: Apache-2.0
"""Verified cross-agent ``ContextBridge`` uniting signed v2 handoffs with ``ContextStore``.

Design guarantees:
- Publishing validates and signs the manifest BEFORE committing artifacts
  atomically under an isolated, immutable, ``claim_only=True`` parent grant
  bound to ``(issuer, manifest_id, scope_project, workspace)``. Unclaimed parent
  grants can NEVER be resolved directly.
- Claiming verifies the detached Ed25519 signature, receiver trust policy,
  project/workspace/recipient/revision bindings, and expiry BEFORE atomically
  binding every artifact claim in a single SQLite transaction capped to
  ``min(parent.expires_at, manifest.expires_at)``.
- Revoking a manifest atomically cuts off ALL referenced artifacts and derived
  post-claim sessions without affecting unrelated manifests that share identical
  artifact bytes, and tombstones the manifest ID so it cannot be resurrected.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence

from tokenpak.context.codec import HandoffCodecError
from tokenpak.context.store import ChunkManifestEntry, ContextStore
from tokenpak.protocol.handoff_v2 import (
    ArtifactBinding,
    HandoffManifestV2,
    HandoffVerificationError,
    SignedHandoffEnvelopeV2,
    build_handoff_manifest_v2,
    sign_handoff_v2,
    verify_handoff_v2,
)
from tokenpak.protocol.signer import LocalSigner, ReceiverTrustStore


def _scope_binding(project: str, workspace: str) -> str:
    return f"{project}\x00{workspace}"


def _parse_iso_ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()


@dataclass(frozen=True)
class ArtifactPayload:
    """Raw artifact input published into ``ContextStore`` alongside a v2 handoff."""

    data: bytes
    kind: str = "artifact"
    summary: str = ""


@dataclass(frozen=True)
class ClaimedHandoff:
    """Verified and claimed handoff bound to one receiver session."""

    manifest: HandoffManifestV2
    claim_session_id: str
    artifact_entries: tuple[ChunkManifestEntry, ...] = ()

    @property
    def artifact_uris(self) -> tuple[str, ...]:
        return tuple(f"ctx://{entry.sha256}" for entry in self.artifact_entries)


class ContextBridge:
    """Cross-agent handoff bridge backed by ``ContextStore`` and signed v2 manifests."""

    def __init__(self, store: ContextStore) -> None:
        self.store = store

    def publish_handoff(
        self,
        *,
        signer: LocalSigner,
        recipient: str,
        scope_project: str,
        workspace: str,
        source_session: str,
        revision: str,
        continuation_pak: Mapping[str, Any],
        artifacts: Sequence[ArtifactPayload] = (),
        required_facts: Optional[Mapping[str, str]] = None,
        ttl_seconds: int = 3600,
        manifest_id: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> SignedHandoffEnvelopeV2:
        """Validate, sign, and atomically store a v2 handoff and its isolated artifact grants."""
        if not isinstance(recipient, str) or not recipient.strip() or recipient.strip() == "*":
            raise HandoffVerificationError(
                "invalid_recipient", "recipient must be non-empty and not '*'"
            )
        issued_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        ts = None if now is None else issued_dt.timestamp()
        mid = manifest_id or f"tpk-hv2-{uuid.uuid4().hex}"

        bindings: list[ArtifactBinding] = []
        raw_items: list[tuple[bytes, str, str]] = []
        seen_digests: set[str] = set()
        for item in artifacts:
            if not isinstance(item, ArtifactPayload):
                raise TypeError("artifacts entries must be ArtifactPayload instances")
            if not isinstance(item.data, (bytes, bytearray)):
                raise HandoffCodecError("invalid_body", "artifact data must be bytes")
            raw = bytes(item.data)
            digest = hashlib.sha256(raw).hexdigest()
            if digest in seen_digests:
                continue
            seen_digests.add(digest)
            summary = item.summary.strip()[:200]
            raw_items.append((raw, item.kind, summary))
            bindings.append(
                ArtifactBinding(
                    sha256=digest,
                    kind=item.kind,
                    bytes_len=len(raw),
                    summary=summary,
                )
            )

        # Build and sign the manifest BEFORE mutating ContextStore so any
        # validation or signing error leaves zero persisted grants.
        manifest = build_handoff_manifest_v2(
            issuer=signer.issuer,
            recipient=recipient.strip(),
            scope_project=scope_project,
            workspace=workspace,
            source_session=source_session,
            revision=revision,
            continuation_pak=continuation_pak,
            artifacts=tuple(bindings),
            required_facts=required_facts,
            ttl_seconds=ttl_seconds,
            manifest_id=mid,
            now=issued_dt,
        )
        envelope = sign_handoff_v2(manifest, signer)

        # Always register the manifest identity atomically in ContextStore —
        # even for zero-artifact manifests — so ownership and revocation
        # tombstones remain authoritative across restarts and writers.
        self.store.put_batch_atomic(
            raw_items,
            writer=signer.issuer,
            recipients=[recipient.strip()],
            ttl_s=float(ttl_seconds),
            now=ts,
            expires_at=_parse_iso_ts(manifest.expires),
            grant_id=manifest.manifest_id,
            claim_only=True,
            scope_binding=_scope_binding(manifest.scope_project, manifest.workspace),
        )
        return envelope

    def verify_and_claim_handoff(
        self,
        envelope: SignedHandoffEnvelopeV2 | Mapping[str, Any],
        *,
        trust: ReceiverTrustStore | Mapping[str, Any],
        expected_project: str,
        expected_workspace: str,
        expected_recipient: str,
        claim_session_id: str,
        expected_revision: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> ClaimedHandoff:
        """Verify *envelope* fail-closed, then atomically bind every artifact claim."""
        if (
            not isinstance(claim_session_id, str)
            or not claim_session_id.strip()
            or claim_session_id.strip() == "*"
        ):
            raise HandoffVerificationError(
                "invalid_claim_session", "claim_session_id must be non-empty and not '*'"
            )
        claimer = claim_session_id.strip()
        check_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        store_now = None if now is None else check_dt.timestamp()

        manifest = verify_handoff_v2(
            envelope,
            trust=trust,
            expected_project=expected_project,
            expected_workspace=expected_workspace,
            expected_recipient=expected_recipient,
            expected_revision=expected_revision,
            now=check_dt,
        )

        manifest_expires_ts = _parse_iso_ts(manifest.expires)
        try:
            claimed_entries = self.store.claim_grants_atomic(
                [art.sha256 for art in manifest.artifacts],
                parent_grant_id=manifest.manifest_id,
                recipient=expected_recipient.strip(),
                claim_recipient=claimer,
                expected_writer=manifest.issuer,
                max_expires_at=manifest_expires_ts,
                scope_binding=_scope_binding(manifest.scope_project, manifest.workspace),
                now=store_now,
            )
        except HandoffCodecError as exc:
            raise HandoffVerificationError(
                "artifact_unavailable",
                f"Manifest artifacts unavailable or revoked ({exc.code})",
            ) from exc

        return ClaimedHandoff(
            manifest=manifest,
            claim_session_id=claimer,
            artifact_entries=tuple(claimed_entries),
        )

    def revoke_handoff(
        self,
        manifest_id: str,
        *,
        writer: str,
        digests: Optional[Sequence[str]] = None,
        trust: Optional[ReceiverTrustStore] = None,
        now: Optional[datetime] = None,
    ) -> int:
        """Revoke ALL artifacts of *manifest_id* (cutting off post-claim sessions) and trust.

        Verifies authoritative writer ownership and revokes in ``ContextStore``
        BEFORE mutating or saving *trust*, so an unauthorized writer can never
        pollute receiver trust while authorized revocations (including
        artifact-free manifests) stay tombstoned in both store and trust.
        """
        store_now = None if now is None else now.astimezone(timezone.utc).timestamp()
        # Always revoke every digest bound to this manifest_id in the store;
        # callers wanting partial withdrawal should call withdraw_artifact().
        _ = digests
        revoked = self.store.revoke_grant(
            manifest_id,
            writer=writer,
            digests=None,
            now=store_now,
        )
        if trust is not None:
            trust.revoke_manifest(manifest_id)
            if trust.path is not None:
                trust.save()
        return revoked

    def withdraw_artifact(
        self,
        manifest_id: str,
        digest: str,
        *,
        writer: str,
        now: Optional[datetime] = None,
    ) -> int:
        """Withdraw a single artifact from *manifest_id* without marking the whole manifest revoked."""
        store_now = None if now is None else now.astimezone(timezone.utc).timestamp()
        return self.store.revoke_grant(
            manifest_id,
            writer=writer,
            digests=[digest],
            now=store_now,
        )

    def resolve_claimed_artifact(
        self,
        ctx_uri_or_digest: str,
        *,
        claim_session_id: str,
        max_bytes: int = 16_384,
        now: Optional[datetime] = None,
    ) -> bytes:
        """Resolve a claimed ``ctx://<sha256>`` artifact strictly for *claim_session_id*."""
        digest = (
            ctx_uri_or_digest[len("ctx://") :]
            if ctx_uri_or_digest.startswith("ctx://")
            else ctx_uri_or_digest
        )
        store_now = None if now is None else now.astimezone(timezone.utc).timestamp()
        return self.store.resolve_chunk(
            digest,
            recipient=claim_session_id.strip(),
            max_bytes=max_bytes,
            now=store_now,
            require_claim=True,
        )


__all__ = [
    "ArtifactPayload",
    "ClaimedHandoff",
    "ContextBridge",
]

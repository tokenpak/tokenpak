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

import contextlib
import copy
import hashlib
import json
import os
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from tokenpak._paths import sqlite_uri
from tokenpak.context import _store_validation as _check
from tokenpak.context.codec import HandoffCodecError
from tokenpak.context.store import ChunkManifestEntry, ContextStore
from tokenpak.core.atomic_config_io import SymlinkPolicy, atomic_write_text, locked
from tokenpak.core.runtime._storage_safety import is_link as _storage_is_link
from tokenpak.protocol.handoff_v2 import (
    ArtifactBinding,
    HandoffManifestV2,
    HandoffVerificationError,
    SignedHandoffEnvelopeV2,
    _build_authorized_handoff_manifest_v2,
    _verify_handoff_v2_envelope,
    build_handoff_manifest_v2,
    sign_handoff_v2,
    verify_handoff_v2,
)
from tokenpak.protocol.signer import LocalSigner, ReceiverTrustStore

_HARNESS_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_EXACT_MANIFEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_RESERVED_AMBIGUOUS_IDS = frozenset({"latest", "active", "current", "last", "newest"})
_MAX_ENVELOPE_BYTES = 1_048_576


def _is_link_or_junction(path: Path) -> bool:
    """Return True if *path* is a symlink or Windows NTFS junction (Python 3.10+)."""
    if path.is_symlink():
        return True
    try:
        if _storage_is_link(path):
            return True
    except OSError:
        pass
    is_junc = getattr(path, "is_junction", None)
    if callable(is_junc):
        try:
            return bool(is_junc())
        except OSError:
            return False
    return False


def _manifest_filename(exact_id: str) -> str:
    """Return a 1:1 collision-free filename for *exact_id* across case-insensitive filesystems."""
    digest = hashlib.sha256(exact_id.encode("utf-8")).hexdigest()
    return f"{digest}.handoff.v2.json"


def canonical_workspace_path(workspace_path: str | Path) -> str:
    """Return a canonical normalized workspace path string for stable hashing."""
    raw = str(workspace_path).strip()
    if not raw:
        raise ValueError("workspace_path must be non-empty")
    resolved = os.path.realpath(os.path.expanduser(raw))
    if os.name == "nt":
        resolved = resolved.replace("\\", "/").lower()
    return resolved.rstrip("/") or "/"


def workspace_digest(workspace_path: str | Path) -> str:
    """Return a collision-resistant 16-hex digest uniquely identifying *workspace_path*."""
    canon = canonical_workspace_path(workspace_path)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]


def workspace_mailbox_id(harness: str, workspace_path: str | Path) -> str:
    """Build the non-colliding future-session mailbox address ``agent:<harness>@<workspace-digest>``."""
    norm = (harness or "").strip().lower()
    if not _HARNESS_NAME_RE.fullmatch(norm):
        raise ValueError(f"Invalid harness name for mailbox address: {harness!r}")
    return f"agent:{norm}@{workspace_digest(workspace_path)}"


@dataclass(frozen=True)
class ReceiverBinding:
    """Receiver identity bound strictly outside the LLM (launch / MCP environment)."""

    harness: str
    workspace: str
    project: str
    mailbox_id: str
    trust_path: Path
    mailbox_dir: Path
    ctx_store_path: Path


def resolve_receiver_binding(
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[ReceiverBinding]:
    """Read receiver harness/workspace/project/trust binding from launch/MCP env.

    Returns ``None`` when the receiver handoff binding is not configured.
    Never reads receiver identity from LLM-supplied tool arguments.
    """
    env = os.environ if environ is None else environ
    trust_raw = (env.get("TOKENPAK_HANDOFF_TRUST_FILE") or "").strip()
    workspace_raw = (env.get("TOKENPAK_WORKSPACE") or "").strip()
    project_raw = (env.get("TOKENPAK_PROJECT") or "").strip()
    harness_raw = (
        (
            env.get("TOKENPAK_HARNESS")
            or env.get("TOKENPAK_CLIENT")
            or env.get("TOKENPAK_TOOL")
            or ""
        )
        .strip()
        .lower()
    )
    if not (trust_raw and workspace_raw and project_raw and harness_raw):
        return None
    if not _HARNESS_NAME_RE.fullmatch(harness_raw):
        return None

    ws_id = workspace_digest(workspace_raw)
    mailbox = f"agent:{harness_raw}@{ws_id}"
    ws_scope = f"ws:{ws_id}"

    from tokenpak import _paths

    mailbox_raw = (env.get("TOKENPAK_HANDOFF_MAILBOX_DIR") or "").strip()
    mailbox_dir = Path(mailbox_raw) if mailbox_raw else _paths.under("companion", "handoffs", "v2")
    store_raw = (env.get("TOKENPAK_CTX_STORE") or "").strip()
    if store_raw:
        ctx_store_path = Path(store_raw)
    else:
        ctx_store_path = _paths.under("ctx_store.db")
        chosen = str(env.get(_paths.ENV_VAR) or "").strip()
        if not chosen and not ctx_store_path.is_file():
            ctx_store_path = _paths.resolve_existing("ctx_store.db") or ctx_store_path

    return ReceiverBinding(
        harness=harness_raw,
        workspace=ws_scope,
        project=project_raw,
        mailbox_id=mailbox,
        trust_path=Path(trust_raw),
        mailbox_dir=mailbox_dir,
        ctx_store_path=ctx_store_path,
    )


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

    def _prepare_handoff(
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
        authorization_history: Optional[tuple[Any, ...]] = None,
        authorization_complete: bool = False,
        target_reader: Any = None,
    ) -> tuple[SignedHandoffEnvelopeV2, HandoffManifestV2, dict[str, Any]]:
        """Validate and sign a v2 handoff without committing grants yet."""
        if not isinstance(recipient, str) or not recipient.strip() or recipient.strip() == "*":
            raise HandoffVerificationError(
                "invalid_recipient", "recipient must be non-empty and not '*'"
            )
        issued_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        ts = None if now is None else issued_dt.timestamp()
        mid = manifest_id or f"tpk-hv2-{uuid.uuid4().hex}"

        from tokenpak.protocol._handoff_limits import (
            ExportControlError,
            _is_reroute_pak,
            requires_authorization_export,
        )

        if not isinstance(continuation_pak, Mapping):
            raise ExportControlError("invalid_handoff", "continuation_pak must be a mapping.")
        try:
            pak_snapshot = copy.deepcopy(dict(continuation_pak))
        except Exception as exc:
            raise ExportControlError(
                "invalid_handoff", f"continuation_pak could not be snapshotted: {exc}"
            ) from None
        if pak_snapshot.get("local_seed_only") is True or (
            pak_snapshot.get("pak_type") != "handoff"
            and (
                _is_reroute_pak(pak_snapshot) or pak_snapshot.get("authorization_required") is True
            )
        ):
            raise ExportControlError(
                "local_seed_not_exportable",
                "Non-portable local reroute seed records cannot be published via ContextBridge.",
            )
        if _is_reroute_pak(pak_snapshot):
            if (
                not isinstance(source_session, str)
                or not source_session
                or source_session != source_session.strip()
            ):
                raise ExportControlError(
                    "source_session_required",
                    "Reroute handoff publication requires an exact, non-empty source_session.",
                )
            pak_meta = pak_snapshot.get("reroute_metadata")
            if not isinstance(pak_meta, Mapping):
                raise ExportControlError(
                    "source_session_required",
                    "Reroute handoff publication requires mapping reroute_metadata with exact source_session_id.",
                )
            pak_session = pak_meta.get("source_session_id")
            if (
                not isinstance(pak_session, str)
                or not pak_session
                or pak_session != pak_session.strip()
            ):
                raise ExportControlError(
                    "source_session_required",
                    "Reroute handoff publication requires an exact, non-empty string reroute_metadata.source_session_id.",
                )
            if pak_session != source_session:
                raise ExportControlError(
                    "source_session_mismatch",
                    "Pak reroute_metadata.source_session_id does not match handoff source_session.",
                )

        needs_authz_export = (
            authorization_history is not None
            or target_reader is not None
            or authorization_complete
            or requires_authorization_export(pak_snapshot)
        )
        authz_ctrl: Optional[dict[str, Any]] = None
        pak_for_manifest: Mapping[str, Any] = pak_snapshot
        if needs_authz_export:
            from tokenpak.protocol._handoff_limits import (
                AUTHORIZATION_CONTROL_FIELD,
                Scope,
                export_handoff_for_reader,
            )

            export_scope = Scope(
                project=scope_project,
                workspace=workspace,
                recipient=recipient.strip(),
                revision=revision,
                source_session=source_session,
            )
            exported_pak = export_handoff_for_reader(
                pak_snapshot,
                scope=export_scope,
                history=authorization_history if authorization_history is not None else (),
                complete=authorization_complete,
                reader=target_reader,
            )
            pak_for_manifest = exported_pak
            authz_ctrl = dict(exported_pak[AUTHORIZATION_CONTROL_FIELD])

        bindings: list[ArtifactBinding] = []
        raw_items: list[tuple[bytes, str, str]] = []
        seen_digests: set[str] = set()
        summaries: list[str] = []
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
            # A part of a key looks like no key, so the check gets the complete text.
            summaries.append(item.summary)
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

        if authz_ctrl is not None:
            manifest = _build_authorized_handoff_manifest_v2(
                issuer=signer.issuer,
                recipient=recipient.strip(),
                scope_project=scope_project,
                workspace=workspace,
                source_session=source_session,
                revision=revision,
                continuation_pak=pak_for_manifest,
                authorization_control=authz_ctrl,
                artifacts=tuple(bindings),
                required_facts=required_facts,
                ttl_seconds=ttl_seconds,
                manifest_id=mid,
                now=issued_dt,
            )
        else:
            manifest = build_handoff_manifest_v2(
                issuer=signer.issuer,
                recipient=recipient.strip(),
                scope_project=scope_project,
                workspace=workspace,
                source_session=source_session,
                revision=revision,
                continuation_pak=pak_for_manifest,
                artifacts=tuple(bindings),
                required_facts=required_facts,
                ttl_seconds=ttl_seconds,
                manifest_id=mid,
                now=issued_dt,
            )
        _check.no_credential(manifest.to_dict(), *summaries, *(raw for raw, _, _ in raw_items))
        envelope = sign_handoff_v2(manifest, signer)
        commit_kwargs = {
            "raw_items": raw_items,
            "writer": signer.issuer,
            "recipients": [recipient.strip()],
            "ttl_s": float(ttl_seconds),
            "now": ts,
            "expires_at": _parse_iso_ts(manifest.expires),
            "grant_id": manifest.manifest_id,
            "claim_only": True,
            "scope_binding": _scope_binding(manifest.scope_project, manifest.workspace),
        }
        return envelope, manifest, commit_kwargs

    def _commit_prepared_handoff(self, commit_kwargs: Mapping[str, Any]) -> None:
        self.store.put_batch_atomic(
            commit_kwargs["raw_items"],
            writer=commit_kwargs["writer"],
            recipients=commit_kwargs["recipients"],
            ttl_s=commit_kwargs["ttl_s"],
            now=commit_kwargs["now"],
            expires_at=commit_kwargs["expires_at"],
            grant_id=commit_kwargs["grant_id"],
            claim_only=commit_kwargs["claim_only"],
            scope_binding=commit_kwargs["scope_binding"],
        )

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
        authorization_history: Optional[tuple[Any, ...]] = None,
        authorization_complete: bool = False,
        target_reader: Any = None,
    ) -> SignedHandoffEnvelopeV2:
        """Validate, sign, and atomically store a v2 handoff and its isolated artifact grants."""
        envelope, _manifest, commit_kwargs = self._prepare_handoff(
            signer=signer,
            recipient=recipient,
            scope_project=scope_project,
            workspace=workspace,
            source_session=source_session,
            revision=revision,
            continuation_pak=continuation_pak,
            artifacts=artifacts,
            required_facts=required_facts,
            ttl_seconds=ttl_seconds,
            manifest_id=manifest_id,
            now=now,
            authorization_history=authorization_history,
            authorization_complete=authorization_complete,
            target_reader=target_reader,
        )
        self._commit_prepared_handoff(commit_kwargs)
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
        expected_manifest_id: Optional[str] = None,
        now: Optional[datetime] = None,
        authorization_effect: Any = None,
        authorization_current: Optional[Callable[[], Any]] = None,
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

        if authorization_effect is not None or authorization_current is not None:
            if authorization_effect is None or authorization_current is None:
                raise HandoffVerificationError(
                    "authorization_denied",
                    "Both authorization_effect and authorization_current are required",
                )
            env_obj = (
                envelope
                if isinstance(envelope, SignedHandoffEnvelopeV2)
                else SignedHandoffEnvelopeV2.from_dict(envelope)
            )
            manifest = _verify_handoff_v2_envelope(
                env_obj,
                trust=trust,
                expected_project=expected_project,
                expected_workspace=expected_workspace,
                expected_recipient=expected_recipient,
                expected_revision=expected_revision,
                now=check_dt,
                allow_authorization_control=True,
            )
            from tokenpak.protocol._handoff_limits import Scope, load_for_review

            review_scope = Scope(
                project=expected_project,
                workspace=expected_workspace,
                recipient=expected_recipient,
                revision=manifest.revision,
                source_session=manifest.source_session,
            )
            if (
                load_for_review(
                    env_obj,
                    review_scope,
                    authorization_effect,
                    authorization_current,
                    now=check_dt,
                )
                is None
            ):
                raise HandoffVerificationError(
                    "authorization_denied",
                    "Host authorization policy denied claiming this handoff",
                )
        else:
            manifest = verify_handoff_v2(
                envelope,
                trust=trust,
                expected_project=expected_project,
                expected_workspace=expected_workspace,
                expected_recipient=expected_recipient,
                expected_revision=expected_revision,
                now=check_dt,
            )
        if expected_manifest_id is not None and manifest.manifest_id != expected_manifest_id:
            raise HandoffVerificationError(
                "manifest_id_mismatch",
                f"Envelope manifest_id {manifest.manifest_id!r} != requested {expected_manifest_id!r}",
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


def _safe_exact_manifest_id(manifest_id: str) -> str:
    raw = (manifest_id or "").strip()
    if (
        not raw
        or raw.lower() in _RESERVED_AMBIGUOUS_IDS
        or "/" in raw
        or "\\" in raw
        or ".." in raw
        or not _EXACT_MANIFEST_ID_RE.fullmatch(raw)
    ):
        raise HandoffVerificationError(
            "exact_id_required",
            f"Exact manifest_id is required (no aliases, substrings, or path segments): {manifest_id!r}",
        )
    return raw


def _load_store_revoked_manifest_ids(db_path: Path) -> Optional[frozenset[str]]:
    """Read revoked manifest IDs strictly read-only without ever creating *db_path*.

    Returns ``None`` when an existing store file cannot be read so callers
    fail closed rather than advertising potentially revoked manifests.
    """
    if not db_path.is_file():
        return frozenset()
    if _is_link_or_junction(db_path):
        return None
    try:
        uri = sqlite_uri(db_path.resolve(), "mode=ro")
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            rows = conn.execute(
                "SELECT manifest_id FROM ctx_manifests WHERE revoked_at IS NOT NULL"
            ).fetchall()
            return frozenset(str(r[0]) for r in rows if r and r[0])
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return frozenset()
            return None
        finally:
            conn.close()
    except Exception:
        return None


class HandoffMailbox:
    """Future-session filesystem mailbox with strict exact-ID discovery and claim-on-load.

    Revocation boundary: revoking a manifest in the receiver's trust file
    blocks all future discovery and claims; cutting off already-claimed
    artifacts in ``resolve_ctx`` additionally requires authoritative store
    revocation via :meth:`ContextBridge.revoke_handoff`.
    """

    def __init__(self, mailbox_dir: Path, bridge: Optional[ContextBridge] = None) -> None:
        self.mailbox_dir = Path(mailbox_dir)
        self.bridge = bridge

    def _envelope_path(self, manifest_id: str) -> Path:
        exact_id = _safe_exact_manifest_id(manifest_id)
        if _is_link_or_junction(self.mailbox_dir):
            raise HandoffVerificationError(
                "symlink_refused", f"Refusing symlinked mailbox dir: {self.mailbox_dir}"
            )
        root = self.mailbox_dir.resolve()
        raw_candidate = root / _manifest_filename(exact_id)
        if _is_link_or_junction(raw_candidate):
            raise HandoffVerificationError(
                "symlink_refused", f"Refusing symlinked handoff: {raw_candidate}"
            )
        candidate = raw_candidate.resolve()
        if not candidate.is_relative_to(root):
            raise HandoffVerificationError("invalid_manifest_id", "Manifest path escapes mailbox")
        return raw_candidate

    @staticmethod
    def _mark_path(envelope_path: Path) -> Path:
        """The file that is there from before the envelope until after its grant."""
        return envelope_path.parent / ".locks" / f"{envelope_path.name}.unfinished"

    def publish_to_mailbox(
        self,
        *,
        signer: LocalSigner,
        target_harness: str,
        workspace_path: str | Path,
        scope_project: str,
        source_session: str,
        revision: str,
        continuation_pak: Mapping[str, Any],
        artifacts: Sequence[ArtifactPayload] = (),
        required_facts: Optional[Mapping[str, str]] = None,
        ttl_seconds: int = 3600,
        manifest_id: Optional[str] = None,
        now: Optional[datetime] = None,
        authorization_history: Optional[tuple[Any, ...]] = None,
        authorization_complete: bool = False,
        target_reader: Any = None,
    ) -> tuple[SignedHandoffEnvelopeV2, Path]:
        """Publish a signed v2 handoff to ``agent:<target_harness>@<workspace-digest>``."""
        if self.bridge is None:
            raise HandoffVerificationError(
                "bridge_unavailable", "ContextBridge required to publish"
            )
        mid = (
            _safe_exact_manifest_id(manifest_id)
            if manifest_id is not None
            else f"tpk-hv2-{uuid.uuid4().hex}"
        )
        # A missing mailbox cannot contain a duplicate. On Windows, resolving
        # a child while another publisher creates the directory can leave
        # only the child with an extended path prefix. Keep the later locked
        # check, and still validate dangling mailbox links here.
        if (
            os.path.lexists(self.mailbox_dir)
            and (known := self._envelope_path(mid)).exists()
            and not self._mark_path(known).exists()
        ):
            raise HandoffVerificationError(
                "manifest_exists", f"Handoff file already exists for manifest_id {mid!r}"
            )
        ws_id = workspace_digest(workspace_path)
        recipient = workspace_mailbox_id(target_harness, workspace_path)
        envelope, _manifest, commit_kwargs = self.bridge._prepare_handoff(
            signer=signer,
            recipient=recipient,
            scope_project=scope_project,
            workspace=f"ws:{ws_id}",
            source_session=source_session,
            revision=revision,
            continuation_pak=continuation_pak,
            artifacts=artifacts,
            required_facts=required_facts,
            ttl_seconds=ttl_seconds,
            manifest_id=mid,
            now=now,
            authorization_history=authorization_history,
            authorization_complete=authorization_complete,
            target_reader=target_reader,
        )
        # Serialize same-ID publications with an interprocess lock before
        # writing the envelope and committing SQLite grants, so concurrent
        # publishers never overwrite or unlink a winning publication's file.
        self.mailbox_dir.mkdir(parents=True, exist_ok=True)
        lock_dir = self.mailbox_dir.resolve() / ".locks"
        if _is_link_or_junction(lock_dir):
            raise HandoffVerificationError(
                "symlink_refused", f"Refusing symlinked mailbox lock dir: {lock_dir}"
            )
        out_path = self._envelope_path(mid)
        mark = self._mark_path(out_path)
        store = self.bridge.store
        text = json.dumps(envelope.to_dict(), sort_keys=True, indent=2) + "\n"
        # The mark names its signer and store, and the exact file that they are writing.
        owner = hashlib.sha256(
            f"{signer.public_key_b64}\n{store.db_path.resolve()}".encode("utf-8", "surrogatepass")
        ).hexdigest()
        with locked(
            out_path,
            timeout=5.0,
            state_dir=lock_dir,
            symlink_policy=SymlinkPolicy.REFUSE,
        ):
            if out_path.exists():
                old = owner + hashlib.sha256(out_path.read_bytes()).hexdigest()
                if (
                    not mark.is_file()
                    or mark.read_bytes() != old.encode()
                    or store._has_manifest(mid)
                ):
                    raise HandoffVerificationError(
                        "manifest_exists", f"Handoff file already exists for manifest_id {mid!r}"
                    )
                out_path.unlink()  # The next mark does not fit it.
            atomic_write_text(
                mark,
                owner + hashlib.sha256(text.encode()).hexdigest(),
                symlink_policy=SymlinkPolicy.REFUSE,
                mode=0o600,
            )
            atomic_write_text(out_path, text, symlink_policy=SymlinkPolicy.REFUSE, mode=0o600)
            if os.name != "nt":
                os.chmod(out_path, 0o600)
            try:
                self.bridge._commit_prepared_handoff(commit_kwargs)
            except Exception:
                try:
                    out_path.unlink(missing_ok=True)
                    mark.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            with contextlib.suppress(OSError):
                mark.unlink()
        return envelope, out_path

    def discover_exact_id(
        self,
        manifest_id: str,
        *,
        extra_pak_dirs: Sequence[Path] = (),
    ) -> Optional[Path]:
        """Locate an exact-ID signed v2 handoff file across mailbox + imported Pak dirs.

        Never matches prefixes, substrings, legacy ``.pak.json`` files, or
        ``latest`` / ``active`` aliases.
        """
        exact_id = _safe_exact_manifest_id(manifest_id)
        fname = _manifest_filename(exact_id)
        candidates: list[Path] = []
        if os.path.lexists(self.mailbox_dir):
            candidates.append(self._envelope_path(exact_id))
        for extra_dir in extra_pak_dirs:
            extra_path = Path(extra_dir)
            if not os.path.lexists(extra_path):
                continue
            if _is_link_or_junction(extra_path):
                raise HandoffVerificationError(
                    "symlink_refused", f"Refusing symlinked pak dir: {extra_path}"
                )
            root = extra_path.resolve()
            raw_cand = root / fname
            if _is_link_or_junction(raw_cand):
                raise HandoffVerificationError(
                    "symlink_refused", f"Refusing symlinked handoff: {raw_cand}"
                )
            cand = raw_cand.resolve()
            if cand.is_relative_to(root):
                candidates.append(raw_cand)
        for path in candidates:
            if _is_link_or_junction(path):
                raise HandoffVerificationError(
                    "symlink_refused", f"Refusing symlinked handoff: {path}"
                )
            if path.is_file():
                return path
        return None

    def list_for_receiver(
        self,
        binding: ReceiverBinding,
        *,
        extra_pak_dirs: Sequence[Path] = (),
        now: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """List verified, non-expired, non-revoked handoffs strictly for *binding*."""
        if not binding.trust_path.is_file() or _is_link_or_junction(binding.trust_path):
            return []
        try:
            trust = ReceiverTrustStore.load(binding.trust_path)
        except Exception:
            return []
        revoked_in_store = _load_store_revoked_manifest_ids(binding.ctx_store_path)
        if revoked_in_store is None:
            # Fail closed if an existing ContextStore cannot be read for
            # authoritative revocation state.
            return []
        search_dirs = [self.mailbox_dir, *(Path(d) for d in extra_pak_dirs)]
        seen: set[str] = set()
        results: list[dict[str, Any]] = []
        for directory in search_dirs:
            if _is_link_or_junction(directory) or not directory.is_dir():
                continue
            for fp in sorted(directory.glob("*.handoff.v2.json")):
                if _is_link_or_junction(fp):
                    continue
                try:
                    if fp.stat().st_size > _MAX_ENVELOPE_BYTES:
                        continue
                    raw = json.loads(fp.read_text(encoding="utf-8"))
                    manifest = verify_handoff_v2(
                        raw,
                        trust=trust,
                        expected_project=binding.project,
                        expected_workspace=binding.workspace,
                        expected_recipient=binding.mailbox_id,
                        now=now,
                    )
                except Exception:
                    continue
                if manifest.manifest_id in seen or manifest.manifest_id in revoked_in_store:
                    continue
                seen.add(manifest.manifest_id)
                results.append(
                    {
                        "manifest_id": manifest.manifest_id,
                        "issuer": manifest.issuer,
                        "recipient": manifest.recipient,
                        "scope_project": manifest.scope_project,
                        "workspace": manifest.workspace,
                        "source_session": manifest.source_session,
                        "revision": manifest.revision,
                        "issued": manifest.issued,
                        "expires": manifest.expires,
                        "artifact_count": len(manifest.artifacts),
                    }
                )
        return results

    def claim_exact_id(
        self,
        manifest_id: str,
        *,
        binding: ReceiverBinding,
        claim_session_id: str,
        expected_revision: Optional[str] = None,
        extra_pak_dirs: Sequence[Path] = (),
        now: Optional[datetime] = None,
        authorization_effect: Any = None,
        authorization_current: Optional[Callable[[], Any]] = None,
    ) -> ClaimedHandoff:
        """Verify an exact-ID signed v2 handoff against *binding* and claim into *claim_session_id*."""
        if self.bridge is None:
            raise HandoffVerificationError("bridge_unavailable", "ContextBridge required to claim")
        exact_id = _safe_exact_manifest_id(manifest_id)
        path = self.discover_exact_id(exact_id, extra_pak_dirs=extra_pak_dirs)
        if path is None:
            raise HandoffVerificationError(
                "handoff_not_found",
                f"No signed v2 handoff found with exact manifest_id {exact_id!r}",
            )
        if not binding.trust_path.is_file() or _is_link_or_junction(binding.trust_path):
            raise HandoffVerificationError(
                "trust_unavailable",
                f"Receiver trust store not found at {binding.trust_path}",
            )
        try:
            trust = ReceiverTrustStore.load(binding.trust_path)
        except Exception as exc:
            raise HandoffVerificationError(
                "trust_invalid", f"Failed to load receiver trust store: {exc}"
            ) from exc
        try:
            if path.stat().st_size > _MAX_ENVELOPE_BYTES:
                raise HandoffVerificationError(
                    "envelope_too_large", "Handoff envelope exceeds size limit"
                )
            raw = json.loads(path.read_text(encoding="utf-8"))
        except HandoffVerificationError:
            raise
        except Exception as exc:
            raise HandoffVerificationError("invalid_json", str(exc)) from exc
        return self.bridge.verify_and_claim_handoff(
            raw,
            trust=trust,
            expected_project=binding.project,
            expected_workspace=binding.workspace,
            expected_recipient=binding.mailbox_id,
            claim_session_id=claim_session_id,
            expected_revision=expected_revision,
            expected_manifest_id=exact_id,
            now=now,
            authorization_effect=authorization_effect,
            authorization_current=authorization_current,
        )


__all__ = [
    "ArtifactPayload",
    "ClaimedHandoff",
    "ContextBridge",
    "HandoffMailbox",
    "ReceiverBinding",
    "resolve_receiver_binding",
    "workspace_digest",
    "workspace_mailbox_id",
]

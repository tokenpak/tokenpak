# SPDX-License-Identifier: Apache-2.0
"""Signed ``tokenpak.local.handoff.v2`` hybrid manifest envelope and verifier.

Complements the untouched v1 verifier (:mod:`tokenpak.protocol.handoff_evidence`)
with a cryptographically signed, cross-agent handoff envelope that carries:
- Real ``scope.project`` (distinct from ``source_session``), ``workspace``,
  ``revision``, ``issued`` / ``expires`` UTC bounds, and exact ``recipient``.
- An inline continuation Pak bound by exact canonical SHA-256 digest.
- Zero or more ``ctx://<sha256>`` :class:`ArtifactBinding` references to
  content-addressed artifacts in ``ContextStore``.
- Detached Ed25519 signature verified strictly against a receiver-supplied
  trust registry (:class:`~tokenpak.protocol.signer.ReceiverTrustStore` or dict).
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence

from tokenpak.core._verified_json import digest, parse_json
from tokenpak.protocol.handoff_evidence import _utc
from tokenpak.protocol.signer import (
    LocalSigner,
    ReceiverTrustStore,
    verify_ed25519_signature,
)

HANDOFF_V2_PROFILE = "tokenpak.local.handoff.v2"
_HANDOFF_V2_AUTHZ_PROFILE = "tokenpak.local.handoff.v2.authz"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MANIFEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_FACT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


class HandoffVerificationError(ValueError):
    """Raised whenever a ``tokenpak.local.handoff.v2`` envelope fails verification."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = message


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _require_utf8_text(value: object, label: str, code: str = "invalid_field") -> str:
    if not isinstance(value, str):
        raise HandoffVerificationError(code, f"{label} must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise HandoffVerificationError(code, f"{label} must be valid UTF-8: {exc}") from exc
    return value


def _require_non_wildcard(value: object, label: str, code: str = "invalid_field") -> str:
    text = _require_utf8_text(value, label, code=code).strip()
    if not text or text != value or text == "*":
        raise HandoffVerificationError(code, f"{label} must be non-empty, trimmed, and not '*'")
    return text


def _format_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class ArtifactBinding:
    """Immutable binding from a signed handoff manifest to a ``ctx://`` artifact."""

    sha256: str
    kind: str = "artifact"
    bytes_len: int = 0
    summary: str = ""
    ctx_uri: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.sha256, str) or not _SHA256_RE.fullmatch(self.sha256):
            raise HandoffVerificationError(
                "invalid_artifact", f"Invalid artifact sha256: {self.sha256!r}"
            )
        expected_uri = f"ctx://{self.sha256}"
        if not self.ctx_uri:
            object.__setattr__(self, "ctx_uri", expected_uri)
        elif self.ctx_uri != expected_uri:
            raise HandoffVerificationError(
                "invalid_artifact",
                f"Artifact ctx_uri {self.ctx_uri!r} does not match sha256 {self.sha256}",
            )
        if type(self.bytes_len) is not int or self.bytes_len < 0:
            raise HandoffVerificationError(
                "invalid_artifact", "bytes_len must be a non-negative int"
            )
        _require_utf8_text(self.kind, "artifact.kind", code="invalid_artifact")
        _require_utf8_text(self.summary, "artifact.summary", code="invalid_artifact")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ctx_uri": self.ctx_uri,
            "sha256": self.sha256,
            "kind": self.kind,
            "bytes_len": self.bytes_len,
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ArtifactBinding":
        if not isinstance(data, Mapping):
            raise HandoffVerificationError("invalid_artifact", "Artifact binding must be an object")
        allowed = {"ctx_uri", "sha256", "kind", "bytes_len", "summary"}
        if set(data.keys()) != allowed:
            raise HandoffVerificationError("invalid_artifact", "Unexpected artifact binding fields")
        if (
            not isinstance(data["ctx_uri"], str)
            or not isinstance(data["sha256"], str)
            or not isinstance(data["kind"], str)
            or not isinstance(data["summary"], str)
        ):
            raise HandoffVerificationError(
                "invalid_artifact", "ctx_uri, sha256, kind, and summary must be strings"
            )
        return cls(
            ctx_uri=data["ctx_uri"],
            sha256=data["sha256"],
            kind=data["kind"],
            bytes_len=data["bytes_len"],
            summary=data["summary"],
        )


@dataclass(frozen=True)
class HandoffManifestV2:
    """Structured payload of a ``tokenpak.local.handoff.v2`` handoff envelope."""

    manifest_id: str
    issuer: str
    recipient: str
    scope_project: str
    workspace: str
    source_session: str
    revision: str
    issued: str
    expires: str
    continuation_pak: Mapping[str, Any]
    artifacts: tuple[ArtifactBinding, ...] = ()
    required_facts: Mapping[str, str] = field(default_factory=dict)
    profile: str = HANDOFF_V2_PROFILE
    continuation_pak_sha256: str = ""
    authorization_control: Optional[Mapping[str, Any]] = None

    def __post_init__(self) -> None:
        if self.authorization_control is not None:
            if self.profile != _HANDOFF_V2_AUTHZ_PROFILE:
                raise HandoffVerificationError(
                    "invalid_profile",
                    f"Authorization-controlled manifest requires {_HANDOFF_V2_AUTHZ_PROFILE!r}",
                )
            if (
                not isinstance(self.authorization_control, Mapping)
                or not self.authorization_control
            ):
                raise HandoffVerificationError(
                    "invalid_authorization_control",
                    "authorization_control must be a non-empty object",
                )
        elif self.profile != HANDOFF_V2_PROFILE:
            raise HandoffVerificationError(
                "invalid_profile", f"Unsupported profile: {self.profile!r}"
            )
        if not isinstance(self.manifest_id, str) or not _MANIFEST_ID_RE.fullmatch(self.manifest_id):
            raise HandoffVerificationError(
                "invalid_manifest_id", f"Invalid manifest_id: {self.manifest_id!r}"
            )
        _require_non_wildcard(self.issuer, "issuer")
        _require_non_wildcard(self.recipient, "recipient")
        _require_non_wildcard(self.scope_project, "scope.project")
        _require_non_wildcard(self.workspace, "workspace")
        _require_non_wildcard(self.source_session, "source_session")
        _require_non_wildcard(self.revision, "revision")
        # Validate UTC timestamps and issued < expires
        try:
            t_issued = _utc(self.issued)
            t_expires = _utc(self.expires)
        except Exception as exc:
            raise HandoffVerificationError("invalid_timestamp", str(exc)) from exc
        if t_expires <= t_issued:
            raise HandoffVerificationError("invalid_timestamp", "expires must be after issued")
        if not isinstance(self.continuation_pak, Mapping) or not self.continuation_pak:
            raise HandoffVerificationError(
                "invalid_continuation_pak", "continuation_pak must be a non-empty object"
            )
        pak_scope = self.continuation_pak.get("scope")
        if not isinstance(pak_scope, Mapping) or pak_scope.get("project") != self.scope_project:
            raise HandoffVerificationError(
                "scope_mismatch",
                "continuation_pak.scope.project must match manifest scope.project",
            )
        try:
            computed_pak_sha = digest(_canonical_json(dict(self.continuation_pak)))
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise HandoffVerificationError(
                "invalid_continuation_pak",
                f"continuation_pak cannot be UTF-8 encoded canonically: {exc}",
            ) from exc
        if not self.continuation_pak_sha256:
            object.__setattr__(self, "continuation_pak_sha256", computed_pak_sha)
        elif self.continuation_pak_sha256 != computed_pak_sha:
            raise HandoffVerificationError(
                "tampered_continuation_pak",
                "continuation_pak digest does not match continuation_pak_sha256",
            )
        if not isinstance(self.artifacts, tuple):
            object.__setattr__(self, "artifacts", tuple(self.artifacts))
        seen_digests: set[str] = set()
        for art in self.artifacts:
            if not isinstance(art, ArtifactBinding):
                raise HandoffVerificationError(
                    "invalid_artifact", "artifacts must be ArtifactBinding instances"
                )
            if art.sha256 in seen_digests:
                raise HandoffVerificationError(
                    "duplicate_artifact", f"Duplicate artifact digest in manifest: {art.sha256}"
                )
            seen_digests.add(art.sha256)
        for fact_id, fact_sha in self.required_facts.items():
            if not isinstance(fact_id, str) or not _FACT_ID_RE.fullmatch(fact_id):
                raise HandoffVerificationError("invalid_fact", f"Invalid fact id: {fact_id!r}")
            if not isinstance(fact_sha, str) or not _SHA256_RE.fullmatch(fact_sha):
                raise HandoffVerificationError(
                    "invalid_fact", f"Invalid fact digest for {fact_id!r}"
                )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "profile": self.profile,
            "manifest_id": self.manifest_id,
            "issuer": self.issuer,
            "recipient": self.recipient,
            "scope": {"project": self.scope_project},
            "workspace": self.workspace,
            "source_session": self.source_session,
            "revision": self.revision,
            "issued": self.issued,
            "expires": self.expires,
            "continuation_pak": dict(self.continuation_pak),
            "continuation_pak_sha256": self.continuation_pak_sha256,
            "artifacts": [a.to_dict() for a in self.artifacts],
            "required_facts": dict(self.required_facts),
        }
        if self.authorization_control is not None:
            payload["authorization_control"] = dict(self.authorization_control)
        return payload

    def to_wire(self) -> str:
        """Serialize to canonical JSON bytes-as-UTF-8 string for deterministic signing."""
        return _canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "HandoffManifestV2":
        if not isinstance(data, Mapping):
            raise HandoffVerificationError("invalid_manifest", "Manifest must be a JSON object")
        required_keys = {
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
        authz_keys = required_keys | {"authorization_control"}
        raw_profile = data.get("profile")
        expected_keys = authz_keys if raw_profile == _HANDOFF_V2_AUTHZ_PROFILE else required_keys
        if set(data.keys()) != expected_keys:
            raise HandoffVerificationError(
                "invalid_manifest",
                f"Manifest keys mismatch: expected {sorted(expected_keys)}",
            )
        scope = data["scope"]
        if not isinstance(scope, Mapping) or set(scope.keys()) != {"project"}:
            raise HandoffVerificationError(
                "invalid_scope", "scope must be {'project': <non-empty str>}"
            )
        raw_artifacts = data["artifacts"]
        if not isinstance(raw_artifacts, list):
            raise HandoffVerificationError("invalid_artifact", "artifacts must be a list")
        raw_facts = data["required_facts"]
        if not isinstance(raw_facts, Mapping):
            raise HandoffVerificationError("invalid_fact", "required_facts must be an object")
        str_fields = (
            "profile",
            "manifest_id",
            "issuer",
            "recipient",
            "workspace",
            "source_session",
            "revision",
            "issued",
            "expires",
            "continuation_pak_sha256",
        )
        for field_name in str_fields:
            if not isinstance(data[field_name], str):
                raise HandoffVerificationError(
                    "invalid_manifest",
                    f"Manifest field {field_name!r} must be a string",
                )
        if not isinstance(scope["project"], str):
            raise HandoffVerificationError("invalid_scope", "scope.project must be a string")
        authz_ctrl = data.get("authorization_control")
        if raw_profile == _HANDOFF_V2_AUTHZ_PROFILE and not isinstance(authz_ctrl, Mapping):
            raise HandoffVerificationError(
                "invalid_authorization_control",
                "authorization_control must be an object",
            )
        return cls(
            profile=data["profile"],
            manifest_id=data["manifest_id"],
            issuer=data["issuer"],
            recipient=data["recipient"],
            scope_project=scope["project"],
            workspace=data["workspace"],
            source_session=data["source_session"],
            revision=data["revision"],
            issued=data["issued"],
            expires=data["expires"],
            continuation_pak=data["continuation_pak"],
            continuation_pak_sha256=data["continuation_pak_sha256"],
            artifacts=tuple(ArtifactBinding.from_dict(a) for a in raw_artifacts),
            required_facts=dict(raw_facts),
            authorization_control=dict(authz_ctrl) if authz_ctrl is not None else None,
        )


@dataclass(frozen=True)
class SignedHandoffEnvelopeV2:
    """Detached-signature container carrying a canonical ``tokenpak.local.handoff.v2`` wire payload."""

    wire: str
    signature: str
    manifest_sha256: str
    profile: str = HANDOFF_V2_PROFILE

    def to_dict(self) -> dict[str, str]:
        return {
            "profile": self.profile,
            "wire": self.wire,
            "signature": self.signature,
            "manifest_sha256": self.manifest_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SignedHandoffEnvelopeV2":
        if not isinstance(data, Mapping):
            raise HandoffVerificationError("invalid_envelope", "Envelope must be an object")
        raw_profile = data.get("profile")
        if raw_profile not in (None, HANDOFF_V2_PROFILE, _HANDOFF_V2_AUTHZ_PROFILE):
            raise HandoffVerificationError("invalid_profile", "Envelope profile mismatch")
        wire = data.get("wire")
        sig = data.get("signature")
        sha = data.get("manifest_sha256")
        if not isinstance(wire, str) or not isinstance(sig, str) or not isinstance(sha, str):
            raise HandoffVerificationError(
                "invalid_envelope", "wire, signature, and manifest_sha256 are required strings"
            )
        return cls(
            wire=wire,
            signature=sig,
            manifest_sha256=sha,
            profile=raw_profile or HANDOFF_V2_PROFILE,
        )


def build_handoff_manifest_v2(
    *,
    issuer: str,
    recipient: str,
    scope_project: str,
    workspace: str,
    source_session: str,
    revision: str,
    continuation_pak: Mapping[str, Any],
    artifacts: Sequence[ArtifactBinding] = (),
    required_facts: Optional[Mapping[str, str]] = None,
    ttl_seconds: int = 3600,
    manifest_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> HandoffManifestV2:
    """Construct a validated :class:`HandoffManifestV2` ready for signing."""
    if type(ttl_seconds) is not int or ttl_seconds <= 0:
        raise HandoffVerificationError("invalid_ttl", "ttl_seconds must be a positive integer")
    issued_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    expires_dt = issued_dt + timedelta(seconds=ttl_seconds)
    pak_copy = dict(continuation_pak)
    pak_scope = (
        dict(pak_copy.get("scope") or {}) if isinstance(pak_copy.get("scope"), Mapping) else {}
    )
    pak_scope["project"] = scope_project
    pak_copy["scope"] = pak_scope
    return HandoffManifestV2(
        manifest_id=manifest_id or f"tpk-hv2-{uuid.uuid4().hex}",
        issuer=issuer,
        recipient=recipient,
        scope_project=scope_project,
        workspace=workspace,
        source_session=source_session,
        revision=revision,
        issued=_format_utc(issued_dt),
        expires=_format_utc(expires_dt),
        continuation_pak=pak_copy,
        artifacts=tuple(artifacts),
        required_facts=dict(required_facts or {}),
    )


def _build_authorized_handoff_manifest_v2(
    *,
    issuer: str,
    recipient: str,
    scope_project: str,
    workspace: str,
    source_session: str,
    revision: str,
    continuation_pak: Mapping[str, Any],
    authorization_control: Mapping[str, Any],
    artifacts: Sequence[ArtifactBinding] = (),
    required_facts: Optional[Mapping[str, str]] = None,
    ttl_seconds: int = 3600,
    manifest_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> HandoffManifestV2:
    """Construct an authorization-controlled ``v2.authz`` manifest that older readers reject."""
    if type(ttl_seconds) is not int or ttl_seconds <= 0:
        raise HandoffVerificationError("invalid_ttl", "ttl_seconds must be a positive integer")
    issued_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    expires_dt = issued_dt + timedelta(seconds=ttl_seconds)
    pak_copy = dict(continuation_pak)
    pak_scope = (
        dict(pak_copy.get("scope") or {}) if isinstance(pak_copy.get("scope"), Mapping) else {}
    )
    pak_scope["project"] = scope_project
    pak_copy["scope"] = pak_scope
    return HandoffManifestV2(
        manifest_id=manifest_id or f"tpk-hv2-{uuid.uuid4().hex}",
        issuer=issuer,
        recipient=recipient,
        scope_project=scope_project,
        workspace=workspace,
        source_session=source_session,
        revision=revision,
        issued=_format_utc(issued_dt),
        expires=_format_utc(expires_dt),
        continuation_pak=pak_copy,
        artifacts=tuple(artifacts),
        required_facts=dict(required_facts or {}),
        profile=_HANDOFF_V2_AUTHZ_PROFILE,
        authorization_control=dict(authorization_control),
    )


def sign_handoff_v2(
    manifest: HandoffManifestV2,
    signer: LocalSigner,
) -> SignedHandoffEnvelopeV2:
    """Sign *manifest* with *signer* and return a :class:`SignedHandoffEnvelopeV2`."""
    if manifest.issuer != signer.issuer:
        raise HandoffVerificationError(
            "issuer_mismatch",
            f"Manifest issuer {manifest.issuer!r} does not match signer {signer.issuer!r}",
        )
    wire = manifest.to_wire()
    try:
        wire_bytes = wire.encode("utf-8")
        manifest_sha = digest(wire)
    except UnicodeEncodeError as exc:
        raise HandoffVerificationError(
            "invalid_encoding",
            f"Manifest wire payload cannot be UTF-8 encoded: {exc}",
        ) from exc
    signature = signer.sign(wire_bytes)
    return SignedHandoffEnvelopeV2(
        wire=wire,
        signature=signature,
        manifest_sha256=manifest_sha,
        profile=manifest.profile,
    )


def _check_issuer_policy(
    trust_dict: Mapping[str, Any],
    manifest: HandoffManifestV2,
) -> str:
    issuers = trust_dict.get("issuers")
    if not isinstance(issuers, Mapping) or manifest.issuer not in issuers:
        raise HandoffVerificationError(
            "untrusted_issuer", f"Issuer {manifest.issuer!r} is not trusted"
        )
    entry = issuers[manifest.issuer]
    if not isinstance(entry, Mapping) or set(entry.keys()) != {
        "key",
        "grants",
        "max_lifetime_seconds",
    }:
        raise HandoffVerificationError(
            "invalid_trust_policy",
            "Issuer trust entry must specify key, grants, and max_lifetime_seconds",
        )
    lifetime = entry["max_lifetime_seconds"]
    if type(lifetime) is not int or lifetime <= 0:
        raise HandoffVerificationError(
            "invalid_trust_policy", "max_lifetime_seconds must be a positive int"
        )
    actual_lifetime = (_utc(manifest.expires) - _utc(manifest.issued)).total_seconds()
    if actual_lifetime > lifetime:
        raise HandoffVerificationError(
            "lifetime_exceeded",
            f"Manifest lifetime {actual_lifetime:.0f}s exceeds issuer limit {lifetime}s",
        )
    grants = entry["grants"]
    if not isinstance(grants, list) or not all(
        isinstance(g, Mapping)
        and set(g.keys()) == {"workspace", "recipient"}
        and all(isinstance(v, str) and v and v == v.strip() and v != "*" for v in g.values())
        for g in grants
    ):
        raise HandoffVerificationError(
            "invalid_trust_policy",
            "Issuer grants must contain exact non-wildcard workspace and recipient pairs",
        )
    if {"workspace": manifest.workspace, "recipient": manifest.recipient} not in [
        dict(g) for g in grants
    ]:
        raise HandoffVerificationError(
            "issuer_outside_scope",
            f"Issuer {manifest.issuer!r} is not authorized for workspace/recipient pair",
        )
    key = entry["key"]
    if not isinstance(key, str) or not key.strip():
        raise HandoffVerificationError(
            "invalid_trust_policy", "Issuer public key must be a non-empty base64 string"
        )
    return key.strip()


def _verify_handoff_v2_envelope(
    envelope: SignedHandoffEnvelopeV2 | Mapping[str, Any],
    *,
    trust: ReceiverTrustStore | Mapping[str, Any],
    expected_project: str,
    expected_workspace: str,
    expected_recipient: str,
    expected_revision: Optional[str] = None,
    now: Optional[datetime] = None,
    allow_authorization_control: bool = False,
) -> HandoffManifestV2:
    """Internal verifier with explicit authorization-control opt-in for policy-enforcing readers."""
    exp_project = _require_non_wildcard(expected_project, "expected_project", "invalid_scope")
    exp_workspace = _require_non_wildcard(expected_workspace, "expected_workspace", "invalid_scope")
    exp_recipient = _require_non_wildcard(expected_recipient, "expected_recipient", "invalid_scope")
    exp_revision = (
        _require_non_wildcard(expected_revision, "expected_revision", "invalid_scope")
        if expected_revision is not None
        else None
    )

    env = (
        envelope
        if isinstance(envelope, SignedHandoffEnvelopeV2)
        else SignedHandoffEnvelopeV2.from_dict(envelope)
    )
    try:
        actual_sha = digest(env.wire)
    except UnicodeEncodeError as exc:
        raise HandoffVerificationError(
            "invalid_encoding", f"Envelope wire payload cannot be UTF-8 encoded: {exc}"
        ) from exc
    if actual_sha != env.manifest_sha256:
        raise HandoffVerificationError(
            "tampered_wire", "Envelope manifest_sha256 does not match wire bytes"
        )

    try:
        parsed = parse_json(env.wire)
    except Exception as exc:
        raise HandoffVerificationError("invalid_json", str(exc)) from exc

    manifest = HandoffManifestV2.from_dict(parsed)

    if env.profile != manifest.profile:
        raise HandoffVerificationError(
            "invalid_profile",
            f"Envelope profile {env.profile!r} does not match manifest profile {manifest.profile!r}",
        )
    has_authz_ctrl = (
        manifest.profile == _HANDOFF_V2_AUTHZ_PROFILE
        or manifest.authorization_control is not None
        or "authorization_control" in manifest.continuation_pak
    )
    if not allow_authorization_control and has_authz_ctrl:
        raise HandoffVerificationError(
            "unsupported_authorization_control",
            "Handoff requires a policy-enforcing reader supporting authorization_control",
        )

    trust_dict = trust.to_dict() if isinstance(trust, ReceiverTrustStore) else trust
    if not isinstance(trust_dict, Mapping):
        raise HandoffVerificationError(
            "invalid_trust_policy", "trust must be a ReceiverTrustStore or mapping"
        )
    revoked = trust_dict.get("revoked")
    if not isinstance(revoked, list):
        raise HandoffVerificationError("invalid_trust_policy", "trust.revoked must be a list")
    if manifest.manifest_id in revoked or actual_sha in revoked:
        raise HandoffVerificationError(
            "revoked_manifest", f"Manifest {manifest.manifest_id!r} is revoked"
        )

    # Scope binding checks
    if manifest.scope_project != exp_project:
        raise HandoffVerificationError(
            "wrong_project",
            f"Manifest project {manifest.scope_project!r} does not match expected {exp_project!r}",
        )
    if manifest.workspace != exp_workspace:
        raise HandoffVerificationError(
            "wrong_workspace",
            f"Manifest workspace {manifest.workspace!r} does not match expected {exp_workspace!r}",
        )
    if manifest.recipient != exp_recipient:
        raise HandoffVerificationError(
            "wrong_recipient",
            f"Manifest recipient {manifest.recipient!r} does not match expected {exp_recipient!r}",
        )
    if exp_revision is not None and manifest.revision != exp_revision:
        raise HandoffVerificationError(
            "wrong_revision",
            f"Manifest revision {manifest.revision!r} does not match expected {exp_revision!r}",
        )

    # Timestamp window check
    check_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if not (_utc(manifest.issued) <= check_now < _utc(manifest.expires)):
        raise HandoffVerificationError(
            "expired_or_future", "Manifest is outside its valid [issued, expires) window"
        )

    # Issuer policy & Ed25519 signature verification
    pub_key_b64 = _check_issuer_policy(trust_dict, manifest)
    if not verify_ed25519_signature(pub_key_b64, env.wire.encode("utf-8"), env.signature):
        raise HandoffVerificationError("invalid_signature", "Ed25519 signature verification failed")

    return manifest


def verify_handoff_v2(
    envelope: SignedHandoffEnvelopeV2 | Mapping[str, Any],
    *,
    trust: ReceiverTrustStore | Mapping[str, Any],
    expected_project: str,
    expected_workspace: str,
    expected_recipient: str,
    expected_revision: Optional[str] = None,
    now: Optional[datetime] = None,
) -> HandoffManifestV2:
    """Fail-closed verification of a signed ``tokenpak.local.handoff.v2`` envelope.

    Refuses tampered payloads, invalid signatures, untrusted issuers, revoked
    manifests, expired or not-yet-valid timestamps, wrong project/workspace/
    recipient/revision bindings, mismatched continuation-Pak digests, and
    authorization-controlled handoffs loaded by a non-enforcing reader.
    """
    return _verify_handoff_v2_envelope(
        envelope,
        trust=trust,
        expected_project=expected_project,
        expected_workspace=expected_workspace,
        expected_recipient=expected_recipient,
        expected_revision=expected_revision,
        now=now,
        allow_authorization_control=False,
    )


__all__ = [
    "ArtifactBinding",
    "HANDOFF_V2_PROFILE",
    "HandoffManifestV2",
    "HandoffVerificationError",
    "SignedHandoffEnvelopeV2",
    "build_handoff_manifest_v2",
    "sign_handoff_v2",
    "verify_handoff_v2",
]

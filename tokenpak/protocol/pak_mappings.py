# SPDX-License-Identifier: Apache-2.0
"""Lossless versioned mappings across TokenPak Pak wire, file, hybrid, and reroute formats.

Converges four representations around the canonical ``tokenpak.protocol.pak.Pak``
contract (TPK-1.0) without changing any existing writer's default format:

1. **Canonical wire Pak** (``Pak`` / ``pak-v1.json``)
2. **CLI file-form Pak** (``schema_version: 2`` JSON with embedded anchor payloads
   and file-only metadata such as ``objective``, ``ttl_hint``, ``continuation_notes``,
   ``source_root``, ``token_estimate``, ``skipped``, ``checksum``)
3. **HybridPak** (``tokenpak.context.codec.HybridPak.to_dict()`` shape:
   ``type``, ``header``, ``spans``, ``artifacts``)
4. **Reroute continuation envelope** (``plan_id``, ``target_model``, ``reason``,
   plus canonical ``pak`` or continuation payload)

All round-trip conversions preserve embedded content, provenance, and unknown
extension fields losslessly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from tokenpak.context.codec import (
    _normalize_str_field,
    _validate_hybrid_dict,
    _validate_hybrid_fields,
    content_sha256,
)
from tokenpak.protocol.pak import (
    Pak,
    PakAnchor,
    PakAuthority,
    PakConfidence,
    PakPrivacy,
    PakPrivacyClass,
    PakRelationships,
    PakRetention,
    PakRetentionPolicy,
    PakScope,
    PakSource,
    PakSourceType,
    PakStatus,
    PakSubtype,
)

FILE_SCHEMA_VERSION = 2
HYBRID_FORMAT_VERSION = "tpk.hybrid.v1"
REROUTE_FORMAT_VERSION = "tpk.reroute.v1"

_FILE_TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version",
        "objective",
        "ttl_hint",
        "continuation_notes",
        "source_root",
        "token_estimate",
        "skipped",
        "checksum",
    }
)

_CANONICAL_PAK_KEYS = frozenset(
    {
        "pak_id",
        "pak_type",
        "title",
        "summary",
        "scope",
        "source",
        "status",
        "authority",
        "confidence",
        "retention",
        "privacy",
        "anchors",
        "relationships",
    }
)


@dataclass(frozen=True)
class PakFileProjection:
    """Lossless projection pairing a canonical ``Pak`` with CLI file-form extensions.

    Preserves exact field presence, raw types (including ``None``, empty strings,
    empty lists, and ``0``), legacy v1 ``pak_type`` spellings, and unknown
    extension keys so ``pak_to_file_dict(pak_from_file_dict(d)) == d`` preserves
    ``tokenpak pak create`` checksums verbatim.
    """

    pak: Pak
    schema_version: Any = FILE_SCHEMA_VERSION
    objective: Any = ""
    ttl_hint: Any = ""
    continuation_notes: Any = ""
    source_root: Any = ""
    token_estimate: Any = 0
    skipped: Any = ()
    checksum: Any = ""
    anchor_extensions: tuple[dict[str, Any], ...] = ()
    extra_fields: dict[str, Any] = field(default_factory=dict)
    present_file_keys: frozenset[str] = field(default_factory=frozenset)
    raw_pak_type: Optional[str] = None
    raw_canonical_presence: frozenset[str] = field(default_factory=frozenset)
    raw_anchor_dicts: Optional[tuple[dict[str, Any], ...]] = None


def pak_from_file_dict(data: Mapping[str, Any]) -> PakFileProjection:
    """Parse a CLI file-form Pak dict (schema_version 1 or 2) into a lossless projection."""
    pak = Pak.from_dict(data)
    raw_anchors = data.get("anchors") or ()
    anchor_exts: list[dict[str, Any]] = []
    raw_anchor_list: list[dict[str, Any]] = []
    canonical_anchor_keys = {"anchor_id", "source_hash", "snippet_available"}
    for entry in raw_anchors:
        if isinstance(entry, Mapping):
            ext = {k: v for k, v in entry.items() if k not in canonical_anchor_keys}
            anchor_exts.append(ext)
            raw_anchor_list.append(dict(entry))
        else:
            anchor_exts.append({})

    known = _CANONICAL_PAK_KEYS | _FILE_TOP_LEVEL_KEYS
    extra = {k: v for k, v in data.items() if k not in known}
    present_file = frozenset(k for k in _FILE_TOP_LEVEL_KEYS if k in data)
    present_canonical = frozenset(k for k in _CANONICAL_PAK_KEYS if k in data)

    skipped_val = data.get("skipped", ())
    if isinstance(skipped_val, list):
        skipped_stored: Any = tuple(
            dict(item) if isinstance(item, Mapping) else item for item in skipped_val
        )
    else:
        skipped_stored = skipped_val

    raw_pak_type_val = data.get("pak_type") if isinstance(data.get("pak_type"), str) else None

    return PakFileProjection(
        pak=pak,
        schema_version=data.get("schema_version", FILE_SCHEMA_VERSION),
        objective=data.get("objective", ""),
        ttl_hint=data.get("ttl_hint", ""),
        continuation_notes=data.get("continuation_notes", ""),
        source_root=data.get("source_root", ""),
        token_estimate=data.get("token_estimate", 0),
        skipped=skipped_stored,
        checksum=data.get("checksum", ""),
        anchor_extensions=tuple(anchor_exts),
        extra_fields=extra,
        present_file_keys=present_file,
        raw_pak_type=raw_pak_type_val,
        raw_canonical_presence=present_canonical,
        raw_anchor_dicts=tuple(raw_anchor_list)
        if len(raw_anchor_list) == len(raw_anchors)
        else None,
    )


def pak_to_file_dict(projection: PakFileProjection) -> dict[str, Any]:
    """Serialize a ``PakFileProjection`` back to CLI file-form JSON preserving all keys & types."""
    out = projection.pak.to_dict()
    if projection.raw_pak_type is not None:
        out["pak_type"] = projection.raw_pak_type
    if projection.raw_anchor_dicts is not None:
        out["anchors"] = [dict(a) for a in projection.raw_anchor_dicts]
    else:
        anchors = out.get("anchors", [])
        merged_anchors: list[dict[str, Any]] = []
        for idx, anchor in enumerate(anchors):
            entry = dict(anchor)
            if idx < len(projection.anchor_extensions):
                for k, v in projection.anchor_extensions[idx].items():
                    entry.setdefault(k, v)
            merged_anchors.append(entry)
        out["anchors"] = merged_anchors
    if isinstance(out.get("relationships"), dict):
        out["relationships"] = {
            k: list(v) if isinstance(v, tuple) else v for k, v in out["relationships"].items()
        }

    # If the projection came from pak_from_file_dict, emit the exact file-level
    # keys that were present (including falsy values such as "", [], 0, None)
    # so ``pak create`` checksums round-trip identically. When constructed directly
    # with empty present_file_keys, emit schema_version plus non-empty fields.
    present = projection.present_file_keys
    if present:
        file_values: dict[str, Any] = {
            "schema_version": projection.schema_version,
            "objective": projection.objective,
            "ttl_hint": projection.ttl_hint,
            "continuation_notes": projection.continuation_notes,
            "source_root": projection.source_root,
            "token_estimate": projection.token_estimate,
            "skipped": (
                [dict(s) if isinstance(s, Mapping) else s for s in projection.skipped]
                if isinstance(projection.skipped, (list, tuple))
                else projection.skipped
            ),
            "checksum": projection.checksum,
        }
        for key in present:
            out[key] = file_values[key]
    else:
        out["schema_version"] = projection.schema_version
        if projection.objective:
            out["objective"] = projection.objective
        if projection.ttl_hint:
            out["ttl_hint"] = projection.ttl_hint
        if projection.continuation_notes:
            out["continuation_notes"] = projection.continuation_notes
        if projection.source_root:
            out["source_root"] = projection.source_root
        if projection.token_estimate:
            out["token_estimate"] = projection.token_estimate
        if projection.skipped:
            out["skipped"] = [dict(s) if isinstance(s, Mapping) else s for s in projection.skipped]
        if projection.checksum:
            out["checksum"] = projection.checksum

    for k, v in projection.extra_fields.items():
        if k not in out:
            out[k] = v
    return out


@dataclass(frozen=True)
class HybridPakMapping:
    """Lossless envelope binding a canonical ``Pak`` to a ``HybridPak`` dictionary."""

    pak: Pak
    handoff_type: str
    packed_header: str
    salient_spans: tuple[str, ...] = ()
    artifact_refs: tuple[dict[str, Any], ...] = ()
    format_version: str = HYBRID_FORMAT_VERSION

    def __post_init__(self) -> None:
        clean_type = _normalize_str_field(
            self.handoff_type, code="invalid_handoff_type", label="type", require_non_empty=True
        )
        clean_header = _normalize_str_field(
            self.packed_header, code="invalid_header", label="header", require_non_empty=False
        )
        spans, artifacts = _validate_hybrid_fields(
            handoff_type=clean_type,
            packed_header=clean_header,
            salient_spans=self.salient_spans,
            artifact_refs=self.artifact_refs,
        )
        object.__setattr__(self, "handoff_type", clean_type)
        object.__setattr__(self, "packed_header", clean_header)
        object.__setattr__(self, "salient_spans", spans)
        object.__setattr__(self, "artifact_refs", artifacts)


def pak_from_hybrid_dict(
    hybrid_data: Mapping[str, Any],
    *,
    pak_id: Optional[str] = None,
    platform: str = "tokenpak",
    project: Optional[str] = None,
    created_at: str = "1970-01-01T00:00:00Z",
    title: Optional[str] = None,
) -> HybridPakMapping:
    """Map a ``HybridPak.to_dict()`` mapping into a canonical handoff ``Pak`` + lossless wrapper."""
    handoff_type, packed_header, spans, artifacts = _validate_hybrid_dict(hybrid_data)

    digest = content_sha256(
        {
            "type": handoff_type,
            "header": packed_header,
            "spans": list(spans),
            "artifacts": list(artifacts),
        }
    )
    resolved_id = pak_id or f"pak:hybrid:{digest[:16]}"
    summary = " | ".join(spans) if spans else packed_header
    anchors = tuple(
        PakAnchor(
            anchor_id=str(a.get("anchor_id") or a.get("id") or f"art:{i}"),
            source_hash=str(a.get("sha256") or a.get("source_hash") or digest),
            snippet_available=bool(a.get("snippet_available", True)),
        )
        for i, a in enumerate(artifacts)
    )
    pak = Pak(
        pak_id=resolved_id,
        pak_type=PakSubtype.HANDOFF,
        title=title or f"Hybrid handoff ({handoff_type})",
        summary=summary,
        scope=PakScope(project=project, topic=handoff_type),
        source=PakSource(
            platform=platform,
            source_type=PakSourceType.MANUAL,
            created_at=created_at,
            source_hash=digest,
        ),
        status=PakStatus.ACCEPTED,
        authority=PakAuthority.TOOL_RESULT,
        confidence=PakConfidence.HIGH,
        retention=PakRetentionPolicy(ttl=PakRetention.DAYS_30),
        privacy=PakPrivacy(class_=PakPrivacyClass.LOCAL_ONLY),
        anchors=anchors,
        relationships=PakRelationships(),
    )
    return HybridPakMapping(
        pak=pak,
        handoff_type=handoff_type,
        packed_header=packed_header,
        salient_spans=spans,
        artifact_refs=artifacts,
    )


def pak_to_hybrid_dict(mapping: HybridPakMapping) -> dict[str, Any]:
    """Restore the exact ``HybridPak.to_dict()`` representation from a ``HybridPakMapping``."""
    return {
        "type": mapping.handoff_type,
        "header": mapping.packed_header,
        "spans": list(mapping.salient_spans),
        "artifacts": [dict(a) for a in mapping.artifact_refs],
    }


_REROUTE_KNOWN_KEYS = frozenset(
    {"format_version", "plan_id", "target_model", "reason", "pak", "extra"}
)


@dataclass(frozen=True)
class ReroutePakEnvelope:
    """Lossless envelope pairing a canonical ``Pak`` with reroute continuation metadata."""

    pak: Pak
    plan_id: str = ""
    target_model: str = ""
    reason: str = ""
    format_version: str = REROUTE_FORMAT_VERSION
    extra: dict[str, Any] = field(default_factory=dict)
    extra_top_level: dict[str, Any] = field(default_factory=dict)


def pak_to_reroute_dict(envelope: ReroutePakEnvelope) -> dict[str, Any]:
    """Serialize a ``ReroutePakEnvelope`` to wire JSON preserving unknown top-level keys."""
    payload: dict[str, Any] = {
        "format_version": envelope.format_version,
        "plan_id": envelope.plan_id,
        "target_model": envelope.target_model,
        "reason": envelope.reason,
        "pak": envelope.pak.to_dict(),
    }
    if envelope.extra:
        payload["extra"] = dict(envelope.extra)
    for k, v in envelope.extra_top_level.items():
        if k not in payload:
            payload[k] = v
    return payload


def pak_from_reroute_dict(data: Mapping[str, Any]) -> ReroutePakEnvelope:
    """Deserialize a reroute continuation envelope into a ``ReroutePakEnvelope``."""
    pak_raw = data.get("pak")
    if not isinstance(pak_raw, Mapping):
        raise ValueError("Reroute envelope requires a 'pak' mapping")
    pak = Pak.from_dict(pak_raw)
    extra_raw = data.get("extra")
    extra = dict(extra_raw) if isinstance(extra_raw, Mapping) else {}
    unknown_top = {k: v for k, v in data.items() if k not in _REROUTE_KNOWN_KEYS}
    return ReroutePakEnvelope(
        pak=pak,
        plan_id=str(data.get("plan_id", "")),
        target_model=str(data.get("target_model", "")),
        reason=str(data.get("reason", "")),
        format_version=str(data.get("format_version", REROUTE_FORMAT_VERSION)),
        extra=extra,
        extra_top_level=unknown_top,
    )


__all__ = [
    "FILE_SCHEMA_VERSION",
    "HYBRID_FORMAT_VERSION",
    "REROUTE_FORMAT_VERSION",
    "HybridPakMapping",
    "PakFileProjection",
    "ReroutePakEnvelope",
    "pak_from_file_dict",
    "pak_from_hybrid_dict",
    "pak_from_reroute_dict",
    "pak_to_file_dict",
    "pak_to_hybrid_dict",
    "pak_to_reroute_dict",
]

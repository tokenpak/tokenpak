# SPDX-License-Identifier: Apache-2.0
"""Lossless round-trip tests for ``tokenpak.protocol.pak_mappings``."""

from __future__ import annotations

from tokenpak.context.codec import Codebook, HybridPak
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
from tokenpak.protocol.pak_mappings import (
    FILE_SCHEMA_VERSION,
    HYBRID_FORMAT_VERSION,
    REROUTE_FORMAT_VERSION,
    ReroutePakEnvelope,
    pak_from_file_dict,
    pak_from_hybrid_dict,
    pak_from_reroute_dict,
    pak_to_file_dict,
    pak_to_hybrid_dict,
    pak_to_reroute_dict,
)


def _sample_pak() -> Pak:
    return Pak(
        pak_id="pak:demo:001",
        pak_type=PakSubtype.VAULT,
        title="Architecture notes",
        summary="Key system invariants",
        scope=PakScope(user="u1", project="tokenpak", topic="protocol"),
        source=PakSource(
            platform="claude-code",
            source_type=PakSourceType.FILE,
            created_at="2026-12-21T00:00:00Z",
            source_hash="a" * 64,
        ),
        status=PakStatus.ACCEPTED,
        authority=PakAuthority.FILE_SOURCE,
        confidence=PakConfidence.HIGH,
        retention=PakRetentionPolicy(ttl=PakRetention.SOURCE_LIFETIME),
        privacy=PakPrivacy(class_=PakPrivacyClass.LOCAL_ONLY),
        anchors=(PakAnchor(anchor_id="a1", source_hash="b" * 64, snippet_available=True),),
        relationships=PakRelationships(related=("pak:demo:000",)),
    )


def test_file_schema_v2_round_trip_is_lossless():
    import json

    pak = _sample_pak()
    file_dict = json.loads(json.dumps(pak.to_dict()))
    file_dict["schema_version"] = FILE_SCHEMA_VERSION
    file_dict["objective"] = "Preserve embedded anchors"
    file_dict["ttl_hint"] = "7d"
    file_dict["continuation_notes"] = "Resume on phase 4"
    file_dict["source_root"] = "/repo/docs"
    file_dict["token_estimate"] = 412
    file_dict["skipped"] = [{"path": "binary.bin", "reason": "binary"}]
    file_dict["checksum"] = "sha256:deadbeef"
    file_dict["custom_ext"] = {"keep": True}
    file_dict["anchors"][0]["path"] = "docs/spec.md"
    file_dict["anchors"][0]["bytes"] = 42
    file_dict["anchors"][0]["content"] = "# Spec\nExact content.\n"
    file_dict["anchors"][0]["encoding"] = "utf-8"

    proj = pak_from_file_dict(file_dict)
    assert proj.pak == pak
    assert proj.objective == "Preserve embedded anchors"
    assert proj.anchor_extensions[0]["content"] == "# Spec\nExact content.\n"
    assert proj.extra_fields == {"custom_ext": {"keep": True}}

    restored = pak_to_file_dict(proj)
    assert restored == file_dict


def test_hybrid_pak_round_trip_preserves_header_spans_and_artifacts():
    codebook = Codebook.load()
    hybrid = HybridPak.build(
        codebook,
        "H2",
        {
            "outcome": "succeeded",
            "tests": "passed",
            "changes": "files",
            "blocker_class": "none",
            "open_items": "0",
        },
        refs=[{"kind": "file", "value": "tokenpak/proxy/server.py"}],
        salient_spans=["guard must reject before upstream dispatch"],
        artifact_refs=[
            {
                "id": "ctx:1",
                "kind": "trace",
                "sha256": "c" * 64,
                "bytes": 128,
                "summary": "repro log",
            }
        ],
    )
    raw = hybrid.to_dict()
    mapped = pak_from_hybrid_dict(raw, project="tokenpak", platform="codex")
    assert mapped.format_version == HYBRID_FORMAT_VERSION
    assert mapped.pak.pak_type == PakSubtype.HANDOFF
    assert mapped.pak.scope.project == "tokenpak"
    assert len(mapped.pak.anchors) == 1
    assert pak_to_hybrid_dict(mapped) == raw


def test_reroute_envelope_round_trip_preserves_pak_and_metadata():
    pak = _sample_pak()
    env = ReroutePakEnvelope(
        pak=pak,
        plan_id="plan_123",
        target_model="claude-sonnet-4",
        reason="budget_cap",
        extra={"hop": 1},
    )
    wire = pak_to_reroute_dict(env)
    assert wire["format_version"] == REROUTE_FORMAT_VERSION
    restored = pak_from_reroute_dict(wire)
    assert restored == env

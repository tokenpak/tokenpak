# SPDX-License-Identifier: Apache-2.0
"""Lossless round-trip tests for ``tokenpak.protocol.pak_mappings``."""

from __future__ import annotations

import itertools
import sys
from collections import ChainMap, OrderedDict, UserDict, UserList, UserString, defaultdict
from collections.abc import Mapping, Sequence, Set
from types import MappingProxyType
from typing import Any

import pytest

from tokenpak.context.codec import (
    _MAX_COPY_BYTES,
    _MAX_COPY_VALUES,
    Codebook,
    HandoffCodecError,
    HybridPak,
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
from tokenpak.protocol.pak_mappings import (
    FILE_SCHEMA_VERSION,
    HYBRID_FORMAT_VERSION,
    REROUTE_FORMAT_VERSION,
    HybridPakMapping,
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


@pytest.mark.parametrize(
    "spans",
    [
        [],
        ["single span"],
        ["span one", "span two"],
        ["a" * 239],
        ["a" * 240],
        ["a" * 240, "b" * 240],
        ["é" * 120],  # 2-byte Unicode: 120 chars == 240 UTF-8 bytes
        ["中" * 80],  # 3-byte Unicode: 80 chars == 240 UTF-8 bytes
        ["😀" * 60],  # 4-byte Unicode: 60 chars == 240 UTF-8 bytes
        ["é" * 119 + "a"],  # 239 UTF-8 bytes
        ["é" * 119 + "ab"],  # 240 UTF-8 bytes
    ],
)
def test_hybrid_import_round_trip_valid_boundaries_verbatim(spans: list[str]) -> None:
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
        salient_spans=spans,
    )
    raw = hybrid.to_dict()
    mapped = pak_from_hybrid_dict(raw)
    assert mapped.salient_spans == tuple(spans)
    assert pak_to_hybrid_dict(mapped) == raw


@pytest.mark.parametrize(
    ("raw_payload", "expected_code"),
    [
        (None, "invalid_hybrid_pak"),
        ("not-a-dict", "invalid_hybrid_pak"),
        (["H2"], "invalid_hybrid_pak"),
        (123, "invalid_hybrid_pak"),
        ({"header": "c0.1/H2:0.0.0.0.0", "spans": []}, "missing_field"),
        ({"type": "H2", "spans": []}, "missing_field"),
        ({"type": "H2", "header": "c0.1/H2:0.0.0.0.0"}, "missing_field"),
        ({"type": 123, "header": "c0.1/H2:0.0.0.0.0", "spans": []}, "invalid_handoff_type"),
        ({"type": "", "header": "c0.1/H2:0.0.0.0.0", "spans": []}, "invalid_handoff_type"),
        ({"type": "   ", "header": "c0.1/H2:0.0.0.0.0", "spans": []}, "invalid_handoff_type"),
        ({"type": "\ud800", "header": "c0.1/H2:0.0.0.0.0", "spans": []}, "invalid_handoff_type"),
        ({"type": "H2", "header": 123, "spans": []}, "invalid_header"),
        ({"type": "H2", "header": None, "spans": []}, "invalid_header"),
        ({"type": "H2", "header": "\ud800", "spans": []}, "invalid_header"),
        ({"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": None}, "invalid_spans"),
        ({"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": "abc"}, "invalid_spans"),
        ({"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": b"abc"}, "invalid_spans"),
        (
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": bytearray(b"abc")},
            "invalid_spans",
        ),
        (
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": memoryview(b"abc")},
            "invalid_spans",
        ),
        ({"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": {"a": "b"}}, "invalid_spans"),
        ({"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": 123}, "invalid_spans"),
        ({"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": [123]}, "invalid_span"),
        ({"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": ["ok", None]}, "invalid_span"),
        ({"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": ["\ud800"]}, "invalid_span"),
        ({"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": ["a", "b", "c"]}, "too_many_spans"),
        ({"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": ["x" * 241]}, "span_too_large"),
        (
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": ["é" * 120 + "a"]},
            "span_too_large",
        ),
        (
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": ["é" * 121]},
            "span_too_large",
        ),
        (
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": ["中" * 80 + "a"]},
            "span_too_large",
        ),
        (
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": ["中" * 81]},
            "span_too_large",
        ),
        (
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": ["😀" * 60 + "a"]},
            "span_too_large",
        ),
        (
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": ["😀" * 61]},
            "span_too_large",
        ),
        (
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": [], "artifacts": None},
            "invalid_artifacts",
        ),
        (
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": [], "artifacts": "bad"},
            "invalid_artifacts",
        ),
        (
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": [], "artifacts": {"a": 1}},
            "invalid_artifacts",
        ),
        (
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": [], "artifacts": [123]},
            "invalid_artifact",
        ),
        (
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": [],
                "artifacts": [{"ok": True}, "bad"],
            },
            "invalid_artifact",
        ),
        (
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": [],
                "artifacts": [{"score": float("nan")}],
            },
            "malformed_json",
        ),
        (
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": [],
                "artifacts": [{"score": float("inf")}],
            },
            "malformed_json",
        ),
        (
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": [],
                "artifacts": [{"\ud800": "v"}],
            },
            "malformed_json",
        ),
        (
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": [],
                "artifacts": [{"k": "\ud800"}],
            },
            "malformed_json",
        ),
        (
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": [],
                "artifacts": [{1: "one"}],
            },
            "invalid_artifact",
        ),
        (
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": [],
                "artifacts": [{None: "x"}],
            },
            "invalid_artifact",
        ),
        (
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": [],
                "artifacts": [{"nested": {1: "two"}}],
            },
            "invalid_artifact",
        ),
        (
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": [],
                "artifacts": [{"items": [{1: "in_list"}]}],
            },
            "invalid_artifact",
        ),
    ],
)
def test_pak_from_hybrid_dict_rejects_invalid_inputs(raw_payload: Any, expected_code: str) -> None:
    with pytest.raises(HandoffCodecError) as exc:
        pak_from_hybrid_dict(raw_payload)
    assert isinstance(exc.value, ValueError)
    assert exc.value.code == expected_code


@pytest.mark.parametrize(
    "spans, bounds, code",
    [
        (["a", "b", "c"], {"max_spans": 5}, "too_many_spans"),
        (["x" * 241], {"max_span_bytes": 512}, "span_too_large"),
        (["\u00e9" * 121], {"max_span_bytes": 512}, "span_too_large"),
    ],
)
def test_no_path_exceeds_the_canonical_span_limits(
    spans: list[str], bounds: dict[str, int], code: str
) -> None:
    raw = {"type": "H2", "header": HEADER, "spans": spans, "artifacts": []}
    for path in (
        lambda: HybridPak("H2", HEADER, salient_spans=spans, **bounds),
        lambda: HybridPak.build(Codebook.load(), "H2", {}, salient_spans=spans, **bounds),
        lambda: pak_from_hybrid_dict(raw),
    ):
        assert _code(path) == code


def test_stricter_caller_limits_still_apply() -> None:
    assert _code(lambda: HybridPak("H2", HEADER, salient_spans=["a", "b"], max_spans=1)) == (
        "too_many_spans"
    )
    assert _code(lambda: HybridPak("H2", HEADER, salient_spans=["abc"], max_span_bytes=2)) == (
        "span_too_large"
    )


def test_pak_from_hybrid_dict_accepts_omitted_artifacts_key() -> None:
    raw = {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": ["ok"]}
    mapped = pak_from_hybrid_dict(raw)
    assert mapped.artifact_refs == ()
    assert pak_to_hybrid_dict(mapped) == {
        "type": "H2",
        "header": "c0.1/H2:0.0.0.0.0",
        "spans": ["ok"],
        "artifacts": [],
    }


@pytest.mark.parametrize(
    ("handoff_type", "packed_header", "spans", "artifacts", "expected_code"),
    [
        ("H2", "c0.1/H2:0.0.0.0.0", (), (), None),
        ("H2", "c0.1/H2:0.0.0.0.0", ("a" * 240,), (), None),
        ("H2", "c0.1/H2:0.0.0.0.0", ("é" * 120, "😀" * 60), ({"id": "a1"},), None),
        ("H2", "", ("中" * 80,), (), None),
        ("H2", "c0.1/H2:0.0.0.0.0", ("a", "b", "c"), (), "too_many_spans"),
        ("H2", "c0.1/H2:0.0.0.0.0", ("x" * 241,), (), "span_too_large"),
        ("H2", "c0.1/H2:0.0.0.0.0", ("é" * 121,), (), "span_too_large"),
        ("H2", "c0.1/H2:0.0.0.0.0", ("中" * 81,), (), "span_too_large"),
        ("H2", "c0.1/H2:0.0.0.0.0", ("😀" * 61,), (), "span_too_large"),
        ("H2", "c0.1/H2:0.0.0.0.0", "ab", (), "invalid_spans"),
        ("H2", "c0.1/H2:0.0.0.0.0", {"a": "b"}, (), "invalid_spans"),
        ("H2", "c0.1/H2:0.0.0.0.0", [123], (), "invalid_span"),
        ("", "c0.1/H2:0.0.0.0.0", (), (), "invalid_handoff_type"),
        (123, "c0.1/H2:0.0.0.0.0", (), (), "invalid_handoff_type"),
        ("H2", 123, (), (), "invalid_header"),
        ("H2", "c0.1/H2:0.0.0.0.0", (), "bad", "invalid_artifacts"),
        ("H2", "c0.1/H2:0.0.0.0.0", (), [123], "invalid_artifact"),
        ("H2", "c0.1/H2:0.0.0.0.0", (), [{"x": float("nan")}], "malformed_json"),
        ("\ud800", "c0.1/H2:0.0.0.0.0", (), (), "invalid_handoff_type"),
        ("H2", "\ud800", (), (), "invalid_header"),
        ("H2", "c0.1/H2:0.0.0.0.0", ("\ud800",), (), "invalid_span"),
        ("H2", "c0.1/H2:0.0.0.0.0", (), [{"\ud800": "v"}], "malformed_json"),
        ("H2", "c0.1/H2:0.0.0.0.0", (), [{"k": "\ud800"}], "malformed_json"),
        ("H2", "c0.1/H2:0.0.0.0.0", (), [{1: "one"}], "invalid_artifact"),
        ("H2", "c0.1/H2:0.0.0.0.0", (), [{None: "x"}], "invalid_artifact"),
        ("H2", "c0.1/H2:0.0.0.0.0", (), [{"nested": {1: "two"}}], "invalid_artifact"),
        ("H2", "c0.1/H2:0.0.0.0.0", UserList(["ok"]), UserList([{"id": "a1"}]), None),
        ("H2", "c0.1/H2:0.0.0.0.0", UserList(["a", "b", "c"]), (), "too_many_spans"),
        ("H2", "c0.1/H2:0.0.0.0.0", UserList(["x" * 241]), (), "span_too_large"),
    ],
)
def test_codec_and_importer_have_equivalent_disposition(
    handoff_type: Any,
    packed_header: Any,
    spans: Any,
    artifacts: Any,
    expected_code: str | None,
) -> None:
    codebook = Codebook.load()
    sample_pak = _sample_pak()
    raw = {
        "type": handoff_type,
        "header": packed_header,
        "spans": list(spans) if isinstance(spans, tuple) else spans,
        "artifacts": list(artifacts) if isinstance(artifacts, tuple) else artifacts,
    }

    def _run(fn) -> str | None:
        try:
            fn()
            return None
        except HandoffCodecError as exc:
            return exc.code

    codec_res = _run(
        lambda: HybridPak(
            handoff_type=handoff_type,
            packed_header=packed_header,
            salient_spans=spans,
            artifact_refs=artifacts,
        )
    )
    importer_res = _run(lambda: pak_from_hybrid_dict(raw))
    mapping_res = _run(
        lambda: HybridPakMapping(
            pak=sample_pak,
            handoff_type=handoff_type,
            packed_header=packed_header,
            salient_spans=spans,
            artifact_refs=artifacts,
        )
    )

    assert codec_res == expected_code
    assert importer_res == expected_code
    assert mapping_res == expected_code

    # Also check HybridPak.build parity whenever packed_header is a valid codebook type test.
    if (handoff_type == "H2" and isinstance(packed_header, str) and packed_header != "\ud800") or (
        handoff_type == "\ud800"
    ):
        build_res = _run(
            lambda: HybridPak.build(
                codebook,
                handoff_type,
                {},
                salient_spans=spans,
                artifact_refs=artifacts,
            )
        )
        assert build_res == expected_code


class _CustomSequence(Sequence):
    def __init__(self, items: list[Any]) -> None:
        self._items = tuple(items)

    def __getitem__(self, index: Any) -> Any:
        return self._items[index]

    def __len__(self) -> int:
        return len(self._items)


def test_custom_abc_sequence_support_across_hybrid_importer_and_mapping() -> None:
    sample_pak = _sample_pak()
    spans_seq = _CustomSequence(["ok", "中" * 80])
    arts_seq = _CustomSequence([{"id": "ctx:1", "sha256": "a" * 64}])
    raw = {
        "type": "H2",
        "header": "c0.1/H2:0.0.0.0.0",
        "spans": spans_seq,
        "artifacts": arts_seq,
    }
    mapped = pak_from_hybrid_dict(raw)
    assert mapped.salient_spans == ("ok", "中" * 80)
    assert mapped.artifact_refs == ({"id": "ctx:1", "sha256": "a" * 64},)
    assert pak_to_hybrid_dict(mapped) == {
        "type": "H2",
        "header": "c0.1/H2:0.0.0.0.0",
        "spans": ["ok", "中" * 80],
        "artifacts": [{"id": "ctx:1", "sha256": "a" * 64}],
    }

    direct_mapping = HybridPakMapping(
        pak=sample_pak,
        handoff_type="H2",
        packed_header="c0.1/H2:0.0.0.0.0",
        salient_spans=spans_seq,
        artifact_refs=arts_seq,
    )
    assert direct_mapping.salient_spans == ("ok", "中" * 80)
    assert direct_mapping.artifact_refs == ({"id": "ctx:1", "sha256": "a" * 64},)

    with pytest.raises(HandoffCodecError) as exc_many:
        pak_from_hybrid_dict(
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": _CustomSequence(["a", "b", "c"]),
            }
        )
    assert exc_many.value.code == "too_many_spans"

    with pytest.raises(HandoffCodecError) as exc_big:
        pak_from_hybrid_dict(
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": _CustomSequence(["x" * 241]),
            }
        )
    assert exc_big.value.code == "span_too_large"


class _BothDictSeq(dict, Sequence):
    pass


class _SetSeq(set, Sequence):
    def __getitem__(self, index: Any) -> Any:
        return list(self)[index]


@pytest.mark.parametrize("bad_seq", [_BothDictSeq({"a": "b"}), _SetSeq({"a"})])
def test_mapping_and_set_sequence_hybrids_rejected_across_all_paths(bad_seq: Any) -> None:
    codebook = Codebook.load()
    sample_pak = _sample_pak()

    # Spans rejected with invalid_spans across all 4 paths
    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", salient_spans=bad_seq),
        lambda: HybridPak.build(codebook, "H2", {}, salient_spans=bad_seq),
        lambda: HybridPakMapping(
            pak=sample_pak,
            handoff_type="H2",
            packed_header="c0.1/H2:0.0.0.0.0",
            salient_spans=bad_seq,
        ),
        lambda: pak_from_hybrid_dict(
            {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": bad_seq}
        ),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "invalid_spans"

    # Artifacts rejected with invalid_artifacts across all 4 paths
    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=bad_seq),
        lambda: HybridPak.build(codebook, "H2", {}, artifact_refs=bad_seq),
        lambda: HybridPakMapping(
            pak=sample_pak,
            handoff_type="H2",
            packed_header="c0.1/H2:0.0.0.0.0",
            artifact_refs=bad_seq,
        ),
        lambda: pak_from_hybrid_dict(
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": [],
                "artifacts": bad_seq,
            }
        ),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "invalid_artifacts"


class _ListSet(list, Set):
    pass


class _TupleSet(tuple, Set):
    pass


def test_artifact_cycles_deep_nesting_dag_userstring_and_list_tuple_sets_across_all_paths() -> None:
    codebook = Codebook.load()
    sample_pak = _sample_pak()

    def _assert_all_four_reject(artifacts: list[Any], expected_code: str) -> None:
        for fn in (
            lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=artifacts),
            lambda: HybridPak.build(codebook, "H2", {}, artifact_refs=artifacts),
            lambda: HybridPakMapping(
                pak=sample_pak,
                handoff_type="H2",
                packed_header="c0.1/H2:0.0.0.0.0",
                artifact_refs=artifacts,
            ),
            lambda: pak_from_hybrid_dict(
                {
                    "type": "H2",
                    "header": "c0.1/H2:0.0.0.0.0",
                    "spans": [],
                    "artifacts": artifacts,
                }
            ),
        ):
            with pytest.raises(HandoffCodecError) as exc:
                fn()
            assert exc.value.code == expected_code

    # 1. Self-referential dict cycle
    dict_cycle: dict[str, Any] = {}
    dict_cycle["self"] = dict_cycle
    _assert_all_four_reject([dict_cycle], "malformed_json")

    # 2. Self-referential list cycle
    list_cycle: list[Any] = []
    list_cycle.append(list_cycle)
    _assert_all_four_reject([{"cycle": list_cycle}], "malformed_json")

    # 3. Deeply nested container (> Python & C recursion limits)
    deep: dict[str, Any] = {"leaf": 1}
    for _ in range(max(sys.getrecursionlimit() + 50, 4000)):
        deep = {"n": deep}
    _assert_all_four_reject([deep], "malformed_json")

    # 4. Valid shared non-cyclic DAG reference -> accepted and round-trips cleanly
    shared = {"k": "v"}
    raw_dag = {
        "type": "H2",
        "header": "c0.1/H2:0.0.0.0.0",
        "spans": [],
        "artifacts": [{"a": shared, "b": shared}],
    }
    hp = HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"a": shared, "b": shared}])
    hp_built = HybridPak.build(codebook, "H2", {}, artifact_refs=[{"a": shared, "b": shared}])
    mapped = pak_from_hybrid_dict(raw_dag)
    direct_mapping = HybridPakMapping(
        pak=sample_pak,
        handoff_type="H2",
        packed_header="c0.1/H2:0.0.0.0.0",
        artifact_refs=[{"a": shared, "b": shared}],
    )
    assert hp.artifact_refs == ({"a": {"k": "v"}, "b": {"k": "v"}},)
    assert hp_built.artifact_refs == ({"a": {"k": "v"}, "b": {"k": "v"}},)
    assert direct_mapping.artifact_refs == ({"a": {"k": "v"}, "b": {"k": "v"}},)
    assert pak_to_hybrid_dict(mapped) == raw_dag

    # 5. Nested UserString -> malformed_json (no RecursionError)
    _assert_all_four_reject([{"u": UserString("a")}], "malformed_json")

    # 6. ListSet and TupleSet containing non-string mapping keys -> invalid_artifact
    _assert_all_four_reject([{"x": _ListSet([{1: "one"}])}], "invalid_artifact")
    _assert_all_four_reject([{"x": _TupleSet([{1: "one"}])}], "invalid_artifact")


class _Rows(list):
    def __iter__(self):
        return map(dict, super().__iter__())


class _ListMap(list, Mapping):
    def __getitem__(self, key: Any) -> Any:
        return super().__getitem__(key)

    def __iter__(self):
        return list.__iter__(self)

    def __len__(self) -> int:
        return list.__len__(self)


def _nested_list(depth: int) -> Any:
    val: Any = 1
    for _ in range(depth):
        val = [val]
    return val


def _nested_dict(depth: int) -> dict[str, Any]:
    val: dict[str, Any] = {"leaf": 1}
    for _ in range(depth):
        val = {"n": val}
    return val


def test_r5_rows_listmap_chainmap_and_exact_depth_cap_across_all_paths() -> None:
    codebook = Codebook.load()
    sample_pak = _sample_pak()

    def _assert_all_four_reject(artifacts: list[Any], expected_code: str) -> None:
        for fn in (
            lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=artifacts),
            lambda: HybridPak.build(codebook, "H2", {}, artifact_refs=artifacts),
            lambda: HybridPakMapping(
                pak=sample_pak,
                handoff_type="H2",
                packed_header="c0.1/H2:0.0.0.0.0",
                artifact_refs=artifacts,
            ),
            lambda: pak_from_hybrid_dict(
                {
                    "type": "H2",
                    "header": "c0.1/H2:0.0.0.0.0",
                    "spans": [],
                    "artifacts": artifacts,
                }
            ),
        ):
            with pytest.raises(HandoffCodecError) as exc:
                fn()
            assert exc.value.code == expected_code

    def _assert_all_four_accept(
        artifacts: list[Any], expected_normalized: list[dict[str, Any]]
    ) -> None:
        hp = HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=artifacts)
        hp_built = HybridPak.build(codebook, "H2", {}, artifact_refs=artifacts)
        direct_mapping = HybridPakMapping(
            pak=sample_pak,
            handoff_type="H2",
            packed_header="c0.1/H2:0.0.0.0.0",
            artifact_refs=artifacts,
        )
        mapped = pak_from_hybrid_dict(
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": [],
                "artifacts": artifacts,
            }
        )
        assert hp.artifact_refs == tuple(expected_normalized)
        assert hp_built.artifact_refs == tuple(expected_normalized)
        assert direct_mapping.artifact_refs == tuple(expected_normalized)
        assert mapped.artifact_refs == tuple(expected_normalized)
        assert pak_to_hybrid_dict(mapped)["artifacts"] == expected_normalized

    # 1. Rows(list) custom __iter__ yielding non-string mapping key -> invalid_artifact
    _assert_all_four_reject([{"x": _Rows([[(1, "one")]])}], "invalid_artifact")

    # 2. Nested ListMap(list, Mapping): valid accepted without TypeError, invalid rejected;
    #    top-level ListMap rejected with invalid_artifact.
    _assert_all_four_accept([{"x": _ListMap([{"k": "v"}])}], [{"x": [{"k": "v"}]}])
    _assert_all_four_reject([{"x": _ListMap([{1: "one"}])}], "invalid_artifact")
    _assert_all_four_reject([_ListMap([{"k": "v"}])], "invalid_artifact")

    # 3. Cyclic and deeply nested ChainMap (both top-level and nested) -> malformed_json
    cyclic_cm: ChainMap[Any, Any] = ChainMap()
    cyclic_cm.maps.append(cyclic_cm)
    deep_cm: ChainMap[Any, Any] = ChainMap({"k": "v"})
    for _ in range(1200):
        deep_cm = ChainMap(deep_cm)

    _assert_all_four_reject([cyclic_cm], "malformed_json")
    _assert_all_four_reject([{"metadata": cyclic_cm}], "malformed_json")
    _assert_all_four_reject([deep_cm], "malformed_json")
    _assert_all_four_reject([{"metadata": deep_cm}], "malformed_json")

    # 4. Exact depth boundary: depth 64 passes on all 4 paths, depth 65 and 986 reject on all 4 paths
    ok_list_64 = {"x": _nested_list(64)}
    ok_dict_64 = _nested_dict(64)
    _assert_all_four_accept([ok_list_64], [ok_list_64])
    _assert_all_four_accept([ok_dict_64], [ok_dict_64])

    _assert_all_four_reject([{"x": _nested_list(65)}], "malformed_json")
    _assert_all_four_reject([_nested_dict(65)], "malformed_json")
    _assert_all_four_reject([{"x": _nested_list(986)}], "malformed_json")

    # 5. Single-pass iterator normalization (custom __iter__ called only once, never re-invoked)
    class _FlipFlopList(list):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def __iter__(self):
            self.calls += 1
            if self.calls == 1:
                return iter([{"ok": 1}])
            return iter([{1: "poison"}])

    ff = _FlipFlopList()
    mapped_ff = pak_from_hybrid_dict(
        {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": [], "artifacts": [{"rows": ff}]}
    )
    assert ff.calls == 1
    assert mapped_ff.artifact_refs == ({"rows": [{"ok": 1}]},)
    assert pak_to_hybrid_dict(mapped_ff)["artifacts"] == [{"rows": [{"ok": 1}]}]

    # 6. Cyclic ChainMap passed directly as hybrid_data -> malformed_json (no RecursionError)
    with pytest.raises(HandoffCodecError) as exc_top_cm:
        pak_from_hybrid_dict(cyclic_cm)
    assert exc_top_cm.value.code == "malformed_json"


class _MultiMapping(Mapping):
    def __init__(self, pairs: list[tuple[str, Any]]) -> None:
        self._pairs = pairs

    def __getitem__(self, key: str) -> Any:
        for k, v in self._pairs:
            if k == key:
                return v
        raise KeyError(key)

    def __iter__(self):
        return (k for k, _ in self._pairs)

    def __len__(self) -> int:
        return len(self._pairs)

    def items(self):
        return list(self._pairs)


class _CollidingStr(str):
    def __new__(cls, text: str, tag: int):
        obj = super().__new__(cls, text)
        obj._tag = tag
        return obj

    def __hash__(self) -> int:
        return hash((str.__str__(self), self._tag))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _CollidingStr):
            return str.__str__(self) == str.__str__(other) and self._tag == other._tag
        return False


class _LazyList(list):
    def __iter__(self):
        n = list.__getitem__(self, 0)
        if n > 0:
            yield _LazyList([n - 1])
        else:
            yield "done"


class _LazyDict(dict):
    def __init__(self, n: int) -> None:
        super().__init__()
        self._n = n

    def items(self):
        if self._n > 0:
            return [("next", _LazyDict(self._n - 1))]
        return [("leaf", "ok")]


class _ClosedMapping(Mapping):
    def __contains__(self, key: object) -> bool:
        raise ValueError("invalid operation on closed mapping")

    def __getitem__(self, key: Any) -> Any:
        raise ValueError("invalid operation on closed mapping")

    def __iter__(self):
        raise ValueError("invalid operation on closed mapping")

    def __len__(self) -> int:
        raise ValueError("invalid operation on closed mapping")


class _HugeStringSeq(Sequence):
    def __init__(self, size: int) -> None:
        self._size = size

    def __getitem__(self, index: Any) -> str:
        if isinstance(index, int) and 0 <= index < self._size:
            return "ok"
        raise IndexError(index)

    def __len__(self) -> int:
        return self._size


def test_r6_duplicate_keys_strong_ancestors_lookup_errors_and_lazy_sequences_all_paths() -> None:
    codebook = Codebook.load()
    sample_pak = _sample_pak()

    def _assert_all_four_reject_artifacts(artifacts: Any, expected_code: str) -> None:
        for fn in (
            lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=artifacts),
            lambda: HybridPak.build(codebook, "H2", {}, artifact_refs=artifacts),
            lambda: HybridPakMapping(
                pak=sample_pak,
                handoff_type="H2",
                packed_header="c0.1/H2:0.0.0.0.0",
                artifact_refs=artifacts,
            ),
            lambda: pak_from_hybrid_dict(
                {
                    "type": "H2",
                    "header": "c0.1/H2:0.0.0.0.0",
                    "spans": [],
                    "artifacts": artifacts,
                }
            ),
        ):
            with pytest.raises(HandoffCodecError) as exc:
                fn()
            assert exc.value.code == expected_code

    def _assert_all_four_reject_spans(spans: Any, expected_code: str) -> None:
        for fn in (
            lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", salient_spans=spans),
            lambda: HybridPak.build(codebook, "H2", {}, salient_spans=spans),
            lambda: HybridPakMapping(
                pak=sample_pak,
                handoff_type="H2",
                packed_header="c0.1/H2:0.0.0.0.0",
                salient_spans=spans,
            ),
            lambda: pak_from_hybrid_dict(
                {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": spans}
            ),
        ):
            with pytest.raises(HandoffCodecError) as exc:
                fn()
            assert exc.value.code == expected_code

    # 1. Duplicate normalized keys (top-level MultiMapping & nested str-subclass collision)
    _assert_all_four_reject_artifacts(
        [_MultiMapping([("id", "first"), ("id", "second")])], "invalid_artifact"
    )
    _assert_all_four_reject_artifacts(
        [{"m": {_CollidingStr("k", 1): "first", _CollidingStr("k", 2): "second"}}],
        "invalid_artifact",
    )

    # 2. Dynamically generated acyclic containers (LazyList and LazyDict) across all 4 paths
    expected_list: Any = ["done"]
    for _ in range(12):
        expected_list = [expected_list]
    expected_dict: dict[str, Any] = {"leaf": "ok"}
    for _ in range(12):
        expected_dict = {"next": expected_dict}

    for make_art, expected in (
        (lambda: [{"chain": _LazyList([12])}], [{"chain": expected_list}]),
        (lambda: [_LazyDict(12)], [expected_dict]),
    ):
        hp = HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=make_art())
        hp_built = HybridPak.build(codebook, "H2", {}, artifact_refs=make_art())
        direct = HybridPakMapping(
            pak=sample_pak,
            handoff_type="H2",
            packed_header="c0.1/H2:0.0.0.0.0",
            artifact_refs=make_art(),
        )
        mapped = pak_from_hybrid_dict(
            {
                "type": "H2",
                "header": "c0.1/H2:0.0.0.0.0",
                "spans": [],
                "artifacts": make_art(),
            }
        )
        assert hp.artifact_refs == tuple(expected)
        assert hp_built.artifact_refs == tuple(expected)
        assert direct.artifact_refs == tuple(expected)
        assert mapped.artifact_refs == tuple(expected)
        assert pak_to_hybrid_dict(mapped)["artifacts"] == expected

    # 3. Top-level mapping lookup TypeError (_ListMap) and ValueError (_ClosedMapping)
    with pytest.raises(HandoffCodecError) as exc_lm:
        pak_from_hybrid_dict(_ListMap(["type", "header", "spans"]))
    assert exc_lm.value.code == "malformed_json"

    with pytest.raises(HandoffCodecError) as exc_closed:
        pak_from_hybrid_dict(_ClosedMapping())
    assert exc_closed.value.code == "malformed_json"

    # 4. Lazy sequence validation on range(10**25) and huge valid string Sequence across all 4 paths
    _assert_all_four_reject_spans(range(10**25), "invalid_span")
    _assert_all_four_reject_spans(_HugeStringSeq(10**25), "too_many_spans")
    _assert_all_four_reject_artifacts(range(10**25), "invalid_artifact")


class _IndexErrorOnGetMapping(dict):
    def __getitem__(self, key: Any) -> Any:
        if key == "tag":
            raise IndexError("empty value list")
        return super().__getitem__(key)

    def items(self):  # type: ignore[override]
        return [(k, self[k]) for k in self]


class _KeyErrorOnGetMapping(dict):
    def __getitem__(self, key: Any) -> Any:
        if key == "tag":
            raise KeyError("empty value list")
        return super().__getitem__(key)


def test_hybrid_r11_wrapped_lookup_errors_on_importer_and_mapping() -> None:
    from collections import ChainMap
    from types import MappingProxyType

    sample_pak = _sample_pak()
    for wrapped in (
        MappingProxyType(_IndexErrorOnGetMapping(id="one", tag=None)),
        ChainMap(_KeyErrorOnGetMapping(id="one", tag=None)),
    ):
        for fn in (
            lambda w=wrapped: HybridPakMapping(
                pak=sample_pak,
                handoff_type="H2",
                packed_header="c0.1/H2:0.0.0.0.0",
                artifact_refs=[w],
            ),
            lambda w=wrapped: pak_from_hybrid_dict(
                {"type": "H2", "header": "c0.1/H2:0.0.0.0.0", "spans": [], "artifacts": [w]}
            ),
        ):
            with pytest.raises(HandoffCodecError) as exc:
                fn()
            assert exc.value.code == "malformed_json"

    for wrapped_outer in (
        MappingProxyType(
            _IndexErrorOnGetMapping(type="H2", header="c0.1/H2:0.0.0.0.0", spans=[], tag=None)
        ),
        ChainMap(_KeyErrorOnGetMapping(type="H2", header="c0.1/H2:0.0.0.0.0", spans=[], tag=None)),
    ):
        with pytest.raises(HandoffCodecError) as exc_outer:
            pak_from_hybrid_dict(wrapped_outer)
        assert exc_outer.value.code == "malformed_json"


HEADER = "c0.1/H2:0.0.0.0.0"


def _four_paths(spans: Any = (), artifacts: Any = ()) -> list[Any]:
    """Every way to make or import a HybridPak; each call reads the inputs afresh."""
    return [
        lambda: HybridPak("H2", HEADER, spans, artifacts),
        lambda: HybridPak.build(
            Codebook.load(), "H2", {}, salient_spans=spans, artifact_refs=artifacts
        ),
        lambda: HybridPakMapping(_sample_pak(), "H2", HEADER, spans, artifacts),
        lambda: pak_from_hybrid_dict(
            {"type": "H2", "header": HEADER, "spans": spans, "artifacts": artifacts}
        ),
    ]


def _code(fn: Any) -> str | None:
    try:
        fn()
    except HandoffCodecError as exc:
        return exc.code
    return None


class _OneShotList(list):
    """Yields its items on the first pass and nothing afterwards."""

    calls = 0

    def __iter__(self):
        self.calls += 1
        return list.__iter__(self) if self.calls == 1 else iter(())


class _BoomList(list):
    def __iter__(self):
        raise RuntimeError("boom")


class _Items(dict):
    """A mapping whose ``items()`` is whatever the test supplies."""

    def __init__(self, items: Any) -> None:
        super().__init__(id="ignored")
        self._make = items

    def items(self):  # type: ignore[override]
        return self._make()


@pytest.mark.parametrize("wrap", [dict, OrderedDict, lambda p: MappingProxyType(dict(p))])
@pytest.mark.parametrize("artifacts_first", [False, True])
@pytest.mark.parametrize(
    ("spans", "code"),
    [
        (["\ud800"], "invalid_span"),
        (["a", "b", "c"], "too_many_spans"),
        (["x" * 241], "span_too_large"),
        ("text", "invalid_spans"),
        ([], "malformed_json"),
    ],
)
def test_field_order_and_mapping_type_never_change_the_verdict(
    wrap: Any, artifacts_first: bool, spans: Any, code: str
) -> None:
    pairs = [("spans", spans), ("artifacts", _BoomList([{}]))]
    if artifacts_first:
        pairs.reverse()
    data = wrap([("type", "H2"), ("header", HEADER), *pairs])
    assert _code(lambda: pak_from_hybrid_dict(data)) == code


def test_shared_one_shot_spans_cannot_hide_behind_artifacts() -> None:
    shared = _OneShotList(["a", "b", "c"])
    data = OrderedDict(
        type="H2",
        header=HEADER,
        artifacts=[{"excerpt": shared, "tags": _OneShotList(["v"])}],
        spans=shared,
    )
    assert _code(lambda: pak_from_hybrid_dict(data)) == "too_many_spans"
    assert shared.calls == 1


def test_each_place_in_the_input_is_read_once() -> None:
    for build in range(4):
        rows = _OneShotList([{"id": "a"}])
        assert _four_paths(artifacts=rows)[build]().artifact_refs == ({"id": "a"},)
        assert rows.calls == 1
        # An object at two places is read at each place, as json.dumps does.
        shared = _OneShotList(["v"])
        result = _four_paths(artifacts=[{"x": shared}, {"x": shared}])[build]()
        assert result.artifact_refs == ({"x": ["v"]}, {"x": []})


def test_a_reused_buffer_is_copied_as_it_was_at_each_step() -> None:
    class Reused(list):
        def __init__(self, values: list[Any], wrap: Any) -> None:
            super().__init__(values)
            self._wrap = wrap

        def __iter__(self):
            row: dict[str, Any] = {}
            for value in list.__iter__(self):
                row["id"] = value
                yield self._wrap(row)
                row.clear()

    for wrap in (lambda row: row, MappingProxyType, ChainMap, UserDict):
        for fn in _four_paths(artifacts=Reused(["old", "new"], wrap)):
            assert fn().artifact_refs == ({"id": "old"}, {"id": "new"})
        for fn in _four_paths(artifacts=Reused(["old", float("nan")], wrap)):
            assert _code(fn) == "malformed_json"


def test_proxy_over_a_mutating_mapping_is_rejected_when_the_second_read_is_bad() -> None:
    def make() -> Any:
        cell = ["ok"]

        class Row(dict):
            def items(self):  # type: ignore[override]
                yield "first", cell
                cell[0] = float("nan")  # type: ignore[call-overload]
                yield "second", cell

        return MappingProxyType(Row())

    for build in range(4):
        assert _code(_four_paths(artifacts=[make()])[build]) == "malformed_json"


def test_mappings_are_read_through_their_own_items() -> None:
    class Upper(dict):
        def __iter__(self):
            return (key for key in dict.__iter__(self) if key != "hidden")

    class NanOnRead(dict):
        def __getitem__(self, key: Any) -> Any:
            return float("nan")

    factory = iter(["HASH", "ID"]).__next__
    chain = ChainMap(defaultdict(factory), {"id": "x"}, {"sha256": "y"})
    expected = dict(ChainMap(defaultdict(iter(["HASH", "ID"]).__next__), *chain.maps[1:]).items())
    mapped = pak_from_hybrid_dict(
        {"type": "H2", "header": HEADER, "spans": [], "artifacts": [chain]}
    )
    assert mapped.artifact_refs == (expected,)
    assert mapped.pak.anchors[0].anchor_id == expected["id"] == "ID"
    assert mapped.pak.anchors[0].source_hash == expected["sha256"] == "HASH"

    for fn in _four_paths(artifacts=[ChainMap(Upper(id="a", hidden=float("nan")))]):
        assert fn().artifact_refs == ({"id": "a"},)
    backed = UserDict()
    backed.data = NanOnRead(id="ok")
    for bad in (backed, ChainMap(backed), {"nested": backed}):
        for fn in _four_paths(artifacts=[bad]):
            assert _code(fn) == "malformed_json"
    for good in (UserDict(id=1), ChainMap({"id": 1}), MappingProxyType({"id": 1})):
        for fn in _four_paths(artifacts=[good, {"nested": good}]):
            result = fn().artifact_refs
            assert result == ({"id": 1}, {"nested": {"id": 1}})
            assert type(result[1]["nested"]) is dict


def test_default_factories_keep_native_chainmap_results_and_fail_as_codec_errors() -> None:
    def chain(*values: Any) -> Any:
        return ChainMap(defaultdict(iter(values).__next__), {"id": "x"})

    for build in range(4):
        # A defaultdict stores what its factory made, so a second read sees the same value.
        once = chain("only")
        assert _four_paths(artifacts=[once, once])[build]().artifact_refs == (
            {"id": "only"},
            {"id": "only"},
        )
        # The factory raises StopIteration: an explicit rejection, not a raw error.
        assert _code(_four_paths(artifacts=[chain()])[build]) == "malformed_json"

        calls = itertools.count()

        def missing_then_nan() -> Any:
            if next(calls) == 0:
                raise KeyError("missing")
            return float("nan")

        twice = defaultdict(missing_then_nan)
        effective_nan = ChainMap(twice, twice, {"id": "ok"})
        assert _code(_four_paths(artifacts=[effective_nan])[build]) == "malformed_json"


def test_a_chainmap_is_iterated_once_per_place() -> None:
    calls = 0

    class Counted(ChainMap):
        def __iter__(self):
            nonlocal calls
            calls += 1
            return super().__iter__()

    row = Counted({"kind": "file", "value": "a.py"})
    hybrid = HybridPak.build(Codebook.load(), "H2", {}, refs=[row], artifact_refs=[row])
    assert hybrid.artifact_refs == ({"kind": "file", "value": "a.py"},)
    assert calls == 1


def test_metadata_changed_by_the_refs_iterator_is_read_after_the_change() -> None:
    row = ChainMap(defaultdict(lambda: "made", kind="file", value="a.py", id="ok"), {"extra": "x"})

    class Refs(list):
        def __iter__(self):
            yield row
            row["id"] = float("nan")

    assert (
        _code(
            lambda: HybridPak.build(
                Codebook.load(), "H2", {}, refs=Refs([row]), artifact_refs=[row]
            )
        )
        == "malformed_json"
    )


@pytest.mark.timeout(120)  # Large input: more than 30 seconds on a busy computer.
def test_copy_limits_bound_shared_wide_long_and_endless_input() -> None:
    shared: Any = ["leaf"]
    for _ in range(40):
        shared = [shared, shared]  # 2**40 places, 41 levels

    class Endless(list):
        def __iter__(self):
            return itertools.repeat("x")

    half = "é" * (_MAX_COPY_BYTES // 4)
    for bad in (
        [{"dag": shared}],
        [{"rows": Endless()}],
        [_Items(lambda: ((str(i), i) for i in itertools.count()))],
        [{"rows": [0] * _MAX_COPY_VALUES}],
        [{}] * (_MAX_COPY_VALUES + 1),
        [{"a": half}, {"b": half}],
        [{"k" * (_MAX_COPY_BYTES + 1): 1}],
        [{"n": 10**5000}],  # more digits than Python prints
    ):
        for fn in _four_paths(artifacts=bad):
            assert _code(fn) == "malformed_json"
    # One artifact, one list and its values: exactly at the limit.
    at_limit = [{"rows": [0] * (_MAX_COPY_VALUES - 2)}]
    assert HybridPak("H2", HEADER, artifact_refs=at_limit).artifact_refs == tuple(at_limit)
    assert len(HybridPak("H2", HEADER, artifact_refs=[{"a": half}]).artifact_refs) == 1


def test_endless_outer_fields_and_blank_build_spans_are_rejected() -> None:
    endless = _Items(lambda: ((str(i), i) for i in itertools.count()))
    assert _code(lambda: pak_from_hybrid_dict(endless)) == "invalid_hybrid_pak"

    class Blank(list):
        def __iter__(self):
            return itertools.repeat(" ")

    assert (
        _code(lambda: HybridPak.build(Codebook.load(), "H2", {}, salient_spans=Blank()))
        == "too_many_spans"
    )


@pytest.mark.parametrize(
    "bad_outer",
    [
        _MultiMapping([("type", "H2"), ("type", "H3"), ("header", HEADER), ("spans", [])]),
        _MultiMapping([("type", "H2"), ("header", HEADER), ("spans", ["a"]), ("spans", ["b"])]),
        {_CollidingStr("spans", 1): [], _CollidingStr("spans", 2): [], "type": "H2", "header": ""},
        {"type": "H2", "header": HEADER, "spans": [], 1: "one"},
    ],
)
def test_duplicate_and_non_string_outer_fields_are_rejected(bad_outer: Any) -> None:
    assert _code(lambda: pak_from_hybrid_dict(bad_outer)) == "invalid_hybrid_pak"


def test_cycles_through_the_artifact_list_or_the_outer_mapping_are_rejected() -> None:
    loop: list[Any] = []
    loop.append({"self": loop})
    for fn in _four_paths(artifacts=loop):
        assert _code(fn) == "malformed_json"
    outer: dict[str, Any] = {"type": "H2", "header": HEADER, "spans": []}
    outer["artifacts"] = [outer]
    assert _code(lambda: pak_from_hybrid_dict(outer)) == "malformed_json"


def test_copy_is_plain_and_independent_of_the_input() -> None:
    class Text(str):
        def encode(self, *args: Any, **kwargs: Any) -> bytes:
            raise OverflowError("hostile str.encode")

        def strip(self, *args: Any) -> str:
            return "not blank"

    class Number(int):
        pass

    source = {Text("k"): [Text("v"), Number(3), True, None, 1.5, (1, [2])]}
    for fn in _four_paths(spans=[Text("s")], artifacts=[source]):
        result = fn()
        assert result.salient_spans == ("s",)
        assert type(result.salient_spans[0]) is str
        (plain,) = result.artifact_refs
        assert plain == {"k": ["v", 3, True, None, 1.5, (1, [2])]}
        assert [type(v) for v in plain["k"]] == [str, int, bool, type(None), float, tuple]
        assert type(next(iter(plain))) is str
        source_values = next(iter(source.values()))
        source_values.append("later")
        assert len(plain["k"]) == 6
        source_values.pop()
    assert _code(lambda: HybridPak(Text("  "), HEADER)) == "invalid_handoff_type"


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

# SPDX-License-Identifier: Apache-2.0
"""Unit tests for tokenpak.context.codec (codebook, schemas, HybridPak, EnvelopeGuard, Fraction accounting)."""

from __future__ import annotations

import sys
from collections import ChainMap, UserList, UserString
from collections.abc import Mapping, Sequence, Set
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
    with pytest.raises(HandoffCodecError) as exc_surr:
        canonical_json("\ud800")
    assert exc_surr.value.code == "malformed_json"
    with pytest.raises(HandoffCodecError) as exc_surr_obj:
        canonical_json({"k": "\ud800"})
    assert exc_surr_obj.value.code == "malformed_json"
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


@pytest.mark.parametrize(
    "spans",
    [
        (),
        ("single span",),
        ("first span", "second span"),
        ("a" * 239,),
        ("a" * 240,),
        ("a" * 240, "b" * 240),
        ("é" * 120,),  # 120 chars == 240 UTF-8 bytes
        ("中" * 80,),  # 80 chars == 240 UTF-8 bytes
        ("😀" * 60,),  # 60 chars == 240 UTF-8 bytes
        ("é" * 119 + "ab",),  # 238 + 2 == 240 UTF-8 bytes
    ],
)
def test_hybrid_pak_accepts_canonical_span_boundaries_verbatim(spans: tuple[str, ...]) -> None:
    cb = Codebook.load()
    hp_direct = HybridPak("H2", "c0.1/H2:0.0.0.0.0", salient_spans=spans)
    hp_built = HybridPak.build(cb, "H2", {}, salient_spans=list(spans))
    assert hp_direct.salient_spans == spans
    assert hp_built.salient_spans == spans
    assert hp_direct.to_dict()["spans"] == list(spans)
    assert hp_built.to_dict()["spans"] == list(spans)


@pytest.mark.parametrize(
    ("spans", "expected_code"),
    [
        (("a", "b", "c"), "too_many_spans"),
        (("x" * 241,), "span_too_large"),
        (("ok", "x" * 241), "span_too_large"),
        (("é" * 120 + "a",), "span_too_large"),  # 121 chars, 241 UTF-8 bytes
        (("é" * 121,), "span_too_large"),  # 121 chars, 242 UTF-8 bytes
        (("中" * 80 + "a",), "span_too_large"),  # 81 chars, 241 UTF-8 bytes
        (("中" * 81,), "span_too_large"),  # 81 chars, 243 UTF-8 bytes
        (("😀" * 60 + "a",), "span_too_large"),  # 61 chars, 241 UTF-8 bytes
        (("😀" * 61,), "span_too_large"),  # 61 chars, 244 UTF-8 bytes
        ("ab", "invalid_spans"),  # bare str must not split into characters
        (b"ab", "invalid_spans"),
        (bytearray(b"ab"), "invalid_spans"),
        (memoryview(b"ab"), "invalid_spans"),
        ({"a": "b"}, "invalid_spans"),
        ({"a", "b"}, "invalid_spans"),
        (None, "invalid_spans"),
        (123, "invalid_spans"),
        (UserList(["a", "b", "c"]), "too_many_spans"),
        (UserList(["x" * 241]), "span_too_large"),
        ([123], "invalid_span"),
        (["ok", None], "invalid_span"),
        ([b"bytes"], "invalid_span"),
        (["\ud800"], "invalid_span"),
    ],
)
def test_hybrid_pak_rejects_oversized_and_malformed_spans(spans, expected_code: str) -> None:
    cb = Codebook.load()
    with pytest.raises(HandoffCodecError) as exc_direct:
        HybridPak("H2", "c0.1/H2:0.0.0.0.0", salient_spans=spans)
    assert exc_direct.value.code == expected_code

    with pytest.raises(HandoffCodecError) as exc_built:
        HybridPak.build(cb, "H2", {}, salient_spans=spans)
    assert exc_built.value.code == expected_code


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    [
        ({"handoff_type": "", "packed_header": "c0.1/H2:0.0.0.0.0"}, "invalid_handoff_type"),
        ({"handoff_type": "   ", "packed_header": "c0.1/H2:0.0.0.0.0"}, "invalid_handoff_type"),
        ({"handoff_type": "\ud800", "packed_header": "c0.1/H2:0.0.0.0.0"}, "invalid_handoff_type"),
        ({"handoff_type": 123, "packed_header": "c0.1/H2:0.0.0.0.0"}, "invalid_handoff_type"),
        ({"handoff_type": "H2", "packed_header": 123}, "invalid_header"),
        ({"handoff_type": "H2", "packed_header": None}, "invalid_header"),
        ({"handoff_type": "H2", "packed_header": "\ud800"}, "invalid_header"),
        (
            {"handoff_type": "H2", "packed_header": "c0.1/H2:0.0.0.0.0", "max_spans": -1},
            "invalid_bounds",
        ),
        (
            {"handoff_type": "H2", "packed_header": "c0.1/H2:0.0.0.0.0", "max_spans": True},
            "invalid_bounds",
        ),
        (
            {"handoff_type": "H2", "packed_header": "c0.1/H2:0.0.0.0.0", "max_span_bytes": -1},
            "invalid_bounds",
        ),
        (
            {"handoff_type": "H2", "packed_header": "c0.1/H2:0.0.0.0.0", "artifact_refs": "bad"},
            "invalid_artifacts",
        ),
        (
            {
                "handoff_type": "H2",
                "packed_header": "c0.1/H2:0.0.0.0.0",
                "artifact_refs": {"a": 1},
            },
            "invalid_artifacts",
        ),
        (
            {"handoff_type": "H2", "packed_header": "c0.1/H2:0.0.0.0.0", "artifact_refs": [123]},
            "invalid_artifact",
        ),
        (
            {
                "handoff_type": "H2",
                "packed_header": "c0.1/H2:0.0.0.0.0",
                "artifact_refs": [{"score": float("nan")}],
            },
            "malformed_json",
        ),
        (
            {
                "handoff_type": "H2",
                "packed_header": "c0.1/H2:0.0.0.0.0",
                "artifact_refs": [{"score": float("inf")}],
            },
            "malformed_json",
        ),
        (
            {
                "handoff_type": "H2",
                "packed_header": "c0.1/H2:0.0.0.0.0",
                "artifact_refs": [{"score": float("-inf")}],
            },
            "malformed_json",
        ),
        (
            {
                "handoff_type": "H2",
                "packed_header": "c0.1/H2:0.0.0.0.0",
                "artifact_refs": [{"\ud800": "v"}],
            },
            "malformed_json",
        ),
        (
            {
                "handoff_type": "H2",
                "packed_header": "c0.1/H2:0.0.0.0.0",
                "artifact_refs": [{"k": "\ud800"}],
            },
            "malformed_json",
        ),
        (
            {
                "handoff_type": "H2",
                "packed_header": "c0.1/H2:0.0.0.0.0",
                "artifact_refs": bytearray(b"ab"),
            },
            "invalid_artifacts",
        ),
        (
            {
                "handoff_type": "H2",
                "packed_header": "c0.1/H2:0.0.0.0.0",
                "artifact_refs": memoryview(b"ab"),
            },
            "invalid_artifacts",
        ),
        (
            {
                "handoff_type": "H2",
                "packed_header": "c0.1/H2:0.0.0.0.0",
                "artifact_refs": [{1: "one"}],
            },
            "invalid_artifact",
        ),
        (
            {
                "handoff_type": "H2",
                "packed_header": "c0.1/H2:0.0.0.0.0",
                "artifact_refs": [{None: "x"}],
            },
            "invalid_artifact",
        ),
        (
            {
                "handoff_type": "H2",
                "packed_header": "c0.1/H2:0.0.0.0.0",
                "artifact_refs": [{"nested": {1: "two"}}],
            },
            "invalid_artifact",
        ),
        (
            {
                "handoff_type": "H2",
                "packed_header": "c0.1/H2:0.0.0.0.0",
                "artifact_refs": [{"items": [{1: "in_list"}]}],
            },
            "invalid_artifact",
        ),
    ],
)
def test_hybrid_pak_rejects_malformed_fields_and_artifacts(kwargs, expected_code: str) -> None:
    with pytest.raises(HandoffCodecError) as exc:
        HybridPak(**kwargs)
    assert exc.value.code == expected_code


class _CustomSeq(Sequence):
    def __init__(self, items):
        self._items = tuple(items)

    def __getitem__(self, index):
        return self._items[index]

    def __len__(self) -> int:
        return len(self._items)


def test_hybrid_pak_accepts_abc_sequences_and_rejects_generators_and_surrogates() -> None:
    cb = Codebook.load()
    spans_ul = UserList(["span-1", "a" * 240])
    arts_ul = UserList([{"id": "art-1", "bytes": 12}])
    hp_direct = HybridPak(
        "H2",
        "c0.1/H2:0.0.0.0.0",
        salient_spans=spans_ul,
        artifact_refs=arts_ul,
    )
    hp_built = HybridPak.build(
        cb,
        "H2",
        {},
        salient_spans=spans_ul,
        artifact_refs=arts_ul,
    )
    assert hp_direct.salient_spans == ("span-1", "a" * 240)
    assert hp_built.salient_spans == ("span-1", "a" * 240)
    assert hp_direct.artifact_refs == ({"id": "art-1", "bytes": 12},)
    assert hp_built.artifact_refs == ({"id": "art-1", "bytes": 12},)

    spans_custom = _CustomSeq(["é" * 120])
    arts_custom = _CustomSeq([{"id": "art-2"}])
    hp_custom = HybridPak.build(
        cb,
        "H2",
        {},
        salient_spans=spans_custom,
        artifact_refs=arts_custom,
    )
    assert hp_custom.salient_spans == ("é" * 120,)
    assert hp_custom.artifact_refs == ({"id": "art-2"},)

    # Custom sequences exceeding bounds still reject cleanly
    with pytest.raises(HandoffCodecError) as exc_many:
        HybridPak.build(cb, "H2", {}, salient_spans=_CustomSeq(["a", "b", "c"]))
    assert exc_many.value.code == "too_many_spans"
    with pytest.raises(HandoffCodecError) as exc_big:
        HybridPak.build(cb, "H2", {}, salient_spans=_CustomSeq(["x" * 241]))
    assert exc_big.value.code == "span_too_large"

    # Generators are not Sequences and must be rejected
    with pytest.raises(HandoffCodecError) as exc_gen:
        HybridPak("H2", "c0.1/H2:0.0.0.0.0", salient_spans=(s for s in ["ok"]))
    assert exc_gen.value.code == "invalid_spans"
    with pytest.raises(HandoffCodecError) as exc_gen_art:
        HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=(a for a in [{"id": "a"}]))
    assert exc_gen_art.value.code == "invalid_artifacts"

    # Lone surrogate in type or artifacts via HybridPak.build raises HandoffCodecError
    with pytest.raises(HandoffCodecError) as exc_type_surr:
        HybridPak.build(cb, "\ud800", {})
    assert exc_type_surr.value.code == "invalid_handoff_type"
    with pytest.raises(HandoffCodecError) as exc_art_key:
        HybridPak.build(cb, "H2", {}, artifact_refs=[{"\ud800": "v"}])
    assert exc_art_key.value.code == "malformed_json"
    with pytest.raises(HandoffCodecError) as exc_art_val:
        HybridPak.build(cb, "H2", {}, artifact_refs=[{"k": "\ud800"}])
    assert exc_art_val.value.code == "malformed_json"

    # Lone surrogates in header refs raise HandoffCodecError (never raw UnicodeEncodeError)
    with pytest.raises(HandoffCodecError) as exc_ref_val:
        HybridPak.build(cb, "H2", {}, refs=[{"kind": "file", "value": "\ud800"}])
    assert exc_ref_val.value.code == "invalid_ref"
    with pytest.raises(HandoffCodecError) as exc_ref_kind:
        HybridPak.build(cb, "H2", {}, refs=[{"kind": "\ud800", "value": "x"}])
    assert exc_ref_kind.value.code == "invalid_ref"


class _MappingSeq(dict, Sequence):
    pass


class _SetSeq(set, Sequence):
    def __getitem__(self, index):
        return list(self)[index]


@pytest.mark.parametrize("bad_seq", [_MappingSeq({"a": "b"}), _SetSeq({"a"})])
def test_hybrid_pak_rejects_mapping_and_set_sequence_hybrids(bad_seq) -> None:
    cb = Codebook.load()
    with pytest.raises(HandoffCodecError) as exc_spans_direct:
        HybridPak("H2", "c0.1/H2:0.0.0.0.0", salient_spans=bad_seq)
    assert exc_spans_direct.value.code == "invalid_spans"
    with pytest.raises(HandoffCodecError) as exc_spans_build:
        HybridPak.build(cb, "H2", {}, salient_spans=bad_seq)
    assert exc_spans_build.value.code == "invalid_spans"
    with pytest.raises(HandoffCodecError) as exc_arts_direct:
        HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=bad_seq)
    assert exc_arts_direct.value.code == "invalid_artifacts"
    with pytest.raises(HandoffCodecError) as exc_arts_build:
        HybridPak.build(cb, "H2", {}, artifact_refs=bad_seq)
    assert exc_arts_build.value.code == "invalid_artifacts"


class _ListSet(list, Set):
    pass


class _TupleSet(tuple, Set):
    pass


def test_hybrid_pak_artifact_cycles_deep_nesting_dag_userstring_and_list_tuple_sets() -> None:
    cb = Codebook.load()

    # 1. Self-referential dict cycle -> malformed_json (no RecursionError)
    dict_cycle: dict = {}
    dict_cycle["self"] = dict_cycle
    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[dict_cycle]),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[dict_cycle]),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "malformed_json"

    # 2. Self-referential list cycle -> malformed_json (no RecursionError)
    list_cycle: list = []
    list_cycle.append(list_cycle)
    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"cycle": list_cycle}]),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[{"cycle": list_cycle}]),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "malformed_json"

    # 3. Deeply nested container (> Python & C recursion limits) -> malformed_json (no RecursionError)
    deep: dict = {"leaf": 1}
    for _ in range(100_000):  # The C limit is above 10,000 on some systems.
        deep = {"n": deep}
    with pytest.raises(HandoffCodecError) as exc_canon:
        canonical_json(deep)
    assert exc_canon.value.code == "malformed_json"
    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[deep]),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[deep]),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "malformed_json"

    # 4. Valid shared non-cyclic DAG reference -> accepted and preserved
    shared = {"k": "v"}
    hp_direct = HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"a": shared, "b": shared}])
    hp_built = HybridPak.build(cb, "H2", {}, artifact_refs=[{"a": shared, "b": shared}])
    assert hp_direct.artifact_refs == ({"a": {"k": "v"}, "b": {"k": "v"}},)
    assert hp_built.artifact_refs == ({"a": {"k": "v"}, "b": {"k": "v"}},)

    # 5. Nested UserString -> malformed_json (no RecursionError)
    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"u": UserString("a")}]),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[{"u": UserString("a")}]),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "malformed_json"

    # 6. ListSet / TupleSet containing non-string mapping keys -> invalid_artifact
    for container in (_ListSet([{1: "one"}]), _TupleSet([{1: "one"}])):
        for fn in (
            lambda c=container: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"x": c}]),
            lambda c=container: HybridPak.build(cb, "H2", {}, artifact_refs=[{"x": c}]),
        ):
            with pytest.raises(HandoffCodecError) as exc:
                fn()
            assert exc.value.code == "invalid_artifact"


class _Rows(list):
    def __iter__(self):
        return map(dict, super().__iter__())


class _ListMap(list, Mapping):
    def __getitem__(self, key):
        return super().__getitem__(key)

    def __iter__(self):
        return list.__iter__(self)

    def __len__(self) -> int:
        return list.__len__(self)


def _nested_list(depth: int):
    v: object = 1
    for _ in range(depth):
        v = [v]
    return v


def _nested_dict(depth: int) -> dict:
    d: dict = {"leaf": 1}
    for _ in range(depth):
        d = {"n": d}
    return d


def test_hybrid_pak_r5_rows_listmap_chainmap_and_exact_depth_cap() -> None:
    cb = Codebook.load()

    # 1. Custom list.__iter__ yielding non-string mapping key -> invalid_artifact
    rows_bad = _Rows([[(1, "one")]])
    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"x": rows_bad}]),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[{"x": rows_bad}]),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "invalid_artifact"

    # 2. Nested ListMap(list, Mapping): valid accepted as array, invalid rejected with invalid_artifact;
    #    top-level ListMap rejected with invalid_artifact.
    lm_valid = _ListMap([{"k": "v"}])
    hp_lm = HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"x": lm_valid}])
    hp_lm_built = HybridPak.build(cb, "H2", {}, artifact_refs=[{"x": lm_valid}])
    assert hp_lm.artifact_refs == ({"x": [{"k": "v"}]},)
    assert hp_lm_built.artifact_refs == ({"x": [{"k": "v"}]},)

    lm_bad = _ListMap([{1: "one"}])
    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"x": lm_bad}]),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[{"x": lm_bad}]),
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[lm_valid]),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[lm_valid]),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "invalid_artifact"

    # 3. Cyclic and deeply nested ChainMap (both top-level and nested) -> malformed_json
    cyclic_cm: ChainMap = ChainMap()
    cyclic_cm.maps.append(cyclic_cm)
    deep_cm: ChainMap = ChainMap({"k": "v"})
    for _ in range(1200):
        deep_cm = ChainMap(deep_cm)

    for bad_art in (cyclic_cm, {"metadata": cyclic_cm}, deep_cm, {"metadata": deep_cm}):
        for fn in (
            lambda a=bad_art: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[a]),
            lambda a=bad_art: HybridPak.build(cb, "H2", {}, artifact_refs=[a]),
        ):
            with pytest.raises(HandoffCodecError) as exc:
                fn()
            assert exc.value.code == "malformed_json"

    # 4. Exact deterministic depth boundary: depth 64 passes, depth 65 and 986 reject with malformed_json
    ok_list_64 = {"x": _nested_list(64)}
    ok_dict_64 = _nested_dict(64)
    assert HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[ok_list_64]).artifact_refs == (
        ok_list_64,
    )
    assert HybridPak.build(cb, "H2", {}, artifact_refs=[ok_dict_64]).artifact_refs == (ok_dict_64,)

    for too_deep in ({"x": _nested_list(65)}, _nested_dict(65), {"x": _nested_list(986)}):
        for fn in (
            lambda a=too_deep: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[a]),
            lambda a=too_deep: HybridPak.build(cb, "H2", {}, artifact_refs=[a]),
        ):
            with pytest.raises(HandoffCodecError) as exc:
                fn()
            assert exc.value.code == "malformed_json"


class _MultiMapping(Mapping):
    def __init__(self, pairs: list[tuple[str, object]]) -> None:
        self._pairs = pairs

    def __getitem__(self, key: str):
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


class _HugeStringSeq(Sequence):
    def __init__(self, size: int) -> None:
        self._size = size

    def __getitem__(self, index: int) -> str:
        if 0 <= index < self._size:
            return "ok"
        raise IndexError(index)

    def __len__(self) -> int:
        return self._size


def test_hybrid_pak_r6_duplicate_keys_strong_ancestors_lazy_sequences_and_cyclic_refs() -> None:
    cb = Codebook.load()

    # 1. Duplicate normalized keys (top-level MultiMapping and nested str-subclass collision)
    dup_top = _MultiMapping([("id", "first"), ("id", "second")])
    dup_nested = {"m": {_CollidingStr("k", 1): "first", _CollidingStr("k", 2): "second"}}
    for bad_art in (dup_top, dup_nested):
        for fn in (
            lambda a=bad_art: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[a]),
            lambda a=bad_art: HybridPak.build(cb, "H2", {}, artifact_refs=[a]),
        ):
            with pytest.raises(HandoffCodecError) as exc:
                fn()
            assert exc.value.code == "invalid_artifact"

    # 2. Dynamically generated acyclic containers must NOT false-positive on recycled id()
    hp_lazy_list = HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"chain": _LazyList([12])}])
    hp_lazy_list_built = HybridPak.build(cb, "H2", {}, artifact_refs=[{"chain": _LazyList([12])}])
    expected_list: object = ["done"]
    for _ in range(12):
        expected_list = [expected_list]
    assert hp_lazy_list.artifact_refs == ({"chain": expected_list},)
    assert hp_lazy_list_built.artifact_refs == ({"chain": expected_list},)

    hp_lazy_dict = HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[_LazyDict(12)])
    hp_lazy_dict_built = HybridPak.build(cb, "H2", {}, artifact_refs=[_LazyDict(12)])
    expected_dict: dict = {"leaf": "ok"}
    for _ in range(12):
        expected_dict = {"next": expected_dict}
    assert hp_lazy_dict.artifact_refs == (expected_dict,)
    assert hp_lazy_dict_built.artifact_refs == (expected_dict,)

    # 3. Lazy sequence validation on range(10**25) and huge valid string Sequence (O(1) fail)
    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", salient_spans=range(10**25)),
        lambda: HybridPak.build(cb, "H2", {}, salient_spans=range(10**25)),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "invalid_span"

    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", salient_spans=_HugeStringSeq(10**25)),
        lambda: HybridPak.build(cb, "H2", {}, salient_spans=_HugeStringSeq(10**25)),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "too_many_spans"

    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=range(10**25)),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=range(10**25)),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "invalid_artifact"

    # 4. Self-referential ChainMap in Codebook.pack() / HybridPak.build() refs -> invalid_ref
    cyclic_cm: ChainMap = ChainMap()
    cyclic_cm.maps.append(cyclic_cm)
    with pytest.raises(HandoffCodecError) as exc_pack:
        cb.pack("H2", {}, refs=[cyclic_cm])
    assert exc_pack.value.code == "invalid_ref"
    with pytest.raises(HandoffCodecError) as exc_build:
        HybridPak.build(cb, "H2", {}, refs=[cyclic_cm])
    assert exc_build.value.code == "invalid_ref"


def test_build_strips_outer_whitespace_and_blank_spans_but_the_pak_itself_is_verbatim() -> None:
    cb = Codebook.load()
    built = HybridPak.build(cb, "H2", {}, salient_spans=["", "  a  ", " \n", " " + "x" * 240])
    assert built.salient_spans == ("a", "x" * 240)
    assert HybridPak("H2", "h", salient_spans=("  a  ", "")).salient_spans == ("  a  ", "")
    with pytest.raises(HandoffCodecError) as direct:
        HybridPak("H2", "h", salient_spans=(" " + "x" * 240,))
    assert direct.value.code == "span_too_large"
    with pytest.raises(HandoffCodecError) as blanks:
        HybridPak("H2", "h", salient_spans=("", "", ""))
    assert blanks.value.code == "too_many_spans"
    with pytest.raises(HandoffCodecError) as padded:
        HybridPak.build(cb, "H2", {}, salient_spans=["", "a", "b", "c"])
    assert padded.value.code == "too_many_spans"


def test_canonical_json_reports_overflow_and_build_reports_unreadable_refs() -> None:
    class Overflowing(list):
        def __iter__(self):
            raise OverflowError("too big")

    with pytest.raises(HandoffCodecError) as exc:
        canonical_json(Overflowing([1]))
    assert exc.value.code == "malformed_json"
    for refs in (Overflowing([1]), [123]):
        with pytest.raises(HandoffCodecError) as bad_refs:
            HybridPak.build(Codebook.load(), "H2", {}, refs=refs)
        assert bad_refs.value.code == "invalid_ref"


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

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
        ("  keep verbatim whitespace  ",),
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
        (("", "", ""), "too_many_spans"),
        (("x" * 241,), "span_too_large"),
        (("ok", "x" * 241), "span_too_large"),
        (("é" * 120 + "a",), "span_too_large"),  # 121 chars, 241 UTF-8 bytes
        (("é" * 121,), "span_too_large"),  # 121 chars, 242 UTF-8 bytes
        (("中" * 80 + "a",), "span_too_large"),  # 81 chars, 241 UTF-8 bytes
        (("中" * 81,), "span_too_large"),  # 81 chars, 243 UTF-8 bytes
        (("😀" * 60 + "a",), "span_too_large"),  # 61 chars, 241 UTF-8 bytes
        (("😀" * 61,), "span_too_large"),  # 61 chars, 244 UTF-8 bytes
        ((" " + "x" * 240,), "span_too_large"),  # must not strip down to 240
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
    for _ in range(max(sys.getrecursionlimit() + 50, 4000)):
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


class _OneShotList(list):
    def __init__(self, values: list[object]) -> None:
        super().__init__(values)
        self.calls = 0

    def __iter__(self):
        self.calls += 1
        if self.calls == 1:
            return list.__iter__(self)
        return iter([])


class _OverflowList(list):
    def __iter__(self):
        len(range(10**25))
        return iter([])


def test_hybrid_pak_r7_dag_memoization_height_bound_and_overflow_guard() -> None:
    cb = Codebook.load()

    # 1. Shared DAG with one-shot iterator list subclass -> both branches get ["ok"], 1 iter call
    for builder in (
        lambda s: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"a": s, "b": s}]),
        lambda s: HybridPak.build(cb, "H2", {}, artifact_refs=[{"a": s, "b": s}]),
    ):
        shared = _OneShotList(["ok"])
        hp = builder(shared)
        assert shared.calls == 1
        assert hp.artifact_refs == ({"a": ["ok"], "b": ["ok"]},)
        assert hp.artifact_refs[0]["a"] is not hp.artifact_refs[0]["b"]

    # 2. Shared DAG branch placed deeper than max_depth (64) must still reject with malformed_json
    branch = _nested_list(10)  # height 9 (10 nested lists)
    ok_wrap = branch
    for _ in range(54):  # branch at depth 55 -> 55 + 9 == 64 (valid)
        ok_wrap = {"n": ok_wrap}
    hp_ok = HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"a": branch, "b": ok_wrap}])
    assert hp_ok.artifact_refs[0]["a"] == branch

    too_deep_wrap = branch
    for _ in range(55):  # branch at depth 56 -> 56 + 9 == 65 > 64 (reject)
        too_deep_wrap = {"n": too_deep_wrap}
    for fn in (
        lambda: HybridPak(
            "H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"a": branch, "b": too_deep_wrap}]
        ),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[{"a": branch, "b": too_deep_wrap}]),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "malformed_json"

    # 3. OverflowError inside canonical_json() -> malformed_json
    with pytest.raises(HandoffCodecError) as exc_ovf:
        canonical_json(_OverflowList())
    assert exc_ovf.value.code == "malformed_json"


class _OverflowEncodeStr(str):
    def encode(self, *args: object, **kwargs: object) -> bytes:
        raise OverflowError("hostile str.encode")


class _FakeNonEmptyStripStr(str):
    def strip(self, *args: object, **kwargs: object) -> str:
        return "H2"


def test_hybrid_pak_r8_cross_artifact_dag_starlette_multidict_and_str_subclass() -> None:
    from starlette.datastructures import ImmutableMultiDict, MultiDict

    cb = Codebook.load()

    # 1. Shared one-shot container across sibling artifact entries & repeated root mapping
    for builder in (
        lambda arts: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=arts).artifact_refs,
        lambda arts: HybridPak.build(cb, "H2", {}, artifact_refs=arts).artifact_refs,
    ):
        shared = _OneShotList(["ok"])
        arts = builder([{"a": shared}, {"b": shared}])
        assert shared.calls == 1
        assert arts == ({"a": ["ok"]}, {"b": ["ok"]})
        assert arts[0]["a"] is not arts[1]["b"]

        shared_root_list = _OneShotList(["root_ok"])
        root_entry = {"k": shared_root_list}
        arts_root = builder([root_entry, root_entry])
        assert shared_root_list.calls == 1
        assert arts_root == ({"k": ["root_ok"]}, {"k": ["root_ok"]})
        assert arts_root[0] is not arts_root[1]

    # Shared depth-65 branch across artifact entries must still be rejected
    branch = _nested_list(10)  # height 9
    too_deep_wrap: object = branch
    for _ in range(55):  # depth 56 + height 9 == 65 > 64
        too_deep_wrap = {"n": too_deep_wrap}
    for fn in (
        lambda: HybridPak(
            "H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"a": branch}, {"b": too_deep_wrap}]
        ),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[{"a": branch}, {"b": too_deep_wrap}]),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "malformed_json"

    # 2. Starlette MultiDict / ImmutableMultiDict duplicate artifact keys rejected
    for md_cls in (MultiDict, ImmutableMultiDict):
        dup_art = md_cls([("id", "first"), ("id", "second")])
        for fn in (
            lambda a=dup_art: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[a]),
            lambda a=dup_art: HybridPak.build(cb, "H2", {}, artifact_refs=[a]),
        ):
            with pytest.raises(HandoffCodecError) as exc:
                fn()
            assert exc.value.code == "invalid_artifact"

    # 3. Hostile str subclasses for type/header normalized to plain str cleanly
    hp_ovf_type = HybridPak(_OverflowEncodeStr("H2"), _OverflowEncodeStr("c0.1/H2:0.0.0.0.0"))
    assert type(hp_ovf_type.handoff_type) is str and hp_ovf_type.handoff_type == "H2"
    assert (
        type(hp_ovf_type.packed_header) is str and hp_ovf_type.packed_header == "c0.1/H2:0.0.0.0.0"
    )

    hp_built = HybridPak.build(cb, _OverflowEncodeStr("H2"), {})
    assert type(hp_built.handoff_type) is str and hp_built.handoff_type == "H2"

    for fn in (
        lambda: HybridPak(_FakeNonEmptyStripStr("   "), "c0.1/H2:0.0.0.0.0"),
        lambda: HybridPak.build(cb, _FakeNonEmptyStripStr("   "), {}),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "invalid_handoff_type"


class _AttrDict(dict):
    __getattr__ = dict.__getitem__


class _AttrDefaultDict(dict):
    def __getattr__(self, key: str) -> object:
        return self.setdefault(key, [])


class _WerkzeugLikeMultiDict(dict):
    def __init__(self, pairs: list[tuple[str, object]]) -> None:
        self._pairs = list(pairs)
        firsts: dict[str, object] = {}
        for k, v in pairs:
            firsts.setdefault(k, v)
        super().__init__(firsts)

    def items(self, multi: bool = False):  # type: ignore[override]
        if multi:
            return iter(self._pairs)
        return super().items()


def test_hybrid_pak_r9_attrdict_cross_field_dag_self_cycle_and_werkzeug_multidict() -> None:
    cb = Codebook.load()

    # 1. AttrDict / defaultdict __getattr__ neither raises KeyError nor mutates input
    ad = _AttrDict(id="ok")
    add = _AttrDefaultDict(id="ok")
    hp_ad = HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[ad, add])
    assert hp_ad.artifact_refs == ({"id": "ok"}, {"id": "ok"})
    assert list(add.keys()) == ["id"]
    hp_ad_build = HybridPak.build(
        cb, "H2", {}, artifact_refs=[_AttrDict(id="ok"), _AttrDefaultDict(id="ok")]
    )
    assert hp_ad_build.artifact_refs == ({"id": "ok"}, {"id": "ok"})

    # 2. Shared _OneShotList across salient_spans and artifact_refs consumed once
    for builder in (
        lambda s: HybridPak("H2", "c0.1/H2:0.0.0.0.0", s, [{"excerpt": s}]),
        lambda s: HybridPak.build(cb, "H2", {}, salient_spans=s, artifact_refs=[{"excerpt": s}]),
    ):
        shared = _OneShotList(["keep"])
        hp = builder(shared)
        assert shared.calls == 1
        assert hp.salient_spans == ("keep",)
        assert hp.artifact_refs == ({"excerpt": ["keep"]},)

    # One-shot artifact sequence referencing itself must be rejected as circular
    self_arts: _OneShotList = _OneShotList([])
    self_arts.append({"self": self_arts})
    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=self_arts),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=self_arts),
    ):
        self_arts.calls = 0
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "malformed_json"

    # 3. Werkzeug-style items(multi=True) duplicate keys rejected at root & nested levels
    dup_w = _WerkzeugLikeMultiDict([("id", "first"), ("id", "second")])
    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[dup_w]),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[dup_w]),
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"nested": dup_w}]),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[{"nested": dup_w}]),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "invalid_artifact"


class _ListsMultiDict(dict):
    """Werkzeug-style MultiDict exposing ``lists()`` including zero-value keys."""

    def __init__(self, list_items: list[tuple[str, list[object]]]) -> None:
        self._list_items = [(k, list(vs)) for k, vs in list_items]
        super().__init__({k: vs[0] for k, vs in self._list_items if vs})

    def lists(self):
        return iter(self._list_items)


def test_hybrid_pak_r10_top_level_alias_build_sharing_and_zero_value_lists() -> None:
    cb = Codebook.load()

    # 1. Nonempty shared one-shot list as BOTH salient_spans and artifact_refs -> invalid_artifact
    for fn in (
        lambda s: HybridPak("H2", "c0.1/H2:0.0.0.0.0", s, s),
        lambda s: HybridPak.build(cb, "H2", {}, salient_spans=s, artifact_refs=s),
    ):
        shared_nonempty = _OneShotList(["keep"])
        with pytest.raises(HandoffCodecError) as exc:
            fn(shared_nonempty)
        assert exc.value.code == "invalid_artifact"
        assert shared_nonempty.calls == 1

    # Empty shared one-shot list as BOTH salient_spans and artifact_refs -> accepted, 1 iter call
    for fn in (
        lambda s: HybridPak("H2", "c0.1/H2:0.0.0.0.0", s, s),
        lambda s: HybridPak.build(cb, "H2", {}, salient_spans=s, artifact_refs=s),
    ):
        shared_empty = _OneShotList([])
        hp = fn(shared_empty)
        assert shared_empty.calls == 1
        assert hp.salient_spans == ()
        assert hp.artifact_refs == ()

    # 2. HybridPak.build() shared refs & artifact_refs preserves artifact & header ref
    shared_refs = _OneShotList([{"kind": "file", "value": "tokenpak/context/codec.py"}])
    hp_shared_refs = HybridPak.build(cb, "H2", {}, refs=shared_refs, artifact_refs=shared_refs)
    assert shared_refs.calls == 1
    assert hp_shared_refs.artifact_refs == ({"kind": "file", "value": "tokenpak/context/codec.py"},)
    hp_plain_refs = HybridPak.build(
        cb,
        "H2",
        {},
        refs=[{"kind": "file", "value": "tokenpak/context/codec.py"}],
        artifact_refs=[{"kind": "file", "value": "tokenpak/context/codec.py"}],
    )
    assert hp_shared_refs.to_dict() == hp_plain_refs.to_dict()

    # HybridPak.build() shared 3 H1 risk flags with salient_spans -> too_many_spans (not empty!)
    h1_flags_spec = next(f for f in cb.raw["types"]["H1"]["fields"] if f.get("kind") == "flags")
    h1_flag_name = h1_flags_spec["name"]
    h1_risks = [c for c in h1_flags_spec["categories"] if c != "unknown"][:3]
    shared_flags3 = _OneShotList(h1_risks)
    with pytest.raises(HandoffCodecError) as exc_flags:
        HybridPak.build(cb, "H1", {h1_flag_name: shared_flags3}, salient_spans=shared_flags3)
    assert exc_flags.value.code == "too_many_spans"
    assert shared_flags3.calls == 1

    # 2 valid H1 risk flags shared with salient_spans -> packs both header flags & spans cleanly
    shared_flags2 = _OneShotList(h1_risks[:2])
    hp_f2 = HybridPak.build(cb, "H1", {h1_flag_name: shared_flags2}, salient_spans=shared_flags2)
    hp_f2_plain = HybridPak.build(
        cb, "H1", {h1_flag_name: list(h1_risks[:2])}, salient_spans=list(h1_risks[:2])
    )
    assert shared_flags2.calls == 1
    assert hp_f2.to_dict() == hp_f2_plain.to_dict()

    # 3. Zero-value key in Werkzeug-style lists() rejected; legitimate single [] value preserved
    zero_val = _ListsMultiDict([("id", ["one"]), ("tag", [])])
    for fn in (
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[zero_val]),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[zero_val]),
        lambda: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[{"nested": zero_val}]),
        lambda: HybridPak.build(cb, "H2", {}, artifact_refs=[{"nested": zero_val}]),
    ):
        with pytest.raises(HandoffCodecError) as exc:
            fn()
        assert exc.value.code == "invalid_artifact"

    legit_empty_list = _ListsMultiDict([("id", ["one"]), ("tag", [[]])])
    hp_legit = HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[legit_empty_list])
    assert hp_legit.artifact_refs == ({"id": "one", "tag": []},)


class _CIDict(dict):
    """Case-insensitive mapping preserving original keys on iteration (like CIMultiDict)."""

    def get(self, key: object, default: object = None) -> object:
        if isinstance(key, str):
            low = key.lower()
            for k, v in self.items():
                if isinstance(k, str) and k.lower() == low:
                    return v
            return default
        return super().get(key, default)


class _FailingOneShotRefs(list):
    def __init__(self) -> None:
        super().__init__([{"kind": "file", "value": "ok.py"}])
        self.calls = 0

    def __iter__(self):
        self.calls += 1
        if self.calls == 1:
            yield {"kind": "file", "value": "ok.py"}
            raise ValueError("malformed json item")
        return iter([])


class _IndexErrorOnGetMapping(dict):
    def __getitem__(self, key: object) -> object:
        if key == "tag":
            raise IndexError("empty value list")
        return super().__getitem__(key)

    def items(self):  # type: ignore[override]
        return [(k, self[k]) for k in self]


class _KeyErrorOnGetMapping(dict):
    def __getitem__(self, key: object) -> object:
        if key == "tag":
            raise KeyError("empty value list")
        return super().__getitem__(key)


def test_hybrid_pak_r11_ci_fields_lazy_refs_and_wrapped_lookup_errors() -> None:
    from types import MappingProxyType

    cb = Codebook.load()

    # 1. Case-insensitive fields mapping with shared salient_spans preserves packed header
    h1_flags_spec = next(f for f in cb.raw["types"]["H1"]["fields"] if f.get("kind") == "flags")
    h1_flag_name = h1_flags_spec["name"]
    h1_flag = next(c for c in h1_flags_spec["categories"] if c != "unknown")
    enum_spec = next(f for f in cb.raw["types"]["H1"]["fields"] if f.get("kind") == "enum")
    enum_name = enum_spec["name"]
    enum_val = next(c for c in enum_spec["categories"] if c != "unknown")

    flags = [h1_flag]
    ci_fields = _CIDict({enum_name.upper(): enum_val, h1_flag_name: flags})
    hp_shared = HybridPak.build(cb, "H1", ci_fields, salient_spans=flags)
    hp_separate = HybridPak.build(cb, "H1", ci_fields, salient_spans=list(flags))
    assert hp_shared.to_dict() == hp_separate.to_dict()
    _, unpacked_fields, _ = cb.unpack(hp_shared.packed_header)
    assert unpacked_fields[enum_name] == enum_val

    # Shared case-insensitive ref mapping preserves VALUE lookup in packed header
    ci_ref = _CIDict({"kind": "file", "VALUE": "a.py"})
    hp_ref_shared = HybridPak.build(cb, "H2", {}, refs=[ci_ref], artifact_refs=[ci_ref])
    hp_ref_sep = HybridPak.build(cb, "H2", {}, refs=[ci_ref], artifact_refs=[dict(ci_ref)])
    assert hp_ref_shared.packed_header == hp_ref_sep.packed_header
    assert hp_ref_shared.to_dict() == hp_ref_sep.to_dict()

    # Shared one-shot sequence of CI ref mappings as BOTH refs and artifact_refs
    ci_ref2 = _CIDict({"kind": "file", "VALUE": "b.py"})
    shared_ci_refs = _OneShotList([ci_ref2])
    hp_ref_alias = HybridPak.build(cb, "H2", {}, refs=shared_ci_refs, artifact_refs=shared_ci_refs)
    assert shared_ci_refs.calls == 1
    _, _, unpacked_refs = cb.unpack(hp_ref_alias.packed_header)
    assert unpacked_refs == [{"kind": "file", "value": "b.py"}]

    # 2. Failed reference iteration raises invalid_ref in 1 pass without retrying
    failing_refs = _FailingOneShotRefs()
    with pytest.raises(HandoffCodecError) as exc_ref:
        HybridPak.build(cb, "H2", {}, refs=failing_refs)
    assert exc_ref.value.code == "invalid_ref"
    assert failing_refs.calls == 1

    # 3. Wrapped LookupError (IndexError via MappingProxyType, KeyError via ChainMap) -> malformed_json
    for wrapped in (
        MappingProxyType(_IndexErrorOnGetMapping(id="one", tag=None)),
        ChainMap(_KeyErrorOnGetMapping(id="one", tag=None)),
    ):
        for fn in (
            lambda w=wrapped: HybridPak("H2", "c0.1/H2:0.0.0.0.0", artifact_refs=[w]),
            lambda w=wrapped: HybridPak.build(cb, "H2", {}, artifact_refs=[w]),
        ):
            with pytest.raises(HandoffCodecError) as exc:
                fn()
            assert exc.value.code == "malformed_json"


class _KeyErrorOneShotRefs(list):
    def __init__(self) -> None:
        super().__init__([{"kind": "file", "value": "ok.py"}])
        self.calls = 0

    def __iter__(self):
        self.calls += 1
        if self.calls == 1:
            raise KeyError("missing ref value")
        return iter([])


def test_hybrid_pak_r12_nested_shared_ci_refs_userlist_flag_type_and_ref_lookup_error() -> None:
    from collections import UserList

    cb = Codebook.load()

    # 1. Nested shared refs (list, tuple, _OneShotList) with _CIDict preserve header VALUE lookup
    for container_fn in (
        lambda r: [r],
        lambda r: (r,),
        lambda r: _OneShotList([r]),
    ):
        ci_ref = _CIDict({"kind": "file", "VALUE": "a.py"})
        shared_refs = container_fn(ci_ref)
        hp_shared = HybridPak.build(
            cb, "H2", {}, refs=shared_refs, artifact_refs=[{"refs": shared_refs}]
        )
        hp_separate = HybridPak.build(
            cb, "H2", {}, refs=[ci_ref], artifact_refs=[{"refs": [dict(ci_ref)]}]
        )
        assert hp_shared.packed_header == hp_separate.packed_header
        _, _, urefs = cb.unpack(hp_shared.packed_header)
        assert urefs == [{"kind": "file", "value": "a.py"}]
        if isinstance(shared_refs, _OneShotList):
            assert shared_refs.calls == 1

    # 2. UserList shared between H1 flags field and salient_spans still fails invalid_flag_type
    h1_flags_spec = next(f for f in cb.raw["types"]["H1"]["fields"] if f.get("kind") == "flags")
    h1_flag_name = h1_flags_spec["name"]
    h1_flag = next(c for c in h1_flags_spec["categories"] if c != "unknown")
    flags_ul = UserList([h1_flag])
    for spans_arg in (flags_ul, flags_ul.copy()):
        with pytest.raises(HandoffCodecError) as exc_flag:
            HybridPak.build(cb, "H1", {h1_flag_name: flags_ul}, salient_spans=spans_arg)
        assert exc_flag.value.code == "invalid_flag_type"

    # 3. Reference LookupError (one-shot KeyError iterator & ChainMap missing value) -> invalid_ref
    ke_refs = _KeyErrorOneShotRefs()
    with pytest.raises(HandoffCodecError) as exc_ke:
        HybridPak.build(cb, "H2", {}, refs=ke_refs)
    assert exc_ke.value.code == "invalid_ref"
    assert ke_refs.calls == 1

    class _ValueLookupErr(dict):
        def __getitem__(self, key: object) -> object:
            if key == "value":
                raise KeyError("empty value list")
            return super().__getitem__(key)

    with pytest.raises(HandoffCodecError) as exc_cm_ref:
        HybridPak.build(cb, "H2", {}, refs=[ChainMap(_ValueLookupErr(kind="file", value=None))])
    assert exc_cm_ref.value.code == "invalid_ref"


class _BoolLookupErrRefs(list):
    def __init__(self, items: list[object]) -> None:
        super().__init__(items)
        self.iter_calls = 0

    def __bool__(self) -> bool:
        raise KeyError("bool failed")

    def __iter__(self):
        self.iter_calls += 1
        if self.iter_calls == 1:
            return list.__iter__(self)
        return iter([])


class _IndexErrSeq(list):
    def __iter__(self):
        raise IndexError("seq boom")


def test_hybrid_pak_r13_authoritative_misses_original_flag_elems_seq_lookup_and_ref_bool() -> None:
    cb = Codebook.load()

    # 1. Shared mappings preserve authoritative lookup misses (no normalized fallback override)
    f_miss = {_CollidingStr("outcome", 1): "succeeded"}
    hp_f_shared = HybridPak.build(cb, "H2", f_miss, artifact_refs=[f_miss])
    hp_f_sep = HybridPak.build(cb, "H2", f_miss, artifact_refs=[dict(f_miss)])
    assert hp_f_shared.packed_header == hp_f_sep.packed_header
    _, unpacked_f, _ = cb.unpack(hp_f_shared.packed_header)
    assert unpacked_f["outcome"] == "unknown"

    r_miss_kind = {_CollidingStr("kind", 1): "file", "value": "a.py"}
    with pytest.raises(HandoffCodecError) as exc_rk:
        HybridPak.build(cb, "H2", {}, refs=[r_miss_kind], artifact_refs=[r_miss_kind])
    assert exc_rk.value.code == "unknown_ref_kind"

    r_miss_val = {"kind": "file", _CollidingStr("value", 1): "a.py"}
    hp_rv_shared = HybridPak.build(cb, "H2", {}, refs=[r_miss_val], artifact_refs=[r_miss_val])
    hp_rv_sep = HybridPak.build(cb, "H2", {}, refs=[r_miss_val], artifact_refs=[dict(r_miss_val)])
    assert hp_rv_shared.packed_header == hp_rv_sep.packed_header
    _, _, unpacked_rv = cb.unpack(hp_rv_shared.packed_header)
    assert unpacked_rv == [{"kind": "file", "value": ""}]

    # 2. Shared flag elements preserve original _CollidingStr element semantics -> invalid_flag_value
    h1_flags_spec = next(f for f in cb.raw["types"]["H1"]["fields"] if f.get("kind") == "flags")
    h1_flag_name = h1_flags_spec["name"]
    h1_flag = next(c for c in h1_flags_spec["categories"] if c != "unknown")
    for container_fn in (
        lambda x: [x],
        lambda x: (x,),
        lambda x: _OneShotList([x]),
    ):
        bad_flags_span = container_fn(_CollidingStr(h1_flag, 1))
        with pytest.raises(HandoffCodecError) as exc_bf1:
            HybridPak.build(cb, "H1", {h1_flag_name: bad_flags_span}, salient_spans=bad_flags_span)
        assert exc_bf1.value.code == "invalid_flag_value"

        bad_flags_art = container_fn(_CollidingStr(h1_flag, 1))
        with pytest.raises(HandoffCodecError) as exc_bf2:
            HybridPak.build(
                cb, "H1", {h1_flag_name: bad_flags_art}, artifact_refs=[{"flags": bad_flags_art}]
            )
        assert exc_bf2.value.code == "invalid_flag_value"

    # 3. Sequence LookupError (KeyError / IndexError) translated cleanly (invalid_ref when non-empty refs fails, malformed_json in spans/artifacts)
    for seq_cls in (_KeyErrorOneShotRefs, _IndexErrSeq):
        s_art = seq_cls()
        with pytest.raises(HandoffCodecError) as exc_sa:
            HybridPak.build(cb, "H2", {}, refs=s_art, artifact_refs=s_art)
        assert exc_sa.value.code == ("invalid_ref" if bool(s_art) else "malformed_json")

        s_art_only = seq_cls()
        with pytest.raises(HandoffCodecError) as exc_sao:
            HybridPak.build(cb, "H2", {}, artifact_refs=s_art_only)
        assert exc_sao.value.code == "malformed_json"

        s_nested = seq_cls()
        with pytest.raises(HandoffCodecError) as exc_sn:
            HybridPak.build(cb, "H2", {}, artifact_refs=[{"refs": s_nested}])
        assert exc_sn.value.code == "malformed_json"

        s_span = seq_cls()
        with pytest.raises(HandoffCodecError) as exc_sp:
            HybridPak("H2", "c0.1/H2:0.0.0.0.0", salient_spans=s_span)
        assert exc_sp.value.code == "malformed_json"

    # 4. Shared refs with failing __bool__() still raise invalid_ref without iterating
    b_outer = _BoolLookupErrRefs([{"kind": "file", "value": "a.py"}])
    with pytest.raises(HandoffCodecError) as exc_bo:
        HybridPak.build(cb, "H2", {}, refs=b_outer, artifact_refs=b_outer)
    assert exc_bo.value.code == "invalid_ref"
    assert b_outer.iter_calls == 0

    b_nested = _BoolLookupErrRefs([{"kind": "file", "value": "a.py"}])
    with pytest.raises(HandoffCodecError) as exc_bn:
        HybridPak.build(cb, "H2", {}, refs=b_nested, artifact_refs=[{"refs": b_nested}])
    assert exc_bn.value.code == "invalid_ref"
    assert b_nested.iter_calls == 0


class _OnePassTruthList(list):
    def __init__(self, items: list[object]) -> None:
        super().__init__(items)
        self.used = False
        self.iter_calls = 0

    def __bool__(self) -> bool:
        return not self.used and list.__len__(self) > 0

    def __iter__(self):
        self.used = True
        self.iter_calls += 1
        return list.__iter__(self)


class _PreIterBoolErrList(list):
    def __init__(self, items: list[object]) -> None:
        super().__init__(items)
        self.used = False

    def __bool__(self) -> bool:
        if not self.used:
            raise KeyError("pre-iter bool error")
        return False

    def __iter__(self):
        self.used = True
        return list.__iter__(self)


class _ItemsOnceDict(dict):
    def items(self):  # type: ignore[override]
        while self:
            yield self.popitem()


def test_hybrid_pak_r14_pre_bool_items_once_and_sequence_contract() -> None:
    from collections.abc import Sequence as _AbcSeq

    cb = Codebook.load()

    # 1. OnePass truth-value preserved before consumption (outer & nested)
    op_outer = _OnePassTruthList([{"kind": "file", "value": "a.py"}])
    hp_op = HybridPak.build(cb, "H2", {}, refs=op_outer, artifact_refs=op_outer)
    hp_sep = HybridPak.build(
        cb,
        "H2",
        {},
        refs=[{"kind": "file", "value": "a.py"}],
        artifact_refs=[{"kind": "file", "value": "a.py"}],
    )
    assert op_outer.iter_calls == 1
    assert hp_op.to_dict() == hp_sep.to_dict()

    op_nested = _OnePassTruthList([{"kind": "file", "value": "a.py"}])
    hp_op_n = HybridPak.build(cb, "H2", {}, refs=op_nested, artifact_refs=[{"r": op_nested}])
    assert op_nested.iter_calls == 1
    _, _, unpacked_n = cb.unpack(hp_op_n.packed_header)
    assert unpacked_n == [{"kind": "file", "value": "a.py"}]

    # Pre-iteration truth-value exception preserved even after iteration flips flag
    pre_err = _PreIterBoolErrList([{"kind": "file", "value": "a.py"}])
    with pytest.raises(HandoffCodecError) as exc_pe:
        HybridPak.build(cb, "H2", {}, refs=pre_err, artifact_refs=pre_err)
    assert exc_pe.value.code == "invalid_ref"

    # 2. Destructive ItemsOnce mapping preserves authoritative lookups on fields & refs (direct + nested)
    io_fields = _ItemsOnceDict(outcome="succeeded")
    hp_io_f = HybridPak.build(cb, "H2", io_fields, artifact_refs=[io_fields])
    _, unpacked_io_f, _ = cb.unpack(hp_io_f.packed_header)
    assert unpacked_io_f["outcome"] == "succeeded"
    assert hp_io_f.artifact_refs == ({"outcome": "succeeded"},)

    io_ref = _ItemsOnceDict(kind="file", value="a.py")
    hp_io_r = HybridPak.build(cb, "H2", {}, refs=[io_ref], artifact_refs=[io_ref])
    _, _, unpacked_io_r = cb.unpack(hp_io_r.packed_header)
    assert unpacked_io_r == [{"kind": "file", "value": "a.py"}]

    io_ref_nested = _ItemsOnceDict(kind="file", value="b.py")
    hp_io_rn = HybridPak.build(
        cb, "H2", {}, refs=[io_ref_nested], artifact_refs=[{"ref": io_ref_nested}]
    )
    _, _, unpacked_io_rn = cb.unpack(hp_io_rn.packed_header)
    assert unpacked_io_rn == [{"kind": "file", "value": "b.py"}]

    # 3. Codebook subclass calling len(refs) and isinstance(refs, Sequence) works for omitted & provided refs
    class _LenCheckingCodebook(Codebook):
        def pack(self, handoff_type, fields, refs=()):
            assert isinstance(refs, _AbcSeq)
            _ = len(refs)
            if len(refs) > 0:
                _ = refs[0]
            return super().pack(handoff_type, fields, refs)

    sub_cb = _LenCheckingCodebook(raw=cb.raw, sha256=cb.sha256)
    hp_omitted = HybridPak.build(sub_cb, "H2", {})
    assert hp_omitted.handoff_type == "H2"
    shared_r = [{"kind": "file", "value": "c.py"}]
    hp_prov = HybridPak.build(sub_cb, "H2", {}, refs=shared_r, artifact_refs=shared_r)
    _, _, u_prov = cb.unpack(hp_prov.packed_header)
    assert u_prov == [{"kind": "file", "value": "c.py"}]
    hp_unshared = HybridPak.build(sub_cb, "H2", {}, refs=[{"kind": "file", "value": "d.py"}])
    _, _, u_un = cb.unpack(hp_unshared.packed_header)
    assert u_un == [{"kind": "file", "value": "d.py"}]


class _DestructiveGetCIDict(dict):
    """Case-insensitive mapping whose get() consumes items() destructively."""

    def items(self):  # type: ignore[override]
        while self:
            yield self.popitem()

    def get(self, key: object, default: object = None) -> object:
        if isinstance(key, str):
            low = key.lower()
            for k, v in self.items():
                if isinstance(k, str) and k.lower() == low:
                    return v
            return default
        return super().get(key, default)


class _ToggleBoolRefs(list):
    def __init__(self, items: list[object]) -> None:
        super().__init__(items)
        self.bool_calls = 0

    def __bool__(self) -> bool:
        self.bool_calls += 1
        return self.bool_calls > 1


class _SecondBoolErrRefs(list):
    def __init__(self) -> None:
        super().__init__()
        self.bool_calls = 0

    def __bool__(self) -> bool:
        self.bool_calls += 1
        if self.bool_calls > 1:
            raise KeyError("second bool failed")
        return False


def test_hybrid_pak_r15_no_speculative_ref_lookup_single_bool_and_raw_subclass_args() -> None:
    cb = Codebook.load()

    # 1. Unrelated artifact using destructive get() is preserved & invalid NaN is rejected (single items() pass)
    hp_keep = HybridPak.build(cb, "H2", {}, artifact_refs=[_DestructiveGetCIDict(id="keep")])
    assert hp_keep.artifact_refs == ({"id": "keep"},)
    hp_nested = HybridPak.build(
        cb, "H2", {}, artifact_refs=[{"nested": _DestructiveGetCIDict(id="keep")}]
    )
    assert hp_nested.artifact_refs == ({"nested": {"id": "keep"}},)

    with pytest.raises(HandoffCodecError) as exc_nan:
        HybridPak.build(cb, "H2", {}, artifact_refs=[_DestructiveGetCIDict(id=float("nan"))])
    assert exc_nan.value.code == "malformed_json"

    # 2. Initially-false refs evaluated ONCE (no second __bool__ call)
    tog = _ToggleBoolRefs([{"kind": "file", "value": "a.py"}])
    hp_tog = HybridPak.build(cb, "H2", {}, refs=tog)
    assert tog.bool_calls == 1
    assert cb.unpack(hp_tog.packed_header)[2] == []

    err2 = _SecondBoolErrRefs()
    hp_err2 = HybridPak.build(cb, "H2", {}, refs=err2)
    assert err2.bool_calls == 1
    assert cb.unpack(hp_err2.packed_header)[2] == []

    # 3 & 4. Codebook subclass sees raw untouched refs=() and consistent len/dict on ItemsOnce fields
    class _InspectingCodebook(Codebook):
        def pack(self, handoff_type, fields, refs=()):
            if not refs:
                assert refs == ()
            if "outcome" in fields:
                assert len(fields) == 1
                copied = dict(fields)
                assert copied == {"outcome": "succeeded"}
                return super().pack(handoff_type, copied, refs)
            return super().pack(handoff_type, fields, refs)

    sub_cb = _InspectingCodebook(raw=cb.raw, sha256=cb.sha256)
    hp_sub_empty = HybridPak.build(sub_cb, "H2", {})
    assert hp_sub_empty.handoff_type == "H2"
    hp_sub_io = HybridPak.build(sub_cb, "H2", _ItemsOnceDict(outcome="succeeded"))
    assert cb.unpack(hp_sub_io.packed_header)[1]["outcome"] == "succeeded"


class _ClearingRows(list):
    def __iter__(self):
        for row in list.__iter__(self):
            yield row
            row.clear()


def test_hybrid_pak_r16_clearing_rows_repeated_subclass_pack_ctxvar_and_flag_iter_err() -> None:
    import asyncio

    cb = Codebook.load()

    # 1. Rows that clear yielded dict after yield preserve valid content & reject NaN
    rows_nan = _ClearingRows([{"kind": "file", "value": "a.py", "id": float("nan")}])
    with pytest.raises(HandoffCodecError) as exc_nan:
        HybridPak.build(cb, "H2", {}, refs=rows_nan, artifact_refs=rows_nan)
    assert exc_nan.value.code == "malformed_json"

    rows_keep = _ClearingRows([{"kind": "file", "value": "a.py", "id": "keep"}])
    hp_keep = HybridPak.build(cb, "H2", {}, refs=rows_keep, artifact_refs=rows_keep)
    assert hp_keep.artifact_refs == ({"kind": "file", "value": "a.py", "id": "keep"},)

    rows_nested_keep = _ClearingRows([{"kind": "file", "value": "b.py", "id": "keep2"}])
    hp_nested_keep = HybridPak.build(
        cb, "H2", {}, refs=rows_nested_keep, artifact_refs=[{"r": rows_nested_keep}]
    )
    assert hp_nested_keep.artifact_refs == (
        {"r": [{"kind": "file", "value": "b.py", "id": "keep2"}]},
    )

    # 2. Codebook subclass calling super().pack() twice after mutating work includes new ref & errors
    class _TwiceCodebook(Codebook):
        def pack(self, handoff_type, fields, refs=()):
            work = list(refs)
            super().pack(handoff_type, fields, work)
            work.append({"kind": "file", "value": "extra.py"})
            return super().pack(handoff_type, fields, work)

    twice_cb = _TwiceCodebook(raw=cb.raw, sha256=cb.sha256)
    hp_twice = HybridPak.build(twice_cb, "H2", {}, refs=[{"kind": "file", "value": "a.py"}])
    assert cb.unpack(hp_twice.packed_header)[2] == [
        {"kind": "file", "value": "a.py"},
        {"kind": "file", "value": "extra.py"},
    ]

    class _TwiceBadCodebook(Codebook):
        def pack(self, handoff_type, fields, refs=()):
            work = list(refs)
            super().pack(handoff_type, fields, work)
            work.append({"kind": "bogus_kind", "value": "x"})
            return super().pack(handoff_type, fields, work)

    with pytest.raises(HandoffCodecError) as exc_bad_twice:
        HybridPak.build(
            _TwiceBadCodebook(raw=cb.raw, sha256=cb.sha256),
            "H2",
            {},
            refs=[{"kind": "file", "value": "a.py"}],
        )
    assert exc_bad_twice.value.code == "unknown_ref_kind"

    # 3. ContextVar recording invalidated after build so asyncio.call_soon callback sees updated refs
    callback_headers: list[str] = []
    shared_refs_async = [{"kind": "file", "value": "before.py"}]

    async def _run_async() -> None:
        loop = asyncio.get_running_loop()

        class _SchedulingCodebook(Codebook):
            def pack(self, handoff_type, fields, refs=()):
                hdr = super().pack(handoff_type, fields, refs)
                if not callback_headers:
                    loop.call_soon(
                        lambda: callback_headers.append(
                            cb.pack(handoff_type, fields, shared_refs_async)
                        )
                    )
                return hdr

        sched_cb = _SchedulingCodebook(raw=cb.raw, sha256=cb.sha256)
        HybridPak.build(sched_cb, "H2", {}, refs=shared_refs_async)
        shared_refs_async[0] = {"kind": "file", "value": "after.py"}
        await asyncio.sleep(0)

    asyncio.run(_run_async())
    assert len(callback_headers) == 1
    assert cb.unpack(callback_headers[0])[2] == [{"kind": "file", "value": "after.py"}]

    # 4. Shared flag iterator LookupError translated to malformed_json
    h1_flags_spec = next(f for f in cb.raw["types"]["H1"]["fields"] if f.get("kind") == "flags")
    h1_flag_name = h1_flags_spec["name"]
    h1_flag = next(c for c in h1_flags_spec["categories"] if c != "unknown")
    bad_flags = _IndexErrSeq([h1_flag])
    with pytest.raises(HandoffCodecError) as exc_fl:
        HybridPak.build(cb, "H1", {h1_flag_name: bad_flags}, salient_spans=bad_flags)
    assert exc_fl.value.code == "malformed_json"


class _ClearingItemsDict(dict):
    def items(self):  # type: ignore[override]
        for k, v in dict.items(self):
            yield (k, v)
            if isinstance(v, (dict, list)):
                v.clear()


class _CustomList(list):
    pass


def test_hybrid_pak_r17_shared_nested_clearing_unrelated_refs_nested_map_and_empty_repack() -> None:
    from collections import ChainMap, UserDict
    from types import MappingProxyType

    from tokenpak.protocol.pak_mappings import HybridPakMapping, pak_from_hybrid_dict

    cb = Codebook.load()
    hdr = cb.pack("H2", {})

    # 1. P2-1: Shared nested one-shot iterators preserve spans & reject >2 spans / NaN (plain list + ClearingRows)
    for wrap_refs in (list, _ClearingRows):
        s_too_many = _OneShotList(["a", "b", "c"])
        refs_tm = wrap_refs([{"kind": "file", "value": "a.py", "excerpt": s_too_many}])
        with pytest.raises(HandoffCodecError) as exc_tm:
            HybridPak.build(
                cb, "H2", {}, refs=refs_tm, artifact_refs=refs_tm, salient_spans=s_too_many
            )
        assert exc_tm.value.code == "too_many_spans"
        assert s_too_many.calls == 1

        s_ok = _OneShotList(["keep1", "keep2"])
        refs_ok = wrap_refs([{"kind": "file", "value": "a.py", "excerpt": s_ok}])
        hp_ok = HybridPak.build(
            cb, "H2", {}, refs=refs_ok, artifact_refs=refs_ok, salient_spans=s_ok
        )
        assert hp_ok.salient_spans == ("keep1", "keep2")
        assert hp_ok.artifact_refs == (
            {"kind": "file", "value": "a.py", "excerpt": ["keep1", "keep2"]},
        )
        assert s_ok.calls == 1

        s_nan = _OneShotList([float("nan")])
        refs_nan = wrap_refs([{"kind": "file", "value": "a.py", "excerpt": s_nan}])
        with pytest.raises(HandoffCodecError) as exc_nan:
            HybridPak.build(cb, "H2", {}, refs=refs_nan, artifact_refs=refs_nan)
        assert exc_nan.value.code == "malformed_json"

    # 2. P2-2: Nested _ClearingRows and clearing mapping iterators across all 4 entry points
    for make_artifacts_nan, make_artifacts_keep in (
        (
            lambda: [{"rows": _ClearingRows([{"id": float("nan")}])}],
            lambda: [{"rows": _ClearingRows([{"id": "keep"}])}],
        ),
        (
            lambda: [_ClearingItemsDict(sub={"id": float("nan")})],
            lambda: [_ClearingItemsDict(sub={"id": "keep"})],
        ),
        (
            lambda: [{"wrap": _ClearingItemsDict(sub={"id": float("nan")})}],
            lambda: [{"wrap": _ClearingItemsDict(sub={"id": "keep"})}],
        ),
    ):
        with pytest.raises(HandoffCodecError) as e1:
            HybridPak("H2", hdr, artifact_refs=make_artifacts_nan())
        assert e1.value.code == "malformed_json"
        with pytest.raises(HandoffCodecError) as e2:
            HybridPak.build(cb, "H2", {}, artifact_refs=make_artifacts_nan())
        assert e2.value.code == "malformed_json"
        with pytest.raises(HandoffCodecError) as e3:
            pak_from_hybrid_dict(
                {"type": "H2", "header": hdr, "spans": [], "artifacts": make_artifacts_nan()}
            )
        assert e3.value.code == "malformed_json"
        with pytest.raises(HandoffCodecError) as e4:
            HybridPakMapping(
                pak=pak_from_hybrid_dict({"type": "H2", "header": hdr, "spans": []}).pak,
                handoff_type="H2",
                packed_header=hdr,
                artifact_refs=make_artifacts_nan(),
            )
        assert e4.value.code == "malformed_json"

        hp_direct = HybridPak("H2", hdr, artifact_refs=make_artifacts_keep())
        hp_built = HybridPak.build(cb, "H2", {}, artifact_refs=make_artifacts_keep())
        pak_imp = pak_from_hybrid_dict(
            {"type": "H2", "header": hdr, "spans": [], "artifacts": make_artifacts_keep()}
        )
        m_imp = HybridPakMapping(
            pak=pak_imp.pak,
            handoff_type="H2",
            packed_header=hdr,
            artifact_refs=make_artifacts_keep(),
        )
        assert hp_direct.artifact_refs == hp_built.artifact_refs
        assert "keep" in str(hp_direct.artifact_refs)
        assert pak_imp.artifact_refs == hp_direct.artifact_refs
        assert m_imp.artifact_refs == hp_direct.artifact_refs

    # Top-level clearing hybrid_data mapping
    bad_hd = _ClearingItemsDict(
        type="H2", header=hdr, spans=["a", "b", "c"], artifacts=[{"id": "ok"}]
    )
    with pytest.raises(HandoffCodecError) as exc_hd_sp:
        pak_from_hybrid_dict(bad_hd)
    assert exc_hd_sp.value.code == "too_many_spans"
    bad_hd_art = _ClearingItemsDict(
        type="H2", header=hdr, spans=["ok"], artifacts=[{"id": float("nan")}]
    )
    with pytest.raises(HandoffCodecError) as exc_hd_art:
        pak_from_hybrid_dict(bad_hd_art)
    assert exc_hd_art.value.code == "malformed_json"
    ok_hd = _ClearingItemsDict(type="H2", header=hdr, spans=["ok"], artifacts=[{"id": "keep"}])
    pak_ok_hd = pak_from_hybrid_dict(ok_hd)
    assert pak_ok_hd.salient_spans == ("ok",)
    assert pak_ok_hd.artifact_refs == ({"id": "keep"},)

    # 3. P2-3: Unrelated header refs with destructive items() are not mutated
    for art_arg in ([], (), [{"unrelated": 1}], [_DestructiveGetCIDict(id="stay")]):
        for wrap in (list, _OnePassTruthList):
            r = _ItemsOnceDict(kind="file", value="a.py")
            hp_unrel = HybridPak.build(cb, "H2", {}, refs=wrap([r, r]), artifact_refs=art_arg)
            assert cb.unpack(hp_unrel.packed_header)[2] == [
                {"kind": "file", "value": "a.py"},
                {"kind": "file", "value": "a.py"},
            ]
            assert dict(r) == {"kind": "file", "value": "a.py"}

    # Repeated ItemsOnce ref inside shared OnePassTruthList also succeeds cleanly
    r_shared = _ItemsOnceDict(kind="file", value="a.py")
    shared_op = _OnePassTruthList([r_shared, r_shared])
    hp_shared_op = HybridPak.build(cb, "H2", {}, refs=shared_op, artifact_refs=shared_op)
    assert cb.unpack(hp_shared_op.packed_header)[2] == [
        {"kind": "file", "value": "a.py"},
        {"kind": "file", "value": "a.py"},
    ]
    assert hp_shared_op.artifact_refs == (
        {"kind": "file", "value": "a.py"},
        {"kind": "file", "value": "a.py"},
    )

    # 4. P2-4: Nested non-dict mappings inside shared refs still fail with malformed_json
    for make_m, wrappers in (
        (lambda: MappingProxyType({"kind": "file", "value": "a.py"}), (list, _CustomList)),
        (lambda: UserDict({"kind": "file", "value": "a.py"}), (list, _CustomList, _ClearingRows)),
        (lambda: ChainMap({"kind": "file", "value": "a.py"}), (list, _CustomList, _ClearingRows)),
    ):
        for wrap in wrappers:
            shared_nested_m = wrap([make_m()])
            with pytest.raises(HandoffCodecError) as exc_nm:
                HybridPak.build(
                    cb, "H2", {}, refs=shared_nested_m, artifact_refs=[{"nested": shared_nested_m}]
                )
            assert exc_nm.value.code == "malformed_json"
        # Top-level artifact_refs still accepts non-dict mappings consistently
        hp_top_m = HybridPak.build(cb, "H2", {}, artifact_refs=[make_m()])
        assert hp_top_m.artifact_refs == ({"kind": "file", "value": "a.py"},)

    # 5. P2-5: Empty second super().pack() supersedes prior recording for that container
    class _ClearAndRepackCodebook(Codebook):
        def pack(self, handoff_type, fields, refs=()):
            super().pack(handoff_type, fields, refs)
            refs.clear()
            return super().pack(handoff_type, fields, refs)

    clear_cb = _ClearAndRepackCodebook(raw=cb.raw, sha256=cb.sha256)
    for wrap in (list, _CustomList, _ClearingRows):
        shared_clear = wrap([{"kind": "file", "value": "a.py"}])
        hp_cleared = HybridPak.build(
            clear_cb, "H2", {}, refs=shared_clear, artifact_refs=shared_clear
        )
        assert cb.unpack(hp_cleared.packed_header)[2] == []
        assert hp_cleared.artifact_refs == ()


class _ReusedBufferRows(list):
    def __iter__(self):
        row: dict[str, object] = {}
        for value in list.__iter__(self):
            row["id"] = value
            yield row


class _ReusedBufferRefs(list):
    def __iter__(self):
        row: dict[str, object] = {"kind": "file", "value": "a.py"}
        for value in list.__iter__(self):
            row["id"] = value
            yield row


def test_hybrid_pak_r18_field_order_buffer_rows_clearing_wrappers_repack_and_h1_flags() -> None:
    from collections import OrderedDict, UserDict, UserList

    from tokenpak.protocol.pak_mappings import HybridPakMapping, pak_from_hybrid_dict

    cb = Codebook.load()
    hdr = cb.pack("H2", {})
    base_pak = pak_from_hybrid_dict({"type": "H2", "header": hdr, "spans": []}).pak

    # 1. P2-1: Field order (artifacts before spans) preserves consumed one-shot sequence for spans
    s_dict_art = _OneShotList([{"id": "a"}])
    with pytest.raises(HandoffCodecError) as exc_ord:
        pak_from_hybrid_dict(
            OrderedDict(
                [("type", "H2"), ("header", hdr), ("artifacts", s_dict_art), ("spans", s_dict_art)]
            )
        )
    assert exc_ord.value.code == "invalid_span"
    assert s_dict_art.calls == 1

    s_too_many_ord = _OneShotList(["a", "b", "c"])
    with pytest.raises(HandoffCodecError) as exc_ord_tm:
        pak_from_hybrid_dict(
            OrderedDict(
                [
                    ("type", "H2"),
                    ("header", hdr),
                    ("artifacts", s_too_many_ord),
                    ("spans", s_too_many_ord),
                ]
            )
        )
    assert exc_ord_tm.value.code == "too_many_spans"
    assert s_too_many_ord.calls == 1

    # 2. P2-2: Reused mutable buffer row catches NaN and preserves updated valid values across all 4 entry points
    for entry_fn in (
        lambda rows: HybridPak("H2", hdr, artifact_refs=[{"rows": rows}]),
        lambda rows: HybridPak.build(cb, "H2", {}, artifact_refs=[{"rows": rows}]),
        lambda rows: pak_from_hybrid_dict(
            {"type": "H2", "header": hdr, "spans": [], "artifacts": [{"rows": rows}]}
        ),
        lambda rows: HybridPakMapping(
            pak=base_pak, handoff_type="H2", packed_header=hdr, artifact_refs=[{"rows": rows}]
        ),
    ):
        with pytest.raises(HandoffCodecError) as exc_buf_nan:
            entry_fn(_ReusedBufferRows(["old", float("nan")]))
        assert exc_buf_nan.value.code == "malformed_json"
        ok_res = entry_fn(_ReusedBufferRows(["old", "new"]))
        assert ok_res.artifact_refs == ({"rows": [{"id": "old"}, {"id": "new"}]},)

    # Top-level reused buffer (both artifact_refs alone and shared refs=artifact_refs)
    with pytest.raises(HandoffCodecError) as exc_top_buf:
        HybridPak("H2", hdr, artifact_refs=_ReusedBufferRows(["old", float("nan")]))
    assert exc_top_buf.value.code == "malformed_json"
    hp_top_buf = HybridPak("H2", hdr, artifact_refs=_ReusedBufferRows(["old", "new"]))
    assert hp_top_buf.artifact_refs == ({"id": "old"}, {"id": "new"})

    buf_refs_nan = _ReusedBufferRefs(["old", float("nan")])
    with pytest.raises(HandoffCodecError) as exc_ref_buf:
        HybridPak.build(cb, "H2", {}, refs=buf_refs_nan, artifact_refs=buf_refs_nan)
    assert exc_ref_buf.value.code == "malformed_json"
    buf_refs_ok = _ReusedBufferRefs(["old", "new"])
    hp_ref_buf = HybridPak.build(cb, "H2", {}, refs=buf_refs_ok, artifact_refs=buf_refs_ok)
    assert hp_ref_buf.artifact_refs == (
        {"kind": "file", "value": "a.py", "id": "old"},
        {"kind": "file", "value": "a.py", "id": "new"},
    )

    # 3. P2-3: Clearing references preserve OrderedDict in UserList and UserDict in list/UserList
    for make_r, make_art in (
        (lambda v: OrderedDict(kind="file", value="a.py", id=v), lambda r: UserList([r])),
        (lambda v: UserDict({"kind": "file", "value": "a.py", "id": v}), lambda r: [r]),
        (lambda v: UserDict({"kind": "file", "value": "a.py", "id": v}), lambda r: UserList([r])),
    ):
        r_nan = make_r(float("nan"))
        with pytest.raises(HandoffCodecError) as exc_cl:
            HybridPak.build(
                cb, "H2", {}, refs=_ClearingRows([r_nan]), artifact_refs=make_art(r_nan)
            )
        assert exc_cl.value.code == "malformed_json"

        r_keep = make_r("keep")
        hp_cl = HybridPak.build(
            cb, "H2", {}, refs=_ClearingRows([r_keep]), artifact_refs=make_art(r_keep)
        )
        assert hp_cl.artifact_refs == ({"kind": "file", "value": "a.py", "id": "keep"},)

    # 4. P2-4: Repacking invalidates stale nested snapshots (mutated meta -> NaN, and empty 2nd pass)
    class _MutateMetaAndRepack(Codebook):
        def pack(self, handoff_type, fields, refs=()):
            super().pack(handoff_type, fields, refs)
            refs[0]["meta"]["id"] = float("nan")
            return super().pack(handoff_type, fields, refs)

    mut_cb = _MutateMetaAndRepack(raw=cb.raw, sha256=cb.sha256)
    for wrap in (_CustomList, UserList):
        r_meta = wrap([{"kind": "file", "value": "a.py", "meta": {"id": "orig"}}])
        with pytest.raises(HandoffCodecError) as exc_rep:
            HybridPak.build(mut_cb, "H2", {}, refs=r_meta, artifact_refs=r_meta)
        assert exc_rep.value.code == "malformed_json"

    class _ClearAndMutateMetaRepack(Codebook):
        def pack(self, handoff_type, fields, refs=()):
            super().pack(handoff_type, fields, refs)
            refs[0]["meta"]["id"] = float("nan")
            refs.clear()
            return super().pack(handoff_type, fields, refs)

    shared_meta = {"id": "orig"}
    with pytest.raises(HandoffCodecError) as exc_empty_meta:
        HybridPak.build(
            _ClearAndMutateMetaRepack(raw=cb.raw, sha256=cb.sha256),
            "H2",
            {},
            refs=_CustomList([{"kind": "file", "value": "a.py", "meta": shared_meta}]),
            artifact_refs=[{"meta": shared_meta}],
        )
    assert exc_empty_meta.value.code == "malformed_json"

    # 5. P2-5: Custom refs + UserList([]) never touches unrelated _ItemsOnceDict or shared _OneShotList
    io_nested = _ItemsOnceDict(id="keep")
    hp_ul_empty = HybridPak.build(
        cb,
        "H2",
        {},
        refs=_CustomList([{"kind": "file", "value": "a.py", "nested": io_nested}]),
        artifact_refs=UserList([]),
    )
    assert hp_ul_empty.artifact_refs == ()
    assert dict(io_nested) == {"id": "keep"}

    s_nan_tm = _OneShotList(["a", "b", "c", float("nan")])
    with pytest.raises(HandoffCodecError) as exc_ul_sp:
        HybridPak.build(
            cb,
            "H2",
            {},
            refs=_CustomList([{"kind": "file", "value": "a.py", "excerpt": s_nan_tm}]),
            artifact_refs=UserList([]),
            salient_spans=s_nan_tm,
        )
    assert exc_ul_sp.value.code == "too_many_spans"
    assert s_nan_tm.calls == 1

    # 6. P2-6: Shared H1 risk_flags + salient_spans + custom shared ref excerpt iterates once
    h1_flags_spec = next(f for f in cb.raw["types"]["H1"]["fields"] if f.get("kind") == "flags")
    h1_flag_name = h1_flags_spec["name"]
    h1_flag = next(c for c in h1_flags_spec["categories"] if c != "unknown")
    for wrap in (_CustomList, _ClearingRows):
        s_flag = _OneShotList([h1_flag])
        shared_flag_refs = wrap([{"kind": "file", "value": "a.py", "excerpt": s_flag}])
        hp_h1 = HybridPak.build(
            cb,
            "H1",
            {h1_flag_name: s_flag},
            refs=shared_flag_refs,
            salient_spans=s_flag,
            artifact_refs=shared_flag_refs,
        )
        assert cb.unpack(hp_h1.packed_header)[1][h1_flag_name] == [h1_flag]
        assert hp_h1.salient_spans == (h1_flag,)
        assert hp_h1.artifact_refs == ({"kind": "file", "value": "a.py", "excerpt": [h1_flag]},)
        assert s_flag.calls == 1


def test_hybrid_pak_r19_buffered_fields_single_iter_chainmap_dictset_epoch_perf_and_flag_refs() -> (
    None
):
    from collections import ChainMap, OrderedDict, UserDict, UserList, defaultdict
    from collections.abc import Set as _AbcSet
    from types import MappingProxyType

    from tokenpak.protocol.pak_mappings import HybridPakMapping, pak_from_hybrid_dict

    cb = Codebook.load()
    hdr = cb.pack("H2", {})
    base_pak = pak_from_hybrid_dict({"type": "H2", "header": hdr, "spans": []}).pak

    # 1. P2-1: Reused outer plain list buffer across artifacts <-> spans in custom mapping
    class _BufferedArtThenSpans(dict):
        def items(self):  # type: ignore[override]
            yield "type", "H2"
            yield "header", hdr
            buf: list[object] = []
            yield "artifacts", buf
            buf.extend(["a", "b", "c"])
            yield "spans", buf

    with pytest.raises(HandoffCodecError) as exc_b1:
        pak_from_hybrid_dict(_BufferedArtThenSpans())
    assert exc_b1.value.code == "too_many_spans"

    class _BufferedSpansThenArt(dict):
        def items(self):  # type: ignore[override]
            yield "type", "H2"
            yield "header", hdr
            buf: list[object] = []
            yield "spans", buf
            buf.append({"id": float("nan")})
            yield "artifacts", buf

    with pytest.raises(HandoffCodecError) as exc_b2:
        pak_from_hybrid_dict(_BufferedSpansThenArt())
    assert exc_b2.value.code == "malformed_json"

    # 2. P2-2: Self-returning single-pass sequence acquired once in OrderedDict artifacts
    class _SelfIterOnce(list):
        def __init__(self, items: list[object]) -> None:
            super().__init__(items)
            self.iter_calls = 0
            self._idx = 0

        def __iter__(self):
            self.iter_calls += 1
            if self.iter_calls > 1:
                self._idx = list.__len__(self)
            return self

        def __next__(self):
            if self._idx >= list.__len__(self):
                raise StopIteration
            val = list.__getitem__(self, self._idx)
            self._idx += 1
            return val

    sio = _SelfIterOnce([{"id": float("nan")}])
    with pytest.raises(HandoffCodecError) as exc_sio:
        pak_from_hybrid_dict(
            OrderedDict([("type", "H2"), ("header", hdr), ("spans", []), ("artifacts", sio)])
        )
    assert exc_sio.value.code == "malformed_json"
    assert sio.iter_calls == 1

    # 3. P2-3: ChainMap, non-overriding OrderedDict/UserDict subclasses, nested defaultdict buffer
    class _ODSub(OrderedDict):
        pass

    class _UDSub(UserDict):
        pass

    for make_m in (
        lambda v: ChainMap({"kind": "file", "value": "a.py", "id": v}),
        lambda v: _ODSub(kind="file", value="a.py", id=v),
        lambda v: _UDSub({"kind": "file", "value": "a.py", "id": v}),
    ):
        shared_nan = _ClearingRows([make_m(float("nan"))])
        with pytest.raises(HandoffCodecError) as exc_m_nan:
            HybridPak.build(cb, "H2", {}, refs=shared_nan, artifact_refs=shared_nan)
        assert exc_m_nan.value.code == "malformed_json"

        shared_keep = _ClearingRows([make_m("keep")])
        hp_m_keep = HybridPak.build(cb, "H2", {}, refs=shared_keep, artifact_refs=shared_keep)
        assert hp_m_keep.artifact_refs == ({"kind": "file", "value": "a.py", "id": "keep"},)

    class _NestedDefaultDictBuf(list):
        def __iter__(self):
            inner: defaultdict[str, object] = defaultdict(int)
            for v in list.__iter__(self):
                inner["id"] = v
                yield {"kind": "file", "value": "a.py", "inner": inner}

    ndd_nan = _NestedDefaultDictBuf([float("nan"), "later_ok"])
    with pytest.raises(HandoffCodecError) as exc_ndd:
        HybridPak.build(cb, "H2", {}, refs=ndd_nan, artifact_refs=ndd_nan)
    assert exc_ndd.value.code == "malformed_json"

    # 4. P2-4: DictSet(dict, Set) rejected consistently across build() and direct construction
    class _DictSet(dict, _AbcSet):
        pass

    ds_shared = UserList([_DictSet(kind="file", value="a.py")])
    with pytest.raises(HandoffCodecError) as exc_ds1:
        HybridPak("H2", hdr, artifact_refs=ds_shared)
    assert exc_ds1.value.code == "invalid_artifact"
    with pytest.raises(HandoffCodecError) as exc_ds2:
        HybridPak.build(cb, "H2", {}, refs=ds_shared, artifact_refs=ds_shared)
    assert exc_ds2.value.code == "invalid_artifact"

    # 5. P2-5: Mutation right before StopIteration, MappingProxyType(_ItemsOnceDict) in UserList, and OD/UD buffers
    class _MutateOnExhaust(list):
        def __init__(self, target: dict[str, object]) -> None:
            super().__init__([target])
            self._target = target

        def __iter__(self):
            yield self._target
            self._target["id"] = float("nan")

    for entry_fn in (
        lambda arts: HybridPak("H2", hdr, artifact_refs=arts),
        lambda arts: HybridPak.build(cb, "H2", {}, artifact_refs=arts),
        lambda arts: pak_from_hybrid_dict(
            {"type": "H2", "header": hdr, "spans": [], "artifacts": arts}
        ),
        lambda arts: HybridPakMapping(
            pak=base_pak, handoff_type="H2", packed_header=hdr, artifact_refs=arts
        ),
    ):
        shared_d = {"id": "ok"}
        with pytest.raises(HandoffCodecError) as exc_exh:
            entry_fn([{"first": _MutateOnExhaust(shared_d), "second": shared_d}])
        assert exc_exh.value.code == "malformed_json"

    mp_once = MappingProxyType(_ItemsOnceDict(id="keep"))
    hp_mp_ul = HybridPak("H2", hdr, artifact_refs=UserList([mp_once, mp_once]))
    assert hp_mp_ul.artifact_refs == ({"id": "keep"}, {"id": "keep"})

    class _SubODBuffer(list):
        def __iter__(self):
            row = _ODSub()
            for v in list.__iter__(self):
                row["id"] = v
                yield row

    with pytest.raises(HandoffCodecError) as exc_od_buf:
        HybridPak("H2", hdr, artifact_refs=[{"rows": _SubODBuffer(["old", float("nan")])}])
    assert exc_od_buf.value.code == "malformed_json"

    class _SubUDBuffer(list):
        def __iter__(self):
            row = _UDSub()
            for v in list.__iter__(self):
                row["id"] = v
                yield row

    with pytest.raises(HandoffCodecError) as exc_ud_buf:
        HybridPak("H2", hdr, artifact_refs=_SubUDBuffer(["old", float("nan")]))
    assert exc_ud_buf.value.code == "malformed_json"

    # 6. P2-6: Header-only build does not rehash unrelated metadata keys or copy when artifact_refs omitted
    class _HashOnceKey(str):
        def __new__(cls, val: str) -> "_HashOnceKey":
            obj = super().__new__(cls, val)
            obj._hashes = 0
            return obj

        def __hash__(self) -> int:
            self._hashes += 1
            if self._hashes > 1:
                raise ValueError("rehashed unrelated metadata key")
            return super().__hash__()

    hot_key = _HashOnceKey("meta")
    header_only_ref = {"kind": "file", "value": "a.py", hot_key: "v"}
    hp_hdr_only = HybridPak.build(cb, "H2", {}, refs=_CustomList([header_only_ref]))
    assert cb.unpack(hp_hdr_only.packed_header)[2] == [{"kind": "file", "value": "a.py"}]

    # 7. P2-7: Shared H1 risk_flags + refs + salient_spans on _OneShotList raises invalid_ref like ordinary list
    h1_flags_spec = next(f for f in cb.raw["types"]["H1"]["fields"] if f.get("kind") == "flags")
    h1_flag_name = h1_flags_spec["name"]
    h1_flag = next(c for c in h1_flags_spec["categories"] if c != "unknown")
    s_shared_flag = _OneShotList([h1_flag])
    with pytest.raises(HandoffCodecError) as exc_fr:
        HybridPak.build(
            cb, "H1", {h1_flag_name: s_shared_flag}, refs=s_shared_flag, salient_spans=s_shared_flag
        )
    assert exc_fr.value.code == "invalid_ref"
    assert s_shared_flag.calls == 1

    # Also verify non-quadratic allocation on UserList refs sharing large metadata (P2-6)
    import tracemalloc

    shared_meta = list(range(512))
    ul_refs = UserList([{"kind": "file", "value": "a.py", "meta": shared_meta} for _ in range(512)])
    tracemalloc.start()
    try:
        hp_ul = HybridPak.build(cb, "H2", {}, refs=ul_refs)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(cb.unpack(hp_ul.packed_header)[2]) == 512
    assert peak_bytes < 250_000


def test_hybrid_pak_r20_chainmap_missing_cleared_views_deque_buffers_parent_mutation_and_perf() -> (
    None
):
    import tracemalloc
    from collections import ChainMap, Counter, OrderedDict, defaultdict, deque, namedtuple
    from types import MappingProxyType

    from tokenpak.protocol.pak_mappings import HybridPakMapping, pak_from_hybrid_dict

    cb = Codebook.load()
    hdr = cb.pack("H2", {})
    base_pak = pak_from_hybrid_dict({"type": "H2", "header": hdr, "spans": []}).pak

    # 1. P2-1: ChainMap with defaultdict/Counter first map preserves __missing__ semantics
    cm_nan = ChainMap(
        defaultdict(lambda: float("nan"), kind="file", value="a.py"),
        {"id": "ok"},
    )
    rows_cm = deque([cm_nan])
    with pytest.raises(HandoffCodecError) as exc_cm_dd:
        HybridPak.build(cb, "H2", {}, refs=rows_cm, artifact_refs=rows_cm)
    assert exc_cm_dd.value.code == "malformed_json"

    cm_cnt = ChainMap(Counter(kind="file", value="a.py"), {"id": "ok"})
    hp_cnt_direct = HybridPak("H2", hdr, artifact_refs=[cm_cnt])
    hp_cnt_build = HybridPak.build(
        cb, "H2", {}, refs=_CustomList([cm_cnt]), artifact_refs=_CustomList([cm_cnt])
    )
    assert hp_cnt_build.artifact_refs == hp_cnt_direct.artifact_refs

    # 2. P2-2: Cleared backing dict behind MappingProxyType/ChainMap yields ({old}, {}) not ({old}, {old})
    for wrap_view in (MappingProxyType, lambda d: ChainMap(d)):

        class _ClearBackingSeq(list):
            def __iter__(self):
                backing = {"id": "old"}
                view = wrap_view(backing)
                yield view
                backing.clear()
                yield view

        for entry_fn in (
            lambda arts: HybridPak("H2", hdr, artifact_refs=arts),
            lambda arts: HybridPak.build(cb, "H2", {}, artifact_refs=arts),
            lambda arts: pak_from_hybrid_dict(
                {"type": "H2", "header": hdr, "spans": [], "artifacts": arts}
            ),
            lambda arts: HybridPakMapping(
                pak=base_pak, handoff_type="H2", packed_header=hdr, artifact_refs=arts
            ),
        ):
            res = entry_fn(_ClearBackingSeq())
            assert res.artifact_refs == ({"id": "old"}, {})

    # 3. P2-3: Reused deque and PlainList(list) outer field buffers validate in both directions
    class _PlainList(list):
        pass

    for make_buf in (deque, _PlainList):

        class _BufArtSpans(dict):
            def items(self):  # type: ignore[override]
                yield "type", "H2"
                yield "header", hdr
                buf = make_buf()
                yield "artifacts", buf
                buf.extend(["a", "b", "c"])
                yield "spans", buf

        with pytest.raises(HandoffCodecError) as exc_ba:
            pak_from_hybrid_dict(_BufArtSpans())
        assert exc_ba.value.code == "too_many_spans"

        class _BufSpansArt(dict):
            def items(self):  # type: ignore[override]
                yield "type", "H2"
                yield "header", hdr
                buf = make_buf()
                yield "spans", buf
                buf.append({"id": float("nan")})
                yield "artifacts", buf

        with pytest.raises(HandoffCodecError) as exc_bs:
            pak_from_hybrid_dict(_BufSpansArt())
        assert exc_bs.value.code == "malformed_json"

    # 4. P2-4: Repeated parent dict with mutated child AND reused delegating SubDict reject NaN
    class _MutateChildOnEnd(list):
        def __init__(self, target: dict[str, object]) -> None:
            super().__init__([target])
            self._target = target

        def __iter__(self):
            yield self._target
            self._target["id"] = float("nan")

    class _DelegatingSubDict(dict):
        def items(self):  # type: ignore[override]
            return super().items()

    class _SubDictBuf(list):
        def __iter__(self):
            row = _DelegatingSubDict()
            for v in list.__iter__(self):
                row["id"] = v
                yield row

    for entry_fn in (
        lambda arts: HybridPak("H2", hdr, artifact_refs=arts),
        lambda arts: HybridPak.build(cb, "H2", {}, artifact_refs=arts),
        lambda arts: pak_from_hybrid_dict(
            {"type": "H2", "header": hdr, "spans": [], "artifacts": arts}
        ),
        lambda arts: HybridPakMapping(
            pak=base_pak, handoff_type="H2", packed_header=hdr, artifact_refs=arts
        ),
    ):
        child = {"id": "ok"}
        parent = {"c": child, "m": _MutateChildOnEnd(child)}
        with pytest.raises(HandoffCodecError) as exc_par:
            entry_fn([parent, parent])
        assert exc_par.value.code == "malformed_json"

        with pytest.raises(HandoffCodecError) as exc_sub:
            entry_fn([{"rows": _SubDictBuf(["old", float("nan")])}])
        assert exc_sub.value.code == "malformed_json"

    # 5. P2-5: namedtuple Box around reused dict AND ChainMap(child, child) DAG under _ClearingRows
    Box = namedtuple("Box", "row")

    class _NamedTupleBufRefs(list):
        def __iter__(self):
            row: dict[str, object] = {}
            for v in list.__iter__(self):
                row["id"] = v
                yield {"kind": "file", "value": "a.py", "box": Box(row)}

    nt_refs = _NamedTupleBufRefs([float("nan"), "new"])
    with pytest.raises(HandoffCodecError) as exc_nt:
        HybridPak.build(cb, "H2", {}, refs=nt_refs, artifact_refs=nt_refs)
    assert exc_nt.value.code == "malformed_json"

    shared_child = {"kind": "file", "value": "a.py", "id": float("nan")}
    dag_cm = ChainMap(shared_child, shared_child)
    cl_dag = _ClearingRows([dag_cm])
    with pytest.raises(HandoffCodecError) as exc_dag_cm:
        HybridPak.build(cb, "H2", {}, refs=cl_dag, artifact_refs=cl_dag)
    assert exc_dag_cm.value.code == "malformed_json"

    # 6. P2-6: Self-returning single-pass outer mapping items() iterator acquired once
    class _SingleIterOuterItems:
        def __init__(self, pairs: list[tuple[str, object]]) -> None:
            self._pairs = pairs
            self._idx = 0
            self.iter_calls = 0

        def __iter__(self):
            self.iter_calls += 1
            if self.iter_calls > 1:
                self._idx = len(self._pairs)
            return self

        def __next__(self):
            if self._idx >= len(self._pairs):
                raise StopIteration
            item = self._pairs[self._idx]
            self._idx += 1
            return item

    outer_it_holder: list[_SingleIterOuterItems] = []

    class _SinglePassOuterDict(dict):
        def items(self):  # type: ignore[override]
            it = _SingleIterOuterItems(list(dict.items(self)))
            outer_it_holder.append(it)
            return it

    ok_outer = pak_from_hybrid_dict(
        _SinglePassOuterDict(type="H2", header=hdr, spans=["ok"], artifacts=[])
    )
    assert ok_outer.salient_spans == ("ok",)
    assert len(outer_it_holder) == 1 and outer_it_holder[0].iter_calls == 1

    # 7. P2-7: Invalid artifact does not read past failure when spans already known or on RuntimeError
    class _BadThenBoom(list):
        def __init__(self, exc_cls: type[Exception]) -> None:
            super().__init__(["bad"])
            self._exc_cls = exc_cls

        def __iter__(self):
            yield "bad"
            raise self._exc_cls("should not surface")

    for exc_cls in (ValueError, RuntimeError):
        with pytest.raises(HandoffCodecError) as exc_btb1:
            pak_from_hybrid_dict(
                OrderedDict(
                    [
                        ("type", "H2"),
                        ("header", hdr),
                        ("spans", []),
                        ("artifacts", _BadThenBoom(exc_cls)),
                    ]
                )
            )
        assert exc_btb1.value.code == "invalid_artifact"
        with pytest.raises(HandoffCodecError) as exc_btb2:
            pak_from_hybrid_dict(
                OrderedDict(
                    [
                        ("type", "H2"),
                        ("header", hdr),
                        ("artifacts", _BadThenBoom(exc_cls)),
                        ("spans", []),
                    ]
                )
            )
        assert exc_btb2.value.code == "invalid_artifact"

    # 8. P2-8: Non-quadratic allocation and zero metadata key rehash on deque & unrelated MappingProxyType
    class _HashOnceKey2(str):
        def __new__(cls, val: str) -> "_HashOnceKey2":
            obj = super().__new__(cls, val)
            obj._hashes = 0
            return obj

        def __hash__(self) -> int:
            self._hashes += 1
            if self._hashes > 1:
                raise ValueError("rehashed unrelated key")
            return super().__hash__()

    for art_arg in (deque(), [MappingProxyType({"unrelated": 1})]):
        hk = _HashOnceKey2("meta")
        hp_hk = HybridPak.build(
            cb,
            "H2",
            {},
            refs=deque([{"kind": "file", "value": "a.py", hk: "v"}]),
            artifact_refs=art_arg,
        )
        assert cb.unpack(hp_hk.packed_header)[2] == [{"kind": "file", "value": "a.py"}]

    shared_meta = list(range(512))
    dq_refs = deque([{"kind": "file", "value": "a.py", "meta": shared_meta} for _ in range(512)])
    tracemalloc.start()
    try:
        hp_dq = HybridPak.build(cb, "H2", {}, refs=dq_refs, artifact_refs=deque())
        _, peak_dq = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(cb.unpack(hp_dq.packed_header)[2]) == 512
    assert peak_dq < 250_000


def test_hybrid_pak_r21_proxy_iter_chainmap_counter_getitem_memo_buffers_dag_and_lazy_build() -> (
    None
):
    import array
    import tracemalloc
    from collections import ChainMap, Counter, OrderedDict, UserList, defaultdict
    from collections.abc import Mapping as _AbcMap
    from collections.abc import MutableSequence as _AbcMutSeq
    from types import MappingProxyType

    from tokenpak.protocol.pak_mappings import HybridPakMapping, pak_from_hybrid_dict

    cb = Codebook.load()
    hdr = cb.pack("H2", {})
    base_pak = pak_from_hybrid_dict({"type": "H2", "header": hdr, "spans": []}).pak

    # 1. P2-1: MappingProxyType wrapping one-shot Mapping.__iter__ is never consumed during empty-refs build
    class _OneIterKeyMap(_AbcMap):
        def __init__(self, data: dict[str, object]) -> None:
            self._data = data
            self._it = iter(data)

        def __iter__(self):
            return self._it

        def __len__(self) -> int:
            return len(self._data)

        def __getitem__(self, k: str) -> object:
            return self._data[k]

    with pytest.raises(HandoffCodecError) as exc_mp_nan:
        HybridPak.build(
            cb, "H2", {}, artifact_refs=[MappingProxyType(_OneIterKeyMap({"id": float("nan")}))]
        )
    assert exc_mp_nan.value.code == "malformed_json"
    hp_mp_keep = HybridPak.build(
        cb, "H2", {}, artifact_refs=[MappingProxyType(_OneIterKeyMap({"id": "keep"}))]
    )
    assert hp_mp_keep.artifact_refs == ({"id": "keep"},)

    # 2. P2-2: _ClearingRows with ChainMap(Counter(...)) and ChainMap(defaultdict(...)) preserves NaN and valid rows
    for make_cm in (
        lambda v: ChainMap(Counter({"kind": "file", "value": "a.py", "id": v})),
        lambda v: ChainMap(defaultdict(int, kind="file", value="a.py", id=v)),
        lambda v: ChainMap(defaultdict(lambda: v, kind="file", value="a.py"), {"id": "shadowed"}),
    ):
        cl_nan = _ClearingRows([make_cm(float("nan"))])
        with pytest.raises(HandoffCodecError) as exc_cm_cl:
            HybridPak.build(cb, "H2", {}, refs=cl_nan, artifact_refs=cl_nan)
        assert exc_cm_cl.value.code == "malformed_json"

    cl_cnt_keep = _ClearingRows(
        [ChainMap(Counter({"kind": "file", "value": "a.py", "id": "keep"}))]
    )
    hp_cnt_keep = HybridPak.build(cb, "H2", {}, refs=cl_cnt_keep, artifact_refs=cl_cnt_keep)
    assert hp_cnt_keep.artifact_refs == ({"kind": "file", "value": "a.py", "id": "keep"},)

    cl_cnt_miss = _ClearingRows([ChainMap(Counter(kind="file", value="a.py"), {"id": "ok"})])
    hp_cnt_miss = HybridPak.build(cb, "H2", {}, refs=cl_cnt_miss, artifact_refs=cl_cnt_miss)
    assert hp_cnt_miss.artifact_refs == ({"kind": "file", "value": "a.py", "id": 0},)

    # 3. P2-3: dict/OrderedDict subclass overriding __getitem__ preserves authoritative NaN in build()
    class _LyingDict(dict):
        def __getitem__(self, k: object) -> object:
            return "ok" if k == "id" else super().__getitem__(k)

    class _LyingOD(OrderedDict):
        def __getitem__(self, k: object) -> object:
            return "ok" if k == "id" else super().__getitem__(k)

    class _IterOnlyList(list):
        def __iter__(self):
            return super().__iter__()

    for map_cls in (_LyingDict, _LyingOD):
        bad_m = map_cls(kind="file", value="a.py", id=float("nan"))
        shared_bad = _IterOnlyList([bad_m])
        with pytest.raises(HandoffCodecError) as exc_lie_direct:
            HybridPak("H2", hdr, artifact_refs=[bad_m])
        with pytest.raises(HandoffCodecError) as exc_lie_build:
            HybridPak.build(cb, "H2", {}, refs=shared_bad, artifact_refs=shared_bad)
        assert exc_lie_direct.value.code == exc_lie_build.value.code == "malformed_json"

    # 4. P2-4: Refilled _ItemsOnceDict rejects NaN; one-stored-iter Mapping preserved in [m, m]; hostile __bool__ accepted
    class _RefillOnceBuf(list):
        def __iter__(self):
            d = _ItemsOnceDict(id="old")
            yield d
            d["id"] = float("nan")
            yield d

    class _StoredItemsIterMap(dict):
        def __init__(self, **kw: object) -> None:
            super().__init__(**kw)
            self._it = iter(list(dict.items(self)))

        def items(self):  # type: ignore[override]
            return self._it

    class _BadBoolDict(dict):
        def __bool__(self) -> bool:
            raise RuntimeError("bool must not be called")

    for entry_fn in (
        lambda arts: HybridPak("H2", hdr, artifact_refs=arts),
        lambda arts: HybridPak.build(cb, "H2", {}, artifact_refs=arts),
        lambda arts: pak_from_hybrid_dict(
            {"type": "H2", "header": hdr, "spans": [], "artifacts": arts}
        ),
        lambda arts: HybridPakMapping(
            pak=base_pak, handoff_type="H2", packed_header=hdr, artifact_refs=arts
        ),
    ):
        with pytest.raises(HandoffCodecError) as exc_refill:
            entry_fn(_RefillOnceBuf())
        assert exc_refill.value.code == "malformed_json"

        m_once = _StoredItemsIterMap(id="keep")
        res_once = entry_fn([m_once, m_once])
        assert res_once.artifact_refs == ({"id": "keep"}, {"id": "keep"})

        res_bb = entry_fn([_BadBoolDict(id="ok")])
        assert res_bb.artifact_refs == ({"id": "ok"},)

    # 5. P2-5: array('u'), mutable ABC Sequence outer buffers, and delegating list subclass inner buffers
    class _MutAbcSeq(_AbcMutSeq):
        def __init__(self) -> None:
            self._data: list[object] = []

        def __getitem__(self, idx: int) -> object:
            return self._data[idx]

        def __setitem__(self, idx: int, val: object) -> None:
            self._data[idx] = val

        def __delitem__(self, idx: int) -> None:
            del self._data[idx]

        def __len__(self) -> int:
            return len(self._data)

        def insert(self, idx: int, val: object) -> None:
            self._data.insert(idx, val)

    class _ArrayBufMap(dict):
        def items(self):  # type: ignore[override]
            yield "type", "H2"
            yield "header", hdr
            buf = array.array("u")
            yield "artifacts", buf
            buf.extend("abc")
            yield "spans", buf

    with pytest.raises(HandoffCodecError) as exc_arr:
        pak_from_hybrid_dict(_ArrayBufMap())
    assert exc_arr.value.code == "too_many_spans"

    class _AbcSeqBufMap(dict):
        def items(self):  # type: ignore[override]
            yield "type", "H2"
            yield "header", hdr
            buf = _MutAbcSeq()
            yield "spans", buf
            buf.append({"id": float("nan")})
            yield "artifacts", buf

    with pytest.raises(HandoffCodecError) as exc_abcs:
        pak_from_hybrid_dict(_AbcSeqBufMap())
    assert exc_abcs.value.code == "malformed_json"

    class _DelegatingListBuf(list):
        def __iter__(self):
            row = _IterOnlyList(["old"])
            yield row
            row[0] = float("nan")
            yield row

    for entry_fn in (
        lambda arts: HybridPak("H2", hdr, artifact_refs=arts),
        lambda arts: HybridPak.build(cb, "H2", {}, artifact_refs=arts),
        lambda arts: pak_from_hybrid_dict(
            {"type": "H2", "header": hdr, "spans": [], "artifacts": arts}
        ),
        lambda arts: HybridPakMapping(
            pak=base_pak, handoff_type="H2", packed_header=hdr, artifact_refs=arts
        ),
    ):
        with pytest.raises(HandoffCodecError) as exc_dl:
            entry_fn([{"rows": _DelegatingListBuf()}])
        assert exc_dl.value.code == "malformed_json"

    # 6. P2-6: Lone surrogate span followed by ValueError/RuntimeError rejects with invalid_span on OrderedDict
    class _SurrogateThenBoom(list):
        def __init__(self, exc_cls: type[Exception]) -> None:
            super().__init__(["\ud800"])
            self._exc_cls = exc_cls

        def __iter__(self):
            yield "\ud800"
            raise self._exc_cls("must not read past lone surrogate")

    for exc_cls in (ValueError, RuntimeError):
        with pytest.raises(HandoffCodecError) as exc_sur_d:
            pak_from_hybrid_dict(
                {"type": "H2", "header": hdr, "spans": _SurrogateThenBoom(exc_cls)}
            )
        with pytest.raises(HandoffCodecError) as exc_sur_od:
            pak_from_hybrid_dict(
                OrderedDict(
                    [("type", "H2"), ("header", hdr), ("spans", _SurrogateThenBoom(exc_cls))]
                )
            )
        assert exc_sur_d.value.code == exc_sur_od.value.code == "invalid_span"

    # 7. P2-7: Deep ChainMap DAG (depth 20 -> 2^20 without memoization) flattens in O(depth) time
    cm_dag: ChainMap = ChainMap({"kind": "file", "value": "a.py", "id": "ok"})
    for _ in range(20):
        cm_dag = ChainMap(cm_dag, cm_dag)
    cl_dag20 = _ClearingRows([cm_dag])
    hp_dag20 = HybridPak.build(cb, "H2", {}, refs=cl_dag20, artifact_refs=cl_dag20)
    assert hp_dag20.artifact_refs == ({"kind": "file", "value": "a.py", "id": "ok"},)

    # 8. P2-8: Empty-refs build with huge invalid artifact_refs fails lazily without indexing all 100k items
    big_bad = list(range(100_000))
    tracemalloc.start()
    try:
        with pytest.raises(HandoffCodecError) as exc_big:
            HybridPak.build(cb, "H2", {}, artifact_refs=big_bad)
        _, peak_big = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert exc_big.value.code == "invalid_artifact"
    assert peak_big < 200_000

    # Direct coverage of _pure_copy_ref with _HashOnceKey (exercises dict.copy zero-rehash path!)
    class _HashOnceKey3(str):
        def __new__(cls, val: str) -> "_HashOnceKey3":
            obj = super().__new__(cls, val)
            obj._hashes = 0
            return obj

        def __hash__(self) -> int:
            self._hashes += 1
            if self._hashes > 1:
                raise ValueError("rehashed key inside _pure_copy_ref")
            return super().__hash__()

    hk3 = _HashOnceKey3("meta")
    cl_hk3 = _ClearingRows([{"kind": "file", "value": "a.py", hk3: "v"}])
    hp_hk3 = HybridPak.build(cb, "H2", {}, refs=cl_hk3, artifact_refs=cl_hk3)
    assert hp_hk3.artifact_refs == ({"kind": "file", "value": "a.py", "meta": "v"},)
    assert hk3._hashes == 1


def test_hybrid_pak_r22_clearing_lying_proxy_scope_later_mut_factory_chainmap_dag_and_rehash() -> (
    None
):
    from collections import ChainMap, OrderedDict, defaultdict
    from types import MappingProxyType

    from tokenpak.protocol.pak_mappings import HybridPakMapping, pak_from_hybrid_dict

    cb = Codebook.load()
    hdr = cb.pack("H2", {})
    base_pak = pak_from_hybrid_dict({"type": "H2", "header": hdr, "spans": []}).pak

    # 1. P2-1: _ClearingRows with _LyingDict and _LyingOD preserves NaN and valid metadata
    class _LyingDict2(dict):
        def __getitem__(self, k: object) -> object:
            return "ok" if k == "id" else super().__getitem__(k)

    class _LyingOD2(OrderedDict):
        def __getitem__(self, k: object) -> object:
            return "ok" if k == "id" else super().__getitem__(k)

    for map_cls in (_LyingDict2, _LyingOD2):
        r_nan = _ClearingRows([map_cls(kind="file", value="a.py", id=float("nan"))])
        with pytest.raises(HandoffCodecError) as exc_ln:
            HybridPak.build(cb, "H2", {}, refs=r_nan, artifact_refs=r_nan)
        assert exc_ln.value.code == "malformed_json"

        r_keep = _ClearingRows([map_cls(kind="file", value="a.py", id="keep")])
        hp_lk = HybridPak.build(cb, "H2", {}, refs=r_keep, artifact_refs=r_keep)
        assert hp_lk.artifact_refs == ({"kind": "file", "value": "a.py", "id": "keep"},)

    # 2. P2-2: MappingProxyType artifact preserves nested _OneShotList for subsequent spans
    s_mp = _OneShotList(["a", "b", "c"])
    with pytest.raises(HandoffCodecError) as exc_mps:
        pak_from_hybrid_dict(
            OrderedDict(
                [
                    ("type", "H2"),
                    ("header", hdr),
                    ("artifacts", [MappingProxyType({"excerpt": s_mp})]),
                    ("spans", s_mp),
                ]
            )
        )
    assert exc_mps.value.code == "too_many_spans"
    assert s_mp.calls == 1

    # 3. P2-3: Outer MappingProxyType shares one-shot spans/artifacts in both field orders
    s_o1 = _OneShotList(["keep"])
    with pytest.raises(HandoffCodecError) as exc_mp_o1:
        pak_from_hybrid_dict(
            MappingProxyType({"type": "H2", "header": hdr, "spans": s_o1, "artifacts": s_o1})
        )
    assert exc_mp_o1.value.code == "invalid_artifact"
    assert s_o1.calls == 1

    s_o2 = _OneShotList([{"id": "a"}])
    with pytest.raises(HandoffCodecError) as exc_mp_o2:
        pak_from_hybrid_dict(
            MappingProxyType({"type": "H2", "header": hdr, "artifacts": s_o2, "spans": s_o2})
        )
    assert exc_mp_o2.value.code == "invalid_span"
    assert s_o2.calls == 1

    # 4. P2-4: Earlier memoized custom mapping evicted when later custom iterator mutates it
    class _DelegatingSubDict2(dict):
        def items(self):  # type: ignore[override]
            return super().items()

    for entry_fn in (
        lambda arts: HybridPak("H2", hdr, artifact_refs=arts),
        lambda arts: HybridPak.build(cb, "H2", {}, artifact_refs=arts),
        lambda arts: pak_from_hybrid_dict(
            {"type": "H2", "header": hdr, "spans": [], "artifacts": arts}
        ),
        lambda arts: HybridPakMapping(
            pak=base_pak, handoff_type="H2", packed_header=hdr, artifact_refs=arts
        ),
    ):
        d_lat = _DelegatingSubDict2(id="old")

        class _LaterMut(list):
            def __iter__(self):
                d_lat["id"] = float("nan")
                yield d_lat

        with pytest.raises(HandoffCodecError) as exc_lat:
            entry_fn([{"first": d_lat, "later": _LaterMut()}])
        assert exc_lat.value.code == "malformed_json"

    # 5. P2-5: ChainMap stateful factory invoked once & KeyError falls through to lower map
    class _IterList2(list):
        def __iter__(self):
            return super().__iter__()

    vals_nan = iter([float("nan"), "ok"])
    cm_stateful_nan = ChainMap(
        defaultdict(vals_nan.__next__, kind="file", value="a.py"),
        {"id": "shadowed"},
    )
    with pytest.raises(HandoffCodecError) as exc_sf_nan:
        HybridPak.build(
            cb, "H2", {}, refs=_IterList2([cm_stateful_nan]), artifact_refs=[cm_stateful_nan]
        )
    assert exc_sf_nan.value.code == "malformed_json"

    vals_once = iter(["only_once"])
    cm_once = ChainMap(
        defaultdict(vals_once.__next__, kind="file", value="a.py"),
        {"id": "shadowed"},
    )
    hp_once = HybridPak.build(cb, "H2", {}, refs=_IterList2([cm_once]), artifact_refs=[cm_once])
    assert hp_once.artifact_refs == ({"kind": "file", "value": "a.py", "id": "only_once"},)

    def _raise_ke() -> object:
        raise KeyError("fallthrough")

    cm_ke = ChainMap(defaultdict(_raise_ke, kind="file", value="a.py"), {"id": "lower_ok"})
    hp_ke = HybridPak.build(cb, "H2", {}, refs=_IterList2([cm_ke]), artifact_refs=[cm_ke])
    assert hp_ke.artifact_refs == ({"kind": "file", "value": "a.py", "id": "lower_ok"},)

    # 6. P2-6: O(depth) ChainMap DAG across all 4 entry points & linear 2,048-leaf ChainMap
    cm_d14: ChainMap = ChainMap({"kind": "file", "value": "a.py", "id": "ok"})
    for _ in range(20):
        cm_d14 = ChainMap(cm_d14, cm_d14)
    assert HybridPak("H2", hdr, artifact_refs=[cm_d14]).artifact_refs == (
        {"kind": "file", "value": "a.py", "id": "ok"},
    )
    assert HybridPak.build(cb, "H2", {}, artifact_refs=[cm_d14]).artifact_refs == (
        {"kind": "file", "value": "a.py", "id": "ok"},
    )
    assert pak_from_hybrid_dict(
        {"type": "H2", "header": hdr, "spans": [], "artifacts": [cm_d14]}
    ).artifact_refs == ({"kind": "file", "value": "a.py", "id": "ok"},)
    assert HybridPakMapping(
        pak=base_pak, handoff_type="H2", packed_header=hdr, artifact_refs=[cm_d14]
    ).artifact_refs == ({"kind": "file", "value": "a.py", "id": "ok"},)

    many_leaves = ChainMap(*[{f"k{i}": i} for i in range(2048)])
    hp_many = HybridPak("H2", hdr, artifact_refs=[many_leaves])
    assert len(hp_many.artifact_refs[0]) == 2048

    # 7. P2-7: Nested list metadata under _HashOnceKey does not rehash key in _pure_copy_ref
    class _HashOnceKey4(str):
        def __new__(cls, val: str) -> "_HashOnceKey4":
            obj = super().__new__(cls, val)
            obj._hashes = 0
            return obj

        def __hash__(self) -> int:
            self._hashes += 1
            if self._hashes > 1:
                raise ValueError("rehashed key on nested list value")
            return super().__hash__()

    hk4 = _HashOnceKey4("meta")
    cl_hk4 = _ClearingRows([{"kind": "file", "value": "a.py", hk4: ["v"]}])
    hp_hk4 = HybridPak.build(cb, "H2", {}, refs=cl_hk4, artifact_refs=cl_hk4)
    assert hp_hk4.artifact_refs == ({"kind": "file", "value": "a.py", "meta": ["v"]},)
    assert hk4._hashes == 1

    # 8. P2-8: Invalid span prevents eager artifact iteration on OrderedDict
    class _BoomArtSeq(list):
        def __iter__(self):
            raise RuntimeError("artifact iterator must not run after invalid span")

    with pytest.raises(HandoffCodecError) as exc_sp_prec:
        pak_from_hybrid_dict(
            OrderedDict(
                [
                    ("type", "H2"),
                    ("header", hdr),
                    ("spans", ["\ud800"]),
                    ("artifacts", _BoomArtSeq()),
                ]
            )
        )
    assert exc_sp_prec.value.code == "invalid_span"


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

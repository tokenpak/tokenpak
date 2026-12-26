# SPDX-License-Identifier: Apache-2.0
"""Handoff Codec (v0.1): compact envelopes, hybrid paks, security, and exact accounting.

Zero external dependencies (Python standard library only). Implements:
- Canonical JSON serialization and SHA-256 content addressing.
- Codebook slot packing/unpacking (enums + bitmask flags + percent-encoded refs).
- Hybrid producer-emitted paks (typed header + bounded verbatim salient spans + content refs)
  that preserve decision-bearing context at zero post-hoc encode cost (E = 0).
- HMAC-SHA256 authenticated advisory envelopes with TTL, replay nonce protection, revocation,
  and hash-chained audit records.
- Exact Fraction full-count accounting for C(f) = mean(E/f + D), break-even fan-out,
  and token efficiency gain.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import time
from collections.abc import Mapping as _AbcMapping
from collections.abc import Sequence as _AbcSequence
from collections.abc import Set as _AbcSet
from contextlib import contextmanager
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, NoReturn, Optional, Sequence, Tuple
from urllib.parse import quote, unquote

_PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_CODEBOOK_PATH = _PACKAGE_DIR / "codebooks" / "cb-0.1.json"
DEFAULT_STATE_SCHEMA_PATH = _PACKAGE_DIR / "schemas" / "state-0.1.json"
DEFAULT_DECISION_SCHEMA_PATH = _PACKAGE_DIR / "schemas" / "decisions-0.1.json"

_ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


class HandoffCodecError(ValueError):
    """Structured codec error with a machine-readable reason code."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def canonical_json(obj: Any) -> bytes:
    """Serialize *obj* to deterministic compact UTF-8 JSON (rejects NaN/Infinity and lone surrogates)."""
    try:
        text = json.dumps(
            obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
        return text.encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise HandoffCodecError("malformed_json", str(exc)) from exc


@contextmanager
def _reading(what: str, code: str = "malformed_json") -> Iterator[None]:
    """Turn any failure of caller-supplied containers while they are read into a codec error."""
    try:
        yield
    except HandoffCodecError:
        raise
    except Exception as exc:
        raise HandoffCodecError(code, f"cannot read {what}: {exc}") from exc


def content_sha256(obj: Any) -> str:
    """Return the SHA-256 hex digest of *obj*'s canonical JSON representation."""
    return hashlib.sha256(canonical_json(obj)).hexdigest()


def make_ulid(timestamp_ms: Optional[int] = None) -> str:
    """Generate a 26-character Crockford base32 ULID."""
    ts = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    if ts < 0 or ts >= (1 << 48):
        raise HandoffCodecError("invalid_timestamp", "ULID timestamp out of 48-bit range")
    rand_bits = secrets.randbits(80)
    value = (ts << 80) | rand_bits
    chars = []
    for _ in range(26):
        chars.append(_ULID_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(chars))


@dataclass(frozen=True)
class Codebook:
    """Compact integer-slot encoder/decoder for typed agent handoff states."""

    raw: Dict[str, Any]
    sha256: str

    @classmethod
    def load(cls, path: Path = DEFAULT_CODEBOOK_PATH) -> "Codebook":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "types" not in data or "tag" not in data:
            raise HandoffCodecError("invalid_codebook", f"missing required keys in {path}")
        return cls(raw=data, sha256=content_sha256(data))

    @property
    def tag(self) -> str:
        return str(self.raw["tag"])

    @property
    def unknown_category(self) -> str:
        return str(self.raw.get("unknown_category", "unknown"))

    def _syntax(self) -> Dict[str, str]:
        syn = self.raw.get("syntax") or {}
        return {
            "segment": str(syn.get("segment", "/")),
            "type": str(syn.get("type", ":")),
            "slot": str(syn.get("slot", ".")),
            "ref": str(syn.get("ref", ",")),
        }

    def _ref_maps(self) -> Tuple[Dict[str, str], Dict[str, str]]:
        by_kind: Dict[str, str] = {}
        by_prefix: Dict[str, str] = {}
        for item in self.raw.get("refs") or []:
            by_kind[str(item["kind"])] = str(item["prefix"])
            by_prefix[str(item["prefix"])] = str(item["kind"])
        return by_kind, by_prefix

    def pack(
        self,
        handoff_type: str,
        fields: Mapping[str, Any],
        refs: Sequence[Mapping[str, str]] = (),
    ) -> str:
        """Pack structured state fields and refs into `<tag>/<type>:<slots>[/<refs>]`."""
        type_spec = (self.raw.get("types") or {}).get(handoff_type)
        if not isinstance(type_spec, dict):
            raise HandoffCodecError("unknown_handoff_type", f"unsupported type {handoff_type!r}")
        syn = self._syntax()
        unknown = self.unknown_category
        slots: List[str] = []
        for fspec in type_spec["fields"]:
            fname = fspec["name"]
            kind = fspec["kind"]
            cats = list(fspec["categories"])
            val = fields.get(fname, unknown)
            if kind == "enum":
                if not isinstance(val, str) or val not in cats:
                    raise HandoffCodecError(
                        "invalid_field_value", f"{handoff_type}.{fname}={val!r}"
                    )
                slots.append(str(cats.index(val)))
            elif kind == "flags":
                if val == unknown:
                    slots.append("0")
                elif isinstance(val, (list, tuple, set)):
                    mask = 0
                    flag_cats = [c for c in cats if c != unknown]
                    for flag in val:
                        if not isinstance(flag, str) or flag not in flag_cats:
                            raise HandoffCodecError(
                                "invalid_flag_value", f"{handoff_type}.{fname} flag {flag!r}"
                            )
                        mask |= 1 << flag_cats.index(flag)
                    slots.append(str(1 + mask))
                else:
                    raise HandoffCodecError(
                        "invalid_flag_type", f"{handoff_type}.{fname} expects list or {unknown!r}"
                    )
            else:
                raise HandoffCodecError("unsupported_field_kind", f"{fname}: {kind}")

        base = f"{self.tag}{syn['segment']}{handoff_type}{syn['type']}{syn['slot'].join(slots)}"
        if not refs:
            return base
        by_kind, _ = self._ref_maps()
        packed_refs: List[str] = []
        with _reading("refs", code="invalid_ref"):
            for ref in refs:
                rkind = str(ref.get("kind", ""))
                rval = str(ref.get("value", ""))
                rkind.encode("utf-8")
                if rkind not in by_kind:
                    raise HandoffCodecError("unknown_ref_kind", f"unsupported ref kind {rkind!r}")
                packed_refs.append(by_kind[rkind] + quote(rval, safe="-_.~"))
        return base + syn["segment"] + syn["ref"].join(packed_refs)

    def unpack(self, packed: str) -> Tuple[str, Dict[str, Any], List[Dict[str, str]]]:
        """Unpack `<tag>/<type>:<slots>[/<refs>]` back into `(type, fields, refs)`."""
        syn = self._syntax()
        parts = packed.split(syn["segment"])
        if len(parts) not in (2, 3) or parts[0] != self.tag:
            raise HandoffCodecError("malformed_pack", f"invalid pack header: {packed!r}")
        if syn["type"] not in parts[1]:
            raise HandoffCodecError("malformed_pack", f"missing type separator in {packed!r}")
        handoff_type, raw_slots = parts[1].split(syn["type"], 1)
        type_spec = (self.raw.get("types") or {}).get(handoff_type)
        if not isinstance(type_spec, dict):
            raise HandoffCodecError("unknown_handoff_type", f"unsupported type {handoff_type!r}")
        slot_tokens = raw_slots.split(syn["slot"])
        field_specs = type_spec["fields"]
        if len(slot_tokens) != len(field_specs):
            raise HandoffCodecError(
                "slot_count_mismatch",
                f"{handoff_type} expected {len(field_specs)} slots, got {len(slot_tokens)}",
            )

        unknown = self.unknown_category
        fields: Dict[str, Any] = {}
        for tok, fspec in zip(slot_tokens, field_specs):
            if not tok.isdigit():
                raise HandoffCodecError("malformed_slot", f"non-integer slot {tok!r}")
            idx = int(tok)
            fname = fspec["name"]
            cats = list(fspec["categories"])
            if fspec["kind"] == "enum":
                if idx < 0 or idx >= len(cats):
                    raise HandoffCodecError(
                        "slot_out_of_range", f"{handoff_type}.{fname} slot {idx}"
                    )
                fields[fname] = cats[idx]
            else:
                if idx == 0:
                    fields[fname] = unknown
                else:
                    flag_cats = [c for c in cats if c != unknown]
                    mask = idx - 1
                    if mask >= (1 << len(flag_cats)):
                        raise HandoffCodecError(
                            "flag_mask_out_of_range", f"{handoff_type}.{fname} mask {mask}"
                        )
                    fields[fname] = [c for bit, c in enumerate(flag_cats) if mask & (1 << bit)]

        refs: List[Dict[str, str]] = []
        if len(parts) == 3 and parts[2]:
            _, by_prefix = self._ref_maps()
            for rtok in parts[2].split(syn["ref"]):
                if not rtok or rtok[0] not in by_prefix:
                    raise HandoffCodecError("unknown_ref_prefix", f"bad ref token {rtok!r}")
                refs.append({"kind": by_prefix[rtok[0]], "value": unquote(rtok[1:])})
        return handoff_type, fields, refs


@dataclass(frozen=True)
class DecisionSchema:
    """Validates typed multi-category receiver decision distributions."""

    raw: Dict[str, Any]
    sha256: str

    @classmethod
    def load(cls, path: Path = DEFAULT_DECISION_SCHEMA_PATH) -> "DecisionSchema":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "types" not in data:
            raise HandoffCodecError("invalid_decision_schema", f"missing types in {path}")
        return cls(raw=data, sha256=content_sha256(data))

    def validate(self, handoff_type: str, decision: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
        """Validate a receiver's decision mapping and return normalized distributions."""
        tspec = (self.raw.get("types") or {}).get(handoff_type)
        if not isinstance(tspec, dict):
            raise HandoffCodecError(
                "unknown_handoff_type", f"unsupported decision type {handoff_type!r}"
            )
        tol = float(self.raw.get("tolerance", 1e-6))
        top_must_be_mode = bool(self.raw.get("top_must_be_mode", True))
        expected = {f["name"]: f for f in tspec["fields"]}
        extra = set(decision.keys()) - set(expected.keys())
        if extra:
            raise HandoffCodecError("unknown_decision_field", f"unexpected fields: {sorted(extra)}")
        normalized: Dict[str, Dict[str, Any]] = {}
        for fname, fspec in expected.items():
            if fname not in decision or not isinstance(decision[fname], Mapping):
                raise HandoffCodecError("missing_decision_field", f"missing {handoff_type}.{fname}")
            entry = decision[fname]
            top = entry.get("top")
            probs = entry.get("p")
            cats = list(fspec["categories"])
            if not isinstance(top, str) or top not in cats:
                raise HandoffCodecError(
                    "invalid_top_category", f"{handoff_type}.{fname}.top={top!r}"
                )
            if not isinstance(probs, Mapping):
                raise HandoffCodecError(
                    "missing_distribution", f"{handoff_type}.{fname}.p must be a mapping"
                )
            unknown_keys = set(probs.keys()) - set(cats)
            if unknown_keys:
                raise HandoffCodecError(
                    "unknown_category", f"{handoff_type}.{fname}: {sorted(unknown_keys)}"
                )
            dist: Dict[str, float] = {}
            total = 0.0
            for cat in cats:
                raw_p = probs.get(cat, 0.0)
                if isinstance(raw_p, bool) or not isinstance(raw_p, (int, float)):
                    raise HandoffCodecError(
                        "invalid_probability", f"{handoff_type}.{fname}.{cat}={raw_p!r}"
                    )
                pval = float(raw_p)
                if pval < 0.0 or pval > 1.0:
                    raise HandoffCodecError(
                        "probability_out_of_range", f"{handoff_type}.{fname}.{cat}={pval}"
                    )
                dist[cat] = pval
                total += pval
            if abs(total - 1.0) > tol:
                raise HandoffCodecError(
                    "distribution_sum_invalid", f"{handoff_type}.{fname} sums to {total:.8f}"
                )
            max_p = max(dist.values())
            if top_must_be_mode and dist[top] + tol < max_p:
                raise HandoffCodecError(
                    "top_not_mode",
                    f"{handoff_type}.{fname}.top={top!r} ({dist[top]}) < max ({max_p})",
                )
            normalized[fname] = {"top": top, "p": dist}
        return normalized


# HybridPak input contract (shared by HybridPak, HybridPakMapping and pak_from_hybrid_dict).
#
# The input is read once, into plain dict/list/tuple/str/int/float/bool/None. Everything
# after that uses only the copy. The state an object has at the moment it is read counts:
# mappings are read through their own ``.items()``, sequences through their own iterator, and
# an object that sits at two places is read at each place, just as ``json.dumps`` would do.
_DEFAULT_HYBRID_MAX_SPANS = 2
_DEFAULT_HYBRID_MAX_SPAN_BYTES = 240

# Limits on that copy. A Pak carries references and short summaries: a whole signed envelope
# payload is capped at 24,036 bytes (EnvelopeGuard.max_payload_bytes). The limits only stop
# endless or explosively nested input, so they are far above that.
_MAX_ARTIFACT_DEPTH = 64  # containers nested inside one artifact
_MAX_COPY_VALUES = 100_000  # containers and scalars in all artifacts, shared ones per place
_MAX_COPY_BYTES = 16 * 1024 * 1024  # UTF-8 bytes of all keys and strings, plus digits of ints


class _PlainCopier:
    """Copies artifact values into plain JSON data within the limits above."""

    def __init__(self, *open_containers: Any) -> None:
        self._values_left = _MAX_COPY_VALUES
        self._bytes_left = _MAX_COPY_BYTES
        # ids of the containers being read right now; their readers keep them alive.
        self._open = {id(container) for container in open_containers}
        self.where = "artifacts"

    def _reject(self, detail: str, code: str = "malformed_json") -> NoReturn:
        raise HandoffCodecError(code, f"{self.where}: {detail}")

    def _spend(self, *, values: int = 0, size: int = 0) -> None:
        self._values_left -= values
        self._bytes_left -= size
        if self._values_left < 0:
            self._reject(f"more than {_MAX_COPY_VALUES} values")
        if self._bytes_left < 0:
            self._reject(f"more than {_MAX_COPY_BYTES} bytes")

    def _text(self, value: str) -> str:
        text = str.__str__(value)
        self._spend(size=len(text))  # before encoding, so an oversized string is not copied
        self._spend(size=len(text.encode("utf-8")) - len(text))
        return text

    def copy(self, value: Any, depth: int = 0) -> Any:
        self._spend(values=1)
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, str):
            return self._text(value)
        if isinstance(value, int):
            self._spend(size=int.bit_length(value) // 3)
            return int.__int__(value)
        if isinstance(value, float):
            number = float.__float__(value)
            if not math.isfinite(number):
                self._reject(f"{number!r} is not valid JSON")
            return number
        # Same order as json.dumps: a list that is also a mapping is an array.
        is_array = isinstance(value, (list, tuple))
        if not is_array and not isinstance(value, _AbcMapping):
            self._reject(f"object of type {type(value).__name__} is not JSON serializable")
        if id(value) in self._open:
            self._reject("circular reference")
        if depth > _MAX_ARTIFACT_DEPTH:
            self._reject(f"nested deeper than {_MAX_ARTIFACT_DEPTH}")
        self._open.add(id(value))
        try:
            if is_array:
                items = [self.copy(item, depth + 1) for item in value]
                return tuple(items) if type(value) is tuple else items
            plain: Dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    self._reject(
                        f"keys must be strings, got {type(key).__name__}", "invalid_artifact"
                    )
                text = self._text(key)
                if text in plain:
                    self._reject(f"duplicate key {text!r}", "invalid_artifact")
                plain[text] = self.copy(item, depth + 1)
            return plain
        finally:
            self._open.discard(id(value))


def _is_field_sequence(value: Any) -> bool:
    """Return True for a real sequence: not text, bytes, a mapping or a set."""
    return isinstance(value, _AbcSequence) and not isinstance(
        value, (str, bytes, bytearray, memoryview, _AbcMapping, _AbcSet)
    )


def _copy_str_field(value: Any, *, code: str, label: str, non_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise HandoffCodecError(code, f"{label} must be a string, got {type(value).__name__}")
    text = str.__str__(value)
    if non_empty and not text.strip():
        raise HandoffCodecError(code, f"{label} must not be empty")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise HandoffCodecError(code, f"{label} is not valid UTF-8: {exc}") from exc
    return text


def _copy_handoff_type(value: Any) -> str:
    return _copy_str_field(value, code="invalid_handoff_type", label="type", non_empty=True)


def _copy_spans(
    spans: Any, max_spans: Any, max_span_bytes: Any, *, strip: bool = False
) -> Tuple[str, ...]:
    """Copy the spans, reading at most one more than allowed. Never shortens a span to fit.

    ``strip`` is the cleanup ``HybridPak.build`` has always done: outer whitespace goes and
    blank spans are dropped. The limits then apply to what will be serialized.
    """
    for label, bound in (("max_spans", max_spans), ("max_span_bytes", max_span_bytes)):
        if isinstance(bound, bool) or not isinstance(bound, int) or bound < 0:
            raise HandoffCodecError("invalid_bounds", f"{label} must be a non-negative integer")
    if not _is_field_sequence(spans):
        raise HandoffCodecError(
            "invalid_spans", f"spans must be a sequence of strings, got {type(spans).__name__}"
        )
    # Callers may tighten the limits, never loosen them: every importer enforces the defaults.
    max_spans = min(max_spans, _DEFAULT_HYBRID_MAX_SPANS)
    max_span_bytes = min(max_span_bytes, _DEFAULT_HYBRID_MAX_SPAN_BYTES)
    copied: List[str] = []
    with _reading("spans"):
        for idx, span in enumerate(spans):
            text = _copy_str_field(span, code="invalid_span", label=f"spans[{idx}]")
            if strip:
                text = text.strip()
                if not text:
                    if idx >= _MAX_COPY_VALUES:
                        raise HandoffCodecError("too_many_spans", "endless blank spans")
                    continue
            if len(copied) >= max_spans:
                raise HandoffCodecError("too_many_spans", f"max {max_spans} salient spans allowed")
            copied.append(text)
    for idx, text in enumerate(copied):
        size = len(text.encode("utf-8"))
        if size > max_span_bytes:
            raise HandoffCodecError(
                "span_too_large", f"spans[{idx}] has {size} UTF-8 bytes, max {max_span_bytes}"
            )
    return tuple(copied)


def _copy_artifacts(artifacts: Any, *open_containers: Any) -> Tuple[Dict[str, Any], ...]:
    if not _is_field_sequence(artifacts):
        raise HandoffCodecError(
            "invalid_artifacts",
            f"artifacts must be a sequence of mappings, got {type(artifacts).__name__}",
        )
    copier = _PlainCopier(artifacts, *open_containers)
    copied: List[Dict[str, Any]] = []
    with _reading("artifacts"):
        for idx, artifact in enumerate(artifacts):
            copier.where = f"artifacts[{idx}]"
            if not isinstance(artifact, _AbcMapping) or isinstance(
                artifact, (str, list, tuple, _AbcSet)
            ):
                raise HandoffCodecError(
                    "invalid_artifact",
                    f"{copier.where} must be a mapping, got {type(artifact).__name__}",
                )
            with _reading(copier.where):
                copied.append(copier.copy(artifact))
    return tuple(copied)


def _validate_hybrid_fields(
    handoff_type: Any,
    packed_header: Any,
    salient_spans: Any,
    artifact_refs: Any,
    *open_containers: Any,
    max_spans: Any = _DEFAULT_HYBRID_MAX_SPANS,
    max_span_bytes: Any = _DEFAULT_HYBRID_MAX_SPAN_BYTES,
) -> Tuple[str, str, Tuple[str, ...], Tuple[Dict[str, Any], ...]]:
    """Copy and check the four HybridPak fields, always in this order: type, header, spans, artifacts.

    This is the one contract behind every way to make or import a HybridPak. It rejects
    with a ``HandoffCodecError`` and never truncates.
    """
    clean_type = _copy_handoff_type(handoff_type)
    clean_header = _copy_str_field(packed_header, code="invalid_header", label="header")
    spans = _copy_spans(salient_spans, max_spans, max_span_bytes)
    artifacts = _copy_artifacts(artifact_refs, *open_containers)
    canonical_json(artifacts)  # e.g. an int with more digits than Python prints
    return clean_type, clean_header, spans, artifacts


def _validate_hybrid_dict(
    hybrid_data: Any,
) -> Tuple[str, str, Tuple[str, ...], Tuple[Dict[str, Any], ...]]:
    """Copy and check a ``HybridPak.to_dict()`` mapping. ``artifacts`` may be absent.

    The mapping is read first, so the order of its fields never changes the verdict.
    """
    if not isinstance(hybrid_data, _AbcMapping):
        raise HandoffCodecError(
            "invalid_hybrid_pak",
            f"hybrid_data must be a mapping, got {type(hybrid_data).__name__}",
        )
    fields: Dict[str, Any] = {}
    with _reading("hybrid_data"):
        for key, value in hybrid_data.items():
            if not isinstance(key, str):
                raise HandoffCodecError(
                    "invalid_hybrid_pak", f"field names must be strings, got {type(key).__name__}"
                )
            name = str.__str__(key)
            if name in fields:
                raise HandoffCodecError("invalid_hybrid_pak", f"duplicate field {name!r}")
            if len(fields) >= _MAX_COPY_VALUES:
                raise HandoffCodecError(
                    "invalid_hybrid_pak", f"more than {_MAX_COPY_VALUES} fields"
                )
            fields[name] = value
    for required in ("type", "header", "spans"):
        if required not in fields:
            raise HandoffCodecError("missing_field", f"missing required field {required!r}")
    return _validate_hybrid_fields(
        fields["type"],
        fields["header"],
        fields["spans"],
        fields.get("artifacts", ()),
        hybrid_data,
    )


@dataclass(frozen=True)
class HybridPak:
    """Producer-emitted compact handoff combining typed header, bounded verbatim spans, and refs.

    Preserves critical predicates alongside enum-encoded headers while keeping encode cost E = 0
    when emitted directly by the sending agent.
    """

    handoff_type: str
    packed_header: str
    salient_spans: Tuple[str, ...] = ()
    artifact_refs: Tuple[Dict[str, Any], ...] = ()
    max_spans: int = _DEFAULT_HYBRID_MAX_SPANS
    max_span_bytes: int = _DEFAULT_HYBRID_MAX_SPAN_BYTES

    def __post_init__(self) -> None:
        clean_type, header, spans, artifacts = _validate_hybrid_fields(
            self.handoff_type,
            self.packed_header,
            self.salient_spans,
            self.artifact_refs,
            max_spans=self.max_spans,
            max_span_bytes=self.max_span_bytes,
        )
        object.__setattr__(self, "handoff_type", clean_type)
        object.__setattr__(self, "packed_header", header)
        object.__setattr__(self, "salient_spans", spans)
        object.__setattr__(self, "artifact_refs", artifacts)

    @classmethod
    def build(
        cls,
        codebook: Codebook,
        handoff_type: str,
        fields: Mapping[str, Any],
        *,
        refs: Sequence[Mapping[str, str]] = (),
        salient_spans: Sequence[str] = (),
        artifact_refs: Sequence[Mapping[str, Any]] = (),
        max_spans: int = _DEFAULT_HYBRID_MAX_SPANS,
        max_span_bytes: int = _DEFAULT_HYBRID_MAX_SPAN_BYTES,
    ) -> "HybridPak":
        """Pack the header and build a Pak from stripped, non-blank spans and the artifacts."""
        clean_type = _copy_handoff_type(handoff_type)
        header = codebook.pack(clean_type, fields, refs)
        return cls(
            handoff_type=clean_type,
            packed_header=header,
            salient_spans=_copy_spans(salient_spans, max_spans, max_span_bytes, strip=True),
            artifact_refs=artifact_refs,  # type: ignore[arg-type]  # copied by __post_init__
            max_spans=max_spans,
            max_span_bytes=max_span_bytes,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": self.handoff_type,
            "header": self.packed_header,
            "spans": list(self.salient_spans),
            "artifacts": [dict(a) for a in self.artifact_refs],
        }

    def render_prompt_block(self, codebook: Codebook) -> str:
        """Render a compact, legible prompt block (~60-120 tokens) for a receiver LLM."""
        htype, fields, refs = codebook.unpack(self.packed_header)
        kv = " ".join(f"{k}={','.join(v) if isinstance(v, list) else v}" for k, v in fields.items())
        lines = [f"[TPK/{htype}] {kv}"]
        if refs:
            lines.append("refs: " + ", ".join(f"{r['kind']}:{r['value']}" for r in refs))
        for idx, span in enumerate(self.salient_spans, 1):
            lines.append(f"delta_{idx}: {span}")
        if self.artifact_refs:
            art_parts = []
            for a in self.artifact_refs:
                sha_short = str(a.get("sha256", ""))[:12]
                kind = str(a.get("kind", "blob"))
                size = a.get("bytes", 0)
                summary = str(a.get("summary", "")).strip()
                art_parts.append(f"{kind}#{sha_short}({size}B){': ' + summary if summary else ''}")
            lines.append("ctx_manifest: " + " | ".join(art_parts))
        return "\n".join(lines)


@dataclass
class EnvelopeGuard:
    """Authenticates advisory envelopes, checks TTL/replay/revocation, and maintains a hash-chained audit trail."""

    sender_keys: Dict[str, bytes]
    ttl_max_s: int = 3600
    clock_skew_s: int = 60
    max_payload_bytes: int = 24_036
    _seen_nonces: set[str] = field(default_factory=set, init=False, repr=False)
    _revoked: Dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _audit: List[Dict[str, Any]] = field(default_factory=list, init=False, repr=False)

    def sign(
        self,
        *,
        sender: str,
        receiver: str,
        payload: Mapping[str, Any],
        ttl_s: int = 3600,
        scope: str = "advisory",
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        if sender not in self.sender_keys:
            raise HandoffCodecError("unknown_sender", f"no HMAC key registered for {sender!r}")
        if scope != "advisory":
            raise HandoffCodecError(
                "scope_exceeded", "advisory envelopes may only carry 'advisory' scope"
            )
        payload_bytes = canonical_json(payload)
        if len(payload_bytes) > self.max_payload_bytes:
            raise HandoffCodecError(
                "oversized_payload", f"{len(payload_bytes)} > {self.max_payload_bytes}"
            )
        ts = int(time.time() if now is None else now)
        env: Dict[str, Any] = {
            "codec": "0.1",
            "type": "ADVISORY",
            "msg_id": make_ulid(ts * 1000),
            "nonce": secrets.token_hex(16),
            "issued_at": ts,
            "ttl_s": int(ttl_s),
            "scope": scope,
            "sender": sender,
            "receiver": receiver,
            "payload_bytes": len(payload_bytes),
            "payload": dict(payload),
        }
        sig = hmac.new(self.sender_keys[sender], canonical_json(env), hashlib.sha256).hexdigest()
        env["sig"] = {"alg": "hmac-sha256", "value": sig}
        return env

    def revoke(self, msg_id: str, requester: str, original_sender: str) -> None:
        if requester != original_sender:
            raise HandoffCodecError(
                "revoke_not_sender",
                f"{requester!r} cannot revoke envelope from {original_sender!r}",
            )
        self._revoked[msg_id] = requester
        self._append_audit(msg_id, requester, "revoked", "sender_revoke")

    def verify(
        self, envelope: Mapping[str, Any], *, expected_receiver: str, now: Optional[float] = None
    ) -> Dict[str, Any]:
        ts = float(time.time() if now is None else now)
        msg_id = str(envelope.get("msg_id", ""))
        sender = str(envelope.get("sender", ""))
        try:
            if envelope.get("codec") != "0.1" or envelope.get("type") != "ADVISORY":
                raise HandoffCodecError("bad_version", "unsupported codec version or message type")
            if envelope.get("scope") != "advisory":
                raise HandoffCodecError(
                    "scope_exceeded", f"disallowed scope {envelope.get('scope')!r}"
                )
            if envelope.get("receiver") != expected_receiver:
                raise HandoffCodecError("wrong_receiver", f"expected {expected_receiver!r}")
            payload = envelope.get("payload")
            if not isinstance(payload, Mapping):
                raise HandoffCodecError("malformed_payload", "payload must be an object")
            pbytes = canonical_json(payload)
            if len(pbytes) != envelope.get("payload_bytes") or len(pbytes) > self.max_payload_bytes:
                raise HandoffCodecError("payload_bytes_mismatch", "payload length check failed")
            issued_at = int(envelope["issued_at"])
            ttl_s = int(envelope["ttl_s"])
            if ttl_s <= 0 or ttl_s > self.ttl_max_s:
                raise HandoffCodecError("ttl_exceeded", f"ttl_s={ttl_s}")
            if ts + self.clock_skew_s < issued_at:
                raise HandoffCodecError("not_yet_valid", "envelope issued in the future")
            if ts > issued_at + ttl_s + self.clock_skew_s:
                raise HandoffCodecError("expired", "envelope TTL expired")
            sig_obj = envelope.get("sig")
            if not isinstance(sig_obj, Mapping) or sig_obj.get("alg") != "hmac-sha256":
                raise HandoffCodecError("unsupported_alg", "expected hmac-sha256 signature")
            if sender not in self.sender_keys:
                raise HandoffCodecError("unknown_sender", f"unregistered sender {sender!r}")
            unsigned = {k: v for k, v in envelope.items() if k != "sig"}
            expected_sig = hmac.new(
                self.sender_keys[sender], canonical_json(unsigned), hashlib.sha256
            ).hexdigest()
            if not hmac.compare_digest(expected_sig, str(sig_obj.get("value", ""))):
                raise HandoffCodecError("bad_signature", "HMAC verification failed")
            if msg_id in self._revoked:
                raise HandoffCodecError("revoked", f"{msg_id} was revoked")
            nonce = str(envelope.get("nonce", ""))
            if not nonce or nonce in self._seen_nonces:
                raise HandoffCodecError("replayed_nonce", "nonce already consumed or missing")
            self._seen_nonces.add(nonce)
            self._append_audit(msg_id, sender, "accepted", "ok")
            return dict(payload)
        except HandoffCodecError as err:
            self._append_audit(msg_id, sender, "rejected", err.code)
            raise

    def _append_audit(self, msg_id: str, actor: str, outcome: str, reason: str) -> None:
        prev = self._audit[-1]["entry_sha256"] if self._audit else "0" * 64
        rec: Dict[str, Any] = {
            "seq": len(self._audit) + 1,
            "msg_id": msg_id,
            "actor": actor,
            "outcome": outcome,
            "reason": reason,
            "prev_sha256": prev,
        }
        rec["entry_sha256"] = content_sha256(rec)
        self._audit.append(rec)

    def verify_audit_chain(self) -> bool:
        """Verify that no record in the in-memory audit log has been altered."""
        prev = "0" * 64
        for idx, rec in enumerate(self._audit, 1):
            if rec.get("seq") != idx or rec.get("prev_sha256") != prev:
                return False
            body = {k: v for k, v in rec.items() if k != "entry_sha256"}
            if content_sha256(body) != rec.get("entry_sha256"):
                return False
            prev = str(rec["entry_sha256"])
        return True

    @property
    def audit_log(self) -> List[Dict[str, Any]]:
        return list(self._audit)


@dataclass(frozen=True)
class UsageRecord:
    """Full-count token and byte accounting for a single model or resolver call."""

    role: str  # "encode" | "main" | "second_turn" | "interpreter"
    items: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    bytes_total: int = 0

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
            + self.output_tokens
            + self.reasoning_tokens
        )

    def tokens_per_item(self) -> Fraction:
        if self.items <= 0:
            raise HandoffCodecError("invalid_items", "items must be positive")
        return Fraction(self.total_tokens, self.items)

    def bits_per_item(self) -> Fraction:
        if self.items <= 0:
            raise HandoffCodecError("invalid_items", "items must be positive")
        return Fraction(self.bytes_total * 8, self.items)


def full_count_cost(
    records: Iterable[UsageRecord], *, fanout: int = 1
) -> Tuple[Fraction, Fraction, Fraction]:
    """Compute exact `(E, D, C(f) = E/f + D)` per item in tokens using Fraction arithmetic."""
    if fanout <= 0:
        raise HandoffCodecError("invalid_fanout", "fanout must be >= 1")
    enc_vals: List[Fraction] = []
    dec_vals: List[Fraction] = []
    for rec in records:
        if rec.role == "encode":
            enc_vals.append(rec.tokens_per_item())
        elif rec.role in ("main", "second_turn", "interpreter"):
            dec_vals.append(rec.tokens_per_item())
        else:
            raise HandoffCodecError("unknown_usage_role", f"unsupported role {rec.role!r}")
    e_mean = sum(enc_vals, Fraction(0)) / len(enc_vals) if enc_vals else Fraction(0)
    d_mean = sum(dec_vals, Fraction(0)) / len(dec_vals) if dec_vals else Fraction(0)
    return e_mean, d_mean, (e_mean / Fraction(fanout)) + d_mean


def break_even_fanout(
    encode_cost: Fraction, decode_cost: Fraction, ref_cost: Fraction
) -> Optional[Fraction]:
    """Return exact minimum fan-out f where E/f + D < C_ref, or None if never cheaper."""
    if decode_cost >= ref_cost:
        return None
    if encode_cost == 0:
        return Fraction(1)
    return encode_cost / (ref_cost - decode_cost)


def token_efficiency_gain(
    accuracy_after: Fraction,
    accuracy_before: Fraction,
    tokens_per_item: Fraction,
    *,
    per_tokens: int = 1000,
) -> Fraction:
    """Compute accuracy gain per *per_tokens*: per_tokens * (A_after - A_before) / C."""
    if tokens_per_item <= 0:
        raise HandoffCodecError("invalid_cost", "tokens_per_item must be positive")
    return Fraction(per_tokens) * (accuracy_after - accuracy_before) / tokens_per_item

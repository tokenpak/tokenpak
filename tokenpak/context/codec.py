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
import inspect
import json
import math
import secrets
import time
from collections import ChainMap, Counter, OrderedDict, UserDict, UserList, defaultdict, deque
from collections.abc import Mapping as _AbcMapping
from collections.abc import Sequence as _AbcSequence
from collections.abc import Set as _AbcSet
from contextvars import ContextVar
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote, unquote

_PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_CODEBOOK_PATH = _PACKAGE_DIR / "codebooks" / "cb-0.1.json"
DEFAULT_STATE_SCHEMA_PATH = _PACKAGE_DIR / "schemas" / "state-0.1.json"
DEFAULT_DECISION_SCHEMA_PATH = _PACKAGE_DIR / "schemas" / "decisions-0.1.json"

_ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


@dataclass
class _PureRefCopy:
    """Non-destructive pair-list snapshot of pure stdlib container layers of a yielded ref mapping.

    Stores ``(key, value)`` pairs in plain lists rather than dicts so keys are never
    rehashed and custom ``__getitem__`` overrides are never invoked during snapshotting.
    """

    pairs: List[Tuple[Any, Any]]
    is_dict: bool
    type_name: str
    invoked_factory: bool = False


@dataclass
class _PackRecording:
    """Write-only per-build recording state for single-pass shared container validation."""

    active: bool = True
    artifact_refs_obj: Any = ()
    _reachability_computed: bool = False
    artifact_reachable_ids: set[int] = field(default_factory=set)
    artifact_has_opaque: bool = False
    iters: Dict[int, Tuple[Any, List[Any]]] = field(default_factory=dict)
    ref_snapshots: Dict[int, Tuple[Any, _PureRefCopy]] = field(default_factory=dict)
    refs_snapshot_ids: Dict[int, List[int]] = field(default_factory=dict)
    completed: Dict[int, Tuple[Any, Any, int]] = field(default_factory=dict)

    def ensure_reachability(self) -> None:
        if not self._reachability_computed:
            self.artifact_reachable_ids, self.artifact_has_opaque = _artifact_reachability(
                self.artifact_refs_obj
            )
            self._reachability_computed = True

    def invalidate_refs(self, refs_id: int) -> None:
        self.iters.pop(refs_id, None)
        for snap_id in self.refs_snapshot_ids.pop(refs_id, ()):
            self.ref_snapshots.pop(snap_id, None)


_PACK_RECORDING: ContextVar[Optional[_PackRecording]] = ContextVar("_PACK_RECORDING", default=None)


def _is_pure_dict_type(cls: type) -> bool:
    return cls in (dict, OrderedDict, defaultdict, Counter) or (
        issubclass(cls, dict)
        and not issubclass(cls, (list, tuple, _AbcSet))
        and cls.items in (dict.items, OrderedDict.items)
        and inspect.getattr_static(cls, "multi_items", None) is None
        and inspect.getattr_static(cls, "lists", None) is None
    )


def _is_pure_userdict(obj: Any) -> bool:
    cls = type(obj)
    return (
        (
            cls is UserDict
            or (
                issubclass(cls, UserDict)
                and not issubclass(cls, (list, tuple, _AbcSet))
                and cls.items is _AbcMapping.items
                and cls.__iter__ is UserDict.__iter__
                and cls.__getitem__ is UserDict.__getitem__
                and inspect.getattr_static(cls, "multi_items", None) is None
                and inspect.getattr_static(cls, "lists", None) is None
            )
        )
        and isinstance(getattr(obj, "data", None), dict)
        and _is_pure_dict_type(type(obj.data))
    )


def _is_pure_chainmap(obj: Any) -> bool:
    cls = type(obj)
    return (
        cls is ChainMap
        or (
            issubclass(cls, ChainMap)
            and not issubclass(cls, (list, tuple, _AbcSet))
            and cls.items is _AbcMapping.items
            and cls.__iter__ is ChainMap.__iter__
            and cls.__getitem__ is ChainMap.__getitem__
            and inspect.getattr_static(cls, "multi_items", None) is None
            and inspect.getattr_static(cls, "lists", None) is None
        )
    ) and type(getattr(obj, "maps", None)) is list


def _is_pure_userlist(obj: Any) -> bool:
    cls = type(obj)
    return (
        cls is UserList
        or (
            issubclass(cls, UserList)
            and not issubclass(cls, (_AbcMapping, _AbcSet))
            and cls.__iter__ is _AbcSequence.__iter__
            and cls.__getitem__ is UserList.__getitem__
            and cls.__len__ is UserList.__len__
        )
    ) and type(getattr(obj, "data", None)) is list


def _is_non_mutating_seq(obj: Any) -> bool:
    cls = type(obj)
    if cls in (list, tuple, deque):
        return True
    if issubclass(cls, list) and not issubclass(cls, (_AbcMapping, _AbcSet)):
        return cls.__iter__ is list.__iter__
    if issubclass(cls, tuple) and not issubclass(cls, (_AbcMapping, _AbcSet)):
        return cls.__iter__ is tuple.__iter__
    if issubclass(cls, deque) and not issubclass(cls, (_AbcMapping, _AbcSet)):
        return cls.__iter__ is deque.__iter__
    return _is_pure_userlist(obj)


def _artifact_reachability(artifact_refs: Any) -> Tuple[set[int], bool]:
    """Return ``(reachable_ids, has_opaque)`` inspecting ONLY pure non-mutating stdlib hops."""
    reachable: set[int] = set()
    visited: set[int] = set()
    has_opaque = False
    work: List[Any] = [artifact_refs]
    while work:
        cur = work.pop()
        cid = id(cur)
        reachable.add(cid)
        if cid in visited:
            continue
        visited.add(cid)
        t = type(cur)
        if t is list or (
            issubclass(t, list)
            and not issubclass(t, (_AbcMapping, _AbcSet))
            and t.__iter__ is list.__iter__
        ):
            for item in list.__iter__(cur):
                reachable.add(id(item))
                if not isinstance(item, (type(None), bool, int, float, str, bytes)):
                    work.append(item)
        elif t is tuple or (
            issubclass(t, tuple)
            and not issubclass(t, (_AbcMapping, _AbcSet))
            and t.__iter__ is tuple.__iter__
        ):
            for item in tuple.__iter__(cur):
                reachable.add(id(item))
                if not isinstance(item, (type(None), bool, int, float, str, bytes)):
                    work.append(item)
        elif t is deque or (
            issubclass(t, deque)
            and not issubclass(t, (_AbcMapping, _AbcSet))
            and t.__iter__ is deque.__iter__
        ):
            for item in deque.__iter__(cur):
                reachable.add(id(item))
                if not isinstance(item, (type(None), bool, int, float, str, bytes)):
                    work.append(item)
        elif _is_pure_userlist(cur):
            work.append(cur.data)
        elif _is_pure_dict_type(t):
            for val in dict.values(cur):
                reachable.add(id(val))
                if not isinstance(val, (type(None), bool, int, float, str, bytes)):
                    work.append(val)
        elif _is_pure_userdict(cur):
            work.append(cur.data)
        elif _is_pure_chainmap(cur):
            work.append(cur.maps)
        elif not isinstance(cur, (type(None), bool, int, float, str, bytes)):
            has_opaque = True
    return reachable, has_opaque


def _flatten_pure_chainmap(
    cm: ChainMap[Any, Any],
) -> Optional[Tuple[List[Tuple[Any, Any]], bool]]:
    """Return ``(pairs, invoked_factory)`` for an acyclic ``ChainMap`` in O(keys + leaves) time.

    Preserves ``defaultdict`` (including ``KeyError`` fallthrough) and ``Counter`` ``__missing__``
    semantics without mutating source maps, memoizes shared ``ChainMap`` subgraphs to prevent
    exponential DAG expansion, and avoids quadratic per-key leaf probes.
    """
    active_cm: set[int] = set()
    memo_leaves: Dict[int, List[Dict[Any, Any]]] = {}
    stack: List[Tuple[bool, Any]] = [(True, cm)]
    while stack:
        entering, cur = stack.pop()
        if not entering:
            cid = id(cur)
            active_cm.discard(cid)
            combined: List[Dict[Any, Any]] = []
            seen_leaf: set[int] = set()
            for sub in cur.maps:
                sub_leaves = memo_leaves.get(id(sub))
                if sub_leaves is None:
                    return None
                for leaf in sub_leaves:
                    lid = id(leaf)
                    if lid not in seen_leaf:
                        seen_leaf.add(lid)
                        combined.append(leaf)
            memo_leaves[cid] = combined
            continue

        cid = id(cur)
        if cid in memo_leaves:
            continue
        if _is_pure_chainmap(cur):
            if cid in active_cm or len(active_cm) >= _MAX_ARTIFACT_DEPTH:
                return None
            active_cm.add(cid)
            stack.append((False, cur))
            for sub in reversed(cur.maps):
                stack.append((True, sub))
        elif _is_pure_dict_type(type(cur)):
            cur_t = type(cur)
            if cur_t not in (dict, OrderedDict, defaultdict, Counter) and (
                cur_t.__getitem__ not in (dict.__getitem__, OrderedDict.__getitem__)
                or inspect.getattr_static(cur_t, "__missing__", None) is not None
            ):
                return None
            memo_leaves[cid] = [cur]
        elif _is_pure_userdict(cur):
            if (
                inspect.getattr_static(type(cur), "__missing__", None) is not None
                or inspect.getattr_static(type(cur.data), "__missing__", None) is not None
            ):
                return None
            memo_leaves[cid] = [cur.data]
        else:
            return None

    ordered_leaves = memo_leaves.get(id(cm))
    if ordered_leaves is None:
        return None
    if len(ordered_leaves) == 0:
        return [], False
    if len(ordered_leaves) == 1:
        return list(dict.items(ordered_leaves[0])), False

    resolved: Dict[Any, Any] = {}
    missing_maps: List[Dict[Any, Any]] = []
    invoked_factory = False
    for m in ordered_leaves:
        if not missing_maps:
            for k, v in dict.items(m):
                if k not in resolved:
                    resolved[k] = v
        else:
            for k, v in dict.items(m):
                if k in resolved:
                    continue
                val: Any = v
                for mm in missing_maps:
                    mmt = type(mm)
                    if mmt is defaultdict:
                        invoked_factory = True
                        try:
                            val = mm.default_factory()
                            break
                        except KeyError:
                            continue
                    else:
                        val = 0
                        break
                resolved[k] = val
        mt = type(m)
        if (mt is defaultdict and m.default_factory is not None) or mt is Counter:
            missing_maps.append(m)
    return list(dict.items(resolved)), invoked_factory


def _pure_copy_ref(
    ref: Any, *, stop_ids: Optional[set[int]] = None, max_depth: int = 66
) -> Optional[_PureRefCopy]:
    """Iteratively copy pure builtin/stdlib layers of *ref* without rehashing keys or touching custom containers."""
    cls = type(ref)
    invoked_factory = False
    if _is_pure_dict_type(cls):
        root_pairs: List[Tuple[Any, Any]] = list(dict.items(ref))
        root_ids = [id(ref)]
        is_dict = True
    elif _is_pure_userdict(ref):
        root_pairs = list(dict.items(ref.data))
        root_ids = [id(ref), id(ref.data)]
        is_dict = False
    elif _is_pure_chainmap(ref):
        flat_res = _flatten_pure_chainmap(ref)
        if flat_res is None:
            return None
        root_pairs, invoked_factory = flat_res
        root_ids = [id(ref)]
        is_dict = False
    else:
        return None

    def _is_nested_copyable(v: Any) -> bool:
        vt = type(v)
        if vt in (dict, OrderedDict, list, tuple):
            return True
        if _is_pure_dict_type(vt):
            return True
        if issubclass(vt, list) and not issubclass(vt, (_AbcMapping, _AbcSet)):
            return vt.__iter__ is list.__iter__
        if issubclass(vt, tuple) and not issubclass(vt, (_AbcMapping, _AbcSet)):
            return vt.__iter__ is tuple.__iter__
        return False

    root_copy = _PureRefCopy(
        pairs=root_pairs,
        is_dict=is_dict,
        type_name=cls.__name__,
        invoked_factory=invoked_factory,
    )
    memo: Dict[int, Any] = {rid: root_copy for rid in root_ids}
    # Stack frames:
    #   (0, value, depth, parent_list, idx, pair_key_or_sentinel)
    #   (1, buf_list, orig_id, parent_list, idx, pair_key_or_sentinel)  # finalize exact tuple
    _NO_KEY = object()
    stack: List[Tuple[Any, ...]] = []
    for idx in range(len(root_pairs) - 1, -1, -1):
        k, v = root_pairs[idx]
        if _is_nested_copyable(v):
            stack.append((0, v, 1, root_pairs, idx, k))

    def _assign(parent_list: List[Any], idx: int, pair_key: Any, value: Any) -> None:
        if pair_key is _NO_KEY:
            parent_list[idx] = value
        else:
            parent_list[idx] = (pair_key, value)

    while stack:
        frame = stack.pop()
        if frame[0] == 1:
            _, buf_list, orig_id, parent_list, idx, pair_key = frame
            tup = tuple(buf_list)
            memo[orig_id] = tup
            _assign(parent_list, idx, pair_key, tup)
            continue
        _, val, depth, parent_list, idx, pair_key = frame
        vid = id(val)
        if stop_ids is not None and vid in stop_ids:
            _assign(parent_list, idx, pair_key, val)
            continue
        if vid in memo:
            _assign(parent_list, idx, pair_key, memo[vid])
            continue
        if depth > max_depth:
            _assign(parent_list, idx, pair_key, val)
            continue
        vt = type(val)
        if _is_pure_dict_type(vt):
            child_pairs: List[Tuple[Any, Any]] = list(dict.items(val))
            child_copy = _PureRefCopy(pairs=child_pairs, is_dict=True, type_name=vt.__name__)
            memo[vid] = child_copy
            _assign(parent_list, idx, pair_key, child_copy)
            for c_idx in range(len(child_pairs) - 1, -1, -1):
                ck, cv = child_pairs[c_idx]
                if _is_nested_copyable(cv):
                    stack.append((0, cv, depth + 1, child_pairs, c_idx, ck))
        elif vt is list or (
            issubclass(vt, list)
            and not issubclass(vt, (_AbcMapping, _AbcSet))
            and vt.__iter__ is list.__iter__
        ):
            src_items = list(list.__iter__(val))
            dst_l: List[Any] = list(src_items)
            memo[vid] = dst_l
            _assign(parent_list, idx, pair_key, dst_l)
            for c_idx in range(len(src_items) - 1, -1, -1):
                if _is_nested_copyable(src_items[c_idx]):
                    stack.append((0, src_items[c_idx], depth + 1, dst_l, c_idx, _NO_KEY))
        elif vt is tuple:
            src_items = list(tuple.__iter__(val))
            buf_t: List[Any] = list(src_items)
            stack.append((1, buf_t, vid, parent_list, idx, pair_key))
            for c_idx in range(len(src_items) - 1, -1, -1):
                if _is_nested_copyable(src_items[c_idx]):
                    stack.append((0, src_items[c_idx], depth + 1, buf_t, c_idx, _NO_KEY))
        elif (
            issubclass(vt, tuple)
            and not issubclass(vt, (_AbcMapping, _AbcSet))
            and vt.__iter__ is tuple.__iter__
        ):
            src_items = list(tuple.__iter__(val))
            dst_nt: List[Any] = list(src_items)
            memo[vid] = dst_nt
            _assign(parent_list, idx, pair_key, dst_nt)
            for c_idx in range(len(src_items) - 1, -1, -1):
                if _is_nested_copyable(src_items[c_idx]):
                    stack.append((0, src_items[c_idx], depth + 1, dst_nt, c_idx, _NO_KEY))
        else:
            _assign(parent_list, idx, pair_key, val)

    return root_copy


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
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError, OverflowError) as exc:
        raise HandoffCodecError("malformed_json", str(exc)) from exc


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
        pack_call_flags: Dict[int, List[Any]] = {}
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
                    rec = _PACK_RECORDING.get()
                    recording_active = rec is not None and rec.active
                    capture_flags = not _is_non_mutating_seq(val)
                    recorded_flags: Optional[List[Any]] = [] if capture_flags else None
                    try:
                        for flag in val:
                            if recorded_flags is not None:
                                recorded_flags.append(flag)
                            if not isinstance(flag, str) or flag not in flag_cats:
                                raise HandoffCodecError(
                                    "invalid_flag_value", f"{handoff_type}.{fname} flag {flag!r}"
                                )
                            mask |= 1 << flag_cats.index(flag)
                    except HandoffCodecError:
                        raise
                    except (
                        RecursionError,
                        TypeError,
                        ValueError,
                        OverflowError,
                        LookupError,
                    ) as exc:
                        raise HandoffCodecError("malformed_json", str(exc)) from exc
                    if capture_flags and recorded_flags is not None:
                        pack_call_flags[id(val)] = recorded_flags
                        if recording_active and rec is not None:
                            rec.iters[id(val)] = (val, recorded_flags)
                    slots.append(str(1 + mask))
                else:
                    raise HandoffCodecError(
                        "invalid_flag_type", f"{handoff_type}.{fname} expects list or {unknown!r}"
                    )
            else:
                raise HandoffCodecError("unsupported_field_kind", f"{fname}: {kind}")

        base = f"{self.tag}{syn['segment']}{handoff_type}{syn['type']}{syn['slot'].join(slots)}"
        refs_from_flags = pack_call_flags.get(id(refs))
        if refs_from_flags is not None:
            has_refs = bool(refs_from_flags)
        else:
            try:
                has_refs = bool(refs)
            except (RecursionError, TypeError, ValueError, OverflowError, LookupError) as exc:
                raise HandoffCodecError("invalid_ref", f"invalid refs: {exc}") from exc
        rec = _PACK_RECORDING.get()
        recording_active = rec is not None and rec.active
        if not has_refs:
            if recording_active and rec is not None and refs_from_flags is None:
                rec.invalidate_refs(id(refs))
            return base
        by_kind, _ = self._ref_maps()
        packed_refs: List[str] = []
        record_refs = (
            recording_active and refs_from_flags is None and not _is_non_mutating_seq(refs)
        )
        if record_refs and rec is not None:
            rec.invalidate_refs(id(refs))
            rec.ensure_reachability()
        recorded_refs: Optional[List[Any]] = [] if record_refs else None
        recorded_snap_ids: List[int] = []
        refs_in_artifacts = (
            record_refs and rec is not None and id(refs) in rec.artifact_reachable_ids
        )
        stop_ids = {id(refs)} if record_refs else None
        refs_source: Any = refs_from_flags if refs_from_flags is not None else refs
        try:
            for ref in refs_source:
                if not isinstance(ref, Mapping):
                    raise HandoffCodecError(
                        "invalid_ref", f"ref must be a mapping, got {type(ref).__name__}"
                    )
                rkind = str(ref.get("kind", ""))
                rval = str(ref.get("value", ""))
                rkind.encode("utf-8")
                rval.encode("utf-8")
                if rkind not in by_kind:
                    raise HandoffCodecError("unknown_ref_kind", f"unsupported ref kind {rkind!r}")
                encoded_val = quote(rval, safe="-_.~")
                packed_refs.append(by_kind[rkind] + encoded_val)
                if record_refs and rec is not None and recorded_refs is not None:
                    ref_id = id(ref)
                    should_copy = (
                        refs_in_artifacts
                        or ref_id in rec.artifact_reachable_ids
                        or rec.artifact_has_opaque
                    )
                    pure_copy = (
                        _pure_copy_ref(ref, stop_ids=stop_ids, max_depth=_MAX_ARTIFACT_DEPTH + 2)
                        if should_copy
                        else None
                    )
                    if pure_copy is not None:
                        recorded_refs.append(pure_copy)
                        rec.ref_snapshots[ref_id] = (ref, pure_copy)
                        recorded_snap_ids.append(ref_id)
                    else:
                        recorded_refs.append(ref)
        except HandoffCodecError:
            raise
        except (
            RecursionError,
            TypeError,
            ValueError,
            UnicodeEncodeError,
            OverflowError,
            LookupError,
        ) as exc:
            raise HandoffCodecError("invalid_ref", f"invalid ref: {exc}") from exc
        if record_refs and rec is not None and recorded_refs is not None:
            rec.iters[id(refs)] = (refs, recorded_refs)
            if recorded_snap_ids:
                rec.refs_snapshot_ids[id(refs)] = recorded_snap_ids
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


_DEFAULT_HYBRID_MAX_SPANS = 2
_DEFAULT_HYBRID_MAX_SPAN_BYTES = 240
_MAX_ARTIFACT_DEPTH = 64


def _is_non_string_sequence(value: Any) -> bool:
    """Return True for non-text/non-binary sequences (list, tuple, UserList, Sequence)."""
    return isinstance(value, _AbcSequence) and not isinstance(
        value, (str, bytes, bytearray, memoryview, _AbcMapping, _AbcSet)
    )


def _copy_normalized_json(value: Any) -> Any:
    """Iteratively deep-copy an already-normalized acyclic plain JSON container."""
    if not isinstance(value, (dict, list, tuple)):
        return value
    holder: List[Any] = [None]
    # Stack frames:
    #   enter: (True, src, parent, slot)
    #   exit:  (False, buf, parent, slot)  # tuple conversion
    stack: List[Tuple[Any, ...]] = [(True, value, holder, 0)]
    while stack:
        frame = stack.pop()
        if not frame[0]:
            _, buf, parent, slot = frame
            parent[slot] = tuple(buf)
            continue
        _, src, parent, slot = frame
        if isinstance(src, dict):
            dst_dict: Dict[str, Any] = {}
            parent[slot] = dst_dict
            items = list(src.items())
            for k, v in items:
                dst_dict[k] = None if isinstance(v, (dict, list, tuple)) else v
            for k, v in reversed(items):
                if isinstance(v, (dict, list, tuple)):
                    stack.append((True, v, dst_dict, k))
        elif isinstance(src, (list, tuple)):
            buf_list: List[Any] = [None] * len(src)
            if type(src) is tuple:
                stack.append((False, buf_list, parent, slot))
            else:
                parent[slot] = buf_list
            for idx in range(len(src) - 1, -1, -1):
                item = src[idx]
                if isinstance(item, (dict, list, tuple)):
                    stack.append((True, item, buf_list, idx))
                else:
                    buf_list[idx] = item
        else:
            parent[slot] = src
    return holder[0]


def _iter_mapping_items(
    mapping: Mapping[Any, Any], *, error_code: str = "invalid_artifact"
) -> Iterator[Any]:
    """Lazily yield mapping key-value pairs without invoking instance ``__getattr__``.

    Streaming one pair at a time ensures clearing mapping iterators cannot wipe
    yielded mutable values before validation inspects them. Supports Starlette
    ``MultiDict``/``ImmutableMultiDict`` (``multi_items()``), Werkzeug
    ``MultiDict``/``ImmutableMultiDict`` (``lists()`` — rejecting zero-value
    keys like ``setlist(k, [])`` while preserving legitimate single ``[]`` values —
    and ``items(multi=True)``), and standard ``items()`` mappings.
    """
    cls = type(mapping)
    if cls is dict:
        return iter(dict.items(mapping))
    if isinstance(mapping, _PureRefCopy):
        return iter(mapping.pairs)
    if _is_pure_chainmap(mapping):
        flat_res = _flatten_pure_chainmap(mapping)
        if flat_res is not None:
            return iter(flat_res[0])
    multi_attr = inspect.getattr_static(cls, "multi_items", None)
    if multi_attr is not None and callable(multi_attr):
        return iter(mapping.multi_items())
    lists_attr = inspect.getattr_static(cls, "lists", None)
    if lists_attr is not None and callable(lists_attr):

        def _gen_lists() -> Iterator[Any]:
            for k, vals in mapping.lists():
                if not isinstance(vals, (list, tuple)):
                    raise HandoffCodecError(
                        "malformed_json", f"invalid lists() entry for key {k!r}"
                    )
                if len(vals) == 0:
                    raise HandoffCodecError(error_code, f"key {k!r} has no value")
                for v in vals:
                    yield (k, v)

        return _gen_lists()
    items_attr = inspect.getattr_static(cls, "items", None)
    if items_attr is not None:
        try:
            sig = inspect.signature(mapping.items)
        except (TypeError, ValueError):
            sig = None
        if sig is not None:
            multi_param = sig.parameters.get("multi")
            if multi_param is not None and multi_param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            ):
                return iter(mapping.items(multi=True))
    return iter(mapping.items())


_FRAME_ENTER = 0
_FRAME_SEQ_NEXT = 1
_FRAME_MAP_NEXT = 2


def _normalize_str_field(
    value: Any,
    *,
    code: str,
    label: str,
    require_non_empty: bool = False,
) -> str:
    """Normalize a string (or str subclass) to plain UTF-8 ``str`` without subclass overrides."""
    if not isinstance(value, str):
        req = "non-empty string" if require_non_empty else "string"
        raise HandoffCodecError(code, f"{label} must be a {req}")
    clean = str.__str__(value) if type(value) is not str else value
    if require_non_empty and not clean.strip():
        raise HandoffCodecError(code, f"{label} must be a non-empty string")
    try:
        clean.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise HandoffCodecError(code, f"{label} is not valid UTF-8: {exc}") from exc
    return clean


def _is_non_mutating_map(obj: Any) -> bool:
    return (
        isinstance(obj, _PureRefCopy)
        or _is_pure_dict_type(type(obj))
        or _is_pure_userdict(obj)
        or _is_pure_chainmap(obj)
    )


def _normalize_artifact_entry(
    entry: Any,
    root_path: str,
    *,
    max_depth: int = _MAX_ARTIFACT_DEPTH,
    completed: Optional[Dict[int, Tuple[Any, Any, int]]] = None,
    outer_active: Optional[Dict[int, Any]] = None,
    recorded_iters: Optional[Dict[int, Tuple[Any, List[Any]]]] = None,
    ref_snapshots: Optional[Dict[int, Tuple[Any, _PureRefCopy]]] = None,
) -> Dict[str, Any]:
    """Iteratively validate and normalize one artifact entry to plain JSON-safe copies.

    Uses exact CPython ``json.encoder`` container dispatch order (``list``/``tuple``
    before ``dict``), consumes every iterator in a single pass with streaming stack
    frames so clearing/reused-buffer iterators cannot lose or conceal contents,
    memoizes custom one-shot containers only across pure non-mutating traversals
    (clearing ``completed`` whenever a custom iterator/mapping advances so reused or
    later-mutated buffers never return stale data, without calling ``bool()`` on
    arbitrary mappings), enforces string/unique mapping keys and finite UTF-8
    primitives, detects cycles, and caps nesting deterministically at ``max_depth``.
    """
    if completed is None:
        completed = {}
    if not isinstance(entry, _PureRefCopy) and (
        not isinstance(entry, _AbcMapping)
        or isinstance(entry, (list, tuple, str, bytes, bytearray, memoryview, _AbcSet))
    ):
        raise HandoffCodecError(
            "invalid_artifact",
            f"{root_path} must be a mapping, got {type(entry).__name__}",
        )
    entry_id = id(entry)
    if outer_active and entry_id in outer_active:
        raise HandoffCodecError("malformed_json", f"{root_path}: circular reference detected")
    if ref_snapshots is not None and entry_id in ref_snapshots:
        _, snap_copy = ref_snapshots[entry_id]
        try:
            entry_cleared = (len(entry) == 0) or (
                isinstance(entry, ChainMap) and bool(entry.maps) and len(entry.maps[0]) == 0
            )
        except Exception:
            entry_cleared = False
        if (entry_cleared and bool(snap_copy.pairs)) or snap_copy.invoked_factory:
            entry = snap_copy
            entry_id = id(entry)
    if entry_id in completed:
        _, cached_norm, cached_height = completed[entry_id]
        if cached_height > max_depth:
            raise HandoffCodecError(
                "malformed_json",
                f"{root_path}: artifact nesting exceeds max depth {max_depth}",
            )
        return _copy_normalized_json(cached_norm)
    try:
        root_it = _iter_mapping_items(entry, error_code="invalid_artifact")
    except HandoffCodecError:
        raise
    except (RecursionError, TypeError, ValueError, OverflowError, LookupError) as exc:
        raise HandoffCodecError("malformed_json", f"{root_path}: {exc}") from exc

    root_out: Dict[str, Any] = {}
    active: Dict[int, Any] = dict(outer_active) if outer_active else {}
    active[entry_id] = entry
    root_height_box: List[int] = [0]
    root_is_custom = not _is_non_mutating_map(entry)
    # Explicit streaming stack frames:
    #   _FRAME_ENTER:    (0, value, depth, parent, slot, parent_height_box)
    #   _FRAME_SEQ_NEXT: (1, node_id, orig_val, as_tuple, is_custom_iter, buf, it, parent, slot, depth, my_height_box, parent_height_box)
    #   _FRAME_MAP_NEXT: (2, node_id, orig_val, is_custom_iter, target_dict, it, seen_keys, parent, slot, depth, my_height_box, parent_height_box)
    stack: List[Tuple[Any, ...]] = [
        (
            _FRAME_MAP_NEXT,
            entry_id,
            entry,
            root_is_custom,
            root_out,
            root_it,
            set(),
            None,
            None,
            0,
            root_height_box,
            None,
        )
    ]

    try:
        while stack:
            frame = stack.pop()
            kind = frame[0]
            if kind == _FRAME_MAP_NEXT:
                (
                    _,
                    node_id,
                    orig_val,
                    is_custom_iter,
                    target_dict,
                    it,
                    seen_keys,
                    parent,
                    slot,
                    depth,
                    my_height_box,
                    parent_height_box,
                ) = frame
                try:
                    pair = next(it)
                except StopIteration:
                    active.pop(node_id, None)
                    my_height = my_height_box[0]
                    if is_custom_iter:
                        if type(orig_val) is not MappingProxyType:
                            completed.clear()
                        completed[node_id] = (orig_val, target_dict, my_height)
                    if parent_height_box is not None and my_height + 1 > parent_height_box[0]:
                        parent_height_box[0] = my_height + 1
                    continue
                except HandoffCodecError:
                    raise
                except (RecursionError, TypeError, ValueError, OverflowError, LookupError) as exc:
                    raise HandoffCodecError("malformed_json", f"{root_path}: {exc}") from exc

                if is_custom_iter and type(orig_val) is not MappingProxyType:
                    completed.clear()
                if not isinstance(pair, tuple) or len(pair) != 2:
                    raise HandoffCodecError("malformed_json", f"{root_path}: invalid mapping item")
                key, item_val = pair
                if not isinstance(key, str):
                    raise HandoffCodecError(
                        "invalid_artifact",
                        f"{root_path} keys must be strings, got {type(key).__name__}",
                    )
                clean_key = str.__str__(key) if type(key) is not str else key
                try:
                    clean_key.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise HandoffCodecError("malformed_json", f"{root_path}: {exc}") from exc
                if clean_key in seen_keys:
                    raise HandoffCodecError(
                        "invalid_artifact", f"{root_path}: duplicate key {clean_key!r}"
                    )
                seen_keys.add(clean_key)
                stack.append(frame)
                stack.append(
                    (_FRAME_ENTER, item_val, depth + 1, target_dict, clean_key, my_height_box)
                )
                continue

            if kind == _FRAME_SEQ_NEXT:
                (
                    _,
                    node_id,
                    orig_val,
                    as_tuple,
                    is_custom_iter,
                    buf,
                    it,
                    parent,
                    slot,
                    depth,
                    my_height_box,
                    parent_height_box,
                ) = frame
                try:
                    item_val = next(it)
                except StopIteration:
                    active.pop(node_id, None)
                    final_val: Any = tuple(buf) if as_tuple else buf
                    if as_tuple and parent is not None:
                        parent[slot] = final_val
                    my_height = my_height_box[0]
                    if is_custom_iter:
                        completed.clear()
                        completed[node_id] = (orig_val, final_val, my_height)
                    if parent_height_box is not None and my_height + 1 > parent_height_box[0]:
                        parent_height_box[0] = my_height + 1
                    continue
                except HandoffCodecError:
                    raise
                except (RecursionError, TypeError, ValueError, OverflowError, LookupError) as exc:
                    raise HandoffCodecError("malformed_json", f"{root_path}: {exc}") from exc

                if is_custom_iter:
                    completed.clear()
                idx = len(buf)
                buf.append(item_val)
                stack.append(frame)
                stack.append((_FRAME_ENTER, item_val, depth + 1, buf, idx, my_height_box))
                continue

            _, val, depth, parent, slot, parent_height_box = frame
            if val is None or isinstance(val, bool):
                parent[slot] = val
            elif isinstance(val, str):
                clean_val = str.__str__(val) if type(val) is not str else val
                try:
                    clean_val.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise HandoffCodecError("malformed_json", f"{root_path}: {exc}") from exc
                parent[slot] = clean_val
            elif isinstance(val, int):
                parent[slot] = int.__int__(val) if type(val) is not int else val
            elif isinstance(val, float):
                fval = float.__float__(val) if type(val) is not float else val
                if not math.isfinite(fval):
                    raise HandoffCodecError(
                        "malformed_json",
                        f"{root_path}: Out of range float values are not JSON compliant: {fval!r}",
                    )
                parent[slot] = fval
            elif isinstance(val, (list, tuple)):
                node_id = id(val)
                if node_id in active:
                    raise HandoffCodecError(
                        "malformed_json", f"{root_path}: circular reference detected"
                    )
                if node_id in completed:
                    _, norm_val, cached_height = completed[node_id]
                    if depth + cached_height > max_depth:
                        raise HandoffCodecError(
                            "malformed_json",
                            f"{root_path}: artifact nesting exceeds max depth {max_depth}",
                        )
                    parent[slot] = _copy_normalized_json(norm_val)
                    if parent_height_box is not None and cached_height + 1 > parent_height_box[0]:
                        parent_height_box[0] = cached_height + 1
                    continue
                if depth > max_depth:
                    raise HandoffCodecError(
                        "malformed_json",
                        f"{root_path}: artifact nesting exceeds max depth {max_depth}",
                    )
                if recorded_iters is not None and node_id in recorded_iters:
                    seq_it: Iterator[Any] = iter(recorded_iters[node_id][1])
                    seq_custom = False
                else:
                    try:
                        seq_it = iter(val)
                    except (
                        RecursionError,
                        TypeError,
                        ValueError,
                        OverflowError,
                        LookupError,
                    ) as exc:
                        raise HandoffCodecError("malformed_json", f"{root_path}: {exc}") from exc
                    seq_custom = not _is_non_mutating_seq(val)
                buf = []
                as_tuple = type(val) is tuple
                if not as_tuple:
                    parent[slot] = buf
                my_height_box = [0]
                active[node_id] = val
                stack.append(
                    (
                        _FRAME_SEQ_NEXT,
                        node_id,
                        val,
                        as_tuple,
                        seq_custom,
                        buf,
                        seq_it,
                        parent,
                        slot,
                        depth,
                        my_height_box,
                        parent_height_box,
                    )
                )
            elif isinstance(val, _PureRefCopy):
                if not val.is_dict:
                    raise HandoffCodecError(
                        "malformed_json",
                        f"{root_path}: Object of type {val.type_name} is not JSON serializable",
                    )
                node_id = id(val)
                if node_id in active:
                    raise HandoffCodecError(
                        "malformed_json", f"{root_path}: circular reference detected"
                    )
                if depth > max_depth:
                    raise HandoffCodecError(
                        "malformed_json",
                        f"{root_path}: artifact nesting exceeds max depth {max_depth}",
                    )
                child_out: Dict[str, Any] = {}
                parent[slot] = child_out
                my_height_box = [0]
                active[node_id] = val
                stack.append(
                    (
                        _FRAME_MAP_NEXT,
                        node_id,
                        val,
                        False,
                        child_out,
                        iter(val.pairs),
                        set(),
                        parent,
                        slot,
                        depth,
                        my_height_box,
                        parent_height_box,
                    )
                )
            elif isinstance(val, dict):
                node_id = id(val)
                if node_id in active:
                    raise HandoffCodecError(
                        "malformed_json", f"{root_path}: circular reference detected"
                    )
                if ref_snapshots is not None and node_id in ref_snapshots:
                    _, snap_copy = ref_snapshots[node_id]
                    try:
                        val_cleared = len(val) == 0
                    except Exception:
                        val_cleared = False
                    if (val_cleared and bool(snap_copy.pairs)) or snap_copy.invoked_factory:
                        if not snap_copy.is_dict:
                            raise HandoffCodecError(
                                "malformed_json",
                                f"{root_path}: Object of type {snap_copy.type_name} is not JSON serializable",
                            )
                        stack.append(
                            (_FRAME_ENTER, snap_copy, depth, parent, slot, parent_height_box)
                        )
                        continue
                if node_id in completed:
                    _, norm_val, cached_height = completed[node_id]
                    if depth + cached_height > max_depth:
                        raise HandoffCodecError(
                            "malformed_json",
                            f"{root_path}: artifact nesting exceeds max depth {max_depth}",
                        )
                    parent[slot] = _copy_normalized_json(norm_val)
                    if parent_height_box is not None and cached_height + 1 > parent_height_box[0]:
                        parent_height_box[0] = cached_height + 1
                    continue
                if depth > max_depth:
                    raise HandoffCodecError(
                        "malformed_json",
                        f"{root_path}: artifact nesting exceeds max depth {max_depth}",
                    )
                try:
                    map_it = _iter_mapping_items(val, error_code="invalid_artifact")
                except HandoffCodecError:
                    raise
                except (RecursionError, TypeError, ValueError, OverflowError, LookupError) as exc:
                    raise HandoffCodecError("malformed_json", f"{root_path}: {exc}") from exc
                child_out = {}
                parent[slot] = child_out
                my_height_box = [0]
                active[node_id] = val
                map_custom = not _is_non_mutating_map(val)
                stack.append(
                    (
                        _FRAME_MAP_NEXT,
                        node_id,
                        val,
                        map_custom,
                        child_out,
                        map_it,
                        set(),
                        parent,
                        slot,
                        depth,
                        my_height_box,
                        parent_height_box,
                    )
                )
            else:
                raise HandoffCodecError(
                    "malformed_json",
                    f"{root_path}: Object of type {type(val).__name__} is not JSON serializable",
                )
    except HandoffCodecError:
        if recorded_iters is not None:
            for rem in stack:
                if rem[0] == _FRAME_SEQ_NEXT:
                    _, r_id, r_orig, _, r_custom, r_buf, *_ = rem
                    if r_custom and r_buf and r_id not in recorded_iters:
                        recorded_iters[r_id] = (r_orig, list(r_buf))
        raise

    return root_out


def _validate_hybrid_fields(
    *,
    handoff_type: Any,
    packed_header: Any,
    salient_spans: Any = (),
    artifact_refs: Any = (),
    max_spans: int = _DEFAULT_HYBRID_MAX_SPANS,
    max_span_bytes: int = _DEFAULT_HYBRID_MAX_SPAN_BYTES,
    _outer_active: Optional[Dict[int, Any]] = None,
    _pack_recording: Optional[_PackRecording] = None,
) -> Tuple[Tuple[str, ...], Tuple[Dict[str, Any], ...]]:
    """Validate canonical HybridPak fields and return normalized verbatim tuples.

    Shared single source of truth used by ``HybridPak``, ``HybridPakMapping``,
    and ``pak_from_hybrid_dict``. Never truncates or coerces invalid inputs.
    """
    if isinstance(max_spans, bool) or not isinstance(max_spans, int) or max_spans < 0:
        raise HandoffCodecError("invalid_bounds", "max_spans must be a non-negative integer")
    if (
        isinstance(max_span_bytes, bool)
        or not isinstance(max_span_bytes, int)
        or max_span_bytes < 0
    ):
        raise HandoffCodecError("invalid_bounds", "max_span_bytes must be a non-negative integer")
    clean_type = _normalize_str_field(
        handoff_type, code="invalid_handoff_type", label="type", require_non_empty=True
    )
    clean_header = _normalize_str_field(
        packed_header, code="invalid_header", label="header", require_non_empty=False
    )

    if not _is_non_string_sequence(salient_spans):
        raise HandoffCodecError(
            "invalid_spans",
            f"spans must be a sequence of strings, got {type(salient_spans).__name__}",
        )
    recorded_iters = _pack_recording.iters if _pack_recording is not None else None
    ref_snapshots = _pack_recording.ref_snapshots if _pack_recording is not None else None
    pack_completed = _pack_recording.completed if _pack_recording is not None else None
    encoded_spans: List[Tuple[str, int]] = []
    if recorded_iters is not None and id(salient_spans) in recorded_iters:
        span_iter: Any = recorded_iters[id(salient_spans)][1]
    elif pack_completed is not None and id(salient_spans) in pack_completed:
        span_iter = pack_completed[id(salient_spans)][1]
    else:
        span_iter = salient_spans
    try:
        for idx, span in enumerate(span_iter):
            if not isinstance(span, str):
                raise HandoffCodecError(
                    "invalid_span",
                    f"spans[{idx}] must be a string, got {type(span).__name__}",
                )
            clean_span = str.__str__(span) if type(span) is not str else span
            try:
                byte_len = len(clean_span.encode("utf-8"))
            except UnicodeEncodeError as exc:
                raise HandoffCodecError(
                    "invalid_span", f"spans[{idx}] is not valid UTF-8: {exc}"
                ) from exc
            if len(encoded_spans) >= max_spans:
                raise HandoffCodecError("too_many_spans", f"max {max_spans} salient spans allowed")
            encoded_spans.append((clean_span, byte_len))
    except HandoffCodecError:
        raise
    except (RecursionError, TypeError, ValueError, OverflowError, LookupError) as exc:
        raise HandoffCodecError("malformed_json", str(exc)) from exc

    for idx, (_span, byte_len) in enumerate(encoded_spans):
        if byte_len > max_span_bytes:
            raise HandoffCodecError(
                "span_too_large",
                f"spans[{idx}] exceeds {max_span_bytes} UTF-8 bytes ({byte_len} bytes)",
            )

    if not _is_non_string_sequence(artifact_refs):
        raise HandoffCodecError(
            "invalid_artifacts",
            f"artifacts must be a sequence of mappings, got {type(artifact_refs).__name__}",
        )
    spans_list = [s for s, _ in encoded_spans]
    validated_artifacts: List[Dict[str, Any]] = []
    shared_completed: Dict[int, Tuple[Any, Any, int]] = (
        dict(_pack_recording.completed) if _pack_recording is not None else {}
    )
    local_recorded_iters: Dict[int, Tuple[Any, List[Any]]] = (
        dict(recorded_iters) if recorded_iters is not None else {}
    )
    if isinstance(salient_spans, (list, tuple)) and not _is_non_mutating_seq(salient_spans):
        local_recorded_iters.setdefault(id(salient_spans), (salient_spans, list(spans_list)))
    outer_active: Dict[int, Any] = dict(_outer_active) if _outer_active else {}
    if isinstance(artifact_refs, (list, tuple)) and artifact_refs is not salient_spans:
        outer_active[id(artifact_refs)] = artifact_refs
    if artifact_refs is salient_spans:
        artifact_iter: Any = spans_list
    elif id(artifact_refs) in local_recorded_iters:
        artifact_iter = local_recorded_iters[id(artifact_refs)][1]
    else:
        artifact_iter = artifact_refs
    art_is_custom = not _is_non_mutating_seq(artifact_iter)
    try:
        for idx, artifact in enumerate(artifact_iter):
            if art_is_custom and idx > 0:
                shared_completed.clear()
            validated_artifacts.append(
                _normalize_artifact_entry(
                    artifact,
                    f"artifacts[{idx}]",
                    completed=shared_completed,
                    outer_active=outer_active,
                    recorded_iters=local_recorded_iters,
                    ref_snapshots=ref_snapshots,
                )
            )
    except HandoffCodecError:
        raise
    except (RecursionError, TypeError, ValueError, OverflowError, LookupError) as exc:
        raise HandoffCodecError("malformed_json", str(exc)) from exc

    canonical_json(
        {
            "type": clean_type,
            "header": clean_header,
            "spans": spans_list,
            "artifacts": validated_artifacts,
        }
    )
    return tuple(spans_list), tuple(validated_artifacts)


def _validate_hybrid_dict(
    hybrid_data: Any,
    *,
    max_spans: int = _DEFAULT_HYBRID_MAX_SPANS,
    max_span_bytes: int = _DEFAULT_HYBRID_MAX_SPAN_BYTES,
) -> Tuple[str, str, Tuple[str, ...], Tuple[Dict[str, Any], ...]]:
    """Validate a serialized ``HybridPak.to_dict()`` mapping against canonical bounds.

    Requires ``type``, ``header``, and ``spans`` keys; ``artifacts`` is optional
    (defaults to empty when omitted, rejected if present and malformed).
    """
    if not isinstance(hybrid_data, Mapping):
        raise HandoffCodecError(
            "invalid_hybrid_pak",
            f"hybrid_data must be a mapping, got {type(hybrid_data).__name__}",
        )
    fields: Dict[Any, Any] = {}
    is_custom_map = type(hybrid_data) is not dict
    outer_map_mutating = (
        not _is_non_mutating_map(hybrid_data) and type(hybrid_data) is not MappingProxyType
    )
    span_cap = (
        max_spans + 1
        if (not isinstance(max_spans, bool) and isinstance(max_spans, int) and max_spans >= 0)
        else 1
    )
    valid_span_bytes = (
        max_span_bytes
        if (
            not isinstance(max_span_bytes, bool)
            and isinstance(max_span_bytes, int)
            and max_span_bytes >= 0
        )
        else None
    )
    dict_recording = _PackRecording(active=False) if is_custom_map else None
    pre_spans_err: Optional[HandoffCodecError] = None
    pre_spans_invalid = False
    pre_spans_val: Optional[List[Any]] = None
    pre_artifacts_err: Optional[HandoffCodecError] = None
    pre_artifacts_val: Optional[List[Dict[str, Any]]] = None
    try:
        outer_it = _iter_mapping_items(hybrid_data, error_code="invalid_hybrid_pak")
        while True:
            try:
                pair = next(outer_it)
            except StopIteration:
                break
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise HandoffCodecError("malformed_json", "hybrid_data: invalid mapping item")
            raw_key, raw_val = pair
            key = str.__str__(raw_key) if isinstance(raw_key, str) else raw_key
            if key in fields:
                raise HandoffCodecError("invalid_hybrid_pak", f"duplicate field {key!r}")
            if is_custom_map and dict_recording is not None:
                if key in ("type", "header") and isinstance(raw_val, str):
                    raw_val = str.__str__(raw_val) if type(raw_val) is not str else raw_val
                elif key == "spans":
                    if not _is_non_string_sequence(raw_val):
                        pre_spans_invalid = True
                        fields[key] = raw_val
                        continue
                    raw_is_custom = not _is_non_mutating_seq(raw_val)
                    if (
                        not outer_map_mutating
                        and raw_is_custom
                        and (
                            id(raw_val) in dict_recording.iters
                            or id(raw_val) in dict_recording.completed
                        )
                    ):
                        fields[key] = raw_val
                        continue
                    captured_spans: List[Any] = []
                    try:
                        for span in raw_val:
                            if not isinstance(span, str):
                                captured_spans.append(span)
                                pre_spans_invalid = True
                                break
                            clean_s = str.__str__(span) if type(span) is not str else span
                            try:
                                encoded_s = clean_s.encode("utf-8")
                            except UnicodeEncodeError:
                                captured_spans.append(clean_s)
                                pre_spans_invalid = True
                                break
                            captured_spans.append(clean_s)
                            if len(captured_spans) >= span_cap:
                                pre_spans_invalid = True
                                break
                            if valid_span_bytes is not None and len(encoded_s) > valid_span_bytes:
                                pre_spans_invalid = True
                    except HandoffCodecError as exc:
                        pre_spans_err = exc
                        pre_spans_invalid = True
                    except (
                        RecursionError,
                        TypeError,
                        ValueError,
                        OverflowError,
                        LookupError,
                    ) as exc:
                        pre_spans_err = HandoffCodecError("malformed_json", str(exc))
                        pre_spans_invalid = True
                    pre_spans_val = captured_spans
                    if not outer_map_mutating and raw_is_custom:
                        dict_recording.iters[id(raw_val)] = (raw_val, captured_spans)
                elif key == "artifacts" and _is_non_string_sequence(raw_val):
                    if pre_spans_invalid or pre_spans_err is not None:
                        fields[key] = raw_val
                        continue
                    raw_is_custom = not _is_non_mutating_seq(raw_val)
                    if (
                        not outer_map_mutating
                        and raw_is_custom
                        and "spans" in fields
                        and raw_val is fields["spans"]
                    ):
                        fields[key] = raw_val
                        continue
                    outer_act: Dict[int, Any] = {id(hybrid_data): hybrid_data}
                    if isinstance(raw_val, (list, tuple)):
                        outer_act[id(raw_val)] = raw_val
                    arts_out: List[Dict[str, Any]] = []
                    raw_art_items: List[Any] = []
                    try:
                        raw_it = iter(raw_val)
                        a_idx = 0
                        while True:
                            try:
                                art = next(raw_it)
                            except StopIteration:
                                break
                            if raw_is_custom and a_idx > 0:
                                dict_recording.completed.clear()
                            raw_art_items.append(art)
                            try:
                                arts_out.append(
                                    _normalize_artifact_entry(
                                        art,
                                        f"artifacts[{a_idx}]",
                                        completed=dict_recording.completed,
                                        outer_active=outer_act,
                                        recorded_iters=dict_recording.iters,
                                    )
                                )
                            except HandoffCodecError as art_exc:
                                if (
                                    not outer_map_mutating
                                    and "spans" not in fields
                                    and raw_is_custom
                                    and isinstance(art, str)
                                ):
                                    while len(raw_art_items) < span_cap:
                                        try:
                                            nxt = next(raw_it)
                                        except Exception:
                                            break
                                        raw_art_items.append(nxt)
                                        if not isinstance(nxt, str):
                                            break
                                raise art_exc
                            a_idx += 1
                        pre_artifacts_val = arts_out
                    except HandoffCodecError as exc:
                        pre_artifacts_err = exc
                    except (
                        RecursionError,
                        TypeError,
                        ValueError,
                        OverflowError,
                        LookupError,
                    ) as exc:
                        pre_artifacts_err = HandoffCodecError("malformed_json", str(exc))
                    if not outer_map_mutating and raw_is_custom:
                        dict_recording.iters[id(raw_val)] = (raw_val, raw_art_items)
            fields[key] = raw_val
    except HandoffCodecError:
        raise
    except (RecursionError, TypeError, ValueError, OverflowError, LookupError) as exc:
        raise HandoffCodecError("malformed_json", str(exc)) from exc

    for required in ("type", "header", "spans"):
        if required not in fields:
            raise HandoffCodecError("missing_field", f"missing required field {required!r}")
    handoff_type = _normalize_str_field(
        fields["type"], code="invalid_handoff_type", label="type", require_non_empty=True
    )
    packed_header = _normalize_str_field(
        fields["header"], code="invalid_header", label="header", require_non_empty=False
    )
    raw_spans = pre_spans_val if pre_spans_val is not None else fields["spans"]
    raw_artifacts = fields["artifacts"] if "artifacts" in fields else ()
    if pre_spans_err is not None:
        if isinstance(max_spans, bool) or not isinstance(max_spans, int) or max_spans < 0:
            raise HandoffCodecError("invalid_bounds", "max_spans must be a non-negative integer")
        if (
            isinstance(max_span_bytes, bool)
            or not isinstance(max_span_bytes, int)
            or max_span_bytes < 0
        ):
            raise HandoffCodecError(
                "invalid_bounds", "max_span_bytes must be a non-negative integer"
            )
        raise pre_spans_err
    if pre_artifacts_val is not None:
        raw_artifacts = pre_artifacts_val
    elif pre_artifacts_err is not None:
        # Validate spans/bounds first so span errors keep precedence over artifact errors.
        _validate_hybrid_fields(
            handoff_type=handoff_type,
            packed_header=packed_header,
            salient_spans=raw_spans,
            artifact_refs=(),
            max_spans=max_spans,
            max_span_bytes=max_span_bytes,
            _outer_active={id(hybrid_data): hybrid_data},
            _pack_recording=dict_recording,
        )
        raise pre_artifacts_err
    spans, artifacts = _validate_hybrid_fields(
        handoff_type=handoff_type,
        packed_header=packed_header,
        salient_spans=raw_spans,
        artifact_refs=raw_artifacts,
        max_spans=max_spans,
        max_span_bytes=max_span_bytes,
        _outer_active={id(hybrid_data): hybrid_data},
        _pack_recording=dict_recording,
    )
    return handoff_type, packed_header, spans, artifacts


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
            max_spans=self.max_spans,
            max_span_bytes=self.max_span_bytes,
        )
        object.__setattr__(self, "handoff_type", clean_type)
        object.__setattr__(self, "packed_header", clean_header)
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
        clean_type = _normalize_str_field(
            handoff_type, code="invalid_handoff_type", label="type", require_non_empty=True
        )
        recording = _PackRecording(active=True, artifact_refs_obj=artifact_refs)
        token = _PACK_RECORDING.set(recording)
        try:
            header = codebook.pack(clean_type, fields, refs)
        finally:
            recording.active = False
            _PACK_RECORDING.reset(token)
        spans, artifacts = _validate_hybrid_fields(
            handoff_type=clean_type,
            packed_header=header,
            salient_spans=salient_spans,
            artifact_refs=artifact_refs,
            max_spans=max_spans,
            max_span_bytes=max_span_bytes,
            _pack_recording=recording,
        )
        return cls(
            handoff_type=clean_type,
            packed_header=header,
            salient_spans=spans,
            artifact_refs=artifacts,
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

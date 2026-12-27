# SPDX-License-Identifier: Apache-2.0
"""SDK options for the HTTP route. A profile without either key predates this policy."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Iterator, Mapping

from tokenpak.core.route_plan import Transform

#: Versioned config marker written to newly initialized profiles.
#: Profiles with ``sdk_policy_version >= 2`` default both SDK transforms off.
SDK_POLICY_VERSION = 2

_LEGACY_NOTICE = (
    "SDK request fidelity: legacy unmigrated profile active — SDK tool ordering and "
    "cache markers retain pre-v2 defaults. To opt into byte-preserving defaults now, set "
    "features.sdk_policy_version: 2 (or features.sdk_tool_ordering: false and "
    "features.sdk_cache_markers: false, or sdk.tool_ordering / sdk.cache_markers). "
    "Any future default cutoff will be announced separately and scheduled away from 2027-01-12."
)


@dataclass(frozen=True)
class SdkTransforms:
    # None retains the previous executor. False removes the grant entirely.
    tool_ordering: bool | None = None
    cache_markers: bool | None = None

    def restrict(self, allowed: frozenset[Transform]) -> frozenset[Transform]:
        if self.tool_ordering is False:
            allowed = allowed.difference({Transform.TOOL_SCHEMA_NORMALIZE})
        if self.cache_markers is False:
            allowed = allowed.difference({Transform.CACHE_MARKERS})
        return allowed


def _enabled(value: object) -> bool:
    return (
        value is True
        or isinstance(value, str)
        and value.strip().lower() in ("true", "1", "on", "yes")
    )


def _parse_policy_version_state(raw: object) -> tuple[int, bool]:
    """Return ``(version, is_invalid)`` for an explicitly supplied policy version.

    Strict integers ``>= 1`` (or bounded ASCII decimal strings representing an
    integer ``>= 1``) are valid. Booleans, floats (including ``2.0``), ``None``,
    zero/negative numbers, and non-decimal strings are flagged ``is_invalid=True``
    so callers fail closed to v2/non-legacy instead of reverting to legacy mutations.
    """
    if isinstance(raw, bool) or isinstance(raw, float) or raw is None:
        return 0, True
    if isinstance(raw, int):
        return (raw, False) if raw >= 1 else (0, True)
    if isinstance(raw, str):
        text = raw.strip()
        if text and len(text) <= 16 and text.isascii() and text.isdecimal():
            try:
                val = int(text)
                return (val, False) if val >= 1 else (0, True)
            except ValueError:
                return 0, True
    return 0, True


def _resolve_policy_version(cfg: Mapping[str, object]) -> tuple[int, bool, bool]:
    """Return ``(version, is_present, is_invalid)`` with canonical ``features.*`` precedence.

    If either explicit policy-version key is malformed (e.g. ``null``, bool,
    float like ``2.0``, non-positive int, or non-decimal string), flag
    ``is_invalid=True`` so callers fail closed safely.
    """
    raw_features = cfg.get("features", {})
    raw_sdk = cfg.get("sdk", {})
    if not isinstance(raw_features, Mapping) or not isinstance(raw_sdk, Mapping):
        return 0, True, True
    f_present = "sdk_policy_version" in raw_features
    s_present = "policy_version" in raw_sdk
    if f_present:
        ver, invalid = _parse_policy_version_state(raw_features["sdk_policy_version"])
        if invalid:
            return 0, True, True
        if s_present:
            _, s_invalid = _parse_policy_version_state(raw_sdk["policy_version"])
            if s_invalid:
                return 0, True, True
        return ver, True, False
    if s_present:
        ver, invalid = _parse_policy_version_state(raw_sdk["policy_version"])
        return ver, True, invalid
    return 0, False, False


def _explicit_env(var: str) -> bool:
    """Return True only when *var* was explicitly set in the user environment (not published by a preset)."""
    if var not in os.environ:
        return False
    from .config import setting_origin

    return setting_origin(var) == "env"


def is_legacy_profile(cfg: Mapping[str, object] | None = None) -> bool:
    """Return True when the active configuration uses pre-v2 legacy SDK defaults."""
    from tokenpak.core.config_loader import config_load_error, load_config

    if cfg is None:
        try:
            cfg = load_config()
            if config_load_error():
                return False
        except Exception:
            return False
    if not isinstance(cfg, Mapping):
        return False
    raw_features = cfg.get("features", {})
    raw_sdk = cfg.get("sdk", {})
    if not isinstance(raw_features, Mapping) or not isinstance(raw_sdk, Mapping):
        return False
    ver, present, invalid = _resolve_policy_version(cfg)
    if present and (invalid or ver >= SDK_POLICY_VERSION):
        # Fail closed on explicit invalid version or v2+ marker (never revert to legacy).
        return False
    tools = "TOKENPAK_SDK_TOOL_ORDERING"
    markers = "TOKENPAK_SDK_CACHE_MARKERS"
    if (
        _explicit_env(tools)
        or _explicit_env(markers)
        or "sdk_tool_ordering" in raw_features
        or "sdk_cache_markers" in raw_features
        or "tool_ordering" in raw_sdk
        or "cache_markers" in raw_sdk
    ):
        return False
    return True


def legacy_profile_notice(cfg: Mapping[str, object] | None = None) -> str | None:
    """Return a prominent notice for unmigrated legacy SDK profiles, else None."""
    return _LEGACY_NOTICE if is_legacy_profile(cfg) else None


def configured(route: str) -> SdkTransforms:
    # HTTP's _classify_route calls the ordinary SDK path "tokenpak". The
    # X-TokenPak-Client header is telemetry only and cannot enable mutations.
    if route not in ("tokenpak", "sdk"):
        return SdkTransforms()
    from tokenpak.core.config_loader import config_load_error, load_config

    try:
        cfg = load_config()
        if config_load_error() or not isinstance(cfg, Mapping):
            return SdkTransforms(False, False)
        raw_features = cfg.get("features", {})
        raw_sdk = cfg.get("sdk", {})
    except Exception:
        return SdkTransforms(False, False)
    if not isinstance(raw_features, Mapping) or not isinstance(raw_sdk, Mapping):
        return SdkTransforms(False, False)

    features, sdk = raw_features, raw_sdk
    ver, ver_present, ver_invalid = _resolve_policy_version(cfg)
    if ver_present and ver_invalid:
        # Explicit malformed policy_version fails closed (no legacy mutations).
        return SdkTransforms(False, False)
    v2 = ver >= SDK_POLICY_VERSION

    tools = "TOKENPAK_SDK_TOOL_ORDERING"
    markers = "TOKENPAK_SDK_CACHE_MARKERS"
    old_markers = "TOKENPAK_STABLE_CACHE_CONTROL_AUTO"
    tools_env = _explicit_env(tools)
    markers_env = _explicit_env(markers)
    old_markers_env = _explicit_env(old_markers)
    explicit = (
        v2
        or tools_env
        or markers_env
        or "sdk_tool_ordering" in features
        or "sdk_cache_markers" in features
        or "tool_ordering" in sdk
        or "cache_markers" in sdk
    )

    # Canonical precedence: explicit env > canonical `features.sdk_*` > legacy `sdk.*` alias.
    if tools_env:
        order: bool | None = _enabled(os.environ[tools])
    elif "sdk_tool_ordering" in features:
        order = _enabled(features["sdk_tool_ordering"])
    elif "tool_ordering" in sdk:
        order = _enabled(sdk["tool_ordering"])
    else:
        order = False if explicit else None

    # Presets can publish defaults into os.environ; setting_origin == "env" ensures
    # only explicit user environment variables override a profile.
    if markers_env:
        cache: bool | None = _enabled(os.environ[markers])
    elif old_markers_env:
        cache = None if _enabled(os.environ[old_markers]) else False
    elif "sdk_cache_markers" in features:
        cache = _enabled(features["sdk_cache_markers"])
    elif "cache_markers" in sdk:
        cache = _enabled(sdk["cache_markers"])
    elif "stable_cache_control_auto" in features:
        cache = None if _enabled(features["stable_cache_control_auto"]) else False
    else:
        cache = False if explicit else None
    return SdkTransforms(order, cache)


def _unique(pairs: list[tuple[str, object]]) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("ambiguous JSON object")
    return value


def _invalid(value: str) -> None:
    raise ValueError("invalid JSON constant")


_DECODER = json.JSONDecoder(object_pairs_hook=_unique, parse_constant=_invalid)


def _items(text: str, start: int) -> Iterator[tuple[str, int, int, object]]:
    """Yield raw value boundaries for one previously validated object or array."""
    fields = text[start] == "{"
    pos = start + 1
    while True:
        while text[pos] in " \t\r\n,":
            pos += 1
        if text[pos] in "]}":
            return
        key = ""
        if fields:
            key, pos = _DECODER.raw_decode(text, pos)
            while text[pos] in " \t\r\n:":
                pos += 1
        value, end = _DECODER.raw_decode(text, pos)
        yield key, pos, end, value
        pos = end


def _request(body: bytes) -> tuple[str, dict, int]:
    text = body.decode("utf-8")
    data = _DECODER.decode(text)
    if not isinstance(data, dict):
        raise ValueError("not an SDK object")
    return text, data, text.index("{")


def normalize(body: bytes, policy: SdkTransforms) -> tuple[bytes, bool]:
    """Return bytes and the legacy registry history flag, never a proxy for a byte change."""
    if policy.tool_ordering is not None:
        return (order_tools(body) if policy.tool_ordering else body), False
    from .tool_schema_registry import get_registry

    return get_registry().normalize_request(body)


def order_tools(body: bytes) -> bytes:
    """Move whole definitions only. A client cache breakpoint pins their order."""
    try:
        text, data, root = _request(body)
        tools = data.get("tools")
        if not isinstance(tools, list) or len(tools) < 2:
            return body
        names = []
        for tool in tools:
            if not isinstance(tool, dict) or "cache_control" in tool:
                return body
            name = tool.get("name")
            if (
                name is None
                and tool.get("type") == "function"
                and isinstance(tool.get("function"), dict)
            ):
                name = tool["function"].get("name")
            if not isinstance(name, str) or not name:
                return body
            names.append(name)
        if len(names) != len(set(names)) or names == sorted(names):
            return body
        start = next(pos for key, pos, _, _ in _items(text, root) if key == "tools")
        spans = list(_items(text, start))
        ordered = sorted(range(len(names)), key=names.__getitem__)
        pieces = []
        last = 0
        for (_, pos, end, _), index in zip(spans, ordered):
            _, begin, stop, _ = spans[index]
            pieces.extend((text[last:pos], text[begin:stop]))
            last = end
        return ("".join(pieces) + text[last:]).encode()
    except (ValueError, RecursionError):
        return body


def _has_marker(value: object) -> bool:
    if isinstance(value, dict):
        return "cache_control" in value or any(_has_marker(v) for v in value.values())
    return isinstance(value, list) and any(_has_marker(v) for v in value)


def mark_cache(body: bytes, *, exclude_last_system: bool = False) -> bytes:
    """Mark the final system text and tool, preserving client-managed caching and all turns.

    When *exclude_last_system* is True (e.g., vault injection appended a volatile
    trailing system block), anchor the cache marker on the preceding stable
    system text block instead of the volatile vault block.
    """
    from .prompt_builder import _cache_control_dict

    try:
        text, data, root = _request(body)
        if _has_marker(data):
            return body
        marker = ',"cache_control":' + json.dumps(_cache_control_dict(), separators=(",", ":"))
        edits = []
        for key, pos, end, value in _items(text, root):
            if key == "system" and isinstance(value, str) and value.strip():
                if exclude_last_system:
                    continue
                block = '[{"type":"text","text":' + text[pos:end] + marker + "}]"
                edits.append((pos, end, block))
            elif key == "system" and isinstance(value, list) and value:
                if exclude_last_system:
                    if len(value) < 2:
                        continue
                    target_idx = len(value) - 2
                else:
                    target_idx = len(value) - 1
                target = value[target_idx]
                if not isinstance(target, dict) or not target or target.get("type") != "text":
                    continue
                _, _, stop, _ = list(_items(text, pos))[target_idx]
                edits.append((stop - 1, stop - 1, marker))
            elif key == "tools" and isinstance(value, list) and value:
                last = value[-1]
                if not isinstance(last, dict) or not last:
                    continue
                _, _, stop, _ = list(_items(text, pos))[-1]
                edits.append((stop - 1, stop - 1, marker))
        for begin, stop, addition in reversed(edits):
            text = text[:begin] + addition + text[stop:]
        return text.encode() if edits else body
    except (ValueError, RecursionError):
        return body

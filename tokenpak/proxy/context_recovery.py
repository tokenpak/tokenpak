"""Local, explicitly enabled storage and bounded retrieval for context views."""

from __future__ import annotations

import json
import re
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

from tokenpak.ica.ctx import ContextStore
from tokenpak.services.optimization.verified_context import digest, parse_json, view

_LIMIT = 6_100_000


def _scope(scope: dict[str, str]) -> str:
    if set(scope) != {"session", "workspace", "revision", "recipient"} or any(
        not isinstance(v, str) or v != v.strip() or not v or v == "*" or len(v) > 256
        for v in scope.values()
    ):
        raise ValueError("invalid scope")
    return digest(json.dumps(scope, sort_keys=True))


def remember(path: Path, scope: dict[str, str], source: str, *, ttl: int = 3600) -> str:
    """Store a scoped snapshot. The recipient and expiry are part of its digest."""
    identity = _scope(scope)
    if type(ttl) is not int or not 1 <= ttl <= 86400:
        raise ValueError("invalid TTL")
    now = time.time()
    data = json.dumps(
        {"profile": "context-view-v1", "scope": scope, "expires": now + ttl, "body": source},
        ensure_ascii=False,
    ).encode()
    entry = ContextStore(path).put(
        data,
        writer=identity,
        recipients=[scope["recipient"]],
        kind="context-view",
        ttl_s=ttl,
        max_object_bytes=_LIMIT,
        now=now,
    )
    return "ctx://" + entry.sha256


def recall(
    path: Path,
    scope: dict[str, str],
    ref: str,
    *,
    lines: str | None = None,
    match: str | None = None,
    pointer: str | None = None,
    contract: dict[str, Any] | None = None,
    limit: int = 16384,
) -> dict[str, Any]:
    """Never expand more than the requested records. Refuse rather than truncate."""
    _scope(scope)
    if not path.is_file() or not re.fullmatch(r"ctx://[a-f0-9]{64}", ref):
        raise ValueError("missing store or reference")
    if (
        type(limit) is not int
        or not 1 <= limit <= 65536
        or sum(x is not None for x in (lines, match, pointer, contract)) != 1
    ):
        raise ValueError("choose one bounded selector")
    raw = ContextStore(path).resolve_chunk(ref[6:], recipient=scope["recipient"], max_bytes=_LIMIT)
    entry = parse_json(raw.decode())
    if (
        entry["profile"] != "context-view-v1"
        or entry["scope"] != scope
        or entry["expires"] <= time.time()
    ):
        raise ValueError("invalid snapshot")
    source = entry["body"]
    if pointer is not None:
        if not pointer.startswith("/") or re.search("~(?![01])", pointer):
            raise ValueError("invalid pointer")
        value = parse_json(source)
        for segment in pointer[1:].split("/"):
            key = segment.replace("~1", "/").replace("~0", "~")
            if isinstance(value, dict) and key in value:
                value = value[key]
            elif (
                isinstance(value, list)
                and re.fullmatch(r"0|[1-9][0-9]*", key)
                and int(key) < len(value)
            ):
                value = value[int(key)]
            else:
                raise ValueError("missing value")
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    elif contract is not None:
        body = view(source, mode="select", contract=contract)["body"]
    else:
        items = source.splitlines()
        if lines is not None:
            if not re.fullmatch(r"[1-9]\d*:[1-9]\d*", lines):
                raise ValueError("invalid range")
            lo, hi = map(int, lines.split(":"))
            if not 1 <= lo <= hi <= len(items):
                raise ValueError("invalid line range")
            subset = [[j, items[j - 1]] for j in range(lo, hi + 1)]
        elif match and match.strip():
            subset = [[j, line] for j, line in enumerate(items, 1) if match in line]
        else:
            raise ValueError("empty match")
        if not subset:
            raise ValueError("no matching lines")
        body = json.dumps(subset, ensure_ascii=False, separators=(",", ":"))
    size = len(body.encode())
    if size > limit:
        raise ValueError("result exceeds limit")
    return dict(status="recovered", scope="partial", sha256=digest(source), bytes=size, body=body)


def cache_guard(
    source: str,
    result: dict[str, Any],
    *,
    cached_tokens: int,
    read_weight: float,
    overhead_tokens: int = 0,
    downstream_cached_tokens: int = 0,
    recovery_tokens: int = 0,
    recovery_probability: float | None = None,
    minimum_savings: int = 0,
    require_recovery_margin: bool = False,
) -> dict[str, Any]:
    """Compare keeping a cached prefix against a cold transformed body."""
    if (
        result["mode"] != "auto"
        or result["unit"] != "tokens"
        or result["sha256"] != digest(source)
        or type(cached_tokens) is not int
        or not 0 <= cached_tokens <= result["before"]
        or any(
            type(n) is not int or not 0 <= n <= 10**9
            for n in (overhead_tokens, downstream_cached_tokens, recovery_tokens, minimum_savings)
        )
        or type(require_recovery_margin) is not bool
        or (recovery_probability is None and recovery_tokens > 0)
        or (
            recovery_probability is not None
            and (
                type(recovery_probability) not in (float, int)
                or not 0 <= recovery_probability <= 1
                or (recovery_probability > 0 and not recovery_tokens)
            )
        )
        or type(read_weight) not in (float, int)
        or not 0 <= read_weight <= 1
    ):
        raise ValueError("invalid cache assumptions")
    discount = 1 - Fraction(str(read_weight))
    keep = result["before"] - cached_tokens * discount
    downstream = downstream_cached_tokens * discount
    base = result["after"] + overhead_tokens + downstream
    expected = base + recovery_tokens * Fraction(str(recovery_probability or 0))
    worst = base + recovery_tokens
    change = worst if require_recovery_margin else expected
    saving = keep - change
    if result["method"] == "original":
        reason = "no_smaller_encoding"
    elif result["after"] + overhead_tokens >= keep:
        reason = "prefix_cheaper_or_equal"
    elif base >= keep:
        reason = "downstream_cache_loss"
    elif saving <= 0:
        reason = "recovery_cost"
    elif saving < minimum_savings:
        reason = "below_minimum_savings"
    else:
        reason = "rewrite_saves"
    preserve = reason != "rewrite_saves"
    decision = {
        **result,
        "preserve_prefix": preserve,
        "cache_decision": {
            "reason": reason,
            "candidate": result["method"],
            "candidate_tokens": result["after"],
            "lost_cache_discount": float(downstream),
            "expected_recovery": float(expected - base),
            "full_recovery_savings": float(keep - worst),
            "expected_savings": float(keep - expected),
            "selected_savings": 0 if preserve else float(saving),
            "basis": "full_recovery" if require_recovery_margin else "expected",
        },
        "projected_fresh_equivalents": {"original": float(keep), "rewrite": float(change)},
    }
    if preserve:
        decision.update(method="original", body=source, after=result["before"], smaller=False)
    return decision

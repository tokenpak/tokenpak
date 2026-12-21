#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Naming-conformance gate for retired and conflicting project/registry names.

Prevents regressions back to retired or third-party-conflicting identifiers:
  - Tier 1 (already scrubbed): ICA, CTP/CTPError, HybridPack, PulseGuard,
    PLAN-CTX-1, Flight Recorder, MultiPak, PAKPlan, tokenpak-pro,
    "universal content compiler", and "packs every AI request before it ships".
  - Tier 2 (pending canonical migration ratchet): Spend Guard -> TokenPakGuard
    and TIP -> TokenPak Protocol (TPK-1.0).

The baseline JSON at ``scripts/release_gate/naming_baseline.json`` is
monotonically shrinking: no PR may add a new file or increase the match count
for any governed rule. Removing occurrences shrinks the baseline until only
explicit compatibility shims remain.

Usage:
    python scripts/release_gate/naming_conformance.py
    python scripts/release_gate/naming_conformance.py --write-baseline
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASELINE = Path(__file__).resolve().with_name("naming_baseline.json")


@dataclass(frozen=True)
class NamingRule:
    """One governed retired/conflicting naming rule."""

    rule_id: str
    tier: str  # "scrubbed" | "migrating"
    pattern: re.Pattern[str]
    replacement: str


RULES: tuple[NamingRule, ...] = (
    # Tier 1 — Already scrubbed conflicting/retired names.
    NamingRule(
        rule_id="ica_module_or_cli",
        tier="scrubbed",
        pattern=re.compile(r"\b(?:tokenpak\.ica|tokenpak\s+ica)\b"),
        replacement="tokenpak.context / tokenpak context",
    ),
    NamingRule(
        rule_id="pulse_guard",
        tier="scrubbed",
        pattern=re.compile(r"\bPulseGuard\b"),
        replacement="EnvelopeGuard",
    ),
    NamingRule(
        rule_id="ctp_error",
        tier="scrubbed",
        pattern=re.compile(r"\bCTPError\b"),
        replacement="HandoffCodecError",
    ),
    NamingRule(
        rule_id="hybrid_pack",
        tier="scrubbed",
        pattern=re.compile(r"\bHybridPack\b"),
        replacement="HybridPak",
    ),
    NamingRule(
        rule_id="plan_ctx_1",
        tier="scrubbed",
        pattern=re.compile(r"\bPLAN-CTX-1\b"),
        replacement="TokenPak Context Toolkit",
    ),
    NamingRule(
        rule_id="flight_recorder",
        tier="scrubbed",
        pattern=re.compile(r"\bFlight\s+Recorder\b", re.IGNORECASE),
        replacement="Request Log / Execution Ledger",
    ),
    NamingRule(
        rule_id="universal_content_compiler",
        tier="scrubbed",
        pattern=re.compile(r"\buniversal\s+content\s+compiler\b", re.IGNORECASE),
        replacement="local logistics layer for AI context",
    ),
    NamingRule(
        rule_id="multipak_brand",
        tier="scrubbed",
        pattern=re.compile(r"\bMultiPak\b"),
        replacement="PakRecall",
    ),
    NamingRule(
        rule_id="pakplan_brand",
        tier="scrubbed",
        pattern=re.compile(r"\b(?:PAKPlan|tokenpak\s+pakplan)\b"),
        replacement="tokenpak pak plan",
    ),
    NamingRule(
        rule_id="tokenpak_pro_pkg",
        tier="scrubbed",
        pattern=re.compile(r"\btokenpak-pro\b"),
        replacement="tokenpak-paid",
    ),
    NamingRule(
        rule_id="packs_every_request",
        tier="scrubbed",
        pattern=re.compile(
            r"\bpacks\s+every\s+(?:AI\s+)?request\s+before\s+it\s+ships\b",
            re.IGNORECASE,
        ),
        replacement="selectively packs context while preserving fidelity and cache economics",
    ),
    # Tier 2 — Pending canonical re-land ratchet (monotonically shrinking).
    NamingRule(
        rule_id="spend_guard",
        tier="migrating",
        pattern=re.compile(r"\b(?:Spend\s+Guard|tokenpak\.proxy\.spend_guard)\b"),
        replacement="TokenPakGuard / tokenpak.proxy.tokenpak_guard",
    ),
    NamingRule(
        rule_id="tip_protocol",
        tier="migrating",
        pattern=re.compile(r"\b(?:tokenpak\.tip|tokenpak\s+tip|TIP-1\.[0-9x]+)\b|\[TIP:"),
        replacement="TokenPak Protocol (TPK-1.0) / tokenpak.protocol / [TPK:",
    ),
)

_SCANNED_EXACT: frozenset[str] = frozenset({"README.md", "pyproject.toml"})
_SCANNED_PREFIXES: tuple[str, ...] = ("tokenpak/", "docs/", "schemas/")
_EXCLUDED_EXACT: frozenset[str] = frozenset(
    {
        "scripts/release_gate/naming_conformance.py",
        "scripts/release_gate/naming_baseline.json",
        "tests/release_gate/test_naming_conformance.py",
    }
)
_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "docs/release-log/",
    "tokenpak/tests/",
    "tokenpak/_snapshots/",
)
# Explicit, audited compatibility-shim prefixes allowed only for their own
# deprecated-shim rule (all other naming rules still apply to these files).
_COMPAT_SHIM_RULE_ALLOWLIST: Mapping[str, tuple[str, ...]] = {
    "spend_guard": ("tokenpak/proxy/spend_guard/",),
    "tip_protocol": (
        "tokenpak/tip/",
        "tokenpak/cli/commands/tip.py",
        "tokenpak/proxy/tokenpak_guard/tip_header.py",
        "tokenpak/proxy/spend_guard/",
    ),
}
_TEXT_SUFFIXES: frozenset[str] = frozenset(
    {
        ".py",
        ".md",
        ".txt",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".html",
        ".js",
        ".ts",
        ".sh",
        ".ps1",
        ".rst",
    }
)


def is_scanned_path(rel_path: str) -> bool:
    """Return True if *rel_path* (POSIX-normalized) is subject to naming checks."""
    norm = rel_path.replace("\\", "/")
    if norm in _EXCLUDED_EXACT:
        return False
    if any(norm.startswith(prefix) for prefix in _EXCLUDED_PREFIXES):
        return False
    if norm not in _SCANNED_EXACT and not any(norm.startswith(p) for p in _SCANNED_PREFIXES):
        return False
    return Path(norm).suffix.lower() in _TEXT_SUFFIXES


def scan_text(text: str, rules: Sequence[NamingRule] = RULES) -> dict[str, int]:
    """Count matches per rule ID in *text* (only rules with count > 0)."""
    counts: dict[str, int] = {}
    for rule in rules:
        matches = rule.pattern.findall(text)
        if matches:
            counts[rule.rule_id] = len(matches)
    return counts


def _tracked_files(repo_root: Path) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-z"],
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8", "replace")
    return sorted(rel.replace("\\", "/") for rel in out.split("\0") if rel)


def scan_repo(
    repo_root: Path = REPO_ROOT,
    rules: Sequence[NamingRule] = RULES,
    files: Sequence[str] | None = None,
) -> dict[str, dict[str, int]]:
    """Scan tracked repository files and return ``{rule_id: {rel_path: count}}``."""
    rel_paths = list(files) if files is not None else _tracked_files(repo_root)
    results: dict[str, dict[str, int]] = {rule.rule_id: {} for rule in rules}
    for rel in rel_paths:
        norm = rel.replace("\\", "/")
        if not is_scanned_path(norm):
            continue
        full = repo_root / norm
        if not full.is_file():
            continue
        try:
            text = full.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for rule_id, count in scan_text(text, rules).items():
            shim_prefixes = _COMPAT_SHIM_RULE_ALLOWLIST.get(rule_id, ())
            if any(norm.startswith(prefix) for prefix in shim_prefixes):
                continue
            results[rule_id][norm] = count
    return {
        rule_id: dict(sorted(paths.items())) for rule_id, paths in sorted(results.items()) if paths
    }


def load_baseline(baseline_path: Path = DEFAULT_BASELINE) -> dict[str, dict[str, int]]:
    """Load the shrink-only baseline mapping ``{rule_id: {rel_path: max_count}}``."""
    raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    entries = raw.get("rules", {}) if isinstance(raw, dict) else {}
    return {
        str(rule_id): {str(path): int(count) for path, count in paths.items()}
        for rule_id, paths in entries.items()
        if isinstance(paths, dict)
    }


def write_baseline(
    counts: Mapping[str, Mapping[str, int]],
    baseline_path: Path = DEFAULT_BASELINE,
) -> None:
    """Write a deterministic, sorted shrink-only baseline JSON file."""
    payload = {
        "schema_version": 1,
        "note": (
            "Monotonically shrinking baseline for naming_conformance.py. "
            "Never raise counts or add new paths; shrink entries as PR-N1/N2/N3 migrate files."
        ),
        "rules": {
            rule_id: {path: int(count) for path, count in sorted(paths.items())}
            for rule_id, paths in sorted(counts.items())
            if paths
        },
    }
    baseline_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


@dataclass(frozen=True)
class Violation:
    """One naming-regression violation exceeding the baseline."""

    rule_id: str
    path: str
    actual: int
    allowed: int
    replacement: str


def check_counts(
    actual: Mapping[str, Mapping[str, int]],
    baseline: Mapping[str, Mapping[str, int]],
    rules: Sequence[NamingRule] = RULES,
) -> list[Violation]:
    """Compare *actual* counts against *baseline* and return any regressions."""
    by_id = {rule.rule_id: rule for rule in rules}
    violations: list[Violation] = []
    for rule_id, paths in sorted(actual.items()):
        allowed_map = baseline.get(rule_id, {})
        replacement = by_id[rule_id].replacement if rule_id in by_id else ""
        for path, count in sorted(paths.items()):
            allowed = int(allowed_map.get(path, 0))
            if count > allowed:
                violations.append(
                    Violation(
                        rule_id=rule_id,
                        path=path,
                        actual=count,
                        allowed=allowed,
                        replacement=replacement,
                    )
                )
    return violations


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check TokenPak naming conformance.")
    parser.add_argument(
        "--baseline",
        type=Path,
        default=DEFAULT_BASELINE,
        help="Path to naming_baseline.json",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="Regenerate the baseline file from the current repository state",
    )
    args = parser.parse_args(argv)

    actual = scan_repo(REPO_ROOT)
    if args.write_baseline:
        write_baseline(actual, args.baseline)
        total_files = sum(len(paths) for paths in actual.values())
        print(f"Wrote naming baseline to {args.baseline} ({total_files} tracked rule/file entries)")
        return 0

    if not args.baseline.is_file():
        print(f"Missing naming baseline: {args.baseline}", file=sys.stderr)
        return 2

    baseline = load_baseline(args.baseline)
    violations = check_counts(actual, baseline)
    if violations:
        print(f"Naming conformance failed with {len(violations)} regression(s):", file=sys.stderr)
        for v in violations:
            print(
                f"  {v.path} [{v.rule_id}]: found {v.actual}, allowed {v.allowed} "
                f"(use: {v.replacement})",
                file=sys.stderr,
            )
        return 1

    print("Naming conformance passed (0 regressions).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

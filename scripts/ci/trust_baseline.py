#!/usr/bin/env python3
"""Run local structural checks used by the always-on CI trust baseline."""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import runpy
import subprocess
import sys
from pathlib import Path, PurePosixPath

FORBIDDEN_TOP_LEVEL = {
    ".benchmarks",
    ".grimp_cache",
    ".import_linter_cache",
    ".tokenpak",
    "artifacts",
    "charts",
    "dashboard",
    "deployments",
    "metrics-worker",
    "monitoring",
    "portal",
    "site",
    "standards",
    "trackedge",
    "vscode-extension",
}

REQUIRED_TOP_LEVEL = {
    ".gitignore",
    "CHANGELOG.md",
    "CODE_OF_CONDUCT.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "README.md",
    "SECURITY.md",
    "docs",
    "pyproject.toml",
    "tests",
    "tokenpak",
}

FORBIDDEN_TRACKED_PATTERNS = (
    "*.bak",
    "*.corrupt-*",
    "monitor.db*",
    "mypy*.txt",
    "proxy_monolith.py.bak",
)

FORBIDDEN_INTERNAL_FILENAMES = (
    re.compile(r"(^|/)audit[^/]*\.md$", re.IGNORECASE),
    re.compile(r"(^|/)security_audit[^/]*\.md$", re.IGNORECASE),
    re.compile(r"(^|/)coverage_gaps[^/]*\.md$", re.IGNORECASE),
    re.compile(r"(^|/)launch_checklist[^/]*\.md$", re.IGNORECASE),
)

APEX_SCHEMA_PATTERN = re.compile(r"https?://tokenpak\.ai/(?:schema|schemas)")
# The private term list: the names and hosts that a branch name must not carry. They
# are not in this file, see scripts/release_gate/private_terms.py.
_TERMS = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "release_gate" / "private_terms.py")
)


def changed_files(root: Path, base: str, head: str) -> list[str]:
    """Return changed paths for a trusted exact range."""

    completed = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMRTUXB", "-z", base, head, "--"],
        cwd=root,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return sorted(
        path
        for path in completed.stdout.decode("utf-8", errors="surrogateescape").split("\0")
        if path
    )


def tracked_files(root: Path) -> list[str]:
    """Return repository-tracked paths without inspecting untracked state."""

    completed = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return [
        path
        for path in completed.stdout.decode("utf-8", errors="surrogateescape").split("\0")
        if path
    ]


def check_layout(root: Path, tracked: list[str] | None = None) -> list[str]:
    """Return public layout violations."""

    errors: list[str] = []
    if tracked is None:
        present = {entry.name for entry in root.iterdir()}
    else:
        present = {PurePosixPath(path).parts[0] for path in tracked if path}
    for name in sorted(FORBIDDEN_TOP_LEVEL.intersection(present)):
        errors.append(f"forbidden top-level path is present: {name}")
    for name in sorted(REQUIRED_TOP_LEVEL.difference(present)):
        errors.append(f"required top-level path is missing: {name}")
    return errors


def check_hygiene(root: Path, tracked: list[str]) -> list[str]:
    """Return generic repository-hygiene violations."""

    errors: list[str] = []
    for path in tracked:
        name = PurePosixPath(path).name
        if any(fnmatch.fnmatch(name, pattern) for pattern in FORBIDDEN_TRACKED_PATTERNS):
            errors.append(f"forbidden tracked filename: {path}")
        if any(pattern.search(path) for pattern in FORBIDDEN_INTERNAL_FILENAMES):
            errors.append(f"internal document filename is tracked: {path}")
        candidate = root / path
        if candidate.suffix.lower() not in {
            ".cfg",
            ".ini",
            ".json",
            ".md",
            ".py",
            ".rst",
            ".sh",
            ".toml",
            ".txt",
            ".yaml",
            ".yml",
        }:
            continue
        try:
            text = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if APEX_SCHEMA_PATTERN.search(text) and not (
            path.startswith(("CHANGELOG", "proposals/", "standards/"))
        ):
            errors.append(f"apex-host schema URL is present: {path}")
    return errors


def check_branch_name(branch: str, private=None) -> list[str]:
    """Reject branch names with a private path or a name, agent or host of the private list."""

    value = branch.strip()
    if not value:
        return []
    errors: list[str] = []
    if value.startswith(("/", "~")) or "\\" in value:
        errors.append("branch name resembles a private filesystem path")
    if private and _TERMS["branch_has_private_term"](value, private):
        errors.append("branch name contains an internal identity")
    return errors


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--branch", default="")
    parser.add_argument("--changed-files-output", default="changed-files.txt")
    parser.add_argument("--output-json", default="trust-baseline.json")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    root = Path(args.root).resolve()
    warnings: list[str] = []
    private = _TERMS["PrivateList"]()
    try:
        private = _TERMS["load_private_list"]()
        changed = changed_files(root, args.base, args.head)
        tracked = tracked_files(root)
        errors = check_layout(root, tracked)
        errors.extend(check_hygiene(root, tracked))
        if not private.count:
            warnings.append(_TERMS["NOT_AVAILABLE"])
        elif not private.branch:
            warnings.append(f"branch name: {_TERMS['NO_TERM']}")
        errors.extend(check_branch_name(args.branch, private))
    except Exception as exc:
        changed = []
        errors = [
            f"trust baseline could not evaluate repository state: {type(exc).__name__}: {exc}"
        ]

    # A zero byte after each name, because a name can have a line break.
    (root / args.changed_files_output).write_bytes(
        "".join(f"{path}\0" for path in changed).encode("utf-8", "surrogateescape")
    )

    def shown(texts: list[str]) -> list[str]:
        return [_TERMS["one_line"](text, private) for text in texts]

    errors = shown(errors)
    report = {
        "schema": "tokenpak-trust-baseline/v1",
        "ok": not errors,
        "base": args.base,
        "head": args.head,
        "changed_files": shown(changed),
        "errors": errors,
        "warnings": warnings,
    }
    (root / args.output_json).write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    for warning in warnings:
        print(f"::warning::{warning}", file=sys.stderr)
    if errors:
        for error in errors:
            print(f"::error::{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Build context recipes from local Markdown and command filenames."""

from __future__ import annotations

import argparse
import os

from tokenpak import _paths
from tokenpak.compression.teacher.builder import build_teacher_pack


def _default_dir(name: str) -> str:
    """``name`` in the active home, else the first default home that has it.

    The 1.x script used ``~/.tokenpak``. An empty ``~/.tpk`` can be the active
    home while the notes and commands stay there. A ``TOKENPAK_HOME`` is a
    closed world, so it never falls back to the default homes.
    """
    active = _paths.home() / name
    if os.environ.get(_paths.ENV_VAR, "").strip() or active.is_dir():
        return str(active)
    # A regular file of that name is not a Teacher Pack directory.
    for base in _paths.read_candidates():
        if (base / name).is_dir():
            return str(base / name)
    return str(active)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-root", action="append", help="Markdown directory. Repeat for more."
    )
    parser.add_argument(
        "--command-root", action="append", help="Command directory. Repeat for more."
    )
    parser.add_argument("--output-root", help="Parent directory for the generated v1/ files.")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 after generation on empty output, missing sources or unresolved links.",
    )
    args = parser.parse_args()
    result = build_teacher_pack(
        source_roots=args.source_root or [_default_dir("vault")],
        command_roots=args.command_root or [_default_dir("commands")],
        output_root=args.output_root or _default_dir("teacher-output"),
    )
    # Use this build's own summary. A concurrent build into the same output
    # directory can replace the report file before it is read back.
    summary = result.validation_summary
    print(f"Generated {result.recipe_count} recipes -> {result.output_dir}")
    print(
        f"Missing sources {summary['missing_source_count']}, "
        f"unresolved links {summary['stale_ref_count']}, "
        f"budget warnings {summary['token_budget_warning_count']}"
    )
    incomplete = (
        not result.recipe_count or summary["missing_source_count"] or summary["stale_ref_count"]
    )
    return 1 if args.strict and incomplete else 0


if __name__ == "__main__":
    raise SystemExit(main())

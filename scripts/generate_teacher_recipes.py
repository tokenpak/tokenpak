#!/usr/bin/env python3
"""Build context recipes from local Markdown and command filenames."""

from __future__ import annotations

import argparse
import json

from tokenpak import _paths
from tokenpak.compression.teacher.builder import build_teacher_pack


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
    root = _paths.home()
    result = build_teacher_pack(
        source_roots=args.source_root or [str(root / "vault")],
        command_roots=args.command_root or [str(root / "commands")],
        output_root=args.output_root or str(root / "teacher-output"),
    )
    summary = json.loads(result.validation_path.read_text(encoding="utf-8"))["summary"]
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

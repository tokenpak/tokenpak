# SPDX-License-Identifier: Apache-2.0
"""Compile a local coding prompt from named UTF-8 files or a pipe. No model call."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from tokenpak.core._limits import check_count, check_text
from tokenpak.core.tokens import _count_ordinary as count
from tokenpak.core.tokens import _prompt_counting


def _read(path: str) -> tuple[str, str]:
    """Return the display label and text. Keep original line endings in source files."""
    if path == "-":
        label = "stdin"
        data = sys.stdin.buffer.read()
    else:
        source = Path(path)
        label = source.name if source.is_absolute() else source.as_posix()
        # An undecodable command-line name would otherwise reach the prompt header.
        check_text(label, "file name")
        if not source.is_file():
            raise ValueError(f"{path} is not a file.")
        data = source.read_bytes()
    if b"\0" in data:
        raise ValueError(f"{label} contains a NUL byte. Use a UTF-8 text file.")
    try:
        return label, data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} must be UTF-8 text.") from exc


def _compile(args: argparse.Namespace, sample: dict[str, str] | None = None) -> dict[str, Any]:
    check_count(args.budget, "budget")
    check_count(args.reserve, "reserve")
    if args.reserve >= args.budget:
        raise ValueError("Reserve must leave a positive prompt budget.")
    check_text(args.task, "--task")
    if not args.task.strip():
        raise ValueError("Describe the task with --task.")
    if (args.keep + args.log + args.include).count("-") > 1:
        raise ValueError("Use '-' only once. A pipe can only be read once.")

    # Choose before reading the pipe. Use the same counter for log recipes,
    # the strict compiler and the original input in the workflow report.
    with _prompt_counting(getattr(args, "tokenizer", "auto")) as counter:
        return _build_prompt(args, counter, sample)


def _build_prompt(
    args: argparse.Namespace, counter: str, sample: dict[str, str] | None
) -> dict[str, Any]:
    from tokenpak import ContextPack, PackBlock

    pack = ContextPack(budget=args.budget - args.reserve)
    pack.add(PackBlock("task", "instructions", args.task, priority="critical"))
    files: list[dict[str, Any]] = []
    # Only a requested report needs to retain the original logs. Share
    # unmodified strings with the pack instead of copying each input twice.
    needs_report = sample is not None or args.json or args.report_only
    original = [args.task] if args.log and needs_report else None
    if args.log:
        from tokenpak import RecipeSDK

        recipes = RecipeSDK()

    # Every block is either included in full or omitted. The only content
    # transform is the log recipe explicitly requested with --log.
    for kind, paths in (("keep", args.keep), ("log", args.log), ("include", args.include)):
        for number, path in enumerate(paths, 1):
            label, text = (path, sample[path]) if sample is not None else _read(path)
            source = text
            key = f"{kind}-{number}"
            detail: dict[str, Any] = {"block_id": key, "source": label}
            if kind == "log":
                result = recipes.apply_builtin(
                    "cp-log-output-compression",
                    input_text=text,
                    filename_hint=label,
                    require_match=False,  # --log also selects plain test output without severity tags.
                )
                # For short repeats the count annotation itself can cost more.
                use_excerpt = result["output_tokens"] < result["input_tokens"]
                detail.update(
                    input_tokens=result["input_tokens"],
                    output_tokens=result["output_tokens"]
                    if use_excerpt
                    else result["input_tokens"],
                    changed=result["ops_changed"] if use_excerpt else [],
                    pattern_match=result["pattern_match"],
                )
                if use_excerpt:
                    text = result["output"]
            files.append(detail)
            heading = "Log" if kind == "log" else "File"
            header = f"{heading} {key} {json.dumps(label, ensure_ascii=False)}\n"
            rendered = header + text
            if original is not None:
                original.append(rendered if text is source else header + source)
            priority = "medium" if kind == "include" else "critical"
            pack.add(
                PackBlock(key, "evidence" if kind == "log" else "code", rendered, priority=priority)
            )

    compiled = pack.compile(strict=True)
    report = compiled.report.to_json()
    # Preserve the compiler receipt for existing consumers. Its input is
    # already reduced when --log has folded repeated lines.
    after_logs = compiled.report.input_tokens
    final = compiled.report.output_tokens
    before = (
        count(pack.separator.join(original))
        if original and any(f.get("changed") for f in files)
        else after_logs
    )
    report["workflow"] = {
        "input_tokens": before,
        "after_log_tokens": after_logs,
        "output_tokens": final,
        "log_tokens_saved": before - after_logs,
        "selection_tokens_saved": after_logs - final,
        "tokens_saved": before - final,
        "savings_percent": round((before - final) / before * 100, 1) if before else 0.0,
    }
    report.update(
        tokenizer=counter,
        reserve=args.reserve,
        files=files,
    )
    return {"text": compiled.text, "report": report}


def _main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m tokenpak.sdk",
        description=__doc__,
        epilog="Repeat file options as needed. Use '-' once for standard input. Inspect the result before sharing.",
        allow_abbrev=False,
    )
    parser.add_argument("--task", help="Instructions for your own files")
    parser.add_argument(
        "--demo", action="store_true", help="Try a failing test offline (default with no arguments)"
    )
    parser.add_argument(
        "--short-log", action="store_true", help="Try the same example with no repeated log lines"
    )
    parser.add_argument(
        "--keep",
        action="append",
        default=[],
        metavar="FILE",
        help="Required source or test, verbatim",
    )
    parser.add_argument(
        "--log",
        action="append",
        default=[],
        metavar="FILE",
        help="Required log, collapsing identical runs of at least three lines when that saves tokens",
    )
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="FILE",
        help="Optional whole file, in preference order",
    )
    parser.add_argument(
        "--budget",
        type=int,
        default=4000,
        help="Estimated window in tokens, including reserve (default 4000)",
    )
    parser.add_argument(
        "--reserve", type=int, default=0, help="Leave room for tools, formatting and the answer"
    )
    parser.add_argument(
        "--tokenizer",
        choices=("auto", "estimate", "cl100k_base"),
        default="auto",
        help=(
            "auto uses tiktoken if installed. estimate uses about four characters "
            "per token offline. cl100k_base requires tiktoken. Loading a vocabulary "
            "for the first time may download it."
        ),
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--json", action="store_true", help="Include the prompt and selection report as JSON"
    )
    output.add_argument(
        "--report-only",
        action="store_true",
        help="Print JSON decisions and file names without prompt text",
    )
    argv = sys.argv[1:]
    args = parser.parse_args(argv)
    sample = None
    if not argv or args.demo or args.short_log:
        if any(arg not in {"--demo", "--short-log", "--json", "--report-only"} for arg in argv):
            parser.error("The demo accepts only --short-log, --json or --report-only.")
        from tokenpak.sdk import _coding_demo

        sample = _coding_demo.sample(args.short_log)
        args.task = _coding_demo.TASK
        args.keep = ["cart.py", "test_cart.py"]
        args.log = ["short-output.log" if args.short_log else "test-output.log"]
        args.include = ["notes.md"]
        args.budget, args.reserve, args.tokenizer = 512, 192, "estimate"
    elif args.task is None:
        parser.error("Use --task for your files or --demo to run the offline example.")
    try:
        result = _compile(args, sample)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))

    if args.json or args.report_only:
        print(json.dumps(result if args.json else result["report"], indent=2))
    elif sample is not None:
        sys.stdout.buffer.write(_coding_demo.explain(result).encode("utf-8"))
    else:
        # Write exactly what was counted, even when redirected on Windows.
        sys.stdout.buffer.write(result["text"].encode("utf-8"))


if __name__ == "__main__":
    _main()

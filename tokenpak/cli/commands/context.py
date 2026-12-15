"""Local context selection, evidence checks and advisory projections."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any

_MAX_BYTES = 2_000_000


def build_context_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser(
        "context", help="Verify local context and compare advisory projections (JSON)"
    )
    parser.set_defaults(func=_run, as_json=True)
    commands = parser.add_subparsers(dest="operation", required=True)
    view = commands.add_parser("view", help="Encode exact repeats/tables or request a partial view")
    view.add_argument("source")
    view.add_argument("--sha256", help="Require this source digest before selecting")
    view.add_argument(
        "--mode", choices=("auto", "select", "errors", "build", "changes"), default="auto"
    )
    view.add_argument("--contract", help="JSON file with id, field and keys for select")
    view.add_argument(
        "--cl100k", action="store_true", help="Use optional tiktoken (may fetch vocabulary)"
    )
    recover = commands.add_parser("recover", help="Recover a source only if its bytes still match")
    recover.add_argument("source")
    recover.add_argument("--sha256", required=True)
    for command in (view, recover):
        command.add_argument(
            "--body-only",
            action="store_true",
            help="Write only the verified UTF-8 payload to stdout",
        )
    forecast = commands.add_parser("forecast", help="Estimate total tokens for an ongoing task")
    forecast.add_argument("input", help="JSON file containing current and history")
    for name, help_text in (
        ("verify", "Check required TIP facts against a trusted manifest"),
        ("advise", "Compare cache-weighted inputs without switching"),
    ):
        command = commands.add_parser(name, help=help_text)
        if name == "advise":
            command.add_argument("input", help="JSON assumptions file")
        for key in ("pak", "manifest", "workspace", "revision", "session"):
            command.add_argument("--" + key, required=name == "verify")
        command.add_argument("--records", help="Optional scoped recovery file")


def _read(path: str) -> str:
    file = Path(path)
    if not file.is_file():
        raise ValueError("regular files only")
    with file.open("rb") as stream:
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("file too large")
    return data.decode("utf-8")


def _execute(args: argparse.Namespace) -> dict[str, Any]:
    from tokenpak.proxy.context_advice import (
        compare_paths,
        forecast,
        parse_json,
        recover,
        verify_handoff,
        view,
    )

    def obj(path: str) -> dict[str, Any]:
        data = parse_json(_read(path))
        if not isinstance(data, dict):
            raise ValueError("expected object")
        return data

    if args.operation == "view":
        count = None
        if args.cl100k:
            import tiktoken

            enc = tiktoken.get_encoding("cl100k_base")

            def count(text: str) -> int:
                return len(enc.encode_ordinary(text))

        source = _read(args.source)
        if args.sha256 is not None:
            recover(source, args.sha256)
        return view(
            source,
            mode=args.mode,
            contract=obj(args.contract) if args.contract is not None else None,
            count=count,
        )
    if args.operation == "recover":
        return {"status": "recovered", "body": recover(_read(args.source), args.sha256)}
    if args.operation == "forecast":
        return forecast(**obj(args.input))

    evidence = None
    if any(
        x is not None
        for x in (
            args.pak,
            args.manifest,
            args.workspace,
            args.revision,
            args.session,
            args.records,
        )
    ):
        evidence = verify_handoff(
            _read(args.pak),
            obj(args.manifest),
            workspace=args.workspace,
            revision=args.revision,
            session=args.session,
            records=obj(args.records) if args.records is not None else None,
        )
    if args.operation == "verify":
        if evidence is None:
            raise ValueError("missing evidence")
        return evidence
    assumptions = obj(args.input)
    if evidence and evidence["recovered"] and not assumptions.get("recovery"):
        raise ValueError("include recovered tokens")
    return compare_paths(verified=evidence is not None, **assumptions)


def _run(args: argparse.Namespace) -> int:
    try:
        result = _execute(args)
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        RecursionError,
        OverflowError,
        ImportError,
        OSError,
        csv.Error,
    ):
        # Never echo raw data, a partially verified fact or a library exception.
        print(
            json.dumps({"status": "blocked", "operation": args.operation}),
            file=sys.stderr if getattr(args, "body_only", False) else sys.stdout,
        )
        return 2
    if getattr(args, "body_only", False):
        sys.stdout.buffer.write(result["body"].encode("utf-8"))
        return 0
    print(json.dumps(result, allow_nan=False))
    return 0

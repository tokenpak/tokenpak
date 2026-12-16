"""Local context selection, evidence checks and advisory projections."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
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
    pilot = commands.add_parser("pilot", help="Evaluate paired, corrected usage per accepted task")
    choice = pilot.add_mutually_exclusive_group(required=True)
    choice.add_argument("--csv", help="One comparison, anonymized numeric receipts")
    choice.add_argument("--header", action="store_true", help="Print a blank CSV header")
    choice.add_argument(
        "--example", action="store_true", help="Print a complete synthetic CSV example"
    )
    pilot.add_argument(
        "--read-weight", type=float, help="Model a cached input price relative to fresh input"
    )
    pilot.add_argument(
        "--output-weight", type=float, help="Model an output price relative to fresh input"
    )
    pilot.add_argument(
        "--billed",
        action="store_true",
        help="Include measured charges in the header or require them when scoring",
    )
    view = commands.add_parser("view", help="Encode exact repeats/tables or request a partial view")
    view.add_argument("source")
    view.add_argument("--sha256", help="Require this source digest before selecting")
    view.add_argument(
        "--mode", choices=("auto", "select", "errors", "build", "changes"), default="auto"
    )
    view.add_argument("--contract", help="JSON file with id, field and keys for select")
    view.add_argument(
        "--patterns",
        action="store_true",
        help="Consider byte-verified templates for recurring text in auto mode",
    )
    view.add_argument("--cache", help="Cache cost assumptions for auto mode with --cl100k")
    view.add_argument(
        "--store", help="Opt in to keeping the full source locally for bounded lookup"
    )
    view.add_argument("--scope", help="Recipient and workspace scope file")
    view.add_argument("--ttl", type=int, help="Snapshot lifetime in seconds (default 3600)")
    recall = commands.add_parser("recall", help="Read selected records from a scoped ctx snapshot")
    for field in ("store", "scope", "ref"):
        recall.add_argument("--" + field, required=True)
    select = recall.add_mutually_exclusive_group(required=True)
    select.add_argument("--lines", help="Inclusive one-based range, e.g. 5:9")
    select.add_argument("--match", help="Literal present in the requested lines")
    select.add_argument("--pointer", help="Single JSON value, e.g. /3/version")
    select.add_argument("--contract", help="JSON or CSV selector file")
    recall.add_argument("--limit", type=int, default=16384, help="Maximum returned UTF-8 bytes")
    view.add_argument(
        "--cl100k", action="store_true", help="Use optional tiktoken (may fetch vocabulary)"
    )
    recover = commands.add_parser("recover", help="Recover a source only if its bytes still match")
    recover.add_argument("source")
    recover.add_argument("--sha256", required=True)
    for command in (view, recover, recall):
        command.add_argument(
            "--body-only",
            action="store_true",
            help="Write only the verified UTF-8 payload to stdout",
        )
    forecast = commands.add_parser("forecast", help="Estimate total tokens for an ongoing task")
    forecast.add_argument("input", help="JSON file containing current and history")
    history = commands.add_parser(
        "history", help="Export numeric task histories from explicit native logs"
    )
    history.add_argument("--log", required=True, nargs="+")
    history.add_argument("--role", required=True)
    evaluate = commands.add_parser(
        "evaluate", help="Replay earlier forecasts against completed tasks at a fixed call number"
    )
    evaluate.add_argument(
        "--history",
        required=True,
        action="append",
        help="Numeric history file. Repeat for additional files",
    )
    evaluate.add_argument(
        "--at-call", type=int, default=1, help="Score once per ongoing task at this call number"
    )
    evaluate.add_argument(
        "--minimum-calls", type=int, required=True, help="Future calls needed to justify a handoff"
    )
    evaluate.add_argument(
        "--since-ms",
        type=int,
        help="Freeze training before this Unix millisecond and evaluate tasks started since",
    )
    progress = commands.add_parser(
        "progress", help="Assess the last active task in an explicit native log"
    )

    def session_options(command: argparse.ArgumentParser, required: bool) -> None:
        command.add_argument("--log", required=required, help="Native Codex session JSONL")
        command.add_argument(
            "--history",
            action="append",
            help="Earlier task activity from context history. Repeat for additional files",
        )
        command.add_argument("--role", required=required)
        command.add_argument("--plan", help="Request-bound output criteria")

    session_options(progress, True)
    for cmd in (progress, evaluate):
        cmd.add_argument(
            "--adaptive", action="store_true", help="Compare forecast methods on earlier sessions"
        )
    for name, help_text in (
        ("verify", "Check required TIP facts against a trusted manifest"),
        ("advise", "Compare cache-weighted inputs without switching"),
    ):
        command = commands.add_parser(name, help=help_text)
        if name == "advise":
            command.add_argument("input", help="JSON assumptions file")
            session_options(command, False)
            command.add_argument(
                "--adaptive",
                action="store_true",
                help="Include an adaptive token estimate without changing routing",
            )
        for key in ("pak", "manifest", "workspace", "revision", "session"):
            command.add_argument("--" + key, required=name == "verify")
        command.add_argument("--records", help="Optional scoped recovery file")
        command.add_argument(
            "--fact-store", help="Resolve missing signed facts from this local ctx store"
        )
        command.add_argument("--signature", help="Base64 detached Ed25519 signature file")
        command.add_argument("--trust", help="Receiver-controlled issuer registry file")
        command.add_argument("--recipient", help="Expected receiving client")
        if name == "verify":
            command.add_argument(
                "--receipt-only",
                action="store_true",
                help="Return a local verification summary without fact text or labels",
            )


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

    from tokenpak.proxy.context_recovery import cache_guard, recall, remember
    from tokenpak.proxy.session_progress import read_tasks
    from tokenpak.proxy.work_outlook import outlook, session_advice

    def histories(paths: list[str]) -> list[dict[str, Any]]:
        if len(paths) > 8:
            raise ValueError("too many history files")
        rows = []
        for path in paths:
            part = obj(path)["history"]
            if not isinstance(part, list):
                raise ValueError("expected a history array")
            rows.extend(part)
        return rows

    if args.operation == "evaluate":
        from tokenpak.proxy.context_evaluation import evaluate

        return evaluate(
            histories(args.history),
            at_call=args.at_call,
            minimum_calls=args.minimum_calls,
            since_ms=args.since_ms,
            adaptive=args.adaptive,
        )

    def tasks(path: str, plan: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        file = Path(path)
        if not file.is_file():
            raise ValueError("expected a local transcript")
        with file.open("rb") as stream:
            return list(
                read_tasks(
                    stream, role=args.role, plan=plan, completed_only=args.operation == "history"
                )
            )

    if args.operation == "pilot":
        from tokenpak.proxy.context_pilot import (
            BILLED_COLUMNS,
            COLUMNS,
            assess_csv,
            example_csv,
            price_scenario,
        )

        priced = args.read_weight is not None or args.output_weight is not None
        if priced and (not args.csv or args.read_weight is None or args.output_weight is None):
            raise ValueError("supply a CSV and both prices")
        if args.example:
            return {"header": example_csv(billed=args.billed)}
        if args.header:
            return {"header": ",".join(BILLED_COLUMNS if args.billed else COLUMNS)}
        result = assess_csv(_read(args.csv))
        if args.billed and not result.get("billing") and result["pairs"]:
            raise ValueError("expected measured charges")
        if priced:
            result["scenario"] = price_scenario(
                result, read_weight=args.read_weight, output_weight=args.output_weight
            )
        return result
    if args.operation == "history":
        rows = []
        for path in args.log:
            for task in tasks(path):
                if task["status"] == "completed":
                    task["session"] = hashlib.sha256(task["session"].encode()).hexdigest()
                    rows.append(task)
        return {"history": rows}
    if args.operation == "recall":
        return recall(
            Path(args.store),
            obj(args.scope),
            args.ref,
            lines=args.lines,
            match=args.match,
            pointer=args.pointer,
            contract=obj(args.contract) if args.contract else None,
            limit=args.limit,
        )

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
        result = view(
            source,
            mode=args.mode,
            contract=obj(args.contract) if args.contract is not None else None,
            count=count,
            patterns=args.patterns,
        )
        if args.cache is not None:
            result = cache_guard(source, result, **obj(args.cache))
        if args.store is not None or args.scope is not None or args.ttl is not None:
            if not args.store or not args.scope or args.body_only:
                raise ValueError("snapshot requires store, scope and a receipt")
            result["reference"] = remember(
                Path(args.store),
                obj(args.scope),
                source,
                ttl=3600 if args.ttl is None else args.ttl,
            )
        return result
    if args.operation == "recover":
        return {"status": "recovered", "body": recover(_read(args.source), args.sha256)}
    if args.operation == "forecast":
        return forecast(**obj(args.input))

    def with_selection(current, history, result):
        if args.adaptive and result.get("status") == "experimental":
            from tokenpak.proxy.forecast_selection import Selector

            result["adaptive"] = Selector(history).select(current, result)
        return result

    current = None
    history = []
    if args.operation in ("progress", "advise"):
        if args.log is not None:
            entries = tasks(args.log, obj(args.plan) if args.plan else None)
            if not entries or entries[-1]["status"] != "active":
                return {"mode": "advise", "status": "no_active_task", "recommendation": "continue"}
            current = entries[-1]
            if args.history:
                history = histories(args.history)
            if args.operation == "progress":
                return with_selection(current, history, outlook(current, history))
        elif args.adaptive or any(x is not None for x in (args.history, args.role, args.plan)):
            raise ValueError("session options require a log")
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
            args.fact_store,
            args.trust,
            args.signature,
            args.recipient,
        )
    ):
        from tokenpak.tip.manifest_trust import authenticated_manifest

        wire = _read(args.manifest)
        manifest = parse_json(wire)
        signed = any(x is not None for x in (args.trust, args.signature, args.recipient)) or any(
            k in manifest for k in ("issuer", "profile", "recipient", "issued")
        )
        if signed:
            manifest = authenticated_manifest(
                wire,
                signature=_read(args.signature),
                trust=obj(args.trust),
                recipient=args.recipient,
            )
        if current is not None and (
            current["session"] != args.session
            or manifest["request_sha256"] != current["request_sha256"]
            or manifest["start"] != current["start"]
        ):
            raise ValueError("different active task")
        if args.fact_store is not None and not signed:
            raise ValueError("snapshot recovery requires a signed manifest")

        def lookup(key: str) -> str:
            scope = {k: manifest[k] for k in ("workspace", "revision", "session", "recipient")}
            result = recall(
                Path(args.fact_store), scope, manifest["references"][key], match=key + " "
            )
            matches = [line for _, line in parse_json(result["body"]) if line.startswith(key + " ")]
            if len(matches) != 1:
                raise ValueError("ambiguous recovery")
            return matches[0]

        evidence = verify_handoff(
            _read(args.pak),
            manifest,
            workspace=args.workspace,
            revision=args.revision,
            session=args.session,
            records=obj(args.records) if args.records is not None else None,
            lookup=lookup if args.fact_store is not None else None,
        )
        evidence["trust"] = "signed" if signed else "caller_pinned"
    if args.operation == "verify":
        if evidence is None:
            raise ValueError("missing evidence")
        if args.receipt_only:
            return dict(
                status=evidence["status"],
                trust=evidence["trust"],
                pak_sha256=manifest["sha256"],
                manifest_sha256=hashlib.sha256(wire.encode()).hexdigest(),
                fact_count=len(evidence["facts"]),
                recovered_count=len(evidence["recovered"]),
            )
        return evidence
    assumptions = obj(args.input)
    if evidence and evidence["recovered"] and not assumptions.get("recovery"):
        raise ValueError("include recovered tokens")
    if current is not None:
        advice = session_advice(current, history, assumptions, verified=evidence is not None)
        with_selection(current, history, advice["outlook"])
        return advice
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
        sqlite3.Error,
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
    if args.operation == "pilot" and (args.header or args.example):
        print(result["header"])
        return 0
    print(json.dumps(result, allow_nan=False))
    return 0

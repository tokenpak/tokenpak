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
        "context",
        help="Handoff codec, lazy ctx:// store, calibrated router, and context verification",
        description=(
            "TokenPak Context Toolkit: validate handoff codebooks/schemas, manage content-addressed "
            "ctx:// chunks, evaluate multi-arm fidelity gates, test calibrated deferral routing, "
            "and verify local context views and advisory projections."
        ),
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
        ("verify", "Check required TokenPak Protocol facts against a trusted manifest"),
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

    p_status = commands.add_parser(
        "status", help="Show bundled handoff codec schemas and capabilities"
    )
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")
    p_status.set_defaults(func=cmd_context_status)

    p_pack = commands.add_parser(
        "packcheck", help="Validate bundled handoff codebook/schemas and round-trip sample paks"
    )
    p_pack.add_argument("--json", action="store_true", help="Emit JSON output")
    p_pack.set_defaults(func=cmd_context_packcheck)

    p_store = commands.add_parser("store", help="Manage a content-addressed lazy ctx:// store")
    # With no action, show the toolkit status, as `tokenpak ica ctx` did.
    p_store.set_defaults(func=cmd_context_status)
    storesub = p_store.add_subparsers(dest="store_action", required=False)

    p_put = storesub.add_parser("put", help="Store a file in the content-addressed ctx:// store")
    p_put.add_argument("--store", required=True, help="Path to SQLite ctx store file")
    p_put.add_argument("--file", required=True, help="File whose bytes to store")
    p_put.add_argument("--writer", required=True, help="Writer agent identifier")
    p_put.add_argument(
        "--recipient", action="append", required=True, help="Authorized recipient (repeatable)"
    )
    p_put.add_argument("--kind", default="artifact", help="Chunk kind label")
    p_put.add_argument("--summary", default="", help="One-line Tier-0 manifest summary")
    p_put.add_argument("--ttl", type=int, default=86400, help="TTL in seconds")
    p_put.add_argument("--json", action="store_true", help="Emit JSON output")
    p_put.set_defaults(func=cmd_context_store_put)

    p_res = storesub.add_parser("resolve", help="Tier-1 selective pull of one chunk by SHA-256")
    p_res.add_argument("--store", required=True, help="Path to SQLite ctx store file")
    p_res.add_argument("--sha256", required=True, help="Object SHA-256 digest")
    p_res.add_argument("--recipient", required=True, help="Requesting recipient agent identifier")
    p_res.add_argument(
        "--max-bytes", type=int, default=16384, help="Maximum allowed chunk size in bytes"
    )
    p_res.set_defaults(func=cmd_context_store_resolve)

    p_withdraw = storesub.add_parser(
        "withdraw", help="Withdraw an object: revoke the grant of its writer and remove its text"
    )
    p_withdraw.add_argument("--store", required=True, help="Path to SQLite ctx store file")
    p_withdraw.add_argument("--sha256", required=True, help="Object SHA-256 digest, or ctx:// link")
    owner = p_withdraw.add_mutually_exclusive_group(required=True)
    owner.add_argument("--writer", help="Writer that stored the object with `put` or `hook`")
    owner.add_argument("--scope", help="Scope file of an object stored with `context view --store`")
    p_withdraw.add_argument("--json", action="store_true", help="Emit JSON output")
    p_withdraw.set_defaults(func=cmd_context_store_withdraw)

    p_eval = commands.add_parser(
        "eval", help="Run multi-arm paired cluster-bootstrap fidelity and cost gates"
    )
    p_eval.add_argument(
        "--input", required=True, help="JSON file with reference, repeat, and candidates arms"
    )
    p_eval.add_argument("--draws", type=int, default=2000, help="Bootstrap draws (default 2000)")
    p_eval.add_argument("--seed", type=int, default=57001, help="Bootstrap RNG seed")
    p_eval.add_argument(
        "--delta", type=float, default=10.0, help="Non-inferiority margin in percentage points"
    )
    p_eval.add_argument(
        "--max-cost-ratio",
        type=float,
        default=None,
        help="Optional G-b max candidate/reference token ratio",
    )
    p_eval.add_argument("--json", action="store_true", help="Emit JSON output")
    p_eval.set_defaults(func=cmd_context_eval)

    p_route = commands.add_parser(
        "route-eval", help="Fit and evaluate a calibrated signed-effect deferral router"
    )
    p_route.add_argument(
        "--input", required=True, help="JSON file with dev/test features and local/peer correctness"
    )
    p_route.add_argument(
        "--max-ratio", type=float, default=0.25, help="Causal per-session escalation cap"
    )
    p_route.add_argument("--json", action="store_true", help="Emit JSON output")
    p_route.set_defaults(func=cmd_context_route_eval)

    p_hook = commands.add_parser(
        "hook",
        help="Store dynamic chunks in lazy ctx:// store and emit a cache-stable prompt with Tier-0 manifest",
    )
    p_hook.add_argument("--store", required=True, help="SQLite ContextStore DB path")
    p_hook.add_argument("--recipient", required=True, help="Recipient agent/session ID for ACL")
    p_hook.add_argument(
        "--prompt-json",
        required=True,
        help="JSON file (or '-' for stdin) with static_prefix, task, and chunks[]",
    )
    p_hook.add_argument("--writer", default="hook", help="Writer ID recorded in ctx store")
    p_hook.add_argument("--ttl", type=float, default=3600.0, help="Chunk TTL in seconds")
    p_hook.add_argument("--json", action="store_true", help="Emit JSON output")
    p_hook.set_defaults(func=cmd_context_hook)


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
    ) as exc:
        # Never echo raw data, a partially verified fact or a library exception.
        answer = {"status": "blocked", "operation": args.operation}
        if getattr(exc, "code", None) == "credential_check":  # A key in the source.
            answer["reason"] = "credential_check"
        print(
            json.dumps(answer),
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


def cmd_context_status(args: Any) -> int:
    from tokenpak.context import Codebook, DecisionSchema

    cb = Codebook.load()
    ds = DecisionSchema.load()
    payload = {
        "codec_version": "0.1",
        "codebook": {
            "id": cb.raw.get("id"),
            "tag": cb.tag,
            "sha256": cb.sha256,
            "types": sorted(cb.raw["types"].keys()),
        },
        "decision_schema": {"id": ds.raw.get("id"), "sha256": ds.sha256},
        "capabilities": [
            "handoff_codebook",
            "hybrid_pak",
            "lazy_ctx_store",
            "calibrated_router",
            "multi_arm_fidelity_gate",
        ],
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
    else:
        print(f"TokenPak Context Toolkit (codec v{payload['codec_version']})")
        print(
            f"  Codebook: {payload['codebook']['id']} ({payload['codebook']['sha256'][:12]}) types={','.join(payload['codebook']['types'])}"
        )
        print(
            f"  Decisions: {payload['decision_schema']['id']} ({payload['decision_schema']['sha256'][:12]})"
        )
        print(f"  Capabilities: {', '.join(payload['capabilities'])}")
    return 0


def cmd_context_packcheck(args: Any) -> int:
    from tokenpak.context import Codebook, DecisionSchema, HybridPak

    cb = Codebook.load()
    ds = DecisionSchema.load()
    samples: dict[str, dict[str, Any]] = {
        "H1": {
            "task_kind": "implement",
            "write_scope": "scoped",
            "deliverable_named": "yes",
            "acceptance_present": "yes",
            "approval_required": "no",
            "landing_rule": "auto_after_checks",
            "dependencies_count": "0",
            "risk_flags": ["agent_control_code"],
        },
        "H2": {
            "outcome": "succeeded",
            "tests": "passed",
            "changes": "commit",
            "blocker_class": "none",
            "open_items": "0",
        },
        "H3": {
            "note_class_marker": "scope_clarification",
            "references_decision": "yes",
            "changes_scope": "no",
            "asks_for_reply": "no",
            "error_class_id_present": "no",
        },
        "H4": {
            "verdict": "pass",
            "candidate_named": "yes",
            "blocking_issues_count": "0",
            "issue_classes": [],
            "repair_already_tried": "no",
        },
    }
    checked: list[dict[str, Any]] = []
    for htype, fields in samples.items():
        hp = HybridPak.build(
            cb,
            htype,
            fields,
            refs=[{"kind": "task", "value": f"sample-{htype}"}],
            salient_spans=[f"delta for {htype}"],
        )
        u_type, u_fields, u_refs = cb.unpack(hp.packed_header)
        ok = u_type == htype and u_fields == fields and len(u_refs) == 1
        checked.append({"type": htype, "packed": hp.packed_header, "round_trip_ok": ok})
    all_ok = all(row["round_trip_ok"] for row in checked)
    out = {
        "ok": all_ok,
        "codebook_sha256": cb.sha256,
        "decision_schema_sha256": ds.sha256,
        "samples": checked,
    }
    if getattr(args, "json", False):
        print(json.dumps(out, indent=2))
    else:
        print(f"packcheck: {'PASS' if all_ok else 'FAIL'} ({len(checked)} types verified)")
        for row in checked:
            print(f"  {row['type']}: {row['packed']} -> ok={row['round_trip_ok']}")
    return 0 if all_ok else 1


def _store_error(exc: Any) -> int:
    from tokenpak.proxy._retention_policy import _redact_export_value

    detail = _redact_export_value(exc.detail)  # The path of a store can be a key too.
    print(json.dumps({"error": exc.code, "detail": detail}), file=sys.stderr)
    return 1


def cmd_context_store_put(args: Any) -> int:
    from tokenpak.context import ContextStore, HandoffCodecError

    try:
        try:
            data = Path(args.file).read_bytes()
        except OSError:
            raise HandoffCodecError("unreadable_file", "the input file cannot be read") from None
        entry = ContextStore(Path(args.store)).put(
            data,
            writer=args.writer,
            recipients=args.recipient,
            kind=args.kind,
            summary=args.summary,
            ttl_s=args.ttl,
        )
    except HandoffCodecError as exc:
        return _store_error(exc)
    if getattr(args, "json", False):
        print(json.dumps(entry.to_dict(), indent=2))
    else:
        print(f"stored {entry.sha256} ({entry.bytes_len} bytes, ~{entry.tokens_est} tokens)")
    return 0


def cmd_context_store_resolve(args: Any) -> int:
    from tokenpak.context import ContextStore, HandoffCodecError

    try:
        if not Path(args.store).is_file():  # A lookup never creates a store.
            raise HandoffCodecError("not_resolvable", "artifact unavailable or unauthorized")
        raw = ContextStore(Path(args.store)).resolve_chunk(
            args.sha256, recipient=args.recipient, max_bytes=args.max_bytes
        )
    except HandoffCodecError as exc:
        return _store_error(exc)
    sys.stdout.buffer.write(raw)
    return 0


#: What became of the text of a withdrawn object.
_WITHDRAWN = {
    "removed": "Its text is removed from the store.",
    "kept": "The same text stays in the store: another writer or a signed handoff shares it.",
    "log": "Another program reads the store now. When it has ended, the next use of the store "
    "removes the text.",
}


def cmd_context_store_withdraw(args: Any) -> int:
    from tokenpak.context import ContextStore, HandoffCodecError
    from tokenpak.proxy.context_advice import parse_json
    from tokenpak.proxy.context_recovery import _scope

    digest = args.sha256.removeprefix("ctx://")
    try:
        try:
            writer = args.writer if args.scope is None else _scope(parse_json(_read(args.scope)))
        except (AttributeError, OSError, RecursionError, TypeError, ValueError):
            raise HandoffCodecError("invalid_scope", "the scope file is not valid") from None
        if not Path(args.store).is_file():  # A withdrawal never creates a store.
            raise HandoffCodecError("not_resolvable", "artifact unavailable or unauthorized")
        valid, text = ContextStore(Path(args.store))._withdraw(digest, writer)
        if not valid:
            detail = "nothing to withdraw: it was withdrawn before, or its time is over"
            raise HandoffCodecError("already_ended", detail)
    except HandoffCodecError as exc:
        return _store_error(exc)
    if args.json:
        print(json.dumps({"sha256": digest, "withdrawn": True, "text": text}, indent=2))
    else:
        print(f"withdrawn {digest}. {_WITHDRAWN[text]}")
    return 0


def cmd_context_eval(args: Any) -> int:
    from tokenpak.context import ArmDecision, evaluate_multi_arm

    raw = json.loads(Path(args.input).read_text(encoding="utf-8"))

    def _load_arm(rows: list[dict[str, Any]]) -> list[ArmDecision]:
        return [
            ArmDecision(
                item_id=str(r["item_id"]),
                cluster=str(r["cluster"]),
                handoff_type=str(r["handoff_type"]),
                top=r.get("top"),
                probs=r.get("probs"),
                tokens=int(r.get("tokens", 0)),
            )
            for r in rows
        ]

    report = evaluate_multi_arm(
        reference=_load_arm(raw["reference"]),
        repeat=_load_arm(raw["repeat"]),
        candidates={name: _load_arm(rows) for name, rows in raw["candidates"].items()},
        draws=args.draws,
        seed=args.seed,
        delta_points=args.delta,
        max_cost_ratio=args.max_cost_ratio,
    )
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    else:
        b = report["baseline"]
        print(
            f"Context Eval ({report['items']} items, {report['clusters']} clusters): F_rep={b['F_rep']:.1f}% F_mode={b['F_mode']:.1f}%"
        )
        for name, arm in report["arms"].items():
            v = arm["verdicts"]
            print(
                f"  {name}: F={arm['F_cand']:.1f}% O={arm['O_cand']:.1f}% cost_ratio={arm['cost_ratio']} G1f={v['G1f']} G2={v['G2']} pareto={v['pareto_pass']}"
            )
    return 0


def cmd_context_route_eval(args: Any) -> int:
    from tokenpak.context import CalibratedRouter

    raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
    dev = raw["dev"]
    test = raw["test"]
    router = CalibratedRouter.fit(
        dev["features"],
        [bool(x) for x in dev["local_correct"]],
        [bool(x) for x in dev["peer_correct"]],
        fix_reward=float(raw.get("fix_reward", 1.0)),
        reversal_penalty=float(raw.get("reversal_penalty", 1.0)),
        call_cost=float(raw.get("call_cost", 0.0)),
    )
    asks, _ = router.decide(
        test["features"], session_ids=test.get("session_ids"), max_ratio=args.max_ratio
    )
    lc = [bool(x) for x in test["local_correct"]]
    pc = [bool(x) for x in test["peer_correct"]]
    local_acc = sum(lc) / len(lc)
    routed_acc = sum(p if a else l for a, l, p in zip(asks, lc, pc)) / len(lc)
    out = {
        "test_items": len(lc),
        "escalations": sum(asks),
        "local_accuracy": round(100.0 * local_acc, 2),
        "routed_accuracy": round(100.0 * routed_acc, 2),
        "net_gain_pp": round(100.0 * (routed_acc - local_acc), 2),
    }
    if getattr(args, "json", False):
        print(json.dumps(out, indent=2))
    else:
        print(
            f"Context Router Eval: local={out['local_accuracy']}% -> routed={out['routed_accuracy']}% (net {out['net_gain_pp']:+.2f} pp, {out['escalations']}/{out['test_items']} calls)"
        )
    return 0


def cmd_context_hook(args: Any) -> int:
    from tokenpak.context import ContextStore, HandoffCodecError, build_cache_stable_prompt
    from tokenpak.context._store_validation import no_credential
    from tokenpak.context._store_validation import text as valid_text

    raw_text = (
        sys.stdin.read()
        if str(args.prompt_json) == "-"
        else Path(args.prompt_json).read_text(encoding="utf-8")
    )
    payload = json.loads(raw_text)
    static_prefix = str(payload.get("static_prefix", ""))
    task = str(payload.get("task", ""))
    chunks = payload.get("chunks", [])
    if not isinstance(chunks, list):
        raise ValueError("chunks must be a list of {kind, text} objects")

    objects: list[tuple[str, bytes]] = []
    manifest: list[Any] = []
    try:
        # What the store and the prompt get, all of it before the first one is stored.
        for part in (static_prefix, task):
            valid_text(part, "invalid_text", blank=True)
        for idx, ch in enumerate(chunks):
            if isinstance(ch, dict):
                kind, body = str(ch.get("kind", f"chunk-{idx}")), str(ch.get("text", ""))
                for part in (kind, body):
                    valid_text(part, "invalid_text", blank=True)
                objects.append((kind, body.encode("utf-8")))
        no_credential(*(part for one in objects for part in one))
        store = ContextStore(args.store)
        for kind, data in objects:
            entry = store.put(
                data,
                kind=kind,
                writer=str(args.writer),
                recipients=[str(args.recipient)],
                ttl_s=float(args.ttl),
            )
            manifest.append(entry)
    except HandoffCodecError as exc:
        return _store_error(exc)

    manifest_entries = [{**e.to_dict(), "uri": f"ctx://{e.sha256}"} for e in manifest]
    dynamic_blocks: list[dict[str, str]] = [
        {"label": "ctx_manifest", "content": json.dumps(manifest_entries, sort_keys=True)},
    ]
    if task:
        dynamic_blocks.append({"label": "task", "content": task})
    built = build_cache_stable_prompt(static_prefix, dynamic_blocks)
    prompt = str(built["prompt"])
    raw_chunk_bytes = sum(len(data) for _, data in objects)
    inline_bytes = len(static_prefix.encode("utf-8")) + raw_chunk_bytes + len(task.encode("utf-8"))
    prompt_bytes = int(built["total_bytes"])
    out = {
        "chunks_stored": len(manifest),
        "inline_bytes": inline_bytes,
        "prompt_bytes": prompt_bytes,
        "bytes_saved": max(0, inline_bytes - prompt_bytes),
        "cacheable_share": built["cacheable_share"],
        "prefix_sha256": built["prefix_sha256"],
        "manifest": [e.to_dict() for e in manifest],
        "prompt": prompt,
    }
    if getattr(args, "json", False):
        print(json.dumps(out, indent=2))
    else:
        print(prompt)
    return 0

# SPDX-License-Identifier: Apache-2.0
"""``tokenpak ica`` CLI subcommand: CTP packcheck, lazy ctx store, calibrated router, and fidelity eval."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List


def build_ica_parser(sub: Any) -> None:
    """Register the ``tokenpak ica`` subcommand family on ``sub``."""
    p_ica = sub.add_parser(
        "ica",
        help="TIP handoff protocol (CTP), lazy ctx:// store, calibrated router, and fidelity gates",
        description=(
            "TIP Handoff & Lazy-Context Toolkit (backwards-compatible `ica` alias): "
            "validate CTP codebooks/schemas, manage content-addressed ctx:// chunks, "
            "evaluate multi-arm fidelity gates, and test calibrated signed-effect routing."
        ),
    )
    icasub = p_ica.add_subparsers(dest="ica_action", required=False)

    p_status = icasub.add_parser(
        "status", help="Show bundled ICA protocol schemas and capabilities"
    )
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")
    p_status.set_defaults(func=cmd_ica_status)

    p_pack = icasub.add_parser(
        "packcheck", help="Validate bundled CTP codebook/schemas and round-trip sample packs"
    )
    p_pack.add_argument("--json", action="store_true", help="Emit JSON output")
    p_pack.set_defaults(func=cmd_ica_packcheck)

    p_ctx = icasub.add_parser("ctx", help="Manage a content-addressed lazy context store")
    ctxsub = p_ctx.add_subparsers(dest="ctx_action", required=False)

    p_put = ctxsub.add_parser("put", help="Store a file in the content-addressed ctx store")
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
    p_put.set_defaults(func=cmd_ica_ctx_put)

    p_res = ctxsub.add_parser("resolve", help="Tier-1 selective pull of one chunk by SHA-256")
    p_res.add_argument("--store", required=True, help="Path to SQLite ctx store file")
    p_res.add_argument("--sha256", required=True, help="Object SHA-256 digest")
    p_res.add_argument("--recipient", required=True, help="Requesting recipient agent identifier")
    p_res.add_argument(
        "--max-bytes", type=int, default=16384, help="Maximum allowed chunk size in bytes"
    )
    p_res.set_defaults(func=cmd_ica_ctx_resolve)

    p_eval = icasub.add_parser(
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
    p_eval.set_defaults(func=cmd_ica_eval)

    p_route = icasub.add_parser(
        "route-eval", help="Fit and evaluate a calibrated signed-effect deferral router"
    )
    p_route.add_argument(
        "--input", required=True, help="JSON file with dev/test features and local/peer correctness"
    )
    p_route.add_argument(
        "--max-ratio", type=float, default=0.25, help="Causal per-session escalation cap"
    )
    p_route.add_argument("--json", action="store_true", help="Emit JSON output")
    p_route.set_defaults(func=cmd_ica_route_eval)

    p_hook = icasub.add_parser(
        "hook",
        help="Store dynamic chunks in lazy ctx store and emit a cache-stable prompt with Tier-0 manifest",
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
    p_hook.set_defaults(func=cmd_ica_hook)

    p_ica.set_defaults(func=lambda args: cmd_ica_status(args))


def cmd_ica_status(args: Any) -> int:
    from tokenpak.ica import Codebook, DecisionSchema

    cb = Codebook.load()
    ds = DecisionSchema.load()
    payload = {
        "ctp_version": "0.1",
        "codebook": {
            "id": cb.raw.get("id"),
            "tag": cb.tag,
            "sha256": cb.sha256,
            "types": sorted(cb.raw["types"].keys()),
        },
        "decision_schema": {"id": ds.raw.get("id"), "sha256": ds.sha256},
        "capabilities": [
            "ctp_codebook",
            "hybrid_pack",
            "lazy_ctx_store",
            "calibrated_router",
            "multi_arm_fidelity_gate",
        ],
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
    else:
        print(f"TokenPak ICA (CTP v{payload['ctp_version']})")
        print(
            f"  Codebook: {payload['codebook']['id']} ({payload['codebook']['sha256'][:12]}) types={','.join(payload['codebook']['types'])}"
        )
        print(
            f"  Decisions: {payload['decision_schema']['id']} ({payload['decision_schema']['sha256'][:12]})"
        )
        print(f"  Capabilities: {', '.join(payload['capabilities'])}")
    return 0


def cmd_ica_packcheck(args: Any) -> int:
    from tokenpak.ica import Codebook, DecisionSchema, HybridPack

    cb = Codebook.load()
    ds = DecisionSchema.load()
    samples: Dict[str, Dict[str, Any]] = {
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
    checked: List[Dict[str, Any]] = []
    for htype, fields in samples.items():
        hp = HybridPack.build(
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


def cmd_ica_ctx_put(args: Any) -> int:
    from tokenpak.ica import ContextStore

    store = ContextStore(Path(args.store))
    data = Path(args.file).read_bytes()
    entry = store.put(
        data,
        writer=args.writer,
        recipients=args.recipient,
        kind=args.kind,
        summary=args.summary,
        ttl_s=args.ttl,
    )
    if getattr(args, "json", False):
        print(json.dumps(entry.to_dict(), indent=2))
    else:
        print(f"stored {entry.sha256} ({entry.bytes_len} bytes, ~{entry.tokens_est} tokens)")
    return 0


def cmd_ica_ctx_resolve(args: Any) -> int:
    from tokenpak.ica import ContextStore, CTPError

    store = ContextStore(Path(args.store))
    try:
        raw = store.resolve_chunk(args.sha256, recipient=args.recipient, max_bytes=args.max_bytes)
    except CTPError as exc:
        print(json.dumps({"error": exc.code, "detail": exc.detail}), file=sys.stderr)
        return 1
    sys.stdout.buffer.write(raw)
    return 0


def cmd_ica_eval(args: Any) -> int:
    from tokenpak.ica import ArmDecision, evaluate_multi_arm

    raw = json.loads(Path(args.input).read_text(encoding="utf-8"))

    def _load_arm(rows: List[Dict[str, Any]]) -> List[ArmDecision]:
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
            f"ICA Eval ({report['items']} items, {report['clusters']} clusters): F_rep={b['F_rep']:.1f}% F_mode={b['F_mode']:.1f}%"
        )
        for name, arm in report["arms"].items():
            v = arm["verdicts"]
            print(
                f"  {name}: F={arm['F_cand']:.1f}% O={arm['O_cand']:.1f}% cost_ratio={arm['cost_ratio']} G1f={v['G1f']} G2={v['G2']} pareto={v['pareto_pass']}"
            )
    return 0


def cmd_ica_route_eval(args: Any) -> int:
    from tokenpak.ica import CalibratedRouter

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
            f"ICA Router Eval: local={out['local_accuracy']}% -> routed={out['routed_accuracy']}% (net {out['net_gain_pp']:+.2f} pp, {out['escalations']}/{out['test_items']} calls)"
        )
    return 0


def cmd_ica_hook(args: Any) -> int:
    import sys

    from tokenpak.ica import ContextStore, build_cache_stable_prompt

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

    store = ContextStore(args.store)
    manifest: List[Any] = []
    raw_chunk_bytes = 0
    for idx, ch in enumerate(chunks):
        if not isinstance(ch, dict):
            continue
        kind = str(ch.get("kind", f"chunk-{idx}"))
        text = str(ch.get("text", ""))
        data = text.encode("utf-8")
        raw_chunk_bytes += len(data)
        entry = store.put(
            data,
            kind=kind,
            writer=str(args.writer),
            recipients=[str(args.recipient)],
            ttl_s=float(args.ttl),
        )
        manifest.append(entry)

    manifest_entries = [{**e.to_dict(), "uri": f"ctx://{e.sha256}"} for e in manifest]
    dynamic_blocks: List[Dict[str, str]] = [
        {"label": "ctx_manifest", "content": json.dumps(manifest_entries, sort_keys=True)},
    ]
    if task:
        dynamic_blocks.append({"label": "task", "content": task})
    built = build_cache_stable_prompt(static_prefix, dynamic_blocks)
    prompt = str(built["prompt"])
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

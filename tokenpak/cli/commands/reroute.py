# SPDX-License-Identifier: Apache-2.0
"""``tokenpak reroute`` — Automatic continue-vs-cold-start forecasting and Handoff Pak CLI.

Subcommands:
  - ``tokenpak reroute status``   Show active reroute config + retrospective savings in monitor.db.
  - ``tokenpak reroute check``    Evaluate a session or request JSON for continue-vs-cold-start economics.
  - ``tokenpak reroute simulate`` Run an offline turn-by-turn break-even simulation.
  - ``tokenpak reroute pack``     Emit a validated Handoff Pak + paste-ready seed prompt.
  - ``tokenpak reroute transfer`` Move a held request into a new session, after a confirmation.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import sys
import tempfile
import time
import unicodedata
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from tokenpak.proxy.reroute import CacheWarmth, RerouteDecision


_HIDDEN_CATEGORIES = {"Cc", "Cf", "Cs", "Zl", "Zp"}


def _clean_status_text(value: object) -> str:
    return "".join(c for c in str(value) if unicodedata.category(c) not in _HIDDEN_CATEGORIES)


def _default_monitor_db() -> Path:
    from tokenpak import _paths
    from tokenpak.proxy._monitor_usage import history_db

    # A damaged default ledger is a read error, not an empty history.
    return history_db(_paths.monitor_db()) or _paths.under("monitor.db")


def _load_request_json(path_arg: Optional[str]) -> tuple[dict[str, Any], str]:
    """The request and its text, which also has the fields that are there twice."""
    if not path_arg:
        return {}, "{}"
    if path_arg == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(path_arg).read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Request JSON must be a JSON object.")
    return data, raw


def _action_badge(action: str) -> str:
    from tokenpak.cli._ui import badge

    if action == "reroute":
        return f"{badge('REROUTE', 'warn')} start fresh session with Handoff Pak"
    if action == "warn_reroute":
        return f"{badge('ADVISE', 'warn')} cold-start wins over horizon"
    return f"{badge('CONTINUE', 'ok')} current session remains cheaper"


def _format_decision(
    dec: RerouteDecision, *, show_curve: bool = False, show_pack: bool = False
) -> str:
    lines: list[str] = []
    lines.append("Session Reroute Evaluation")
    lines.append("=" * 64)
    lines.append(f"  Verdict:          {_action_badge(dec.action)}")
    lines.append(f"  Model:            {dec.model or 'default'}")
    if dec.session_id:
        lines.append(f"  Session:          {dec.session_id}")
    age_str = (
        f" ({dec.seconds_since_last_turn:.0f}s since last turn)"
        if dec.seconds_since_last_turn is not None
        else ""
    )
    lines.append(f"  Cache state:      {dec.cache_state}{age_str}")
    lines.append(
        f"  Topic drift:      {dec.topic_drift.label} "
        f"(score={dec.topic_drift.score:.2f}, {dec.topic_drift.reason})"
    )
    lines.append(
        f"  Prompt tokens:    {dec.total_input_tokens:,} total "
        f"(system={dec.system_tokens:,}, history={dec.history_tokens:,}, turn={dec.current_turn_tokens:,})"
    )
    lines.append(
        f"  Handoff Pak:      ~{dec.effective_handoff_tokens:,} tokens "
        f"(sheds {dec.tokens_shed:,} stale history tokens)"
    )
    if dec.context_utilization_pct is not None:
        lines.append(f"  Context used:     {dec.context_utilization_pct:.1f}%")
    lines.append("")
    lines.append(
        f"  Cost comparison (horizon={dec.horizon_turns} turns, p50 output={dec.output_tokens_p50:,} tok/turn):"
    )
    lines.append(
        f"    Next turn only:  Continue ${dec.turn1_continue_usd:.4f}  vs  Cold-Start ${dec.turn1_cold_start_usd:.4f}"
    )
    lines.append(
        f"    Over {dec.horizon_turns} turns:   "
        f"Continue ${dec.continue_cost_usd:.4f}  vs  Cold-Start ${dec.cold_start_cost_usd:.4f}"
    )
    be_str = (
        f"turn {dec.break_even_turns}"
        if dec.break_even_turns is not None
        else "never within horizon"
    )
    sign = "+" if dec.savings_usd >= 0 else "-"
    lines.append(
        f"    Net savings:     {sign}${abs(dec.savings_usd):.4f} ({dec.savings_pct:+.1f}%)  |  Break-even: {be_str}"
    )
    if dec.reasons:
        lines.append("  Reasons:          " + "; ".join(dec.reasons))
    if dec.handoff_pak_path:
        lines.append(f"  Handoff Pak file: {dec.handoff_pak_path}")

    if show_curve and dec.turn_curve:
        lines.append("")
        lines.append("  Turn-by-turn cumulative cost curve:")
        lines.append(
            f"  {'Turn':>4}  {'Continue ($)':>14}  {'Cold-Start ($)':>15}  {'Net Savings ($)':>16}"
        )
        lines.append("  " + "-" * 55)
        for pt in dec.turn_curve:
            mark = " <-- break-even" if dec.break_even_turns == pt.turn else ""
            lines.append(
                f"  {pt.turn:>4}  ${pt.continue_cum_usd:>13.4f}  "
                f"${pt.cold_start_cum_usd:>14.4f}  {pt.net_savings_usd:>+15.4f}{mark}"
            )

    if show_pack and dec.seed_prompt:
        lines.append("")
        lines.append("  Handoff Pak seed prompt:")
        lines.append("  " + "-" * 60)
        for row in dec.seed_prompt.splitlines():
            lines.append("  " + row)

    return "\n".join(lines)


def cmd_reroute_status(args: argparse.Namespace) -> int:
    from tokenpak.proxy.reroute import load_reroute_config, scan_recent_reroute_opportunities

    cfg = load_reroute_config()
    db_path = Path(args.db) if getattr(args, "db", None) else _default_monitor_db()
    hours = 0 if getattr(args, "all", False) else int(getattr(args, "hours", 24))
    scan = scan_recent_reroute_opportunities(db_path, hours=hours, config=cfg)

    payload = {
        "config": {
            "enabled": cfg.enabled,
            "mode": cfg.mode,
            "subagents": cfg.subagents,
            "handoff_mode": cfg.handoff.to_dict(),
            "horizon_turns": cfg.horizon_turns,
            "min_history_tokens": cfg.min_history_tokens,
            "min_savings_usd": cfg.min_savings_usd,
            "min_savings_pct": cfg.min_savings_pct,
            "drift_threshold": cfg.drift_threshold,
            "cache_ttl_seconds": cfg.cache_ttl_seconds,
            "write_handoff_pak": cfg.write_handoff_pak,
            "handoff_dir": str(cfg.resolved_handoff_dir()),
        },
        "scan": scan,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
        return 0

    from tokenpak.cli._ui import badge, fmt_usd, next_steps, render_table, section_header, style

    mode_badge = badge(cfg.mode.upper(), "ok" if cfg.enabled else "dim")
    for line in section_header("Session Reroute", f"mode: {cfg.mode}"):
        print(line)
    print(f"  Mode:                 {mode_badge} ({'active' if cfg.enabled else 'disabled'})")
    if cfg.mode == "enforce":
        paused = "recommendation only" if cfg.subagents == "advise" else "paused too"
        print(f"  Sub-agents:           {cfg.subagents} ({paused})")
    print(f"  Handoff preference:   {cfg.handoff.effective} ({cfg.handoff.reason})")
    print(f"  Forecast horizon:     {cfg.horizon_turns} turns")
    print(f"  Min history tokens:   {cfg.min_history_tokens:,}")
    print(f"  Min savings gate:     {fmt_usd(cfg.min_savings_usd)} AND {cfg.min_savings_pct:.0f}%")
    print(f"  Topic drift trigger:  >= {cfg.drift_threshold:.2f}")
    print(f"  Cache TTL if unknown: {cfg.cache_ttl_seconds:.0f}s")
    print(f"  Handoff Pak dir:      {cfg.resolved_handoff_dir()}")
    print()
    if scan.get("available") is False:
        print("Recent Session Scan: unavailable")
        if scan.get("reason") == "no_request_times":
            print("  The requests in the ledger have no times. Use --all to scan without a period.")
        else:
            print("  The request ledger cannot be read.")
        return 0
    win = "all time" if hours <= 0 else f"last {hours}h"
    if hours <= 0 and scan.get("complete") is False:
        since = _clean_status_text(scan.get("scanned_from") or "an unknown time")
        win = f"newest requests, since {since}"
    print(f"Recent Session Scan ({win}):")
    print(f"  Sessions scanned:     {scan['sessions_scanned']:,}")
    cand = int(scan["reroute_candidates"])
    cand_s = style(f"{cand:,}", "bold_warn" if cand > 0 else "ok")
    print(f"  Reroute candidates:   {cand_s}")
    saveable = float(scan["estimated_saveable_usd"])
    print(
        f"  Estimated saveable:   {style(fmt_usd(saveable), 'bold_ok' if saveable > 0 else 'dim')}"
    )
    if scan["sessions"]:
        print()
        rows: list[list[str]] = []
        for s in scan["sessions"][:10]:
            sid = _clean_status_text(s["session_id"])
            sid_disp = sid if len(sid) <= 18 else sid[:15] + "..."
            mod = _clean_status_text(s["model"] or "default")[:22]
            cstate = str(s["cache_state"])
            c_role = "ok" if cstate == "warm" else ("warn" if cstate == "expired" else "dim")
            act = str(s["action"])
            a_role = "bold_warn" if act in ("reroute", "warn_reroute") else "ok"
            rows.append(
                [
                    sid_disp,
                    mod,
                    f"{int(s['latest_input_tokens']):,}",
                    style(cstate, c_role),
                    style(act, a_role),
                    fmt_usd(float(s["savings_usd"])),
                ]
            )
        for line in render_table(
            ["Session", "Model", "In Tokens", "Cache", "Action", "Est. Save"],
            rows,
            alignments=["l", "l", "r", "l", "l", "r"],
        ):
            print(line)
        # Display cleanup can change an ID. Never recommend a different session.
        top_sid = scan["sessions"][0]["session_id"]
        # Older argparse versions consume a literal "--" even with --session=.
        if isinstance(top_sid, str) and top_sid != "--" and _clean_status_text(top_sid) == top_sid:
            separator = "=" if top_sid.startswith("-") else " "
            hint = (
                f"tokenpak reroute check --session{separator}{shlex.quote(top_sid)}",
                "inspect turn-by-turn break-even curve",
            )
        else:
            hint = ("tokenpak reroute status --json", "session ID cannot be shown as a command")
        for line in next_steps(
            [
                hint,
                ("TOKENPAK_REROUTE_MODE=enforce", "auto-pause with HTTP 402 + Handoff Pak"),
                ("tokenpak cache-audit", "inspect prompt-cache hit rate & invalidations"),
            ]
        ):
            print(line)
    else:
        for line in next_steps(
            [
                (
                    "tokenpak reroute simulate --history-tokens 80000 --cache expired",
                    "run offline break-even simulation",
                ),
                ("tokenpak start", "start the local proxy to track live sessions"),
            ],
            title="No recent sessions recorded yet. Try:",
        ):
            print(line)
    return 0


def _dlp_mode_refused(args: argparse.Namespace) -> bool:
    """Say that no handoff is made while the scanner mode is a wrong value."""
    from tokenpak.proxy._retention_policy import _dlp_mode_error

    error = _dlp_mode_error()
    if error is None:
        return False
    if getattr(args, "json", False):
        print(json.dumps({"status": "rejected", "reason": "invalid_dlp_mode"}, indent=2))
    print(f"No handoff was made. {error}", file=sys.stderr)
    return True


def cmd_reroute_check(args: argparse.Namespace) -> int:
    from tokenpak.proxy.reroute import (
        _read_session_cache_context,
        checked_decision,
        evaluate_reroute,
        load_reroute_config,
    )

    if getattr(args, "pack", False) and _dlp_mode_refused(args):
        return 1
    try:
        payload, raw = _load_request_json(getattr(args, "request_json", None))
    except Exception as exc:
        print(f"Error loading request JSON: {exc}", file=sys.stderr)
        return 1

    if getattr(args, "model", None):
        payload["model"] = args.model
    prompt = getattr(args, "prompt", None)
    inputs = payload.get("input")
    if "messages" not in payload and isinstance(inputs, (str, list)):
        # A Responses request keeps its turns in ``input``; adding ``messages``
        # would hide them, including a leading [TPK: reroute=skip].
        if prompt:
            turns = [{"role": "user", "content": inputs}] if isinstance(inputs, str) else inputs
            payload["input"] = [*turns, {"role": "user", "content": prompt}]
    elif prompt:
        msgs = list(payload.get("messages") or [])
        msgs.append({"role": "user", "content": prompt})
        payload["messages"] = msgs
    elif "messages" not in payload:
        payload["messages"] = []

    cache_arg = getattr(args, "cache", "auto")
    cache_override: Optional[CacheWarmth] = None if cache_arg == "auto" else cache_arg
    db_path = Path(args.db) if getattr(args, "db", None) else _default_monitor_db()

    session = getattr(args, "session", "") or ""
    if not payload.get("model"):
        # Each model has its own cache, so the model of the session counts.
        last_model = _read_session_cache_context(db_path, session)[3]
        payload["model"] = last_model or "claude-sonnet-4-6"

    from dataclasses import replace as _dc_replace

    cfg = _dc_replace(load_reroute_config(), write_handoff_pak=False)
    pack = bool(getattr(args, "pack", False))
    text = f"[{raw},{json.dumps(payload)}]"  # The payload also has the options.
    decision = evaluate_reroute(
        payload,
        db_path=db_path,
        session_id=session,
        config=cfg,
        cache_state_override=cache_override,
        history_tokens_override=getattr(args, "history_tokens", None),
        system_tokens_override=getattr(args, "system_tokens", None),
        drift_override=getattr(args, "drift", None),
        horizon_turns_override=getattr(args, "horizon", None),
        include_handoff=pack,
        request_text=text,
    )
    if not pack:
        decision = checked_decision(decision, payload, build=False, request_text=text)

    reader_caps_path = getattr(args, "reader_capabilities", None)
    authz_rec_path = getattr(args, "authorization_record", None)
    as_json = bool(getattr(args, "json", False))
    explicit_gate = reader_caps_path is not None or authz_rec_path is not None

    if as_json or explicit_gate:
        out_dict = decision.to_dict()
        pak_dict = out_dict.get("tip_handoff_pak")
        if isinstance(pak_dict, dict) or explicit_gate:
            from tokenpak.protocol._handoff_limits import ExportControlError

            try:
                gate_mode, gated_pak, authz_req = _gate_cli_pak_export(
                    pak_dict if isinstance(pak_dict, dict) else {},
                    session_id=session,
                    reader_caps_path=reader_caps_path,
                    authz_rec_path=authz_rec_path,
                )
            except ExportControlError as exc:
                if as_json:
                    print(json.dumps({"status": "rejected", "reason": exc.code}, indent=2))
                else:
                    print(f"Handoff export refused ({exc.code}).", file=sys.stderr)
                return 1
            if gate_mode == "omit":
                out_dict.pop("tip_handoff_pak", None)
                out_dict["authorization_required"] = True
                out_dict["pak_omitted_reason"] = "authorization_export_gate_required"
            elif gate_mode == "gated":
                out_dict["tip_handoff_pak"] = gated_pak
                out_dict["authorization_required"] = True
            elif authz_req is False and as_json and isinstance(pak_dict, dict):
                out_dict["authorization_required"] = False
        if as_json:
            print(json.dumps(out_dict, indent=2))
            return 0

    print(_format_decision(decision, show_curve=True, show_pack=bool(getattr(args, "pack", False))))
    return 0


def cmd_reroute_simulate(args: argparse.Namespace) -> int:
    from tokenpak.proxy.reroute import evaluate_reroute, load_reroute_config

    cfg = load_reroute_config()
    payload = {
        "model": args.model,
        "messages": [],
    }
    decision = evaluate_reroute(
        payload,
        db_path=None,
        session_id="simulation",
        config=cfg,
        cache_state_override=args.cache,
        history_tokens_override=args.history_tokens,
        system_tokens_override=args.system_tokens,
        current_turn_tokens_override=args.current_tokens,
        drift_override=args.drift,
        horizon_turns_override=args.horizon,
        include_handoff=False,
    )

    if getattr(args, "json", False):
        print(json.dumps(decision.to_dict(), indent=2))
        return 0

    print(_format_decision(decision, show_curve=True, show_pack=False))
    return 0


def cmd_reroute_pack(args: argparse.Namespace) -> int:
    from tokenpak.proxy.reroute import (
        OMITTED_REASON,
        checked_decision,
        evaluate_reroute,
        load_reroute_config,
    )

    if _dlp_mode_refused(args):
        return 1
    try:
        payload, raw = _load_request_json(args.request_json)
    except Exception as exc:
        print(f"Error loading request JSON: {exc}", file=sys.stderr)
        return 1

    if getattr(args, "model", None):
        payload["model"] = args.model
    from dataclasses import replace as _dc_replace

    reader_caps_path = getattr(args, "reader_capabilities", None)
    authz_rec_path = getattr(args, "authorization_record", None)
    explicit_gate = reader_caps_path is not None or authz_rec_path is not None
    pack_cfg = load_reroute_config()
    if explicit_gate:
        pack_cfg = _dc_replace(pack_cfg, write_handoff_pak=False)

    raw_session = getattr(args, "session", None)
    if explicit_gate:
        # Explicit gated exports MUST NOT manufacture a default 'cli' session ID.
        session_id = raw_session if isinstance(raw_session, str) else ""
    else:
        session_id = raw_session or "cli"
    text = f"[{raw},{json.dumps(payload)}]"  # The payload also has the options.
    decision = evaluate_reroute(
        payload,
        db_path=None,
        session_id=session_id,
        config=pack_cfg,
        include_handoff=True,
        request_text=text,
    )
    if OMITTED_REASON not in decision.reasons and decision.seed_prompt is None:
        # The session can continue, but the user asked for a handoff.
        decision = checked_decision(decision, payload, request_text=text)
    if OMITTED_REASON in decision.reasons:
        print(
            "No Handoff Pak: the request holds a credential, or the credential check failed "
            f"({decision.reasons[-1]}).",
            file=sys.stderr,
        )
        return 1
    pak_dict = decision.tip_handoff_pak or {}
    seed_prompt = decision.seed_prompt
    as_json = bool(getattr(args, "json", False))
    out_path = getattr(args, "out", None)

    gate_mode = "pass"
    emitted_pak: Optional[dict[str, Any]] = pak_dict
    authz_required = False
    if out_path or as_json or explicit_gate:
        from tokenpak.protocol._handoff_limits import ExportControlError

        try:
            gate_mode, emitted_pak, authz_required = _gate_cli_pak_export(
                pak_dict,
                session_id=session_id,
                reader_caps_path=reader_caps_path,
                authz_rec_path=authz_rec_path,
            )
        except ExportControlError as exc:
            if as_json:
                print(json.dumps({"status": "rejected", "reason": exc.code}, indent=2))
            else:
                print(f"Handoff export refused ({exc.code}).", file=sys.stderr)
            return 1

    if out_path:
        if gate_mode == "omit":
            out_payload: dict[str, Any] = {
                "seed_prompt": seed_prompt,
                "authorization_required": True,
                "pak_omitted_reason": "authorization_export_gate_required",
                "reroute_metadata": pak_dict.get("reroute_metadata"),
            }
        else:
            out_payload = {"pak": emitted_pak, "seed_prompt": seed_prompt}
        Path(out_path).write_text(json.dumps(out_payload, indent=2), encoding="utf-8")

    if getattr(args, "prompt_only", False):
        print(seed_prompt)
        return 0

    if as_json:
        decision_dict = decision.to_dict()
        json_payload: dict[str, Any] = {
            "seed_prompt": seed_prompt,
            "decision": decision_dict,
            "written_to": out_path,
            "authorization_required": authz_required,
        }
        if gate_mode == "omit":
            decision_dict.pop("tip_handoff_pak", None)
            json_payload["pak_omitted_reason"] = "authorization_export_gate_required"
            json_payload["reroute_metadata"] = pak_dict.get("reroute_metadata")
        else:
            if gate_mode == "gated":
                decision_dict["tip_handoff_pak"] = emitted_pak
            json_payload["pak"] = emitted_pak
        print(json.dumps(json_payload, indent=2))
        return 0

    print(f"Generated Handoff Pak: {pak_dict['pak_id']} ({pak_dict['pak_type']})")
    if out_path:
        print(f"Written to: {out_path}")
    print("-" * 64)
    print(seed_prompt)
    return 0


def _load_cli_export_gate_args(
    reader_path: Optional[str], authz_path: Optional[str]
) -> tuple[Any, Any, Optional[tuple[Any, ...]], bool]:
    """Load optional host-authenticated reader capabilities and authorization record JSON."""
    from datetime import datetime, timezone

    from tokenpak.protocol._handoff_limits import (
        Effect,
        ExportControlError,
        Instruction,
        ReaderCapabilities,
        Scope,
    )

    target_reader = None
    if reader_path is not None:
        try:
            if not isinstance(reader_path, str) or not reader_path.strip():
                raise ValueError("reader capabilities path must be non-empty")
            raw = json.loads(Path(reader_path).read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("reader capabilities must be a JSON object")
            reader_id = raw.get("reader_id", "")
            protocol_version = raw.get("protocol_version", "")
            if not isinstance(reader_id, str):
                raise ValueError("reader_id must be a string")
            if not isinstance(protocol_version, str):
                raise ValueError("protocol_version must be a string")
            caps_raw = raw.get("capabilities", [])
            if not isinstance(caps_raw, list) or not all(isinstance(c, str) for c in caps_raw):
                raise ValueError("capabilities must be a list of strings")
            enforces_raw = raw.get("enforces_restrictions", False)
            if type(enforces_raw) is not bool:
                raise ValueError("enforces_restrictions must be a boolean")
            max_schema_raw = raw.get("max_authorization_schema", 0)
            if type(max_schema_raw) is not int:
                raise ValueError("max_authorization_schema must be an integer")
            target_reader = ReaderCapabilities(
                reader_id=reader_id,
                protocol_version=protocol_version,
                capabilities=frozenset(caps_raw),
                enforces_restrictions=enforces_raw,
                max_authorization_schema=max_schema_raw,
            )
        except Exception as exc:
            raise ExportControlError(
                "invalid_reader_capabilities", f"Cannot load reader capabilities: {exc}"
            ) from None

    authz_scope = None
    authz_history: Optional[tuple[Any, ...]] = None
    authz_complete = False
    if authz_path is not None:
        try:
            if not isinstance(authz_path, str) or not authz_path.strip():
                raise ValueError("authorization record path must be non-empty")
            raw = json.loads(Path(authz_path).read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("authorization record must be a JSON object")
            s = raw.get("scope")
            if not isinstance(s, dict):
                raise ValueError("scope must be an object")
            for scope_field in ("project", "workspace", "recipient", "revision"):
                scope_val = s.get(scope_field, "")
                if not isinstance(scope_val, str):
                    raise ValueError(f"scope.{scope_field} must be a string")
            raw_source_session = s.get("source_session")
            if not isinstance(raw_source_session, str):
                raise ValueError("scope.source_session must be a string")
            authz_scope = Scope(
                project=s.get("project", ""),
                workspace=s.get("workspace", ""),
                recipient=s.get("recipient", ""),
                revision=s.get("revision", ""),
                source_session=raw_source_session,
            )
            authz_complete = raw.get("complete") is True
            rows = raw.get("history")
            if not isinstance(rows, list):
                raise ValueError("history must be a list")
            parsed_rows = []
            for item in rows:
                if not isinstance(item, dict) or not isinstance(item.get("effect"), dict):
                    raise ValueError("history entry malformed")
                exp_str = item.get("expires")
                if not isinstance(exp_str, str) or not exp_str.strip():
                    raise ValueError("expires must be an ISO-8601 timestamp with timezone")
                raw_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
                if raw_dt.tzinfo is None or raw_dt.utcoffset() is None:
                    raise ValueError("expires must include an explicit timezone")
                exp_dt = raw_dt.astimezone(timezone.utc)
                conds = item.get("conditions", [])
                if not isinstance(conds, list) or not all(isinstance(c, str) for c in conds):
                    raise ValueError("conditions must be a list of strings")
                role = item.get("role")
                turn = item.get("turn")
                authority = item.get("authority")
                eff_action = item["effect"].get("action")
                eff_target = item["effect"].get("target")
                state = item.get("state")
                supersedes = item.get("supersedes")
                if (
                    role not in ("user", "policy")
                    or type(turn) is not int
                    or not isinstance(authority, str)
                    or not isinstance(eff_action, str)
                    or not isinstance(eff_target, str)
                    or state not in ("withdrawn", "blocked", "limited", "lifted", "historical")
                    or (supersedes is not None and type(supersedes) is not int)
                ):
                    raise ValueError("history instruction fields invalid")
                parsed_rows.append(
                    Instruction(
                        role=role,  # type: ignore[arg-type]
                        turn=turn,
                        authority=authority,
                        effect=Effect(
                            action=eff_action,
                            target=eff_target,
                        ),
                        state=state,  # type: ignore[arg-type]
                        expires=exp_dt,
                        conditions=tuple(conds),
                        supersedes=supersedes,
                    )
                )
            authz_history = tuple(parsed_rows)
        except Exception as exc:
            raise ExportControlError(
                "invalid_authorization_history", f"Cannot load authorization record: {exc}"
            ) from None

    return target_reader, authz_scope, authz_history, authz_complete


def _gate_cli_pak_export(
    pak_dict: dict[str, Any],
    *,
    session_id: str,
    reader_caps_path: Optional[str],
    authz_rec_path: Optional[str],
) -> tuple[str, Optional[dict[str, Any]], bool]:
    """Apply the shared authorization/truncation export gate for CLI pack/check outputs.

    Returns ``(mode, pak_or_none, authorization_required)`` where ``mode`` is one of:
    - ``"pass"``: complete non-truncated selected Pak with no explicit gate flags.
    - ``"omit"``: authorization/truncation gate required and no gate flags supplied.
    - ``"gated"``: verified via :func:`export_handoff_for_reader` (``host_policy_gated``).
    """
    from tokenpak.protocol._handoff_limits import (
        ExportControlError,
        export_handoff_for_reader,
        requires_authorization_export,
    )

    requires_gate = requires_authorization_export(pak_dict)
    explicit_gate = reader_caps_path is not None or authz_rec_path is not None
    if not requires_gate and not explicit_gate:
        return "pass", pak_dict, False
    if not explicit_gate:
        return "omit", None, True

    t_reader, a_scope, a_hist, a_complete = _load_cli_export_gate_args(
        reader_caps_path, authz_rec_path
    )
    if t_reader is None or a_scope is None:
        raise ExportControlError(
            "incomplete_authorization_history",
            "Gated export requires both --reader-capabilities and --authorization-record.",
        )
    pak_meta = pak_dict.get("reroute_metadata") if isinstance(pak_dict, dict) else None
    pak_session = (
        pak_meta.get("source_session_id")
        if isinstance(pak_meta, dict) and isinstance(pak_meta.get("source_session_id"), str)
        else ""
    )
    if (
        not isinstance(session_id, str)
        or not session_id
        or session_id != session_id.strip()
        or not pak_session
        or pak_session != pak_session.strip()
        or pak_session != session_id
    ):
        raise ExportControlError(
            "source_session_required",
            "Gated export requires an exact, non-empty source_session_id matching the emitted "
            "Pak and authorization record.",
        )
    if a_scope.source_session != session_id:
        raise ExportControlError(
            "source_session_mismatch",
            "Authorization scope source_session does not match the handoff session.",
        )
    exported = export_handoff_for_reader(
        pak_dict,
        scope=a_scope,
        history=a_hist if a_hist is not None else (),
        complete=a_complete,
        reader=t_reader,
    )
    return "gated", exported, True


def _write_new_file(path: str, text: str) -> None:
    """Write *text* to a new file, complete or not at all. Never replace a file."""
    target = Path(path)
    fd, staged = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(staged, target)  # fails when the target exists
        except FileExistsError:
            raise
        except OSError:
            # A file system without hard links: reserve the name, then replace the empty file.
            os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            os.replace(staged, target)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(staged)


_TRANSFER_HINTS = {
    "commit_outcome_unknown": "The hold can be closed already. Try --retrieve before you go on.",
    "confirmation_digest_mismatch": "This is not the current preview. Run the preview again.",
    "destination_is_held_session": "Name a new session, not the one that has the held request.",
    "hold_already_transferred": "Show its handoff with --retrieve.",
    "hold_expired": "Send the request again in its session to get a new hold.",
    "invalid_destination": "Give the new session a name with --destination.",
    "output_exists": "The file of --out already exists. Choose a new file.",
    "transfer_not_found": "This hold has no committed transfer.",
    "no_task": "The held request shows no task, so the handoff cannot replace it.",
}


def _print_text(text: str) -> None:
    """Print also what the encoding of the terminal does not have."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(text.encode(encoding, "backslashreplace").decode(encoding))


def _transfer_command(args: argparse.Namespace, *options: tuple[str, str]) -> str:
    """The command that continues with the same files."""
    from tokenpak.proxy._handoff_transfer import transfer_command

    files = (("--db", args.db), ("--transfer-dir", args.transfer_dir))
    return transfer_command(*options, *files)


def _time_left(expires_at: float) -> str:
    left = max(0, int(expires_at - time.time()))
    return f"{left // 60} min {left % 60} s"


def _list_open_holds(args: argparse.Namespace, db_path: str) -> int:
    from tokenpak.proxy._handoff_transfer import open_holds

    holds = open_holds(db_path) if os.path.exists(db_path) else []
    if getattr(args, "json", False):
        print(json.dumps({"status": "open_holds", "holds": holds}, indent=2))
        return 0
    for hold in holds:
        model, session = (
            _clean_status_text(hold[key]) or "(not shown)" for key in ("model", "session_id")
        )
        _print_text(
            f"{hold['hold_id']}  {model}  session {session}  {_time_left(hold['expires_at'])} left"
        )
    print(
        "Preview one: tokenpak reroute transfer --hold-id ID --destination NEW-SESSION"
        if holds
        else "No held request waits for an answer."
    )
    return 0


def _held_session_cost(session_id: str) -> Optional[float]:
    """All recorded cost of the session, or ``None`` when it cannot be read."""
    from tokenpak.proxy.tokenpak_guard.session_state import session_cumulative_cost

    try:
        return session_cumulative_cost(session_id, window_seconds=10**12)
    except Exception:
        return None


def _cmd_reroute_transfer(args: argparse.Namespace) -> int:
    from tokenpak.protocol._handoff_limits import ExportControlError
    from tokenpak.proxy._handoff_transfer import (
        TransferBinding,
        TransferRejectedError,
        _requires_authorization_export,
        cancel_held_transfer,
        confirm_held_transfer,
        decline_held_transfer,
        export_transfer_for_reader,
        hold_store_path,
        preview_held_transfer,
        remove_ended_stages,
        retrieve_committed_transfer,
    )
    from tokenpak.proxy.tokenpak_guard.pending import HoldDataError

    db_path = hold_store_path(getattr(args, "db", None))
    if not args.hold_id:
        if any(getattr(args, m, False) for m in ("confirm", "decline", "cancel", "retrieve")):
            print("Error: this action requires --hold-id.", file=sys.stderr)
            return 2
        return _list_open_holds(args, db_path)
    # A wrong setting must not keep a hold open, so --cancel and --decline still work.
    ends = getattr(args, "cancel", False) or getattr(args, "decline", False)
    if not ends and _dlp_mode_refused(args):
        return 1
    hold_id = str(args.hold_id)
    transfer_dir = getattr(args, "transfer_dir", None)
    as_json = bool(getattr(args, "json", False))
    reader_caps_path = getattr(args, "reader_capabilities", None)
    authz_rec_path = getattr(args, "authorization_record", None)

    def refused(action: str, reason: str) -> int:
        if as_json:
            payload = {"status": "rejected", "reason": reason, "hold_id": hold_id}
            print(json.dumps(payload, indent=2))
        else:
            hint = _TRANSFER_HINTS.get(reason, "")
            print(f"Transfer {action} refused ({reason}). {hint}".rstrip(), file=sys.stderr)
        return 1

    # Checked before anything is committed. The write itself refuses a file made later.
    delivers = getattr(args, "retrieve", False) or getattr(args, "confirm", False)
    if delivers and getattr(args, "out", None) and os.path.lexists(args.out):
        return refused("delivery", "output_exists")

    if not os.path.exists(db_path):  # Opening it would make it.
        return refused("action", "hold_not_found")

    if getattr(args, "retrieve", False):
        found = retrieve_committed_transfer(
            hold_id, audit_db_path=db_path, transfer_dir=transfer_dir
        )
        if found is None:
            return refused("retrieval", "transfer_not_found")
        out_path = getattr(args, "out", None)
        out_pak = found.pak
        needs_machine_export = bool(out_path) or as_json
        if needs_machine_export and (
            _requires_authorization_export(found.pak)
            or reader_caps_path is not None
            or authz_rec_path is not None
        ):
            try:
                t_reader, a_scope, a_hist, a_complete = _load_cli_export_gate_args(
                    reader_caps_path, authz_rec_path
                )
                out_pak = export_transfer_for_reader(
                    found,
                    scope=a_scope,
                    history=a_hist if a_hist is not None else (),
                    complete=a_complete,
                    reader=t_reader,
                )
            except ExportControlError as exc:
                return refused("export", exc.code)
        if out_path:
            try:
                _write_new_file(
                    out_path,
                    json.dumps({"pak": out_pak, "seed_prompt": found.seed_prompt}, indent=2),
                )
            except OSError as exc:
                payload = {"status": "rejected", "reason": "output_failed", "hold_id": hold_id}
                if as_json:
                    print(json.dumps(payload, indent=2))
                else:
                    print(f"Cannot write {out_path} ({type(exc).__name__}).", file=sys.stderr)
                return 1
        if as_json:
            out_dict = found.to_dict()
            out_dict["pak"] = out_pak
            print(json.dumps(out_dict, indent=2))
        else:
            _print_text(found.seed_prompt)
        return 0

    if getattr(args, "cancel", False):
        try:
            res = cancel_held_transfer(
                hold_id,
                audit_db_path=db_path,
                expected_generation=getattr(args, "generation", None),
            )
        except (TransferRejectedError, HoldDataError) as exc:
            return refused("cancel", exc.code)
        if as_json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(f"{res.status}: {res.reason} ({res.hold_id})")
        return 0 if res.status == "cancelled" else 1

    if getattr(args, "decline", False):
        try:
            res = decline_held_transfer(hold_id, audit_db_path=db_path)
        except (TransferRejectedError, HoldDataError) as exc:
            return refused("decline", exc.code)
        if as_json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(f"{res.status}: {res.reason} ({res.hold_id})")
        return 0 if res.status == "declined" else 1

    destination = getattr(args, "destination", None) or ""
    if getattr(args, "confirm", False):
        generation = getattr(args, "generation", None)
        seed_digest = getattr(args, "seed_digest", None) or ""
        expires_at = getattr(args, "expires_at", None)
        confirmation_digest = getattr(args, "confirmation_digest", None) or ""
        complete = generation is not None and bool(seed_digest) and expires_at is not None
        partial = generation is not None or bool(seed_digest) or expires_at is not None
        if not destination or not confirmation_digest or partial != complete:
            print(
                "Error: --confirm requires --destination and --confirmation-digest. "
                "--generation, --seed-digest and --expires-at go together.",
                file=sys.stderr,
            )
            return 2
        if complete:
            binding = TransferBinding(
                hold_id=hold_id,
                generation=int(generation),
                seed_digest=str(seed_digest),
                destination=str(destination),
                expires_at=float(expires_at),
                confirmation_digest=str(confirmation_digest),
            )
        else:
            # The digest covers the other values. The confirm compares it with this new preview.
            try:
                current = preview_held_transfer(
                    hold_id, destination=destination, audit_db_path=db_path
                )
            except TransferRejectedError as exc:
                remove_ended_stages(db_path, transfer_dir)
                return refused("confirm", exc.code)
            binding = replace(current.binding, confirmation_digest=confirmation_digest)
        try:
            t_reader, a_scope, a_hist, a_complete = _load_cli_export_gate_args(
                reader_caps_path, authz_rec_path
            )
        except ExportControlError as exc:
            return refused("export", exc.code)
        out_path = getattr(args, "out", None)
        deliver_fn = None
        if out_path:

            def _deliver_file(committed: Any) -> None:
                _write_new_file(
                    out_path,
                    json.dumps(
                        {"pak": committed.pak, "seed_prompt": committed.seed_prompt}, indent=2
                    ),
                )

            deliver_fn = _deliver_file
        try:
            res = confirm_held_transfer(
                binding,
                expected_destination=str(destination),
                audit_db_path=db_path,
                transfer_dir=transfer_dir,
                deliver=deliver_fn,
                target_reader=t_reader,
                authorization_scope=a_scope,
                authorization_history=a_hist,
                authorization_complete=a_complete,
            )
        except (TransferRejectedError, HoldDataError) as exc:
            return refused("confirm", exc.code)
        if as_json:
            print(json.dumps(res.to_dict(), indent=2))
        elif res.status == "rejected":
            return refused("confirm", res.reason)
        else:
            print(f"{res.status}: {res.reason} ({res.hold_id})")
            again = _transfer_command(args, ("--hold-id", hold_id)) + " --retrieve"
            try:
                seed = retrieve_committed_transfer(
                    hold_id, audit_db_path=db_path, transfer_dir=transfer_dir
                )
            except Exception:
                seed = None
            if seed is None:
                print(f"The held request is closed. Show the handoff with: {again}")
                return 1
            print("Paste this into a new session, not into a new conversation of the old session.")
            print(f"To show it again: {again}")
            print("-" * 64)
            _print_text(seed.seed_prompt)
        return 0 if res.status == "transferred" else 1

    # Default action: offline local preview (sends nothing, writes no approval).
    try:
        preview = preview_held_transfer(
            hold_id,
            destination=destination,
            audit_db_path=db_path,
        )
    except TransferRejectedError as exc:
        return refused("preview", exc.code)
    cost = _held_session_cost(preview.session_id)
    if as_json:
        payload = preview.to_dict()
        payload["has_task"] = preview.has_task
        payload["held_session_cost_usd"] = cost
        requires_gate = _requires_authorization_export(preview.pak)
        explicit_gate = reader_caps_path is not None or authz_rec_path is not None
        payload["authorization_required"] = requires_gate or explicit_gate
        if requires_gate or explicit_gate:
            if explicit_gate:
                from tokenpak.proxy._handoff_transfer import CommittedTransfer

                try:
                    t_reader, a_scope, a_hist, a_complete = _load_cli_export_gate_args(
                        reader_caps_path, authz_rec_path
                    )
                    preview_snapshot = CommittedTransfer(
                        hold_id=preview.binding.hold_id,
                        session_id=preview.session_id,
                        generation=preview.binding.generation,
                        destination=preview.binding.destination,
                        seed_digest=preview.binding.seed_digest,
                        confirmation_digest=preview.binding.confirmation_digest,
                        pak=preview.pak,
                        seed_prompt=preview.seed_prompt,
                        committed_at=0.0,
                        delivery_status="none",
                        delivery_error="",
                        approvals_transferred=False,
                    )
                    payload["pak"] = export_transfer_for_reader(
                        preview_snapshot,
                        scope=a_scope,
                        history=a_hist if a_hist is not None else (),
                        complete=a_complete,
                        reader=t_reader,
                    )
                except ExportControlError as exc:
                    return refused("export", exc.code)
            else:
                # Never emit a portable ungated authorization-controlled Pak in preview JSON.
                payload.pop("pak", None)
                payload["pak_omitted_reason"] = "authorization_export_gate_required"
        print(json.dumps(payload, indent=2))
    else:
        b = preview.binding
        _print_text(f"Offline Transfer Preview: hold={b.hold_id} dest={b.destination}")
        print("-" * 64)
        _print_text(preview.seed_prompt)
        print("-" * 64)
        shown = "not known" if cost is None else f"${cost:.2f} (estimate)"
        print(f"Cost of the held session until now: {shown}. The new session starts its own total.")
        print("A session limit starts again there. Rolling limits continue.")
        if preview.has_task:
            until = time.strftime("%H:%M:%S", time.localtime(b.expires_at))
            print(f"Nothing is sent. Confirm until {until} ({_time_left(b.expires_at)} left):")
            digest = ("--confirmation-digest", b.confirmation_digest)
            command = ("--hold-id", b.hold_id), ("--destination", b.destination), digest
            _print_text(_transfer_command(args, *command) + " --confirm")
        else:
            print(f"This handoff cannot be confirmed. {_TRANSFER_HINTS['no_task']}")
    return 0


def build_reroute_parser(sub: Any) -> None:
    """Register the ``tokenpak reroute`` subcommand family on ``sub``."""
    p_rr = sub.add_parser(
        "reroute",
        help="Automatic continue-vs-cold-start session forecasting and Handoff Pak generator",
        description=(
            "Session Reroute: compare continuing a warm/expired/cold cached session "
            "against cold-starting a fresh session seeded with a compact Handoff Pak."
        ),
    )
    rrsub = p_rr.add_subparsers(dest="reroute_action", required=False)

    # status (also default action)
    p_status = rrsub.add_parser(
        "status",
        help="Show active reroute config and scan monitor.db for reroute opportunities",
    )
    p_status.add_argument(
        "--hours", type=int, default=24, help="Lookback window in hours (default 24)"
    )
    p_status.add_argument(
        "--all",
        action="store_true",
        help="Scan the newest 100,000 answered requests with a session name",
    )
    p_status.add_argument("--db", default=None, help="Path to monitor.db")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")
    p_status.set_defaults(func=cmd_reroute_status)

    # check
    p_check = rrsub.add_parser(
        "check",
        help="Evaluate a session or /v1/messages JSON payload for continue-vs-cold-start economics",
    )
    p_check.add_argument(
        "--request-json", default=None, help="Path to /v1/messages JSON file (or '-' for stdin)"
    )
    p_check.add_argument(
        "--session", default="", help="Session ID to read cache state from monitor.db"
    )
    p_check.add_argument("--model", default=None, help="Model ID override (e.g. claude-sonnet-4-6)")
    p_check.add_argument(
        "--prompt", default=None, help="Candidate next user message for topic-drift check"
    )
    p_check.add_argument(
        "--history-tokens", type=int, default=None, help="Override accumulated history tokens"
    )
    p_check.add_argument(
        "--system-tokens", type=int, default=None, help="Override system/tool prefix tokens"
    )
    p_check.add_argument(
        "--cache",
        choices=("auto", "warm", "expired", "cold"),
        default="auto",
        help="Cache warmth state (default: auto from monitor.db / cache_control)",
    )
    p_check.add_argument(
        "--drift", type=float, default=None, help="Explicit topic drift override (0.0-1.0)"
    )
    p_check.add_argument("--horizon", type=int, default=None, help="Forecast horizon in turns")
    p_check.add_argument("--db", default=None, help="Path to monitor.db")
    p_check.add_argument(
        "--pack", action="store_true", help="Print generated Handoff Pak seed prompt"
    )
    p_check.add_argument(
        "--reader-capabilities",
        default=None,
        help="Optional JSON file with host-authenticated target reader capabilities for gated export",
    )
    p_check.add_argument(
        "--authorization-record",
        default=None,
        help="Optional JSON file with host-authenticated authorization scope and history",
    )
    p_check.add_argument("--json", action="store_true", help="Emit JSON output")
    p_check.set_defaults(func=cmd_reroute_check)

    # simulate
    p_sim = rrsub.add_parser(
        "simulate",
        help="Run an offline turn-by-turn break-even simulation (warm vs expired vs cold cache)",
    )
    p_sim.add_argument(
        "--history-tokens",
        type=int,
        default=60_000,
        help="Accumulated conversation history tokens (default: 60000)",
    )
    p_sim.add_argument(
        "--system-tokens",
        type=int,
        default=8_000,
        help="Static system prompt + tool schema tokens (default: 8000)",
    )
    p_sim.add_argument(
        "--current-tokens",
        type=int,
        default=400,
        help="Current turn prompt tokens (default: 400)",
    )
    p_sim.add_argument(
        "--model",
        default="claude-sonnet-4-6",
        help="Model ID for provider pricing (default: claude-sonnet-4-6)",
    )
    p_sim.add_argument(
        "--cache",
        choices=("warm", "expired", "cold"),
        default="warm",
        help="Simulated cache state (default: warm)",
    )
    p_sim.add_argument(
        "--drift",
        type=float,
        default=0.0,
        help="Simulated topic drift score 0.0 (on-topic) to 1.0 (full pivot)",
    )
    p_sim.add_argument(
        "--horizon", type=int, default=8, help="Number of upcoming turns to simulate (default: 8)"
    )
    p_sim.add_argument("--json", action="store_true", help="Emit JSON output")
    p_sim.set_defaults(func=cmd_reroute_simulate)

    # pack
    p_pack = rrsub.add_parser(
        "pack",
        help="Generate a validated Handoff Pak + seed prompt from a /v1/messages JSON payload",
    )
    p_pack.add_argument(
        "--request-json", required=True, help="Path to /v1/messages JSON file (or '-' for stdin)"
    )
    p_pack.add_argument("--session", default="", help="Source session ID")
    p_pack.add_argument("--model", default=None, help="Optional model ID override")
    p_pack.add_argument("--out", default=None, help="Optional output file path (.pak.json)")
    p_pack.add_argument(
        "--prompt-only", action="store_true", help="Print only the paste-ready seed prompt"
    )
    p_pack.add_argument(
        "--reader-capabilities",
        default=None,
        help="Optional JSON file with host-authenticated target reader capabilities for gated export",
    )
    p_pack.add_argument(
        "--authorization-record",
        default=None,
        help="Optional JSON file with host-authenticated authorization scope and history",
    )
    p_pack.add_argument("--json", action="store_true", help="Emit JSON output")
    p_pack.set_defaults(func=cmd_reroute_pack)

    # transfer (offline local preview & confirmed mutually-exclusive held-request handoff)
    p_xfer = rrsub.add_parser(
        "transfer",
        help="Offline local preview or confirmed mutually-exclusive handoff of a held request",
    )
    p_xfer.add_argument(
        "--hold-id", default="", help="Pending hold ID (tpg_...). Without it, list the open holds"
    )
    p_xfer.add_argument(
        "--destination", default="", help="Name of the new session, not the held session"
    )
    mode_grp = p_xfer.add_mutually_exclusive_group()
    mode_grp.add_argument(
        "--preview", action="store_true", help="Build an ephemeral local preview (default)"
    )
    mode_grp.add_argument(
        "--confirm",
        action="store_true",
        help="Commit the previewed transfer: needs --destination and --confirmation-digest",
    )
    mode_grp.add_argument(
        "--decline",
        action="store_true",
        help="Decline transfer and leave the hold pending",
    )
    mode_grp.add_argument(
        "--cancel",
        action="store_true",
        help="Cancel the held request and end both replay and transfer",
    )
    mode_grp.add_argument(
        "--retrieve",
        action="store_true",
        help=(
            "Retrieve the committed seed for an already-transferred hold "
            "(plain output prints human-readable seed_prompt; --json/--out enforce export gating)"
        ),
    )
    p_xfer.add_argument("--generation", type=int, default=None, help="Bound hold generation")
    p_xfer.add_argument("--seed-digest", default="", help="Bound SHA-256 seed digest")
    p_xfer.add_argument("--expires-at", type=float, default=None, help="Bound hold expiry epoch")
    p_xfer.add_argument(
        "--confirmation-digest",
        default="",
        help="Authoritative SHA-256 binding hold ID, generation, seed digest, destination, and expiry",
    )
    p_xfer.add_argument("--db", default=None, help="Path to spend_guard.db")
    p_xfer.add_argument(
        "--transfer-dir", default=None, help="Directory for committed transfer seeds"
    )
    p_xfer.add_argument("--out", default=None, help="Optional file destination for seed delivery")
    p_xfer.add_argument(
        "--reader-capabilities",
        default=None,
        help="Optional JSON file with host-authenticated target reader capabilities for gated export",
    )
    p_xfer.add_argument(
        "--authorization-record",
        default=None,
        help="Optional JSON file with host-authenticated authorization scope and history",
    )
    p_xfer.add_argument("--json", action="store_true", help="Emit JSON output")
    p_xfer.set_defaults(func=_cmd_reroute_transfer)

    # Default when `tokenpak reroute` is invoked with no subcommand -> status
    p_rr.add_argument("--hours", type=int, default=24, help=argparse.SUPPRESS)
    p_rr.add_argument("--all", action="store_true", help=argparse.SUPPRESS)
    p_rr.add_argument("--db", default=None, help=argparse.SUPPRESS)
    p_rr.add_argument("--json", action="store_true", help="Emit JSON output")
    p_rr.set_defaults(func=cmd_reroute_status)


__all__ = [
    "build_reroute_parser",
    "cmd_reroute_check",
    "cmd_reroute_pack",
    "cmd_reroute_simulate",
    "cmd_reroute_status",
]

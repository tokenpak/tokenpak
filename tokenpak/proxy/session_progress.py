"""Read an explicitly supplied native Codex transcript without exporting its contents."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import Any

from tokenpak.services.optimization.verified_context import digest, parse_json


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            item["text"]
            for item in value
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
    return ""


def _ms(event: dict[str, Any]) -> int:
    stamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("timezone required")
    return int(stamp.timestamp() * 1000)


def _criteria(plan: dict[str, Any] | None) -> dict[str, tuple[str, bool, int]]:
    if plan is None:
        return {}
    rules = {}
    ids = set()
    if not isinstance(plan["milestones"], list) or not 1 <= len(plan["milestones"]) <= 100:
        raise ValueError("invalid milestones")
    for item in plan["milestones"]:
        key = item["id"]
        weight = item.get("weight", 1)
        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key)
            or key in ids
            or type(weight) is not int
            or not 1 <= weight <= 1000
        ):
            raise ValueError("ambiguous milestone")
        ids.add(key)
        for field, passed in (("pass_line", True), ("reopen_line", False)):
            line = item[field]
            if (
                not isinstance(line, str)
                or not line.strip()
                or line.splitlines() != [line]
                or len(line) > 500
                or line in rules
            ):
                raise ValueError("ambiguous output marker")
            rules[line] = (key, passed, weight)
    return rules


def read_tasks(
    lines: Iterable[bytes],
    *,
    role: str,
    plan: dict[str, Any] | None = None,
    completed_only: bool = False,
) -> Iterator[dict[str, Any]]:
    """Yield complete tasks and, at EOF, the current one. No speculative completion.

    A profile applies to its own request only. Each snapshot includes signals
    observed up to its counter and never depends on later tool results.
    """
    rules = _criteria(plan)
    weights = {key: weight for key, _, weight in rules.values()}
    if not isinstance(role, str) or not role.strip():
        raise ValueError("role required")
    session = None
    last = (0, 0, 0)
    task = None
    for raw in lines:
        if len(raw) > 16_000_000:
            raise ValueError("oversized event")
        event = parse_json(raw.decode("utf-8"))
        kind = event["type"]
        p = event["payload"]
        tag = p.get("type")
        if kind == "session_meta":
            if session is not None or p.get("forked_from_id") or not p.get("id"):
                raise ValueError("expected one non-forked session")
            session = p["id"]
            continue
        if not session:
            raise ValueError("missing session")
        if kind == "event_msg" and tag == "task_started":
            task = dict(session=session, role=role, start=_ms(event), calls=[], activity=[])
            turn = p.get("turn_id")
            pending = set()
            settings = set()
            done = set()
            reopened = set()
            valid = True
            request = ""
            started = False
            tools = errors = tool_chars = updates = hits = 0
            phase = "start"
            continue
        if kind == "event_msg" and tag == "token_count" and p.get("info"):
            usage = p["info"]["total_token_usage"]
            current = (
                usage["input_tokens"],
                usage["output_tokens"],
                usage.get("cached_input_tokens", 0),
            )
            if any(type(n) is not int or n < 0 for n in current):
                raise ValueError("invalid usage")
            inp, out, cached = (x - y for x, y in zip(current, last))
            last = current
            if task is None:
                continue
            if min(inp, out, cached) < 0 or cached > inp:
                valid = False
            if inp + out > 0:
                started = True
                task["calls"].append(inp + out)
                task["activity"].append(
                    dict(
                        input=inp,
                        output=out,
                        cached=cached,
                        request_chars=len(request),
                        tools=tools,
                        errors=errors,
                        tool_chars=tool_chars,
                        updates=updates,
                        phase=phase,
                    )
                )
            continue
        if task is None:
            continue
        if kind == "turn_context":
            if p.get("model") and p.get("effort"):
                settings.add((p["model"], p["effort"]))
                task.update(model=p["model"], effort=p["effort"])
        elif kind == "response_item" and tag == "message":
            if p.get("role") == "user":
                message = _text(p.get("content"))
                if started and message.strip():
                    # Work added after the plan was pinned invalidates its scope.
                    task["changed"] = True
                elif message.strip():
                    request = message
            elif p.get("role") == "assistant":
                if p.get("phase") == "final_answer":
                    phase = "final"
                elif p.get("phase") == "commentary":
                    updates += 1
        elif kind == "response_item" and tag in ("function_call", "custom_tool_call"):
            started = True
            if p.get("call_id"):
                pending.add(p["call_id"])
        elif kind == "response_item" and tag in ("function_call_output", "custom_tool_call_output"):
            if p.get("call_id") not in pending:
                continue
            pending.remove(p["call_id"])
            text = _text(p.get("output"))
            tools += 1
            tool_chars += len(text)
            # These are weak workload signals. They never approve a milestone.
            if re.search(
                r"(?im)\b(?:[1-9]\d* failed|exit_code\W+[1-9]|exited with code [1-9]|traceback \(most recent call last\))",
                text,
            ):
                phase = "repair"
                errors += 1
            elif re.search(r"(?i)\b(?:\d+ passed|all checks passed)\b", text):
                phase = "checks"
            else:
                phase = "work"
            if rules:
                # One contradictory output cannot both reopen and clear the
                # same check. Only a later clean result can clear it.
                failures = set()
                for line in text.splitlines():
                    if line in rules:
                        key, passed, _ = rules[line]
                        hits += 1
                        if passed and phase != "repair":
                            done.add(key)
                            reopened.discard(key)
                        else:
                            failures.add(key)
                reopened.update(failures)
                done.difference_update(failures)
        elif kind == "event_msg" and tag in ("task_complete", "turn_aborted", "task_aborted"):
            if (
                tag == "task_complete"
                and valid
                and task["calls"]
                and len(settings) == 1
                and (not turn or p.get("turn_id") == turn)
            ):
                task["end"] = _ms(event)
                task["status"] = "completed"
                yield task
            task = None
    if task is not None and not completed_only:
        if not valid or len(settings) != 1 or not task["calls"] or not request:
            raise ValueError("incomplete or inconsistent active task")
        task["status"] = "active"
        task["request_sha256"] = digest(request)
        task["pending_tools"] = len(pending)
        task["phase"] = phase
        task["activity"][-1].update(
            tools=tools, errors=errors, tool_chars=tool_chars, updates=updates, phase=phase
        )
        if plan is not None:
            if (
                task.get("changed")
                or task["request_sha256"] != plan["request_sha256"]
                or session != plan["session"]
                or task["start"] != plan["start"]
            ):
                raise ValueError("stale progress criteria")
            completed = sum(weights[k] for k in done)
            task["progress"] = {
                "observed": sorted(done),
                "reopened": sorted(reopened),
                "outstanding": sorted(weights.keys() - done),
                "completed_weight": completed,
                "total_weight": sum(weights.values()),
                "matched_events": hits,
                "weighted_percent": round(100 * completed / sum(weights.values()), 2),
            }
        yield task

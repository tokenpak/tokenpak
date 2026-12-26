"""Check a local reroute Pak against an independently trusted work-item manifest.

The manifest, supplied by the caller, binds exact file bytes to the caller's
workspace and revision. No URL, path, or instruction in a Pak is followed.
Only allowlisted, verified fact lines leave this module.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from tokenpak.core._verified_json import digest, parse_json
from tokenpak.protocol.pak import Pak


def _utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(
        value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else "")
    )
    if stamp.tzinfo is None:
        raise ValueError("timezone required")
    return stamp.astimezone(timezone.utc)


def verify_handoff(
    wire: str,
    manifest: dict[str, Any],
    *,
    workspace: str,
    revision: str,
    session: str,
    records: dict[str, Any] | None = None,
    lookup: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Reject conflicts, even with matching recovery evidence. Recover omissions only."""
    scope = {"workspace": workspace, "revision": revision, "session": session}
    if not all(isinstance(s, str) and s.strip() for s in scope.values()):
        raise ValueError("empty scope")
    if any(manifest[k] != v for k, v in scope.items()) or digest(wire) != manifest["sha256"]:
        raise ValueError("scope or file mismatch")
    data = parse_json(wire)
    if "authorization_control" in data:
        raise ValueError("unsupported authorization control for v1 reader")
    pak = Pak.from_dict(data)
    meta = data["reroute_metadata"]
    if isinstance(meta, dict) and meta.get("objective_reason") == "instructions_changed":
        raise ValueError("authorization change requires policy-aware v2 reader")
    if (
        data["pak_type"] != "handoff"
        or data["status"] != "proposed"
        or data["authority"] != "llm_generated"
        or data["privacy"] != {"class": "local_only"}
        or data["retention"] != {"ttl": "session"}
        or data["anchors"] != []
        or data["relationships"]["conflicts_with"] != []
        or data["relationships"]["depends_on"] != []
        or data["relationships"]["supersedes"] != []
        or pak.source.platform != "tokenpak_reroute"
        or data["source"]["source_type"] != "llm_response"
        or pak.scope.project != session
        or meta["source_session_id"] != session
        or any(data.get(k, v) != v for k, v in scope.items())
        or pak.scope.topic != meta["topic_drift"]["label"]
        or pak.scope.topic not in ("on_topic", "partial_shift", "topic_pivot")
        or digest(pak.summary) != pak.source.source_hash
    ):
        raise ValueError("unsupported or inconsistent handoff")
    if not _utc(pak.source.created_at) <= datetime.now(timezone.utc) < _utc(manifest["expires"]):
        raise ValueError("invalid handoff time")
    required = manifest["required"]
    if not isinstance(required, dict) or not required:
        raise ValueError("no required evidence")
    if records is not None and (
        any(records[k] != v for k, v in scope.items())
        or not isinstance(records["facts"], dict)
        or records["facts"].keys() - required.keys()
    ):
        raise ValueError("invalid record set")
    # The builder can keep more request text in metadata than in the
    # summary. A repeated request is neither independent proof nor a
    # duplicate state claim. Any contradiction still blocks recovery.
    request = meta["next_task"]
    if not isinstance(request, str):
        raise ValueError("invalid next task")
    # Without a selected task, the metadata lists the requests to choose from.
    choices = meta.get("candidates", [])
    if not isinstance(choices, list) or not all(isinstance(text, str) for text in choices):
        raise ValueError("invalid candidates")
    for line in "\n".join([request, *choices]).splitlines():
        line = line.strip().removeprefix("- ").strip()
        label = re.match(r"[A-Za-z0-9_-]+", line)
        if label and label[0] in required and digest(line) != required[label[0]]:
            raise ValueError("conflicting evidence")

    # Only complete, standalone labelled lines are evidence.
    hits: dict[str, list[str]] = {}
    # A request can quote a decision. It cannot establish that decision.
    # Continue scanning requests for contradictions, including after the
    # request boundary. A topic pivot has no established-state section.
    in_state = False
    ended = False
    established = set()
    for line in pak.summary.splitlines():
        if line in ("Next request:", "Task:"):
            ended = True
            in_state = False
        if line == "Recent established state:" and not ended and pak.scope.topic != "topic_pivot":
            in_state = True
        line = line.strip().removeprefix("- ").strip()
        label = re.match(r"[A-Za-z0-9_-]+", line)
        if label and label[0] in required:
            hits.setdefault(label[0], []).append(line)
            if in_state:
                established.add(label[0])
    facts = {}
    recovered = []
    for key, expected in required.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", key):
            raise ValueError("invalid record ID")
        candidates = hits.get(key, [])
        extra = records["facts"].get(key) if records is not None else None
        if len(candidates) > 1 or (
            candidates
            and records is not None
            and key in records["facts"]
            and candidates[0] != extra
        ):
            raise ValueError("conflicting evidence")
        if candidates and digest(candidates[0]) != expected:
            raise ValueError("conflicting evidence")
    # Finish checking all locally visible conflicts before reading any snapshot.
    for key, expected in required.items():
        if key in established:
            fact = hits[key][0]
        elif records is not None and key in records["facts"]:
            fact = records["facts"][key]
        elif lookup is not None:
            fact = lookup(key)
        else:
            raise ValueError("missing evidence")
        if (
            not isinstance(fact, str)
            or not fact.startswith(key + " ")
            or not fact[len(key) :].strip()
            or fact.splitlines() != [fact]
            or len(fact) > 500
            or digest(fact) != expected
        ):
            raise ValueError("missing or invalid evidence")
        if key not in established:
            recovered.append(key)
        facts[key] = fact
    return {"status": "verified", "facts": facts, "recovered": recovered}

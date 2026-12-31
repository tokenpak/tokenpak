# SPDX-License-Identifier: Apache-2.0
"""The small local files that a footer redraw reads, and the two that it keeps.

Hooks, the status writer and the footer of one launch share a folder. A redraw reads
these files and nothing else: no database, no network, no other program.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import math
import os
import re
import stat
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple

from tokenpak.status._footer_config import replace_text
from tokenpak.status._footer_engine import DEFAULT_CACHE_TTL_SECONDS, _amount, _finite_number
from tokenpak.status.binding import ENV as SESSION_DIR_ENV
from tokenpak.status.binding import valid_session

__all__: list[str] = []

_BUDGET_SNAPSHOT_NAME = "footer_budget.json"
_MAX_JSON_BYTES = 1024 * 1024
#: The status writer marks its snapshot as valid for 10 seconds, but in an idle session
#: it writes a new one after 30. This keeps the last one until then.
SNAPSHOT_GRACE_SECONDS = 25.0


def _atomic_write_json(path: Path, data: dict[str, Any], *, wait: float = 0.0) -> None:
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        replace_text(path, json.dumps(data, separators=(",", ":")), wait=wait)


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        text = _read_small(path, _MAX_JSON_BYTES)
        parsed = None if text is None else json.loads(text)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_small(path: Path, limit: int) -> str | None:
    """The text of a regular file that is not larger than *limit* bytes."""
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def _resolve_session_dir(
    session_dir: Path | None,
    environ: Mapping[str, str],
) -> Path | None:
    if session_dir is not None:
        return session_dir
    raw = (environ.get(SESSION_DIR_ENV) or "").strip()
    return Path(raw) if raw else None


# -- The send clock ----------------------------------------------------------


def record_last_sent(session_id: str) -> None:
    """Record an allowed send in this launch, without the prompt or a transcript.

    Use a separate marker because the footer can rewrite the cache clock while
    the hook runs. A reply, a redraw and a cache hit cannot advance this clock.
    """
    directory = _resolve_session_dir(None, os.environ)
    if directory is None or not valid_session(session_id):
        return
    _atomic_write_json(
        directory / f"footer_sent_{session_id}.json",
        {"session_id": session_id, "sent_at": time.time()},
        # On Windows a redraw can have the file open. No later write brings this time back.
        wait=0.2,
    )


def read_last_sent(session_dir: Path | None, session_id: str) -> float | None:
    """Return only this conversation's send time, including on case-insensitive disks."""
    if session_dir is None or not valid_session(session_id):
        return None
    marker = _read_json_dict(session_dir / f"footer_sent_{session_id}.json")
    if marker is None or marker.get("session_id") != session_id:
        return None
    return _amount(marker.get("sent_at"))


# -- Today's spend, from the hooks --------------------------------------------


def record_budget_snapshot(
    session_dir: Path | None,
    *,
    daily_usd: float,
    budget_usd: float,
    now_epoch: float | None = None,
) -> None:
    """Persist today's daily spend from pre-send hooks for zero-SQLite footer reads."""
    if session_dir is None:
        return
    if not (math.isfinite(daily_usd) and daily_usd >= 0.0):
        return
    if not (math.isfinite(budget_usd) and budget_usd >= 0.0):
        return
    now = time.time() if now_epoch is None else now_epoch
    today = datetime.date.fromtimestamp(now).isoformat()
    _atomic_write_json(
        session_dir / _BUDGET_SNAPSHOT_NAME,
        {
            "date": today,
            "daily_usd": round(daily_usd, 6),
            "budget_usd": round(budget_usd, 6),
            "updated_at": round(now, 3),
        },
    )


def read_budget(
    session_dir: Path | None,
    configured_budget: float | None,
    now: float,
) -> tuple[float | None, float | None]:
    """Today's spend and the daily budget. A budget of ``0`` in the snapshot stays ``0``."""
    if session_dir is not None:
        snapshot = _read_json_dict(session_dir / _BUDGET_SNAPSHOT_NAME)
        today = datetime.date.fromtimestamp(now).isoformat()
        if snapshot is not None and snapshot.get("date") == today:
            spent, budget = _amount(snapshot.get("daily_usd")), _amount(snapshot.get("budget_usd"))
            return spent, configured_budget if budget is None else budget
    return None, configured_budget


# -- The cache clock and the cost of the last turn ----------------------------


def _clock_path(session_dir: Path | None, session_id: str) -> Path | None:
    if session_dir is None or not valid_session(session_id):
        return None
    return session_dir / f"footer_clock_{session_id}.json"


def touch_cache_clock(
    session_dir: Path | None,
    session_id: str,
    *,
    ttl_seconds: float | None = None,
    now_epoch: float | None = None,
) -> None:
    """Refresh a session's local cache-activity timestamp from a lifecycle hook."""
    path = _clock_path(session_dir, session_id)
    if path is None:
        return
    now = time.time() if now_epoch is None else now_epoch
    existing = _read_json_dict(path) or {}
    ttl = (
        ttl_seconds
        if ttl_seconds is not None and math.isfinite(ttl_seconds) and ttl_seconds > 0.0
        else _finite_number(existing.get("ttl_seconds")) or DEFAULT_CACHE_TTL_SECONDS
    )
    existing["session_id"] = session_id
    existing["last_cache_touch"] = round(now, 3)
    existing["ttl_seconds"] = ttl
    _atomic_write_json(path, existing)


class ClockReading(NamedTuple):
    cache_touched_at: float | None
    turn_cost_usd: float | None


def update_clock(
    session_dir: Path | None,
    session_id: str,
    *,
    usage: tuple[float | None, ...],
    cache_active: bool,
    cost_usd: float | None,
    proxy_touch: float | None,
    ttl_seconds: float,
    now: float,
) -> ClockReading:
    """Compare the host's numbers with those of the last redraw, and store them.

    New usage with cache activity starts the cache lifetime again. A higher cost is the
    cost of the last turn; a lower one means that the session went back.
    """
    path = _clock_path(session_dir, session_id)
    state = _read_json_dict(path) if path is not None else None
    prior = state or {}
    prior_touch = _finite_number(prior.get("last_cache_touch"))
    prior_cost = _finite_number(prior.get("prev_cost_usd"))

    signature: list[float | None] | None = None
    if cache_active or cost_usd is not None:
        signature = [*usage, round(cost_usd, 6) if cost_usd is not None else None]

    changed = False
    touched = prior_touch
    if cache_active and (prior_touch is None or signature != prior.get("last_usage_sig")):
        touched = now
        changed = True
    # The proxy may have seen later activity.
    if proxy_touch is not None and (touched is None or proxy_touch > touched):
        touched = proxy_touch

    turn_cost: float | None = None
    if cost_usd is not None:
        if prior_cost is None or cost_usd < prior_cost - 1e-7:
            prior_cost = cost_usd
            changed = True
        elif cost_usd > prior_cost + 1e-7:
            turn_cost = cost_usd - prior_cost
            prior_cost = cost_usd
            changed = True
        else:
            turn_cost = _finite_number(prior.get("last_turn_cost_usd"))

    if path is not None and (changed or (state is None and signature is not None)):
        _atomic_write_json(
            path,
            {
                "session_id": session_id,
                "last_cache_touch": round(touched, 3) if touched is not None else None,
                "ttl_seconds": ttl_seconds,
                "last_usage_sig": signature,
                "prev_cost_usd": round(prior_cost, 6) if prior_cost is not None else None,
                "last_turn_cost_usd": round(turn_cost, 6) if turn_cost is not None else None,
            },
        )
    return ClockReading(touched, turn_cost)


# -- The snapshot of the status writer ----------------------------------------


def _read_proxy_snapshot(
    session_dir: Path | None,
    session_id: str,
    now_epoch: float,
) -> dict[str, Any] | None:
    """Read an optional pre-written local status snapshot (zero network I/O)."""
    if session_dir is None or not valid_session(session_id):
        return None
    snap = _read_json_dict(session_dir / "status" / f"{session_id}.json")
    if snap is None:
        return None
    if snap.get("session_id") != session_id:
        return None
    expires_at = _finite_number(snap.get("expires_at"))
    if expires_at is not None and now_epoch >= expires_at + SNAPSHOT_GRACE_SECONDS:
        return None
    return snap


def _epoch(value: object) -> float | None:
    """The seconds of a time such as ``2026-12-20T10:00:00Z``."""
    try:
        text = value if isinstance(value, str) else ""
        moment = datetime.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
        return moment.timestamp() if moment.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _extract_proxy_hints(
    snapshot: dict[str, Any] | None,
    now_epoch: float,
) -> dict[str, Any]:
    hints: dict[str, Any] = {}
    if snapshot is None:
        return hints
    econ = snapshot.get("session_economics")
    if not isinstance(econ, dict):
        return hints

    as_of = _epoch(econ.get("as_of"))
    state = econ.get("state")
    if isinstance(state, dict):
        ttl_obj = state.get("cache_ttl_seconds")
        if isinstance(ttl_obj, dict) and ttl_obj.get("state") == "observed":
            ttl_val = _finite_number(ttl_obj.get("value"))
            if ttl_val is not None and ttl_val > 0.0:
                hints["ttl_seconds"] = ttl_val
        idle_obj = state.get("idle_seconds")
        if isinstance(idle_obj, dict) and idle_obj.get("state") == "observed":
            idle_val = _finite_number(idle_obj.get("value"))
            if idle_val is not None and idle_val >= 0.0:
                hints["proxy_cache_touch"] = (now_epoch if as_of is None else as_of) - idle_val
        if state.get("cache_state") == "expired" and as_of is not None:
            hints["expired_at"] = as_of

    runway = econ.get("runway")
    if isinstance(runway, dict):
        gstate = runway.get("guard_state")
        if isinstance(gstate, str) and gstate in ("allow", "amber", "soft_block", "hard_stop"):
            hints["guard_state"] = gstate

    advisory = econ.get("advisory")
    if isinstance(advisory, dict):
        action = str(advisory.get("action") or advisory.get("recommendation") or "").lower()
        savings = _finite_number(advisory.get("savings_usd") or advisory.get("net_savings_usd"))
        if action in ("reroute", "cold_start", "fresh", "start_fresh"):
            if savings is not None and savings > 0.0:
                hints["advisory"] = f"fresh saves ~${savings:.2f}"
            else:
                hints["advisory"] = "fresh recommended"
    return hints


# -- The Git branch -----------------------------------------------------------

_MAX_GIT_FILE = 4096
_MAX_PARENTS = 64
_COMMIT_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")


def _is_remote(path: Path) -> bool:
    """True for a network path, where a lookup can wait for another computer."""
    text = str(path)
    if text.startswith(("\\\\", "//")):
        return True
    if os.name != "nt" or not path.drive:
        return False
    import ctypes

    windll = getattr(ctypes, "windll", None)
    remote = 4  # DRIVE_REMOTE
    return windll is not None and windll.kernel32.GetDriveTypeW(path.drive + "\\") == remote


def git_branch(folder: str) -> str:
    """The branch of the work tree around *folder*, ``@`` and a short commit without one.

    It reads ``HEAD`` itself. In a linked work tree or a submodule, ``.git`` is a file
    with the name of the real folder. An empty answer means that there is nothing to show.
    """
    try:
        start = Path(folder)
        if not folder or not start.is_absolute() or _is_remote(start):
            return ""
        for parent in [start, *start.parents][:_MAX_PARENTS]:
            found = parent / ".git"
            pointer = _read_small(found, _MAX_GIT_FILE)
            if pointer is not None:
                if not pointer.startswith("gitdir:"):
                    return ""
                found = parent / pointer.removeprefix("gitdir:").strip()
                if _is_remote(found):
                    return ""
            head = _read_small(found / "HEAD", _MAX_GIT_FILE)
            if head is not None:
                return _branch_name(head.strip())
            if pointer is not None or found.is_file() or (found / "HEAD").exists():
                return ""  # A repository that this cannot read. Do not name the one around it.
    except (OSError, ValueError):  # ValueError: a path with a null character.
        return ""
    return ""


def _branch_name(head: str) -> str:
    if _COMMIT_RE.match(head):
        return f"@{head[:7]}"
    name = head.removeprefix("ref:").strip()
    if name == head or not name.startswith("refs/heads/"):
        return ""
    name = name.removeprefix("refs/heads/")
    # A repository with the newer storage of references keeps them elsewhere.
    return "" if name == ".invalid" else name

# SPDX-License-Identifier: Apache-2.0
"""Single writer, owned by one companion process; no provider calls or bodies."""

from __future__ import annotations

import datetime
import json
import logging
import math
import os
import re
import signal
import tempfile
import time
from dataclasses import replace as _replace
from pathlib import Path

from tokenpak.core.atomic_config_io import (
    ConfigBusyError as _ConfigBusyError,
)
from tokenpak.core.atomic_config_io import (
    SymlinkPolicy as _SymlinkPolicy,
)
from tokenpak.core.atomic_config_io import (
    atomic_write_text as _atomic_write_text,
)
from tokenpak.core.atomic_config_io import (
    locked as _locked,
)
from tokenpak.core.contracts.session_economics import (
    CacheState as _CacheState,
)
from tokenpak.core.contracts.session_economics import (
    NumericValue as _NumericValue,
)
from tokenpak.core.route_plan import (
    _is_link_or_reparse_point,
    _snapshot_lock_dir,
)
from tokenpak.core.runtime.update_pending import cached_detect, marker_path
from tokenpak.status.binding import current_session, run_dir, valid_session
from tokenpak.status.display import WIDTHS, render
from tokenpak.status.snapshot import MAX_AGE, fetch_snapshot

__all__ = [
    "MAX_AGE",
    "WIDTHS",
    "atomic_write",
    "cached_detect",
    "current_session",
    "fetch_snapshot",
    "main",
    "pending_version",
    "refresh",
    "render",
    "run_dir",
    "valid_session",
]

_last_written: tuple[Path, str] | None = None
POLL_SECONDS = 2.0
IDLE_REFRESH_SECONDS = 30.0
SESSION_IDLE_SECONDS = 60 * 60
logger = logging.getLogger(__name__)


def _file_stamp(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    except OSError:
        return None


class InputWatch:
    """Watch a fixed set of metadata paths; never enumerate native history.

    Remote/proxy-only changes are picked up by the periodic refresh. Local
    ledger, configuration and session changes wake the writer on the next poll.
    """

    def __init__(self, directory: Path) -> None:
        from tokenpak import _paths

        self.directory = directory
        home = _paths.home()
        # Use the canonical bounded candidate list, including files that do
        # not exist yet. The diagnostic API counts database rows; a display
        # watcher needs paths only, never a database connection.
        databases = _paths._monitor_db_candidates()
        self.paths = (
            directory,
            directory / "current-session",
            directory / "settings.json",
            directory / "session_title.json",
            home / "config.json",
            _paths.config_read_path() or _paths.config_write_path(),
            marker_path(),
        ) + tuple(
            path for database in databases for path in (database, Path(str(database) + "-wal"))
        )
        # Claude's ordinary project transcript has an exact session filename.
        # If that layout is absent (e.g. another client), do not search history
        # or accidentally bind this launch to somebody else's latest session.
        config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        project = re.sub(r"[^A-Za-z0-9-]", "-", str(Path.cwd()))
        self.transcripts = config / "projects" / project

    def stamp(self) -> tuple:
        """Return bounded metadata plus the validated, bounded session marker."""
        session = current_session()
        paths = self.paths + ((self.transcripts / f"{session}.jsonl",) if session else ())
        return session, tuple(_file_stamp(path) for path in paths)


class SessionLifetime:
    """End abandoned writers using only this launch's activity, never output.

    A transcript must have been observed before its disappearance ends a
    session: hooks may bind an identity before the client creates the file.
    Clients without this native layout still have the run-directory idle fence.
    """

    def __init__(self, directory: Path, transcripts: Path) -> None:
        self.directory = directory
        self.transcripts = transcripts
        self.session = ""
        self.seen_transcript = False
        self.previous: tuple | None = None
        self.last_activity = time.monotonic()

    def alive(self) -> bool:
        """Check deletion and one-hour inactivity without reading file bodies."""
        directory = _file_stamp(self.directory)
        if directory is None:
            return False
        session = current_session()
        marker = _file_stamp(self.directory / "current-session")
        if self.session and not session and marker is None:
            return False
        transcript = _file_stamp(self.transcripts / f"{session}.jsonl") if session else None
        now = time.monotonic()
        if session != self.session:
            self.session = session
            self.seen_transcript = False
        if transcript is None and self.seen_transcript:
            return False
        self.seen_transcript = transcript is not None
        signature = (session, directory, marker, transcript)
        if self.previous is None:
            newest = max(info[3] / 1e9 for info in (directory, marker, transcript) if info)
            self.last_activity = now - max(0.0, time.time() - newest)
        elif signature != self.previous:
            self.last_activity = now
        self.previous = signature
        return now - self.last_activity < SESSION_IDLE_SECONDS


def atomic_write(path: Path, text: str) -> None:
    fd, name = tempfile.mkstemp(prefix=".status-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def pending_version() -> str:
    """Version of an installed or staged update that is not running yet, else ``""``.

    Cached for a minute, so the writer's roughly two-second refresh adds one
    loopback ``/health`` read per minute at most. Never raises.
    """
    try:
        found = cached_detect()
        return found.target or "" if found.pending else ""
    except Exception:
        return ""


_PROXY_OBSERVED_KEYS = (
    "connection",
    "connection_class",
    "cache_window",
    "ttl_seconds",
    "cache_creation_ephemeral_1h_input_tokens",
    "cache_creation_ephemeral_5m_input_tokens",
    "cache_observed_at",
)


def _iso_epoch(value: object) -> float | None:
    """Parse an ISO-8601 UTC timestamp string into epoch seconds, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _safe_finite_float(value: object) -> float | None:
    """Convert numeric JSON values safely, rejecting bools, NaN, inf, and overflow."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


_MAX_VALID_TTL_SECONDS = 86400 * 7
_SNAPSHOT_LOCK_TIMEOUT_SECONDS = 1.5


def _safe_valid_ttl(value: object) -> int | None:
    """Return a bounded positive integer TTL in seconds, or None if invalid/overflowing."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value <= 0 or value > _MAX_VALID_TTL_SECONDS:
        return None
    return value


def _write_merged_snapshot(target: Path, payload: dict) -> dict:
    """Locked write of ``status/<session>.json`` preserving newer proxy cache/connection truth."""
    lock_state_dir = _snapshot_lock_dir(target)
    with _locked(
        target,
        timeout=_SNAPSHOT_LOCK_TIMEOUT_SECONDS,
        state_dir=lock_state_dir,
        symlink_policy=_SymlinkPolicy.REFUSE,
    ):
        existing: dict = {}
        if target.is_file():
            try:
                parsed = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    existing = parsed
            except (OSError, ValueError):
                existing = {}

        merged = dict(payload)
        for key in _PROXY_OBSERVED_KEYS:
            if key in existing and key not in merged:
                if key == "ttl_seconds":
                    merged[key] = _safe_valid_ttl(existing[key])
                elif key == "cache_observed_at":
                    valid_obs = _safe_finite_float(existing[key])
                    if valid_obs is not None:
                        merged[key] = valid_obs
                else:
                    merged[key] = existing[key]

        existing_window = existing.get("cache_window")
        existing_ttl = _safe_valid_ttl(existing.get("ttl_seconds"))
        existing_obs_ts = _safe_finite_float(existing.get("cache_observed_at"))
        econ = merged.get("session_economics")
        if isinstance(econ, dict):
            state_cur = econ.get("state")
            worker_as_of = _iso_epoch(econ.get("as_of"))
            worker_last_touch: float | None = None
            worker_has_observed = False
            existing_state_ttl = None
            if isinstance(state_cur, dict):
                existing_state_ttl = state_cur.get("cache_ttl_seconds")
                worker_has_observed = (
                    isinstance(existing_state_ttl, dict)
                    and existing_state_ttl.get("state") == "observed"
                )
                if worker_as_of is not None:
                    idle_obj = state_cur.get("idle_seconds")
                    if isinstance(idle_obj, dict) and idle_obj.get("state") == "observed":
                        idle_val = _safe_finite_float(idle_obj.get("value"))
                        if idle_val is not None:
                            worker_last_touch = worker_as_of - max(0.0, idle_val)
            proxy_is_newer = existing_obs_ts is not None and (
                worker_last_touch is None or existing_obs_ts >= worker_last_touch
            )
            gen_ts = _safe_finite_float(merged.get("generated_at"))
            ref_now = (
                gen_ts
                if gen_ts is not None
                else (worker_as_of if worker_as_of is not None else time.time())
            )
            if existing_window == "unknown":
                if not worker_has_observed or proxy_is_newer:
                    econ = dict(econ)
                    state = econ.get("state")
                    state_block = dict(state) if isinstance(state, dict) else {}
                    state_block["cache_ttl_seconds"] = {
                        "state": "no_data",
                        "value": None,
                        "reason": "cache_window_unknown",
                        "unit": "seconds",
                    }
                    if proxy_is_newer and existing_obs_ts is not None:
                        proxy_idle = round(max(0.0, ref_now - existing_obs_ts), 3)
                        state_block["idle_seconds"] = {
                            "state": "observed",
                            "value": proxy_idle,
                            "source": "proxy.route_plan",
                            "unit": "seconds",
                        }
                        if proxy_idle < 300.0:
                            state_block["cache_state"] = "warm"
                        elif proxy_idle >= 3600.0:
                            state_block["cache_state"] = "expired"
                        else:
                            state_block["cache_state"] = "unknown"
                    econ["state"] = state_block
                    merged["session_economics"] = econ
                elif isinstance(existing_state_ttl, dict):
                    worker_ttl = _safe_valid_ttl(existing_state_ttl.get("value"))
                    if worker_ttl is not None:
                        merged["ttl_seconds"] = worker_ttl
                        merged["cache_window"] = "1h" if worker_ttl == 3600 else "5m"
                    # Proxy observation is strictly older than the worker's
                    # observation; clear stale cache_observed_at so later
                    # refreshes never treat an older proxy timestamp (or an
                    # inactive request) as fresh cache activity.
                    merged.pop("cache_observed_at", None)
            elif existing_ttl is not None:
                if not worker_has_observed or proxy_is_newer:
                    econ = dict(econ)
                    state = econ.get("state")
                    state_block = dict(state) if isinstance(state, dict) else {}
                    state_block["cache_ttl_seconds"] = {
                        "state": "observed",
                        "value": existing_ttl,
                        "source": "proxy.route_plan",
                        "unit": "seconds",
                    }
                    if proxy_is_newer and existing_obs_ts is not None:
                        proxy_idle = round(max(0.0, ref_now - existing_obs_ts), 3)
                        state_block["idle_seconds"] = {
                            "state": "observed",
                            "value": proxy_idle,
                            "source": "proxy.route_plan",
                            "unit": "seconds",
                        }
                        state_block["cache_state"] = (
                            "warm" if proxy_idle < float(existing_ttl) else "expired"
                        )
                    econ["state"] = state_block
                    merged["session_economics"] = econ
                elif isinstance(existing_state_ttl, dict):
                    # Worker observation is strictly newer than stale proxy TTL:
                    # sync top-level ttl_seconds/cache_window so a later read-only
                    # proxy response cannot resurrect the older proxy TTL, and clear
                    # stale cache_observed_at without promoting worker_last_touch so
                    # an inactive request can never resurrect an expired cache.
                    worker_ttl = _safe_valid_ttl(existing_state_ttl.get("value"))
                    if worker_ttl is not None:
                        merged["ttl_seconds"] = worker_ttl
                        merged["cache_window"] = "1h" if worker_ttl == 3600 else "5m"
                    merged.pop("cache_observed_at", None)

        _atomic_write_text(
            target,
            json.dumps(merged, sort_keys=True),
            mode=0o600,
            symlink_policy=_SymlinkPolicy.REFUSE,
        )
        return merged


def _snapshot_with_merged_ttl(snapshot, merged: dict):
    """Apply reconciled proxy cache TTL, idle, and state to *snapshot* before rendering ``.line``."""
    if snapshot.economics is None:
        return snapshot
    econ = merged.get("session_economics")
    if not isinstance(econ, dict):
        return snapshot
    state = econ.get("state")
    if not isinstance(state, dict):
        return snapshot
    ttl_dict = state.get("cache_ttl_seconds")
    if not isinstance(ttl_dict, dict):
        return snapshot
    ttl_state = ttl_dict.get("state")
    if ttl_state == "no_data":
        new_ttl = _NumericValue.no_data(
            reason=str(ttl_dict.get("reason") or "cache_window_unknown"),
            unit=str(ttl_dict.get("unit") or "seconds"),
        )
    elif ttl_state == "observed" and isinstance(ttl_dict.get("value"), (int, float)):
        new_ttl = _NumericValue.observed(
            ttl_dict["value"],
            source=str(ttl_dict.get("source") or "proxy.route_plan"),
            unit=str(ttl_dict.get("unit") or "seconds"),
        )
    else:
        return snapshot
    state_updates: dict = {"cache_ttl_seconds": new_ttl}
    idle_dict = state.get("idle_seconds")
    if (
        isinstance(idle_dict, dict)
        and idle_dict.get("source") == "proxy.route_plan"
        and idle_dict.get("state") == "observed"
        and isinstance(idle_dict.get("value"), (int, float))
    ):
        state_updates["idle_seconds"] = _NumericValue.observed(
            idle_dict["value"],
            source="proxy.route_plan",
            unit=str(idle_dict.get("unit") or "seconds"),
        )
    cstate_raw = state.get("cache_state")
    if isinstance(cstate_raw, str):
        try:
            state_updates["cache_state"] = _CacheState(cstate_raw)
        except ValueError:
            pass
    new_state = _replace(snapshot.economics.state, **state_updates)
    new_econ = _replace(snapshot.economics, state=new_state)
    return _replace(snapshot, economics=new_econ)


def refresh(directory: Path, proxy: str, routing_mode: str) -> bool:
    """Write the current session's status files; False when the proxy timed out or is busy."""
    global _last_written
    session = current_session()
    if not session:
        return True
    snapshot = fetch_snapshot(session, proxy, routing_mode=routing_mode)
    if snapshot.busy:
        return False  # The last values stay until they expire.
    pending = pending_version()
    # Cache key is validated by current_session before it reaches any path.
    cache = directory / "status"
    if _is_link_or_reparse_point(cache):
        raise OSError(f"Refusing symlinked status directory: {cache}")
    cache.mkdir(mode=0o700, exist_ok=True)
    snap_dict = snapshot.to_dict()
    try:
        merged = _write_merged_snapshot(cache / f"{session}.json", snap_dict)
        rendered_snapshot = _snapshot_with_merged_ttl(snapshot, merged)
    except Exception as exc:
        if _is_link_or_reparse_point(cache):
            raise OSError(f"Refusing symlinked status directory: {cache}") from exc
        logging.getLogger(__name__).debug(
            "status snapshot merge failed; falling back to unmerged .line: %s", exc
        )
        rendered_snapshot = snapshot
        # Avoid an unlocked .json overwrite when another writer actively holds the
        # lock; for other merge errors (e.g. lock-dir error), write .json too.
        if not isinstance(exc, _ConfigBusyError):
            try:
                atomic_write(cache / f"{session}.json", json.dumps(snap_dict, sort_keys=True))
            except OSError:
                pass
    if _is_link_or_reparse_point(cache):
        raise OSError(f"Refusing symlinked status directory: {cache}")
    content = f"{int(rendered_snapshot.generated_at + MAX_AGE)}\n"
    content += "".join(f"{width}|{render(rendered_snapshot, width, pending)}\n" for width in WIDTHS)
    atomic_write(cache / f"{session}.line", content)
    # /clear replaces only the pair this writer last produced. Never enumerate
    # the run directory: unrelated entries must not make every tick more work.
    # Files from an earlier writer remain expired and can be cleaned at launch
    # disposal; they are not this process's ownership to infer from filenames.
    previous = _last_written
    _last_written = (directory, session)
    if previous and previous[0] == directory and previous[1] != session:
        for suffix in (".line", ".json"):
            (cache / f"{previous[1]}{suffix}").unlink(missing_ok=True)
    return not snapshot.timed_out


def main() -> int:
    parent = os.getppid()
    active = True

    def stop(signum, frame):
        nonlocal active
        active = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    directory = run_dir()
    proxy = os.environ.get("TOKENPAK_FORECAST_PROXY", "http://127.0.0.1:8766")
    routing = os.environ.get("TOKENPAK_FORECAST_ROUTING", "unknown")
    watch = InputWatch(directory)
    lifetime = SessionLifetime(directory, watch.transcripts)
    previous = None
    next_refresh = 0.0
    retrying = False
    timeouts = 0
    while active and os.getppid() == parent and parent != 1:
        try:
            if not lifetime.alive():
                break
            stamp = watch.stamp()
            if previous is not None and stamp[0] != previous[0]:
                retrying = False  # another session: show its status at once
                timeouts = 0
            if time.monotonic() >= next_refresh or (stamp != previous and not retrying):
                # Set the deadline even on failure. Failed observations keep
                # their original expiry; sleeping never makes old data fresh.
                next_refresh = time.monotonic() + IDLE_REFRESH_SECONDS
                previous = stamp
                # The proxy finishes a read that timed out, so activity must
                # not start one after another. One retry is allowed: the first
                # read after a proxy start is slow, and the next one is fast.
                timeouts = timeouts + 1 if refresh(directory, proxy, routing) is False else 0
                retrying = timeouts > 1
        except Exception as exc:
            # This process is a disposable display boundary. Never let an
            # unexpected observation error create a busy retry loop, and never
            # include remote response text or local paths in its diagnostic.
            retrying = True
            next_refresh = time.monotonic() + IDLE_REFRESH_SECONDS
            logger.warning("Status observation failed (%s); retry deferred", type(exc).__name__)
        for _ in range(round(POLL_SECONDS / 0.1)):
            if not active or os.getppid() != parent:
                break
            time.sleep(0.1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

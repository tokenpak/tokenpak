# SPDX-License-Identifier: Apache-2.0
"""tokenpak.cli.commands.uninstall — ``tokenpak uninstall --soft / --hard``.

Unifies the fragmented teardown primitives into one truthful,
reversible-by-default command.

  --soft  un-route only: removes Claude Code routing, tears down the
          Codex and Gemini companion installs, stops a running proxy. Asks
          about each local route of Aider and Continue that has no record,
          and changes none of them without a person who says yes. Leaves
          config/state/dbs and the package intact. Reversible — ``tokenpak
          setup`` re-routes Claude Code; ``tokenpak codex --install-only``
          restores the Codex companion.
  --hard  soft + purge the resolved TokenPak home (EXCEPT user data: the
          session journal and the budget history with all files of their
          databases, journal lines that still wait, and the capsules) +
          offer to remove the package as the final step, with the program
          that installed it (pip, pipx or uv). Links, databases that
          TokenPak did not make, names that it does not know, and all data
          outside that home stay too. The receipt names each with the reason.

Design contract (so dry-run output exactly mirrors the real run): every
side-effect is expressed as an ``Op`` in a single ordered plan. ``--dry-run``
prints the plan and touches nothing; a real run executes the same plan in the
same order and records the actual outcome of each step. The receipt reports
only operations that actually occurred — no fabricated "removed" lines.

Uses the standard library only (no new third-party dependencies).
"""

from __future__ import annotations

import bisect
import contextlib
import contextvars
import errno
import hashlib
import heapq
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Container, Iterable, Iterator
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Callable, NamedTuple, Optional, Sequence

from tokenpak.core import _parts
from tokenpak.core._verified_json import rewrite_problem
from tokenpak.core.runtime import _installation
from tokenpak.core.runtime import _storage_safety as _storage

from ._loopback_url import same_endpoint
from .install import _DEFAULT_CLAUDE_PROXY_URL

# ANSI markers, gated on a TTY so piped/JSON output stays clean.
_GREEN = "\033[92m"
_YELLOW = "\033[93m"
_RED = "\033[91m"
# Muted text uses a gray FOREGROUND, not the faint/dim SGR (\033[2m), which is a
# barred text-effect (CLI styling standard: foreground + bold only).
_DIM = "\033[90m"
_RESET = "\033[0m"


def _use_color() -> bool:
    try:
        terminal = sys.stdout is not None and sys.stdout.isatty()
    except ValueError:  # The stream was closed after the start.
        return False
    return terminal and os.environ.get("NO_COLOR") is None


def _c(text: str, code: str) -> str:
    return f"{code}{text}{_RESET}" if _use_color() else text


# ---------------------------------------------------------------------------
# Plan model
# ---------------------------------------------------------------------------

# Outcome tags used in the receipt. "done" = the operation changed state,
# "noop" = nothing to do (already clean), "fail" = attempted and errored,
# "skip" = deliberately not run (e.g. user data retained).
_OUTCOME_DONE = "done"
_OUTCOME_NOOP = "noop"
_OUTCOME_FAIL = "fail"
_OUTCOME_SKIP = "skip"
# A preserved file needs manual recovery, while other safe operations can still proceed.
_KEEP_RECOVERY = "Keep recovery metadata, backups and preserved client files intact."
_KEEP_CONTENT = "It stays while {} has content that can be yours."
_KEEP_COPY = "It stays while this copy is in it: {}. The copy can be yours."
#: The files in a Codex home that TokenPak changes.
_CODEX_FILES = ("AGENTS.md", "config.toml", "hooks.json")
#: Where TokenPak makes them, and what else it writes there.
_CODEX_HOME_FOLDERS = {
    "sessions": (".tokenpak-retention.lock", ".tokenpak-retention.jsonl"),
    "workspaces": (),
}
#: What the settings of a Codex home can have although the user set nothing.
_OUR_CODEX_SETTINGS = {
    "suppress_unstable_features_warning": True,
    "features": {"hooks": True},
}
#: What TokenPak itself writes in a Codex home for a time. All other content can be of the user.
_OWN_IN_CODEX_HOME = re.compile(
    r"codex\.pid|\.tokenpak-codex-home\.lock|\.codex\.pid\.(acquire|transfer)\..*\.tmp"
)
_KEEP_PACKAGE = (
    "Rollback failed or preserved modified client files. Keep the package installed "
    "so recovery commands remain available."
)
_OUTCOME_INCOMPLETE = "incomplete"


@dataclass
class Op:
    """A single teardown operation.

    ``describe`` is the line shown in --dry-run (and the plan header of a real
    run). ``run`` performs the side-effect and returns (outcome, detail). It is
    never called in dry-run mode, so dry-run is structurally side-effect-free.
    """

    describe: str
    run: Callable[[], "tuple[str, str]"]
    # Grouping label for the receipt: "soft", "check", "hard" (deletes), "keep" or
    # "package".
    phase: str = "soft"
    # Shown under the op line in --dry-run when the plan already knows why the
    # step cannot do its job (e.g. the parse error of an unreadable file).
    plan_detail: str = ""
    # The step prints a report of its own, which must not get into --json.
    prints: bool = False
    # Exact target path for hard-delete ops and tag for harness recovery ops.
    target_path: Optional[Path] = None
    harness_op: bool = False
    # The client that a soft step belongs to.
    client: str = ""
    # The private Codex home that it cleans. A problem with a file of another home is not its own.
    codex_home: Optional[Path] = None
    # What to run if a problem with other files stops the steps: it only gives advice.
    advise: Optional[Callable[[], "tuple[str, str]"]] = None


class Companion(NamedTuple):
    """A companion that this module must not import, with its own commands."""

    name: str
    installed: Callable[[], bool]
    #: Returns 0, or another number if something of the companion stays.
    remove: Callable[[], int]
    #: A line for each file that the removal only names. Each run says it, also without a removal.
    copies: Callable[[], Sequence[str]] = tuple


@dataclass
class Receipt:
    soft: bool
    hard: bool
    dry_run: bool
    keep_data: bool
    home: str
    lines: list[dict[str, Any]] = field(default_factory=list)
    retained: list[str] = field(default_factory=list)
    errors: int = 0

    def record(self, op: Op, outcome: str, detail: str, report: Sequence[str] = ()) -> None:
        """Add a step. *report* has the lines that the step itself says in a text run."""
        line = {"phase": op.phase, "op": op.describe, "outcome": outcome, "detail": detail}
        self.lines.append({**line, "report": list(report)} if report else line)
        if outcome == _OUTCOME_FAIL:
            self.errors += 1

    def to_json(self) -> dict[str, Any]:
        return {
            "mode": "hard" if self.hard else "soft",
            "dry_run": self.dry_run,
            "keep_data": self.keep_data,
            "home": self.home,
            "operations": self.lines,
            "retained": self.retained,
            "errors": self.errors,
        }


# ---------------------------------------------------------------------------
# Low-level guarded primitives — each returns (outcome, detail)
# ---------------------------------------------------------------------------


def _is_default_claude_endpoint(value: Any) -> bool:
    """Recognize supported spellings of the default Claude route."""
    from . import setup

    return setup._is_http_url(value) and same_endpoint(value, _DEFAULT_CLAUDE_PROXY_URL)


def _owns_base_url(env: "dict[str, Any]") -> bool:
    """Whether TokenPak set ``ANTHROPIC_BASE_URL`` in this one settings entry.

    Only the entry's own evidence counts, never another snapshot's record or
    the uninstalling process's ``TOKENPAK_PROXY_URL``. An HTTP(S) URL record
    from setup, install or integrate decides on its own. Custom URLs require
    an exact match. A malformed string record cannot establish ownership and
    prevents falling back to the default loopback endpoint. With an absent or
    non-string record, only a well-formed default loopback endpoint counts.
    A retained loopback edit keeps its record for later uninstall runs.
    """
    from . import install, setup

    url = env.get("ANTHROPIC_BASE_URL")
    if not isinstance(url, str):
        return False
    recorded = env.get(install._INSTALLED_BASE_URL_KEY)
    if isinstance(recorded, str):
        if not setup._is_http_url(recorded):
            return False
        if not same_endpoint(recorded, _DEFAULT_CLAUDE_PROXY_URL):
            return url == recorded
    return _is_default_claude_endpoint(url)


def _routing_keys(env: Any) -> list[str]:
    """Identify settings written by TokenPak's Claude routing entry points.

    The profile alone does not make ``ANTHROPIC_BASE_URL`` TokenPak's: the user
    may have pointed Claude Code at their own gateway since. See
    ``_owns_base_url``. ``OPENAI_BASE_URL`` always requires affirmative
    receipt ownership via ``TOKENPAK_INSTALLED_OPENAI_BASE_URL``.
    """
    from . import install

    if not isinstance(env, dict):
        return []
    keys = []
    if env.get("TOKENPAK_PROFILE") in install.MODE_PROFILE_MAP.values():
        keys.append("TOKENPAK_PROFILE")
    if install._INSTALLED_BASE_URL_KEY in env:
        keys.append(install._INSTALLED_BASE_URL_KEY)
    if install._INSTALLED_OPENAI_BASE_URL_KEY in env:
        keys.append(install._INSTALLED_OPENAI_BASE_URL_KEY)
    if install._INSTALLED_OPENAI_ROUTE_KEY in env:
        keys.append(install._INSTALLED_OPENAI_ROUTE_KEY)
    if _owns_base_url(env):
        keys.append("ANTHROPIC_BASE_URL")
    if install._owns_openai_base_url(env):
        keys.append("OPENAI_BASE_URL")
    return keys


def _is_windows() -> bool:
    """Platform seam so tests can verify Windows case-insensitive backup matching."""
    return os.name == "nt"


def _evidence_key(filename: str) -> str:
    """Canonical backup filename key for plan-to-apply evidence maps."""
    return filename.lower() if _is_windows() else filename


def _list_all_backups(settings_path: Path) -> tuple[list[tuple[int, Path]], list[Path]]:
    """List timestamped and fixed-name backups in ONE ``os.listdir`` call.

    Uses ``os.listdir`` directly because Python 3.10 ``Path.glob()`` suppresses
    directory ``PermissionError`` internally instead of raising. On Windows,
    matches backup filenames case-insensitively to match NTFS semantics.
    """
    stamped_prefix = f"{settings_path.name}.bak."
    legacy_target = f"{settings_path.name}.bak"
    win = _is_windows()
    prefix_cmp = stamped_prefix.lower() if win else stamped_prefix
    target_cmp = legacy_target.lower() if win else legacy_target
    parent = settings_path.parent
    names = os.listdir(parent)
    stamped: list[tuple[int, Path]] = []
    legacy: list[Path] = []
    for name in names:
        name_cmp = name.lower() if win else name
        if name_cmp == target_cmp:
            legacy.append(parent / name)
        elif name_cmp.startswith(prefix_cmp):
            suffix = name[len(stamped_prefix) :]
            if suffix.isascii() and suffix.isdigit():
                stamped.append((int(suffix), parent / name))
    stamped.sort(key=lambda pair: (pair[0], pair[1].name))
    legacy.sort(key=lambda path: path.name)
    return stamped, legacy


def _list_stamped_backups(settings_path: Path) -> list[tuple[int, Path]]:
    """List ``settings.json.bak.<digits>`` via ``_list_all_backups``."""
    return _list_all_backups(settings_path)[0]


def _backup_envs(
    settings_path: Path,
    *,
    before_stamp: Optional[int] = None,
    observed_out: Optional[dict[str, str]] = None,
    strict_listing: bool = False,
    prelisted: Optional[tuple[list[tuple[int, Path]], list[Path]]] = None,
    snapshot_cache: Optional[dict[str, tuple[dict[str, Any], bytes, str]]] = None,
    docs_out: Optional[list[dict[str, Any]]] = None,
    entries_out: Optional[list[tuple[int, dict[str, Any], dict[str, Any], str]]] = None,
) -> "list[dict[str, Any]]":
    """Return the ``env`` of each readable settings snapshot, newest first.

    Timestamped backups come first by numeric suffix, then the legacy fixed
    name. When ``before_stamp`` is set, only snapshots strictly older than
    that timestamp (plus legacy ``.json.bak``) are included. Unreadable backups
    and backups whose ``env`` is not an object are skipped. When ``observed_out``
    is provided, records every enumerated candidate filename and its digest or
    error sentinel so plan-to-apply verification detects disappearing, mutated,
    or newly appearing fallback backups. Rejects malformed provenance markers
    inside fallback snapshots.
    """
    from . import install

    if prelisted is not None:
        stamped, legacy_paths = prelisted
    else:
        try:
            stamped, legacy_paths = _list_all_backups(settings_path)
        except OSError as exc:
            if strict_listing:
                raise _AmbiguousRouteHistoryError(
                    f"Cannot verify prior Claude Code route: could not inspect backup "
                    f"directory {settings_path.parent}. Restore directory access and retry "
                    f"`tokenpak uninstall`."
                ) from exc
            stamped, legacy_paths = [], []
    backups = [path for ts, path in reversed(stamped) if before_stamp is None or ts < before_stamp]
    candidates = [*backups, *legacy_paths]
    ts_names_map: dict[int, list[str]] = {}
    for ts_num, ts_path in stamped:
        ts_names_map.setdefault(ts_num, []).append(ts_path.name)
    if observed_out is not None:
        for path in candidates:
            observed_out.setdefault(_evidence_key(path.name), "<enumerated>")

    def _set_obs(k: str, v: str, name: str) -> None:
        if observed_out is None:
            return
        prev = observed_out.get(k)
        if prev is not None and prev != "<enumerated>" and prev != v:
            raise _AmbiguousRouteHistoryError(
                f"Cannot verify prior Claude Code route: backup {name} changed "
                f"during inspection. Restore {name} and retry `tokenpak uninstall`."
            )
        observed_out[k] = v

    def _cand_ts(path: Path) -> int:
        suffix = path.suffix[1:]
        return int(suffix) if suffix.isdigit() else -1

    envs = []
    for path in candidates:
        cand_num_ts = _cand_ts(path)
        if strict_listing and cand_num_ts >= 0 and len(ts_names_map.get(cand_num_ts, ())) > 1:
            colliding = ", ".join(ts_names_map[cand_num_ts])
            raise _AmbiguousRouteHistoryError(
                f"Cannot verify prior Claude Code route: ambiguous numeric timestamp "
                f"collision between backups ({colliding}). Remove duplicate zero-padded "
                f"backup files and retry `tokenpak uninstall`."
            )
        key = _evidence_key(path.name)
        if snapshot_cache is not None and key in snapshot_cache:
            doc, _raw_bytes, digest = snapshot_cache[key]
            _set_obs(key, digest, path.name)
            if not doc:
                # An authoritative empty `{}` snapshot terminates this
                # install cycle; stop before validating older obsolete backups.
                envs.append({})
                if docs_out is not None:
                    docs_out.append(doc)
                if entries_out is not None:
                    entries_out.append((_cand_ts(path), doc, {}, path.name))
                break
            bad_marker = install._malformed_provenance_marker(doc)
            if bad_marker is not None:
                if strict_listing:
                    raise _AmbiguousRouteHistoryError(
                        f"Cannot verify prior Claude Code route: {bad_marker} in fallback "
                        f"backup {path.name} is malformed or inconsistent. Review {path.name} "
                        f"manually before retrying `tokenpak uninstall`."
                    )
                continue
            env = doc.get("env", {})
            if isinstance(env, dict):
                envs.append(env)
                if docs_out is not None:
                    docs_out.append(doc)
                if entries_out is not None:
                    entries_out.append((_cand_ts(path), doc, env, path.name))
            continue
        try:
            is_sym = path.is_symlink()
            is_reg = path.is_file()
        except OSError:
            _set_obs(key, "<os_error>", path.name)
            continue
        if is_sym:
            _set_obs(key, "<symlink>", path.name)
            continue
        if not is_reg:
            try:
                missing = not path.exists()
            except OSError:
                _set_obs(key, "<os_error>", path.name)
                continue
            _set_obs(key, "<missing>" if missing else "<non_regular>", path.name)
            if strict_listing and missing:
                raise _AmbiguousRouteHistoryError(
                    f"Cannot verify prior Claude Code route: backup {path.name} "
                    f"disappeared during inspection. Restore {path.name} and retry "
                    f"`tokenpak uninstall`."
                )
            continue
        try:
            raw_bytes = path.read_bytes()
        except FileNotFoundError as exc:
            _set_obs(key, "<missing>", path.name)
            if strict_listing:
                raise _AmbiguousRouteHistoryError(
                    f"Cannot verify prior Claude Code route: backup {path.name} "
                    f"disappeared during inspection. Restore {path.name} and retry "
                    f"`tokenpak uninstall`."
                ) from exc
            continue
        except OSError:
            _set_obs(key, "<os_error>", path.name)
            continue
        digest = hashlib.sha256(raw_bytes).hexdigest()
        try:
            doc = json.loads(raw_bytes)
        except (ValueError, RecursionError):
            _set_obs(key, f"<parse_error:{digest}>", path.name)
            continue
        if not isinstance(doc, dict):
            _set_obs(key, f"<non_object:{digest}>", path.name)
            continue
        _set_obs(key, digest, path.name)
        if snapshot_cache is not None:
            snapshot_cache[key] = (doc, raw_bytes, digest)
        if not doc:
            # An authoritative empty `{}` snapshot terminates this
            # install cycle; stop before validating older obsolete backups.
            envs.append({})
            if docs_out is not None:
                docs_out.append(doc)
            if entries_out is not None:
                entries_out.append((_cand_ts(path), doc, {}, path.name))
            break
        bad_marker = install._malformed_provenance_marker(doc)
        if bad_marker is not None:
            if strict_listing:
                raise _AmbiguousRouteHistoryError(
                    f"Cannot verify prior Claude Code route: {bad_marker} in fallback "
                    f"backup {path.name} is malformed or inconsistent. Review {path.name} "
                    f"manually before retrying `tokenpak uninstall`."
                )
            continue
        env = doc.get("env", {})
        if isinstance(env, dict):
            envs.append(env)
            if docs_out is not None:
                docs_out.append(doc)
            if entries_out is not None:
                entries_out.append((_cand_ts(path), doc, env, path.name))
    return envs


class _AmbiguousRouteHistoryError(ValueError):
    """A pinned Claude routing backup is missing, unreadable, modified, or ambiguous."""


# Scoped plan-to-apply evidence carrier set during `run_uninstall()` so
# disappearing, mutated, or newly appearing pinned/interval/fallback backups,
# live settings changes/disappearance, or planning-time verification failures
# are always detected without breaking 0-arg `_unroute_settings` test stubs.
_PLANNED_CLAUDE_EVIDENCE: contextvars.ContextVar[Optional[dict[str, Any]]] = contextvars.ContextVar(
    "_PLANNED_CLAUDE_EVIDENCE", default=None
)


def _verify_planned_files(
    observed: dict[str, str],
    planned_files: dict[str, str],
    on_error: Callable[[str, str], _AmbiguousRouteHistoryError],
) -> None:
    """Ensure the exact backup evidence set observed during planning is unchanged."""
    for bak_key, expected_sha in planned_files.items():
        actual_sha = observed.get(bak_key)
        if actual_sha is None:
            raise on_error(
                f"backup {bak_key} observed during planning is no longer available",
                bak_key,
            )
        if actual_sha != expected_sha:
            raise on_error(
                f"backup {bak_key} changed between planning and execution",
                bak_key,
            )
    for bak_key in sorted(observed.keys() - planned_files.keys()):
        raise on_error(
            f"new backup {bak_key} appeared between planning and execution",
            bak_key,
        )


def _provenance_stamps(doc: dict[str, Any], *, openai_only: bool = False) -> frozenset[str]:
    """Return all backup stamp(s) (including explicit ``'0'`` origin) from provenance markers."""
    from . import install

    if openai_only:
        return install._openai_route_stamps(doc)
    ev = install._mode_evidence(doc)
    if ev is not None:
        return frozenset({ev[1], ev[2]})
    r_stamps = install._route_stamps(doc)
    if r_stamps:
        return r_stamps
    legacy = install._legacy_unverified_mode_record(doc)
    if legacy is not None:
        return frozenset({legacy[1], legacy[2]})
    return frozenset()


def _make_route_error_builder(
    data: Optional[dict[str, Any]],
    settings_path: Path,
) -> Callable[[str, str], _AmbiguousRouteHistoryError]:
    """Build a consistent fail-closed error factory with permission-aware guidance."""
    from . import install

    has_perm_state = isinstance(data, dict) and (
        install._mode_record(data) is not None
        or install._legacy_unverified_mode_record(data) is not None
        or (isinstance(data.get("permissions"), dict) and "defaultMode" in data["permissions"])
    )

    def _ambiguous(reason: str, backup_name: str) -> _AmbiguousRouteHistoryError:
        if has_perm_state:
            return _AmbiguousRouteHistoryError(
                f"Cannot verify prior Claude Code route: {reason}. "
                f"Restore {backup_name} and retry `tokenpak uninstall`. "
                f"If reconciling {settings_path.name} manually, first edit "
                f"`permissions.defaultMode` directly in {settings_path.name} to your "
                f"intended mode (to avoid touching Codex; alternatively "
                f"`tokenpak permissions reset --client claude-code` limits the "
                f"persistent tier reset to Claude Code, but still resets launcher "
                f"defaults for both Claude Code and Codex) BEFORE removing "
                f"`{install._INSTALLED_MODE_KEY}`; clear only TokenPak-owned routing "
                f"keys (preserve any custom gateway URL in ANTHROPIC_BASE_URL that "
                f"you own), then retry `tokenpak uninstall`."
            )
        return _AmbiguousRouteHistoryError(
            f"Cannot verify prior Claude Code route: {reason}. "
            f"Restore {backup_name} and retry `tokenpak uninstall`. "
            f"If reconciling {settings_path.name} manually, remove only TokenPak-owned "
            f"routing keys (TOKENPAK_INSTALLED_BASE_URL, TOKENPAK_PROFILE, and "
            f"ANTHROPIC_BASE_URL only if it points at TokenPak—preserve any custom "
            f"gateway URL that you own) and `{install._INSTALLED_MODE_KEY}` "
            f"(do not remove `{install._INSTALLED_MODE_KEY}` while `permissions.defaultMode` "
            f"still needs reconciliation), then retry `tokenpak uninstall`."
        )

    return _ambiguous


def _channel_is_managed(
    doc: dict[str, Any],
    env_dict: dict[str, Any],
    url_key: str,
) -> bool:
    """Strictly channel-orthogonal check for explicit TokenPak management on *doc*."""
    from . import install

    if url_key == "OPENAI_BASE_URL":
        return (
            install._owns_openai_base_url(env_dict)
            or install._INSTALLED_OPENAI_BASE_URL_KEY in env_dict
            or install._openai_route_stamp(doc) is not None
        )
    return (
        _owns_base_url(env_dict)
        or install._INSTALLED_BASE_URL_KEY in env_dict
        or install._routing_backup_stamp(doc) is not None
    )


def _has_claude_provenance(doc: dict[str, Any], env_dict: dict[str, Any]) -> bool:
    """Return True when *doc* shows active Claude routing ownership or provenance."""
    from . import install

    return (
        _owns_base_url(env_dict)
        or install._INSTALLED_BASE_URL_KEY in env_dict
        or install._routing_backup_stamp(doc) is not None
    )


def _check_candidate_local_rule_b(
    doc: dict[str, Any],
    env_dict: dict[str, Any],
    name: str,
    tracked_url_keys: tuple[str, ...],
    live_routed: set[str],
    has_any_provenance: bool,
    on_error: Callable[[str, str], _AmbiguousRouteHistoryError],
) -> Optional[_AmbiguousRouteHistoryError]:
    """Enforce candidate-local chronological Rule B (managed + unowned URL contradiction).

    Mirrors `_validate_chronological_timeline` Rule B exactly for applicable tracked
    channels so a self-contradictory candidate discovered via cross-channel or dynamic
    provenance cannot activate its timestamp or expand references.
    """
    from . import install

    for url_key in tracked_url_keys:
        if url_key not in live_routed:
            continue
        if url_key == "ANTHROPIC_BASE_URL" and not has_any_provenance:
            continue
        is_owned = (
            install._owns_openai_base_url(env_dict)
            if url_key == "OPENAI_BASE_URL"
            else _owns_base_url(env_dict)
        )
        if is_owned:
            continue
        raw_val = env_dict.get(url_key)
        has_nonempty = isinstance(raw_val, str) and bool(raw_val.strip())
        if has_nonempty and _channel_is_managed(doc, env_dict, url_key):
            return on_error(
                f"backup {name} captured an unrouted {url_key} inside a TokenPak-managed cycle",
                name,
            )
    return None


def _validate_chronological_timeline(
    timeline_entries: list[tuple[int, dict[str, Any], dict[str, Any], str]],
    live_doc: dict[str, Any],
    settings_path: Path,
    tracked_url_keys: tuple[str, ...],
    live_routed: set[str],
    on_error: Callable[[str, str], _AmbiguousRouteHistoryError],
    *,
    any_provenance_hint: bool = False,
) -> None:
    """Unified chronological cycle validation (oldest -> newest) per channel.

     Shared by BOTH pinned provenance walks and pure-unpinned fallback histories
    :
     - Truncates at the latest authoritative empty `{}` cycle boundary.
     - Latches `ever_managed = True` once explicit channel management appears
       (never resetting within the cycle).
     - Rejects unowned gateways appearing after management (Rule A), self-
       contradictory managed+unowned hops (Rule B), managed absence over a live
       pre-manage gateway (Rule C), direct unowned->owned OpenAI jumps inside
       Claude-era unified history without an intervening clean absent baseline
       (Rule D), and post-manage absence hiding an original baseline gateway
       (Rule E).
     - Preserves pre-1.38 purely unpinned Anthropic per-snapshot recovery when
       ZERO provenance markers exist anywhere in the active cycle.
    """
    from . import install

    if not timeline_entries:
        return
    dedup: dict[tuple[int, str], tuple[int, dict[str, Any], dict[str, Any], str]] = {}
    for entry in timeline_entries:
        dedup[(entry[0], entry[3])] = entry
    ordered = sorted(dedup.values(), key=lambda e: (e[0], e[3]))
    live_env = live_doc.get("env")
    live_env_dict = live_env if isinstance(live_env, dict) else {}
    live_ts = (ordered[-1][0] + 1) if ordered else 1
    ordered.append((live_ts, live_doc, live_env_dict, settings_path.name))

    # Start from the latest empty `{}` cycle boundary (if any).
    cycle_start = 0
    for idx, (_ts, s_doc, _s_env, _s_name) in enumerate(ordered[:-1]):
        if not s_doc:
            cycle_start = idx + 1
    active_cycle = ordered[cycle_start:]

    has_any_provenance = any_provenance_hint or any(
        install._routing_backup_stamp(s_doc) is not None
        or install._openai_route_stamp(s_doc) is not None
        for _ts, s_doc, _s_env, _s_name in active_cycle
    )

    for url_key in tracked_url_keys:
        if url_key not in live_routed:
            continue
        if url_key == "ANTHROPIC_BASE_URL" and not has_any_provenance:
            continue
        ever_managed = False
        unowned_pre_manage_active = False
        unowned_pre_manage_has_claude_prov = False
        baseline_pre_manage_url: Optional[str] = None
        for _ts, s_doc, s_env, s_name in active_cycle:
            is_owned = (
                install._owns_openai_base_url(s_env)
                if url_key == "OPENAI_BASE_URL"
                else _owns_base_url(s_env)
            )
            is_managed = _channel_is_managed(s_doc, s_env, url_key)
            raw_val = s_env.get(url_key)
            has_nonempty = isinstance(raw_val, str) and bool(raw_val.strip())

            if is_owned:
                if (
                    url_key == "OPENAI_BASE_URL"
                    and unowned_pre_manage_active
                    and unowned_pre_manage_has_claude_prov
                ):
                    raise on_error(
                        f"backup history captured an unrouted {url_key} inside a "
                        "TokenPak-routed cycle before managed routing resumed",
                        s_name,
                    )
                ever_managed = True
                unowned_pre_manage_active = False
                unowned_pre_manage_has_claude_prov = False
            elif has_nonempty:
                if ever_managed or is_managed:
                    raise on_error(
                        f"backup {s_name} captured an unrouted {url_key} inside a "
                        "TokenPak-managed cycle",
                        s_name,
                    )
                unowned_pre_manage_active = True
                # Accumulate Claude provenance across consecutive
                # unowned gateway snapshots until a clean absence clears it.
                unowned_pre_manage_has_claude_prov |= _has_claude_provenance(s_doc, s_env)
                baseline_pre_manage_url = raw_val
            else:
                if is_managed:
                    if unowned_pre_manage_active or baseline_pre_manage_url is not None:
                        raise on_error(
                            f"pinned backup chain has conflicting {url_key} absence "
                            "and an earlier gateway value",
                            s_name,
                        )
                    ever_managed = True
                elif not ever_managed:
                    # Clean pre-first-setup deletion of user's own gateway.
                    unowned_pre_manage_active = False
                    unowned_pre_manage_has_claude_prov = False
                    baseline_pre_manage_url = None
                elif baseline_pre_manage_url is not None:
                    raise on_error(
                        f"pinned backup chain has conflicting {url_key} absence "
                        "and an earlier gateway value",
                        s_name,
                    )


def _record_digest_checked(
    stamp: str,
    digest: str,
    source_name: str,
    settings_path: Path,
    local_expected: dict[str, str],
    shared_expected: Optional[dict[str, str]],
    on_error: Callable[[str, str], _AmbiguousRouteHistoryError],
) -> None:
    """Record *digest* for *stamp* into local and shared maps, rejecting conflicts."""
    if stamp == "0":
        return
    prev = local_expected.get(stamp)
    if prev is not None and prev != digest:
        raise on_error(
            f"conflicting backup digests recorded for {settings_path.name}.bak.{stamp}",
            source_name,
        )
    if shared_expected is not None:
        shared_prev = shared_expected.get(stamp)
        if shared_prev is not None and shared_prev != digest:
            raise on_error(
                f"conflicting backup digests recorded for {settings_path.name}.bak.{stamp}",
                source_name,
            )
        shared_expected[stamp] = digest
    local_expected[stamp] = digest


def _verify_backup_digest_bytes(
    stamp: str,
    expected_hash: str,
    settings_path: Path,
    observed: dict[str, str],
    snapshot_cache: Optional[dict[str, tuple[dict[str, Any], bytes, str]]],
    verified_out: Optional[set[str]],
    on_error: Callable[[str, str], _AmbiguousRouteHistoryError],
) -> None:
    """Verify exact raw bytes of `settings.json.bak.<stamp>` against *expected_hash*."""
    from . import install

    bak_name = f"{settings_path.name}.bak.{stamp}"
    bak_key = _evidence_key(bak_name)
    if bak_key not in observed or observed[bak_key].startswith("<"):
        if snapshot_cache is not None and bak_key in snapshot_cache:
            _doc, _raw_b, cached_digest = snapshot_cache[bak_key]
            observed[bak_key] = cached_digest
        else:
            bak_path = settings_path.with_name(bak_name)
            try:
                is_regular = bak_path.is_file() and not bak_path.is_symlink()
            except OSError as exc:
                observed[bak_key] = "<unreadable>"
                raise on_error(f"pinned backup {bak_name} is unreadable", bak_name) from exc
            if not is_regular:
                observed[bak_key] = "<unavailable>"
                raise on_error(f"pinned backup {bak_name} is unavailable", bak_name)
            try:
                doc, raw_b = install._load_settings_snapshot(bak_path)
            except (install.ClaudeSettingsError, OSError, RecursionError) as exc:
                observed[bak_key] = "<unreadable>"
                raise on_error(f"pinned backup {bak_name} is unreadable", bak_name) from exc
            if raw_b is None:
                observed[bak_key] = "<unavailable>"
                raise on_error(f"pinned backup {bak_name} is unavailable", bak_name)
            try:
                if bak_path.is_symlink():
                    observed[bak_key] = "<unavailable>"
                    raise on_error(f"pinned backup {bak_name} is unavailable", bak_name)
            except OSError as exc:
                observed[bak_key] = "<unreadable>"
                raise on_error(f"pinned backup {bak_name} is unreadable", bak_name) from exc
            digest = hashlib.sha256(raw_b).hexdigest()
            observed[bak_key] = digest
            if snapshot_cache is not None:
                snapshot_cache[bak_key] = (doc, raw_b, digest)
    if observed[bak_key] != expected_hash:
        raise on_error(f"pinned backup {bak_name} was modified after installation", bak_name)
    if verified_out is not None:
        verified_out.add(stamp)


def _read_regular_backup_snapshot(
    bak: Path,
    observed: dict[str, str],
    snapshot_cache: Optional[dict[str, tuple[dict[str, Any], bytes, str]]],
    on_error: Callable[[str, str], _AmbiguousRouteHistoryError],
) -> tuple[dict[str, Any], bytes]:
    """Read, validate, hash, and cache a single regular backup snapshot."""
    from . import install

    key = _evidence_key(bak.name)
    observed.setdefault(key, "<enumerated>")
    if snapshot_cache is not None and key in snapshot_cache:
        doc, raw_bytes, digest = snapshot_cache[key]
        observed[key] = digest
        if "env" in doc and not isinstance(doc["env"], dict):
            raise on_error(f"pinned backup {bak.name} has an invalid 'env' field", bak.name)
        bad_doc = install._malformed_provenance_marker(doc)
        if bad_doc is not None:
            raise on_error(
                f"{bad_doc} provenance marker in {bak.name} is malformed or inconsistent",
                bak.name,
            )
        return doc, raw_bytes
    try:
        is_regular = bak.is_file() and not bak.is_symlink()
    except OSError as exc:
        observed[key] = "<unreadable>"
        raise on_error(f"pinned backup {bak.name} is unreadable", bak.name) from exc
    if not is_regular:
        observed[key] = "<unavailable>"
        raise on_error(f"pinned backup {bak.name} is unavailable", bak.name)
    try:
        doc, raw_bytes = install._load_settings_snapshot(bak)
    except (install.ClaudeSettingsError, OSError, RecursionError) as exc:
        observed[key] = "<unreadable>"
        raise on_error(f"pinned backup {bak.name} is unreadable", bak.name) from exc
    if raw_bytes is None:
        observed[key] = "<unavailable>"
        raise on_error(f"pinned backup {bak.name} is unavailable", bak.name)
    try:
        if bak.is_symlink():
            observed[key] = "<unavailable>"
            raise on_error(f"pinned backup {bak.name} is unavailable", bak.name)
    except OSError as exc:
        observed[key] = "<unreadable>"
        raise on_error(f"pinned backup {bak.name} is unreadable", bak.name) from exc
    digest = hashlib.sha256(raw_bytes).hexdigest()
    observed[key] = digest
    if snapshot_cache is not None:
        snapshot_cache[key] = (doc, raw_bytes, digest)
    if "env" in doc and not isinstance(doc["env"], dict):
        raise on_error(f"pinned backup {bak.name} has an invalid 'env' field", bak.name)
    bad_doc = install._malformed_provenance_marker(doc)
    if bad_doc is not None:
        raise on_error(
            f"{bad_doc} provenance marker in {bak.name} is malformed or inconsistent",
            bak.name,
        )
    return doc, raw_bytes


def _collect_unconditional_receipts(
    doc: dict[str, Any],
    source_name: str,
    settings_path: Path,
    lower_bound_ts: Optional[int],
    auxiliary_digests_out: list[tuple[Optional[int], str, str, str]],
    unverified_openai_out: list[tuple[Optional[int], str]],
    on_error: Callable[[str, str], _AmbiguousRouteHistoryError],
    *,
    source_ts: Optional[int] = None,
    deferred_errors: Optional[list[tuple[int, _AmbiguousRouteHistoryError]]] = None,
) -> None:
    """Collect ALL Claude+OpenAI auxiliary digests and stamp-only OpenAI receipts."""
    from . import install

    try:
        digests = install._all_recorded_digests(doc)
        for d_stamp, d_hash in install._openai_recorded_digests(doc).items():
            if d_stamp in digests and digests[d_stamp] != d_hash:
                err = on_error(
                    f"conflicting backup digests recorded for {settings_path.name}.bak.{d_stamp}",
                    source_name,
                )
                if deferred_errors is not None and source_ts is not None:
                    deferred_errors.append((source_ts, err))
                    return
                raise err
            digests[d_stamp] = d_hash
    except install._ModeRecoveryError as exc:
        err = on_error(str(exc), source_name)
        if deferred_errors is not None and source_ts is not None:
            deferred_errors.append((source_ts, err))
            return
        raise err from exc
    for d_stamp, d_hash in digests.items():
        if d_stamp == "0":
            continue
        if lower_bound_ts is not None and int(d_stamp) < lower_bound_ts:
            continue
        auxiliary_digests_out.append((source_ts, d_stamp, d_hash, source_name))

    # Collect nonzero stamp-only OpenAI receipts
    # unconditionally across EVERY active traversal for boundary-reconciled enforcement.
    o_ev = install._openai_route_evidence(doc)
    if o_ev is not None and o_ev[0] != "0" and o_ev[0] not in o_ev[1]:
        if lower_bound_ts is None or int(o_ev[0]) >= lower_bound_ts:
            unverified_openai_out.append((source_ts, o_ev[0]))


def _latest_empty_boundary_ts(
    timeline_entries: Sequence[tuple[int, dict[str, Any], dict[str, Any], str]],
) -> Optional[int]:
    """Return the newest authoritative nonzero ``{}`` boundary timestamp in *timeline_entries*."""
    latest: Optional[int] = None
    for t_ts, t_doc, _t_env, _t_name in timeline_entries:
        if t_ts > 0 and not t_doc:
            latest = t_ts if latest is None else max(latest, t_ts)
    return latest


def _reconcile_and_verify_auxiliary_receipts(
    auxiliary_digests: Sequence[tuple[Optional[int], str, str, str]],
    unverified_openai: Sequence[tuple[Optional[int], str]],
    final_empty_ts: Optional[int],
    settings_path: Path,
    observed: dict[str, str],
    snapshot_cache: Optional[dict[str, tuple[dict[str, Any], bytes, str]]],
    local_expected: dict[str, str],
    shared_expected_digests: Optional[dict[str, str]],
    verified_digests: set[str],
    shared_verified_digests: Optional[set[str]],
    on_error: Callable[[str, str], _AmbiguousRouteHistoryError],
) -> None:
    """Reconcile auxiliary digest and stamp-only OpenAI obligations against *final_empty_ts*.

    Drops obligations strictly below the authoritative ``{}`` boundary while strictly
    enforcing every digest conflict, digest check, and stamp-only OpenAI check at or
    above ``final_empty_ts`` (including AT ``final_empty_ts`` itself).
    """
    from . import install

    active_digests: dict[str, tuple[str, str]] = {}
    for source_ts, d_stamp, d_hash, source_name in auxiliary_digests:
        if d_stamp == "0":
            continue
        target_ts = int(d_stamp)
        if final_empty_ts is not None:
            if target_ts < final_empty_ts:
                continue
            if source_ts is not None and source_ts < final_empty_ts:
                continue
        _record_digest_checked(
            d_stamp,
            d_hash,
            source_name,
            settings_path,
            local_expected,
            shared_expected_digests,
            on_error,
        )
        active_digests[d_stamp] = (d_hash, source_name)

    for d_stamp, (expected_hash, _source_name) in active_digests.items():
        if d_stamp not in verified_digests and (
            shared_verified_digests is None or d_stamp not in shared_verified_digests
        ):
            _verify_backup_digest_bytes(
                d_stamp,
                expected_hash,
                settings_path,
                observed,
                snapshot_cache,
                shared_verified_digests,
                on_error,
            )
            verified_digests.add(d_stamp)

    if shared_expected_digests is not None:
        for d_stamp, expected_hash in shared_expected_digests.items():
            if final_empty_ts is not None and int(d_stamp) < final_empty_ts:
                continue
            if d_stamp not in verified_digests and (
                shared_verified_digests is None or d_stamp not in shared_verified_digests
            ):
                _verify_backup_digest_bytes(
                    d_stamp,
                    expected_hash,
                    settings_path,
                    observed,
                    snapshot_cache,
                    shared_verified_digests,
                    on_error,
                )
                verified_digests.add(d_stamp)

    for source_ts, u_stamp in unverified_openai:
        if u_stamp == "0":
            continue
        target_ts = int(u_stamp)
        if final_empty_ts is not None:
            if target_ts < final_empty_ts:
                continue
            if source_ts is not None and source_ts < final_empty_ts:
                continue
        if u_stamp not in verified_digests and (
            shared_verified_digests is None or u_stamp not in shared_verified_digests
        ):
            bak_name = f"{settings_path.name}.bak.{u_stamp}"
            raise on_error(
                f"{install._INSTALLED_OPENAI_ROUTE_KEY}=route:{u_stamp} has no "
                "recorded backup digest to verify integrity",
                bak_name,
            )


def _enforce_empty_cycle_boundary_consistency(
    timeline_entries: list[tuple[int, dict[str, Any], dict[str, Any], str]],
    chain_groups: Sequence[Optional[list[tuple[int, dict[str, Any]]]]],
    settings_path: Path,
    on_error: Callable[[str, str], _AmbiguousRouteHistoryError],
) -> None:
    """Ensure restoration chains never cross an active-cycle `{}` boundary."""
    latest_empty_ts = _latest_empty_boundary_ts(timeline_entries)
    if latest_empty_ts is None:
        return
    for chain_entries in chain_groups:
        if not chain_entries:
            continue
        for e_ts, _e_env in chain_entries:
            if e_ts != 0 and e_ts < latest_empty_ts:
                bak_name = (
                    f"{settings_path.name}.bak.{e_ts}" if e_ts > 0 else f"{settings_path.name}.bak"
                )
                raise on_error(
                    f"pinned backup chain crosses an empty settings boundary at "
                    f"{settings_path.name}.bak.{latest_empty_ts} to reach {bak_name}",
                    bak_name,
                )


def _run_interval_and_reference_closure(
    interval_nodes: list[
        tuple[
            dict[str, Any],
            Optional[int],
            str,
            dict[str, Any],
            bool,
            tuple[str, ...],
            Optional[int],
        ]
    ],
    seed_stamps: set[str],
    seed_queue: list[tuple[Optional[int], int, Optional[Path], Optional[int]]],
    settings_path: Path,
    stamped_files: list[tuple[int, Path]],
    observed: dict[str, str],
    snapshot_cache: Optional[dict[str, tuple[dict[str, Any], bytes, str]]],
    auxiliary_digests_out: list[tuple[Optional[int], str, str, str]],
    unverified_openai_out: list[tuple[Optional[int], str]],
    timeline_out: list[tuple[int, dict[str, Any], dict[str, Any], str]],
    active_stamps_out: Optional[set[str]],
    on_error: Callable[[str, str], _AmbiguousRouteHistoryError],
    *,
    tracked_url_keys: tuple[str, ...] = (),
    live_routed: Optional[set[str]] = None,
    any_provenance_hint: bool = False,
) -> None:
    """Two-phase O(N log N) inverted-index fixed-point closure over intervals and references.

    - Phase 1 (Discovery): Inverted index `ref_to_cands` + Union-Find `next_unindexed`
      visit each backup AT MOST ONCE (O(N)); max-heap `queue` (newest-first) + deferred
      errors/obligations converge monotonically on `final_empty_ts` regardless of visit
      order, preserving clamped active portions `(lb, upper)` of crossing intervals.
    - Phase 2 (Enforcement): Discards only deferred errors strictly below `final_empty_ts`
      and raises every error/collision/violation at or above `final_empty_ts`.
    """
    if not interval_nodes and not seed_queue:
        return

    n_stamped = len(stamped_files)
    stamped_ts = [ts for ts, _ in stamped_files]
    prefix_len = len(f"{settings_path.name}.bak.")
    num_ts_names: dict[int, list[str]] = {}
    for ts_num, ts_path in stamped_files:
        num_ts_names.setdefault(ts_num, []).append(ts_path.name)

    deferred_errors: list[tuple[int, _AmbiguousRouteHistoryError]] = []
    recorded_collision_ts: set[int] = set()

    def _has_ts_collision(ts_num: int) -> bool:
        names = num_ts_names.get(ts_num)
        return names is not None and len(names) > 1

    def _record_ts_collision(ts_num: int) -> None:
        if ts_num in recorded_collision_ts:
            return
        names = num_ts_names.get(ts_num)
        if names is not None and len(names) > 1:
            recorded_collision_ts.add(ts_num)
            deferred_errors.append(
                (
                    ts_num,
                    on_error(
                        f"ambiguous numeric timestamp collision between backups ({', '.join(names)})",
                        names[0],
                    ),
                )
            )

    # Union-Find "next unindexed slot" over `stamped_files` so overlapping dynamic
    # intervals visit each backup at most once in O(N alpha(N)) time.
    next_unindexed = list(range(n_stamped + 1))

    def _find_next(idx: int) -> int:
        while idx < n_stamped and next_unindexed[idx] != idx:
            next_unindexed[idx] = next_unindexed[next_unindexed[idx]]
            idx = next_unindexed[idx]
        return idx

    active_stamps: set[str] = set()
    ref_to_cands: dict[str, list[tuple[int, Path, Optional[int]]]] = {}
    indexed_keys: set[str] = set()
    cand_meta_cache: dict[str, Optional[tuple[dict[str, Any], frozenset[str], frozenset[str]]]] = {}
    direct_specs_by_cand: dict[
        str,
        list[tuple[frozenset[str], set[str], dict[str, Any], bool, tuple[str, ...]]],
    ] = {}
    expanded_keys: set[str] = set()
    # Max-heap ordered by timestamp descending `(-ts, seq, bak, lb)` so strictly
    # monotonic causal paths down to any `{}` boundary execute before older nodes.
    queue: list[tuple[int, int, Path, Optional[int]]] = []
    heap_seq = 0
    zero_node_specs: list[
        tuple[
            Optional[int],
            Optional[int],
            tuple[frozenset[str], set[str], dict[str, Any], bool, tuple[str, ...]],
        ]
    ] = []
    pending_zero_intervals: list[tuple[int, int, int, Optional[int], Optional[int]]] = []
    zero_heap_seq = 0
    # Track highest covered / scheduled zero-origin interval to coalesce redundant
    # `(0, upper)` intervals in O(log N) instead of quadratic list scans.
    covered_zero_set = False
    covered_zero_lb: Optional[int] = None
    covered_zero_all = False
    covered_zero_upper = 0
    scheduled_zero_set = False
    scheduled_zero_lb: Optional[int] = None
    scheduled_zero_all = False
    scheduled_zero_upper = 0

    def _lb_covers(existing_lb: Optional[int], new_lb: Optional[int]) -> bool:
        return existing_lb is None or (new_lb is not None and new_lb >= existing_lb)

    def _zero_is_covered(upper_ts: Optional[int], eff_lb: Optional[int]) -> bool:
        if not covered_zero_set or not _lb_covers(covered_zero_lb, eff_lb):
            return False
        return covered_zero_all or (upper_ts is not None and upper_ts <= covered_zero_upper)

    def _mark_zero_covered(upper_ts: Optional[int], eff_lb: Optional[int]) -> None:
        nonlocal covered_zero_set, covered_zero_lb, covered_zero_all, covered_zero_upper
        if not covered_zero_set:
            covered_zero_set = True
            covered_zero_lb = eff_lb
            covered_zero_all = upper_ts is None
            covered_zero_upper = upper_ts or 0
            return
        if _lb_covers(eff_lb, covered_zero_lb):
            covered_zero_lb = eff_lb
            if upper_ts is None:
                covered_zero_all = True
                covered_zero_upper = 0
            elif not covered_zero_all and upper_ts > covered_zero_upper:
                covered_zero_upper = upper_ts

    def _push_zero_interval(upper_ts: Optional[int], lb: Optional[int]) -> None:
        nonlocal zero_heap_seq, scheduled_zero_set, scheduled_zero_lb
        nonlocal scheduled_zero_all, scheduled_zero_upper
        eff_lb = _effective_lb(lb)
        if _zero_is_covered(upper_ts, eff_lb):
            return
        if scheduled_zero_set and _lb_covers(scheduled_zero_lb, eff_lb):
            if scheduled_zero_all or (upper_ts is not None and upper_ts <= scheduled_zero_upper):
                return
        if not scheduled_zero_set:
            scheduled_zero_set = True
            scheduled_zero_lb = eff_lb
            scheduled_zero_all = upper_ts is None
            scheduled_zero_upper = upper_ts or 0
        elif _lb_covers(eff_lb, scheduled_zero_lb):
            scheduled_zero_lb = eff_lb
            if upper_ts is None:
                scheduled_zero_all = True
                scheduled_zero_upper = 0
            elif not scheduled_zero_all and upper_ts > scheduled_zero_upper:
                scheduled_zero_upper = upper_ts
        zero_heap_seq += 1
        heapq.heappush(
            pending_zero_intervals,
            (0 if upper_ts is None else 1, -(upper_ts or 0), zero_heap_seq, upper_ts, eff_lb),
        )

    def _push_queue(ts: int, bak: Path, lb: Optional[int]) -> None:
        nonlocal heap_seq
        heap_seq += 1
        heapq.heappush(queue, (-ts, heap_seq, bak, lb))

    def _check_direct_spec(
        ts: int,
        bak: Path,
        ref_doc: dict[str, Any],
        c_stamps: frozenset[str],
        o_stamps: frozenset[str],
        direct_spec: tuple[frozenset[str], set[str], dict[str, Any], bool, tuple[str, ...]],
    ) -> None:
        node_stamps, node_routed, lower_env_dict, node_openai_only, node_tracked_keys = direct_spec
        cand_stamps = (o_stamps or c_stamps) if node_openai_only else c_stamps
        if not (cand_stamps & node_stamps):
            return
        cand_env = ref_doc.get("env")
        if not isinstance(cand_env, dict):
            deferred_errors.append(
                (
                    ts,
                    on_error(
                        f"same-provenance backup {bak.name} has an invalid 'env' field",
                        bak.name,
                    ),
                )
            )
            return
        cand_routed = set(_routing_keys(cand_env))
        missing_owned = False
        for key in node_tracked_keys:
            if key in node_routed and key not in cand_routed:
                missing_owned = True
                break
        if not node_openai_only and not missing_owned and "TOKENPAK_PROFILE" in node_routed:
            if "TOKENPAK_PROFILE" not in cand_routed and (
                "TOKENPAK_PROFILE" in cand_env or "TOKENPAK_PROFILE" in lower_env_dict
            ):
                missing_owned = True
        if missing_owned:
            deferred_errors.append(
                (
                    ts,
                    on_error(
                        f"ambiguous same-provenance backup {bak.name} contains an "
                        "unrouted or conflicting routing state",
                        bak.name,
                    ),
                )
            )

    def _try_get_doc_meta(
        ts: int,
        bak: Path,
    ) -> Optional[tuple[dict[str, Any], frozenset[str], frozenset[str]]]:
        key = _evidence_key(bak.name)
        if key in cand_meta_cache:
            return cand_meta_cache[key]
        try:
            doc, _raw = _read_regular_backup_snapshot(bak, observed, snapshot_cache, on_error)
        except _AmbiguousRouteHistoryError as exc:
            deferred_errors.append((ts, exc))
            cand_meta_cache[key] = None
            return None
        c_stamps = _provenance_stamps(doc, openai_only=False)
        o_stamps = _provenance_stamps(doc, openai_only=True)
        meta = (doc, c_stamps, o_stamps)
        cand_meta_cache[key] = meta
        return meta

    def _activate_stamp(stamp: str) -> None:
        if stamp in active_stamps:
            return
        active_stamps.add(stamp)
        waiting = ref_to_cands.pop(stamp, None)
        if not waiting:
            return
        for c_ts, c_path, c_lb in waiting:
            c_key = _evidence_key(c_path.name)
            if c_key not in expanded_keys:
                _push_queue(c_ts, c_path, c_lb)

    def _index_candidate(ts: int, cand: Path, cand_lb: Optional[int]) -> None:
        c_key = _evidence_key(cand.name)
        if c_key in indexed_keys:
            return
        indexed_keys.add(c_key)
        if _has_ts_collision(ts):
            _record_ts_collision(ts)
            # Never index, queue, or activate provenance from an ambiguous
            # colliding candidate so it cannot indirectly establish its own exclusion.
            return
        meta = _try_get_doc_meta(ts, cand)
        if meta is None:
            return
        _doc, c_stamps, o_stamps = meta
        cand_all_stamps = c_stamps | o_stamps
        if not cand_all_stamps:
            return
        if cand_all_stamps & active_stamps:
            if c_key not in expanded_keys:
                _push_queue(ts, cand, cand_lb)
            return
        for ref_s in cand_all_stamps:
            ref_to_cands.setdefault(ref_s, []).append((ts, cand, cand_lb))

    # Propagate every authoritative `{}` boundary already present
    # in `timeline_out` AND tighten it monotonically whenever closure reaches an
    # unambiguous `{}` snapshot so errors/obligations strictly below it are excluded.
    known_empty_ts: Optional[int] = _latest_empty_boundary_ts(timeline_out)

    def _effective_lb(lb: Optional[int]) -> Optional[int]:
        if lb is None:
            return known_empty_ts
        if known_empty_ts is None:
            return lb
        return max(lb, known_empty_ts)

    def _register_dynamic_interval(
        lower_ts: int, upper_ts: Optional[int], lower_bound: Optional[int]
    ) -> None:
        eff_lb = _effective_lb(lower_bound)
        effective_lower = max(lower_ts, eff_lb) if eff_lb is not None else lower_ts
        lo = bisect.bisect_right(stamped_ts, effective_lower)
        hi = bisect.bisect_left(stamped_ts, upper_ts) if upper_ts is not None else n_stamped
        if lo >= hi:
            return
        # Register all unindexed candidates in `observed` BEFORE reading any.
        to_index: list[tuple[int, Path]] = []
        idx = _find_next(lo)
        while idx < hi:
            ts, cand = stamped_files[idx]
            next_unindexed[idx] = _find_next(idx + 1)
            observed.setdefault(_evidence_key(cand.name), "<enumerated>")
            to_index.append((ts, cand))
            idx = _find_next(idx + 1)
        for ts, cand in reversed(to_index):
            _index_candidate(ts, cand, eff_lb)

    # 1. Register initial channel intervals and direct-match specs ONCE.
    initial_stamps_to_activate: set[str] = set(seed_stamps)
    initial_cands_to_index: list[tuple[int, Path, Optional[int]]] = []
    for (
        node_doc,
        upper_ts,
        hop_stamp,
        lower_doc,
        node_openai_only,
        node_tracked_keys,
        node_lower_bound,
    ) in reversed(interval_nodes):
        initial_stamps_to_activate.update(_provenance_stamps(node_doc, openai_only=False))
        initial_stamps_to_activate.update(_provenance_stamps(node_doc, openai_only=True))
        initial_stamps_to_activate.add(hop_stamp)
        node_env = node_doc.get("env")
        if not isinstance(node_env, dict):
            continue
        node_stamps = _provenance_stamps(node_doc, openai_only=node_openai_only)
        if not node_stamps and node_openai_only:
            node_stamps = _provenance_stamps(node_doc, openai_only=False)
        if not node_stamps:
            continue
        lower_env = lower_doc.get("env")
        lower_env_dict = lower_env if isinstance(lower_env, dict) else {}
        node_routed = set(_routing_keys(node_env))
        direct_spec = (
            node_stamps,
            node_routed,
            lower_env_dict,
            node_openai_only,
            node_tracked_keys,
        )
        lower_ts = int(hop_stamp)
        eff_node_lb = _effective_lb(node_lower_bound)
        if lower_ts == 0:
            # Defer zero-origin interval indexing until
            # nonzero references discover reachable `{}` boundaries first, while
            # keeping `direct_spec` active immediately for any popped candidate.
            zero_node_specs.append((eff_node_lb, upper_ts, direct_spec))
            _push_zero_interval(upper_ts, eff_node_lb)
            continue
        effective_lower = max(lower_ts, eff_node_lb) if eff_node_lb is not None else lower_ts
        lo = bisect.bisect_right(stamped_ts, effective_lower)
        hi = bisect.bisect_left(stamped_ts, upper_ts) if upper_ts is not None else n_stamped
        if lo >= hi:
            continue
        for idx in range(lo, hi):
            ts, cand = stamped_files[idx]
            c_key = _evidence_key(cand.name)
            observed.setdefault(c_key, "<enumerated>")
            direct_specs_by_cand.setdefault(c_key, []).append(direct_spec)
            if next_unindexed[idx] == idx:
                next_unindexed[idx] = _find_next(idx + 1)
                initial_cands_to_index.append((ts, cand, eff_node_lb))

    for ts, cand, cand_lb in reversed(initial_cands_to_index):
        _index_candidate(ts, cand, cand_lb)

    # 2. Seed initial stamps and cross-channel references (including their intervals!).
    for stamp in initial_stamps_to_activate:
        _activate_stamp(stamp)
    nonzero_seeds: list[tuple[Optional[int], int, Path, Optional[int]]] = []
    clamped_interval_seeds: list[tuple[Optional[int], int, Optional[int]]] = []
    for src_ts, ref_ts, ref_path, ref_lb in seed_queue:
        eff_lb = _effective_lb(ref_lb)
        if ref_path is None:
            if ref_ts == 0:
                # Defer zero-origin interval until nonzero refs
                # discover reachable `{}` boundaries first.
                _push_zero_interval(src_ts, eff_lb)
            else:
                # Clamped active interval from a crossing cross-channel reference.
                clamped_interval_seeds.append((src_ts, ref_ts, eff_lb))
            continue
        nonzero_seeds.append((src_ts, ref_ts, ref_path, ref_lb))
    nonzero_seeds.sort(key=lambda item: item[1], reverse=True)
    for src_ts, ref_ts, ref_path, ref_lb in nonzero_seeds:
        eff_lb = _effective_lb(ref_lb)
        if eff_lb is not None and ref_ts < eff_lb:
            # Preserve the clamped active portion `(eff_lb, src_ts)` while
            # excluding the obsolete target `ref_ts < eff_lb` itself.
            _register_dynamic_interval(ref_ts, src_ts, eff_lb)
            continue
        if _has_ts_collision(ref_ts):
            _record_ts_collision(ref_ts)
            # Preserve interval `(ref_ts, src_ts)` from non-colliding parent
            # `src_ts`, but never read or expand the ambiguous colliding target.
            _register_dynamic_interval(ref_ts, src_ts, eff_lb)
            continue
        meta_seed = _try_get_doc_meta(ref_ts, ref_path)
        if meta_seed is not None:
            ref_doc_seed, _c_s_seed, _o_s_seed = meta_seed
            if not ref_doc_seed and ref_ts > 0:
                known_empty_ts = ref_ts if known_empty_ts is None else max(known_empty_ts, ref_ts)
                eff_lb = _effective_lb(eff_lb)
        _register_dynamic_interval(ref_ts, src_ts, eff_lb)
        if meta_seed is not None and _evidence_key(ref_path.name) not in expanded_keys:
            _push_queue(ref_ts, ref_path, eff_lb)
    for src_ts, ref_ts, eff_lb in clamped_interval_seeds:
        _register_dynamic_interval(ref_ts, src_ts, eff_lb)

    # 3. Single O(N) inverted-index newest-first max-heap fixed-point loop.
    # Always drain nonzero reference hops before expanding zero-origin intervals
    # so any reachable `{}` boundary tightens `known_empty_ts` first.
    while queue or pending_zero_intervals:
        if not queue:
            _p, _nu, _seq, z_upper, z_lb = heapq.heappop(pending_zero_intervals)
            eff_z_lb = _effective_lb(z_lb)
            if not _zero_is_covered(z_upper, eff_z_lb):
                _register_dynamic_interval(0, z_upper, eff_z_lb)
                _mark_zero_covered(z_upper, eff_z_lb)
            continue
        neg_ts, _seq, bak, ref_lb = heapq.heappop(queue)
        ref_ts = -neg_ts
        eff_lb = _effective_lb(ref_lb)
        bak_key = _evidence_key(bak.name)
        if bak_key in expanded_keys:
            continue
        if eff_lb is not None and ref_ts < eff_lb:
            continue
        if _has_ts_collision(ref_ts):
            _record_ts_collision(ref_ts)
            # Never expand, activate stamps, or follow children from a colliding candidate.
            continue
        expanded_keys.add(bak_key)

        meta = _try_get_doc_meta(ref_ts, bak)
        if meta is None:
            continue
        ref_doc, c_stamps, o_stamps = meta

        # Pre-validate complete candidate self-validity (direct-spec
        # ownership, candidate-local chronological Rule B ownership contradictions,
        # strict monotonicity across ALL nonzero references, and receipt consistency)
        # BEFORE activating `ref_ts`, updating `timeline_out`, or expanding any children.
        err_count_before = len(deferred_errors)
        for direct_spec in direct_specs_by_cand.pop(bak_key, ()):
            _check_direct_spec(ref_ts, bak, ref_doc, c_stamps, o_stamps, direct_spec)
        for z_spec_lb, z_spec_upper, z_direct_spec in zero_node_specs:
            if ref_ts > (z_spec_lb or 0) and (z_spec_upper is None or ref_ts < z_spec_upper):
                _check_direct_spec(ref_ts, bak, ref_doc, c_stamps, o_stamps, z_direct_spec)

        ref_env = ref_doc.get("env")
        ref_env_dict = ref_env if isinstance(ref_env, dict) else {}
        if tracked_url_keys and live_routed:
            rule_b_err = _check_candidate_local_rule_b(
                ref_doc,
                ref_env_dict,
                bak.name,
                tracked_url_keys,
                live_routed,
                any_provenance_hint or bool(c_stamps or o_stamps or active_stamps),
                on_error,
            )
            if rule_b_err is not None:
                deferred_errors.append((ref_ts, rule_b_err))

        all_child_stamps = sorted(c_stamps | o_stamps, key=int, reverse=True)
        for child_stamp in all_child_stamps:
            if child_stamp != "0" and int(child_stamp) >= ref_ts:
                deferred_errors.append(
                    (
                        ref_ts,
                        on_error(
                            f"non-monotonic backup link from {bak.name} to "
                            f"{settings_path.name}.bak.{child_stamp}",
                            f"{settings_path.name}.bak.{child_stamp}",
                        ),
                    )
                )

        cand_aux_digests: list[tuple[Optional[int], str, str, str]] = []
        cand_unverified_openai: list[tuple[Optional[int], str]] = []
        if ref_doc:
            _collect_unconditional_receipts(
                ref_doc,
                bak.name,
                settings_path,
                eff_lb,
                cand_aux_digests,
                cand_unverified_openai,
                on_error,
                source_ts=ref_ts,
                deferred_errors=deferred_errors,
            )

        if len(deferred_errors) > err_count_before:
            # Self-invalid candidate MUST NOT activate its timestamp, commit
            # timeline/obligations, or expand references that could suppress its error.
            continue

        auxiliary_digests_out.extend(cand_aux_digests)
        unverified_openai_out.extend(cand_unverified_openai)
        timeline_out.append((ref_ts, ref_doc, ref_env_dict, bak.name))

        # Preserve exact suffix identity (e.g. "02000" vs "2000").
        exact_suffix = bak.name[prefix_len:] if len(bak.name) > prefix_len else str(ref_ts)
        _activate_stamp(exact_suffix)
        if not ref_doc:
            if ref_ts > 0 and not _has_ts_collision(ref_ts):
                known_empty_ts = ref_ts if known_empty_ts is None else max(known_empty_ts, ref_ts)
            continue

        # Sort children descending so a direct `{}` boundary child (e.g. `2000`)
        # tightens `known_empty_ts` BEFORE sibling `"0"` or older references run.
        for child_stamp in all_child_stamps:
            if child_stamp == "0":
                _activate_stamp("0")
                _push_zero_interval(ref_ts, eff_lb)
                continue
            child_ts = int(child_stamp)
            cur_eff_lb = _effective_lb(eff_lb)
            if cur_eff_lb is not None and child_ts < cur_eff_lb:
                # Preserve the clamped active portion `(cur_eff_lb, ref_ts)` and
                # activate `child_stamp` while excluding the obsolete target `child_ts`.
                _activate_stamp(child_stamp)
                _register_dynamic_interval(child_ts, ref_ts, cur_eff_lb)
                continue
            if _has_ts_collision(child_ts):
                _record_ts_collision(child_ts)
                # Preserve interval `(child_ts, ref_ts)` from non-colliding parent
                # `ref_ts`, but never read, expand, or enqueue the colliding child itself.
                _activate_stamp(child_stamp)
                _register_dynamic_interval(child_ts, ref_ts, cur_eff_lb)
                continue
            child_bak = settings_path.with_name(f"{settings_path.name}.bak.{child_stamp}")
            child_meta = _try_get_doc_meta(child_ts, child_bak)
            if child_meta is not None:
                child_doc, _c_s, _o_s = child_meta
                if not child_doc and child_ts > 0:
                    known_empty_ts = (
                        child_ts if known_empty_ts is None else max(known_empty_ts, child_ts)
                    )
                    cur_eff_lb = _effective_lb(cur_eff_lb)
            _activate_stamp(child_stamp)
            # Expand `(child_ts, ref_ts)` clamped by `cur_eff_lb`.
            _register_dynamic_interval(child_ts, ref_ts, cur_eff_lb)
            if child_meta is not None and _evidence_key(child_bak.name) not in expanded_keys:
                _push_queue(child_ts, child_bak, cur_eff_lb)

    # Phase 2: Enforce deferred errors at or above `known_empty_ts` in
    # ascending chronological order, discarding only obsolete pre-boundary errors.
    final_empty_ts = known_empty_ts
    for err_ts, exc in sorted(deferred_errors, key=lambda item: item[0]):
        if final_empty_ts is not None and err_ts < final_empty_ts:
            continue
        raise exc

    if active_stamps_out is not None:
        active_stamps_out.update(active_stamps)


def _walk_channel_history(
    start_doc: Optional[dict[str, Any]],
    settings_path: Path,
    *,
    openai_only: bool,
    allow_unified_root: bool,
    tracked_url_keys: tuple[str, ...],
    initial_fallback_entries: Optional[
        list[tuple[int, dict[str, Any], dict[str, Any], str]]
    ] = None,
    observed: dict[str, str],
    prelisted: Optional[tuple[list[tuple[int, Path]], list[Path]]],
    snapshot_cache: Optional[dict[str, tuple[dict[str, Any], bytes, str]]],
    local_expected: dict[str, str],
    shared_expected_digests: Optional[dict[str, str]],
    shared_verified_digests: Optional[set[str]],
    auxiliary_digests_out: list[tuple[Optional[int], str, str, str]],
    unverified_openai_out: list[tuple[Optional[int], str]],
    timeline_out: list[tuple[int, dict[str, Any], dict[str, Any], str]],
    interval_nodes_out: list[
        tuple[
            dict[str, Any],
            Optional[int],
            str,
            dict[str, Any],
            bool,
            tuple[str, ...],
            Optional[int],
        ]
    ],
    seed_stamps_out: set[str],
    seed_queue_out: list[tuple[Optional[int], int, Optional[Path], Optional[int]]],
    on_error: Callable[[str, str], _AmbiguousRouteHistoryError],
) -> tuple[list[tuple[int, dict[str, Any]]], set[str], list[tuple[int, Path]]]:
    """Iteratively walk alternating pinned chains and fallback scans (O(1) stack).

    A fallback is selected through its linked receipt. Digests and stamp-only OpenAI
    receipts always count. An authoritative `{}` stays the lower boundary across a
    fallback, chain entries have timestamps to compare with it, and two backups with
    the same numeric timestamp are rejected.
    """
    from . import install

    def _hop_stamp(doc: dict[str, Any]) -> Optional[str]:
        if openai_only:
            o_stamp = install._openai_route_stamp(doc)
            if o_stamp is not None:
                return o_stamp
        return install._routing_backup_stamp(doc)

    stamped_files: list[tuple[int, Path]] = []
    legacy_files: list[Path] = []
    num_ts_names: dict[int, list[str]] = {}
    prelisted_loaded = False

    def _ensure_prelisted() -> None:
        nonlocal stamped_files, legacy_files, prelisted_loaded
        if prelisted_loaded:
            return
        if prelisted is not None:
            stamped_files, legacy_files = prelisted
        else:
            try:
                stamped_files, legacy_files = _list_all_backups(settings_path)
            except OSError as exc:
                raise on_error(
                    f"could not inspect backup directory {settings_path.parent}",
                    settings_path.name,
                ) from exc
        for ts_num, ts_path in stamped_files:
            num_ts_names.setdefault(ts_num, []).append(ts_path.name)
        prelisted_loaded = True

    if prelisted is not None:
        _ensure_prelisted()

    def _check_hop_collision(ts_num: int) -> None:
        if not prelisted_loaded:
            return
        names = num_ts_names.get(ts_num)
        if names is not None and len(names) > 1:
            raise on_error(
                f"ambiguous numeric timestamp collision between backups ({', '.join(names)})",
                names[0],
            )

    chain_with_ts: list[tuple[int, dict[str, Any]]] = []
    seen_hops: set[str] = set()
    all_verified_in_walk: set[str] = set()
    lower_bound_ts: Optional[int] = None
    lower_bound_name: Optional[str] = None
    all_fallback_entries: Optional[list[tuple[int, dict[str, Any], dict[str, Any], str]]] = None
    fb_idx = 0

    if initial_fallback_entries is not None:
        all_fallback_entries = initial_fallback_entries
        if (
            all_fallback_entries
            and not all_fallback_entries[-1][1]
            and all_fallback_entries[-1][0] > 0
        ):
            empty_ts, _empty_doc, _empty_env, empty_name = all_fallback_entries[-1]
            lower_bound_ts = empty_ts
            lower_bound_name = empty_name
            # Preserve discovered authoritative `{}` boundary immediately,
            # even if fallback hands off to pinned traversal before consuming it.
            timeline_out.append((empty_ts, {}, {}, empty_name))
        mode = "fallback"
        cursor: Optional[dict[str, Any]] = None
        cursor_stamp_int: Optional[int] = None
        cursor_source_name: str = settings_path.name
        fallback_before_stamp: Optional[int] = None
        seg_allow_unified = allow_unified_root
    else:
        mode = "pinned"
        cursor = start_doc
        cursor_stamp_int = None
        cursor_source_name = settings_path.name
        fallback_before_stamp = None
        seg_allow_unified = allow_unified_root

    while True:
        if mode == "pinned":
            assert cursor is not None
            seg_chain_required: dict[str, str] = {}
            seg_verified: set[str] = set()
            seg_min_stamp: Optional[int] = None
            first_hop_in_seg = True

            while True:
                if first_hop_in_seg and openai_only and not seg_allow_unified:
                    hop = install._openai_route_stamp(cursor)
                else:
                    hop = _hop_stamp(cursor)
                first_hop_in_seg = False
                cur_source = cursor_source_name
                try:
                    all_claude_digests = install._all_recorded_digests(cursor)
                    all_openai_digests = install._openai_recorded_digests(cursor)
                    if openai_only:
                        recorded_digests = dict(all_openai_digests)
                        if hop is not None and hop != "0" and hop not in recorded_digests:
                            claude_d = all_claude_digests.get(hop)
                            if claude_d is not None:
                                recorded_digests[hop] = claude_d
                        # Collect auxiliary Claude digests for
                        # boundary-reconciled enforcement without bypassing chain linkage.
                        for d_stamp, d_hash in all_claude_digests.items():
                            if (
                                d_stamp != "0"
                                and lower_bound_ts is not None
                                and int(d_stamp) < lower_bound_ts
                            ):
                                continue
                            auxiliary_digests_out.append(
                                (cursor_stamp_int, d_stamp, d_hash, cur_source)
                            )
                    else:
                        recorded_digests = dict(all_claude_digests)
                        # Collect auxiliary OpenAI
                        # digests for boundary-reconciled enforcement without bypassing
                        # Claude chain linkage.
                        for d_stamp, d_hash in all_openai_digests.items():
                            if (
                                d_stamp != "0"
                                and lower_bound_ts is not None
                                and int(d_stamp) < lower_bound_ts
                            ):
                                continue
                            auxiliary_digests_out.append(
                                (cursor_stamp_int, d_stamp, d_hash, cur_source)
                            )
                except install._ModeRecoveryError as exc:
                    raise on_error(str(exc), cur_source) from exc

                for d_stamp, d_hash in recorded_digests.items():
                    if (
                        d_stamp != "0"
                        and lower_bound_ts is not None
                        and int(d_stamp) < lower_bound_ts
                    ):
                        continue
                    _record_digest_checked(
                        d_stamp,
                        d_hash,
                        f"{settings_path.name}.bak.{d_stamp}",
                        settings_path,
                        local_expected,
                        shared_expected_digests,
                        on_error,
                    )
                    seg_chain_required[d_stamp] = d_hash

                # Collect nonzero stamp-only OpenAI
                # receipts unconditionally for boundary-reconciled enforcement.
                o_ev = install._openai_route_evidence(cursor)
                if o_ev is not None and o_ev[0] != "0" and o_ev[0] not in o_ev[1]:
                    if lower_bound_ts is None or int(o_ev[0]) >= lower_bound_ts:
                        unverified_openai_out.append((cursor_stamp_int, o_ev[0]))

                # Seed cross-channel references on traversed nodes into the BFS closure.
                for ref_stamp in _provenance_stamps(cursor, openai_only=False) | _provenance_stamps(
                    cursor, openai_only=True
                ):
                    if ref_stamp == "0":
                        seed_stamps_out.add("0")
                        if hop != "0":
                            # Register cross-channel zero-origin interval `(0, cur_ts)`.
                            seed_queue_out.append((cursor_stamp_int, 0, None, lower_bound_ts))
                        continue
                    ref_ts = int(ref_stamp)
                    if cursor_stamp_int is not None and ref_ts >= cursor_stamp_int:
                        raise on_error(
                            f"non-monotonic backup link from {cur_source} to "
                            f"{settings_path.name}.bak.{ref_stamp}",
                            f"{settings_path.name}.bak.{ref_stamp}",
                        )
                    if lower_bound_ts is not None and ref_ts < lower_bound_ts:
                        # Preserve the clamped active portion `(lower_bound_ts, cur_ts)`
                        # and activate `ref_stamp` while excluding the obsolete target.
                        seed_stamps_out.add(ref_stamp)
                        if cursor_stamp_int is None or cursor_stamp_int > lower_bound_ts:
                            seed_queue_out.append((cursor_stamp_int, ref_ts, None, lower_bound_ts))
                        continue
                    seed_stamps_out.add(ref_stamp)
                    if ref_stamp != hop and ref_stamp not in seg_chain_required:
                        seed_queue_out.append(
                            (
                                cursor_stamp_int,
                                ref_ts,
                                settings_path.with_name(f"{settings_path.name}.bak.{ref_stamp}"),
                                lower_bound_ts,
                            )
                        )

                if hop is None:
                    break
                if hop == "0":
                    interval_nodes_out.append(
                        (
                            cursor,
                            cursor_stamp_int,
                            "0",
                            {},
                            openai_only,
                            tracked_url_keys,
                            lower_bound_ts,
                        )
                    )
                    chain_with_ts.append((0, {}))
                    timeline_out.append((0, {}, {}, settings_path.name))
                    seg_min_stamp = 0
                    break
                bak_name = f"{settings_path.name}.bak.{hop}"
                if hop in seen_hops:
                    raise on_error(f"backup cycle at {bak_name}", bak_name)
                hop_int = int(hop)
                # Require strictly decreasing nonzero backup stamps.
                if cursor_stamp_int is not None and hop_int >= cursor_stamp_int:
                    raise on_error(
                        f"non-monotonic backup link from {cur_source} to {bak_name}",
                        bak_name,
                    )
                # Apply authoritative `{}` lower cycle boundary BEFORE
                # checking timestamp collisions for an excluded pre-boundary hop.
                if lower_bound_ts is not None and hop_int < lower_bound_ts:
                    interval_nodes_out.append(
                        (
                            cursor,
                            cursor_stamp_int,
                            str(lower_bound_ts),
                            {},
                            openai_only,
                            tracked_url_keys,
                            lower_bound_ts,
                        )
                    )
                    chain_with_ts.append((lower_bound_ts, {}))
                    timeline_out.append(
                        (
                            lower_bound_ts,
                            {},
                            {},
                            lower_bound_name or f"{settings_path.name}.bak.{lower_bound_ts}",
                        )
                    )
                    seg_min_stamp = lower_bound_ts
                    break
                _check_hop_collision(hop_int)
                seen_hops.add(hop)
                seg_min_stamp = hop_int if seg_min_stamp is None else min(seg_min_stamp, hop_int)
                bak = settings_path.with_name(bak_name)
                next_cursor, _raw_bytes = _read_regular_backup_snapshot(
                    bak, observed, snapshot_cache, on_error
                )
                expected_hash = local_expected.get(hop)
                if expected_hash is None and shared_expected_digests is not None:
                    expected_hash = shared_expected_digests.get(hop)
                if expected_hash is not None:
                    if observed[_evidence_key(bak.name)] != expected_hash:
                        raise on_error(
                            f"pinned backup {bak.name} was modified after installation",
                            bak.name,
                        )
                    seg_verified.add(hop)
                    all_verified_in_walk.add(hop)
                    if shared_verified_digests is not None:
                        shared_verified_digests.add(hop)
                interval_nodes_out.append(
                    (
                        cursor,
                        cursor_stamp_int,
                        hop,
                        next_cursor,
                        openai_only,
                        tracked_url_keys,
                        lower_bound_ts,
                    )
                )
                cursor = next_cursor
                cursor_stamp_int = hop_int
                cursor_source_name = bak.name
                bak_env = cursor.get("env")
                bak_env_dict = bak_env if isinstance(bak_env, dict) else {}
                chain_with_ts.append((hop_int, bak_env_dict))
                timeline_out.append((hop_int, cursor, bak_env_dict, bak.name))

            # 1b. Every recorded nonzero digest on the primary channel
            # in this segment must be verified AND linked from the active backup chain.
            for stamp, expected_hash in seg_chain_required.items():
                if lower_bound_ts is not None and int(stamp) < lower_bound_ts:
                    continue
                if stamp in seg_verified:
                    continue
                bak_name = f"{settings_path.name}.bak.{stamp}"
                bak = settings_path.with_name(bak_name)
                _doc, _raw_bytes = _read_regular_backup_snapshot(
                    bak, observed, snapshot_cache, on_error
                )
                if observed[_evidence_key(bak.name)] != expected_hash:
                    raise on_error(
                        f"pinned backup {bak.name} was modified after installation", bak.name
                    )
                raise on_error(
                    f"pinned provenance is inconsistent: recorded backup {bak.name} is not "
                    "linked from the active backup chain",
                    bak.name,
                )

            need_fallback = bool(
                chain_with_ts
                and _routing_keys(chain_with_ts[-1][1])
                and seg_min_stamp is not None
                and seg_min_stamp > 0
                and (lower_bound_ts is None or seg_min_stamp > lower_bound_ts)
            )
            if not need_fallback:
                break
            mode = "fallback"
            fallback_before_stamp = seg_min_stamp
            continue

        # mode == "fallback"
        if all_fallback_entries is None:
            _ensure_prelisted()
            all_fallback_entries = []
            _backup_envs(
                settings_path,
                before_stamp=fallback_before_stamp,
                observed_out=observed,
                strict_listing=True,
                prelisted=(stamped_files, legacy_files),
                snapshot_cache=snapshot_cache,
                entries_out=all_fallback_entries,
            )
            fb_idx = 0
            if (
                all_fallback_entries
                and not all_fallback_entries[-1][1]
                and all_fallback_entries[-1][0] > 0
            ):
                empty_ts, _empty_doc, _empty_env, empty_name = all_fallback_entries[-1]
                if lower_bound_ts is None or empty_ts >= lower_bound_ts:
                    lower_bound_ts = empty_ts
                    lower_bound_name = empty_name
                # Preserve discovered authoritative `{}` boundary immediately,
                # even if fallback hands off to pinned traversal before consuming it.
                timeline_out.append((empty_ts, {}, {}, empty_name))
        elif fallback_before_stamp is not None:
            while (
                fb_idx < len(all_fallback_entries)
                and all_fallback_entries[fb_idx][0] >= fallback_before_stamp
            ):
                fb_idx += 1

        handed_off = False
        while fb_idx < len(all_fallback_entries):
            fb_ts, fb_doc, fb_env, fb_name = all_fallback_entries[fb_idx]
            fb_idx += 1
            if fb_ts >= 0:
                _check_hop_collision(fb_ts)
            if lower_bound_ts is not None and fb_ts > 0 and fb_ts <= lower_bound_ts:
                if not fb_doc:
                    chain_with_ts.append((fb_ts, {}))
                    timeline_out.append((fb_ts, {}, {}, fb_name))
                break
            chain_with_ts.append((fb_ts, fb_env))
            timeline_out.append((fb_ts, fb_doc, fb_env, fb_name))
            if not fb_doc:
                break

            if openai_only:
                fb_pin = install._openai_route_stamp(fb_doc) or install._routing_backup_stamp(
                    fb_doc
                )
            else:
                fb_pin = install._routing_backup_stamp(fb_doc)

            if fb_pin is not None:
                # Iterative handoff back to pinned traversal!
                cursor = fb_doc
                cursor_stamp_int = fb_ts if fb_ts > 0 else 0
                cursor_source_name = fb_name
                seg_allow_unified = openai_only
                mode = "pinned"
                handed_off = True
                break

            # Unpinned fallback entry: unconditionally collect digests & stamp-only
            # OpenAI receipts and seed any off-channel references.
            _collect_unconditional_receipts(
                fb_doc,
                fb_name,
                settings_path,
                lower_bound_ts,
                auxiliary_digests_out,
                unverified_openai_out,
                on_error,
                source_ts=fb_ts if fb_ts > 0 else None,
            )
            for ref_stamp in _provenance_stamps(fb_doc, openai_only=False) | _provenance_stamps(
                fb_doc, openai_only=True
            ):
                if ref_stamp == "0":
                    seed_stamps_out.add("0")
                    # Register zero-origin interval `(0, fb_ts)` for unpinned fallback entry.
                    seed_queue_out.append((fb_ts if fb_ts > 0 else None, 0, None, lower_bound_ts))
                    continue
                ref_ts = int(ref_stamp)
                if fb_ts > 0 and ref_ts >= fb_ts:
                    raise on_error(
                        f"non-monotonic backup link from {fb_name} to "
                        f"{settings_path.name}.bak.{ref_stamp}",
                        f"{settings_path.name}.bak.{ref_stamp}",
                    )
                if lower_bound_ts is not None and ref_ts < lower_bound_ts:
                    # Preserve the clamped active portion `(lower_bound_ts, fb_ts)`
                    # and activate `ref_stamp` while excluding the obsolete target.
                    seed_stamps_out.add(ref_stamp)
                    if fb_ts <= 0 or fb_ts > lower_bound_ts:
                        seed_queue_out.append(
                            (fb_ts if fb_ts > 0 else None, ref_ts, None, lower_bound_ts)
                        )
                    continue
                seed_stamps_out.add(ref_stamp)
                seed_queue_out.append(
                    (
                        fb_ts if fb_ts > 0 else None,
                        ref_ts,
                        settings_path.with_name(f"{settings_path.name}.bak.{ref_stamp}"),
                        lower_bound_ts,
                    )
                )

        if not handed_off:
            break

    if (interval_nodes_out or seed_queue_out) and not prelisted_loaded:
        _ensure_prelisted()
    return chain_with_ts, all_verified_in_walk, stamped_files


def _pinned_backup_envs(
    data: Optional[dict[str, Any]],
    settings_path: Path,
    *,
    keys: Optional[list[str]] = None,
    observed_out: Optional[dict[str, str]] = None,
    planned_files: Optional[dict[str, str]] = None,
    openai_only: bool = False,
    allow_unified_root: bool = False,
    tracked_url_keys: tuple[str, ...] = ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL"),
    prelisted: Optional[tuple[list[tuple[int, Path]], list[Path]]] = None,
    verify_planned: bool = True,
    snapshot_cache: Optional[dict[str, tuple[dict[str, Any], bytes, str]]] = None,
    shared_expected_digests: Optional[dict[str, str]] = None,
    shared_verified_digests: Optional[set[str]] = None,
    auxiliary_digests_out: Optional[list[tuple[Optional[int], str, str, str]]] = None,
    unverified_openai_out: Optional[list[tuple[Optional[int], str]]] = None,
    timeline_out: Optional[list[tuple[int, dict[str, Any], dict[str, Any], str]]] = None,
    interval_nodes_out: Optional[
        list[
            tuple[
                dict[str, Any],
                Optional[int],
                str,
                dict[str, Any],
                bool,
                tuple[str, ...],
                Optional[int],
            ]
        ]
    ] = None,
    active_stamps_out: Optional[set[str]] = None,
    seed_queue_out: Optional[list[tuple[Optional[int], int, Optional[Path], Optional[int]]]] = None,
    chain_ts_out: Optional[list[tuple[int, dict[str, Any]]]] = None,
    extra_seed_stamps: Optional[set[str]] = None,
    run_chronological: bool = True,
) -> "Optional[list[dict[str, Any]]]":
    """Follow pinned Claude/OpenAI routing provenance instead of scanning unrelated backups.

    Returns ``None`` when ``data`` carries no pinned routing provenance for the
    requested channel (letting callers fall back to recency scan for genuinely
    pre-stamp installs). Fails closed immediately if any present provenance
    marker on live settings or any traversed/interval backup is malformed or
    contradictory.
    """
    from . import install

    if not isinstance(data, dict):
        return None
    _ambiguous = _make_route_error_builder(data, settings_path)

    bad_live = install._malformed_provenance_marker(data)
    if bad_live is not None:
        raise _ambiguous(
            f"{bad_live} provenance marker in {settings_path.name} is malformed or inconsistent",
            settings_path.name,
        )

    if openai_only and not allow_unified_root:
        initial_stamp = install._openai_route_stamp(data)
    elif openai_only:
        initial_stamp = install._openai_route_stamp(data) or install._routing_backup_stamp(data)
    else:
        initial_stamp = install._routing_backup_stamp(data)
    if initial_stamp is None:
        return None

    expected_digests: dict[str, str] = {}
    local_auxiliary_digests: list[tuple[Optional[int], str, str, str]] = []
    auxiliary_target = (
        auxiliary_digests_out if auxiliary_digests_out is not None else local_auxiliary_digests
    )
    observed: dict[str, str] = {}
    timeline_entries: list[tuple[int, dict[str, Any], dict[str, Any], str]] = []
    local_interval_nodes: list[
        tuple[
            dict[str, Any],
            Optional[int],
            str,
            dict[str, Any],
            bool,
            tuple[str, ...],
            Optional[int],
        ]
    ] = []
    local_seed_stamps: set[str] = set(extra_seed_stamps or ())
    local_seed_queue: list[tuple[Optional[int], int, Optional[Path], Optional[int]]] = []
    local_unverified_openai: list[tuple[Optional[int], str]] = []
    unverified_target = (
        unverified_openai_out if unverified_openai_out is not None else local_unverified_openai
    )
    live_routed = set(_routing_keys(data.get("env")))

    failed = False
    try:
        chain_with_ts, verified_digests, stamped_files = _walk_channel_history(
            data,
            settings_path,
            openai_only=openai_only,
            allow_unified_root=allow_unified_root,
            tracked_url_keys=tracked_url_keys,
            observed=observed,
            prelisted=prelisted,
            snapshot_cache=snapshot_cache,
            local_expected=expected_digests,
            shared_expected_digests=shared_expected_digests,
            shared_verified_digests=shared_verified_digests,
            auxiliary_digests_out=auxiliary_target,
            unverified_openai_out=unverified_target,
            timeline_out=timeline_entries,
            interval_nodes_out=local_interval_nodes,
            seed_stamps_out=local_seed_stamps,
            seed_queue_out=local_seed_queue,
            on_error=_ambiguous,
        )
        chain = [env_dict for _ts, env_dict in chain_with_ts]
        if chain_ts_out is not None:
            chain_ts_out.extend(chain_with_ts)

        if interval_nodes_out is not None:
            interval_nodes_out.extend(local_interval_nodes)
            if active_stamps_out is not None:
                active_stamps_out.update(local_seed_stamps)
            if seed_queue_out is not None:
                seed_queue_out.extend(local_seed_queue)
        else:
            _run_interval_and_reference_closure(
                local_interval_nodes,
                local_seed_stamps,
                local_seed_queue,
                settings_path,
                stamped_files,
                observed,
                snapshot_cache,
                auxiliary_target,
                unverified_target,
                timeline_entries,
                active_stamps_out,
                _ambiguous,
                tracked_url_keys=tracked_url_keys,
                live_routed=live_routed,
                any_provenance_hint=True,
            )

        if timeline_out is not None:
            timeline_out.extend(timeline_entries)

        if run_chronological:
            _enforce_empty_cycle_boundary_consistency(
                timeline_entries,
                (chain_with_ts,),
                settings_path,
                _ambiguous,
            )
            _validate_chronological_timeline(
                timeline_entries,
                data,
                settings_path,
                tracked_url_keys,
                live_routed,
                _ambiguous,
                any_provenance_hint=True,
            )

        if auxiliary_digests_out is None:
            final_empty_ts = _latest_empty_boundary_ts(timeline_entries)
            _reconcile_and_verify_auxiliary_receipts(
                local_auxiliary_digests,
                local_unverified_openai if unverified_openai_out is None else (),
                final_empty_ts,
                settings_path,
                observed,
                snapshot_cache,
                expected_digests,
                shared_expected_digests,
                verified_digests,
                shared_verified_digests,
                _ambiguous,
            )

        if verify_planned and planned_files is not None:
            _verify_planned_files(observed, planned_files, _ambiguous)
    except BaseException:
        failed = True
        raise
    finally:
        if observed_out is not None:
            for k, v in observed.items():
                prev = observed_out.get(k)
                if (
                    not failed
                    and prev is not None
                    and prev != "<enumerated>"
                    and v != "<enumerated>"
                    and prev != v
                ):
                    raise _ambiguous(f"backup {k} changed during inspection", k)
                if prev is None or prev == "<enumerated>":
                    observed_out[k] = v

    return chain


def _unrouted_backup_values(
    backups: "list[dict[str, Any]]", keys: list[str]
) -> "dict[str, tuple[Any, dict[str, Any]]]":
    """Find each key's value in the newest snapshot that does not route it.

    Returns each found value with the snapshot it comes from. A snapshot can
    hold a user's own value for one key and a TokenPak route for another, so
    each key is looked up on its own. A snapshot without the key ends that
    key's search: the key was not set before routing. Each snapshot is judged
    by its own contents only.
    """
    pending = list(keys)
    values: dict[str, tuple[Any, dict[str, Any]]] = {}
    for env in backups:
        if not pending:
            break
        routed = _routing_keys(env)
        for key in [key for key in pending if key not in routed]:
            pending.remove(key)
            if key in env:
                values[key] = (env[key], env)
    return values


# Marks a routed key that has no prior value to restore.
_DELETE = object()
_KEPT_ENDPOINT = "ANTHROPIC_BASE_URL stays: TokenPak has no record of setting its current value"
_SAME_ENDPOINT = "ANTHROPIC_BASE_URL stays: an earlier settings backup has the same value"
_KEPT_RECORD = (
    "TOKENPAK_INSTALLED_BASE_URL is kept so that a later uninstall also keeps ANTHROPIC_BASE_URL"
)


def _unroute_changes(
    env: Any,
    settings_path: Path,
    *,
    settings_data: Optional[dict[str, Any]] = None,
    evidence_out: Optional[dict[str, Any]] = None,
    planned_evidence: Optional[dict[str, Any]] = None,
    phase_cache: Optional[dict[str, tuple[dict[str, Any], bytes, str]]] = None,
) -> "tuple[dict[str, Any], str]":
    """Compute the un-route once, for both the plan and the run.

    Returns each TokenPak key with its prior value, or ``_DELETE``, and a note
    when the Anthropic endpoint or its record stays. A key whose prior value
    equals its current one is left out, so a repeat run reports nothing it does
    not change.

    The record usually goes with the profile. It stays when the endpoint left
    behind is a loopback default that its own settings entry shows TokenPak did
    not set: without that record, a later uninstall would take the value for a
    route from before the record and remove it.
    """
    from . import install, setup

    planned_files: Optional[dict[str, str]] = (
        planned_evidence.get("files") if isinstance(planned_evidence, dict) else None
    )
    observed_files: Optional[dict[str, str]] = (
        evidence_out.setdefault("files", {}) if evidence_out is not None else None
    )
    _route_err = _make_route_error_builder(settings_data, settings_path)

    keys = _routing_keys(env)
    # Fail closed immediately if any present provenance marker on live settings
    # is malformed or contradictory.
    if isinstance(settings_data, dict):
        bad_live = install._malformed_provenance_marker(settings_data)
        if bad_live is not None:
            raise _AmbiguousRouteHistoryError(
                f"Cannot verify prior Claude Code route: {bad_live} in {settings_path.name} "
                f"is malformed or inconsistent. Review {settings_path.name} manually before "
                "retrying `tokenpak uninstall`."
            )

    has_claude_pin = (
        isinstance(settings_data, dict) and install._routing_backup_stamp(settings_data) is not None
    )
    has_openai_pin = (
        isinstance(settings_data, dict) and install._openai_route_stamp(settings_data) is not None
    )
    any_pinned = has_claude_pin or has_openai_pin

    openai_key_set = {
        "OPENAI_BASE_URL",
        install._INSTALLED_OPENAI_BASE_URL_KEY,
        install._INSTALLED_OPENAI_ROUTE_KEY,
    }
    claude_keys = [k for k in keys if k not in openai_key_set]
    openai_keys = [k for k in keys if k in openai_key_set]

    # Perform ONE directory listing shared across Claude and OpenAI provenance
    # walks (and any fallback) so the backups are listed only once.
    prelisted: Optional[tuple[list[tuple[int, Path]], list[Path]]] = None
    if any_pinned or keys:
        try:
            prelisted = _list_all_backups(settings_path)
        except OSError as exc:
            raise _AmbiguousRouteHistoryError(
                f"Cannot verify prior Claude Code route: could not inspect backup "
                f"directory {settings_path.parent}. Restore directory access and retry "
                f"`tokenpak uninstall`."
            ) from exc

    combined_observed: dict[str, str] = {}
    local_phase_cache: dict[str, tuple[dict[str, Any], bytes, str]] = (
        phase_cache if phase_cache is not None else {}
    )
    # Shared cross-channel verification state:
    # - `shared_expected_digests` / `shared_verified_digests`: single verified
    #   digest registry reused across Claude, OpenAI, fallback, and closure checks
    #   while preserving channel-specific chain linkage inside `_walk_channel_history`.
    # - `shared_unverified_openai`: deferred stamp-only OpenAI checks collected
    #   unconditionally across EVERY active traversal and enforced once
    #   all channels, fallbacks, and BFS closure finish.
    # - `combined_timeline`: union of active-cycle snapshots across both
    #   channels, fallbacks, and fixed-point closure.
    # - `all_interval_nodes` / `shared_active_stamps` / `shared_seed_queue`:
    #   inputs to ONE unified fixed-point BFS closure.
    shared_expected_digests: dict[str, str] = {}
    shared_verified_digests: set[str] = set()
    shared_auxiliary_digests: list[tuple[Optional[int], str, str, str]] = []
    shared_unverified_openai: list[tuple[Optional[int], str]] = []
    combined_timeline: list[tuple[int, dict[str, Any], dict[str, Any], str]] = []
    all_interval_nodes: list[
        tuple[
            dict[str, Any],
            Optional[int],
            str,
            dict[str, Any],
            bool,
            tuple[str, ...],
            Optional[int],
        ]
    ] = []
    shared_active_stamps: set[str] = (
        set(_provenance_stamps(settings_data, openai_only=False))
        | set(_provenance_stamps(settings_data, openai_only=True))
        if isinstance(settings_data, dict)
        else set()
    )
    shared_seed_queue: list[tuple[Optional[int], int, Optional[Path], Optional[int]]] = []
    claude_chain_ts: list[tuple[int, dict[str, Any]]] = []
    openai_chain_ts: list[tuple[int, dict[str, Any]]] = []

    claude_fallback: Optional[list[dict[str, Any]]] = None
    openai_fallback: Optional[list[dict[str, Any]]] = None
    try:
        claude_pinned = (
            _pinned_backup_envs(
                settings_data,
                settings_path,
                keys=keys,
                observed_out=combined_observed,
                planned_files=None,
                openai_only=False,
                tracked_url_keys=("ANTHROPIC_BASE_URL",),
                prelisted=prelisted,
                verify_planned=False,
                snapshot_cache=local_phase_cache,
                shared_expected_digests=shared_expected_digests,
                shared_verified_digests=shared_verified_digests,
                auxiliary_digests_out=shared_auxiliary_digests,
                unverified_openai_out=shared_unverified_openai,
                timeline_out=combined_timeline,
                interval_nodes_out=all_interval_nodes,
                active_stamps_out=shared_active_stamps,
                seed_queue_out=shared_seed_queue,
                chain_ts_out=claude_chain_ts,
                extra_seed_stamps=shared_active_stamps,
                run_chronological=False,
            )
            if has_claude_pin
            else None
        )
        run_openai_pinned = has_openai_pin or (has_claude_pin and bool(openai_keys))
        openai_pinned = (
            _pinned_backup_envs(
                settings_data,
                settings_path,
                keys=keys,
                observed_out=combined_observed,
                planned_files=None,
                openai_only=True,
                allow_unified_root=not has_openai_pin,
                tracked_url_keys=("OPENAI_BASE_URL",),
                prelisted=prelisted,
                verify_planned=False,
                snapshot_cache=local_phase_cache,
                shared_expected_digests=shared_expected_digests,
                shared_verified_digests=shared_verified_digests,
                auxiliary_digests_out=shared_auxiliary_digests,
                unverified_openai_out=shared_unverified_openai,
                timeline_out=combined_timeline,
                interval_nodes_out=all_interval_nodes,
                active_stamps_out=shared_active_stamps,
                seed_queue_out=shared_seed_queue,
                chain_ts_out=openai_chain_ts,
                extra_seed_stamps=shared_active_stamps,
                run_chronological=False,
            )
            if run_openai_pinned
            else None
        )

        if evidence_out is not None:
            evidence_out["pinned"] = any_pinned
        if isinstance(planned_evidence, dict) and "pinned" in planned_evidence:
            if any_pinned != bool(planned_evidence["pinned"]):
                raise _AmbiguousRouteHistoryError(
                    "Cannot verify prior Claude Code route: Claude Code settings provenance "
                    "changed between planning and execution. Review settings.json and retry "
                    "`tokenpak uninstall`."
                )

        if keys and (
            (claude_keys and claude_pinned is None) or (openai_keys and openai_pinned is None)
        ):
            unpinned_entries: list[tuple[int, dict[str, Any], dict[str, Any], str]] = []
            _backup_envs(
                settings_path,
                observed_out=combined_observed,
                strict_listing=True,
                prelisted=prelisted,
                snapshot_cache=local_phase_cache,
                entries_out=unpinned_entries,
            )
            if claude_keys and claude_pinned is None:
                fb_local_expected: dict[str, str] = {}
                claude_fb_ts, _fb_ver, _fb_stamped = _walk_channel_history(
                    None,
                    settings_path,
                    openai_only=False,
                    allow_unified_root=False,
                    tracked_url_keys=("ANTHROPIC_BASE_URL",),
                    initial_fallback_entries=unpinned_entries,
                    observed=combined_observed,
                    prelisted=prelisted,
                    snapshot_cache=local_phase_cache,
                    local_expected=fb_local_expected,
                    shared_expected_digests=shared_expected_digests,
                    shared_verified_digests=shared_verified_digests,
                    auxiliary_digests_out=shared_auxiliary_digests,
                    unverified_openai_out=shared_unverified_openai,
                    timeline_out=combined_timeline,
                    interval_nodes_out=all_interval_nodes,
                    seed_stamps_out=shared_active_stamps,
                    seed_queue_out=shared_seed_queue,
                    on_error=_route_err,
                )
                claude_chain_ts.extend(claude_fb_ts)
                claude_fallback = [env_dict for _ts, env_dict in claude_fb_ts]
            if openai_keys and openai_pinned is None:
                fb_local_expected_o: dict[str, str] = {}
                openai_fb_ts, _fb_ver_o, _fb_stamped_o = _walk_channel_history(
                    None,
                    settings_path,
                    openai_only=True,
                    allow_unified_root=True,
                    tracked_url_keys=("OPENAI_BASE_URL",),
                    initial_fallback_entries=unpinned_entries,
                    observed=combined_observed,
                    prelisted=prelisted,
                    snapshot_cache=local_phase_cache,
                    local_expected=fb_local_expected_o,
                    shared_expected_digests=shared_expected_digests,
                    shared_verified_digests=shared_verified_digests,
                    auxiliary_digests_out=shared_auxiliary_digests,
                    unverified_openai_out=shared_unverified_openai,
                    timeline_out=combined_timeline,
                    interval_nodes_out=all_interval_nodes,
                    seed_stamps_out=shared_active_stamps,
                    seed_queue_out=shared_seed_queue,
                    on_error=_route_err,
                )
                openai_chain_ts.extend(openai_fb_ts)
                openai_fallback = [env_dict for _ts, env_dict in openai_fb_ts]

        # ONE unified O(N) inverted-index fixed-point closure over ALL active
        # intervals (including dynamically discovered intervals) and cross-channel
        # receipt references across both channels.
        if all_interval_nodes or shared_seed_queue:
            stamped_files_for_closure = prelisted[0] if prelisted is not None else []
            _run_interval_and_reference_closure(
                all_interval_nodes,
                shared_active_stamps,
                shared_seed_queue,
                settings_path,
                stamped_files_for_closure,
                combined_observed,
                local_phase_cache,
                shared_auxiliary_digests,
                shared_unverified_openai,
                combined_timeline,
                shared_active_stamps,
                _route_err,
                tracked_url_keys=("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL"),
                live_routed=set(keys),
                any_provenance_hint=any_pinned,
            )

        # Phase 2: Reconcile all auxiliary digest and stamp-only OpenAI
        # obligations against the final authoritative `{}` boundary before enforcement,
        # preserving verification AT the boundary itself (`ts >= final_empty_ts`).
        final_empty_ts = _latest_empty_boundary_ts(combined_timeline)
        _reconcile_and_verify_auxiliary_receipts(
            shared_auxiliary_digests,
            shared_unverified_openai,
            final_empty_ts,
            settings_path,
            combined_observed,
            local_phase_cache,
            {},
            shared_expected_digests,
            set(shared_verified_digests),
            shared_verified_digests,
            _route_err,
        )

        # Enforce consistent authoritative `{}` cycle boundary across
        # closure validation AND restoration chains BEFORE chronological truncation.
        if keys and combined_timeline:
            _enforce_empty_cycle_boundary_consistency(
                combined_timeline,
                (claude_chain_ts, openai_chain_ts),
                settings_path,
                _route_err,
            )

        # Unified chronological cycle validation across BOTH channels,
        # pure-unpinned fallback histories, and transitive BFS closure.
        if keys and combined_timeline and isinstance(settings_data, dict):
            _validate_chronological_timeline(
                combined_timeline,
                settings_data,
                settings_path,
                ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL"),
                set(keys),
                _route_err,
                any_provenance_hint=any_pinned,
            )

        if (any_pinned or keys) and planned_files is not None:
            _verify_planned_files(
                combined_observed,
                planned_files,
                lambda reason, bak_name: _AmbiguousRouteHistoryError(
                    f"Cannot verify prior Claude Code route: {reason}. "
                    f"Restore {bak_name} and retry `tokenpak uninstall`."
                ),
            )

        if not keys:
            endpoint = env.get("ANTHROPIC_BASE_URL") if isinstance(env, dict) else None
            return {}, _KEPT_ENDPOINT if setup._is_http_url(endpoint) else ""
    finally:
        if observed_files is not None:
            observed_files.update(combined_observed)

    previous: dict[str, tuple[Any, dict[str, Any]]] = {}
    if claude_keys:
        c_backups = claude_pinned if claude_pinned is not None else (claude_fallback or [])
        previous.update(_unrouted_backup_values(c_backups, claude_keys))
    if openai_keys:
        o_backups = openai_pinned if openai_pinned is not None else (openai_fallback or [])
        previous.update(_unrouted_backup_values(o_backups, openai_keys))
    targets = {key: previous[key][0] if key in previous else _DELETE for key in keys}
    if install._INSTALLED_OPENAI_ROUTE_KEY in targets:
        targets[install._INSTALLED_OPENAI_ROUTE_KEY] = _DELETE
    # The endpoint left after un-routing, and the entry that decided it stays.
    if "ANTHROPIC_BASE_URL" in keys:
        endpoint, source = previous.get("ANTHROPIC_BASE_URL", (_DELETE, env))
    else:
        endpoint, source = env.get("ANTHROPIC_BASE_URL", _DELETE), env
    # A retained default endpoint always has a string record in its own entry.
    # The record is malformed or names a different endpoint (see _owns_base_url).
    keep_record = _is_default_claude_endpoint(endpoint)
    if keep_record:
        targets[install._INSTALLED_BASE_URL_KEY] = source[install._INSTALLED_BASE_URL_KEY]
    changes = {key: value for key, value in targets.items() if key not in env or value != env[key]}
    notes = []
    if "ANTHROPIC_BASE_URL" in env and "ANTHROPIC_BASE_URL" not in changes:
        notes.append(_KEPT_ENDPOINT if "ANTHROPIC_BASE_URL" not in keys else _SAME_ENDPOINT)
    if keep_record:
        notes.append(_KEPT_RECORD)
    return changes, "; ".join(notes) if changes else ""


def _unroute_settings() -> "tuple[str, str]":
    """Update only owned routing and permission values, and clear unfinished copies."""
    from . import install

    file = install._settings_path()
    lock = partial(install._claude_settings_lock, file)
    copies = list(_parts.report(file, _parts.GENERAL, lock))
    outcome, detail = _unroute_file()
    if outcome == _OUTCOME_NOOP and any(deleted for deleted, _ in copies):
        outcome = _OUTCOME_DONE
    return outcome, "\n".join([detail, *(line for _, line in copies)])


def _cannot_rewrite(settings_path: Path, raw: bytes) -> str:
    """Why these Claude Code settings must stay as they are, or an empty text."""
    text = raw.decode(json.detect_encoding(raw), "surrogatepass")
    if problem := rewrite_problem(text):
        return f"Claude Code {settings_path.name} still has the TokenPak settings: {problem}."
    return ""


def _unroute_file() -> "tuple[str, str]":
    from . import install

    settings_path = install._settings_path()
    planned_evidence = _PLANNED_CLAUDE_EVIDENCE.get()
    if isinstance(planned_evidence, dict) and planned_evidence.get("plan_error"):
        return _OUTCOME_FAIL, str(planned_evidence["plan_error"])
    planned_has_settings = (
        isinstance(planned_evidence, dict) and "settings_exists" in planned_evidence
    )
    try:
        with install._claude_settings_lock(settings_path):
            data, expected_bytes = install._load_settings_snapshot(settings_path)
            if planned_has_settings:
                if expected_bytes is None:
                    if planned_evidence["settings_exists"]:
                        return (
                            _OUTCOME_FAIL,
                            f"Cannot verify prior Claude Code route: {settings_path.name} "
                            "disappeared between planning and execution. Review Claude Code "
                            "configuration and retry `tokenpak uninstall`.",
                        )
                    return _OUTCOME_NOOP, f"no Claude Code settings to un-route ({settings_path})"
                if not planned_evidence["settings_exists"]:
                    return (
                        _OUTCOME_FAIL,
                        f"Cannot verify prior Claude Code route: {settings_path.name} appeared "
                        "between planning and execution. Review settings.json and retry "
                        "`tokenpak uninstall`.",
                    )
                actual_sha = hashlib.sha256(expected_bytes).hexdigest()
                if actual_sha != planned_evidence.get("settings_sha256"):
                    return (
                        _OUTCOME_FAIL,
                        f"Cannot verify prior Claude Code route: {settings_path.name} changed "
                        "between planning and execution. Review settings.json and retry "
                        "`tokenpak uninstall`.",
                    )
            elif expected_bytes is None:
                return _OUTCOME_NOOP, f"no Claude Code settings to un-route ({settings_path})"
            env = data.get("env")
            phase_cache: dict[str, tuple[dict[str, Any], bytes, str]] = {}
            try:
                changes, note = _unroute_changes(
                    env,
                    settings_path,
                    settings_data=data,
                    planned_evidence=planned_evidence,
                    phase_cache=phase_cache,
                )
            except _AmbiguousRouteHistoryError as exc:
                return _OUTCOME_FAIL, str(exc)
            outcome = _OUTCOME_DONE
            has_record = install._mode_record(data) or install._route_stamp(data)
            try:
                mode_note = install._undo_integrated_mode(
                    data, settings_path=settings_path, snapshot_cache=phase_cache
                )
            except install._ModeRecoveryError as exc:
                # Preserve settings untouched so recovery stays retryable;
                # run_uninstall leaves the proxy running whenever Claude recovery fails.
                return _OUTCOME_FAIL, str(exc)
            if not changes and not has_record:
                note = "; ".join(part for part in (note, mode_note) if part)
                detail = f"already un-routed ({settings_path})"
                return _OUTCOME_NOOP, f"{detail}; {note}" if note else detail
            if problem := _cannot_rewrite(settings_path, expected_bytes):
                return _OUTCOME_FAIL, problem

            for key, value in changes.items():
                if value is _DELETE:
                    del env[key]
                else:
                    env[key] = value
            if install._UNKNOWN_MODE_NOTE in mode_note:
                # If this run is stopped after the change, the next one cannot know this.
                print(install._UNKNOWN_MODE_NOTE, file=sys.stderr, flush=True)
            try:
                install._atomic_write_settings(data, settings_path, expected_bytes=expected_bytes)
            except (OSError, install._SettingsChangedError) as exc:
                return _OUTCOME_FAIL, f"could not write {settings_path}: {exc}"
    except (install.ClaudeSettingsError, install._SettingsChangedError) as exc:
        return _OUTCOME_FAIL, str(exc)
    detail = f"removed TokenPak routing ({settings_path})"
    note = "; ".join(part for part in (note, mode_note) if part)
    return outcome, f"{detail}; {note}" if note else detail


def _routing_status(*, evidence_out: Optional[dict[str, Any]] = None) -> "tuple[str, str]":
    """Describe the planned un-route honestly: (note for the plan line, detail).

    Reads settings the same way ``_unroute_settings`` does. A file it cannot
    read is named as unreadable, with the same error the real run reports, so
    the plan never calls settings "not routed" that the run will fail on.
    """
    from . import install as _install

    settings_path = _install._settings_path()
    try:
        data, raw_bytes = _install._load_settings_snapshot(settings_path)
    except _install.ClaudeSettingsError as exc:
        if evidence_out is not None:
            evidence_out["plan_error"] = str(exc)
        return "unreadable → left unchanged", str(exc)
    if evidence_out is not None:
        evidence_out["settings_exists"] = raw_bytes is not None
        evidence_out["settings_sha256"] = (
            hashlib.sha256(raw_bytes).hexdigest() if raw_bytes is not None else None
        )
    phase_cache: dict[str, tuple[dict[str, Any], bytes, str]] = {}
    try:
        changes, note = _unroute_changes(
            data.get("env"),
            settings_path,
            settings_data=data,
            evidence_out=evidence_out,
            phase_cache=phase_cache,
        )
    except _AmbiguousRouteHistoryError as exc:
        if evidence_out is not None:
            evidence_out["plan_error"] = str(exc)
        return "routing recovery incomplete", str(exc)
    has_record = _install._mode_record(data) or _install._route_stamp(data)
    try:
        mode_note = _install._undo_integrated_mode(
            data, settings_path=settings_path, snapshot_cache=phase_cache
        )
    except _install._ModeRecoveryError as exc:
        if evidence_out is not None:
            evidence_out["plan_error"] = str(exc)
        return "permission recovery incomplete", str(exc)
    if (changes or has_record) and raw_bytes is not None:
        if problem := _cannot_rewrite(settings_path, raw_bytes):
            if evidence_out is not None:
                evidence_out["plan_error"] = problem
            return "active → left unchanged", problem
        return "active → un-route", "; ".join(part for part in (note, mode_note) if part)
    return "not routed (idempotent)", "; ".join(part for part in (note, mode_note) if part)


def _teardown_codex(home: Path | None = None) -> "tuple[str, str]":
    """Reverse the Codex companion install via its own orchestrator.

    The orchestrator already retains user data (journal.db/budget.db) and is
    idempotent. It prints its own report; we capture the return code. *home* is one more
    Codex home than the one of this terminal.
    """
    try:
        from ...companion.codex.uninstall import _MCP_NOT_CHECKED, _run_global, _run_home
    except Exception as exc:
        return _OUTCOME_NOOP, f"codex companion not present ({exc.__class__.__name__})"
    try:
        rc = _run_global() if home is None else _run_home(home)
    except Exception as exc:
        return _OUTCOME_FAIL, f"codex teardown error: {exc}"
    if rc is None:
        return _OUTCOME_SKIP, _MCP_NOT_CHECKED
    if rc == 0:
        return _OUTCOME_DONE, "codex companion install reversed (user data retained)"
    return _OUTCOME_FAIL, f"codex teardown reported {rc} error(s)"


def _codex_home_of_this_terminal() -> str:
    """The home that the main Codex step cleans. ``CODEX_HOME`` does not always name it."""
    try:
        from ...companion.codex.uninstall import _home_of_this_terminal
    except Exception:
        return ""
    home = _home_of_this_terminal()
    return os.path.realpath(home) if home else ""


def _teardown(companion: Companion) -> "tuple[str, str]":
    """Remove a companion with its own command, which keeps user data."""
    name = companion.name
    try:
        if not companion.installed():
            return _OUTCOME_NOOP, "\n".join([f"{name} companion not present", *companion.copies()])
        code = companion.remove()
    except Exception as exc:
        return _OUTCOME_FAIL, f"{name} teardown error: {exc}"
    if code == 0:
        return _OUTCOME_DONE, f"{name} companion install reversed (user data retained)"
    return _OUTCOME_FAIL, f"{name} teardown reported an error"


def _find_local_routes() -> "list[Any]":
    """The routes of Aider and Continue that lead to a local address. Read only."""
    from tokenpak import _offline_repair as repair

    found = (repair.find_unproven(client) for client in ("aider", "continue"))
    return [item for item in found if item is not None]


def _local_route_steps(found: "Sequence[Any]") -> list[str]:
    from tokenpak import _offline_repair as repair

    steps: list[str] = []
    for item in found:
        if item.client == "continue" and (note := repair.ignored_models()):
            steps.append(f"{note}. Remove these anyway if you do not need them:")
        if item.recorded and item.routes:
            steps.append(
                f"TokenPak has a record for {item.client}. While it is installed, undo the route "
                f"with `tokenpak integrate {item.client} --revert`. Otherwise:"
            )
        steps.extend(item.manual())
    return steps


_OTHER_FILES_FAILED = (
    "Nobody was asked, because a problem with the settings of another client stopped the uninstall."
)


def _ask_local_routes(why_not: str, state: dict[str, Any]) -> "tuple[str, str]":
    """Ask a person about each route without a record. *why_not* says why nobody is asked."""
    from tokenpak import _offline_repair as repair

    found = _find_local_routes()
    if not found:
        return _OUTCOME_NOOP, "no local route"
    lines: list[str] = []
    if why_not:
        lines.append(f"No route was changed. {why_not}")
    else:
        for item in found:
            repair.ask_unproven(item, uninstalling=True)
            if item.cancelled:
                state["stopped"] = True
                break
        print()
    if state.get("stopped"):
        lines.append("you stopped the uninstall")
    removed = sum(len(item.removed) for item in found)
    if removed:
        lines.append(f"removed {removed} confirmed route{'s' if removed != 1 else ''}")
    lines.extend(item.failed for item in found if item.failed)
    steps = _local_route_steps(found)
    if steps:
        lines += ["To do by hand:", *steps]
    detail = "\n".join(lines)
    if state.get("stopped") or any(item.failed for item in found):
        return _OUTCOME_FAIL, detail
    return (_OUTCOME_DONE if removed else _OUTCOME_SKIP), detail


def _proxy_pid_paths() -> list[Path]:
    """Candidate proxy pid files: resolved home first, then legacy."""
    from ... import _paths

    homes = [_paths.home()]
    if not os.environ.get(_paths.ENV_VAR, "").strip():  # A chosen home stands alone.
        homes.append(_paths.legacy_home())
    return [home / "proxy.pid" for home in dict.fromkeys(homes)]


def _stop_proxy() -> "tuple[str, str]":
    """Stop a running proxy via its pid file, and wait until it has ended: its
    databases can be removed next. Idempotent: no pid / dead pid is a clean
    no-op, mirroring cmd_stop's termination logic."""
    from tokenpak.core.runtime import lifecycle

    done: list[str] = []
    for pid_path in _proxy_pid_paths():
        if not pid_path.exists():
            continue
        try:
            pid = int(pid_path.read_text().strip())
        except (OSError, ValueError):
            # It names no proxy. `_check_no_proxy` looks for one before a delete.
            try:
                pid_path.unlink(missing_ok=True)
            except OSError as exc:
                return _OUTCOME_FAIL, f"could not remove {pid_path}: {exc}"
            done.append(f"removed unreadable pid file ({pid_path})")
            continue
        try:
            outcome = lifecycle.stop_proxy(pid, pid_path)
        except Exception as exc:
            return _OUTCOME_FAIL, f"could not stop proxy PID {pid}: {exc}"
        if outcome == "still_running":
            return _OUTCOME_FAIL, f"proxy PID {pid} has not ended; try `tokenpak stop --force`"
        pid_path.unlink(missing_ok=True)
        if outcome == "stopped":
            done.append(f"stopped proxy PID {pid} ({pid_path})")
        else:
            done.append(f"removed stale pid file, proxy not running ({pid_path})")
    return (_OUTCOME_DONE, "; ".join(done)) if done else (_OUTCOME_NOOP, "no running proxy")


def _proxy_without_pid_file(*, create: bool = False) -> Optional[str]:
    """Why a proxy can use this home, whatever its port is. ``None``: no proxy does.

    With *create*, a missing lock file is an answer only if this process can make it.
    """
    from tokenpak import _paths
    from tokenpak.core.runtime import _running_proxy

    active = _paths.write_home()  # A new proxy makes its file only here.
    for home in dict.fromkeys([active, *(pid_path.parent for pid_path in _proxy_pid_paths())]):
        file = _running_proxy.path(home)
        try:
            if home == active and not create and home.is_dir() and not os.path.lexists(file):
                folder = file.parent if file.parent.is_dir() else home
                if not os.access(folder, os.W_OK | os.X_OK):
                    raise PermissionError(errno.EACCES, "the folder takes no new file")
            if _running_proxy.runs(home, create=create and home == active):
                return (
                    "a TokenPak proxy of this home runs, and no PID file names it. End the "
                    "program that started it, for example `tokenpak serve` with Ctrl+C"
                )
        except OSError as exc:
            return f"cannot tell whether a proxy of this home runs, because of {file} ({exc})"
    return None


def _check_recorded_proxy_alive() -> "tuple[str, str]":
    """Read-only check whether any recorded proxy PID file names a live process.

    Used when ``_stop_proxy`` is intentionally skipped (for example while
    preserved harness client files still route to the proxy), so a proxy started
    on a non-default port via ``tokenpak start --port <N>`` or a different
    ``TOKENPAK_PORT`` is still detected before any ``--hard`` data delete runs.
    """
    from tokenpak.core.runtime import lifecycle

    for pid_path in _proxy_pid_paths():
        try:
            os.lstat(pid_path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return _OUTCOME_FAIL, (
                f"could not read recorded proxy PID file {pid_path} ({exc}); "
                "refusing to delete proxy state"
            )
        try:
            raw = pid_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            return _OUTCOME_FAIL, (
                f"could not read recorded proxy PID file {pid_path} ({exc}); "
                "refusing to delete proxy state"
            )
        try:
            pid = int(raw)
        except ValueError:
            # Matches _stop_proxy: malformed text names no PID; _check_no_proxy probes the port.
            continue
        if lifecycle.pid_alive(pid):
            return _OUTCOME_FAIL, f"recorded proxy PID {pid} ({pid_path}) is still running"
    unnamed = _proxy_without_pid_file()
    if unnamed:
        return _OUTCOME_FAIL, unnamed
    return _OUTCOME_NOOP, "no live recorded proxy PID"


def _check_no_proxy() -> "tuple[str, str]":
    """Look for a proxy that no pid file names, before its files are deleted."""
    from tokenpak.core.runtime import lifecycle
    from tokenpak.core.runtime._proxy_port import selected_port

    unnamed = _proxy_without_pid_file()
    if unnamed:
        return _OUTCOME_FAIL, unnamed
    port = selected_port(strict=False)
    if not lifecycle.port_in_use(port):
        return _OUTCOME_NOOP, f"no TokenPak proxy on port {port}"
    end_it = (
        "End this program. If it is no proxy of this TokenPak home, set TOKENPAK_PORT to "
        "a port that no program uses."
    )
    try:
        health = lifecycle._ask_health(port, _HEALTH_TIMEOUT_S)
    except TimeoutError:
        return _OUTCOME_FAIL, (
            f"a program on port {port} does not answer, so it can be a busy TokenPak proxy. {end_it}"
        )
    except Exception:
        health = {}  # No TokenPak proxy answers like this.
    # ``pid`` is newer than the two other names. Many programs have a ``version`` only.
    if "version" in health and ("pid" in health or "compression_ratio_avg" in health):
        pid = health.get("pid")
        return _OUTCOME_FAIL, (
            f"a TokenPak proxy{f' (PID {pid})' if isinstance(pid, int) else ''} still runs on "
            f"port {port}, and no pid file names it. {end_it}"
        )
    return _OUTCOME_NOOP, f"no TokenPak proxy on port {port}"


def _remove_path(target: Path) -> "tuple[str, str]":
    """Delete a file, a folder tree or a database. Idempotent; reports errors."""
    if target.name.casefold() == _RUN and _has_entries(target / _WAITING_LINES):
        # A companion wrote them after the plan was made.
        return _OUTCOME_SKIP, "new lines for the journal wait in it; run uninstall again"
    try:
        found = _storage.delete(target)
    except Exception as exc:
        return _OUTCOME_FAIL, f"could not remove {target}: {exc}"
    return (_OUTCOME_DONE, f"removed {target}") if found else (_OUTCOME_NOOP, f"absent ({target})")


def _is_file(path: Path) -> bool:
    """Whether *path* is a regular file: no folder, and no link."""
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _remove_file(target: Path) -> "tuple[str, str]":
    """Delete a file, or a database with its files. A folder with such a name stays."""
    files = [target]
    if _storage.database_of(target.name) == target.name:
        files += [target.with_name(target.name + ending) for ending in _storage.SIDECARS]
    try:
        if os.path.lexists(target) and not _is_file(target):
            raise OSError("it is no regular file")
        files = list(filter(_is_file, files))
        for file in files:
            file.unlink(missing_ok=True)
    except OSError as exc:
        return _OUTCOME_FAIL, f"could not remove {target}: {exc}"
    return (_OUTCOME_DONE, f"removed {target}") if files else (_OUTCOME_NOOP, f"absent ({target})")


def _is_own_file(place: str, file: Path) -> bool:
    """Whether *file*, in the folder *place* of the home, is one that TokenPak wrote."""
    from ...proxy.upstream_retry import _is_windows_recovery_record as is_recovery_record

    if not _OWN_FILES[place].fullmatch(file.name) or not _is_file(file):
        return False
    try:
        return place != _RECOVERY or is_recovery_record(file)
    except OSError:
        return False


def _remove_own_files(folder: Path) -> "tuple[str, str]":
    """Delete the files of TokenPak in a folder of the home, and each folder that is empty then.

    A file that a program holds, which Windows does not delete, keeps no other file.
    """
    home = folder.parent
    found = _Purge()
    _sort_folder(home, folder.name, found)
    problems: list[str] = []
    for path in found.own:
        try:
            if _is_file(path):
                path.unlink(missing_ok=True)
            else:
                path.rmdir()
        except OSError as exc:
            problems.append(f"could not remove {path}: {exc}")
    above = {up for path in found.own for up in path.parents if home in up.parents}
    for empty in sorted(above, reverse=True):
        with contextlib.suppress(OSError):  # Something else is in it.
            empty.rmdir()
    if problems:
        return _OUTCOME_FAIL, "\n".join(problems)
    if not found.own:
        return _OUTCOME_NOOP, f"absent (our files in {folder})"
    return _OUTCOME_DONE, f"removed our files in {folder}"


# ---------------------------------------------------------------------------
# Purge target enumeration (--hard)
# ---------------------------------------------------------------------------

# Files with provider keys. They go first, so that a stop in the middle leaves none.
# A command that was ended while it wrote the first one leaves the second one, and
# `home migrate` leaves the third one.
_KEY_FILES = ("credentials.toml", "credentials.toml.tmp", "credentials.toml.legacy")

# Folders in which files of the user can be too, with the names that TokenPak writes there.
# The logs of `prove` and `test` hold whole prompts and answers. The name of a recovery record
# is a general one, so its content must fit too.
_RECOVERY = "recovery/upstream"
_DAY = r"20[0-9]{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
_OWN_FILES = {
    # The first version of `prove` wrote ``_arm_a`` and ``_arm_b``.
    "prove/logs": re.compile(r"prf_[0-9a-f]{8}_arm_(?:[1-9][0-9]*|[ab])\.log"),
    "test/logs": re.compile(r"prf_[0-9a-f]{8}_[1-9][0-9]*\.log"),
    "logs": re.compile(rf"proxy-{_DAY}\.log(?:\.{_DAY})?|errors-{_DAY}\.jsonl"),
    "logs/archive": re.compile(rf"errors-{_DAY}\.jsonl\.gz"),
    _RECOVERY: re.compile(r"[A-Za-z0-9._-]{1,128}\.json"),
}

# `home migrate` keeps the older files here, also requests that waited for an answer.
# Each archive has the time of a run in its name. The user can put files into one.
_COPIES = "backups"
_COPY = re.compile(r"home-migrate-[0-9]{8}T[0-9]{6}Z(?:-[a-z0-9_]{8})*")

# The folders of which only our files go.
_SHARED = (_COPIES, *dict.fromkeys(place.split("/")[0] for place in _OWN_FILES))

# The private Codex homes. The user can have settings and notes in them.
_CODEX_HOMES = ("companion", "codex")

_NOT_DELETED = "uninstall does not delete it; delete it yourself if you do not need it"
_NOT_OURS = (
    "TokenPak writes something else under this name; delete it yourself if you do not need it"
)
_LOCK = "it is empty and shows whether a proxy runs; delete it yourself when no proxy runs"
_CODEX_COPY = (
    "a Codex home in it can have content of yours; delete it yourself if you do not need it"
)
_OTHER_HOME = "it is another TokenPak home; uninstall deletes data only in the active home"
_OUTSIDE = "it is outside the TokenPak home, where uninstall deletes nothing"

# Top-level entries deleted under --hard. Anything not listed (notably the
# companion/ subtree) is handled specially so user data survives.
_HARD_PURGE_NAMES = (
    "proxy-startup.log",
    "config.json",
    "config.yaml",
    "license.json",
    "index.json",
    "debug.log",
    "telemetry.db",
    "monitor.db",
    "estimate_pairs.db",
    "requests.jsonl",
    "pinned_blocks.json",
    "update_check.json",
    "update_check.lock",
    "fleet.yaml",
    "cache",
    "dispatch",
    "pro",
    "templates",
    "paks",
    "cards",
)
# These are folders. Each other name is of a file.
_OWN_FOLDERS = frozenset(("cache", "dispatch", "pro", "templates", "paks", "cards"))

# Copies and the lock that the configuration commands leave beside the file.
_CONFIG_LEFTOVER = re.compile(r"config\.(?:yaml|json)\.(?:bak|migrated)\d*|\.config\.yaml\.lock")

# User data that is NEVER deleted by default (AC-S3), with each file whose name
# starts with the name of a database: committed rows can be in ``journal.db-wal``
# only, and a copy can have any ending.
_PROTECTED_DATABASES = ("journal.db", "budget.db")
_CAPSULES = "capsules"

# Lines for the journal wait in this folder of ``run`` until a companion process
# stores them.
_RUN = "run"
_WAITING_LINES = "pre-send-pending"

# A busy proxy can need some time for its answer.
_HEALTH_TIMEOUT_S = 5.0

# The other databases that TokenPak makes in companion/.
_COMPANION_DATABASES = ("recall.db",)


@dataclass
class _Purge:
    """What ``--hard`` deletes, the user data it keeps, and what else stays and why."""

    #: Each path with the function that deletes it.
    delete: dict[Path, Callable[[Path], tuple[str, str]]] = field(default_factory=dict)
    #: Our files in the folders in which the user can have files too.
    own: list[Path] = field(default_factory=list)
    retained: list[Path] = field(default_factory=list)
    kept: list[tuple[Path, str]] = field(default_factory=list)

    def plain(self, path: Path) -> bool:
        """Whether *path* is no link. A link stays, with the reason."""
        try:
            reason = "it is a link, which uninstall does not follow"
            if not _storage.is_link(path):
                return True
        except OSError as exc:
            reason = f"it cannot be read: {exc.strerror or exc}"
        self.kept.append((path, reason))
        return False

    def add(self, path: Path, *, folder: bool = False) -> None:
        """Delete the regular file, or the *folder*, that TokenPak writes at *path*.

        A name alone proves nothing: each other thing with it stays, with the reason.
        """
        if not self.plain(path):
            return
        if path.is_dir() if folder else _is_file(path):
            self.delete[path] = _remove_path if folder else _remove_file
        else:
            self.kept.append((path, _NOT_OURS))

    def add_unless_records(self, path: Path) -> None:
        """Delete *path*, unless it is a folder with records in it."""
        if _holds_records(path):
            self.kept.append((path, "records of your sessions or your budget are in it"))
        elif self.plain(path):
            self.delete[path] = _remove_path

    def add_database(self, file: Path, owned: Container[str]) -> bool:
        """Sort one file of a database. Return whether it is one.

        The files of an *owned* database go with it. A copy such as
        ``monitor.db.bak`` stays: somebody made it on purpose.
        """
        name = os.path.normcase(file.name)
        database = _storage.database_of(name)
        if database is None:
            return False
        if database not in owned:
            self.kept.append((file, "TokenPak did not make this database"))
        elif name in (database, *(database + ending for ending in _storage.SIDECARS)):
            main = file.with_name(database)
            if name == database or not os.path.lexists(main):
                self.add(file)
            elif not _is_file(file):
                self.add(file)  # It stays, with the reason.
            elif not _is_file(main):
                self.kept.append((file, f"{database} stays"))
        else:
            self.kept.append((file, f"it is a copy of {database}"))
        return True


def _owned_databases() -> "frozenset[str]":
    """The databases that TokenPak makes directly in its home, without the budget history."""
    from ... import _paths

    owned = {name for name in _paths.product_state_names() if _storage.database_of(name) == name}
    return frozenset(owned.difference(_PROTECTED_DATABASES))


def _is_record(name: str) -> bool:
    """Whether *name* is a journal or a budget history, or a file beside one.

    Windows and macOS open ``JOURNAL.DB`` as ``journal.db``.
    """
    return name.casefold().startswith(_PROTECTED_DATABASES)


def _holds_records(folder: Path) -> bool:
    """Whether a journal, a budget history, capsules or waiting lines are in *folder*.

    ``TOKENPAK_COMPANION_JOURNAL_DIR`` can name a folder inside ``companion/``.
    """
    for place, folders, files in os.walk(folder):
        if any(_is_record(name) for name in files):
            return True
        if Path(place).name.casefold() in (_CAPSULES, _WAITING_LINES) and (folders or files):
            return True
        try:
            folders[:] = [name for name in folders if not _storage.is_link(Path(place, name))]
        except OSError:
            return True  # Nobody knows what is in it.
    return False


def _hard_targets(home: Path, keep_data: bool) -> _Purge:
    """List what ``--hard`` does with each file under *home*.

    Pure / read-only: it inspects the filesystem to list real targets but
    deletes nothing. The same enumeration drives both --dry-run and the real
    run, guaranteeing parity (AC-S2).

    --keep-data widens the retain set to the whole home (config + dbs kept);
    only the routing/companion teardown from --soft has run by then.
    """
    purge = _Purge()
    if keep_data:
        purge.retained.append(home)
        return purge
    _sort_home(home, purge)
    purge.kept += _elsewhere(home, [path for path, _ in purge.kept])
    return purge


def _sort_home(home: Path, purge: _Purge) -> None:
    """Sort each file of a home, or of the archive that a migration made of one."""
    owned = _owned_databases()
    for name in _KEY_FILES:
        if os.path.lexists(home / name):
            purge.add(home / name)
    for name in _SHARED:
        _sort_folder(home, name, purge)
        if any(home / name in file.parents for file in purge.own):
            purge.delete[home / name] = _remove_own_files
    for name in _HARD_PURGE_NAMES:
        if name not in owned and os.path.lexists(home / name):
            purge.add(home / name, folder=name in _OWN_FOLDERS)
    _sort_folder(home, _RUN, purge)

    # The other steps handle these.
    done = {*_KEY_FILES, *_SHARED, *_HARD_PURGE_NAMES, "companion", "proxy.pid", _RUN}
    for child in _children(home, purge):
        name = os.path.normcase(child.name)
        if _CONFIG_LEFTOVER.fullmatch(name):
            purge.add(child)
        elif _is_record(child.name):
            purge.retained.append(child)
        elif not purge.add_database(child, owned) and name not in done:
            purge.kept.append((child, _NOT_DELETED))

    companion = home / "companion"
    if not purge.plain(companion):
        return
    if os.path.lexists(companion) and not companion.is_dir():
        purge.kept.append((companion, _NOT_OURS))
    for child in _children(companion, purge):
        name = child.name.casefold()
        if _is_record(name) or name == _CAPSULES:
            purge.retained.append(child)
        elif not purge.plain(child) or purge.add_database(child, _COMPANION_DATABASES):
            continue
        elif name == "codex":
            # One home that stays does not keep the others, so each is a target.
            for path in _codex_homes(home):
                purge.add_unless_records(path)
            for folder, files in _CODEX_HOME_FOLDERS.items():
                if _storage.is_link(child / folder):
                    continue  # ``_codex_homes`` has the link. The files are not ours to delete.
                for file in (child / folder / name for name in files):
                    if file.is_file():
                        purge.add(file)
            purge.add_unless_records(child)
        elif name == _RUN and _has_entries(child / _WAITING_LINES):
            purge.retained.append(child / _WAITING_LINES)
            for entry in _children(child, purge):
                if _is_record(entry.name):
                    purge.retained.append(entry)
                elif entry.name.casefold() != _WAITING_LINES:
                    purge.add_unless_records(entry)
        else:
            purge.add_unless_records(child)


def _sort_folder(home: Path, place: str, purge: _Purge) -> None:
    """Sort a folder of the home in which files of TokenPak and of the user can be."""
    folder = home / place
    if not os.path.lexists(folder) or not purge.plain(folder):
        return
    if not folder.is_dir():
        purge.kept.append((folder, _NOT_OURS))
        return
    for child in _children(folder, purge):
        inner = f"{place}/{child.name}"
        if inner in _OWN_FILES:
            _sort_folder(home, inner, purge)
        elif place in _OWN_FILES and _is_own_file(place, child):
            purge.own.append(child)
        elif not purge.plain(child):
            continue
        elif place == _COPIES and _COPY.fullmatch(child.name) and child.is_dir():
            _sort_archive(child, purge)
        else:
            is_lock = inner == "run/proxy.lock" and _is_file(child)
            purge.kept.append((child, _LOCK if is_lock else _NOT_DELETED))


def _sort_archive(folder: Path, purge: _Purge) -> None:
    """Sort the archive of a migration, whose files are copies of files in a home.

    The rules of the home decide here too. A folder never goes with what is in it, because
    the user can have put a file there: only what a migration writes goes, file by file.
    """
    rules = _Purge()
    _sort_home(folder, rules)
    goes = {path for path, remove in rules.delete.items() if remove is not _remove_own_files}
    goes.update(rules.own)
    stays = dict(rules.kept)
    codex = folder.joinpath(*_CODEX_HOMES)
    if _has_entries(codex):
        stays.setdefault(codex, _CODEX_COPY)
    waiting = [folder]
    while waiting:
        path = waiting.pop()
        if path in rules.retained:
            purge.retained.append(path)
        elif path in stays:
            purge.kept.append((path, stays[path]))
        elif not purge.plain(path):
            continue
        elif path.is_dir():
            if _has_entries(path):
                waiting += reversed(_children(path, purge))
            else:
                purge.own.append(path)
        else:
            main = _main_file(path)
            if _is_archived(main.relative_to(folder)) and _is_file(path):
                if not goes.isdisjoint((path, main, *path.parents)):
                    purge.own.append(path)
                    continue
            purge.kept.append((path, _NOT_DELETED))


def _main_file(file: Path) -> Path:
    """The database for a file that SQLite keeps beside it, and *file* for each other one."""
    name = _storage.database_of(file.name)
    beside = name is not None and file.name in [name + ending for ending in _storage.SIDECARS]
    return file.with_name(name) if name and beside else file


def _is_archived(place: Path) -> bool:
    """Whether a migration can write a file at *place* in its archive.

    It keeps there what it changes: a database, a list of lines, the configuration and an
    older ``.legacy`` file.
    """
    from ... import _paths
    from .home_migrate import _LEGACY_SUFFIX, _SQLITE_SUFFIXES

    if place.parts[0].removesuffix(_LEGACY_SUFFIX) not in _paths.product_state_names():
        return False
    endings = (_LEGACY_SUFFIX, ".jsonl", *_SQLITE_SUFFIXES)
    return place == Path(_paths.CONFIG_CANONICAL) or place.name.endswith(endings)


def _elsewhere(home: Path, named: Iterable[Path]) -> Iterator[tuple[Path, str]]:
    """Data of TokenPak that is not in *home*, and in no *named* place. No uninstall deletes it."""
    from ... import _paths
    from ...proxy._retention_policy import build_retention_redaction_policy

    def real(path: Path) -> str:
        return _norm_client_path(Path(os.path.realpath(path)))

    places: list[tuple[Path, str]] = []
    if not os.environ.get(_paths.ENV_VAR, "").strip():  # A chosen home stands alone.
        homes = (_paths.canonical_home(), _paths.legacy_home())
        places += [
            (other, _OTHER_HOME)
            for other in homes
            if _has_entries(other) and real(other) != real(home)
        ]
    with contextlib.suppress(Exception):  # Settings that cannot be read stop no uninstall.
        places += [
            (Path(store["location"]), _OUTSIDE)
            for store in build_retention_redaction_policy()["stores"]
            if store["in_active_home"] is False and store["exists"] is not False
        ]
    seen = list(map(_norm_client_path, named))
    for path, reason in places:
        spellings = {_norm_client_path(path), real(path)}
        if not any(f"{one}{os.sep}".startswith(f"{n}{os.sep}") for one in spellings for n in seen):
            seen.extend(spellings)
            yield path, reason


def _codex_homes(home: Path) -> list[Path]:
    """Each Codex home in TokenPak's folder, as they are on the disk now.

    No record and no variable names all of them. What TokenPak did not make there is in the
    list too, because it needs the same protection.
    """
    root = home / "companion" / "codex"
    found: list[Path] = []
    for folder, own in (
        (root, tuple(_CODEX_HOME_FOLDERS)),
        *((root / name, files) for name, files in _CODEX_HOME_FOLDERS.items()),
    ):
        try:
            if _storage.is_link(folder):
                found.append(folder)
            else:
                found.extend(entry for entry in sorted(folder.iterdir()) if entry.name not in own)
        except FileNotFoundError:
            continue
        except OSError:  # It is a file, or nobody knows what is in it.
            found.append(folder)
    return found


def _has_entries(folder: Path) -> bool:
    """Whether something is in *folder*, or it cannot be read."""
    try:
        return any(folder.iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _children(folder: Path, purge: _Purge) -> list[Path]:
    """The entries of *folder*. One that cannot be read stays, with the reason."""
    try:
        return sorted(folder.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as exc:
        purge.kept.append((folder, f"it cannot be read: {exc.strerror or exc}"))
        return []


# ---------------------------------------------------------------------------
# Plan construction
# ---------------------------------------------------------------------------


def _norm_client_path(path: Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path.expanduser()))))


def _protected_harness_path(path: Path | None, home: Path, state: dict[str, Any]) -> bool:
    """The same protection applies at plan time and after further files are preserved."""
    if not state["has_preserved"] or path is None:
        return False
    companion = home / "companion"
    if path in {companion, companion / "harnesses", companion / "ownership"}:
        return True
    # A copy of these records can be in the archives of a migration.
    if path.parent == home and path.name == _COPIES:
        return True
    norm = _norm_client_path(path)
    prefix = norm if norm.endswith(os.sep) else norm + os.sep
    return any(p == norm or p.startswith(prefix) for p in state["protected_targets"])


def _recorded_files(adapters: Iterable[str], manifest_dir: Path) -> set[Path]:
    """The client files that the records of ``--default on`` name. Nothing is changed.

    A record of Codex names only AGENTS.md. TokenPak writes two more files beside it.
    """
    from tokenpak.core.harness import list_preserved_harness_entries, revert_adapter_state

    preserved = list_preserved_harness_entries(manifest_dir=manifest_dir)
    found = {(name, Path(raw)) for name, raw in preserved}
    for name in adapters:
        with contextlib.suppress(Exception):  # The step of this record reports it.
            preview = revert_adapter_state(name, manifest_dir=manifest_dir, dry_run=True)
            found.update((name, outcome.target) for outcome in preview.outcomes)
    files = {target for _, target in found}
    for name, target in found:
        if name == "codex":
            files.update(map(target.with_name, _CODEX_FILES))
    return files


def _name_copies(files: Iterable[Path]) -> tuple[str, str]:
    """Clear the unfinished copies of the recorded *files*, and name each that stays."""
    from tokenpak.core.atomic_config_io import locked

    copies: list[tuple[bool, str]] = []
    for file in sorted(files):
        copies.extend(_parts.report(file, _parts.older(file), partial(locked, file)))
    done = any(deleted for deleted, _ in copies)
    return _OUTCOME_DONE if done else _OUTCOME_SKIP, "\n".join(line for _, line in copies)


def _active_codex_files() -> list[Path]:
    """Our files in the folder that ``CODEX_HOME`` names, which can be in TokenPak's home."""
    folder = os.environ.get("CODEX_HOME", "").strip()
    return [Path(os.path.expanduser(folder), name) for name in _CODEX_FILES] if folder else []


def _is_in(path: Path, folder: Path) -> bool:
    place, root = (os.path.normcase(os.path.realpath(item)) for item in (path, folder))
    return place == root or place.startswith(root + os.sep)


def _has_only_our_settings(config: bytes) -> bool:
    """Whether the text of a ``config.toml`` is what stays there of TokenPak after a removal."""
    import tomllib

    try:
        text = config.decode("utf-8").removeprefix("\ufeff")
        settings = tomllib.loads(text)
    except ValueError:
        return False
    return "#" not in text and settings.items() <= _OUR_CODEX_SETTINGS.items()


def _content_of_user(path: Path, home: Path | None = None) -> Path | None:
    """The first file in *path* that is not proven to be of TokenPak and has content.

    When ``--hard`` deletes, the entries of TokenPak are gone from the files of the client.
    """
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            # A private home has a link to the login of the user, not the login.
            return None if home and path == home / "auth.json" else path
        if stat.S_ISREG(info.st_mode):
            if info.st_size > 65536:
                return path
            data = path.read_bytes()
            ours = path.name == "config.toml" and _has_only_our_settings(data)
            return None if ours or not data.strip() else path
        if not stat.S_ISDIR(info.st_mode):
            return None
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return path
        entries = sorted(path.iterdir())
    except FileNotFoundError:
        return None
    except OSError:
        return path  # Nobody knows what is in it.
    for entry in entries:
        if home is None and _OWN_IN_CODEX_HOME.fullmatch(entry.name):
            continue
        if found := _content_of_user(entry, home or path):
            return found
    return None


def _reason_to_keep(path: Path | None, files: Iterable[Path], home: Path) -> str:
    """Why *path* must stay, or an empty text. *files* are the client files that TokenPak knows.

    The folder of such a file is a home of that client, and so is each Codex home in *home*. The
    client and the user write more files there, so one file with content protects the home. A
    copy that the removal only names does too, also if it is empty.
    """
    if path is None:
        return ""
    homes = [place for place in _codex_homes(home) if path in (place, *place.parents)]
    for place in homes:
        if found := _content_of_user(place):
            return _KEEP_CONTENT.format(found)
    for file in sorted(files):
        for place in map(Path, map(os.path.realpath, (file.parent, file))):
            if _is_in(place, path) and (found := _content_of_user(place)):
                return _KEEP_CONTENT.format(found)
    for file in sorted({*files, *(place / name for place in homes for name in _CODEX_FILES)}):
        for place in (file, Path(os.path.realpath(file))):
            for copy in _parts.named(place, f"{_parts.older(place)}|{_parts.OWN}"):
                if _is_in(copy, path):
                    return _KEEP_COPY.format(copy)
    return ""


def _harness_problem_stops(op: Op, state: dict[str, Any]) -> bool:
    """Whether an open harness problem stops this soft step.

    The bundled Codex adapter writes only a file of Codex, so the other clients go on. A
    plug-in can write the file of any client. While a problem is open, the proxy stays. A private
    home of Codex goes on if each such file is only preserved, and none of them is in it.
    """
    if op.phase != "soft" or op.harness_op:
        return False
    if state.get("list_failed") or state["protected_adapters"] - {"codex"}:
        return True
    if "codex" not in state["protected_adapters"] or op.client not in ("", "codex"):
        return False
    home = op.codex_home
    if home is None or state.get("failed"):
        return True
    return any(_is_in(Path(target), home) for target in state["protected_targets"])


def _build_plan(
    *,
    hard: bool,
    keep_data: bool,
    home: Path,
    teardowns: Sequence[Companion] = (),
    harness_state: dict[str, Any] | None = None,
    routes_unasked: str = "Nobody was asked.",
) -> "tuple[list[Op], list[Path]]":
    """Assemble the ordered operation plan and the retained-path list."""
    ops: list[Op] = []
    if harness_state is None:
        harness_state = {
            "protected_targets": set(),
            "protected_adapters": set(),
            "has_preserved": False,
        }
    client_files: set[Path] = harness_state.setdefault("client_files", set())
    client_files.update(_active_codex_files())

    # Ask before anything is changed or stopped, so Ctrl+C leaves all as it was.
    # These two files have no other step here.
    local_steps = _local_route_steps(_find_local_routes())
    if local_steps:
        ops.append(
            Op(
                describe="Check local routes of Aider and Continue (a person confirms each removal)",
                run=partial(_ask_local_routes, routes_unasked, harness_state),
                phase="soft",
                plan_detail="\n".join(["Without a confirmation, to do by hand:", *local_steps]),
                advise=partial(_ask_local_routes, _OTHER_FILES_FAILED, harness_state),
            )
        )

    # Enumerate and revert harness --default on manifests FIRST so corrupt
    # manifests fail safe before any legacy client-config teardown runs, and
    # valid harness exact-byte restores run before legacy un-routing can alter
    # shared files.
    _manifest_dir = home / "companion" / "harnesses" / "applied"
    try:
        from tokenpak.core.harness import (
            _PRESERVED_RECOVERY,
            _open_harness_entries,
            _sentence_left,
            list_applied_harness_adapters,
            revert_adapter_state,
        )

        _unreadable: dict[str, Any] = {}
        _applied_harnesses = list_applied_harness_adapters(
            manifest_dir=_manifest_dir, unreadable=_unreadable
        )
        _prior_preserved_entries, _solved = _open_harness_entries(manifest_dir=_manifest_dir)
        # The revert of a solved entry only clears its marker.
        _applied_harnesses += tuple(
            n for n in _solved if n not in {*_applied_harnesses, *_unreadable}
        )
        if _prior_preserved_entries:
            harness_state["has_preserved"] = True
            for _p_adp, _pt in _prior_preserved_entries:
                harness_state["protected_targets"].add(_norm_client_path(Path(_pt)))
                harness_state["protected_adapters"].add(_p_adp.lower())
            _preserved_summary = "; ".join(f"{a}:{t}" for a, t in _prior_preserved_entries)
            _sentences = {_sentence_left(a, Path(t)) for a, t in _prior_preserved_entries}
            _recovery = " ".join([*sorted(_sentences - {""}), _PRESERVED_RECOVERY])

            def _report_prior_preserved(_msg: str = _preserved_summary) -> tuple[str, str]:
                return (
                    _OUTCOME_INCOMPLETE,
                    f"Rollback incomplete for preserved client files ({_msg}). {_recovery}",
                )

            ops.append(
                Op(
                    describe="Check preserved harness --default on client files",
                    run=_report_prior_preserved,
                    plan_detail=f"Preserved {_preserved_summary}. {_recovery}",
                    phase="soft",
                    harness_op=True,
                )
            )
    except Exception as _list_exc:
        harness_state["list_failed"] = True
        _list_errors, _applied_harnesses = [_list_exc], ()
    else:
        harness_state["protected_adapters"].update(name.lower() for name in _unreadable)
        harness_state["failed"] = bool(_unreadable)
        _list_errors = list(_unreadable.values())
    for _list_error in _list_errors:
        _list_err = f"{type(_list_error).__name__}: {_list_error}"

        def _report_harness_list_failure(_err: str = _list_err) -> tuple[str, str]:
            return (_OUTCOME_FAIL, f"failed to list harness --default on manifests: {_err}")

        ops.append(
            Op(
                describe="List applied harness --default on manifests",
                run=_report_harness_list_failure,
                phase="soft",
                harness_op=True,
            )
        )
    if not harness_state.get("list_failed"):
        for _adapter_name in _applied_harnesses:

            def _revert_harness(
                _name: str = _adapter_name,
                _mdir: Path = _manifest_dir,
                _state: dict[str, Any] = harness_state,
            ) -> tuple[str, str]:
                try:
                    res = revert_adapter_state(_name, manifest_dir=_mdir)
                except Exception as exc:
                    _state["failed"] = True
                    _state["protected_adapters"].add(_name.lower())
                    return (_OUTCOME_FAIL, f"{_name}: {exc}")
                if not res.outcomes:
                    return (_OUTCOME_NOOP, f"{_name}: no recorded edits")
                parts: list[str] = []
                client_files.update(o.target for o in res.outcomes)
                for o in res.outcomes:
                    if o.status in ("preserved", "failed"):
                        _state["protected_targets"].add(_norm_client_path(o.target))
                        _state["protected_adapters"].add(_name.lower())
                        if o.status == "preserved":
                            _state["has_preserved"] = True
                        parts.append(f"{o.target}={o.status} ({o.detail})")
                    else:
                        parts.append(f"{o.target.name}={o.status}")
                summary = "; ".join(parts)
                if res.warnings:
                    summary += f" ({len(res.warnings)} warning(s))"
                if any(o.status == "failed" for o in res.outcomes):
                    _state["failed"] = True
                    return (_OUTCOME_FAIL, summary)
                if any(o.status == "preserved" for o in res.outcomes):
                    return (_OUTCOME_INCOMPLETE, f"Rollback incomplete. {summary}")
                return (_OUTCOME_DONE, summary)

            ops.append(
                Op(
                    describe=f"Revert {_adapter_name} harness --default on edits",
                    run=_revert_harness,
                    phase="soft",
                    harness_op=True,
                )
            )

        # The files can be in another home than the one of this terminal, and a problem with a
        # record stops the steps of its client. So these copies have a step of their own.
        recorded = _recorded_files(_applied_harnesses, _manifest_dir)
        client_files.update(recorded)
        copies = [c for f in recorded for c in _parts.named(f, f"{_parts.older(f)}|{_parts.OWN}")]
        if copies:
            ops.append(
                Op(
                    describe="Check the unfinished copies beside recorded client files",
                    run=partial(_name_copies, recorded),
                    phase="soft",
                    plan_detail="\n".join(map(str, sorted(copies))),
                    harness_op=True,
                )
            )

    claude_evidence: dict[str, Any] = harness_state.setdefault("claude_evidence", {})
    routed_note, routed_detail = _routing_status(evidence_out=claude_evidence)
    ops.append(
        Op(
            describe=f"Un-route Claude Code settings.json [{routed_note}]",
            run=_unroute_settings,
            phase="soft",
            client="claude-code",
            plan_detail=routed_detail,
        )
    )
    this = _codex_home_of_this_terminal() if hard and not keep_data else ""
    private = Path(this) if os.path.isdir(this) and _is_in(Path(this), home) else None
    ops.append(
        Op(
            describe="Reverse Codex companion install (retains journal/budget/capsules)",
            # The home with a preserved file can need the global skills.
            run=lambda: (
                _teardown_codex(private)
                if private and harness_state["has_preserved"]
                else _teardown_codex()
            ),
            phase="soft",
            client="codex",
            codex_home=private,
            prints=True,
        )
    )
    if hard and not keep_data:
        # A Codex home in TokenPak's folder stays if it has content of the user. Then our
        # entries must go, also when this terminal uses another home.
        homes = {file.parent for file in client_files if file.name == "AGENTS.md"}
        for place in _codex_homes(home):
            if not _storage.is_link(place) and any(
                (place / name).is_file() for name in _CODEX_FILES
            ):
                homes.add(place)
        for codex_home in sorted(homes):
            if codex_home.is_dir() and _is_in(codex_home, home):
                if os.path.realpath(codex_home) != this:
                    ops.append(
                        Op(
                            describe=f"Reverse Codex companion install in {codex_home}",
                            run=partial(_teardown_codex, codex_home),
                            phase="soft",
                            client="codex",
                            codex_home=codex_home,
                            prints=True,
                        )
                    )
    for companion in teardowns:
        ops.append(
            Op(
                describe=(
                    f"Reverse {companion.name} companion install (retains journal/budget/capsules)"
                ),
                run=partial(_teardown, companion),
                phase="soft",
                client=companion.name,
                prints=True,
            )
        )

    ops.append(Op(describe="Stop running proxy (if any)", run=_stop_proxy, phase="soft"))

    retained: list[Path] = []
    if hard:
        purge = _hard_targets(home, keep_data)
        to_delete, retained = purge.delete, purge.retained
        if keep_data:
            ops.append(
                Op(
                    describe=f"--keep-data: retain ALL user data under {home}",
                    run=lambda: (_OUTCOME_SKIP, f"retained {home}"),
                    phase="hard",
                )
            )
        else:
            ops.append(
                Op(
                    describe="Check that no other proxy runs",
                    run=_check_no_proxy,
                    phase="check",
                )
            )
            for target, remove in to_delete.items():
                if _protected_harness_path(target, home, harness_state):
                    ops.append(
                        Op(
                            describe=f"Keep {target}",
                            run=partial(_keep, _KEEP_RECOVERY),
                            phase="keep",
                            plan_detail=_KEEP_RECOVERY,
                        )
                    )
                    continue
                what = "our files in " if remove is _remove_own_files else ""
                ops.append(
                    Op(
                        describe=f"Delete {what}{target}",
                        run=partial(remove, target),
                        phase="hard",
                        plan_detail=_reason_to_keep(target, client_files, home),
                        target_path=target,
                    )
                )
            if not to_delete:
                ops.append(
                    Op(
                        describe=f"Purge {home} (already clean — nothing to delete)",
                        run=lambda: (_OUTCOME_NOOP, f"{home} already clean"),
                        phase="hard",
                    )
                )
            for path, reason in purge.kept:
                ops.append(
                    Op(
                        describe=f"Keep {path}",
                        run=partial(_keep, reason),
                        phase="keep",
                        plan_detail=reason,
                    )
                )

    return ops, retained


def _keep(reason: str) -> "tuple[str, str]":
    return _OUTCOME_SKIP, reason


# ---------------------------------------------------------------------------
# Confirmation
# ---------------------------------------------------------------------------


def _confirm_hard(
    ops: list[Op], retained: list[Path], package: _installation.PackageCommand | None
) -> bool:
    """Show every path that will be deleted + the package step, require explicit y."""
    print(_c("⚠️  HARD uninstall — this will permanently delete:", _YELLOW))
    deletes = [op for op in ops if op.phase == "hard"]
    if deletes:
        for op in deletes:
            print(f"    {op.describe}" + (f": {op.plan_detail}" if op.plan_detail else ""))
    else:
        print("    (no state files found to delete)")
    if retained:
        print(_c("  Retained (user data):", _DIM))
        for r in retained:
            print(f"    {r}")
    kept = [op for op in ops if op.phase == "keep"]
    if kept:
        print(_c("  Not deleted:", _DIM))
        for op in kept:
            print(f"    {op.describe.removeprefix('Keep ')}: {op.plan_detail}")
    if package is None:
        print(_c(f"  {_STAYS}. {_KEEP_PACKAGE}", _YELLOW))
    elif package.problem:
        print(_c(f"  {_STAYS}: {_run_it_yourself(package)}", _YELLOW))
    else:
        print(_c(f"  Then: {package.text}", _YELLOW))
    try:
        answer = input("Proceed? Type 'y' to confirm: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer == "y"


# ---------------------------------------------------------------------------
# Package removal (LAST — self-uninstall caveat)
# ---------------------------------------------------------------------------


def _confirm_package(package: _installation.PackageCommand) -> bool:
    """Ask once more, only for the removal of the package."""
    try:
        answer = input(f"Remove the tokenpak package now ({package.text})? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        return False
    return answer.strip().lower() == "y"


#: The package step of the receipt, when only the user can do it.
_STAYS = "Leave the package installed"


def _run_it_yourself(package: _installation.PackageCommand) -> str:
    return f"{package.problem} {package.advice}".rstrip()


def _record_package(receipt: Receipt, op: str, outcome: str, detail: str) -> None:
    receipt.lines.append({"phase": "package", "op": op, "outcome": outcome, "detail": detail})
    if outcome == _OUTCOME_FAIL:
        receipt.errors += 1


def _remove_package(receipt: Receipt, package: _installation.PackageCommand) -> None:
    """Remove the package as the final action. We do NOT import tokenpak modules
    afterward (the package is being removed out from under us)."""
    program, *arguments = package.command
    try:
        proc = subprocess.run(
            [shutil.which(program) or program, *arguments],
            capture_output=True,
            text=True,
            env={**os.environ, **package.variables},
        )
    except Exception as exc:
        detail = f"could not start {program}: {exc}"
        _record_package(receipt, package.text, _OUTCOME_FAIL, detail)
        return
    if proc.returncode == 0:
        _record_package(receipt, package.text, _OUTCOME_DONE, "package removed")
    else:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
        detail = f"exit code {proc.returncode}: {tail[0]}"
        _record_package(receipt, package.text, _OUTCOME_FAIL, detail)


# ---------------------------------------------------------------------------
# Receipt printing
# ---------------------------------------------------------------------------

_GLYPH = {
    _OUTCOME_DONE: ("✅", _GREEN),
    _OUTCOME_NOOP: ("—", _DIM),
    _OUTCOME_SKIP: ("•", _DIM),
    _OUTCOME_FAIL: ("❌", _RED),
}


def _print_receipt(receipt: Receipt) -> None:
    mode = "hard" if receipt.hard else "soft"
    header = f"tokenpak uninstall --{mode}"
    if receipt.dry_run:
        header += "  (dry-run — nothing changed)"
    print(_c(header, _YELLOW if receipt.hard else _GREEN))
    print()
    for line in receipt.lines:
        glyph, code = _GLYPH.get(line["outcome"], ("?", _DIM))
        label = "WOULD: " if receipt.dry_run else ""
        print(f"  {_c(glyph, code)}  {label}{line['op']}")
        for text in (line.get("detail") or "").splitlines():
            print(f"       {_c(text, _DIM)}")
    print()
    if receipt.retained:
        print(_c("Retained (user data — never deleted by default):", _DIM))
        for r in receipt.retained:
            print(f"  • {r}")
        print()
    if not receipt.hard:
        print(_c("Re-route Claude Code any time with: tokenpak setup", _GREEN))
        print(
            _c(
                "Re-route Codex any time with: tokenpak codex "
                "(optional global guidance: tokenpak integrate codex --default on)",
                _GREEN,
            )
        )
        print(_c("Re-route Gemini any time with: tokenpak gemini --install-only", _GREEN))
    if receipt.errors:
        print(
            _c(f"{receipt.errors} operation(s) failed — see ❌ lines above.", _RED),
            file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _choose_mode() -> "Optional[str]":
    """Interactive chooser for a bare ``tokenpak uninstall``.

    Returns "soft", "hard", or None to cancel. EOF and Ctrl-C cancel: a
    non-answer must never select the more destructive option.

    The prompt this replaces read *"Hard (purge everything)"*, which is not
    what ``--hard`` does — it deliberately keeps the session journal, the
    budget history and the saved capsules. A destructive prompt that overstates
    its own reach teaches the user to distrust the accurate ones, and a user
    who believed it would think their history was already gone.
    """
    print("How much do you want to remove?")
    print()
    print(f"  {_c('[1] Un-route', _GREEN)} (recommended) — stop routing your clients through")
    print("      tokenpak. Configuration, history and saved data are all kept.")
    print("      Reversible: `tokenpak setup` re-routes Claude Code; Codex and")
    print("      Gemini users re-run `tokenpak codex --install-only` or")
    print("      `tokenpak gemini --install-only`.")
    print()
    print(f"  {_c('[2] Remove stored state', _YELLOW)} — un-route, then delete")
    print("      stored state including your configuration, provider keys,")
    print("      caches, logs, local databases, copies of a home migration,")
    print("      saved Paks, templates, cards and license, and offer to")
    print("      remove the package.")
    print("      Your session journal, budget history and capsules are KEPT.")
    print()
    print("  [q] Cancel")
    try:
        choice = input("\nChoose [1/2/q] (default 1): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if choice in ("", "1", "s", "soft"):
        return "soft"
    if choice in ("2", "h", "hard"):
        return "hard"
    return None


def run_uninstall(
    soft: bool = False,
    hard: bool = False,
    dry_run: bool = False,
    yes: bool = False,
    keep_data: bool = False,
    output_json: bool = False,
    teardowns: Sequence[Companion] = (),
) -> int:
    """Run the uninstall flow. Returns a process exit code.

    *teardowns* are more companions to remove. The caller gives them, because
    this module must not import the companion.

    Exit codes:
      0  success (incl. dry-run, incl. clean no-op)
      1  one or more operations failed
      2  ambiguous/unsafe invocation refused (no destructive default; non-TTY
         --hard without --yes)
    """
    from ... import _paths
    from ..._interactive import _has_terminal, _interactive_menu_allowed

    home = _paths.home()

    # ── Mode resolution (never guess a destructive default; AC-S1) ──────────
    if hard and soft:
        _emit_error("specify only one of --soft / --hard", output_json)
        return 2
    if not soft and not hard:
        interactive = _has_terminal() and not output_json
        if not interactive:
            _emit_error(
                "specify --soft (un-route; keeps everything) or --hard (also "
                "delete stored state including config, provider keys, caches, logs, "
                "databases, copies of a home migration, saved Paks, templates, cards "
                "and license; keeps the session journal, budget history and capsules)",
                output_json,
            )
            return 2
        # Interactive bare invocation: ask, default soft (reversible).
        chosen = _choose_mode()
        if chosen is None:
            _emit_error("aborted — nothing was changed", output_json)
            return 2
        if chosen == "hard":
            hard = True
        else:
            soft = True

    # ── HARD safety gate (AC-S1) ────────────────────────────────────────────
    # Offer package removal only under --hard.
    package = _installation.removal_command() if hard else None
    if hard and not dry_run and not yes:
        if not _has_terminal():
            _emit_error(
                "--hard requires --yes in non-interactive use (refusing to delete)",
                output_json,
            )
            return 2

    # ── Build the single ordered plan (drives dry-run AND real run) ─────────
    harness_state: dict[str, Any] = {
        "protected_targets": set(),
        "protected_adapters": set(),
        "has_preserved": False,
    }
    # --yes answers the question about stored files, never the one about a route.
    if yes:
        unasked = "--yes is no answer for these routes; run without it to be asked."
    elif output_json or not _interactive_menu_allowed():
        unasked = (
            "Nobody was asked, because this is no terminal, or because of --json, --no-tui, "
            "CI or TOKENPAK_NONINTERACTIVE."
        )
    else:
        unasked = ""
    ops, retained_paths = _build_plan(
        hard=hard,
        keep_data=keep_data,
        home=home,
        teardowns=teardowns,
        harness_state=harness_state,
        routes_unasked=unasked,
    )
    retained = [str(p) for p in retained_paths]

    receipt = Receipt(
        soft=soft,
        hard=hard,
        dry_run=dry_run,
        keep_data=keep_data,
        home=str(home),
        retained=retained,
    )

    # ── Dry-run: describe the exact plan, touch nothing ─────────────────────
    if dry_run:
        claude_plan_error = (harness_state.get("claude_evidence") or {}).get("plan_error")
        for op in ops:
            if (
                harness_state["has_preserved"]
                and _harness_problem_stops(op, harness_state)
                and op.advise is None
                # A failed Claude recovery preflight stays visible in the preview.
                and not (op.run is _unroute_settings and claude_plan_error)
            ):
                receipt.record(
                    Op(f"Skip {op.describe}", op.run),
                    _OUTCOME_SKIP,
                    "Preserved client files may still depend on the current configuration and proxy.",
                )
            else:
                receipt.record(op, _OUTCOME_SKIP, op.plan_detail)
        if package:
            if harness_state["has_preserved"]:
                _record_package(receipt, _STAYS, _OUTCOME_SKIP, _KEEP_PACKAGE)
            elif package.problem:
                _record_package(receipt, _STAYS, _OUTCOME_SKIP, _run_it_yourself(package))
            else:
                _record_package(receipt, package.text, _OUTCOME_SKIP, "would run last")
        return _finish(receipt, output_json, dry=True)

    # ── Confirmation for destructive --hard ─────────────────────────────────
    if hard and not yes:
        # Interactive (already verified TTY above).
        if package and not _confirm_hard(
            ops, retained_paths, None if harness_state["has_preserved"] else package
        ):
            _emit_error("aborted — nothing was changed", output_json)
            return 2

    # ── Execute the plan in order ───────────────────────────────────────────
    # A companion prints its own report; suppress noise under --json so output
    # stays parseable.
    proxy_runs = False
    proxy_skip_detail = "not deleted: the proxy still runs"
    harness_revert_failed = False
    harness_list_failed = False
    # If Claude recovery preflight already failed during planning,
    # skip ALL earlier harness teardowns and every downstream destructive op.
    claude_recovery_failed = bool((harness_state.get("claude_evidence") or {}).get("plan_error"))
    for op in ops:
        report: list[str] = []
        if harness_state.get("stopped"):
            outcome, detail = _OUTCOME_SKIP, "skipped: you stopped the uninstall"
        elif op.advise and (claude_recovery_failed or harness_state["has_preserved"]):
            outcome, detail = op.advise()
        elif proxy_runs and op.phase in ("check", "hard"):
            outcome, detail = _OUTCOME_SKIP, proxy_skip_detail
            if op.phase == "check":
                detail = "the proxy still runs"
        elif claude_recovery_failed and op.run is _unroute_settings:
            # Always record the known Claude preflight failure even when a
            # preserved harness entry is also present, so exit code is 1 and errors >= 1.
            token = _PLANNED_CLAUDE_EVIDENCE.set(harness_state.get("claude_evidence") or None)
            try:
                outcome, detail = op.run()
            finally:
                _PLANNED_CLAUDE_EVIDENCE.reset(token)
        elif claude_recovery_failed and op.harness_op:
            outcome = _OUTCOME_SKIP
            detail = (
                "skipped: Claude Code settings recovery preflight failed; refusing "
                "harness teardown until Claude Code recovery state is repaired"
            )
        elif claude_recovery_failed and op.run is _stop_proxy:
            outcome = _OUTCOME_SKIP
            detail = (
                "skipped: Claude Code settings recovery failed and Claude Code may still "
                "route to the proxy; leaving proxy running so Claude stays reachable. "
                "Restore the missing settings backup and retry `tokenpak uninstall`. "
                "If reconciling settings.json manually, first edit `permissions.defaultMode` "
                "directly in settings.json to your intended mode (to avoid touching Codex; "
                "alternatively `tokenpak permissions reset --client claude-code` limits the "
                "persistent tier reset to Claude Code, but still resets launcher defaults "
                "for both Claude Code and Codex) BEFORE removing "
                "`TOKENPAK_INSTALLED_CLAUDE_MODE`, and clear only TokenPak-owned routing "
                "keys (preserve any custom gateway URL in ANTHROPIC_BASE_URL that you own)."
            )
        elif (
            claude_recovery_failed
            and op.phase == "soft"
            and not op.harness_op
            and op.run is not _unroute_settings
        ):
            outcome = _OUTCOME_SKIP
            detail = (
                "skipped: Claude Code settings recovery failed; refusing companion "
                "teardown until Claude Code recovery state is repaired"
            )
        elif claude_recovery_failed and op.phase == "check":
            outcome = _OUTCOME_SKIP
            detail = "skipped: proxy was left running because Claude Code settings recovery failed"
        elif claude_recovery_failed and op.phase == "hard":
            outcome = _OUTCOME_SKIP
            detail = (
                "not deleted: Claude Code settings recovery failed; refusing hard purge "
                "until recovery state is repaired"
            )
        elif (
            harness_list_failed or harness_revert_failed or harness_state["has_preserved"]
        ) and _harness_problem_stops(op, harness_state):
            outcome = _OUTCOME_SKIP
            if op.run is _stop_proxy:
                detail = (
                    "skipped: preserved or failed harness client files may still route to "
                    "the proxy; leaving proxy running so clients stay reachable"
                )
            elif harness_list_failed or harness_revert_failed:
                detail = (
                    "skipped: harness --default on revert failed or manifests are unreadable; "
                    "refusing to modify client files until recovery state is repaired"
                )
            else:
                detail = (
                    "skipped: harness --default on revert preserved modified client file(s); "
                    "leaving client configs untouched for manual review"
                )
        elif (harness_list_failed or harness_revert_failed) and op.phase == "check":
            outcome = _OUTCOME_SKIP
            detail = (
                "skipped: proxy was left running because harness revert or manifest listing failed"
            )
        elif harness_state["has_preserved"] and op.phase == "check":
            pid_outcome, _pid_detail = _check_recorded_proxy_alive()
            if pid_outcome == _OUTCOME_FAIL:
                proxy_runs = True
                if "could not read" in _pid_detail:
                    proxy_skip_detail = "not deleted: recorded proxy PID file could not be verified"
                outcome = _OUTCOME_SKIP
                detail = (
                    f"skipped: {_pid_detail}; skipping hard data purge while proxy state is active "
                    "or unreadable"
                )
            else:
                chk_outcome, chk_detail = op.run()
                if chk_outcome == _OUTCOME_FAIL:
                    proxy_runs = True
                    outcome = _OUTCOME_SKIP
                    detail = (
                        "skipped: proxy was left running because preserved client files may still "
                        "route to it; skipping hard data purge while the proxy runs"
                    )
                else:
                    outcome, detail = chk_outcome, chk_detail
        elif (harness_list_failed or harness_revert_failed) and op.phase == "hard":
            outcome = _OUTCOME_SKIP
            detail = (
                "not deleted: harness --default on manifest listing or revert failed; "
                "refusing hard purge until recovery state is repaired"
            )
        elif op.phase == "hard" and _protected_harness_path(op.target_path, home, harness_state):
            outcome, detail = _OUTCOME_SKIP, _KEEP_RECOVERY
        elif op.phase == "hard" and (
            reason := _reason_to_keep(op.target_path, harness_state.get("client_files", ()), home)
        ):
            outcome, detail = _OUTCOME_SKIP, reason
        elif op.run is _unroute_settings:
            token = _PLANNED_CLAUDE_EVIDENCE.set(harness_state.get("claude_evidence") or None)
            try:
                outcome, detail = op.run()
            finally:
                _PLANNED_CLAUDE_EVIDENCE.reset(token)
        elif output_json and op.prints:
            outcome, detail, report = _silenced(op.run)
        else:
            outcome, detail = op.run()
        if op.run in (_stop_proxy, _check_no_proxy) and outcome == _OUTCOME_FAIL:
            proxy_runs = True
        if op.run is _unroute_settings and outcome == _OUTCOME_FAIL:
            claude_recovery_failed = True
        if op.harness_op and outcome == _OUTCOME_FAIL:
            harness_revert_failed = True
            if op.describe == "List applied harness --default on manifests":
                harness_list_failed = True
        elif outcome == _OUTCOME_INCOMPLETE:
            # Preserve the existing receipt format and distinguish this from an I/O
            # failure above so the existing protected-target checks still run.
            outcome = _OUTCOME_FAIL
        receipt.record(op, outcome, detail, report)

    # ── Package removal LAST (after all home purging) ───────────────────────
    if package:
        if harness_state.get("stopped"):
            detail = "you stopped the uninstall; run it again to finish"
            _record_package(receipt, package.text or _STAYS, _OUTCOME_SKIP, detail)
        elif claude_recovery_failed:
            detail = "Claude Code settings recovery failed. Keeping TokenPak installed for retry."
            _record_package(receipt, package.text or _STAYS, _OUTCOME_SKIP, detail)
        elif harness_revert_failed or harness_state["has_preserved"]:
            _record_package(receipt, package.text or _STAYS, _OUTCOME_SKIP, _KEEP_PACKAGE)
        elif proxy_runs:
            detail = "the proxy still runs; stop it, then run uninstall again"
            _record_package(receipt, package.text or _STAYS, _OUTCOME_SKIP, detail)
        elif package.problem:
            _record_package(receipt, _STAYS, _OUTCOME_FAIL, _run_it_yourself(package))
        elif yes or _confirm_package(package):
            _remove_package(receipt, package)
        else:
            detail = f"skipped. {package.first}Run `{package.text}` to finish."
            _record_package(receipt, package.text, _OUTCOME_SKIP, detail)

    return _finish(receipt, output_json, dry=False)


def _silenced(fn: Callable[[], "tuple[str, str]"]) -> "tuple[str, str, list[str]]":
    """Run *fn* without its output, which keeps ``--json`` clean, and return its lines too.

    The receipt has each of them, so it says as much as the text report. The files that stay
    are also in the detail, and errors go to stderr. What the step itself writes to stderr goes
    there too: a step that stops early says the reason only there.
    """
    import io

    buf, said, errors = io.StringIO(), io.StringIO(), sys.stderr

    class Both(io.StringIO):
        def write(self, text: str) -> int:
            print(text, end="", file=errors)
            said.write(text)
            return buf.write(text)

    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(Both()):
        outcome, detail = fn()
    report = [line.strip() for line in buf.getvalue().split("\n") if line.strip()]
    for line in report:
        if line.startswith("[!!]") and line not in map(str.strip, said.getvalue().split("\n")):
            print(line, file=sys.stderr)
        elif line.startswith("[--] left "):
            detail += "\n" + line.removeprefix("[--] ")
    return outcome, detail, report


def _finish(receipt: Receipt, output_json: bool, *, dry: bool) -> int:
    if output_json:
        print(json.dumps(receipt.to_json(), indent=2))
    else:
        _print_receipt(receipt)
    return 1 if receipt.errors else 0


def _emit_error(msg: str, output_json: bool) -> None:
    if output_json:
        print(json.dumps({"error": msg}), file=sys.stderr)
    else:
        print(_c(f"uninstall: {msg}", _RED), file=sys.stderr)


__all__ = ["run_uninstall"]

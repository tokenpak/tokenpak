# SPDX-License-Identifier: Apache-2.0
"""Reverse ``tokenpak codex --install-only``.

Removes everything the installer wrote, but leaves user-owned data
(journal.db, budget.db, capsules/) alone — those are the user's own
session history, not installation artifacts.

Idempotent: running twice is safe.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING as _TYPE_CHECKING
from typing import Callable as _Callable
from typing import cast as _cast

from tokenpak import _paths
from tokenpak._codex_hook_cmd import SUPPORTED_TOKENPAK_BASH_HOOK_SCRIPTS as _BASH_HOOK_SCRIPTS
from tokenpak.core import managed_sections as _managed_sections
from tokenpak.core._verified_json import rewrite_problem as _rewrite_problem
from tokenpak.core.runtime import _launch_lease

from . import _files, _private_homes
from . import agents_md as _agents_md
from . import hooks as _hooks
from .hooks import TOKENPAK_HOOK_MARKER as TOKENPAK_HOOK_MARKER
from .mcp_config import _MCP_NOT_CHECKED as _MCP_NOT_CHECKED
from .mcp_config import (
    MCP_STATUS_ABSENT as _MCP_STATUS_ABSENT,
)
from .mcp_config import (
    MCP_STATUS_FAILED as _MCP_STATUS_FAILED,
)
from .mcp_config import (
    MCP_STATUS_REMOVED as _MCP_STATUS_REMOVED,
)
from .mcp_config import (
    MCP_STATUS_UNAVAILABLE as _MCP_STATUS_UNAVAILABLE,
)
from .mcp_config import SERVER_NAME, _config_has_mcp_entry
from .mcp_config import _unregister as mcp_unregister
from .mcp_config import _unregister_status as _mcp_unregister_status
from .rates_snapshot import default_snapshot_path
from .skills_installer import _clean_skills_config, _left_in_config, uninstall_skills

if _TYPE_CHECKING:
    from .session_home import SessionPaths


def _selected_codex_home() -> Path:
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def remove_mcp() -> bool:
    """Remove the MCP registration from Codex. Returns True if gone."""
    return _remove_mcp()


def _remove_mcp(codex_home: Path | None = None) -> bool:
    """Remove MCP registration from one internally selected Codex home."""
    return mcp_unregister(codex_home)


def _remove_mcp_status(codex_home: Path | None = None) -> str:
    """Return explicit MCP removal status for one internally selected Codex home."""
    return _mcp_unregister_status(codex_home)


def _mcp_entry_can_stay(home: Path) -> bool:
    """Whether the registration is still in *home*, or nobody can say that it is not."""
    there = _config_has_mcp_entry(home)
    try:
        return _has(_OWN_SERVER, home / "config.toml") if there is None else there
    except OSError:
        return True


#: What TokenPak writes, for a file that no program can read: the header of its table, and the
#: module or the script in the command of its hooks. A backslash is there as two.
_OWN_SERVER = re.compile(
    rb"^[^\w#\n]*\[ *mcp_servers *\. *([\"']?)%s\1 *[].]" % SERVER_NAME.encode(), re.M
)
_OWN_HOOK = re.compile(
    rb"tokenpak[.\\/]+companion[.\\/]+codex[.\\/]+"
    rb"(hook_runner|%s)\b" % "|".join(map(re.escape, _BASH_HOOK_SCRIPTS)).encode(),
    re.I,
)


def _has(own: re.Pattern[bytes], path: Path) -> bool:
    """Whether *own* is in the file. Without the zeros, this also finds it in UTF-16."""
    return bool(own.search(_files.read_bytes(path).replace(b"\0", b"")))


def clean_hooks_json(path: Path | None = None) -> "tuple[bool, str]":
    """Strip tokenpak entries from hooks.json. All other hooks stay at their place.

    Returns (changed, detail).
    """
    path = path or (_selected_codex_home() / "hooks.json")
    if not path.exists():
        return False, "hooks.json absent"
    try:
        text = _hooks._decode(_files.read_bytes(path))
        loaded: object = json.loads(text.removeprefix("\ufeff"))
    except ValueError as exc:
        if _has(_OWN_HOOK, path):
            raise ValueError(
                f"invalid JSON, leaving alone: {exc}. {path} still has TokenPak hooks. Remove "
                "them by hand, or repair the file and uninstall again"
            ) from exc
        return False, f"invalid JSON, leaving alone: {exc}"
    # Python reads only the last one of two equal names. Our hooks can be in the other one.
    if (problem := _rewrite_problem(text)) and _has(_OWN_HOOK, path):
        raise ValueError(f"{path} stays as it is, with the TokenPak hooks: {problem}")
    if not isinstance(loaded, dict):
        return False, "hooks.json root is not an object"
    data = _cast(dict[str, object], loaded)

    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False, "no dict-shaped hooks to clean"

    mixed = _hooks._mixed_ownership_handlers(data)
    cleaned = _hooks._without_own_hooks(data)
    mixed_note = ""
    if mixed:
        mixed_note = (
            f" (preserved {len(mixed)} mixed-ownership hook(s) untouched because both "
            "`command` and `commandWindows` are set; edit manually so hooks.json stays "
            "valid for Codex)"
        )

    if cleaned == data:
        if mixed:
            return False, f"manual cleanup required for {path}{mixed_note}"
        return False, "no tokenpak entries to remove"

    if problem:
        raise ValueError(f"{path} stays as it is, with the TokenPak hooks: {problem}")
    if cleaned == {"hooks": {}} and not path.is_symlink():
        path.unlink()
        return True, f"deleted {path} (no other hooks remained)"

    _files.write_text(path, json.dumps(cleaned, indent=2) + "\n", keep_mark=False)
    return True, f"stripped tokenpak entries from {path}{mixed_note}"


def _has_own_hook(part: object) -> bool:
    """Whether a hook of TokenPak is anywhere in this part of the file."""
    if isinstance(part, dict):
        return _hooks._is_pure_tokenpak_handler(part) or any(map(_has_own_hook, part.values()))
    return isinstance(part, list) and any(map(_has_own_hook, part))


def _clean_hooks(path: Path) -> "tuple[bool, str]":
    """:func:`clean_hooks_json`, and an error if a hook stays at a place where none belongs."""
    changed, detail = clean_hooks_json(path)
    # If a file with such a text is no valid JSON, there was an error before.
    if path.exists() and _has(_OWN_HOOK, path):
        text = _hooks._decode(_files.read_bytes(path)).removeprefix("\ufeff")
        if _has_own_hook(json.loads(text)):
            raise ValueError(
                f"{path} still has a TokenPak hook at a place where Codex expects none. Remove it "
                f"by hand ({detail})"
            )
    return changed, detail


def clean_agents_md(path: Path | None = None) -> "tuple[bool, str]":
    """Remove the lines that TokenPak wrote from AGENTS.md. All others stay as they are.

    A section that the user changed stays too: nobody can tell whose lines it has.
    """
    path = path or (_selected_codex_home() / "AGENTS.md")
    if not path.exists():
        return False, "AGENTS.md absent"

    existing = _agents_md._read(path)
    remaining = _agents_md._without_section(existing)
    if remaining == existing:
        if _agents_md._has_section(_agents_md._split(existing)[1]):
            return False, f"kept the TokenPak section of {path}: it has changes that are not ours"
        return False, "no TokenPak section to remove"
    if not remaining.removeprefix("\ufeff").strip() and not path.is_symlink():
        path.unlink()
        return True, f"deleted {path} (only tokenpak section inside)"

    _agents_md._write(path, remaining)
    return True, f"removed tokenpak section from {path}"


def _clean_guidance(path: Path) -> "tuple[bool, str]":
    """:func:`clean_agents_md`, and an error if the section of ``--default on`` stays."""
    changed, detail = clean_agents_md(path)
    if path.exists():
        text = _agents_md._read(path).removeprefix("\ufeff")
        note = _agents_md._sentence_note(path, text)
        lines = text.splitlines(keepends=True)
        scan = _managed_sections.scan_managed_sections(lines)
        if scan.blocks or scan.stray_markers:
            raise RuntimeError(
                f"the marked TokenPak section is still in {path}. Run `tokenpak integrate codex "
                "--default off`. If the section stays, remove it by hand"
                + (f" ({detail})" if changed or _agents_md._has_section(text.split("\n")) else "")
                + note
            )
        detail += note
    return changed, detail


def _launcher_beside(home: Path) -> int | None:
    """The process of another running launch that uses *home* without ``codex.pid``.

    Its Codex can use the hooks of an older install in *home*, and reads them again.
    """
    from tokenpak.companion.config import journal_read_dirs

    from .session_home import _is_own_session

    places = {default_snapshot_path().parent, *(d / "run" for d in journal_read_dirs())}
    launchers = _launch_lease.codex_launchers(places, home)
    return next((pid for pid in launchers if not _is_own_session(pid)), None)


def clean_rates_snapshot() -> "tuple[bool, str]":
    # Uninstall must clean every home the snapshot could live in, not only
    # the canonical one — otherwise a pre-migration install keeps its copy.
    from tokenpak.companion.config import journal_read_dirs

    removed: list[str] = []
    candidates = [default_snapshot_path()] + [
        d / "run" / "model_rates.tsv" for d in journal_read_dirs()
    ]
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.exists():
            candidate.unlink()
            removed.append(key)
    if removed:
        return True, "removed " + ", ".join(removed)
    return False, "rates snapshot absent"


def _clean_selected_skills_config(path: Path) -> "tuple[bool, str]":
    """Remove TokenPak skill references from one selected config."""
    changed = _clean_skills_config(path)
    left = _left_in_config(path)
    detail = f"\nleft in {path}, because you or Codex changed it: {', '.join(left)}" if left else ""
    if _hooks._has_unstable_setting(path):
        detail += (
            f"\nleft `{_hooks._UNSTABLE_SETTING}` in {path}: you can have set it too. It only "
            "stops a message of Codex. If you do not need it, delete the line yourself"
        )
    if changed:
        return True, f"removed TokenPak skill references from {path}{detail}"
    return False, f"no unchanged TokenPak skill references in {path}{detail}"


def _global_skill_removal_is_safe(paths: "SessionPaths") -> "tuple[bool, str]":
    """Allow implicit removal only when a shared home has no managed peers."""
    if paths.mode != "shared":
        return False, "selected isolated/workspace home does not own global skills"

    from .session_home import _tokenpak_home

    # Each TokenPak folder that is still read can have a private home that uses the skills.
    active = _tokenpak_home()
    checked: set[str] = set()
    for folder in (active, *_paths.read_candidates()):
        if (real := os.path.realpath(folder)) in checked:
            continue
        checked.add(real)
        try:
            (folder / "companion" / "codex").lstat()
        except FileNotFoundError:
            if folder != active:  # An old folder often has wider rights. It has no homes.
                continue
        except OSError:
            pass  # The check below says why.
        safe, reason = _has_no_managed_homes(folder)
        if not safe:
            return False, reason
    return True, "no other managed Codex homes"


def _has_no_managed_homes(tokenpak_home: Path) -> "tuple[bool, str]":
    """Whether it is certain that one TokenPak folder has no private Codex home."""
    from .session_home import _RETENTION_GUARD_NAME, _RETENTION_RECEIPT_NAME, _mode_is

    getuid = getattr(os, "geteuid", None)
    owner_uid = getuid() if getuid is not None else None
    chain = (
        (tokenpak_home, {0o700}),
        (tokenpak_home / "companion", {0o700, 0o775}),
        (tokenpak_home / "companion" / "codex", {0o700}),
    )
    for directory, modes in chain:
        try:
            info = directory.lstat()
        except FileNotFoundError:
            return True, "no other managed Codex homes"
        except OSError:
            return False, f"cannot safely inspect managed homes at {directory}"
        if (
            not stat.S_ISDIR(info.st_mode)
            or not any(_mode_is(info.st_mode, mode) for mode in modes)
            or (owner_uid is not None and info.st_uid != owner_uid)
        ):
            return False, f"managed-home boundary is unsafe at {directory}"
    ignored = {_RETENTION_GUARD_NAME, _RETENTION_RECEIPT_NAME}
    for namespace in ("sessions", "workspaces"):
        root = tokenpak_home / "companion" / "codex" / namespace
        try:
            info = root.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False, f"cannot safely inspect managed homes at {root}"
        if (
            not stat.S_ISDIR(info.st_mode)
            or not _mode_is(info.st_mode, 0o700)
            or (owner_uid is not None and info.st_uid != owner_uid)
        ):
            return False, f"managed-home namespace is unsafe at {root}"
        try:
            with os.scandir(root) as entries:
                if any(entry.name not in ignored for entry in entries):
                    return False, f"global skills are referenced by another {namespace} home"
        except OSError:
            return False, f"cannot safely inspect managed homes at {root}"
    return True, "no other managed Codex homes"


def _run_selected(
    *,
    paths: "SessionPaths | None" = None,
    codex_home: Path | None = None,
    session_mode: str | None = None,
    workspace_dir: Path | None = None,
    remove_global_skills: bool | None = None,
) -> int | None:
    """Return None if local cleanup finished but MCP could not be checked."""
    if paths is None:
        from .session_home import InvalidSessionMode, current_paths, select_paths

        try:
            if codex_home is not None:
                paths = select_paths(
                    session_mode,
                    workspace_dir=workspace_dir,
                    selected_home=codex_home,
                )
            else:
                paths = current_paths(session_mode, workspace_dir=workspace_dir)
        except (InvalidSessionMode, ValueError) as exc:
            print(f"tokenpak codex uninstall: {exc}", file=sys.stderr)
            return 2

    from . import state_lock
    from .session_home import HomeInUseError, SessionLease, _is_home_of_one_session

    status = state_lock.probe(paths.home)
    if status.locked:
        print(state_lock.remediation_hint(status), file=sys.stderr)
        return 1

    lease: SessionLease | None = None
    if paths.home.exists():
        try:
            lease = SessionLease.acquire(
                paths, session_id=_launch_lease.UNINSTALL, join_unknown=False
            )
            # Look only now. A launch writes its note first and then looks for this lease,
            # so one of the two always sees the other.
            if (pid := _launcher_beside(paths.home)) is not None:
                raise HomeInUseError(f"{paths.home} is already claimed by PID {pid}")
        except (OSError, RuntimeError, HomeInUseError) as exc:
            if lease is not None:
                lease.release()
            print(
                f"tokenpak codex uninstall: selected home is active or unsafe: {exc}",
                file=sys.stderr,
            )
            return 1
        # Native Codex does not participate in the lifecycle lease.  Sample
        # attachments once more after acquiring it and immediately before any
        # uninstall mutation to narrow the probe-to-cleanup race.
        status = state_lock.probe(paths.home)
        if status.locked:
            lease.release()
            print(state_lock.remediation_hint(status), file=sys.stderr)
            return 1

    errors: list[str] = []
    mcp_status = _MCP_STATUS_UNAVAILABLE

    print("tokenpak codex uninstall:")
    for label, value in paths.report_rows():
        print(f"  {label}: {value}")
    print()

    try:
        for path in (paths.hooks, paths.agents, paths.config):
            try:
                for deleted, detail in _files.report(path):
                    print(f"  [{'ok' if deleted else '--'}] {detail}")
            except Exception as exc:
                errors.append(f"copies of {path.name}: {exc}")
                print(f"  [!!] copies of {path.name}: {exc}")
        for copy in sorted(paths.home.glob("hooks.json.invalid*")):
            print(f"  [--] left {copy}: your hooks.json from before an install repaired it")

        try:
            mcp_status = _remove_mcp_status(paths.home)
            if mcp_status == _MCP_STATUS_REMOVED:
                print(f"  [ok] MCP registration: removed {SERVER_NAME}")
            elif mcp_status == _MCP_STATUS_ABSENT:
                print(f"  [—] MCP registration: absent ({SERVER_NAME})")
            elif mcp_status == _MCP_STATUS_FAILED:
                errors.append("MCP removal failed")
                print(f"  [!!] MCP registration: removal failed ({SERVER_NAME})")
            elif _mcp_entry_can_stay(paths.home):
                errors.append("MCP registration")
                print(
                    f"  [!!] MCP registration: not checked. Remove {SERVER_NAME} from "
                    f"{paths.config} by hand, or uninstall again when Codex works"
                )
            else:
                print(f"  [?] MCP registration: not checked ({SERVER_NAME})")
        except Exception:
            mcp_status = _MCP_STATUS_FAILED
            errors.append("MCP unregister")
            print("  [!!] MCP registration: unexpected error")

        cleaners: list[tuple[str, _Callable[[], tuple[bool, str]]]] = [
            ("hooks.json", lambda: _clean_hooks(paths.hooks)),
            ("AGENTS.md", lambda: _clean_guidance(paths.agents)),
        ]
        # CODEX_HOME can also name a home that TokenPak made.
        if paths.mode != "shared" or _is_home_of_one_session(paths.home):
            cleaners.append(("skills config", lambda: _clean_selected_skills_config(paths.config)))
        cleaners.append(("rates snapshot", clean_rates_snapshot))
        for label, fn in cleaners:
            try:
                changed, detail = fn()
                tag = "ok" if changed else "—"
            except Exception as exc:
                errors.append(f"{label}: {exc}")
                tag, detail = "!!", str(exc)
            detail, *left = detail.split("\n")
            print(f"  [{tag}] {label}: {detail}")
            for line in left:
                print(f"  [--] {line}")

        removal_reason = "explicit top-level uninstall"
        if remove_global_skills is None:
            remove_global_skills, removal_reason = _global_skill_removal_is_safe(paths)
        if remove_global_skills:
            try:
                removed = uninstall_skills()
                detail = f"removed {len(removed)}" if removed else "nothing to remove"
                tag = "ok" if removed else "—"
                print(f"  [{tag}] global skills: {detail}")
            except Exception as exc:
                errors.append(f"global skills: {exc}")
                print(f"  [!!] global skills: {exc}")
        else:
            print(
                f"  [—] global skills: retained ({removal_reason}; "
                "top-level tokenpak uninstall removes them explicitly)"
            )
    finally:
        if lease is not None:
            lease.release()

    print()
    print("journal.db + budget.db retained (user data)")
    if errors:
        print(f"{len(errors)} errors during uninstall", file=sys.stderr)
        return 1
    if mcp_status in (_MCP_STATUS_REMOVED, _MCP_STATUS_ABSENT):
        return 0
    return None


def run() -> int:
    """Execute uninstall and print a report. Returns 0 only when all steps are confirmed."""
    if refusal := _private_homes.refusal():
        print(f"tokenpak codex uninstall: {refusal}", file=sys.stderr)
        return 2
    result = _run_selected()
    return 1 if result is None else result


def _run_global() -> int | None:
    """Reverse the global install as part of top-level TokenPak uninstall."""
    return _run_selected(remove_global_skills=True)


def _home_of_this_terminal() -> Path | None:
    """The home that :func:`_run_global` cleans, or None if it cannot tell which one."""
    from .session_home import current_paths

    try:
        return current_paths().home
    except (OSError, ValueError):
        return None


def _run_home(home: Path) -> int | None:
    """Remove our entries from one more *home*, which top-level uninstall can keep."""
    return _run_selected(codex_home=home, session_mode="shared", remove_global_skills=False)


def main(argv: list[str] | None = None) -> int:
    return run()


if __name__ == "__main__":
    raise SystemExit(main())

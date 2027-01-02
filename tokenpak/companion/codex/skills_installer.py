# SPDX-License-Identifier: Apache-2.0
"""Install TokenPak skills into the Codex skills directory.

Skills are copied from the bundled ``skills/`` directory to the user
skill-discovery path Codex actually scans: ``$HOME/.agents/skills``
(spec: https://developers.openai.com/docs/guides/tools-skills). The set
of skills is discovered at runtime by globbing for ``SKILL.md`` — no
hardcoded enumeration (see ``feedback_always_dynamic.md``).  Uninstall
sweeps both the canonical path AND the pre-L3 legacy ``~/.codex/skills``
location so users upgrading from earlier installs don't leave orphans.

Install is hardened against concurrent launcher starts (two ``tokenpak
codex`` invocations racing on the same target directory): the operation
is serialized with a TokenPak-owned interprocess lock, each skill is
staged in full inside a unique temp sibling and then published with fast
renames — so a reader (Codex scanning the directory) never sees a
half-copied skill and only ever sees an installed skill absent for the
span of a single rename.

The prior copy of a replaced skill is retained as a timestamped generation
rather than deleted the instant it is superseded: ``os.replace`` only
rebinds a name, so a reader that opened the old directory before the swap
still holds that inode, and deleting it immediately would empty the inode
mid-``readdir``.  Retired generations and stale stage/backup leftovers from
a crashed prior install are reclaimed on a later launch once older than
:data:`_RECLAIM_MIN_AGE_S` — past any live enumeration — so cleanup never
races a reader and old generations are never retained indefinitely.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import warnings
from collections.abc import Collection, Iterator
from pathlib import Path
from typing import Callable, cast

from tokenpak.core import _parts
from tokenpak.core import managed_sections as _managed_sections
from tokenpak.core.atomic_config_io import atomic_write_bytes
from tokenpak.core.runtime._storage_safety import is_link as _is_link

from . import _files

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 backport
    import tomli as tomllib  # type: ignore[no-redef]  # as in session_home.py

_BUNDLED_SKILLS = Path(__file__).parent / "skills"

# Tests may override these, but normal defaults are resolved at call time so a
# changed HOME cannot leak an import-time path into another launcher session.
_DEFAULT_TARGET: Path | None = None
_LEGACY_TARGET: Path | None = None

# The skill payloads live at the documented user discovery root, while every
# selected CODEX_HOME gets explicit references in its own config.toml.
_SKILLS_CONFIG_BEGIN = "# >>> tokenpak managed skills >>>"
_SKILLS_CONFIG_END = "# <<< tokenpak managed skills <<<"

# A marker line. With other text after it, it is a comment of the user.
_MARKER = re.compile(
    f"({re.escape(_SKILLS_CONFIG_BEGIN)}|{re.escape(_SKILLS_CONFIG_END)})[ \\t]*(?:\\r?\\n|\\Z)"
)
# An entry with only the lines that each version writes. An editor can have removed one.
_OWN_ENTRY = re.compile(
    r"^\[\[skills\.config\]\](?:\r?\n|\Z)"
    r"(?:path = (\".*\")(?:\r?\n|\Z))?(?:enabled = true(?:\r?\n|\Z))?",
    re.MULTILINE,
)
# Then only blank lines and comments, up to another table or the end of the file.
_END_OF_ENTRY = re.compile(
    r"(?:\s|#[^\n]*\n)*(?:(?:#[^\n]*)?\Z|\[(?!\[?\s*skills\s*\.\s*config\s*\.))"
)

# Transient dirs created during an atomic publish. Hidden + prefixed so
# they are never mistaken for a skill (which must be a directory holding
# ``SKILL.md``) and are cheap to identify and sweep on the next install.
_STAGE_PREFIX = ".tokenpak-stage-"
_BACKUP_PREFIX = ".tokenpak-backup-"
# Suffix for the sentinel whose whole-file advisory lock serializes
# concurrent installs. The sentinel lives in the target's PARENT (named
# ``.<target>.tokenpak-install.lock``) so the skills directory Codex
# scans stays free of TokenPak bookkeeping and an uninstall leaves it
# genuinely empty.
_LOCK_SUFFIX = ".tokenpak-install.lock"
_THREAD_LOCK = threading.RLock()

# Minimum age (seconds) before a superseded skill generation or a leftover
# stage/backup dir is reclaimed. A directory enumeration (``opendir`` +
# ``readdir``) completes well within this window, so anything older than it
# cannot still be held by a live reader — reclaiming it can never empty a
# directory out from under an in-flight ``os.listdir``. Kept as a module
# attribute so tests can force immediate reclamation (set to 0).
_RECLAIM_MIN_AGE_S = 5.0

# Exact SKILL.md payloads shipped immediately before ownership-aware upgrades.
# A pre-record install had no manifest, so content identity is the only safe
# evidence that a same-name directory is an unmodified TokenPak copy. Append a
# digest when a shipped body changes; never infer ownership from the name/path.
_KNOWN_SHIPPED_SKILL_MD_SHA256: dict[str, frozenset[str]] = {
    "tokenpak-budget-aware-implementation": frozenset(
        {"f7c0eb1e1341cd60f99035f08ded8d3323e2a8bd8687e025b6dfd864b63bae5a"}
    ),
    "tokenpak-large-refactor-mode": frozenset(
        {
            "1be837f78a802c5185efd3f68804904836a34a39e00a8356e78cf0a5b2e0bf4f",
            "8bed320ff9c21c2aaaeadf4b87eaefd83cb5d19d502aba91277cbe72b356a4b8",
        }
    ),
    "tokenpak-load-memory": frozenset(
        {"a2b97424bc25ffd77551685db2d1cee5afda40df252725db405ac5eb764d9f75"}
    ),
    "tokenpak-retrospective": frozenset(
        {"3d49bb508e3a74bd2937cc9a1540a18dfb9859819d7fe07dd3ff055f26446507"}
    ),
    "tokenpak-start-session": frozenset(
        {"1d2671a22fd111c296b092fb97779ed9e2ffb6bebabbd18d810d18fcdc8c844a"}
    ),
}


def _tree_digest(path: Path) -> str | None:
    """Return a deterministic digest for a regular-file tree.

    Symlinks and non-file entries fail closed because following them could make
    a user-owned target look like package-owned content.
    """
    if not path.is_dir() or path.is_symlink():
        return None
    digest = hashlib.sha256()
    try:
        entries = sorted(path.rglob("*"), key=lambda item: item.relative_to(path).as_posix())
        if any(
            entry.is_symlink() or (not entry.is_dir() and not entry.is_file()) for entry in entries
        ):
            return None
        for entry in entries:
            relative = entry.relative_to(path).as_posix().encode("utf-8")
            digest.update(b"d" if entry.is_dir() else b"f")
            digest.update(relative)
            digest.update(b"\0")
            if entry.is_file():
                digest.update(entry.read_bytes())
                digest.update(b"\0")
    except OSError:
        return None
    return digest.hexdigest()


def _is_known_shipped_copy(path: Path, name: str) -> bool:
    """True only for an exact current or recorded TokenPak skill tree."""
    if path.is_symlink():
        return False
    source = _BUNDLED_SKILLS / name
    installed_digest = _tree_digest(path)
    source_digest = _tree_digest(source)
    if installed_digest is not None and installed_digest == source_digest:
        return True

    # The recorded pre-upgrade bodies contained exactly one regular file.
    try:
        entries = list(path.iterdir())
        skill_file = path / "SKILL.md"
        if (
            len(entries) == 1
            and entries[0] == skill_file
            and skill_file.is_file()
            and not skill_file.is_symlink()
        ):
            body_digest = hashlib.sha256(skill_file.read_bytes()).hexdigest()
            return body_digest in _KNOWN_SHIPPED_SKILL_MD_SHA256.get(name, ())
    except OSError:
        return False
    return False


def _is_empty_folder(path: Path) -> bool:
    try:
        return path.is_dir() and not _is_link(path) and not any(path.iterdir())
    except OSError:
        return False


def _report_conflict(action: str, path: Path) -> None:
    warnings.warn(
        f"TokenPak {action} skipped customized or unknown skill copy: {path}",
        RuntimeWarning,
        stacklevel=3,
    )


def _same_location(left: Path, right: Path) -> bool:
    """Return whether two roots resolve to the same filesystem location."""
    try:
        return left.samefile(right)
    except OSError:
        return left.resolve(strict=False) == right.resolve(strict=False)


def _report_reconciliation_blocked(legacy: Path, canonical: Path) -> None:
    warnings.warn(
        "TokenPak legacy reconciliation preserved managed copy "
        f"{legacy}: canonical destination is customized or unknown: {canonical}",
        RuntimeWarning,
        stacklevel=3,
    )


def _default_skills_root() -> Path:
    """Return Codex's canonical user-scope skills root."""
    return _DEFAULT_TARGET or (Path.home() / ".agents" / "skills")


def _legacy_skills_root() -> Path:
    """Return the pre-L3 path used only for cleanup and diagnostics."""
    return _LEGACY_TARGET or (Path.home() / ".codex" / "skills")


def bundled_skill_names() -> list[str]:
    """Return the names of all skills shipped with this package.

    A directory under :data:`_BUNDLED_SKILLS` counts as a skill only if
    it contains a ``SKILL.md`` file.
    """
    if not _BUNDLED_SKILLS.exists():
        return []
    return sorted(
        p.name for p in _BUNDLED_SKILLS.iterdir() if p.is_dir() and (p / "SKILL.md").exists()
    )


@contextlib.contextmanager
def _install_lock(target: Path) -> Iterator[None]:
    """Serialize concurrent :func:`install_skills` calls across processes.

    Takes an advisory whole-file lock on a sentinel under ``target`` so
    two launcher starts publishing into the same directory cannot
    interleave their rename swaps and clobber each other.  The lock is
    released when the descriptor closes — including on process death — so
    a crashed installer never wedges the next launch.  On platforms
    without ``fcntl``/``msvcrt`` the guard degrades to a no-op: a single
    installer is still correct; only the cross-process race protection is
    lost, which is acceptable for a best-effort provisioning step.
    """
    lock_path = target.parent / f".{target.name}{_LOCK_SUFFIX}"
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    release: Callable[[], None] | None = None
    try:
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)

            def release() -> None:  # noqa: E306 - local release closure
                fcntl.flock(fd, fcntl.LOCK_UN)
        except ImportError:
            try:
                import msvcrt

                locking = cast(Callable[[int, int, int], None], getattr(msvcrt, "locking"))
                lock_blocking = cast(int, getattr(msvcrt, "LK_LOCK"))
                unlock = cast(int, getattr(msvcrt, "LK_UNLCK"))
                locking(fd, lock_blocking, 1)

                def release() -> None:  # noqa: E306 - local release closure
                    os.lseek(fd, 0, os.SEEK_SET)
                    locking(fd, unlock, 1)
            except (ImportError, OSError):
                release = None
        yield
    finally:
        if release is not None:
            with contextlib.suppress(Exception):
                release()
        with contextlib.suppress(OSError):
            os.close(fd)


def _sweep_stale_temp(target: Path) -> None:
    """Reclaim aged retired generations and crash-leftover stage/backup dirs.

    Sweeps both ``target`` and its parent (where publish stages and retires)
    for ``_STAGE_PREFIX`` / ``_BACKUP_PREFIX`` entries, removing only those
    older than :data:`_RECLAIM_MIN_AGE_S`.  Called while holding the install
    lock.

    The age gate is what makes reclamation safe under concurrent readers: a
    retired skill generation (a directory a reader may have opened just
    before it was superseded) is kept until no reader could still be
    mid-``readdir`` of it, then removed — so cleanup never empties an inode
    out from under an in-flight ``os.listdir``, and generations are not
    retained forever.  A too-young entry is left for a later launch.
    Best-effort: an entry that cannot be removed (or stat'd) is skipped
    rather than aborting a normal launch over a harmless leftover.
    """
    now = time.time()
    for root in (target, target.parent):
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not (entry.name.startswith(_STAGE_PREFIX) or entry.name.startswith(_BACKUP_PREFIX)):
                continue
            try:
                age = now - entry.stat().st_mtime
            except OSError:
                continue
            if age < _RECLAIM_MIN_AGE_S:
                continue  # possibly still observable by a live reader — keep it
            with contextlib.suppress(OSError):
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()


def _publish_skill(src: Path, dst: Path, target: Path) -> Path:
    """Stage ``src`` in a temp sibling and swap it into ``dst`` atomically.

    The caller holds the install lock.  ``src`` is copied in full into a
    uniquely-named staging directory before it is ever visible at
    ``dst`` (so a reader never observes a half-written skill); the staged
    copy is then renamed into place.  Any existing ``dst`` is moved aside
    first, so the only window in which ``dst`` is absent is between two
    rename syscalls.  On a failed swap the prior ``dst`` is restored so a
    launch never strands the user with a missing skill.

    A superseded ``dst`` is retired to a uniquely-named backup and left in
    place — NOT deleted here.  ``os.replace`` only rebinds the name, so a
    reader that opened the old ``dst`` before the swap still holds that
    inode; deleting it now would empty it mid-``readdir``.  The retired
    generation is reclaimed by a later launch's :func:`_sweep_stale_temp`
    once it is older than :data:`_RECLAIM_MIN_AGE_S`.
    """
    stage = Path(tempfile.mkdtemp(prefix=f"{_STAGE_PREFIX}{dst.name}-", dir=target.parent))
    # Retirement target for a superseded generation. Unique per publish
    # (reuse the stage's random suffix) so concurrent/repeated publishes
    # never collide on one backup path, and each ages out on its own.
    unique = stage.name.rsplit("-", 1)[-1]
    backup = target.parent / f"{_BACKUP_PREFIX}{dst.name}-{unique}"
    try:
        # Full copy into the staged sibling while it is invisible as dst.
        shutil.copytree(src, stage, dirs_exist_ok=True)
        moved_aside = False
        if dst.exists():
            os.replace(dst, backup)
            moved_aside = True
        try:
            os.replace(stage, dst)
        except OSError:
            # Swap failed — restore the prior skill if we moved it aside.
            if moved_aside:
                with contextlib.suppress(OSError):
                    os.replace(backup, dst)
            raise
        # The retired generation (``backup``) is deliberately left for a
        # later _sweep_stale_temp — see the docstring (reader-vs-delete race).
    finally:
        # Clean the stage dir if it was not consumed by the swap. The stage
        # is never observable under a skill name, so removing it now is safe.
        with contextlib.suppress(OSError):
            if stage.exists():
                shutil.rmtree(stage)
    return dst


def install_skills(target_dir: Path | None = None) -> list[Path]:
    """Copy bundled skills to the Codex skills directory, atomically.

    Existing skills are replaced only when their content exactly matches the
    current bundle or a recorded shipped generation. Same-name customized or
    unknown directories are preserved and reported. The publish is safe
    under concurrent launcher starts: the whole operation is serialized
    with an interprocess lock, and each skill is fully staged in a temp
    sibling then swapped into place — so a reader never observes a
    half-copied or long-missing skill.
    """
    target = target_dir or _default_skills_root()
    target.mkdir(parents=True, exist_ok=True)

    installed: list[Path] = []
    with _THREAD_LOCK:
        with _install_lock(target):
            _sweep_stale_temp(target)
            for name in bundled_skill_names():
                src = _BUNDLED_SKILLS / name
                dst = target / name
                if dst.exists() or dst.is_symlink():
                    if not _is_known_shipped_copy(dst, name):
                        _report_conflict("upgrade", dst)
                        continue
                    if _tree_digest(dst) == _tree_digest(src):
                        installed.append(dst)
                        continue
                installed.append(_publish_skill(src, dst, target))

            # Supported upgrades move demonstrably managed copies out of the
            # pre-discovery path after the canonical copies are ready. A
            # customized legacy copy remains in place with a visible conflict.
            # The launcher supplies the canonical root explicitly, while an
            # export to a separate directory must leave legacy installs alone.
            if target_dir is None or _same_location(target, _default_skills_root()):
                legacy = _legacy_skills_root()
                if not _same_location(legacy, target):
                    for name in bundled_skill_names():
                        old = legacy / name
                        if not (old.exists() or old.is_symlink()):
                            continue
                        if not _is_known_shipped_copy(old, name):
                            _report_conflict("legacy reconciliation", old)
                            continue
                        canonical = target / name
                        if not _is_known_shipped_copy(canonical, name):
                            _report_reconciliation_blocked(old, canonical)
                            continue
                        shutil.rmtree(old)
    return installed


def list_installed_skills(target_dir: Path | None = None) -> list[str]:
    """Return demonstrably managed bundled skills in the target dir."""
    target = target_dir or _default_skills_root()
    return [name for name in bundled_skill_names() if _is_known_shipped_copy(target / name, name)]


def uninstall_skills(target_dir: Path | None = None) -> list[str]:
    """Remove demonstrably managed TokenPak skills from the target dir(s).

    When ``target_dir`` is omitted, sweeps both the canonical
    ``~/.agents/skills`` path AND the pre-L3 legacy ``~/.codex/skills``
    location so users migrating off the old path are cleaned up in one pass.
    Same-name customized or unknown copies are preserved and reported. Returns
    the names that were actually removed (deduped, in bundled order).
    """
    if target_dir is not None:
        targets = [target_dir]
    else:
        targets = [_default_skills_root(), _legacy_skills_root()]

    removed: list[str] = []
    for name in bundled_skill_names():
        was_removed = False
        for target in targets:
            dst = target / name
            if dst.exists() or dst.is_symlink():
                if _is_known_shipped_copy(dst, name):
                    shutil.rmtree(dst)
                elif _is_empty_folder(dst):
                    dst.rmdir()  # An uninstall was stopped after it deleted the file.
                else:
                    _report_conflict("uninstall", dst)
                    continue
                was_removed = True
        if was_removed:
            removed.append(name)
    return removed


def _orphaned_legacy_skills() -> list[str]:
    """Return bundled-skill names still installed at the pre-L3 legacy path.

    Doctor surfaces these as a WARN so users can clean them up
    explicitly; we do not auto-migrate (a user may have customized a
    skill in place, and a silent overwrite would clobber the edit).

    Kept underscore-private: this is an internal doctor/uninstall helper,
    not part of the released public API surface recorded in
    ``_snapshots/public-api.json``.
    """
    legacy = _legacy_skills_root()
    return [name for name in bundled_skill_names() if (legacy / name).exists()]


def _own_paths(*roots: Path) -> set[str]:
    """Each path that a version of TokenPak wrote. A skill of a project can have the same name."""
    every = (_default_skills_root(), Path.home() / ".agents" / "skills", *roots)
    return {os.path.normcase(root / name) for root in every for name in bundled_skill_names()}


def _own_parts(content: str, own: set[str]) -> tuple[list[tuple[int, int]], int]:
    """The parts of *content* that TokenPak wrote, and which of them is the first entry.

    These are all marker lines and the unchanged entries between them. For an editor of TOML, a
    marker is only a comment: Codex puts a new table before the end marker, and drops a marker
    together with the table after it. So a marker can be missing, or be there again after
    somebody repaired the file, and all other text is of the user.
    """
    plain = _managed_sections.hide_toml_values(content)
    markers = list(_MARKER.finditer(plain))
    if not markers:
        return [], 0
    found = [(marker.start(), marker.end(), marker[1]) for marker in markers]
    # Without a marker at one side, our entries can be anywhere at that side.
    first = markers[0].start() if markers[0][1] == _SKILLS_CONFIG_BEGIN else 0
    last = markers[-1].start() if markers[-1][1] == _SKILLS_CONFIG_END else len(content)
    for entry in _OWN_ENTRY.finditer(plain, first, last):
        try:
            path = json.loads(entry[1] or "null")
        except ValueError:
            continue
        is_ours = path is None or isinstance(path, str) and os.path.normcase(path) in own
        if is_ours and _END_OF_ENTRY.match(plain, entry.end()):
            found.append((entry.start(), entry.end(), ""))

    parts: list[tuple[int, int]] = []
    place = -1
    for start, stop, marker in sorted(found):
        gap = content[parts[-1][1] if parts else 0 : start]
        line = next((mark for mark in ("\r\n", "\n") if gap.endswith(mark)), "")
        # The installer adds a line break before the block, and a blank line before an entry.
        blank = gap == line or (not parts and gap.removesuffix(line).endswith("\n"))
        if marker == _SKILLS_CONFIG_BEGIN or (blank and not marker):
            start -= len(line)
        if not marker and place < 0:
            place = len(parts)
        parts.append((start, stop))
    return parts, place if place >= 0 else len(parts)


def _with_skill_block(content: str, root: Path) -> str | None:
    """*content* with a new block for the skills in *root*, and all text of the user.

    A skill that another entry names gets no second one: the user can have turned it off.
    None if a setting of the user would get lost or change.
    """
    own = _own_paths(root)
    parts, index = _own_parts(content, own)
    try:
        entries, _ = _read_settings(_managed_sections.cut_parts(content, parts))
    except ValueError:
        entries = []
    newline = _managed_sections.newline_of(content)
    block = _render_skill_config(root, set(map(_path_of, entries))).replace("\n", newline)
    # A setting after the block would belong to its last entry. After an unchanged entry, and
    # at the end, there is none.
    replaces = index < len(parts) and "[[skills.config]]" in block
    place = parts[index][0] if replaces else len(content)
    before = _managed_sections.cut_parts(content[:place], [p for p in parts if p[0] < place])
    after = _managed_sections.cut_parts(
        content[place:], [(start - place, stop - place) for start, stop in parts if start >= place]
    )
    end = place  # Of the text before the block. The line break there can be of the user.
    for start, stop in reversed(parts):
        end = start if stop == end else end
    line_break = _managed_sections.first_break(content[end:]) or newline
    new = before + (line_break if before else "") + block + newline + after
    return new if _same_for_the_user(content, new, own) else None


def _without_skill_block(content: str) -> str:
    """*content* without the parts that TokenPak wrote.

    It raises ``ValueError`` if a setting of the user would get lost or change.
    """
    own = _own_paths()
    remaining = _managed_sections.cut_parts(content, _own_parts(content, own)[0])
    if not _same_for_the_user(content, remaining, own):
        raise ValueError(
            "without the TokenPak skills block, another setting would get lost or change. "
            f"Nothing was written. Remove the lines {_SKILLS_CONFIG_BEGIN!r} and "
            f"{_SKILLS_CONFIG_END!r}, and the TokenPak skills between them, by hand"
        )
    return remaining


def _same_for_the_user(old: str, new: str, own: set[str]) -> bool:
    """Whether Codex reads the same from *old* and *new*, apart from our unchanged entries."""

    def settings(content: str) -> str:
        entries, others = _read_settings(content)
        left = [
            entry
            for entry in entries
            if entry.keys() - {"path", "enabled"}
            or entry.get("enabled", True) is not True
            or ("path" in entry and _path_of(entry) not in own)
        ]
        return json.dumps([left, others], sort_keys=True, default=repr)

    try:
        before = settings(old)
    except ValueError:
        return True  # Codex cannot read it now, so nothing can get worse.
    try:
        return settings(new) == before
    except ValueError:
        return False


def _read_settings(content: str) -> tuple[list[dict[str, object]], dict[str, object]]:
    """The entries of ``[[skills.config]]``, and all other settings."""
    try:
        data = tomllib.loads(content.removeprefix("\ufeff"))
    except RecursionError as exc:
        raise ValueError("too many levels") from exc
    entries: list[dict[str, object]] = []
    if isinstance(skills := data.get("skills"), dict):
        found = skills.get("config")
        if isinstance(found, list) and all(isinstance(entry, dict) for entry in found):
            entries = skills.pop("config")
        if not skills:
            del data["skills"]
    return entries, data


def _path_of(entry: dict[str, object]) -> str:
    path = entry.get("path")
    return os.path.normcase(path) if isinstance(path, str) else ""


def _render_skill_config(skills_root: Path, without: Collection[str] = ()) -> str:
    lines = [_SKILLS_CONFIG_BEGIN]
    for name in bundled_skill_names():
        skill_dir = skills_root / name
        if os.path.normcase(skill_dir) in without or not _is_known_shipped_copy(skill_dir, name):
            continue
        lines.extend(
            (
                "[[skills.config]]",
                f"path = {json.dumps(str(skill_dir))}",
                "enabled = true",
                "",
            )
        )
    while lines[-1] == "":
        lines.pop()
    lines.append(_SKILLS_CONFIG_END)
    return "\n".join(lines)


def _read_config(path: Path) -> str:
    """The text of *path* with its line ends. Bytes that are not UTF-8 stay as they are."""
    return _files.read_bytes(path).decode("utf-8", "surrogateescape")


def _write_private(path: Path, content: str) -> None:
    """Replace one selected-home config atomically with private permissions."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(".tmp", _parts.prefix(path), path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content.encode("utf-8", "surrogateescape"))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def _configure_skills(
    config_path: Path,
    *,
    skills_root: Path | None = None,
) -> list[Path]:
    """Reference installed TokenPak skills from one selected CODEX_HOME.

    Only the unchanged entries of the ``[[skills.config]]`` block are owned. All other text
    is preserved byte-for-byte except for a separating newline, also between the markers.
    The referenced paths are skill directories containing ``SKILL.md``, as required by
    Codex's config schema.
    """
    _files.clear(config_path)
    root = skills_root or _default_skills_root()
    existing = _read_config(config_path) if config_path.exists() else ""
    content = _with_skill_block(existing, root)
    if content is None:
        print(
            f"tokenpak: {config_path} stays as it is, and the TokenPak skills in it can be old: "
            "with a new skills block, another setting in it would change",
            file=sys.stderr,
        )
        return []
    _write_private(config_path, content)
    return [root / name for name in list_installed_skills(root)]


def _configured_skill_paths(config_path: Path) -> list[Path]:
    """The skill directories that one config names."""
    if not config_path.exists():
        return []
    entries, _ = _read_settings(_read_config(config_path))
    return [Path(path) for entry in entries if isinstance(path := entry.get("path"), str)]


def _left_in_config(config_path: Path) -> list[str]:
    """What is still in the config after the cleanup, because somebody changed it."""
    if not config_path.exists():
        return []
    content = _managed_sections.hide_toml_values(_read_config(config_path))
    left = [
        f"the line {line.strip()!r}"
        for line in content.split("\n")
        if _SKILLS_CONFIG_BEGIN in line or _SKILLS_CONFIG_END in line
    ]
    # Codex writes a path in other quotes. To turn a skill off, it adds an entry for its file.
    same = os.path.normcase(content)
    for path in sorted(_own_paths()):
        texts = "|".join({re.escape(path), re.escape(os.path.normcase(json.dumps(path)[1:-1]))})
        if re.search(rf"(?:{texts})(?=[\"'/\\])", same):
            left.append(f"the entry for {Path(path).name}")
    return left


def _clean_skills_config(config_path: Path) -> bool:
    """Remove only TokenPak's managed skill references from one config."""
    _files.clear(config_path)
    if not config_path.exists():
        return False
    existing = _read_config(config_path)
    remaining = _without_skill_block(existing)
    if remaining == existing:
        return False
    # In one step, or not at all. A link stays, and its file gets the text.
    mode = stat.S_IMODE(config_path.stat().st_mode)
    atomic_write_bytes(config_path, remaining.encode("utf-8", "surrogateescape"), mode=mode)
    return True

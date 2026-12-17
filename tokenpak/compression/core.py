# SPDX-License-Identifier: Apache-2.0
"""tokenpak/core.py — Vault index builder (proxy-compatible format).

Provides index_directory() for the rebuild-vault-index.sh script.
Output format: ~/.tokenpak/index.json + blocks/*.txt
Compatible with proxy.py VaultIndex reader.
"""

from __future__ import annotations

import codecs
import fnmatch
import hashlib
import importlib
import json
import locale
import os
import re
import stat
from collections.abc import Collection
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional, cast

from tokenpak.vault._atomic import _atomic_write, _read_published_text

# ---------------------------------------------------------------------------
# File classification
# ---------------------------------------------------------------------------

_BlockMetadata = dict[str, object]

_CODE_EXTS = {
    ".py",
    ".sh",
    ".bash",
    ".js",
    ".ts",
    ".jsx",
    ".tsx",
    ".go",
    ".rs",
    ".rb",
    ".java",
    ".c",
    ".cpp",
    ".h",
    ".sql",
    ".css",
    ".php",
    ".cs",
    ".swift",
    ".kt",
}
_CONFIG_EXTS = {
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".cfg",
    ".ini",
    ".xml",
    ".env",
}
_TEXT_EXTS = {
    ".md",
    ".txt",
    ".html",
    ".htm",
    ".rst",
    ".adoc",
    ".org",
}
_LEGAL_NAMES = {"license", "copying", "licence", "notice", "patents"}

# Dirs to always skip
_SKIP_DIRS = {
    "node_modules",
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    "dist",
    "build",
    ".next",
    ".nuxt",
    "target",
    ".cargo",
}

# Path patterns that indicate protected/sensitive content. Numbered
# top-level vault sections (``NN_<name>/``) are kept verbatim so the index
# builder never compresses or rewrites their contents; the
# credentials/secrets/private subtrees are protected the same way. The
# section prefix is matched structurally — no specific folder name is
# encoded here.
_PROTECTED_PATTERNS = [
    r"^\d{2}_[^/]+/",
    r"^agents/",
    r"/credentials/",
    r"/secrets/",
    r"/private/",
]

_MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB


def _classify(rel_path: str) -> tuple[str, bool]:
    """Return (risk_class, must_keep) for a relative vault path."""
    p = Path(rel_path)
    ext = p.suffix.lower()
    name_lower = p.name.lower()
    path_lower = rel_path.lower()

    # Legal files
    stem_lower = p.stem.lower()
    if stem_lower in _LEGAL_NAMES or name_lower in _LEGAL_NAMES:
        return "legal", False

    # Protected patterns (must_keep=True, no compression)
    for pat in _PROTECTED_PATTERNS:
        if re.search(pat, path_lower):
            return "protected", True

    if ext in _CODE_EXTS:
        return "code", False
    if ext in _CONFIG_EXTS:
        return "config", False

    return "narrative", False


def _make_block_id(rel_path: str) -> str:
    """Convert relative path to block_id (lowercase, / → .)."""
    return rel_path.lower().replace("/", ".").replace("\\", ".")


def _decode_ignore_file(data: bytes) -> str:
    """Decode marked Unicode, then UTF-8, then the locale encoding that earlier releases used."""
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return data.decode("utf-32")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # For example CP1252 on Windows, as a plain read_text() decoded it.
        return data.decode(locale.getpreferredencoding(False))


def _load_ignore_patterns(vault_dir: Path, *, strict: bool = False) -> list[str]:
    """Load .tokenpakignore patterns.

    With ``strict``, an ignore file that cannot be decoded stops the build so
    that no excluded file is indexed. Otherwise, as before, characters that
    cannot be decoded are replaced.
    """
    ignore_file = vault_dir / ".tokenpakignore"
    patterns = []
    if ignore_file.exists():
        data = ignore_file.read_bytes()
        try:
            text = _decode_ignore_file(data)
        except UnicodeDecodeError as exc:
            if strict:
                raise ValueError(
                    "Cannot read .tokenpakignore. Save it as UTF-8 and run the command again."
                ) from exc
            text = data.decode(locale.getpreferredencoding(False), errors="replace")
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                patterns.append(line)
    return patterns


def _is_ignored(rel_path: str, patterns: list[str]) -> bool:
    """Check if a relative path matches any ignore pattern."""
    for pat in patterns:
        # Match against full path or just filename
        if fnmatch.fnmatch(rel_path, pat):
            return True
        if fnmatch.fnmatch(Path(rel_path).name, pat):
            return True
        # Check if any path component matches
        parts = rel_path.replace("\\", "/").split("/")
        for part in parts:
            if fnmatch.fnmatch(part, pat):
                return True
    return False


def _estimate_tokens(text: str) -> int:
    """Rough token estimate: ~4 chars per token."""
    return max(1, len(text) // 4)


# ---------------------------------------------------------------------------
# Registry (return value of index_directory)
# ---------------------------------------------------------------------------


class IndexRegistry:
    """Return value of index_directory(). Has .blocks and .tokenpak_dir."""

    def __init__(
        self,
        vault_dir: Path,
        blocks: dict[str, _BlockMetadata],
        *,
        tokenpak_dir: Path | None = None,
    ):
        self.vault_dir = vault_dir
        self.tokenpak_dir = tokenpak_dir or vault_dir / ".tokenpak"
        self.blocks = blocks  # block_id -> block metadata dict
        # Problems that did not stop the build, such as an old copy still in use.
        self.warnings: list[str] = []


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def _mcp_block_id(rel_path: str, content_hash: str) -> str:
    # Dotted and nested paths must not collide. A changed file also needs a
    # new ID so a failed rebuild cannot modify the last published snapshot.
    key = (rel_path + "\0" + content_hash).encode("utf-8")
    return "mcp-" + hashlib.sha256(key).hexdigest()[:32]


@contextmanager
def _mcp_writer(directory: Path) -> Iterator[None]:
    """Allow one publisher per vault. Closing the file releases the OS lock."""
    with (directory / ".index.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                windows = importlib.import_module("msvcrt")
                lock.seek(0)
                windows.locking(lock.fileno(), windows.LK_NBLCK, 1)
            else:
                posix = importlib.import_module("fcntl")
                posix.flock(lock, posix.LOCK_EX | posix.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(
                "Cannot lock the MCP index. Check for another build and retry."
            ) from exc
        yield


def _old_blocks(index_file: Path, for_mcp: bool) -> tuple[dict[str, _BlockMetadata], str]:
    """Return the published blocks and the manifest text they came from."""
    if not index_file.exists():
        return {}, ""
    try:
        text = _read_published_text(index_file, encoding="utf-8-sig")
        data = json.loads(text)
        if not isinstance(data, dict) or not isinstance(data.get("blocks"), dict):
            raise ValueError("Missing blocks")
        blocks = cast(dict[str, _BlockMetadata], data["blocks"])
        if for_mcp:
            for bid, block in blocks.items():
                if not isinstance(block, dict):
                    raise ValueError("Invalid block")
                path, digest = block.get("source_path"), block.get("content_hash")
                if (
                    not isinstance(path, str)
                    or not isinstance(digest, str)
                    or _mcp_block_id(path, digest) != bid
                ):
                    raise ValueError("Invalid block ID")
        return blocks, text
    except (ValueError, OSError, RecursionError) as exc:
        if for_mcp:
            raise ValueError(
                "Cannot read the existing MCP index. Check permissions or move "
                ".tokenpak/mcp aside before rebuilding."
            ) from exc
        return {}, ""


# Only names that _mcp_block_id generates. Every other file in blocks/ stays.
_MCP_BLOCK_FILE = re.compile(r"mcp-[0-9a-f]{32}\.txt")


def _manifest_digest(text: str) -> str:
    """Identify one published manifest. VaultIndex tags its search cache with this value."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _cache_is_for(cache: Path, manifest_text: str) -> bool:
    """Return True when the search cache is missing or was built from this manifest."""
    tag = b'{"manifest":"' + _manifest_digest(manifest_text).encode("ascii") + b'"'
    try:
        with cache.open("rb") as stream:
            return stream.read(len(tag)) == tag
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _retire_unlisted(tokenpak_dir: Path, listed: Collection[str], manifest_text: str) -> list[str]:
    """Remove generated copies and the search cache that the published manifest does not use.

    The manifest is already published, so failures are reported and the next
    build retries them. This also clears files left by a build that stopped
    after publishing.
    """
    stale: list[Path] = []
    cache = tokenpak_dir / ".bm25_cache.json"
    if not _cache_is_for(cache, manifest_text):
        stale.append(cache)
    blocks_dir = tokenpak_dir / "blocks"
    problems: list[str] = []
    try:
        names = sorted(os.listdir(blocks_dir))
    except OSError as exc:
        names = []
        problems.append(f"blocks/: {exc}")
    stale.extend(
        blocks_dir / name
        for name in names
        if _MCP_BLOCK_FILE.fullmatch(name) and name[: -len(".txt")] not in listed
    )
    for path in stale:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            problems.append(f"{path.relative_to(tokenpak_dir).as_posix()}: {exc}")
    if not problems:
        return []
    return [
        "The MCP index was published, but old files in .tokenpak/mcp could not be "
        "removed yet. Close programs that use them and run the command again. "
        "Details: " + "; ".join(problems)
    ]


def _raise_walk_error(error: OSError) -> None:
    raise error


def index_directory(
    vault: Path | str,
    verbose: bool = False,
    on_progress: Optional[Callable[[str], None]] = None,
    *,
    for_mcp: bool = False,
) -> IndexRegistry:
    """Walk vault directory, build proxy-compatible index.json + blocks/*.txt.

    Args:
        vault: Path to vault root directory
        verbose: Print each indexed file
        on_progress: Optional callback(rel_path) for each file indexed
        for_mcp: Build a separate, local code and document index for explicit MCP searches.

    Returns:
        IndexRegistry with .blocks and .tokenpak_dir
    """
    vault = Path(vault).expanduser().resolve()
    tokenpak_dir = vault / ".tokenpak"
    if for_mcp:
        if not vault.is_dir():
            raise ValueError("Choose an existing vault directory.")
        tokenpak_dir /= "mcp"
        for path in (
            tokenpak_dir,
            tokenpak_dir / "blocks",
            tokenpak_dir / "index.json",
            tokenpak_dir / ".index.lock",
            tokenpak_dir / ".bm25_cache.json",
            vault / ".tokenpakignore",
        ):
            if path.resolve() != path:
                raise ValueError("Use a local index directory and ignore file without links.")
        tokenpak_dir.mkdir(parents=True, exist_ok=True)
        with _mcp_writer(tokenpak_dir), ExitStack() as rollback:
            return _build_index(vault, tokenpak_dir, verbose, on_progress, rollback=rollback)
    return _build_index(vault, tokenpak_dir, verbose, on_progress)


def _build_index(
    vault: Path,
    tokenpak_dir: Path,
    verbose: bool,
    on_progress: Optional[Callable[[str], None]],
    *,
    rollback: ExitStack | None = None,
) -> IndexRegistry:
    for_mcp = rollback is not None
    blocks_dir = tokenpak_dir / "blocks"
    blocks_dir.mkdir(parents=True, exist_ok=True)

    ignore_patterns = _load_ignore_patterns(vault, strict=for_mcp)
    if for_mcp:
        # Local text copies should stay out of version control.
        try:
            with (tokenpak_dir / ".gitignore").open("x", encoding="utf-8") as ignore:
                ignore.write("*\n")
        except FileExistsError:
            pass
        ignore_patterns = [p.rstrip("/") for p in ignore_patterns]

    stats = {"scanned": 0, "indexed": 0, "updated": 0, "skipped": 0, "errors": 0}
    new_blocks: dict[str, _BlockMetadata] = {}

    # Load existing index for incremental update
    index_file = tokenpak_dir / "index.json"
    old_blocks, published = _old_blocks(index_file, for_mcp)

    for dirpath, dirnames, filenames in os.walk(
        vault, onerror=_raise_walk_error if for_mcp else None
    ):
        # Prune skip dirs
        dirnames[:] = [
            d
            for d in dirnames
            if d not in _SKIP_DIRS and not (d.startswith(".") and d != ".tokenpakignore")
        ]
        # Skip .tokenpak itself
        dirnames[:] = [d for d in dirnames if d != ".tokenpak"]
        if for_mcp:
            dirnames[:] = [
                d
                for d in sorted(dirnames)
                if not d.startswith(".")
                and d.casefold() not in {"private", "secrets", "credentials"}
                and not _is_ignored(
                    (Path(dirpath) / d).relative_to(vault).as_posix(), ignore_patterns
                )
                and (Path(dirpath) / d).resolve() == Path(dirpath) / d
            ]
            filenames.sort()

        for filename in filenames:
            filepath = Path(dirpath) / filename
            try:
                rel_path = str(filepath.relative_to(vault))
            except ValueError:
                continue

            stats["scanned"] += 1
            if for_mcp:
                rel_path = filepath.relative_to(vault).as_posix()
                if (
                    filename.startswith(".")
                    or filepath.suffix.lower() not in _TEXT_EXTS | _CODE_EXTS
                    or filepath.is_symlink()
                ):
                    stats["skipped"] += 1
                    continue

            # Check ignored
            if _is_ignored(rel_path, ignore_patterns):
                stats["skipped"] += 1
                continue

            # Check extension
            ext = filepath.suffix.lower()
            supported_exts = _CODE_EXTS | _CONFIG_EXTS | _TEXT_EXTS
            name_lower = filepath.name.lower()
            if ext not in supported_exts and name_lower not in {".gitignore", ".tokenpakignore"}:
                stats["skipped"] += 1
                continue

            # Check size
            try:
                info = filepath.stat()
                size = info.st_size
                if for_mcp and not stat.S_ISREG(info.st_mode):
                    continue
            except OSError:
                if for_mcp:
                    raise
                stats["skipped"] += 1
                continue

            if size == 0 or size > _MAX_FILE_SIZE:
                stats["skipped"] += 1
                continue

            # Read content
            try:
                content = filepath.read_text(
                    encoding="utf-8-sig" if for_mcp else "utf-8", errors="ignore"
                )
            except OSError:
                if for_mcp:
                    raise
                stats["errors"] += 1
                continue

            content_hash = hashlib.sha256(content.encode()).hexdigest()
            block_id = (
                _mcp_block_id(rel_path, content_hash) if for_mcp else _make_block_id(rel_path)
            )
            risk_class, must_keep = _classify(rel_path)
            raw_tokens = _estimate_tokens(content)
            block_file = blocks_dir / f"{block_id}.txt"
            if for_mcp and block_file.is_symlink():
                raise ValueError("A linked block cannot be indexed.")

            # Incremental: check if content changed
            old = old_blocks.get(block_id)
            if old and old.get("content_hash") == content_hash and block_file.exists():
                # Unchanged — keep existing metadata
                new_blocks[block_id] = old
                stats["indexed"] += 1
                continue

            # Write block content file (atomic; see tokenpak/vault/_atomic.py)
            if rollback is not None and old is None and not block_file.exists():
                rollback.callback(block_file.unlink, missing_ok=True)
            try:
                _atomic_write(block_file, content)
            except OSError:
                if for_mcp:
                    raise
                stats["errors"] += 1
                continue

            new_blocks[block_id] = {
                "block_id": block_id,
                "source_path": rel_path,
                "content_hash": content_hash,
                "risk_class": risk_class,
                "must_keep": must_keep,
                "compression": "none" if must_keep else "eligible",
                "raw_tokens": raw_tokens,
                "raw_size": size,
                "version": 1,
                "indexed_at": datetime.now(timezone.utc).isoformat(),
                "source_type": "filesystem",
                "source_id": rel_path,
                "source_version": content_hash,
            }
            stats["indexed"] += 1
            stats["updated"] += 1

            if verbose:
                print(f"  ✓ {rel_path}")
            if on_progress:
                on_progress(rel_path)

    # MCP block retirement happens only after the new manifest is visible.
    if for_mcp:
        if index_file.exists() and old_blocks == new_blocks and not stats["updated"]:
            registry = IndexRegistry(vault, new_blocks, tokenpak_dir=tokenpak_dir)
            # Retry removals that failed or never ran after an earlier publish.
            registry.warnings = _retire_unlisted(tokenpak_dir, new_blocks.keys(), published)
            return registry
    else:
        # Prune blocks for files that no longer exist
        for bid in list(new_blocks.keys()):
            src = vault / cast(str, new_blocks[bid]["source_path"])
            if not src.exists():
                del new_blocks[bid]
                block_file = blocks_dir / f"{bid}.txt"
                if block_file.exists():
                    block_file.unlink()

    # Write index.json
    index_data = {
        "version": "1.0",
        "meta": {
            "source_dir": str(vault),
            "indexed_at": datetime.now(timezone.utc).isoformat(),
            "stats": stats,
        },
        "blocks": new_blocks,
    }
    # Atomic publish: concurrent readers must never observe a torn index.json.
    manifest = json.dumps(index_data, indent=2)
    _atomic_write(index_file, manifest)
    registry = IndexRegistry(vault, new_blocks, tokenpak_dir=tokenpak_dir)
    if rollback is not None:
        rollback.pop_all()
        # The old cache and copies contain text from changed or removed files.
        # Readers ignore a cache built from another manifest, and on Windows
        # an open file cannot be deleted, so a failure is a warning.
        registry.warnings = _retire_unlisted(tokenpak_dir, new_blocks.keys(), manifest)

    if verbose:
        print(f"\n✅ Index written: {index_file}")
        print(f"   Blocks: {len(new_blocks)}")

    return registry

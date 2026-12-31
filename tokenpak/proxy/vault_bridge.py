"""
tokenpak.proxy.vault_bridge — VaultIndex (BM25 search), global singletons,
and startup initialization for vault retrieval, term resolver, and capsule builder.

Extracted from runtime/proxy.py (L1177-1498) during the proxy modularization.
"""

from __future__ import annotations

import codecs
import contextvars
import ctypes
import gc
import hashlib
import json
import logging
import math
import os
import platform
import queue
import re
import stat
import sys
import threading
import time
from array import array as _array
from bisect import bisect_left as _bisect_left
from collections import Counter as _Counter
from collections import OrderedDict as _OrderedDict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future as _Future
from concurrent.futures import TimeoutError as _FutureTimeout
from dataclasses import dataclass as _dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Generic, Protocol, TypeVar, cast

from tokenpak.core.config_loader import get as _cfg
from tokenpak.vault.backend_protocol import _MEASURED_COMPILERS, _measured_compiler
from tokenpak.vault.walker import MAX_FILE_SIZE as _VAULT_BLOCK_MAX_BYTES
from tokenpak.vault.walker import _secret_entry

if TYPE_CHECKING:
    from tokenpak.companion.capsules.builder import CapsuleBuilder
    from tokenpak.proxy.adapters.base import FormatAdapter
    from tokenpak.vault.semantic import TermResolver

    from .request import ProxyRequest

from .config import (
    INJECT_BUDGET,
    INJECT_MIN_SCORE,
    INJECT_TOP_K,
    RETRIEVAL_BACKEND,
    RETRIEVAL_TIMEOUT_MS,
    SKELETON_ENABLED,
    VAULT_AUTO_REINDEX_INTERVAL,
    VAULT_INDEX_PATH,
    VAULT_INDEX_RELOAD_INTERVAL,
    VAULT_INJECTION_ENABLED,
    VAULT_SOURCE_ROOT,
)
from .config import (
    VAULT_CACHE_MAX_BYTES as _VAULT_CACHE_MAX_BYTES,
)
from .config import (
    VAULT_CACHE_PRELOAD as _VAULT_CACHE_PRELOAD,
)
from .token_cache import count_tokens

logger = logging.getLogger(__name__)


def _blocks_root(blocks_dir: Path | str) -> str | None:
    """Return the real path of ``blocks_dir``, or ``None`` if it cannot be resolved.

    Callers that check many block IDs resolve the root once and pass it to
    :func:`_contained_block_file` as ``root``.
    """
    try:
        return os.path.realpath(os.fspath(blocks_dir))
    except (OSError, ValueError, TypeError):
        return None


def _contained_block_file(
    blocks_dir: Path | str, block_id: object, *, root: str | None = None
) -> Path | None:
    """Return the resolved ``<blocks_dir>/<block_id>.txt`` path, or ``None``.

    Block IDs come from ``index.json`` and legitimately contain ``/`` (they
    are ``<relpath>#<hash>``), so the check resolves the candidate (following
    symlinks) and accepts it only when it stays inside the resolved blocks
    directory. A non-string or empty ID, an ID with a NUL byte, text the file
    system cannot encode (such as a lone surrogate) and a path that cannot be
    resolved return ``None``. ``root`` is the real path of ``blocks_dir``
    from :func:`_blocks_root`, for callers that check many IDs. Same rule as
    ``tokenpak.vault.retrieval.vault_index._contained_block_file``; it is
    repeated here because importing that package costs seconds at startup.
    """
    if not isinstance(block_id, str) or not block_id or "\x00" in block_id:
        return None
    if root is None:
        root = _blocks_root(blocks_dir)
        if root is None:
            return None
    name = f"{block_id}.txt"
    candidate = os.path.join(root, name)
    try:
        os.fsencode(candidate)
    except (UnicodeError, ValueError):
        return None
    parts = name.split("/")
    if os.name != "nt" and not name.startswith("/") and ".." not in parts:
        # Fast path: ``root`` is already real, so only the parts below it can
        # be symlinks. lstat each one; any link, or an error other than a
        # missing part, falls through to the full check below.
        current = root
        try:
            for part in parts:
                if part in ("", "."):
                    continue
                current = os.path.join(current, part)
                if stat.S_ISLNK(os.lstat(current).st_mode):
                    break
            else:
                return Path(current)
        except FileNotFoundError:
            # The rest does not exist, so it holds no symlink and no ``..``.
            return Path(os.path.normpath(candidate))
        except OSError:
            pass
    try:
        resolved = os.path.realpath(candidate)
        if resolved == root or os.path.commonpath([root, resolved]) != root:
            return None
    except (OSError, ValueError):
        return None
    return Path(resolved)


Block = dict[str, object]
SearchResult = tuple[Block, float]
_InjectionResult = tuple[bytes, int, list[str], str]


class _VaultRetrievalTimeout(TimeoutError):
    """Raised when vault retrieval exceeds its configured request budget."""

    def __init__(self, timeout_ms: int) -> None:
        self.timeout_ms = timeout_ms
        super().__init__(f"vault retrieval exceeded {timeout_ms}ms")


class _VaultRetrievalBacklog(RuntimeError):
    """Raised when every bounded retrieval worker is already occupied."""


class _VaultNumberChange(ValueError):
    """Raised when adding the text would change a number of the request."""


class _BoundedDaemonExecutor:
    """Small lazy worker pool whose stuck tasks cannot delay interpreter exit.

    ``ThreadPoolExecutor`` registers an exit hook that waits for every worker,
    including workers abandoned after a timeout. Retrieval must fail open even
    during shutdown, so these workers are explicit daemon threads instead. The
    semaphore bounds running plus queued work; once both slots are occupied, a
    caller gets an immediate backlog receipt rather than growing a task queue.
    """

    def __init__(self, max_workers: int) -> None:
        self._max_workers = max_workers
        self._slots = threading.BoundedSemaphore(max_workers)
        self._queue: queue.Queue[
            tuple[_Future[_InjectionResult], Callable[[], _InjectionResult]]
        ] = queue.Queue(maxsize=max_workers)
        self._start_lock = threading.Lock()
        self._started = False

    def _ensure_started(self) -> None:
        if self._started:
            return
        with self._start_lock:
            if self._started:
                return
            for worker_number in range(self._max_workers):
                worker = threading.Thread(
                    target=self._worker,
                    name=f"tokenpak-vault-retrieval-{worker_number + 1}",
                    daemon=True,
                )
                worker.start()
            self._started = True

    def _worker(self) -> None:
        while True:
            future, callback = self._queue.get()
            try:
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(callback())
                    except BaseException as error:
                        future.set_exception(error)
            finally:
                self._slots.release()
                self._queue.task_done()

    def submit(self, callback: Callable[[], _InjectionResult]) -> _Future[_InjectionResult]:
        if not self._slots.acquire(blocking=False):
            raise _VaultRetrievalBacklog("vault retrieval workers are saturated")

        future: _Future[_InjectionResult] = _Future()
        try:
            self._ensure_started()
            self._queue.put_nowait((future, callback))
        except BaseException:
            self._slots.release()
            raise
        return future


_RETRIEVAL_POOL = _BoundedDaemonExecutor(max_workers=2)
_RETRIEVAL_SKIP_COUNTS = {
    "retrieval_timeout": 0,
    "retrieval_backlog": 0,
    "number_would_change": 0,
}
_RETRIEVAL_SKIP_LOCK = threading.Lock()
_RETRIEVAL_WARNING_EVERY = 10


def _record_retrieval_skip(reason: str, *, timeout_ms: int | None = None) -> None:
    """Count retrieval degradation and emit a rate-limited warning."""
    with _RETRIEVAL_SKIP_LOCK:
        count = _RETRIEVAL_SKIP_COUNTS[reason] + 1
        _RETRIEVAL_SKIP_COUNTS[reason] = count
    if count == 1 or count % _RETRIEVAL_WARNING_EVERY == 0:
        if timeout_ms is None:
            logger.warning("Vault injection skipped: %s (count=%d)", reason, count)
        else:
            logger.warning(
                "Vault injection skipped: %s after %dms (count=%d)",
                reason,
                timeout_ms,
                count,
            )


class _VaultIndexBackend(Protocol):
    @property
    def available(self) -> bool: ...

    def maybe_reload(self) -> None: ...

    def search(
        self,
        query: str,
        top_k: int = 5,
        min_score: float = 2.0,
    ) -> Sequence[tuple[Mapping[str, object], float]]: ...

    def compile_injection(
        self, query: str, budget: int = 4000, top_k: int = 5, min_score: float = 2.0
    ) -> tuple[str, int, list[str]]: ...


class _SemanticScorer(Protocol):
    def score(self, query: str, block_ids: list[str]) -> dict[str, float]: ...


# Term resolver feature flags — enabled by default; opt out with TOKENPAK_TERM_RESOLVER_ENABLED=0
TERM_RESOLVER_ENABLED: bool = _cfg(
    "features.term_resolver", True, "TOKENPAK_TERM_RESOLVER_ENABLED", bool
)
TERM_RESOLVER_TOP_K: int = _cfg(
    "features.term_resolver_top_k", 3, "TOKENPAK_TERM_RESOLVER_TOP_K", int
)
TERM_RESOLVER_MAX_BYTES: int = _cfg(
    "features.term_resolver_max_bytes", 512, "TOKENPAK_TERM_RESOLVER_MAX_BYTES", int
)

# Capsule builder feature flags.
# Prefer the canonical TOKENPAK_CAPSULE_BUILDER name; fall back to the legacy
# TOKENPAK_CAPSULE_BUILDER_ENABLED name for one release. Both use the shared
# truthy semantics ({"1","true","yes","on"}, case-insensitive).
#
# Read through _cfg rather than os.environ directly. This is evaluated at
# import, and the active profile supplies this key — when the profile stopped
# being written into os.environ, a direct read here silently disabled the
# capsule builder for the `aggressive` profile that enables it.
if os.environ.get("TOKENPAK_CAPSULE_BUILDER_ENABLED") is not None:
    ENABLE_CAPSULE_BUILDER: bool = _cfg(
        "features.capsule_builder", False, "TOKENPAK_CAPSULE_BUILDER_ENABLED", bool
    )
else:
    ENABLE_CAPSULE_BUILDER = _cfg(
        "features.capsule_builder", False, "TOKENPAK_CAPSULE_BUILDER", bool
    )
CAPSULE_MIN_CHARS: int = _cfg("features.capsule_min_chars", 400, "TOKENPAK_CAPSULE_MIN_CHARS", int)
CAPSULE_HOT_WINDOW: int = _cfg(
    "features.capsule_hot_window", 12, "TOKENPAK_CAPSULE_HOT_WINDOW", int
)

# Query expansion feature flag — enabled by default; opt out with TOKENPAK_QUERY_EXPANSION_ENABLED=0
QUERY_EXPANSION_ENABLED: bool = _cfg(
    "features.query_expansion", True, "TOKENPAK_QUERY_EXPANSION_ENABLED", bool
)

# ---------------------------------------------------------------------------
# Query expansion — optional; falls back to plain re.findall when unavailable
# ---------------------------------------------------------------------------
try:
    from tokenpak.vault.query_expansion import (
        expand_query as _qe_expand,
    )
    from tokenpak.vault.query_expansion import (
        tokenize as _qe_tokenize,
    )

    _QE_AVAILABLE = True
except ImportError:
    _QE_AVAILABLE = False

# ---------------------------------------------------------------------------
# VaultIndex — BM25-searchable read-only index
# ---------------------------------------------------------------------------


@_dataclass(frozen=True)
class _ContentRecord:
    """File identity pinned to the BM25 generation built from its content."""

    path: str
    content_hash: str
    mtime_ns: int | None
    ctime_ns: int | None
    file_size: int | None
    device: int | None
    inode: int | None
    metadata_hash_stale: bool
    actual_tokens: int | None


@_dataclass(frozen=True)
class _HydratedContent:
    """A bounded, generation-verified UTF-8 content value."""

    text: str
    utf8_bytes: int
    source_bytes: int
    source_bytes_loaded: int
    truncated: bool


@_dataclass
class _HydrationFlight:
    """One physical read shared by concurrent readers of a generation key."""

    event: threading.Event
    result: _HydratedContent | None = None


class _OversizedVaultBlock(Exception):
    """Raised internally when a block exceeds the canonical walker limit."""


def _record_vault_index_load_failure(reason: str, exc: BaseException, *, cold_start: bool) -> None:
    """Signal a corrupt/unreadable vault index instead of failing silently.

    Two states are distinguished because they carry different operational
    meaning: ``cold_start=True`` means no generation has ever loaded
    successfully — retrieval will silently return no context at all until
    this is fixed. ``cold_start=False`` means a previously loaded generation
    is still being served unchanged (stale, not fresh) while this reload
    attempt is discarded.

    Emits through two channels an operator can actually see, instead of the
    bare ``print()`` this replaces (server stdout is invisible to the calling
    LLM run and to any log/monitoring consumer):

    - the module logger, at ERROR level, with the reason and exception; and
    - the proxy's existing degradation tracker (``GET /degradation``,
      ``tokenpak status``), which keeps a durable-for-process-lifetime count
      and the most recent events — the same mechanism already used for
      compression-failure and provider-failover degradation.
    """
    variant = "cold_start_empty" if cold_start else "warm_reload_stale"
    logger.error(
        "vault_index_stale: index load failed (variant=%s reason=%s): %s",
        variant,
        reason,
        exc,
    )
    from tokenpak.proxy.degradation import get_degradation_tracker

    get_degradation_tracker().record_vault_index_load_failure(reason, exc, cold_start=cold_start)


@_dataclass(frozen=True)
class _IndexGeneration:
    """One atomically published, read-only BM25 generation."""

    generation_id: int
    blocks: dict[str, Block]
    content_records: dict[str, _ContentRecord]
    block_ids: tuple[str, ...]
    postings: dict[str, _array[int]]
    block_dl: _array[int]
    avg_dl: float
    doc_count: int
    index_mtime: float
    stale_content_hashes: int
    skipped_blocks: int
    oversized_blocks: int


_CONTENT_GENERATION_MISMATCH = (
    "[TokenPak: vault block content changed after indexing; reload required]"
)
_CONTENT_READ_CHUNK_BYTES = 64 * 1024


def _utf8_prefix(text: str, byte_limit: int) -> str:
    """Return the longest valid UTF-8 prefix whose encoding fits the limit."""
    if byte_limit <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= byte_limit:
        return text
    return encoded[:byte_limit].decode("utf-8", errors="ignore")


def _return_released_memory_to_os() -> None:
    """Best-effort return of post-reload allocator pages to the operating system."""
    gc.collect()
    if sys.platform != "linux" or platform.libc_ver()[0].lower() != "glibc":
        return

    try:
        libc = ctypes.CDLL(None)
        malloc_trim = libc.malloc_trim
        malloc_trim.argtypes = [ctypes.c_size_t]
        malloc_trim.restype = ctypes.c_int
        malloc_trim(0)
    except (AttributeError, OSError, TypeError, ValueError, ctypes.ArgumentError):
        logger.debug("glibc malloc_trim unavailable after vault reload", exc_info=True)


class VaultIndex:
    """
    Read-only BM25-searchable index loaded from .tokenpak/index.json + blocks/.
    Reloads periodically to pick up git-pulled changes.
    """

    def __init__(self, tokenpak_dir: str) -> None:
        self.tokenpak_dir = Path(tokenpak_dir)
        self._last_loaded = 0
        self._lock = threading.Lock()
        self._cache_condition = threading.Condition(self._lock)
        self._reload_lock = threading.Lock()
        # Compact BM25 state. Each posting is one packed uint64:
        # (document_index << 32) | term_frequency. This keeps each term string
        # once instead of duplicating it in every document TF dict and in a
        # second set-based inverted index.
        self._generation = _IndexGeneration(
            generation_id=0,
            blocks={},
            content_records={},
            block_ids=(),
            postings={},
            block_dl=_array("I"),
            avg_dl=0.0,
            doc_count=0,
            index_mtime=0.0,
            stale_content_hashes=0,
            skipped_blocks=0,
            oversized_blocks=0,
        )
        # Full block content is loaded only for selected results and retained
        # in a byte-bounded, generation-keyed LRU.
        self._content_cache: _OrderedDict[tuple[int, str], _HydratedContent] = _OrderedDict()
        self._cache_bytes = 0
        self._hydration_reserved_bytes = 0
        self._max_managed_content_bytes = 0
        self._hydration_flights: dict[tuple[int, str], _HydrationFlight] = {}
        self._max_cache_bytes = max(0, _VAULT_CACHE_MAX_BYTES)
        self._cache_hits = 0
        self._cache_misses = 0
        self._cache_evictions = 0
        self._coalesced_hydrations = 0
        self._physical_hydration_reads = 0
        self._hydration_failures = 0

    @property
    def available(self) -> bool:
        return self._snapshot_generation().doc_count > 0

    def _snapshot_generation(self) -> _IndexGeneration:
        """Return one coherent generation pointer under the publication lock."""
        with self._lock:
            return self._generation

    # Compatibility views for existing metrics/debug consumers. Search never
    # reads these separately; it captures one _IndexGeneration instead.
    @property
    def blocks(self) -> dict[str, Block]:
        return self._snapshot_generation().blocks

    @property
    def _block_ids(self) -> tuple[str, ...]:
        return self._snapshot_generation().block_ids

    @property
    def _postings(self) -> dict[str, _array[int]]:
        return self._snapshot_generation().postings

    @property
    def _block_dl(self) -> _array[int]:
        return self._snapshot_generation().block_dl

    @property
    def _avg_dl(self) -> float:
        return self._snapshot_generation().avg_dl

    @property
    def _doc_count(self) -> int:
        return self._snapshot_generation().doc_count

    @property
    def _last_mtime(self) -> float:
        return self._snapshot_generation().index_mtime

    def maybe_reload(self) -> None:
        """Reload if index file changed or enough time passed."""
        now = __import__("time").time()
        if now - self._last_loaded < VAULT_INDEX_RELOAD_INTERVAL:
            return

        index_path = self.tokenpak_dir / "index.json"
        if not index_path.exists():
            return

        try:
            mtime = index_path.stat().st_mtime
            generation = self._snapshot_generation()
            if mtime == generation.index_mtime and generation.doc_count:
                self._last_loaded = now
                return
        except OSError:
            return

        with self._reload_lock:
            now = __import__("time").time()
            if now - self._last_loaded < VAULT_INDEX_RELOAD_INTERVAL:
                return

            try:
                mtime = index_path.stat().st_mtime
                generation = self._snapshot_generation()
                if mtime == generation.index_mtime and generation.doc_count:
                    self._last_loaded = now
                    return
            except OSError:
                return

            previous_generation_id = generation.generation_id
            del generation
            self._load(index_path, mtime)
            published_generation_id = self._snapshot_generation().generation_id
            if published_generation_id > previous_generation_id:
                _return_released_memory_to_os()
            self._last_loaded = now

    @staticmethod
    def _scan_content_file(
        content_file: Path, expected_hash: str | None
    ) -> tuple[dict[str, int], int, _ContentRecord] | None:
        """Build BM25 from one stable block without retaining corpus content."""
        try:
            with content_file.open("rb") as handle:
                stat_before = os.fstat(handle.fileno())
                if stat_before.st_size > _VAULT_BLOCK_MAX_BYTES:
                    raise _OversizedVaultBlock
                raw_content = handle.read(stat_before.st_size)
                stat_after = os.fstat(handle.fileno())
        except OSError:
            return None

        if (
            stat_before.st_mtime_ns != stat_after.st_mtime_ns
            or stat_before.st_ctime_ns != stat_after.st_ctime_ns
            or stat_before.st_dev != stat_after.st_dev
            or stat_before.st_ino != stat_after.st_ino
            or len(raw_content) != stat_before.st_size
        ):
            return None

        content = raw_content.decode("utf-8", errors="replace")
        actual_hash = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
        metadata_hash_stale = expected_hash is not None and expected_hash != actual_hash
        if metadata_hash_stale and "\r\n" in content:
            # Older versions wrote the line ends of Windows, but the index has the hash of
            # the text before that. Only this comparison uses it: a later read must find
            # the same bytes as now, so ``content_hash`` stays the hash of these.
            original = content.replace("\r\n", "\n").encode("utf-8", errors="replace")
            metadata_hash_stale = expected_hash != hashlib.sha256(original).hexdigest()
        tf, document_length = _bm25_count_document(content)
        record = _ContentRecord(
            path=str(content_file),
            content_hash=actual_hash,
            mtime_ns=stat_after.st_mtime_ns,
            ctime_ns=stat_after.st_ctime_ns,
            file_size=stat_after.st_size,
            device=stat_after.st_dev,
            inode=stat_after.st_ino,
            metadata_hash_stale=metadata_hash_stale,
            actual_tokens=count_tokens(content) if metadata_hash_stale else None,
        )
        return tf, document_length, record

    def _load(self, index_path: Path, mtime: float) -> None:
        """Load metadata and build compact BM25 postings.

        Block text is consumed one document at a time and is not retained in
        the index, and selected results are hydrated through the bounded
        content cache, so steady-state memory does not hold the full block
        text. Postings, vocabulary, and per-block index metadata still scale
        with corpus size (block count and distinct terms), so index memory
        grows with the corpus even though raw block bytes are not retained.
        """
        # Snapshot before the attempt: a generation_id of 0 means no load has
        # ever succeeded (cold start, nothing to fall back on); any higher id
        # means a previously loaded generation exists and keeps being served,
        # unchanged, if this attempt fails (warm reload, stale fallback).
        cold_start = self._snapshot_generation().generation_id == 0

        try:
            data = json.loads(index_path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as e:
            _record_vault_index_load_failure("index_read_or_parse_error", e, cold_start=cold_start)
            return

        blocks_dir = self.tokenpak_dir / "blocks"
        new_blocks: dict[str, Block] = {}
        content_records: dict[str, _ContentRecord] = {}
        block_ids: list[str] = []
        posting_lists: dict[str, list[int]] = {}
        block_dl = _array("I")
        preload_candidates: list[tuple[float, str]] = []
        total_dl = 0
        total_raw_tokens = 0
        stale_content_hashes = 0
        unreadable_blocks = 0
        oversized_blocks = 0
        escaping_blocks = 0
        secret_blocks = 0

        raw_blocks = data.get("blocks", {})
        if isinstance(raw_blocks, dict):
            items = raw_blocks.items()
        else:
            _record_vault_index_load_failure(
                "invalid_blocks_field",
                ValueError(
                    f"index.json 'blocks' field is {type(raw_blocks).__name__}, expected dict"
                ),
                cold_start=cold_start,
            )
            return  # unexpected format

        blocks_root = _blocks_root(blocks_dir)
        for bid, bdata in items:
            if not isinstance(bid, str) or not isinstance(bdata, dict):
                _record_vault_index_load_failure(
                    "invalid_block_metadata",
                    ValueError(f"invalid block metadata for {bid!r}"),
                    cold_start=cold_start,
                )
                return

            if _secret_entry(bid, bdata):
                # An index of an older version. Its text is never read or sent.
                secret_blocks += 1
                continue

            contained = (
                _contained_block_file(blocks_dir, bid, root=blocks_root)
                if blocks_root is not None
                else None
            )
            if contained is None:
                # A block ID that leaves blocks/ (``..``, an absolute path, a
                # symlink out) is skipped and reported; the rest still load.
                escaping_blocks += 1
                unreadable_blocks += 1
                logger.warning("vault index: skipped block id outside blocks/: %r", bid)
                continue
            content_file = contained
            raw_expected_hash = bdata.get("content_hash")
            expected_hash = (
                raw_expected_hash
                if isinstance(raw_expected_hash, str) and raw_expected_hash
                else None
            )
            try:
                scanned = self._scan_content_file(content_file, expected_hash)
            except _OversizedVaultBlock:
                oversized_blocks += 1
                continue
            if scanned is None:
                unreadable_blocks += 1
                continue
            tf, dl, content_record = scanned
            if content_record.metadata_hash_stale:
                stale_content_hashes += 1

            doc_idx = len(block_ids)
            block_ids.append(bid)
            raw_tokens_value = bdata.get("raw_tokens", 0)
            raw_tokens = raw_tokens_value if isinstance(raw_tokens_value, int) else 0

            new_blocks[bid] = {
                "block_id": bid,
                "source_path": bdata.get("source_path", bid),
                "risk_class": bdata.get("risk_class", "narrative"),
                "must_keep": bdata.get("must_keep", False),
                "raw_tokens": raw_tokens,
                "source_type": bdata.get("source_type", "filesystem"),
                "claude_transcript": bdata.get("claude_transcript"),
                "_content_file": str(content_file),
            }
            if content_record.metadata_hash_stale:
                new_blocks[bid]["_content_metadata_stale"] = True
                new_blocks[bid]["_content_tokens_actual"] = content_record.actual_tokens
            content_records[bid] = content_record
            total_raw_tokens += raw_tokens

            block_dl.append(dl)
            total_dl += dl

            for term, term_frequency in tf.items():
                posting = posting_lists.get(term)
                if posting is None:
                    posting = []
                    posting_lists[term] = posting
                posting.append((doc_idx << 32) | term_frequency)

            if content_record.mtime_ns is not None:
                preload_candidates.append((content_record.mtime_ns / 1_000_000_000, bid))

        doc_count = len(new_blocks)
        avg_dl = total_dl / doc_count if doc_count > 0 else 0

        # Python lists make the one-time build substantially faster. Convert
        # and release them one at a time so the published state is compact and
        # conversion does not retain a second complete representation.
        postings: dict[str, _array[int]] = {}
        while posting_lists:
            term, posting = posting_lists.popitem()
            postings[term] = _array("Q", posting)

        # Atomic swap — all heavy work done above, lock held briefly
        with self._cache_condition:
            generation_id = self._generation.generation_id + 1
            new_generation = _IndexGeneration(
                generation_id=generation_id,
                blocks=new_blocks,
                content_records=content_records,
                block_ids=tuple(block_ids),
                postings=postings,
                block_dl=block_dl,
                avg_dl=avg_dl,
                doc_count=doc_count,
                index_mtime=mtime,
                stale_content_hashes=stale_content_hashes,
                skipped_blocks=unreadable_blocks + oversized_blocks,
                oversized_blocks=oversized_blocks,
            )
            self._generation = new_generation
            self._content_cache = _OrderedDict()
            self._cache_bytes = 0
            self._cache_hits = 0
            self._cache_misses = 0
            self._cache_evictions = 0
            self._coalesced_hydrations = 0
            self._physical_hydration_reads = 0
            self._hydration_failures = 0
            self._max_managed_content_bytes = self._hydration_reserved_bytes
            self._cache_condition.notify_all()

        # Warm the new generation through the same bounded admission path as
        # request-time hydration. Old-generation reads remain separately keyed.
        if _VAULT_CACHE_PRELOAD > 0 and self._max_cache_bytes > 0:
            preload_candidates.sort(reverse=True)
            for _, bid in preload_candidates[:_VAULT_CACHE_PRELOAD]:
                self._hydrate_content(new_generation, bid)

        with self._lock:
            if self._generation is new_generation:
                cache_entries = sum(key[0] == generation_id for key in self._content_cache)
                cache_bytes = self._cache_bytes
            else:
                cache_entries = 0
                cache_bytes = 0

        print(
            f"  📚 Vault index loaded: {doc_count} blocks, {total_raw_tokens:,} tokens"
            f" | content cache: {cache_entries} blocks ({cache_bytes // 1024 // 1024}MB)"
        )
        if stale_content_hashes:
            print(
                "  ⚠️ Vault index metadata had "
                f"{stale_content_hashes} stale content hash(es); indexed stable block bytes"
            )
        if unreadable_blocks:
            print(f"  ⚠️ Vault index skipped {unreadable_blocks} unreadable or missing block(s)")
        if escaping_blocks:
            print(f"  ⚠️ Vault index refused {escaping_blocks} block id(s) outside blocks/")
        if secret_blocks:
            print(
                f"  ⚠️ Vault index left out {secret_blocks} block(s) of files that can hold "
                "secrets. `tokenpak vault repair` removes them from the index in ~/vault"
            )
        if oversized_blocks:
            print(
                f"  ⚠️ Vault index skipped {oversized_blocks} block(s) over "
                f"{_VAULT_BLOCK_MAX_BYTES} bytes"
            )

    @staticmethod
    def _record_matches_stat(record: _ContentRecord, stat_result: os.stat_result) -> bool:
        """Return whether an open file still has the pinned generation identity."""
        return (
            record.mtime_ns is not None
            and record.ctime_ns is not None
            and record.file_size is not None
            and record.device is not None
            and record.inode is not None
            and stat_result.st_mtime_ns == record.mtime_ns
            and stat_result.st_ctime_ns == record.ctime_ns
            and stat_result.st_size == record.file_size
            and stat_result.st_dev == record.device
            and stat_result.st_ino == record.inode
        )

    @classmethod
    def _read_pinned_prefix(
        cls, record: _ContentRecord, byte_limit: int
    ) -> _HydratedContent | None:
        """Read at most ``byte_limit`` bytes and return a valid UTF-8 prefix."""
        if record.file_size is None or byte_limit < 0:
            return None

        try:
            with Path(record.path).open("rb") as handle:
                stat_before = os.fstat(handle.fileno())
                if not cls._record_matches_stat(record, stat_before):
                    return None

                target_bytes = min(byte_limit, record.file_size)
                bytes_read = 0
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                pieces: list[str] = []
                digest = hashlib.sha256()
                while bytes_read < target_bytes:
                    raw_chunk = handle.read(
                        min(_CONTENT_READ_CHUNK_BYTES, target_bytes - bytes_read)
                    )
                    if not raw_chunk:
                        return None
                    bytes_read += len(raw_chunk)
                    decoded = decoder.decode(raw_chunk, final=False)
                    if decoded:
                        pieces.append(decoded)
                        digest.update(decoded.encode("utf-8", errors="replace"))

                source_truncated = target_bytes < record.file_size
                decoded = decoder.decode(b"", final=not source_truncated)
                if decoded:
                    pieces.append(decoded)
                    digest.update(decoded.encode("utf-8", errors="replace"))
                stat_after = os.fstat(handle.fileno())
        except OSError:
            return None

        if not cls._record_matches_stat(record, stat_after):
            return None
        content = "".join(pieces)
        content_size = len(content.encode("utf-8"))
        truncated = source_truncated
        if content_size > byte_limit:
            content = _utf8_prefix(content, byte_limit)
            content_size = len(content.encode("utf-8"))
            truncated = True
        if not truncated and digest.hexdigest() != record.content_hash:
            return None
        return _HydratedContent(
            text=content,
            utf8_bytes=content_size,
            source_bytes=record.file_size,
            source_bytes_loaded=content_size,
            truncated=truncated,
        )

    def _evict_for_reservation(self, requested_bytes: int) -> None:
        """Free LRU bytes for a hydration reservation. Lock must be held."""
        while (
            self._content_cache
            and self._cache_bytes + self._hydration_reserved_bytes + requested_bytes
            > self._max_cache_bytes
        ):
            _, evicted = self._content_cache.popitem(last=False)
            self._cache_bytes -= evicted.utf8_bytes
            self._cache_evictions += 1

    def _hydrate_content(
        self, generation: _IndexGeneration, block_id: str
    ) -> _HydratedContent | None:
        """Hydrate one generation key through bounded cache and singleflight."""
        record = generation.content_records.get(block_id)
        if record is None:
            return None
        source_bytes = record.file_size or 0
        if self._max_cache_bytes == 0:
            return _HydratedContent("", 0, source_bytes, 0, source_bytes > 0)

        cache_key = (generation.generation_id, block_id)
        with self._lock:
            cached = self._content_cache.pop(cache_key, None)
            if cached is not None:
                self._content_cache[cache_key] = cached
                self._cache_hits += 1
                return cached
            self._cache_misses += 1
            flight = self._hydration_flights.get(cache_key)
            if flight is None:
                flight = _HydrationFlight(threading.Event())
                self._hydration_flights[cache_key] = flight
                owns_flight = True
            else:
                self._coalesced_hydrations += 1
                owns_flight = False

        if not owns_flight:
            flight.event.wait()
            return flight.result

        requested_bytes = min(source_bytes, self._max_cache_bytes)
        reserved = False
        result: _HydratedContent | None = None
        try:
            with self._cache_condition:
                while True:
                    self._evict_for_reservation(requested_bytes)
                    managed_bytes = (
                        self._cache_bytes + self._hydration_reserved_bytes + requested_bytes
                    )
                    if managed_bytes <= self._max_cache_bytes:
                        self._hydration_reserved_bytes += requested_bytes
                        self._max_managed_content_bytes = max(
                            self._max_managed_content_bytes, managed_bytes
                        )
                        reserved = True
                        break
                    self._cache_condition.wait()
                self._physical_hydration_reads += 1
            result = self._read_pinned_prefix(record, requested_bytes)
        except Exception:
            result = None
        finally:
            with self._cache_condition:
                if reserved:
                    self._hydration_reserved_bytes -= requested_bytes
                if result is not None and self._generation is generation:
                    existing = self._content_cache.pop(cache_key, None)
                    if existing is not None:
                        self._cache_bytes -= existing.utf8_bytes
                    self._content_cache[cache_key] = result
                    self._cache_bytes += result.utf8_bytes
                elif result is None:
                    self._hydration_failures += 1
                flight.result = result
                if self._hydration_flights.get(cache_key) is flight:
                    self._hydration_flights.pop(cache_key)
                flight.event.set()
                self._cache_condition.notify_all()
        return result

    @staticmethod
    def _fit_hydration(hydrated: _HydratedContent, byte_limit: int) -> _HydratedContent:
        """Clip one hydrated value to a search's remaining aggregate budget."""
        if hydrated.utf8_bytes <= byte_limit:
            return hydrated
        content = _utf8_prefix(hydrated.text, byte_limit)
        content_size = len(content.encode("utf-8"))
        return _HydratedContent(
            text=content,
            utf8_bytes=content_size,
            source_bytes=hydrated.source_bytes,
            source_bytes_loaded=min(hydrated.source_bytes_loaded, content_size),
            truncated=True,
        )

    def _get_content(self, block_id: str, *, generation: _IndexGeneration | None = None) -> str:
        """Compatibility helper returning one globally bounded content string."""
        if generation is None:
            generation = self._snapshot_generation()
        hydrated = self._hydrate_content(generation, block_id)
        if hydrated is not None:
            return hydrated.text
        return _utf8_prefix(_CONTENT_GENERATION_MISMATCH, self._max_cache_bytes)

    @property
    def cache_stats(self) -> dict[str, object]:
        """Return a thread-safe snapshot of bounded content-cache metrics."""
        with self._lock:
            accesses = self._cache_hits + self._cache_misses
            generation = self._generation
            return {
                "vault_cache_entries": len(self._content_cache),
                "vault_cache_memory_mb": round(self._cache_bytes / 1024 / 1024, 2),
                "vault_cache_max_mb": round(self._max_cache_bytes / 1024 / 1024, 2),
                "vault_cache_reserved_memory_mb": round(
                    self._hydration_reserved_bytes / 1024 / 1024, 2
                ),
                "vault_cache_active_hydrations": len(self._hydration_flights),
                "vault_cache_hits": self._cache_hits,
                "vault_cache_misses": self._cache_misses,
                "vault_cache_evictions": self._cache_evictions,
                "vault_cache_coalesced_hydrations": self._coalesced_hydrations,
                "vault_cache_physical_reads": self._physical_hydration_reads,
                "vault_cache_hydration_failures": self._hydration_failures,
                "vault_cache_hit_rate": round(self._cache_hits / accesses if accesses else 0.0, 3),
                "vault_index_stale_content_hashes": generation.stale_content_hashes,
                "vault_index_skipped_blocks": generation.skipped_blocks,
                "vault_index_oversized_blocks": generation.oversized_blocks,
            }

    def search(self, query: str, top_k: int = 5, min_score: float = 2.0) -> list[SearchResult]:
        """BM25 search across vault blocks. Returns [(block_dict, score), ...]."""
        return self._search(query, top_k=top_k, min_score=min_score, include_internal=False)

    def _search(
        self,
        query: str,
        top_k: int,
        min_score: float,
        *,
        include_internal: bool,
    ) -> list[SearchResult]:
        """Search with optional private metadata for the injection compiler."""
        query_terms = _bm25_tokenize_query(query)
        generation = self._snapshot_generation()
        if not query_terms or generation.doc_count == 0:
            return []

        # One immutable generation keeps IDs, postings, lengths, and metadata
        # coherent while reload work builds and publishes its successor.
        block_ids = generation.block_ids
        postings = generation.postings
        block_dl = generation.block_dl
        avg_dl = generation.avg_dl
        doc_count = generation.doc_count
        blocks = generation.blocks

        k1 = 1.5
        b_param = 0.75
        scores: dict[int, float] = {}

        # IDF-gated candidate expansion with MAX_CANDIDATES cap:
        # 1. Skip terms appearing in >40% of docs (too common to discriminate).
        # 2. Sort remaining terms by ascending frequency (most selective first).
        # 3. Add their posting lists until we hit MAX_CANDIDATES (prevents exploding to 6k+).
        # 4. Fall back to common terms only if no selective terms exist.
        # At cap=500, top-5 results are identical to full scan; scoring time drops from 67ms→8ms.
        _idf_gate = 0.40  # skip terms in >40% of corpus for candidate expansion
        _max_candidates = 500
        _selective: list[tuple[str, int]] = []
        _fallback: list[str] = []
        for qt in query_terms:
            posting = postings.get(qt)
            if posting is None:
                continue
            term_freq = len(posting)
            if doc_count > 0 and term_freq / doc_count > _idf_gate:
                _fallback.append(qt)
            else:
                _selective.append((qt, term_freq))
        _selective.sort(key=lambda x: x[1])  # most selective first

        candidates: set[int] = set()
        if _selective:
            for qt, _ in _selective:
                posting = postings[qt]
                candidates.update(packed >> 32 for packed in posting)
                if len(candidates) >= _max_candidates:
                    break  # enough; less selective terms contribute diminishing returns
        if not candidates:
            # All terms are corpus-wide — fall back to common terms (fast path)
            for qt in _fallback:
                posting = postings[qt]
                candidates.update(packed >> 32 for packed in posting)
        if not candidates:
            return []

        # Score directly from compact postings. Query-term duplication is
        # intentionally preserved because the prior implementation added each
        # expanded term occurrence independently.
        for qt in query_terms:
            posting = postings.get(qt)
            if posting is None:
                continue
            df = len(posting)
            idf = math.log((doc_count - df + 0.5) / (df + 0.5) + 1)
            if len(posting) > len(candidates) * 4:
                # Posting doc IDs are sorted. For a selective candidate set,
                # binary lookup avoids scanning corpus-wide common terms.
                for doc_idx in candidates:
                    position = _bisect_left(posting, doc_idx << 32)
                    if position >= len(posting):
                        continue
                    packed = posting[position]
                    if packed >> 32 != doc_idx:
                        continue
                    term_freq = packed & 0xFFFFFFFF
                    dl = block_dl[doc_idx]
                    numerator = term_freq * (k1 + 1)
                    denominator = term_freq + k1 * (1 - b_param + b_param * dl / avg_dl)
                    scores[doc_idx] = scores.get(doc_idx, 0.0) + idf * numerator / denominator
            else:
                for packed in posting:
                    doc_idx = packed >> 32
                    if doc_idx not in candidates:
                        continue
                    term_freq = packed & 0xFFFFFFFF
                    dl = block_dl[doc_idx]
                    numerator = term_freq * (k1 + 1)
                    denominator = term_freq + k1 * (1 - b_param + b_param * dl / avg_dl)
                    scores[doc_idx] = scores.get(doc_idx, 0.0) + idf * numerator / denominator

        # Sort deterministically: score desc, then path asc, then block_id asc
        # This ensures byte-identical ordering for cache stability even on score ties
        ranked = sorted(
            ((doc_idx, score) for doc_idx, score in scores.items() if score >= min_score),
            key=lambda x: (
                -x[1],
                str(blocks[block_ids[x[0]]].get("source_path", "")),
                block_ids[x[0]],
            ),
        )[:top_k]

        # Preserve the proxy VaultIndex API: search results include content.
        # Only top-k results are hydrated, and the retained bytes stay bounded.
        results: list[SearchResult] = []
        remaining_content_bytes = self._max_cache_bytes
        for doc_idx, score in ranked:
            bid = block_ids[doc_idx]
            record = generation.content_records.get(bid)
            source_bytes = record.file_size if record and record.file_size else 0
            if remaining_content_bytes > 0:
                hydrated = self._hydrate_content(generation, bid)
            else:
                hydrated = _HydratedContent(
                    text="",
                    utf8_bytes=0,
                    source_bytes=source_bytes,
                    source_bytes_loaded=0,
                    truncated=source_bytes > 0,
                )
            if hydrated is None:
                marker = _utf8_prefix(_CONTENT_GENERATION_MISMATCH, remaining_content_bytes)
                hydrated = _HydratedContent(
                    text=marker,
                    utf8_bytes=len(marker.encode("utf-8")),
                    source_bytes=source_bytes,
                    source_bytes_loaded=0,
                    truncated=True,
                )
            hydrated = self._fit_hydration(hydrated, remaining_content_bytes)
            remaining_content_bytes -= hydrated.utf8_bytes

            block = dict(blocks[bid])
            block.pop("_content_file", None)
            if not include_internal:
                block.pop("_content_metadata_stale", None)
                block.pop("_content_tokens_actual", None)
            block["content"] = hydrated.text
            if hydrated.truncated:
                block["content_truncated"] = True
                block["content_bytes_total"] = hydrated.source_bytes
                block["content_bytes_loaded"] = hydrated.source_bytes_loaded
            results.append((block, score))
        return results

    def compile_injection(
        self, query: str, budget: int = 4000, top_k: int = 5, min_score: float = 2.0
    ) -> tuple[str, int, list[str]]:
        """
        Search vault and compile injection text within budget.
        Returns (injection_text, tokens_used, source_refs).
        """
        return _compile_measured(self, query, budget, top_k, min_score, count_tokens)


def _compile_measured(
    index: VaultIndex,
    query: str,
    budget: int,
    top_k: int,
    min_score: float,
    count: Callable[[str], int],
) -> tuple[str, int, list[str]]:
    """Compile with *count*, which gives the cost of a text where it is sent."""
    from tokenpak.vault.search import _render_injection

    if budget <= 0 or top_k <= 0:
        return "", 0, []
    results = index._search(query, top_k=top_k, min_score=min_score, include_internal=True)

    return _render_injection(results, budget, count)


_MEASURED_COMPILERS[VaultIndex.compile_injection] = _compile_measured


# ---------------------------------------------------------------------------
# BM25 tokenizer — lru_cache gives 50x speedup on repeated queries
# ---------------------------------------------------------------------------


@lru_cache(maxsize=512)
def _bm25_tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9_]+", text.lower())


def _bm25_count_document(text: str) -> tuple[dict[str, int], int]:
    """Count document terms without retaining the document in the query LRU."""
    terms = re.findall(r"[a-z0-9_]+", text.lower())
    return _Counter(terms), len(terms)


@lru_cache(maxsize=512)
def _bm25_tokenize_query(query: str) -> list[str]:
    """Tokenize a search query with optional expansion (aliases + stems).

    Uses query_expansion when QUERY_EXPANSION_ENABLED is True and the module is
    available; falls back to plain tokenization otherwise.  Index-time tokenization
    always uses _bm25_tokenize so the two paths stay consistent: expansion terms
    that don't appear in the index score 0 and are harmlessly skipped.
    """
    if QUERY_EXPANSION_ENABLED and _QE_AVAILABLE:
        tokens = list(_qe_tokenize(query, mode="query"))
        return [t for t, _ in _qe_expand(tokens)]
    return _bm25_tokenize(query)


# ---------------------------------------------------------------------------
# Global vault index instance — lazy-loaded on first access
# ---------------------------------------------------------------------------
# LAZY-INIT: Do NOT instantiate or load anything at module import time.
# Importing vault_bridge triggered a >10s hang because VaultIndex.__init__
# reads the entire vault index from disk.  All three singletons are now
# initialised on first call to get_vault_index() / get_term_resolver() /
# get_capsule_builder(), which happens only when the proxy server actually
# starts handling requests — not during `import`.

_VAULT_INDEX: _VaultIndexBackend | None = None
_VAULT_INDEX_LOCK = threading.Lock()

# Explicit substitution seam for get_vault_index(). Callers that need to
# replace vault retrieval (test doubles, isolated embedding contexts) call
# set_vault_index_override() directly instead of assigning into this
# module's namespace. Distinct from _VAULT_INDEX above, which is the real
# lazily-initialized singleton.
_VAULT_INDEX_OVERRIDE: _VaultIndexBackend | None = None

_TERM_RESOLVER: TermResolver | None = None
_CAPSULE_BUILDER: CapsuleBuilder | None = None
_SINGLETONS_INITIALIZED = False
_SINGLETONS_LOCK = threading.Lock()


def _build_vault_index() -> _VaultIndexBackend:
    """Create the correct VaultIndex backend (sqlite or json_blocks)."""
    if RETRIEVAL_BACKEND == "sqlite":
        try:
            from tokenpak.vault.sqlite_backend import (
                SQLiteRetrievalBackend as _SQLiteBackend,
            )

            sqlite_index = _SQLiteBackend(VAULT_INDEX_PATH)
            print(f"  📦 Vault retrieval backend: sqlite ({VAULT_INDEX_PATH})")
            return sqlite_index
        except ImportError as _sqlite_err:
            print(
                f"  ⚠️  SQLite retrieval backend unavailable ({_sqlite_err}), falling back to json_blocks"
            )
    json_index = VaultIndex(VAULT_INDEX_PATH)
    print(f"  📦 Vault retrieval backend: json_blocks ({VAULT_INDEX_PATH})")
    return json_index


def _auto_reindex_root() -> tuple[Path | None, str]:
    """Return the vault source root the auto-reindex may crawl, or a reason.

    The reindex walks a directory tree and writes ``<root>/.tokenpak``. It
    runs only when vault injection is on and ``vault.source_root``
    (``TOKENPAK_VAULT_SOURCE_ROOT``) names an existing absolute directory
    whose ``.tokenpak`` is the configured ``VAULT_INDEX_PATH``. The root is
    never guessed from the index path. A root that is or contains the home
    directory, or that is, contains or sits inside a TokenPak home
    (``TOKENPAK_HOME``, ``~/.tpk``, ``~/.tokenpak``), is refused.
    """
    if VAULT_INJECTION_ENABLED is not True:
        return None, "vault injection is off"
    raw = VAULT_SOURCE_ROOT
    if not isinstance(raw, str) or not raw.strip():
        return None, "no vault source root is configured (vault.source_root)"
    try:
        configured = Path(raw.strip()).expanduser()
        if not configured.is_absolute():
            return None, "vault source root must be an absolute path"
        root = configured.resolve(strict=True)
        if not root.is_dir():
            return None, "vault source root is not a directory"
        user_home = Path.home().resolve()
        if root == user_home or user_home.is_relative_to(root):
            return None, "vault source root must not be or contain the home directory"
        from tokenpak import _paths

        for candidate in _paths.read_candidates():
            tp_home = candidate.expanduser().resolve()
            if root == tp_home or root.is_relative_to(tp_home) or tp_home.is_relative_to(root):
                return None, "vault source root must not overlap a TokenPak home"
        index_dir = Path(str(VAULT_INDEX_PATH)).expanduser().resolve()
        if index_dir != (root / ".tokenpak").resolve():
            return None, "vault.index_path is not <vault source root>/.tokenpak"
    except (OSError, ValueError, RuntimeError):
        return None, "vault source root cannot be resolved"
    return root, ""


def _init_singletons() -> None:
    """Initialize VAULT_INDEX, TERM_RESOLVER, and CAPSULE_BUILDER on first use."""
    global _VAULT_INDEX, _TERM_RESOLVER, _CAPSULE_BUILDER, _SINGLETONS_INITIALIZED

    with _SINGLETONS_LOCK:
        if _SINGLETONS_INITIALIZED:
            return

        # --- VaultIndex ---
        vault_index = _build_vault_index()
        _VAULT_INDEX = vault_index
        vault_index.maybe_reload()
        blocks = getattr(vault_index, "blocks", None)
        block_count = len(blocks) if isinstance(blocks, dict) else 0
        if block_count == 0:
            candidate_count = getattr(vault_index, "block_count", 0)
            block_count = candidate_count if isinstance(candidate_count, int) else 0
        print(f"  ✅ Vault index loaded: {block_count} blocks")

        # Start background reload timer
        def _vault_index_reload_timer() -> None:
            vault_index.maybe_reload()
            t = threading.Timer(VAULT_INDEX_RELOAD_INTERVAL, _vault_index_reload_timer)
            t.daemon = True
            t.start()

        _vault_index_reload_timer()

        # Start background auto-reindex timer (rebuilds index from source files).
        # It crawls a directory tree, so it runs only for an explicitly
        # configured vault source root while vault injection is on.
        reindex_root: Path | None = None
        if VAULT_AUTO_REINDEX_INTERVAL > 0:
            reindex_root, reindex_reason = _auto_reindex_root()
            # Say why when the user turned on injection or set a source root.
            if reindex_root is None and (VAULT_INJECTION_ENABLED or VAULT_SOURCE_ROOT):
                print(f"  ⏸ Auto-reindex off: {reindex_reason}", flush=True)
        if reindex_root is not None:
            vault_dir = reindex_root

            def _vault_auto_reindex_timer() -> None:
                try:
                    from tokenpak.vault.vault_health import VaultHealth

                    checker = VaultHealth(vault_dir=vault_dir)
                    result = checker.repair()
                    if result.success and result.log_entry and "Rebuilt" in str(result.log_entry):
                        print(f"  🔄 Auto-reindex: {result.index_entries} blocks", flush=True)
                        vault_index.maybe_reload()
                except Exception as e:
                    print(f"  ⚠️ Auto-reindex failed: {e}", flush=True)

                t = threading.Timer(VAULT_AUTO_REINDEX_INTERVAL, _vault_auto_reindex_timer)
                t.daemon = True
                t.start()

            # First auto-reindex check after the configured interval
            t_reindex = threading.Timer(VAULT_AUTO_REINDEX_INTERVAL, _vault_auto_reindex_timer)
            t_reindex.daemon = True
            t_reindex.start()
            print(f"  🔄 Auto-reindex: every {VAULT_AUTO_REINDEX_INTERVAL}s", flush=True)

        # --- Term Resolver ---
        try:
            from tokenpak.vault.semantic import (
                TermResolver,
                TermResolverConfig,
            )
        except ImportError:
            pass
        else:
            try:
                if TERM_RESOLVER_ENABLED:
                    _config = TermResolverConfig(
                        top_k=TERM_RESOLVER_TOP_K,
                        max_bytes_per_card=TERM_RESOLVER_MAX_BYTES,
                        enabled=True,
                    )
                    _TERM_RESOLVER = TermResolver(config=_config)
                    print(
                        f"  🔤 Term resolver initialized (top_k={TERM_RESOLVER_TOP_K}, enabled={TERM_RESOLVER_ENABLED})"
                    )
            except Exception as e:
                print(f"  ⚠️ Failed to initialize term resolver: {e}")

        # --- Capsule Builder ---
        try:
            from tokenpak.companion.capsules.builder import (
                CapsuleBuilder as _CapsuleBuilder,
            )

            _CAPSULE_BUILDER = _CapsuleBuilder(
                enabled=ENABLE_CAPSULE_BUILDER,
                min_block_chars=CAPSULE_MIN_CHARS,
                hot_window=CAPSULE_HOT_WINDOW,
            )
            print(
                f"  💊 Capsule builder loaded (enabled={ENABLE_CAPSULE_BUILDER}, min_chars={CAPSULE_MIN_CHARS})"
            )
        except ImportError as _cb_err:
            print(f"  ⚠️  Capsule builder unavailable: {_cb_err}")

        _SINGLETONS_INITIALIZED = True


def set_vault_index_override(index: _VaultIndexBackend | None) -> None:
    """Substitute the vault index ``get_vault_index()`` returns.

    This is the supported injection point for replacing vault retrieval
    without monkeypatching module globals — pass a test double (or a real
    alternate backend) explicitly. Passing ``None`` clears the override and
    resumes the normal lazily-initialized singleton.
    """
    global _VAULT_INDEX_OVERRIDE
    _VAULT_INDEX_OVERRIDE = index


def get_vault_index() -> _VaultIndexBackend:
    """Return the global VaultIndex, initialising on first call."""
    if _VAULT_INDEX_OVERRIDE is not None:
        return _VAULT_INDEX_OVERRIDE
    if not _SINGLETONS_INITIALIZED:
        _init_singletons()
    if _VAULT_INDEX is None:
        raise RuntimeError("vault index initialization did not produce a backend")
    return _VAULT_INDEX


def get_term_resolver() -> TermResolver | None:
    """Return the global TermResolver (may be None), initialising on first call."""
    if not _SINGLETONS_INITIALIZED:
        _init_singletons()
    return _TERM_RESOLVER


def get_capsule_builder() -> CapsuleBuilder | None:
    """Return the global CapsuleBuilder (may be None), initialising on first call."""
    if not _SINGLETONS_INITIALIZED:
        _init_singletons()
    return _CAPSULE_BUILDER


# ---------------------------------------------------------------------------
# Module-level aliases — kept for backward compatibility with callers that do
#   `from tokenpak.proxy.vault_bridge import VAULT_INDEX`
# These point to the lazy accessors; code that mutates these names directly
# will still see the correct object after first access.
# ---------------------------------------------------------------------------


_T = TypeVar("_T")


class _LazyAlias(Generic[_T]):
    """Descriptor-like proxy that forwards attribute access to the real singleton."""

    def __init__(self, getter: Callable[[], _T | None]) -> None:
        self._getter = getter

    def __getattr__(self, name: str) -> object:
        return cast(object, getattr(self._getter(), name))

    def __bool__(self) -> bool:
        obj = self._getter()
        return obj is not None

    def __repr__(self) -> str:
        return repr(self._getter())


# For callers using module-level names in the *same* module only.
# server.py imports these from tokenpak.proxy.bootstrap, not here —
# so backward-compat aliases are only needed for direct vault_bridge importers.
VAULT_INDEX = _LazyAlias(get_vault_index)
TERM_RESOLVER = _LazyAlias(get_term_resolver)
CAPSULE_BUILDER = _LazyAlias(get_capsule_builder)


# ---------------------------------------------------------------------------
# inject_vault_context — vault search + injection entry point (A2b transfer)
# ---------------------------------------------------------------------------


def _text_before_injection(adapter: FormatAdapter, body: bytes) -> tuple[str, str]:
    """The end of the system text that the adapter extends, and its separator.

    Only the shared adapter method joins the two in one string. Each other
    method sends the injection as a block of its own.
    """
    from tokenpak.proxy.adapters.base import FormatAdapter as _FormatAdapter

    target = getattr(adapter, "_delegate", adapter)
    method = getattr(type(target), "inject_system_context", None)
    if method is not _FormatAdapter.inject_system_context:
        return "", ""
    try:
        system = target.normalize(body).system
    except Exception:
        return "", ""
    if not isinstance(system, str) or not system:
        return "", ""
    # A tokenizer looks at the text near the join only. The same length modulo
    # four keeps the rounding of the character estimate.
    return system[-(64 + len(system) % 4) :], "\n\n"


def _retrieve_vault_context_with_text(
    body_bytes: bytes,
    adapter: FormatAdapter | None = None,
    *,
    request: ProxyRequest | None = None,
) -> tuple[bytes, int, list[str], str]:
    """
    Search vault index for relevant context and inject into the system prompt.
    Optionally resolves glossary terms and injects term cards.
    Returns (new_body_bytes, injected_tokens, source_refs, raw_injection_text).

    This private shape is consumed by the byte-preserved request pipeline. The
    public :func:`inject_vault_context` wrapper below retains its historical
    three-value return contract.
    """
    if request is not None:
        body_bytes = request.body
    # Lazy imports for proxy-layer dependencies (transferred to subpackages in A2c)
    from tokenpak.proxy.adapters.utils import _detect_adapter, extract_query_signal

    try:
        from tokenpak.proxy.bootstrap import SESSION as _runtime_session

        session: dict[str, object] = _runtime_session
    except ImportError:
        session = {}
    from tokenpak.vault.chunk_shaping import _inject_skeleton_into_blocks
    from tokenpak.vault.search import _compile_from_results, score_and_sort

    vault_idx = get_vault_index()
    if not vault_idx.available:
        return body_bytes, 0, [], ""

    _req_path = getattr(request, "url", "") or ""
    _req_headers = getattr(request, "headers", None) or {}
    active_adapter = adapter or _detect_adapter(_req_path, _req_headers, body_bytes)

    # --- Sub-step timing (surfaced in vault_stage.details via SESSION) ---
    _t = time.perf_counter()

    query = extract_query_signal(body_bytes, adapter=active_adapter)
    _t_query_ms = (time.perf_counter() - _t) * 1000

    if not query:
        return body_bytes, 0, [], ""

    term_resolver = get_term_resolver()

    system_end, separator = _text_before_injection(active_adapter, body_bytes)
    system_tokens = count_tokens(system_end) if system_end else 0

    def _cost(text: str) -> int:
        """Tokens that the request gains when the adapter adds *text*."""
        if not system_end:
            return count_tokens(text)
        return count_tokens(system_end + separator + text) - system_tokens

    # Resolve glossary terms (optional, feature-flagged)
    glossary_injection = ""
    room_for_retrieval = True
    if INJECT_BUDGET <= 0:
        return body_bytes, 0, [], ""
    _t2 = time.perf_counter()
    if term_resolver is not None and TERM_RESOLVER_ENABLED:
        try:
            resolution = term_resolver.resolve_terms(query)
            if resolution.injection_text and resolution.canonical_ids:
                # The resolver's estimate may use a different tokenizer. Keep a
                # definition whole, or leave it out.
                glossary = resolution.injection_text
                if _cost(glossary) <= INJECT_BUDGET:
                    room_for_retrieval = _cost(glossary + "\n\n") < INJECT_BUDGET
                    glossary_injection = glossary
        except Exception:
            pass  # The glossary is optional; retrieval goes on without it.
    _t_resolver_ms = (time.perf_counter() - _t2) * 1000

    _t3 = time.perf_counter()
    semantic_scorer: _SemanticScorer | None = None
    try:
        import tokenpak.proxy.bootstrap as runtime_proxy

        candidate_scorer = getattr(runtime_proxy, "SEMANTIC_SCORER", None)
        if callable(getattr(candidate_scorer, "score", None)):
            semantic_scorer = cast(_SemanticScorer, candidate_scorer)
    except Exception:
        pass

    # Augment mode: if a semantic scorer is configured, fuse BM25 + semantic scores.
    # An index with its own compiler can filter the text there, so its raw search
    # results are never rendered here. The scorer does not apply to it.
    measured = _measured_compiler(vault_idx)
    rescored: list[tuple[dict[str, object], float]] | None = None
    if room_for_retrieval and semantic_scorer is not None and measured is not None:
        try:
            bm25_results = vault_idx.search(
                query, top_k=INJECT_TOP_K * 2, min_score=INJECT_MIN_SCORE
            )
            rescored = []
            if bm25_results:
                block_ids = [
                    block_id
                    for block, _ in bm25_results
                    if isinstance((block_id := block.get("block_id")), str)
                ]
                semantic_scores = semantic_scorer.score(query, block_ids)
                mutable_results = [(dict(block), score) for block, score in bm25_results]
                rescored = score_and_sort(
                    mutable_results,
                    query=query,
                    semantic_scores=semantic_scores,
                )[:INJECT_TOP_K]
        except Exception as _sem_err:
            logging.warning("Semantic scorer failed, falling back to BM25: %s", _sem_err)
            rescored = None

    def _combined(text: str) -> str:
        return "\n\n".join(part for part in (glossary_injection, text) if part)

    def _combined_cost(text: str) -> int:
        return _cost(_combined(text))

    def _compile() -> tuple[str, list[str]]:
        """Return the retrieval text that fits beside the glossary, measured together."""
        if not room_for_retrieval:
            return "", []
        if rescored is not None:
            # Build injection from rescored results
            text, _, refs = _compile_from_results(rescored, INJECT_BUDGET, _combined_cost)
            return text, refs
        if measured is not None:
            text, _, refs = measured(
                vault_idx, query, INJECT_BUDGET, INJECT_TOP_K, INJECT_MIN_SCORE, _combined_cost
            )
            return text, refs

        # Another compiler measures its own text only, so give it all that the
        # glossary leaves. If the joined text is over the budget, ask once more
        # with that much less.
        def _ask(room: int) -> tuple[str, list[str]]:
            text, _, refs = vault_idx.compile_injection(
                query, budget=room, top_k=INJECT_TOP_K, min_score=INJECT_MIN_SCORE
            )
            return text, refs

        room = INJECT_BUDGET - (_cost(glossary_injection) if glossary_injection else 0)
        first = _ask(room)
        excess = _combined_cost(first[0]) - INJECT_BUDGET if first[0] else 0
        if excess <= 0:
            return first
        if room > excess:
            second = _ask(room - excess)
            if second[0] and _combined_cost(second[0]) <= INJECT_BUDGET:
                return second
        # The caller sends the ranked sources without the glossary.
        return first if _cost(first[0]) <= INJECT_BUDGET else ("", [])

    injection_text, source_refs = _compile()
    _t_bm25_ms = (time.perf_counter() - _t3) * 1000

    combined_injection = _combined(injection_text)
    if injection_text and _cost(combined_injection) > INJECT_BUDGET:
        # The backend did not leave room for the definition. Keep its ranked sources.
        combined_injection = injection_text
    if not combined_injection:
        return body_bytes, 0, [], ""
    combined_tokens = _cost(combined_injection)

    _t4 = time.perf_counter()
    if SKELETON_ENABLED:
        skeleton = _inject_skeleton_into_blocks(combined_injection)
        skeleton_tokens = _cost(skeleton)
        if skeleton and skeleton_tokens <= combined_tokens:
            combined_injection = skeleton
            combined_tokens = skeleton_tokens
    _t_skeleton_ms = (time.perf_counter() - _t4) * 1000

    _t5 = time.perf_counter()
    try:
        new_body = active_adapter.inject_system_context(body_bytes, combined_injection)
    except Exception:
        return body_bytes, 0, [], ""
    if new_body == body_bytes:
        from tokenpak.proxy.tool_schema_registry import numbers_would_change

        if numbers_would_change(body_bytes):
            raise _VaultNumberChange
        return body_bytes, 0, [], ""
    _t_inject_ms = (time.perf_counter() - _t5) * 1000

    _total_ms = (time.perf_counter() - _t) * 1000
    # Store sub-step breakdown in SESSION for /stats and trace enrichment
    session["vault_last_timing_ms"] = {
        "query_signal": round(_t_query_ms, 1),
        "term_resolver": round(_t_resolver_ms, 1),
        "bm25_search": round(_t_bm25_ms, 1),
        "skeleton": round(_t_skeleton_ms, 1),
        "inject_body": round(_t_inject_ms, 1),
        "total": round(_total_ms, 1),
    }

    return new_body, combined_tokens, source_refs, combined_injection


def _inject_vault_context_with_text(
    body_bytes: bytes,
    adapter: FormatAdapter | None = None,
    *,
    request: ProxyRequest | None = None,
) -> _InjectionResult:
    """Run vault retrieval within the configured bounded worker budget.

    A timed-out task may still finish in its daemon worker, but it continues to
    occupy one of two fixed slots until it does. This prevents abandoned work
    from piling up; callers beyond the bound receive ``retrieval_backlog``.
    """
    timeout_ms = max(1, int(RETRIEVAL_TIMEOUT_MS))
    retrieval_body = request.body if request is not None else body_bytes

    # Enforce subscription/byte-exact preservation and effective SDK cache-marker
    # policy even for direct vault_bridge callers that bypass pipeline.py.
    from tokenpak.proxy._sdk_transforms import configured as _sdk_configured
    from tokenpak.proxy.adapters.anthropic_adapter import _VAULT_ALLOW_CACHE_MARKERS
    from tokenpak.proxy.request import ROUTE_SDK

    if request is not None:
        from tokenpak.proxy.headers import _merge_repeated_header_items
        from tokenpak.proxy.passthrough import _classify_route
        from tokenpak.proxy.route_policy import get_policy, is_byte_exact_request

        req_url = getattr(request, "url", "") or ""
        merged_headers = dict(_merge_repeated_header_items(getattr(request, "headers", None) or {}))
        effective_route = _classify_route(req_url, merged_headers)
        if is_byte_exact_request(
            route=effective_route,
            headers=merged_headers,
            target_url=req_url,
        ):
            return retrieval_body, 0, [], ""
        eff_policy = get_policy(effective_route)
        if eff_policy.get("vault_injection") == "disabled":
            return retrieval_body, 0, [], ""
        default_allow_markers = bool(
            eff_policy.get(
                "vault_cache_markers", eff_policy.get("cache_control") != "client_managed"
            )
        )
    else:
        # Preserve three-state SdkTransforms.cache_markers semantics for direct
        # request-less callers: None retains legacy compatibility (conflict-safe
        # stable-prefix markers), True enables markers, and explicit False suppresses.
        default_allow_markers = _sdk_configured(ROUTE_SDK).cache_markers is not False

    effective_adapter = adapter
    if effective_adapter is None and request is not None:
        from tokenpak.proxy.adapters.utils import _detect_adapter

        effective_adapter = _detect_adapter(
            getattr(request, "url", "") or "",
            getattr(request, "headers", None) or {},
            retrieval_body,
        )

    marker_tok = None
    if _VAULT_ALLOW_CACHE_MARKERS.get() is None:
        marker_tok = _VAULT_ALLOW_CACHE_MARKERS.set(default_allow_markers)
    try:
        ctx = contextvars.copy_context()
        future = _RETRIEVAL_POOL.submit(
            lambda: ctx.run(
                _retrieve_vault_context_with_text,
                retrieval_body,
                adapter=effective_adapter,
                request=request,
            )
        )
    except _VaultRetrievalBacklog:
        _record_retrieval_skip("retrieval_backlog")
        raise
    finally:
        if marker_tok is not None:
            _VAULT_ALLOW_CACHE_MARKERS.reset(marker_tok)

    try:
        return future.result(timeout=timeout_ms / 1000)
    except _FutureTimeout:
        _record_retrieval_skip("retrieval_timeout", timeout_ms=timeout_ms)
        raise _VaultRetrievalTimeout(timeout_ms) from None
    except _VaultNumberChange:
        _record_retrieval_skip("number_would_change")
        raise


def inject_vault_context(
    body_bytes: bytes,
    adapter: FormatAdapter | None = None,
    *,
    request: ProxyRequest | None = None,
) -> tuple[bytes, int, list[str]]:
    """Search the vault and inject matching context into a request body.

    The three-value return shape is a public compatibility contract. Internal
    byte-preserved callers that also need the raw injection text use the
    private helper above.
    """
    original_body = request.body if request is not None else body_bytes
    try:
        new_body, injected_tokens, source_refs, _ = _inject_vault_context_with_text(
            body_bytes,
            adapter=adapter,
            request=request,
        )
    except (_VaultRetrievalTimeout, _VaultRetrievalBacklog, _VaultNumberChange):
        return original_body, 0, []
    return new_body, injected_tokens, source_refs

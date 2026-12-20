# SPDX-License-Identifier: Apache-2.0
"""Block Registry — SQLite-backed content versioning with optimized I/O.

Hardened for stability:
- Connection pooling with thread-local storage
- WAL mode + busy timeout for concurrent access
- Explicit cleanup hooks
- Graceful error recovery
"""

import atexit
import hashlib
import heapq
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING as TYPE_CHECKING  # Retain the v1.35 registry export.
from typing import Any, Dict, Generator, List, Optional
from urllib.parse import quote_from_bytes

logger = logging.getLogger(__name__)

# Global registry of all instances for cleanup
_REGISTRIES: List["BlockRegistry"] = []
_CLEANUP_REGISTERED = False

# Historical default: relative to the *current working directory*, so the
# proxy and the CLI could silently end up using different registry files
# depending on where they were launched from. Kept only as (a) the sentinel
# value CLI arg defaults still pass in, and (b) the legacy fallback location.
LEGACY_CWD_DB_PATH = ".tokenpak/registry.db"


def _default_registry_db_path(*, create_home: bool = True) -> str:
    """Resolve the default registry DB path, anchored to the home config dir.

    Resolution:
      1. ``<tokenpak home>/registry.db`` (via ``tokenpak._paths.home()``,
         which honors ``TOKENPAK_HOME``) when it exists — or when no legacy
         CWD-relative file exists either (fresh install).
      2. Legacy CWD-relative ``.tokenpak/registry.db`` as a *fallback read*
         when it exists, the canonical file is absent and no explicit
         profile is selected. A warning names both locations.
    """
    from tokenpak import _paths

    canonical = (_paths.write_home() if create_home else _paths.home()) / "registry.db"
    legacy = Path(LEGACY_CWD_DB_PATH)
    if (
        not os.environ.get(_paths.ENV_VAR, "").strip()
        and not canonical.exists()
        and legacy.exists()
    ):
        logger.warning(
            "using legacy CWD-relative registry DB %s; the canonical location "
            "is %s — move the file there to make it independent of the "
            "working directory",
            legacy.resolve(),
            canonical,
        )
        return str(legacy)
    # Create the home dir with the resolver's canonical permissions (0700)
    # rather than letting the caller's generic mkdir do it.
    if create_home:
        return str(_paths.ensure_home() / "registry.db")
    return str(canonical)


def _read_only_uri(path: "str | os.PathLike[str]") -> str:
    """Return a SQLite URI that opens ``path`` read-only, whatever its form.

    ``Path.as_uri()`` writes a UNC path as ``file://host/share``, which SQLite
    rejects as a URI authority, and an extended-length path (``\\\\?\\``) as
    ``file://%3F/...``. Keep the separators and drive colon as the operating
    system spells them and percent-encode every other byte that is not
    unreserved, so ``%``, ``?``, ``#``, spaces and non-ASCII names reach SQLite
    unchanged. A path that starts with ``/`` gets an empty authority, so a
    leading ``//`` stays part of the path.
    """
    text = quote_from_bytes(os.fsencode(path), safe="/\\:")
    return f"file:{'//' if text.startswith('/') else ''}{text}?mode=ro"


def _cleanup_all_registries() -> None:
    """Cleanup hook for process exit."""
    for reg in _REGISTRIES.copy():
        try:
            reg.close()
        except Exception:
            pass


@dataclass
class Block:
    """A processed content block."""

    path: str
    content_hash: str
    version: int
    file_type: str
    raw_tokens: int
    compressed_tokens: int
    compressed_content: str
    quality_score: float = 1.0
    importance: float = 5.0
    processed_at: float = field(default_factory=time.time)
    slice_id: str = ""
    provenance: Optional[object] = None  # Optional[Provenance] — avoid circular import

    def __post_init__(self) -> None:
        """Auto-generate slice_id if not provided."""
        if not self.slice_id:
            digest = hashlib.sha256(
                f"{self.path}:{self.content_hash}".encode("utf-8", "surrogatepass")
            ).hexdigest()[:8]
            self.slice_id = f"s_{digest}"


class BlockRegistry:
    """
    SQLite-backed registry with connection pooling and batch transactions.

    Optimizations:
    - Connection pooling (reuse instead of open/close per operation)
    - WAL mode for better concurrent read/write
    - Batch transaction context manager
    - Busy timeout for lock contention
    - Prepared statement caching (SQLite handles this)

    Stability:
    - Thread-local connections
    - Graceful cleanup on exit
    - Error recovery in transactions
    """

    def __init__(self, db_path: Optional[str] = None, *, read_only: bool = False) -> None:
        """Open an index. Read-only instances require an existing file and skip migrations."""
        global _CLEANUP_REGISTERED

        # None and the historical CWD-relative literal (which CLI arg
        # defaults still pass through) both mean "use the default": resolve
        # it against the home config dir so proxy and CLI agree on one file
        # regardless of working directory.
        if db_path is None or db_path == LEGACY_CWD_DB_PATH:
            db_path = _default_registry_db_path(create_home=not read_only)
        self.db_path = db_path
        self._reader_path: Path | None = None
        self._local = threading.local()
        self._closed = False
        if read_only:
            # Distinguish a missing file from access errors without creating it.
            path = Path(db_path)
            path.stat()
            self._reader_path = path.absolute()
        else:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            try:
                self._init_db()
            except Exception:
                self.close()
                raise

        # Register for cleanup
        _REGISTRIES.append(self)
        if not _CLEANUP_REGISTERED:
            atexit.register(_cleanup_all_registries)
            _CLEANUP_REGISTERED = True

    def _get_connection(self) -> sqlite3.Connection:
        """Get thread-local connection (pooling)."""
        if self._closed:
            raise RuntimeError("Registry is closed")

        if not hasattr(self._local, "conn") or self._local.conn is None:
            if self._reader_path is not None:
                reader = sqlite3.connect(
                    _read_only_uri(self._reader_path),
                    uri=True,
                    timeout=0.5,
                    check_same_thread=False,
                )
                self._local.conn = reader
                return reader
            conn = sqlite3.connect(
                self.db_path,
                check_same_thread=False,
                timeout=30.0,  # 30s busy timeout for lock contention
            )
            self._local.conn = conn
            # Performance pragmas
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA cache_size=-64000")  # 64MB cache
            conn.execute("PRAGMA busy_timeout=30000")  # 30s busy timeout
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA mmap_size=268435456")  # 256MB mmap
            # The text of a file must not stay in the database after its row.
            conn.execute("PRAGMA secure_delete=ON").fetchall()
        conn_obj: sqlite3.Connection = self._local.conn
        return conn_obj

    def _init_db(self) -> None:
        conn = self._get_connection()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS blocks (
                path TEXT PRIMARY KEY,
                content_hash TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                file_type TEXT NOT NULL,
                raw_tokens INTEGER NOT NULL,
                compressed_tokens INTEGER NOT NULL,
                compressed_content TEXT NOT NULL,
                quality_score REAL NOT NULL DEFAULT 1.0,
                importance REAL NOT NULL DEFAULT 5.0,
                processed_at REAL NOT NULL,
                slice_id TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_type ON blocks(file_type)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_hash ON blocks(content_hash)")
        # A legacy index needs the new column before SQLite can index it.
        if not any(col[1] == "slice_id" for col in conn.execute("PRAGMA table_info(blocks)")):
            try:
                conn.execute("ALTER TABLE blocks ADD COLUMN slice_id TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError as exc:
                # A concurrent writer may have completed the same migration.
                if "duplicate column name" not in str(exc):
                    raise
        conn.execute("CREATE INDEX IF NOT EXISTS idx_slice ON blocks(slice_id)")
        conn.commit()

    @contextmanager
    def batch_transaction(self) -> Generator[sqlite3.Connection, None, None]:
        """
        Context manager for batched writes.

        All operations within the context share one transaction,
        committing only at the end. ~60% faster for bulk indexing.

        Usage:
            with registry.batch_transaction() as conn:
                for file in files:
                    registry.add_block_batch(block, conn)
        """
        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")  # Acquire write lock early
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    def has_changed(self, path: str, content: str) -> bool:
        """Check if file content has changed since last processing."""
        new_hash = hashlib.sha256(content.encode("utf-8", "surrogatepass")).hexdigest()
        conn = self._get_connection()
        row = conn.execute(
            "SELECT content_hash FROM blocks WHERE path = ?", (self._path_parameter(path),)
        ).fetchone()
        if row is None:
            return True  # New file
        existing_hash: str = row[0]
        return existing_hash != new_hash

    @staticmethod
    def _path_parameter(path: str) -> str | bytes:
        """Bind strings as TEXT or surrogatepass BLOBs, and pass other values to SQLite."""
        if not isinstance(path, str):
            return path
        try:
            path.encode("utf-8")
        except UnicodeEncodeError:
            return path.encode("utf-8", "surrogatepass")
        return path

    @staticmethod
    def _decode_path(path: Any) -> Any:
        if isinstance(path, bytes):
            try:
                path.decode("utf-8")
            except UnicodeDecodeError:
                # Only reinterpret BLOBs in the form written by _path_parameter.
                try:
                    return path.decode("utf-8", "surrogatepass")
                except UnicodeDecodeError:
                    pass
        return path

    @staticmethod
    def _block_from_row(row: sqlite3.Row) -> Block:
        values = dict(row)
        values["path"] = BlockRegistry._decode_path(values["path"])
        return Block(**values)

    def add_block(self, block: Block) -> Block:
        """Add or update a block (auto-commit per call)."""
        conn = self._get_connection()
        block = self._upsert_block(block, conn)
        conn.commit()
        return block

    def add_block_batch(self, block: Block, conn: sqlite3.Connection) -> Block:
        """Add or update a block within a batch transaction (no auto-commit)."""
        return self._upsert_block(block, conn)

    def _upsert_block(self, block: Block, conn: sqlite3.Connection) -> Block:
        """Internal upsert logic using INSERT OR REPLACE for atomicity."""
        # Check existing version
        existing = conn.execute(
            "SELECT version FROM blocks WHERE path = ?", (self._path_parameter(block.path),)
        ).fetchone()

        if existing:
            block.version = existing[0] + 1
        else:
            block.version = 1

        # Use INSERT OR REPLACE for atomic upsert
        conn.execute(
            """
            INSERT OR REPLACE INTO blocks
                (path, content_hash, version, file_type, raw_tokens,
                 compressed_tokens, compressed_content, quality_score,
                 importance, processed_at, slice_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            (
                self._path_parameter(block.path),
                block.content_hash,
                block.version,
                block.file_type,
                block.raw_tokens,
                block.compressed_tokens,
                block.compressed_content,
                block.quality_score,
                block.importance,
                block.processed_at,
                block.slice_id,
            ),
        )

        return block

    def get_block(self, path: str) -> Optional[Block]:
        """Retrieve a block by path."""
        with closing(self._get_connection().cursor()) as cursor:
            cursor.row_factory = sqlite3.Row
            row = cursor.execute(
                "SELECT * FROM blocks WHERE path = ?", (self._path_parameter(path),)
            ).fetchone()
        return self._block_from_row(row) if row else None

    def list_blocks(self, file_type: Optional[str] = None) -> List[Block]:
        """List all blocks, optionally filtered by type."""
        with closing(self._get_connection().cursor()) as cursor:
            cursor.row_factory = sqlite3.Row
            if file_type:
                cursor.execute(
                    "SELECT * FROM blocks WHERE file_type = ? ORDER BY path", (file_type,)
                )
            else:
                cursor.execute("SELECT * FROM blocks ORDER BY path")
            return [self._block_from_row(row) for row in cursor]

    def search(self, query: str, top_k: int = 10) -> List[Block]:
        """Rank keyword hits in one pass, keeping at most top_k matching rows."""
        terms = query.lower().split()
        if not terms or top_k <= 0:
            return []

        with closing(self._get_connection().cursor()) as cursor:
            cursor.row_factory = sqlite3.Row

            def scored_rows() -> Iterator[tuple[int, sqlite3.Row]]:
                for row in cursor.execute("SELECT * FROM blocks"):
                    content = row["compressed_content"].lower()
                    path = self._decode_path(row["path"]).lower()
                    score = sum(1 for term in terms if term in content or term in path)
                    if score:
                        yield score, row

            # All scores have the same denominator. nlargest preserves scan
            # order on ties and only the winners need to become Blocks.
            winners = heapq.nlargest(top_k, scored_rows(), key=lambda pair: pair[0])
            return [self._block_from_row(row) for _, row in winners]

    def get_stats(self) -> Dict[str, Any]:
        """Get registry statistics."""
        conn = self._get_connection()
        stats = {}

        row = conn.execute("""
            SELECT COUNT(*), COALESCE(SUM(raw_tokens), 0),
                   COALESCE(SUM(compressed_tokens), 0)
            FROM blocks
        """).fetchone()
        stats["total_files"] = row[0]
        stats["total_raw_tokens"] = row[1]
        stats["total_compressed_tokens"] = row[2]
        stats["compression_ratio"] = round(row[1] / row[2], 2) if row[2] > 0 else 0

        type_rows = conn.execute("""
            SELECT file_type, COUNT(*), SUM(raw_tokens), SUM(compressed_tokens)
            FROM blocks GROUP BY file_type ORDER BY COUNT(*) DESC
        """).fetchall()
        stats["by_type"] = {
            r[0]: {"files": r[1], "raw_tokens": r[2], "compressed_tokens": r[3]} for r in type_rows
        }

        return stats

    def clear(self) -> None:
        """Clear all blocks."""
        conn = self._get_connection()
        conn.execute("DELETE FROM blocks")
        conn.commit()

    def close(self) -> None:
        """Close the connection pool."""
        if self._closed:
            return
        self._closed = True
        if hasattr(self._local, "conn") and self._local.conn:
            try:
                self._local.conn.close()
            except Exception:
                pass
            self._local.conn = None

        # Remove from global registry
        try:
            _REGISTRIES.remove(self)
        except ValueError:
            pass

    def __enter__(self) -> "BlockRegistry":
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

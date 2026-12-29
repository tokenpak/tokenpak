"""The forecast readers do not collect monitor.db descriptors.

While the proxy's ledger writer holds ``monitor.db`` open, SQLite's unix VFS
keeps the descriptor of a closed connection for reuse by the next connection
opened in the same mode (read-write or read-only), so the process's
``monitor.db`` descriptor count is the writer plus the most connections ever
open at once in each mode. The spend guard reads the ledger with ``mode=ro``,
so one such descriptor is there in each proxy. The forecast readers use the
same mode and share it. That mode also keeps the ``-wal`` of a ledger that no
program has open.
"""

from __future__ import annotations

import errno
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.proxy import (
    forecast_endpoint,
    session_forecast_calibration,
    time_forecast_calibration,
)

READERS = [session_forecast_calibration, time_forecast_calibration, forecast_endpoint]
PROC_FDS = Path("/proc/self/fd")


def _db_fds(path: Path) -> int:
    real_path = os.fspath(path.resolve(strict=True))
    try:
        names = os.listdir(PROC_FDS)
    except (FileNotFoundError, PermissionError) as exc:
        pytest.skip(f"cannot list {PROC_FDS}: {exc}")
    count = 0
    for name in names:
        try:
            if os.readlink(PROC_FDS / name) == real_path:
                count += 1
        except FileNotFoundError:
            # The descriptor used by listdir is already closed.
            pass
    return count


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires Linux /proc/self/fd")
@pytest.mark.parametrize("symlinked", [False, True], ids=["direct", "symlink"])
@pytest.mark.parametrize("module", READERS, ids=lambda m: m.__name__.rsplit(".", 1)[1])
def test_readers_share_one_read_only_descriptor(tmp_path, module, symlinked) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_db = real_dir / "monitor.db"
    db = real_db
    if symlinked:
        alias = tmp_path / "alias"
        try:
            alias.symlink_to(real_dir, target_is_directory=True)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM, errno.ENOSYS, errno.EOPNOTSUPP):
                pytest.skip(f"cannot create a directory symlink: {exc}")
            raise
        assert alias.is_symlink()
        db = alias / real_db.name

    with closing(sqlite3.connect(real_db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, session_id TEXT)")
        writer.execute("INSERT INTO requests (session_id) VALUES ('s')")
        writer.commit()
        assert db.resolve(strict=True) == real_db.resolve(strict=True)
        assert _db_fds(db) == 1

        with closing(sqlite3.connect(real_db)) as other:
            assert other.execute("SELECT COUNT(*) FROM requests").fetchone() == (1,)
        assert _db_fds(db) == 2

        for _ in range(5):
            with closing(module._connect_ro(os.fspath(db))) as conn:
                assert conn.execute("SELECT COUNT(*) FROM requests").fetchone() == (1,)
                opened_db = conn.execute("PRAGMA database_list").fetchone()[2]
                assert real_db.samefile(opened_db)
            # The one that all mode=ro readers of the process share.
            assert _db_fds(db) == 3


@pytest.mark.parametrize("module", READERS, ids=lambda m: m.__name__.rsplit(".", 1)[1])
def test_readers_cannot_write(tmp_path, module) -> None:
    db = tmp_path / "monitor.db"
    with closing(sqlite3.connect(db)) as setup:
        setup.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY)")
        setup.execute("INSERT INTO requests DEFAULT VALUES")
        setup.commit()

    with closing(module._connect_ro(os.fspath(db))) as conn:
        assert conn.execute("SELECT id FROM requests").fetchall() == [(1,)]
        with pytest.raises(sqlite3.OperationalError, match="readonly database"):
            conn.execute("INSERT INTO requests DEFAULT VALUES")
        assert conn.execute("SELECT id FROM requests").fetchall() == [(1,)]


@pytest.mark.parametrize("module", READERS, ids=lambda m: m.__name__.rsplit(".", 1)[1])
def test_readers_cannot_create_missing_database(tmp_path, module) -> None:
    missing = tmp_path / "absent.db"
    assert not missing.exists()
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        module._connect_ro(os.fspath(missing)).close()
    assert not missing.exists()

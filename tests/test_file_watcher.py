"""Tests for tokenpak index --watch (VaultWatcher / WatcherConfig)."""

from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from tokenpak.vault.watcher import (
    DEFAULT_IGNORE_PATTERNS,
    VaultWatcher,
    WatcherConfig,
    WatcherStats,
)

# ---------------------------------------------------------------------------
# WatcherConfig
# ---------------------------------------------------------------------------


class TestWatcherConfig:
    def test_defaults(self, tmp_path):
        cfg = WatcherConfig(watch_paths=[str(tmp_path)])
        assert cfg.debounce_ms == 500
        assert cfg.recursive is True
        assert cfg.db_path is None
        assert cfg.ignore_patterns == DEFAULT_IGNORE_PATTERNS

    def test_custom_values(self, tmp_path):
        cfg = WatcherConfig(
            watch_paths=[str(tmp_path)],
            debounce_ms=200,
            recursive=False,
            ignore_patterns=["*.log"],
            db_path="/tmp/test.db",
        )
        assert cfg.debounce_ms == 200
        assert cfg.recursive is False
        assert cfg.ignore_patterns == ["*.log"]
        assert cfg.db_path == "/tmp/test.db"


# ---------------------------------------------------------------------------
# WatcherStats
# ---------------------------------------------------------------------------


class TestWatcherStats:
    def test_initial_values(self):
        s = WatcherStats()
        assert s.events_received == 0
        assert s.reindexes_triggered == 0
        assert s.files_reindexed == 0

    def test_uptime(self):
        s = WatcherStats()
        time.sleep(0.05)
        assert s.uptime_seconds() >= 0.04


# ---------------------------------------------------------------------------
# _should_ignore
# ---------------------------------------------------------------------------


class TestShouldIgnore:
    def _watcher(self, tmp_path):
        cfg = WatcherConfig(watch_paths=[str(tmp_path)])
        return VaultWatcher(cfg)

    def test_ignores_pyc(self, tmp_path):
        w = self._watcher(tmp_path)
        assert w._should_ignore("/some/path/module.pyc")

    def test_ignores_pycache_dir(self, tmp_path):
        w = self._watcher(tmp_path)
        assert w._should_ignore("/project/__pycache__/mod.pyc")

    def test_ignores_git(self, tmp_path):
        w = self._watcher(tmp_path)
        assert w._should_ignore("/project/.git/COMMIT_EDITMSG")

    def test_does_not_ignore_py(self, tmp_path):
        w = self._watcher(tmp_path)
        assert not w._should_ignore("/project/main.py")

    def test_does_not_ignore_md(self, tmp_path):
        w = self._watcher(tmp_path)
        assert not w._should_ignore("/project/README.md")

    def test_custom_ignore_patterns(self, tmp_path):
        cfg = WatcherConfig(watch_paths=[str(tmp_path)], ignore_patterns=["*.log", "secrets"])
        w = VaultWatcher(cfg)
        assert w._should_ignore("/var/app.log")
        assert w._should_ignore("/project/secrets/token.txt")
        assert not w._should_ignore("/project/main.py")


# ---------------------------------------------------------------------------
# _on_fs_event / debounce
# ---------------------------------------------------------------------------


class TestOnFsEvent:
    def test_event_increments_counter(self, tmp_path):
        cfg = WatcherConfig(watch_paths=[str(tmp_path)])
        w = VaultWatcher(cfg)
        w._on_fs_event("/tmp/test.py")
        assert w._stats.events_received == 1
        w._on_fs_event("/tmp/other.py")
        assert w._stats.events_received == 2

    def test_pending_populated(self, tmp_path):
        cfg = WatcherConfig(watch_paths=[str(tmp_path)])
        w = VaultWatcher(cfg)
        w._on_fs_event("/tmp/test.py")
        with w._debounce_lock:
            assert "/tmp/test.py" in w._pending

    def test_ignored_file_not_counted(self, tmp_path):
        cfg = WatcherConfig(watch_paths=[str(tmp_path)])
        w = VaultWatcher(cfg)
        # .pyc should be ignored by _should_ignore but _on_fs_event
        # doesn't filter — caller (Handler) filters first
        # so direct call still registers:
        w._on_fs_event("/tmp/file.pyc")
        assert w._stats.events_received == 1


# ---------------------------------------------------------------------------
# status()
# ---------------------------------------------------------------------------


class TestStatus:
    def test_status_not_running(self, tmp_path):
        cfg = WatcherConfig(watch_paths=[str(tmp_path)])
        w = VaultWatcher(cfg)
        s = w.status()
        assert s["running"] is False
        assert str(tmp_path.resolve()) in s["watched_paths"]
        assert s["debounce_ms"] == 500
        assert s["events_received"] == 0
        assert s["reindexes_triggered"] == 0
        assert s["files_reindexed"] == 0

    def test_status_keys(self, tmp_path):
        cfg = WatcherConfig(watch_paths=[str(tmp_path)])
        w = VaultWatcher(cfg)
        s = w.status()
        for key in (
            "running",
            "watched_paths",
            "debounce_ms",
            "uptime_seconds",
            "events_received",
            "reindexes_triggered",
            "files_reindexed",
        ):
            assert key in s


# ---------------------------------------------------------------------------
# start / stop (mocked watchdog)
# ---------------------------------------------------------------------------


class TestStartStop:
    def _make_mock_watchdog(self):
        mock_observer = MagicMock()
        mock_observer.is_alive.return_value = True

        mock_event_class = MagicMock()

        modules = {
            "watchdog": MagicMock(),
            "watchdog.observers": MagicMock(Observer=MagicMock(return_value=mock_observer)),
            "watchdog.events": MagicMock(FileSystemEventHandler=object),
        }
        return modules, mock_observer

    def test_start_schedules_observer(self, tmp_path):
        modules, mock_observer = self._make_mock_watchdog()
        with patch.dict("sys.modules", modules):
            cfg = WatcherConfig(watch_paths=[str(tmp_path)])
            w = VaultWatcher(cfg)
            w.start(blocking=False)
            mock_observer.schedule.assert_called_once()
            mock_observer.start.assert_called_once()
            w.stop()

    def test_stop_joins_observer(self, tmp_path):
        modules, mock_observer = self._make_mock_watchdog()
        with patch.dict("sys.modules", modules):
            cfg = WatcherConfig(watch_paths=[str(tmp_path)])
            w = VaultWatcher(cfg)
            w.start(blocking=False)
            w.stop()
            mock_observer.stop.assert_called_once()
            mock_observer.join.assert_called_once()
            assert not w.is_running

    def test_start_missing_watchdog_raises(self, tmp_path):
        with patch.dict(
            "sys.modules", {"watchdog": None, "watchdog.observers": None, "watchdog.events": None}
        ):
            cfg = WatcherConfig(watch_paths=[str(tmp_path)])
            w = VaultWatcher(cfg)
            with pytest.raises((RuntimeError, ImportError)):
                w.start()


@pytest.mark.parametrize("name", ["high\ud800", "low\udc00", "nul\x00", "missing", "file/child"])
@pytest.mark.parametrize(
    "entrypoint", ["init", "start", "status", "_load_ignore_files", "_run_blocking"]
)
@pytest.mark.timeout(5)
def test_unresolvable_watch_paths_are_controlled(tmp_path, name, entrypoint):
    """Use real OS resolution, including surrogates that surrogateescape cannot encode."""
    (tmp_path / "file").write_text("not a directory", encoding="utf-8")
    invalid_path = str(tmp_path / name)
    config = WatcherConfig(watch_paths=[str(tmp_path)])
    watcher = VaultWatcher(config)
    config.watch_paths.append(invalid_path)
    modules, observer = TestStartStop()._make_mock_watchdog()
    try:
        with patch.dict("sys.modules", modules), pytest.raises(ValueError) as error:
            if entrypoint == "init":
                VaultWatcher(config)
            else:
                getattr(watcher, entrypoint)()
        assert type(error.value) is ValueError
        assert "watch_paths" in str(error.value)
        assert ascii(invalid_path) in str(error.value)
        str(error.value).encode("utf-8")
        assert not watcher.is_running
        observer.schedule.assert_not_called()
        observer.start.assert_not_called()
        assert watcher._debounce_thread is None
    finally:
        watcher.stop()
        watcher.stop()
    assert not watcher.is_running


@pytest.mark.parametrize("failure", [PermissionError, RuntimeError, ValueError])
@pytest.mark.parametrize(
    "entrypoint", ["init", "start", "status", "_load_ignore_files", "_run_blocking"]
)
@pytest.mark.timeout(5)
def test_watch_path_resolution_errors_name_field(tmp_path, failure, entrypoint):
    config = WatcherConfig(watch_paths=[str(tmp_path)])
    watcher = VaultWatcher(config)
    modules, observer = TestStartStop()._make_mock_watchdog()
    cause = failure("resolution refused \ud800")
    try:
        with (
            patch.dict("sys.modules", modules),
            patch.object(Path, "resolve", side_effect=cause),
            pytest.raises(ValueError) as error,
        ):
            if entrypoint == "init":
                VaultWatcher(config)
            else:
                getattr(watcher, entrypoint)()
        assert type(error.value) is ValueError
        assert "watch_paths" in str(error.value)
        assert error.value.__cause__ is cause
        str(error.value).encode("utf-8")
        assert not watcher.is_running
        observer.schedule.assert_not_called()
        observer.start.assert_not_called()
    finally:
        watcher.stop()


@pytest.mark.parametrize(
    "value", [None, 0, -1, 0.5, float("nan"), float("inf"), True, [], {}, object(), b"."]
)
def test_non_path_entries_remain_type_errors(value):
    with pytest.raises(TypeError):
        VaultWatcher(WatcherConfig(watch_paths=[value]))


@pytest.mark.parametrize(
    "kind", ["str", "path", "pathlike", "empty", "dot", "zero", "negative", "padded"]
)
def test_supported_watch_path_shapes(tmp_path, kind, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / {"zero": "0", "negative": "-0", "padded": " 0 "}.get(kind, "café")
    folder.mkdir()

    class StringPath:
        def __fspath__(self):
            return str(folder)

    value = {
        "str": str(folder),
        "path": folder,
        "pathlike": StringPath(),
        "empty": "",
        "dot": ".",
    }.get(kind, str(folder))
    expected = tmp_path if kind in ("empty", "dot") else folder
    watcher = VaultWatcher(WatcherConfig(watch_paths=[value]))
    assert watcher.status()["watched_paths"] == [str(expected.resolve())]
    watcher.stop()


def test_empty_watch_paths_remain_supported():
    watcher = VaultWatcher(WatcherConfig(watch_paths=[]))
    assert watcher.status()["watched_paths"] == []
    watcher.stop()


@pytest.mark.parametrize("name", ["café", "東京"])
@pytest.mark.timeout(5)
def test_unicode_watch_paths_lifecycle(tmp_path, name, monkeypatch, capsys):
    folder = tmp_path / name
    folder.mkdir()
    (folder / ".gitignore").write_text("*.log\n", encoding="utf-8")
    modules, observer = TestStartStop()._make_mock_watchdog()
    watcher = VaultWatcher(WatcherConfig(watch_paths=[str(folder)]))
    assert watcher._should_ignore(str(folder / "app.log"))
    monkeypatch.setattr("tokenpak.vault.watcher.signal.signal", lambda *args: None)
    monkeypatch.setattr("tokenpak.vault.watcher.time.sleep", lambda _: watcher.stop())
    with patch.dict("sys.modules", modules), patch("tokenpak.vault.watcher.threading.Thread"):
        try:
            watcher.start(blocking=True)
            assert watcher.status()["watched_paths"] == [str(folder.resolve())]
            assert name in capsys.readouterr().out
            assert observer.schedule.call_args.args[1] == str(folder.resolve())
            observer.start.assert_called_once()
        finally:
            watcher.stop()
    assert not watcher.is_running


@pytest.mark.timeout(5)
def test_blocking_resolution_failure_stops_started_observer(tmp_path):
    folder = tmp_path / "watched"
    folder.mkdir()
    watcher = VaultWatcher(WatcherConfig(watch_paths=[str(folder)]))
    modules, observer = TestStartStop()._make_mock_watchdog()
    with patch.dict("sys.modules", modules), patch("tokenpak.vault.watcher.threading.Thread"):
        try:
            watcher.start()
            assert watcher.is_running
            folder.rmdir()
            with pytest.raises(ValueError, match="watch_paths"):
                watcher._run_blocking()
            assert not watcher.is_running
            observer.stop.assert_called_once()
            observer.join.assert_called_once()
            assert watcher._observer is None
        finally:
            watcher.stop()


# ---------------------------------------------------------------------------
# _reindex (integration-lite with mocked registry)
# ---------------------------------------------------------------------------


class TestReindex:
    def test_reindex_persists_created_and_updated_blocks(self, tmp_path):
        from tokenpak.compression.processors import get_processor
        from tokenpak.core.registry import BlockRegistry
        from tokenpak.core.tokens import count_tokens

        file_path = tmp_path / "notes.md"
        db_path = str(tmp_path / "registry.db")
        cfg = WatcherConfig(watch_paths=[str(tmp_path)], db_path=db_path)
        called = []
        watcher = VaultWatcher(cfg, on_change=called.append)
        processor = get_processor("text")
        assert processor is not None

        for version, content in enumerate(("First note.", "Second note."), start=1):
            file_path.write_text(content, encoding="utf-8")
            watcher._reindex([str(file_path)])

            with BlockRegistry(db_path) as registry:
                block = registry.get_block(str(file_path))
            assert block is not None
            compressed = processor.process(content, str(file_path))
            assert block.path == str(file_path)
            assert block.version == version
            assert block.content_hash == hashlib.sha256(content.encode("utf-8")).hexdigest()
            assert block.file_type == "text"
            assert block.raw_tokens == count_tokens(content)
            assert block.compressed_tokens == count_tokens(compressed)
            assert block.compressed_content == compressed

        assert called == [str(file_path)] * 2
        assert watcher._stats.files_reindexed == 2

    @pytest.mark.parametrize("write_error", [None, OSError("write failed")])
    def test_reindex_closes_registry(self, tmp_path, caplog, write_error):
        from tokenpak.core.registry import BlockRegistry

        file_path = tmp_path / "notes.md"
        file_path.write_text("First note.", encoding="utf-8")
        db_path = str(tmp_path / "registry.db")
        watcher = VaultWatcher(WatcherConfig(watch_paths=[str(tmp_path)], db_path=db_path))

        with BlockRegistry(db_path) as writer:
            with (
                patch("tokenpak.core.registry.BlockRegistry", return_value=writer),
                patch.object(writer, "add_block", side_effect=write_error),
            ):
                watcher._reindex([str(file_path)])
            if write_error:
                assert "Reindex error: write failed" in caplog.text
                assert watcher._stats.files_reindexed == 0
            else:
                assert watcher._stats.files_reindexed == 1
            with pytest.raises(RuntimeError, match="Registry is closed"):
                writer.get_block(str(file_path))

    def test_reindex_skips_nonexistent(self, tmp_path):
        cfg = WatcherConfig(watch_paths=[str(tmp_path)])
        w = VaultWatcher(cfg)
        w._reindex([str(tmp_path / "ghost.py")])
        assert w._stats.files_reindexed == 0

    def test_reindex_skips_unknown_extension(self, tmp_path):
        f = tmp_path / "binary.xyz"
        f.write_text("data")
        cfg = WatcherConfig(watch_paths=[str(tmp_path)])
        w = VaultWatcher(cfg)
        w._reindex([str(f)])
        assert w._stats.files_reindexed == 0

    def test_reindex_triggers_on_change_callback(self, tmp_path):
        f = tmp_path / "script.py"
        f.write_text("print('hello')")

        called = []
        cfg = WatcherConfig(watch_paths=[str(tmp_path)])

        mock_registry = MagicMock()
        mock_registry.has_changed.return_value = True

        mock_processor = MagicMock()
        mock_processor.process.return_value = "print('hello')"

        # Import paths follow the modular tree — these previously
        # patched `tokenpak.{registry,processors,tokens}.*` which were the
        # pre-refactor monolith locations. The watcher's `_reindex()` now
        # imports from `tokenpak.core.registry`, `tokenpak.compression.processors`,
        # and `tokenpak.telemetry.tokens`. Patches updated to match.
        with (
            patch("tokenpak.core.registry.BlockRegistry", return_value=mock_registry),
            patch("tokenpak.compression.processors.get_processor", return_value=mock_processor),
            patch("tokenpak.telemetry.tokens.count_tokens", return_value=5),
        ):
            w = VaultWatcher(cfg, on_change=called.append)
            w._reindex([str(f)])

        assert str(f) in called

    def test_reindex_skips_unchanged_files(self, tmp_path):
        f = tmp_path / "script.py"
        f.write_text("x = 1")

        cfg = WatcherConfig(watch_paths=[str(tmp_path)])
        mock_registry = MagicMock()
        mock_registry.has_changed.return_value = False  # no change

        with (
            patch("tokenpak.core.registry.BlockRegistry", return_value=mock_registry),
            patch("tokenpak.compression.processors.get_processor", return_value=MagicMock()),
        ):
            w = VaultWatcher(cfg)
            w._reindex([str(f)])

        assert w._stats.files_reindexed == 0

    def test_reindex_increments_stats(self, tmp_path):
        f = tmp_path / "module.py"
        f.write_text("def foo(): pass")

        cfg = WatcherConfig(watch_paths=[str(tmp_path)])
        mock_registry = MagicMock()
        mock_registry.has_changed.return_value = True
        mock_processor = MagicMock()
        mock_processor.process.return_value = "def foo(): pass"

        with (
            patch("tokenpak.core.registry.BlockRegistry", return_value=mock_registry),
            patch("tokenpak.compression.processors.get_processor", return_value=mock_processor),
            patch("tokenpak.telemetry.tokens.count_tokens", return_value=3),
        ):
            w = VaultWatcher(cfg)
            w._reindex([str(f)])

        assert w._stats.reindexes_triggered == 1
        assert w._stats.files_reindexed == 1


# ---------------------------------------------------------------------------
# CLI integration — tokenpak index --watch arg parsing
# ---------------------------------------------------------------------------


class TestCLIWatchArg:
    def test_watch_flag_present_in_parser(self):
        """Ensure the CLI parser accepts --watch without error."""
        from tokenpak.cli import build_parser

        parser = build_parser()
        args = parser.parse_args(["index", "/tmp", "--watch"])
        assert args.watch is True

    def test_watch_false_by_default(self):
        from tokenpak.cli import build_parser

        parser = build_parser()
        args = parser.parse_args(["index", "/tmp"])
        assert args.watch is False

    def test_debounce_default(self):
        from tokenpak.cli import build_parser

        parser = build_parser()
        args = parser.parse_args(["index", "/tmp", "--watch"])
        assert args.debounce == 500

    def test_debounce_custom(self):
        from tokenpak.cli import build_parser

        parser = build_parser()
        args = parser.parse_args(["index", "/tmp", "--watch", "--debounce", "250"])
        assert args.debounce == 250


# ---------------------------------------------------------------------------
# .gitignore and .tokenpakignore support
# ---------------------------------------------------------------------------


class TestIgnoreFiles:
    def test_load_gitignore_patterns(self, tmp_path):
        gi = tmp_path / ".gitignore"
        gi.write_text("*.log\nbuild/\n# comment\n\n.env\n")
        cfg = WatcherConfig(watch_paths=[str(tmp_path)], use_gitignore=True)
        w = VaultWatcher(cfg)
        assert w._should_ignore(str(tmp_path / "app.log"))
        assert w._should_ignore(str(tmp_path / "build" / "app.py"))
        assert w._should_ignore(str(tmp_path / ".env"))
        # Comments and blanks are excluded
        assert not w._should_ignore(str(tmp_path / "# comment"))
        assert not w._should_ignore(str(tmp_path / "app.py"))

    def test_load_tokenpakignore_patterns(self, tmp_path):
        tpi = tmp_path / ".tokenpakignore"
        tpi.write_text("secrets/\n*.key\n")
        cfg = WatcherConfig(watch_paths=[str(tmp_path)], use_tokenpakignore=True)
        w = VaultWatcher(cfg)
        assert w._should_ignore(str(tmp_path / "secrets" / "app.py"))
        assert w._should_ignore(str(tmp_path / "a.key"))

    def test_gitignore_patterns_applied_in_should_ignore(self, tmp_path):
        gi = tmp_path / ".gitignore"
        gi.write_text("*.log\n")
        cfg = WatcherConfig(watch_paths=[str(tmp_path)], use_gitignore=True)
        w = VaultWatcher(cfg)
        assert w._should_ignore(str(tmp_path / "app.log"))
        assert not w._should_ignore(str(tmp_path / "app.py"))

    def test_tokenpakignore_patterns_applied(self, tmp_path):
        tpi = tmp_path / ".tokenpakignore"
        tpi.write_text("*.key\n")
        cfg = WatcherConfig(watch_paths=[str(tmp_path)], use_tokenpakignore=True)
        w = VaultWatcher(cfg)
        assert w._should_ignore(str(tmp_path / "secret.key"))
        assert not w._should_ignore(str(tmp_path / "secret.py"))

    def test_disable_gitignore(self, tmp_path):
        gi = tmp_path / ".gitignore"
        gi.write_text("*.log\n")
        cfg = WatcherConfig(watch_paths=[str(tmp_path)], use_gitignore=False)
        w = VaultWatcher(cfg)
        # Pattern not applied — .log is not ignored via gitignore
        # (default patterns don't include *.log)
        assert not w._should_ignore(str(tmp_path / "app.log"))

    def test_missing_ignore_files_ok(self, tmp_path):
        # No .gitignore or .tokenpakignore present — should not raise
        cfg = WatcherConfig(
            watch_paths=[str(tmp_path)], use_gitignore=True, use_tokenpakignore=True
        )
        w = VaultWatcher(cfg)
        assert not w._should_ignore(str(tmp_path / "app.log"))

    def test_negation_lines_include_a_file_again(self, tmp_path):
        gi = tmp_path / ".gitignore"
        gi.write_text("*.log\n!important.log\n")
        cfg = WatcherConfig(watch_paths=[str(tmp_path)], use_gitignore=True)
        w = VaultWatcher(cfg)
        assert not w._should_ignore(str(tmp_path / "important.log"))
        assert w._should_ignore(str(tmp_path / "app.log"))

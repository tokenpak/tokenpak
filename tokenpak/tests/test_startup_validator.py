"""Tests for tokenpak.core.startup_validator."""

import logging

import pytest

from tokenpak.core.startup_validator import setup_validation_logging, validate_on_startup


@pytest.fixture
def path(tmp_path, monkeypatch):
    """The configuration file in effect. It does not exist yet."""
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.setattr(logging.getLogger("tokenpak.startup"), "propagate", True)
    return tmp_path / "config.yaml"


@pytest.mark.parametrize("text", [None, "", "port: 9000\n"])
@pytest.mark.parametrize("warn_only", [True, False])
def test_a_right_or_no_file_gives_no_message(path, caplog, text, warn_only):
    if text is not None:
        path.write_text(text)
    assert validate_on_startup(warn_only=warn_only) is True
    assert caplog.records == []


@pytest.mark.parametrize("named", [True, False])
def test_a_wrong_value_is_logged_and_stops_only_the_strict_start(path, caplog, named):
    path.write_text("port: abc\ncache_ttl: abc\n")
    where = str(path) if named else None
    assert validate_on_startup(where) is True
    assert [record.levelname for record in caplog.records] == ["WARNING", "WARNING"]
    assert "port: port must be an integer" in caplog.text and "cache_ttl" in caplog.text
    caplog.clear()
    with pytest.raises(ValueError, match="2 error"):
        validate_on_startup(where, warn_only=False)
    assert [record.levelname for record in caplog.records] == ["ERROR", "ERROR"]


@pytest.mark.parametrize(("text", "error"), [("a: [\n", ValueError), (None, FileNotFoundError)])
def test_a_file_that_cannot_be_read(path, caplog, text, error):
    if text is not None:
        path.write_text(text)
    assert validate_on_startup(str(path)) is True
    assert "cannot be read" in caplog.text
    with pytest.raises(error):
        validate_on_startup(str(path), warn_only=False)


class TestSetupValidationLogging:
    """Tests for logging setup."""

    def test_setup_validation_logging_default(self):
        """setup_validation_logging() configures logger with defaults."""
        setup_validation_logging()

        # Logger should exist and have handlers
        logger = logging.getLogger("tokenpak.startup")
        assert len(logger.handlers) > 0

    def test_setup_validation_logging_custom_level(self):
        """setup_validation_logging() accepts custom log level."""
        setup_validation_logging(log_level="DEBUG")

        logger = logging.getLogger("tokenpak.startup")
        # At least one handler should be at DEBUG level or lower
        assert any(h.level <= logging.DEBUG for h in logger.handlers)

    def test_setup_validation_logging_invalid_level(self):
        """Invalid log level defaults to INFO."""
        # Should not raise
        setup_validation_logging(log_level="INVALID")

        logger = logging.getLogger("tokenpak.startup")
        assert logger.level == logging.INFO

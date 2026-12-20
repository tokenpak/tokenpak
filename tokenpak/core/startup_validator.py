"""
The check of the configuration file for a program that starts the proxy itself.

It finds the wrong values that also stop ``tokenpak start``. The complete check is
``tokenpak config validate``; ``core`` cannot use it, because it needs the proxy.

Usage:
    from tokenpak.core.startup_validator import validate_on_startup

    validate_on_startup()  # Logs the problems, never raises an exception.
"""

from __future__ import annotations

__all__ = (
    "setup_validation_logging",
    "validate_on_startup",
)

import logging
import sys
from pathlib import Path
from typing import Optional

from tokenpak.core.config_loader import config_read_path

logger = logging.getLogger("tokenpak.startup")


def validate_on_startup(config_path: Optional[str] = None, warn_only: bool = True) -> bool:
    """
    Check the configuration file and log its problems.

    Args:
        config_path: The file (default: the one in effect; none is right too)
        warn_only: False raises ``ValueError`` for a wrong value or a damaged
            file, and ``OSError`` for a named file that cannot be read.
    """
    from tokenpak.core.config_loader import read_file
    from tokenpak.core.config_validator import ConfigValidator

    path = Path(config_path).expanduser() if config_path else config_read_path()
    if not config_path and not path.exists():
        return True
    try:
        problems = ConfigValidator().validate(read_file(path))
    except (OSError, ValueError) as exc:
        if warn_only:
            logger.warning("%s cannot be read: %s", path, exc)
            return True
        logger.error("%s cannot be read: %s", path, exc)
        raise
    for problem in problems:
        level = logging.WARNING if warn_only else logging.ERROR
        logger.log(level, "%s: %s: %s", path, problem.field, problem.message)
    if problems and not warn_only:
        raise ValueError(f"Invalid config {path}: {len(problems)} error(s)")
    return True


def setup_validation_logging(log_level: str = "INFO") -> None:
    """Set up logging for config validation."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(numeric_level)
    formatter = logging.Formatter("[%(name)s] %(levelname)s: %(message)s")
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.setLevel(numeric_level)

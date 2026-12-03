"""
TokenPak Proxy Startup Self-Test

Runs lightweight checks before the proxy begins accepting connections:
  1. Port availability (critical — logs error if blocked)
  2. Failover config validity (non-critical — warns and continues)
  3. Core dependency imports (critical — logs error if missing)
  4. ~/.tokenpak directory presence (non-critical — auto-creates)

Principle: the proxy always starts (graceful degradation).
Critical failures are LOGGED but do NOT raise — they get surfaced
through the /health and /degradation endpoints instead.
"""

from __future__ import annotations

import logging
import socket
from typing import List, Tuple

from tokenpak import _paths  # scoped-home path resolver (honors TOKENPAK_HOME)

logger = logging.getLogger(__name__)

# Packages that MUST be importable for the proxy to function
_CRITICAL_DEPS = ["httpx", "json", "threading"]


def run_startup_checks(port: int) -> Tuple[bool, List[str]]:
    """
    Run startup self-test.

    Args:
        port: The port the proxy intends to bind on.

    Returns:
        (all_critical_passed, list_of_warnings)
        Warnings include both critical and non-critical issues.
        all_critical_passed=False means something fundamental is wrong;
        the proxy may not start, but we report clearly instead of crashing.
    """
    warnings: List[str] = []
    all_ok = True

    # ------------------------------------------------------------------ #
    # 1. Port availability                                                 #
    # ------------------------------------------------------------------ #
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            # Winsock's SO_REUSEADDR can bind over an active reusable listener.
            option = (
                socket.SO_EXCLUSIVEADDRUSE
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE")
                else socket.SO_REUSEADDR
            )
            sock.setsockopt(socket.SOL_SOCKET, option, 1)
            sock.bind(("127.0.0.1", port))
    except OSError as exc:
        msg = (
            f"Port {port} is already in use ({exc}). "
            f"Another proxy may be running. "
            f"Kill it with: pkill -f 'tokenpak serve' "
            f"or set TOKENPAK_PORT to a different port."
        )
        logger.error("startup: %s", msg)
        warnings.append(msg)
        all_ok = False  # Critical — proxy will fail to bind

    # ------------------------------------------------------------------ #
    # 2. Failover config validity                                          #
    # ------------------------------------------------------------------ #
    try:
        from tokenpak.proxy.failover import load_failover_config

        fc = load_failover_config()
        if fc.enabled and not fc.chain:
            msg = (
                "Failover is enabled in ~/.tokenpak/config.yaml but no providers "
                "are configured. Add at least one provider under 'failover.chain'."
            )
            logger.warning("startup: %s", msg)
            warnings.append(msg)
    except Exception as exc:
        msg = f"Could not load failover config (using built-in defaults): {exc}"
        logger.warning("startup: %s", msg)
        warnings.append(msg)

    # ------------------------------------------------------------------ #
    # 3. Critical dependency imports                                       #
    # ------------------------------------------------------------------ #
    missing: List[str] = []
    for dep in _CRITICAL_DEPS:
        try:
            __import__(dep)
        except ImportError:
            missing.append(dep)

    if missing:
        msg = f"Missing dependencies: {', '.join(missing)}. Run: pip install tokenpak"
        logger.error("startup: %s", msg)
        warnings.append(msg)
        all_ok = False

    # ------------------------------------------------------------------ #
    # 4. ~/.tokenpak directory                                             #
    # ------------------------------------------------------------------ #
    tokenpak_dir = _paths.home()
    if not tokenpak_dir.exists():
        try:
            tokenpak_dir.mkdir(parents=True, exist_ok=True)
            logger.info("startup: Created ~/.tokenpak")
        except Exception as exc:
            msg = f"Could not create ~/.tokenpak: {exc}. Some features may not persist."
            logger.warning("startup: %s", msg)
            warnings.append(msg)

    # ------------------------------------------------------------------ #
    # 5. Eager OSS recipe pre-load                                        #
    # Warms the compression recipe engine before the first request arrives #
    # so cold-start latency is not paid by the first user.                 #
    # ------------------------------------------------------------------ #
    try:
        from tokenpak.compression.recipes import get_oss_engine as _get_oss_engine

        _get_oss_engine()
        logger.info("startup: OSS compression recipes pre-loaded")
    except Exception as _recipe_exc:
        msg = f"Compression recipe pre-load skipped (non-fatal): {_recipe_exc}"
        logger.warning("startup: %s", msg)
        warnings.append(msg)

    # ------------------------------------------------------------------ #
    # Summary                                                              #
    # ------------------------------------------------------------------ #
    if not warnings:
        logger.info("startup: all checks passed — listening on port %d", port)
    else:
        level = logger.error if not all_ok else logger.warning
        level("startup: %d issue(s) found: %s", len(warnings), "; ".join(warnings))

    return all_ok, warnings


def format_startup_report(warnings: List[str], all_ok: bool) -> str:
    """Format a human-readable startup report for the terminal."""
    if not warnings:
        return ""
    prefix = "⛔️ STARTUP ERROR" if not all_ok else "⚠️  STARTUP WARNING"
    lines = [f"{prefix} — {len(warnings)} issue(s):"]
    for i, w in enumerate(warnings, 1):
        lines.append(f"  {i}. {w}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Config validation — transferred from monolith
# ---------------------------------------------------------------------------
import os as _os


def validate_tokenpak_config() -> bool:
    """Validate and auto-correct TokenPak config at startup.

    Checks that expected feature-flag env vars match their canonical values.
    Prints a warning for any drift found and auto-corrects.

    Returns:
        True if all settings were already correct, False if any drift was corrected.
    """
    expected = {
        "TOKENPAK_SEMANTIC_CACHE": "1",
        "TOKENPAK_PREFIX_REGISTRY": "1",
        "TOKENPAK_COMPRESSION_DICT": "1",
        "TOKENPAK_TRACE": "1",
        "TOKENPAK_BUDGET_CONTROLLER": "1",
        "TOKENPAK_REQUEST_LOGGER": "1",
        "TOKENPAK_ERROR_NORMALIZER": "1",
        "TOKENPAK_SALIENCE_ROUTER": "1",
        "TOKENPAK_CACHE_REGISTRY": "1",
        "TOKENPAK_RETRIEVAL_WATCHDOG": "1",
        "TOKENPAK_FAILURE_MEMORY": "1",
        "TOKENPAK_FIDELITY_TIERS": "1",
        "TOKENPAK_PRECONDITION_GATES": "1",
        "TOKENPAK_QUERY_REWRITER": "1",
        "TOKENPAK_SESSION_CAPSULES": "1",
        "TOKENPAK_STABILITY_SCORER": "1",
        "TOKENPAK_MODE": "hybrid",
        "TOKENPAK_PORT": "8766",
    }

    drift_found = False
    for key, expected_val in expected.items():
        actual_val = _os.getenv(key, "")
        if actual_val != expected_val:
            print(f"⚠️  CONFIG DRIFT: {key}={actual_val}, expected {expected_val}")
            _os.environ[key] = expected_val
            drift_found = True

    if drift_found:
        print("🔧 TokenPak config auto-corrected")
    else:
        print("✅ TokenPak config validated - all settings correct")

    return not drift_found

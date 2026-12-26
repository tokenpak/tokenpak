"""
Error Telemetry Logger for TokenPak

Captures exceptions, failures, and warnings with context for post-mortem analysis.
Writes to append-only JSON Lines format with automatic log rotation.

This module provides a comprehensive error tracking system for production TokenPak
deployments, capturing exceptions with contextual metadata for post-mortem analysis.
"""

import gzip
import json
import logging
import re
import shutil
import threading
import traceback
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Dict, Optional

from tokenpak import _paths

# Get logger
logger = logging.getLogger(__name__)

__all__ = [
    "ErrorLogger",
    "ErrorContext",
    "get_error_logger",
    "log_exception",
]


@dataclass
class ErrorContext:
    """Structured error context for logging"""

    timestamp: str
    request_id: str
    error_type: str
    message: str
    stack_trace: str
    context: Dict[str, Any]  # model, provider, input_size, cost_estimate, etc.


class ErrorLogger:
    """Thread-safe error telemetry logger for TokenPak proxy"""

    def __init__(self, log_dir: Optional[str] = None):
        """
        Initialize error logger.

        Args:
            log_dir: Directory to store error logs. Defaults to ~/.tokenpak/logs/
        """
        if log_dir is None:
            log_dir = str(_paths.write_home() / "logs")

        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.archive_dir = self.log_dir / "archive"
        self.archive_dir.mkdir(exist_ok=True)

        self._lock = threading.Lock()
        self._prometheus_metrics = {}

    def log_error(
        self,
        request_id: str,
        error: Exception,
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Log an exception with context.

        Args:
            request_id: Unique identifier for the request
            error: The exception that occurred
            context: Dict with optional fields:
                - model: Model name (e.g., "gpt-4")
                - provider: Provider name (e.g., "openai")
                - input_size: Input token count
                - output_size: Output token count (if applicable)
                - cost_estimate: Estimated cost in dollars
                - duration_ms: Request duration in milliseconds
        """
        if context is None:
            context = {}

        error_entry = ErrorContext(
            timestamp=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            request_id=request_id,
            error_type=type(error).__name__,
            message=str(error),
            stack_trace=traceback.format_exc(),
            context=context,
        )

        with self._lock:
            self._write_error_log(error_entry)
            self._update_prometheus_metrics(error_entry)
            self._check_rotation()

    def _write_error_log(self, error_entry: ErrorContext) -> None:
        """Write error to JSON Lines log file"""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        log_file = self.log_dir / f"errors-{today}.jsonl"

        try:
            with open(log_file, "a") as f:
                json.dump(asdict(error_entry), f)
                f.write("\n")
        except Exception as e:
            logger.error(f"Failed to write error log: {e}")

    def _update_prometheus_metrics(self, error_entry: ErrorContext) -> None:
        """Track error count by type for Prometheus"""
        error_type = error_entry.error_type
        if error_type not in self._prometheus_metrics:
            self._prometheus_metrics[error_type] = 0
        self._prometheus_metrics[error_type] += 1

    def _check_rotation(self) -> None:
        """Check if log rotation is needed (keep last 7 days)"""
        cutoff_date = (datetime.now(timezone.utc) - timedelta(days=7)).date()

        for log_file in self.log_dir.glob("errors-*.jsonl"):
            # Parse date from filename: errors-YYYY-MM-DD.jsonl
            try:
                date_str = log_file.stem.replace("errors-", "")
                file_date = datetime.strptime(date_str, "%Y-%m-%d").date()

                if file_date < cutoff_date:
                    self._archive_log(log_file)
            except ValueError:
                # Skip files with unexpected names
                continue

    def _archive_log(self, log_file: Path) -> None:
        """Archive old log file (gzip + move to archive/)"""
        try:
            archive_path = self.archive_dir / f"{log_file.name}.gz"
            with open(log_file, "rb") as f_in:
                with gzip.open(archive_path, "wb") as f_out:
                    shutil.copyfileobj(f_in, f_out)
            log_file.unlink()  # Delete original after successful gzip
            logger.info(f"Archived log: {log_file.name}")
        except Exception as e:
            logger.error(f"Failed to archive log {log_file.name}: {e}")

    def get_error_summary(self, days: int = 1, error_type: Optional[str] = None) -> Dict[str, Any]:
        """
        Get error summary for reporting.

        Args:
            days: Number of days to look back (default: 1)
            error_type: Filter by specific error type (optional)

        Returns:
            Dict with error counts, types, providers, etc.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        error_counts = {}
        provider_counts = {}
        total_errors = 0

        cutoff_date = cutoff.date()
        for log_file in self.log_dir.glob("errors-*.jsonl"):
            try:
                date_str = log_file.stem.replace("errors-", "")
                file_date = datetime.strptime(date_str, "%Y-%m-%d").date()

                if file_date < cutoff_date:
                    continue

                with open(log_file, "r") as f:
                    for line in f:
                        try:
                            entry = json.loads(line)

                            # Apply filters
                            if error_type and entry["error_type"] != error_type:
                                continue

                            # Timestamp filter
                            entry_time = datetime.fromisoformat(
                                entry["timestamp"].replace("Z", "+00:00")
                            )
                            if entry_time < cutoff:
                                continue

                            # Count by error type
                            err_type = entry["error_type"]
                            error_counts[err_type] = error_counts.get(err_type, 0) + 1

                            # Count by provider
                            provider = entry.get("context", {}).get("provider", "unknown")
                            provider_counts[provider] = provider_counts.get(provider, 0) + 1

                            total_errors += 1
                        except json.JSONDecodeError:
                            logger.warning(f"Malformed log line in {log_file}")
            except ValueError:
                continue

        return {
            "period_days": days,
            "total_errors": total_errors,
            "by_error_type": error_counts,
            "by_provider": provider_counts,
        }

    def get_metrics(self) -> Dict[str, int]:
        """Get current Prometheus-style metrics"""
        return self._prometheus_metrics.copy()


# Global logger instance
_error_logger = None
_logger_lock = threading.Lock()


def get_error_logger() -> ErrorLogger:
    """Get singleton error logger instance"""
    global _error_logger
    if _error_logger is None:
        with _logger_lock:
            if _error_logger is None:
                _error_logger = ErrorLogger()
    return _error_logger


def log_exception(request_id: str, context: Optional[Dict[str, Any]] = None):
    """
    Decorator to automatically log exceptions.

    Args:
        request_id: Unique request identifier
        context: Optional dict with request context

    Example:
        @log_exception("req-123", {"model": "gpt-4", "provider": "openai"})
        def call_llm():
            return openai.ChatCompletion.create(...)
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except Exception as e:
                get_error_logger().log_error(request_id, e, context)
                raise

        return wrapper

    return decorator


# ---------------------------------------------------------------------------
# Public API additions (backwards-compat shims)
# ---------------------------------------------------------------------------


# Canonical log directory constant
LOGS_DIR = str(_paths.write_home() / "logs")


@dataclass
class ErrorRecord:
    """Flat record for a single logged error (compatible with get_error_logs)."""

    request_id: str
    error_type: str
    message: str
    timestamp: str
    context: Dict[str, Any]
    stack_trace: str = ""


def log_error(
    request_id: str,
    error: Exception,
    context: Optional[Dict[str, Any]] = None,
) -> None:
    """Module-level convenience wrapper for get_error_logger().log_error()."""
    get_error_logger().log_error(request_id, error, context)


_ERROR_TIMESTAMP_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})[Tt ]"
    r"(?P<time>\d{2}:\d{2}(?::\d{2}(?:[.,](?P<time_frac>\d+))?)?)"
    r"(?P<tz>Z|"
    r"(?P<sign>[+-])(?P<tz_h>\d{2})"
    r"(?:"
    r":(?P<tz_m_ext>\d{2})(?::(?P<tz_s_ext>\d{2})(?:[.,](?P<tz_f_ext>\d+))?)?"
    r"|(?P<tz_m_bas>\d{2})(?:(?P<tz_s_bas>\d{2})(?:[.,](?P<tz_f_bas>\d+))?)?"
    r")?)?$",
    re.ASCII,
)


def _parse_error_timestamp(value: str) -> datetime:
    """Parse ISO-8601 error-log timestamps identically across Python 3.10+."""
    if not isinstance(value, str):
        raise TypeError("error timestamp must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("error timestamp is not valid UTF-8") from exc
    match = _ERROR_TIMESTAMP_RE.fullmatch(value)
    if match is None:
        preview = value[:64] + "..." if len(value) > 64 else value
        raise ValueError(f"unsupported error timestamp: {preview!r}")

    date_part = match.group("date")
    raw_time = match.group("time")
    if int(raw_time[:2]) > 23:
        raise ValueError("error timestamp hour out of range")
    time_frac = match.group("time_frac")
    if time_frac is not None:
        time_part = f"{raw_time[:8]}.{time_frac[:6].ljust(6, '0')}"
    else:
        time_part = raw_time

    naive = datetime.fromisoformat(f"{date_part}T{time_part}")
    tz_raw = match.group("tz")
    if tz_raw is None:
        return naive
    if tz_raw == "Z":
        return naive.replace(tzinfo=timezone.utc)

    sign = -1 if match.group("sign") == "-" else 1
    hours = int(match.group("tz_h"))
    tz_m = (
        match.group("tz_m_ext") if match.group("tz_m_ext") is not None else match.group("tz_m_bas")
    )
    tz_s = (
        match.group("tz_s_ext") if match.group("tz_s_ext") is not None else match.group("tz_s_bas")
    )
    tz_f = (
        match.group("tz_f_ext") if match.group("tz_f_ext") is not None else match.group("tz_f_bas")
    )
    minutes = int(tz_m) if tz_m is not None else 0
    seconds = int(tz_s) if tz_s is not None else 0
    microseconds = int(tz_f[:6].ljust(6, "0")) if tz_f is not None else 0
    if hours > 23 or minutes > 59 or seconds > 59:
        raise ValueError("error timestamp has an out-of-range UTC offset")
    delta = (
        timedelta(hours=hours, minutes=minutes, seconds=seconds, microseconds=microseconds) * sign
    )
    return naive.replace(tzinfo=timezone(delta))


def get_error_logs(
    days: int = 7,
    error_type: Optional[str] = None,
) -> list:
    """Return a list of ErrorRecord objects from the log directory."""
    logger_instance = get_error_logger()
    log_file = logger_instance.log_dir / "errors.jsonl"
    records: list = []
    if not log_file.exists():
        return records
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    try:
        with open(log_file, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts_str = entry.get("timestamp", "")
                try:
                    ts = _parse_error_timestamp(ts_str)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    if ts < cutoff:
                        continue
                except (ValueError, TypeError):
                    pass
                etype = entry.get("error_type", "")
                if error_type and etype != error_type:
                    continue
                records.append(
                    ErrorRecord(
                        request_id=entry.get("request_id", ""),
                        error_type=etype,
                        message=entry.get("message", ""),
                        timestamp=ts_str,
                        context=entry.get("context", {}),
                        stack_trace=entry.get("stack_trace", ""),
                    )
                )
    except OSError:
        pass
    return records


def get_error_summary(days: int = 7) -> Dict[str, Any]:
    """Module-level convenience wrapper for ErrorLogger.get_error_summary()."""
    return get_error_logger().get_error_summary(days)


def clear_error_metrics() -> None:
    """Clear the in-memory Prometheus-style metrics counter."""
    get_error_logger()._prometheus_metrics.clear()

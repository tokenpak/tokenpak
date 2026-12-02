"""tokenpak/monitoring/request_logger.py

Structured request logging for the TokenPak proxy.

Supports JSON (structured) and text output, with async file writing,
stdout, and syslog destinations.  Designed for zero-blocking overhead:
all I/O is dispatched to a background queue.

Configuration (via ~/.tokenpak/config.yaml under key "logging"):
    enabled              bool   default True
    level                str    "debug" | "info" | "warn"  (default "info")
    destination          str    "file" | "stdout" | "syslog"  (default "file")
    retention_days       int    default 30
    include_request_body bool   default False  (privacy)
    include_response_body bool  default False  (privacy)

Env var overrides (all optional):
    TOKENPAK_LOG_ENABLED        "0" / "1"
    TOKENPAK_LOG_LEVEL          "debug" / "info" / "warn"
    TOKENPAK_LOG_DESTINATION    "file" / "stdout" / "syslog"
    TOKENPAK_LOG_RETENTION_DAYS integer
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import uuid
from datetime import datetime, timezone
from io import TextIOWrapper
from pathlib import Path
from typing import Any, Dict, Optional, Protocol

from tokenpak import _paths

# ---------------------------------------------------------------------------
# Module-level standard logger (for internal errors only)
# ---------------------------------------------------------------------------
_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Log directory
# ---------------------------------------------------------------------------
_LOG_DIR = _paths.write_home() / "logs"

# ---------------------------------------------------------------------------
# Level constants
# ---------------------------------------------------------------------------
LEVEL_DEBUG = "debug"
LEVEL_INFO = "info"
LEVEL_WARN = "warn"

_LEVEL_ORDER = {LEVEL_DEBUG: 0, LEVEL_INFO: 1, LEVEL_WARN: 2}


class _Writer(Protocol):
    def write(self, line: str) -> None: ...

    def close(self) -> None: ...


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------


def _load_logging_config() -> Dict[str, Any]:
    """Return the merged logging config (env vars override config.yaml)."""
    from tokenpak.core.config_loader import get

    defaults: Dict[str, Any] = {
        "enabled": get("logging.enabled", True, "TOKENPAK_LOG_ENABLED", bool),
        "level": get("logging.level", LEVEL_INFO, "TOKENPAK_LOG_LEVEL", str).lower(),
        "destination": get("logging.destination", "file", "TOKENPAK_LOG_DESTINATION", str).lower(),
        "retention_days": get("logging.retention_days", 30, "TOKENPAK_LOG_RETENTION_DAYS", int),
        "include_request_body": get(
            "logging.include_request_body", False, "TOKENPAK_LOG_REQUEST_BODY", bool
        ),
        "include_response_body": get(
            "logging.include_response_body", False, "TOKENPAK_LOG_RESPONSE_BODY", bool
        ),
    }
    return defaults


# ---------------------------------------------------------------------------
# Log record
# ---------------------------------------------------------------------------


class RequestLogRecord:
    """Immutable snapshot of a single proxied request/response cycle."""

    __slots__ = (
        "request_id",
        "timestamp",
        "level",
        "client_ip",
        "method",
        "endpoint",
        "request_body_size",
        "response_status",
        "response_body_size",
        "compression_ratio",
        "latency_ms",
        "model",
        "provider",
        "extra",
    )

    def __init__(
        self,
        *,
        request_id: str,
        timestamp: str,
        level: str = LEVEL_INFO,
        client_ip: str = "",
        method: str = "POST",
        endpoint: str = "",
        request_body_size: int = 0,
        response_status: int = 0,
        response_body_size: int = 0,
        compression_ratio: Optional[float] = None,
        latency_ms: float = 0.0,
        model: str = "",
        provider: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.request_id = request_id
        self.timestamp = timestamp
        self.level = level
        self.client_ip = client_ip
        self.method = method
        self.endpoint = endpoint
        self.request_body_size = request_body_size
        self.response_status = response_status
        self.response_body_size = response_body_size
        self.compression_ratio = compression_ratio
        self.latency_ms = latency_ms
        self.model = model
        self.provider = provider
        self.extra = extra or {}

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "request_id": self.request_id,
            "timestamp": self.timestamp,
            "level": self.level,
            "client_ip": self.client_ip,
            "method": self.method,
            "endpoint": self.endpoint,
            "request_body_size": self.request_body_size,
            "response_status": self.response_status,
            "response_body_size": self.response_body_size,
            "latency_ms": round(self.latency_ms, 2),
        }
        if self.model:
            d["model"] = self.model
        if self.provider:
            d["provider"] = self.provider
        if self.compression_ratio is not None:
            d["compression_ratio"] = round(self.compression_ratio, 4)
        if self.extra:
            d.update(self.extra)
        return d

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"))

    def to_text(self) -> str:
        ratio_str = (
            f" ratio={self.compression_ratio:.2%}" if self.compression_ratio is not None else ""
        )
        return (
            f"[{self.timestamp}] {self.level.upper()} req={self.request_id}"
            f" {self.method} {self.endpoint}"
            f" status={self.response_status}"
            f" in={self.request_body_size}B out={self.response_body_size}B"
            f"{ratio_str} lat={self.latency_ms:.1f}ms"
            + (f" model={self.model}" if self.model else "")
        )


# ---------------------------------------------------------------------------
# Writer implementations
# ---------------------------------------------------------------------------


class _FileWriter:
    """Thread-safe daily-rotating file writer."""

    def __init__(self, log_dir: Path, retention_days: int) -> None:
        self._log_dir = log_dir
        self._retention_days = retention_days
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._current_date: str = ""
        self._fh: TextIOWrapper | None = None
        self._lock = threading.Lock()

    def _rotate(self, today: str) -> None:
        if self._fh:
            try:
                self._fh.close()
            except Exception:
                pass
        path = self._log_dir / f"proxy-{today}.log"
        self._fh = open(path, "a", encoding="utf-8", buffering=1)  # line-buffered
        self._current_date = today

    def write(self, line: str) -> None:
        today = datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            if today != self._current_date:
                self._rotate(today)
                self._prune_old_logs()
            try:
                file_handle = self._fh
                if file_handle is None:
                    raise RuntimeError("request log file is not open")
                file_handle.write(line + "\n")
            except Exception as exc:
                _log.warning("request_logger: file write failed: %s", exc)

    def _prune_old_logs(self) -> None:
        """Delete log files older than retention_days."""
        try:
            import time as _time

            cutoff = _time.time() - self._retention_days * 86400
            for p in self._log_dir.glob("proxy-*.log"):
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
        except Exception:
            pass

    def close(self) -> None:
        with self._lock:
            if self._fh:
                try:
                    self._fh.close()
                except Exception:
                    pass
                self._fh = None


class _StdoutWriter:
    def write(self, line: str) -> None:
        print(line, flush=True)

    def close(self) -> None:
        pass


class _SyslogWriter:
    """Best-effort syslog writer (Linux/macOS only)."""

    def __init__(self) -> None:
        try:
            import syslog as _syslog

            _syslog.openlog("tokenpak-proxy", _syslog.LOG_PID)
            self._syslog = _syslog
            self._available = True
        except (ImportError, AttributeError):
            self._available = False
            _log.warning("request_logger: syslog not available on this platform")

    def write(self, line: str) -> None:
        if self._available:
            try:
                self._syslog.syslog(self._syslog.LOG_INFO, line[:1024])
            except Exception:
                pass

    def close(self) -> None:
        if self._available:
            try:
                self._syslog.closelog()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# RequestLogger
# ---------------------------------------------------------------------------


class RequestLogger:
    """
    Async structured request logger for the TokenPak proxy.

    Usage::

        logger = RequestLogger()

        # At request start:
        req_id = logger.new_request_id(headers)  # honours X-Request-ID

        # At request end:
        record = logger.build_record(
            request_id=req_id,
            client_ip="127.0.0.1",
            method="POST",
            endpoint="/v1/chat/completions",
            request_body_size=4096,
            response_status=200,
            response_body_size=512,
            compression_ratio=0.72,
            latency_ms=120.5,
            model="claude-3-5-sonnet",
            provider="anthropic",
        )
        logger.log(record)

    The logger writes to a background queue processed by a daemon thread.
    Call ``logger.stop()`` for clean shutdown (flushes queue).
    """

    _instance: Optional["RequestLogger"] = None
    _instance_lock = threading.Lock()

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self._cfg = config or _load_logging_config()
        self._enabled: bool = bool(self._cfg.get("enabled", True))
        self._level: str = str(self._cfg.get("level", LEVEL_INFO))
        self._destination: str = str(self._cfg.get("destination", "file"))
        self._retention_days: int = int(self._cfg.get("retention_days", 30))

        self._writer = self._build_writer()
        self._queue: queue.Queue[RequestLogRecord | None] = queue.Queue(maxsize=10_000)
        # Diagnostic-path drop accounting: counted+surfaced, never silent.
        # See _record_dropped() below.
        self._dropped_lock = threading.Lock()
        self._dropped_count = 0
        self._thread = threading.Thread(target=self._worker, daemon=True, name="tokenpak-logger")
        self._thread.start()

    def _build_writer(self) -> _Writer:
        if self._destination == "stdout":
            return _StdoutWriter()
        elif self._destination == "syslog":
            return _SyslogWriter()
        else:
            return _FileWriter(_LOG_DIR, self._retention_days)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @classmethod
    def get_instance(cls) -> "RequestLogger":
        """Return the process-wide singleton, creating it if needed."""
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        """Reset singleton (test helper)."""
        with cls._instance_lock:
            if cls._instance is not None:
                cls._instance.stop()
                cls._instance = None

    @staticmethod
    def new_request_id(headers: Optional[Dict[str, str]] = None) -> str:
        """
        Generate a new request UUID (v4).

        Honours an ``X-Request-ID`` header in any casing if present,
        otherwise generates one. HTTP header names are case-insensitive
        (RFC 9110, section 5.1), so ``X-request-id`` and ``X-REQUEST-ID`` count.
        """
        if headers:
            for name, value in headers.items():
                if value and name.lower() == "x-request-id":
                    return value
        return str(uuid.uuid4())

    def build_record(
        self,
        *,
        request_id: str,
        client_ip: str = "",
        method: str = "POST",
        endpoint: str = "",
        request_body_size: int = 0,
        response_status: int = 0,
        response_body_size: int = 0,
        compression_ratio: Optional[float] = None,
        latency_ms: float = 0.0,
        model: str = "",
        provider: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ) -> RequestLogRecord:
        """Build a RequestLogRecord with current timestamp."""
        level = LEVEL_WARN if response_status >= 400 else LEVEL_INFO
        return RequestLogRecord(
            request_id=request_id,
            timestamp=datetime.now(timezone.utc).isoformat(),
            level=level,
            client_ip=client_ip,
            method=method,
            endpoint=endpoint,
            request_body_size=request_body_size,
            response_status=response_status,
            response_body_size=response_body_size,
            compression_ratio=compression_ratio,
            latency_ms=latency_ms,
            model=model,
            provider=provider,
            extra=extra,
        )

    def log(self, record: RequestLogRecord) -> None:
        """Enqueue a record for async writing (non-blocking)."""
        if not self._enabled:
            return
        if _LEVEL_ORDER.get(record.level, 1) < _LEVEL_ORDER.get(self._level, 1):
            return
        try:
            self._queue.put_nowait(record)
        except queue.Full:
            # Logging must never block the proxy, so the record itself is
            # still dropped here — but never silently. Mirrors the canonical
            # write path's explicit-reason + durable counter pattern
            # (tokenpak/proxy/monitor.py's _record_dropped_row) so a
            # queue-full drop on this diagnostic request-logging path is
            # observable instead of invisible.
            self._record_dropped("queue-full")

    def _record_dropped(self, reason: str) -> None:
        """Count one dropped log record and surface why (non-blocking).

        This is the secondary diagnostic request-logging path (structured
        request logs to file/stdout/syslog), not the canonical monitor.db
        accounting store — a drop here cannot corrupt accounting numbers,
        but it should still be diagnosable rather than invisible.
        """
        with self._dropped_lock:
            self._dropped_count += 1
            count = self._dropped_count
        _log.warning("request_logger: dropped log record (%s); %d dropped so far", reason, count)

    def dropped_count(self) -> int:
        """Total log records dropped by this logger's queue since it started."""
        with self._dropped_lock:
            return self._dropped_count

    def log_dict(self, level: str = LEVEL_INFO, **kwargs: Any) -> None:
        """Convenience: log an arbitrary dict (debug/info/warn)."""
        record = RequestLogRecord(
            request_id=kwargs.pop("request_id", str(uuid.uuid4())),
            timestamp=datetime.now(timezone.utc).isoformat(),
            level=level,
            **{
                k: kwargs.pop(k, v)
                for k, v in [
                    ("client_ip", ""),
                    ("method", ""),
                    ("endpoint", ""),
                    ("request_body_size", 0),
                    ("response_status", 0),
                    ("response_body_size", 0),
                    ("compression_ratio", None),
                    ("latency_ms", 0.0),
                    ("model", ""),
                    ("provider", ""),
                ]
            },
            extra=kwargs,
        )
        self.log(record)

    def stop(self, timeout: float = 5.0) -> None:
        """Flush remaining queue entries and stop the background thread."""
        try:
            self._queue.put(None, timeout=1.0)  # sentinel
        except queue.Full:
            pass
        self._thread.join(timeout=timeout)
        self._writer.close()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _worker(self) -> None:
        while True:
            try:
                record = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            if record is None:  # sentinel → exit
                break
            try:
                line = record.to_json()
                self._writer.write(line)
            except Exception as exc:
                _log.debug("request_logger: worker error: %s", exc)


# ---------------------------------------------------------------------------
# Module-level convenience: log request-end event
# ---------------------------------------------------------------------------


def log_request(
    *,
    request_id: str,
    client_ip: str = "",
    method: str = "POST",
    endpoint: str = "",
    request_body_size: int = 0,
    response_status: int = 0,
    response_body_size: int = 0,
    compression_ratio: Optional[float] = None,
    latency_ms: float = 0.0,
    model: str = "",
    provider: str = "",
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Log a completed request using the process-wide RequestLogger singleton.

    This is the primary integration point for the proxy server.
    """
    rl = RequestLogger.get_instance()
    record = rl.build_record(
        request_id=request_id,
        client_ip=client_ip,
        method=method,
        endpoint=endpoint,
        request_body_size=request_body_size,
        response_status=response_status,
        response_body_size=response_body_size,
        compression_ratio=compression_ratio,
        latency_ms=latency_ms,
        model=model,
        provider=provider,
        extra=extra,
    )
    rl.log(record)


def new_request_id(headers: Optional[Dict[str, str]] = None) -> str:
    """Module-level convenience wrapper for RequestLogger.new_request_id."""
    return RequestLogger.new_request_id(headers)

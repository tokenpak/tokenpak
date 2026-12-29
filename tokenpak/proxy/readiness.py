# SPDX-License-Identifier: Apache-2.0
"""What is wrong with the proxy now, for ``GET /ready`` and the status in ``GET /health``."""

from __future__ import annotations

__all__: list[str] = []

import errno
import os
import threading
import time
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from .circuit_breaker import get_circuit_breaker_registry, get_rate_limit_registry
from .degradation import get_degradation_tracker
from .monitor import get_dropped_row_count, seconds_since_dropped_row

if TYPE_CHECKING:
    from .server import ProxyServer

#: The proxy sends each request in much less time than this.
STALL_SECONDS = 60.0
#: How long a lost ledger row is news.
RECENT_SECONDS = 600.0
#: Share of the open files that the system allows.
MOST_OPEN_FILES = 0.9


@dataclass(frozen=True)
class Problem:
    code: str
    message: str
    #: New requests fail now. Otherwise only some requests or functions do.
    blocking: bool = False


class LocalWork:
    """Requests that the proxy has read completely and has not sent yet."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._since: dict[int, float] = {}

    def start(self, request: object) -> None:
        with self._lock:
            # Never goes back, as monotonic(), but that one has steps of 16 ms on Windows.
            self._since[id(request)] = time.perf_counter()

    def stop(self, request: object) -> float:
        """End the wait of *request*. Returns its seconds, or 0 if it has ended before."""
        now = time.perf_counter()
        with self._lock:
            return now - self._since.pop(id(request), now)

    def longest(self) -> float:
        """Seconds that the oldest of these requests has waited, or 0."""
        with self._lock:
            return time.perf_counter() - min(self._since.values()) if self._since else 0.0


def _open_files() -> float:
    """Share of the allowed files that are open. 0 where the system does not say."""
    try:
        import resource

        limit = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        if limit <= 0:
            return 0.0
        # Linux 6.2 and later count them. The names of thousands of files take
        # milliseconds, and /health asks each time.
        count = os.stat("/proc/self/fd").st_size or len(os.listdir("/proc/self/fd"))
        return count / limit
    except OSError as exc:
        # Without a free file the names cannot be read, which is the answer itself.
        return 1.0 if exc.errno in (errno.EMFILE, errno.ENFILE) else 0.0
    except ImportError:
        return 0.0


def find_problems(proxy: ProxyServer) -> list[Problem]:
    """Problems that are known without any wait or any request to a provider."""
    found = []
    if proxy.shutdown.is_shutting_down:
        found.append(Problem("shutting_down", "The proxy stops.", blocking=True))
    waited = proxy.local_work.longest()
    if waited > STALL_SECONDS:
        message = f"A request has waited {waited:.0f} seconds inside the proxy."
        found.append(Problem("request_stalled", message, blocking=True))
    if proxy._connection_pool.metrics().get("cleanup_saturated") is True:
        message = "All connections to providers are in use or still closing."
        found.append(Problem("no_free_connection", message, blocking=True))
    if _open_files() > MOST_OPEN_FILES:
        message = "The proxy has almost as many open files as the system allows."
        found.append(Problem("too_many_open_files", message, blocking=True))
    for name in get_circuit_breaker_registry().refused_providers():
        message = f"{name} had many failures. The proxy refuses its requests for a short time."
        found.append(Problem("provider_failures", message))
    for name in get_rate_limit_registry().all_statuses():
        if get_rate_limit_registry().is_open(name):
            message = (
                f"{name} had many rate limits. The proxy refuses its requests for a short time."
            )
            found.append(Problem("provider_rate_limits", message))
    lost = seconds_since_dropped_row()
    if lost is not None and lost < RECENT_SECONDS:
        message = f"The ledger lost {get_dropped_row_count()} requests since the start."
        found.append(Problem("ledger_rows_lost", message))
    if proxy._memory_guard_failed():
        found.append(Problem("memory_guard_stopped", "The memory guard does not run."))
    if get_degradation_tracker().is_degraded():
        message = "A function failed in the last 10 minutes. See /degradation."
        found.append(Problem("function_failed", message))
    return found


def _guard_problems(proxy: ProxyServer) -> list[Problem]:
    """Whether TokenPakGuard can do for a request what each request needs.

    It reads the settings and the store with the code of a request, because it
    refuses each model request when one of the two fails.
    """
    from .tokenpak_guard._sqlite import is_writable
    from .tokenpak_guard.pending import PendingStore
    from .tokenpak_guard.policy import load_config, validate_accounting_basis
    from .tokenpak_guard.request_accounting import _request_config
    from .tokenpak_guard.reservation import ReservationStore

    try:
        config = _request_config(getattr(proxy, "_guard_serving_basis", None))
        validate_accounting_basis(config)
        if not config.reservations_enabled:
            config = load_config()  # the settings from the start of the proxy
    except Exception:
        message = "TokenPakGuard cannot use its settings. It refuses model requests."
        return [Problem("spend_guard_settings_invalid", message, blocking=True)]
    if not config.enabled:
        return []
    try:
        store = PendingStore(config.audit_db_path)
        store.get_by_session("tokenpak-ready")
        usable = True  # other requests only read it, also while another program locks it
        if config.reservations_enabled:
            # A reservation needs the ledger too.
            ReservationStore(config.audit_db_path, proxy.monitor.db_path)
            usable = is_writable(store.path)
    except Exception:
        usable = False
    if usable:
        return []
    message = "TokenPakGuard cannot use its store or the ledger. It refuses model requests."
    return [Problem("spend_guard_store_unavailable", message, blocking=True)]


def ready_answer(proxy: ProxyServer) -> tuple[int, dict[str, object]]:
    """The HTTP status and the body of ``GET /ready``. Takes a few seconds when a store is locked."""
    problems = [*find_problems(proxy), *_guard_problems(proxy)]
    blocking = [problem.code for problem in problems if problem.blocking]
    if "shutting_down" in blocking:
        status = "shutting_down"
    else:
        status = "not_ready" if blocking else "ready"
    body = {
        "ready": not blocking,
        "status": status,
        "problems": [asdict(problem) for problem in problems],
    }
    return (503 if blocking else 200), body

# SPDX-License-Identifier: Apache-2.0
"""One lifecycle snapshot, shared by every surface that reports run state.

``setup``, ``start``, ``stop``, ``restart``, ``status``, ``doctor`` and the
interactive menu each used to answer "is the proxy running?" their own way.
The most damaging version was in ``setup``, which spawned a child, wrote its
PID before checking anything, slept, then probed ``http://localhost:<port>/health``
— **the port, not the child** — and printed "✅ Proxy running" if anything
answered. Both branches of its try/except printed a checkmark, so no code path
could report failure. With port 8766 already occupied, setup reported success
while its child was dead and the user was routed at someone else's process.

This module answers the question once, and distinguishes the cases that
matter:

* Is a process alive at the PID we recorded?          (``pid_alive``)
* Does something answer ``/health`` on the port?      (``health_ok``)
* Is that responder *ours*?                           (``owned``)
* Is the client actually routed through us?           (``routed``)
* Is a user config persisted?                         (``configured``)

A "started successfully" claim requires the conjunction, not any one signal.
"""

from __future__ import annotations

__all__ = (
    "DEFAULT_START_TIMEOUT_S",
    "LifecycleSnapshot",
    "PID_FILENAME",
    "await_start",
    "clear_pid",
    "pid_alive",
    "pid_path",
    "port_in_use",
    "probe_health",
    "read_pid",
    "snapshot",
    "write_pid",
)

import contextlib
import ipaddress
import json
import os
import signal
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlsplit

#: The proxy's PID file, relative to the TokenPak home.
PID_FILENAME = "proxy.pid"

#: How long to wait for a freshly spawned proxy to answer /health.
DEFAULT_START_TIMEOUT_S = 15.0

#: What a proxy needs to end after its running requests: the writers of the
#: ledger and the listener have limits of their own, about 12 seconds together.
STOP_MARGIN_S = 20.0


@dataclass
class LifecycleSnapshot:
    """Observed lifecycle state. Every field is an observation, not a guess."""

    port: int
    pid: Optional[int] = None
    pid_source: str = ""
    pid_alive: bool = False
    health_ok: bool = False
    health_payload: Dict[str, Any] = field(default_factory=dict)
    owned: Optional[bool] = None
    port_in_use: bool = False
    configured: bool = False
    config_path: Optional[str] = None
    routed: bool = False
    reasons: list[str] = field(default_factory=list)

    @property
    def running(self) -> bool:
        """True only when a live PID *and* a healthy endpoint agree.

        Deliberately conservative: a healthy endpoint alone is not proof that
        *our* proxy is running, which is exactly the inference that made setup
        report false success.
        """
        return self.pid_alive and self.health_ok

    @property
    def foreign_listener(self) -> bool:
        """Something else owns our port."""
        return self.port_in_use and not self.pid_alive

    def to_json(self) -> Dict[str, Any]:
        return {
            "port": self.port,
            "pid": self.pid,
            "pid_source": self.pid_source or None,
            "pid_alive": self.pid_alive,
            "health_ok": self.health_ok,
            "owned": self.owned,
            "port_in_use": self.port_in_use,
            "running": self.running,
            "foreign_listener": self.foreign_listener,
            "configured": self.configured,
            "config_path": self.config_path,
            "routed": self.routed,
            "reasons": list(self.reasons),
        }


# -- primitives -------------------------------------------------------------


def pid_path() -> Path:
    """Canonical PID file location (write home)."""
    from tokenpak import _paths

    return _paths.write_home() / PID_FILENAME


def read_pid() -> tuple[Optional[int], str]:
    """Read the recorded proxy PID from any known home.

    Returns ``(pid, source_path)``; ``(None, "")`` when absent or malformed.
    A malformed PID file is treated as absent rather than as an error, but it
    is never treated as a running proxy.
    """
    from tokenpak import _paths

    found = _paths.resolve_existing(PID_FILENAME)
    if found is None:
        return None, ""
    try:
        raw = found.read_text().strip()
        return (int(raw), str(found)) if raw else (None, str(found))
    except (OSError, ValueError):
        return None, str(found)


def pid_alive(pid: Optional[int]) -> bool:
    """True when *pid* names a live process this user can signal."""
    if not pid or pid <= 0:
        return False
    from tokenpak.platform import process

    return process.pid_alive(pid)


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """True when *port* already has a listener.

    Used as a *precheck* before spawning, so a conflict can be reported
    instead of silently producing a dead child and a success message.
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.75)
        return sock.connect_ex((host, port)) == 0


_MAX_HEALTH_BYTES = 1 << 20


def _ask_health(port: int, timeout: float) -> Dict[str, Any]:
    """The answer of ``/health`` on this computer, without an HTTP proxy of the environment.

    Raise ``TimeoutError`` if the whole answer is not there after *timeout* seconds,
    and another error if it is not the JSON object that a TokenPak proxy sends.
    """
    import http.client
    import socket
    import threading

    late = threading.Event()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    connection.connect()
    stream = connection.sock

    def stop() -> None:
        # A program that sends a little at a time never reaches the limit of the socket.
        late.set()
        with contextlib.suppress(OSError):
            stream.shutdown(socket.SHUT_RDWR)

    limit = threading.Timer(timeout, stop)
    limit.daemon = True
    limit.start()
    try:
        connection.request("GET", "/health")
        with connection.getresponse() as answer:
            if not 200 <= answer.status <= 299:
                raise ValueError(f"status {answer.status}")
            payload = json.loads(answer.read(_MAX_HEALTH_BYTES))
    except Exception as exc:
        if late.is_set():
            raise TimeoutError(f"no answer after {timeout:g} seconds") from exc
        raise
    finally:
        limit.cancel()
        connection.close()
    if not isinstance(payload, dict):
        raise ValueError("the answer is no JSON object")
    return payload


def probe_health(port: int, timeout: float = 2.0) -> tuple[bool, Dict[str, Any]]:
    """GET ``/health``. Returns ``(ok, payload)``; never raises."""
    try:
        return True, _ask_health(port, timeout)
    except Exception:
        return False, {}


def _health_identifies_pid(payload: Dict[str, Any], pid: Optional[int]) -> Optional[bool]:
    """Whether ``/health`` claims the PID we recorded.

    ``None`` means the endpoint does not report a PID, so ownership is
    genuinely unknown — which is reported as unknown, not assumed true.
    """
    reported = payload.get("pid")
    if not isinstance(reported, int):
        return None
    if pid is None:
        return None
    return reported == pid


# -- snapshot ---------------------------------------------------------------


def snapshot(port: Optional[int] = None, *, probe: bool = True) -> LifecycleSnapshot:
    """Observe current lifecycle state once."""
    from tokenpak import _paths

    if port is None:
        from tokenpak.core.runtime._proxy_port import selected_port

        port = selected_port(strict=False)

    pid, source = read_pid()
    snap = LifecycleSnapshot(port=port, pid=pid, pid_source=source)
    snap.pid_alive = pid_alive(pid)

    cfg = _paths.config_read_path()
    snap.configured = cfg is not None
    snap.config_path = str(cfg) if cfg else None

    if probe:
        snap.port_in_use = port_in_use(port)
        snap.health_ok, snap.health_payload = probe_health(port)
        snap.owned = _health_identifies_pid(snap.health_payload, pid)
    snap.routed = _client_routed(port)

    if snap.foreign_listener:
        snap.reasons.append(f"port {port} has a listener that is not a TokenPak proxy we started")
    if pid is not None and not snap.pid_alive:
        snap.reasons.append(f"recorded PID {pid} is not running (stale {PID_FILENAME})")
    if not snap.configured:
        snap.reasons.append("no user config found")
    return snap


def _client_routed(port: int) -> bool:
    """Best-effort check that a supported client points at our proxy."""
    for env_var in ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "ANTHROPIC_API_URL"):
        if _names_port(os.environ.get(env_var, ""), port):
            return True
    try:
        settings = Path.home() / ".claude" / "settings.json"
        if settings.exists():
            data = json.loads(settings.read_text())
            env = data.get("env") if isinstance(data, dict) else None
            if isinstance(env, dict):
                return any(_names_port(value, port) for value in env.values())
    except Exception:
        pass
    return False


def _names_port(value: object, port: int) -> bool:
    """Whether *value* is an ``http`` address of this computer with this port."""
    if not isinstance(value, str):
        return False
    try:
        address = urlsplit(value.strip())
        # The proxy speaks no TLS, so an ``https`` address is another program.
        named = address.scheme == "http" and address.port == port
    except ValueError:
        return False
    return named and _is_here(address.hostname or "")


def _is_here(host: str) -> bool:
    """Whether *host* is this computer. Nothing is sent, and no name is looked up."""
    if host in ("localhost", socket.gethostname().lower()):
        return True
    try:
        version = ipaddress.ip_address(host).version
    except ValueError:
        return False
    try:
        family = socket.AF_INET6 if version == 6 else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.bind((host, 0))  # Works only for an address of this computer.
    except OSError:
        return False
    return True


def write_pid(pid: int) -> Path:
    """Persist *pid* to the canonical PID file, after the caller verified it."""
    from tokenpak import _paths

    _paths.ensure_home()
    target = pid_path()
    target.write_text(str(pid))
    return target


def clear_pid() -> None:
    """Remove PID files from the homes this install may own. Never raises.

    Sweeping every candidate home is right for the ordinary case: a stale PID
    left in the legacy home should not outlive a restart. It is wrong under an
    explicit ``TOKENPAK_HOME``, which exists to sandbox — there, sweeping the
    real homes deletes the operator's live PID file and orphans a proxy this
    install does not own. `setup` reaches this on its "proxy did not start"
    branch, and a sandbox is precisely where a start is most likely to fail.
    """
    import os

    from tokenpak import _paths

    override = os.environ.get("TOKENPAK_HOME", "").strip()
    if override:
        bases = [Path(override).expanduser()]
    else:
        bases = _paths.read_candidates()

    for base in bases:
        try:
            (base / PID_FILENAME).unlink(missing_ok=True)
        except OSError:
            pass


def clear_stale_pid(ended: Optional[int] = None) -> None:
    """Remove the record of a proxy that does not run, or of *ended*.

    Another command can have started a proxy in the meantime. Nobody could stop
    this one without its record.
    """
    recorded, _ = read_pid()
    if recorded is not None and (recorded == ended or not pid_alive(recorded)):
        clear_pid()


def _is_our_proxy(pid: int, record: Path) -> bool:
    """Whether *pid* is the proxy of *record*, and not a program that got its number later."""
    from tokenpak.platform import process

    if process.is_windows():
        # The record is written while the proxy runs. A later program is younger.
        started = process.started_at(pid)
        try:
            return started is None or started <= record.stat().st_mtime + 1
        except OSError:
            return False
    command = process.command_line(pid)
    return command is None or "tokenpak" in command


def stop_proxy(
    pid: int,
    record: Path,
    *,
    force: bool = False,
    waiting: Callable[[float], None] = lambda _seconds: None,
) -> str:
    """Stop the proxy *pid* from the PID file *record* and wait until it has ended.

    It finishes its running requests first and writes the last rows of its
    ledger; *force* ends it at once. *waiting* gets the longest time for this
    when it takes more than a second.

    Return ``stopped``, ``not_running``, ``not_ours`` or, when the time was not
    enough, ``still_running``. Raise ``OSError`` when the system refuses.
    """
    from tokenpak.platform import process

    if not process.pid_alive(pid):
        return "not_running"
    # On Windows, only a TokenPak proxy can be asked. An older one cannot.
    asked = process.is_windows() and not force and process.request_stop(pid)
    if not asked:
        if not _is_our_proxy(pid, record):
            return "not_ours"
        try:
            if force or process.is_windows():
                os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            else:
                process.request_stop(pid)
        except ProcessLookupError:
            return "not_running"
    try:
        limit = max(0.0, float(os.environ.get("TOKENPAK_SHUTDOWN_TIMEOUT", "30")))
    except ValueError:
        limit = 30.0
    limit += STOP_MARGIN_S
    started = time.monotonic()
    told = False
    while process.pid_alive(pid):
        elapsed = time.monotonic() - started
        if elapsed > limit:
            return "still_running"
        if elapsed > 1 and not told:
            told = True
            waiting(limit)
        time.sleep(0.05 if elapsed < 1 else 0.2)
    return "stopped"


def await_start(
    proc: Any,
    port: int,
    *,
    timeout: float = DEFAULT_START_TIMEOUT_S,
) -> LifecycleSnapshot:
    """Wait for *proc* to become a healthy proxy, or report why it did not.

    Polls the child's own exit status alongside ``/health``. If the child dies
    the loop stops immediately rather than waiting out the timeout and then
    reporting a stranger's healthy port as success.
    """
    deadline = time.monotonic() + timeout
    exit_code: Optional[int] = None
    while time.monotonic() < deadline:
        exit_code = proc.poll()
        if exit_code is not None:
            break
        ok, payload = probe_health(port, timeout=1.0)
        if ok:
            snap = LifecycleSnapshot(
                port=port,
                pid=proc.pid,
                pid_source=str(pid_path()),
                pid_alive=True,
                health_ok=True,
                health_payload=payload,
                port_in_use=True,
            )
            snap.owned = _health_identifies_pid(payload, proc.pid)
            from tokenpak import _paths

            cfg = _paths.config_read_path()
            snap.configured = cfg is not None
            snap.config_path = str(cfg) if cfg else None
            snap.routed = _client_routed(port)
            return snap
        time.sleep(0.25)

    snap = snapshot(port)
    snap.pid = proc.pid
    if exit_code is not None:
        snap.pid_alive = False
        snap.reasons.insert(0, f"proxy process exited immediately with code {exit_code}")
    else:
        snap.reasons.insert(0, f"proxy did not become healthy within {timeout:.0f}s")
    return snap

# SPDX-License-Identifier: Apache-2.0
"""``tokenpak update apply`` — load a pending update, only when nothing is in use.

An update is *pending* when a newer version is staged or installed than the
one the proxy is running (see :mod:`tokenpak.core.runtime.update_pending`).
This command restarts the TokenPak services so that version takes effect. It
never switches versions under a live session: if a request is in flight or a
client is connected to the proxy, it refuses, changes nothing and exits with
``EXIT_BUSY``.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import time
from typing import Any, Callable, Optional

from tokenpak.cli.exit_codes import (
    EXIT_BUSY,
    EXIT_FAILURE,
    EXIT_MISSING_PREREQUISITE,
    EXIT_OK,
)
from tokenpak.core.runtime import update_pending as _pending

#: Spacing between the two idle observations, and the quiet window they bound.
PROBE_INTERVAL_SECONDS = 5.0
_STARTUP_WAIT_SECONDS = 20.0
_SYSTEMCTL_TIMEOUT_SECONDS = 60


def _port() -> int:
    """Check for active clients on the same port that setup and start use."""
    from tokenpak.core.runtime._proxy_port import selected_port

    return selected_port(strict=False)


def established_connections(port: int) -> Optional[int]:
    """Count established inbound TCP connections to *port*.

    Returns ``None`` where the kernel table is not readable (non-Linux), so the
    caller can say the check was not possible instead of claiming idle.
    """
    total = 0
    seen = False
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name, encoding="ascii") as handle:
                rows = handle.read().splitlines()[1:]
        except OSError:
            continue
        seen = True
        for row in rows:
            fields = row.split()
            if len(fields) < 4 or fields[3] != "01":
                continue
            try:
                if int(fields[1].rsplit(":", 1)[1], 16) == port:
                    total += 1
            except (IndexError, ValueError):
                continue
    return total if seen else None


def _watched_ports(proxy_port: int) -> list[int]:
    """Ports whose inbound connections count as "in use": the proxy and, when
    the Pro daemon has published its port, the daemon."""
    ports = [proxy_port]
    try:
        import json

        from tokenpak.licensing.daemon_probe import sock_info_path

        daemon = int(json.loads(sock_info_path().read_text(encoding="utf-8"))["port"])
        if daemon not in ports:
            ports.append(daemon)
    except Exception:
        pass
    return ports


def sample(port: Optional[int] = None) -> dict[str, Any]:
    """One read-only observation of the proxy (and daemon) for the idle gate.

    Without *port* it observes the port that ``tokenpak start`` selects and,
    when that differs, 8766, where a service unit with ``serve --port 8766``
    listens. The second observation is kept under ``"also"``.
    """
    from tokenpak.core.runtime import lifecycle

    if port is None:
        first, *others = _pending._proxy_ports()
        obs = sample(first)
        if others:
            obs["also"] = [sample(other) for other in others]
            for extra in obs["also"]:
                for counted in set(extra["inbound"]) & set(obs["inbound"]):
                    del extra["inbound"][counted]  # the daemon, counted once
        return obs
    ok, health = lifecycle.probe_health(port, timeout=2.0)
    inbound = {p: established_connections(p) for p in _watched_ports(port)} if ok else {}
    return {"port": port, "up": ok, "health": health if ok else {}, "inbound": inbound}


def _each(obs: dict[str, Any]) -> list[dict[str, Any]]:
    """The per-port observations in *obs*."""
    return [obs, *obs.get("also", [])]


def _sample_busy(obs: dict[str, Any]) -> Optional[str]:
    """Why an observation is not idle on any port it covers, or ``None``."""
    for one in _each(obs):
        reason = _port_busy(one)
        if reason:
            return f"{reason} (port {one['port']})" if "port" in one else reason
    return None


def _port_busy(obs: dict[str, Any]) -> Optional[str]:
    """Why a single-port observation is not idle, or ``None``."""
    if not obs["up"]:
        return None  # nothing answering: nothing to interrupt
    try:
        in_flight = int(obs["health"].get("in_flight_requests") or 0)
    except (TypeError, ValueError):
        in_flight = 0
    if in_flight > 0:
        noun = "request" if in_flight == 1 else "requests"
        return f"{in_flight} {noun} in flight"
    clients = sum(n or 0 for n in obs["inbound"].values())
    if clients:
        noun = "client is" if clients == 1 else "clients are"
        return f"{clients} {noun} connected to TokenPak"
    return None


def _changed_between(first: dict[str, Any], second: dict[str, Any]) -> Optional[str]:
    """Why two idle observations are not a stable idle window, or ``None``."""
    firsts, seconds = _each(first), _each(second)
    if len(firsts) != len(seconds):
        return "the proxy changed state during the check"
    for one, two in zip(firsts, seconds):
        reason = _port_changed(one, two)
        if reason:
            return reason
    return None


def _port_changed(first: dict[str, Any], second: dict[str, Any]) -> Optional[str]:
    """Why two single-port observations are not a stable idle window, or ``None``."""
    if first["up"] != second["up"]:
        return "the proxy changed state during the check"
    if not first["up"]:
        return None
    one, two = first["health"], second["health"]
    if one.get("requests_total") != two.get("requests_total"):
        return "requests arrived during the check"
    if one.get("pid") != two.get("pid"):
        return "the proxy process changed during the check"
    return None


def idle_gate(
    *,
    interval: Optional[float] = None,
    sleeper: Callable[[float], None] = time.sleep,
    observe: Optional[Callable[[], dict[str, Any]]] = None,
) -> tuple[Optional[str], dict[str, Any]]:
    """Two idle observations ``interval`` seconds apart, with no traffic between.

    Returns ``(reason, last_observation)``; ``reason`` is ``None`` when idle.
    ``interval``, ``sleeper`` and ``observe`` are injectable for tests.
    """
    look = observe or sample
    wait = PROBE_INTERVAL_SECONDS if interval is None else interval
    first = look()
    reason = _sample_busy(first)
    if reason:
        return reason, first
    if any(one["up"] for one in _each(first)):
        sleeper(wait)
    second = look()
    reason = _sample_busy(second) or _changed_between(first, second)
    return reason, second


def busy_reason(port: Optional[int] = None) -> Optional[str]:
    """Why the proxy is in use right now (single observation), or ``None``."""
    return _sample_busy(sample(port))


def _systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        timeout=_SYSTEMCTL_TIMEOUT_SECONDS,
    )


def _units_loaded(units: list[str]) -> bool:
    """True when systemd (user) knows every unit in *units*."""
    if not shutil.which("systemctl"):
        return False
    try:
        for unit in units:
            result = _systemctl("show", "-p", "LoadState", "--value", unit)
            if result.returncode != 0 or result.stdout.strip() != "loaded":
                return False
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _manual_step(found: _pending.PendingUpdate, units: list[str]) -> str:
    if found.source == _pending.SOURCE_STAGED and units:
        joined = " ".join(units)
        return f"systemctl --user stop {joined} && systemctl --user start {joined}"
    return "tokenpak restart"


def _wait_for_version(target: str) -> Optional[str]:
    """Poll /health until it reports a version, return it (or None on timeout)."""
    deadline = time.monotonic() + _STARTUP_WAIT_SECONDS
    while time.monotonic() < deadline:
        live = _pending._health_version(1.0)
        if live:
            return live
        time.sleep(1.0)
    return None


def run(args: argparse.Namespace) -> int:
    """Entry point for ``tokenpak update apply``."""
    check_only = bool(getattr(args, "apply_check", False))
    found = _pending.detect(probe=True, timeout=2.0)

    if not found.pending:
        print("No update is pending. Nothing to apply.")
        return EXIT_OK

    print(f"Update pending: {found.summary()}")

    reason, last = idle_gate()
    if reason:
        print(f"✗ Not applied: {reason}.")
        print("  Nothing was changed. Run `tokenpak update apply` when the proxy is idle,")
        print("  or restart it yourself when you are ready.")
        return EXIT_BUSY

    units = _pending.stack_units() if found.source == _pending.SOURCE_STAGED else []
    managed = list(units) if units else ["tokenpak-proxy.service"]
    use_systemd = _units_loaded(managed)

    if check_only:
        print("Dry run: the proxy is idle, so this would apply now.")
        if use_systemd:
            print(f"  Would restart: {', '.join(managed)}")
        else:
            print(f"  No service manager detected. Manual step: {_manual_step(found, units)}")
        return EXIT_OK

    if not use_systemd:
        print("✗ No service manager detected for TokenPak, so nothing was restarted.")
        print(f"  Apply it yourself: {_manual_step(found, units)}")
        return EXIT_MISSING_PREREQUISITE

    # Re-probe immediately before acting: traffic may have arrived since the gate.
    again = sample()
    reason = _sample_busy(again) or _changed_between(last, again)
    if reason:
        print(f"✗ Not applied: {reason}.")
        print("  Nothing was changed. Run `tokenpak update apply` when the proxy is idle.")
        return EXIT_BUSY

    try:
        if found.source == _pending.SOURCE_STAGED:
            # Stop the whole stack, then start it: the staged version switches
            # in only on a whole-stack start, never on a single-unit restart.
            stop = _systemctl("stop", *managed)
            start = _systemctl("start", *managed) if stop.returncode == 0 else stop
            failed = start if start.returncode != 0 else None
        else:
            result = _systemctl("restart", *managed)
            failed = result if result.returncode != 0 else None
    except (OSError, subprocess.SubprocessError) as error:
        print(f"✗ Could not run systemctl: {error}")
        print(f"  Apply it yourself: {_manual_step(found, units)}")
        return EXIT_FAILURE

    if failed is not None:
        detail = (failed.stderr or failed.stdout or "").strip()
        print(f"✗ Restart failed (systemctl exit {failed.returncode}).")
        if detail:
            print(f"  {detail.splitlines()[0]}")
        print("  Check with: tokenpak status")
        return EXIT_FAILURE

    live = _wait_for_version(found.target or "")
    if live and live == found.target:
        print(f"✓ Applied. TokenPak {live} is running.")
        return EXIT_OK
    if live:
        print(f"✗ Restarted, but the proxy still reports {live} (expected {found.target}).")
        print("  Check with: tokenpak doctor")
        return EXIT_FAILURE
    print("✗ Restarted, but the proxy did not answer in time.")
    print("  Check with: tokenpak status")
    return EXIT_FAILURE


def add_parser(update_parser: Any) -> None:
    """Register ``apply`` under the existing ``update`` command."""
    sub = update_parser.add_subparsers(dest="update_action", metavar="{apply}")
    apply_p = sub.add_parser(
        "apply",
        help="Load a pending update (only when nothing is in use)",
        description=(
            "Restart TokenPak so a staged or installed update takes effect. "
            "Refuses, and changes nothing, while a request is in flight or a "
            "client is connected."
        ),
    )
    apply_p.add_argument(
        "--check",
        action="store_true",
        dest="apply_check",
        help="Report whether it would apply now, without restarting anything",
    )

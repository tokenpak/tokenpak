# SPDX-License-Identifier: Apache-2.0
"""The names of this machine, for the ``Host`` checks of the proxy and the other servers."""

from __future__ import annotations

import socket
import threading
import time


class _MachineNames:
    """This machine's host name and, when the resolver has given it, its full name.

    ``socket.getfqdn`` sends a question to the resolver, which can take 35 seconds where
    the machine name does not resolve. So it runs at most once, in the background, and
    only when a request has a ``Host`` that nothing else explains. That request waits
    for a short time and is refused without an answer. An answer that comes later counts
    for the requests after it. A lookup that fails only narrows the set.
    """

    #: From the start of the lookup, for all requests together.
    _MAX_WAIT_SECONDS = 2.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._short: str | None = None
        self._full = ""
        self._answered = threading.Event()
        self._deadline: float | None = None  # None until the lookup starts.

    def short(self) -> str:
        """Return the host name. The system knows it without the resolver."""
        if self._short is None:
            try:
                self._short = socket.gethostname()
            except Exception:  # noqa: BLE001 - a failure only narrows the set
                self._short = ""
        return self._short

    def full(self, *, wait: bool) -> str:
        """Return the full name as the resolver spells it, or "" while it is not known.

        The first call starts the lookup. Only with *wait* does a call wait for it.
        """
        with self._lock:
            if self._deadline is None:
                thread = threading.Thread(
                    target=self._resolve, name="tokenpak-machine-name", daemon=True
                )
                try:
                    thread.start()
                except RuntimeError:  # No thread to spare: a later request asks.
                    return ""
                self._deadline = time.monotonic() + self._MAX_WAIT_SECONDS
        if wait:
            self._answered.wait(max(0.0, self._deadline - time.monotonic()))
        return self._full

    def _resolve(self) -> None:
        try:
            self._full = socket.getfqdn()
        except Exception:  # noqa: BLE001 - resolver failure only narrows the set
            pass
        finally:
            self._answered.set()


_names = _MachineNames()

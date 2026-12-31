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
    only when a request has a ``Host`` that nothing else explains. A name that starts like
    the full name of this machine does, with the host name, waits for the answer. Each other
    one waits for a short time and is refused without an answer. An answer that comes later
    counts for the requests after it. A lookup that fails only narrows the set.
    """

    #: From the start of the lookup, for all requests together.
    _MAX_WAIT_SECONDS = 2.0
    #: For a name that starts with the host name. The resolver ends long before this.
    _MAX_WAIT_OWN_NAME_SECONDS = 60.0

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

    def full(self, *, wait: bool, asked: str = "") -> str:
        """Return the full name as the resolver spells it, or "" while it is not known.

        The first call starts the lookup. Only with *wait* does a call wait for it, and
        longer when *asked*, the name in the request, can be the full name.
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
            host = self.short().partition(".")[0].lower()
            own = bool(host) and asked.lower().startswith(f"{host}.")
            more = self._MAX_WAIT_OWN_NAME_SECONDS - self._MAX_WAIT_SECONDS if own else 0.0
            self._answered.wait(max(0.0, self._deadline + more - time.monotonic()))
        return self._full

    def _resolve(self) -> None:
        try:
            self._full = socket.getfqdn()
        except Exception:  # noqa: BLE001 - resolver failure only narrows the set
            pass
        finally:
            self._answered.set()


_names = _MachineNames()

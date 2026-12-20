# SPDX-License-Identifier: Apache-2.0
"""One check for each address that a command gives to ``ssh`` or ``scp``.

OpenSSH reads an address that starts with ``-`` as an option, and some options
run a program. So the host and the user are checked here, and each command also
puts ``--`` in front of the address.
"""

from __future__ import annotations

from urllib.parse import unquote


def ssh_target(host: object, user: object = None) -> str:
    """Return ``user@host``, or *host* when it names its user. Raises ValueError."""
    target = str(host or "").strip()
    if not target:
        raise ValueError("Host is required.")
    login = str(user or "").strip()
    if login and "@" not in target:
        target = f"{login}@{target}"
    # `ssh` reads `ssh://user@host:port` too, with `%2d` for `-`.
    scheme, separator, rest = target.partition("://")
    plain = unquote(rest) if separator and scheme.lower() in ("ssh", "scp") else target
    login, at, address = plain.rpartition("@")
    parts = [login, address] if at else [address]
    # The name of a Windows user can contain a space, the name of a host cannot.
    if " " in address or any(
        not part or part.startswith("-") or not part.isprintable() for part in parts
    ):
        raise ValueError(f"{target!r} is not a valid SSH address.")
    return target

# SPDX-License-Identifier: Apache-2.0
"""Host-bound task CLI. Pass one operation in argv and one JSON object on stdin."""

from __future__ import annotations

import json
import sys
from typing import TextIO

from ._task_messages import TOOLS, TaskMessages, load_request

__all__: list[str] = []
_MAX_REQUEST = 128 * 1024


def main(
    argv: list[str] | None = None,
    *,
    commands: TaskMessages | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """The trusted host injects commands. No arguments or settings can create a binding."""
    argv = sys.argv[1:] if argv is None else argv
    out = sys.stdout if stdout is None else stdout
    if argv == ["--help"]:
        names = ", ".join(t["name"] for t in (commands.tools if commands else TOOLS))
        print(
            f"Choose one of {names}. Pass a JSON object on stdin. Requires a bound task host.",
            file=out,
        )
        return 0
    try:
        if (
            commands is None
            or len(argv) != 1
            or argv[0] not in {tool["name"] for tool in commands.tools}
        ):
            raise PermissionError
        source = getattr(sys.stdin, "buffer", sys.stdin) if stdin is None else stdin
        raw = source.read(_MAX_REQUEST + 1)
        if len(raw) > _MAX_REQUEST:
            raise ValueError("Request too large")
        result = commands.call(argv[0], load_request(raw))
        text = json.dumps(result)
    except Exception:
        # Do not echo arguments, body text, host paths or backend exceptions.
        print('{"error":"Task operation unavailable"}', file=out)
        return 1
    print(text, file=out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

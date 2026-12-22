# SPDX-License-Identifier: Apache-2.0
"""Native Claude session binding/title/compaction hooks and the content-free shared footer.

The footer runs on Windows, and on Linux and macOS when the user chose its fields.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from tokenpak.companion import _active_refs, _footer
from tokenpak.status.binding import ENV, valid_session, write_session

__all__: list[str] = []


def handle(payload: dict, action: str) -> int:
    sid = payload.get("session_id")
    if not valid_session(sid):
        raise ValueError("native Claude session ID is missing or invalid")
    directory = os.environ.get(ENV)
    if action == "bind":
        if payload.get("hook_event_name") != "SessionStart":
            raise ValueError("binding requires SessionStart")
        if directory:
            write_session(sid)
    elif action == "title":
        if directory and payload.get("source") == "clear":
            path = Path(directory) / "session_title.json"
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                print(json.dumps(data))
    elif action == "compact":
        answer = _active_refs.hook_answer(payload)
        if answer:
            print(json.dumps(answer))
    elif action in ("status", "chosen-status"):
        # ``chosen-status``: the reader of Linux and macOS draws its own line when the
        # user chose no footer for Claude Code. Exit code 3 says so, with no output.
        if action == "chosen-status" and not _footer.layout_chosen("claude"):
            return 3
        # Shared footer engine: host metrics + local cache clock + optional
        # hook budget snapshot. Zero network, database scan, or jq on redraw.
        footer = _footer.format_footer(
            payload,
            client="claude",
            session_dir=Path(directory) if directory else None,
        )
        # An empty line would still take a row of the terminal.
        if footer:
            print(footer)
    else:
        raise ValueError("unknown native hook action")
    return 0


def main() -> int:
    try:
        raw = sys.stdin.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("hook input exceeds 1 MiB")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("hook input must be an object")
        return handle(payload, sys.argv[1])
    except Exception as exc:
        print(f"tokenpak: native Claude hook failed ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

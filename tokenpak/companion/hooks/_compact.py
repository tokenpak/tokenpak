# SPDX-License-Identifier: Apache-2.0
"""``SessionStart`` hook of Claude Code for a compaction (Linux and macOS).

It names what the session can load again (``_active_refs``). In all other cases, and after
each error, it prints nothing and ends with 0, because the session can go on without it.
Windows has the same in ``windows_native.py``.
"""

from __future__ import annotations

import json
import sys

from tokenpak.companion import _active_refs

__all__: list[str] = []

_MAX_INPUT = 1024 * 1024


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read(_MAX_INPUT + 1))
        answer = _active_refs.hook_answer(payload) if isinstance(payload, dict) else None
        if answer:
            print(json.dumps(answer))
    except Exception:  # The client would show an error to the user.
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Start hook_runner.py for one Codex event with the Python of this installation.
tokenpak_codex_hook() {
    local here python
    here="$(dirname "${BASH_SOURCE[0]}")"
    python="${TOKENPAK_COMPANION_PYTHON:-}"
    if [ -z "$python" ]; then
        # A plain `codex` start does not name the interpreter. This file is in
        # <prefix>/lib/pythonX.Y/site-packages/tokenpak/companion/codex.
        python="$here/../../../../../../bin/python3"
        [ -x "$python" ] || python=python3
    fi
    "$python" "$here/hook_runner.py" "$1"
    # Only a refusal stops the user's turn. Python also ends with 2 when it
    # cannot open its file, and that is not a refusal.
    [ $? -eq 2 ] && [ -r "$here/hook_runner.py" ] && exit 2
    exit 0
}

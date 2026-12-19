#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# pre_send.py does the work. This file stays for sessions that an older version
# started: their settings name it, and Claude Code reads the settings only once.
here="$(dirname "${BASH_SOURCE[0]}")"
"${TOKENPAK_COMPANION_PYTHON:-python3}" "$here/pre_send.py"
# Only a refusal stops the user's turn. Python also ends with 2 when it cannot
# open its file, and that is not a refusal.
[ $? -eq 2 ] && [ -r "$here/pre_send.py" ] && exit 2
exit 0

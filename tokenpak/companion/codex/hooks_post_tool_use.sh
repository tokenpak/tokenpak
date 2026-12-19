#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Codex PostToolUse hook. hook_runner.py does the work. This file stays, because
# Codex trusts a hook by the text of its command, and that text names this file.
if [ -z "${TOKENPAK_COMPANION_RESPONSE_HARDCAP_TOKENS:-}" ]; then
    cat >/dev/null # Without this limit, there is nothing to check after a tool call.
    exit 0
fi
. "$(dirname "${BASH_SOURCE[0]}")/hooks_run.sh"
tokenpak_codex_hook PostToolUse

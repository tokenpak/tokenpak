#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Codex UserPromptSubmit hook. hook_runner.py does the work. This file stays, because
# Codex trusts a hook by the text of its command, and that text names this file.
. "$(dirname "${BASH_SOURCE[0]}")/hooks_run.sh"
tokenpak_codex_hook UserPromptSubmit

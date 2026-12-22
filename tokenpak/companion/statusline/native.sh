#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Claude-native reader.
#
#   native.sh [FOOTER_FILE ...] [-- PYTHON_COMMAND ...]
#
# The launcher gives the places of footer.json and the command of the shared footer.
# Without TOKENPAK_FOOTER_ITEMS or TOKENPAK_FOOTER_PRESET, and without a footer.json
# that can choose the footer of Claude Code, a redraw uses no HTTP, database scan,
# Python or cache write: it prints the forecast line that the status writer made.
# Otherwise the shared footer of TokenPak draws the line, as on Windows. It decides
# by the rules of Python; when it finds no choice for Claude Code, or fails, the
# forecast line is printed.
source "$(dirname "${BASH_SOURCE[0]}")/cache.sh"
footer_files=()
while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
    footer_files+=("$1")
    shift
done
[ "$#" -gt 0 ] && shift
footer_command=("$@")

# A quick test only: the shared footer decides. Python reads the first footer.json
# that exists, at most 64 KiB of it.
tp_footer_chosen() {
    local file
    [[ "${TOKENPAK_FOOTER_ITEMS:-}" =~ [^[:space:]] ]] && return 0
    [[ "${TOKENPAK_FOOTER_PRESET:-}" =~ [^[:space:]] ]] && return 0
    for file in "${footer_files[@]}"; do
        [ -e "$file" ] || continue
        [ -f "$file" ] || return 1
        command -v jq >/dev/null 2>&1 || return 0
        head -c 65537 -- "$file" 2>/dev/null | jq -e 'type == "object" and (has("items") or has("preset") or has("rows") or has("modes") or ((.clients | type) == "object" and (.clients | has("claude"))))' >/dev/null 2>&1
        return
    done
    return 1
}

input=""
command -v head >/dev/null 2>&1 && input=$(head -c 1048577)
cat >/dev/null
columns=$(tp_columns)
[ "$columns" -gt 4 ] && columns=$((columns - 4))
if [ "${#footer_command[@]}" -gt 0 ] && [ "${#input}" -le 1048576 ] && tp_footer_chosen; then
    if line=$(printf '%s' "$input" | COLUMNS="$columns" "${footer_command[@]}" 2>/dev/null); then
        printf '%s' "$line"
        exit 0
    fi
fi

TP_LINE="TokenPak | status unavailable"
if command -v jq >/dev/null 2>&1 && [ "${#input}" -le 65536 ]; then
    sid=$(printf '%s' "$input" | jq -er 'select(type == "object") | .session_id | select(type == "string" and test("^[A-Za-z0-9_-]{1,64}$"))' 2>/dev/null)
    tp_read_line "$sid" "$columns" "${TOKENPAK_COMPANION_SESSION_DIR:-}"
fi
tp_print_line "$columns"
exit 0

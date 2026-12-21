#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Claude-native reader.
#
#   native.sh [FOOTER_FILE ...] [-- PYTHON_COMMAND ...]
#
# The launcher gives the places of footer.json and the command of the shared footer.
# Without a footer.json there and without TOKENPAK_FOOTER_ITEMS or
# TOKENPAK_FOOTER_PRESET, a redraw uses no HTTP, database scan, Python or cache
# write: it prints a line that the status writer made. With one of them, the shared
# footer of TokenPak draws the line, as on Windows; if it fails, the line of the
# status writer is printed.
source "$(dirname "${BASH_SOURCE[0]}")/cache.sh"
footer_files=()
while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
    footer_files+=("$1")
    shift
done
[ "$#" -gt 0 ] && shift
footer_command=("$@")

tp_footer_chosen() {
    local file
    [[ "${TOKENPAK_FOOTER_ITEMS:-}" =~ [^[:space:]] ]] && return 0
    [[ "${TOKENPAK_FOOTER_PRESET:-}" =~ [^[:space:]] ]] && return 0
    for file in "${footer_files[@]}"; do
        [ -f "$file" ] && return 0
    done
    return 1
}

input=""
command -v head >/dev/null 2>&1 && input=$(head -c 1048577)
cat >/dev/null
if [ "${#footer_command[@]}" -gt 0 ] && [ "${#input}" -le 1048576 ] && tp_footer_chosen; then
    if line=$(printf '%s' "$input" | "${footer_command[@]}" 2>/dev/null); then
        printf '%s' "$line"
        exit 0
    fi
fi

columns=$(tp_columns)
[ "$columns" -gt 4 ] && columns=$((columns - 4))
TP_LINE="TokenPak | status unavailable"
if command -v jq >/dev/null 2>&1 && [ "${#input}" -le 65536 ]; then
    sid=$(printf '%s' "$input" | jq -er 'select(type == "object") | .session_id | select(type == "string" and test("^[A-Za-z0-9_-]{1,64}$"))' 2>/dev/null)
    tp_read_line "$sid" "$columns" "${TOKENPAK_COMPANION_SESSION_DIR:-}"
fi
tp_print_line "$columns"
exit 0

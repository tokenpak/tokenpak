#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Claude-native reader.
#
#   native.sh [FOOTER_FILE ...] [-- PYTHON_COMMAND ...]
#
# New launches pass just -- and the shared renderer. Older overlays with a list of
# footer.json paths selected it only for a custom layout. Preserve those sessions
# and the cached forecast fallback if the shared renderer cannot run.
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
    [ "${#footer_files[@]}" -eq 0 ] && return 0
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

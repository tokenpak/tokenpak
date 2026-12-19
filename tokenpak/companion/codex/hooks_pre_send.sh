#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# ──────────────────────────────────────────────────────────────
# Codex UserPromptSubmit hook — pure bash, ~30ms target.
#
# Reads JSON from stdin with: session_id, transcript_path, cwd,
# hook_event_name, model, prompt.
#
# Outputs:
#   - Cost estimate to stderr (visible in Codex TUI)
#   - Budget block via exit code 2 if over limit
# ──────────────────────────────────────────────────────────────

INPUT=$(cat)

[ "${TOKENPAK_COMPANION_ENABLED:-1}" = "0" ] && exit 0

if command -v jq >/dev/null 2>&1; then
    TRANSCRIPT=$(echo "$INPUT" | jq -r '.transcript_path // empty' 2>/dev/null)
    SESSION_ID=$(echo "$INPUT" | jq -r '.session_id // empty' 2>/dev/null)
    MODEL=$(echo "$INPUT" | jq -r '.model // empty' 2>/dev/null)
    PROMPT=$(echo "$INPUT" | jq -r '.prompt // empty | gsub("[\\r\\n]"; " ")' 2>/dev/null)
else
    TRANSCRIPT=$(echo "$INPUT" | sed -n 's/.*"transcript_path"\s*:\s*"\([^"]*\)".*/\1/p')
    SESSION_ID=$(echo "$INPUT" | sed -n 's/.*"session_id"\s*:\s*"\([^"]*\)".*/\1/p')
    MODEL=$(echo "$INPUT" | sed -n 's/.*"model"\s*:\s*"\([^"]*\)".*/\1/p')
    PROMPT=$(echo "$INPUT" | sed -n 's/.*"prompt"\s*:\s*"\([^"]*\)".*/\1/p')
fi

# Session-binding marker (atomic tmp+mv): the companion MCP server — a
# separate long-lived process — binds its active session id from this
# run-dir file. Without it, a stale marker from an earlier session causes
# cross-session misattribution of journal/budget writes. Mirrors
# companion/hooks/pre_send.py:_write_session_marker; must run BEFORE any
# early exit.
if [[ "$SESSION_ID" =~ ^[A-Za-z0-9_-]{1,64}$ ]]; then
    RUN_DIR="${TOKENPAK_COMPANION_SESSION_DIR:-${TOKENPAK_COMPANION_JOURNAL_DIR:-$HOME/.tokenpak/companion}/run}"
    _TP_CUR=""
    if [ -f "$RUN_DIR/current-session" ]; then
        IFS= read -r _TP_CUR < "$RUN_DIR/current-session" 2>/dev/null
    fi
    # Hot-path guard: rewrite only on session change (builtin read, no spawns).
    if [ "$_TP_CUR" != "$SESSION_ID" ]; then
        mkdir -p "$RUN_DIR" 2>/dev/null
        if (umask 077; printf '%s' "$SESSION_ID" > "$RUN_DIR/current-session.$$.tmp") 2>/dev/null; then
            mv -f "$RUN_DIR/current-session.$$.tmp" "$RUN_DIR/current-session" 2>/dev/null \
                || rm -f "$RUN_DIR/current-session.$$.tmp" 2>/dev/null
        fi
    fi
fi

# Dedupe key — sha256(entry_type US content US metadata_json), matching the
# canonical hash computed by the python journal writers (companion/_sqlite.py).
# Empty output (no sha tool available) degrades to a NULL hash: the row is
# still written, just without dedupe protection.
_tp_entry_hash() {
    if command -v sha256sum >/dev/null 2>&1; then
        printf '%s\037%s\037%s' "$1" "$2" "$3" | sha256sum 2>/dev/null | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then
        printf '%s\037%s\037%s' "$1" "$2" "$3" | shasum -a 256 2>/dev/null | awk '{print $1}'
    fi
}

# Best-effort additive schema upgrade so INSERT OR IGNORE can carry the
# content_hash dedupe key on databases created before the column existed.
# The ALTER fails harmlessly once the column is present; nothing is ever
# rewritten or deleted.
_tp_ensure_dedupe_schema() {
    sqlite3 -cmd ".timeout 5000" "$1" \
        "ALTER TABLE entries ADD COLUMN content_hash TEXT;" >/dev/null 2>&1
    sqlite3 -cmd ".timeout 5000" "$1" \
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_dedupe ON entries(session_id, entry_type, content_hash) WHERE content_hash IS NOT NULL;" >/dev/null 2>&1
}

_tp_derive_codex_title() {
    local raw="$1" line="" clean="" prev=""
    raw="${raw#"${raw%%[![:space:]]*}"}"
    [ -z "$raw" ] && return 1
    case "$raw" in /*) return 1 ;; esac
    while IFS= read -r line; do
        line=$(printf '%s' "$line" | tr -d '\000-\037\177' | sed -E 's/[[:space:]]+/ /g; s/^[[:space:]]+//; s/[[:space:]]+$//')
        if [ -n "$line" ]; then
            clean="$line"
            break
        fi
    done <<< "$raw"
    [ -z "$clean" ] && return 1
    local i=0
    while [ "$i" -lt 4 ]; do
        prev="$clean"
        clean=$(printf '%s' "$clean" | sed -E 's/^([Hh]ey([[:space:]]+there)?|[Hh]i([[:space:]]+there)?|[Hh]ello([[:space:]]+there)?|[Pp]lease|[Cc]an[[:space:]]+you([[:space:]]+please)?|[Cc]ould[[:space:]]+you([[:space:]]+please)?|[Ww]ould[[:space:]]+you([[:space:]]+please)?|[Hh]elp[[:space:]]+me([[:space:]]+to)?|[Ii][[:space:]]+(want|need|would[[:space:]]+like)[[:space:]]+(you[[:space:]]+)?to|[Ll]et'\''?s|[Ww]e[[:space:]]+need[[:space:]]+to|[Gg]o[[:space:]]+ahead[[:space:]]+and|[Qq]uickly|[Jj]ust)([[:space:],:;-]+|$)//')
        [ "$clean" = "$prev" ] && break
        i=$((i + 1))
    done
    clean=$(printf '%s' "$clean" | sed -E 's/^[[:space:].,:;!?_"'\''`-]+//; s/[[:space:].,:;!?_"'\''`-]+$//')
    [ "${#clean}" -lt 3 ] && return 1
    case "${clean,,}" in
        ok|okay|yes|yep|yeah|no|nope|hi|hey|hello|thanks|"thank you"|thx|ty|continue|"go ahead"|proceed|go|done|lgtm|sure|"sounds good")
            return 1 ;;
    esac
    if [ "${#clean}" -gt 44 ]; then
        clean="${clean:0:44}"
        case "$clean" in *" "*) clean="${clean% *}" ;; esac
        clean=$(printf '%s' "$clean" | sed -E 's/[[:space:].,:;!?_-]+$//')
    fi
    [ "${#clean}" -lt 3 ] && return 1
    local first="${clean:0:1}"
    printf '%s%s' "${first^^}" "${clean:1}"
}

_tp_update_codex_title() {
    [ "${TOKENPAK_CODEX_TITLE_MANAGED:-0}" = "1" ] || return 0
    local dyn="${TOKENPAK_COMPANION_DYNAMIC_TITLE:-1}"
    case "${dyn,,}" in 0|false|no|off) return 0 ;; esac
    local t_env="${TOKENPAK_COMPANION_TITLE:-1}"
    case "${t_env,,}" in 0|false|no|off) return 0 ;; esac
    [ -n "$PROMPT" ] || return 0
    [[ "$SESSION_ID" =~ ^[A-Za-z0-9_-]{1,64}$ ]] || return 0
    local jdir="${TOKENPAK_COMPANION_JOURNAL_DIR:-$HOME/.tokenpak/companion}"
    local title_file="$jdir/titles/$SESSION_ID"
    [ -s "$title_file" ] && return 0
    local derived=""
    derived=$(_tp_derive_codex_title "$PROMPT") || return 0
    mkdir -p "$jdir/titles" 2>/dev/null
    printf '%s\n' "$derived" > "$title_file" 2>/dev/null || true
    ( exec 2>/dev/null; printf '\033]0;📦 %s\007' "$derived" > /dev/tty ) || true
}

TOKENS=0
if [ -n "$TRANSCRIPT" ] && [ -f "$TRANSCRIPT" ]; then
    FILE_SIZE=$(stat -c%s "$TRANSCRIPT" 2>/dev/null || stat -f%z "$TRANSCRIPT" 2>/dev/null || echo 0)
    TOKENS=$((FILE_SIZE / 4))
fi

if [ "$TOKENS" -eq 0 ]; then
    _tp_update_codex_title
    exit 0
fi

TOKENS_FMT=$(printf '%d' "$TOKENS" | rev | sed 's/.\{3\}/&,/g' | rev | sed 's/^,//')

# Rate lookup: TSV snapshot generated by rates_snapshot.py — avoids
# hardcoded model enumerations (see feedback_always_dynamic.md rule).
# Fallback rate 3 matches registry's _UNKNOWN_DEFAULT for unknown models.
RATES_FILE="${TOKENPAK_COMPANION_RATES_FILE:-$HOME/.tokenpak/companion/run/model_rates.tsv}"
RATE=3
if [ -n "$MODEL" ] && [ -f "$RATES_FILE" ]; then
    # Exact match first, then prefix match (e.g. "gpt-4o-2026-01-01" → "gpt-4o")
    RATE=$(awk -F'\t' -v m="$MODEL" '
        $1 == m { print $2; exit }
    ' "$RATES_FILE" 2>/dev/null)
    if [ -z "$RATE" ]; then
        RATE=$(awk -F'\t' -v m="$MODEL" '
            BEGIN { best_len = 0; best = "" }
            index(m, $1) == 1 && length($1) > best_len { best_len = length($1); best = $2 }
            END { if (best != "") print best }
        ' "$RATES_FILE" 2>/dev/null)
    fi
    [ -z "$RATE" ] && RATE=3
fi

COST_MICRO=$((TOKENS * RATE / 1000))
COST_DOLLARS="$((COST_MICRO / 1000)).$(printf '%04d' $((COST_MICRO % 1000)))"

BUDGET="${TOKENPAK_COMPANION_BUDGET:-0}"
BUDGET_TAG=""

if [ "$BUDGET" != "0" ] && [ -n "$BUDGET" ]; then
    JOURNAL_DIR="${TOKENPAK_COMPANION_JOURNAL_DIR:-$HOME/.tokenpak/companion}"
    BUDGET_DB="$JOURNAL_DIR/budget.db"
    TODAY=$(date +%Y-%m-%d)
    DAILY_TOTAL="0.0"

    # Truthful daily spend: per (session, day) sum actual rows when any
    # exist, otherwise take the largest estimate — counts each message once
    # instead of summing the cumulative pre-send estimate series plus actuals.
    # Mirrors companion/_sqlite.py DAILY_SPEND_SQL, falling back to the legacy
    # model != '' heuristic on not-yet-migrated databases without a kind column.
    if [ -f "$BUDGET_DB" ] && command -v sqlite3 >/dev/null 2>&1; then
        DAILY_TOTAL=$(sqlite3 -cmd ".timeout 5000" "$BUDGET_DB" \
            "SELECT COALESCE(SUM(session_spend), 0) FROM (
                 SELECT CASE
                     WHEN SUM(CASE WHEN COALESCE(kind, CASE WHEN model = '' THEN 'estimate' ELSE 'actual' END) = 'actual' THEN 1 ELSE 0 END) > 0
                     THEN SUM(CASE WHEN COALESCE(kind, CASE WHEN model = '' THEN 'estimate' ELSE 'actual' END) = 'actual' THEN estimated_cost ELSE 0 END)
                     ELSE MAX(estimated_cost)
                 END AS session_spend
                 FROM companion_costs WHERE date = '$TODAY' GROUP BY session_id
             );" 2>/dev/null) || DAILY_TOTAL=$(sqlite3 -cmd ".timeout 5000" "$BUDGET_DB" \
            "SELECT COALESCE(SUM(session_spend), 0) FROM (
                 SELECT CASE
                     WHEN SUM(CASE WHEN model != '' THEN 1 ELSE 0 END) > 0
                     THEN SUM(CASE WHEN model != '' THEN estimated_cost ELSE 0 END)
                     ELSE MAX(estimated_cost)
                 END AS session_spend
                 FROM companion_costs WHERE date = '$TODAY' GROUP BY session_id
             );" 2>/dev/null || echo "0.0")
        [ -z "$DAILY_TOTAL" ] && DAILY_TOTAL="0.0"
    fi

    BUDGET_MICRO=$(echo "$BUDGET * 1000000" | bc 2>/dev/null | cut -d. -f1 || echo 0)
    DAILY_MICRO=$(echo "$DAILY_TOTAL * 1000000" | bc 2>/dev/null | cut -d. -f1 || echo 0)
    EST_MICRO=$((TOKENS * RATE))

    if [ "$((DAILY_MICRO + EST_MICRO))" -gt "${BUDGET_MICRO:-0}" ] 2>/dev/null; then
        MSG="tokenpak: budget exceeded (\$$DAILY_TOTAL / \$$BUDGET daily)"
        echo "$MSG" >&2
        # Codex hookSpecificOutput JSON block (audit delta hooks #3).
        # Mirrors companion/hooks/pre_send.py:103-110 + .sh reference.
        REASON=$(printf '%s' "$MSG" | sed 's/\\/\\\\/g; s/"/\\"/g')
        printf '{"hookSpecificOutput":{"hookEventName":"UserPromptSubmit","decision":"block","reason":"%s"}}\n' "$REASON"
        exit 2
    fi

    if [ "${BUDGET_MICRO:-0}" -gt 0 ] 2>/dev/null; then
        PCT=$((DAILY_MICRO * 100 / BUDGET_MICRO))
        [ "$PCT" -gt 50 ] && BUDGET_TAG="  budget ${PCT}%"
    fi
fi

if [ "${TOKENPAK_COMPANION_SHOW_COST:-1}" != "0" ]; then
    MODEL_TAG=""
    [ -n "$MODEL" ] && MODEL_TAG=" ($MODEL)"
    printf 'tokenpak: ~%s tokens  est $%s%s%s\n' "$TOKENS_FMT" "$COST_DOLLARS" "$MODEL_TAG" "$BUDGET_TAG" >&2
fi

if [ -n "$SESSION_ID" ]; then
    JOURNAL_DIR="${TOKENPAK_COMPANION_JOURNAL_DIR:-$HOME/.tokenpak/companion}"
    JOURNAL_DB="$JOURNAL_DIR/journal.db"
    if [ -f "$JOURNAL_DB" ] && command -v sqlite3 >/dev/null 2>&1; then
        TIMESTAMP=$(date +%s)
        ENTRY_CONTENT="prompt submitted (~${TOKENS_FMT} tokens, est \$$COST_DOLLARS, model: ${MODEL:-unknown})"
        ENTRY_HASH=$(_tp_entry_hash 'auto' "$ENTRY_CONTENT" '{}')
        {
            _tp_ensure_dedupe_schema "$JOURNAL_DB"
            sqlite3 -cmd ".timeout 5000" "$JOURNAL_DB" \
                "INSERT OR IGNORE INTO entries (session_id, timestamp, entry_type, content, metadata_json, content_hash)
                 VALUES ('$SESSION_ID', $TIMESTAMP, 'auto', '$ENTRY_CONTENT', '{}', NULLIF('$ENTRY_HASH', ''));" 2>/dev/null
        } &
    fi
fi

_tp_update_codex_title

exit 0

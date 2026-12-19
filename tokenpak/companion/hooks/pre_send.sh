#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# ──────────────────────────────────────────────────────────────
# Ultra-lean UserPromptSubmit hook — pure bash, ~30ms target.
#
# Existing journals use the sqlite3 fast path. Cold journals or installations
# without that executable enqueue metadata with the packaged Python helper.
# Budget check still requires sqlite3 CLI when a budget is set.
# ──────────────────────────────────────────────────────────────

# Read all JSON input without starting a process on every prompt.
INPUT=""
IFS= read -r -d '' INPUT || true

# Quick exit if companion disabled
[ "${TOKENPAK_COMPANION_ENABLED:-1}" = "0" ] && exit 0

# Parse JSON fields — try jq first (fastest), fall back to sed (portable)
if command -v jq >/dev/null 2>&1; then
    _TP_FIELDS=()
    mapfile -t _TP_FIELDS < <(
        printf '%s' "$INPUT" | jq -r '(.transcript_path // ""), (.session_id // ""), (.model // ""), (.prompt // "" | gsub("[\\r\\n]"; " "))' 2>/dev/null
    )
    TRANSCRIPT="${_TP_FIELDS[0]:-}"
    SESSION_ID="${_TP_FIELDS[1]:-}"
    MODEL="${_TP_FIELDS[2]:-}"
    PROMPT="${_TP_FIELDS[3]:-}"
else
    # Portable sed extraction (no -P flag needed)
    TRANSCRIPT=$(echo "$INPUT" | sed -n 's/.*"transcript_path"\s*:\s*"\([^"]*\)".*/\1/p')
    SESSION_ID=$(echo "$INPUT" | sed -n 's/.*"session_id"\s*:\s*"\([^"]*\)".*/\1/p')
    MODEL=$(echo "$INPUT" | sed -n 's/.*"model"\s*:\s*"\([^"]*\)".*/\1/p')
    PROMPT=$(echo "$INPUT" | sed -n 's/.*"prompt"\s*:\s*"\([^"]*\)".*/\1/p')
fi

_tp_block_budget() {
    MSG="$1"
    echo "$MSG" >&2
    REASON=$(printf '%s' "$MSG" | sed 's/\\/\\\\/g; s/"/\\"/g')
    printf '{"hookSpecificOutput":{"hookEventName":"UserPromptSubmit","decision":"block","reason":"%s"}}\n' "$REASON"
    exit 2
}

_tp_to_micro() {
    awk -v v="$1" 'BEGIN {
        if (v !~ /^[0-9]+([.][0-9]+)?$/) exit 1
        printf "%.0f\n", v * 1000000
    }' 2>/dev/null
}

_tp_entry_hash() {
    if command -v sha256sum >/dev/null 2>&1; then
        printf '%s\037%s\037%s' "$1" "$2" "$3" | sha256sum 2>/dev/null | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then
        printf '%s\037%s\037%s' "$1" "$2" "$3" | shasum -a 256 2>/dev/null | awk '{print $1}'
    fi
}

_tp_ensure_dedupe_schema() {
    sqlite3 -cmd ".timeout 5000" "$1" \
        "ALTER TABLE entries ADD COLUMN content_hash TEXT;" >/dev/null 2>&1
    sqlite3 -cmd ".timeout 5000" "$1" \
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_dedupe ON entries(session_id, entry_type, content_hash) WHERE content_hash IS NOT NULL;" >/dev/null 2>&1
}

_tp_queue_prompt() {
    # Like the sqlite3 writer below, this helper must not hold up the prompt.
    # Close inherited stdio; retain content-free failures in a private log.
    local journal_run="${TOKENPAK_COMPANION_JOURNAL_DIR:-$HOME/.tokenpak/companion}/run"
    (
        umask 077
        [ -d "$journal_run" ] || mkdir -p "$journal_run" 2>/dev/null || exit 0
        # Set scheduling priority before interpreter startup where available.
        local journal_priority=()
        command -v nice >/dev/null 2>&1 && journal_priority=(nice -n 10)
        exec "${journal_priority[@]}" "${TOKENPAK_COMPANION_PYTHON:-python3}" \
            "${BASH_SOURCE[0]%/*}/_journal_event.py" \
            "$SESSION_ID" "$1" "$2" "$MODEL" \
            </dev/null >>"$journal_run/journal-fallback.log" 2>&1
    ) </dev/null >/dev/null 2>&1 &
}

# Session-binding marker (atomic tmp+mv): the companion MCP server — a
# separate long-lived process — binds its active session id from this
# run-dir file. Without it, a stale marker from an earlier session causes
# cross-session misattribution of journal/budget writes. Mirrors
# pre_send.py:_write_session_marker; must run BEFORE any early exit.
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

# A prior-work reference gets one deterministic retrieval hint when a local
# recall store holds content. Pattern matching and store checks are bash
# builtins; no proxy/model round-trip or no-match subprocess is added to the
# hot path. The journal check reads the first-entry marker the journal store
# maintains (journal.db.nonempty), not the database file itself — a
# schema-initialized but empty database must NOT trigger the hint.
RECALL_HINT=""
PROMPT_LOWER="${PROMPT,,}"
case "$PROMPT_LOWER" in
    *previous*|*prior*|*decided*|*last\ session*|*adr-*)
        JOURNAL_DIR="${TOKENPAK_COMPANION_JOURNAL_DIR:-$HOME/.tokenpak/companion}"
        if [ -f "$JOURNAL_DIR/journal.db.nonempty" ]; then
            RECALL_HINT="Prior work may be relevant; retrieve only facts the current context lacks."
        elif [ -d "$JOURNAL_DIR/capsules" ]; then
            shopt -s nullglob
            _TP_PAK_FILES=("$JOURNAL_DIR"/capsules/*.md)
            shopt -u nullglob
            if [ "${#_TP_PAK_FILES[@]}" -gt 0 ]; then
                RECALL_HINT="Prior work may be relevant; retrieve only facts the current context lacks."
            fi
        fi
        ;;
esac

# Token estimation from file size (instant via stat)
TOKENS=0
if [ -n "$TRANSCRIPT" ] && [ -f "$TRANSCRIPT" ]; then
    FILE_SIZE=$(stat -c%s "$TRANSCRIPT" 2>/dev/null || stat -f%z "$TRANSCRIPT" 2>/dev/null || echo 0)
    TOKENS=$((FILE_SIZE / 4))
fi

_tp_json_escape() {
    local s="$1"
    s="${s//\\/\\\\}"
    s="${s//\"/\\\"}"
    printf '%s' "$s"
}

_tp_derive_title() {
    local raw="$1" line="" clean="" prev=""
    raw="${raw#"${raw%%[![:space:]]*}"}"
    [ -z "$raw" ] && return 1
    case "$raw" in /*) return 1 ;; esac
    # First non-empty line, control chars stripped, collapsed spaces.
    while IFS= read -r line; do
        line=$(printf '%s' "$line" | tr -d '\000-\037\177' | sed -E 's/[[:space:]]+/ /g; s/^[[:space:]]+//; s/[[:space:]]+$//')
        if [ -n "$line" ]; then
            clean="$line"
            break
        fi
    done <<< "$raw"
    [ -z "$clean" ] && return 1
    # Strip boilerplate conversational openers (up to 4 passes).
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
    # Truncate cleanly on a word boundary <= 44 chars.
    if [ "${#clean}" -gt 44 ]; then
        clean="${clean:0:44}"
        case "$clean" in *" "*) clean="${clean% *}" ;; esac
        clean=$(printf '%s' "$clean" | sed -E 's/[[:space:].,:;!?_-]+$//')
    fi
    [ "${#clean}" -lt 3 ] && return 1
    # Capitalize leading lowercase character.
    local first="${clean:0:1}"
    printf '%s%s' "${first^^}" "${clean:1}"
}

_tp_emit_stdout() {
    local title_out=""
    local dyn="${TOKENPAK_COMPANION_DYNAMIC_TITLE:-}"
    local run_dir="${TOKENPAK_COMPANION_SESSION_DIR:-}"
    local active=0
    if [ "${dyn,,}" = "0" ] || [ "${dyn,,}" = "false" ] || [ "${dyn,,}" = "no" ] || [ "${dyn,,}" = "off" ]; then
        active=0
    elif { [ -n "$run_dir" ] && [ -f "$run_dir/session_title.json" ]; } || [ "${dyn,,}" = "1" ] || [ "${dyn,,}" = "true" ] || [ "${dyn,,}" = "yes" ]; then
        active=1
    fi
    if [ "$active" -eq 1 ] && [ -n "$PROMPT" ] && [[ "$SESSION_ID" =~ ^[A-Za-z0-9_-]{1,64}$ ]]; then
        local jdir="${TOKENPAK_COMPANION_JOURNAL_DIR:-$HOME/.tokenpak/companion}"
        local title_file="$jdir/titles/$SESSION_ID"
        if { [ -z "$run_dir" ] || [ ! -f "$run_dir/explicit_session_name" ]; } && [ ! -s "$title_file" ]; then
            if title_out=$(_tp_derive_title "$PROMPT"); then
                mkdir -p "$jdir/titles" 2>/dev/null
                printf '%s\n' "$title_out" > "$title_file" 2>/dev/null || true
            fi
        fi
    fi
    if [ -n "$title_out" ]; then
        local title_esc hint_esc
        title_esc=$(_tp_json_escape "$title_out")
        if [ -n "$RECALL_HINT" ]; then
            hint_esc=$(_tp_json_escape "$RECALL_HINT")
            printf '{"hookSpecificOutput":{"hookEventName":"UserPromptSubmit","sessionTitle":"📦 %s","additionalContext":"%s"}}\n' "$title_esc" "$hint_esc"
        else
            printf '{"hookSpecificOutput":{"hookEventName":"UserPromptSubmit","sessionTitle":"📦 %s"}}\n' "$title_esc"
        fi
    elif [ -n "$RECALL_HINT" ]; then
        printf '%s\n' "$RECALL_HINT"
    fi
}

if [ "$TOKENS" -eq 0 ]; then
    if [[ "$SESSION_ID" =~ ^[A-Za-z0-9_-]{1,64}$ ]]; then
        _tp_queue_prompt 0 0
    fi
    _tp_emit_stdout
    exit 0
fi

# Format token count with thousands separators (pure bash)
TOKENS_FMT="$TOKENS"
if [ "$TOKENS" -ge 1000 ]; then
    _TP_N="$TOKENS"
    TOKENS_FMT=""
    while [ "${#_TP_N}" -gt 3 ]; do
        _TP_PART="${_TP_N: -3}"
        _TP_N="${_TP_N:0:${#_TP_N}-3}"
        if [ -n "$TOKENS_FMT" ]; then
            TOKENS_FMT="${_TP_PART},${TOKENS_FMT}"
        else
            TOKENS_FMT="$_TP_PART"
        fi
    done
    TOKENS_FMT="${_TP_N},${TOKENS_FMT}"
fi

# Rate lookup: shared TSV snapshot generated by the companion Codex launcher.
# Fallback rate 3 matches the registry's unknown/default input rate.
RATES_FILE="${TOKENPAK_COMPANION_RATES_FILE:-$HOME/.tokenpak/companion/run/model_rates.tsv}"
RATE=3
if [ -n "$MODEL" ] && [ -f "$RATES_FILE" ]; then
    RATE=$(awk -F'\t' -v m="$MODEL" '$1 == m { print $2; exit }' "$RATES_FILE" 2>/dev/null)
    if [ -z "$RATE" ]; then
        RATE=$(awk -F'\t' -v m="$MODEL" '
            BEGIN { best_len = 0; best = "" }
            index(m, $1) == 1 && length($1) > best_len { best_len = length($1); best = $2 }
            END { if (best != "") print best }
        ' "$RATES_FILE" 2>/dev/null)
    fi
    case "$RATE" in
        ''|*[!0-9]*) RATE=3 ;;
    esac
fi

# Integer math in microdollars: USD/Mtoken => tokens * rate microdollars.
COST_MICRO=$((TOKENS * RATE))
printf -v COST_DOLLARS '%d.%06d' "$(( COST_MICRO / 1000000 ))" "$(( COST_MICRO % 1000000 ))"

# Budget check (only if TOKENPAK_COMPANION_BUDGET is set and > 0)
BUDGET="${TOKENPAK_COMPANION_BUDGET:-0}"
BUDGET_TAG=""

if [ "$BUDGET" != "0" ] && [ -n "$BUDGET" ]; then
    JOURNAL_DIR="${TOKENPAK_COMPANION_JOURNAL_DIR:-$HOME/.tokenpak/companion}"
    BUDGET_DB="$JOURNAL_DIR/budget.db"
    TODAY=$(date +%Y-%m-%d)
    DAILY_TOTAL="0.0"

    if ! command -v sqlite3 >/dev/null 2>&1; then
        _tp_block_budget "tokenpak: budget check unavailable (sqlite3 missing) with TOKENPAK_COMPANION_BUDGET set"
    fi

    # Truthful daily spend: per (session, day) sum the actual rows when any
    # exist, otherwise take the largest estimate — counts each message once
    # instead of summing the cumulative pre-send estimate series plus actuals.
    # Mirrors companion/_sqlite.py DAILY_SPEND_SQL, falling back to the legacy
    # model != '' heuristic on not-yet-migrated databases without a kind column.
    if [ -f "$BUDGET_DB" ]; then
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

    # Compare using integer microdollars
    BUDGET_MICRO=$(_tp_to_micro "$BUDGET" || echo "")
    DAILY_MICRO=$(_tp_to_micro "$DAILY_TOTAL" || echo "")
    EST_MICRO=$((TOKENS * RATE))

    if [ -z "$BUDGET_MICRO" ] || [ -z "$DAILY_MICRO" ]; then
        _tp_block_budget "tokenpak: budget check unavailable (invalid budget accounting value)"
    fi

    if [ "$((DAILY_MICRO + EST_MICRO))" -gt "$BUDGET_MICRO" ] 2>/dev/null; then
        _tp_block_budget "tokenpak: budget exceeded (\$$DAILY_TOTAL / \$$BUDGET daily)"
    fi

    # Budget percentage tag
    if [ "${BUDGET_MICRO:-0}" -gt 0 ] 2>/dev/null; then
        PCT=$((DAILY_MICRO * 100 / BUDGET_MICRO))
        [ "$PCT" -gt 50 ] && BUDGET_TAG="  budget ${PCT}%"
    fi
fi

# Print cost estimate to stderr (visible in TUI)
if [ "${TOKENPAK_COMPANION_SHOW_COST:-1}" != "0" ]; then
    MODEL_TAG=""
    [ -n "$MODEL" ] && MODEL_TAG=" ($MODEL)"
    printf 'tokenpak: ~%s tokens  est $%s%s%s\n' "$TOKENS_FMT" "$COST_DOLLARS" "$MODEL_TAG" "$BUDGET_TAG" >&2
fi

if [[ "$SESSION_ID" =~ ^[A-Za-z0-9_-]{1,64}$ ]]; then
    JOURNAL_DIR="${TOKENPAK_COMPANION_JOURNAL_DIR:-$HOME/.tokenpak/companion}"
    JOURNAL_DB="$JOURNAL_DIR/journal.db"
    if [ -f "$JOURNAL_DB" ] && command -v sqlite3 >/dev/null 2>&1; then
        TIMESTAMP=$(date +%s)
        ENTRY_CONTENT="prompt submitted (~${TOKENS_FMT} tokens, est \$$COST_DOLLARS, model: ${MODEL:-unknown})"
        ENTRY_HASH=$(_tp_entry_hash 'auto' "$ENTRY_CONTENT" '{}')
        ENTRY_CONTENT_SQL=${ENTRY_CONTENT//\'/\'\'}
        {
            _tp_ensure_dedupe_schema "$JOURNAL_DB"
            sqlite3 -cmd ".timeout 5000" "$JOURNAL_DB" \
                "INSERT OR IGNORE INTO entries (session_id, timestamp, entry_type, content, metadata_json, content_hash)
                 VALUES ('$SESSION_ID', $TIMESTAMP, 'auto', '$ENTRY_CONTENT_SQL', '{}', NULLIF('$ENTRY_HASH', ''));" 2>/dev/null
        # A background writer must not keep the caller's response pipes open.
        } </dev/null >/dev/null 2>&1 &
    else
        _tp_queue_prompt "$TOKENS" "$COST_MICRO"
    fi
fi

_tp_emit_stdout

exit 0

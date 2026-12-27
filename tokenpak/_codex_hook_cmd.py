# SPDX-License-Identifier: Apache-2.0
"""Lightweight stdlib-only Codex hook command classification, startability, and launch-id guards.

Kept free of ``tokenpak.harnesses`` / ``tokenpak.core`` imports so both
``tokenpak.companion.codex.hooks`` (hot hook path) and ``tokenpak.harnesses.codex``
share one authoritative implementation without import-time overhead or layer violations.
"""

from __future__ import annotations

import ast
import ntpath
import os
import posixpath
import re
import sys
import sysconfig
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

__all__: list[str] = []

TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
FALSY_ENV_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})
REQUIRE_GUARD_ENV = "TOKENPAK_CODEX_REQUIRE_GUARD"

# Exact historical TokenPak bash hook scripts shipped under tokenpak/companion/codex/
# mapped to the canonical lifecycle event each script dispatches.
# Enumerated from git history so user-authored scripts (e.g. hooks_team_audit.sh) are
# NEVER misclassified as TokenPak-owned.
SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP: dict[str, str] = {
    "hooks_session_start.sh": "SessionStart",
    "hooks_pre_send.sh": "UserPromptSubmit",
    "hooks_pre_tool_use.sh": "PreToolUse",
    "hooks_post_tool_use.sh": "PostToolUse",
    "hooks_stop.sh": "Stop",
}
SUPPORTED_TOKENPAK_BASH_HOOK_SCRIPTS: frozenset[str] = frozenset(
    SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP.keys()
)
CANONICAL_HOOK_EVENTS: frozenset[str] = frozenset(SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP.values())
# Exact 14 PascalCase runtime hook event keys accepted by Codex CLI 0.180.0
# (`codex-rs/protocol/src/hooks.rs:11-41`). Used for runtime-active blocking-failure
# diagnostics (R16-N1), while `CANONICAL_HOOK_EVENTS` remains the 5 TokenPak-managed events.
CODEX_RUNTIME_HOOK_EVENTS: frozenset[str] = frozenset(
    {
        "SessionStart",
        "SessionEnd",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "Stop",
        "SubagentStart",
        "SubagentStop",
        "PermissionRequest",
        "PreCompact",
        "PostCompact",
        "PreModelRequest",
        "PostModelRequest",
        "Interrupt",
    }
)

_HOOK_RUNNER_MODULE = "tokenpak.companion.codex.hook_runner"
_VALID_LAUNCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WINDOWS_RESERVED_STEMS: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(0, 10)),
        *(f"LPT{i}" for i in range(0, 10)),
    }
)

_BASH_SCRIPT_NAMES_PATTERN = "|".join(
    re.escape(name) for name in sorted(SUPPORTED_TOKENPAK_BASH_HOOK_SCRIPTS)
)
_TOKENPAK_BASH_SCRIPT_RE = re.compile(
    rf"(?:^|[\\/])tokenpak[\\/]companion[\\/]codex[\\/](?P<script>{_BASH_SCRIPT_NAMES_PATTERN})\Z"
)
_TOKENPAK_BASH_SCRIPT_WIN_RE = re.compile(
    rf"(?:^|[\\/])tokenpak[\\/]companion[\\/]codex[\\/](?P<script>{_BASH_SCRIPT_NAMES_PATTERN})\Z",
    re.IGNORECASE,
)
_TOKENPAK_PY_SCRIPT_RE = re.compile(
    r"(?:^|[\\/])tokenpak[\\/]companion[\\/]codex[\\/]hook_runner\.py\Z"
)
_TOKENPAK_PY_SCRIPT_WIN_RE = re.compile(
    r"(?:^|[\\/])tokenpak[\\/]companion[\\/]codex[\\/]hook_runner\.py\Z",
    re.IGNORECASE,
)
# Valid inline hook runner snippet: MUST import `sys` before calling `sys.exit(main())`.
_TOKENPAK_INLINE_CODE_VALID_RE = re.compile(
    r"^\s*import\s+sys\s*;\s*(?:sys\.path\.pop\(0\)\s*;\s*)?"
    r"from\s+tokenpak\.companion\.codex\.hook_runner\s+import\s+main\s*;\s*"
    r"sys\.exit\(main\(\)\)\s*$"
)
# Malformed historical inline snippet omitting `import sys` (still TokenPak-owned for repair,
# NEVER verified because executing it raises NameError at runtime).
_TOKENPAK_INLINE_CODE_MISSING_SYS_RE = re.compile(
    r"^\s*from\s+tokenpak\.companion\.codex\.hook_runner\s+import\s+main\s*;\s*"
    r"sys\.exit\(main\(\)\)\s*$"
)
_WINDOWS_COMMAND_OVERRIDE_KEYS: tuple[str, str] = ("commandWindows", "command_windows")
_POSIX_ENV_ASSIGN_RE = re.compile(r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)=(?P<val>.*)$")
# Safe single-letter Python flags that do not alter/hide site-packages or PYTHONPATH.
_PYTHON_SAFE_SINGLE_FLAGS = frozenset({"-P", "-B", "-u", "-O", "-OO"})
# Flags that alter/hide site-packages, user-site, or PYTHONPATH (can prevent `import tokenpak`).
_PYTHON_SITE_HIDING_FLAGS = frozenset({"-S", "-I", "-s", "-E"})
_PYTHON_SINGLE_FLAGS = _PYTHON_SAFE_SINGLE_FLAGS | _PYTHON_SITE_HIDING_FLAGS
_PY_LAUNCHER_VERSION_FLAG_RE = re.compile(r"^-[23](?:\.\d+(?:-\d+)?)?$")
_INT_MAX_32 = (1 << 31) - 1
_TRACEMALLOC_MAX_NFRAME = 65535  # CPython Modules/_tracemalloc.c MAX_NFRAME (uint16_t)
# Exact 18 Unicode BMP decimal-digit ranges accepted by Windows UCRT `wcstol` in
# CPython 3.10–3.13 (empirically verified across all 68 Unicode decimal scripts for both
# `-X tracemalloc=` and `-X int_max_str_digits=`; the remaining 50 scripts including NKo
# `U+07C0..U+07C9` and astral Math Bold `U+1D7CE..U+1D7D7` exit 1 on all platforms — R26-N2).
_CPYTHON_UCRT_DECIMAL_RANGES: tuple[tuple[int, int], ...] = (
    (0x0030, 0x0039),
    (0x0660, 0x0669),
    (0x06F0, 0x06F9),
    (0x0966, 0x096F),
    (0x09E6, 0x09EF),
    (0x0A66, 0x0A6F),
    (0x0AE6, 0x0AEF),
    (0x0B66, 0x0B6F),
    (0x0C66, 0x0C6F),
    (0x0CE6, 0x0CEF),
    (0x0D66, 0x0D6F),
    (0x0E50, 0x0E59),
    (0x0ED0, 0x0ED9),
    (0x0F20, 0x0F29),
    (0x1040, 0x1049),
    (0x17E0, 0x17E9),
    (0x1810, 0x1819),
    (0xFF10, 0xFF19),
)
# Strict ASCII signed integer regex (retained for any direct ASCII integer checks).
_ASCII_SIGNED_INT_RE = re.compile(r"^(?P<sign>[+-])?(?P<digits>[0-9]+)$")
# Exact C ASCII `isspace()` characters accepted by CPython on all platforms/locales.
_C_ASCII_ISSPACE = " \t\n\r\v\f"
_WIN_UNSAFE_EXE_RE = re.compile(r"[^\w:\\/.~-]")
_DEFAULT_WIN_PATHEXT: tuple[str, ...] = (".com", ".exe", ".bat", ".cmd")
# PowerShell 7.x recognizes Unicode curly single and double quotes as string delimiters.
_PS_SINGLE_QUOTES: frozenset[str] = frozenset({"'", "\u2018", "\u2019", "\u201a", "\u201b"})
_PS_DOUBLE_QUOTES: frozenset[str] = frozenset({'"', "\u201c", "\u201d", "\u201e"})
_SAFE_PYTHON_X_OPTS: frozenset[str] = frozenset(
    {
        "utf8",
        "utf8=0",
        "utf8=1",
        "dev",
        "faulthandler",
        "importtime",
        "frozen_modules=on",
        "frozen_modules=off",
        "warn_default_encoding",
    }
)
# Positive allowlist of supported Python launcher basenames including free-threaded builds
# (e.g. python3.13t, python3.14t.exe). Never a denylist.
_PYTHON_LAUNCHER_BASENAME_RE = re.compile(
    r"^(?:python(?:w)?(?:3(?:\.\d+t?)?)?(?:\.exe)?|py(?:w)?(?:\.exe)?|pypy3(?:\.\d+)?(?:\.exe)?)$",
    re.IGNORECASE,
)
_PY_LAUNCHER_BASENAMES: frozenset[str] = frozenset({"py", "py.exe", "pyw", "pyw.exe"})
_KNOWN_EVENT_TOKENS = frozenset(
    {
        "sessionstart",
        "session_start",
        "userpromptsubmit",
        "user_prompt_submit",
        "pretooluse",
        "pre_tool_use",
        "posttooluse",
        "post_tool_use",
        "stop",
    }
)
_AMBIGUOUS_TOKENPAK_REF_RE = re.compile(
    r"tokenpak[\\/.]+companion[\\/.]+codex\b|hook_runner\.py\b",
    re.IGNORECASE,
)


def env_flag_enabled(env: Mapping[str, str], key: str, *, default: bool = True) -> bool:
    """Unified boolean env parser across companion config, launchers, and harness adapter.

    Unset or blank values yield *default*; ``{1, true, yes, on}`` yield ``True``;
    all other values yield ``False``.
    """
    raw = env.get(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in TRUTHY_ENV_VALUES


def require_guard_env_state(
    env: Mapping[str, str],
    key: str = REQUIRE_GUARD_ENV,
) -> tuple[bool, str | None]:
    """Fail-closed parser for security-enforcement flags such as ``TOKENPAK_CODEX_REQUIRE_GUARD``.

    Returns ``(required, error_or_none)``:
    - Unset or blank -> ``(False, None)``
    - ``{1, true, yes, on}`` -> ``(True, None)``
    - ``{0, false, no, off}`` -> ``(False, None)``
    - Any other unrecognized non-empty value -> ``(True, reason)`` so typos
      (e.g. ``y``, ``2``, ``enabled``) never silently fail open.
    """
    raw = env.get(key)
    if raw is None or not raw.strip():
        return False, None
    normalized = raw.strip().lower()
    if normalized in TRUTHY_ENV_VALUES:
        return True, None
    if normalized in FALSY_ENV_VALUES:
        return False, None
    return (
        True,
        f"Unrecognized {key}={raw!r}; refusing fail-closed "
        "(expected one of 1/true/yes/on or 0/false/no/off).",
    )


def validate_launch_id(launch_id: str) -> str:
    """Validate *launch_id* as a safe single path segment on POSIX and Windows.

    Rejects path separators, ``..``, trailing dots, empty/non-ASCII values,
    and Windows reserved device names (``CON``, ``NUL``, ``AUX``, ``PRN``,
    ``COM0``–``COM9``, ``LPT0``–``LPT9``, with or without extension).
    """
    if not isinstance(launch_id, str) or not launch_id or not launch_id.isascii():
        raise ValueError(f"Invalid launch_id {launch_id!r}: must be a non-empty ASCII segment")
    if launch_id.endswith(".") or not _VALID_LAUNCH_ID_RE.fullmatch(launch_id):
        raise ValueError(
            f"Invalid launch_id {launch_id!r}: must be a safe single path segment without trailing dot"
        )
    stem = launch_id.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_STEMS:
        raise ValueError(
            f"Invalid launch_id {launch_id!r}: Windows reserved device name is not allowed"
        )
    return launch_id


def select_codex_effective_command(
    handler: Mapping[str, object], *, is_windows: bool
) -> tuple[str | None, str]:
    """Return ``(selected_field_or_none, effective_command)`` matching Codex CLI 0.180.0.

    Empirically verified against live ``codex-cli 0.180.0`` and
    ``codex-rs/hooks/src/engine/discovery.rs``:
    - On Windows, ``commandWindows`` and ``command_windows`` are the two platform
      override aliases; setting both is rejected as a duplicate alias.
    - When a Windows override alias is explicitly present (non-``None``), Codex selects
      that override and skips empty/whitespace-only values **without** falling back to
      POSIX ``command``.
    - Otherwise (POSIX, or no Windows override key present/non-``None``), Codex uses
      ``command`` (empty if missing/whitespace-only).
    """
    if is_windows:
        # Reject duplicate Windows override aliases BEFORE filtering `None` values,
        # matching Codex CLI 0.180.0's strict serde deserialization (which rejects
        # `{"commandWindows": null, "command_windows": "..."}`).
        if "commandWindows" in handler and "command_windows" in handler:
            return None, ""
        for field in _WINDOWS_COMMAND_OVERRIDE_KEYS:
            if field in handler and handler[field] is not None:
                val = handler[field]
                return field, val if isinstance(val, str) and val.strip() else ""
    val = handler.get("command")
    return "command", val if isinstance(val, str) and val.strip() else ""


def is_explicitly_disabled_on_windows(handler: Mapping[str, object], *, is_windows: bool) -> bool:
    """Return True iff *handler* is explicitly disabled or schema-ambiguous on Windows.

    True when *is_windows* is ``True`` and either:
    - both ``commandWindows`` and ``command_windows`` are present (duplicate alias), OR
    - one of ``commandWindows`` / ``command_windows`` is present (non-``None``) with an
      empty/whitespace-only (or non-string) value, which tells Codex to skip the handler
      on Windows without falling back to POSIX ``command``.
    """
    if not is_windows:
        return False
    if "commandWindows" in handler and "command_windows" in handler:
        return True
    for field in _WINDOWS_COMMAND_OVERRIDE_KEYS:
        if field in handler and handler[field] is not None:
            val = handler[field]
            return not (isinstance(val, str) and bool(val.strip()))
    return False


def _has_matching_embedded_single_quote(text: str, pos: int) -> bool:
    """Return True if *text[pos]* opens a balanced embedded PowerShell single-quoted segment.

    Distinguishes embedded quoted path components like ``C:\\Programs\\'Python'\\python.exe``,
    ``C:\\Programs\\‘Python’\\python.exe``, or empty embedded pairs like
    ``C:\\Pyth''on310\\python.exe`` (True) from a single unquoted mid-word apostrophe
    like ``C:\\Users\\O'Neil\\python.exe`` (False).
    """
    n = len(text)
    j = pos + 1
    while j < n:
        ch = text[j]
        if ch in ("\n", "\r", "\x00"):
            return False
        if ch in _PS_SINGLE_QUOTES:
            # Skip doubled quote escape inside the embedded segment (PowerShell treats
            # any adjacent pair of single-quote delimiters inside '...' as an escaped char).
            if j + 1 < n and text[j + 1] in _PS_SINGLE_QUOTES:
                j += 2
                continue
            # Segment closes cleanly (including an empty embedded pair like Pyth''on310).
            return True
        # Stop if a CLI flag boundary (` -`) appears before any closing quote so an unquoted
        # `O'Neil` path followed later by `'Stop'` is NOT treated as one giant quoted segment.
        if ch.isspace() and j + 1 < n and text[j + 1] == "-":
            return False
        j += 1
    return False


def format_windows_hook_executable(executable: str) -> str:
    """Format *executable* for Codex CLI's Windows PowerShell hook runner.

    Plain paths with no PowerShell-special characters remain unquoted (compatible
    with both PowerShell and ``cmd.exe`` while preserving existing trust hashes).
    Paths containing spaces, ASCII or Unicode curly single/double quotes (including
    ``U+2018``–``U+201B`` such as ``O’Neil``), ``$``, `` ` ``, ``&``, parentheses, or
    leading ``~`` use PowerShell's call operator with single-quoted literals
    (``& '...'``), doubling every PowerShell single-quote delimiter (``'``, ``‘``,
    ``’``, ``‚``, ``‛``) — empirically verified live against PowerShell 7.6 and
    ``codex-cli 0.180.0``.
    """
    if (
        _WIN_UNSAFE_EXE_RE.search(executable)
        or executable.startswith("~")
        or any(q in executable for q in _PS_SINGLE_QUOTES)
        or any(q in executable for q in _PS_DOUBLE_QUOTES)
    ):
        escaped = "".join(ch * 2 if ch in _PS_SINGLE_QUOTES else ch for ch in executable)
        return f"& '{escaped}'"
    return executable


def _strip_windows_ps_call_operator(command: str) -> tuple[bool, str]:
    """Strip a single leading PowerShell call operator ``&`` (spaced or compact).

    Empirically verified on PowerShell 7.6: ``& '...'``, ``&'...'``, ``&"..."``, and
    ``&C:\\...`` all invoke the target executable cleanly (R17-N3). Never strips
    ``&&``, ``&|``, ``&;``, ``&>``, ``&<``, or bare ``&`` with no following command.
    """
    stripped = command.lstrip()
    if stripped.startswith("&") and len(stripped) >= 2 and stripped[1] not in "&|;><":
        rest = stripped[1:].lstrip()
        if rest:
            return True, rest
    return False, command


_WIN_DRIVE_PATH_RE = re.compile(r"(?:^|[\s'\"])[A-Za-z]:[/\\]")


def looks_windows_only_command(command: str) -> bool:
    """Return True if *command* uses Windows-only syntax that cannot run on POSIX."""
    stripped = command.lstrip()
    if not stripped:
        return False
    if stripped.startswith("&"):
        return True
    if _WIN_DRIVE_PATH_RE.search(stripped):
        return True
    words = tokenize_hook_command(command, windows=True)
    if words:
        _, rest = _split_posix_env_prefix(words, is_windows=True)
        first = rest[0] if rest else words[0]
    else:
        first = stripped.split(None, 1)[0].strip("\"'")
    base = _program_basename(first, is_windows=True)
    return base.endswith(".exe") or base in _PY_LAUNCHER_BASENAMES


_UNIX_FHS_ROOT_PREFIXES: tuple[str, ...] = (
    "/Applications/",
    "/Library/",
    "/System/",
    "/bin/",
    "/etc/",
    "/home/",
    "/lib/",
    "/nix/",
    "/opt/",
    "/private/",
    "/root/",
    "/run/",
    "/sbin/",
    "/snap/",
    "/tmp/",
    "/usr/",
    "/var/",
)


def _is_powershell_home_relative_path(path: str) -> bool:
    """Return True iff *path* is a PowerShell home-relative path (``~``, ``~/...``, ``~\\...``)."""
    return path == "~" or path.startswith(("~/", "~\\"))


def has_valid_windows_powershell_syntax(command: str) -> bool:
    """Return True iff *command* has valid Windows PowerShell invocation syntax (R20-B3, R21-B1).

    Rejects bare leading quoted executables without ``&`` (e.g. ``'./My Venv/Scripts/python'``
    or ``"C:\\Program Files\\Python312\\python.exe"``), malformed PowerShell quoting
    (e.g. unescaped ``O’Neil`` inside ``'...'``), and unmatched unquoted PowerShell
    apostrophes (e.g. ``/Users/O’Neil/...``, which fails with
    ``TerminatorExpectedAtEndOfString`` in PowerShell 7.6).
    """
    tok_meta = _tokenize_windows_command_with_meta(command)
    if tok_meta is None or not tok_meta.tokens:
        return False
    if tok_meta.malformed_ps_quote or any(tok_meta.unquoted_apos):
        return False
    if not tok_meta.has_ps_call_op and tok_meta.started_quoted[0]:
        return False
    return True


_has_valid_windows_powershell_syntax = has_valid_windows_powershell_syntax


def looks_posix_only_command(command: str) -> bool:
    """Return True if *command* targets an exclusively Unix/macOS system root (e.g. ``/usr/``,
    ``/opt/``, ``/Library/``, ``/System/``, ``/Applications/``, ``/private/``).

    Does NOT exclude shared relative paths (``./.venv/Scripts/python``), home-relative
    Windows paths (``~/AppData/.../python``), or Windows drive-root paths under ``/Users/``
    (including Windows ``uv`` shims such as ``/Users/<user>/.local/bin/python3.11`` and
    ``/Users/<user>/AppData/.../python``), all of which execute cleanly under PowerShell 7.6
    on Windows (R19-B3, R20-N4, R26-B1).
    """
    stripped = command.lstrip()
    if not stripped or looks_windows_only_command(stripped):
        return False
    words = tokenize_hook_command(stripped, windows=False)
    if not words:
        return False
    _, rest = _split_posix_env_prefix(words, is_windows=False)
    if not rest:
        return False
    first = rest[0]
    return first.startswith(_UNIX_FHS_ROOT_PREFIXES)


def _program_basename(token: str, *, is_windows: bool) -> str:
    if not token:
        return ""
    # Split on both separators so Windows commands work when inspected on POSIX and vice versa.
    base = token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    return base.lower() if is_windows else base


def has_unquoted_shell_operator(command: str, *, windows: bool | None = None) -> bool:
    """Return True if *command* contains unquoted shell chaining, redirection, or subshells.

    On Windows, recognizes a single leading PowerShell call operator (``& '...'`` /
    ``& "..."``) and tracks PowerShell single-quoted literals (including ``''`` escapes)
    so paths like ``& 'C:\\a&b\\python.exe'`` are not misclassified as shell chaining.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    check = _strip_windows_ps_call_operator(command)[1] if is_windows else command
    in_double = False
    in_single = False
    at_token_start = True
    i = 0
    n = len(check)
    while i < n:
        ch = check[i]
        if ch in ("\n", "\r", "\x00"):
            return True
        if not is_windows and ch == "\\" and not in_single and i + 1 < n:
            if check[i + 1] == "\n":
                i += 2
                continue
            at_token_start = False
            i += 2
            continue
        if is_windows and in_double and ch == "`" and i + 1 < n:
            at_token_start = False
            i += 2
            continue
        if (ch in _PS_DOUBLE_QUOTES if is_windows else ch == '"') and not in_single:
            if is_windows and in_double and i + 1 < n and check[i + 1] in _PS_DOUBLE_QUOTES:
                i += 2
                continue
            in_double = not in_double
            at_token_start = False
            i += 1
            continue
        if (ch in _PS_SINGLE_QUOTES if is_windows else ch == "'") and not in_double:
            if not is_windows:
                in_single = not in_single
                at_token_start = False
                i += 1
                continue
            if in_single:
                if i + 1 < n and check[i + 1] in _PS_SINGLE_QUOTES:
                    i += 2
                    continue
                in_single = False
                i += 1
                continue
            if at_token_start:
                in_single = True
                at_token_start = False
                i += 1
                continue
            if _has_matching_embedded_single_quote(check, i):
                in_single = True
                i += 1
                continue
            # Mid-word apostrophe on Windows (e.g. unquoted C:\Users\O'Neil\...).
            at_token_start = False
            i += 1
            continue
        if not in_double and not in_single:
            if ch.isspace():
                at_token_start = True
                i += 1
                continue
            if ch in (";", "|", "&", "`", ">", "<"):
                return True
            if not is_windows and ch == "$" and i + 1 < n and check[i + 1] == "(":
                return True
            at_token_start = False
        i += 1
    return in_double or in_single


class _TokenizedCommand(NamedTuple):
    tokens: list[str]
    quote_styles: list[str]  # "none" | "single" | "double"
    started_quoted: list[bool]
    unquoted_apos: list[bool]
    has_ps_call_op: bool
    malformed_ps_quote: bool = False
    embedded_quotes: tuple[bool, ...] = ()
    has_expansion: tuple[bool, ...] = ()
    has_unquoted_expansion: tuple[bool, ...] = ()
    first_expansion_pos: tuple[int | None, ...] = ()
    has_ps_backtick: tuple[bool, ...] = ()
    digit_param_spans: tuple[tuple[tuple[int, int], ...], ...] = ()


_PS_DOUBLE_QUOTE_BACKTICK_ESCAPES: dict[str, str] = {
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}


def _tokenize_windows_command_with_meta(command: str) -> _TokenizedCommand | None:
    """Tokenize a Windows hook command tracking PowerShell call operator & quote styles.

    - Recognizes an optional leading PowerShell ``&`` call operator (``& '...'`` / ``& "..."``).
    - Tracks all PowerShell single-quote delimiters (``'``, ``U+2018``–``U+201B``) and
      double-quote delimiters (``"``, ``U+201C``–``U+201E``).
    - Inside single quotes, unescapes doubled matching delimiters (e.g. ``''`` or ``’’``);
      inside double quotes, unescapes doubled double-quote delimiters (``""`` or ``””``)
      and preserves backtick escapes conservatively.
    - Distinguishes valid embedded quoted segments inside an unquoted path (e.g.
      ``C:\\Programs\\"Python"\\Python310\\python.exe`` -> ``embedded_quotes=True``,
      never ``malformed_ps_quote``) from a quote-opened token closing mid-word (e.g.
      unescaped ``& 'C:\\O’Neil\\python.exe'`` -> ``malformed_ps_quote=True``).
    """
    has_ps_call_op, body = _strip_windows_ps_call_operator(command)
    tokens: list[str] = []
    quote_styles: list[str] = []
    started_quoted: list[bool] = []
    unquoted_apos: list[bool] = []
    embedded_quotes: list[bool] = []
    has_expansion: list[bool] = []
    first_expansion_pos: list[int | None] = []
    has_ps_backtick: list[bool] = []
    buf: list[str] = []
    in_double = False
    in_single = False
    has_token = False
    tok_style = "none"
    tok_started_quoted = False
    tok_unquoted_apos = False
    tok_embedded_quote = False
    tok_has_expansion = False
    tok_first_exp: int | None = None
    tok_has_ps_backtick = False
    malformed_ps_quote = False

    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if in_double and ch == "`" and i + 1 < n:
            # PowerShell double-quoted backtick escapes (R7-B2, R21-B4, R22-B3):
            # Statically decoded literal escapes (`` `$ ``, `` `" ``, `` `` ``, `` `t ``,
            # `` `n ``, `` `X ``, `` `i ``, and valid `` `u{HEX} ``) are NOT runtime
            # variable expansions: record `tok_has_ps_backtick=True` (keeping backtick
            # paths/args out of `verified` for R7-B2) WITHOUT setting `tok_has_expansion`
            # or `tok_first_exp`, so Python `-X` option faults (e.g. ``"-`X" dev``,
            # ``-X "int_max_str_digits=`t100"``, ``-X "`int_max_str_digits=100"``) are
            # decoded and classified accurately.
            nxt = body[i + 1]
            has_token = True
            tok_has_ps_backtick = True
            if nxt == "u" and body[i + 2 : i + 3] == "{":
                # R23-N2: Bound closing-brace search to at most 6 hex digits + `}` (7 chars)
                # so repeated malformed `` `u{ `` prefixes stay strictly O(N) linear time.
                close_brace = body.find("}", i + 3, i + 10)
                hex_part = body[i + 3 : close_brace] if close_brace > i + 3 else ""
                if (
                    1 <= len(hex_part) <= 6
                    and all(c in "0123456789abcdefABCDEF" for c in hex_part)
                    and 0 <= int(hex_part, 16) <= 0x10FFFF
                    and not (0xD800 <= int(hex_part, 16) <= 0xDFFF)
                ):
                    buf.append(chr(int(hex_part, 16)))
                    i = close_brace + 1
                    continue
                if tok_first_exp is None:
                    tok_first_exp = len(buf)
                tok_has_expansion = True
                buf.append(ch)
                buf.append(nxt)
                i += 2
                continue
            buf.append(_PS_DOUBLE_QUOTE_BACKTICK_ESCAPES.get(nxt, nxt))
            i += 2
            continue
        if ch in _PS_DOUBLE_QUOTES and not in_single:
            if in_double:
                # PowerShell escapes a double-quote delimiter inside "..." by doubling it
                # (e.g. "" or ”” -> single literal quote char, verified on PowerShell 7.6).
                if i + 1 < n and body[i + 1] in _PS_DOUBLE_QUOTES:
                    buf.append(body[i + 1])
                    has_token = True
                    i += 2
                    continue
                in_double = False
                if tok_started_quoted and i + 1 < n and not body[i + 1].isspace():
                    malformed_ps_quote = True
                i += 1
                continue
            if not has_token:
                tok_started_quoted = True
                tok_style = "double"
            else:
                # Embedded double-quoted segment inside an unquoted path (e.g. C:\..."Python"\...).
                tok_embedded_quote = True
                if tok_style == "none":
                    tok_style = "double"
            in_double = True
            has_token = True
            i += 1
            continue
        if ch in _PS_SINGLE_QUOTES and not in_double:
            if in_single:
                # PowerShell escapes a single-quote delimiter inside '...' by doubling it
                # (including adjacent ASCII/Unicode single-quote pairs, verified on PowerShell 7.6).
                if i + 1 < n and body[i + 1] in _PS_SINGLE_QUOTES:
                    buf.append(body[i + 1])
                    i += 2
                    continue
                in_single = False
                if tok_started_quoted and i + 1 < n and not body[i + 1].isspace():
                    # Unescaped single-quote delimiter closed mid-token (e.g. 'O’Neil').
                    malformed_ps_quote = True
                i += 1
                continue
            if not has_token:
                in_single = True
                has_token = True
                tok_started_quoted = True
                tok_style = "single"
                i += 1
                continue
            if _has_matching_embedded_single_quote(body, i):
                # Valid embedded single-quoted path component (e.g. C:\Programs\'Python'\...
                # or C:\Pyth''on310\...). Do NOT mark the whole token as single-quoted so
                # expansion characters outside the embedded segment (e.g. $env:USERNAME)
                # are still tracked per segment.
                in_single = True
                tok_embedded_quote = True
                i += 1
                continue
            # Mid-word apostrophe outside double quotes (e.g. unquoted C:\Users\O'Neil\...).
            buf.append(ch)
            tok_unquoted_apos = True
            i += 1
            continue
        if not in_double and not in_single and ch.isspace():
            if has_token:
                tokens.append("".join(buf))
                quote_styles.append(tok_style)
                started_quoted.append(tok_started_quoted)
                unquoted_apos.append(tok_unquoted_apos)
                embedded_quotes.append(tok_embedded_quote)
                has_expansion.append(tok_has_expansion)
                first_expansion_pos.append(tok_first_exp)
                has_ps_backtick.append(tok_has_ps_backtick)
                buf.clear()
                has_token = False
                tok_style = "none"
                tok_started_quoted = False
                tok_unquoted_apos = False
                tok_embedded_quote = False
                tok_has_expansion = False
                tok_first_exp = None
                tok_has_ps_backtick = False
            i += 1
            continue
        if not in_single and ch in ("%", "$", "`"):
            if tok_first_exp is None:
                tok_first_exp = len(buf)
            tok_has_expansion = True
        buf.append(ch)
        has_token = True
        i += 1

    if in_double or in_single:
        return None
    if has_token:
        tokens.append("".join(buf))
        quote_styles.append(tok_style)
        started_quoted.append(tok_started_quoted)
        unquoted_apos.append(tok_unquoted_apos)
        embedded_quotes.append(tok_embedded_quote)
        has_expansion.append(tok_has_expansion)
        first_expansion_pos.append(tok_first_exp)
        has_ps_backtick.append(tok_has_ps_backtick)
    return _TokenizedCommand(
        tokens,
        quote_styles,
        started_quoted,
        unquoted_apos,
        has_ps_call_op,
        malformed_ps_quote,
        tuple(embedded_quotes),
        tuple(has_expansion),
        (),
        tuple(first_expansion_pos),
        tuple(has_ps_backtick),
    )


def _tokenize_posix_command_with_meta(command: str) -> _TokenizedCommand | None:
    """Tokenize a POSIX shell command preserving quote styles and per-token expansion flags.

    Follows POSIX ``/bin/sh`` quoting rules (IEEE Std 1003.1 Section 2.2 & Section 2.13.1, R18-B1, R19-B2,
    R19-N3, R20-B2, R20-B4, R20-N3, R21-B2, R21-N2) in strictly O(N) linear time:
    - Single quotes ``'...'`` treat ALL characters literally (no ``$``, `` ` ``, ``\\``,
      or glob expansion; unterminated ``'`` returns ``None``).
    - Double quotes ``"..."`` escape ONLY ``"``, ``\\``, ``$``, `` ` ``, and ``\\n`` after
      ``\\``; unescaped ``$`` or `` ` `` marks ``has_expansion=True`` (without IFS word
      splitting: ``has_unquoted_expansion=False``) while wildcards remain literal.
    - Outside quotes, ``\\<LF>`` line continuations (NOT ``\\<CRLF>`` — R20-B2) are removed
      without starting a phantom empty token; ``\\X`` escapes ``X`` literally; predictable
      numeric special parameters (``$$``, ``$?``, ``$#``, ``$!`` and braced ``${$}`` etc.)
      mark ``has_expansion=True`` WITHOUT ``has_unquoted_expansion`` (R21-B2, never split
      on default IFS); all other unquoted ``$`` / `` ` `` / ``*`` / ``?`` or matched
      ``[...]`` bracket expressions (tracked in O(1) per token — R21-N2) mark BOTH
      ``has_expansion=True`` and ``has_unquoted_expansion=True``.
    """
    tokens: list[str] = []
    quote_styles: list[str] = []
    started_quoted: list[bool] = []
    has_expansion: list[bool] = []
    has_unquoted_expansion: list[bool] = []
    first_expansion_pos: list[int | None] = []
    digit_param_spans: list[tuple[tuple[int, int], ...]] = []
    i = 0
    n = len(command)
    while i < n:
        while i < n:
            if command[i] in " \t\r\n":
                i += 1
                continue
            if command[i] == "\\" and i + 1 < n and command[i + 1] == "\n":
                i += 2
                continue
            break
        if i >= n:
            break
        buf: list[str] = []
        tok_started_quoted = command[i] in ("'", '"')
        has_token = False
        saw_single = False
        saw_double = False
        saw_unquoted = False
        tok_has_expansion = False
        tok_has_unquoted_expansion = False
        tok_first_exp: int | None = None
        tok_digit_spans: list[tuple[int, int]] = []
        # O(1) single-pass POSIX bracket glob state (R21-N2):
        # A token contains a valid POSIX `[...]` bracket expression iff its earliest
        # unquoted `[` (`first_lbracket_pos`) closes with an unquoted `]` at
        # `last_unquoted_rbracket >= first_lbracket_pos + (3 if negated else 2)`.
        first_lbracket_pos: int | None = None
        first_lbracket_negated = False
        last_unquoted_rbracket = -1
        while i < n and command[i] not in " \t\r\n":
            ch = command[i]
            if ch == "'":
                has_token = True
                saw_single = True
                i += 1
                while i < n and command[i] != "'":
                    buf.append(command[i])
                    i += 1
                if i >= n:
                    return None
                i += 1
            elif ch == '"':
                has_token = True
                saw_double = True
                i += 1
                while i < n and command[i] != '"':
                    c = command[i]
                    if c == "\\" and i + 1 < n:
                        nxt = command[i + 1]
                        if nxt in ('"', "\\", "$", "`"):
                            buf.append(nxt)
                            i += 2
                            continue
                        if nxt == "\n":
                            i += 2
                            continue
                    if c == "$":
                        # R22-B2 / R25-B4: Always-nonempty digit-only POSIX special parameters
                        # (`$$`, `$?`, `$#` and braced `${$}`, `${?}`, `${#}`) expand solely
                        # to ASCII digits `[0-9]+` (never empty, never letters/underscores),
                        # so they can NEVER form `int_max_str_digits`. Mark `tok_has_expansion`
                        # without setting `tok_first_exp`, AND record exact decoded spans in
                        # `tok_digit_spans` so escaped `\$?` or single-quoted `'$?'` is NEVER
                        # mistaken for a real numeric expansion. (`$!` / `${!}` may expand to
                        # empty string when no background job exists, so keep `tok_first_exp`.)
                        if i + 1 < n and command[i + 1] in ("$", "?", "#"):
                            tok_has_expansion = True
                            tok_digit_spans.append((len(buf), len(buf) + 2))
                            buf.append(c)
                            buf.append(command[i + 1])
                            i += 2
                            continue
                        if (
                            i + 3 < n
                            and command[i + 1] == "{"
                            and command[i + 2] in ("$", "?", "#")
                            and command[i + 3] == "}"
                        ):
                            tok_has_expansion = True
                            tok_digit_spans.append((len(buf), len(buf) + 4))
                            buf.extend(command[i : i + 4])
                            i += 4
                            continue
                    if c in ("$", "`"):
                        if tok_first_exp is None:
                            tok_first_exp = len(buf)
                        tok_has_expansion = True
                    buf.append(c)
                    i += 1
                if i >= n:
                    return None
                i += 1
            elif ch == "\\":
                if i + 1 >= n:
                    return None
                nxt = command[i + 1]
                if nxt == "\n":
                    i += 2
                    continue
                has_token = True
                saw_unquoted = True
                buf.append(nxt)
                i += 2
            else:
                has_token = True
                saw_unquoted = True
                if ch == "$":
                    if i + 1 < n and command[i + 1] in ("$", "?", "#", "!"):
                        # R21-B2 & R22-B2 & R25-B4: Predictable numeric POSIX special parameters
                        # (`$$`, `$?`, `$#`, `$!`) never split on default IFS (consume both
                        # chars atomically so `$?` does not re-parse `?` as a glob). Moreover,
                        # `$$`, `$?`, `$#` ALWAYS expand to nonempty ASCII digits `[0-9]+`
                        # and can NEVER supply `int_max_str_digits`, so omit `tok_first_exp`
                        # and record exact spans in `tok_digit_spans` (keeping `tok_first_exp`
                        # for `$!` which may be empty).
                        if command[i + 1] == "!":
                            if tok_first_exp is None:
                                tok_first_exp = len(buf)
                        else:
                            tok_digit_spans.append((len(buf), len(buf) + 2))
                        tok_has_expansion = True
                        buf.append(ch)
                        buf.append(command[i + 1])
                        i += 2
                        continue
                    if (
                        i + 3 < n
                        and command[i + 1] == "{"
                        and command[i + 2] in ("$", "?", "#", "!")
                        and command[i + 3] == "}"
                    ):
                        if command[i + 2] == "!":
                            if tok_first_exp is None:
                                tok_first_exp = len(buf)
                        else:
                            tok_digit_spans.append((len(buf), len(buf) + 4))
                        tok_has_expansion = True
                        buf.extend(command[i : i + 4])
                        i += 4
                        continue
                    if tok_first_exp is None:
                        tok_first_exp = len(buf)
                    tok_has_expansion = True
                    tok_has_unquoted_expansion = True
                    buf.append(ch)
                    i += 1
                    continue
                if ch in ("`", "*", "?"):
                    if tok_first_exp is None:
                        tok_first_exp = len(buf)
                    tok_has_expansion = True
                    tok_has_unquoted_expansion = True
                elif ch == "[":
                    if first_lbracket_pos is None:
                        first_lbracket_pos = len(buf)
                elif ch == "]":
                    last_unquoted_rbracket = len(buf)
                elif (
                    ch in ("!", "^")
                    and first_lbracket_pos is not None
                    and len(buf) == first_lbracket_pos + 1
                ):
                    first_lbracket_negated = True
                buf.append(ch)
                i += 1
        if not has_token:
            continue
        if first_lbracket_pos is not None and last_unquoted_rbracket >= first_lbracket_pos + (
            3 if first_lbracket_negated else 2
        ):
            tok_has_expansion = True
            tok_has_unquoted_expansion = True
            if tok_first_exp is None or first_lbracket_pos < tok_first_exp:
                tok_first_exp = first_lbracket_pos
        tokens.append("".join(buf))
        if saw_single and not saw_double and not saw_unquoted:
            quote_styles.append("single")
        elif saw_double and not saw_single and not saw_unquoted:
            quote_styles.append("double")
        else:
            quote_styles.append("none")
        started_quoted.append(tok_started_quoted)
        has_expansion.append(tok_has_expansion)
        has_unquoted_expansion.append(tok_has_unquoted_expansion)
        first_expansion_pos.append(tok_first_exp)
        digit_param_spans.append(tuple(tok_digit_spans))
    m = len(tokens)
    return _TokenizedCommand(
        tokens,
        quote_styles,
        started_quoted,
        [False] * m,
        False,
        False,
        (False,) * m,
        tuple(has_expansion),
        tuple(has_unquoted_expansion),
        tuple(first_expansion_pos),
        (),
        tuple(digit_param_spans),
    )


def _tokenize_with_meta(command: str, *, windows: bool | None = None) -> _TokenizedCommand | None:
    if not isinstance(command, str) or not command.strip():
        return _TokenizedCommand([], [], [], [], False, False, (), ())
    is_windows = (os.name == "nt") if windows is None else windows
    if is_windows:
        return _tokenize_windows_command_with_meta(command)
    return _tokenize_posix_command_with_meta(command)


def tokenize_hook_command(command: str, *, windows: bool | None = None) -> list[str] | None:
    """Tokenize a Codex hook command without executing a shell. Returns None if malformed."""
    parsed = _tokenize_with_meta(command, windows=windows)
    return None if parsed is None else parsed.tokens


def _split_posix_env_prefix(
    words: list[str], *, is_windows: bool
) -> tuple[dict[str, str], list[str]]:
    if is_windows:
        return {}, words
    inline_env: dict[str, str] = {}
    idx = 0
    while idx < len(words):
        m = _POSIX_ENV_ASSIGN_RE.match(words[idx])
        if not m:
            break
        inline_env[m.group("name")] = m.group("val")
        idx += 1
    return inline_env, words[idx:]


def _lstrip_cpython_or_unicode_ws(text: str) -> tuple[str, bool]:
    """Strip ONLY C ASCII ``isspace`` (``" \\t\\n\\r\\v\\f"``) or non-ASCII Unicode whitespace.

    Never strips ASCII control separators (``\\x1c``–``\\x1f``), even after non-ASCII
    whitespace such as ``\\xa0\\x1c640`` (which both CPython 3.10 and 3.12 reject).
    """
    idx = 0
    n = len(text)
    used_non_ascii = False
    while idx < n:
        ch = text[idx]
        if ch in _C_ASCII_ISSPACE:
            idx += 1
        elif ord(ch) > 0x7F and ch.isspace():
            used_non_ascii = True
            idx += 1
        else:
            break
    return text[idx:], used_non_ascii


def _cpython_ucrt_decimal_value(ch: str) -> int:
    """Return digit 0..9 iff *ch* lies in the 18 CPython/UCRT-accepted decimal blocks, else -1."""
    cp = ord(ch)
    if 0x0030 <= cp <= 0x0039:
        return cp - 0x0030
    for lo, hi in _CPYTHON_UCRT_DECIMAL_RANGES[1:]:
        if lo <= cp <= hi:
            return cp - lo
    return -1


def _parse_cpython_int_opt(suffix: str, *, max_value: int) -> tuple[int | None, bool]:
    """Parse a CPython integer ``-X <opt>=<suffix>`` value safely without ``int()`` DoS.

    Returns ``(parsed_non_negative_value_or_none, is_platform_dependent)``:
    - Returns ``(None, False)`` on universally fatal forms (empty/whitespace-only,
      trailing whitespace, non-decimal chars or Unicode decimal scripts rejected by
      CPython/UCRT such as ``²``, ``1_0``, ``߁`` U+07C1, or ``𝟏`` U+1D7CF, negative
      non-zero values such as ``-1`` / ``-１``, or values exceeding *max_value*).
    - Accepts ONLY the exact 18 BMP decimal blocks accepted by Windows CPython UCRT
      ``wcstol`` and non-ASCII leading whitespace, setting ``is_platform_dependent=True``
      so callers preserve working platform-dependent custom options conservatively as
      ``"indeterminate"`` (R25-B2, R25-B3, R26-N2).
    """
    stripped, used_non_ascii_ws = _lstrip_cpython_or_unicode_ws(suffix)
    if not stripped:
        return None, False
    sign = ""
    if stripped[0] in ("+", "-"):
        sign = stripped[0]
        digit_part = stripped[1:]
    else:
        digit_part = stripped
    if not digit_part:
        return None, False
    val = 0
    overflowed = False
    used_non_ascii_digit = False
    for ch in digit_part:
        d = _cpython_ucrt_decimal_value(ch)
        if d < 0:
            return None, False
        if ord(ch) > 0x7F:
            used_non_ascii_digit = True
        if not overflowed:
            val = val * 10 + d
            if val > max_value:
                overflowed = True
    if overflowed or (sign == "-" and val != 0):
        return None, False
    return val, (used_non_ascii_ws or used_non_ascii_digit)


def _classify_python_x_opt(
    opt: str, *, is_current_interpreter: bool | None = None
) -> tuple[str, str | None]:
    """Classify a CPython ``-X <opt>`` value into ``("ok" | "indeterminate" | "fault", reason)``.

    Exception-safe on arbitrary input (including non-ASCII digits and oversized digit
    strings), enforces CPython's ``INT_MAX`` (``2**31 - 1``) bound on
    ``int_max_str_digits`` and CPython's ``MAX_NFRAME`` (``65535``) bound on
    ``tracemalloc``, accepts optional leading ``+`` (e.g. ``+640``), preserves working
    platform-dependent Unicode numeric forms conservatively as ``"indeterminate"``, and
    only judges interpreter-build-specific options (such as ``gil=0``) as ``"fault"``
    when *is_current_interpreter* is ``True``.
    """
    if opt in _SAFE_PYTHON_X_OPTS:
        return "ok", None
    if opt.startswith("utf8="):
        # R24-B2: CPython 3.10 and 3.12 accept ONLY `-X utf8`, `-X utf8=0`, or `-X utf8=1`
        # (all in `_SAFE_PYTHON_X_OPTS`). Any other literal value (`-X utf8=2`, `-X utf8=`,
        # `-X utf8=yes`, `-X utf8= 1`) aborts startup with exit code 1.
        return (
            "fault",
            f"fatal -X {opt!r} (CPython requires -X utf8, -X utf8=0, or -X utf8=1)",
        )
    if opt.startswith("tracemalloc="):
        # R25-B2 / R25-B3: CPython 3.10 & 3.12 accept empty `-X tracemalloc=` or an integer
        # in `0..65535` (`MAX_NFRAME = 0xFFFF`, including Unicode decimal digits on Windows
        # such as `１` / `١`). Values `< 0`, `> 65535` (`65536`, `2147483647`, `١٠٠٠٠٠`),
        # or non-decimal strings fail startup on all platforms (`fault`). Valid values stay
        # `indeterminate` (preserving existing custom-option contract).
        suffix = opt.removeprefix("tracemalloc=")
        if suffix == "":
            return "indeterminate", "custom -X 'tracemalloc=' option cannot be statically verified"
        val, _ = _parse_cpython_int_opt(suffix, max_value=_TRACEMALLOC_MAX_NFRAME)
        if val is None:
            return (
                "fault",
                f"fatal -X tracemalloc={suffix!r} (CPython requires an integer 0..{_TRACEMALLOC_MAX_NFRAME})",
            )
        return "indeterminate", f"custom -X {opt!r} option cannot be statically verified"
    if opt.startswith("pycache_prefix="):
        suffix = opt.removeprefix("pycache_prefix=")
        return (
            ("ok", None)
            if suffix
            else ("indeterminate", "empty -X pycache_prefix= clears pycache prefix")
        )
    if opt == "int_max_str_digits":
        return (
            "fault",
            f"fatal -X int_max_str_digits without value (CPython requires 0 or 640..{_INT_MAX_32})",
        )
    if opt.startswith("int_max_str_digits="):
        suffix = opt.removeprefix("int_max_str_digits=")
        # CPython 3.10 and 3.12 accept empty `-X int_max_str_digits=` as 0 (exit 0),
        # while whitespace-only values like `"   "` fail startup (exit 1).
        if suffix == "":
            return "ok", None
        val, is_platform_dep = _parse_cpython_int_opt(suffix, max_value=_INT_MAX_32)
        if val is None or (val != 0 and val < 640):
            return (
                "fault",
                f"fatal -X int_max_str_digits={suffix!r} (CPython requires 0 or 640..{_INT_MAX_32})",
            )
        if is_platform_dep:
            return (
                "indeterminate",
                f"non-ASCII digits or leading whitespace in -X int_max_str_digits={suffix!r} are platform-dependent",
            )
        return "ok", None
    if opt == "gil=0":
        py_gil_disabled = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
        if is_current_interpreter is True and sys.version_info >= (3, 13) and not py_gil_disabled:
            return "fault", "-X gil=0 is unsupported on standard GIL-enabled Python 3.13+ builds"
        return "indeterminate", "-X gil=0 depends on free-threaded interpreter support"
    if opt == "gil=1":
        return "ok", None
    return "indeterminate", f"custom -X {opt!r} option cannot be statically verified"


def _is_valid_event_tail(tail: list[str]) -> bool:
    if not tail:
        return True
    if len(tail) == 1:
        tok = tail[0]
        if tok.startswith("--event="):
            return tok.removeprefix("--event=").strip().lower() in _KNOWN_EVENT_TOKENS
        return tok.strip().lower() in _KNOWN_EVENT_TOKENS
    if len(tail) == 2 and tail[0] == "--event":
        return tail[1].strip().lower() in _KNOWN_EVENT_TOKENS
    return False


def _extract_tail_exact_event(tail: list[str]) -> str | None:
    """Return the exact-case lifecycle event ``hook_runner.main()`` will dispatch, or None."""
    if len(tail) == 1:
        tok = tail[0]
        raw = tok.split("=", 1)[1] if tok.startswith("--event=") else tok
        return raw if raw in CANONICAL_HOOK_EVENTS else None
    if len(tail) == 2 and tail[0] == "--event":
        return tail[1] if tail[1] in CANONICAL_HOOK_EVENTS else None
    return None


def _parse_python_hook_invocation(
    command: str, *, is_windows: bool, is_current_interpreter: bool | None = None
) -> tuple[str, list[str], str, str | None, str | None, int | None] | None:
    """Parse a positively owned Python ``hook_runner`` command.

    Returns ``(program, event_tail, flag_status, flag_reason, script_arg, script_tok_idx)``
    where ``flag_status`` is ``"ok" | "indeterminate" | "fault"``, ``script_arg`` is the
    file path when invoking ``hook_runner.py`` directly (else ``None``), and
    ``script_tok_idx`` is its index inside ``rest`` (else ``None``). Returns ``None`` if
    not TokenPak-owned.
    """
    if not command or has_unquoted_shell_operator(command, windows=is_windows):
        return None
    tok_meta = _tokenize_with_meta(command, windows=is_windows)
    if tok_meta is None or len(tok_meta.tokens) < 2:
        return None
    _, rest = _split_posix_env_prefix(tok_meta.tokens, is_windows=is_windows)
    if len(rest) < 2:
        return None
    prefix_len = len(tok_meta.tokens) - len(rest)
    rest_has_exp = tok_meta.has_expansion[prefix_len:]
    rest_has_unquoted_exp = tok_meta.has_unquoted_expansion[prefix_len:]
    rest_first_exp = tok_meta.first_expansion_pos[prefix_len:]
    rest_digit_spans = tok_meta.digit_param_spans[prefix_len:]
    prog = rest[0]
    prog_base = _program_basename(prog, is_windows=True)
    if not _PYTHON_LAUNCHER_BASENAME_RE.fullmatch(prog_base):
        return None
    is_py_launcher = prog_base in _PY_LAUNCHER_BASENAMES

    pos = 1
    flag_status = "ok"
    flag_reason: str | None = None
    seen_int_max_str_digits = False
    seen_utf8 = False
    seen_tracemalloc = False

    def _merge_flag(status: str, reason: str | None) -> None:
        nonlocal flag_status, flag_reason
        if status == "fault" and flag_status != "fault":
            flag_status, flag_reason = "fault", reason
        elif status == "indeterminate" and flag_status == "ok":
            flag_status, flag_reason = "indeterminate", reason

    def _build_digit_span_pattern(text: str, spans: list[tuple[int, int]]) -> str:
        pieces: list[str] = []
        cursor = 0
        for s, e in spans:
            if s > cursor:
                pieces.append(re.escape(text[cursor:s]))
            pieces.append("[0-9]+")
            cursor = e
        if cursor < len(text):
            pieces.append(re.escape(text[cursor:]))
        return "".join(pieces)

    def _expanding_x_can_supply_option(
        opt_val: str,
        target_name: str,
        *,
        has_unquoted_exp: bool,
        first_exp: int | None,
        digit_spans: tuple[tuple[int, int], ...],
    ) -> bool:
        # R20-B4: On POSIX, unquoted expansion undergoes IFS word splitting and can inject
        # extra options (e.g. `-X pycache_prefix=$CACHE` with `CACHE='cache -X int_max_str_digits=640'`).
        if not is_windows and has_unquoted_exp:
            return True
        eq_pos = opt_val.find("=")
        name_part = opt_val if eq_pos < 0 else opt_val[:eq_pos]
        if name_part == target_name:
            return True
        # R22-B2 / R24-B2 / R25-B4: Use ONLY tokenizer-recorded unescaped digit-only
        # POSIX parameter spans (`$$`, `$?`, `$#`, `${$}`, `${?}`, `${#}`) so escaped
        # `\$?` or single-quoted `'$?'` is NEVER mistaken for an active expansion.
        if not is_windows and digit_spans and any(ch.isdigit() for ch in target_name):
            if first_exp is None or (eq_pos >= 0 and first_exp > eq_pos):
                name_spans = [(s, e) for s, e in digit_spans if 0 <= s < e <= len(name_part)]
                if name_spans:
                    pat = _build_digit_span_pattern(name_part, name_spans)
                    return bool(re.fullmatch(pat, target_name))
                return False
            prefix = opt_val[:first_exp]
            pref_spans = [(s, e) for s, e in digit_spans if 0 <= s < e <= first_exp]
            if pref_spans:
                pat = _build_digit_span_pattern(prefix, pref_spans)
                return bool(re.match(pat, target_name))
        # R20-B1: Use the tokenizer's exact first-expansion offset (never confused by
        # escaped literal `\$` before a real expansion). If expansion occurs only AFTER
        # `=`, the option name is fixed and cannot become *target_name*. Otherwise
        # *target_name* must start with the fixed literal prefix before expansion
        # (so `"dev$SUFFIX"` -> `"dev"` is False, while `"$TPK_OPTION"` -> `""` and
        # `"int_max_$V"` -> `"int_max_"` are True).
        if first_exp is None or (eq_pos >= 0 and first_exp > eq_pos):
            return False
        return target_name.startswith(opt_val[:first_exp])

    def _handle_x_opt(
        opt_val: str,
        *,
        has_exp: bool,
        has_unquoted_exp: bool,
        first_exp: int | None,
        digit_spans: tuple[tuple[int, int], ...] = (),
    ) -> None:
        nonlocal seen_int_max_str_digits, seen_utf8, seen_tracemalloc
        is_int_max_name = opt_val == "int_max_str_digits" or opt_val.startswith(
            "int_max_str_digits="
        )
        is_utf8_name = opt_val == "utf8" or opt_val.startswith("utf8=")
        is_tracemalloc_name = opt_val == "tracemalloc" or opt_val.startswith("tracemalloc=")
        if has_exp:
            # R21-B3: Always evaluate shell expansion BEFORE early-returning on a
            # repeated `-X int_max_str_digits*` / `-X utf8*` / `-X tracemalloc*` option:
            # an expanding repeat (e.g. `-X int_max_str_digits=640 -X int_max_str_digits=$LIMIT`
            # with `LIMIT='640 -Z'`) can inject invalid CPython flags and MUST NOT qualify
            # as `verified` / global reuse. `_merge_flag` preserves any earlier `fault`.
            if not seen_int_max_str_digits and (
                is_int_max_name
                or _expanding_x_can_supply_option(
                    opt_val,
                    "int_max_str_digits",
                    has_unquoted_exp=has_unquoted_exp,
                    first_exp=first_exp,
                    digit_spans=digit_spans,
                )
            ):
                seen_int_max_str_digits = True
            if not seen_utf8 and (
                is_utf8_name
                or _expanding_x_can_supply_option(
                    opt_val,
                    "utf8",
                    has_unquoted_exp=has_unquoted_exp,
                    first_exp=first_exp,
                    digit_spans=digit_spans,
                )
            ):
                seen_utf8 = True
            if not seen_tracemalloc and (
                is_tracemalloc_name
                or _expanding_x_can_supply_option(
                    opt_val,
                    "tracemalloc",
                    has_unquoted_exp=has_unquoted_exp,
                    first_exp=first_exp,
                    digit_spans=digit_spans,
                )
            ):
                seen_tracemalloc = True
            _merge_flag("indeterminate", f"-X {opt_val!r} option relies on shell expansion")
            return
        if is_int_max_name:
            # CPython's config_get_xoption() uses the FIRST `-X int_max_str_digits*`
            # option and ignores any subsequent literal repeats (verified on 3.10 & 3.12).
            if seen_int_max_str_digits:
                return
            seen_int_max_str_digits = True
        if is_utf8_name:
            # CPython 3.10 & 3.12 also apply first-occurrence-wins for `-X utf8*` (R24-B2).
            if seen_utf8:
                return
            seen_utf8 = True
        if is_tracemalloc_name:
            # CPython 3.10 & 3.12 apply first-occurrence-wins for `-X tracemalloc*` too.
            if seen_tracemalloc:
                return
            seen_tracemalloc = True
        x_status, x_reason = _classify_python_x_opt(
            opt_val, is_current_interpreter=is_current_interpreter
        )
        _merge_flag(x_status, x_reason)

    while pos < len(rest):
        tok = rest[pos]
        if tok in _PYTHON_SAFE_SINGLE_FLAGS:
            if tok == "-P" and sys.version_info < (3, 11):
                if is_current_interpreter is True:
                    _merge_flag("fault", "Python < 3.11 does not support the -P option")
                else:
                    _merge_flag(
                        "indeterminate",
                        "cannot verify -P support for a different Python interpreter on host Python < 3.11",
                    )
            pos += 1
            continue
        if tok in _PYTHON_SITE_HIDING_FLAGS:
            _merge_flag(
                "indeterminate",
                f"Python flag {tok!r} alters site-packages/user-site/PYTHONPATH visibility",
            )
            pos += 1
            continue
        if _PY_LAUNCHER_VERSION_FLAG_RE.fullmatch(tok):
            if not is_py_launcher:
                _merge_flag("fault", f"unsupported interpreter flag {tok!r} for {prog_base!r}")
            pos += 1
            continue
        if tok == "-X" and pos + 1 < len(rest):
            flag_has_exp = pos < len(rest_has_exp) and rest_has_exp[pos]
            val_has_exp = pos + 1 < len(rest_has_exp) and rest_has_exp[pos + 1]
            opt_has_exp = flag_has_exp or val_has_exp
            opt_has_unq_exp = (pos < len(rest_has_unquoted_exp) and rest_has_unquoted_exp[pos]) or (
                pos + 1 < len(rest_has_unquoted_exp) and rest_has_unquoted_exp[pos + 1]
            )
            opt_first_exp = (
                0
                if flag_has_exp
                else (rest_first_exp[pos + 1] if pos + 1 < len(rest_first_exp) else None)
            )
            opt_digit_spans = (
                ()
                if flag_has_exp
                else (rest_digit_spans[pos + 1] if pos + 1 < len(rest_digit_spans) else ())
            )
            _handle_x_opt(
                rest[pos + 1],
                has_exp=opt_has_exp,
                has_unquoted_exp=opt_has_unq_exp,
                first_exp=opt_first_exp,
                digit_spans=opt_digit_spans,
            )
            pos += 2
            continue
        if tok.startswith("-X") and len(tok) > 2:
            opt_has_exp = pos < len(rest_has_exp) and rest_has_exp[pos]
            opt_has_unq_exp = pos < len(rest_has_unquoted_exp) and rest_has_unquoted_exp[pos]
            raw_first = rest_first_exp[pos] if pos < len(rest_first_exp) else None
            opt_first_exp = None if raw_first is None else max(0, raw_first - 2)
            raw_spans = rest_digit_spans[pos] if pos < len(rest_digit_spans) else ()
            opt_digit_spans = tuple((s - 2, e - 2) for s, e in raw_spans if s >= 2)
            _handle_x_opt(
                tok[2:],
                has_exp=opt_has_exp,
                has_unquoted_exp=opt_has_unq_exp,
                first_exp=opt_first_exp,
                digit_spans=opt_digit_spans,
            )
            pos += 1
            continue
        break

    if pos >= len(rest):
        return None

    # Form 1: <py> [flags] -m tokenpak.companion.codex.hook_runner [<event>]
    # (both separated `-m <mod>` and attached `-m<mod>` — R24-B1)
    if rest[pos] == "-m" and pos + 1 < len(rest) and rest[pos + 1] == _HOOK_RUNNER_MODULE:
        tail = rest[pos + 2 :]
        if _is_valid_event_tail(tail):
            return prog, tail, flag_status, flag_reason, None, None
        return None
    if rest[pos] == f"-m{_HOOK_RUNNER_MODULE}":
        tail = rest[pos + 1 :]
        if _is_valid_event_tail(tail):
            return prog, tail, flag_status, flag_reason, None, None
        return None

    # Form 2: <py> [flags] -c "import sys; ... from tokenpak.companion.codex.hook_runner import main; sys.exit(main())" [<event>]
    # Recognize BOTH separated `-c <code>` and attached `-c<code>` BEFORE Form 3 so user
    # `-c` code containing a `hook_runner.py` comment is NEVER misclassified as a script (R24-B1).
    if (rest[pos] == "-c" and pos + 1 < len(rest)) or (
        rest[pos].startswith("-c") and len(rest[pos]) > 2
    ):
        if rest[pos] == "-c":
            code_arg = rest[pos + 1]
            code_has_exp = pos + 1 < len(rest_has_exp) and rest_has_exp[pos + 1]
            tail = rest[pos + 2 :]
        else:
            code_arg = rest[pos][2:]
            code_has_exp = pos < len(rest_has_exp) and rest_has_exp[pos]
            tail = rest[pos + 1 :]
        if _TOKENPAK_INLINE_CODE_VALID_RE.fullmatch(code_arg):
            if _is_valid_event_tail(tail):
                if code_has_exp:
                    _merge_flag(
                        "indeterminate", "inline Python hook code relies on shell expansion"
                    )
                else:
                    # Validate syntax without executing (catches IndentationError from leading
                    # spaces such as `" import sys; ..."` while retaining ownership for repair).
                    try:
                        ast.parse(code_arg, mode="exec")
                    except (SyntaxError, ValueError) as exc:
                        _merge_flag(
                            "fault",
                            f"inline Python hook command has invalid Python syntax ({type(exc).__name__})",
                        )
                return prog, tail, flag_status, flag_reason, None, None
        elif _TOKENPAK_INLINE_CODE_MISSING_SYS_RE.fullmatch(code_arg):
            if _is_valid_event_tail(tail):
                _merge_flag(
                    "fault",
                    "inline Python hook calls sys.exit(main()) without importing sys (NameError)",
                )
                return prog, tail, flag_status, flag_reason, None, None
        return None

    # Form 3: <py> [flags] [--] <path>/tokenpak/companion/codex/hook_runner.py [<event>]
    # Never match an unrecognized option token starting with `-` as a script path (R24-B1).
    saw_end_of_opts = False
    if rest[pos] == "--":
        saw_end_of_opts = True
        pos += 1
        if pos >= len(rest):
            return None
    if not saw_end_of_opts and rest[pos].startswith("-"):
        return None
    py_pattern = _TOKENPAK_PY_SCRIPT_WIN_RE if is_windows else _TOKENPAK_PY_SCRIPT_RE
    if py_pattern.search(rest[pos]):
        tail = rest[pos + 1 :]
        if _is_valid_event_tail(tail):
            return prog, tail, flag_status, flag_reason, rest[pos], pos

    return None


def is_tokenpak_bash_hook_command(command: str, *, windows: bool | None = None) -> bool:
    """Return True ONLY for exact enumerated historical TokenPak ``bash .../hooks_*.sh`` hooks.

    Accepts ONLY the 5 shipped script filenames in
    :data:`SUPPORTED_TOKENPAK_BASH_HOOK_SCRIPTS` under ``tokenpak/companion/codex/``.
    Rejects user-authored scripts (such as ``hooks_team_audit.sh`` or
    ``custom_team_wrapper.sh``), ``bash -c ...`` wrappers, extra arguments, and
    shell-chained commands.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    if not command or has_unquoted_shell_operator(command, windows=is_windows):
        return False
    words = tokenize_hook_command(command, windows=is_windows)
    if not words:
        return False
    _, rest = _split_posix_env_prefix(words, is_windows=is_windows)
    if len(rest) != 2:
        return False
    prog, script = rest
    if _program_basename(prog, is_windows=True) not in ("bash", "bash.exe"):
        return False
    pattern = _TOKENPAK_BASH_SCRIPT_WIN_RE if is_windows else _TOKENPAK_BASH_SCRIPT_RE
    return bool(pattern.search(script))


def is_tokenpak_python_hook_command(command: str, *, windows: bool | None = None) -> bool:
    """Return True ONLY for positively identified Python launchers invoking ``hook_runner``."""
    is_windows = (os.name == "nt") if windows is None else windows
    if _parse_python_hook_invocation(command, is_windows=is_windows) is not None:
        return True
    if not is_windows and looks_windows_only_command(command):
        return _parse_python_hook_invocation(command, is_windows=True) is not None
    return False


def has_fatal_python_hook_syntax_or_options(command: str, *, windows: bool) -> bool:
    """Return True iff *command* is a TokenPak Python invocation with an OS-independent startup fault.

    Per-option shell expansion safeguards live directly in :func:`_parse_python_hook_invocation`
    for both Windows and POSIX (R17-B4, R18-B1), so an expanding option token is indeterminate
    while a single-quoted literal or an independently fatal constant alongside another expanding
    option remains fatal.
    """
    parsed = _parse_python_hook_invocation(command, is_windows=windows)
    return parsed is not None and parsed[2] == "fault"


def handler_other_platform_command(
    handler: Mapping[str, object],
    *,
    is_windows: bool,
    canon_ev: str | None,
) -> str:
    """Return *handler*'s independent opposite-platform command string, or ``""``.

    Shared verbatim between companion merge (``hooks.py``) and surgical repair
    (``harnesses/codex.py``) so both preserve usable opposite-platform coverage
    identically (R14-B1, R16-B2, R17-N2, R18-B2):
    - On POSIX (``is_windows=False``): uses ``select_codex_effective_command(...,
      is_windows=True)`` so explicit Windows overrides AND implicit Windows-usable
      commands (e.g. ``& '...'``, ``C:\\...``, ``py -3 ...``) are preserved while
      excluding POSIX bash hooks, OS-independent fatal options, and wrong-event hooks.
    - On Windows (``is_windows=True``): returns POSIX ``command`` whenever a non-null
      Windows override key is present OR ``command`` carries a usable POSIX-native
      TokenPak command (including quoted absolute paths like
      ``'/opt/Token Pak/venv/bin/python' ...``, standalone ``python3 ...``, and POSIX
      ``bash /opt/...``) matching *canon_ev*.
    """
    if "type" in handler and handler.get("type") != "command":
        return ""
    if not is_windows:
        if is_explicitly_disabled_on_windows(handler, is_windows=True):
            return ""
        win_field, win_cmd = select_codex_effective_command(handler, is_windows=True)
        if not win_cmd:
            return ""
        if win_field in ("commandWindows", "command_windows"):
            return win_cmd
        if is_tokenpak_bash_hook_command(win_cmd, windows=True):
            return ""
        if not _has_valid_windows_powershell_syntax(win_cmd):
            return ""
        if looks_posix_only_command(win_cmd):
            return ""
        if not is_tokenpak_hook_command(win_cmd, windows=True):
            return ""
        if has_fatal_python_hook_syntax_or_options(win_cmd, windows=True):
            return ""
        if canon_ev is not None:
            # R26-B2: Require exact canonical event matching for implicit preservation —
            # missing or wrong-case events (`None`, `pre_tool_use`, `--event=pretooluse`)
            # fail `hook_runner.main()` on all platforms and must never be preserved.
            if extract_tokenpak_hook_event(win_cmd, windows=True) != canon_ev:
                return ""
        return win_cmd
    raw_posix = handler.get("command")
    if not isinstance(raw_posix, str) or not raw_posix.strip():
        return ""
    if any(handler.get(k) is not None for k in ("commandWindows", "command_windows")):
        return raw_posix
    if looks_windows_only_command(raw_posix):
        return ""
    if not is_tokenpak_hook_command(raw_posix, windows=False):
        return ""
    if has_fatal_python_hook_syntax_or_options(raw_posix, windows=False):
        return ""
    if canon_ev is not None:
        if extract_tokenpak_hook_event(raw_posix, windows=False) != canon_ev:
            return ""
    return raw_posix


def is_tokenpak_hook_command(command: str, *, windows: bool | None = None) -> bool:
    """Single source of truth for TokenPak-owned Codex lifecycle hook commands."""
    return is_tokenpak_bash_hook_command(
        command, windows=windows
    ) or is_tokenpak_python_hook_command(command, windows=windows)


def extract_tokenpak_hook_event(command: str, *, windows: bool | None = None) -> str | None:
    """Return the exact-case canonical lifecycle event dispatched by *command*, or None.

    Matches ``hook_runner.main()``'s exact-case ``_EVENTS`` lookup: missing event args
    and snake_case / wrong-case args (such as ``pre_tool_use``) return ``None``.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    if is_tokenpak_bash_hook_command(command, windows=is_windows):
        words = tokenize_hook_command(command, windows=is_windows) or []
        _, rest = _split_posix_env_prefix(words, is_windows=is_windows)
        if len(rest) == 2:
            pattern = _TOKENPAK_BASH_SCRIPT_WIN_RE if is_windows else _TOKENPAK_BASH_SCRIPT_RE
            m = pattern.search(rest[1])
            if m:
                return SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP.get(m.group("script").lower())
        return None
    parsed = _parse_python_hook_invocation(command, is_windows=is_windows)
    if parsed is None:
        return None
    _, tail, _, _, _, _ = parsed
    return _extract_tail_exact_event(tail)


def is_stale_windows_bash_hook(command: str, *, is_windows: bool) -> bool:
    """Return True iff *command* is a positively owned historical Windows ``bash`` TokenPak hook."""
    return bool(is_windows and is_tokenpak_bash_hook_command(command, windows=True))


def is_ambiguous_tokenpak_hook_command(command: str, *, windows: bool | None = None) -> bool:
    """Return True for non-owned commands referencing TokenPak Codex hooks or ``hook_runner.py``.

    These entries are preserved untouched by repair and merge operations and surfaced
    in diagnostics for manual review.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    if not command:
        return False
    if is_tokenpak_hook_command(command, windows=is_windows):
        return False
    if _AMBIGUOUS_TOKENPAK_REF_RE.search(command):
        return True
    if is_windows and "tokenpak" in command.lower():
        words = tokenize_hook_command(command, windows=True)
        first = (
            words[0]
            if words
            else (command.strip().split()[0].strip("\"'") if command.strip() else "")
        )
        if _program_basename(first, is_windows=True) in ("bash", "bash.exe"):
            return True
    return False


def is_ambiguous_windows_bash_hook(command: str, *, is_windows: bool) -> bool:
    """Return True for non-owned Windows ``bash`` commands referencing ``tokenpak``."""
    if not is_windows or not command:
        return False
    if is_tokenpak_bash_hook_command(command, windows=True):
        return False
    if "tokenpak" not in command.lower():
        return False
    words = tokenize_hook_command(command, windows=True)
    if not words:
        first = command.strip().split()[0].strip("\"'") if command.strip() else ""
    else:
        first = words[0]
    return _program_basename(first, is_windows=True) in ("bash", "bash.exe")


def _has_shell_expansion(path: str, *, is_windows: bool, quote_style: str = "none") -> bool:
    """Return True if *path* contains shell expansion metacharacters under *quote_style*.

    On Windows PowerShell:
    - Single-quoted strings (``'...'``) are literal — ``$``, `` ` ``, and ``%`` do NOT expand.
    - Double-quoted (``"..."``) and unquoted tokens expand ``$`` and interpret `` ` `` in
      PowerShell (and ``%`` in ``cmd.exe``).
    """
    if is_windows:
        if quote_style == "single":
            return False
        return any(sign in path for sign in ("%", "$", "`"))
    return any(sign in path for sign in ("$", "`", "*", "?"))


def _is_complete_path(
    path: str,
    *,
    is_windows: bool,
    quote_style: str = "none",
    has_expansion: bool | None = None,
) -> bool:
    """A path that needs no current folder and has no text that the shell replaces.

    Python 3.13+ safe on POSIX when simulating Windows (``ntpath.isabs('/tmp/...')``
    returns False in 3.13+, so POSIX absolute test paths are also recognized when
    ``sys.platform != 'win32'``).
    """
    exp = (
        has_expansion
        if has_expansion is not None
        else _has_shell_expansion(path, is_windows=is_windows, quote_style=quote_style)
    )
    if exp:
        return False
    if is_windows:
        drive, _ = ntpath.splitdrive(path)
        return bool(drive and ntpath.isabs(path)) or (
            sys.platform != "win32" and posixpath.isabs(path)
        )
    return posixpath.isabs(path) or os.path.isabs(path)


def _is_windows_drive_root_path(
    path: str,
    *,
    is_windows: bool,
    quote_style: str = "none",
    has_expansion: bool | None = None,
) -> bool:
    """Return True for a Windows drive-root-relative path (``/Users/...`` or ``\\Users\\...``).

    On native Win32, ``ntpath.splitdrive("/Users/...")`` returns ``("", "/Users/...")``
    so :func:`_is_complete_path` is False, yet PowerShell and ``CreateProcess`` resolve
    such paths against the active drive root (e.g. ``C:\\``) rather than a subdirectory
    of ``cwd`` (R27-B1). Excludes UNC paths (``\\\\server\\share`` / ``//server/share``)
    and paths containing shell expansion metacharacters.
    """
    if not is_windows or not path:
        return False
    exp = (
        has_expansion
        if has_expansion is not None
        else _has_shell_expansion(path, is_windows=True, quote_style=quote_style)
    )
    if exp:
        return False
    drive, tail = ntpath.splitdrive(path)
    if drive:
        return False
    if tail.startswith(("//", "\\\\")):
        return False
    return tail.startswith(("/", "\\"))


def _resolve_windows_drive_root_path(path: str, *, cwd: Path | None) -> str:
    """Anchor a Windows drive-root-relative *path* against *cwd*'s drive (or active drive)."""
    if sys.platform != "win32":
        return path
    anchor = ""
    if cwd is not None:
        anchor = cwd.anchor
        if not anchor:
            anchor = cwd.resolve(strict=False).anchor
    if not anchor:
        anchor = Path.cwd().anchor
    if not anchor:
        drive, _ = os.path.splitdrive(os.getcwd())
        anchor = f"{drive}\\" if drive else "\\"
    return os.path.join(anchor, path.lstrip("/\\"))


def _is_relative_file_path(
    path: str,
    *,
    is_windows: bool,
    quote_style: str = "none",
    has_expansion: bool | None = None,
) -> bool:
    """Return True for an explicit relative file path (contains ``/`` or ``\\``, no shell vars)."""
    exp = (
        has_expansion
        if has_expansion is not None
        else _has_shell_expansion(path, is_windows=is_windows, quote_style=quote_style)
    )
    if not path or exp:
        return False
    if _is_complete_path(path, is_windows=is_windows, quote_style=quote_style, has_expansion=exp):
        return False
    if _is_windows_drive_root_path(
        path, is_windows=is_windows, quote_style=quote_style, has_expansion=exp
    ):
        return False
    if not is_windows and path.startswith("~"):
        return False
    if is_windows and _is_powershell_home_relative_path(path):
        return False
    return "/" in path or "\\" in path


def _effective_search_path(env: Mapping[str, str] | None, *, is_windows: bool) -> str | None:
    if env is None:
        return os.environ.get("PATH")
    if is_windows:
        for k, v in env.items():
            if k.lower() == "path":
                return v
        return None
    return env.get("PATH")


def _effective_pathext(env: Mapping[str, str] | None) -> tuple[str, ...]:
    raw: str | None = None
    if env is None:
        raw = os.environ.get("PATHEXT")
    else:
        for k, v in env.items():
            if k.lower() == "pathext":
                raw = v
                break
        if raw is None:
            raw = os.environ.get("PATHEXT")
    if not raw:
        return _DEFAULT_WIN_PATHEXT
    exts = tuple(
        ext.strip().lower() for ext in raw.split(";") if ext.strip() and ext.strip().startswith(".")
    )
    return exts or _DEFAULT_WIN_PATHEXT


def _is_executable_file(path: str, *, is_windows: bool) -> bool:
    if not os.path.isfile(path):
        return False
    if is_windows or sys.platform == "win32":
        return True
    return os.access(path, os.X_OK)


def _resolve_in_dir(
    program: str,
    directory: str,
    *,
    is_windows: bool,
    pathext: tuple[str, ...],
) -> str | None:
    """Resolve *program* inside *directory* directly without consulting parent ``os.curdir``."""
    if not directory or not os.path.isdir(directory):
        return None
    if is_windows:
        _, ext = os.path.splitext(program)
        if ext.lower() in pathext:
            candidates = [program, *(program + pe for pe in pathext)]
        else:
            candidates = [*(program + pe for pe in pathext), program]
        for name in candidates:
            full = os.path.join(directory, name)
            if _is_executable_file(full, is_windows=True):
                return full
        return None
    full = os.path.join(directory, program)
    return full if _is_executable_file(full, is_windows=False) else None


def _resolve_explicit_file(path: str, *, is_windows: bool, pathext: tuple[str, ...]) -> str | None:
    """Resolve an explicit absolute or cwd-joined executable *path* without consulting ``os.curdir``."""
    if _is_executable_file(path, is_windows=is_windows):
        return path
    if is_windows:
        _, ext = os.path.splitext(path)
        if ext.lower() not in pathext:
            for pe in pathext:
                cand = path + pe
                if _is_executable_file(cand, is_windows=True):
                    return cand
    return None


def _split_search_path(search_path: str, *, is_windows: bool) -> list[str]:
    """Split *search_path* into PATH entries without splitting Windows drive letters on Win32."""
    if is_windows:
        return search_path.split(";")
    if sys.platform != "win32":
        return search_path.split(":")
    # When simulating POSIX (`is_windows=False`) on a Windows host, split on `:` without
    # splitting a drive prefix like `C:/...` or `C:\...` at the start of an entry.
    entries: list[str] = []
    start = 0
    n = len(search_path)
    i = 0
    while i < n:
        if search_path[i] == ":":
            if (
                i == start + 1
                and search_path[start].isalpha()
                and i + 1 < n
                and search_path[i + 1] in ("/", "\\")
            ):
                i += 1
                continue
            entries.append(search_path[start:i])
            start = i + 1
        i += 1
    entries.append(search_path[start:])
    return entries


def _resolve_on_search_path(
    program: str,
    search_path: str | None,
    *,
    is_windows: bool,
    cwd: Path | None,
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, bool]:
    """Resolve bare *program* across *search_path* without consulting parent ``os.getcwd()``.

    Returns ``(resolved_executable_or_none, saw_earlier_unresolved_relative_entry)``.
    - Direct per-directory × ``PATHEXT`` lookup avoids ``shutil.which()``'s implicit
      Windows ``os.curdir`` search.
    - Empty PATH entries (e.g. trailing ``;`` or ``;;``) are skipped on Windows (matching
      PowerShell and ``CreateProcess``), while empty POSIX entries retain ``.`` semantics.
    - Preserves PATH precedence: if an EARLIER entry is relative and ``cwd is None``,
      ``saw_earlier_unresolved_relative_entry`` stays ``True`` even when a later directory
      matches, so callers classify the result as ``"indeterminate"`` rather than ``"verified"``.
    """
    if search_path is None:
        # Unset PATH: on POSIX, shells fall back to compiled-in default search paths
        # (indeterminate); on Windows there are no PATH directories to search.
        return None, not is_windows
    if not search_path and is_windows:
        return None, False
    pathext = _effective_pathext(env) if is_windows else ()
    raw_entries = _split_search_path(search_path, is_windows=is_windows)

    saw_unresolved_relative = False
    for raw_entry in raw_entries:
        entry = raw_entry.strip().strip('"')
        if not entry:
            if is_windows:
                # Windows PowerShell & CreateProcess ignore empty PATH entries (trailing `;` / `;;`).
                continue
            if cwd is None:
                saw_unresolved_relative = True
                continue
            resolved_dir = str(cwd.resolve(strict=False))
        elif _is_windows_drive_root_path(entry, is_windows=is_windows):
            resolved_dir = _resolve_windows_drive_root_path(entry, cwd=cwd)
        elif not _is_complete_path(entry, is_windows=is_windows):
            if cwd is None:
                saw_unresolved_relative = True
                continue
            resolved_dir = str((cwd / entry).resolve(strict=False))
        else:
            resolved_dir = entry
        cand = _resolve_in_dir(program, resolved_dir, is_windows=is_windows, pathext=pathext)
        if cand is not None:
            return cand, saw_unresolved_relative
    return None, saw_unresolved_relative


def _same_executable(candidate: str, current: str) -> bool:
    """Verify *candidate* is both the same binary AND in the same Python environment as *current*.

    On POSIX, multiple virtual environments symlink ``bin/python`` to a shared base
    interpreter. Comparing ``os.path.samefile`` on the interpreter alone would falsely
    equate ``/usr/bin/python3`` or another venv with ``sys.executable``. Checking the
    un-dereferenced parent directory (``dirname(abspath(...))``) ensures both the
    underlying binary AND the ``bin``/``Scripts`` environment prefix match.
    """
    try:
        cand_abs = os.path.abspath(candidate)
        curr_abs = os.path.abspath(current)
        if not (os.path.exists(cand_abs) and os.path.exists(curr_abs)):
            return False
        if not os.path.samefile(cand_abs, curr_abs):
            return False
        cand_dir = os.path.dirname(cand_abs)
        curr_dir = os.path.dirname(curr_abs)
        return os.path.samefile(cand_dir, curr_dir)
    except OSError:
        return False


def hook_command_fault(
    command: str,
    *,
    windows: bool | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> str | None:
    """Return why this host cannot start *command*, or ``None`` if runnable or indeterminate.

    Preserves compatibility with user-edited commands (such as ``set X=1&& python``,
    ``%VENV%\\python.exe``, or ``py -3``). Honors POSIX inline ``PATH=...`` overrides,
    flags leading single-quoted executables without PowerShell's ``&`` call operator
    (which fail under both PowerShell and ``cmd.exe``), leaves shell-dependent
    single-quoted arguments conservative (``None``), and avoids falsely faulting
    relative paths when *cwd* is unknown. Use :func:`assess_hook_startability` when
    deciding global hook reuse or strict repair.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    if not is_windows and command.lstrip().startswith("&"):
        return "leading '&' (Windows PowerShell call operator) is a syntax error in POSIX shells"
    parsed = _tokenize_with_meta(command, windows=is_windows)
    if parsed is None:
        return None
    inline_env, rest = _split_posix_env_prefix(parsed.tokens, is_windows=is_windows)
    prefix_len = len(parsed.tokens) - len(rest)
    rest_quotes = parsed.quote_styles[prefix_len:]
    rest_started = parsed.started_quoted[prefix_len:]
    rest_has_exp = parsed.has_expansion[prefix_len:]
    rest_has_ps_bt = parsed.has_ps_backtick[prefix_len:]
    program = rest[0] if rest else ""
    prog_quote = rest_quotes[0] if rest_quotes else "none"
    prog_has_exp = (
        (rest_has_exp[0] or (bool(rest_has_ps_bt) and rest_has_ps_bt[0]))
        if rest_has_exp
        else _has_shell_expansion(program, is_windows=is_windows, quote_style=prog_quote)
    )

    if is_windows and parsed.malformed_ps_quote:
        return (
            "Windows PowerShell quoted string contains an unescaped quote "
            "delimiter (double quotes inside PowerShell quoted strings)"
        )

    if is_windows and rest_quotes and not parsed.has_ps_call_op and rest_started[0]:
        return (
            "Windows PowerShell requires '&' before a quoted executable path; "
            "a leading quoted executable fails to start in Codex CLI (use `& '...'`)"
        )

    # Reject malformed inline Python hook commands missing `import sys` or with invalid syntax.
    py_parsed_fault = _parse_python_hook_invocation(command, is_windows=is_windows)
    if (
        py_parsed_fault is not None
        and py_parsed_fault[2] == "fault"
        and py_parsed_fault[3]
        and (
            "without importing sys" in py_parsed_fault[3]
            or "invalid Python syntax" in py_parsed_fault[3]
        )
    ):
        return py_parsed_fault[3]

    search_path = _effective_search_path(env, is_windows=is_windows)
    pathext = _effective_pathext(env) if is_windows else ()
    inline_path = inline_env.get("PATH")
    if not is_windows and inline_path is not None:
        if _has_shell_expansion(inline_path, is_windows=False):
            return None
        search_path = inline_path

    if is_windows and program.lower() in ("bash", "bash.exe"):
        return "it starts bash, and on Windows that is often the starter of WSL"
    if program == "bash":
        found_bash, unresolved_rel = _resolve_on_search_path(
            program, search_path, is_windows=is_windows, cwd=cwd, env=env
        )
        if found_bash is None and not unresolved_rel:
            return "there is no program bash"
    if not prog_has_exp and _is_complete_path(
        program, is_windows=is_windows, quote_style=prog_quote, has_expansion=prog_has_exp
    ):
        if _resolve_explicit_file(program, is_windows=is_windows, pathext=pathext) is None:
            return f"there is no program {program}"
    elif not prog_has_exp and _is_windows_drive_root_path(
        program, is_windows=is_windows, quote_style=prog_quote, has_expansion=prog_has_exp
    ):
        resolved_root = _resolve_windows_drive_root_path(program, cwd=cwd)
        if _resolve_explicit_file(resolved_root, is_windows=is_windows, pathext=pathext) is None:
            return f"there is no program {program}"
    elif (
        not prog_has_exp
        and _is_relative_file_path(
            program, is_windows=is_windows, quote_style=prog_quote, has_expansion=prog_has_exp
        )
        and cwd is not None
    ):
        rel = str(cwd / program)
        if _resolve_explicit_file(rel, is_windows=is_windows, pathext=pathext) is None:
            return f"there is no program {program}"

    # R23-B2: Restrict script-existence checks strictly to actual script file arguments
    # (never checking option values such as `-X "pycache_prefix=./cache/$test.py"` or
    # arguments after `-m` / `-c`) AND treat PowerShell backtick-escaped script paths
    # conservatively (`rest_has_ps_bt`) alongside `rest_has_exp`.
    prog_base = _program_basename(program, is_windows=True)
    script_indices: list[int] = []
    if _PYTHON_LAUNCHER_BASENAME_RE.fullmatch(prog_base):
        if py_parsed_fault is not None:
            if py_parsed_fault[5] is not None:
                script_indices.append(py_parsed_fault[5])
        else:
            p_idx = 1
            while p_idx < len(rest):
                p_tok = rest[p_idx]
                if p_tok == "--":
                    if p_idx + 1 < len(rest):
                        script_indices.append(p_idx + 1)
                    break
                if p_tok == "-":
                    # CPython reads code from stdin and passes remaining tokens in sys.argv[1:].
                    break
                if p_tok == "--check-hash-based-pycs" and p_idx + 1 < len(rest):
                    p_idx += 2
                    continue
                if p_tok.startswith("--"):
                    p_idx += 1
                    continue
                if p_tok.startswith("-"):
                    # Mirror CPython's short-option getopt scanning left-to-right:
                    # `-c` / `-m` terminate option parsing (attached or bundled, e.g. `-uc...`,
                    # `-um...`), while `-X` / `-W` / `-Q` consume the rest of the token when
                    # attached (`-Xmy_opt`, `-uWignore`) or the next token when trailing
                    # (`-X`, `-uW`, `-uX`).
                    stop_scan = False
                    consume_next = False
                    for c_pos in range(1, len(p_tok)):
                        ch = p_tok[c_pos]
                        if ch in ("c", "m"):
                            stop_scan = True
                            break
                        if ch in ("X", "W", "Q"):
                            consume_next = c_pos == len(p_tok) - 1
                            break
                    if stop_scan:
                        break
                    p_idx += 2 if consume_next else 1
                    continue
                script_indices.append(p_idx)
                break
    elif prog_base in ("bash", "bash.exe"):
        b_idx = 1
        while b_idx < len(rest):
            b_tok = rest[b_idx]
            if b_tok in ("--", "-"):
                if b_idx + 1 < len(rest):
                    script_indices.append(b_idx + 1)
                break
            if b_tok in ("--rcfile", "--init-file") and b_idx + 1 < len(rest):
                b_idx += 2
                continue
            if b_tok.startswith("--"):
                b_idx += 1
                continue
            if (b_tok.startswith("-") or b_tok.startswith("+")) and len(b_tok) > 1:
                if any(ch in ("c", "s") for ch in b_tok[1:]):
                    # R25-N1: Both `-c`/`+c` and `-s`/`+s` (including bundles like `+es`)
                    # read from command string or stdin rather than opening a script file.
                    break
                val_count = sum(1 for ch in b_tok[1:] if ch in ("o", "O"))
                b_idx += 1 + val_count
                continue
            script_indices.append(b_idx)
            break
    else:
        script_indices.extend(range(1, len(rest)))

    for idx in script_indices:
        if idx >= len(rest):
            continue
        word = rest[idx]
        if not word.endswith((".sh", ".py")):
            continue
        w_quote = rest_quotes[idx] if idx < len(rest_quotes) else "none"
        w_has_exp = (
            (rest_has_exp[idx] or (idx < len(rest_has_ps_bt) and rest_has_ps_bt[idx]))
            if idx < len(rest_has_exp)
            else _has_shell_expansion(word, is_windows=is_windows, quote_style=w_quote)
        )
        if w_has_exp:
            continue
        if _is_complete_path(
            word, is_windows=is_windows, quote_style=w_quote, has_expansion=w_has_exp
        ):
            if not os.path.isfile(word):
                return f"there is no file {word}"
        elif _is_windows_drive_root_path(
            word, is_windows=is_windows, quote_style=w_quote, has_expansion=w_has_exp
        ):
            resolved_word = _resolve_windows_drive_root_path(word, cwd=cwd)
            if not os.path.isfile(resolved_word):
                return f"there is no file {word}"
        elif (
            _is_relative_file_path(
                word, is_windows=is_windows, quote_style=w_quote, has_expansion=w_has_exp
            )
            and cwd is not None
        ):
            if not (cwd / word).is_file():
                return f"there is no file {word}"
    return None


def _runs_this_installation(folder: Path, env: Mapping[str, str] | None) -> bool:
    """Whether the bash wrappers in *folder* start this TokenPak with this Python.

    Versions before the per-launch hooks installed them, and an upgrade keeps the folder.
    They use the interpreter that each TokenPak launch names (``hooks_run.sh``).
    """
    own = Path(__file__).parent / "companion" / "codex"
    try:
        return (env or {}).get("TOKENPAK_COMPANION_PYTHON") == sys.executable and own.samefile(
            folder
        )
    except OSError:
        return False


def assess_hook_startability(
    command: str,
    *,
    windows: bool | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    require_current_python: bool = False,
    expected_event: str | None = None,
) -> tuple[str, str | None]:
    """Classify *command* startability into ``("verified" | "fault" | "indeterminate", reason)``.

    Models Codex CLI 0.180.0's actual execution semantics:
    - On Windows, Codex executes hooks via PowerShell: leading quoted executables
      WITHOUT ``&`` (``"C:\\...\\python.exe" ...`` or ``'C:\\...\\python.exe' ...``)
      fail with a parser error (``"fault"``), whereas ``& '...'`` and ``& "..."`` (when
      free of PowerShell ``$`` / `` ` `` expansion) verify cleanly. Shell-dependent
      single-quoted arguments (which work in PowerShell but fail in ``cmd.exe``) and
      unquoted mid-word apostrophes are classified ``"indeterminate"`` so repair never
      rewrites a working hook.
    - Direct per-directory × ``PATHEXT`` lookup avoids Windows's implicit ``os.curdir``
      search, skips empty Windows PATH entries, and preserves earlier-relative PATH
      precedence (returning ``"indeterminate"`` whenever an earlier relative PATH entry
      cannot be resolved because ``cwd is None``).
    - Cross-interpreter conservative: ``-P`` (on host Python < 3.11) and ``-X gil=0``
      fault ONLY when the resolved executable is the current interpreter.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    if not command or not command.strip():
        return "fault", "hook command is empty"

    if is_stale_windows_bash_hook(command, is_windows=is_windows):
        return "fault", "it starts bash, and on Windows that is often the starter of WSL"

    if not is_windows and command.lstrip().startswith("&"):
        return (
            "fault",
            "leading '&' (Windows PowerShell call operator) is a syntax error in POSIX shells",
        )

    parsed_toks = _tokenize_with_meta(command, windows=is_windows)
    if parsed_toks is None:
        return "indeterminate", "command has unbalanced quotes"
    inline_env, rest = _split_posix_env_prefix(parsed_toks.tokens, is_windows=is_windows)
    prefix_len = len(parsed_toks.tokens) - len(rest)
    rest_quotes = parsed_toks.quote_styles[prefix_len:]
    rest_started = parsed_toks.started_quoted[prefix_len:]
    rest_unquoted_apos = parsed_toks.unquoted_apos[prefix_len:]
    rest_embedded_quotes = parsed_toks.embedded_quotes[prefix_len:]
    rest_has_expansion = parsed_toks.has_expansion[prefix_len:]
    rest_has_ps_backtick = parsed_toks.has_ps_backtick[prefix_len:]
    if not rest:
        return "fault", "hook command has no executable"

    if is_windows and parsed_toks.malformed_ps_quote:
        return (
            "fault",
            "Windows PowerShell single-quoted string contains an unescaped quote "
            "delimiter (double ASCII/Unicode single quotes inside `'...'`)",
        )

    # Codex 0.180.0 executes Windows hooks under PowerShell: a leading quoted executable
    # without PowerShell's '&' call operator fails with a parser error (empirically verified
    # for both double-quoted and single-quoted executables).
    if is_windows and not parsed_toks.has_ps_call_op and rest_started[0]:
        return (
            "fault",
            "Windows PowerShell requires '&' before a quoted executable path; "
            "a leading quoted executable fails to start in Codex CLI (use `& '...'`)",
        )

    if has_unquoted_shell_operator(command, windows=is_windows):
        return "indeterminate", "command uses shell operators and cannot be verified statically"

    # Resolve effective PATH, honoring POSIX inline PATH=... assignments.
    search_path = _effective_search_path(env, is_windows=is_windows)
    pathext = _effective_pathext(env) if is_windows else ()
    inline_path = inline_env.get("PATH")
    if not is_windows and inline_path is not None:
        if _has_shell_expansion(inline_path, is_windows=False):
            return "indeterminate", "inline PATH assignment relies on shell expansion"
        search_path = inline_path

    fault = hook_command_fault(command, windows=is_windows, env=env, cwd=cwd)
    if fault is not None:
        return "fault", fault

    program = rest[0]
    prog_quote = rest_quotes[0]
    prog_has_exp = (
        (rest_has_expansion[0] or (bool(rest_has_ps_backtick) and rest_has_ps_backtick[0]))
        if rest_has_expansion
        else _has_shell_expansion(program, is_windows=is_windows, quote_style=prog_quote)
    )
    if prog_has_exp or (
        (not is_windows and program.startswith("~"))
        or (is_windows and _is_powershell_home_relative_path(program))
    ):
        return "indeterminate", f"interpreter {program!r} relies on shell expansion"

    def _check_early_python_fault(
        parsed_py: tuple[str, list[str], str, str | None, str | None, int | None] | None,
    ) -> tuple[str, str | None] | None:
        # Fatal Python startup option faults (e.g. `-X int_max_str_digits=100`, `-X utf8=2`,
        # `-X tracemalloc=65536`, `-P` on <3.11 for current interpreter, `-X gil=0` on GIL
        # builds, invalid inline `-c` syntax) and independently provable static event
        # mismatches (wrong or missing event for `hook_runner`) are provably fatal even
        # when launched via Windows `py`, when an earlier option uses Windows single-quoted
        # syntax (`-X 'utf8'`), or when `PATH` has an earlier relative entry with `cwd=None`
        # (R25-N2, R27-B3, R28-N1).
        if parsed_py is None:
            return None
        if parsed_py[2] == "fault":
            _, _, _, flag_reason_early, _, _ = parsed_py
            prog_shell_ambig = is_windows and (
                (bool(rest_embedded_quotes) and rest_embedded_quotes[0])
                or (bool(rest_unquoted_apos) and rest_unquoted_apos[0])
            )
            if not prog_shell_ambig:
                return (
                    "fault",
                    flag_reason_early or f"unsupported Python interpreter option in {command!r}",
                )
        if expected_event is not None:
            _, tail_early, _, _, _, _ = parsed_py
            has_shell_arg_ambig = (
                is_windows and (any(rest_embedded_quotes) or any(rest_unquoted_apos))
            ) or any(
                (
                    rest_has_expansion[idx]
                    or (
                        is_windows and idx < len(rest_has_ps_backtick) and rest_has_ps_backtick[idx]
                    )
                )
                if idx < len(rest_has_expansion)
                else _has_shell_expansion(arg_tok, is_windows=is_windows, quote_style=arg_q)
                for idx, (arg_tok, arg_q) in enumerate(zip(rest[1:], rest_quotes[1:]), start=1)
            )
            if not has_shell_arg_ambig:
                actual_event_early = _extract_tail_exact_event(tail_early)
                if actual_event_early != expected_event:
                    return (
                        "fault",
                        f"hook dispatches {actual_event_early!r} instead of {expected_event!r}",
                    )
        return None

    resolved_prog: str | None = None
    if _is_complete_path(
        program, is_windows=is_windows, quote_style=prog_quote, has_expansion=prog_has_exp
    ):
        resolved_prog = _resolve_explicit_file(program, is_windows=is_windows, pathext=pathext)
        if not resolved_prog:
            return "fault", f"there is no executable program {program}"
    elif _is_windows_drive_root_path(
        program, is_windows=is_windows, quote_style=prog_quote, has_expansion=prog_has_exp
    ):
        resolved_root = _resolve_windows_drive_root_path(program, cwd=cwd)
        resolved_prog = _resolve_explicit_file(
            resolved_root, is_windows=is_windows, pathext=pathext
        )
        if not resolved_prog:
            return "fault", f"there is no executable program {program}"
    elif _is_relative_file_path(
        program, is_windows=is_windows, quote_style=prog_quote, has_expansion=prog_has_exp
    ):
        if cwd is None:
            early_rel = _check_early_python_fault(
                _parse_python_hook_invocation(
                    command, is_windows=is_windows, is_current_interpreter=False
                )
            )
            if early_rel is not None:
                return early_rel
            return (
                "indeterminate",
                f"relative interpreter path {program!r} depends on launch working directory",
            )
        resolved_prog = _resolve_explicit_file(
            str(cwd / program), is_windows=is_windows, pathext=pathext
        )
        if not resolved_prog:
            return "fault", f"there is no executable program {program}"
    else:
        cand, saw_unresolved_rel_path = _resolve_on_search_path(
            program, search_path, is_windows=is_windows, cwd=cwd, env=env
        )
        if saw_unresolved_rel_path:
            early_path = _check_early_python_fault(
                _parse_python_hook_invocation(
                    command, is_windows=is_windows, is_current_interpreter=False
                )
            )
            if early_path is not None:
                return early_path
            return (
                "indeterminate",
                f"PATH includes an earlier relative entry and launch working directory is "
                f"unknown for {program!r}",
            )
        if not cand:
            return "fault", f"interpreter {program!r} not found on PATH"
        resolved_prog = cand

    is_py_launcher = _program_basename(program, is_windows=True) in _PY_LAUNCHER_BASENAMES
    is_current_py = False if is_py_launcher else _same_executable(resolved_prog, sys.executable)
    py_parsed = _parse_python_hook_invocation(
        command, is_windows=is_windows, is_current_interpreter=is_current_py
    )

    early_post = _check_early_python_fault(py_parsed)
    if early_post is not None:
        return early_post

    # On Windows, check conservative shell-dependent argument quoting & PowerShell expansion:
    # - Embedded quoted path segments (e.g. `Pyth''on310`, `\"Python\"`) -> indeterminate.
    # - Unquoted mid-word apostrophe fails in PowerShell (works in cmd.exe) -> indeterminate.
    # - Single-quoted arguments work in PowerShell but fail in cmd.exe -> indeterminate
    #   (never 'fault', so repair does NOT rewrite a working PowerShell hook).
    # - Double-quoted or unquoted segments with `$` / `` ` `` / `%` expand in PowerShell/cmd.
    if is_windows:
        if any(rest_embedded_quotes):
            return (
                "indeterminate",
                "Windows command contains an embedded quoted path segment; "
                "preserved conservatively",
            )
        if any(rest_unquoted_apos):
            return (
                "indeterminate",
                "unquoted apostrophe in Windows command fails under PowerShell "
                "(use PowerShell `& '...'` quoting)",
            )
        if any(q == "single" for q in rest_quotes[1:]):
            return (
                "indeterminate",
                "single-quoted Windows argument is shell-dependent (works in PowerShell, "
                "literal in cmd.exe); preserved conservatively",
            )
        for idx, (arg_tok, arg_q) in enumerate(zip(rest[1:], rest_quotes[1:]), start=1):
            arg_has_exp = (
                (
                    rest_has_expansion[idx]
                    or (idx < len(rest_has_ps_backtick) and rest_has_ps_backtick[idx])
                )
                if idx < len(rest_has_expansion)
                else _has_shell_expansion(arg_tok, is_windows=True, quote_style=arg_q)
            )
            if arg_has_exp:
                return (
                    "indeterminate",
                    f"Windows argument {arg_tok!r} contains shell expansion characters",
                )

    if py_parsed is not None:
        _, tail, flag_status, flag_reason, script_arg, script_tok_idx = py_parsed
        if flag_status == "fault":
            return "fault", flag_reason or f"unsupported Python interpreter option in {command!r}"
        if expected_event is not None:
            actual_event = _extract_tail_exact_event(tail)
            if actual_event != expected_event:
                return (
                    "fault",
                    f"hook dispatches {actual_event!r} instead of {expected_event!r}",
                )
        if script_arg is not None:
            script_q = (
                rest_quotes[script_tok_idx]
                if script_tok_idx is not None and script_tok_idx < len(rest_quotes)
                else "none"
            )
            script_has_exp = (
                rest_has_expansion[script_tok_idx]
                if script_tok_idx is not None and script_tok_idx < len(rest_has_expansion)
                else _has_shell_expansion(script_arg, is_windows=is_windows, quote_style=script_q)
            )
            if script_has_exp or (not is_windows and script_arg.startswith("~")):
                return "indeterminate", f"hook script {script_arg!r} relies on shell expansion"
            if _is_complete_path(
                script_arg,
                is_windows=is_windows,
                quote_style=script_q,
                has_expansion=script_has_exp,
            ):
                if not os.path.isfile(script_arg):
                    return "fault", f"there is no file {script_arg}"
            elif _is_windows_drive_root_path(
                script_arg,
                is_windows=is_windows,
                quote_style=script_q,
                has_expansion=script_has_exp,
            ):
                resolved_script = _resolve_windows_drive_root_path(script_arg, cwd=cwd)
                if not os.path.isfile(resolved_script):
                    return "fault", f"there is no file {script_arg}"
            else:
                if cwd is None:
                    return (
                        "indeterminate",
                        f"relative hook script {script_arg!r} depends on launch working directory",
                    )
                if not (cwd / script_arg).is_file():
                    return "fault", f"there is no file {script_arg}"
        if flag_status == "indeterminate":
            return (
                "indeterminate",
                flag_reason or f"Python interpreter option in {command!r} cannot be verified",
            )
        if not is_windows and any(rest_has_expansion[1:]):
            return (
                "indeterminate",
                f"POSIX argument in {command!r} relies on shell expansion",
            )
        if is_py_launcher:
            # R26-B3: Dynamic `py`/`pyw` launchers stay `indeterminate` only AFTER static
            # startup-option, event-mismatch, and script-existence checks pass.
            return (
                "indeterminate",
                f"launcher {program!r} selects an interpreter dynamically and cannot be verified",
            )
        if require_current_python and inline_env:
            return "indeterminate", "hook sets its own variables before the command"
        if require_current_python and not is_current_py:
            return (
                "indeterminate",
                f"interpreter {resolved_prog!r} is not in the active TokenPak Python "
                f"environment ({sys.executable!r})",
            )
        return "verified", None

    if is_tokenpak_bash_hook_command(command, windows=is_windows):
        if is_windows:
            return "fault", "stale Windows bash TokenPak hook"
        if expected_event is not None:
            actual_event = extract_tokenpak_hook_event(command, windows=False)
            if actual_event != expected_event:
                return (
                    "fault",
                    f"hook dispatches {actual_event!r} instead of {expected_event!r}",
                )
        script = rest[1]
        script_has_exp = (
            rest_has_expansion[1]
            if len(rest_has_expansion) > 1
            else _has_shell_expansion(script, is_windows=False)
        )
        if script_has_exp or script.startswith("~"):
            return "indeterminate", f"hook script {script!r} relies on shell expansion"
        if _is_complete_path(script, is_windows=False):
            script_path = Path(script)
        elif _is_relative_file_path(script, is_windows=False):
            if cwd is None:
                return (
                    "indeterminate",
                    f"relative hook script {script!r} depends on launch working directory",
                )
            script_path = cwd / script
        else:
            return "indeterminate", f"hook script {script!r} cannot be resolved statically"
        if not script_path.is_file():
            return "fault", f"there is no file {script}"
        # POSIX wrapper scripts source sibling hooks_run.sh and invoke hook_runner.py.
        for dep_name in ("hooks_run.sh", "hook_runner.py"):
            dep_path = script_path.parent / dep_name
            if not dep_path.is_file():
                return "fault", f"missing required hook dependency {dep_path}"
        if require_current_python and (
            # The user's own variables before the command can name another Python.
            inline_env or not _runs_this_installation(script_path.parent, env)
        ):
            return (
                "indeterminate",
                "POSIX bash wrapper resolves Python dynamically and cannot be verified to "
                "match the active TokenPak Python environment",
            )
        return "verified", None

    return "indeterminate", "command form could not be positively verified"


_MATCHER_CAPABLE_EVENTS = frozenset({"SessionStart", "PreToolUse", "PostToolUse"})


def is_blocking_failure_handler(handler: Mapping[str, object]) -> bool:
    """Return True iff *handler* is synchronous with Codex 0.180.0's blocking failure policy.

    Per tagged Codex ``rust-v0.180.0`` (``codex-rs/protocol/src/hooks.rs:153-170`` and
    ``codex-rs/hooks/src/engine/mod.rs:269-279``), only camelCase ``onFailure == "block"``
    is recognized (snake_case ``on_failure`` is ignored by Codex).
    """
    if handler.get("async") is True:
        return False
    return handler.get("onFailure") == "block"


def is_user_or_mixed_hook_handler(handler: Mapping[str, object]) -> bool:
    """Return True iff *handler* contains user-owned (or non-command) hook behavior.

    Empty disabled placeholders (``command: ""``, ``commandWindows: " "``) and pure
    TokenPak handlers return ``False`` so positional user-hook precedence rules never
    misclassify disabled placeholders as user hooks across merge, classifier, and repair.
    """
    if "type" in handler and handler.get("type") != "command":
        return True
    raw_posix = handler.get("command")
    posix_cmd = raw_posix.strip() if isinstance(raw_posix, str) else ""
    if posix_cmd and not (
        is_tokenpak_hook_command(posix_cmd, windows=False)
        or is_tokenpak_hook_command(posix_cmd, windows=True)
    ):
        return True
    for key in _WINDOWS_COMMAND_OVERRIDE_KEYS:
        raw_w = handler.get(key)
        if isinstance(raw_w, str) and raw_w.strip():
            if not (
                is_tokenpak_hook_command(raw_w, windows=True)
                or is_tokenpak_hook_command(raw_w, windows=False)
            ):
                return True
    return False


def is_mixed_ownership_handler(handler: Mapping[str, object]) -> bool:
    """Return True iff *handler* mixes TokenPak-owned and user-owned commands across platforms."""
    raw_posix = handler.get("command")
    posix_cmd = raw_posix.strip() if isinstance(raw_posix, str) else ""
    p_owned = bool(
        posix_cmd
        and (
            is_tokenpak_hook_command(posix_cmd, windows=False)
            or is_tokenpak_hook_command(posix_cmd, windows=True)
        )
    )
    p_user = bool(posix_cmd and not p_owned)
    w_owned = False
    w_user = False
    for key in _WINDOWS_COMMAND_OVERRIDE_KEYS:
        raw_w = handler.get(key)
        if isinstance(raw_w, str) and raw_w.strip():
            if is_tokenpak_hook_command(raw_w, windows=True) or is_tokenpak_hook_command(
                raw_w, windows=False
            ):
                w_owned = True
            else:
                w_user = True
    return (p_owned or w_owned) and (p_user or w_user)


def sibling_semantically_covers(
    *,
    cand_mkey: tuple[str, str],
    cand_is_uncond: bool,
    cand_is_sync: bool,
    cand_is_blocking: bool,
    other_mkey: tuple[str, str],
    other_is_uncond: bool,
    other_is_sync: bool,
    other_is_blocking: bool,
    require_failure_policy: bool = True,
) -> bool:
    """Return True iff *other* semantically covers *cand* for sibling deduplication.

    Shared between surgical repair (``harnesses/codex.py``) and companion merge
    (``companion/codex/hooks.py``) so both apply identical matcher, execution-mode,
    and ``onFailure`` coverage rules (R26-N1, R27-B2, R27-N1):
    - Execution mode (``async`` vs synchronous) must match.
    - When *require_failure_policy* is True (deduplicating working opposite-platform
      commands), a blocking candidate (``onFailure: "block"``) is ONLY covered by a
      blocking sibling — a ``continue`` or omitted sibling never suppresses blocking
      protection.
    - Matcher coverage holds when matcher keys match, both are unconditional (e.g.
      omitted matcher vs ``matcher: "*"``), or *other* is unconditional while *cand*
      is synchronous.
    """
    if other_is_sync != cand_is_sync:
        return False
    if require_failure_policy and cand_is_blocking and not other_is_blocking:
        return False
    return (
        other_mkey == cand_mkey
        or (cand_is_uncond and other_is_uncond)
        or (cand_is_sync and other_is_uncond)
    )


def can_surgically_disable_blocking_override(
    handler: Mapping[str, object],
    *,
    is_windows: bool,
    canon_ev: str | None = None,
) -> bool:
    """Return True iff a blocking fault on *handler* can be disabled in place on the current
    platform without affecting the opposite platform or shifting handler indices
    (R24-B3 / R26-B1 / R28-B2).

    - On Windows:
      * Explicit non-null, non-empty ``commandWindows`` / ``command_windows`` override
        on a pure TokenPak handler (replaced in place with ``" "`` while leaving POSIX
        ``command`` untouched).
      * Absent or ``null`` Windows override when the active Windows fallback came from a
        POSIX-usable TokenPak ``command`` (e.g. ``/Users/<user>/old/bin/python3 ...``),
        which can be cleanly disabled on Windows by inserting ``"commandWindows": " "``
        (or replacing the ``null`` override with ``" "``) while keeping ``command``
        verbatim for POSIX (R28-B2). Excludes Windows-only / OS-independent fatal
        blocking handlers (such as Fixture B's ``& '...' -X int_max_str_digits=100``).
    - On POSIX: *handler* has an explicit active Windows override (non-null, non-empty,
      not whitespace-disabled) AND non-empty ``command`` (replaced in place with ``""``
      while leaving ``commandWindows`` / ``command_windows`` untouched).
    """
    if not is_blocking_failure_handler(handler):
        return False
    if "commandWindows" in handler and "command_windows" in handler:
        return False
    win_override = next(
        (
            handler[k]
            for k in _WINDOWS_COMMAND_OVERRIDE_KEYS
            if k in handler and handler[k] is not None
        ),
        None,
    )
    raw_posix = handler.get("command")
    posix_cmd = raw_posix.strip() if isinstance(raw_posix, str) else ""
    if is_windows:
        if isinstance(win_override, str) and bool(win_override.strip()):
            # Exclude mixed-ownership handlers (user-owned POSIX `command` + TokenPak
            # `commandWindows`) so `classify_event_tokenpak_faults()` matches
            # `_merge_hooks(only_broken=True)` and never triggers a refresh loop.
            return (
                not posix_cmd
                or is_tokenpak_hook_command(posix_cmd, windows=False)
                or is_tokenpak_hook_command(posix_cmd, windows=True)
            )
        if win_override is not None:
            return False
        return bool(
            posix_cmd
            and handler_other_platform_command(handler, is_windows=True, canon_ev=canon_ev)
        )
    if not (isinstance(win_override, str) and bool(win_override.strip())):
        return False
    return bool(posix_cmd) and is_tokenpak_hook_command(win_override, windows=True)


_SNAKE_TO_CANONICAL_EVENT: dict[str, str] = {
    "session_start": "SessionStart",
    "user_prompt_submit": "UserPromptSubmit",
    "pre_tool_use": "PreToolUse",
    "post_tool_use": "PostToolUse",
    "stop": "Stop",
}


def _canonical_event_for_fault_scan(event: str) -> str | None:
    if event in CANONICAL_HOOK_EVENTS:
        return event
    low = event.strip().lower()
    if low in _SNAKE_TO_CANONICAL_EVENT:
        return _SNAKE_TO_CANONICAL_EVENT[low]
    for canon in CANONICAL_HOOK_EVENTS:
        if canon.lower() == low:
            return canon
    return None


def classify_event_tokenpak_faults(
    event: str,
    groups: object,
    *,
    is_windows: bool,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    require_canonical_event: bool = False,
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """Partition broken TokenPak command handlers in *event* into ``(repairable, blocking_manual)``.

    Mirrors surgical repair and companion merge coverage rules identically across
    companion ``doctor``, ``_needs_windows_hook_refresh()``, launchers, and harness
    ``doctor``:
    - ``repairable``: broken TokenPak slots that ``tokenpak doctor --fix`` /
      ``_merge_hooks(only_broken=True)`` will actually repair (at most one unconditional
      sync slot when unconditional coverage is absent, or one per uncovered distinct
      restricted matcher, or one async slot when zero verified handlers exist).
    - ``blocking_manual``: broken synchronous TokenPak slots configured with blocking
      failure policy (``onFailure: "block"``) that automatic repair cannot safely touch
      because the event already has verified coverage (e.g. preserved before a user hook
      to keep its Codex approval index intact).
    - Intentionally retained non-blocking redundant broken slots (such as a broken
      ``async: true`` handler kept before a user hook when a verified synchronous
      handler covers the event) appear in neither list so diagnostics never enter a
      permanent repair loop.
    """
    if not isinstance(groups, list):
        return [], []
    canon_ev = _canonical_event_for_fault_scan(event)
    # Codex 0.180.0 executes all 14 exact PascalCase runtime event keys
    # (`codex-rs/protocol/src/hooks.rs:11-41`). Legacy snake_case keys (e.g.
    # `pre_tool_use`) are still normalized for legacy repair discovery, but ignored
    # keys can never block Codex at runtime (R15-N2, R16-N1).
    is_runtime_active_event = event in CODEX_RUNTIME_HOOK_EVENTS
    if require_canonical_event and canon_ev is None and not is_runtime_active_event:
        return [], []

    has_verified_sync_uncond = False
    has_verified_any = False
    verified_sync_matchers: set[tuple[str, str]] = set()
    verified_sync_uncond_blk_slots: list[tuple[tuple[int, int], bool]] = []
    verified_sync_blk_slots_by_matcher: dict[
        tuple[str, str], list[tuple[tuple[int, int], bool]]
    ] = {}
    user_mixed_slots: set[tuple[int, int]] = set()
    faults: list[
        tuple[int, tuple[int, int], int, tuple[str, str], bool, bool, bool, tuple[str, str, str]]
    ] = []
    # Each tuple: (idx, (g_idx, h_idx), priority, matcher_key, is_blocking, can_disable_override, is_mixed, (event, cmd, reason))

    for g_idx, grp in enumerate(groups):
        if not isinstance(grp, dict) or not isinstance(grp.get("hooks", []), list):
            continue
        raw_matcher = grp.get("matcher")
        m_key = (type(raw_matcher).__name__, str(raw_matcher))
        is_uncond = (
            True
            if (canon_ev is not None and canon_ev not in _MATCHER_CAPABLE_EVENTS)
            else (raw_matcher is None or raw_matcher in ("", "*"))
        )
        for h_idx, handler in enumerate(grp.get("hooks", [])):
            if not isinstance(handler, dict):
                continue
            slot = (g_idx, h_idx)
            if is_user_or_mixed_hook_handler(handler):
                user_mixed_slots.add(slot)
            if "type" in handler and handler.get("type") != "command":
                continue
            _, cmd = select_codex_effective_command(handler, is_windows=is_windows)
            if not cmd or not is_tokenpak_hook_command(cmd, windows=is_windows):
                continue
            is_sync = handler.get("async") is not True
            is_blk = is_blocking_failure_handler(handler)
            status, reason = assess_hook_startability(
                cmd,
                windows=is_windows,
                env=env,
                cwd=cwd,
                require_current_python=False,
                expected_event=canon_ev,
            )
            if status == "verified":
                has_verified_any = True
                if is_sync and is_uncond:
                    has_verified_sync_uncond = True
                    if is_blk:
                        verified_sync_uncond_blk_slots.append(
                            (slot, is_mixed_ownership_handler(handler))
                        )
                elif is_sync:
                    verified_sync_matchers.add(m_key)
                    if is_blk:
                        verified_sync_blk_slots_by_matcher.setdefault(m_key, []).append(
                            (slot, is_mixed_ownership_handler(handler))
                        )
            elif status == "fault":
                priority = 0 if (is_sync and is_uncond) else (1 if is_sync else 2)
                faults.append(
                    (
                        len(faults),
                        slot,
                        priority,
                        m_key,
                        is_blk,
                        can_surgically_disable_blocking_override(
                            handler, is_windows=is_windows, canon_ev=canon_ev
                        ),
                        is_mixed_ownership_handler(handler),
                        (event, cmd, reason or "hook cannot start"),
                    )
                )

    if not faults:
        return [], []

    def _slot_moves_behind_user(cov_slot: tuple[int, int], fault_slot: tuple[int, int]) -> bool:
        if cov_slot <= fault_slot:
            return False
        return any(fault_slot < u < cov_slot for u in user_mixed_slots)

    def _pick_stage1_candidate(idxs: list[int]) -> int:
        blk_slots = [faults[i][1] for i in idxs if faults[i][4]]
        earliest_blk = min(blk_slots) if blk_slots else None
        return min(
            idxs,
            key=lambda i: (
                0 if faults[i][4] else 1,
                1
                if (
                    earliest_blk is not None
                    and faults[i][4]
                    and _slot_moves_behind_user(faults[i][1], earliest_blk)
                )
                else 0,
                0 if not faults[i][5] else 1,
                i,
            ),
        )

    # Automatic repair (`tokenpak doctor --fix` / `_merge_hooks(only_broken=True)`) ONLY
    # has replacement commands for the 5 canonical TokenPak events (and their legacy
    # snake_case aliases). Unmanaged Codex runtime events (e.g. PermissionRequest,
    # PreCompact, etc.) can NEVER be auto-repaired — any blocking fault there MUST surface
    # strictly in `blocking_manual` (never `repairable`) across companion doctor,
    # `_needs_windows_hook_refresh()`, launchers, and harness verify (R17-N1).
    # R31-N4 / R32-N4: Exclude mixed-ownership blocking faults (`is_mixed and is_blk`) in
    # BOTH Stage 1 and Stage 2 so classifier, surgical repair, `_needs_windows_hook_refresh()`,
    # and both companion merge modes agree 100% without refresh loops.
    repairable_indices: set[int] = set()
    if canon_ev is not None and not has_verified_sync_uncond:
        p0 = [
            idx
            for idx, _, pri, _, is_blk, _, is_mixed, _ in faults
            if pri == 0 and not (is_mixed and is_blk)
        ]
        if p0:
            repairable_indices.add(_pick_stage1_candidate(p0))
        else:
            p1_by_matcher: dict[tuple[str, str], list[int]] = {}
            for idx, _, pri, m_key, is_blk, _, is_mixed, _ in faults:
                if pri == 1 and not (is_mixed and is_blk) and m_key not in verified_sync_matchers:
                    p1_by_matcher.setdefault(m_key, []).append(idx)
            if p1_by_matcher:
                for idxs in p1_by_matcher.values():
                    repairable_indices.add(_pick_stage1_candidate(idxs))
            elif not has_verified_any:
                p2 = [idx for idx, _, pri, _, _, _, _, _ in faults if pri == 2]
                if p2:
                    repairable_indices.add(p2[0])

    # R30-B3 / R31-N4 / R32-B2 / R32-N4: Unconditional `continue`/default coverage
    # (verified or planned) NEVER subsumes a pure restricted matcher's `onFailure: "block"`
    # handler, and an unconditional blocking handler behind a user hook NEVER subsumes an
    # earlier restricted blocking handler before that user hook.
    planned_uncond_blk_slots: list[tuple[tuple[int, int], bool]] = list(
        verified_sync_uncond_blk_slots
    ) + [
        (faults[idx][1], faults[idx][6])
        for idx in repairable_indices
        if faults[idx][2] == 0 and faults[idx][4]
    ]
    planned_blk_slots_by_matcher: dict[tuple[str, str], list[tuple[tuple[int, int], bool]]] = {
        k: list(v) for k, v in verified_sync_blk_slots_by_matcher.items()
    }
    for idx in repairable_indices:
        if faults[idx][2] == 1 and faults[idx][4]:
            planned_blk_slots_by_matcher.setdefault(faults[idx][3], []).append(
                (faults[idx][1], faults[idx][6])
            )

    if canon_ev is not None:
        p1_blk_by_matcher: dict[tuple[str, str], list[int]] = {}
        for idx, _, pri, m_key, is_blk, _, is_mixed, _ in faults:
            if pri == 1 and is_blk and not is_mixed and idx not in repairable_indices:
                p1_blk_by_matcher.setdefault(m_key, []).append(idx)
        for m_key, idxs in p1_blk_by_matcher.items():
            earliest_slot = min(faults[i][1] for i in idxs)
            covering_blk_slots = planned_uncond_blk_slots + planned_blk_slots_by_matcher.get(
                m_key, []
            )
            if covering_blk_slots and any(
                not _slot_moves_behind_user(cs, earliest_slot) for cs, _ in covering_blk_slots
            ):
                continue
            # R32-N1: If the only covering blocking handler sits behind a user hook AND is
            # an unsupersedable `mixed`-ownership handler, surface for manual resolution
            # rather than repairing into duplicate active blocking runners.
            if covering_blk_slots and any(c_mixed for _, c_mixed in covering_blk_slots):
                continue
            chosen_idx = _pick_stage1_candidate(idxs)
            repairable_indices.add(chosen_idx)
            planned_blk_slots_by_matcher.setdefault(m_key, []).append(
                (faults[chosen_idx][1], faults[chosen_idx][6])
            )

    # R24-B3 / R26-B1 / R29-B3 / R30-B3 / R32-B2: Disable remaining surgically-disableable
    # blocking overrides ONLY when covered by a compatible `onFailure: "block"` handler
    # (NEVER a `continue` handler!) that does NOT sit behind a user/mixed hook preceded by
    # this fault.
    if canon_ev is not None and is_runtime_active_event:
        for idx, slot, pri, m_key, is_blocking, can_disable, _, _ in faults:
            if idx in repairable_indices or not (is_blocking and can_disable):
                continue
            if pri == 0:
                if any(not _slot_moves_behind_user(cs, slot) for cs, _ in planned_uncond_blk_slots):
                    repairable_indices.add(idx)
            elif pri == 1:
                covering_blk_slots = planned_uncond_blk_slots + planned_blk_slots_by_matcher.get(
                    m_key, []
                )
                if any(not _slot_moves_behind_user(cs, slot) for cs, _ in covering_blk_slots):
                    repairable_indices.add(idx)

    repairable: list[tuple[str, str, str]] = []
    blocking_manual: list[tuple[str, str, str]] = []
    for idx, _, _, _, is_blocking, _, _, item in faults:
        if idx in repairable_indices:
            repairable.append(item)
        elif is_blocking and is_runtime_active_event:
            blocking_manual.append(item)
    return repairable, blocking_manual

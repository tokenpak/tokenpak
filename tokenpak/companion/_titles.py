# SPDX-License-Identifier: Apache-2.0
"""Shared session-title derivation, sanitization, and OSC-0 helpers for companions.

Provides a single consistent ``📦 [Session Title]`` convention across
``tokenpak claude``, ``tokenpak gemini`` (Antigravity ``agy`` / Gemini CLI),
and ``tokenpak codex``:

- Before a session has a title: ``📦 TokenPak Claude``, ``📦 TokenPak Gemini``,
  or ``📦 TokenPak Codex``.
- Once a session title is known (from the host's conversation title, a user
  ``--name`` / ``/rename``, or deterministic first-prompt derivation):
  ``📦 <Session Title>``.

All helpers are stdlib-only and fail-open so hooks and launchers never block
or break an interactive session.
"""

from __future__ import annotations

import contextlib
import os
import re
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import TextIO

from tokenpak.status.binding import valid_session

__all__: list[str] = []

TITLE_PREFIX = "\U0001f4e6"  # 📦

DEFAULT_CLAUDE_TITLE = f"{TITLE_PREFIX} TokenPak Claude"
DEFAULT_GEMINI_TITLE = f"{TITLE_PREFIX} TokenPak Gemini"
DEFAULT_CODEX_TITLE = f"{TITLE_PREFIX} TokenPak Codex"
SHORT_DEFAULT_TITLE = f"{TITLE_PREFIX} TokenPak"

TITLE_ENV_VAR = "TOKENPAK_COMPANION_TITLE"
DYNAMIC_TITLE_ENV_VAR = "TOKENPAK_COMPANION_DYNAMIC_TITLE"
EXPLICIT_NAME_MARKER = "explicit_session_name"

_FALSY = frozenset({"0", "false", "no", "off"})

_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]{1,120}>")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")

_BOILERPLATE_PREFIX_RE = re.compile(
    r"^(?:"
    r"hey(?:\s+there)?|"
    r"hi(?:\s+there)?|"
    r"hello(?:\s+there)?|"
    r"please|"
    r"can\s+you(?:\s+please)?|"
    r"could\s+you(?:\s+please)?|"
    r"would\s+you(?:\s+please)?|"
    r"help\s+me(?:\s+to)?|"
    r"i\s+need\s+you\s+to|"
    r"i\s+want\s+you\s+to|"
    r"i\s+want\s+to|"
    r"i\s+would\s+like\s+to|"
    r"i['\u2019]d\s+like\s+to|"
    r"let['\u2019]?s|"
    r"we\s+need\s+to|"
    r"go\s+ahead\s+and|"
    r"take\s+a\s+look\s+at|"
    r"look\s+at|"
    r"check\s+out|"
    r"quickly|"
    r"just|"
    r"for\s+me"
    r")(?:[\s,:;\-]+|$)",
    re.IGNORECASE,
)

_TRIVIAL_PROMPTS = frozenset(
    {
        "ok",
        "okay",
        "yes",
        "yep",
        "yeah",
        "no",
        "nope",
        "hi",
        "hey",
        "hello",
        "thanks",
        "thank you",
        "thx",
        "ty",
        "continue",
        "go ahead",
        "proceed",
        "go",
        "y",
        "n",
        "done",
        "lgtm",
        "sure",
        "sounds good",
    }
)

_TRAILING_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "into",
        "is",
        "it",
        "of",
        "on",
        "or",
        "so",
        "that",
        "the",
        "this",
        "to",
        "with",
    }
)

_KNOWN_TERMS: dict[str, str] = {
    "tokenpak": "TokenPak",
    "pakline": "PakLine",
    "pakrecall": "PakRecall",
    "claude": "Claude",
    "gemini": "Gemini",
    "codex": "Codex",
    "antigravity": "Antigravity",
    "agy": "agy",
    "api": "API",
    "cli": "CLI",
    "mcp": "MCP",
    "pr": "PR",
    "prs": "PRs",
    "ci": "CI",
    "cd": "CD",
    "ttl": "TTL",
    "oauth": "OAuth",
    "sqlite": "SQLite",
    "json": "JSON",
    "toml": "TOML",
    "yaml": "YAML",
    "url": "URL",
    "urls": "URLs",
    "http": "HTTP",
    "https": "HTTPS",
    "ssh": "SSH",
    "pty": "PTY",
    "tui": "TUI",
    "tty": "TTY",
    "ui": "UI",
    "ux": "UX",
    "sdk": "SDK",
    "sql": "SQL",
    "db": "DB",
    "wsl": "WSL",
    "osc": "OSC",
    "posix": "POSIX",
    "windows": "Windows",
    "macos": "macOS",
    "linux": "Linux",
    "github": "GitHub",
    "pypi": "PyPI",
    "uuid": "UUID",
    "html": "HTML",
    "css": "CSS",
    "cpu": "CPU",
    "ram": "RAM",
    "gpu": "GPU",
}


def title_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Return True when companion session/window titling is enabled."""
    env = os.environ if environ is None else environ
    for key in ("TOKENPAK_COMPANION_ENABLED", TITLE_ENV_VAR, DYNAMIC_TITLE_ENV_VAR):
        if (env.get(key, "1") or "").strip().lower() in _FALSY:
            return False
    return True


def sanitize_title_text(raw: str | None) -> str:
    """Strip escape sequences, control characters, and redundant whitespace."""
    if not isinstance(raw, str) or not raw:
        return ""
    cleaned = raw.encode("utf-8", errors="replace").decode("utf-8")
    cleaned = _OSC_RE.sub(" ", cleaned)
    cleaned = _CSI_RE.sub(" ", cleaned)
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in cleaned)
    cleaned = _SPACE_RE.sub(" ", cleaned).strip()
    return cleaned.strip("\"'`")


def _truncate_words(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    cut = text[:max_len]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    words = cut.split()
    while len(words) > 1 and words[-1].rstrip(".,:;!?-_").lower() in _TRAILING_STOPWORDS:
        words.pop()
    result = " ".join(words).rstrip(".,:;!?-_([{/'\"")
    if not result:
        result = text[:max_len].rstrip(".,:;!?-_")
    return result


def format_prefixed_title(
    title: str | None,
    *,
    fallback: str,
    max_len: int = 52,
) -> str:
    """Return ``📦 <Title>`` (never double-prefixed) or *fallback* when empty."""
    cleaned = sanitize_title_text(title)
    while cleaned.startswith(TITLE_PREFIX):
        cleaned = cleaned[len(TITLE_PREFIX) :].lstrip()
    if not cleaned:
        return fallback
    body_budget = max(8, max_len - len(TITLE_PREFIX) - 1)
    trimmed = _truncate_words(cleaned, body_budget)
    if not trimmed:
        return fallback
    return f"{TITLE_PREFIX} {trimmed}"


def _recase_word(word: str, *, is_first: bool) -> str:
    lead = ""
    trail = ""
    core = word
    while core and not core[0].isalnum():
        lead += core[0]
        core = core[1:]
    while core and not core[-1].isalnum():
        trail = core[-1] + trail
        core = core[:-1]
    if not core:
        return word

    lowered = core.lower()
    if lowered in _KNOWN_TERMS:
        mapped = _KNOWN_TERMS[lowered]
        if is_first and mapped and mapped[0].islower():
            mapped = mapped[0].upper() + mapped[1:]
        return f"{lead}{mapped}{trail}"

    # Preserve existing mixed/upper/identifier casing (e.g. camelCase, ALLCAPS, snake_case).
    if any(ch.isupper() for ch in core[1:]) or "_" in core or "/" in core:
        return word

    if is_first:
        return f"{lead}{core[0].upper()}{core[1:]}{trail}"
    return word


def derive_session_title(prompt: str | None, *, max_len: int = 44) -> str | None:
    """Derive a concise, human-readable session title from a first user prompt.

    Returns ``None`` for slash commands, empty text, or trivial acknowledgements
    so the session keeps its default placeholder until a substantive prompt
    arrives.
    """
    if not isinstance(prompt, str):
        return None
    stripped = prompt.strip()
    if not stripped or stripped.startswith("/"):
        return None

    # Strip pasted code blocks, markup tags, and raw URLs first.
    cleaned = _CODE_FENCE_RE.sub(" ", stripped)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = _URL_RE.sub(" ", cleaned)

    # Pick the first non-empty line, then first sentence when substantial.
    first_line = ""
    for line in cleaned.splitlines():
        candidate = sanitize_title_text(line)
        if candidate:
            first_line = candidate
            break
    if not first_line:
        return None

    sentences = re.split(r"(?<=[.?!])\s+", first_line)
    phrase = sentences[0]
    if len(phrase.split()) < 3 and len(sentences) > 1:
        phrase = first_line

    # Strip leading conversational filler iteratively.
    for _ in range(5):
        updated = _BOILERPLATE_PREFIX_RE.sub("", phrase).strip()
        if updated == phrase:
            break
        phrase = updated

    phrase = phrase.strip(".,:;!?-_()[]\"'`")
    if not phrase:
        return None

    if phrase.lower() in _TRIVIAL_PROMPTS:
        return None

    alnum_count = sum(1 for ch in phrase if ch.isalnum())
    if alnum_count < 3:
        return None

    words = phrase.split()
    recased = " ".join(_recase_word(w, is_first=(idx == 0)) for idx, w in enumerate(words))
    trimmed = _truncate_words(recased, max_len)
    if sum(1 for ch in trimmed if ch.isalnum()) < 3:
        return None
    return trimmed


def title_state_path(journal_dir: Path, session_id: str) -> Path | None:
    """Return the validated per-session title state path, or ``None`` if invalid."""
    if not valid_session(session_id):
        return None
    return journal_dir / "titles" / session_id


def read_saved_title(journal_dir: Path, session_id: str) -> str | None:
    """Read the saved session title text for *session_id*, if present."""
    path = title_state_path(journal_dir, session_id)
    if path is None or not path.is_file():
        return None
    try:
        first_line = path.read_text(encoding="utf-8").splitlines()[0]
    except (OSError, UnicodeDecodeError, IndexError):
        return None
    cleaned = sanitize_title_text(first_line)
    return cleaned or None


def save_session_title(journal_dir: Path, session_id: str, title: str) -> bool:
    """Atomically store a session's derived title text."""
    path = title_state_path(journal_dir, session_id)
    cleaned = sanitize_title_text(title)
    if path is None or not cleaned:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".title-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(cleaned + "\n")
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        return True
    except OSError:
        return False


def clear_saved_title(journal_dir: Path, session_id: str) -> None:
    """Remove any saved title state for *session_id* (best-effort)."""
    path = title_state_path(journal_dir, session_id)
    if path is None:
        return
    with contextlib.suppress(OSError):
        path.unlink()


def mark_explicit_session_name(session_dir: Path | None) -> None:
    """Record that this launch received an explicit user ``--name`` flag."""
    if session_dir is None:
        return
    with contextlib.suppress(OSError):
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / EXPLICIT_NAME_MARKER).write_text("1\n", encoding="utf-8")


def has_explicit_session_name(session_dir: Path | None) -> bool:
    """Return True if this launch was started with an explicit user ``--name``."""
    if session_dir is None:
        return False
    try:
        return (session_dir / EXPLICIT_NAME_MARKER).is_file()
    except OSError:
        return False


def record_first_prompt_title(
    session_id: str,
    prompt: str,
    *,
    journal_dir: Path,
    session_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Derive and persist a one-shot session title on the first meaningful prompt.

    Returns the bare derived title text (without ``📦``) only on the prompt that
    newly establishes the title; returns ``None`` if titling is disabled, the
    session already has a saved title, the launch had an explicit ``--name``, or
    the prompt does not yield a meaningful title.
    """
    if not title_enabled(environ):
        return None
    if not valid_session(session_id):
        return None
    if has_explicit_session_name(session_dir):
        return None
    if read_saved_title(journal_dir, session_id) is not None:
        return None
    derived = derive_session_title(prompt)
    if not derived:
        return None
    if not save_session_title(journal_dir, session_id, derived):
        return None
    return derived


def write_osc_title(title: str, *, stream: TextIO | None = None) -> bool:
    """Emit an OSC-0 terminal window title escape sequence to a TTY stream."""
    cleaned = sanitize_title_text(title)
    if not cleaned:
        return False
    target = stream
    if target is None:
        if getattr(sys.stderr, "isatty", lambda: False)():
            target = sys.stderr
        elif getattr(sys.stdout, "isatty", lambda: False)():
            target = sys.stdout
        else:
            return False
    try:
        target.write(f"\x1b]0;{cleaned}\x07")
        target.flush()
        return True
    except OSError:
        return False

# SPDX-License-Identifier: Apache-2.0
"""tokenpak.security.dlp
=====================

Gitleaks-pattern DLP (Data Loss Prevention) scanner for outbound prompts.

Scans text for common secrets and PII before forwarding to LLM providers.
This is the Free-tier subset of the I4 Security/PII/DLP architecture
component — gitleaks patterns only. Full ML-based PII detection stays
Enterprise (I4).

Modes (configured via TOKENPAK_DLP_MODE env var, security.dlp_mode config,
or DLPScanner constructor):
  block-keys (default) — refuses transfer on a complete key of a provider or a private key
                         block; every other finding only gives a warning, and so does a key
                         in a field with which the provider signs in to an MCP server
  block                — refuses transfer / raises DLPBlockError on detected secrets
  redact               — replaces matches with [REDACTED:rule_id] (blocks on byte-exact routes,
                         and on a secret in the name of a JSON field, which it does not change;
                         an address or a telephone number in a name stays). It never sends a key
                         for which block-keys refuses the request
  warn                 — logs findings, permits transfer without modifying text

Unknown scanner modes are rejected fail-closed and never silently fall back to
``warn``. Valid mode names are normalized for surrounding whitespace and case.

Email addresses are personal data, not secrets, and are common in prompts, so
the ``email`` rule is opt-in in the other modes than ``redact``: pass
``pii_email=True`` or set ``TOKENPAK_DLP_PII_EMAIL=1``. ``redact`` mode keeps
it on by default (support bundles rely on it), and ``TOKENPAK_DLP_PII_EMAIL=0``
or ``pii_email=False`` turns it off there.

A value after a name such as ``DB_PASSWORD=`` or ``"client_secret":`` counts
only when it looks like a secret: not ``$DB_PASSWORD``, ``<your-secret>``,
``os.environ[...]`` or a plain word. Only the value is replaced, not the name.
The text can be a JSON body: an escape such as ``\\n`` or ``\\"`` before or in a
secret does not hide it.

Scanning cost is linear in the text. Each rule's regex is tried only where its
match can start: at a literal prefix (``AKIA``, ``ghp_``, ``xox``,
``sk_live_``, ``SG.``, ``-----BEGIN``, ``password``, ``api_key`` and so on,
ASCII case-insensitive where the rule is) or at the start of a run of three
ASCII digits (SSN and phone). Value lengths are bounded where a failed match
could be repeated (1024 characters), and the case-insensitive rules fold and
match spaces in ASCII only.

Pattern source: written from public specifications.
  - AWS key formats: AWS documentation (public)
  - SSN format: NIST / US government public specification
  - Email: RFC 5321 / OWASP reference patterns
  - Anthropic/OpenAI/GitHub/Google/Slack/Stripe tokens: vendor public
    documentation formats
  - PEM: RFC 7468; JWT: RFC 7519; HTTP authentication: RFC 6750, RFC 7617
  - No code or patterns were copied from the gitleaks project source tree.
    The gitleaks project is MIT-licensed; these patterns are independently
    derived from public sources and are compatible with Apache-2.0.

Public API:
  class DLPScanner:
    .scan(text: str) -> list[DLPMatch]
    .redact(text: str) -> str
    .block_check(text: str) -> bool   # True = clean, False = secrets found
  class DLPMatch
  class DLPBlockError(Exception)

Environment variables:
  TOKENPAK_DLP_MODE      block-keys|block|redact|warn
                         (default: block-keys; unknown and empty values fail closed)
                         Without it, security.dlp_mode of the settings file counts. While that
                         file cannot be read, the mode read before counts, or else block.
  TOKENPAK_DLP_PII_EMAIL 1|0                (default: on in redact mode only)
"""

from __future__ import annotations

__all__ = [
    "DLPBlockError",
    "DLPMatch",
    "DLPScanner",
]

import base64
import itertools
import json
import logging
import math
import os
import re
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

from tokenpak.core._dlp_mode import (
    DEFAULT_DLP_MODE as DEFAULT_DLP_MODE,
)
from tokenpak.core._dlp_mode import (
    VALID_DLP_MODES as VALID_DLP_MODES,
)
from tokenpak.core._dlp_mode import (
    InvalidDLPModeError as InvalidDLPModeError,
)
from tokenpak.core._dlp_mode import (
    normalize_dlp_mode as normalize_dlp_mode,
)

logger = logging.getLogger(__name__)

HIGH_CONFIDENCE_SEVERITIES: frozenset[str] = frozenset({"critical", "high"})


class _FileMode(NamedTuple):
    """What the last look at the settings file gave."""

    #: The path, time and size of it and of each file that was passed over, and whether that
    #: one is damaged. ``None``: the next look reads them in any case.
    files: Optional[List[Tuple[str, int, int, bool]]] = None
    #: The value in the file, ``None`` without one. With an *error*, the mode that counts.
    mode: object = None
    #: Why a file cannot be read, without its content.
    error: str = ""
    #: The path of that file.
    unread: str = ""


#: An editor can lock the file, or leave it empty or half written, for a moment.
_SECOND_LOOK_SECONDS = 0.1
#: A mode that is gone from a file counts until nobody has changed the file for this time.
_SETTLED_NS = 2_000_000_000
_FILE_MODE_LOCK = threading.Lock()
_file_mode = _FileMode()


def _extract_config_dlp_mode(config: Mapping[str, Any]) -> object:
    """Read ``dlp_mode`` below ``security``, as the other readers of the settings do.

    ``None`` without the name. The name without a value is an empty mode.
    """
    security = config.get("security")
    if isinstance(security, Mapping) and "dlp_mode" in security:
        return "" if security["dlp_mode"] is None else security["dlp_mode"]
    return None


#: From the mode that permits most to the one that permits least. ``redact`` replaces or
#: refuses each key for which ``block-keys`` refuses (:meth:`DLPScanner._keys_left`).
_BY_STRICTNESS = ("warn", "block-keys", "redact", "block")


def _stricter(mode: object, other: str) -> object:
    """The one of two modes that permits less. A wrong *mode* stays: it refuses each request."""
    try:
        valid = normalize_dlp_mode(DEFAULT_DLP_MODE if mode is None else mode)
    except InvalidDLPModeError:
        return mode
    return max(valid, other, key=_BY_STRICTNESS.index)


def _look_at_settings_file(last: _FileMode) -> _FileMode:
    """*last* while the file is the same, or what it says now.

    Only the file that TokenPak uses gives the mode. If TokenPak passed over a damaged
    ``config.json`` of an older version for it, nobody knows which mode that one had. So the
    stricter one counts: the mode of the file in use, or the one for a file that cannot be
    read.

    A program can empty a file and then write it in parts. So a mode that is gone counts
    until the file is settled. Then the user took it out.
    """
    files = None
    mode: object = None
    known = False
    before = ""
    with suppress(InvalidDLPModeError):
        before = normalize_dlp_mode(last.mode)
    unread = "the TokenPak home"
    try:
        from tokenpak import _paths
        from tokenpak.core.config_loader import read_file

        in_effect, passed_over = _paths._config_files()
        if in_effect is None:
            return _FileMode()  # Without a file, the default counts.
        stats = [(p, p.stat(), damaged) for p, damaged in [(in_effect, False), *passed_over]]
        files = [(str(p), st.st_mtime_ns, st.st_size, damaged) for p, st, damaged in stats]
        if files == last.files:
            return last
        unread = str(in_effect)
        mode = _extract_config_dlp_mode(read_file(in_effect))
        now = time.time_ns()
        changed, *others = (abs(now - mtime) < _SETTLED_NS for _, mtime, _, _ in files)
        known = mode is not None or not changed
        unread = next((name for name, _, _, damaged in files if damaged), "")
        if not unread:
            if before and not known:
                return last
            if before and any(others):  # The file in use can be one of them, now empty.
                return last._replace(mode=_stricter(mode, before))
            return _FileMode(files, mode)
        if not known:
            files = None
        error = "damaged or locked"
    except (FileNotFoundError, NotADirectoryError):
        return _FileMode()
    except Exception as exc:
        error = type(exc).__name__
        if not isinstance(exc, ValueError):  # Not damaged: it can be free at the next look.
            files = None
    before = before or "block"
    return _FileMode(files, _stricter(mode, before) if known else before, error, unread)


def _configured_dlp_mode_from_file() -> object:
    """``security.dlp_mode`` of the active settings file. ``None`` without the file or the name.

    A file that is there and cannot be read never means the default. Then the mode that this
    process read before counts until the file can be read again, or else ``block``.
    """
    global _file_mode
    last = _file_mode
    now = _look_at_settings_file(last)
    if (now.error and not last.error) or (now.mode is None and last.mode is not None):
        time.sleep(_SECOND_LOOK_SECONDS)
        now = _look_at_settings_file(last)
    with _FILE_MODE_LOCK:
        before, _file_mode = _file_mode, now
    if bool(now.error) != bool(before.error):
        with suppress(Exception):  # A log handler that fails does not change the mode.
            if now.error:
                logger.warning(
                    "tokenpak.dlp: the settings file cannot be read (%s). Until it can be read "
                    "again, the mode of the secret scan is %s. `tokenpak doctor` names the file.",
                    now.error,
                    _shown_mode(now.mode),
                )
            else:
                logger.warning("tokenpak.dlp: the settings file can be read again, or is gone")
    return now.mode


def _shown_mode(mode: object) -> str:
    """The name of a valid mode. Another value of a settings file can be anything, so it does
    not go into a log or an answer."""
    try:
        return normalize_dlp_mode(mode)
    except InvalidDLPModeError:
        return "(not valid)"


def _unread_settings_file() -> str:
    """The settings file that cannot be read, with the class of the error, or ``""``."""
    looked = _file_mode
    if not looked.error or "TOKENPAK_DLP_MODE" in os.environ:
        return ""
    return f"{looked.unread} ({looked.error})"


def _settings_file_note() -> str:
    """What each refusal adds while the settings file cannot be read, or ``""``."""
    if not _unread_settings_file():
        return ""
    return (
        " The settings file of TokenPak cannot be read, so the mode "
        f"{_shown_mode(_file_mode.mode)} counts until it can be read again. "
        "`tokenpak doctor` names the file and the error."
    )


def resolve_dlp_mode(
    mode: Optional[str] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    config: Optional[Mapping[str, Any]] = None,
    read_config_file: bool = False,
) -> str:
    """Resolve and validate the effective DLP mode fail-closed.

    Precedence:
      1. Explicit *mode* argument (when not ``None``)
      2. ``TOKENPAK_DLP_MODE`` environment variable (when present)
      3. ``security.dlp_mode`` from *config* (or active config file when
         ``read_config_file=True``, see :func:`_configured_dlp_mode_from_file`
         for a file that cannot be read)
      4. :data:`DEFAULT_DLP_MODE` (``"block-keys"``)

    Raises :class:`InvalidDLPModeError` on any unknown or malformed value.
    """
    if mode is not None:
        return normalize_dlp_mode(mode, source="DLPScanner(mode)")
    source_env = os.environ if env is None else env
    if "TOKENPAK_DLP_MODE" in source_env:
        return normalize_dlp_mode(source_env["TOKENPAK_DLP_MODE"], source="TOKENPAK_DLP_MODE")
    if config is not None:
        cfg_val = _extract_config_dlp_mode(config)
        if cfg_val is not None:
            return normalize_dlp_mode(cfg_val, source="security.dlp_mode")
    elif read_config_file:
        file_val = _configured_dlp_mode_from_file()
        if file_val is not None:
            return normalize_dlp_mode(file_val, source="security.dlp_mode")
    return DEFAULT_DLP_MODE


def high_confidence_rule_ids() -> Tuple[str, ...]:
    """Return sorted unique rule IDs for high-confidence secrets (critical/high)."""
    return tuple(sorted({r.rule_id for r in _RULES if r.severity in HIGH_CONFIDENCE_SEVERITIES}))


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass
class DLPMatch:
    """A single secret/PII finding from a DLP scan."""

    rule_id: str
    description: str
    match_text: str
    start: int
    end: int
    severity: str  # critical | high | medium | low
    # A complete key of a provider or a private key block, see ``_is_fixed_key``.
    _is_key: bool = field(default=False, repr=False, compare=False)


class DLPBlockError(Exception):
    """Raised in block mode when secrets are detected in outbound text."""

    def __init__(self, findings: List[DLPMatch]) -> None:
        self.findings = findings
        super().__init__(f"DLP block: {len(findings)} secret(s) detected in outbound text")


# ---------------------------------------------------------------------------
# Pattern rules (internal)
# ---------------------------------------------------------------------------


@dataclass
class _Rule:
    rule_id: str
    description: str
    pattern: re.Pattern  # type: ignore[type-arg]  # re.Pattern has no type parameter here, which strict generics requires; all _Rule patterns are compiled from str regexes
    severity: str  # critical | high | medium | low
    # Literal ASCII prefixes that every match starts with; the regex is only
    # tried where one occurs (in lower case, compared case-insensitively,
    # when ``fold``).
    needles: Tuple[bytes, ...] = ()
    fold: bool = False
    # Every match starts where a run of three or more ASCII digits starts.
    digits: bool = False
    # Byte sets a match needs: for each set, the text holds at least one of
    # its bytes. Checked first, with one ``in`` (memchr) per byte, so text
    # without them skips the rule's slower prefix searches.
    requires: Tuple[bytes, ...] = ()
    # Not in the default rule set (DLPScanner ``pii_email``).
    opt_in: bool = False
    # A second look at a match of the pattern.
    accept: Optional[Callable[["re.Match[str]"], bool]] = None
    # The pattern takes a limited part of a long value. The rest goes as well.
    long_values: bool = False
    # It finds data about a person, not a secret.
    personal: bool = False
    # Only the name before the key shows that it is one, also the name of a JSON field.
    by_name: bool = False


# ---------------------------------------------------------------------------
# Parts of the patterns
# ---------------------------------------------------------------------------

# The start of a token: not inside a word, or after a JSON escape, a colour code
# of a terminal or an escape of a URL.
_START = (
    r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrtbf])|(?<=\\u[0-9a-fA-F]{4})"
    r"|(?<=[\[;][0-9]m)|(?<=[\[;][0-9]{2}m)|(?<=%[0-9A-F]{2}))"
)
# A quote, also the one of a JSON text inside another one: \" or \\\".
_QUOTE = r"\\{0,7}['\"]"
# After a name: `=`, `:`, `=>`, `:=`, `: str =`, also after the closing quote of a
# JSON key.
_EQUALS = r"\s*(?:=>|:=|(?::\s*[a-z&\[\]]{2,16}\s*)?=|:)\s*"
_IS = rf"(?:{_QUOTE})?{_EQUALS}"
# The name and the value of a list entry: `- name: DB_PASSWORD`, `value: …`.
_NAMED = rf"(?:{_QUOTE})?,?(?:\s|\\{{1,7}}[nrt]){{0,32}}(?:{_QUOTE})?value(?:{_QUOTE})?\s*[=:]\s*"
# A value without quotes ends at a space, a quote or the escape of one. A comma,
# a bracket and so on end it only when no other part of the value follows.
_PLAIN = r"[^\s'\"`,;&)\]}\\]"
_JOINT = (
    r"(?:[,;&)\]}](?![\s'\"`,;&)\]}\\]|\Z|[a-z_][a-z0-9_.\-]{0,64}=)"
    r"|\\[\\/]|\\(?![nrtbfu\"'\\/]))"
)
_TEXT = r"[^'\"]{7,1023}[^'\"\\]"
# The value after a name: `name = "text"`, `"name": "field"`, `<name>element</name>`,
# or one without a closing quote.
_VALUE = (
    rf"(?:(?:{_EQUALS}|{_NAMED}){_QUOTE}(?P<text>{_TEXT})(?={_QUOTE})"
    rf"|{_QUOTE}{_EQUALS}{_QUOTE}(?P<field>{_TEXT})(?={_QUOTE})"
    r"|>(?P<element>[^\s<>]{8,256})(?=<\\{0,7}/)"
    rf"|(?:{_IS}|{_NAMED})(?:{_QUOTE})?"
    rf"(?P<value>{_PLAIN}{{0,256}}(?:{_JOINT}{_PLAIN}{{0,32}}){{0,8}}))"
)
# The rest of a value that is longer than a pattern takes, up to its next joint.
_REST = re.compile(rf"(?ai)(?:{_PLAIN}+|{_JOINT}){_PLAIN}*")
_MAX_RESTS = 64

# A value that has only these words is a placeholder or a name: `change_me`,
# `your-password-here`, `db_password`, `REQUIRED`, `confirmPassword`.
_WORDS = re.compile(r"[A-Za-z]+(?:[-_. ][A-Za-z]+)*")
_WORD = re.compile(r"[A-Z]?[a-z]+|[A-Z]+")
_NO_SECRET_WORDS = frozenset(
    "a access and any api app auth be boolean by change changeit changeme ci client config confirm "
    "confirmation credential credentials current database db default disabled dummy empty enabled "
    "enter env example fake false field for forgot goes hash here hidden in input insert int is "
    "jwt key keys managed me must my name new none not null nullable number object of old optional "
    "or pass passwd password passwords placeholder please provided pwd redacted repeat replace "
    "required reset sample secret secrets set should show some string test text the this to todo "
    "token tokens true type undefined unset user username value var variable via with your".split()
)
# In quotes: a reference, a mask or a place. Anything else can be a password.
_STORES = (
    r"(?:https?|file|env|op|arn|awssm|azkv|gcpsm|keychain|keyring|ref\+\w+|secrets?|ssm|vault)://"
)
_FOLDERS = (
    r"(?:/(?:app|config|etc|home|mnt|opt|root|run|srv|tmp|usr|users|var)"
    r"|projects/[\w\-]+/secrets)/"
)
_QUOTED_REFERENCE = re.compile(
    rf"""(?aix)
      # $NAME, ${{NAME}}, %NAME%, %(name)s
      \$(?: [a-z_]+[0-9]{{0,2}} | (?-i:[A-Z_][A-Z0-9_]*) | \{{.*\}} | \(.*\) )
    | %(?: [a-z_]+ | (?-i:[A-Z_][A-Z0-9_]*) )% | %[(\{{][\w.:]+[)\}}][a-z]?
      # {{{{ name }}}}, {{% name %}}, [[ name ]], {{name}}
    | \{{\{{(?:\s.*|.*\}}\}}) | \{{%.*%\}} | \[\[.*\]\] | \{{[a-z_.!:]+[0-9]{{0,2}}\}}
      # <your-password>, ***, your-key..., ***REDACTED***
    | <[a-z][a-z _.:/\-]*> | [*.\u2022x\-]+ | [a-z \-_]*(?:\.{{3}}|\u2026)
    | [^a-z0-9]*redacted(?::[a-z\-]+)?[^a-z0-9]*
    | {_STORES}\S* | {_FOLDERS}[\w./\-]*
    """
)
# Without quotes: the same, also when the value ends inside of it.
_REFERENCE = re.compile(
    rf"""(?aix)
      \$(?: [a-z_]+[0-9]{{0,2}}(?:/|\Z) | (?-i:[A-Z_][A-Z0-9_]*)(?:/|\Z) | [(\{{] )
    | %(?: [a-z_]+%\Z | (?-i:[A-Z_][A-Z0-9_]*)%\Z | [(\{{] )
    | \{{[\{{%] | \[\[ | \{{[a-z_.!:]+[0-9]{{0,2}}\}}?\Z
    | <[a-z][a-z _.:/\-]*>?\Z | [*.\u2022x\-]+\Z | {_STORES} | {_FOLDERS}
    """
)
# An expression in the code of a program.
_CODE = re.compile(
    r"""(?aix)
      [!~&*(+\-]*[a-z_$][\w$]*
      (?: (?:\.[a-z_$][\w$]*)*[(\[]                                  # a.call(), a[
        | -> | :: | \?[.?] | \|\|? | && | [=!]= | => | \$[0-9]+\Z )  # a?.b, str|None, a=>b
    | (?:await|false|function|new|nil|none|null|true|typeof|undefined|void)(?![\w\-])
    | [=>] | ![0-9] | [!~]+[a-z_$][\w.$]*\Z | 0x[0-9a-f]{1,8}\Z      # ==, !0, !!user.name
    """
)
# `form.password1.value`, `user?.secret!`, `password.length>=8`
_PATH = re.compile(r"(?ai)([a-z_$][\w$\-]*(?:[?!]?\.[a-z_$#][\w$\-]*)+)[?!]?(?:[<>=)]|\Z)")
_DIGIT_IN_WORD, _MIXED = re.compile(r"[0-9][A-Za-z]"), re.compile(r"[0-9][A-Za-z]|[A-Za-z][0-9]")
_NAMES_WITH_DIGITS = re.compile(
    r"(?ai)(?:oauth|auth|base|sha|utf|k|s|ec|x|v|i)[0-9]{1,4}(?=[a-z_])"
)
_OBJECTS = _NO_SECRET_WORDS.union(
    "arg args cfg conf context creds ctx data environ exports opts options os params process props "
    "req request res response self settings state this vars".split()
)
# The name of a secret in a cluster: `secret: db-credentials-v2`.
_RESOURCE = re.compile(r"[a-z]+(?:-[a-z]+)*-v?[0-9]{1,2}")
# After the end of a text: `input("Password: ", stream=None)`.
_AFTER_A_TEXT = re.compile(r"[,;)\]}+]{0,4}(?:\s|\\[nrt])")
_NUMBER = re.compile(r"[0-9.]+")
_MINIFIED = re.compile(r"(?ai)[,;)\]}][a-z_$][\w$]*[:=(]|[)\]}][=.(]")

_DIGIT, _LETTER = re.compile("[0-9]"), re.compile("[A-Za-z]")
# A plain word after `password:` is the text of a sentence, not a secret.
_NO_WORD = re.compile(r"[0-9!@#$%^*+=~?|]")
# `abcd efgh ijkl mnop`, as some providers show a password for one program.
_APP_PASSWORD = re.compile(r"[a-z]{4}(?: [a-z]{4}){3}")
_AFTER_A_JSON_KEY = re.compile(r"['\"]\s*(?:=>|[=:])\s*\Z")


def _is_placeholder(value: str, quoted: bool = False) -> bool:
    if _QUOTED_REFERENCE.fullmatch(value):
        return True
    if not quoted:
        if _REFERENCE.match(value):
            return True
        value = value.lstrip("*&")  # The name of a value in a YAML file.
    return _WORDS.fullmatch(value) is not None and all(
        word.lower() in _NO_SECRET_WORDS for word in _WORD.findall(value)
    )


_NAME_OF_A_SECRET = re.compile(r"(?i)pass|secret|token|hash|_hex|_key")


def _is_code(value: str) -> bool:
    path = _PATH.match(value)
    if path and any(word.lower() in _OBJECTS for word in _WORD.findall(path[1])):
        # A token can have dots and one such word by chance: `hvs.CAES…`. It also
        # has digits before letters. The name of a variable has few of these.
        if not _DIGIT_IN_WORD.search(_NAMES_WITH_DIGITS.sub("", path[1])):
            return True
    return _CODE.match(value) is not None or _MINIFIED.search(value) is not None


def _is_secret_value(match: "re.Match[str]") -> bool:
    """Whether the value after a name is a secret, and not code or a placeholder."""
    kind = match.lastgroup
    value = match[kind or 0]
    name = match.string[match.start() : match.start(kind or 0)]
    if name.startswith("_pass") and (_NUMBER.fullmatch(value) or not _NO_WORD.search(value)):
        return False  # `second_pass = 12`: a word of other programs too.
    if kind == "text":
        return not (_AFTER_A_TEXT.match(value) or _is_placeholder(value, quoted=True))
    if kind == "field":  # A text with spaces is a secret when its first word looks like one.
        first = value.split(None, 1)[0] if value.strip() else ""
        looks_secret = len(first) >= 8 and _NO_WORD.search(first) is not None
        if looks_secret and _CODE.match(first):  # `Ab12|xyz!9` can be a password.
            mixed = _MIXED.search(value) is not None
            looks_secret = first == value and mixed and value[-1] not in ")]};"
        if not looks_secret and not _APP_PASSWORD.fullmatch(value):
            return False
        return not _is_placeholder(value, quoted=True)
    if len(value) < 8 or _is_placeholder(value):
        return False
    if _AFTER_A_JSON_KEY.search(name):
        if not (_DIGIT.search(value) and _LETTER.search(value)):
            return False  # A number or a word of the JSON itself.
        if value[0] in "[{" or _MEASURE.fullmatch(value):
            return False
        if _NAME_OF_A_SECRET.search(value):
            return False  # `"password": password1` in source code.
    if name.lower().startswith("pwd") and re.match(r"[/~]|[A-Za-z]:", value):
        return False  # The current folder of a shell.
    if name[:-1].isupper() and name[-1:] == "=":  # DB_PASSWORD=… in a file or a shell.
        return not value.endswith(("(", "[", "()"))
    if _is_code(value) or (value.endswith(":") and "\n" in name):
        return False  # Or the next key of a YAML file.
    if name.lower().startswith("secret") and _RESOURCE.fullmatch(value):
        return False
    if match.string[match.start() - 1 : match.start()] == ":" and name.endswith(":"):
        return False  # A part of a name, as in arn:aws:secretsmanager:…:secret:…
    return _NO_WORD.search(value) is not None


# A number with its unit, or a time: `1.25e-06`, `812.45ms`, `35.2tok/s`.
_MEASURE = re.compile(
    r"(?ai)[$~+\-]?[0-9]+(?:[.,_][0-9]+)*(?:e[+\-]?[0-9]{1,3})?"
    r"(?:[mnu]?s|sec|min|[kmgt]i?b|bytes|[km]|x[0-9]+)?(?:/[0-9]*[a-z]{1,8})?"
    r"|[0-9]{4}-[0-9]{2}-[0-9]{2}t[0-9:.]+(?:z|[+\-][0-9:]{2,5})?"
)
# The mark of a next page, an ID of one request, or a token of one form on a page.
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_OWN_TOKENS = ("api", "server", "account")
_OTHER_TOKENS = ("next", "page", "continuation", "tik", "request", "csrf", "xsrf", "authenticity")


def _is_token_value(match: "re.Match[str]") -> bool:
    """The same for a token: a number or a word is none, nor are ``_OTHER_TOKENS``."""
    value = match[match.lastgroup or 0]
    if value[:1] in "<[{(" or " " in value[:20]:
        return False  # A part of a vocabulary, or the text of a message.
    before = match.string[max(0, match.start() - 16) : match.start()].lower()
    if before.endswith(("access_", "auth_", "bearer_")) and len(value) >= 20:
        if match.lastgroup == "value" and not _DIGIT.search(value) and _is_code(value):
            return False
        return not _is_placeholder(value, quoted=match.lastgroup != "value")
    if _MEASURE.fullmatch(value):
        return False  # A price or a time.
    if before.rstrip("_").endswith(_OTHER_TOKENS):
        return False
    if _UUID.fullmatch(value) and not before.rstrip("_-").endswith(_OWN_TOKENS):
        return False  # "ClientRequestToken", "ChangeToken": the ID of one change.
    if before.endswith("x-amz-security-"):
        return False  # A part of a signed address, which is for one file and a short time.
    if not before[-1:].isalpha() and before[-1:] != "_" and len(value) < 20:
        return False  # `token=` alone can be a word of a text.
    mixed = _DIGIT.search(value) and _LETTER.search(value)
    return mixed is not None and not _is_code(value) and _is_secret_value(match)


def _is_api_key(match: "re.Match[str]") -> bool:
    value = match["value"]
    if re.match(r"(?i)your[-_]", value) and not _DIGIT.search(value):
        return False
    return "=>" not in match[0] or _DIGIT.search(value) is not None


def _is_http_credential(match: "re.Match[str]") -> bool:
    value = match["value"]
    if match["scheme"].lower() == "basic":
        try:
            return b":" in base64.b64decode(value + "=" * (-len(value) % 4))
        except ValueError:
            return False
    if len(value) < 16 or _is_placeholder(value):
        return False
    return len(value) >= 32 or _DIGIT.search(value) is not None


def _is_private_key_in_base64(match: "re.Match[str]") -> bool:
    return b"PRIVATE KEY" in base64.b64decode(match["value"][:52])


def _is_url_password(match: "re.Match[str]") -> bool:
    value = match["value"]
    return not (_is_placeholder(value) or re.match(r"[0-9]{2,5}[,;?#]", value))


# A private key with its last line, or what is left of it when that is missing.
_PEM_START = r"-----BEGIN (?:[A-Z0-9]{1,16} ){0,4}PRIVATE KEY(?: BLOCK)?-----"
# A line of a key, after which comes the end of the line, or where the text was cut.
# Not the next name or number of the JSON around it: `"oldString": "…", "filePath": …`.
_PEM_END = r"(?![A-Za-z0-9+/=_:(\[]|\\{0,7}['\"]\s*:)"
# Not a number of the JSON around the key, nor the next name in it.
_PEM_NO_JSON = (
    r"(?!-?[0-9]+(?:\.[0-9]+)?(?:[eE][+\-]?[0-9]+)?(?:\s|\\{1,7}[nrt]){0,64}[,\]}]"
    r"|(?:[^'\"\\\r\n]|\\{1,7}u[0-9A-Fa-f]{4}){0,64}\\{0,7}['\"]\s{0,64}:"
    # Nor a part of an escape: `\n`, or \u65e5. An escaped `+`, `/` or `=` can be in a key.
    r"|(?<=\\)(?:[nrt]|u(?!00(?:2[BFbf]|3[Dd]))[0-9A-Fa-f]{4}))"
)
_PEM_LINE = (
    r"(?:[A-Za-z0-9+/=]{0,256}(?:\\/[A-Za-z0-9+/=]{0,256}){1,64}|[A-Za-z0-9+/=]{16,})" + _PEM_END
)
# Between two lines: also `> `, the letters of the escapes `\r` and `\n` (or \u000a), and
# the number of a line. No bracket: in JSON, another value starts or ends there.
_PEM_GAP = (
    r"(?:[^A-Za-z0-9+/=\-\[\]{}'\"]|['\"](?!\s{0,64}:)|-(?!----)"
    r"|(?<=\\)(?:[nrt]|u000[9ADad])){1,64}"
)
_PEM_NEXT = rf"{_PEM_GAP}{_PEM_NO_JSON}(?:[0-9]{{1,6}}(?![A-Za-z0-9+/=]){_PEM_GAP}{_PEM_NO_JSON})?"
# Any character of one line, but not the last quote of a JSON text.
_PEM_BEFORE = r"(?:[^\r\n\"]|\"(?!(?:\s|\\{1,7}[nrt]){0,64}[:,\]}]))"
_PEM_REST = (
    rf"[A-Za-z0-9+/=]*(?:{_PEM_GAP}(?:Proc-Type|DEK-Info|Version|Comment|Hash|Charset):"
    r"[^\r\n\\'\"]{0,200}){0,8}"
    # The last line can be short, but a word is the text after the key.
    rf"(?:(?:{_PEM_NEXT}{_PEM_LINE}){{1,2048}}"
    rf"(?:{_PEM_NEXT}(?![A-Z]?[a-z]+(?![A-Za-z0-9+/=]))[A-Za-z0-9+/=]{{1,15}}{_PEM_END})?"
    # Or each line has a text before it: the name of a file, a time, a colour.
    rf"|(?:{_PEM_BEFORE}{{0,16}}?(?:\r?\n|\\n){_PEM_BEFORE}{{0,80}}?[A-Za-z0-9+/=]{{40,}}"
    + _PEM_END
    + r"){1,2048})?"
)
_PEM = (
    rf"{_PEM_START}(?:[^\-]{{0,65536}}(?:-(?!----)[^\-]{{0,2048}}){{0,512}}"
    rf"-{{5,8}}END [^\-\r\n\\]{{0,64}}-{{0,5}}|{_PEM_REST})"
)


# After a key of a known length, up to three marks can follow: `_<key>_`, `**<key>--`.
# More of the same alphabet makes it another text.
_KEY_END = r"(?=[_\-]{0,3}(?![0-9A-Za-z_\-]))"


# Patterns written from public specifications — NOT copied from gitleaks source.
# See module docstring for licensing rationale.
# A format of a vendor comes before the general names, so its name is in the
# placeholder when both find the same text.
_RULES: List[_Rule] = [
    # AWS key formats — from AWS documentation (public specification)
    _Rule(
        "aws-access-key",
        "AWS Access Key ID",
        # A signed address for one file holds the ID of a temporary key, but not the key.
        re.compile(
            _START
            + r"(?:AKIA|(?<!X-Amz-Credential=)(?:ASIA|ABIA|ACCA))[0-9A-Z]{16}(?=_{0,3}(?![A-Za-z0-9_]))"
        ),
        "critical",
        needles=(b"AKIA", b"ASIA", b"ABIA", b"ACCA"),
        requires=(b"A",),
    ),
    _Rule(
        "aws-secret-key",
        "AWS Secret Access Key",
        re.compile(
            r"(?ai)(?:aws_secret(?:_access)?_key|secret_access_key|secretaccesskey)"
            rf"{_IS}(?:{_QUOTE})?(?P<value>[0-9a-zA-Z/+=]{{40}})"
        ),
        "critical",
        needles=(b"aws_secret", b"secret_access_key", b"secretaccesskey"),
        fold=True,
        requires=(b"=:",),
        by_name=True,
    ),
    # Cryptographic key blocks
    _Rule(
        "private-key-block",
        "Private Key PEM Block",
        re.compile(_PEM),
        "critical",
        needles=(b"-----BEGIN ",),
        requires=(b"-",),
    ),
    _Rule(
        "private-key-block",
        "Private Key PEM Block",
        # The same in Base64: `client-key-data`, `tls.key`.
        re.compile(_START + r"(?P<value>LS0tLS1CRUdJTi[A-Za-z0-9+/]{40})"),
        "critical",
        needles=(b"LS0tLS1CRUdJTi",),
        requires=(b"L",),
        accept=_is_private_key_in_base64,
        long_values=True,
    ),
    # Vendor-specific token formats — from public vendor documentation
    _Rule(
        "anthropic-api-key",
        "Anthropic API Key",
        re.compile(_START + r"sk-ant-(?![xX]{8})[A-Za-z0-9_\-]{20,}"),
        "critical",
        needles=(b"sk-ant-",),
        requires=(b"-",),
    ),
    _Rule(
        "openai-api-key",
        "OpenAI API Key",
        # Without a kind: the older format, which other providers use as well.
        # After a "-" (`-sk-…`, a removed line of a diff) only when the text ends
        # there: in a long base64url text these letters can stand by chance.
        re.compile(
            _START
            + r"sk-(?:(?:proj|svcacct|admin|live|or-v1)-(?![xX]{8})[A-Za-z0-9_\-]{20,}"
            + r"|(?![xX]{8})[A-Za-z0-9]{32,}(?![A-Za-z0-9_\-])"
            + r"|(?<!-sk-)(?![xX]{8})[A-Za-z0-9]{32,})"
        ),
        "critical",
        needles=(b"sk-",),
        requires=(b"-",),
    ),
    _Rule(
        "github-token",
        "GitHub Token",
        re.compile(
            _START
            + r"(?:(?<!-)gh[pousr]_(?=[A-Za-z0-9_\-.]{36})[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9_\-]+){0,8}"
            r"|gh[pousr]_[A-Za-z0-9]{36,}(?![A-Za-z0-9_\-])|github_pat_[A-Za-z0-9_]{22,})"
        ),
        "critical",
        needles=(b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_", b"github_pat_"),
        requires=(b"_",),
    ),
    _Rule(
        "google-api-key",
        "Google API Key",
        re.compile(_START + r"AIza[0-9A-Za-z_\-]{35}" + _KEY_END),
        "critical",
        needles=(b"AIza",),
        requires=(b"z",),
    ),
    _Rule(
        "slack-token",
        "Slack API Token",
        re.compile(_START + r"(?:xox[a-z]|xapp-[0-9])-[0-9A-Za-z\-]{10,}"),
        "high",
        needles=(b"xox", b"xapp-"),
        requires=(b"-",),
    ),
    _Rule(
        "stripe-secret-key",
        "Stripe Secret Key",
        re.compile(_START + r"(?:[sr]k_live_[0-9a-zA-Z]{24,}|whsec_[0-9a-zA-Z+/=]{24,})"),
        "critical",
        needles=(b"sk_live_", b"rk_live_", b"whsec_"),
        requires=(b"_",),
    ),
    _Rule(
        "sendgrid-key",
        "SendGrid API Key",
        # A complete key can end in "-". Any other text ends before it.
        re.compile(
            _START
            + rf"SG\.(?:[0-9A-Za-z_\-]{{22}}\.[0-9A-Za-z_\-]{{43}}{_KEY_END}(?![_\-]{{0,3}}\.\w)"
            + r"|[0-9A-Za-z._\-]{22,1024}(?<![.\-]))"
        ),
        "high",
        needles=(b"SG.",),
        requires=(b"G",),
        long_values=True,
    ),
    _Rule(
        "service-token",
        "Token of Another Service",
        # GitLab, npm, PyPI, Hugging Face, DigitalOcean, Google OAuth, xAI, Groq.
        re.compile(
            _START
            + r"(?:glpat-[A-Za-z0-9_\-]{20,}|npm_[A-Za-z0-9]{36,}|pypi-AgE[A-Za-z0-9_\-]{50,}"
            r"|hf_[A-Za-z0-9]{30,}(?![A-Za-z0-9_\-])|(?<!-)hf_[A-Za-z0-9]{30,}|do[opr]_v1_[0-9a-f]{64}|GOCSPX-[A-Za-z0-9_\-]{28,}"
            r"|ya29\.[A-Za-z0-9_\-]{50,}|(?:xai-|gsk_)[A-Za-z0-9]{50,})"
        ),
        "critical",
        needles=(
            *(b"glpat-", b"npm_", b"pypi-AgE", b"hf_", b"doo_v1_", b"dop_v1_"),
            *(b"dor_v1_", b"GOCSPX-", b"ya29.", b"xai-", b"gsk_"),
        ),
        requires=(b"-_.",),
    ),
    _Rule(
        "jwt-token",
        "JSON Web Token",
        # Signed: header.payload.signature. Encrypted: five parts.
        re.compile(
            _START + r"(?<!-)"
            r"eyJ[A-Za-z0-9_\-]{10,}(?:\.eyJ[A-Za-z0-9_\-]{10,}(?:\.[A-Za-z0-9_\-]*)?"
            r"|(?:\.[A-Za-z0-9_\-]*){3}\.[A-Za-z0-9_\-]{10,})"
        ),
        "high",
        needles=(b"eyJ",),
        requires=(b"J", b"."),
    ),
    # Places where a secret stands
    _Rule(
        "http-auth-header",
        "HTTP Authorization Header",
        re.compile(
            rf"(?ai)authorization(?:{_QUOTE})?\]?\s*(?:=>|[=:,])(?:\s|\\{{1,7}}t){{0,16}}"
            # Also ["Bearer …"], and "value": "Bearer …" in a list of headers.
            rf"(?:{_QUOTE}value{_QUOTE}\s*:\s*)?\[?(?:[bfru]?{_QUOTE}|`)?"
            r"(?P<scheme>bearer|basic|token|apikey)(?:\s|\\{1,7}t){1,16}(?P<value>[a-z0-9._~+/\-]{8,}={0,2})"
        ),
        "high",
        needles=(b"authorization",),
        fold=True,
        requires=(b"=:,",),
        accept=_is_http_credential,
    ),
    _Rule(
        "url-password",
        "Password in a URL",
        # postgresql://user:password@host, also https:// and others.
        re.compile(
            r"://[^\s:/@'\"`<>\\\[]{0,128}:(?P<value>[^\s/'\"`<>\\]{3,256})"
            # Not `docker://image:tag@sha256:…`.
            r"@(?!sha[0-9]{3}:)(?=[a-zA-Z0-9\[.$%{\-])"
        ),
        "high",
        needles=(b"://",),
        requires=(b"@",),
        accept=_is_url_password,
    ),
    # Generic API key assignment patterns
    _Rule(
        "generic-api-key",
        "Generic API Key",
        re.compile(rf"(?ai)api[_-]?key{_IS}(?:{_QUOTE})?(?P<value>[0-9a-zA-Z_\-]{{20,}})"),
        "high",
        needles=(b"api_key", b"api-key", b"apikey"),
        fold=True,
        requires=(b"=:",),
        accept=_is_api_key,
    ),
    # Password / secret assignments in code
    _Rule(
        "password",
        "Password in Code",
        re.compile(
            r"(?ai)(?:password|passwd|passphrase|pwd|_pass)"
            # Also `--password value`, as on a command line.
            rf"(?:{_VALUE}|(?<=--password)\s{{1,8}}(?:{_QUOTE})?(?P<argument>[^\s'\"\\`]{{8,1024}}))"
        ),
        "high",
        needles=(b"password", b"passwd", b"passphrase", b"pwd", b"_pass"),
        fold=True,
        requires=(b"=:->",),
        accept=_is_secret_value,
        long_values=True,
    ),
    _Rule(
        "generic-secret",
        "Generic Secret Assignment",
        re.compile(rf"(?ai)secret(?:[_-]?key)?(?:_base)?{_VALUE}"),
        "high",
        needles=(b"secret",),
        fold=True,
        requires=(b"=:>",),
        accept=_is_secret_value,
        long_values=True,
    ),
    _Rule(
        "access-token",
        "Access / Bearer Token Assignment",
        re.compile(
            rf"(?ai)token(?:{_VALUE}"
            rf"|(?<=--token)\s{{1,8}}(?:{_QUOTE})?(?P<argument>[^\s'\"\\`]{{8,1024}}))"
        ),
        "high",
        needles=(b"token",),
        fold=True,
        requires=(b"=:->",),
        accept=_is_token_value,
        long_values=True,
    ),
    # PII patterns
    _Rule(
        "ssn",
        "Social Security Number",
        # Excludes invalid SSN ranges (000-xx-xxxx, 666-xx-xxxx, 9xx-xx-xxxx)
        re.compile(r"\b(?!000|666|9[0-9]{2})[0-9]{3}-(?!00)[0-9]{2}-(?!0000)[0-9]{4}\b"),
        "critical",
        digits=True,
        requires=(b"-",),
        personal=True,
    ),
    _Rule(
        "email",
        "Email Address",
        # Negative lookbehind prevents matching mid-word (e.g., variable names).
        # A name has at least one letter, digit or underscore. A diff marker or the letter
        # of a JSON escape is no name, so `+@pytest.fixture` and `\n@property.setter`
        # are no addresses. A domain from a pixel ratio to an image ending, as in
        # `@2x.png` or `@1.5x-dark.min.svg`, is an image name. With another ending, as in
        # `@2x.png.example.com`, it belongs to an address.
        # One or three dots after an address are punctuation only at the end of a sentence:
        # `jane@example.com.` is an address, but `tool@1.0.0-beta.rc.1`, `….rc.*`, `….rc..`
        # and `….rc.${BUILD}` are none. A text that starts with the name, such as
        # `"tool@1.0.0-beta.rc."` or `PREFIX=…`, is more often a prefix (group 1).
        re.compile(
            r"(?<![A-Za-z0-9_.\-])(?:(?<=([\"'`=^/]))|(?<![\"'`=^/]))(?!(?<=\\)(?:[nrtbf]|u[0-9A-Fa-f]{4})[.%+\-]{0,64}@)"
            r"(?=[.%+\-]{0,63}[A-Za-z0-9_])[A-Za-z0-9._%+\-]{1,64}@"
            r"(?!(?i:[0-9]{1,3}(?:\.[0-9]{1,3})?x[A-Za-z0-9.\-]{0,63}"
            r"\.(?:png|jpe?g|gif|webp|svg|avif|ico|bmp|tiff?|heic))(?![.\-]*[A-Za-z0-9]|[@+%]))"
            r"[A-Za-z0-9.\-]{1,253}\.[A-Za-z]{2,63}"
            r"(?:(?![A-Za-z0-9_.\-])"
            r"|(?=\.(?:\.\.)?(?(1)[ ]|(?:[\"'`]{1,3}[,;:}]"
            r"|[\"'`]{0,3}(?:\Z|[\s)\]>]|[^\x00-\x7F])))))"
        ),
        "medium",
        opt_in=True,
        personal=True,
    ),
    _Rule(
        "phone",
        "Phone Number",
        # Requires separators to reduce false positives on plain digit sequences
        re.compile(r"\b[0-9]{3}[-. ][0-9]{3}[-. ][0-9]{4}\b"),
        "low",
        digits=True,
        personal=True,
    ),
]
_PERSONAL_RULES = frozenset(rule.rule_id for rule in _RULES if rule.personal)

#: Keys with a fixed format. The other high-confidence rules often match an example value.
_FIXED_KEY_RULES = frozenset(
    {
        "anthropic-api-key",
        "aws-access-key",
        "aws-secret-key",
        "github-token",
        "google-api-key",
        "openai-api-key",
        "private-key-block",
        "sendgrid-key",
        "service-token",
        "slack-token",
        "stripe-secret-key",
    }
)
_KEY_RULES = [rule for rule in _RULES if rule.rule_id in _FIXED_KEY_RULES]
_BY_NAME_RULES = [rule for rule in _KEY_RULES if rule.by_name]
#: A name of a JSON field that can show a key.
_NAMES_A_KEY = re.compile(
    "(?ai)" + "|".join(needle.decode() for rule in _BY_NAME_RULES for needle in rule.needles)
)
#: Text that reads like a file name: words and numbers with "-" or "_" between them. The last
#: two forms are for ``GitLab``, ``OAuth2``, ``OpenAI`` and ``macOS``. Each word fits one form only, or
#: the time for a long name grows without a limit.
_WORD_IN_A_NAME = (
    r"(?:[A-Z]?[a-z]+|[A-Z]+|[a-z]*[0-9]+"
    r"|(?![A-Z][a-z]+(?![0-9A-Za-z]))(?:[A-Z]{1,2}[a-z]{2,15}){1,2}(?:AI|API|QL|SQL|[0-9]{1,2})?"
    r"|(?:i|mac)OS[0-9]{0,2})"
)
_NOT_WORDS = rf"(?!(?:{_WORD_IN_A_NAME}[_\-]+)*{_WORD_IN_A_NAME}?(?![0-9A-Za-z_\-]))"
#: The complete form of a key, for the rules that also find an ordinary name with the same
#: start: `SG.validation-messages.json`, `sk-admin-navigation-messages`, `xoxo-…`. The rules
#: find these too, but in ``block-keys`` mode and for a Pak they give only a warning.
_KEY_FORMS = {
    rule: re.compile(form)
    for rule, form in {
        "anthropic-api-key": rf"sk-ant-(?:[a-z]+[0-9]+-)?{_NOT_WORDS}[0-9A-Za-z_\-]{{20}}",
        "aws-secret-key": r"(?=.*[0-9])(?=.*[A-Z])(?=.*[a-z])",
        "github-token": (
            r"gh[pousr]_(?:[0-9A-Za-z]{36}|[0-9A-Za-z_]*eyJ[0-9A-Za-z_\-]{10,}\.)"
            r"|github_pat_[0-9A-Za-z]{22}_[0-9A-Za-z]{59}"
        ),
        "openai-api-key": (
            r"sk-or-v1-[0-9A-Za-z]{64}|sk-[0-9A-Za-z]{32}"
            rf"|sk-(?:proj|svcacct|admin|live)-{_NOT_WORDS}[0-9A-Za-z_\-]{{20}}"
        ),
        # The marks around it are not enough: a text about keys has them too.
        # In JSON text, "\\n" and "\\/" are part of a block.
        "private-key-block": r"(?:\\{0,7}[0-9A-Za-z+/=]){40}",
        # 69 characters in all.
        "sendgrid-key": r"SG\.[0-9A-Za-z_\-]{22}\.[0-9A-Za-z_\-]{43}(?![0-9A-Za-z_\-])",
        "service-token": rf"glpat-{_NOT_WORDS}|^(?!glpat-)",
        "slack-token": rf"(?:xox[a-eprs]|xapp-[0-9])-(?:[0-9]{{8,}}-|{_NOT_WORDS})",
    }.items()
}


#: The example values that AWS publishes. They are in very many texts and open nothing.
#: The first one is split, so that a secret scan of this file does not stop at it.
_AWS_EXAMPLES = ("AKIA" + "IOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
#: No file name is longer, and the look for words is slow in a longer text.
_LONGEST_NAME_LIKE_A_KEY = 255


def _is_fixed_key(rule_id: str, text: str, after: str = "") -> bool:
    """Whether *text*, which the rule found, is a complete key and not only its start.

    *after* is what follows it: an AWS example with one more character is no example.
    """
    if rule_id not in _FIXED_KEY_RULES:
        return False
    if text in _AWS_EXAMPLES and not (
        rule_id == "aws-secret-key" and re.match(r"[0-9A-Za-z/+=]", after)
    ):
        return False
    form = _KEY_FORMS.get(rule_id)
    if form is None:
        return True
    if len(text) > _LONGEST_NAME_LIKE_A_KEY and rule_id not in (
        "private-key-block",
        "sendgrid-key",
    ):
        return True
    return form.search(text) is not None


# Maps every ASCII digit to "0" and every other byte to "x".
_DIGIT_MAP = bytes(48 if 48 <= b <= 57 else 120 for b in range(256))


class _Haystack:
    """Byte views of a text, one byte per character, for literal searches.

    Characters outside Latin-1 (and lone surrogates) become ``?``, so a byte
    offset is the character offset in the text.
    """

    def __init__(self, text: str) -> None:
        self.raw = text.encode("latin-1", "replace")
        self._folded: Optional[bytes] = None
        self._digit_starts: Optional[List[int]] = None
        self._present: Dict[int, bool] = {}

    def has_any(self, chars: bytes) -> bool:
        """Whether the text holds any of these ASCII bytes (memchr per byte)."""
        for byte in chars:
            found = self._present.get(byte)
            if found is None:
                found = self._present[byte] = bytes((byte,)) in self.raw
            if found:
                return True
        return False

    @property
    def folded(self) -> bytes:
        if self._folded is None:
            self._folded = self.raw.lower()  # ASCII only, length preserved
        return self._folded

    @property
    def digit_starts(self) -> List[int]:
        """Offsets where a run of three or more ASCII digits starts."""
        if self._digit_starts is None and not self.has_any(b"0123456789"):
            self._digit_starts = []
        if self._digit_starts is None:
            mapped = self.raw.translate(_DIGIT_MAP)
            starts: List[int] = []
            pos = mapped.find(b"000")
            while pos >= 0:
                starts.append(pos)
                end = mapped.find(b"x", pos)
                if end < 0:
                    break
                pos = mapped.find(b"000", end)
            self._digit_starts = starts
        return self._digit_starts


def _candidate_starts(rule: _Rule, hay: _Haystack) -> List[int]:
    if not all(hay.has_any(chars) for chars in rule.requires):
        return []
    if rule.digits:
        return hay.digit_starts
    source = hay.folded if rule.fold else hay.raw
    found: List[int] = []
    for needle in rule.needles:
        pos = source.find(needle)
        while pos >= 0:
            found.append(pos)
            pos = source.find(needle, pos + 1)
    return sorted(set(found)) if len(rule.needles) > 1 else found


# The longest name of a rule with a second look, with quotes and spaces around it.
_LONGEST_NAME = 96


def _rule_matches(rule: _Rule, text: str, hay: _Haystack) -> Iterator["re.Match[str]"]:
    """Matches of a rule, left to right, as ``finditer`` gives.

    A value can end with the next name: ``token=a1;my_token = b2``. So a rule
    with a second look also tries a name at the end of its last match.
    """
    if not rule.digits and not rule.needles:
        # Email: a match starts before its "@"; the bounded pattern is linear.
        if "@" in text:
            yield from rule.pattern.finditer(text)
        return
    end = -1
    for start in _candidate_starts(rule, hay):
        if start < end - (0 if rule.accept is None else _LONGEST_NAME):
            continue
        match = rule.pattern.match(text, start)
        if match is None or match.end() <= end:
            continue
        if rule.accept is None or rule.accept(match):
            yield match
            end = max(match.end(), _span(rule, match)[1], start + 1)


def _span(rule: _Rule, match: "re.Match[str]") -> Tuple[int, int]:
    """The part of a match that is the finding: its last named group, or all of it."""
    start, end = match.span(match.lastgroup or 0)
    if rule.long_values and (match.lastgroup == "value" or end - start >= 256):
        for _ in range(_MAX_RESTS):
            rest = _REST.match(match.string, end)
            if rest is None:
                break
            end = rest.end()
    return start, end


# ---------------------------------------------------------------------------
# Warning de-duplication
# ---------------------------------------------------------------------------

_WARN_INTERVAL_SECONDS = 60.0
_WARN_KEYS_MAX = 64
_warn_lock = threading.Lock()
# (action and hint, rule ids) -> [time last logged, warnings suppressed since]
_warn_state: OrderedDict[Tuple[str, Tuple[str, ...]], List[float]] = OrderedDict()


def _warn_findings(
    log: logging.Logger,
    findings: List[DLPMatch],
    *,
    action: str = "detected in outbound request",
    hint: str = "",
    now: Optional[float] = None,
) -> bool:
    """Log one warning per distinct set of rules per minute; count the rest.

    The warning names each rule once with its count, never the matched text.
    Returns True when a warning was logged.
    """
    if not findings:
        return False
    counts: Dict[str, int] = {}
    for finding in findings:
        counts[finding.rule_id] = counts.get(finding.rule_id, 0) + 1
    key = (action + hint, tuple(sorted(counts)))
    moment = time.monotonic() if now is None else now
    with _warn_lock:
        state = _warn_state.get(key)
        if state is not None and 0 <= moment - state[0] < _WARN_INTERVAL_SECONDS:
            state[1] += 1
            return False
        suppressed = int(state[1]) if state is not None else 0
        _warn_state[key] = [moment, 0]
        _warn_state.move_to_end(key)
        while len(_warn_state) > _WARN_KEYS_MAX:
            _warn_state.popitem(last=False)
    summary = ", ".join(
        rule_id if count == 1 else f"{rule_id} x{count}"
        for rule_id, count in sorted(counts.items())
    )
    log.warning(
        "tokenpak.dlp: %d secret(s) %s: %s%s%s",
        len(findings),
        action,
        summary,
        f" ({suppressed} similar warning(s) suppressed in the last minute)" if suppressed else "",
        hint,
    )
    return True


def _key_refusal(refused: List[DLPMatch]) -> str:
    """The answer to a request that ``block-keys`` refuses, without the key."""
    rules = ", ".join(sorted({finding.rule_id for finding in refused}))
    return (
        f"Request blocked by DLP scanner: it holds a key ({rules}). Nothing was sent. The text "
        "stays in the conversation, so each request is refused as long as it is there. Remove the key "
        "(rewind or edit the message) or start a new conversation. Or choose another mode: "
        "TOKENPAK_DLP_MODE=redact replaces secrets where the route permits it, and "
        "TOKENPAK_DLP_MODE=warn sends them. Set the variable for the proxy and restart it, or "
        "use the setting security.dlp_mode."
    )


#: Added to the warning when ``block-keys`` permits a request with other findings. A guard
#: or a later scan can still stop it.
_NOT_REFUSED = (
    " (permitted: TOKENPAK_DLP_MODE=block-keys refuses only complete provider keys and private"
    " keys; block refuses these findings too)"
)


# ---------------------------------------------------------------------------
# DLPScanner
# ---------------------------------------------------------------------------


# How often a request is redacted at most, see ``DLPScanner._redact_and_check``.
_MAX_REDACTIONS = 3
# A block that the provider signed: its fields, the last one with the signature or the
# encrypted text. A change of one of them makes the provider refuse the request.
_SIGNED_BLOCKS = {"thinking": ("thinking", "signature"), "redacted_thinking": ("data",)}
# What the provider needs to sign in to an MCP server for the user.
_MCP_SERVER_LISTS = ("mcp_servers", "tools")
_MCP_SERVER_FIELDS = frozenset({"authorization_token", "authorization", "headers"})


def _mcp_sign_ins(parsed: Any) -> Iterator[Tuple[str, int, str]]:
    """The fields of a request with which the provider signs in to an MCP server.

    Each as its path: the list, the number of the server in it, and the field. Only a server
    directly in one of the lists of the request counts, not the same name elsewhere.
    ``redact`` leaves these fields alone, and ``block-keys`` permits a key in them.
    """
    for place in _MCP_SERVER_LISTS if isinstance(parsed, dict) else ():
        entries = parsed.get(place)
        for number, server in enumerate(entries if isinstance(entries, list) else ()):
            if isinstance(server, dict) and server.get("type") in ("url", "mcp"):
                for name in sorted(_MCP_SERVER_FIELDS.intersection(server)):
                    yield place, number, name


_JSON_BETWEEN = re.compile(r"[ \t\n\r,:]*")


def _json_spans(text: str, start: int) -> Iterator[Tuple[Any, int, int]]:
    """The name or number, the start and the end of each value in the object or list
    at *start* of the valid JSON *text*. Nothing for another value."""
    if text[start] not in "{[":
        return
    decode = json.JSONDecoder().raw_decode
    pos = _JSON_BETWEEN.match(text, start + 1).end()  # type: ignore[union-attr]
    for number in itertools.count():
        if text[pos] in "}]":
            return
        name: Any = number
        if text[start] == "{":
            name, pos = decode(text, pos)
            pos = _JSON_BETWEEN.match(text, pos).end()  # type: ignore[union-attr]
        end = decode(text, pos)[1]
        yield name, pos, end
        pos = _JSON_BETWEEN.match(text, end).end()  # type: ignore[union-attr]


def _cut_mcp_sign_ins(text: str) -> Tuple[str, List[Tuple[str, str]]]:
    """The request *text* with ``""`` for each MCP sign-in, and the name and text of each.

    All else stays as the client wrote it, so a scan finds the same there as before.
    Raises :class:`ValueError` for a text that is not one valid JSON value.
    """
    sign_ins = set(_mcp_sign_ins(_strict_json(text)))
    parts: List[str] = []
    cut: List[Tuple[str, str]] = []
    done = 0
    root = _JSON_BETWEEN.match(text).end()  # type: ignore[union-attr]
    for place, list_start, _ in _json_spans(text, root) if sign_ins else ():
        if place not in _MCP_SERVER_LISTS:
            continue
        for number, server_start, _ in _json_spans(text, list_start):
            for name, start, end in _json_spans(text, server_start):
                if (place, number, name) in sign_ins:
                    parts += text[done:start], '""'
                    cut.append((f"{place}[].{name}", text[start:end]))
                    done = end
    return "".join([*parts, text[done:]]), cut


def _refuse_json_constant(name: str) -> Any:
    """Refuse ``NaN`` and ``Infinity``, which ``json.dumps`` cannot write as JSON."""
    raise ValueError(f"non-standard JSON constant {name}")


def _finite_json_float(token: str) -> float:
    """Parse a JSON float, refusing one that overflows to infinity (``1e400``)."""
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"JSON number {token[:32]!r} is out of range")
    return value


def _unique_json_object(pairs: List[Any]) -> Dict[str, Any]:
    """Build a JSON object, refusing a repeated key that re-serializing would drop."""
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("repeated JSON object key")
        result[key] = value
    return result


def _strict_json(text: str, objects: Callable[[List[Any]], Any] = _unique_json_object) -> Any:
    """The JSON *text*, or :class:`ValueError` if writing it again would change it."""
    return json.loads(
        text,
        parse_constant=_refuse_json_constant,
        parse_float=_finite_json_float,
        object_pairs_hook=objects,
    )


class _JsonPairs(List[Any]):
    """The names and values of a JSON object, also those of a repeated name."""


def _unique_json_pairs(pairs: List[Any]) -> _JsonPairs:
    _unique_json_object(pairs)
    return _JsonPairs(pairs)


#: An escape in a JSON text, the rest up to the next one or the end of its string, and the
#: colon after that end. The strings of a JSON text without errors are read in step.
_JSON_ESCAPE = re.compile(r'(?s)\\.[^"\\]*(?:"[ \t\n\r]*(:)?)?')
#: The name of a JSON field without an escape. A scan of the JSON text reads it as it is.
_PLAIN_NAME = re.compile(r'"([^"\\]*)"[ \t\n\r]*:')


def _fields(value: Any) -> Dict[str, Any]:
    """The fields of a JSON object, or ``{}`` for another value. A repeated name is not in it:
    nobody knows which one of the two a reader takes."""
    if not isinstance(value, _JsonPairs):
        return value if isinstance(value, dict) else {}
    fields = dict(value)
    if len(fields) < len(value):
        seen = Counter(name for name, _ in value)
        fields = {name: entry for name, entry in fields.items() if seen[name] == 1}
    return fields


def _entries(value: Any) -> List[Any]:
    """The entries of a JSON list. ``[]`` for another value."""
    return value if isinstance(value, list) and not isinstance(value, _JsonPairs) else []


def _kept_fields(parsed: Any) -> Dict[int, Set[str]]:
    """The fields of a request that the provider needs as they are, by the ``id`` of the
    object they are in: signed thinking, encrypted content and the sign-in to an MCP server.

    They count only where a provider puts them. The input or the result of a tool, or the
    metadata of a request, can have the same names, and a secret there is like any other.
    """
    kept: Dict[int, Set[str]] = {}
    request = _fields(parsed)
    for place in _MCP_SERVER_LISTS:
        for server in _entries(request.get(place)):
            if _fields(server).get("type") in ("url", "mcp"):
                kept[id(server)] = set(_MCP_SERVER_FIELDS)
    opaque: List[Any] = []
    for item in _entries(request.get("input")):  # The reasoning of OpenAI, and its summary.
        opaque += [item, *_entries(_fields(item).get("content"))]
    batch = [_fields(entry).get("params") for entry in _entries(request.get("requests"))]
    for part in (request, *batch):
        for message in map(_fields, _entries(_fields(part).get("messages"))):
            if message.get("role") != "assistant":
                continue
            for block in _entries(message.get("content")):
                fields = _fields(block)
                kind = str(fields.get("type"))
                signed = [fields.get(name) for name in _SIGNED_BLOCKS.get(kind, ())]
                if signed and signed[-1] and all(isinstance(value, str) for value in signed):
                    kept[id(block)] = set(_SIGNED_BLOCKS[kind])
                opaque.append(block)
                if kind.endswith("_tool_result") and kind != "mcp_tool_result":
                    # The answer of a tool of the provider, such as its web search.
                    answer = fields.get("content")
                    opaque += [answer, *_entries(answer)]
    for value in opaque:
        if isinstance(_fields(value).get("encrypted_content"), str):
            kept.setdefault(id(value), set()).add("encrypted_content")
    return kept


def _json_names(text: str) -> Optional[List[str]]:
    """Each name of a field in the JSON request *text*, also a repeated one. ``None`` if the
    text is not JSON: then nobody can tell a name from a value."""
    try:
        parsed = json.loads(text, object_pairs_hook=_JsonPairs)
    except (ValueError, RecursionError):
        return None
    return list(_request_texts(parsed, names=True))


def _request_texts(parsed: Any, *, names: bool) -> Iterator[str]:
    """Each name in a JSON request, or else each text, but not in the :func:`_kept_fields`."""
    kept = _kept_fields(parsed)
    stack: List[Any] = [parsed]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if not names:
                yield node
        elif isinstance(node, _JsonPairs):
            keep = kept.get(id(node), ())
            for name, value in node:
                if names:
                    yield name
                if name not in keep:
                    stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)


def _counts_in_a_name(finding: DLPMatch) -> bool:
    """Whether a finding inside the name of a JSON field refuses a request: only a complete
    key or another secret.

    ``redact`` does not change a name, so it can only refuse. But the names of a client are
    often paths. A version in one, such as ``python@3.12`` before ``.rb``, reads as an
    address, and some file names read as the start of a key.
    """
    if finding.rule_id in _FIXED_KEY_RULES:
        return finding._is_key
    return finding.rule_id not in _PERSONAL_RULES


#: A string in a JSON text without errors, and the colon after it if it is a name.
_JSON_STRING = re.compile(r'(?s)"[^"\\]*(?:\\.[^"\\]*)*"(?:[ \t\n\r]*(:))?')


def _in_a_name(text: str, spans: Iterable[Tuple[int, int]]) -> List[bool]:
    """For each of the *spans* of the JSON *text*, whether it is inside the name of a field.

    The spans of one rule are in order. So this goes forward through both lists, and back
    only at the start of the next rule.
    """
    names = [found.span() for found in _JSON_STRING.finditer(text) if found[1]]
    inside: List[bool] = []
    number = 0
    for start, end in spans:
        while number and names[number - 1][1] > start:
            number -= 1
        while number < len(names) and names[number][1] <= start:
            number += 1
        inside.append(number < len(names) and names[number][0] <= start and end <= names[number][1])
    return inside


def _redact_by_name(name: str, value: str) -> str:
    """The *value* of a JSON field without a complete key that only the *name* shows."""
    before = f'{json.encoder.encode_basestring(name)}: "'
    text = before + value
    for rule in _BY_NAME_RULES:
        for match in _rule_matches(rule, text, _Haystack(text)):
            start, end = _span(rule, match)
            if start == len(before) and _is_fixed_key(rule.rule_id, text[start:end], text[end:]):
                return f"[REDACTED:{rule.rule_id}]{text[end:]}"
    return value


class DLPScanner:
    """Secret and PII scanner using gitleaks-derived regex patterns.

    Parameters
    ----------
    mode : str, optional
        ``block-keys`` (default), ``block``, ``redact``, or ``warn``.
        Falls back to ``TOKENPAK_DLP_MODE`` env var, then ``block-keys``.
        Unknown or empty mode values raise :class:`InvalidDLPModeError`
        (subclass of :class:`ValueError`) fail-closed.
    pii_email : bool, optional
        Include the ``email`` rule. Falls back to ``TOKENPAK_DLP_PII_EMAIL``
        (``1``/``true``/``yes``/``on`` or ``0``/``false``/``no``/``off``),
        then on in ``redact`` mode and off otherwise.
    """

    def __init__(self, mode: Optional[str] = None, *, pii_email: Optional[bool] = None) -> None:
        self.mode: str = resolve_dlp_mode(mode)
        if pii_email is None:
            raw = os.environ.get("TOKENPAK_DLP_PII_EMAIL", "").strip().lower()
            if raw in ("1", "true", "yes", "on"):
                pii_email = True
            elif raw in ("0", "false", "no", "off"):
                pii_email = False
            else:
                pii_email = self.mode == "redact"
        self.pii_email: bool = bool(pii_email)
        # Texts without a finding. The scans of one request can share the set.
        self._clean: Optional[Set[str]] = None
        # In a request, a key that only the name of its field shows is replaced. An export
        # with one is refused.
        self._is_request = False
        self._rules: List[_Rule] = [
            rule
            for rule in _RULES
            if not rule.opt_in or (rule.rule_id == "email" and self.pii_email)
        ]

    def _matches(self, text: str) -> Iterator[Tuple[_Rule, "re.Match[str]"]]:
        hay = _Haystack(text)
        for rule in self._rules:
            for match in _rule_matches(rule, text, hay):
                yield rule, match

    def scan(self, text: str) -> List[DLPMatch]:
        """Scan *text* for secrets and PII.

        Returns a list of :class:`DLPMatch` objects (empty if clean).
        Does not modify *text* regardless of the scanner mode.
        """
        found: List[DLPMatch] = []
        for rule, match in self._matches(text):
            start, end = _span(rule, match)
            found.append(
                DLPMatch(
                    rule_id=rule.rule_id,
                    description=rule.description,
                    match_text=text[start:end],
                    start=start,
                    end=end,
                    severity=rule.severity,
                    _is_key=_is_fixed_key(rule.rule_id, text[start:end], text[end : end + 1]),
                )
            )
        return found

    def _scan_members(self, text: str) -> List[DLPMatch]:
        """The findings in the names and values of the JSON *text* together. Inside a name,
        only those that count there."""
        found = self.scan(text)
        if all(map(_counts_in_a_name, found)):
            return found
        inside = _in_a_name(text, ((f.start, f.end) for f in found))
        return [f for f, skip in zip(found, inside) if not skip or _counts_in_a_name(f)]

    def scan_request_text(self, text: str, *, _redacted: bool = False) -> List[DLPMatch]:
        """Scan raw *text* and decoded JSON names and string values without mutating *text*.

        Catches secrets encoded with JSON Unicode escapes (e.g. ``\\u0041KIA...``),
        including values hidden under earlier duplicate JSON object keys, while
        preserving byte-exact wire payloads and skipping what the provider needs
        (:func:`_kept_fields`) just like :meth:`_redact_request_text`.

        A name can also say that the text next to it is a secret. So if a name has an escape,
        the names and texts of all objects are scanned together once more, without escapes.
        Inside such a name, only a secret counts (:func:`_counts_in_a_name`), and in a
        *_redacted* JSON text the same is true for each name.
        """
        findings = self._scan_members(text) if _redacted else self.scan(text)
        if "\\" not in text:
            # No backslash escapes are present; return the base raw-text scan
            # without a duplicate JSON parse.
            return findings
        try:
            parsed = json.loads(text, object_pairs_hook=_JsonPairs)
        except (ValueError, RecursionError):
            return findings
        if not isinstance(parsed, list):
            return findings
        seen = {(f.rule_id, f.match_text, f._is_key) for f in findings}
        kept = _kept_fields(parsed)
        escaped = ":" in _JSON_ESCAPE.findall(text)
        plain = set(_PLAIN_NAME.findall(text)) if escaped else set()
        quoted = json.encoder.encode_basestring
        names: List[str] = []
        members: List[str] = []
        parts: List[str] = []
        stack: List[Any] = [parsed]
        while stack:
            node = stack.pop()
            if isinstance(node, _JsonPairs):
                keep = kept.get(id(node), ())
                values = [v for k, v in node if k not in keep]
                if escaped:
                    names += (k for k, _ in node if k not in plain)
                    for k, v in node:
                        is_text = isinstance(v, str) and k not in keep
                        members.append(f"{quoted(k)}: {quoted(v) if is_text else 0}")
                    members.append("")
            else:
                values = list(node)
            for value in values:
                if isinstance(value, str):
                    parts.append(value)
                elif isinstance(value, list):
                    stack.append(value)
        clean = set() if self._clean is None else self._clean
        more = self._scan_names(names)
        for part in parts:
            if part in clean:
                continue
            matches = self.scan(part)
            if not matches:
                clean.add(part)
            more += matches
        if escaped:
            more += self._scan_members(",\n".join(members))
        for match in more:
            sig = (match.rule_id, match.match_text, match._is_key)
            if sig not in seen:
                seen.add(sig)
                findings.append(match)
        return findings

    def _refusals(self, text: str, findings: List[DLPMatch]) -> Tuple[List[DLPMatch], str]:
        """The *findings* of the request *text* for which the mode refuses it, when it does
        not redact, and what ``block-keys`` adds to the warning of a request that it permits.
        """
        if self.mode != "block-keys":
            return ([] if self.mode == "warn" else findings), ""
        return self._refused_keys(text, findings)

    def _refused_keys(self, text: str, findings: List[DLPMatch]) -> Tuple[List[DLPMatch], str]:
        """:meth:`_refusals` of ``block-keys``."""
        keys = [finding for finding in findings if finding._is_key]
        hint = _NOT_REFUSED
        if not keys:
            return [], hint
        try:
            rest, sign_ins = _cut_mcp_sign_ins(text)
        except (ValueError, RecursionError):
            return keys, ""
        if sign_ins:  # A key in another place is still in the rest.
            keys = [finding for finding in self.scan_request_text(rest) if finding._is_key]
        fields = {
            name
            for name, value in sign_ins
            if any(finding._is_key for finding in self.scan_request_text(f"[{value}]"))
        }
        if fields:
            hint += f" (a key in {', '.join(sorted(fields))} is permitted for the sign-in there)"
        return keys, hint

    def redact(self, text: str) -> str:
        """Return a copy of *text* with all secrets replaced by
        ``[REDACTED:<rule_id>]`` placeholders.

        Overlapping spans are handled by keeping the first match (lowest
        start offset). Replacement is applied end-to-start to preserve
        character offsets.
        """
        return self._redact(text, names_stay=False)

    def _redact(self, text: str, *, names_stay: bool) -> str:
        """:meth:`redact`. With *names_stay*, for JSON text, but not inside the name of a field."""
        # Sorted by start only: on a tie the earlier rule's placeholder wins.
        spans = sorted(
            ((*_span(rule, m), f"[REDACTED:{rule.rule_id}]") for rule, m in self._matches(text)),
            key=lambda span: span[0],
        )
        if spans and names_stay:
            inside = _in_a_name(text, (span[:2] for span in spans))
            spans = [span for span, skip in zip(spans, inside) if not skip]
        if not spans:
            return text

        merged: List[Tuple[int, int, str]] = []
        for start, end, replacement in spans:
            if merged and start < merged[-1][1]:
                # Overlapping — keep the first placeholder, extend its coverage
                prev_start, prev_end, prev_repl = merged[-1]
                if end > prev_end:
                    merged[-1] = (prev_start, end, prev_repl)
            else:
                merged.append((start, end, replacement))

        parts: List[str] = []
        cursor = 0
        for start, end, replacement in merged:
            parts.append(text[cursor:start])
            parts.append(replacement)
            cursor = end
        parts.append(text[cursor:])
        return "".join(parts)

    def _redact_request_text(self, text: str) -> str:
        """Redact a request body, keeping it valid JSON when it is JSON.

        A JSON object or array is parsed and each string value is redacted on
        its own, so a placeholder never replaces JSON syntax. Only for a key that
        the name of its field shows, a request reads the name too. What the
        provider needs as it is (:func:`_kept_fields`) stays: it checks the
        ``signature`` of a thinking block against its text. Object keys,
        numbers and literals are kept. The result is re-serialized only when something was
        redacted. Text that is not a JSON object or array, and JSON that
        re-serializing would change beyond the redaction (``NaN``,
        ``Infinity``, a number too large for a float, a repeated key), is
        redacted as text.
        """
        try:
            parsed = _strict_json(text)
        except (ValueError, RecursionError):
            return self.redact(text)
        if not isinstance(parsed, (dict, list)):
            return self.redact(text)
        kept = _kept_fields(parsed)
        clean = () if self._clean is None else self._clean
        changed = False
        stack: List[Any] = [parsed]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                keep = kept.get(id(node), ())
                items = [(k, v) for k, v in node.items() if k not in keep]
            else:
                items = list(enumerate(node))
            for key, value in items:
                if isinstance(value, str):
                    redacted = value
                    if self._is_request and isinstance(key, str) and _NAMES_A_KEY.search(key):
                        redacted = _redact_by_name(key, value)
                    if redacted not in clean:
                        redacted = self.redact(redacted)
                    if redacted != value:
                        node[key] = redacted
                        changed = True
                    elif self._clean is not None:
                        self._clean.add(value)
                elif isinstance(value, (dict, list)):
                    stack.append(value)
        if not changed:
            return text
        try:
            out = json.dumps(parsed, ensure_ascii=False, allow_nan=False)
            out.encode("utf-8")
        except UnicodeEncodeError:
            # A lone surrogate (a JSON escape such as \ud800 in the request)
            # cannot be written as UTF-8; keep it as its escape.
            out = json.dumps(parsed, ensure_ascii=True, allow_nan=False)
        return out

    def _redact_and_check(self, text: str) -> Tuple[str, List[DLPMatch]]:
        """The redacted request *text*, and what is still in it, for which it must not go out.

        The names of the fields are read first, and stay as they are. A secret in one refuses
        the text (:func:`_counts_in_a_name`). If nobody can tell the names from the values,
        each finding does.

        What stands next to a placeholder can read as a secret of its own, so the result is
        redacted again, a few times at most. The last look is the one of ``block-keys``.
        """
        if self._clean is None:
            self._clean = set()
        self._is_request = True
        given, names = text, _json_names(text)
        names_now = names
        left = self.scan(text) if names is None else self._scan_names(names)
        if left or names is None:
            return text, left
        for _ in range(_MAX_REDACTIONS):
            before, text = text, self._redact_request_text(text)
            if text != before:
                names_now = _json_names(text)
                if names_now is not None and names_now != names:
                    # JSON that was redacted as text, also an address in a name.
                    text = self._redact(before, names_stay=True)
                    names_now = _json_names(text)
            left = self._left_in_request_text(text)
            if not left or text == before:
                break
        if not left and names_now != names:
            left = self.scan(given)  # A finding went over the end of a value into a name.
        return text, left or self._keys_left(text)

    def _keys_left(self, text: str) -> List[DLPMatch]:
        """The complete keys for which ``block-keys`` refuses the request *text*.

        It reads the text as a whole, also what ``redact`` keeps for the provider: a signed
        thinking block with a key cannot change, so it cannot go out.
        """
        scanner = DLPScanner("block-keys", pii_email=False)
        scanner._rules = _KEY_RULES
        scanner._clean = set(self._clean or ())
        return scanner._refused_keys(text, scanner.scan_request_text(text))[0]

    def _scan_names(self, names: List[str]) -> List[DLPMatch]:
        """The findings in the names of the fields that count there, each name read alone."""
        clean = set() if self._clean is None else self._clean
        left: List[DLPMatch] = []
        for name in dict.fromkeys(names):
            if name not in clean:
                found = self.scan(name)
                left += filter(_counts_in_a_name, found)
                if not found:  # Else the same text can be a value, where each finding counts.
                    clean.add(name)
        return left

    def _left_in_request_text(self, text: str) -> List[DLPMatch]:
        """What ``redact`` promises to replace and is still in *text*, which
        :meth:`_redact_request_text` returned: next to a placeholder, or behind an escape in
        JSON that was redacted as text.

        Like the redaction, it reads each value alone. It does not read again a value that
        the redaction noted in ``_clean``. The names were read before.
        """
        as_text = False
        parsed: Any = None
        try:
            parsed = _strict_json(text, _unique_json_pairs)
            as_text = not isinstance(parsed, list)
        except (ValueError, RecursionError):
            as_text = True
            with suppress(ValueError, RecursionError):
                parsed = json.loads(text, object_pairs_hook=_JsonPairs)
        clean = self._clean or ()
        parts = dict.fromkeys(_request_texts(parsed, names=False))
        left = [match for part in parts if part not in clean for match in self.scan(part)]
        if as_text and text not in clean:
            left += self.scan(text) if parsed is None else self._scan_members(text)
        return left

    def high_confidence_findings(self, text: str) -> List[DLPMatch]:
        """Return findings whose severity is in :data:`HIGH_CONFIDENCE_SEVERITIES`."""
        return [f for f in self.scan(text) if f.severity in HIGH_CONFIDENCE_SEVERITIES]

    def block_check(self, text: str) -> bool:
        """Return ``True`` if *text* is clean (no secrets), ``False`` otherwise.

        Call this in block mode to determine whether to reject the request. Every
        finding counts, in each mode: ``block-keys`` refuses for keys alone.
        """
        return next(self._matches(text), None) is None

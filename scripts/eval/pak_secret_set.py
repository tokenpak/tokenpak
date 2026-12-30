#!/usr/bin/env python3
"""How often would a shared Pak be refused for a harmless text, or pass with a secret?

``pak create`` and ``pak export`` refuse a complete key and only warn of a password or a
token. This script measures a rule that would also refuse a password or a token that looks
random. The rule failed its gate, so TokenPak does not use it: see
``docs/pak-secret-check.md``. The rule, its numbers, this set and the gate were fixed before
the first measurement:

* The rule looks only at a finding of the existing rules ``http-auth-header``, ``password``,
  ``generic-secret`` and ``access-token``. All other findings stay as they were.
* The value has at least 20 characters and no space, a letter and a digit, no part of a
  mask, a template or an example word, and at least 3.0 bits of entropy per character.
* Its parts between ``-_./:\\`` that are one word, one number or shorter than 5 characters
  do not count. At least 16 characters must be left. There, a run of one kind (a word, a
  number, one symbol) has at most 4.0 characters on average, and fewer than half of the
  characters continue a sequence such as ``1234``, ``abcd`` or ``a1b2c3``.
* Gate: of the harmless texts in which the existing rules already see such a pattern, at
  most 5% may be refused. It must hold for the real files alone, and for the real files
  and the generated texts together. The generated part alone is reported and is no gate:
  its mix of kinds was chosen by hand, so it shows which kind fails, not how often.

A text is one file or one generated snippet. The generated values come from a seed and are
put together at run time. The report has only counts, rule names, file names and case
numbers, never a value.

    python scripts/eval/pak_secret_set.py
    python scripts/eval/pak_secret_set.py --files DIR --files OTHER_DIR --show-refused
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import random
import re
import string
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

SEED = 20261229
PER_CASE = 4
GATE = 0.05
#: The default of ``pak create --max-bytes``.
MAX_BYTES = 2_000_000
#: The names that these rules look for. The report counts the texts with one of them, with or
#: without a value. The gate does not use this count.
NAMES = re.compile(r"(?i)password|passwd|passphrase|pwd|_pass|secret|token|authorization")
RULES = frozenset({"http-auth-header", "password", "generic-secret", "access-token"})
#: Files of the change that this script measures, and of nothing else.
OWN_FILES = frozenset(
    {
        "scripts/eval/pak_secret_set.py",
        "tests/eval/test_pak_secret_set.py",
        "docs/pak-secret-check.md",
    }
)


class Case(NamedTuple):
    kind: str
    place: str
    text: str


# ---------------------------------------------------------------------------
# (a) Secrets
# ---------------------------------------------------------------------------

_ALNUM = string.ascii_letters + string.digits
_WORDS = (
    "account user password reset token secret access service client session config storage "
    "message button label title error handler provider database cluster region request "
    "response manager factory builder settings profile payment invoice calendar network"
).split()


def _pick(rng: random.Random, alphabet: str, size: int) -> str:
    return "".join(rng.choice(alphabet) for _ in range(size))


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _jwt(rng: random.Random, claims: dict[str, object]) -> str:
    parts = [{"alg": "HS256", "typ": "JWT"}, claims]
    head = ".".join(_b64url(json.dumps(p, separators=(",", ":")).encode()) for p in parts)
    return f"{head}.{_b64url(rng.randbytes(32))}"


def _uuid(rng: random.Random) -> str:
    raw = rng.randbytes(16).hex()
    return "-".join((raw[:8], raw[8:12], raw[12:16], raw[16:20], raw[20:]))


SECRET_VALUES: dict[str, Callable[[random.Random], str]] = {
    "letters and digits, 20": lambda r: _pick(r, _ALNUM, 20),
    "letters and digits, 40": lambda r: _pick(r, _ALNUM, 40),
    "small letters and digits, 24": lambda r: _pick(r, string.ascii_lowercase + string.digits, 24),
    "with symbols, 24": lambda r: _pick(r, _ALNUM + "!#%*+-.:=?@^_~", 24),
    "base32, 32": lambda r: base64.b32encode(r.randbytes(20)).decode(),
    "base64, 44": lambda r: base64.b64encode(r.randbytes(32)).decode(),
    "base64 for URLs, 43": lambda r: _b64url(r.randbytes(32)),
    "hex, 32": lambda r: r.randbytes(16).hex(),
    "hex, 64": lambda r: r.randbytes(32).hex(),
    "JWT": lambda r: _jwt(r, {"sub": _uuid(r), "exp": r.randrange(10**9, 2 * 10**9)}),
    "with a prefix": lambda r: f"acme_prod_{_pick(r, _ALNUM, 32)}",
    "UUID": _uuid,
}
#: ``{}`` is the place of the value. The last group has no name of the rule before the value,
#: or none that the existing rules read. It is in the set to show what stays open.
SECRET_PLACES = {
    "HTTP header": "GET /v1/items HTTP/1.1\nAuthorization: Bearer {}\nAccept: */*\n",
    "curl": 'curl -H "Authorization: Bearer {}" https://api.acme.test/v1\n',
    "header in Python": 'headers = {{"Authorization": "Bearer {}", "Accept": "*/*"}}\n',
    ".env password": "DB_HOST=db\nDB_PASSWORD={}\nDB_PORT=5432\n",
    ".env token": "DEBUG=0\nDEPLOY_TOKEN={}\n",
    ".env secret in quotes": 'SESSION_SECRET="{}"\nDEBUG=0\n',
    "shell": "export ACCESS_TOKEN='{}'\nmake deploy\n",
    "command line": "tool login --user ci --password {} --yes\n",
    "YAML": "database:\n  user: app\n  password: {}\n  port: 5432\n",
    "YAML list": "env:\n  - name: CLIENT_SECRET\n    value: {}\n",
    "JSON": '{{"client_id": "web", "client_secret": "{}"}}\n',
    "JSON token": '{{\n  "access_token": "{}",\n  "expires_in": 3600\n}}\n',
    "TOML": '[auth]\nrefresh_token = "{}"\n',
    "Python": 'def connect():\n    password = "{}"\n    return open_db(password)\n',
    "JavaScript": "const config = {{ authToken: '{}', retries: 3 }};\n",
    "XML": "<server><password>{}</password></server>\n",
    "URL parameter": "https://api.acme.test/v1/items?access_token={}&page=2\n",
    "open: password in a URL": "postgresql://app:{}@db.acme.test:5432/main\n",
    "open: api_key": 'api_key = "{}"\n',
    "open: argument of a call": 'builder.withPassword("{}").build();\n',
    "open: no name": "Use this one until Friday: {}\n",
}


def secrets(seed: int = SEED, per_case: int = PER_CASE) -> list[Case]:
    rng = random.Random(seed)
    return [
        Case(kind, place, form.format(make(rng)))
        for kind, make in SECRET_VALUES.items()
        for place, form in SECRET_PLACES.items()
        for _ in range(per_case)
    ]


# ---------------------------------------------------------------------------
# (b) Harmless texts, each with one of the names
# ---------------------------------------------------------------------------


def _camel(rng: random.Random, words: int) -> str:
    return "".join(rng.choice(_WORDS).title() for _ in range(words))


def _joined(rng: random.Random, words: int, by: str) -> str:
    return by.join(rng.choice(_WORDS) for _ in range(words))


def _lorem(rng: random.Random) -> str:
    return base64.b64encode(f"{_joined(rng, 6, ' ')}. id={rng.randrange(999)}".encode()).decode()


def _example_jwt(rng: random.Random) -> str:
    name = rng.choice(("John Doe", "Jane Doe", "Joe", "Alice"))
    return _jwt(rng, {"sub": "1234567890", "name": name, "iat": 1516239022})


HARMLESS: dict[str, tuple[Callable[[random.Random], str], tuple[str, ...]]] = {
    "git hash": (
        lambda r: r.randbytes(20).hex(),
        (
            "Fixed: the password reset ({}).\n",
            "commit {}\n\n    Rotate the client secret\n",
            "- uses: acme/create-token@{}\n",
            '"token_parser": {{"rev": "{}"}}\n',
            "secret-scan:\n  rev: {}\n",
        ),
    ),
    "UUID": (
        _uuid,
        (
            '{{"ClientRequestToken": "{}"}}\n',
            '{{"password_policy_id": "{}"}}\n',
            "request_token={}\n",
            "secretId: {}\n",
            "ClientToken: {}\n",
        ),
    ),
    "checksum": (
        lambda r: r.randbytes(32).hex(),
        (
            "{}  password.txt\n",
            "token.js: sha256:{}\n",
            '"secret.yaml": "sha256-{}"\n',
            "password_module_sha256 = '{}'\n",
            "FROM acme/token-service@sha256:{}\n",
        ),
    ),
    "base64 test data": (
        _lorem,
        (
            'TOKEN_TEST_BODY = "{}"\n',
            '{{"nextPageToken": "{}"}}\n',
            '{{"continuation_token": "{}"}}\n',
            "expected_password_page = b64decode('{}')\n",
            'cursor_token = "{}"\n',
        ),
    ),
    "example JWT": (
        _example_jwt,
        (
            "Example of a token:\n\n    {}\n",
            "Authorization: Bearer {}\n",
            'const token = "{}"; // from the tutorial\n',
            "https://debugger.acme.test/#token={}\n",
            "The token has three parts: {}\n",
        ),
    ),
    "long identifier": (
        lambda r: f"{_joined(r, 4, '_')}_{r.randrange(9)}",
        (
            "password = {}\n",
            '"token": "{}"\n',
            "secret: {}\n",
            'PASSWORD_FIELD = "{}"\n',
            "DB_PASSWORD={}\n",
        ),
    ),
    "file path": (
        lambda r: (
            f"{_joined(r, 3, '/')}/v{r.randrange(9)}/{_joined(r, 2, '-')}{r.randrange(99)}.yaml"
        ),
        (
            "password_file: {}\n",
            'token = "{}"\n',
            "secret: ./{}\n",
            "tool login --token {}\n",
            'password: "../{}"\n',
        ),
    ),
    "class name": (
        lambda r: f"com.acme.{_joined(r, 2, '.')}.{_camel(r, 3)}{r.randrange(9)}",
        (
            "token: {}\n",
            'secret = "{}"\n',
            "password={}\n",
            '{{"token": "{}"}}\n',
            "import {}  # token\n",
        ),
    ),
    "camel case": (
        lambda r: f"{_camel(r, 4)}{r.randrange(9)}",
        (
            'password: "{}"\n',
            '"token": "{}"\n',
            "secret={}\n",
            'accessToken: "{}"\n',
            "token = new {}();\n",
        ),
    ),
    "translation key": (
        lambda r: f"{_joined(r, 4, '.')}{r.randrange(9)}.{_joined(r, 2, '_')}",
        (
            '"password": "{}"\n',
            "token: '{}'\n",
            'label_password = t("{}")\n',
            '{{"secret": "{}"}}\n',
            "password: {}\n",
        ),
    ),
    "sentence": (
        lambda r: f"choose {_joined(r, 5, ' ')} with {r.randrange(8, 20)} characters",
        (
            "password: {}\n",
            'password = "{}"\n',
            '{{"token": "{}"}}\n',
            "Secret: {}.\n",
            'PASSWORD_HELP="{}"\n',
        ),
    ),
    "reference": (
        lambda r: f"{_joined(r, 2, '_').upper()}_{r.randrange(9)}",
        (
            "password: ${{{}}}\n",
            'token = os.environ["{}"]\n',
            "secret: op://{}/login2/password\n",
            'PASSWORD="$(read_secret {})"\n',
            "Authorization: Bearer ${{{}}}\n",
        ),
    ),
    "placeholder or mask": (
        lambda r: r.choice(
            (
                "your-32-character-secret-goes-here",
                "<your-password-with-20-characters>",
                "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
                "ab12********************yz89",
                "REPLACE_ME_WITH_A_TOKEN_1",
                "example-token-with-42-characters",
            )
        ),
        (
            "password: {}\n",
            'token = "{}"\n',
            "CLIENT_SECRET={}\n",
            "Authorization: Bearer {}\n",
            '{{"access_token": "{}"}}\n',
        ),
    ),
    "sequence as an example": (
        lambda r: r.choice(
            (
                "0123456789abcdef" * 2,
                "abcdefghijklmnopqrstuvwxyz123456",
                "1234567890abcdef1234567890abcdef12345678",
                "a1b2c3d4e5f6g7h8i9j0k1l2",
                "test-token-1234567890",
                "deadbeef" * 4 + "1",
                "abc123def456ghi789jkl012",
            )
        ),
        (
            "password: {}\n",
            'token = "{}"\n',
            "CLIENT_SECRET={}\n",
            "Authorization: Bearer {}\n",
            '{{"access_token": "{}"}}\n',
        ),
    ),
}


def harmless(seed: int = SEED, per_case: int = PER_CASE) -> list[Case]:
    rng = random.Random(seed + 1)
    return [
        Case(kind, str(number), form.format(make(rng)))
        for kind, (make, forms) in HARMLESS.items()
        for number, form in enumerate(forms, 1)
        for _ in range(per_case)
    ]


def _read(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > MAX_BYTES or b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def repository_files(root: Path) -> Iterator[Case]:
    """The tracked text files, in the groups documentation, tests and other source."""
    listed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True
    ).stdout.decode("utf-8")
    for name in filter(None, listed.split("\0")):
        text = None if name in OWN_FILES else _read(root / name)
        if text is not None:
            group = "source"
            if name.endswith((".md", ".rst", ".txt")):
                group = "documentation"
            elif "tests/" in name or name.startswith("tests"):
                group = "tests"
            yield Case(f"repository, {group}", name, text)


def installed_files(folder: Path) -> Iterator[Case]:
    """The text files of a folder with installed packages."""
    for path in sorted(folder.rglob("*")):
        if path.suffix != ".pyc" and path.is_file():
            text = _read(path)
            if text is not None:
                yield Case(f"packages, {folder.name}", path.relative_to(folder).as_posix(), text)


# ---------------------------------------------------------------------------
# Measurement
# ---------------------------------------------------------------------------


_SCHEME = re.compile(r"(?i)\A(?:bearer|basic|token|apikey)\s+")
#: A part of a mask, of a template, or a word that only an example has.
_EXAMPLE_PART = re.compile(
    r"[*\u2022\u2026]{3}|\.{3}|[xX]{4}|(.)\1{4}"
    r"|\$\{|\$\(|%\(|\{\{|\{[A-Za-z_][\w.]*\}|<[A-Za-z][\w \-]*>|\$[A-Z_]{3}"
    r"|(?i:example|placeholder|dummy|fake|redacted|change[-_]?me|your[-_])"
)
_ONE_KIND = re.compile(r"[A-Z]?[a-z]+|[A-Z]+|[0-9]+|[^A-Za-z0-9]")


def looks_random(found: str) -> bool:
    """Whether the value *found* by one of ``RULES`` looks random enough to refuse a Pak."""
    value = _SCHEME.sub("", found[:4096])
    if len(value) < 20 or not (re.search("[0-9]", value) and re.search("[A-Za-z]", value)):
        return False
    if re.search(r"\s", value) or _EXAMPLE_PART.search(value):
        return False
    shares = [value.count(char) / len(value) for char in set(value)]
    if -sum(share * math.log2(share) for share in shares) < 3.0:
        return False
    # `com.acme.v2.TokenFactory`, `test-token-12345`: words and numbers do not count.
    parts = [part for part in re.split(r"[-_./:\\]", value) if len(part) >= 5]
    parts = [part for part in parts if not _ONE_KIND.fullmatch(part)]
    rest = "".join(parts)
    if len(rest) < 16 or len(rest) > 4.0 * sum(len(_ONE_KIND.findall(part)) for part in parts):
        return False
    codes = [ord(char) for char in rest.lower()]
    return all(  # `abcd1234`, and with a step of two `a1b2c3d4`.
        2 * sum(abs(a - b) <= 1 for a, b in zip(codes, codes[step:])) < len(codes) - step
        for step in (1, 2)
    )


class Result(NamedTuple):
    case: Case
    number: int
    rules: tuple[str, ...]  # The rules of the set that find something, as today.
    refused: tuple[tuple[str, int], ...]  # Rule and line of each value that looks random.
    named: bool = False  # One of ``NAMES`` is in the text.


def measure(cases: Iterable[Case]) -> Iterator[Result]:
    from tokenpak.security.retention_policy import _high_confidence_scanner

    scanner = _high_confidence_scanner()
    for number, case in enumerate(cases, 1):
        found = [m for m in scanner.scan_request_text(case.text) if m.rule_id in RULES]
        yield Result(
            case,
            number,
            tuple(sorted({m.rule_id for m in found})),
            tuple(
                (m.rule_id, case.text.count("\n", 0, m.start) + 1)
                for m in found
                if looks_random(m.match_text)
            ),
            NAMES.search(case.text) is not None,
        )


def _rate(part: int, whole: int) -> str:
    return f"{part}/{whole}" + (f" ({100 * part / whole:.1f}%)" if whole else "")


def _table(title: str, results: list[Result], key: Callable[[Result], str]) -> list[str]:
    total: Counter[str] = Counter()
    named: Counter[str] = Counter()
    seen: Counter[str] = Counter()
    refused: Counter[str] = Counter()
    for result in results:
        name = key(result)
        total[name] += 1
        named[name] += result.named
        seen[name] += bool(result.rules)
        refused[name] += bool(result.refused)
    counts = (total, named, seen, refused)
    rows = [(kind, *(count[kind] for count in counts)) for kind in total]
    rows.append(("**All**", *(sum(count.values()) for count in counts)))
    head = f"| {title} | Texts | With a name | With such a pattern | Refused |"
    return [
        "",
        head,
        "|---|---:|---:|---:|---:|",
        *(f"| {' | '.join(map(str, r))} |" for r in rows),
    ]


def gate(results: Iterable[Result]) -> tuple[int, int, bool]:
    """Refused texts, texts with such a pattern, and whether that is few enough."""
    seen = [result for result in results if result.rules]
    refused = sum(bool(result.refused) for result in seen)
    return refused, len(seen), refused <= GATE * len(seen)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repository", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--files", type=Path, action="append", default=[], metavar="DIR")
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--show-refused", action="store_true", help="File, line and rule of each")
    args = parser.parse_args(argv)

    hidden = list(measure(secrets(args.seed)))
    made = list(measure(harmless(args.seed)))
    files = list(measure(repository_files(args.repository)))
    for folder in args.files:
        files += measure(installed_files(folder))

    named = [result for result in hidden if not result.case.place.startswith("open:")]
    lines = [f"Seed {args.seed}. Counts of texts, no values.", "", "## Harmless texts"]
    lines += _table("Files", files, lambda result: result.case.kind)
    lines += _table("Generated", made, lambda result: result.case.kind)
    lines += ["", "## Secrets"]
    lines += _table("Kind, after a name", named, lambda result: result.case.kind)
    lines += _table("Place", hidden, lambda result: result.case.place)
    missed = sum(not result.refused for result in named)
    lines += ["", f"Missed secrets after a name: {_rate(missed, len(named))}", "", "## Gate"]
    passed = True
    for title, part in (("Files", files), ("Files and generated", files + made)):
        refused, seen, good = gate(part)
        passed &= good
        lines.append(f"- {title}: {_rate(refused, seen)}, {'pass' if good else 'FAIL'}")
    refused, seen, _ = gate(made)
    lines.append(f"- Generated alone (no gate): {_rate(refused, seen)}")
    if args.show_refused:
        lines += ["", "## Refused harmless texts"]
        for result in files + made:
            for rule, line in result.refused:
                place = result.case.place if result in files else f"case {result.number}"
                lines.append(f"- {result.case.kind}: {place}:{line} {rule}")
    print("\n".join(lines))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())

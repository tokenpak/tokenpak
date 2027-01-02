#!/usr/bin/env python3
"""Private terms for the public-safe content gates.

Personal names, machine names and other internal labels must never appear in
this repository, and that includes the checks that keep them out. The terms
come from two sources:

* The private term list. It is not in the repository. A check reads it from
  the environment variable ``PRIVATE_TERMS`` (in CI a repository secret), or
  from the local file ``.git/info/private-terms``, which Git never tracks and
  all worktrees share. ``PRIVATE_TERMS_FILE`` names a different file. Each line
  is ``kind: value``, and all text after the colon is the value. A value cannot
  have two spaces in a row.
  Blank lines and lines that start with ``#`` are ignored::

      # a whole word, in any case
      name: Zorblax
      # a whole word as written, or its home directory
      agent: Zorbot
      # anywhere in the text, in any case
      host: zorbhost
      # the prefix of a ticket number, as in ZRB-12
      ticket: ZRB
      # anywhere in the text, as written
      text: zorb release

* The hashed register below. It holds salted hashes, not the words. The hash
  only keeps the words out of the source; it is not a secret, so do not rely
  on it to protect anything beyond that. Add new terms to the private list.

When the list is not available, for example in a pull request from a fork, the
checks still use the register and their generic patterns, and the log says that
the result is not complete. The checks of a release stop instead.

Scan files (exit 1 on any hit, 2 when the list cannot be read)::

    python3 scripts/release_gate/private_terms.py -- FILE [FILE ...]

A name comes from the change, so it can look like an option. Put ``--`` before it.

Every public-text check prints its findings with ``show_findings``, a shell step
with ``grep -nH --null ... | private_terms.py --show CATEGORY``. A log gets the file, the
line number and the category, never the text of the line. A step that prints names
of files in its own words sends its output through ``private_terms.py --mask``, and
a JSON file that a workflow uploads goes through ``--mask-json``.
The names are always masked with the complete list, also with ``--only``.

Only the scripts of this repository get the list. A workflow job that installs packages
starts them with ``python3 -S``, which loads no code of a package, and starts each other
program with ``env -u PRIVATE_TERMS``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

SALT = "tokenpak:"

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*")


# The files repeat few words many times. Without the cache a scan of all of them
# took over 30 seconds on a slow machine.
@lru_cache(maxsize=1 << 18)
def term_hash(word: str) -> str:
    """FNV-1a (32-bit) over the salted, lower-cased word, as 8 hex digits."""
    h = 0x811C9DC5
    for byte in (SALT + str(word).lower()).encode("utf-8"):
        h ^= byte
        h = (h * 0x01000193) & 0xFFFFFFFF
    return f"{h:08x}"


# Register: personal-name parts (first name, surname) and private host handles.
PRIVATE_TERMS: dict[str, frozenset[str]] = {
    "name": frozenset({"a5e86eb1", "5753e335"}),
    "handle": frozenset({"0400be0c"}),
}


LIST_ENV = "PRIVATE_TERMS"
FILE_ENV = "PRIVATE_TERMS_FILE"
NOT_AVAILABLE = (
    "NOT COMPLETE: the private term list is not available, "
    "so its names, hosts and ticket prefixes were not checked."
)
NO_TERM = "NOT COMPLETE: the private term list has no term for this check."

# Kinds of the private list. "{0}" is the value, escaped for a regular expression.
LIST_KINDS = {
    "name": r"(?i:(?<![A-Za-z0-9_]){0}(?![A-Za-z0-9_]))",
    "agent": r"\b{0}\b|/hom[e]/(?i:{0})/",
    "host": r"(?i:{0})",
    "ticket": r"{0}-[0-9]",
    "text": r"{0}",
}
# The branch check covers names, agents and hosts. In a branch name, "-", "_", "/" and "."
# separate words. A longer word does not match.
_BRANCH_KINDS = {
    kind: r"(?i:(?<![A-Za-z0-9]){0}(?![A-Za-z0-9]))" for kind in ("name", "agent", "host")
}


@dataclass(frozen=True)
class Hit:
    kind: str
    word: str
    index: int


@dataclass(frozen=True)
class PrivateList:
    """The private term list. ``count`` is 0 when it is not available."""

    count: int = 0
    content: re.Pattern[str] | None = None
    branch: re.Pattern[str] | None = None


def _compile(entries: list[tuple[str, str]], kinds: dict[str, str]) -> re.Pattern[str] | None:
    groups = []
    for kind, template in kinds.items():
        terms = [template.format(re.escape(value)) for k, value in entries if k == kind]
        if terms:
            groups.append(f"(?P<{kind}>{'|'.join(terms)})")
    return re.compile("|".join(groups)) if groups else None


def parse_private_list(text: str, only: str | None = None) -> PrivateList:
    """Read ``kind: value`` lines. A wrong line is an error, so that no term is lost."""
    entries = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        kind, _, value = (part.strip() for part in line.partition(":"))
        # Two spaces in a row: a copied example with its explanation behind the value.
        if kind not in LIST_KINDS or not value or "  " in value:
            # The log of a workflow is public, so it does not get the place in the list.
            place = "a line" if os.environ.get("GITHUB_ACTIONS") else f"line {number}"
            raise ValueError(f"private term list: {place} is not 'kind: value'")
        if only in (None, kind):
            entries.append((kind, value))
    return PrivateList(
        len(entries), _compile(entries, LIST_KINDS), _compile(entries, _BRANCH_KINDS)
    )


def load_private_list(only: str | None = None) -> PrivateList:
    """Load the list from the environment or the local file. Empty when neither has it."""
    text = os.environ.get(LIST_ENV, "")
    if not text.strip():
        path = os.environ.get(FILE_ENV, "")
        if not path:
            root = Path(__file__).resolve().parents[2]
            try:
                found = subprocess.run(
                    ["git", "-C", str(root), "rev-parse", "--git-common-dir"],
                    capture_output=True,
                    encoding="utf-8",
                )
            except OSError:
                return PrivateList()
            if found.returncode:
                return PrivateList()
            path = str(root / found.stdout.strip() / "info" / "private-terms")
        try:
            text = Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            return PrivateList()
    return parse_private_list(text, only)


def _warn(note: str) -> None:
    print(("::warning::" if os.environ.get("GITHUB_ACTIONS") else "") + note)


def report_status(private: PrivateList) -> bool:
    """Say in the log which sources a check used. True when the list was available."""
    if private.count:
        print(f"Private term list: {private.count} term(s) in use.")
        return True
    _warn(NOT_AVAILABLE)
    return False


def branch_has_private_term(name: str, private: PrivateList) -> bool:
    return bool(private.branch and private.branch.search(name))


def classify_term(word: str, terms: dict[str, frozenset[str]] | None = None) -> str | None:
    """Return the register kind for one word, or None."""
    reg = PRIVATE_TERMS if terms is None else terms
    h = term_hash(word)
    for kind, hashes in reg.items():
        if h in hashes:
            return kind
    return None


def _is_whole_word(text: str, start: int, word: str) -> bool:
    before = text[start - 1] if start > 0 else ""
    after = text[start + len(word)] if start + len(word) < len(text) else ""
    return not re.match(r"[A-Za-z0-9_]", before or " ") and after != "_"


def find_private_terms(
    text: str,
    terms: dict[str, frozenset[str]] | None = None,
    private: PrivateList | None = None,
) -> list[Hit]:
    """Return every private term in ``text``: the register, and ``private`` when given."""
    hits: list[Hit] = []
    for m in _WORD.finditer(text):
        if not _is_whole_word(text, m.start(), m.group(0)):
            continue
        kind = classify_term(m.group(0), terms)
        if kind:
            hits.append(Hit(kind, m.group(0), m.start()))
    if private and private.content:
        for m in private.content.finditer(text):
            hits.append(Hit(str(m.lastgroup), m.group(0), m.start()))
    return hits


def mask_private_terms(text: str, private: PrivateList) -> str:
    """Put ``*`` over the private terms of a file name, so that a log can show it."""
    hidden: set[int] = set()
    for hit in find_private_terms(text, private=private):
        hidden.update(range(hit.index, hit.index + len(hit.word)))
    if private.branch:
        for m in private.branch.finditer(text):
            hidden.update(range(*m.span()))
    return "".join("*" if i in hidden else char for i, char in enumerate(text))


def mask_json(value: Any, private: PrivateList) -> Any:
    """Mask each text of a JSON value. In the file, a letter can be an escape such as
    ``\\u00e9``, so the mask of a line would miss it."""
    if isinstance(value, str):
        return mask_private_terms(value, private)
    if isinstance(value, list):
        return [mask_json(item, private) for item in value]
    if isinstance(value, dict):
        masked: dict[str, Any] = {}
        for key, item in value.items():
            name = mask_private_terms(key, private)
            while name in masked:  # Two names can be equal after the mask. Keep both.
                name += "*"
            masked[name] = mask_json(item, private)
        return masked
    return value


# Characters that start a new line or a colour in a log, or that UTF-8 cannot write.
_NOT_FOR_A_LOG = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")


def one_line(text: str, private: PrivateList) -> str:
    """A text of the change, such as a file name, for one line of a log."""
    return _NOT_FOR_A_LOG.sub("?", mask_private_terms(text, private))


def show_findings(
    findings: Iterable[tuple[str, int, str]], private: PrivateList, annotation: str = "error"
) -> None:
    """Print findings as file, line number and category, each one time.

    The text of the line is not an argument on purpose: a line that a general
    pattern finds can also hold a private term.
    """
    for path, line, category in dict.fromkeys(findings):
        path, category = one_line(path, private), one_line(category, private)
        print(f"  {path}:{line}: {category}")
        if annotation != "none":
            print(f"::{annotation} file={path},line={line}::{category}")


def report_not_scanned(path: str) -> None:
    """Name a file that a scanner cannot read as text, without its private terms."""
    name = one_line(path, load_private_list())
    print(f"::warning file={name}::Not scanned: this file cannot be read as text.")


def report_unreadable(count: int) -> None:
    """Say how many files a check could not read. It does not name them."""
    if count:
        _warn(f"NOT COMPLETE: {count} file(s) could not be read, so they were not checked.")


def _numbered_lines(paths: list[str]) -> Iterator[tuple[str, int, str]]:
    unreadable = 0
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = fh.read().split("\n")
        except OSError:
            unreadable += 1
            continue
        for number, line in enumerate(lines, 1):
            yield path, number, line
    report_unreadable(unreadable)


def _grep_places(output: str) -> Iterator[tuple[str, int]]:
    """The places in the output of ``grep -nH``. A line without a place keeps its text back.

    With ``--null``, a zero byte ends each name, so a name can have a line break.
    """
    if "\0" in output:
        found = re.findall(r"([^\0]+)\0([0-9]+)[:\0].*\n?", output)
        yield from ((name, int(line)) for name, line in found)
        if not found:
            yield "(unknown file)", 0
        return
    for row in output.split("\n"):  # Not splitlines(): a line can hold other separators.
        if not row:
            continue
        # A file name can look like a place too, so the name of a real file comes first.
        places = [
            (row[: m.start()], int(m[1])) for m in re.finditer(r"(?<=.)(?=:([0-9]+):)", row[:4096])
        ]
        real = (place for place in places if os.path.lexists(place[0]))
        yield next(real, places[0] if places else ("(unknown file)", 0))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Find private terms in files or branch names.", allow_abbrev=False
    )
    ap.add_argument("--hash", nargs="+", metavar="WORD", help="print the register hash of words")
    ap.add_argument("--branch", action="store_true", help="the arguments are branch names")
    ap.add_argument("--status", action="store_true", help="exit 1 when the list is not available")
    ap.add_argument("--only", choices=LIST_KINDS, help="use one kind of the private list alone")
    ap.add_argument(
        "--show", metavar="CATEGORY", help="show `grep -nH` output from stdin without its text"
    )
    ap.add_argument("--pattern", metavar="REGEX", help="with --show: search the files instead")
    ap.add_argument("--mask", action="store_true", help="copy stdin and mask private terms")
    ap.add_argument("--mask-json", action="store_true", help="the same for one JSON value")
    ap.add_argument("names", nargs="*", metavar="FILE", help="put -- before the first one")
    args = ap.parse_args(argv)
    if args.hash:
        for w in args.hash:
            print(term_hash(w))
        return 0
    try:
        complete = load_private_list()
        private = load_private_list(args.only) if args.only else complete
    except (OSError, ValueError) as exc:
        # The output of a mask can go to a file, so its error has to go to stderr.
        masks = args.mask or args.mask_json
        print(f"::error::{exc}", file=sys.stderr if masks else sys.stdout)
        return 2
    if args.mask_json:
        try:
            masked = mask_json(json.load(sys.stdin.buffer), complete)
        except ValueError:  # Its message can have a part of the text.
            print("::error::The input is not JSON.", file=sys.stderr)
            return 2
        if not complete.count:
            note = "NOT COMPLETE: the private term list is not available, so its terms are not masked."
            print(note, file=sys.stderr)
        print(json.dumps(masked, indent=2))
        return 0
    if args.mask:
        for raw in sys.stdin.buffer:
            line = mask_private_terms(raw.decode("utf-8", "surrogateescape"), complete)
            sys.stdout.buffer.write(line.encode("utf-8", "surrogateescape"))
            sys.stdout.buffer.flush()
        return 0
    findings: list[tuple[str, int, str]] = []
    if args.show:
        if args.pattern:
            wanted = re.compile(args.pattern, re.ASCII)
            places = [(p, n) for p, n, line in _numbered_lines(args.names) if wanted.search(line)]
        else:
            places = list(_grep_places(sys.stdin.buffer.read().decode("utf-8", "replace")))
        findings.extend((path, number, args.show) for path, number in places)
        show_findings(findings, complete)
        return 1 if findings else 0
    if args.branch and not private.branch:
        private = PrivateList()  # A list without names does not check a branch name.
    if complete.count and not private.count:
        _warn(NO_TERM)
        available = False
    else:
        available = report_status(private)
    if args.status:
        return 0 if available else 1
    if args.branch:
        if any(branch_has_private_term(name, private) for name in args.names):
            print("::error::A branch name contains a private term.")
            return 1
        return 0
    terms: dict[str, frozenset[str]] | None = {} if args.only else None
    for path, number, line in _numbered_lines(args.names):
        for hit in find_private_terms(line, terms, private):
            findings.append((path, number, f"private {hit.kind}"))
    show_findings(findings, complete)
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())

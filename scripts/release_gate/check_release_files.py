#!/usr/bin/env python3
"""Last check of the wheel and the source archive before they are uploaded.

    python scripts/release_gate/check_release_files.py dist/

The folder holds one wheel and one source archive and nothing else. Each file
in them is at an expected place, has no refused name and is readable text
without an e-mail address of a person and without a key. gitleaks looks for the
keys, with the rules of .gitleaks.toml.

The output has the file, the line and the kind of a finding, never the text. A
private term in the name of a file is shown as asterisks.
Exit 1: something was found. Exit 2: a check could not run.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import runpy
import stat
import subprocess
import tarfile
import tempfile
import zipfile
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]

# What may lie at the top of each archive. In the source archive, the names are
# below its one folder.
TOP = {
    "wheel": re.compile(r"tokenpak/|tokenpak-[^/]+\.dist-info/"),
    "source archive": re.compile(
        r"tokenpak-[^/]+/(?:$|tokenpak/|tokenpak\.egg-info/|(?:LICENSE|NOTICE|MANIFEST\.in|PKG-INFO"
        r"|README\.md|pyproject\.toml|setup\.cfg|setup\.py)$)"
    ),
}

# Files with logins, keys, stored requests or leftovers of a computer. An
# archive in an archive is refused too, because no check reads it.
REFUSED = re.compile(
    r"(?i)(?:^|/)(?:"
    r"(?:_internal|__pycache__|\.git|\.ssh|\.aws|\.claude|\.codex|\.gemini|\.tpk|\.tokenpak)/"
    r"|(?:[^/]*credentials?[^/]*|auth|oauth_creds|client_secret[^/]*|service[-_]account[^/]*"
    r"|settings\.local|license)\.json$"
    r"|\.(?:env(?:\.[^/]*)?|envrc|netrc|npmrc|pypirc|git-credentials|DS_Store)$"
    r"|id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?$"
    r"|[^/]*\.(?:db3?|sqlite3?)(?:[-.][^/]*)?$"
    r"|[^/]*\.corrupt-[^/]*$"
    r"|[^/]*\.(?:jsonl|log|pem|key|p12|pfx|jks|keystore|kdbx|bak|orig|rej|swp|pyc)$"
    r"|[^/]*\.(?:zip|whl|egg|tar|tgz|gz|bz2|xz|zst|7z|rar)$"
    r")"
)

# An escape in source code or JSON, with one or more backslashes, and the color code
# of a terminal. Its letters are not a part of the word that follows.
ESCAPE = re.compile(
    r"(?i:\\+(?:033|x1b|u001b|e)|\x1b)\[[0-9;]*[A-Za-z]"
    r"|\\+(?:u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|[0-7]{1,3}|[abefnrtv])"
)

# An address at any domain. A decorator is none: nothing stands before its @.
MAIL = re.compile(r"\w[\w.%+-]{0,63}@(?:[^\W_][\w-]{0,62}\.)+(?:xn--[\w-]+|[^\W\d_]{2,})(?![^\W_])")

# The only exceptions. Each one is a whole word: the addresses of the project, a Git
# remote, the domains that are reserved for examples, the name of an image with its
# pixel ratio, a package with its version, and the name of a block in a comment.
NOT_OF_A_PERSON = re.compile(
    r"(?i)(?<![\w.%+-])(?:"
    r"(?:hello|security)@tokenpak\.ai"
    r"|git@[\w.-]+(?=[:/]\w)"
    r"|[\w.%+-]+@(?:(?:[\w-]+\.)*example\.(?:com|net|org)|(?:[\w-]+\.)+(?:example|invalid|test))"
    r"|[\w.%+-]+@(?:\d+\.)?\d+x(?:[.-][\w-]+)*\.(?:png|jpe?g|gif|svg|webp|avif)"
    r"|[\w.%+-]+@v?\d+(?:\.\d+)+[+-][\w.+-]*\w"
    r"|BLOCK_ID@vN\.tpkb"
    r")(?![\w-]|\.\w)"
)


class CannotCheckError(Exception):
    """A check could not run, so nothing is known about the files."""


def _wheel(path: Path) -> Iterator[tuple[str, bytes | None]]:
    with zipfile.ZipFile(path) as archive:
        for item in archive.infolist():
            regular = stat.S_IFMT(item.external_attr >> 16) in (0, stat.S_IFREG, stat.S_IFDIR)
            yield item.filename, archive.read(item) if regular else None


def _source_archive(path: Path) -> Iterator[tuple[str, bytes | None]]:
    with tarfile.open(path, "r:gz") as archive:
        for item in archive:
            if item.isdir():
                yield f"{item.name}/", b""
            else:
                content = archive.extractfile(item) if item.isreg() else None
                yield item.name, content.read() if content else None


def read_archives(folder: Path) -> list[tuple[str, str, bytes | None]]:
    """(archive, name, content) of each entry. The content of a link is None."""
    readers = {"wheel": ("*.whl", _wheel), "source archive": ("*.tar.gz", _source_archive)}
    paths = {kind: list(folder.glob(pattern)) for kind, (pattern, _) in readers.items()}
    if [len(found) for found in paths.values()] != [1, 1] or len(list(folder.iterdir())) != 2:
        raise CannotCheckError("The folder does not hold one wheel and one source archive only.")
    entries = []
    for kind, (_, reader) in readers.items():
        try:
            found = list(reader(paths[kind][0]))
        except Exception as error:  # any fault of a damaged archive
            raise CannotCheckError(f"The {kind} cannot be read: {type(error).__name__}.") from None
        if not any(name.endswith("tokenpak/__init__.py") for name, _ in found):
            raise CannotCheckError(f"The {kind} does not hold the package.")
        entries += [(kind, name, content) for name, content in found]
    return entries


def _plain(line: str) -> str:
    """The line with the characters that its escapes stand for, or a space."""
    return ESCAPE.sub(lambda m: chr(int(m[1] or m[2] or "20", 16)), unquote(line))


def check_entries(entries: list) -> tuple[list[tuple[str, str, int, str]], list]:
    """The findings of the names and the texts, and the texts for the key scan."""
    findings, texts, seen = [], [], set()
    for kind, name, content in entries:
        parts = name.removesuffix("/").split("/")
        if {"", ".", ".."} & set(parts) or "\\" in name or not TOP[kind].match(name):
            findings.append((kind, name, 0, "unexpected place"))
        if REFUSED.search(name):
            findings.append((kind, name, 0, "refused file name"))
        if (kind, name.lower()) in seen:
            findings.append((kind, name, 0, "second file with this name"))
        seen.add((kind, name.lower()))
        if content is None:
            findings.append((kind, name, 0, "link or device"))
            continue
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            text = "\0"
        if "\0" in text:
            findings.append((kind, name, 0, "not readable as text"))
            continue
        texts.append((kind, name, text))
        for number, line in enumerate(text.split("\n"), 1):
            if "@" in line or "40" in line:  # %40 and \u0040 are an @ too
                if MAIL.search(NOT_OF_A_PERSON.sub(" ", _plain(line))):
                    findings.append((kind, name, number, "e-mail address"))
    return findings, texts


def find_keys(texts: list, program: list[str]) -> list[tuple[str, str, int, str]]:
    """What gitleaks finds. The files get neutral names, because the default rules
    leave out some places, such as the folder with the data of a wheel."""
    with tempfile.TemporaryDirectory() as folder:
        source, report = Path(folder, "files"), Path(folder, "report.json")
        source.mkdir()
        for number, (_, _, text) in enumerate(texts):
            Path(source, f"{number}.txt").write_text(text, encoding="utf-8", newline="")
        options = ["--redact", "--no-banner", "--exit-code", "0", "--report-format", "json"]
        command = [*program, "detect", "--no-git", "--source", str(source), *options]
        command += ["--config", str(ROOT / ".gitleaks.toml"), "--report-path", str(report)]
        try:
            # A program of others does not get the private term list.
            env = {key: value for key, value in os.environ.items() if key != "PRIVATE_TERMS"}
            subprocess.run(command, check=True, capture_output=True, env=env)
            found = json.loads(report.read_text(encoding="utf-8"))
            if not isinstance(found, list):
                raise TypeError
            return [
                (*texts[int(Path(hit["File"]).stem)][:2], hit["StartLine"], f"key: {hit['RuleID']}")
                for hit in found
            ]
        except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError) as error:
            raise CannotCheckError(f"gitleaks did not finish: {type(error).__name__}.") from None


def main(argv: list[str] | None = None, program: tuple[str, ...] = ("gitleaks",)) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", type=Path, help="folder with the wheel and the source archive")
    args = parser.parse_args(argv)
    terms = runpy.run_path(str(ROOT / "scripts" / "release_gate" / "private_terms.py"))
    try:
        private = terms["load_private_list"]()
    except (OSError, ValueError) as error:
        print(f"::error::The release files were not checked. {error}")
        return 2
    try:
        entries = read_archives(args.dist)
        findings, texts = check_entries(entries)
        findings += find_keys(texts, list(program))
    except (CannotCheckError, OSError) as error:
        text = str(error) if isinstance(error, CannotCheckError) else type(error).__name__
        text = terms["one_line"](text, private)
        print(f"::error::The release files were not checked. {text}")
        return 2
    for kind, name, line, what in sorted(set(findings)):
        name, what = (terms["mask_private_terms"](text, private) for text in (name, what))
        place = re.sub(r"[^ -~]", "?", name) + (f":{line}" if line else "")
        print(f"::error::{kind}: {place}: {what}")
    if findings:
        print(f"FAIL: {len(set(findings))} finding(s) in the release files.")
        return 1
    print(f"OK: {len(entries)} entries of the release files, no finding.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

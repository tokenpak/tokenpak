"""Suggest a release from merged changes on the published main branch.

Read-only. Never writes a version file, creates a tag or publishes a release.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from collections import defaultdict
from datetime import UTC, datetime
from http.client import HTTPException, HTTPSConnection
from typing import Any

REPO = "tokenpak/tokenpak"
SECTIONS = ("Added", "Fixed", "Changed", "Compatibility", "Known issues", "Security")
VERSION = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")
ENTRY = re.compile(r"Changelog: (" + "|".join(SECTIONS) + r"): (.+)")
NONE = re.compile(r"Changelog: none(?: \([^\r\n]+\))?\.?")
# A line that is meant as an entry, also with an indent, a list marker, another spelling or no
# colon. A heading such as "Changelog lines" is none.
SECTION = r"(?:" + "|".join(SECTIONS) + r"|Removed|Deprecated)"
LOOSE = re.compile(
    r"[\W_]*(?:[^\W_]{1,3}[.)][\W_]*)?(?:\[x\][\W_]*)?(?:[a-z]+[ \t]+)?(?:"
    r"change[ _-]?logs?(?:(?:[ \t]+[a-z]+){0,3}\s*:[\W_]*\w|(?:[ \t]+[a-z]+)??[\W_]*"
    rf"(?:none\b|(?-i:{SECTION})\b|{SECTION}[\W_]*[:\u2013\u2014-]))"
    # A typing error in the label: a similar word, or any word before an exact heading.
    rf"|ch\w*l\w*[\W_]*{SECTION}[\W_]*:|\w+[ \t]*:[\W_]*(?-i:{SECTION})[ \t]*:)",
    re.I,
)
FIX = re.compile(r"(?:bug|hot)?fix(?:e[sd]|ing)?\b", re.I)
FEATURE = re.compile(r"feat(?:\([^)]+\))?!?:", re.I)
# Text that is no word. Markdown joins the lines of a list item, so the words of a label can
# stand on two lines. An empty line or a new item ends it.
GAP = r"(?:[^\w\n]|_|\n(?![ \t]*(?:\n|[-*+][ \t])))*"
BOX = re.compile(
    rf"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+\[x\](?=\s){GAP}"
    rf"(?:Bug{GAP}(fix)|New{GAP}(feature)|Breaking{GAP}(change))(?![a-z])",
    re.I | re.M,
)
# The target of a link, an HTML tag and the name of an emoji.
MARKUP = re.compile(r"\]\([^()\n]*\)|</?[a-z][^<>\n]*>|:[a-z0-9_+-]+:", re.I)
# A code element ends at as many backticks as it starts with.
SPAN = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)")
FENCE = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})")
# Hidden or quoted text in HTML, and what ends it. A code element on one line is ordinary text.
BLOCK = re.compile(
    r"(?P<comment><!--)|<(?P<tag>pre)\b[^>]*>|<(?P<code>code)\b[^>]*>(?!.*</code>)", re.I
)
# Invisible characters that Python calls printable, and the replacement character.
HIDDEN = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0\ufffd"
    "\U000e0100-\U000e01ef]"
)


def visible(body: str) -> tuple[list[str], bool]:
    """Lines that GitHub shows as text, and whether each comment and code block was closed."""
    lines = []
    rest = re.sub(r"\r\n?", "\n", body)
    while rest:
        line, _, after = rest.partition("\n")
        # An example between backticks opens nothing.
        plain = SPAN.sub(lambda span: "x" * len(span[0]), line)
        if fence := FENCE.match(line):
            mark = fence[1]
            end = re.compile(rf"^ {{0,3}}{mark[0]}{{{len(mark)},}}[ \t]*$", re.M).search(after)
            if not end:
                return lines, False
            rest = after[end.end() :].removeprefix("\n")
        elif start := BLOCK.search(plain):
            close = "-->" if start["comment"] else f"</{start['tag'] or start['code']}>"
            end = re.compile(re.escape(close), re.I).search(rest, start.end())
            if end:  # The text on both sides is one line.
                rest = line[: start.start()] + rest[end.end() :]
            elif start["code"] or line[: start.start()].strip():
                lines.append(line)
                rest = after
            else:
                return lines, False
        else:
            lines.append(line)
            rest = after
    return lines, True


def checked(lines: list[str]) -> set[str]:
    """The kinds of change with a checked box, also if the label is a link or has other markup."""
    text = MARKUP.sub("", "\n".join(lines))
    return {box[box.lastindex or 0].lower() for box in BOX.finditer(text)}


def declared(title: str, lines: list[str]) -> set[str]:
    """What the title, the checked boxes and the changelog lines say about the change."""
    kinds = checked(lines)
    if FIX.match(title) or any((entry := ENTRY.match(x)) and entry[1] == "Fixed" for x in lines):
        kinds.add("fix")
    if FEATURE.match(title):
        kinds.add("feature")
    if re.match(r"[a-z]+(?:\([^)]+\))?!:", title, re.I) or any(
        re.match(r"BREAKING[ -]CHANGE:", line, re.I) for line in lines
    ):
        kinds.add("change")
    return kinds


def mentions_entry(line: str) -> bool:
    """The line looks like a changelog line, also if it has not the form that the planner reads."""
    quoted = re.sub(r"`[^`]*`", "`", line)
    # The start of a line is enough, and a very long line cannot stop the check.
    return bool(
        LOOSE.match(quoted[:200])
        or re.search(r"changelog[\s*_]*:", quoted, re.I)
        # The label of an entry in code marks.
        or re.match(rf"[\W_]*changelog\W*{SECTION}\W*:", line[:200], re.I)
    )


def entries(body: str) -> list[tuple[str, str]]:
    """Ambiguous descriptions need reconciliation under the contribution instructions."""
    found = []
    none = False
    lines, closed = visible(body)
    if not closed:
        raise ValueError("Unbalanced comment or code block")
    for line in lines:
        match = ENTRY.fullmatch(line)
        if match or NONE.fullmatch(line):
            if not line.isprintable() or HIDDEN.search(line):
                raise ValueError("Invalid changelog line")
        if match:
            if not match[2].strip():
                raise ValueError("Invalid changelog line")
            found.append((match[1], match[2].strip()))
        elif NONE.fullmatch(line) and not none:
            none = True
        elif mentions_entry(line):
            raise ValueError("Ambiguous changelog line")
    if none == bool(found):
        raise ValueError("Reconcile missing or mixed changelog entries")
    return found


def proposal(tag: str, pulls: list[dict[str, Any]]) -> str:
    version = VERSION.fullmatch(tag)
    if not version:
        raise ValueError("Expected a stable release tag")
    major, minor, patch = map(int, version.groups())
    sections = defaultdict(list)
    feature = False
    seen = set()
    for pr in pulls:
        number = pr["number"]
        if type(number) is not int or number <= 0 or number in seen:
            raise ValueError("Invalid pull request sequence")
        seen.add(number)
        title, body = pr["title"], pr["body"] or ""
        kinds = declared(title, visible(body)[0])
        if "change" in kinds:
            raise ValueError(f"Owner version decision required for #{number}")
        try:
            lines = entries(body)
        except ValueError as exc:
            raise ValueError(f"Review #{number} before planning the release") from exc
        if not lines and "feature" in kinds:
            raise ValueError(f"Confirm the missing feature entry on #{number}")
        for section, text in lines:
            feature |= section == "Added" or "feature" in kinds
            sections[section].append(
                f"- {text} ([#{number}](https://github.com/{REPO}/pull/{number}))"
            )
    if not sections:
        count = len(seen)
        noun = "pull request" if count == 1 else "pull requests"
        return f"Checked {count} {noun}. No user-facing release proposed after {tag}."
    next_version = f"{major}.{minor + 1}.0" if feature else f"{major}.{minor}.{patch + 1}"
    draft = [f"release: prepare {next_version}", "", f"## [{next_version}]"]
    for section in SECTIONS:
        if sections[section]:
            draft.extend(["", f"### {section}", "", *sections[section]])
    return "\n".join(draft)


def _query(path: str) -> Any:
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{REPO}/{path}"], timeout=60))


def _manifest(revision: str, path: str) -> bytes:
    return subprocess.check_output(["git", "show", f"{revision}:{path}"])


def _python_requirements(revision: str) -> tuple[dict[str, Any], dict[tuple[str, str], set[str]]]:
    metadata = tomllib.loads(_manifest(revision, "pyproject.toml").decode())
    project = metadata["project"]
    groups = project.pop("optional-dependencies", {})
    groups[""] = project.pop("dependencies", [])
    requirements: dict[tuple[str, str], set[str]] = defaultdict(set)
    for group, dependencies in groups.items():
        if not isinstance(dependencies, list):
            raise ValueError("Check the dependency groups")
        for dependency in dependencies:
            name = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)(?=[\[<>=!~ ;]|$)", dependency)
            if not name:
                raise ValueError("Check the dependency names")
            requirements[group, name[1]].add(dependency)
    return metadata, requirements


def with_dependency_entry(pr: dict[str, Any], commit: str) -> dict[str, Any]:
    """Infer a local planning entry from a verified bot update. Never edit a PR."""
    user, head = pr.get("user") or {}, pr.get("head") or {}
    if (
        (user.get("login"), user.get("id"), user.get("type"))
        != ("dependabot[bot]", 49699333, "Bot")
        or (head.get("repo") or {}).get("full_name") != REPO
        or not head.get("ref", "").startswith("dependabot/")
        or re.search(r"^(?:Changelog|BREAKING[ -]CHANGE):", pr.get("body") or "", re.I | re.M)
        or checked(visible(pr.get("body") or "")[0])
    ):
        return pr
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("Check the dependency merge commit")
    parent = commit + "^1"
    raw = subprocess.check_output(
        ["git", "diff", "--no-renames", "--name-only", "-z", parent, commit]
    )
    paths = set(raw.decode().split("\0")) - {""}
    none = {**pr, "body": "Changelog: none (lockfile or development tools only)"}
    if paths == {"uv.lock"}:
        return none
    for folder in ("sdk", "packages/tokenpak-js"):
        manifest = f"{folder}/package.json"
        if paths and paths <= {manifest, f"{folder}/package-lock.json"}:
            if manifest not in paths:
                return none
            before, after = (json.loads(_manifest(ref, manifest)) for ref in (parent, commit))
            old_dev, new_dev = (package.pop("devDependencies", {}) for package in (before, after))
            if (
                before == after
                and isinstance(old_dev, dict)
                and isinstance(new_dev, dict)
                and old_dev.keys() == new_dev.keys()
                and old_dev != new_dev
            ):
                return none
            return pr
    if "pyproject.toml" in paths and paths <= {"pyproject.toml", "uv.lock"}:
        old, prior = _python_requirements(parent)
        new, current = _python_requirements(commit)
        if old == new and prior.keys() == current.keys():
            names = sorted({key[1] for key in current if prior[key] != current[key]})
            if names:
                note = "Changelog: Changed: Updated Python dependency requirements for "
                return {**pr, "body": note + ", ".join(names) + "."}
    return pr


def collect() -> tuple[str, list[dict[str, Any]]]:
    tag = _query("releases/latest")["tag_name"]
    if not VERSION.fullmatch(tag):
        raise ValueError("Confirm the last stable tag")
    base = _query("commits/" + tag)["sha"]
    main = _query("commits/main")["sha"]
    if not all(re.fullmatch("[0-9a-f]{40}", value) for value in (base, main)):
        raise ValueError("Missing exact release range")
    history = subprocess.check_output(
        ["git", "rev-list", "--first-parent", main], text=True
    ).splitlines()
    if base not in history:
        raise ValueError("Fetch main and confirm the release is on its first-parent history")
    pulls = []
    for commit in reversed(history[: history.index(base)]):
        candidates = _query(f"commits/{commit}/pulls?per_page=100")
        if len(candidates) >= 100:
            raise ValueError("Incomplete pull request coverage")
        matches = [
            p
            for p in candidates
            if p.get("merged_at")
            and p.get("merge_commit_sha") == commit
            and p["base"]["ref"] == "main"
            and p["base"]["repo"]["full_name"] == REPO
        ]
        if len(matches) != 1:
            raise ValueError(f"Reconcile the pull request for {commit[:12]}")
        pulls.append(with_dependency_entry(matches[0], commit))
    if _query("commits/main")["sha"] != main or _query("releases/latest")["tag_name"] != tag:
        raise ValueError("The release range changed. Run the planner again.")
    return tag, pulls


def _pypi_metadata() -> Any:
    # Query the fixed public project only. Send no PR data or credentials.
    connection = HTTPSConnection("pypi.org", timeout=15)
    try:
        connection.request("GET", "/pypi/tokenpak/json", headers={"Accept": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("Expected the public package metadata")
        limit = 8 * 1024 * 1024
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Package metadata is too large")
        return json.loads(data)
    finally:
        connection.close()


def pypi_batch_open(current: str, now: datetime) -> bool:
    """Wait for the previous version to reach PyPI and for the next UTC day."""
    try:
        project = _pypi_metadata()
        info, files = project["info"], project["urls"]
        if info["name"] != "tokenpak" or info["version"] != current:
            raise ValueError
        if not isinstance(files, list) or not files or now.tzinfo is None:
            raise ValueError
        uploads = [datetime.fromisoformat(file["upload_time_iso_8601"]) for file in files]
        if any(upload.tzinfo is None or upload > now for upload in uploads):
            raise ValueError
        return max(uploads).astimezone(UTC).date() < now.astimezone(UTC).date()
    except (HTTPException, KeyError, OSError, OverflowError, TypeError, ValueError):
        raise ValueError(
            "Confirm the current version and upload times on PyPI before batching."
        ) from None


def daily_proposal(tag: str, pulls: list[dict[str, Any]], now: datetime) -> str:
    """At most one routine batch per UTC day, only when there is something to ship."""
    draft = proposal(tag, pulls)
    if not draft.startswith("release: prepare "):
        return draft
    latest = _query("releases/latest")
    if latest["tag_name"] != tag:
        raise ValueError("The last release changed. Run the planner again.")
    published = datetime.fromisoformat(latest["published_at"])
    if published.tzinfo is None or published > now:
        raise ValueError("Confirm the publication time before preparing a batch")
    # PyPI upload times decide, as in the check of the release pull request.
    if not pypi_batch_open(tag[1:], now):
        return f"{tag} was published today. Keep these changes for the next UTC batch."
    return draft


def main() -> int:
    try:
        tag, pulls = collect()
        print(daily_proposal(tag, pulls, datetime.now(UTC)))
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        if type(exc) is ValueError:
            print(str(exc), file=sys.stderr)
        else:
            print(
                "Incomplete release data. Check the authenticated repository and local history.",
                file=sys.stderr,
            )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

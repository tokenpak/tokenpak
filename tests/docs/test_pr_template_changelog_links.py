# SPDX-License-Identifier: Apache-2.0
"""The pull request template's changelog guidance links must land on real headings.

The template's changelog checklist item sends contributors to two sections: the
changelog step under "Submitting Changes" in CONTRIBUTING.md and "Changelog
entries" in AGENTS.md. Both are absolute links to the files on main, because a
template fills a pull request description, where a relative link resolves
against the pull request URL and returns 404. Nothing else checks an absolute
link, so renaming or removing either heading would quietly leave the link
opening the top of the file instead of the guidance.

These tests read every same-repository GitHub file link in the template,
resolve its path against this checkout and its fragment against the anchors
GitHub generates for that file's headings, and require both changelog guidance
links to be present, so deleting a link cannot make them pass. They read local
files only.
"""

from __future__ import annotations

import html
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_PATH = ".github/PULL_REQUEST_TEMPLATE.md"
REPOSITORY = "tokenpak/tokenpak"
DEFAULT_BRANCH = "main"

# The changelog guidance the template must keep linking to, as (path, fragment).
CHANGELOG_GUIDANCE = (
    ("CONTRIBUTING.md", "submitting-changes"),
    ("AGENTS.md", "changelog-entries"),
)

_MARKDOWN_SUFFIXES = {".md", ".markdown"}

# Host, owner and repository are case-insensitive on GitHub; the rest is not.
_REPO_LINK = re.compile(
    r"(?i:https?://(?:www\.)?github\.com/" + re.escape(REPOSITORY) + r")"
    r"/(?P<kind>blob|tree)/(?P<rest>[^\s<>()\[\]\"'`]*)"
)
_HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_FENCE_OPEN = re.compile(r"^\s*(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_ATX_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_ATX_CLOSING = re.compile(r"(?:^|[ \t]+)#+$")
_SETEXT_UNDERLINE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
_NOT_PARAGRAPH = re.compile(
    r"^\s*(?:[-+*](?:\s|$)|\d{1,9}[.)](?:\s|$)|>|\||<)"
    r"|^ {0,3}(?:(?:\*[ \t]*){3,}|(?:_[ \t]*){3,}|(?:-[ \t]*){3,})$"
)
_EXPLICIT_ANCHOR = re.compile(r"<a\s[^>]*?\b(?:name|id)\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
# One character of link text or a reference label: anything but a bracket, or an escape.
_LABEL_CHAR = r"(?:[^\[\]\\]|\\.)"
# The bracketed text of an inline or full reference link. It renders as text, not a link.
_LINK_TEXT = re.compile(r"!?\[(?:" + _LABEL_CHAR + r"|\[[^\[\]]*\])*\](?=[(\[])")
_REFERENCE_DEFINITION = re.compile(r"^ {0,3}\[(" + _LABEL_CHAR + r"+)\]:[ \t]*<?(?P<dest>[^\s>]+)")
_REFERENCE_USE = re.compile(r"\[(" + _LABEL_CHAR + r"*)\](?:\[(" + _LABEL_CHAR + r"*)\]|(?![(:]))")
_IMAGE = re.compile(r"!\[[^\]]*\](?:\([^)]*\)|\[[^\]]*\])")
_LINK = re.compile(r"\[([^\]]*)\](?:\([^)]*\)|\[[^\]]*\])")
_HTML_TAG = re.compile(r"<[^>]+>")
_EMPHASIS_UNDERSCORES = re.compile(r"(?<![\w\\])_+(?=\w)|(?<=\w)_+(?!\w)")
_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")


@dataclass(frozen=True)
class RepoLink:
    line: int
    url: str
    kind: str
    ref: str
    path: str
    query: str
    fragment: str | None


def _visible_lines(text: str) -> list[str]:
    """Return the document's lines with HTML comments and fenced code blanked.

    Neither renders as Markdown on GitHub, so a heading or link inside one does
    not exist on the page. Line numbers are kept. An unclosed comment or fence
    runs to the end of the document.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _HTML_COMMENT.sub(lambda match: "\n" * match.group().count("\n"), text)
    visible: list[str] = []
    fence: str | None = None
    for line in text.split("\n"):
        if fence is None:
            opening = _FENCE_OPEN.match(line)
            if opening and not (opening["fence"][0] == "`" and "`" in opening["info"]):
                fence = opening["fence"]
                visible.append("")
                continue
            visible.append(line)
            continue
        stripped = line.strip()
        if stripped and set(stripped) == {fence[0]} and len(stripped) >= len(fence):
            fence = None
        visible.append("")
    return visible


def _label(text: str) -> str:
    return " ".join(text.split()).casefold()


def _parse_link(line: int, match: re.Match[str]) -> RepoLink:
    url = match.group().rstrip(".,;:!?*_~")
    rest = url[match.start("rest") - match.start() :]
    rest, hash_mark, fragment = rest.partition("#")
    rest, _, query = rest.partition("?")
    ref, _, path = rest.partition("/")
    return RepoLink(
        line=line,
        url=url,
        kind=match["kind"],
        ref=unquote(ref),
        path=unquote(path),
        query=query,
        fragment=unquote(fragment) if hash_mark else None,
    )


def repository_links(markdown: str) -> list[RepoLink]:
    """Every link to a file or folder of this repository that GitHub renders.

    That is the destination of an inline link, an autolink, a bare URL, an HTML
    link, or a reference definition that some link uses. Link text, code, HTML
    comments and unused reference definitions do not count.
    """
    rendered: list[tuple[int, str]] = []
    definitions: list[tuple[int, str, str]] = []
    used_labels: set[str] = set()
    for number, line in enumerate(_visible_lines(markdown), start=1):
        line = _CODE_SPAN.sub("", line)
        definition = _REFERENCE_DEFINITION.match(line)
        if definition:
            definitions.append((number, _label(definition.group(1)), definition["dest"]))
            continue
        for use in _REFERENCE_USE.finditer(line):
            used_labels.add(_label(use.group(2) or use.group(1)))
        rendered.append((number, _LINK_TEXT.sub("", line)))
    rendered += [(number, dest) for number, label, dest in definitions if label in used_labels]
    return [
        _parse_link(number, match)
        for number, text in sorted(rendered)
        for match in _REPO_LINK.finditer(text)
    ]


def _plain_heading_text(raw: str) -> str:
    """The text GitHub shows for a heading's inline Markdown."""

    def inline(segment: str) -> str:
        segment = _IMAGE.sub("", segment)
        segment = _LINK.sub(r"\1", segment)
        segment = _HTML_TAG.sub("", segment)
        segment = _EMPHASIS_UNDERSCORES.sub("", segment)
        return html.unescape(_ESCAPE.sub(r"\1", segment))

    parts: list[str] = []
    position = 0
    for span in _CODE_SPAN.finditer(raw):
        parts.append(inline(raw[position : span.start()]))
        code = span.group(2)
        if len(code) > 2 and code[0] == code[-1] == " " and code.strip():
            code = code[1:-1]
        parts.append(code)
        position = span.end()
    parts.append(inline(raw[position:]))
    return "".join(parts).strip()


def github_slug(heading: str) -> str:
    """GitHub's anchor for a heading's text, before duplicate numbering."""
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def heading_anchors(markdown: str) -> dict[str, str]:
    """Map each fragment GitHub renders for this Markdown to its source heading."""
    anchors: dict[str, str] = {}
    occurrences: dict[str, int] = {}

    def add(heading: str) -> None:
        text = _plain_heading_text(heading)
        base = slug = github_slug(text)
        while slug in occurrences:
            occurrences[base] += 1
            slug = f"{base}-{occurrences[base]}"
        occurrences[slug] = 0
        anchors[slug] = text

    paragraph: list[str] = []
    for line in _visible_lines(markdown):
        atx = _ATX_HEADING.match(line)
        if atx:
            add(_ATX_CLOSING.sub("", (atx.group(2) or "").strip()))
            paragraph = []
        elif paragraph and _SETEXT_UNDERLINE.match(line):
            add(" ".join(part.strip() for part in paragraph))
            paragraph = []
        elif not line.strip() or _NOT_PARAGRAPH.match(line):
            paragraph = []
        elif paragraph or not line.startswith("    "):
            paragraph.append(line)
        for explicit in _EXPLICIT_ANCHOR.finditer(_CODE_SPAN.sub("", line)):
            anchors.setdefault(explicit.group(1), f'<a id="{explicit.group(1)}">')
    return anchors


def _resolve(root: Path, path: str, kind: str) -> tuple[Path | None, str | None]:
    """Find *path* under *root* with exactly the case GitHub would need."""
    if kind == "tree":
        path = path.rstrip("/")
    parts = path.split("/")
    if not path or any(part in {"", ".", ".."} for part in parts):
        return None, f"{path!r} is not a plain repository path"
    current = root
    for part in parts:
        try:
            names = os.listdir(current)
        except OSError:
            return None, f"{path} does not exist in this checkout"
        if part not in names:
            return None, f"{path} does not exist in this checkout"
        current = current / part
        if current.is_symlink():
            return None, f"{path} goes through a symlink, which GitHub does not follow"
    if kind == "blob" and not current.is_file():
        return None, f"{path} is not a file in this checkout"
    if kind == "tree" and not current.is_dir():
        return None, f"{path} is not a folder in this checkout"
    return current, None


def link_problems(link: RepoLink, root: Path, source: str = TEMPLATE_PATH) -> list[str]:
    """Explain why *link* would not open its target heading on main, if it would not."""
    where = f"{source}:{link.line}: {link.url}"
    if link.ref != DEFAULT_BRANCH:
        return [
            f"{where}: points at {link.ref!r}; link to {DEFAULT_BRANCH} so this checkout "
            "shows what the link opens"
        ]
    if link.query:
        return [f"{where}: has a query string, so GitHub may not render the file's headings"]
    target, problem = _resolve(root, link.path, link.kind)
    if problem:
        return [f"{where}: {problem}"]
    if link.fragment is None:
        return []
    if not link.fragment:
        return [f"{where}: has an empty fragment"]
    if link.kind != "blob" or target.suffix.lower() not in _MARKDOWN_SUFFIXES:
        return [
            f"{where}: fragment #{link.fragment} is not on a Markdown file, so it cannot be checked"
        ]
    anchors = heading_anchors(target.read_text(encoding="utf-8-sig"))
    if link.fragment in anchors:
        return []
    known = ", ".join(f"#{slug}" for slug in anchors) or "none"
    return [f"{where}: {link.path} has no heading with anchor #{link.fragment} (anchors: {known})"]


def guidance_problems(
    template: str, root: Path, path: str, fragment: str, source: str = TEMPLATE_PATH
) -> list[str]:
    """Check that *template* links to path#fragment on main and that the anchor exists."""
    links = [
        link
        for link in repository_links(template)
        if link.kind == "blob" and link.path == path and link.fragment == fragment
    ]
    if not links:
        return [
            f"{source}: no link to https://github.com/{REPOSITORY}/blob/{DEFAULT_BRANCH}/"
            f"{path}#{fragment}. The changelog guidance needs it, and a pull request "
            "description resolves relative links against the pull request URL."
        ]
    return [problem for link in links for problem in link_problems(link, root, source)]


def _template() -> str:
    return (REPO_ROOT / TEMPLATE_PATH).read_text(encoding="utf-8-sig")


@pytest.mark.parametrize(
    ("path", "fragment"),
    CHANGELOG_GUIDANCE,
    ids=[f"{path}#{fragment}" for path, fragment in CHANGELOG_GUIDANCE],
)
def test_changelog_guidance_link_opens_its_heading(path, fragment):
    problems = guidance_problems(_template(), REPO_ROOT, path, fragment)
    assert not problems, "\n".join(problems)


def test_every_same_repository_link_in_the_template_resolves():
    links = repository_links(_template())
    problems = [problem for link in links for problem in link_problems(link, REPO_ROOT)]
    assert not problems, "\n".join(problems)


# The checks above are only as strong as the parsing behind them. Each case
# below is one way a broken link could otherwise pass.


def _anchors(markdown: str) -> list[str]:
    return list(heading_anchors(markdown))


@pytest.mark.parametrize(
    ("heading", "anchor"),
    [
        ("## Submitting Changes", "submitting-changes"),
        ("## Changelog entries", "changelog-entries"),
        ("## Repo Map: Canonical vs Legacy Paths", "repo-map-canonical-vs-legacy-paths"),
        ("### The `proxy.py` situation", "the-proxypy-situation"),
        ("## [1.29.0] — 2026-09-21", "1290--2026-09-21"),
        ("## Legacy paths — do not add code here", "legacy-paths--do-not-add-code-here"),
        ("## Changelog entries ##", "changelog-entries"),
        ("   ## Changelog entries", "changelog-entries"),
        ("## [Changelog](https://example.com) entries", "changelog-entries"),
        ("## **Changelog** _entries_", "changelog-entries"),
        ("## `__init__` and __init__", "__init__-and-init"),
        ("## Fish &amp; chips", "fish--chips"),
    ],
)
def test_heading_anchor_matches_github(heading, anchor):
    assert _anchors(heading) == [anchor]


def test_setext_heading_has_an_anchor_but_a_rule_after_a_blank_line_does_not():
    assert _anchors("Changelog entries\n-----------------\n") == ["changelog-entries"]
    assert _anchors("Changelog entries\n\n---\n") == []
    assert _anchors("- Changelog entries\n---\n") == []


def test_repeated_heading_anchors_are_numbered_like_github():
    markdown = "## Notes\n\n## Notes\n\n## Notes-1\n"
    assert _anchors(markdown) == ["notes", "notes-1", "notes-1-1"]


@pytest.mark.parametrize(
    "markdown",
    [
        "```\n## Changelog entries\n```\n",
        "~~~markdown\n## Changelog entries\n~~~\n",
        "````\n```\n## Changelog entries\n````\n",
        "```\n## Changelog entries\n",
        "<!--\n## Changelog entries\n-->\n",
        "<!-- ## Changelog entries -->\n",
        "    ## Changelog entries\n",
        "    Changelog entries\n    ---\n",
        '`<a id="changelog-entries"></a>`\n',
    ],
    ids=[
        "backtick-fence",
        "tilde-fence",
        "longer-fence",
        "unclosed-fence",
        "comment-block",
        "inline-comment",
        "indented-code",
        "indented-code-setext",
        "code-span-anchor",
    ],
)
def test_text_that_github_does_not_render_as_a_heading_has_no_anchor(markdown):
    assert "changelog-entries" not in heading_anchors(markdown)


def test_explicit_html_anchor_counts():
    assert "changelog-entries" in heading_anchors('<a id="changelog-entries"></a>\n\nText\n')


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "AGENTS.md").write_text("# Title\n\n## Changelog entries\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("## Setup\n", encoding="utf-8")
    (tmp_path / "script.py").write_text("print()\n", encoding="utf-8")
    return tmp_path


_GOOD = "https://github.com/tokenpak/tokenpak/blob/main/AGENTS.md#changelog-entries"


@pytest.mark.parametrize(
    "template",
    [
        f"See [AGENTS.md]({_GOOD}).",
        f"See <{_GOOD}>.",
        f"See {_GOOD}.",
        f"See [AGENTS.md][guide].\n\n[guide]: {_GOOD}",
        f'See [Guide].\n\n[guide]: <{_GOOD}> "AGENTS.md"',
        f'See <a href="{_GOOD}">AGENTS.md</a>.',
        "See [AGENTS.md](HTTPS://GitHub.com/TokenPak/TokenPak/blob/main/AGENTS.md#changelog-entries).",
    ],
    ids=["inline", "autolink", "bare", "reference", "shortcut-reference", "html", "host-case"],
)
def test_guidance_link_forms_that_render_are_accepted(tmp_path, template):
    assert guidance_problems(template, _repo(tmp_path), "AGENTS.md", "changelog-entries") == []


@pytest.mark.parametrize(
    "template",
    [
        "Nothing here.",
        "See [AGENTS.md](../AGENTS.md#changelog-entries).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/blob/main/AGENTS.md).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/blob/main/AGENTS.md#changelog).",
        "See [AGENTS.md](https://github.com/other/tokenpak/blob/main/AGENTS.md#changelog-entries).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/tree/main/AGENTS.md#changelog-entries).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/edit/main/AGENTS.md#changelog-entries).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/raw/main/AGENTS.md#changelog-entries).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/blame/main/AGENTS.md#changelog-entries).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/BLOB/main/AGENTS.md#changelog-entries).",
        f"<!-- See [AGENTS.md]({_GOOD}). -->",
        f"<!--\nSee [AGENTS.md]({_GOOD}).\n-->",
        f"```\nSee [AGENTS.md]({_GOOD}).\n```",
        f"See `[AGENTS.md]({_GOOD})`.",
        f"See [{_GOOD}](https://example.com).",
        f"See AGENTS.md.\n\n[guide]: {_GOOD}",
    ],
    ids=[
        "missing",
        "relative",
        "no-fragment",
        "other-fragment",
        "other-repository",
        "tree-link",
        "edit-link",
        "raw-link",
        "blame-link",
        "uppercase-kind",
        "inline-comment",
        "comment-block",
        "fenced",
        "code-span",
        "only-in-link-text",
        "unused-reference",
    ],
)
def test_template_without_a_rendered_guidance_link_fails(tmp_path, template):
    problems = guidance_problems(template, _repo(tmp_path), "AGENTS.md", "changelog-entries")
    assert len(problems) == 1
    assert "no link to https://github.com/tokenpak/tokenpak/blob/main/AGENTS.md" in problems[0]


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("blob/main/AGENTS.md#changelog", "has no heading with anchor #changelog"),
        ("blob/main/AGENTS.md#Changelog-entries", "has no heading with anchor"),
        ("blob/main/AGENTS.md#", "empty fragment"),
        ("blob/v1.0.0/AGENTS.md#changelog-entries", "points at 'v1.0.0'"),
        ("blob/main/AGENTS.md?plain=1#changelog-entries", "query string"),
        ("blob/main/agents.md#changelog-entries", "does not exist"),
        ("blob/main/MISSING.md#changelog-entries", "does not exist"),
        ("blob/main/docs/../AGENTS.md#changelog-entries", "not a plain repository path"),
        ("blob/main/docs#setup", "not a file"),
        ("tree/main/docs#setup", "not on a Markdown file"),
        ("blob/main/script.py#L1", "not on a Markdown file"),
        ("tree/main/AGENTS.md", "not a folder"),
    ],
)
def test_broken_link_is_reported_with_its_line(tmp_path, url, reason):
    template = f"Intro\n\nSee [the guide](https://github.com/tokenpak/tokenpak/{url}).\n"
    (link,) = repository_links(template)
    (problem,) = link_problems(link, _repo(tmp_path), "TEMPLATE.md")
    assert problem.startswith(f"TEMPLATE.md:3: https://github.com/tokenpak/tokenpak/{url}: ")
    assert reason in problem


@pytest.mark.parametrize(
    ("link_path", "target"),
    [("LINKED.md", "AGENTS.md"), ("linked/guide.md", "docs")],
    ids=["file", "folder"],
)
def test_link_through_a_symlink_is_reported(tmp_path, link_path, target):
    root = _repo(tmp_path)
    try:
        (root / link_path.split("/")[0]).symlink_to(root / target)
    except OSError:
        pytest.skip("this platform cannot create symlinks")
    (link,) = repository_links(f"https://github.com/tokenpak/tokenpak/blob/main/{link_path}")
    (problem,) = link_problems(link, root)
    assert "symlink" in problem


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
def test_line_numbers_and_headings_survive_each_newline_style(newline):
    template = newline.join(["Intro", "<!--", "hidden", "-->", f"See {_GOOD}.", ""])
    assert [link.line for link in repository_links(template)] == [5]
    target = newline.join(["# Title", "", "## Changelog entries", ""])
    assert "changelog-entries" in heading_anchors(target)


def test_links_that_resolve_are_not_reported(tmp_path):
    root = _repo(tmp_path)
    template = (
        f"{_GOOD}\n"
        "https://github.com/tokenpak/tokenpak/blob/main/docs/guide.md#setup\n"
        "https://github.com/tokenpak/tokenpak/tree/main/docs/\n"
        "https://github.com/tokenpak/tokenpak/blob/main/script.py\n"
        "https://github.com/tokenpak/tokenpak/pull/545\n"
    )
    links = repository_links(template)
    assert [link.line for link in links] == [1, 2, 3, 4]
    assert [problem for link in links for problem in link_problems(link, root)] == []

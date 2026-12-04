# SPDX-License-Identifier: Apache-2.0
"""The pull request template's changelog guidance links must land on real headings.

The template's changelog checklist item sends contributors to two sections: the
changelog step under "Submitting Changes" in CONTRIBUTING.md and "Changelog
entries" in AGENTS.md. Both are absolute links to the files on main, because a
template fills a pull request description, where a relative link resolves
against the pull request URL and returns 404. Nothing else checks an absolute
link, so renaming or removing either heading would quietly leave the link
opening the top of the file instead of the guidance.

These tests parse the template and the linked files as CommonMark with
markdown-it-py, as GitHub's renderer does, plus GitHub's table, strikethrough
and bare-URL autolink extensions. They take the destination of every link that
GitHub renders to a file of this repository, resolve its path against this
checkout and its fragment against the anchors GitHub generates for the
target's Markdown headings, and require both changelog guidance links to be
present, so deleting a link cannot make them pass. They read local files only.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

import pytest
from markdown_it import MarkdownIt

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_PATH = ".github/PULL_REQUEST_TEMPLATE.md"
REPOSITORY = "tokenpak/tokenpak"
DEFAULT_BRANCH = "main"

# The changelog guidance the template must keep linking to, as (path, fragment).
CHANGELOG_GUIDANCE = (
    ("CONTRIBUTING.md", "submitting-changes"),
    ("AGENTS.md", "changelog-entries"),
)

_MARKDOWN = MarkdownIt("commonmark").enable(["table", "strikethrough"])
_MARKDOWN_SUFFIXES = {".md", ".markdown"}

# Host, owner and repository are case-insensitive on GitHub; the rest is not.
_REPO_LINK = re.compile(
    r"(?i:https?://(?:www\.)?github\.com/" + re.escape(REPOSITORY) + r")"
    r"/(?P<kind>blob|tree)/(?P<rest>.*)",
    re.DOTALL,
)
# GitHub autolinks a bare URL whose scheme does not follow a letter, and a bare
# "www." after whitespace, "*", "_", "~" or "(". The URL runs to whitespace or "<".
_BARE_URL = re.compile(r"(?<![A-Za-z])(?i:https?)://[^\s<]+|(?<![^\s*_~(])www\.[^\s<]+")
_TRAILING_ENTITY = re.compile(r"&[A-Za-z]+;$")


@dataclass(frozen=True)
class RepoLink:
    line: int
    url: str
    kind: str
    ref: str
    path: str
    has_query: bool
    fragment: str | None


def _trim_bare_url(url: str) -> str:
    """Drop the trailing characters GitHub leaves out of a bare URL's link."""
    while url:
        if url[-1] in "?!.,:*_~'\"":
            url = url[:-1]
        elif url[-1] == ";":
            entity = _TRAILING_ENTITY.search(url)
            url = url[: entity.start()] if entity else url[:-1]
        elif url[-1] == ")" and url.count(")") > url.count("("):
            url = url[:-1]
        else:
            break
    return url


class _HtmlLinks(HTMLParser):
    """Collect the href of each <a> tag GitHub renders from raw HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[tuple[int, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        href = dict(attrs).get("href")
        if tag == "a" and href:
            self.hrefs.append((self.getpos()[0] - 1, href))


def _html_hrefs(html: str, line: int) -> list[tuple[int, str]]:
    parser = _HtmlLinks()
    parser.feed(html)
    parser.close()
    return [(line + offset, href) for offset, href in parser.hrefs]


def _bare_urls(text: str, line: int, link_depth: int) -> list[tuple[int, str]]:
    """Links GitHub makes from bare URLs in plain text, which never happens inside a link."""
    if link_depth:
        return []
    urls = [_trim_bare_url(match.group()) for match in _BARE_URL.finditer(text)]
    return [(line, f"http://{url}" if url.startswith("www.") else url) for url in urls]


def _destinations(markdown: str) -> list[tuple[int, str]]:
    """The (line, href) of every link GitHub renders from *markdown*."""
    found: list[tuple[int, str]] = []
    line = 1
    for token in _MARKDOWN.parse(markdown):
        if token.map:
            line = token.map[0] + 1
        if token.type == "html_block":
            found += _html_hrefs(token.content, line)
        if token.type != "inline":
            continue
        inline_line, link_depth, text = line, 0, ""
        for child in token.children or []:
            if child.type in {"text", "text_special"}:
                text += child.content
                continue
            found += _bare_urls(text, inline_line, link_depth)
            text = ""
            if child.type in {"softbreak", "hardbreak"}:
                inline_line += 1
            elif child.type == "link_open":
                link_depth += 1
                found.append((inline_line, child.attrGet("href") or ""))
            elif child.type == "link_close":
                link_depth -= 1
            elif child.type == "image" and link_depth == 0:
                # GitHub wraps an image that is not inside a link in a link to its source.
                found.append((inline_line, child.attrGet("src") or ""))
            elif child.type == "html_inline":
                found += _html_hrefs(child.content, inline_line)
                inline_line += child.content.count("\n")
        found += _bare_urls(text, inline_line, link_depth)
    return found


def _parse_link(line: int, href: str) -> RepoLink | None:
    match = _REPO_LINK.fullmatch(href)
    if not match:
        return None
    rest, hash_mark, fragment = match["rest"].partition("#")
    rest, question_mark, _ = rest.partition("?")
    ref, _, path = rest.partition("/")
    return RepoLink(
        line=line,
        url=href,
        kind=match["kind"],
        ref=unquote(ref),
        path=unquote(path),
        has_query=bool(question_mark),
        fragment=unquote(fragment) if hash_mark else None,
    )


def repository_links(markdown: str) -> list[RepoLink]:
    """Every link GitHub renders from *markdown* to a file or folder of this repository."""
    parsed = (_parse_link(line, href) for line, href in _destinations(markdown))
    return [link for link in parsed if link is not None]


def github_slug(heading: str) -> str:
    """GitHub's anchor for a heading's text, before duplicate numbering."""
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def heading_anchors(markdown: str) -> dict[str, str]:
    """Map the anchor GitHub gives each Markdown heading to the heading's text."""
    anchors: dict[str, str] = {}
    occurrences: dict[str, int] = {}
    tokens = _MARKDOWN.parse(markdown)
    for heading, inline in zip(tokens, tokens[1:]):
        if heading.type != "heading_open":
            continue
        # The heading's rendered text: images and HTML tags add nothing, and
        # GitHub keeps a line break as a newline, which the anchor drops.
        text = "".join(
            "\n" if child.type in {"softbreak", "hardbreak"} else child.content
            for child in inline.children or []
            if child.type in {"text", "text_special", "code_inline", "softbreak", "hardbreak"}
        )
        base = slug = github_slug(text)
        while slug in occurrences:
            occurrences[base] += 1
            slug = f"{base}-{occurrences[base]}"
        occurrences[slug] = 0
        anchors[slug] = text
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
    if link.has_query:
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


# The checks above are only as strong as the parsing behind them. The expected
# results below match what GitHub's renderer produced for the same Markdown:
# pull request description rendering for links, repository file rendering for
# heading anchors.

_GOOD = "https://github.com/tokenpak/tokenpak/blob/main/AGENTS.md#changelog-entries"


@pytest.mark.parametrize(
    ("markdown", "anchors"),
    [
        ("## Submitting Changes", ["submitting-changes"]),
        ("## Changelog entries", ["changelog-entries"]),
        ("## Repo Map: Canonical vs Legacy Paths", ["repo-map-canonical-vs-legacy-paths"]),
        ("### The `proxy.py` situation", ["the-proxypy-situation"]),
        ("## [1.29.0] — 2026-09-21", ["1290--2026-09-21"]),
        ("## Changelog entries ##", ["changelog-entries"]),
        ("   ## Changelog entries", ["changelog-entries"]),
        ("## Changelog entries   ", ["changelog-entries"]),
        ("## [Changelog](https://example.com) entries", ["changelog-entries"]),
        ("## **Changelog** _entries_", ["changelog-entries"]),
        ("## <em>Changelog</em> entries", ["changelog-entries"]),
        ("## ~~Old~~ Changelog entries", ["old-changelog-entries"]),
        ("## `__init__` and __init__", ["__init__-and-init"]),
        ("## Changelog entries_", ["changelog-entries_"]),
        ("## ![x](x.png) Changelog entries", ["-changelog-entries"]),
        ("## Changelog&nbsp;entries", ["changelogentries"]),
        ("## Changelog :tada: entries", ["changelog-tada-entries"]),
        ("## Café entries", ["café-entries"]),
        ("Changelog entries\n---", ["changelog-entries"]),
        ("Changelog\nentries\n---", ["changelogentries"]),
        ("Changelog\\\nentries\n---", ["changelogentries"]),
        ("## Notes\n\n## Notes\n\n## Notes-1", ["notes", "notes-1", "notes-1-1"]),
        ("Changelog entries\n\n---", []),
        ("- Changelog entries\n---", []),
        ("    ## Changelog entries", []),
        ("Text\n\n    Changelog entries\n    ---", []),
        ("```\n## Changelog entries\n```", []),
        ("~~~markdown\n## Changelog entries\n~~~", []),
        ("````\n```\n## Changelog entries\n````", []),
        ("```\n## Changelog entries", []),
        ("<!--\n## Changelog entries\n-->", []),
        ("<div>\n## Changelog entries\n</div>", []),
        ('Text\n\n    <a id="changelog-entries"></a>', []),
        ('`<a id="changelog-entries"></a>`', []),
    ],
)
def test_heading_anchors_match_github(markdown, anchors):
    assert list(heading_anchors(markdown)) == anchors


def test_html_anchor_does_not_count_as_a_heading():
    # GitHub keeps an HTML anchor's id, but the guidance links point at
    # headings, so only Markdown headings count as link targets.
    assert heading_anchors('<a id="changelog-entries"></a>\n\n## Notes') == {"notes": "Notes"}


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "AGENTS.md").write_text("# Title\n\n## Changelog entries\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("## Setup\n", encoding="utf-8")
    (tmp_path / "script.py").write_text("print()\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    "template",
    [
        f"See [AGENTS.md]({_GOOD}).",
        f'See [AGENTS.md]({_GOOD} "title").',
        f"See [AGENTS.md](<{_GOOD}>).",
        f"See <{_GOOD}>.",
        f"See {_GOOD}.",
        f"See {_GOOD}_",
        f"See {_GOOD};",
        f"See ({_GOOD}).",
        f'See "{_GOOD}"',
        f"See *{_GOOD}*",
        f"See:{_GOOD}",
        f"See a={_GOOD}",
        "See www.github.com/tokenpak/tokenpak/blob/main/AGENTS.md#changelog-entries",
        "See HTTPS://GitHub.com/TokenPak/TokenPak/blob/main/AGENTS.md#changelog-entries",
        f"See [AGENTS.md][guide].\n\n[guide]: {_GOOD}",
        f'See [Guide].\n\n[guide]: <{_GOOD}> "AGENTS.md"',
        f'See <a href="{_GOOD}">AGENTS.md</a>.',
        f'<a href="https://example.com">{_GOOD}</a>',
        f"![AGENTS.md]({_GOOD})",
        f"\\[AGENTS.md\\]({_GOOD})",
        f"[AGENTS.md]({_GOOD}",
        f"| a |\n|---|\n| [AGENTS.md]({_GOOD}) |",
        f"- a\n  - [AGENTS.md]({_GOOD})",
        f"> [AGENTS.md]({_GOOD})",
        f"## [AGENTS.md]({_GOOD})",
    ],
    ids=[
        "inline",
        "inline-title",
        "angle-destination",
        "autolink",
        "bare",
        "bare-trailing-underscore",
        "bare-trailing-semicolon",
        "bare-in-parentheses",
        "bare-in-quotes",
        "bare-in-emphasis",
        "bare-after-colon",
        "bare-after-equals",
        "bare-www",
        "uppercase-scheme-and-host",
        "reference",
        "shortcut-reference",
        "html-link",
        "bare-inside-html-link-text",
        "image",
        "escaped-inline-link",
        "unclosed-inline-link",
        "table-cell",
        "nested-list",
        "blockquote",
        "heading",
    ],
)
def test_guidance_link_that_github_renders_is_accepted(tmp_path, template):
    assert guidance_problems(template, _repo(tmp_path), "AGENTS.md", "changelog-entries") == []


@pytest.mark.parametrize(
    "template",
    [
        "Nothing here.",
        "See [AGENTS.md](../AGENTS.md#changelog-entries).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/blob/main/AGENTS.md).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/blob/main/AGENTS.md#changelog).",
        f"See [AGENTS.md]({_GOOD}_).",
        "See [AGENTS.md](https://github.com/other/tokenpak/blob/main/AGENTS.md#changelog-entries).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/tree/main/AGENTS.md#changelog-entries).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/edit/main/AGENTS.md#changelog-entries).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/raw/main/AGENTS.md#changelog-entries).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/blame/main/AGENTS.md#changelog-entries).",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/BLOB/main/AGENTS.md#changelog-entries).",
        f"See [AGENTS.md](https://example.com/?next={_GOOD}).",
        f'See <a href="https://example.com" title="{_GOOD}">AGENTS.md</a>.',
        f"See [AGENTS.md][guide].\n\n[guide]: https://example.com\n[guide]: {_GOOD}",
        f"See AGENTS.md.\n\n[guide]: {_GOOD}",
        f"See [{_GOOD}](https://example.com).",
        f"[![AGENTS.md]({_GOOD})](https://example.com)",
        f"See x{_GOOD}",
        f"<!-- See [AGENTS.md]({_GOOD}). -->",
        f"<!--\nSee [AGENTS.md]({_GOOD}).\n-->",
        f'<!-- <a href="{_GOOD}">AGENTS.md</a> -->',
        f"```\nSee [AGENTS.md]({_GOOD}).\n```",
        f"See `[AGENTS.md]({_GOOD})`.",
        f"See `x\n[AGENTS.md]({_GOOD})` here.",
        f"See below.\n\n    [AGENTS.md]({_GOOD})",
        f'See below.\n\n    <a href="{_GOOD}">AGENTS.md</a>',
        f"<div>\n[AGENTS.md]({_GOOD})\n</div>",
        f"<div>\n{_GOOD}\n</div>",
    ],
    ids=[
        "missing",
        "relative",
        "no-fragment",
        "other-fragment",
        "trailing-underscore-in-destination",
        "other-repository",
        "tree-link",
        "edit-link",
        "raw-link",
        "blame-link",
        "uppercase-kind",
        "inside-another-links-query",
        "html-title-attribute",
        "duplicate-definition-first-wins",
        "unused-reference",
        "only-in-link-text",
        "image-inside-a-link",
        "bare-after-letter",
        "inline-comment",
        "comment-block",
        "html-link-in-comment",
        "fenced",
        "code-span",
        "multiline-code-span",
        "indented-code",
        "html-link-in-indented-code",
        "link-in-html-block",
        "bare-in-html-block",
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
        (
            "blob/main/AGENTS.md#changelog-entries_",
            "has no heading with anchor #changelog-entries_",
        ),
        ("blob/main/AGENTS.md#Changelog-entries", "has no heading with anchor"),
        ("blob/main/AGENTS.md#", "empty fragment"),
        ("blob/v1.0.0/AGENTS.md#changelog-entries", "points at 'v1.0.0'"),
        ("blob/main/AGENTS.md?plain=1#changelog-entries", "query string"),
        ("blob/main/AGENTS.md?#changelog-entries", "query string"),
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
    template = newline.join(
        ["Intro", "<!--", "hidden", "-->", "", f"See {_GOOD}", f"and [it]({_GOOD}).", ""]
    )
    assert [link.line for link in repository_links(template)] == [6, 7]
    target = newline.join(["# Title", "", "## Changelog entries", ""])
    assert "changelog-entries" in heading_anchors(target)


def test_links_that_resolve_are_not_reported(tmp_path):
    root = _repo(tmp_path)
    template = (
        f"{_GOOD}\n\n"
        "https://github.com/tokenpak/tokenpak/blob/main/docs/guide.md#setup\n\n"
        "https://github.com/tokenpak/tokenpak/tree/main/docs/\n\n"
        "https://github.com/tokenpak/tokenpak/blob/main/script.py\n\n"
        "https://github.com/tokenpak/tokenpak/pull/545\n"
    )
    links = repository_links(template)
    assert [link.line for link in links] == [1, 3, 5, 7]
    assert [problem for link in links for problem in link_problems(link, root)] == []

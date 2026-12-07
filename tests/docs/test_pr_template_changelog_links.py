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
markdown-it-py, plus GitHub's table and strikethrough extensions. GitHub also
autolinks bare URLs, wraps images in links, keeps sanitized raw HTML and the
ids in it, and reads footnotes, and markdown-it-py before 4.0 ends some HTML
comments where GitHub does not. The tests do not reproduce those steps, so they
accept only what they can confirm without them:

- A changelog guidance link counts only as a Markdown link (inline, reference
  or ``<autolink>``) to the file on main whose link text has an ASCII letter or
  digit and no raw HTML other than comments.
  No raw HTML other than comments may come before it in the template, and its
  block may not hold "[^" or, before the link, a "<" or the start of a bare URL
  ("://" or "www.") that markdown-it reads as text. Bare URLs, images and raw
  HTML links do not count, even where GitHub shows them.
- Its fragment, written without % escapes, must be the anchor GitHub gives a
  Markdown heading of the target file that holds no raw HTML and only
  characters whose part in the anchor is known (see _ANCHOR_CATEGORIES). No
  other heading may have the same anchor text, and no raw HTML other than
  comments, no front matter and no heading whose anchor is unsure may come
  before it, because GitHub numbers repeated anchors in order, keeps the ids
  of raw HTML elements and may show front matter as a table.
- Every other Markdown link to a file of this repository must resolve the same
  way. A URL of this repository in plain text, raw HTML or a footnote
  definition is reported, since GitHub may show it as a link these tests
  cannot check.

They read local files only.
"""

from __future__ import annotations

import html
import os
import re
import unicodedata
from dataclasses import dataclass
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
# This repository's GitHub URL, also with backslashes or repeated slashes.
_REPO_URL = re.compile(
    r"github\.com[/\\]+" + r"[/\\]+".join(re.escape(part) for part in REPOSITORY.split("/")),
    re.IGNORECASE,
)
# HTML comments that every markdown-it-py version, GitHub and browsers end at
# the same "-->": no "--" inside and no "<!-->" or "<!--->" shorthand.
_COMMENTS = re.compile(r"\s*(?:<!--(?!-?>)(?:(?!--).)*-->\s*)+", re.DOTALL)
# GitHub reads "[^label]" as a footnote: a reference links to the footnote, and
# a definition is moved to the end of the page or dropped if nothing cites it.
_FOOTNOTE = re.compile(r"\[\^")
# GitHub autolinks a bare URL with all that follows up to a space or "<", so a
# link right after one in its block, even past emphasis or code, is swallowed.
_URL_START = re.compile(r"://|www\.", re.IGNORECASE)
# Characters outside ASCII that GitHub's anchors keep or drop the way
# github_slug does: caseless or lowercase letters, digits, letter numbers,
# punctuation other than connectors, spaces and symbols other than "So". GitHub
# keeps marks, joiners, connectors and letter-like symbols that Python's \w
# drops, drops other numbers that \w keeps, and lowercases some letters
# differently, so a heading with any other character has no checked anchor.
_ANCHOR_CATEGORIES = {"Ll", "Lm", "Lo", "Nd", "Nl", "Pd", "Ps", "Pe", "Pi", "Pf", "Po", "Sm"}
_ANCHOR_CATEGORIES |= {"Sc", "Sk", "Zs"}
# GitHub's file view may show a block that opens with "---" on line 1 as front
# matter, a table, where markdown-it reads a rule and maybe a heading.
_FRONT_MATTER = re.compile(r"---[ \t]*(?:\n|\r|$)")


@dataclass(frozen=True)
class RepoLink:
    line: int
    url: str
    kind: str
    ref: str
    path: str
    has_query: bool
    fragment: str | None
    # A Markdown text link that GitHub shows where markdown-it puts it.
    confirmed: bool


@dataclass(frozen=True)
class Heading:
    line: int
    # None when raw HTML in the heading leaves its text on GitHub unsure.
    text: str | None
    # The anchor before GitHub numbers a repeat, and the anchor itself.
    base: str | None
    anchor: str | None


def _is_comment(raw_html: str) -> bool:
    return _COMMENTS.fullmatch(raw_html) is not None


def _names_repository(text: str) -> bool:
    """Whether *text* holds this repository's GitHub URL, after HTML and URL decoding."""
    decoded = re.sub(r"[\t\n\r]", "", unquote(html.unescape(text)))
    return _REPO_URL.search(decoded) is not None


def _has_link_text(children: list, start: int) -> bool:
    """Whether the link opened at ``children[start]`` shows an ASCII letter or digit.

    Raw HTML in the link text, such as another <a>, may take the text out of the
    link, and some letters outside ASCII are blank, so neither counts.
    """
    text = ""
    for child in children[start + 1 :]:
        if child.type == "link_close":
            break
        if child.type == "html_inline" and not _is_comment(child.content):
            return False
        if child.type in {"text", "text_special", "code_inline"}:
            text += child.content
    return any(char.isascii() and char.isalnum() for char in text)


def _read_template(markdown: str) -> tuple[list[tuple[int, str, bool]], list[tuple[int, str]]]:
    """Read *markdown* as a pull request description.

    Returns the (line, href, confirmed) of each Markdown link and of each image,
    which GitHub wraps in a link to its source, and the (line, form) of each URL
    of this repository that GitHub may show as a link outside them.
    """
    links: list[tuple[int, str, bool]] = []
    unchecked: list[tuple[int, str]] = []
    env: dict = {}
    tokens = _MARKDOWN.parse(markdown, env)
    raw_html = False
    line = 1
    for token in tokens:
        if token.map:
            line = token.map[0] + 1
        if token.type == "html_block" and not _is_comment(token.content):
            raw_html = True
            if _names_repository(token.content):
                unchecked.append((line, "raw HTML"))
        if token.type != "inline":
            continue
        # GitHub may read a "<" that markdown-it reads as text as the start of
        # an HTML comment, "[^" as a footnote, and a bare URL as taking the link.
        footnote = _FOOTNOTE.search(token.content) is not None
        children = token.children or []
        # Text so far in the block, and the part of it outside links, where
        # GitHub autolinks bare URLs.
        inline_line, link_depth, text, before, before_outside = line, 0, "", "", ""
        for index, child in enumerate(children):
            if child.type in {"text", "text_special"}:
                text += child.content
                before += child.content
                before_outside += "" if link_depth else child.content
                continue
            if link_depth == 0 and _names_repository(text):
                unchecked.append((inline_line, "plain text"))
            text = ""
            if child.type in {"softbreak", "hardbreak"}:
                inline_line += 1
            elif child.type == "html_inline":
                if not _is_comment(child.content):
                    raw_html = True
                    if _names_repository(child.content):
                        unchecked.append((inline_line, "raw HTML"))
                inline_line += child.content.count("\n")
            elif child.type == "link_open":
                link_depth += 1
                unsure = footnote or "<" in before or _URL_START.search(before_outside) is not None
                confirmed = not (raw_html or unsure) and _has_link_text(children, index)
                links.append((inline_line, child.attrGet("href") or "", confirmed))
            elif child.type == "link_close":
                link_depth -= 1
            elif child.type == "image" and link_depth == 0:
                links.append((inline_line, child.attrGet("src") or "", False))
        if link_depth == 0 and _names_repository(text):
            unchecked.append((inline_line, "plain text"))
    for label, reference in env.get("references", {}).items():
        target = f"{reference.get('href', '')} {reference.get('title', '')}"
        if label.startswith("^") and _names_repository(target):
            unchecked.append(((reference.get("map") or [-1])[0] + 1, "a footnote definition"))
    return links, unchecked


def _parse_link(line: int, href: str, confirmed: bool) -> RepoLink | None:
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
        fragment=fragment if hash_mark else None,
        confirmed=confirmed,
    )


def repository_links(markdown: str) -> list[RepoLink]:
    """Each Markdown link or image in *markdown* to a file or folder of this repository."""
    links, _ = _read_template(markdown)
    parsed = (_parse_link(line, href, confirmed) for line, href, confirmed in links)
    return [link for link in parsed if link is not None]


def unchecked_urls(markdown: str, source: str = TEMPLATE_PATH) -> list[str]:
    """Report each URL of this repository outside Markdown links and images."""
    _, unchecked = _read_template(markdown)
    return [
        f"{source}:{line}: a URL of {REPOSITORY} in {form}, where GitHub may show a link "
        "that this test cannot check; write it as a Markdown link"
        for line, form in unchecked
    ]


def _anchor_is_certain(text: str) -> bool:
    """Whether GitHub's anchor for *text* is the one github_slug gives."""
    return all(
        char.isascii()
        or (unicodedata.category(char) in _ANCHOR_CATEGORIES and char.lower() == char)
        for char in text
    )


def github_slug(heading: str) -> str:
    """GitHub's anchor for a heading's text, before duplicate numbering."""
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def read_headings(markdown: str) -> tuple[list[Heading], int | None]:
    """Each Markdown heading with GitHub's anchor, and the first line from which
    GitHub may give an anchor to something this module does not see.

    That line is the first of possible front matter, of raw HTML other than
    comments, or of a heading that holds raw HTML or a character whose part in
    the anchor is unsure.
    """
    headings: list[Heading] = []
    unsure_line: int | None = 1 if _FRONT_MATTER.match(markdown) else None
    occurrences: dict[str, int] = {}
    tokens = _MARKDOWN.parse(markdown)
    line = 1
    for index, token in enumerate(tokens):
        if token.map:
            line = token.map[0] + 1
        children = token.children or []
        html_tokens = [child.content for child in children if child.type == "html_inline"]
        if token.type == "html_block":
            html_tokens.append(token.content)
        if unsure_line is None and not all(map(_is_comment, html_tokens)):
            unsure_line = line
        if token.type != "heading_open":
            continue
        inline = tokens[index + 1].children or []
        # The heading's rendered text: images add nothing, and GitHub keeps a
        # line break as a newline, which the anchor drops.
        text = "".join(
            "\n" if child.type in {"softbreak", "hardbreak"} else child.content
            for child in inline
            if child.type in {"text", "text_special", "code_inline", "softbreak", "hardbreak"}
        )
        # GitHub prints some tags as text and drops others from the anchor.
        if any(child.type == "html_inline" for child in inline) or not _anchor_is_certain(text):
            headings.append(Heading(line, None, None, None))
            unsure_line = line if unsure_line is None else unsure_line
            continue
        base = slug = github_slug(text)
        while slug in occurrences:
            occurrences[base] += 1
            slug = f"{base}-{occurrences[base]}"
        occurrences[slug] = 0
        headings.append(Heading(line, text, base, slug))
    return headings, unsure_line


def heading_anchors(markdown: str) -> dict[str, str]:
    """Map the anchor GitHub gives each Markdown heading without raw HTML to its text."""
    headings, _ = read_headings(markdown)
    return {heading.anchor: heading.text for heading in headings if heading.anchor is not None}


def _anchor_problems(markdown: str, path: str, fragment: str, where: str) -> list[str]:
    """Explain why #fragment might not open one known heading of *markdown*."""
    headings, unsure_line = read_headings(markdown)
    match = next((heading for heading in headings if heading.anchor == fragment), None)
    if match is None:
        known = ", ".join(f"#{h.anchor}" for h in headings if h.anchor is not None) or "none"
        return [f"{where}: {path} has no heading with anchor #{fragment} (anchors: {known})"]
    if unsure_line is not None and unsure_line < match.line:
        return [
            f"{where}: {path}:{unsure_line} has raw HTML, front matter or a heading whose "
            f"anchor is unsure before the heading at line {match.line}, so GitHub may give "
            f"#{fragment} to another element"
        ]
    repeats = [str(heading.line) for heading in headings if heading.base == match.base]
    if len(repeats) > 1:
        return [
            f"{where}: {path} has {len(repeats)} headings with the anchor #{match.base} "
            f"(lines {', '.join(repeats)}); GitHub numbers the repeats in order, so the "
            "linked heading must be the only one"
        ]
    return []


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
    if "%" in link.fragment:
        return [f"{where}: write fragment #{link.fragment} as the anchor itself, without % escapes"]
    if link.kind != "blob" or target.suffix.lower() not in _MARKDOWN_SUFFIXES:
        return [
            f"{where}: fragment #{link.fragment} is not on a Markdown file, so it cannot be checked"
        ]
    markdown = target.read_text(encoding="utf-8-sig")
    return _anchor_problems(markdown, link.path, link.fragment, where)


def guidance_problems(
    template: str, root: Path, path: str, fragment: str, source: str = TEMPLATE_PATH
) -> list[str]:
    """Check that *template* links to path#fragment on main and that the anchor holds."""
    links = [
        link
        for link in repository_links(template)
        if link.confirmed
        and link.kind == "blob"
        and link.path == path
        and link.fragment == fragment
    ]
    if not links:
        return [
            f"{source}: no Markdown link to https://github.com/{REPOSITORY}/blob/"
            f"{DEFAULT_BRANCH}/{path}#{fragment} that this test can confirm GitHub shows. "
            "The changelog guidance needs one with ASCII link text, with no raw HTML other than "
            "comments before it, no footnote in its block and no bare URL before it in its "
            "block, and a pull request description resolves relative links against the "
            "pull request URL."
        ]
    return [problem for link in links for problem in link_problems(link, root, source)]


def template_problems(template: str, root: Path, source: str = TEMPLATE_PATH) -> list[str]:
    """Check every link of *template* to this repository."""
    links = repository_links(template)
    problems = [problem for link in links for problem in link_problems(link, root, source)]
    return problems + unchecked_urls(template, source)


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
    problems = template_problems(_template(), REPO_ROOT)
    assert not problems, "\n".join(problems)


# The checks above are only as strong as the parsing behind them. Each case
# below notes what GitHub's renderer produced for the same Markdown: pull
# request description rendering for links, repository file rendering for
# heading anchors.

_GOOD = "https://github.com/tokenpak/tokenpak/blob/main/AGENTS.md#changelog-entries"
_GUIDANCE = "Changelog entries"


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
        ("## ~~Old~~ Changelog entries", ["old-changelog-entries"]),
        ("## `__init__` and __init__", ["__init__-and-init"]),
        ("## Changelog entries_", ["changelog-entries_"]),
        ("## ![x](x.png) Changelog entries", ["-changelog-entries"]),
        ("## Changelog&nbsp;entries", ["changelogentries"]),
        ("## Changelog :tada: entries", ["changelog-tada-entries"]),
        ("## Café entries", ["café-entries"]),
        ("## $Changelog entries$", ["changelog-entries"]),
        ("## Changelog entries[^1]\n\n[^1]: note", ["changelog-entries1"]),
        ("> ## Changelog entries", ["changelog-entries"]),
        ("- ## Changelog entries", ["changelog-entries"]),
        ("Changelog entries\n---", ["changelog-entries"]),
        ("Changelog\nentries\n---", ["changelogentries"]),
        ("Changelog\\\nentries\n---", ["changelogentries"]),
        ("## Notes\n\n## Notes\n\n## Notes-1", ["notes", "notes-1", "notes-1-1"]),
        ("## Notesé日本ʰ٣ⅷßx", ["notesé日本ʰ٣ⅷßx"]),
        ("## Notes—«»“”¿·±€ˆ\u00a0\u2003x", ["notesˆx"]),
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


# GitHub's anchor for each heading, from its renderer. The tag filter prints the
# first nine tags as text; the sanitizer drops the others and keeps their text.
_RAW_HTML_HEADINGS = [
    (f"## <{tag}>{_GUIDANCE}</{tag}>", f"{tag}changelog-entries{tag}")
    for tag in (
        "script",
        "style",
        "textarea",
        "title",
        "xmp",
        "iframe",
        "noembed",
        "noframes",
        "plaintext",
    )
] + [
    (f"## <em>{_GUIDANCE}</em>", "changelog-entries"),
    (f"## <foo>{_GUIDANCE}</foo>", "changelog-entries"),
    (f"## <noscript>{_GUIDANCE}</noscript>", "changelog-entries"),
    (f'## <a href="https://example.com">{_GUIDANCE}</a>', "changelog-entries"),
    (f'## <img alt="x" src="x.png"> {_GUIDANCE}', "-changelog-entries"),
    ("## Changelog <!-- x --> entries", "changelog--entries"),
    ("## Changelog <!-- x -->entries", "changelog-entries"),
]


@pytest.mark.parametrize(("markdown", "github_anchor"), _RAW_HTML_HEADINGS)
def test_heading_with_raw_html_has_no_anchor_to_check(tmp_path, markdown, github_anchor):
    assert heading_anchors(markdown) == {}
    (tmp_path / "AGENTS.md").write_text(f"# Title\n\n{markdown}\n", encoding="utf-8")
    for anchor in {github_anchor, "changelog-entries"}:
        (link,) = repository_links(f"[it](<{_GOOD.partition('#')[0]}#{anchor}>)")
        (problem,) = link_problems(link, tmp_path)
        assert f"has no heading with anchor #{anchor} (anchors: #title)" in problem


# GitHub's anchor for "## Notes<c>x" with each character that github_slug may
# read differently: uppercase letters outside ASCII, other numbers, letter-like
# symbols and other "So", marks, format characters and connectors.
_UNSURE_CHARACTERS = [
    ("É", "noteséx"),
    ("ẞ", "notesßx"),
    ("Σ", "notesσx"),
    ("Ⅷ", "notesⅷx"),
    ("İ", "notesi\u0307x"),
    ("²", "notesx"),
    ("①", "notesx"),
    ("½", "notesx"),
    ("Ⓐ", "notesⓐx"),
    ("🎉", "notesx"),
    ("\ufe0f", "notes\ufe0fx"),
    ("\u0301", "notes\u0301x"),
    ("\u200d", "notes\u200dx"),
    ("\u200c", "notes\u200cx"),
    ("\u200b", "notesx"),
    ("\u00ad", "notesx"),
    ("‿", "notes‿x"),
]


@pytest.mark.parametrize(
    ("character", "github_anchor"),
    _UNSURE_CHARACTERS,
    ids=[f"U+{ord(character):04X}" for character, _ in _UNSURE_CHARACTERS],
)
def test_heading_with_an_unsure_character_has_no_anchor_to_check(character, github_anchor):
    markdown = f"# Title\n\n## Notes{character}x\n"
    assert list(heading_anchors(markdown)) == ["title"]
    for anchor in {github_anchor, github_slug(f"Notes{character}x")}:
        (problem,) = _anchor_problems(markdown, "AGENTS.md", anchor, "TEMPLATE.md:1: link")
        assert f"has no heading with anchor #{anchor} (anchors: #title)" in problem


# Each target file holds the guidance heading "## Changelog entries", which
# GitHub renders with the anchor named in the comment, or not at all.
@pytest.mark.parametrize(
    ("target", "reason"),
    [
        # changelog-entries, then changelog-entries-1 for the guidance.
        (f"## {_GUIDANCE}\n\nUnrelated.\n\n## {_GUIDANCE}\n\nGuidance.", "2 headings"),
        (f"## {_GUIDANCE}\n\nGuidance.\n\n## {_GUIDANCE}\n\nUnrelated.", "2 headings"),
        (f"## Changelog Entries!\n\nUnrelated.\n\n## {_GUIDANCE}", "2 headings"),
        # The raw heading takes changelog-entries, the guidance -1.
        (f"<h2>{_GUIDANCE}</h2>\n\n## {_GUIDANCE}", "to another element"),
        # Two elements with the id; the browser opens the first.
        (
            f'<a name="changelog-entries"></a>\n\n## Other\n\n## {_GUIDANCE}',
            "to another element",
        ),
        (f'<a id="changelog-entries"></a>\n\n## {_GUIDANCE}', "to another element"),
        (
            f'<div id="changelog-entries">x</div>\n\n## {_GUIDANCE}',
            "to another element",
        ),
        (
            f'Text <span id="changelog-entries"></span>.\n\n## {_GUIDANCE}',
            "to another element",
        ),
        (f"<details>\n\n## {_GUIDANCE}\n\n</details>", "to another element"),
        (f"<!-- a -- b -->\n\n## {_GUIDANCE}", "to another element"),
        # Browsers end "<!-->" and "<!--->" at once, so the id is real.
        (
            f'<!--> <a id="changelog-entries"></a> -->\n\n## {_GUIDANCE}',
            "to another element",
        ),
        (
            f'<!---> <a id="changelog-entries"></a> -->\n\n## {_GUIDANCE}',
            "to another element",
        ),
        # Earlier headings that GitHub gives changelog-entries.
        (f"## <em>{_GUIDANCE}</em>\n\n## {_GUIDANCE}", "to another element"),
        (f"## Changelog <!-- x -->entries\n\n## {_GUIDANCE}", "to another element"),
        # GitHub drops "²", so the earlier heading takes changelog-entries.
        (f"## {_GUIDANCE}²\n\nUnrelated.\n\n## {_GUIDANCE}", "to another element"),
        # GitHub keeps the joiner: changelog\u200d-entries.
        ("## Changelog\u200d entries", "has no heading with anchor"),
        (f"---\ntitle: x\n---\n\n## {_GUIDANCE}", "to another element"),
        (f"---\r\n{_GUIDANCE}\r\n---\r\n\nText.", "to another element"),
        (f"## {_GUIDANCE}", None),
        (f"Intro\n\n---\n\n## {_GUIDANCE}", None),
        (f"<!-- note -->\n\nText <!-- x --> here.\n\n## {_GUIDANCE}", None),
        (f'## {_GUIDANCE}\n\n<h2>{_GUIDANCE}</h2>\n\n<a id="changelog-entries"></a>', None),
        (f"## {_GUIDANCE}\n\n## <em>{_GUIDANCE}</em>", None),
    ],
    ids=[
        "earlier-repeat",
        "later-repeat",
        "earlier-heading-with-the-same-anchor-text",
        "earlier-html-heading",
        "earlier-html-name",
        "earlier-html-id",
        "earlier-div-id",
        "earlier-inline-html-id",
        "inside-details",
        "earlier-comment-with-dashes",
        "earlier-short-comment-then-id",
        "earlier-shorter-comment-then-id",
        "earlier-heading-with-html",
        "earlier-heading-with-a-comment",
        "earlier-heading-with-another-number",
        "joiner-in-the-heading",
        "front-matter",
        "heading-in-front-matter",
        "only-heading",
        "rule-after-line-one",
        "comments-before",
        "html-after",
        "heading-with-html-after",
    ],
)
def test_anchor_another_element_may_take_is_reported(tmp_path, target, reason):
    (tmp_path / "AGENTS.md").write_text(target, encoding="utf-8", newline="")
    (link,) = repository_links(f"See [AGENTS.md]({_GOOD}).")
    problems = link_problems(link, tmp_path)
    if reason is None:
        assert problems == []
    else:
        (problem,) = problems
        assert reason in problem


@pytest.mark.parametrize(
    ("content", "anchors"),
    [(b"", "none"), (b"Text only.\n", "none"), (b"\xef\xbb\xbf# Title\n", "#title")],
    ids=["empty", "no-headings", "byte-order-mark"],
)
def test_target_without_the_heading_is_reported(tmp_path, content, anchors):
    (tmp_path / "AGENTS.md").write_bytes(content)
    (link,) = repository_links(f"See [AGENTS.md]({_GOOD}).")
    (problem,) = link_problems(link, tmp_path)
    assert problem.endswith(f"has no heading with anchor #changelog-entries (anchors: {anchors})")


def test_target_that_is_not_utf8_fails_the_check(tmp_path):
    (tmp_path / "AGENTS.md").write_bytes(b"## Changelog entries \xff\n")
    (link,) = repository_links(f"See [AGENTS.md]({_GOOD}).")
    with pytest.raises(UnicodeDecodeError):
        link_problems(link, tmp_path)


def test_guidance_link_to_a_missing_heading_is_reported(tmp_path):
    root = _repo(tmp_path)
    (root / "AGENTS.md").write_text("# Title\n\n## Changelog lines\n", encoding="utf-8")
    (problem,) = guidance_problems(
        f"See [AGENTS.md]({_GOOD}).", root, "AGENTS.md", "changelog-entries"
    )
    assert problem.endswith(
        "has no heading with anchor #changelog-entries (anchors: #title, #changelog-lines)"
    )


def test_link_to_a_numbered_repeat_is_reported(tmp_path):
    (tmp_path / "AGENTS.md").write_text(f"## {_GUIDANCE}\n\n## {_GUIDANCE}\n", encoding="utf-8")
    (link,) = repository_links(f"[it](<{_GOOD}-1>)")
    (problem,) = link_problems(link, tmp_path)
    assert "2 headings with the anchor #changelog-entries (lines 1, 3)" in problem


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
        "See [AGENTS.md](HTTPS://GitHub.com/TokenPak/TokenPak/blob/main/AGENTS.md#changelog-entries).",
        f"See [AGENTS.md][guide].\n\n[guide]: {_GOOD}",
        f'See [Guide].\n\n[guide]: <{_GOOD}> "AGENTS.md"',
        f"See [**AGENTS**.md]({_GOOD}).",
        f"See [`AGENTS.md`]({_GOOD}).",
        f"<!-- note -->\n\nSee [AGENTS.md]({_GOOD}).",
        f"See <!-- note --> [AGENTS.md]({_GOOD}).",
        f"See [AGENTS.md]({_GOOD}) <span>x</span>, a < b.\n\n<div>x</div>",
        f"| a |\n|---|\n| [AGENTS.md]({_GOOD}) |",
        f"- [ ] Item\n  - For [AGENTS.md]({_GOOD}), add",
        f"> [AGENTS.md]({_GOOD})",
        f"## [AGENTS.md]({_GOOD})",
        f"See a@b.co[AGENTS.md]({_GOOD}) here.",
        f"See [https://x.y/](https://example.com)[AGENTS.md]({_GOOD}).",
        f"See `https://x.y/`[AGENTS.md]({_GOOD}).",
        f"See [AGENTS<!-- x -->.md]({_GOOD}).",
    ],
    ids=[
        "inline",
        "inline-title",
        "angle-destination",
        "autolink",
        "uppercase-scheme-and-host",
        "reference",
        "shortcut-reference",
        "emphasis-in-link-text",
        "code-link-text",
        "after-comment-block",
        "after-inline-comment",
        "html-after-the-link",
        "table-cell",
        "nested-task-list",
        "blockquote",
        "heading",
        "after-email-address",
        "after-url-in-link-text",
        "after-url-in-code",
        "comment-in-link-text",
    ],
)
def test_markdown_guidance_link_is_accepted(tmp_path, template):
    assert guidance_problems(template, _repo(tmp_path), "AGENTS.md", "changelog-entries") == []


_REFUSED = "no Markdown link to https://github.com/tokenpak/tokenpak/blob/main/AGENTS.md"


# GitHub shows each of these as a link to the guidance, but only through a step
# that this module does not reproduce, so it cannot vouch for the link.
@pytest.mark.parametrize(
    "template",
    [
        f"See {_GOOD}.",
        "See www.github.com/tokenpak/tokenpak/blob/main/AGENTS.md#changelog-entries",
        f"\\[AGENTS.md\\]({_GOOD})",
        f"[AGENTS.md]({_GOOD}",
        f"![AGENTS.md]({_GOOD})",
        f"See [![AGENTS.md](x.png)]({_GOOD}).",
        f'See <a href="{_GOOD}">AGENTS.md</a>.',
        f'See <a href="{_GOOD}" href="https://example.com">AGENTS.md</a>.',
        f'<a href="https://example.com">{_GOOD}</a>',
        f'<a href="https://example.com">[AGENTS.md]({_GOOD})</a>',
        f"<div>x</div>\n\nSee [AGENTS.md]({_GOOD}).",
        f"<noscript>\n\nSee [AGENTS.md]({_GOOD}).\n\n</noscript>",
        f"See <span>x</span> [AGENTS.md]({_GOOD}).",
        f"See <!--> [AGENTS.md]({_GOOD}) -->.",
        f"See a < b, [AGENTS.md]({_GOOD}).",
        f"See &lt;!-- [AGENTS.md]({_GOOD}) -->.",
        f"See [^1].\n\n[^1]: see [AGENTS.md]({_GOOD})",
        f"See [^1] and [AGENTS.md]({_GOOD}).\n\n[^1]: note",
        f"See [AGENTS.md][^x].\n\n[^x]: {_GOOD}",
        f"See https://example.com/ [AGENTS.md]({_GOOD}) here.",
        f"See https://x.y/\n[AGENTS.md]({_GOOD}) here.",
        f"See WWW.example.com/[AGENTS.md]({_GOOD}) here.",
        f"See [<span>AGENTS</span>.md]({_GOOD}).",
        f"See [日本]({_GOOD}).",
        f"See [\u3164]({_GOOD}).",
    ],
    ids=[
        "bare",
        "bare-www",
        "escaped-inline-link",
        "unclosed-inline-link",
        "image",
        "image-as-link-text",
        "html-link",
        "html-link-first-of-two-hrefs",
        "bare-inside-html-link-text",
        "markdown-link-inside-html-link",
        "after-html-block",
        "inside-noscript",
        "after-inline-html",
        "after-short-comment",
        "after-less-than",
        "after-escaped-comment-start",
        "cited-footnote",
        "after-footnote-reference",
        "footnote-reference-label",
        "after-bare-url-and-space",
        "after-bare-url-on-the-line-before",
        "after-uppercase-www",
        "html-in-link-text",
        "link-text-outside-ascii",
        "hangul-filler-link-text",
    ],
)
def test_guidance_link_the_test_cannot_confirm_is_refused(tmp_path, template):
    (problem,) = guidance_problems(template, _repo(tmp_path), "AGENTS.md", "changelog-entries")
    assert _REFUSED in problem


@pytest.mark.parametrize(
    "template",
    [
        "",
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
        f'See <a href="https://example.com" href="{_GOOD}">AGENTS.md</a>.',
        f'<a href="https://example.com">![AGENTS.md]({_GOOD})</a>',
        f"See [AGENTS.md][guide].\n\n[guide]: https://example.com\n[guide]: {_GOOD}",
        f"See AGENTS.md.\n\n[guide]: {_GOOD}",
        f"See [{_GOOD}](https://example.com).",
        f"[![AGENTS.md]({_GOOD})](https://example.com)",
        f"See x{_GOOD}",
        f"See [](<{_GOOD}>).",
        f"See [ ]({_GOOD}).",
        f"See [&#8203;]({_GOOD}).",
        f'See [<a href="https://example.com">AGENTS.md</a>]({_GOOD}).',
        f'See [<sub><a href="https://example.com">AGENTS.md</a></sub>]({_GOOD}).',
        f"<!-- See [AGENTS.md]({_GOOD}). -->",
        f"<!--\nSee [AGENTS.md]({_GOOD}).\n-->",
        f'<!-- <a href="{_GOOD}">AGENTS.md</a> -->',
        f"See <!-- -- [AGENTS.md]({_GOOD}) --> here.",
        f"See <!-- a --!> [AGENTS.md]({_GOOD}) --> here.",
        f"[^1]: see [AGENTS.md]({_GOOD})",
        f"- [ ] Item\n  [^x]: see [AGENTS.md]({_GOOD})",
        f"```\nSee [AGENTS.md]({_GOOD}).\n```",
        f"See `[AGENTS.md]({_GOOD})`.",
        f"See $`[AGENTS.md]({_GOOD})`$ here.",
        f"See `x\n[AGENTS.md]({_GOOD})` here.",
        f"See below.\n\n    [AGENTS.md]({_GOOD})",
        f'See below.\n\n    <a href="{_GOOD}">AGENTS.md</a>',
        f"<div>\n[AGENTS.md]({_GOOD})\n</div>",
        f"<div>\n{_GOOD}\n</div>",
        f"See https://example.com/[AGENTS.md]({_GOOD}) here.",
        f"See www.example.com/[AGENTS.md]({_GOOD}) here.",
        f"See http://x.y[AGENTS.md]({_GOOD}) here.",
        f"See ftp://x.y/[AGENTS.md]({_GOOD}) here.",
        f"See *https://x.y/*[AGENTS.md]({_GOOD}) here.",
        f"See https://x.y/`a`[AGENTS.md]({_GOOD}) here.",
        "See [AGENTS.md](https://github.com/tokenpak/tokenpak/blob/main/docs/guide.md#changelog-entries).",
        f"| a |\n|---|\n| [AGENTS.md][a|b] |\n\n[a|b]: {_GOOD}",
        f"See [a <!-- -- ](x) [AGENTS.md]({_GOOD}) -->.",
    ],
    ids=[
        "empty",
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
        "html-link-second-of-two-hrefs",
        "image-inside-an-html-link",
        "duplicate-definition-first-wins",
        "unused-reference",
        "only-in-link-text",
        "image-inside-a-link",
        "bare-after-letter",
        "empty-link-text",
        "blank-link-text",
        "zero-width-link-text",
        "html-link-in-link-text",
        "nested-html-link-in-link-text",
        "inline-comment",
        "comment-block",
        "html-link-in-comment",
        "comment-with-dashes",
        "comment-ended-by-dash-dash-bang",
        "uncited-footnote",
        "footnote-in-a-list-item",
        "fenced",
        "code-span",
        "math-code-span",
        "multiline-code-span",
        "indented-code",
        "html-link-in-indented-code",
        "link-in-html-block",
        "bare-in-html-block",
        "after-bare-url",
        "after-bare-www",
        "after-bare-host",
        "after-bare-ftp-url",
        "after-bare-url-and-emphasis",
        "after-bare-url-and-code",
        "other-file-same-fragment",
        "reference-label-split-by-a-table-cell",
        "comment-start-in-earlier-link-text",
    ],
)
def test_template_without_a_rendered_guidance_link_fails(tmp_path, template):
    (problem,) = guidance_problems(template, _repo(tmp_path), "AGENTS.md", "changelog-entries")
    assert _REFUSED in problem


@pytest.mark.parametrize(
    ("template", "line", "form"),
    [
        (f"See {_GOOD}.", 1, "plain text"),
        ("Intro\n\nSee www.GitHub.com/TokenPak/TokenPak/pull/1", 3, "plain text"),
        ("See github\\.com/tokenpak/tokenpak/blob/v1/AGENTS.md", 1, "plain text"),
        (f"\\[AGENTS.md\\]({_GOOD})", 1, "plain text"),
        (f'<a href="https://example.com">{_GOOD}</a>', 1, "plain text"),
        (f'See <a href="{_GOOD}">AGENTS.md</a>.', 1, "raw HTML"),
        (f'See <a href="https://example.com" href="{_GOOD}">x</a>.', 1, "raw HTML"),
        (f'<img src="{_GOOD}">', 1, "raw HTML"),
        ('<a href="https:&#x2F;&#x2F;github.com&#x2F;tokenpak&#x2F;tokenpak">x</a>', 1, "raw HTML"),
        ('<a href="https://github%2Ecom/tokenpak/tokenpak/blob/v1/x">x</a>', 1, "raw HTML"),
        ('<a href="https://github.com//tokenpak/tokenpak/blob/v1/x">x</a>', 1, "raw HTML"),
        ('<a href="https:\\\\github.com\\tokenpak\\tokenpak\\blob\\v1\\x">x</a>', 1, "raw HTML"),
        (f"Intro\n\n<div>\n{_GOOD}\n</div>", 3, "raw HTML"),
        (f"<!-- -- {_GOOD} -->", 1, "raw HTML"),
        (f"See [^1].\n\n[^1]: {_GOOD}", 3, "a footnote definition"),
        ("See https://github.com//tokenpak/tokenpak/blob/v1/X.md", 1, "plain text"),
        ('<a href="https://github.com/token&#9;pak/tokenpak/blob/v1/x">x</a>', 1, "raw HTML"),
        (
            'See <span\nclass="x">x</span> https://github.com/tokenpak/tokenpak/pull/1',
            2,
            "plain text",
        ),
    ],
    ids=[
        "bare",
        "bare-www-pull-request",
        "escaped-dot",
        "escaped-inline-link",
        "bare-inside-html-link-text",
        "html-link",
        "html-link-second-of-two-hrefs",
        "html-image",
        "html-entities",
        "percent-encoded-host",
        "repeated-slash",
        "backslashes",
        "html-block",
        "comment-with-dashes",
        "footnote-definition",
        "plain-repeated-slash",
        "html-tab-in-url",
        "after-multi-line-html",
    ],
)
def test_repository_url_the_test_cannot_check_is_reported(tmp_path, template, line, form):
    (problem,) = template_problems(template, _repo(tmp_path), "TEMPLATE.md")
    assert problem.startswith(f"TEMPLATE.md:{line}: a URL of tokenpak/tokenpak in {form},")


@pytest.mark.parametrize(
    "template",
    [
        f"<!-- {_GOOD} -->",
        f"See <!-- {_GOOD} --> here.",
        f"```\n{_GOOD}\n```",
        f"See `{_GOOD}`.",
        f"See [{_GOOD}](https://example.com).",
        "See https://github.com/tokenpak/other and https://example.com/tokenpak/tokenpak.",
        "[![x](https://github.com/tokenpak/tokenpak/blob/v1/x.png)](https://example.com)",
        f"See AGENTS.md.\n\n[guide]: {_GOOD}",
    ],
    ids=[
        "comment-block",
        "inline-comment",
        "fenced",
        "code-span",
        "link-text",
        "other-urls",
        "image-inside-a-link",
        "unused-reference",
    ],
)
def test_repository_url_github_does_not_link_is_not_reported(tmp_path, template):
    assert template_problems(template, _repo(tmp_path)) == []


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("blob/main/AGENTS.md#changelog", "has no heading with anchor #changelog"),
        ("blob/main/AGENTS.md#changelog%2Dentries", "without % escapes"),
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


def test_www_link_is_checked(tmp_path):
    template = "[x](https://www.github.com/tokenpak/tokenpak/blob/main/MISSING.md)"
    (problem,) = template_problems(template, _repo(tmp_path), "TEMPLATE.md")
    assert "MISSING.md does not exist in this checkout" in problem


def test_broken_image_source_is_reported(tmp_path):
    template = "![x](https://github.com/tokenpak/tokenpak/blob/v1/AGENTS.md)"
    (problem,) = template_problems(template, _repo(tmp_path), "TEMPLATE.md")
    assert "points at 'v1'" in problem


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
    (link,) = repository_links(f"<https://github.com/tokenpak/tokenpak/blob/main/{link_path}>")
    (problem,) = link_problems(link, root)
    assert "symlink" in problem


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
def test_line_numbers_and_headings_survive_each_newline_style(newline):
    template = newline.join(
        ["Intro", "<!--", "hidden", "-->", "", f"See <{_GOOD}>", f"and [it]({_GOOD}).", _GOOD, ""]
    )
    assert [link.line for link in repository_links(template)] == [6, 7]
    assert all(link.confirmed for link in repository_links(template))
    (problem,) = unchecked_urls(template)
    assert problem.startswith(f"{TEMPLATE_PATH}:8: ")
    target = newline.join(["# Title", "", "<div>x</div>", "", "## Changelog entries", ""])
    headings, unsure_line = read_headings(target)
    assert [(heading.line, heading.anchor) for heading in headings] == [
        (1, "title"),
        (5, "changelog-entries"),
    ]
    assert unsure_line == 3


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
def test_front_matter_is_found_with_each_newline_style(newline):
    target = newline.join(["---", "title: x", "---", "", "## Changelog entries", ""])
    headings, unsure_line = read_headings(target)
    assert unsure_line == 1
    assert (headings[-1].line, headings[-1].anchor) == (5, "changelog-entries")


def pull_request_templates(root: Path) -> list[str]:
    """Each file or folder that GitHub may read as the pull request template."""
    found = []
    for folder in ("", ".github", "docs"):
        try:
            names = os.listdir(root / folder)
        except OSError:
            continue
        for name in names:
            if name.lower().partition(".")[0] == "pull_request_template":
                found.append(f"{folder}/{name}".lstrip("/"))
    return sorted(found)


def test_the_template_is_the_only_pull_request_template():
    # GitHub reads a template named in any case and with any extension from the
    # root, docs/ or .github/, and a PULL_REQUEST_TEMPLATE/ folder of several.
    assert pull_request_templates(REPO_ROOT) == [TEMPLATE_PATH]


@pytest.mark.parametrize(
    "extra",
    [
        "pull_request_template.md",
        "docs/Pull_Request_Template.txt",
        ".github/pull_request_template",
        ".github/PULL_REQUEST_TEMPLATE/feature.md",
    ],
)
def test_another_pull_request_template_is_found(tmp_path, extra):
    (tmp_path / ".github").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / TEMPLATE_PATH).write_text("x", encoding="utf-8")
    (tmp_path / extra).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / extra).write_text("x", encoding="utf-8")
    found = pull_request_templates(tmp_path)
    assert TEMPLATE_PATH in found and len(found) == 2


def test_links_that_resolve_are_not_reported(tmp_path):
    root = _repo(tmp_path)
    template = (
        f"[AGENTS.md]({_GOOD})\n\n"
        "<https://github.com/tokenpak/tokenpak/blob/main/docs/guide.md#setup>\n\n"
        "[docs](https://github.com/tokenpak/tokenpak/tree/main/docs/)\n\n"
        "[script](https://github.com/tokenpak/tokenpak/blob/main/script.py)\n\n"
        "[pull request](https://github.com/tokenpak/tokenpak/pull/545)\n\n"
        "[guide][ref]\n\n"
        "[ref]: https://github.com/tokenpak/tokenpak/blob/main/docs/guide.md#setup\n"
    )
    links = repository_links(template)
    assert [link.line for link in links] == [1, 3, 5, 7, 11]
    assert template_problems(template, root) == []

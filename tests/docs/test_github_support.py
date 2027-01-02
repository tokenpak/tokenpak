# SPDX-License-Identifier: Apache-2.0
"""The pages that tell a reader where to ask lead to something that exists."""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / ".github" / "ISSUE_TEMPLATE"
FORMS = sorted(path for path in TEMPLATES.iterdir() if path.name != "config.yml")
REPO = "https://github.com/tokenpak/tokenpak/"
PAGES = sorted(
    path
    for pattern in (
        "*.md",
        ".github/ISSUE_TEMPLATE/*",
        "docs/**/*.md",
        "packages/*.md",
        "packages/*/*.md",
        "scripts/quickstart-test.*",
    )
    for path in ROOT.glob(pattern)
)
HELP = re.compile(r"\b(support|help|questions?|contact|feedback)\b", re.I)
# The labels of the repository that a form sets. GitHub drops an unknown label without a message.
LABELS = {"bug", "enhancement", "question", "triage"}


def _labels(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8")
    front = text.split("---")[1] if path.suffix == ".md" else text
    labels = yaml.safe_load(front)["labels"]
    return set(labels if isinstance(labels, list) else labels.split(","))


def _help_text(path: Path) -> str:
    """The sections of a page that say where to get help. A form or a script is such a text."""
    text = path.read_text(encoding="utf-8")
    if path.suffix != ".md" or path.parent == TEMPLATES:
        return text
    kept, level, code = [], 0, False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            code = not code
        elif not code and (heading := re.match(r"(#+) (.*)", line)):
            if not level or len(heading[1]) <= level:
                level = len(heading[1]) if HELP.search(heading[2]) else 0
        if level:
            kept.append(line)
    return "\n".join(kept)


def test_a_help_section_ends_at_the_next_heading_and_not_at_a_comment(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    page.write_text(
        "# A\na\n## Support\nb\n```\n# help\n```\n### C\nc\n## D\nd\n", encoding="utf-8"
    )
    assert _help_text(page).split("\n") == ["## Support", "b", "```", "# help", "```", "### C", "c"]


def test_no_help_text_leads_to_the_missing_site_or_to_another_repository() -> None:
    # tokenpak.dev has no DNS entry, and the packages have no public repository of their own.
    missing = re.compile(r"[\w.@/-]*tokenpak\.dev\S*|github\.com/tokenpak/(?!tokenpak\b(?!-))\S*")
    texts = {path.relative_to(ROOT).as_posix(): _help_text(path) for path in PAGES}
    for name in ("README.md", "packages/README.md", "packages/autogen-tokenpak/README.md"):
        assert "/issues" in texts[name], name
    assert [(name, link) for name, text in texts.items() for link in missing.findall(text)] == []


def test_help_links_lead_to_something_that_exists() -> None:
    names = {path.relative_to(ROOT).as_posix() for path in PAGES}
    assert {"README.md", "CONTRIBUTING.md", "docs/index.md", "packages/README.md"} <= names
    wrong = []
    for path in PAGES:
        text = path.read_text(encoding="utf-8")
        # The repository has no Discussions, and no mail reaches the domain tokenpak.dev.
        wrong += [
            (path.name, link) for link in ("/tokenpak/discussions", "@tokenpak.dev") if link in text
        ]
        wrong += [
            (path.name, name)
            for name in re.findall(r"/issues/new\?(?:[^\s)\"'#]*&)?template=([\w.-]+)", text)
            if not (TEMPLATES / name).is_file()
        ]
    assert wrong == []


def test_a_relative_link_of_the_documentation_stays_in_it() -> None:
    # On GitHub such a link works, but the site has only the files of this folder.
    docs = ROOT / "docs"
    wrong = []
    for path in docs.rglob("*.md"):
        text = path.read_text(encoding="utf-8")
        for link in re.findall(r"\]\(\s*<?([^)\s>]+)|^\s*\[[^\]]+\]:\s*(\S+)", text, re.M):
            target = "".join(link).split("#")[0]
            if target and not re.match(r"[a-z][a-z+.-]*:|/", target):
                if not (path.parent / target).resolve().is_relative_to(docs):
                    wrong.append((path.name, target))
    assert wrong == []


def test_the_question_form_is_the_way_to_ask() -> None:
    for name in ("README.md", "CONTRIBUTING.md", "docs/index.md", "docs/troubleshooting.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert REPO + "issues/new?template=question.md" in text, name


@pytest.mark.parametrize("form", FORMS, ids=lambda form: form.name)
def test_an_issue_form_sets_known_labels_and_says_that_it_is_public(form: Path) -> None:
    labels = _labels(form)
    assert labels and labels <= LABELS
    assert "**This issue is public.**" in form.read_text(encoding="utf-8")


def test_no_blog_page_has_unfinished_sections() -> None:
    for path in (ROOT / "docs" / "blog").glob("*.md"):
        text = path.read_text(encoding="utf-8")
        assert "[Fill in" not in text and "[DATE]" not in text, path.name

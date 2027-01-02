"""Regression and release criteria, exercised without GitHub access."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts.ci import pr_policy as policy
from scripts.ci import regression_replay as runner

NODE = "tests/units/test_rounding.py::test_rounding"
EVIDENCE = (
    f"Regression test: {NODE}\nBefore: failed for a fraction\nAfter: passed for the same case"
    "\nChangelog: none (test infrastructure only)"
)
BASE, HEAD = "a" * 40, "b" * 40


def sample():
    return {
        "repository": {"owner": {"login": "project"}, "full_name": "project/library"},
        "action": "opened",
        "sender": {"login": "project"},
        "pull_request": {
            "user": {"login": "project"},
            "draft": True,
            "title": "fix(cost): preserve fractions",
            "body": EVIDENCE,
            "head": {"sha": HEAD, "ref": "repair", "repo": {"full_name": "project/library"}},
            "base": {"sha": BASE},
        },
    }


@pytest.fixture
def checkout(monkeypatch):
    contents = {
        "parents": f"{BASE} {HEAD}",
        "paths": NODE.split("::")[0],
        "entry": "100644 blob 123",
        "changelog": "100644 blob 456",
        f"{BASE}:CHANGELOG.md": b"# Changelog\n\n- Old entry\n",
        "HEAD:CHANGELOG.md": b"# Changelog\n\n- New entry\n- Old entry\n",
    }

    def git(*args):
        if args[0] == "show" and args[1].endswith(":CHANGELOG.md"):
            return contents[args[1]]
        if args[0] == "show":
            assert args == ("show", "-s", "--format=%P", "HEAD")
            return contents["parents"].encode()
        if args[0] == "diff":
            assert args == ("diff", "--name-only", "--no-renames", "-z", BASE, "HEAD")
            return (contents["paths"] + "\0").encode()
        if args == ("ls-tree", "HEAD", "--", "CHANGELOG.md"):
            return contents["changelog"].encode()
        assert args == ("ls-tree", "HEAD", "--", NODE.split("::")[0])
        return contents["entry"].encode()

    monkeypatch.setattr(policy, "git", git)
    return contents


@pytest.mark.parametrize(
    "title", ["fix: repair", "Fix(ui)!: change", "hotfix: urgent", "bugfix: repair"]
)
def test_fix_requires_a_real_test_in_the_diff(checkout, title):
    event = sample()
    event["pull_request"]["title"] = title
    event["pull_request"]["body"] = EVIDENCE.replace("\n", "\r\n")
    assert policy.check_event(event) == (BASE, policy.Regression("python", NODE))
    for value in ("120000 blob abc", "160000 commit abc", ""):
        checkout["entry"] = value
        with pytest.raises(policy.PolicyError, match="regular file"):
            policy.check_event(event)
    checkout["paths"] = "tests/units/test_unrelated.py"
    with pytest.raises(policy.PolicyError, match="added or updated"):
        policy.check_event(event)


@pytest.mark.parametrize(
    "body",
    [
        None,
        "",
        "<!--\n" + EVIDENCE + "\n-->",
        "<!--\n" + EVIDENCE,
        EVIDENCE + f"\nRegression test: {NODE}",
        EVIDENCE + "\nBefore: failed twice",
        EVIDENCE + "\nPlatform: Windows\nPlatform: macOS",
        "```\n" + EVIDENCE + "\n```\nChangelog: none",
        EVIDENCE.replace("failed", "skipped"),
        EVIDENCE.replace("passed", "failed"),
        EVIDENCE.replace(NODE, "tests/../test_rounding.py::test_rounding"),
        EVIDENCE.replace(NODE, NODE + " -k smoke"),
        EVIDENCE.replace(NODE, "tests/unit.py"),
        EVIDENCE.replace(NODE, "scripts/ci/test_something.py::test_x"),
        EVIDENCE.replace(NODE, "tests/test_a.py::test_one;false"),
    ],
)
def test_invalid_evidence_is_not_a_test(checkout, body):
    event = sample()
    event["pull_request"]["body"] = body
    with pytest.raises(policy.PolicyError):
        policy.check_event(event)


@pytest.mark.parametrize(
    "title,body",
    [
        ("Repair a display issue", "- [x] Bug fix (non-breaking)\nChangelog: none"),
        ("Repair a display issue", "* [X] Bug fix\nChangelog: none"),
        ("Repair a display issue", "  + [x] Bug fix\nChangelog: none"),
        ("Repair a display issue", "-  [x]  Bug fix\nChangelog: none"),
        ("Repair a display issue", "- [x] **Bug fix**\nChangelog: none"),
        ("Repair a display issue", "1. [x] Bug fix\nChangelog: none"),
        ("Repair a display issue", "- [x] [Bug fix](https://example.com/1)\nChangelog: none"),
        ("Repair a display issue", "- [x] Bug  fix\nChangelog: none"),
        ("Repair a display issue", "- [x] **Bug** fix\nChangelog: none"),
        ("Repair a display issue", "- [x] Bug\n  fix\nChangelog: none"),
        ("Repair a display issue", "- [x] Bug <!-- or not --> fix\nChangelog: none"),
        ("Fixing rounding", "Changelog: none"),
        ("Repair a display issue", "Use `<!--` here.\n- [x] Bug fix\nChangelog: none"),
        ("Repair a display issue", "```text``` is code\n- [x] Bug fix\nChangelog: none"),
        ("Repair a display issue", "Changelog: Fixed: Totals keep their fractions."),
        ("Fix rounding of costs", "Changelog: none"),
        ("Fixes the totals", "Changelog: none"),
    ],
)
def test_every_way_to_declare_a_fix_requires_evidence(checkout, title, body):
    event = sample()
    event["pull_request"].update(title=title, body=body)
    with pytest.raises(policy.PolicyError, match="Regression test"):
        policy.check_event(event)
    event["pull_request"]["body"] = EVIDENCE.split("\nChangelog")[0] + "\n" + body
    assert policy.check_event(event) == (BASE, policy.Regression("python", NODE))
    # A repair of text alone has nothing to replay. Code next to the text does.
    event["pull_request"]["body"] = body
    checkout["paths"] = "README.md\0docs/guide.md"
    assert policy.check_event(event) == (BASE, None)
    checkout["paths"] += "\0docs/build.py"
    with pytest.raises(policy.PolicyError, match="Regression test"):
        policy.check_event(event)


@pytest.mark.parametrize(
    "title,body",
    [
        ("test: add a fixture", "- [ ] Bug fix\nChangelog: none"),
        ("Fixture cleanup", "Changelog: none"),
        ("chore: prefix names", "<!-- - [x] Bug fix -->\nChangelog: none"),
        ("chore: move data", "- [x] Bug fixture\nChangelog: none"),
        ("docs: show an entry", "~~~\nChangelog: Fixed: Example.\n~~~\nChangelog: none"),
    ],
)
def test_other_work_needs_no_regression(checkout, title, body):
    event = sample()
    event["pull_request"].update(title=title, body=body)
    assert policy.check_event(event) == (BASE, None)


@pytest.mark.parametrize(
    "selector,accepted",
    [
        ("packages/add-on/tests/test_memory.py::test_clear", True),
        ("packages/add_on.v2/tests/unit/test_memory.py::TestMemory::test_clear", True),
        ("packages/tests/test_memory.py::test_clear", False),
        ("packages/add-on/test_memory.py::test_clear", False),
        ("packages/add-on/src/tests/test_memory.py::test_clear", False),
        ("library/tests/test_memory.py::test_clear", False),
        ("other/packages/add-on/tests/test_memory.py::test_clear", False),
    ],
)
def test_a_python_package_has_its_own_tests(selector, accepted):
    text, changed = EVIDENCE.replace(NODE, selector), {selector.split("::")[0]}
    if accepted:
        assert policy.parse_evidence(text, changed) == policy.Regression("python", selector)
    else:
        with pytest.raises(policy.PolicyError, match="packages/NAME/tests/"):
            policy.parse_evidence(text, changed)


@pytest.mark.parametrize(
    "selector",
    [
        "tests/" + "a" * 380 + "/test_long.py::test_long",
        "tests/../tests/test_up.py::test_up",
        "sdk/../sdk/tests/up.test.ts",
    ],
)
def test_the_test_path_has_limits(selector):
    text = EVIDENCE.replace(NODE, selector)
    with pytest.raises(policy.PolicyError, match="repository-relative"):
        policy.parse_evidence(text, {selector.split("::")[0]})


@pytest.mark.parametrize(
    "line",
    [
        "Platform: Linux",
        "Platform: any",
        "Platform: windows 11",
        "Platform: Python",
        "Platform: Python 3.11",
        "Platform: Python 3.9",
    ],
)
def test_other_platform_text_is_only_text(line):
    case = policy.parse_evidence(EVIDENCE + "\n" + line, {NODE.split("::")[0]})
    assert case == policy.Regression("python", NODE)


@pytest.mark.parametrize("platform", ["Windows", "macOS", "Python 3.12"])
def test_evidence_can_name_another_system(platform):
    path = NODE.split("::")[0]
    case = policy.parse_evidence(EVIDENCE + f"\nPlatform: {platform}", {path})
    assert case == policy.Regression("python", NODE, platform)


@pytest.mark.parametrize("path", ["sdk/tests/a.test.ts", "packages/tokenpak-js/tests/b.spec.js"])
def test_jest_file_must_belong_to_the_pr(path):
    assert policy.parse_evidence(EVIDENCE.replace(NODE, path), {path}) == policy.Regression(
        "javascript", path
    )


def test_merge_parent_and_identity_checks(checkout):
    event = sample()
    pr = event["pull_request"]
    pr["title"] = "docs: update"
    pr["user"]["login"] = "contributor"
    assert policy.check_event(event) == (BASE, None)
    for branch in ("maintainer/cleanup", "release/1.2.4"):
        pr["head"]["ref"] = branch
        with pytest.raises(policy.PolicyError, match="project account"):
            policy.check_event(event)
        pr["user"]["login"] = "project"
        assert policy.check_event(event) == (BASE, None)
        pr["head"]["repo"]["full_name"] = "project/fork"
        with pytest.raises(policy.PolicyError, match="project account"):
            policy.check_event(event)
        pr["head"]["repo"]["full_name"] = "project/library"
        pr["user"]["login"] = "contributor"
    pr["head"]["ref"] = "external"
    checkout["parents"] = HEAD
    with pytest.raises(policy.PolicyError, match="test merge"):
        policy.check_event(event)
    pr["head"]["sha"] = "branch"
    with pytest.raises(policy.PolicyError, match="commit ID"):
        policy.check_event(event)


def test_official_work_gets_a_reminder_to_open_a_draft(checkout, capsys):
    event = sample()
    for author, draft, action, reminded in (
        ("project", False, "opened", True),
        ("project", True, "opened", False),
        ("project", False, "edited", False),
        ("contributor", False, "opened", False),
    ):
        event["action"] = action
        event["pull_request"].update(user={"login": author}, draft=draft)
        policy.check_event(event)
        assert ("::warning::Open official work" in capsys.readouterr().out) is reminded


def test_the_base_comes_from_the_test_merge(checkout):
    # The event still names the commit that main had when the PR was opened.
    event = sample()
    event["pull_request"]["base"]["sha"] = "c" * 40
    assert policy.check_event(event) == (BASE, policy.Regression("python", NODE))
    for parents in (HEAD, f"{HEAD} {BASE}", f"{BASE} {'d' * 40}", f"{BASE} {HEAD} {'d' * 40}", ""):
        checkout["parents"] = parents
        with pytest.raises(policy.PolicyError, match="test merge"):
            policy.check_event(event)


def test_workflow_delta_must_be_described(checkout):
    event = sample()
    event["pull_request"].update(title="ci: verify", body="## Gate delta\n\n## Added")
    checkout["paths"] = ".github/workflows/test.yml"
    with pytest.raises(policy.PolicyError, match="Gate delta"):
        policy.check_event(event)
    event["pull_request"]["body"] = "## Gate delta\n- .github/workflows/test.yml"
    with pytest.raises(policy.PolicyError, match="Gate delta"):
        policy.check_event(event)
    event["pull_request"]["body"] = "## Gate delta\n- Modified the package checks."
    with pytest.raises(policy.PolicyError, match="workflow path"):
        policy.check_event(event)
    event["pull_request"]["body"] = (
        "## Gate delta\n- Modified .github/workflows/test.yml.\nChangelog: none"
    )
    assert policy.check_event(event) == (BASE, None)


@pytest.mark.parametrize(
    "missing",
    [
        "",
        ".github/workflows/lint.yaml.old",
        "example/.github/workflows/lint.yaml",
        ".github/workflows/lint.yaml+new.yaml",
        ".github/workflows/lint.yaml~",
        "```\n.github/workflows/lint.yaml\n```",
        ".github/workflows/lint.yaml_old",
        ".github/workflows/lint.yaml.old",
        "<!-- .github/workflows/lint.yaml -->",
        "\n## Unrelated\n.github/workflows/lint.yaml",
        "\n ## Unrelated\n.github/workflows/lint.yaml",
        "\n##\n.github/workflows/lint.yaml",
        "\nUnrelated\n===\n.github/workflows/lint.yaml",
        "\n**Unrelated**\n  ---  \n.github/workflows/lint.yaml",
        "\n<h2>Unrelated</h2>\n\n.github/workflows/lint.yaml",
    ],
)
def test_gate_delta_names_every_affected_workflow(checkout, missing):
    checkout["paths"] = ".github/workflows/test.yml\0.github/workflows/lint.yaml"
    event = sample()
    body = "## Gate delta\r\n- Modified `.github/workflows/test.yml`, job `tests`.\r\n"
    event["pull_request"].update(title="ci: verify", body=body + missing)
    with pytest.raises(policy.PolicyError, match="workflow path"):
        policy.check_event(event)
    event["pull_request"]["body"] = (
        body + "- Removed `.github/workflows/lint.yaml`, job `old`.\nChangelog: none"
    )
    assert policy.check_event(event) == (BASE, None)


@pytest.mark.parametrize(
    "name",
    [
        "`{}`",
        "[file]({})",
        "**{}**",
        "{}.",
        "{}, job `a`",
        "#983 {}",
        "./{}",
        "<code>{}</code>",
        "_{}_",
        "- {}\n---",
        "1. {}\n---",
        "| {} |\n---",
        "text\n\n---\n{}",
    ],
)
def test_gate_delta_accepts_ordinary_markdown(checkout, name):
    path = ".github/workflows/test.yml"
    checkout["paths"] = path
    event = sample()
    body = f"## Gate delta\n\nModified\n{name.format(path)}\n\n## Verification\n\nChangelog: none"
    event["pull_request"].update(title="ci: verify", body=body)
    assert policy.check_event(event) == (BASE, None)


def test_workflow_comment_and_support_file(checkout):
    event = sample()
    checkout["paths"] = ".github/workflows/README.md"
    event["pull_request"].update(title="docs: explain a workflow", body="Changelog: none")
    assert policy.check_event(event) == (BASE, None)
    checkout["paths"] += "\0.github/workflows/test.yml"
    event["pull_request"]["body"] = (
        "## Gate delta\nNo gate change. Updated a comment in .github/workflows/test.yml."
        "\nChangelog: none"
    )
    assert policy.check_event(event) == (BASE, None)


def test_owner_provides_an_unambiguous_release_entry_before_merge(checkout):
    event = sample()
    event["pull_request"]["title"] = "feat: output"
    for text in (
        "",
        "Changelog: none",
        "<!-- Changelog: Added: Hidden. -->",
        "Changelog: none\nChangelog: Changed: Mixed.",
    ):
        event["pull_request"]["body"] = text
        with pytest.raises(policy.PolicyError, match="Changelog"):
            policy.check_event(event)
    event["pull_request"]["body"] = "Changelog: Added: A new output."
    assert policy.check_event(event) == (BASE, None)
    for title, box in (("feat(cli)!: output", ""), ("Add output", "- [x] New feature\n")):
        event["pull_request"].update(title=title, body=box + "Changelog: none")
        with pytest.raises(policy.PolicyError, match="Changelog"):
            policy.check_event(event)
    checkout["paths"] = "CHANGELOG.md\0docs/old-log.md\0code.py"
    assert policy.check_event(event) == (BASE, None)
    # The planner also reads the lines of a change that edits the changelog itself.
    for text in (
        "Changelog: none\nChangelog: Changed: Mixed.",
        "- Changelog: Added: A list marker.",
        " Changelog: Added: A space.",
        "**Changelog**: Added: Bold text.",
        "Changelog: Changed: One.\n__Changelog:__ Fixed: Two.",
        "Changelog : Added: A space before the colon.",
    ):
        event["pull_request"]["body"] = text
        with pytest.raises(policy.PolicyError, match="Changelog"):
            policy.check_event(event)
    for text in (
        "",
        "Write a `Changelog: none` line.",
        "The changelog `CHANGELOG.md`: one new line.",
        box + "Changelog: none",
    ):
        event["pull_request"]["body"] = text
        assert policy.check_event(event) == (BASE, None)
    # Moving the changelog away, a new file mode, other spacing or a removed line is no entry.
    checkout["changelog"] = ""
    with pytest.raises(policy.PolicyError, match="Changelog"):
        policy.check_event(event)
    checkout["changelog"] = "100755 blob 456"
    for text in (
        b"# Changelog\n\n- Old entry\n",
        b"# Changelog\n\n\n  - Old entry",
        b"# Changelog\n\n- Old  entry\n",
        b"# Changelog\n\n- Old\n  entry\n",
        b"# Changelog",
    ):
        checkout["HEAD:CHANGELOG.md"] = text
        with pytest.raises(policy.PolicyError, match="Changelog"):
            policy.check_event(event)
    # Two old lines that became one have no new text either.
    checkout[f"{BASE}:CHANGELOG.md"] = b"# Changelog\n\n- Old\n  entry\n"
    checkout["HEAD:CHANGELOG.md"] = b"# Changelog\n\n- Old entry\n"
    with pytest.raises(policy.PolicyError, match="Changelog"):
        policy.check_event(event)
    event["pull_request"].update(title="docs: output", body="")
    with pytest.raises(policy.PolicyError, match="Changelog"):
        policy.check_event(event)
    event["pull_request"]["user"]["login"] = "contributor"
    assert policy.check_event(event) == (BASE, None)


def test_output_and_input_errors_do_not_pass(monkeypatch, checkout, tmp_path, capsys):
    event, output = tmp_path / "event.json", tmp_path / "result"
    event.write_text(json.dumps(sample()))
    monkeypatch.setattr(sys, "argv", ["policy"])
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert policy.main() == 0
    assert output.read_text() == "kind=python\n"
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path))
    assert policy.main() == 1
    event.write_text("private example")
    assert policy.main() == 1
    assert "private example" not in capsys.readouterr().err


def test_replay_reports_its_own_reason(monkeypatch, checkout, tmp_path, capsys):
    event = tmp_path / "event.json"
    data = sample()
    data["pull_request"]["body"] += "\nPlatform: Windows"
    event.write_text(json.dumps(data))
    monkeypatch.setattr(sys, "argv", ["policy", "--replay"])
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    calls = []
    monkeypatch.setattr(policy, "replay", lambda *args: calls.append(args))
    assert policy.main() == 0
    assert calls == [(BASE, "python", NODE, "Windows")]

    def refuse(*_):
        raise runner.EvidenceError("A fixed reason.")

    monkeypatch.setattr(policy, "replay", refuse)
    assert policy.main() == 1
    assert capsys.readouterr().err == "::error::A fixed reason.\n"


def test_regular_pr_and_unchanged_version_stay_offline(monkeypatch, checkout):
    def unexpected(*_):
        pytest.fail("Only an actual release may query package metadata")

    monkeypatch.setattr(policy, "pypi_batch_open", unexpected)
    event = sample()
    event["pull_request"]["title"] = "ci: check builds"
    assert policy.check_event(event) == (BASE, None)
    monkeypatch.setattr(policy, "version_files", lambda _: ("1.2.3", "", {}))
    checkout["paths"] = policy.INIT
    assert policy.check_event(event) == (BASE, None)


def test_only_release_metadata_can_move_a_version(monkeypatch):
    version = "1.2.4"
    title = f"release: prepare {version}"
    paths = {"CHANGELOG.md", "docs/release-log/v1.2.4.md", *policy.VERSIONS, policy.INIT}
    extra = {"text": "", "version": version, "metadata": "a"}

    missing = set()

    def git(*args):
        if args[0] == "ls-tree":
            assert args[1:3] == ("HEAD", "--")
            return b"" if args[3] in missing else b"100644 blob 123"
        ref, path = args[1].split(":")
        number = "1.2.3" if ref == BASE else version
        if path == policy.INIT:
            return (f'__version__ = "{number}"\n' + (extra["text"] if ref != BASE else "")).encode()
        if ref != BASE and path == policy.VERSIONS[1]:
            number = extra["version"]
        return json.dumps(
            {"tokenpak_version": number, "other": "a" if ref == BASE else extra["metadata"]}
        ).encode()

    monkeypatch.setattr(policy, "git", git)
    monkeypatch.setattr(policy, "pypi_batch_open", lambda current, now: current == "1.2.3")
    policy.check_release(title, paths, BASE, "HEAD", True)
    documents = {"SECURITY.md", "README.md", ".changeset/2027-01-08-api-snapshot.md"}
    policy.check_release(title, paths | documents, BASE, "HEAD", True)
    monkeypatch.setattr(policy, "pypi_batch_open", lambda *_: False)
    with pytest.raises(policy.PolicyError, match="UTC"):
        policy.check_release(title, paths, BASE, "HEAD", True)

    def unknown(*_):
        raise ValueError("unverified")

    monkeypatch.setattr(policy, "pypi_batch_open", unknown)
    with pytest.raises(policy.PolicyError, match="PyPI"):
        policy.check_release(title, paths, BASE, "HEAD", True)
    monkeypatch.setattr(policy, "pypi_batch_open", lambda *_: True)
    for proposed, change, owner in [
        (title, paths, False),
        ("feat: bump", paths, True),
        ("release: prepare 1.2.5", paths, True),
        (title, paths - {"CHANGELOG.md"}, True),
        (title, paths - {"docs/release-log/v1.2.4.md"}, True),
        (title, paths | {"tests/test_core.py"}, True),
        (title, paths | {"tokenpak/core.py"}, True),
        (title, paths | {"docs/requirements.txt"}, True),
        (title, paths | {"docs/site/requirements-dev.txt"}, True),
        (title, paths | {"sdk/SECURITY.md"}, True),
        (title, paths | {".changeset/config.json"}, True),
        (title, paths | {".changeset/hooks/run.md"}, True),
        (title, paths | {".github/workflows/release.yml"}, True),
    ]:
        with pytest.raises(policy.PolicyError):
            policy.check_release(proposed, change, BASE, "HEAD", owner)
    for path in ("CHANGELOG.md", "docs/release-log/v1.2.4.md"):
        missing.add(path)
        with pytest.raises(policy.PolicyError, match="release log"):
            policy.check_release(title, paths, BASE, "HEAD", True)
        missing.clear()
    for key, value in [("version", "1.2.6"), ("text", "print(1)"), ("metadata", "b")]:
        old = extra[key]
        extra[key] = value
        with pytest.raises(policy.PolicyError):
            policy.check_release(title, paths, BASE, "HEAD", True)
        extra[key] = old
    # A second assignment wins at import time, also in a pull request that is no release.
    for again in ('__version__ = "9.9.9"', '__version__: str = "9.9.9"', '    __version__ = "9"'):
        extra["text"] = again + "\n"
        for name in (title, "feat: output"):
            with pytest.raises(policy.PolicyError, match="package version"):
                policy.check_release(name, paths, BASE, "HEAD", True)
    extra["text"] = ""


@pytest.mark.parametrize("target", ["1.2.3", "1.2.2", "1.1.9", "0.9.0"])
def test_a_release_version_must_increase(monkeypatch, target):
    numbers = {BASE: "1.2.3", "HEAD": target}
    monkeypatch.setattr(policy, "version_files", lambda ref: (numbers[ref], "", {}))
    monkeypatch.setattr(policy, "regular", lambda _: True)
    monkeypatch.setattr(policy, "pypi_batch_open", lambda *_: True)
    paths = {"CHANGELOG.md", f"docs/release-log/v{target}.md", *policy.VERSIONS, policy.INIT}
    with pytest.raises(policy.PolicyError, match="must increase|exact new version"):
        policy.check_release(f"release: prepare {target}", paths, BASE, "HEAD", True)


PROJECT = """[project]
name = "library"
{project}
[tool.setuptools.dynamic]
version = {{{source}}}
"""
DYNAMIC, SOURCE = 'dynamic = ["version"]', 'attr = "tokenpak.__version__"'


@pytest.mark.parametrize(
    "project,source,accepted",
    [
        (DYNAMIC, SOURCE, True),
        ('dynamic = ["version", "readme"]', SOURCE, True),
        ('version = "9.9.9"', SOURCE, False),
        (DYNAMIC + '\nversion = "9.9.9"', SOURCE, False),
        ('dynamic = ["readme"]', SOURCE, False),
        (DYNAMIC, 'attr = "tokenpak.other"', False),
        (DYNAMIC, 'file = "VERSION"', False),
    ],
)
def test_the_package_version_keeps_its_source(monkeypatch, checkout, project, source, accepted):
    checkout["paths"] = "pyproject.toml"
    plain = policy.git

    def git(*args):
        if args == ("show", "HEAD:pyproject.toml"):
            return PROJECT.format(project=project, source=source).encode()
        return plain(*args)

    monkeypatch.setattr(policy, "git", git)
    event = sample()
    event["pull_request"].update(title="build: settings", body="Changelog: none")
    if accepted:
        assert policy.check_event(event) == (BASE, None)
    else:
        with pytest.raises(policy.PolicyError, match="package version"):
            policy.check_event(event)


def test_this_repository_has_the_expected_version_source(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.setattr(policy, "git", lambda *_: (root / "pyproject.toml").read_bytes())
    policy.check_version_source()


EXCEPTION = "Emergency hotfix exception: {} on {}, {}"
REASON = "Requests fail after the update"


@pytest.fixture
def second_release_today(monkeypatch, checkout):
    """A complete release PR for 1.2.4 on the day that 1.2.3 shipped."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2027, 1, 8, 23, 59, tzinfo=UTC)

    def prepare(target="1.2.4"):
        numbers = {BASE: "1.2.3", "HEAD": target}
        monkeypatch.setattr(policy, "version_files", lambda ref: (numbers[ref], "", {}))
        checkout["paths"] = "\0".join(
            ["CHANGELOG.md", f"docs/release-log/v{target}.md", *policy.VERSIONS, policy.INIT]
        )
        event = sample()
        event["pull_request"]["title"] = f"release: prepare {target}"
        return event

    monkeypatch.setattr(policy, "datetime", Clock)
    monkeypatch.setattr(policy, "pypi_batch_open", lambda *_: False)
    monkeypatch.setattr(policy, "regular", lambda _: True)
    return prepare


def test_an_exception_opens_the_same_day_for_one_hotfix(second_release_today, capsys):
    event = second_release_today()
    line = EXCEPTION.format("1.2.4", "2027-01-08", REASON)
    event["pull_request"]["body"] = line + "\r\n\r\nNotes"
    assert policy.check_event(event) == (BASE, None)
    output = capsys.readouterr().out
    assert "1.2.4" in output and "2027-01-08" in output and REASON not in output
    event.update(action="edited", changes={"body": {"from": ""}})
    event["pull_request"]["body"] = line
    assert policy.check_event(event) == (BASE, None)


def test_a_release_is_no_fix_of_its_own(monkeypatch, second_release_today):
    monkeypatch.setattr(policy, "pypi_batch_open", lambda *_: True)
    event = second_release_today()
    # Its description can list the entries that it collects.
    event["pull_request"]["body"] = "- [x] Bug fix\nChangelog: Fixed: Totals.\nChangelog: none"
    assert policy.check_event(event) == (BASE, None)


@pytest.mark.parametrize(
    "action,changes",
    [
        ("synchronize", None),
        ("ready_for_review", None),
        ("reopened", None),
        ("edited", {"title": {"from": "release: prepare"}}),
    ],
)
def test_the_project_account_must_save_the_exception(second_release_today, action, changes):
    # Someone else can have added the line before the project account pushed or renamed.
    event = second_release_today()
    event["pull_request"]["body"] = EXCEPTION.format("1.2.4", "2027-01-08", REASON)
    event["action"] = action
    if changes:
        event["changes"] = changes
    with pytest.raises(policy.PolicyError, match="saved last by the project account"):
        policy.check_event(event)


@pytest.mark.parametrize(
    "lines",
    [
        [],
        ["Emergency hotfix exception:"],
        ["Notes", ("1.2.4", "2027-01-08", REASON)],
        ["", ("1.2.4", "2027-01-08", REASON)],
        ["> Example only:", ("1.2.4", "2027-01-08", REASON)],
        ["<blockquote>", "", ("1.2.4", "2027-01-08", REASON), "", "</blockquote>"],
        ["`Example only:", ("1.2.4", "2027-01-08", REASON), "`"],
        [("1.2.4", "2027-01-08", REASON), "is not approved."],
        [("1.2.4", "2027-01-08", REASON), "", ("1.2.4", "2027-01-08", REASON)],
        ["Emergency hotfix approved by the owner: 1.2.4 on 2027-01-08, " + REASON],
        [("1.2.4", "2027-01-07", REASON)],
        [("1.2.4", "2027-01-09", REASON)],
        [("1.2.5", "2027-01-08", REASON)],
        [("1.2.4", "2027-01-08", "")],
        [("1.2.4", "2027-01-08", "urgent")],
        [("1.2.4", "2027-01-08", "urgent repair")],
        [("1.2.4", "2027-01-08", "..........")],
        [("1.2.4", "2027-01-08", "<state the reason here>")],
        [("1.2.4", "2027-01-08", REASON)] * 2,
        ["<!--", ("1.2.4", "2027-01-08", REASON), "-->"],
        ["> " + EXCEPTION.format("1.2.4", "2027-01-08", REASON)],
        ["Do not release:", "```", ("1.2.4", "2027-01-08", REASON), "```"],
        ["~~~~", "~~~", ("1.2.4", "2027-01-08", REASON), "~~~~"],
        ["Example only.", "<pre><code>", ("1.2.4", "2027-01-08", REASON), "</code></pre>"],
        ["Example only. <code>", ("1.2.4", "2027-01-08", REASON), "</code>"],
        ["<PRE class='a'>", ("1.2.4", "2027-01-08", REASON)],
        ["<code>Example only:", ("1.2.4", "2027-01-08", REASON), "</code>"],
        ["Emergency hotfix <!-- a", "b -->exception: 1.2.4 on 2027-01-08, " + REASON],
        ["Emergency hotfix exception: 1.2.4 on <!-- a", "b -->2027-01-08, " + REASON],
    ],
)
def test_an_incomplete_exception_does_not_open_the_day(second_release_today, lines):
    event = second_release_today()
    event["pull_request"]["body"] = "\n".join(
        line if isinstance(line, str) else EXCEPTION.format(*line) for line in lines
    )
    with pytest.raises(policy.PolicyError, match="UTC"):
        policy.check_event(event)


@pytest.mark.parametrize("target", ["1.2.5", "1.3.0", "2.0.0"])
def test_only_the_next_patch_version_can_be_an_emergency(second_release_today, target):
    event = second_release_today(target)
    for named in (target, "1.2.4"):
        event["pull_request"]["body"] = EXCEPTION.format(named, "2027-01-08", REASON)
        with pytest.raises(policy.PolicyError, match="next patch version"):
            policy.check_event(event)


def test_an_exception_replaces_no_other_release_rule(monkeypatch, second_release_today, checkout):
    event = second_release_today()
    event["pull_request"]["body"] = EXCEPTION.format("1.2.4", "2027-01-08", REASON)
    event["sender"]["login"] = "collaborator"
    with pytest.raises(policy.PolicyError, match="saved last by the project account"):
        policy.check_event(event)
    event["sender"]["login"] = "project"
    event["pull_request"]["user"]["login"] = "collaborator"
    with pytest.raises(policy.PolicyError, match="project release PR"):
        policy.check_event(event)
    event["pull_request"]["user"]["login"] = "project"
    release = checkout["paths"]
    checkout["paths"] = release + "\0tokenpak/core.py"
    with pytest.raises(policy.PolicyError, match="Separate product"):
        policy.check_event(event)
    checkout["paths"] = release

    def unknown(*_):
        raise ValueError("unverified")

    monkeypatch.setattr(policy, "pypi_batch_open", unknown)
    with pytest.raises(policy.PolicyError, match="on PyPI"):
        policy.check_event(event)


def report(tmp_path, *cases):
    path = tmp_path / "report.xml"
    rows = "".join(f'<testcase classname="t" name="{name}">{row}</testcase>' for name, row in cases)
    path.write_text(f"<testsuites><testsuite>{rows}</testsuite></testsuites>")
    return path


def pytest_result(path, status):
    return runner._pytest_result(path, status, path.parent)


def failure(message, place="tests/test_costs.py:3"):
    kind = message.split(":")[0]
    place = place.replace("<", "&lt;")
    return f'<failure message="{message}">E   {message}\n\n{place}: {kind}</failure>'


@pytest.mark.parametrize(
    "message,state",
    [
        ("assert 1 == 2", "failed"),
        ("AssertionError: totals", "failed"),
        ("Failed: DID NOT RAISE ValueError", "failed"),
        ("Failed: DID NOT WARN. No warnings were emitted.", "failed"),
        ("KeyError: 'total'", "failed"),
        ("RecursionError: maximum recursion depth exceeded", "failed"),
        ("AttributeError: 'NoneType' object has no attribute 'get'", "failed"),
        ("AttributeError: 'str' object has no attribute 'get'", "failed"),
        ("TypeError: unsupported operand type(s) for +: 'int' and 'str'", "failed"),
        ("UnboundLocalError: cannot access local variable 'x'", "failed"),
        ("NameError: name 'assert_total' is not defined", "unreached"),
        ("FileNotFoundError: [Errno 2] No such file or directory: 'a.json'", "unreached"),
        ("ImportError: cannot import name 'total'", "unreached"),
        ("ModuleNotFoundError: No module named 'total'", "unreached"),
        ("AttributeError: module 'costs' has no attribute 'assert_total'", "unreached"),
        ("AttributeError: 'Costs' object has no attribute 'total'", "unreached"),
        ("TypeError: total() got an unexpected keyword argument 'exact'", "unreached"),
        ("TypeError: total() takes 1 positional argument but 2 were given", "unreached"),
        ("TypeError: total() missing 1 required positional argument: 'a'", "unreached"),
        ("TypeError: total() got multiple values for argument 'a'", "unreached"),
        (
            "TypeError: total() got some positional-only arguments passed as keyword arguments: 'a'",
            "unreached",
        ),
        ("TypeError: Costs() takes no arguments", "unreached"),
        ("TypeError: Costs() takes no keyword arguments", "unreached"),
        ("TypeError: object.__init__() takes exactly one argument (the instance)", "unreached"),
        ("TypeError: total expected at most 1 argument, got 2", "unreached"),
        ("TypeError: argument of type 'NoneType' is not iterable", "failed"),
        ("TypeError: float() argument must be a string or a real number, not 'list'", "failed"),
        ("[XPASS(strict)] ", "unreached"),
    ],
)
def test_a_base_failure_must_show_behavior(tmp_path, message, state):
    path = report(tmp_path, ("test_a", failure(message)), ("test_b", ""))
    assert pytest_result(path, 1).state == state


@pytest.mark.parametrize(
    "cases,status,state",
    [
        ([("a", "")], 0, "passed"),
        ([("a", ""), ("b", '<skipped type="pytest.skip"/>')], 0, "passed"),
        ([("a", '<skipped type="pytest.skip"/>')], 0, "skipped"),
        ([("a", '<skipped type="pytest.xfail"/>')], 0, "invalid"),
        ([("a", "<skipped/>")], 0, "invalid"),
        ([("a", "<error/>")], 1, "invalid"),
        ([("a", failure("assert 0") + "<error/>")], 1, "invalid"),
        ([("a", failure("assert 0"))], 0, "invalid"),
        ([("a", failure("NameError: name 'a'"))], 0, "invalid"),
        ([("a", failure("assert 0"))], 2, "invalid"),
        ([("a", "")], 1, "invalid"),
        ([], 0, "invalid"),
        ([], 5, "invalid"),
    ],
)
def test_replay_reads_every_reported_case(tmp_path, cases, status, state):
    assert pytest_result(report(tmp_path, *cases), status).state == state


def jest(path, *cases, **changes):
    tests = [{"fullName": n, "status": s, "failureMessages": m} for n, s, m in cases]
    data = {
        "numTotalTests": len(tests),
        "numRuntimeErrorTestSuites": 0,
        "success": all(test["status"] != "failed" for test in tests),
        "testResults": [{"assertionResults": tests}],
    }
    path.write_text(json.dumps(data | changes))
    return path


@pytest.mark.parametrize(
    "place,state",
    [
        ("library/costs.py:3", "failed"),
        ("costs.py:3", "failed"),
        ("tests/test_costs.py:3", "unreached"),
        ("tests/helpers/costs.py:3", "unreached"),
        ("library/tests/costs.py:3", "unreached"),
        ("test_costs.py:3", "unreached"),
        ("../site/costs.py:3", "unreached"),
        ("/usr/lib/python3.11/json/decoder.py:3", "unreached"),
        ("venv/lib/site-packages/costs.py:3", "unreached"),
        # A test that changes its folder gets full paths.
        ("{root}/library/costs.py:3", "failed"),
        ("{root}/tests/costs.py:3", "unreached"),
        ("{root}/venv/lib/site-packages/costs.py:3", "unreached"),
        ("<frozen importlib._bootstrap>:3", "unreached"),
        ("C:\\python\\json\\decoder.py:3", "unreached"),
        ("", "unreached"),
    ],
)
def test_a_crash_in_the_product_is_behavior(tmp_path, place, state):
    # The product itself can call a name that does not exist. The base shows that fault.
    place = place.format(root=tmp_path.as_posix())
    for message in (
        "NameError: name 'json' is not defined",
        "AttributeError: 'A' object has no b",
        "FileNotFoundError: [Errno 2] No such file or directory: 'a.json'",
    ):
        path = report(tmp_path, ("test_a", failure(message, place)))
        assert pytest_result(path, 1).state == state
    path = report(tmp_path, ("test_a", failure("assert 1 == 2", place)))
    assert pytest_result(path, 1).state == "failed"


@pytest.mark.parametrize(
    "places,state",
    [
        # The project calls a library, and the library raises the error.
        (
            ["tests/test_costs.py:3", "library/costs.py:3", "/usr/lib/python3.11/json/a.py:3"],
            "failed",
        ),
        (
            ["tests/test_costs.py:3", "library/costs.py:3", "<frozen importlib._bootstrap>:3"],
            "failed",
        ),
        # The test calls the library itself.
        (["tests/test_costs.py:3", "<frozen importlib._bootstrap>:3"], "unreached"),
        # The project calls back into the test.
        (["tests/test_costs.py:3", "library/costs.py:3", "tests/test_costs.py:9"], "unreached"),
    ],
)
def test_the_last_place_in_the_project_decides(tmp_path, places, state):
    *first, last = places
    text = failure("TypeError: a() got an unexpected keyword argument 'b'", last)
    lead = "\n\n".join(f"{place}: " for place in first) + "\n\n"
    path = report(tmp_path, ("test_a", text.replace(">E ", ">" + lead.replace("<", "&lt;") + "E ")))
    assert pytest_result(path, 1).state == state


@pytest.mark.parametrize("name,state", [("{root}/a.json", "unreached"), ("{root}2/a", "failed")])
def test_a_file_that_the_product_did_not_write_is_behavior(tmp_path, name, state):
    name = name.format(root=tmp_path.as_posix())
    text = failure(f"FileNotFoundError: [Errno 2] No such file or directory: '{name}'")
    assert pytest_result(report(tmp_path, ("test_a", text)), 1).state == state
    text = f"Error: ENOENT: no such file or directory, open '{name}'"
    path = jest(tmp_path / "jest.json", ("a", "failed", [text]))
    assert runner._jest_result(path, 1, tmp_path).state == state


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("other", ["", '<skipped type="pytest.skip"/>'])
def test_cases_with_one_name_stay_apart(tmp_path, order, other):
    bad = failure("assert 1 == 2")
    before = pytest_result(report(tmp_path, *[("a", other), ("a", bad)][::order]), 1)
    # The failing case disappeared, or it is skipped while the other one passes.
    for rest in ([], [("a", '<skipped type="pytest.skip"/>')]):
        after = pytest_result(report(tmp_path, ("a", ""), *rest), 0)
        with pytest.raises(runner.EvidenceError, match="Each case"):
            runner._check_merge(before, after, "")
    runner._check_merge(before, pytest_result(report(tmp_path, ("a", ""), ("a", "")), 0), "")


def test_one_missing_name_spoils_the_evidence(tmp_path):
    rows = ("a", failure("assert 1 == 2")), ("b", failure("NameError: name 'total'"))
    assert pytest_result(report(tmp_path, *rows), 1).state == "unreached"


def test_replay_reads_every_jest_case(tmp_path):
    path = tmp_path / "jest.json"

    def read(*cases, status, **changes):
        return runner._jest_result(jest(path, *cases, **changes), status, tmp_path)

    good, bad = ("a", "passed", []), ("b", "failed", ["Error: expect(received).toBe(expected)"])
    assert read(good, bad, status=1) == outcome("failed", "b", "a")
    assert runner._jest_result(tmp_path / "none", 1, tmp_path).state == "invalid"
    assert pytest_result(tmp_path / "none", 4).state == "invalid"
    assert read(good, status=0).state == "passed"
    assert read(("a", "pending", []), status=0).state == "skipped"
    for message in (
        "TypeError: (0 , _src.total) is not a function",
        "TypeError: _src.Total is not a constructor",
        "TypeError: m.total is not a function",
        "TypeError: total is not a function",
        "ReferenceError: total is not defined",
        "Error: ENOENT: no such file or directory, open 'a.json'",
    ):
        for place, state in (
            ("sdk/src/costs.ts", "failed"),
            ("sdk/tests/costs.test.ts", "unreached"),
            ("sdk/src/costs.spec.ts", "unreached"),
            ("sdk/src/__tests__/helper.ts", "unreached"),
            ("sdk/node_modules/costs/index.js", "unreached"),
            ("../elsewhere.js", "unreached"),
        ):
            where = (tmp_path / place).as_posix()
            stack = f"{message}\n    at total ({where}:3:12)\n    at Object.<anonymous> (/x.test.ts:1:1)"
            assert read(good, ("b", "failed", [stack]), status=1).state == state
            stack = f"{message}\n    at {where}:3:12"
            assert read(good, ("b", "failed", [stack]), status=1).state == state
        assert read(("b", "failed", [message]), status=1).state == "unreached"
    # The product calls back into a helper of the test. Jest names the last place first.
    at = "".join(
        f"\n    at f ({(tmp_path / name).as_posix()}:3:12)" for name in ("tests/a.ts", "src/a.ts")
    )
    case = ("b", "failed", ["TypeError: total is not a function" + at])
    assert read(case, status=1).state == "unreached"
    for cases, changes, status in (
        ([good, bad], {}, 0),
        ([good], {}, 1),
        ([good], {"success": False}, 0),
        ([good], {"numRuntimeErrorTestSuites": 1}, 0),
        ([good], {"numTotalTests": 2}, 0),
        ([("a", "todo", [])], {}, 0),
        ([], {}, 0),
    ):
        assert read(*cases, status=status, **changes).state == "invalid"


def test_the_exact_test_reaches_the_runner(tmp_path, monkeypatch):
    calls, folders = [], []

    def run(tree, args, *, check=True, tools=""):
        calls.append((tree, args))
        folders.append(tools)
        return 0

    monkeypatch.setattr(runner, "_run", run)
    monkeypatch.setattr(runner, "_pytest_result", lambda path, status, root: (path, status, root))
    monkeypatch.setattr(runner, "_jest_result", lambda path, status, root: (path, status))
    monkeypatch.setattr(runner.shutil, "which", lambda name: name)
    path = tmp_path / "report"
    assert runner._test(tmp_path, "python", NODE, path, False) == (path, 0, tmp_path.resolve())
    home = tmp_path / "report.python"
    start = [str(home / ("Scripts" if os.name == "nt" else "bin") / "python"), "-m"]
    python = [*start, "pytest", "--junitxml", str(path), "-q", NODE]
    install = [*start, "pip", "install", "-e", ".[dev]"]
    new = [sys.executable, "-m", "venv", str(home)]
    assert calls == [(tmp_path, new), (tmp_path, install), (tmp_path, python)]
    assert folders == ["", *[str(Path(start[0]).parent)] * 2]
    package = tmp_path / "packages/add-on"
    package.mkdir(parents=True)
    groups = '[project.optional-dependencies]\n{} = ["a"]\ndev = ["b"]\n'
    (tmp_path / "pyproject.toml").write_text(groups.format("plot"))
    (package / "pyproject.toml").write_text(groups.format("store"))
    for everything, core, extra in (
        (False, ".[dev]", "./packages/add-on[dev]"),
        (True, ".[dev,plot]", "./packages/add-on[dev,store]"),
    ):
        runner._test(tmp_path, "python", f"packages/add-on/{NODE}", path, everything)
        assert calls[-2] == (tmp_path, [*install[:-1], core, "-e", extra])
        assert calls[-1] == (tmp_path, [*python[:-1], f"packages/add-on/{NODE}"])
    for package in ("sdk", "packages/tokenpak-js"):
        runner._test(tmp_path, "javascript", f"{package}/tests/a.test.ts", path, False)
        where, args = calls[-1]
        assert where == tmp_path / package
        assert args == [
            "npm",
            "test",
            "--",
            "--runInBand",
            "--runTestsByPath",
            "tests/a.test.ts",
            "--json",
            "--outputFile",
            str(path),
        ]


def test_a_test_finds_the_commands_of_its_own_environment(tmp_path):
    code = "import os, sys; sys.exit(os.environ['PATH'].split(os.pathsep)[0] != sys.argv[1])"
    for tools, status in ((str(tmp_path), 0), ("", 1)):
        args = [sys.executable, "-c", code, str(tmp_path)]
        assert runner._run(tmp_path, args, check=False, tools=tools) == status


def test_the_base_gets_the_test_with_its_data(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    names = [
        "tests/test_costs.py",
        "tests/data/costs.json",
        "sdk/src/__tests__/helper.ts",
        "library/costs.py",
        "library/tests.py",
    ]
    for name in names:
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        Path(name).write_text("new")
    calls = []

    gone = ["tests/data/before.json", "library/before.py"]

    def diff(args, **_):
        calls.append(args)
        found = gone if "--diff-filter=D" in args else names
        return "\0".join([*found, ""]).encode()

    monkeypatch.setattr(runner.subprocess, "check_output", diff)
    named = Path("sdk/src/costs.test.ts")
    assert runner._test_files(BASE, named) == (
        sorted([str(named.as_posix()), *names[:3]]),
        gone[:1],
    )
    assert calls[0][-2:] == [BASE, "HEAD"] and "--diff-filter=AMT" in calls[0]
    # The base cannot get a link, so the test could fail only because its data is missing.
    for check in ("is_symlink", "is_file"):
        with monkeypatch.context() as patch:
            patch.setattr(
                Path, check, lambda path: (path.name == "costs.json") is (check != "is_file")
            )
            with pytest.raises(runner.EvidenceError, match="regular file"):
                runner._test_files(BASE, named)


def outcome(state, failed="", passed=""):
    return runner.Outcome(state, runner.Counter(failed), runner.Counter(passed))


def commit_files(folder, files):
    """Replace the content of the repository and return the new commit."""

    def git(*args):
        names = ["-c", "user.name=Test", "-c", "user.email=test"]
        plain = ["-c", "core.autocrlf=false", "-c", "commit.gpgsign=false"]
        done = subprocess.run(
            ["git", *names, *plain, *args], cwd=folder, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    if not (folder / ".git").exists():
        git("init", "-q")
    for path in folder.iterdir():
        if path.name != ".git":
            shutil.rmtree(path)
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)
    git("add", "-A")
    git("commit", "-q", "--no-verify", "-m", "state")
    return git("rev-parse", "HEAD")


@pytest.mark.parametrize(
    "outcomes,platform,error",
    [
        ([outcome("failed", "a"), outcome("passed", "", "a")], "", None),
        ([outcome("failed", "a", "b"), outcome("passed", "", "abc")], "", None),
        ([outcome("failed", "a"), outcome("passed", "", "a")], "Windows", None),
        ([outcome("skipped"), outcome("skipped")], "Windows", None),
        ([outcome("skipped")], "", "skipped here"),
        ([outcome("passed", "", "a")], "", "title that starts with test:"),
        ([outcome("passed", "", "a")], "Windows", "already passes"),
        ([outcome("unreached")], "", "missing name"),
        ([outcome("invalid")], "", "run and fail"),
        ([outcome("invalid")], "macOS", "run and fail"),
        ([outcome("failed", "a"), outcome("failed", "a")], "", "run and pass"),
        ([outcome("failed", "a"), outcome("skipped")], "Windows", "run and pass"),
        # The failing case is gone, so only a case that always passed is left.
        ([outcome("failed", "a", "b"), outcome("passed", "", "b")], "", "Each case"),
        ([outcome("skipped"), outcome("passed", "", "a")], "Windows", "but not on"),
    ],
)
def test_replay_compares_clean_trees(tmp_path, monkeypatch, capsys, outcomes, platform, error):
    """Both trees have the test folders of the merge. Each run starts without files of another."""
    calls = []
    monkeypatch.chdir(tmp_path)
    test = NODE.split("::")[0]
    kept = {
        "library/costs.py": "old",
        "library/data.json": "old",
        test: "old",
        "tests/[a].json": "old",
    }
    gone = {"tests/data/before.json": "data", "tests/old": "a file", "tests/case/b.json": "data"}
    gone["tests/item[1].json"], same = "data", {"tests/item1.json": "data"}
    base = commit_files(tmp_path, kept | gone | same)
    added = {"tests/data/after.json": "data", "tests/old/a.json": "data", "tests/case": "a file"}
    files = dict.fromkeys(kept, "new") | added | same
    merge = commit_files(tmp_path, files)
    Path("tests/left.json").write_text("not in the commit")

    def fake_runner(tree, kind, name, report, everything):
        assert everything is (len(calls) >= len(outcomes))
        assert kind == "python" and name == NODE and not report.exists()
        found = {
            path.relative_to(tree).as_posix(): path.read_text()
            for path in tree.rglob("*")
            if path.is_file() and ".git" not in path.relative_to(tree).parts
        }
        state = found["library/costs.py"]
        assert found == files | {"library/costs.py": state, "library/data.json": state}
        calls.append(state)
        (tree / "tests/written.json").write_text("result of this run")
        home = report.with_suffix(".python")
        home.mkdir()  # The installed libraries of this run. Two sets need too much space.
        assert [path.name for path in tree.parent.glob("*.python")] == [home.name]
        report.write_text("report")
        return outcomes[(len(calls) - 1) % len(outcomes)]

    monkeypatch.setattr(runner, "_test", fake_runner)
    if error:
        with pytest.raises(runner.EvidenceError, match=error):
            runner.replay(base, "python", NODE, platform)
    else:
        runner.replay(base, "python", NODE, platform)
    assert merge != base and calls == ["old", "new"][: len(outcomes)] * (2 if error else 1)
    warned = "::warning::" in capsys.readouterr().out
    assert warned is (error is None and outcomes[0].state == "skipped")


REFUSED = runner.EvidenceError("A reason.")
BROKEN = subprocess.TimeoutExpired("pip", 600)
FAILED, PASSED, SKIPPED = outcome("failed", "a"), outcome("passed", "", "a"), outcome("skipped")


@pytest.mark.parametrize(
    "kind,first,second,error",
    [
        ("python", [FAILED, PASSED], None, None),
        ("python", [SKIPPED], [FAILED, PASSED], None),
        ("python", [PASSED], [FAILED, PASSED], None),
        # The code needs the library on both sides.
        ("python", [FAILED, FAILED], [FAILED, PASSED], None),
        ("python", [SKIPPED], [SKIPPED], "skipped here"),
        ("python", [SKIPPED], [PASSED], "already passes"),
        ("python", [FAILED, SKIPPED], [FAILED, FAILED], "run and pass"),
        ("javascript", [SKIPPED], None, "skipped here"),
    ],
)
def test_optional_libraries_come_second(tmp_path, monkeypatch, kind, first, second, error):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "_test_files", lambda *_: ([NODE], []))
    monkeypatch.setattr(runner, "_run", lambda *_: 0)
    monkeypatch.setattr(runner, "_git", lambda *_: "merge")
    left = [(False, result) for result in first] + [(True, result) for result in second or []]
    reports = set()

    def fake_test(tree, used, selector, path, everything):
        expected, result = left.pop(0)
        assert (used, selector, everything) == (kind, NODE, expected)
        reports.add(path)
        return result

    monkeypatch.setattr(runner, "_test", fake_test)
    count = len(left)
    if error:
        with pytest.raises(runner.EvidenceError, match=error):
            runner.replay(BASE, kind, NODE)
    else:
        runner.replay(BASE, kind, NODE)
    assert not left and len(reports) == count
    assert not any(path.exists() for path in reports)


@pytest.mark.parametrize("first", [REFUSED, BROKEN])
def test_a_failed_installation_does_not_hide_the_reason(tmp_path, monkeypatch, first):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "_test_files", lambda *_: ([NODE], []))
    monkeypatch.setattr(runner, "_run", lambda *_: 0)
    monkeypatch.setattr(runner, "_git", lambda *_: "merge")
    tries = [first, BROKEN]

    def fake_test(*_):
        raise tries.pop(0)

    monkeypatch.setattr(runner, "_test", fake_test)
    with pytest.raises(type(first)) as error:
        runner.replay(BASE, "python", NODE)
    assert error.value is first and len(tries) == (first is BROKEN)


def test_every_python_project_names_its_optional_libraries():
    """The second try reads them, and the first one needs the test libraries."""
    for project in (
        Path("."),
        *(path.parent for path in Path("packages").glob("*/pyproject.toml")),
    ):
        args = runner._project(project, ".", True)
        assert "dev" in args[1].strip(".[]").split(",")

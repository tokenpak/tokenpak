"""Release recommendations use an exact, fully explained main history."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts.release import plan


def pull(number=5, title="fix: rounding", body="Changelog: Fixed: Retain fractions."):
    return {"number": number, "title": title, "body": body}


def test_patch_minor_and_no_release():
    assert plan.proposal("v1.2.3", [pull()]).startswith("release: prepare 1.2.4")
    proposal = plan.proposal(
        "v1.2.3", [pull(), pull(6, "feat: output", "Changelog: Added: A new output.")]
    )
    assert proposal.startswith("release: prepare 1.3.0")
    assert "### Added" in proposal and "### Fixed" in proposal
    assert proposal.count("/pull/") == 2
    assert "No user-facing" in plan.proposal("v1.2.3", [pull(body="Changelog: none (tests only)")])
    assert "No user-facing" in plan.proposal("v1.2.3", [])


@pytest.mark.parametrize(
    "body",
    [
        "",
        "Changelog: unexpected",
        "Changelog: Fixed: ",
        "Changelog: Fixed: changes\ttext",
        "Changelog: none\nChangelog: Fixed: text",
        "Changelog: none\nChangelog: none",
        "~~~text\nChangelog: Fixed: example\n~~~",
        "<!--\nChangelog: Fixed: example\n-->",
        "Changelog: none\n~~~",
        "Changelog: Fixed: one\nBREAKING CHANGE: API",
        "- [x] Breaking change\nChangelog: Changed: one",
        "- [x] Breaking  change\nChangelog: Changed: one",
        "- [x] Breaking\n  change\nChangelog: Changed: one",
        "- [x] Breaking <!-- or not --> change\nChangelog: Changed: one",
        "- [x] New feature\nChangelog: none",
        "- [x] New\n  feature\nChangelog: none",
        "Changelog: Fixed: \ufe0f",
        "Changelog: Fixed: a\u034fb",
        "Changelog: Fixed: a\u3164b",
        "Changelog: Fixed: a\u200bb",
        "Changelog: Fixed: a\u2028b",
        "Changelog: Fixed: a\ufffdb",
        "Changelog: Fixed: a\U000e0101b",
        "Changelog: none (tests\tonly)",
        "Changelog: none (tests\ufe0f only)",
    ],
)
def test_uncertain_entry_holds_the_plan(body):
    with pytest.raises(ValueError):
        plan.proposal("v1.2.3", [pull(body=body)])


@pytest.mark.parametrize(
    "tag,prs",
    [
        ("v1.1.0-rc.1", [pull()]),
        ("v1.2.3", [pull(), pull()]),
        ("v1.2.3", [pull(title="fix(api)!: new syntax")]),
        ("v1.2.3", [pull(title="feat: new", body="Changelog: none")]),
        ("v1.2.3", [pull(title="feat!: new", body="Changelog: Added: one")]),
    ],
)
def test_do_not_guess_an_ambiguous_version(tag, prs):
    with pytest.raises(ValueError):
        plan.proposal(tag, prs)


@pytest.mark.parametrize(
    "line",
    [
        "Changelog Fixed: Round totals.",
        "Changelog - Fixed: Round totals.",
        "Changelog (Fixed): Round totals.",
        "Changelog entry: Round totals.",
        "- **Changelog** Known issues - Totals can be late.",
        "1. Changelog Removed - The old command.",
        "- [x] Changelog Added: A printer.",
        "Change log: Fixed: Round totals.",
        "Done. **Changelog** : Round totals.",
        "**Change log** Fixed: Round totals.",
        "`Changelog: Fixed:` Round totals.",
        "`Changelog: Fixed: Round totals.`",
        "Changelog none (tests only)",
        "Changlog: Fixed: Round totals.",
        "Changelog Fixed Round totals.",
        "changelog - fixed: Round totals.",
        "changelog entry - fixed - Round totals.",
        "Changelo: Fixed: Round totals.",
        "- Cahngelog: Fixed: Round totals.",
        "Changelo Fixed: Round totals.",
        "Changelo0g: Fixed: Round totals.",
        "Changelog 2: Fixed: Round totals.",
        "Changelog Bug fix: Round totals.",
        "New change log: Round totals.",
        "change-log Fixed: Round totals.",
        "CHANGELOGS Security \u2014 Hide the key.",
    ],
)
def test_a_mistyped_entry_does_not_disappear(line):
    with pytest.raises(ValueError, match="Ambiguous"):
        plan.entries(f"Changelog: Added: New printer.\n{line}")


@pytest.mark.parametrize(
    "line",
    [
        "## Changelog",
        "## Changelog lines",
        "Changelog lines:",
        "The changelog fixed a wrong date.",
        "Changelog guidance followed for this pull request",
        "Changelog entries use the accepted sections, such as Fixed: see the rules.",
        "The release command reads `Changelog: Fixed: ...` lines.",
        "CHANGELOG.md is unchanged.",
        "- `Changelog:` lines for the release:",
        "The word challenge: Fixed: is a section.",
        "Result: added: two rows.",
        "Status: Fixed in the last release.",
    ],
)
def test_prose_about_the_changelog_is_no_entry(line):
    assert plan.entries(f"Changelog: Added: New printer.\n{line}") == [("Added", "New printer.")]


def test_a_long_line_does_not_stop_the_checks():
    # In a child process, because nothing else can stop such a search on each system.
    code = """
from scripts.release import plan
for part in ["_.", "- ", "a ", "changelog ", "chlg", "changelog*", "`a", "ch l"]:
    line = part * (65000 // len(part))
    assert plan.mentions_entry(line) is False, part
    assert plan.mentions_entry(line + " changelog: Fixed: Totals.") is True, part
plan.visible("`" * 65000)
"""
    root = Path(plan.__file__).resolve().parents[2]
    subprocess.run([sys.executable, "-c", code], cwd=root, check=True, timeout=20)


def test_a_comment_inside_an_entry_does_not_cut_it():
    body = "Changelog: Changed: Keep the history <!-- issue 1 -->only when enabled."
    assert plan.entries(body) == [("Changed", "Keep the history only when enabled.")]


def test_a_checked_box_counts_like_the_title():
    draft = plan.proposal("v1.2.3", [pull(body="* [x] New feature\nChangelog: Changed: One.")])
    assert draft.startswith("release: prepare 1.3.0")
    draft = plan.proposal("v1.2.3", [pull(body="- [ ] New feature\nChangelog: Changed: One.")])
    assert draft.startswith("release: prepare 1.2.4")
    example = "~~~\n- [x] Breaking change\nBREAKING CHANGE: example\n~~~\nChangelog: Changed: One."
    assert plan.proposal("v1.2.3", [pull(body=example)]).startswith("release: prepare 1.2.4")


@pytest.mark.parametrize("words", [("Bug", "fix"), ("New", "feature"), ("Breaking", "change")])
@pytest.mark.parametrize(
    "item",
    [
        "- [x] {} {} (see below)",
        "- [x] [{} {}](https://github.com/example/project/issues/42)",
        "- [x] **[{} {}][1]**, see the issue",
        "- [x] [{}](https://example.com/a) {}",
        "- [x] <a href='https://example.com'>{} <b>{}</b></a>",
        "- [x] `{} {}`",
        "- [x] __{}__ _{}_",
        "- [x] \U0001f41b {} {}: text",
        "- [x] :bug: {} {}",
        "- [x] [{} {}](https://example.com/a_(b)c)",
        "- [x] {}-{}",
        "- [x]\n  {}\n  {}",
    ],
)
def test_a_checked_label_counts_with_any_markup(item, words):
    assert plan.checked(item.format(*words).split("\n")) == {words[1]}


@pytest.mark.parametrize(
    "text",
    [
        "- [ ] [Bug fix](https://example.com)",
        "- [x] Not a bug fix",
        "- [x] [Documentation](https://example.com/Bug fix)",
        "- [x] <a title='Bug fix'>Other</a>",
        "- [x] Bug\n- [ ] fix",
        "- [x]\n- [ ] Bug fix",
        "- [x]\n  - [ ] Bug fix",
        "- [x]\n  1. Bug fix",
        "- [x]\n\nBug fix",
        "[x] Bug fix",
        "- [x](https://example.com) Bug fix",
        "- [x]Bug fix",
    ],
)
def test_other_text_is_no_checked_label(text):
    assert not plan.checked(text.split("\n"))


@pytest.mark.timeout(20)
@pytest.mark.parametrize(
    "part", ["<", "<>", "](", "\n ", "*_", " ", "- [x]\n", "- [x] *", "<a", ":a", "](a"]
)
def test_a_long_description_is_read_quickly(part):
    text = "- [x] " + part * 20_000
    assert not plan.checked(text.split("\n"))
    assert not plan.mentions_entry(("changelog" + " " * 20_000) * 2)


@pytest.mark.parametrize(
    "body,lines,closed",
    [
        ("a\r\nb\rc\nd", ["a", "b", "c", "d"], True),
        ("a\n<!-- b\nc", ["a"], False),
        ("a <!-- b\nc", ["a <!-- b", "c"], True),
        ("a <!-- b\nc --> d\ne", ["a  d", "e"], True),
        ("a `<!--` b\nc --> d", ["a `<!--` b", "c --> d"], True),
        ("``a `<!--` b\nc --> d", ["``a `<!--` b", "c --> d"], True),
        ("``a ` <!--`` b\nc --> d", ["``a ` <!--`` b", "c --> d"], True),
        ("a `<!--`` b\nc --> d", ["a ` d"], True),
        ("```\n<!--\n```\na", ["a"], True),
        ("<!--\n```\n-->\na", ["", "a"], True),
        ("```a``` b\nc", ["```a``` b", "c"], True),
        ("a\n<pre>\nb\n</pre>\nc", ["a", "", "c"], True),
        ("a\n<pre>\nb", ["a"], False),
        ("a <code>b</code> c", ["a <code>b</code> c"], True),
        ("a <code>\nb\n</code> c", ["a  c"], True),
        ("a <code>\nb", ["a <code>", "b"], True),
        ("a <code class='b'>c\nd\n</code>\ne", ["a ", "e"], True),
        ("a <!-- b --> c <!-- d --> e", ["a  c  e"], True),
        ("a\n```\nb\n``\nc", ["a"], False),
        ("a\n````\nb\n```\nc\n````\nd", ["a", "d"], True),
        ("a --> b", ["a --> b"], True),
    ],
)
def test_hidden_text_ends_where_a_reader_sees_it_end(body, lines, closed):
    assert plan.visible(body) == (lines, closed)


def test_excludes_examples_and_comments():
    assert plan.entries(
        "~~~\nChangelog: Added: not here\n~~~\n<!-- Changelog: none -->\nChangelog: Fixed: Correct."
    ) == [("Fixed", "Correct.")]


def test_template_instructions_do_not_replace_the_actual_entry():
    template = Path(__file__).resolve().parents[2] / ".github/PULL_REQUEST_TEMPLATE.md"
    body = template.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        plan.entries(body)
    assert plan.entries(body + "\nChangelog: Fixed: Correct.") == [("Fixed", "Correct.")]
    assert plan.entries(body + "\nChangelog: none") == []


def test_first_parent_only_and_range_must_stay_current(monkeypatch):
    old, new = "a" * 40, "b" * 40
    pr = {
        **pull(),
        "base": {"ref": "main", "repo": {"full_name": plan.REPO}},
        "merged_at": "date",
        "merge_commit_sha": new,
    }
    data = {
        "releases/latest": {"tag_name": "v1.2.3"},
        "commits/v1.2.3": {"sha": old},
        "commits/main": {"sha": new},
        f"commits/{new}/pulls?per_page=100": [pr],
    }
    monkeypatch.setattr(plan, "_query", data.__getitem__)

    def history(args, *, text):
        assert args == ["git", "rev-list", "--first-parent", new] and text
        return new + "\n" + old + "\n"

    monkeypatch.setattr(plan.subprocess, "check_output", history)
    assert plan.collect() == ("v1.2.3", [pr])
    for broken in ([], [pr, pr], [{**pr, "merged_at": None}], [{**pr, "merge_commit_sha": old}]):
        data[f"commits/{new}/pulls?per_page=100"] = broken
        with pytest.raises(ValueError):
            plan.collect()
    data[f"commits/{new}/pulls?per_page=100"] = [pr]

    def moving(path):
        if path.endswith("per_page=100"):
            data["commits/main"] = {"sha": "c" * 40}
        return data[path]

    monkeypatch.setattr(plan, "_query", moving)
    with pytest.raises(ValueError, match="changed"):
        plan.collect()


def test_cannot_write_draft(monkeypatch):
    monkeypatch.setattr(plan, "collect", lambda: ("v1.2.3", []))

    def stop(*args, **kwargs):
        if not kwargs.get("file"):
            raise OSError("No output")

    monkeypatch.setattr(plan, "print", stop, raising=False)
    assert plan.main() == 1


def bot():
    return {
        **pull(title="deps: grouped update", body="Generated notes"),
        "user": {"id": 49699333, "login": "dependabot[bot]", "type": "Bot"},
        "head": {"ref": "dependabot/updates", "repo": {"full_name": plan.REPO}},
    }


def test_dependency_notes_follow_the_actual_distributed_change(monkeypatch):
    package = "packages/tokenpak-js/package.json"
    manifest = b'{"devDependencies":{"compiler":"1"},"version":"1"}'
    python = b'[project]\nname = "example"\n[project.optional-dependencies]\nserver = ["client<2"]'
    blobs = {
        (False, package): manifest,
        (True, package): manifest.replace(b'"1"', b'"2"', 1),
        (False, "pyproject.toml"): python,
        (True, "pyproject.toml"): python.replace(b"<2", b"<3"),
    }
    changed = {package, "packages/tokenpak-js/package-lock.json"}
    commit = "1" * 40

    def diff(args):
        if args[1] == "diff":
            assert args == [
                "git",
                "diff",
                "--no-renames",
                "--name-only",
                "-z",
                commit + "^1",
                commit,
            ]
            return ("\0".join(changed) + "\0").encode()
        assert args[1] == "show"
        revision, path = args[2].split(":")
        assert revision in (commit, commit + "^1")
        return blobs[(revision == commit, path)]

    monkeypatch.setattr(plan.subprocess, "check_output", diff)
    pr = bot()
    inferred = plan.with_dependency_entry(pr, commit)
    assert pr["body"] == "Generated notes"
    assert "No user-facing" in plan.proposal("v1.2.3", [inferred])
    blobs[(True, package)] = b'{"version":"2","devDependencies":{"compiler":"2"}}'
    with pytest.raises(ValueError):
        plan.proposal("v1.2.3", [plan.with_dependency_entry(pr, commit)])
    changed.clear()
    changed.add("uv.lock")
    assert "No user-facing" in plan.proposal("v1.2.3", [plan.with_dependency_entry(pr, commit)])
    changed.add("pyproject.toml")
    text = plan.proposal("v1.2.3", [plan.with_dependency_entry(pr, commit)])
    assert text.startswith("release: prepare 1.2.4") and "client" in text and "### Changed" in text
    blobs[(True, "pyproject.toml")] += b"\n[tool.other]\noption=true"
    with pytest.raises(ValueError):
        plan.proposal("v1.2.3", [plan.with_dependency_entry(pr, commit)])
    changed.add("tokenpak/main.py")
    with pytest.raises(ValueError):
        plan.proposal("v1.2.3", [plan.with_dependency_entry(pr, commit)])


def test_dependency_entries_never_override_a_person_or_an_explicit_note(monkeypatch):
    def unexpected(*_):
        pytest.fail("Unverified or explicitly documented updates stay on the ordinary path")

    monkeypatch.setattr(plan.subprocess, "check_output", unexpected)
    for row in (
        pull(body=""),
        {**bot(), "body": "Changelog: Security: Important change."},
        {**bot(), "body": "BREAKING CHANGE: Replaced API"},
        {**bot(), "body": "Notes\n- [x] Breaking change"},
        {**bot(), "user": {**bot()["user"], "id": 1}},
        {**bot(), "head": {**bot()["head"], "repo": {"full_name": "elsewhere/project"}}},
    ):
        assert plan.with_dependency_entry(row, "a" * 40) == row


def test_only_one_routine_batch_per_utc_day(monkeypatch):
    release = {"tag_name": "v1.2.3", "published_at": "2026-05-05T00:02:00Z"}
    monkeypatch.setattr(plan, "_query", lambda _: release)
    monkeypatch.setattr(
        plan, "pypi_batch_open", lambda version, now: version == "1.2.3" and now.day == 6
    )
    now = datetime(2026, 5, 5, 23, 58, tzinfo=UTC)
    assert "next UTC batch" in plan.daily_proposal("v1.2.3", [pull()], now)
    assert "No user-facing" in plan.daily_proposal("v1.2.3", [], now)
    assert plan.daily_proposal("v1.2.3", [pull()], datetime(2026, 5, 6, tzinfo=UTC)).startswith(
        "release: prepare 1.2.4"
    )
    for unusual in ("2026-05-05T00:00:00", "2026-05-06T01:00:00Z"):
        release["published_at"] = unusual
        with pytest.raises(ValueError):
            plan.daily_proposal("v1.2.3", [pull()], now)
    release["tag_name"] = "v1.2.4"
    with pytest.raises(ValueError, match="changed"):
        plan.daily_proposal("v1.2.3", [pull()], now)


def test_pypi_checks_all_distributions_and_holds_a_second_batch(monkeypatch):
    info = {"name": "tokenpak", "version": "1.2.3"}
    uploads = [
        {"upload_time_iso_8601": "2026-05-05T23:59:59Z"},
        {"upload_time_iso_8601": "2026-05-05T20:00:01-04:00"},
    ]
    monkeypatch.setattr(plan, "_pypi_metadata", lambda: {"info": info, "urls": uploads})
    day = datetime(2026, 5, 6, 9, tzinfo=UTC)
    assert not plan.pypi_batch_open("1.2.3", day)
    assert plan.pypi_batch_open("1.2.3", datetime(2026, 5, 7, tzinfo=UTC))
    monkeypatch.setattr(
        plan, "_query", lambda _: {"tag_name": "v1.2.3", "published_at": "2026-05-05T23:00:00Z"}
    )
    assert "next UTC batch" in plan.daily_proposal("v1.2.3", [pull()], day)


def test_the_planner_and_the_release_check_use_the_same_clock(monkeypatch):
    # The files reached PyPI before midnight and GitHub published the release after it.
    data = {
        "info": {"name": "tokenpak", "version": "1.2.3"},
        "urls": [{"upload_time_iso_8601": "2026-05-05T23:59:00Z"}],
    }
    monkeypatch.setattr(plan, "_pypi_metadata", lambda: data)
    release = {"tag_name": "v1.2.3", "published_at": "2026-05-06T00:04:00Z"}
    monkeypatch.setattr(plan, "_query", lambda _: release)
    now = datetime(2026, 5, 6, 9, tzinfo=UTC)
    assert plan.pypi_batch_open("1.2.3", now)
    assert plan.daily_proposal("v1.2.3", [pull()], now).startswith("release: prepare 1.2.4")


@pytest.mark.parametrize(
    "name,version,uploads",
    [
        ("another", "1.2.3", ["2026-05-04T00:00:00Z"]),
        ("tokenpak", "1.2.2", ["2026-05-04T00:00:00Z"]),
        ("tokenpak", "1.2.3", []),
        ("tokenpak", "1.2.3", ["2026-05-04T00:00:00"]),
        ("tokenpak", "1.2.3", ["2026-05-04T00:00:00Z", "2026-05-06T00:00:00Z"]),
        ("tokenpak", "1.2.3", [None]),
    ],
)
def test_pypi_does_not_infer_a_release_window(monkeypatch, name, version, uploads):
    data = {
        "info": {"name": name, "version": version},
        "urls": [{"upload_time_iso_8601": value} for value in uploads],
    }
    monkeypatch.setattr(plan, "_pypi_metadata", lambda: data)
    with pytest.raises(ValueError, match="PyPI"):
        plan.pypi_batch_open("1.2.3", datetime(2026, 5, 5, tzinfo=UTC))


def test_pypi_fails_closed_without_exposing_network_errors(monkeypatch):
    def offline():
        raise TimeoutError("synthetic private diagnostic")

    monkeypatch.setattr(plan, "_pypi_metadata", offline)
    with pytest.raises(ValueError, match="PyPI") as error:
        plan.pypi_batch_open("1.2.3", datetime(2026, 5, 5, tzinfo=UTC))
    assert "diagnostic" not in str(error.value)


@pytest.mark.parametrize("status", [200, 302, 429, 503])
def test_pypi_metadata_uses_only_the_fixed_public_endpoint(monkeypatch, status):
    https = Mock()
    connection = https.return_value
    response = connection.getresponse.return_value
    response.status = status
    response.read.return_value = b'{"info": {}}'
    monkeypatch.setattr(plan, "HTTPSConnection", https)
    if status == 200:
        assert plan._pypi_metadata() == {"info": {}}
        response.read.assert_called_once_with(8 * 1024 * 1024 + 1)
    else:
        with pytest.raises(ValueError):
            plan._pypi_metadata()
        response.read.assert_not_called()
    https.assert_called_once_with("pypi.org", timeout=15)
    connection.request.assert_called_once_with(
        "GET", "/pypi/tokenpak/json", headers={"Accept": "application/json"}
    )
    connection.close.assert_called_once_with()

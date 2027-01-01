"""Check proposed fixes and release boundaries using a read-only PR checkout.

Never turn a pull request description into shell code or log its contents.
Only a validated test path and a Python node ID can reach a test runner.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scripts.ci.regression_replay import EvidenceError, replay
from scripts.release.plan import declared, entries, mentions_entry, pypi_batch_open, visible

RELEASE = re.compile(r"release: prepare ((?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2})")
HOTFIX = "Emergency hotfix exception:"
# The section ends at the next heading, in each form that GitHub shows as one.
GATE_DELTA = re.compile(
    r"^ {0,3}#{1,6}[ \t]+Gate delta[ \t]*\n(.*?)(?=\Z|^ {0,3}(?:#{1,6}(?:[ \t]|$)|<h[1-6]\b)"
    r"|^(?! {0,3}(?:[-+*][ \t]|\d+[.)][ \t]|[>|]))(?=[^\n]*\S)[^\n]+\n {0,3}(?:=+|-+)[ \t]*$)",
    re.M | re.S | re.I,
)
PYTHON = re.compile(
    r"(?:packages/[\w.-]+/)?tests/(?:[\w.-]+/)*test_[\w.-]+\.py(?:::[A-Za-z_]\w*)?::test_\w+",
    re.ASCII,
)
JAVASCRIPT = re.compile(
    r"(?:sdk|packages/tokenpak-js)/(?:[\w.-]+/)*[\w.-]+\.(?:test|spec)\.[jt]sx?", re.ASCII
)
VERSIONS = ("version.json", "tokenpak/version.json")
INIT = "tokenpak/__init__.py"


class PolicyError(ValueError):
    """A fixed, public-safe message for the check summary."""


@dataclass(frozen=True)
class Regression:
    kind: str
    selector: str
    platform: str = ""

    @property
    def path(self) -> str:
        return self.selector.split("::", 1)[0]


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL)


def parse_evidence(body: str, changed: set[str]) -> Regression:
    fields = {}
    for name in ("Regression test", "Before", "After"):
        values = re.findall(rf"^{name}:[ \t]+([^\r\n]+)$", body, re.MULTILINE)
        if len(values) != 1:
            raise PolicyError(
                f"Supply exactly one {name} line for this fix. If no behavior was repaired, "
                "use a title, box and changelog section that say so."
            )
        fields[name] = values[0].strip()
    if not re.fullmatch(r"failed\b.+", fields["Before"], re.I) or not re.fullmatch(
        r"passed\b.+", fields["After"], re.I
    ):
        raise PolicyError("Describe the failed base case and the passing repair.")
    selector = fields["Regression test"]
    if len(selector) > 380 or any(part in (".", "..") for part in selector.split("/")):
        raise PolicyError("Use a repository-relative regression test.")
    if PYTHON.fullmatch(selector):
        regression = Regression("python", selector)
    elif JAVASCRIPT.fullmatch(selector):
        regression = Regression("javascript", selector)
    else:
        raise PolicyError(
            "Name a pytest test node in tests/ or packages/NAME/tests/, or a Jest test file in the "
            "changed package."
        )
    if regression.path not in changed:
        raise PolicyError("The regression test must be added or updated in this PR.")
    # Other text after the word can describe a reproduction. It changes nothing here.
    # The replay uses Python 3.11, so a skip there says nothing about that version or an older one.
    platforms = re.findall(
        r"^Platform: (Windows|macOS|Python 3\.(?:1[2-9]|[2-9]\d))[ \t]*$", body, re.MULTILINE
    )
    if len(platforms) > 1:
        raise PolicyError(
            "Use one Platform line, with Windows, macOS or a version like Python 3.12."
        )
    return replace(regression, platform="".join(platforms))


def regular(path: str) -> bool:
    """The proposed tree has an ordinary file at this path."""
    return git("ls-tree", "HEAD", "--", path).startswith((b"100644 blob ", b"100755 blob "))


def changelog_has_new_text(base: str, changed: set[str]) -> bool:
    """A mode change, a move, other spacing or line breaks or a removal is no entry."""
    if "CHANGELOG.md" not in changed or not regular("CHANGELOG.md"):
        return False
    before, after = (git("show", f"{ref}:CHANGELOG.md") for ref in (base, "HEAD"))
    known = b"".join(before.split())
    return any(b"".join(line.split()) not in known for line in after.splitlines())


def version_files(ref: str) -> tuple[str, str, dict[str, Any]]:
    root, package = (json.loads(git("show", f"{ref}:{path}")) for path in VERSIONS)
    if not isinstance(root, dict) or root != package:
        raise PolicyError("Both version manifests must agree.")
    number = root.pop("tokenpak_version")
    init = git("show", f"{ref}:{INIT}").decode()
    marker = f'__version__ = "{number}"'
    assignments = re.findall(r"^\s*__version__\s*(?::[^=\n]+)?=", init, re.M)
    if not isinstance(number, str) or init.splitlines().count(marker) != 1 or len(assignments) != 1:
        raise PolicyError("The package version must match both manifests.")
    return number, init.replace(marker, "__version__", 1), root


def check_version_source() -> None:
    """The package version must keep coming from the one checked assignment."""
    metadata = tomllib.loads(git("show", "HEAD:pyproject.toml").decode())
    project, source = metadata["project"], metadata["tool"]["setuptools"]["dynamic"]["version"]
    if (
        "version" in project
        or "version" not in project["dynamic"]
        or source != {"attr": "tokenpak.__version__"}
    ):
        raise PolicyError("Keep the package version in tokenpak/__init__.py.")


def hotfix_exception(body: str, current: str, target: str, now: datetime, by_project: bool) -> bool:
    """Accept a written exception for one patch version on one UTC day."""
    if HOTFIX not in body:
        return False
    # Nothing can come before the first line and make it a quotation or an example.
    first, *rest = re.split(r"\r\n?|\n", body)
    line = re.fullmatch(rf"{HOTFIX} (\S+) on (\d{{4}}-\d\d-\d\d), (.+)", first)
    major, minor, patch = map(int, current.split("."))
    expected = f"{major}.{minor}.{patch + 1}", now.astimezone(UTC).date().isoformat()
    if (
        not by_project
        or not line
        or (line[1], line[2]) != expected
        or target != expected[0]
        or len(re.findall(r"[^\W\d_]+", line[3])) < 3
        or "<" in line[3]
        or "".join(rest[:1]).strip()
        or HOTFIX in "\n".join(rest)
    ):
        raise PolicyError(
            "An emergency hotfix needs its line once, as the first line of the description with an "
            "empty line after it, saved last by the project account. Give the next patch version, "
            "today's UTC date and the reason in at least three words."
        )
    print(f"::notice::Emergency exception: {target} is a second release on {expected[1]} (UTC).")
    return True


def check_release(
    title: str,
    changed: set[str],
    base: str,
    head: str,
    official: bool,
    body: str = "",
    by_project: bool = False,
) -> None:
    if not (title.startswith("release:") or changed.intersection({*VERSIONS, INIT})):
        return
    current, old_init, old_metadata = version_files(base)
    target, new_init, new_metadata = version_files(head)
    if current == target and not title.startswith("release:"):
        return
    match = RELEASE.fullmatch(title)
    if not official or not match or match[1] != target or current == target:
        raise PolicyError(
            "A version change requires a project release PR naming the exact new version."
        )
    if tuple(map(int, target.split("."))) <= tuple(map(int, current.split("."))):
        raise PolicyError("A release version must increase.")
    # The release checks need the supported versions in SECURITY.md and a changeset
    # note for a new API snapshot.
    allowed = {
        *VERSIONS,
        INIT,
        "CHANGELOG.md",
        "README.md",
        "SECURITY.md",
        "tokenpak/_snapshots/public-api.json",
    }
    if (
        old_init != new_init
        or old_metadata != new_metadata
        or any(
            p not in allowed
            and (not p.startswith("docs/") or re.search(r"requirements[^/]*\.txt$", p))
            and not re.fullmatch(r"\.changeset/[\w.-]+\.md", p)
            for p in changed
        )
    ):
        raise PolicyError(
            "Separate product, test, dependency and workflow changes from the release."
        )
    notes = {"CHANGELOG.md", f"docs/release-log/v{target}.md"}
    if not notes <= changed or not all(map(regular, notes)):
        raise PolicyError("Update the changelog and the release log for the proposed version.")
    now = datetime.now(UTC)
    try:
        available = pypi_batch_open(current, now)
    except ValueError:
        raise PolicyError(
            "Verify the previous version and upload times on PyPI, then rerun."
        ) from None
    # The exception covers only the wait for the next day. An unverified previous
    # version has already stopped above.
    if not available and not hotfix_exception(body, current, target, now, by_project):
        raise PolicyError("Today’s PyPI batch has shipped. Rerun after midnight UTC.")


def check_event(event: dict[str, Any]) -> tuple[str, Regression | None]:
    pr = event["pull_request"]
    repository = event["repository"]
    title = pr["title"].strip()
    head = pr["head"]["sha"]
    if not re.fullmatch("[0-9a-f]{40}", head):
        raise PolicyError("Expected a full head commit ID.")
    # The workflow checks out the test merge. Refuse a stale or head-only checkout.
    # Its first parent is the base. The event can name an older commit of the branch.
    parents = git("show", "-s", "--format=%P", "HEAD").decode().split()
    if len(parents) != 2 or parents[1] != head:
        raise PolicyError("Run against GitHub's current test merge.")
    base = parents[0]
    owner = repository["owner"]["login"]
    official = (
        pr["user"]["login"] == owner and pr["head"]["repo"]["full_name"] == repository["full_name"]
    )
    if pr["head"]["ref"].startswith(("maintainer/", "release/")) and not official:
        raise PolicyError("Use the project account for official branches or a contributor branch.")
    if official and event["action"] == "opened" and not pr["draft"]:
        # A later event cannot show how the work was opened. So this is only a reminder.
        print("::warning::Open official work as a draft. Confirm checks before requesting review.")
    written = pr.get("body") or ""
    lines, _ = visible(written)
    body = "\n".join(lines)
    kinds = declared(title, lines)
    # Compare the proposed merge tree to its first parent, not two diverged tips.
    changed = set(
        git("diff", "--name-only", "--no-renames", "-z", base, "HEAD").decode().split("\0")
    ) - {""}
    # Only the event that saves the description shows who wrote it. After a push or
    # any other event, the project account must save the description again.
    saved = event["action"] == "opened" or "body" in event.get("changes", {})
    by_project = official and saved and event["sender"]["login"] == owner
    if "pyproject.toml" in changed:
        check_version_source()
    check_release(title, changed, base, "HEAD", official, written, by_project)
    workflows = {
        path
        for path in changed
        if path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml"))
    }
    if workflows:
        section = GATE_DELTA.search(body)
        if not section or not re.search(
            r"\b(added|modified|removed|no gate change)\b", section[1], re.I
        ):
            raise PolicyError("Describe the workflow changes under a Gate delta heading.")
        # Match complete repository-relative paths, including both sides of a rename.
        for path in workflows:
            name = rf"(?:^|[\s`'\"(\[*_,:>])(?:\./)?{re.escape(path)}(?=$|[\s`'\")\]*,:;!?<]|[._](?:\W|$))"
            if not re.search(name, section[1]):
                raise PolicyError("Name every changed workflow path in the Gate delta section.")
    regression = None
    # A release collects earlier fixes. A text-only repair has no behavior to replay.
    if (
        "fix" in kinds
        and not title.startswith("release:")
        and any(not path.endswith(".md") for path in changed)
    ):
        regression = parse_evidence(body, changed)
        if not regular(regression.path):
            raise PolicyError("The regression test must be a regular file in the proposed tree.")
    edited = changelog_has_new_text(base, changed)
    # The planner reads these lines also when the change edits the changelog itself.
    noted = not title.startswith("release:") and any(map(mentions_entry, lines))
    if official and (noted or not edited):
        try:
            notes = entries(written)
        except ValueError:
            raise PolicyError(
                "Provide unambiguous Changelog lines for the release planner. "
                "No other line can look like one."
            ) from None
        if "feature" in kinds and not notes and not edited:
            raise PolicyError("Include a Changelog entry for the new feature.")
    return base, regression


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    try:
        path = Path(os.environ["GITHUB_EVENT_PATH"])
        base, case = check_event(json.loads(path.read_bytes()))
        if args.replay:
            if not case:
                raise PolicyError("Missing regression test at replay time.")
            replay(base, case.kind, case.selector, case.platform)
        else:
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
                print("kind=" + (case.kind if case else "none"), file=out)
    except (PolicyError, EvidenceError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        subprocess.SubprocessError,
        RuntimeError,
    ):
        print("::error::Could not verify the PR or replay the regression.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

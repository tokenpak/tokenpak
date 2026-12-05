"""Exercise the release-preparation recipe as printed in AGENTS.md."""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "tokenpak/tokenpak"
TAG = "v1.0.0"
DATE = "2026-01-02"

pytestmark = pytest.mark.skipif(
    os.name != "posix" or any(shutil.which(tool) is None for tool in ("bash", "dash", "git", "jq")),
    reason="The documented collection block requires POSIX bash, dash, Git and jq",
)


def git(cwd, env, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True, timeout=20
    ).stdout.strip()


def listed_pr(number, body, commit):
    return {**description(number, body), "mergeCommit": {"oid": commit}}


def description(number, body):
    return {"number": number, "title": f"Pull request {number}", "body": body}


@pytest.fixture
def history(tmp_path):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Release Test",
        GIT_AUTHOR_EMAIL="release@example.invalid",
        GIT_COMMITTER_NAME="Release Test",
        GIT_COMMITTER_EMAIL="release@example.invalid",
        GIT_AUTHOR_DATE=f"{DATE}T12:00:00Z",
        GIT_COMMITTER_DATE=f"{DATE}T12:00:00Z",
        LC_ALL="C",
    )
    remote = tmp_path / "remote"
    git(tmp_path, env, "init", "-b", "main", str(remote))
    commits = {}
    for subject in ("tagged", "listed-first", "omitted-first", "omitted-last", "direct"):
        git(remote, env, "commit", "--allow-empty", "-m", subject)
        commits[subject] = git(remote, env, "rev-parse", "HEAD")
    git(remote, env, "tag", TAG, commits["tagged"])
    tree = git(remote, env, "rev-parse", "HEAD^{tree}")
    commits["side"] = git(remote, env, "commit-tree", tree, "-p", commits["tagged"], "-m", "side")
    commits["main"] = git(
        remote,
        env,
        "commit-tree",
        tree,
        "-p",
        commits["direct"],
        "-p",
        commits["side"],
        "-m",
        "main",
    )
    git(remote, env, "update-ref", "refs/heads/main", commits["main"])
    commits["outside"] = git(remote, env, "commit-tree", tree, "-m", "outside")
    git(remote, env, "branch", "outside", commits["outside"])
    checkout = tmp_path / "checkout"
    git(tmp_path, env, "clone", "--", str(remote), str(checkout))
    git(checkout, env, "config", "core.abbrev", "7")
    return checkout, env, commits


@pytest.fixture
def collect(tmp_path, history):
    checkout, env, commits = history
    match = re.search(
        r"^### Release preparation\n.*?^\x60{3}bash\n(.*?)^\x60{3}$",
        (ROOT / "AGENTS.md").read_text(encoding="utf-8"),
        re.M | re.S,
    )
    assert match, "Release preparation must contain the executable bash block"
    binaries = tmp_path / "bin"
    binaries.mkdir()
    responses_path = tmp_path / "responses.json"
    calls_path = tmp_path / "calls.jsonl"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    stub = binaries / "gh"
    stub.write_text(
        "#!/bin/sh\n"
        f"exec {shlex.quote(sys.executable)} -I -c "
        + shlex.quote(
            "import json, sys\n"
            "from pathlib import Path\n"
            "responses, calls, *args = sys.argv[1:]\n"
            "with Path(calls).open('a', encoding='utf-8') as log:\n"
            "    print(json.dumps(args), file=log)\n"
            "try:\n"
            "    print(json.loads(Path(responses).read_text(encoding='utf-8'))[' '.join(args)])\n"
            "except KeyError:\n"
            "    sys.exit(f'Unexpected gh call: {args!r}')\n"
        )
        + f' {shlex.quote(str(responses_path))} {shlex.quote(str(calls_path))} "$@"\n',
        encoding="utf-8",
    )
    stub.chmod(0o700)
    env.update(PATH=f"{binaries}{os.pathsep}{os.environ['PATH']}", TMPDIR=str(scratch))
    env.pop("BASH_ENV", None)

    def run(records, *, links=None, fetched=None):
        links = links or {}
        responses = {
            f"release view -R {REPOSITORY} --json tagName --jq .tagName": TAG,
            f"api repos/{REPOSITORY}/commits/main --jq .sha": commits["main"],
            f"pr list -R {REPOSITORY} --state merged --base main --search merged:>={DATE}"
            " --limit 300 --json number,title,body,mergeCommit": json.dumps(records),
        }
        responses.update(
            {
                f"api repos/{REPOSITORY}/commits/{oid}/pulls": json.dumps(
                    [{"number": number} for number in links.get(subject, [])]
                )
                for subject, oid in commits.items()
                if subject not in {"tagged", "outside", "side"}
            }
        )
        responses.update(
            {
                f"pr view {number} -R {REPOSITORY} --json number,title,body": json.dumps(record)
                for number, record in (fetched or {}).items()
            }
        )
        responses_path.write_text(json.dumps(responses), encoding="utf-8")
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-c", match[1]],
            cwd=checkout,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )
        calls = [json.loads(line) for line in calls_path.read_text(encoding="utf-8").splitlines()]
        return result, calls

    return run


def sections(result):
    assert result.returncode == 0, result.stdout + result.stderr
    parts = re.split(r"^== \((\d+)\)[^\n]*\n", result.stdout, flags=re.M)
    return {
        int(number): lines.splitlines()
        for number, lines in zip(parts[1::2], parts[2::2], strict=True)
    }


def test_collects_malformed_candidates_and_reports_missing_lines(collect, history):
    _, _, commits = history
    result, _ = collect(
        [
            listed_pr(101, None, commits["listed-first"]),
            listed_pr(102, "- changelog: fixed: Missing prefix", commits["omitted-first"]),
            listed_pr(
                103,
                "Changelog: fixed: Wrong case\n"
                "Changelog: None\n"
                "Changelog: Added:\n"
                "Changelog: Fixed: Hidden\u200b character\n"
                "Continues on another line\n"
                "\n"
                "See the <b>change</b> log guide.",
                commits["main"],
            ),
        ]
    )
    output = sections(result)
    # Collection exposes candidates and their context for manual classification.
    assert output[4] == [
        "#102\tL1\t- changelog: fixed: Missing prefix",
        "#103\tL1\tChangelog: fixed: Wrong case",
        "#103\tL2\tChangelog: None",
        "#103\tL3\tChangelog: Added:",
        "#103\tL4\tChangelog: Fixed: Hidden\ufffd character",
        "#103\tL5+\tContinues on another line",
    ]
    assert output[5] == ["#101\tPull request 101", "#102\tPull request 102"]
    assert output[9] == ["#103\tL7\tSee the <b>change</b> log guide."]


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
def test_normalizes_description_line_endings(collect, history, newline):
    _, _, commits = history
    body = newline.join(
        ["Summary", "Changelog: Fixed: Correct the count.", "", "See the change log guide."]
    )
    result, _ = collect([listed_pr(101, body, commits["main"])])
    output = sections(result)
    assert output[4] == ["#101\tL2\tChangelog: Fixed: Correct the count."]
    assert output[5] == []
    assert output[9] == ["#101\tL4\tSee the change log guide."]


@pytest.mark.parametrize(
    "merge_fields",
    [
        {},
        {"mergeCommit": None},
        {"mergeCommit": []},
        {"mergeCommit": {}},
        {"mergeCommit": {"oid": 123}},
        {"mergeCommit": {"oid": "a" * 39}},
        {"mergeCommit": {"oid": "g" * 40}},
        {"mergeCommit": {"oid": "A" * 40}},
    ],
    ids=[
        "missing-field",
        "null",
        "array",
        "missing-oid",
        "numeric-oid",
        "short-oid",
        "nonhex-oid",
        "uppercase-oid",
    ],
)
def test_refuses_malformed_merge_records(collect, merge_fields):
    result, _ = collect([{**description(101, None), **merge_fields}])
    assert result.returncode != 0
    assert "listed pull requests that cannot be read: #101" in result.stderr
    assert "== (1)" not in result.stdout


def test_refuses_duplicate_merge_commit_ids(collect, history):
    _, _, commits = history
    result, _ = collect(
        [listed_pr(101, None, commits["main"]), listed_pr(102, None, commits["main"])]
    )
    assert result.returncode != 0
    assert "gh pr list named a pull request or merge commit twice" in result.stderr
    assert "== (1)" not in result.stdout


def test_refuses_missing_merge_commit_object(collect):
    missing_oid = "0" * 39 + "1"
    result, _ = collect([listed_pr(101, None, missing_oid)])
    assert result.returncode != 0
    assert (
        f"merge commit {missing_oid} of a listed pull request is not in this checkout"
        in result.stderr
    )
    assert "== (4)" not in result.stdout


def test_reconciles_first_parent_range_and_omitted_links(collect, history):
    _, _, commits = history
    fixed = "Changelog: Fixed: Count the linked pull request."
    result, calls = collect(
        [
            listed_pr(100, "Changelog: Added: Already released.", commits["tagged"]),
            listed_pr(101, "Changelog: Changed: Listed rebase.", commits["main"]),
            listed_pr(102, "Changelog: Added: Outside main.", commits["outside"]),
            listed_pr(107, "Changelog: Added: Second parent only.", commits["side"]),
        ],
        links={
            "listed-first": [101],
            "omitted-first": [101, 104, 104, 105],
            "omitted-last": [104, 106],
        },
        fetched={
            104: description(104, f"{fixed}\r\n\r\nSee the change log guide."),
            105: description(105, None),
            106: description(106, "Changelog: none"),
        },
    )
    output = sections(result)
    assert "== (1) 4 listed, 1 in the release, 5 commits on main since " + TAG in result.stdout
    assert set(output[2]) == {
        f"{commits['listed-first'][:7]} listed-first [#101]",
        f"{commits['omitted-first'][:7]} omitted-first "
        "[#101, #104 not in release.json, #104 not in release.json, #105 not in release.json]",
        f"{commits['omitted-last'][:7]} omitted-last [#104 not in release.json, #106 not in release.json]",
        f"{commits['direct'][:7]} direct []",
    }
    assert sorted(output[3]) == ["#102\tPull request 102", "#107\tPull request 107"]
    assert output[4] == [
        "#101\tL1\tChangelog: Changed: Listed rebase.",
        f"#104\tL1\t{fixed}",
        "#106\tL1\tChangelog: none",
    ]
    assert output[5] == ["#105\tPull request 105"]
    assert output[9] == ["#104\tL3\tSee the change log guide."]
    assert [call[2] for call in calls if call[:2] == ["pr", "view"]] == ["104", "105", "106"]


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_unfilled_pull_request_template_produces_no_entry(collect, history, newline):
    _, _, commits = history
    template = (ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
    result, _ = collect([listed_pr(101, template.replace("\n", newline), commits["main"])])
    output = sections(result)
    assert output[4] == []
    assert output[5] == ["#101\tPull request 101"]
    assert output[9] == []

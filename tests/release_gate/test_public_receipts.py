"""Benchmark results and support templates must not collect private text."""

from __future__ import annotations

import json
import runpy
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCHMARK = REPO_ROOT / "tests" / "companion_benchmark"
TEMPLATES = REPO_ROOT / ".github" / "ISSUE_TEMPLATE"


def test_benchmark_results_lose_request_ids_and_home_folders():
    public_results = runpy.run_path(str(BENCHMARK / "ab_test.py"))["public_results"]
    text = "request_id: {}, folders: {}{}/work {}{}/work {}{}\\work"
    homes = ["/home" + "/", "/Users" + "/", "C:\\Users" + "\\"]
    private = text.format("req_" + "Zorb7" * 4, *[x for h in homes for x in (h, "zorblax")])
    public = text.format("req_removed", *[x for h in homes for x in (h, "user")])
    assert json.loads(public_results([{"response_text": private}])) == [{"response_text": public}]


@pytest.mark.parametrize(
    ("private", "public"),
    [
        (r"C:\User{}\Example Person\work", r"C:\User{}\user\work"),
        (r"C:\\User{}\\Example Person\\work", r"C:\\User{}\\user\\work"),
        ("c:/user{}/Example Person/work", "c:/user{}/user/work"),
        ("/User{}/\u00c9lodie/work", "/User{}/user/work"),
        ("/hom{}/zo\u00eb zorblax", "/hom{}/user"),
        (r"\\zorbnode\User{}\Example Person\work", r"\\server\share\user\work"),
        (r"\\zorbnode\Zorblax Files\work", r"\\server\share\work"),
        (r"\\\\zorbnode\\Zorblax Files\\work", r"\\\\server\\share\\work"),
        (r"/User{}/Example\ Person/work", "/User{}/user/work"),
        (r"/User{}/Example\\ Person\\ Jr/work", "/User{}/user/work"),
        (r"/hom{}/zo\u00eb\ zorblax/work", "/hom{}/user/work"),
        ('cd /User{}/"Example Person"/work', "cd /User{}/user/work"),
        ("cd /User{}/'Example Person'/work", "cd /User{}/user/work"),
        (r"cd /User{}/\"Example Person\"/work", "cd /User{}/\\user/work"),
        ("file:///C:/User{}/Example%20Person/work", "file:///C:/User{}/user/work"),
        ("x=%2FUser{}%2FExample%20Person%2Fwork", "x=%2FUser{}%2Fuser%2Fwork"),
        ("C%3A%5cUser{}%5cExample+Person%5cwork", "C%3A%5cUser{}%5cuser%5cwork"),
        ("%252Fhom{}%252Fzorblax%2520x%252Fwork", "%252Fhom{}%252Fuser%252Fwork"),
        ("ls ~zorblax/work ~zorb.lax-1/x", "ls ~user/work ~user/x"),
        (r"ls ~zorblax\ zorb/work %7Ezorblax%2Fwork", "ls ~user/work %7Euser%2Fwork"),
        (r"\\zorbnode\Zorblax\ Files\work", r"\\server\share\work"),
        ("see //zorbnode/Zorblax Files/work", "see //server/share/work"),
        ("x='//zorbnode.lan/User{}/Example Person/x'", "x='//server/share/user/x'"),
        (r"cd //zorbnode/Zorblax\ Files", "cd //server/share"),
        ("keep http://host/x/y a//b/c ./a//b/c ${X}//b/c // text and/or more //TODO", None),
        ("file://zorbnode/share/work", "file://server/share/work"),
        (r"C:\User{}\zorblax\.config\work", r"C:\User{}\user\.config\work"),
        (r"keep C:\Temp\a b and \d+\w https://example.com/a/b", None),
        (r"keep ~/work, about ~10/20, C:\EXAMPL~1\work, 100%25/x, a~b/c", None),
    ],
)
def test_benchmark_results_lose_the_complete_account_folder(private, public):
    def fill(text):
        return (
            text.replace("User{}", "User" + "s")
            .replace("user{}", "user" + "s")
            .replace("hom{}", "hom" + "e")
        )

    private = fill(private)
    public = private if public is None else fill(public)
    public_results = runpy.run_path(str(BENCHMARK / "ab_test.py"))["public_results"]
    results = [{"text": private, private: [Path("x"), 1, 0.5, True, None], "p": (private,)}]
    assert json.loads(public_results(results)) == [
        {"text": public, public: ["x", 1, 0.5, True, None], "p": [public]}
    ]


def test_published_benchmark_results_have_no_request_id():
    for path in BENCHMARK.glob("*.json"):
        text = path.read_text(encoding="utf-8")
        assert text.count("req_") == text.count("req_removed"), path.name


@pytest.mark.parametrize("name", ["bug_report.yml", "beta_feedback.yml", "question.md"])
def test_issue_templates_ask_to_remove_private_text(name):
    text = (TEMPLATES / name).read_text(encoding="utf-8")
    assert "This issue is public." in text
    assert "user and computer names" in text


def test_support_texts_do_not_ask_for_the_computer_name():
    # `uname -a` prints the name of the computer; `uname -srm` does not.
    texts = [REPO_ROOT / "SUPPORT.md", *(REPO_ROOT / "docs").glob("*.md"), *TEMPLATES.iterdir()]
    assert [p.name for p in texts if "uname -a" in p.read_text(encoding="utf-8")] == []

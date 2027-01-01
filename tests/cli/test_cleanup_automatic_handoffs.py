# SPDX-License-Identifier: Apache-2.0
"""``tokenpak cleanup --apply`` deletes an automatic handoff 30 days after TokenPak wrote it."""

from __future__ import annotations

import io
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.cli._cleanup_home import DAY, picture
from tokenpak import _interactive
from tokenpak.cli.commands import cleanup
from tokenpak.core.runtime import lifecycle
from tokenpak.proxy import _handoff_check
from tokenpak.proxy._handoff_check import handoff_name, omission_record, read_saved_handoffs
from tokenpak.proxy.reroute import (
    RerouteConfig,
    _handoff_text,
    _write_omission,
    build_reroute_handoff_pak,
    compute_topic_drift,
    persist_handoff_pak,
)
from tokenpak.security.retention_policy import build_retention_redaction_policy

KIND = "automatic_handoffs"
SESSIONS = {handoff_name(name): name for name in ("s", "old", "young", "odd", "locked")}
DOCS = Path(__file__).parents[2] / "docs"


@pytest.fixture
def home(tmp_path, monkeypatch):
    place = tmp_path / "home"
    (place / "paks" / "handoffs" / "checked").mkdir(parents=True)
    for name in ("TOKENPAK_DB", "TOKENPAK_COMPANION_SESSION_DIR", "TOKENPAK_COMPANION_JOURNAL_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setenv("TOKENPAK_HOME", str(place))
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: False)
    return place


def saved(home: Path, name: str, *, made: object, file_days: float) -> Path:
    """A handoff with a time in it, *made* days ago or as it is, in a file of *file_days* days."""
    if isinstance(made, (int, float)):
        when = datetime.fromtimestamp(time.time() - made * DAY, timezone.utc)
        made = when.isoformat().replace("+00:00", "Z")
    session = {"source_session_id": SESSIONS.get(Path(name).name, "")}
    pak = {"title": "t", "source": {"created_at": made}, "reroute_metadata": session}
    path = home / "paks" / "handoffs" / "checked" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pak": pak, "seed_prompt": "text"}), encoding="utf-8")
    stamp = time.time() - file_days * DAY
    os.utime(path, (stamp, stamp))
    return path


def run(capsys, *, apply: bool, expect: int = 0) -> list[dict]:
    code = cleanup.run_cleanup(apply=apply, yes=apply, older_than=None, output_json=True)
    targets = json.loads(capsys.readouterr().out)["targets"]
    assert code == expect
    return [item for item in targets if item["kind"] == KIND]


def test_an_old_one_is_listed_and_goes_only_with_apply(home, capsys):
    old = saved(home, handoff_name("old"), made=31, file_days=31)
    before = picture(home)
    [target] = run(capsys, apply=False)
    assert (target["path"], target["state"], target["outcome"]) == (str(old), "reclaimable", "")
    assert picture(home) == before  # A look changes nothing.
    assert cleanup.run_cleanup(apply=False, yes=False, older_than=None, output_json=False) == 0
    assert f"{old.name}: can be deleted" in capsys.readouterr().out and picture(home) == before
    [target] = run(capsys, apply=True)
    assert target["outcome"] == "done" and not old.exists()


@pytest.mark.parametrize(
    ("made", "file_days"),
    [
        (29.9, 29.9),  # Young.
        (31, 29.9),  # Not over: the file is newer than the time in it.
        (29.9, 31),  # Not over: the time in it is newer than the file.
        (-5, 31),  # A clock was wrong.
    ],
)
def test_one_that_is_not_30_days_old_stays(home, capsys, made, file_days):
    path = saved(home, handoff_name("young"), made=made, file_days=file_days)
    [target] = run(capsys, apply=True)
    assert path.exists() and target["state"] == "retained" and target["count"] == 1
    assert "not 30 days old" in target["reason"]


def test_what_a_person_made_or_confirmed_stays(home, capsys):
    name = handoff_name("s")
    kept = [
        saved(home, other, made=99, file_days=99)
        for other in (
            "reroute_mine.pak.json",
            "my-handoff.pak.json",
            f"copy-{name}",
            name.replace(".pak.json", " (2).pak.json"),
            name.replace(".pak.json", ".20261101.pak.json"),
            name.replace(".pak.json", ".cleanup.pak.json"),
            f"transfers/{name}",
            f"transfers/transfer_{'a' * 16}.json",
            f"../{name}",  # Of a version that did not check it.
            f"../../../handoffs/{name}",
        )
    ]
    assert run(capsys, apply=True) == []
    assert all(path.is_file() for path in kept)


@pytest.mark.parametrize(
    "text",
    [
        b"",
        b"{",
        b"\xff\xfe",
        b"[]",
        b'{"pak": {"source": {}}}',
        b"[" * 100_000,
        *(
            json.dumps({"pak": {"source": {"created_at": when}}}).encode()
            for when in ("", "soon", 5, None, "2001-01-01T00:00:00")
        ),
    ],
)
def test_one_without_a_readable_time_stays_and_is_told(home, capsys, text):
    path = saved(home, handoff_name("odd"), made=99, file_days=99)
    path.write_bytes(text)
    os.utime(path, (1, 1))
    old = saved(home, handoff_name("old"), made=99, file_days=99)
    targets = {Path(item["path"]): item for item in run(capsys, apply=True)}
    assert targets[path]["state"] == "unverifiable" and path.read_bytes() == text
    assert targets[old]["outcome"] == "done" and not old.exists()  # The others go on.


def test_a_file_that_cannot_be_opened_stays_and_is_told(home, capsys, monkeypatch):
    path = saved(home, handoff_name("locked"), made=99, file_days=99)
    read = Path.read_bytes

    def refuse(self: Path) -> bytes:
        if self == path:
            raise PermissionError(13, "no")
        return read(self)

    monkeypatch.setattr(Path, "read_bytes", refuse)
    [target] = run(capsys, apply=True)
    assert target["state"] == "unverifiable" and path.exists()


def _link(path: Path, target: Path, *, folder: bool = False) -> None:
    if folder and sys.platform == "win32":  # A junction needs no rights.
        import _winapi

        _winapi.CreateJunction(str(target), str(path))
        return
    try:
        path.symlink_to(target, target_is_directory=folder)
    except OSError:
        pytest.skip("this account cannot make a link")


def test_a_link_stays_and_its_target_too(home, capsys, tmp_path):
    real = saved(home, handoff_name("real"), made=99, file_days=99).replace(tmp_path / "real.json")
    path = home / "paks" / "handoffs" / "checked" / handoff_name("link")
    _link(path, real)
    [target] = run(capsys, apply=True)
    assert target["state"] == "unverifiable" and path.is_symlink() and real.is_file()


@pytest.mark.parametrize("part", ["checked", "handoffs"])
def test_a_linked_folder_is_not_followed(home, capsys, tmp_path, part):
    old = saved(home, handoff_name("old"), made=99, file_days=99)
    folder = next(parent for parent in old.parents if parent.name == part)
    moved = tmp_path / "elsewhere"
    folder.replace(moved)
    _link(folder, moved, folder=True)
    [target] = run(capsys, apply=True)
    assert (target["state"], target["reason"]) == ("unverifiable", "is a link")
    assert list(moved.rglob(old.name))


def test_a_newer_handoff_after_the_look_stays(home, capsys, monkeypatch):
    path = saved(home, handoff_name("s"), made=99, file_days=99)
    do = cleanup._do

    def write_first(*args):
        saved(home, path.name, made=0, file_days=0)
        do(*args)

    monkeypatch.setattr(cleanup, "_do", write_first)
    [target] = run(capsys, apply=True, expect=1)
    assert target["outcome"] == "failed" and path.exists()


def names(path):
    return sorted(file.name for file in path.parent.iterdir())


@pytest.mark.parametrize("second", [False, True])
def test_a_newer_handoff_in_the_last_moment_stays(home, capsys, monkeypatch, second):
    """The proxy replaces the file between the last look and the deletion, also twice."""
    path = saved(home, handoff_name("s"), made=99, file_days=99)
    rename = os.rename

    def write_first(source, target):
        if Path(source) == path:
            saved(home, path.name, made=1, file_days=1)
        rename(source, target)
        if second and Path(source) == path:
            saved(home, path.name, made=0, file_days=0)

    monkeypatch.setattr(os, "rename", write_first)
    [target] = run(capsys, apply=True, expect=1)
    assert target["outcome"] == "failed" and names(path) == [path.name]
    made = json.loads(path.read_bytes())["pak"]["source"]["created_at"]
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(made.replace("Z", "+00:00"))).days
    assert age == int(not second)


@pytest.mark.parametrize("newer", [False, True])
def test_a_stop_between_the_two_steps_loses_nothing(home, capsys, monkeypatch, newer):
    """The file is still a saved handoff under its other name, and the next cleanup sees it."""
    path = saved(home, handoff_name("s"), made=99, file_days=99)
    rename = os.rename

    def stop(source, target):
        if newer:
            saved(home, path.name, made=0, file_days=0)
        rename(source, target)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(os, "rename", stop)
        cleanup.run_cleanup(apply=True, yes=True, older_than=None, output_json=True)
    capsys.readouterr()
    [left] = path.parent.iterdir()
    assert left != path and [item["path"] for item in read_saved_handoffs(path.parent)] == [
        str(left)
    ]
    assert [item["path"] for item in read_saved_handoffs(path.parent, "s")] == [str(left)]
    later = saved(home, path.name, made=0, file_days=0)
    for session in ("", "s"):  # The later one takes the place of the one that is left.
        found = read_saved_handoffs(path.parent, session)
        assert [item["path"] for item in found] == [str(later)]
    later.unlink()
    found = run(capsys, apply=True)
    assert [item["outcome"] for item in found] == ["" if newer else "done"]
    assert left.exists() == newer


def test_a_disk_without_hard_links_keeps_the_newer_handoff(home, capsys, monkeypatch):
    path = saved(home, handoff_name("s"), made=99, file_days=99)
    rename = os.rename

    def write_first(source, target):
        if Path(source) != path:
            raise OSError(95, "not supported")
        saved(home, path.name, made=0, file_days=0)
        rename(source, target)

    monkeypatch.setattr(os, "rename", write_first)
    monkeypatch.setattr(os, "link", lambda *_: write_first("", ""), raising=False)
    assert run(capsys, apply=True, expect=1)[0]["outcome"] == "failed"
    [left] = path.parent.iterdir()
    assert json.loads(left.read_bytes())["seed_prompt"] and left != path


@pytest.mark.parametrize("system", ["nt", "posix"])
def test_a_changed_handoff_gets_its_name_back_on_each_system(home, capsys, monkeypatch, system):
    path = saved(home, handoff_name("s"), made=99, file_days=99)

    class System:
        name = system

        def __getattr__(self, attribute):
            return getattr(os, attribute)

        def rename(self, source, target):
            if Path(source) == path:
                saved(home, path.name, made=1, file_days=1)
            os.rename(source, target)

    monkeypatch.setattr(_handoff_check, "os", System())
    [target] = run(capsys, apply=True, expect=1)
    assert target["outcome"] == "failed" and names(path) == [path.name]
    assert json.loads(path.read_bytes())["seed_prompt"]


def test_one_that_another_process_deleted_first_is_done(home, capsys, monkeypatch):
    path = saved(home, handoff_name("s"), made=99, file_days=99)
    rename = os.rename

    def delete_first(source, target):
        if Path(source) == path:
            path.unlink()
        rename(source, target)

    monkeypatch.setattr(os, "rename", delete_first)
    [target] = run(capsys, apply=True)
    assert target["outcome"] == "done" and names(path) == []


@pytest.mark.parametrize("there", ["nothing", "a file"])
def test_no_folder_and_no_readable_folder_are_told_apart(home, capsys, there):
    folder = home / "paks" / "handoffs" / "checked"
    folder.rmdir()
    if there == "nothing":
        assert run(capsys, apply=False) == []
        return
    folder.write_bytes(b"not a folder")
    [target] = run(capsys, apply=False)
    assert target["state"] == "unverifiable" and target["reason"].startswith("is not readable (")
    assert folder.read_bytes() == b"not a folder"


def test_a_file_in_use_stays(home, capsys, monkeypatch):
    path = saved(home, handoff_name("old"), made=99, file_days=99)
    before = path.read_bytes()
    remove, held = Path.unlink, [True]

    def refuse_once(self, missing_ok=False):
        if held and held.pop():
            raise PermissionError(13, "in use")
        remove(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse_once)
    [target] = run(capsys, apply=True, expect=1)
    assert target["outcome"] == "failed" and path.read_bytes() == before
    assert names(path) == [path.name]


@pytest.mark.parametrize(
    "pak",
    [
        {"source": {"created_at": "2026-01-01T00:00:00Z"}},
        {"reroute_metadata": {}, "source": {"created_at": "2026-01-01T00:00:00Z"}},
        {
            "reroute_metadata": {"source_session_id": "other"},
            "source": {"created_at": "2026-01-01T00:00:00Z"},
        },
        {
            "reroute_metadata": {"source_session_id": 5},
            "source": {"created_at": "2026-01-01T00:00:00Z"},
        },
        {"reroute_metadata": [], "source": {"created_at": "2026-01-01T00:00:00Z"}},
    ],
)
def test_a_file_of_a_person_with_such_a_name_stays(home, capsys, pak):
    path = saved(home, handoff_name("s"), made=99, file_days=99)
    path.write_text(json.dumps({"pak": pak}), encoding="utf-8")
    os.utime(path, (1, 1))
    [target] = run(capsys, apply=True)
    assert target["state"] == "unverifiable" and path.exists()


OLD = {"created_at": "2026-01-01T00:00:00Z"}


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_a_record_without_text_needs_no_session(home, capsys, live, ending):
    """As each version since 1.38.0 writes it, on Windows and elsewhere."""
    path = saved(home, handoff_name("s"), made=99, file_days=99)
    record = {**omission_record(live_request=live), "source": OLD}
    path.write_bytes(_handoff_text(record, "").replace("\n", ending).encode())
    os.utime(path, (1, 1))
    assert [item["outcome"] for item in run(capsys, apply=True)] == ["done"]
    assert not path.exists()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"seed_prompt": ""', '"seed_prompt": "text"'),
        ('"seed_prompt": ""', '"seed_prompt": null'),
        ('"seed_prompt": ""', '"seed_prompt": "",\n  "note": "text"'),
        ('"live_request": false', '"live_request": 0'),
        ('"live_request": false', '"live_request": 0.0'),
        ('"live_request": false', '"live_request": false,\n      "source_session_id": "other"'),
        ('"title": ', '"title": "text",\n    "title": '),
        ('"omitted": "the', '"omitted": "text, the'),
        ('"created_at": ', '"note": "text",\n      "created_at": '),
        ("\n}", "\n}\n"),
    ],
)
def test_a_file_that_is_not_exactly_this_record_stays(home, capsys, old, new):
    """A file of a person can have such a name and nearly the same fields."""
    path = saved(home, handoff_name("s"), made=99, file_days=99)
    text = _handoff_text({**omission_record(live_request=False), "source": OLD}, "")
    assert text.count(old) == 1
    path.write_bytes(text.replace(old, new).encode())
    os.utime(path, (1, 1))
    [target] = run(capsys, apply=True)
    assert target["state"] == "unverifiable" and path.exists()


@pytest.mark.parametrize("answer", ["y\n", "\n"])
def test_the_question_names_them(home, capsys, monkeypatch, answer):
    old = saved(home, handoff_name("old"), made=99, file_days=99)
    monkeypatch.setattr(_interactive, "_interactive_menu_allowed", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
    code = cleanup.run_cleanup(apply=True, yes=False, older_than=None, output_json=False)
    assert "Delete 1 automatic handoff older than 30 days, for good? [y/N]" in (
        capsys.readouterr().out
    )
    assert code == int(answer == "\n") and old.exists() == (answer == "\n")


@pytest.mark.parametrize("omitted", [False, True])
def test_the_files_that_the_proxy_writes(home, capsys, omitted):
    """What the writer makes has a time that cleanup reads: first it stays, later it goes."""
    config = RerouteConfig()
    if omitted:
        assert _write_omission(config, "s", True, False)
    else:
        body = {"messages": [{"role": "user", "content": "Write a parser for the log files."}]}
        pak, seed = build_reroute_handoff_pak(
            body,
            session_id="s",
            model="claude-sonnet-4-6",
            topic_drift=compute_topic_drift(body),
            tokens_shed=1000,
            savings_usd=None,
        )
        assert persist_handoff_pak(pak, seed, config, "s")
    [path] = (home / "paks" / "handoffs" / "checked").glob("reroute_*.pak.json")
    assert [item["state"] for item in run(capsys, apply=True)] == ["retained"] and path.exists()
    text = path.read_text(encoding="utf-8")
    made = json.loads(text)["pak"]["source"]["created_at"]
    path.write_text(text.replace(made, "2020-01-01T00:00:00Z"), encoding="utf-8")
    os.utime(path, (1, 1))
    assert [item["outcome"] for item in run(capsys, apply=True)] == ["done"] and not path.exists()


def test_the_policy_and_the_pages_name_the_rule(home):
    stores = {store["store_id"]: store for store in build_retention_redaction_policy()["stores"]}
    policy = stores["handoffs"]["retention"]
    page = (DOCS / "guides" / "enterprise" / "compliance-mapping.md").read_text(encoding="utf-8")
    [row] = [line for line in page.splitlines() if line.startswith("| `paks/`")]
    guide = (DOCS / "reroute.md").read_text(encoding="utf-8")
    for text in (policy, row, guide):
        assert "an automatic handoff" in text and "30 days after" in " ".join(text.split())

# SPDX-License-Identifier: Apache-2.0
"""``tokenpak cleanup --apply`` deletes an automatic handoff 30 days after TokenPak wrote it."""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.cli._cleanup_home import DAY, picture
from tokenpak import _interactive
from tokenpak.cli.commands import cleanup
from tokenpak.core.runtime import lifecycle
from tokenpak.proxy._handoff_check import handoff_name, handoffs_locked, omission_record
from tokenpak.proxy.reroute import (
    RerouteConfig,
    _write_omission,
    _write_text,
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


def test_a_newer_handoff_in_the_last_moment_stays(home, capsys, monkeypatch):
    """The proxy writes between the last look and the deletion: it waits, and its file stays."""
    path = saved(home, handoff_name("s"), made=99, file_days=99)
    unlink = Path.unlink
    writers = []

    def write():
        assert _write_text("new", RerouteConfig(), "s", False) == str(path)

    def write_first(self, missing_ok=False):
        if self == path:
            writers.append(threading.Thread(target=write))
            writers[0].start()
            time.sleep(0.3)
            assert path.read_text(encoding="utf-8") != "new"
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", write_first)
    [target] = run(capsys, apply=True)
    writers[0].join(30)
    assert target["outcome"] == "done" and path.read_text(encoding="utf-8") == "new"


def test_nothing_goes_while_a_writer_has_the_lock(home, capsys):
    path = saved(home, handoff_name("s"), made=99, file_days=99)
    before = path.read_bytes()
    with handoffs_locked(path.parent) as held:
        assert held
        [target] = run(capsys, apply=True, expect=1)
        assert target["outcome"] == "failed" and path.read_bytes() == before
    assert [item["outcome"] for item in run(capsys, apply=True)] == ["done"]


def test_a_writer_goes_on_without_the_lock(home, capsys, monkeypatch):
    """A folder in which nobody can take the lock. The cleanup then deletes nothing."""
    old = saved(home, handoff_name("old"), made=99, file_days=99)
    (old.parent / "handoffs.lock").mkdir()
    assert _write_text("new", RerouteConfig(), "s", False)
    assert (old.parent / handoff_name("s")).read_text(encoding="utf-8") == "new"
    targets = {Path(item["path"]): item for item in run(capsys, apply=True, expect=1)}
    assert targets[old]["outcome"] == "failed" and old.exists()


def test_a_file_in_use_stays(home, capsys, monkeypatch):
    path = saved(home, handoff_name("old"), made=99, file_days=99)
    before = path.read_bytes()

    def refuse(self, missing_ok=False):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(Path, "unlink", refuse)
    [target] = run(capsys, apply=True, expect=1)
    assert target["outcome"] == "failed" and path.read_bytes() == before
    assert {file.name for file in path.parent.iterdir()} == {"handoffs.lock", path.name}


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


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize(
    "more",
    [
        None,
        {"seed_prompt": "text"},
        {"seed_prompt": None},
        {"note": "text"},
        {"pak": {"note": "text"}},
        {"pak": {"omitted": False}},
        {"pak": {"title": "text"}},
        {"pak": {"reroute_metadata": {"live_request": True, "source_session_id": "other"}}},
        {"pak": {"source": {"created_at": "2026-01-01T00:00:00Z", "note": "text"}}},
    ],
)
def test_only_the_exact_record_without_text_needs_no_session(home, capsys, live, more):
    """A file of a person can have the same name and a field with the name ``omitted``."""
    path = saved(home, handoff_name("s"), made=99, file_days=99)
    pak = {**omission_record(live_request=live), "source": {"created_at": "2026-01-01T00:00:00Z"}}
    more = more or {}
    text = {"seed_prompt": "", **more, "pak": {**pak, **more.get("pak", {})}}
    path.write_text(json.dumps(text), encoding="utf-8")
    os.utime(path, (1, 1))
    [target] = run(capsys, apply=True)
    assert path.exists() == bool(more)
    assert target["state"] == ("unverifiable" if more else "reclaimable")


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

# SPDX-License-Identifier: Apache-2.0
"""Cleanup can minimize only known, single-link legacy recovery JSON."""

import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from tokenpak.cli.commands import cleanup
from tokenpak.proxy import _recovery_upgrade

MARKER = "synthetic-private-preview"


@pytest.fixture
def folder(tmp_path, monkeypatch):
    home = tmp_path / "home"
    directory = home / "recovery" / "upstream"
    directory.mkdir(parents=True)
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", raising=False)
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)
    return directory


def old(directory, name="example", **changes):
    path = directory / f"{name}.json"
    data = {
        "request_id": name,
        "tip_plan_id": MARKER,
        "target_url": "https://example.test/" + MARKER,
        "method": "POST",
        "headers": {"Content-Type": "application/json", "custom": MARKER},
        "body_bytes": len(MARKER),
        "body_sha256": hashlib.sha256(MARKER.encode()).hexdigest(),
        "body_preview_utf8": MARKER,
        "stream_started": True,
        "recovery_status": "terminally_failed",
        "error_type": "ReadError",
        "error_message": MARKER,
        "created_at": time.time(),
        "supports_hidden_replay": False,
        "continue_requires_visible_turn": True,
        **changes,
    }
    path.write_text(json.dumps(data))
    return path


def run(capsys, *, apply=False, expect=0, select=None):
    status = cleanup.run_cleanup(
        apply=apply, yes=True, older_than=None, output_json=True, recovery_records=select
    )
    assert status == expect
    output = capsys.readouterr().out
    assert MARKER not in output
    return [r for r in json.loads(output)["targets"] if r["kind"] == "upstream_preview"]


@pytest.mark.parametrize("configured", [False, True])
def test_preview_and_confirm_preserve_evidence_and_skip_explicit_recording(
    folder, configured, capsys, monkeypatch
):
    if configured:
        folder = folder.parent / "custom"
        folder.mkdir()
        monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(folder))
    prior = old(folder)
    enabled = old(folder, "full", body_utf8=MARKER)
    unrelated = folder / "notes.json"
    unrelated.write_text("{}")
    before = {p: p.read_bytes() for p in folder.iterdir()}
    for apply in (False, True):
        files = run(capsys, apply=apply)
        assert {Path(item["path"]) for item in files} == {prior, enabled}
        assert all(item["state"] == "retained" for item in files)
    (preview,) = run(capsys, select=[prior.name])
    assert preview["state"] == "reclaimable" and Path(preview["path"]) == prior
    assert {p: p.read_bytes() for p in folder.iterdir()} == before
    (changed,) = run(capsys, apply=True, select=[prior.name])
    assert changed["outcome"] == "done"
    assert MARKER not in prior.read_text()
    minimized = json.loads(prior.read_text())
    for key in ("body_sha256", "body_bytes", "stream_started", "created_at", "request_id"):
        assert minimized[key] == json.loads(before[prior])[key]
    assert minimized["supports_hidden_replay"] is False
    assert enabled.read_bytes() == before[enabled]
    assert unrelated.read_bytes() == before[unrelated]
    (changed,) = run(capsys, apply=True, select=[enabled.name])
    assert changed["outcome"] == "done" and MARKER not in enabled.read_text()
    assert run(capsys, apply=True) == []


def test_selected_records_require_confirmation_and_exact_names(folder, capsys):
    first = old(folder)
    second = old(folder, "second")
    for yes, names in [(False, [first.name]), (True, [first.name, "../second.json"])]:
        status = cleanup.run_cleanup(
            apply=True, yes=yes, older_than=None, output_json=True, recovery_records=names
        )
        assert status == 2
        output = capsys.readouterr()
        assert MARKER not in output.out + output.err
        assert all(MARKER in path.read_text() for path in [first, second])
    selected = run(capsys, apply=True, select=[first.name, second.name])
    assert len(selected) == 2 and all(item["outcome"] == "done" for item in selected)


@pytest.mark.parametrize(
    "change",
    [{"body_bytes": count} for count in [True, -1, None, 1.5, [], {}, 10**400, float("inf")]]
    + [{"created_at": value} for value in [True, None, [], 10**400, float("nan")]]
    + [
        {"request_id": "other"},
        {"body_sha256": "bad"},
        {"future": "unknown"},
        {"stream_started": "false"},
        {"recovery_status": "pending"},
        {"headers": []},
        {"headers": {"custom": True}},
        {"body_preview_utf8": "x" * 2049},
        {"error_message": []},
    ],
)
def test_unrecognized_records_are_untouched(folder, change):
    prior = old(folder, **change)
    before = prior.read_bytes()
    assert not _recovery_upgrade.previews()
    with pytest.raises(OSError):
        _recovery_upgrade.remove_preview(prior, (0, 0, b""))
    assert prior.read_bytes() == before


def test_hard_links_are_never_modified(folder, capsys):
    prior = old(folder)
    os.link(prior, folder.parent / "outside")
    before = prior.read_bytes()
    assert run(capsys, apply=True) == []
    assert prior.read_bytes() == before


def test_live_proxy_and_replaced_file_remain_untouched(folder, capsys, monkeypatch):
    prior = old(folder)
    before = prior.read_bytes()
    with monkeypatch.context() as mp:
        mp.setattr(cleanup, "_busy_proxy", lambda: "busy")
        (record,) = run(capsys, apply=True, select=[prior.name])
        assert record["state"] == "busy"
        assert prior.read_bytes() == before
    existing = _recovery_upgrade.remove_preview

    def replaced(path, identity):
        old(path.parent, tip_plan_id="later-user-edit")
        return existing(path, identity)

    monkeypatch.setattr(_recovery_upgrade, "remove_preview", replaced)
    assert run(capsys, apply=True, expect=1, select=[prior.name])[0]["outcome"] == "failed"
    assert json.loads(prior.read_text())["tip_plan_id"] == "later-user-edit"


def test_ambiguous_legacy_and_large_records_are_not_eligible(folder, capsys):
    duplicate = old(folder, "duplicate")
    duplicate.write_text('{"request_id":"unknown",' + duplicate.read_text()[1:])
    oversize = old(folder, "large", error_message="a" * 1_048_576)
    unrelated = folder / "unreadable.json"
    unrelated.write_bytes(b"\xff")
    files = [duplicate, oversize, unrelated]
    before = [p.read_bytes() for p in files]
    assert run(capsys, apply=True) == []
    assert [p.read_bytes() for p in files] == before


def test_cleanup_does_not_follow_links(folder, capsys):
    target = old(folder.parent)
    before = target.read_bytes()
    try:
        (folder / target.name).symlink_to(target)
    except OSError:
        pytest.skip("cannot create symlinks on this account")
    assert run(capsys, apply=True) == []
    assert target.read_bytes() == before


def test_failed_publication_preserves_prior_record_and_removes_staging(folder, capsys, monkeypatch):
    prior = old(folder)
    before = prior.read_bytes()
    replace = Path.replace

    def interrupted(path, dest):
        if dest == prior:
            assert MARKER not in path.read_text()
            raise OSError("interrupted")
        return replace(path, dest)

    monkeypatch.setattr(Path, "replace", interrupted)
    assert run(capsys, apply=True, expect=1, select=[prior.name])[0]["outcome"] == "failed"
    assert prior.read_bytes() == before
    assert list(folder.iterdir()) == [prior]


def test_no_room_to_write_preserves_old_file(folder, capsys, monkeypatch):
    prior = old(folder)
    before = prior.read_bytes()

    def denied(*args, **kwargs):
        raise OSError("synthetic failure")

    monkeypatch.setattr(_recovery_upgrade.tempfile, "NamedTemporaryFile", denied)
    assert run(capsys, apply=True, expect=1, select=[prior.name])[0]["outcome"] == "failed"
    assert prior.read_bytes() == before

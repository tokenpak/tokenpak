# SPDX-License-Identifier: Apache-2.0
"""A mailbox publication that was killed does not block its manifest ID.

The file comes before the grant, so a process that ends between the two leaves a file
that no receiver can claim. Only its own publisher may replace it.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak.context import bridge
from tokenpak.context.bridge import ArtifactPayload, ContextBridge, HandoffMailbox
from tokenpak.context.store import ContextStore
from tokenpak.protocol.handoff_v2 import HandoffVerificationError
from tokenpak.protocol.signer import load_or_create_local_signer

ID = "tpk-hv2-killed"

KILLED = """
import os, sys
from pathlib import Path
from tokenpak.context import bridge
from tests.companion.test_mailbox_unfinished_publication import publish
commit = bridge.ContextBridge._commit_prepared_handoff
def killed(self, kwargs):
    if sys.argv[2] == "after":
        commit(self, kwargs)
    os._exit(9)
write = bridge.atomic_write_text
def written(path, *args, **kwargs):
    write(path, *args, **kwargs)
    if path.suffix == {"file": ".json", "mark": ".unfinished"}[sys.argv[2]]:
        os._exit(9)
if sys.argv[2] in ("file", "mark"):
    bridge.atomic_write_text = written
bridge.ContextBridge._commit_prepared_handoff = killed
publish(Path(sys.argv[1]), text="first")
"""


def mailbox(folder, store="ctx.db"):
    return HandoffMailbox(folder / "mailbox", ContextBridge(ContextStore(folder / store)))


def publish(folder, *, text="again", issuer="agent:one", store="ctx.db"):
    return mailbox(folder, store).publish_to_mailbox(
        signer=load_or_create_local_signer(issuer, folder / "keys"),
        target_harness="codex",
        workspace_path=folder,
        scope_project="project",
        source_session="source",
        revision="rev-1",
        continuation_pak={
            "pak_id": "pak",
            "pak_type": "handoff",
            "scope": {"project": "project"},
            "summary": text,
        },
        artifacts=[ArtifactPayload(text.encode())],
        manifest_id=ID,
    )


def kill(folder, moment):
    command = [sys.executable, "-c", KILLED, str(folder), moment]
    assert subprocess.run(command, timeout=60).returncode == 9
    return next((folder / "mailbox").glob("*.json"), None)


def grants(folder, store="ctx.db"):
    db = sqlite3.connect(folder / store)
    try:
        return [
            db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("ctx_manifests", "ctx_scoped_grants")
        ]
    finally:
        db.close()


def refused(folder, path, **options):
    before = path.read_bytes()
    with pytest.raises(HandoffVerificationError) as error:
        publish(folder, **options)
    assert error.value.code == "manifest_exists"
    assert path.read_bytes() == before


@pytest.mark.parametrize("moment", ["file", "before"])
def test_a_retry_replaces_its_own_unfinished_publication_once(tmp_path, moment):
    path = kill(tmp_path, moment)
    assert grants(tmp_path) == [0, 0]
    envelope, again = publish(tmp_path)
    assert again == path and json.loads(path.read_bytes()) == envelope.to_dict()
    assert grants(tmp_path) == [1, 1]
    refused(tmp_path, path, text="third")
    assert grants(tmp_path) == [1, 1]


def test_a_publication_that_was_killed_after_its_grant_is_finished(tmp_path):
    path = kill(tmp_path, "after")
    assert grants(tmp_path) == [1, 1]
    refused(tmp_path, path)
    assert grants(tmp_path) == [1, 1]


@pytest.mark.parametrize("other", [{"issuer": "agent:two"}, {"store": "other.db"}])
def test_an_unfinished_publication_of_another_one_stays(tmp_path, other):
    path = kill(tmp_path, "before")
    refused(tmp_path, path, **other)
    assert publish(tmp_path)


def test_a_file_without_a_known_publisher_stays(tmp_path):
    """Its grant can be in a store that this publisher does not see."""
    _, path = publish(tmp_path, store="other.db")
    refused(tmp_path, path)
    assert grants(tmp_path) == [0, 0]


def test_an_older_mark_gives_no_right_to_a_later_file_of_another_one(tmp_path):
    """An older version does not see the mark, so it publishes and leaves it there."""
    assert kill(tmp_path, "mark") is None
    (mark,) = (tmp_path / "mailbox" / ".locks").glob("*.unfinished")
    kept = mark.read_bytes()
    mark.unlink()
    _, path = publish(tmp_path, store="other.db")
    mark.write_bytes(kept)
    refused(tmp_path, path)
    assert grants(tmp_path, "other.db") == [1, 1]


def test_a_retry_that_was_killed_too_can_be_repeated(tmp_path):
    kill(tmp_path, "before")
    kill(tmp_path, "mark")
    assert publish(tmp_path) and grants(tmp_path) == [1, 1]


def test_a_file_that_a_failed_publication_could_not_remove_is_replaced(tmp_path, monkeypatch):
    def fail(self, kwargs):
        raise OSError("disk full")

    real = Path.unlink

    def unlink(path, *args, **kwargs):
        if path.name.endswith(".handoff.v2.json"):
            raise PermissionError("in use")
        return real(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(bridge.ContextBridge, "_commit_prepared_handoff", fail)
        patch.setattr(Path, "unlink", unlink)
        with pytest.raises(OSError, match="disk full"):
            publish(tmp_path)
    assert list((tmp_path / "mailbox").glob("*.json"))
    assert publish(tmp_path) and grants(tmp_path) == [1, 1]


def test_a_finished_publication_leaves_no_mark(tmp_path):
    publish(tmp_path)
    assert not list((tmp_path / "mailbox" / ".locks").glob("*.unfinished"))

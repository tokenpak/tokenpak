# SPDX-License-Identifier: Apache-2.0
"""No text for another agent, client or person is stored with a complete key.

Each way out runs through its command or its public function. A key is built from parts and
never printed. ``pak create`` and ``pak export`` are in ``tests/cli/test_pak_refuses_secrets.py``.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from tests.cli.test_pak_refuses_secrets import PASSWORD
from tests.companion.test_mailbox_unfinished_publication import mailbox
from tests.proxy.test_note_credentials import KEY, NAMED_KEY, SHORT_KEY, files_with, ordinary_texts
from tokenpak import HandoffBlock, HandoffWire, TokenPak
from tokenpak._cli_core import build_parser
from tokenpak.context.bridge import ArtifactPayload
from tokenpak.context.store import ContextStore
from tokenpak.orchestration import handoff
from tokenpak.orchestration.handoff import ContextRef, HandoffManager
from tokenpak.orchestration.team.shared_vault import SharedVault, SharedVaultBlock
from tokenpak.orchestration.team.templates import TemplateStore
from tokenpak.protocol.signer import load_or_create_local_signer

# From parts, so that no secret scan stops at this file.
SECRET_LINE = "=".join(("password", PASSWORD))


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch) -> Path:
    for name in ("HOME", "USERPROFILE", "TOKENPAK_HOME", "TOKENPAK_COMPANION_JOURNAL_DIR"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(tmp_path / "no-config.yaml"))
    for name in ("TOKENPAK_DLP_MODE", "TOKENPAK_DLP_ENABLED", "TOKENPAK_DLP_PII_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(handoff, "DEFAULT_HANDOFF_DIR", tmp_path / "home" / "handoffs")
    monkeypatch.chdir(tmp_path)
    return tmp_path


class Refused(Exception):
    pass


def command(*words: str) -> None:
    args = build_parser().parse_args(list(words))
    try:
        code = args.func(args)
    except SystemExit as exc:
        code = exc.code
    if code:
        raise Refused(code)


def written(name: str, text: object) -> str:
    """A file of the user, outside of the folder ``out`` that the tests read."""
    path = Path("in", name)
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else str(text).encode("utf-8"))
    return str(path)


def store() -> str:
    Path("out").mkdir(exist_ok=True)
    return str(Path("out", "ctx.db"))


def agent_handoff(**fields) -> object:
    fields = {"from_agent": "a", "to_agent": "b", **fields}
    return HandoffManager(Path("out")).create_handoff(**fields)


def publish(*, name="project", artifact="clean", **pak) -> object:
    Path("out").mkdir(exist_ok=True)
    return mailbox(Path("out")).publish_to_mailbox(
        signer=load_or_create_local_signer("agent:one", Path("keys")),
        target_harness="codex",
        workspace_path=Path("out"),
        scope_project=name,
        source_session="source",
        revision="rev-1",
        continuation_pak={"pak_id": "pak", "pak_type": "handoff", "scope": {"project": name}}
        | {"summary": "go on", **pak},
        artifacts=[ArtifactPayload(artifact.encode())],
    )


def publish_direct(text: str, recipient: str = "agent:two") -> None:
    envelope = mailbox(Path(store()).parent).bridge.publish_handoff(
        signer=load_or_create_local_signer("agent:one", Path("keys")),
        recipient=recipient,
        scope_project="project",
        workspace="workspace",
        source_session="source",
        revision="rev-1",
        continuation_pak={"pak_id": "pak", "pak_type": "handoff", "scope": {"project": "project"}}
        | {"summary": text},
    )
    Path("out", "envelope.json").write_text(json.dumps(envelope.to_dict()), encoding="utf-8")


def put(data: bytes = b"clean", **fields) -> object:
    fields = {"writer": "a", "recipients": ["b"], **fields}
    return ContextStore(Path(store())).put(data, **fields)


def put_batch(text: str) -> object:
    items = [(b"clean", "artifact", ""), (text.encode(), "artifact", "")]
    return ContextStore(Path(store())).put_batch_atomic(
        items, writer="a", recipients=["b"], grant_id="m", claim_only=False
    )


def hook(text: str) -> None:
    chunks = {"task": "go", "chunks": [{"kind": "log", "text": "x"}, {"kind": "b", "text": text}]}
    prompt = written("prompt.json", json.dumps(chunks))
    command("context", "hook", "--store", store(), "--recipient", "b", "--prompt-json", prompt)


def view(text: str) -> None:
    scope = {"workspace": "repo", "revision": "r", "session": "s", "recipient": "b"}
    source = ("context", "view", written("source.txt", f"{text}\n" * 3))
    command(*source, "--store", store(), "--scope", written("scope.json", json.dumps(scope)))


def wire(text: object, **names: str) -> None:
    pack = TokenPak().add(HandoffBlock("note", "station", str(text)))
    packet = HandoffWire(pack, **{"from_agent": "a", "to_agent": "b", **names}).to_wire()
    Path("out").mkdir(exist_ok=True)
    Path("out", "packet.json").write_text(packet, encoding="utf-8")


def block(text: str, metadata: dict | None = None, name: str = "a:x#1") -> SharedVaultBlock:
    names = {"block_id": name, "contributor": "a", "path": "x", "content_hash": "0"}
    sizes = {"file_type": "text", "raw_tokens": 2, "compressed_tokens": 1}
    return SharedVaultBlock(**names, **sizes, compressed_content=text, metadata=metadata or {})


def share(*blocks: SharedVaultBlock) -> None:
    Path("out").mkdir(exist_ok=True)
    vault = SharedVault(str(Path("out", "vault.json")))
    vault.push_block(*blocks) if len(blocks) == 1 else vault.push_blocks(list(blocks))


def template(text: str, **fields) -> None:
    Path("out").mkdir(exist_ok=True)
    TemplateStore(str(Path("out", "t.json"))).create(
        **{"name": "n", "content": text, "created_by": "a", **fields}
    )


def template_update(text: str) -> None:
    Path("out").mkdir(exist_ok=True)
    templates = TemplateStore(str(Path("out", "t.json")))
    if templates.get("n") is None:
        templates.create(name="n", content="clean", created_by="a")
    templates.update("n", content=text)


CREATE = ("agent", "handoff", "create", "--from", "a", "--to", "b")

#: Each way in which a free text goes to another agent, client or person.
WAYS = {
    "agent handoff --done": lambda text: command(*CREATE, "--done", text),
    "agent handoff --next": lambda text: command(*CREATE, "--next", text),
    "agent handoff --file": lambda text: command(*CREATE, "--file", text),
    "agent handoff --ref": lambda text: command(*CREATE, "--ref", f"file:x:{text}"),
    "handoff": lambda text: agent_handoff(whats_next=text),
    "handoff reference": lambda text: agent_handoff(
        context_refs=[ContextRef(type="file", path="x", description=text)]
    ),
    "handoff metadata": lambda text: agent_handoff(metadata={"a": [{"b": ["c", text]}]}),
    "wire": wire,
    "mailbox": lambda text: publish(summary=text),
    "mailbox artifact": lambda text: publish(artifact=text),
    "signed handoff": publish_direct,
    "context store put": lambda text: command(
        *("context", "store", "put", "--store", store(), "--file", written("a.txt", text)),
        *("--writer", "a", "--recipient", "b"),
    ),
    "context store put --summary": lambda text: command(
        *("context", "store", "put", "--store", store(), "--file", written("a.txt", "clean")),
        *("--writer", "a", "--recipient", "b", "--summary", text),
    ),
    "context hook": hook,
    "context view --store": view,
    "put": lambda text: put(text.encode()),
    "put batch": put_batch,
    "shared vault": lambda text: share(block(text)),
    "shared vault, two blocks": lambda text: share(block("clean", name="first"), block(text)),
    "template": template,
    "template update": template_update,
}
#: These stay readable with a mark in the place of a secret. The others must stay byte for byte.
REPLACES = [name for name in WAYS if name.startswith(("agent", "handoff", "wire", "shared"))]


def rows() -> int:
    """The objects of the context store."""
    path = Path("out", "ctx.db")
    if not path.is_file():
        return 0
    db = sqlite3.connect(path)
    try:
        tables = [
            name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        tables = [name for name in tables if name.startswith("ctx_") and "audit" not in name]
        return sum(
            db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            for name in tables
            if "meta" not in name
        )
    finally:
        db.close()


def left() -> list[str]:
    """What stays in the folder of the receiver, apart from a store without an object."""
    names = sorted(
        p.name for p in Path().rglob("*") if p.is_file() and p.parts[0] not in ("in", "keys")
    )
    return [n for n in names if not n.startswith("ctx.db") and not n.endswith(".lock")] + [
        "an object"
    ] * rows()


def refuses(way, capsys, secret: str, rule: str) -> str:
    """Why *way* wrongly works, or an empty text. The secret is never printed."""
    try:
        way()
    except (Refused, ValueError) as exc:
        shown = capsys.readouterr()
        text = str(exc) + shown.out + shown.err
    else:
        return "it was stored"
    if secret in text:
        return "the answer repeats the secret"
    if rule not in text and "credential_check" not in text:
        return "the answer does not name the rule"
    if files_with(Path("out"), secret):
        return "a file holds the secret"
    kept = [name for name in left() if name != "t.json"]  # The clean one before an update.
    return f"files stay: {kept}" if kept else ""


@pytest.mark.parametrize("name", WAYS)
def test_a_complete_key_is_refused_and_leaves_nothing(name, capsys) -> None:
    assert refuses(lambda: WAYS[name](f"Use {KEY} here"), capsys, KEY, "anthropic-api-key") == ""


@pytest.mark.parametrize("mark", ["__", "**", "`", "_**"])
@pytest.mark.parametrize("name", WAYS)
def test_a_key_between_marks_is_refused(name, mark, capsys) -> None:
    text = f"Use {mark}{SHORT_KEY}{mark[::-1]} here"
    assert refuses(lambda: WAYS[name](text), capsys, SHORT_KEY, "google-api-key") == ""


@pytest.mark.parametrize(
    "form",
    [
        "aws_secret_access_key:\n  `{}`",
        "aws_secret_access_key:\n\n**{}**",
        '{{"aws_secret_access_key": ["old", "{}"]}}',
        'Settings: {{"aws_secret_access_key": {{"value": "{}"}}}}',
    ],
    ids=["next line", "line between", "list in JSON", "object in JSON"],
)
@pytest.mark.parametrize("name", [n for n in WAYS if n != "agent handoff --ref"])
def test_a_key_apart_from_its_name_is_refused(name, form, capsys) -> None:
    text = form.format(NAMED_KEY)
    assert refuses(lambda: WAYS[name](text), capsys, NAMED_KEY, "aws-secret-key") == ""


PLACES = {
    "sender": lambda key: agent_handoff(from_agent=key),
    "receiver": lambda key: agent_handoff(to_agent=key),
    "--from": lambda key: command(*CREATE[:3], "--from", key, "--to", "b"),
    "--to": lambda key: command(*CREATE[:3], "--from", "a", "--to", key),
    "file name": lambda key: agent_handoff(relevant_files=["a.py", f"logs/{key}.txt"]),
    "path of a reference": lambda key: agent_handoff(context_refs=[ContextRef("file", key)]),
    "name in the metadata": lambda key: agent_handoff(metadata={"a": {key: 1}}),
    "sender on the wire": lambda key: wire("clean", from_agent=key),
    "project": lambda key: publish(name=key),
    "deep in a Pak": lambda key: publish(outcome={"steps": [{"see": [key]}]}),
    "name in a Pak": lambda key: publish(outcome={"steps": [{key: 1}]}),
    "kind": lambda key: put(kind=key),
    "writer": lambda key: put(writer=key),
    "recipient": lambda key: put(recipients=["b", key]),
    "UTF-16": lambda key: put(f"Use {key} here".encode("utf-16")),
    "UTF-16 without a mark": lambda key: put(f"Use {key} here".encode("utf-16-le")),
    "beside zero bytes": lambda key: put(b"\xff\x00" + key.encode() + b"\x00"),
    "metadata of a block": lambda key: share(block("clean", {"a": [{"b": key}]})),
    "name of a template": lambda key: template("clean", name=key),
    "description": lambda key: template("clean", description=key),
    "tag": lambda key: template("clean", tags=["a", key]),
    "metadata of a template": lambda key: template("clean", metadata={"a": {key: 1}}),
}


@pytest.mark.parametrize("place", PLACES)
def test_a_key_in_a_name_or_deeper_is_refused(place, capsys) -> None:
    assert refuses(lambda: PLACES[place](KEY), capsys, KEY, "anthropic-api-key") == ""


@pytest.mark.parametrize("levels", [{"a": [NAMED_KEY]}, {"old": {"password": [NAMED_KEY]}}])
def test_a_name_some_levels_above_the_key_counts(levels, capsys) -> None:
    ways = (
        lambda: agent_handoff(metadata={"env": {"aws_secret_access_key": levels}}),
        lambda: publish(outcome={"env": {"aws_secret_access_key": levels}}),
        lambda: share(block("clean", {"aws_secret_access_key": levels})),
    )
    assert [refuses(way, capsys, NAMED_KEY, "aws-secret-key") for way in ways] == ["", "", ""]


def stores(way, text: str) -> bool:
    """Whether *text* arrives as it is. A text on one line is found in each kind of file."""
    way(text)
    return bool(files_with(Path("out"), text) or files_with(Path("home"), text))


@pytest.mark.parametrize("name", WAYS)
def test_a_password_passes_in_the_default_mode(name) -> None:
    assert stores(WAYS[name], SECRET_LINE)


@pytest.mark.parametrize("name", WAYS)
def test_block_refuses_a_password_too(name, monkeypatch, capsys) -> None:
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    way = WAYS[name]
    assert refuses(lambda: way(SECRET_LINE), capsys, PASSWORD, "password") == ""


@pytest.mark.parametrize("name", WAYS)
def test_redact_replaces_a_password_or_refuses_it(name, monkeypatch, capsys) -> None:
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    way = WAYS[name]
    if name in REPLACES:
        way(f"Then {SECRET_LINE} go on")
        assert files_with(Path(), PASSWORD) == [] and files_with(Path(), "[REDACTED:")
    else:
        assert refuses(lambda: way(SECRET_LINE), capsys, PASSWORD, "password") == ""
    # A complete key is refused in this mode too.
    before = left()
    with pytest.raises((Refused, ValueError)):
        way(f"Use {KEY} here")
    assert left() == before and files_with(Path("out"), KEY) == []


@pytest.mark.parametrize("off", ["warn", "off"])
@pytest.mark.parametrize("name", WAYS)
def test_warn_and_off_keep_each_text(name, off, monkeypatch) -> None:
    if off == "off":
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    else:
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    if not stores(WAYS[name], KEY):  # Not in an assertion: pytest would print the text.
        pytest.fail("the text did not arrive as it is")


@pytest.mark.parametrize("name", WAYS)
def test_a_wrong_scan_mode_stores_nothing(name, monkeypatch) -> None:
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "blok")
    with pytest.raises((Refused, ValueError)):
        WAYS[name]("clean")
    assert [name for name in left() if name != "t.json"] == []


@pytest.mark.timeout(180)
def test_ordinary_texts_pass_unchanged() -> None:
    """A failure names the way and the number of the text."""
    wrong, texts = [], ordinary_texts()
    assert len(texts) > 200
    for number, (name, text) in enumerate(texts.items()):
        made = agent_handoff(
            what_was_done=text, relevant_files=[text], metadata={"a": [text], text: {"b": text}}
        )
        saved = json.loads(Path("out", f"{made.id}.json").read_text(encoding="utf-8"))
        kept = (saved["what_was_done"], saved["relevant_files"], saved["metadata"])
        if kept != (text, [text], {"a": [text], text: {"b": text}}):
            wrong.append(("handoff", name))
        packet = HandoffWire(TokenPak().add(HandoffBlock("note", "n", text)), "a", "b")
        if HandoffWire.from_wire(packet.to_wire()).pack.get("n").content != text:
            wrong.append(("wire", name))
        entry = put(text.encode("utf-8"))
        if ContextStore(Path(store())).resolve_chunk(entry.sha256, recipient="b") != text.encode(
            "utf-8"
        ):
            wrong.append(("store", name))
        if number % 10 == 0:  # Signing and a new vault take longer.
            envelope, path = publish(summary=text, artifact=text)
            if json.loads(path.read_bytes()) != envelope.to_dict():
                wrong.append(("mailbox", name))
            share(block(text, {"a": [text]}))
            if SharedVault(str(Path("out", "vault.json")))._blocks["a:x#1"].metadata["a"] != [text]:
                wrong.append(("vault", name))
    assert wrong == []


def test_a_receiver_that_is_not_allowed_is_refused_before_a_write(monkeypatch, capsys) -> None:
    with pytest.raises(ValueError, match="Unknown to_agent"):
        HandoffManager(Path("out"), allowed_agents=["a", "b"]).create_handoff("a", "c")
    monkeypatch.setattr(handoff, "REGISTERED_AGENTS", frozenset({"a", "b"}))
    with pytest.raises(Refused):
        command(*CREATE[:3], "--from", "a", "--to", "c", "--done", "x")
    assert "c" in capsys.readouterr().err
    with pytest.raises(ValueError):
        publish_direct("clean", recipient="*")
    assert left() == []


def test_an_old_handoff_with_a_key_stays_readable(monkeypatch) -> None:
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    old = agent_handoff(what_was_done=f"Use {KEY} here")
    packet = HandoffWire(TokenPak().add(HandoffBlock("note", "n", KEY)), "a", "b").to_wire()
    entry = put(KEY.encode())
    monkeypatch.delenv("TOKENPAK_DLP_MODE")
    manager = HandoffManager(Path("out"))
    assert manager.receive_handoff(old.id).status.value == "received"
    assert manager.apply_handoff(old.id).status.value == "applied"
    same = [
        manager.get_handoff(old.id).what_was_done == f"Use {KEY} here",
        HandoffWire.from_wire(packet).pack.get("n").content == KEY,
        ContextStore(Path(store())).resolve_chunk(entry.sha256, recipient="b") == KEY.encode(),
    ]
    assert same == [True, True, True]


def test_a_failed_write_leaves_no_file(monkeypatch) -> None:
    def fails(*_, **__):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr("tokenpak.vault._atomic.os.replace", fails)
        with pytest.raises(OSError):
            agent_handoff(what_was_done="go on")
    with monkeypatch.context() as patch:
        patch.setattr("tokenpak.context.bridge.ContextBridge._commit_prepared_handoff", fails)
        with pytest.raises(OSError):
            publish(summary="go on")
    assert left() == []

# SPDX-License-Identifier: Apache-2.0
"""No text for another agent, client or person is stored with a complete key.

Each way out runs through its command or its public function. A key is built from parts and
never printed. ``pak create`` and ``pak export`` are in ``tests/cli/test_pak_refuses_secrets.py``.
"""

from __future__ import annotations

import base64
import json
import sqlite3
from contextlib import suppress
from dataclasses import replace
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


def publish(*, name="project", artifact="clean", artifact_summary="", **pak) -> object:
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
        artifacts=[ArtifactPayload(artifact.encode(), summary=artifact_summary)],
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


def put_batch(text: str, summary: str = "") -> object:
    items = [(b"clean", "artifact", ""), (text.encode(), "artifact", summary)]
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


@pytest.mark.parametrize(
    "way",
    [
        lambda text: WAYS["context store put --summary"](text),
        lambda text: put(summary=text),
        lambda text: put(summary=text, grant_id="m"),
        lambda text: put_batch("other", text),
        lambda text: publish(artifact_summary=text),
    ],
    ids=["--summary", "put", "put with a grant", "put batch", "signed handoff"],
)
@pytest.mark.parametrize("cut", [0, 1, 20, len(SHORT_KEY)])
def test_a_key_at_the_end_of_a_short_summary_is_refused(way, cut, capsys) -> None:
    """The store keeps 200 characters. A part of a key, or a key with a letter behind, is none."""
    kept = SHORT_KEY[: len(SHORT_KEY) - cut]
    text = "x" * (199 - len(kept)) + " " + SHORT_KEY + "x" * (cut == 0)
    assert text[:200].endswith(f" {kept}") and len(text) > 200
    assert refuses(lambda: way(text), capsys, kept or SHORT_KEY, "google-api-key") == ""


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
    "author of a template": lambda key: template("clean", created_by=key),
    "role of a template": lambda key: template("clean", role_required=key),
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
    assert "Unknown to_agent" in capsys.readouterr().err
    with pytest.raises(ValueError):
        publish_direct("clean", recipient="*")
    assert left() == []


def test_a_name_that_is_not_allowed_is_not_repeated(monkeypatch, capsys) -> None:
    monkeypatch.setattr(handoff, "REGISTERED_AGENTS", frozenset({"a", "b"}))
    wrong = []
    for names in (("--from", KEY, "--to", "b"), ("--from", "a", "--to", KEY)):
        with pytest.raises(Refused):
            command(*CREATE[:3], *names)
        shown = capsys.readouterr()
        wrong += [names[0]] * (KEY in shown.out + shown.err or "Registered: " not in shown.err)
    assert wrong == [] and left() == []


def test_a_later_change_of_a_block_does_not_reach_the_vault() -> None:
    """Neither of the object that was given nor of one that was returned."""
    vault = SharedVault(store().replace("ctx.db", "vault.json"))
    given = block("clean umbrella", {"a": ["x"]})
    vault.push_block(given)
    found = [vault.get_block("a:x#1"), *vault.pull_blocks(), *vault.pull_blocks("a")]
    found += [*vault.search("umbrella"), *vault.merge_with_local([])]
    assert len(found) == 5
    for changed in (given, *found):
        changed.compressed_content = changed.path = KEY
        changed.metadata["a"].append(KEY)
        changed.metadata[KEY] = 1
    vault.push_block(replace(block("clean"), block_id="a:y#1", path="y"))
    (kept,) = vault.pull_blocks("a")[:1]
    assert (kept.compressed_content == "clean umbrella", kept.metadata == {"a": ["x"]}) == (
        True,
        True,
    )
    assert files_with(Path("out"), KEY) == [] and len(vault) == 2


def test_a_later_change_of_a_template_does_not_reach_the_store() -> None:
    templates = TemplateStore(store().replace("ctx.db", "t.json"))
    tags, more, later = ["x"], {"a": ["x"]}, ["y"]
    found = [templates.create("t", "clean", created_by="a", tags=tags, metadata=more)]
    found += [templates.update("t", content="new", tags=later), templates.get("t")]
    found += templates.list_templates(tag="y")
    assert len(found) == 4
    for changed in found:
        changed.content = changed.name = KEY
        changed.metadata["a"].append(KEY)
    for names in (tags, later, more["a"], *(changed.tags for changed in found)):
        names.append(KEY)
    templates.create("u", "clean", created_by="a")
    kept = templates.get("t")
    assert (kept.content == "new", kept.tags == ["y"], kept.metadata == {"a": ["x"]}) == (
        True,
        True,
        True,
    )
    assert files_with(Path("out"), KEY) == [] and templates.use("t") == "new"


def test_a_refused_update_changes_nothing() -> None:
    templates = TemplateStore(store().replace("ctx.db", "t.json"))
    templates.create("t", "clean", created_by="a", tags=["x"])
    for change in ({"content": KEY}, {"description": KEY}, {"tags": [KEY]}):
        with pytest.raises(ValueError):
            templates.update("t", **{"content": "new", **change})
    for wrong in (lambda: templates.update(KEY, content="x"), lambda: templates.use(KEY)):
        with pytest.raises(KeyError) as missing:
            wrong()
        if KEY in str(missing.value):
            pytest.fail("the answer repeats the name")
    assert (templates.get("t").content, templates.get("t").tags) == ("clean", ["x"])
    assert TemplateStore(templates._path).get("t") == templates.get("t")


def test_a_store_in_memory_can_hold_other_values() -> None:
    more, vault = {"at": Path("a"), "n": {1}}, SharedVault()
    made = TemplateStore().create("t", "x", created_by="a", metadata=more)
    vault.push_block(block("x", more))
    assert made.metadata == vault.pull_blocks()[0].metadata == more
    with pytest.raises(ValueError):
        vault.push_block(block("x", {"at": Path(KEY)}))


# -- A name of a key with another value behind it --------------------------------------------

#: Forty characters and no key: the address of a page in Base64.
ADDRESS = base64.b64encode(b"https://example.com/index.html").decode()
NAMES = ("AWS_SECRET_ACCESS_KEY", "aws_secret_access_key", "SecretAccessKey")


def forms(text: str) -> list[object]:
    """The text alone, in an object or a list, in JSON, and as the data that it is."""
    many = [text, {"a": text}, [{"b": [text]}], json.dumps({"c": text})]
    many.append({"raw": json.dumps(json.dumps({"d": text}))})
    with suppress(ValueError):
        many.append(json.loads(text))
    return many


def refused_forms(text: str, value: str) -> list[tuple[str, int]]:
    wrong = []
    for name in NAMES:
        for number, form in enumerate(forms(text.replace("NAME", name).replace("VALUE", value))):
            try:
                share(block("x", {"a": form}))
            except ValueError:
                wrong.append((name, number))
    return wrong


@pytest.mark.parametrize(
    "text",
    [
        'NAME: ""\nPUBLIC_URL: VALUE',
        "NAME: ''\nPUBLIC_URL: \"VALUE\"",
        "NAME=\nPUBLIC_URL=VALUE",
        "NAME=\r\nPUBLIC_URL=VALUE",
        'NAME=\n\n# The page\nexport PUBLIC_URL="VALUE"',
        "- NAME=\n- PUBLIC_URL=VALUE",
        "NAME=${NAME}\nPUBLIC_URL=VALUE",
        "NAME=<your key>\nPUBLIC_URL=VALUE",
        "NAME: {{ name }}\nPUBLIC_URL: VALUE",
        "NAME: changeme  # by hand\nurl: VALUE",
        "  NAME: ''\n  image:\n    digest: VALUE",
        '{"NAME": "", "PUBLIC_URL": "VALUE"}',
        '{"NAME": null, "urls": ["VALUE"]}',
        '{\n  "NAME": "",\n  "page": {"id": "VALUE"}\n}',
        "os.environ[\"NAME\"] = ''\nurl = 'VALUE'",
        "connect(NAME='', url='VALUE')",
        "# The NAME of staging\nNAME=\nPUBLIC_URL=VALUE",
    ],
)
def test_the_value_of_another_name_is_no_key(text) -> None:
    assert refused_forms(text, ADDRESS) == []


@pytest.mark.parametrize("name", WAYS)
def test_each_way_tells_a_setting_from_a_backup_of_the_key(name, capsys) -> None:
    text = f"AWS_SECRET_ACCESS_KEY=; backup={NAMED_KEY}"
    assert refuses(lambda: WAYS[name](text), capsys, NAMED_KEY, "aws-secret-key") == ""
    assert stores(WAYS[name], f"AWS_SECRET_ACCESS_KEY=; PUBLIC_URL={ADDRESS}")


@pytest.mark.parametrize(
    "text",
    [
        'NAME: ""\nVALUE',
        'NAME: ""\n# VALUE',
        "NAME: ''\nnew_key: VALUE",
        "NAME=\nbackup: VALUE",
        "NAME=changeme\nold_one=VALUE",
        "NAME=\nPREV_ONE=VALUE",
        'NAME: ""\nProduction: "VALUE"',
        '{"NAME": "", "staging": "VALUE"}',
        'NAME: "", value: VALUE',
        "NAME: ''\nThe right one is: VALUE",
        "NAME:\nstaging: VALUE",
        "NAME:\n  old: VALUE",
        "NAME: |\n  now: VALUE",
        "NAME: see below\nstaging: VALUE",
        "NAME: old VALUE",
        "NAME=\nVALUE",
        "NAME=${NAME}\nNAME: VALUE",
        "NAME: ''\nNAME:\n  now: VALUE",
        "NAME = dict(old='VALUE')",
        "NAME = 'a' + 'VALUE'",
        'NAME: "{old: VALUE}"',
        '{"NAME": {"old": "", "now": "VALUE"}}',
        '{"NAME": ["", {"now": "VALUE"}]}',
    ],
)
def test_the_value_of_the_name_is_still_found(text) -> None:
    count = len(NAMES) * len(forms(text.replace("NAME", "a")))
    assert len(refused_forms(text, NAMED_KEY)) == count


def test_beside_a_key_each_other_one_is_replaced() -> None:
    from tokenpak.security.retention_policy import _redact_export_value

    other = "Cd2/" * 10
    shown = _redact_export_value(f"AWS_SECRET_ACCESS_KEY={NAMED_KEY}\nBACKUP={other}\n")
    assert (NAMED_KEY in shown, other in shown, shown.count("[REDACTED:")) == (False, False, 2)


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

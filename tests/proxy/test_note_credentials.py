# SPDX-License-Identifier: Apache-2.0
"""A journal entry or a handoff note never stores a complete key."""

from __future__ import annotations

import base64
import io
import json
import random
import uuid
from pathlib import Path

import pytest

from tests.security.test_export_secret_markers import MARKS, keys_in_text
from tokenpak.companion import _titles
from tokenpak.companion._titles import derive_session_title
from tokenpak.proxy import app_endpoints
from tokenpak.security.retention_policy import _secrets_in

# From parts, so that no secret scan stops at this file.
PART = "Zq7xKp2vLm9TqR4w"
KEY = "-".join(("sk", "ant", "api03", PART * 6))


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    for name in ("TOKENPAK_DLP_MODE", "TOKENPAK_DLP_ENABLED", "TOKENPAK_DLP_PII_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(tmp_path / "no-config.yaml"))
    companion = tmp_path / "companion"
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(companion))
    return companion


class Handler:
    headers: dict[str, str] = {}

    def __init__(self) -> None:
        self.status, self.wfile = 0, io.BytesIO()

    def send_response(self, status: int) -> None:
        self.status = status

    def send_header(self, *_: str) -> None:
        pass

    def end_headers(self) -> None:
        pass


def post(content: str, entry_type: str = "user", **fields) -> tuple[int, dict]:
    handler = Handler()
    body = {"content": content, "entry_type": entry_type, **fields}
    app_endpoints._handle_journal_post(handler, "session-1", body)
    answer = handler.wfile.getvalue().decode("utf-8")
    # Not in an assertion: pytest would print the text.
    if KEY in answer and handler.status != 200:
        pytest.fail("the error repeats the key")
    return handler.status, json.loads(answer)


def files_with(folder: Path, secret: str) -> list[str]:
    """The names of the files with *secret*. The value is never printed."""
    return sorted(
        path.name
        for path in folder.rglob("*")
        if path.is_file() and secret.encode() in path.read_bytes()
    )


@pytest.mark.parametrize(
    ("content", "entry_type", "fields"),
    [
        (f"Next step: use {KEY} here", "handoff", {}),
        (f"HANDOFF_MARKER: go on\nUse {KEY} here", "user", {}),
        ("Go on", "handoff", {"metadata": {"references": [f"see {KEY}"]}}),
        ("Go on", "handoff", {"metadata": {KEY: 1}}),
        ("Go on", "user", {"source_tool": KEY[:60]}),
        ("Go on", KEY, {}),
    ],
    ids=["text", "marker", "metadata", "name", "tool", "type"],  # The value is never printed.
)
def test_a_note_with_a_key_is_refused_before_a_write(home, content, entry_type, fields) -> None:
    status, answer = post(content, entry_type, **fields)
    assert (status, answer["error"]) == (400, "credential_in_note")
    assert "anthropic-api-key" in answer["detail"] and "Nothing was stored" in answer["detail"]
    assert not home.exists()


@pytest.mark.parametrize("entry_type", ["user", "milestone", "other"])
def test_another_entry_is_stored_without_the_key(home, entry_type) -> None:
    fields = {"metadata": {"references": [f"see {KEY}", "docs"], "count": 3}}
    status, answer = post(f"Moved {KEY} to the store", entry_type, **fields)
    assert (status, answer["redacted"]) == (200, ["anthropic-api-key"])
    assert files_with(home, KEY) == files_with(home, KEY[:40]) == []
    (entry,) = app_endpoints._get_journal_store().get_entries("session-1")
    assert entry.content == "Moved [REDACTED:anthropic-api-key] to the store"
    assert entry.metadata == {
        "references": ["see [REDACTED:anthropic-api-key]", "docs"],
        "count": 3,
    }


#: A key of one fixed length. The scanner alone does not find it beside an underscore.
SHORT_KEY = "".join(("AI", "za", "Sy", "0a1b2C3d" * 4, "e"))


@pytest.mark.parametrize("mark", ["_", "__", "*", "**", "`", "'", '"', "~~", "_**"])
def test_a_key_between_marks_is_found(home, mark) -> None:
    marked = f"{mark}{SHORT_KEY}{mark[::-1]}"
    for fields in ({}, {"metadata": {"see": [marked]}}, {"metadata": {marked: 1}}):
        content = "Go on" if fields else f"Use {marked} here"
        status, answer = post(content, "handoff", **fields)
        assert (status, answer["error"]) == (400, "credential_in_note")
        if SHORT_KEY in json.dumps(answer):
            pytest.fail("the error repeats the key")
        assert not home.exists()
    status, answer = post(f"Use {marked} here", metadata={"see": [marked]})
    assert (status, answer["redacted"]) == (200, ["google-api-key"])
    assert files_with(home, SHORT_KEY) == []
    (entry,) = app_endpoints._get_journal_store().get_entries("session-1")
    hidden = f"{mark}[REDACTED:google-api-key]{mark[::-1]}"
    assert (entry.content, entry.metadata) == (f"Use {hidden} here", {"see": [hidden]})


#: The value has no start of its own: only the name before it tells what it is.
NAMED_KEY = "Ab1/" * 10


@pytest.mark.parametrize(
    "metadata",
    [
        {"references": [f"aws_secret_access_key:\n  `{NAMED_KEY}`"]},
        {"more": [{"a": {"b": f"aws_secret_access_key:\n\n**{NAMED_KEY}**"}}]},
        {f"aws_secret_access_key:\n  `{NAMED_KEY}`": 1},
        {"aws_secret_access_key": f"`{NAMED_KEY}`"},
        {"env": {"aws_secret_access_key": ["old", f"\n{NAMED_KEY}"]}},
        {"raw": json.dumps({"text": f"aws_secret_access_key:\n  `{NAMED_KEY}`"})},
        {"raw": json.dumps({"aws_secret_access_key": ["old", NAMED_KEY]})},
        {"raw": json.dumps(json.dumps({"env": [{"aws_secret_access_key": ["a", NAMED_KEY]}]}))},
        {"raw": f'Settings: {{"aws_secret_access_key": ["old", "{NAMED_KEY}"]}}'},
        {"aws_secret_access_key": {"value": NAMED_KEY, "sensitive": True}},
        {"aws_secret_access_key": {"key": NAMED_KEY}},
        {"aws_secret_access_key": {"old": {"password": [NAMED_KEY]}}},
        {"aws_secret_access_key": json.dumps(["old", NAMED_KEY])},
        {"raw": f'{{"aws_secret_access_key": "{NAMED_KEY}", "aws_secret_access_key": "-"}}'},
    ],
    ids=["text", "nested", "name", "value of a name", "list of a name", "JSON in a text"]
    + ["list in JSON in a text", "two levels", "list in a text", "object of a name"]
    + ["object with another name", "object in an object"]
    + ["JSON of a name", "name twice"],
)
def test_a_key_in_the_metadata_is_found_behind_a_line_end(home, metadata) -> None:
    status, answer = post("Go on", "handoff", metadata=metadata)
    assert (status, answer.get("error")) == (400, "credential_in_note")
    assert "aws-secret-key" in answer["detail"] and not home.exists()
    status, answer = post("Go on", metadata=metadata)
    assert (status, answer["redacted"]) == (200, ["aws-secret-key"])
    assert files_with(home, "Go on") and files_with(home, NAMED_KEY) == []


@pytest.mark.parametrize("sides", ["both", "before", "after"])
@pytest.mark.parametrize("mark", MARKS)
def test_no_key_of_any_rule_gets_through_with_marks(home, monkeypatch, mark, sides) -> None:
    """A failure names the place and the rule and never prints the key."""
    before, after = MARKS[mark]
    before, after = before * (sides != "after"), after * (sides != "before")
    wrong, texts, keys = [], [], keys_in_text()
    for rule, text, key in keys:
        texts.append(text.replace("{}", f"{before}{key}{after}"))
        # The default mode refuses only a complete key. A signed token is none.
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "block" if rule == "jwt-token" else "block-keys")
        for note in (f"Use {texts[-1]} here", texts[-1]):
            status, answer = post(note, "handoff")
            if status != 400 or rule not in answer["detail"] or key in json.dumps(answer):
                wrong.append(("note", rule))
            if derive_session_title(note) is not None:
                wrong.append(("title", rule))
        monkeypatch.setattr(Handler, "headers", {"X-TokenPak-Client": texts[-1]})
        if app_endpoints._resolve_caller_source_tool(Handler()) != "unknown":
            wrong.append(("client name", rule))
    if home.exists():
        wrong.append(("stored", "a handoff note"))
    status, _ = post("Use these:\n" + "\n\n".join(texts), metadata={"see": texts})
    assert (status, files_with(home, "Use these:") != []) == (200, True)
    wrong += [("entry", rule) for rule, _, key in keys if files_with(home, key[4:-6])]
    if wrong:
        pytest.fail(f"{mark}, {sides}: {sorted(set(wrong))}")


@pytest.mark.parametrize(
    "label",
    [SHORT_KEY, f"desk_{SHORT_KEY}", f"{SHORT_KEY}_1"],
    ids=["alone", "after a name", "before a number"],
)
@pytest.mark.parametrize("place", ["X-TokenPak-Client", "X-TokenPak-Tool", "TOKENPAK_TOOL"])
def test_a_client_name_with_a_key_is_left_out(home, monkeypatch, place, label) -> None:
    monkeypatch.delenv("TOKENPAK_TOOL", raising=False)
    if place == "TOKENPAK_TOOL":
        monkeypatch.setenv(place, label)
    else:
        monkeypatch.setattr(Handler, "headers", {place: label})
    status, answer = post("Go on with the tests", "handoff")
    assert (status, answer["handoff"]["source_tool"]) == (200, "unknown")
    assert files_with(home, "Go on with the tests")  # The note itself is there.
    assert files_with(home, SHORT_KEY) == []
    if place == "X-TokenPak-Client":
        monkeypatch.setitem(Handler.headers, "X-TokenPak-Tool", "desk-tool")
        assert post("Go on", "handoff")[1]["handoff"]["source_tool"] == "desk-tool"
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    assert post("Go on", "handoff")[1]["handoff"]["source_tool"] == label


def ordinary_texts() -> dict[str, str]:
    """The texts and names of all tests of the scanner that hold no complete key."""
    from tests.cli import test_pak_refuses_secrets as pak
    from tests.security import test_dlp, test_dlp_linear, test_export_secret_markers
    from tokenpak.security.dlp import _AWS_EXAMPLES

    (about,) = pak.test_a_text_about_keys_gives_a_warning_only.pytestmark
    groups = {
        "name": pak.NAMES,
        "text about keys": about.args[1],
        "example": sorted(_AWS_EXAMPLES),
        "clean": "\n".join(test_dlp.CLEAN).splitlines(),
        "clean export": test_export_secret_markers.CLEAN,
        "masked": test_export_secret_markers.MASKED,
        "code": test_dlp_linear._CODE_LINES + test_dlp_linear._TEMPLATES,
        "image": test_dlp_linear._IMAGE_LINES + test_dlp_linear._IMAGE_NAMES,
        "decorator": test_dlp_linear._DECORATORS,
    }
    return {
        f"{group} {number}": text
        for group, texts in groups.items()
        for number, text in enumerate(texts)
        if isinstance(text, str) and text.strip()
    }


def is_stored_as_it_is(note: str, metadata: dict) -> bool:
    session, body = uuid.uuid4().hex, {"content": note, "entry_type": "user", "metadata": metadata}
    app_endpoints._handle_journal_post(Handler(), session, body)
    entries = app_endpoints._get_journal_store().get_entries(session)
    # The store leaves out the spaces around a note.
    return [(entry.content, entry.metadata) for entry in entries] == [(note.strip(), metadata)]


def title_without_check(monkeypatch, text: str) -> str | None:
    with monkeypatch.context() as patch:
        patch.setattr(_titles, "_holds_secret", lambda *_: False)
        return derive_session_title(text)


def test_the_companion_leaves_out_a_client_name_with_a_key(home, monkeypatch) -> None:
    """It sends the name in ``source_tool``, and the proxy refuses a note with a key there."""
    from tokenpak.companion.mcp import tools

    def stored(*names: str) -> tuple[int, str]:
        for variable, name in zip(("TOKENPAK_HARNESS", "TOKENPAK_CLIENT", "TOKENPAK_TOOL"), names):
            monkeypatch.setenv(variable, name)
        client = tools._mcp_caller_source_tool()
        status, _ = post("Go on", "handoff", **({"source_tool": client} if client else {}))
        return status, "a key" if client == SHORT_KEY else client  # Its value is never printed.

    assert stored("", "", SHORT_KEY) == (200, "")
    assert stored(SHORT_KEY, "codex", "") == (200, "codex")
    assert stored("", "my-client-2026.12", SHORT_KEY) == (200, "my-client-2026.12")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    assert stored(SHORT_KEY, "codex", "") == (200, "a key")


@pytest.mark.timeout(120)  # Some hundred notes: 6 seconds, on a busy machine 20.
def test_ordinary_names_and_texts_pass_as_they_are(home, monkeypatch) -> None:
    """A failure names the place and the number of the text."""
    wrong, texts = [], ordinary_texts()
    assert len(texts) > 200
    # One store for all texts. Each call opens its own, and a system can allow only 1,024 open files.
    store = app_endpoints._get_journal_store()
    monkeypatch.setattr(app_endpoints, "_get_journal_store", lambda: store)
    for name, text in texts.items():
        metadata = {"see": [text], text: "x", "more": {"deep": text}}
        passes = post(text, "handoff", metadata=metadata)[0] == 200
        if not passes:
            wrong.append(("note", name))
        for note in (text, f"Please review **{text}** for me"):
            if not is_stored_as_it_is(note, metadata):
                wrong.append(("entry", name))
        title = title_without_check(monkeypatch, text)
        if derive_session_title(text) != title:
            # A title is cut after some letters. Only this can leave a complete key.
            if not passes or post(title, "handoff")[0] == 200:
                wrong.append(("title", name))
        monkeypatch.setattr(Handler, "headers", {"X-TokenPak-Client": text})
        client = app_endpoints._resolve_caller_source_tool(Handler())
        with monkeypatch.context() as patch:
            patch.setenv("TOKENPAK_DLP_MODE", "warn")
            if app_endpoints._resolve_caller_source_tool(Handler()) != client:
                wrong.append(("client name", name))
    assert not wrong


def marked(rng: random.Random, text: str) -> str:
    for _ in range(rng.choice((0, 1, 1, 2))):
        before, after = MARKS[rng.choice(sorted(MARKS))]
        sides = rng.choice(("both", "both", "before", "after"))
        text = before * (sides != "after") + text + after * (sides != "before")
    return text


def nested(rng: random.Random, text: str) -> dict:
    """*text* as a value, a name, in a list or in JSON, at a random place and level."""
    forms = (text, ["a", text, 3], {text: 1}, {"a": [{"b": text}]}, json.dumps({"t": [text]}))
    value = rng.choice(forms)
    for _ in range(rng.randrange(3)):
        value = rng.choice(([value], {"more": value, "n": None}, ["w", {"z": value}]))
        value = json.dumps(value) if rng.random() < 0.3 else value
    return {"see": value, "count": 3}


@pytest.mark.parametrize("seed", range(4))
def test_a_named_key_is_found_in_each_nesting(home, seed) -> None:
    """The name can be some levels above the key, in the data or in a text that is data."""
    rng, wrong = random.Random(seed), []
    for number in range(60):
        value: object = rng.choice(
            (NAMED_KEY, ["old", NAMED_KEY], {"value": NAMED_KEY}, {"key": NAMED_KEY})
        )
        steps = ["name"] if rng.random() < 0.7 else ["text", "name"]
        for step in steps + rng.choices(("list", "object", "text"), k=rng.randrange(4)):
            if step == "name":
                value = {"region": "a", "aws_secret_access_key": value}
            else:
                value = {"list": [1, value], "object": {"b": value}, "text": json.dumps(value)}[
                    step
                ]
        metadata = {"raw": value}
        if post("Go on", "handoff", metadata=metadata)[0] != 400:
            wrong.append((number, "handoff"))
        post("Go on", metadata=metadata)
        if files_with(home, NAMED_KEY):
            pytest.fail(f"stored: seed {seed}, number {number}")
    assert wrong == []


@pytest.mark.parametrize(
    "form",
    [
        '```\n{"aws_secret_access_key": {"key": "KEY"}}\n```',
        '```json\n{\n  "aws_secret_access_key": {\n    "old": {},\n    "now": ["KEY"]\n  }\n}\n```',
        "Settings: {'aws_secret_access_key': {'value': 'KEY'}} and more",
        "x = dict(SecretAccessKey=['old', 'KEY'])",
        "aws_secret_access_key:\n  value: KEY\n  region: a",
        "aws_secret_access_key:\n  - old\n  - KEY\n",
        '{"aws_secret_access_key": {"value": "[\'old\', \'KEY\']"}}',
        'Log: {"body": "{\\"aws_secret_access_key\\": {\\"value\\": \\"KEY\\"}}"}',
        '```json\n{"aws_secret_access_key": {"note": "1) staging }", "value": "KEY"}}\n```',
        "x = dict(aws_secret_access_key=dict(note='a) b', who=\"user's\", value='KEY'))",
        "$aws_secret_access_key => ['old' => ']', 'now' => 'KEY']",
        "aws_secret_access_key:  # by hand\n\n  # old: a\n  value: KEY\n",
        "aws_secret_access_key:\n- old\n- KEY\n",
        "aws:\n  - aws_secret_access_key:\n      region: a\n\n# note\n      value: 'KEY'\n",
        "aws_secret_access_key:\n  # staging\n  KEY",
        "aws_secret_access_key=\nbackup: KEY",
        "aws_secret_access_key: ''\nPUBLIC_URL: KEY",
        'cfg = dict(aws_secret_access_key=dict(note=f"1) {stage}", value="KEY"))',
        "<aws-secret-access-key><value>KEY</value></aws-secret-access-key>",
        "My SecretAccessKey for staging is KEY.",
        "The aws_secret_access_key is below. " + "More words. " * 70 + "\nKEY",
    ],
)
def test_a_named_key_is_found_no_matter_what_is_between(home, form) -> None:
    text = form.replace("KEY", NAMED_KEY)
    for content, fields in ((text, {}), ("Go on", {"metadata": {"note": text}})):
        assert post(content, "handoff", **fields)[0] == 400
        assert not home.exists()
    status, answer = post(text, metadata={"note": [text]})
    assert (status, answer["redacted"]) == (200, ["aws-secret-key"])
    assert files_with(home, "session-1") and files_with(home, NAMED_KEY) == []


def ordinary_values(rng: random.Random) -> list[str]:
    """Texts of 40 characters or about that length that are no key: hashes, IDs and paths."""
    words = (
        "src",
        "Services",
        "v2",
        "docs",
        "Authentication",
        "Controller",
        "API",
        "views",
        "2027",
    )
    path = ""
    while len(path) != 40 or path.lower() == path or path.endswith("/"):
        path = (path if len(path) < 40 else "") + rng.choice(words) + rng.choice(("", "", "/"))
    raw = rng.randbytes(32)
    return [
        raw[:20].hex(),
        str(uuid.UUID(bytes=raw[:16])),
        base64.b64encode(raw).decode(),
        path,
        "/" + path + "/README.md",
        path + ".ts",
        "x" * 40,
    ]


@pytest.mark.parametrize(
    "form",
    [
        "The aws_secret_access_key is in the store. Commit VALUE",
        "aws_secret_access_key:\n  file: VALUE\ndigest: VALUE",
        '{"aws_secret_access_key": {"see": "the store"}, "more": ["VALUE"]}',
        "aws_secret_access_key: `VALUE`",
        "Use **aws_secret_access_key**: **VALUE**.",
        '{"aws_secret_access_key": ["VALUE"]}',
        "x = {'aws_secret_access_key': {'see': 'VALUE', 'or': ['VALUE']}}",
        'Settings: {"aws_secret_access_key": [{"file": "VALUE"}, {"b": [{"c": "VALUE"}]}]}',
        "$aws_secret_access_key => ['file' => 'VALUE', ['VALUE', 'more' => ['VALUE']]]",
        "aws_secret_access_key: [{file: 'VALUE'}, ('VALUE', 'a'), \"VALUE\"",
    ],
)
def test_an_ordinary_value_behind_the_name_stays(home, form) -> None:
    rng = random.Random(form)
    for value in [value for _ in range(4) for value in ordinary_values(rng)]:
        text = form.replace("VALUE", value)
        assert is_stored_as_it_is(text, {"note": text}), value
        data = {"see": value, "more": [[value], {"file": value}], "text": json.dumps([value])}
        for metadata in ({"aws_secret_access_key": data}, {"aws_secret_access_key": [value]}):
            assert is_stored_as_it_is("Go on", {"a": metadata, "b": json.dumps(metadata)}), value


def written(rng: random.Random, value: object, form: str, indent: int = 0) -> str:
    """*value* as YAML with comments, or in brackets as Python, JavaScript or PHP write it."""
    if isinstance(value, list):
        items = [written(rng, item, form, indent + 2) for item in value]
        if form == "yaml":
            return "\n".join(" " * indent + "- " + item.lstrip(" ") for item in items)
        return "[" + ", ".join(items) + "]"
    if not isinstance(value, dict):
        return f'"{value}"' if form != "yaml" or rng.random() < 0.5 else str(value)
    if form == "yaml":
        lines = []
        for name, inner in value.items():
            if rng.random() < 0.2:
                lines.append(" " * rng.randrange(8) + "# 1) see [here")
            text = written(rng, inner, form, indent + 2)
            lines.append(
                " " * indent + f"{name}:" + (" " if isinstance(inner, str) else "\n") + text
            )
        return "\n".join(lines)
    space = rng.choice(("", " ", "\n" + " " * indent))
    parts = (
        f"{rng.choice((name, repr(name)))}{form}{written(rng, inner, form, indent + 2)}"
        for name, inner in value.items()
    )
    return "{" + space + f",{space or ' '}".join(parts) + space + "}"


@pytest.mark.parametrize("seed", range(4))
def test_a_named_key_is_found_in_any_structure(seed) -> None:
    """No matter what stands between the name and the key. An ordinary value there is none."""
    rng = random.Random(seed)
    fillers = ("a", "1) one", "[x", "}", "it's", "- b", "a: b", "#4", ":)")

    def some(count: int) -> dict[str, object]:
        return {f"n{number}": rng.choice(fillers) for number in range(count)}

    for number in range(150):
        value = NAMED_KEY if number % 2 else rng.choice(ordinary_values(rng))
        block: dict[str, object] = some(rng.randrange(1, 3))
        for _ in range(rng.randrange(3)):
            deep = rng.choice((block, [block], ["a", [block], "b"]))
            block = {**some(rng.randrange(2)), "deep": deep, **some(rng.randrange(2))}
        beside = rng.random() < 0.3
        inside = rng.choice((block, [block], ["a", [block], "b"]))
        data: dict[str, object] = {**some(1), "aws_secret_access_key": inside}
        (data if beside else block)["value"] = rng.choice((value, [value]))
        for _ in range(rng.randrange(3)):
            data = {**some(rng.randrange(2)), "outer": data, **some(rng.randrange(2))}
        form = rng.choice(("yaml", ": ", " => ", " = "))
        text = "Look at this:\n" + written(rng, data, form) + "\nThat is all."
        found = any(is_key for _, is_key in _secrets_in(text))
        assert found is (value == NAMED_KEY), f"seed {seed}, number {number}: {form}"


def test_deep_data_in_a_text_is_no_error(home) -> None:
    for text in ("[" * 100_000, "[" * 900 + '"a"' + "]" * 900, '{"a": ' + "9" * 5000 + "}"):
        assert is_stored_as_it_is("Go on", {"raw": text})


@pytest.mark.parametrize("seed", range(4))
def test_random_notes(home, monkeypatch, seed) -> None:
    """A key at any place is found, and an ordinary text stays. No failure prints a text."""
    rng, wrong = random.Random(seed), []
    ordinary, keys = ordinary_texts(), keys_in_text()
    for _ in range(50):
        name = rng.choice(sorted(ordinary))
        note = marked(rng, ordinary[name])
        metadata = nested(rng, note)
        if post(note, "handoff", metadata=metadata)[0] != 200:
            wrong.append(("ordinary note", name))
        if not is_stored_as_it_is(note, metadata):
            wrong.append(("ordinary entry", name))
    for _ in range(50):
        rule, form, key = rng.choice(keys)
        before, after = (rng.choice(("", ordinary[rng.choice(sorted(ordinary))])) for _ in "ab")
        text = form.replace("{}", marked(rng, key))
        note = "".join((before, rng.choice(" \n"), text, rng.choice((" ", "\n", ", ")), after))
        # The default mode refuses only a complete key. A signed token is none.
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "block" if rule == "jwt-token" else "block-keys")
        for content, fields in ((note, {}), ("Go on", {"metadata": nested(rng, note)})):
            if post(content, "handoff", **fields)[0] != 400:
                wrong.append(("key in a note", rule, bool(fields)))
            if rule != "jwt-token":
                post(content, **fields)
                if files_with(home, max(key[4:-6].split("\n"), key=len)):
                    pytest.fail(f"stored: {rule}, in the metadata: {bool(fields)}")
        if derive_session_title(note) is not None:
            wrong.append(("title", rule))
    if wrong:
        pytest.fail(str(sorted(wrong)))


def test_an_entry_without_a_key_stays_as_it_is(home) -> None:
    content = f'Read C:\\new\\file, {{"a": "\\u0041"}}. password = "{PART}"'
    for entry_type in ("user", "handoff"):
        status, answer = post(content, entry_type, metadata={"references": ["a", "a"]})
        assert status == 200 and "redacted" not in answer
        (entry,) = app_endpoints._get_journal_store().get_entries("session-1", entry_type)
        if entry.content != content:
            pytest.fail("the note changed")
        assert entry.metadata == {"references": ["a", "a"]}


@pytest.mark.parametrize(
    ("mode", "secret", "handoff", "entry"),
    [
        ("block-keys", "key", 400, "redacted"),
        ("block", "key", 400, "redacted"),
        ("redact", "key", 400, "redacted"),
        ("warn", "key", 200, "kept"),
        ("off", "key", 200, "kept"),
        ("block-keys", "password", 200, "kept"),
        ("block", "password", 400, "redacted"),
        ("redact", "password", 200, "redacted"),
        ("warn", "password", 200, "kept"),
    ],
)
def test_the_scan_mode_decides(home, monkeypatch, mode, secret, handoff, entry) -> None:
    if mode == "off":
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    else:
        monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    secret = KEY if secret == "key" else PART
    content = f'Log in. password = "{secret}"'
    assert post(content)[0] == 200
    assert bool(files_with(home, secret)) == (entry == "kept")
    assert post(content, "handoff")[0] == handoff
    assert bool(files_with(home, secret)) == (entry == "kept")


def test_the_mode_of_the_settings_file_counts(home, tmp_path, monkeypatch) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("security:\n  dlp_mode: warn\n", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))
    assert post(f"Use {KEY} here", "handoff")[0] == 200


@pytest.mark.parametrize("fault", ["mode", "scanner"])
def test_a_failed_check_stores_nothing(home, monkeypatch, fault) -> None:
    if fault == "mode":
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "of")
    else:
        monkeypatch.setattr("tokenpak.security.dlp.DLPScanner.scan_request_text", lambda *_: 1 / 0)
    status, answer = post(f"Use {KEY} here")
    assert (status, answer["error"]) == (500, "credential_check_failed")
    assert "Nothing was stored" in answer["detail"]
    assert not home.exists()

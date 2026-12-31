# SPDX-License-Identifier: Apache-2.0
"""CLI tests for `tokenpak context` toolkit subcommands (isolated, zero live-home writes)."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from tests.proxy.test_note_credentials import KEY, files_with
from tokenpak._cli_core import build_parser
from tokenpak.context import ContextStore, HandoffCodecError


def test_cli_context_status_and_packcheck(capsys) -> None:
    parser = build_parser()
    args = parser.parse_args(["context", "status", "--json"])
    assert args.func(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["codec_version"] == "0.1"
    assert "hybrid_pak" in out["capabilities"]

    args2 = parser.parse_args(["context", "packcheck", "--json"])
    assert args2.func(args2) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["ok"] is True
    assert len(out2["samples"]) == 4


def test_cli_context_store_put_and_resolve(tmp_path: Path, capsys) -> None:
    parser = build_parser()
    store_path = tmp_path / "ctx.db"
    blob_file = tmp_path / "sample.txt"
    blob_file.write_bytes(b"compact reference artifact bytes")

    put_args = parser.parse_args(
        [
            "context",
            "store",
            "put",
            "--store",
            str(store_path),
            "--file",
            str(blob_file),
            "--writer",
            "agent_a",
            "--recipient",
            "agent_b",
            "--summary",
            "sample artifact",
            "--json",
        ]
    )
    assert put_args.func(put_args) == 0
    put_out = json.loads(capsys.readouterr().out)
    assert put_out["bytes"] == 32

    res_args = parser.parse_args(
        [
            "context",
            "store",
            "resolve",
            "--store",
            str(store_path),
            "--sha256",
            put_out["sha256"],
            "--recipient",
            "agent_b",
        ]
    )
    assert res_args.func(res_args) == 0


def test_cli_context_store_errors_are_one_line(tmp_path: Path, capsys) -> None:
    good, damaged, missing = tmp_path / "a.db", tmp_path / "b.db", tmp_path / "none" / "c.db"
    file, prompt = tmp_path / "file.txt", tmp_path / "prompt.json"
    damaged.write_bytes(b"not a database" * 100)
    file.write_bytes(b"body")
    prompt.write_text(json.dumps({"chunks": [{"kind": "log", "text": "x"}]}), encoding="utf-8")
    put = ["store", "put", "--file", str(file), "--writer", "w", "--recipient", "r"]
    resolve = ["store", "resolve", "--sha256", "0" * 64, "--recipient", "r"]
    hook = ["hook", "--recipient", "r", "--prompt-json", str(prompt)]
    for words, code in (
        ([*put, "--store", str(good), "--ttl", "0"], "invalid_ttl"),
        ([*put, "--store", str(good), "--recipient", " "], "invalid_recipients"),
        ([*put, "--store", str(damaged)], "store_unavailable"),
        ([*resolve, "--store", str(damaged)], "store_unavailable"),
        ([*resolve, "--store", str(missing)], "not_resolvable"),
        ([*hook, "--store", str(damaged)], "store_unavailable"),
        ([*hook, "--store", str(good), "--ttl", "nan"], "invalid_ttl"),
    ):
        args = build_parser().parse_args(["context", *words])
        assert args.func(args) == 1
        out, error = capsys.readouterr()
        assert out == "" and json.loads(error)["error"] == code
    assert not missing.parent.exists()  # A lookup creates nothing.


TEXT = "the green umbrella is in the hall"


@pytest.fixture
def store(tmp_path: Path, capsys, monkeypatch):
    """Run `context store ...` on one store: the code, the output and the error."""
    monkeypatch.chdir(tmp_path)

    def run(*words: str, file: str = "ctx.db"):
        args = build_parser().parse_args(["context", *words, "--store", file])
        code = args.func(args)
        out, error = capsys.readouterr()
        assert words[1] != "withdraw" or TEXT not in out + error
        return code, out, error

    return run


def stored(run, text: str = TEXT, writer: str = "a", *options: str) -> str:
    Path("in.txt").write_text(text, encoding="utf-8")
    words = ("store", "put", "--file", "in.txt", "--recipient", "b", "--json", *options)
    code, out, _ = run(*words, "--writer", writer)
    assert code == 0
    return json.loads(out)["sha256"]


def text_is_there() -> bool:
    """Also in a free page or in the log of the database."""
    return any(TEXT.encode() in path.read_bytes() for path in Path().glob("ctx.db*"))


def withdraw(run, digest: str, *owner: str, **options):
    owner = owner or ("--writer", "a")
    return run("store", "withdraw", "--sha256", digest, *owner, **options)


def error_of(result) -> str:
    code, out, error = result
    assert (code, out) == (1, "")
    return json.loads(error)["error"]


def test_a_withdrawn_object_is_gone(store) -> None:
    digest = stored(store, TEXT, "a", "--summary", TEXT)
    assert text_is_there()
    code, out, error = withdraw(store, digest)
    assert (code, error) == (0, "") and "Its text is removed from the store." in out
    assert not text_is_there()
    read = store("store", "resolve", "--sha256", digest, "--recipient", "b")
    assert error_of(read) == "not_resolvable"
    assert error_of(withdraw(store, digest)) == "already_ended"
    assert stored(store) == digest and text_is_there()  # The same text can be shared again.
    code, out, _ = withdraw(store, f"ctx://{digest}", "--writer", "a", "--json")
    assert (code, json.loads(out)) == (0, {"sha256": digest, "withdrawn": True, "text": "removed"})
    assert not text_is_there()


def test_what_cannot_be_withdrawn_ends_with_an_error(store, tmp_path) -> None:
    digest = stored(store)
    assert error_of(withdraw(store, "0" * 64)) == "not_resolvable"
    assert error_of(withdraw(store, digest[:12])) == "not_resolvable"
    assert error_of(withdraw(store, digest, "--writer", "c")) == "revoke_not_writer"
    assert error_of(withdraw(store, digest, "--writer", "b")) == "revoke_not_writer"  # A reader.
    assert error_of(withdraw(store, digest, "--writer", " ")) == "invalid_writer"
    assert text_is_there()
    assert error_of(withdraw(store, digest, file="none/ctx.db")) == "not_resolvable"
    assert not (tmp_path / "none").exists()  # A withdrawal creates nothing.
    Path("bad.db").write_bytes(b"not a database" * 100)
    assert error_of(withdraw(store, digest, file="bad.db")) == "store_unavailable"
    for owner in ((), ("--writer", "a", "--scope", "x")):
        with pytest.raises(SystemExit) as wrong:
            store("store", "withdraw", "--sha256", digest, *owner)
        assert wrong.value.code == 2


def test_an_object_after_its_end_is_no_withdrawal(store) -> None:
    digest = stored(store, TEXT, "a", "--ttl", "1")
    time.sleep(1.1)
    assert error_of(withdraw(store, digest)) == "already_ended"
    assert not text_is_there()


def audit() -> list[tuple[str, str, str]]:
    with closing(sqlite3.connect("ctx.db")) as db:
        return db.execute("SELECT action, actor, outcome FROM ctx_audit ORDER BY seq").fetchall()


def test_only_the_first_withdrawal_is_in_the_audit(store) -> None:
    digest = stored(store)
    assert withdraw(store, digest)[0] == 0
    assert audit() == [("put", "a", "ok"), ("revoke", "a", "revoked")]
    for _ in range(2):
        assert error_of(withdraw(store, digest)) == "already_ended"
    ContextStore(Path("ctx.db")).revoke(digest, writer="a")
    assert audit() == [("put", "a", "ok"), ("revoke", "a", "revoked")]


@pytest.mark.parametrize("name", [KEY, f"a/{KEY}", f"__{KEY}__", "\0".join(KEY)], ids=range(4))
def test_a_refusal_keeps_and_repeats_no_key(store, name) -> None:
    """Neither as the name of a writer or a reader nor as the ID of an object or a grant."""
    digest, shown = stored(store), []
    for words in (("--sha256", digest, "--writer", name), ("--sha256", name, "--writer", "a")):
        shown.append(store("store", "withdraw", *words)[2])
    for words in (
        ("--sha256", digest, "--recipient", name),
        ("--sha256", name, "--recipient", "b"),
    ):
        shown.append(store("store", "resolve", *words)[2])
    objects, now = ContextStore(Path("ctx.db")), time.time()
    objects.put(b"x", writer="w", recipients=["b"], grant_id="m", claim_only=True)
    options = {"recipient": name, "claim_recipient": name, "expected_writer": "w"}
    for refused in (
        lambda: objects.revoke(digest, writer=name),
        lambda: objects.revoke_grant("m", writer=name),
        lambda: objects.revoke_grant(name, writer=name),
        lambda: objects.revoke_grant(name, writer="w", digests=[digest]),
        lambda: objects.claim_grant([digest], parent_grant_id=name, **options, now=now),
    ):
        with pytest.raises(HandoffCodecError) as wrong:
            refused()
        shown.append(str(wrong.value) + wrong.value.detail)
    assert [number for number, text in enumerate(shown) if name in text or KEY in text] == []
    assert files_with(Path(), KEY) == [] and files_with(Path(), name) == []
    assert ("revoke", "[REDACTED]", "revoke_not_writer") in audit()
    assert objects.verify_audit_chain()


def test_the_path_of_a_store_can_be_a_key_too(store) -> None:
    Path("file").write_bytes(b"")
    Path("in.txt").write_text(TEXT, encoding="utf-8")
    words = ("store", "put", "--file", "in.txt", "--writer", "a", "--recipient", "b")
    result = store(*words, file=f"file/{KEY}/ctx.db")
    assert error_of(result) == "store_unavailable" and KEY not in result[2]


def test_the_path_of_the_input_can_be_a_key_too(store) -> None:
    words = ("store", "put", "--writer", "a", "--recipient", "b", "--file")
    for path in (KEY, f"{KEY}/in.txt", "."):
        result = store(*words, path)
        assert error_of(result) == "unreadable_file" and KEY not in result[2]
    assert not Path("ctx.db").exists()


def test_a_withdrawal_reads_the_time_after_it_has_the_lock(store, monkeypatch) -> None:
    """While it waits, the time of the object can end."""
    digest, start = stored(store, TEXT, "a", "--ttl", "60"), time.time()
    connect = ContextStore._connect

    def late(self, **options):
        if options:  # The call that waits for the lock.
            monkeypatch.setattr("tokenpak.context.store.time.time", lambda: start + 90)
        return connect(self, **options)

    monkeypatch.setattr(ContextStore, "_connect", late)
    assert error_of(withdraw(store, digest)) == "already_ended"


def hook(run, *chunks: dict):
    Path("prompt.json").write_text(json.dumps({"task": "go", "chunks": chunks}), encoding="utf-8")
    return run("hook", "--recipient", "b", "--prompt-json", "prompt.json")


@pytest.mark.parametrize(
    "chunk",
    [
        {"kind": "b", "text": "\0".join(f"Use {KEY} here") + "\0"},
        {"kind": "b", "text": f"\0{KEY}\0"},
        {"kind": KEY, "text": "x"},
        {"kind": {"a": KEY}, "text": "x"},
        {"kind": "b", "text": ["x", KEY]},
    ],
    ids=["UTF-16", "zero bytes", "kind", "object as kind", "list as text"],
)
def test_the_hook_stores_no_chunk_if_one_holds_a_key(store, chunk) -> None:
    result = hook(store, {"kind": "a", "text": TEXT}, chunk)
    assert error_of(result) == "credential_check" and KEY not in result[2]
    assert not text_is_there()


@pytest.mark.parametrize("chunk", [{"text": "a\ud800"}, {"kind": "\ud800", "text": "x"}])
def test_the_hook_refuses_a_text_that_is_no_unicode(store, chunk) -> None:
    assert error_of(hook(store, {"kind": "a", "text": TEXT}, chunk)) == "invalid_text"
    assert not Path("ctx.db").exists()


@pytest.mark.parametrize("name", ["task", "static_prefix"])
def test_the_hook_reads_its_other_texts_before_it_stores(store, name) -> None:
    prompt = {"task": "go", "chunks": [{"kind": "a", "text": TEXT}], name: "a\ud800"}
    Path("prompt.json").write_text(json.dumps(prompt), encoding="utf-8")
    result = store("hook", "--recipient", "b", "--prompt-json", "prompt.json")
    assert error_of(result) == "invalid_text" and not Path("ctx.db").exists()


def test_the_hook_checks_only_what_it_stores(store) -> None:
    code, out, _ = hook(store, {"kind": "a", "text": TEXT, "note": KEY}, {"text": "y"})
    assert code == 0 and KEY not in out and text_is_there()
    assert files_with(Path(), KEY) == ["prompt.json"]


def test_a_text_of_two_writers_stays_until_both_withdraw(store) -> None:
    digest = stored(store)
    assert stored(store, writer="c") == digest
    code, out, _ = withdraw(store, digest)
    assert code == 0 and "The same text stays in the store" in out and text_is_there()
    assert store("store", "resolve", "--sha256", digest, "--recipient", "b")[0] == 0
    assert error_of(withdraw(store, digest)) == "already_ended"
    assert "removed" in withdraw(store, digest, "--writer", "c")[1] and not text_is_there()


def test_a_text_that_a_signed_handoff_shares_stays(store) -> None:
    digest = stored(store)
    options = {"writer": "a", "recipients": ["b"], "grant_id": "m"}
    ContextStore(Path("ctx.db")).put(TEXT.encode(), **options, claim_only=True)
    code, out, _ = withdraw(store, digest, "--writer", "a", "--json")
    assert (code, json.loads(out)["text"]) == (0, "kept") and text_is_there()


def test_an_object_only_of_a_signed_handoff_is_not_touched(store) -> None:
    options = {"writer": "a", "recipients": ["b"], "grant_id": "m", "claim_only": True}
    entry = ContextStore(Path("ctx.db")).put(TEXT.encode(), **options)
    assert error_of(withdraw(store, entry.sha256)) == "not_resolvable" and text_is_there()


def test_a_reader_delays_the_removal_and_the_answer_says_so(store) -> None:
    digest = stored(store)
    with closing(sqlite3.connect("ctx.db", isolation_level=None)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM ctx_objects").fetchone() == (1,)
        code, out, _ = withdraw(store, digest)
        assert code == 0 and "Another program reads the store now." in out and text_is_there()
    assert error_of(withdraw(store, digest)) == "already_ended"
    assert not text_is_there()


def test_a_stored_view_is_withdrawn_with_its_scope(store) -> None:
    scope = {"workspace": "repo", "revision": "r", "session": "s", "recipient": "b"}
    Path("scope.json").write_text(json.dumps(scope), encoding="utf-8")
    Path("other.json").write_text(json.dumps({**scope, "session": "t"}), encoding="utf-8")
    Path("bad.json").write_text(json.dumps(sorted(scope)), encoding="utf-8")
    Path("source.txt").write_text(f"{TEXT}\n" * 3, encoding="utf-8")
    code, out, _ = store("view", "source.txt", "--scope", "scope.json")
    link = json.loads(out)["reference"]
    assert code == 0 and text_is_there()
    assert error_of(withdraw(store, link, "--scope", "other.json")) == "revoke_not_writer"
    for name in ("bad.json", "source.txt", "none.json"):
        assert error_of(withdraw(store, link, "--scope", name)) == "invalid_scope"
    assert text_is_there()
    assert withdraw(store, link, "--scope", "scope.json")[0] == 0
    assert not text_is_there()


def test_cli_context_eval_and_route_eval(tmp_path: Path, capsys) -> None:
    parser = build_parser()
    eval_file = tmp_path / "eval.json"
    items = []
    for i in range(12):
        lbl = "code_change" if i % 2 == 0 else "qa_verdict"
        items.append(
            {
                "item_id": f"i{i}",
                "cluster": f"c{i % 6}",
                "handoff_type": "H1",
                "top": lbl,
                "probs": {lbl: 0.8, "ops_action": 0.2},
                "tokens": 1000,
            }
        )
    cand = [dict(row, tokens=300) for row in items]
    eval_file.write_text(
        json.dumps({"reference": items, "repeat": items, "candidates": {"hybrid": cand}}),
        encoding="utf-8",
    )

    eval_args = parser.parse_args(
        [
            "context",
            "eval",
            "--input",
            str(eval_file),
            "--draws",
            "200",
            "--max-cost-ratio",
            "0.5",
            "--json",
        ]
    )
    assert eval_args.func(eval_args) == 0
    ev = json.loads(capsys.readouterr().out)
    assert ev["arms"]["hybrid"]["verdicts"]["pareto_pass"] is True

    route_file = tmp_path / "route.json"
    dev_f = [[2.0, -2.0], [-2.0, 2.0]] * 10
    dev_l = [False, True] * 10
    dev_p = [True, False] * 10
    route_file.write_text(
        json.dumps(
            {
                "dev": {"features": dev_f, "local_correct": dev_l, "peer_correct": dev_p},
                "test": {
                    "features": [[2.0, -2.0], [-2.0, 2.0]],
                    "local_correct": [False, True],
                    "peer_correct": [True, False],
                },
            }
        ),
        encoding="utf-8",
    )
    r_args = parser.parse_args(
        ["context", "route-eval", "--input", str(route_file), "--max-ratio", "1.0", "--json"]
    )
    assert r_args.func(r_args) == 0
    ro = json.loads(capsys.readouterr().out)
    assert ro["routed_accuracy"] == 100.0


def test_cli_context_hook(tmp_path: Path, capsys) -> None:
    parser = build_parser()
    store_db = tmp_path / "hook_ctx.db"
    prompt_file = tmp_path / "handoff.json"
    prompt_file.write_text(
        json.dumps(
            {
                "static_prefix": "You are a coding assistant.",
                "task": "Fix the failing unit test.",
                "chunks": [
                    {"kind": "diff", "text": "x" * 2000},
                    {"kind": "logs", "text": "y" * 2000},
                ],
            }
        ),
        encoding="utf-8",
    )
    h_args = parser.parse_args(
        [
            "context",
            "hook",
            "--store",
            str(store_db),
            "--recipient",
            "agent-1",
            "--prompt-json",
            str(prompt_file),
            "--json",
        ]
    )
    assert h_args.func(h_args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["chunks_stored"] == 2
    assert out["bytes_saved"] > 3000
    assert "You are a coding assistant." in out["prompt"]
    assert "ctx://" in out["prompt"]


def test_cli_context_store_without_an_action_shows_status(capsys) -> None:
    # `tokenpak ica ctx` with no action showed the toolkit status and exited 0.
    parser = build_parser()
    args = parser.parse_args(["context", "store"])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert out.startswith("TokenPak Context Toolkit (codec v0.1)")
    assert "blocked" not in out

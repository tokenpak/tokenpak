# SPDX-License-Identifier: Apache-2.0
"""Pairs of an estimate and a provider count: what a row holds, and that nothing else changes.

The requests go through a real proxy to a server on loopback. This tests the record. It says
nothing about how good the estimates are for real use.
"""

from __future__ import annotations

import http.client
import json
import sqlite3
import time
from contextlib import closing

import pytest

from scripts.eval import guard_cases, guard_pairs
from tests.proxy.spend_guard import test_tool_loop_trace as trace
from tests.proxy.spend_guard.test_reroute_limit_precedence import _isolated  # noqa: F401
from tests.proxy.spend_guard.test_tool_loop_trace import provider  # noqa: F401
from tests.proxy.test_upstream_attempt_records import (
    ROUTES,
    loopback_only,  # noqa: F401
    proxy,  # noqa: F401
)
from tokenpak.cli.commands.config import run_set
from tokenpak.config.check import check_settings
from tokenpak.core import config_loader
from tokenpak.proxy import _estimate_pairs as pairs
from tokenpak.proxy.tokenpak_guard import estimator, orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.policy import TokenPakGuardConfig

SESSION = "synthetic-session-name"
MODEL, OTHER = "gpt-5.3-codex", "gpt-4o"
WORDS = "Look at C:/work/billing_ledger.py please. " * 200


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    usage_anchor.reset_for_testing()
    monkeypatch.delenv("TOKENPAK_ESTIMATE_PAIRS", raising=False)
    monkeypatch.setattr(pairs, "_skipped", 0)
    monkeypatch.setattr(pairs, "_mixed", {}, raising=False)
    yield
    assert pairs.flush()
    usage_anchor.reset_for_testing()


def say(text, role="user"):
    kind = "output_text" if role == "assistant" else "input_text"
    return {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}


def secret_reasoning(chars):
    return {"type": "reasoning", "summary": [], "encrypted_content": "E" * chars}


def rows(folder):
    path = folder / pairs.FILE
    return guard_pairs.read(path) if path.exists() else []


@pytest.fixture
def ask(proxy, provider, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(proxy.router, "_detect_provider_from_host", lambda _host: "openai")

    def send(history, *, counted=26_000, cached=0, model=MODEL, stream=False, mode="success"):
        details = {"cached_tokens": cached}
        usage = {"input_tokens": counted, "output_tokens": 5, "total_tokens": counted + 5}
        monkeypatch.setattr(trace, "USAGE", {**usage, "input_tokens_details": details})
        provider.mode = mode
        body = {"model": model, "max_output_tokens": 128, "input": history, "stream": stream}
        connection = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=20)
        names = {"Content-Type": "application/json", "session-id": send.session}
        with closing(connection):
            raw = json.dumps(body).encode()
            connection.request("POST", trace.PATH, raw, {**names, **ROUTES[trace.PATH]})
            answer = connection.getresponse()
            try:
                got = answer.read()
            except http.client.IncompleteRead as cut:
                got = cut.partial
        assert proxy.shutdown.wait_for_drain(timeout=10)
        assert pairs.flush()
        return answer.status, got

    send.folder, send.session = tmp_path / "home", SESSION
    return send


@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [False, True])
def test_a_row_for_each_case_of_the_comparison(ask, monkeypatch, stream):
    monkeypatch.setenv("TOKENPAK_ESTIMATE_PAIRS", "1")
    start = [say(WORDS), say("Done. " * 50, "assistant")]
    longer = [*start, say("And now?"), say("Fine. " * 20, "assistant")]
    opaque = [*longer, secret_reasoning(4_000), say("Go on.")]
    compacted = [{"type": "compaction", "encrypted_content": "C" * 40}, say("Short.")]

    def step(history, **more):
        assert ask(history, stream=stream, **more)[0] == 200
        return rows(ask.folder)[-1]

    first = step(start, counted=2_000)
    assert (first["history"], first["cache"], first["anchored"]) == ("first", "cold", None)
    warm = step(longer, counted=2_100, cached=1_900)
    assert (warm["history"], warm["cache"], warm["provider_cached"]) == ("continued", "warm", 1_900)
    assert (warm["counted_before"], warm["provider_input"]) == (2_000, 2_100)
    assert warm["counted_before"] < warm["anchored"] < 2_100
    new = step(opaque, counted=2_200, cached=2_000)
    assert (new["opaque"], new["new_opaque"], new["shape"]) == (1_000, 1_000, "text")
    old = step([*opaque, say("Yes.", "assistant"), say("More.")], counted=2_300, cached=2_100)
    assert (old["opaque"], old["new_opaque"]) == (1_000, 0)
    missed = step([*opaque, say("Yes.", "assistant"), say("More."), say("x")], counted=2_301)
    assert missed["cache"] == "missed"
    monkeypatch.setattr(pairs, "_CACHE_SECONDS", 0)
    late = [*opaque, say("Yes.", "assistant"), say("More."), say("x"), say("y")]
    assert step(late, counted=2_302)["cache"] == "expired"
    edited = step([*start, say("Another question.")], counted=2_050)
    assert (edited["history"], edited["rewritten_prefix"]) == ("branched", True)
    assert edited["compaction"] == ""  # Not smaller by half.
    small = step([say("Summary of the work.")], counted=30)
    assert (small["history"], small["compaction"]) == ("unmatched", "likely")
    marked = step(compacted, counted=40)
    assert (marked["compaction"], marked["rewritten_prefix"]) == ("marked", True)
    change = step([*late, say("z")], counted=2_400, model=OTHER)
    assert (change["history"], change["model_change"], change["model"]) == (
        "model_change",
        True,
        OTHER,
    )
    none = step(start, counted=2_000, mode="success, no usage")
    assert (none["missing_usage"], none["provider_input"], none["cache"]) == (True, None, "unknown")
    assert none["estimate"] > 0
    for row in rows(ask.folder):
        assert row["estimator"] == estimator.ESTIMATOR_VERSION
        assert (row["route"], row["target"], row["sent_as_measured"]) == (
            "openai_responses",
            "loopback",
            True,
        )
        names = ("visible", "opaque", "tools", "tool_history", "files", "allowance")
        assert sum(row[name] for name in names) == row["standalone"]
        assert (row["output_allowance"], row["skipped_before"]) == (128, 0)
    raw = (ask.folder / pairs.FILE).read_bytes()
    for text in ("billing", "C:/work", "Summary", "Another", SESSION, "EEEE", "CCCC"):
        assert text.encode() not in raw


@pytest.mark.needs_proxy
def test_the_estimate_is_the_one_that_the_guard_used(ask, monkeypatch):
    monkeypatch.setenv("TOKENPAK_ESTIMATE_PAIRS", "1")
    used, decide = [], orchestrator.decide

    def noted(risk, *args, **kwargs):
        used.append(risk.projected_input_tokens)
        return decide(risk, *args, **kwargs)

    monkeypatch.setattr(orchestrator, "decide", noted)
    ask([say(WORDS)], counted=9_000)
    ask([say(WORDS), say("ok", "assistant"), say("next")], counted=9_100, cached=9_000)
    assert [row["estimate"] for row in rows(ask.folder)] == [used[0], used[-1]]
    second = rows(ask.folder)[1]
    # Here the provider count decides: it is above the estimate of the request alone.
    assert second["estimate"] == second["anchored"] > second["standalone"]


@pytest.mark.needs_proxy
def test_an_approved_hold_has_the_estimate_of_its_hold(ask, monkeypatch):
    monkeypatch.setenv("TOKENPAK_ESTIMATE_PAIRS", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "3000")
    status, raw = ask([say(WORDS * 2)])
    assert (status, rows(ask.folder)) == (402, [])  # Not sent: no pair.
    assert ask([say(WORDS * 2), say("yes")], counted=5_000)[0] == 200
    (found,) = rows(ask.folder)
    assert found["estimate"] == json.loads(raw)["error"]["projected_input_tokens"]


@pytest.mark.needs_proxy
def test_an_interrupted_answer_has_no_count(ask, monkeypatch):
    monkeypatch.setenv("TOKENPAK_ESTIMATE_PAIRS", "1")
    ask([say(WORDS)], stream=True, mode="interrupted")
    assert all(row["missing_usage"] for row in rows(ask.folder))
    ask([say(WORDS)], mode="provider error")
    assert all(row["missing_usage"] for row in rows(ask.folder))


def fail(*_args, **_kwargs):
    raise RuntimeError("broken")


@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("state", ["on", "no measure", "no write", "no counts"])
def test_the_record_changes_no_decision_no_byte_and_no_answer(
    ask,
    provider,  # noqa: F811
    monkeypatch,
    state,
    stream,
):
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "3000")
    talk = [[say(WORDS[:4_000])], [say(WORDS[:4_000]), say("ok", "assistant"), say(WORDS * 2)]]

    def run():
        provider.got.clear()
        got = [ask(history, stream=stream, counted=1_100) for history in talk]
        answers = [(status, raw if status == 200 else None) for status, raw in got]
        return answers, [body for _, body in provider.got]

    off = run()
    assert [status for status, _ in off[0]] == [200, 402]
    assert not (ask.folder / pairs.FILE).exists()  # Off by default.
    monkeypatch.setenv("TOKENPAK_ESTIMATE_PAIRS", "1")
    if state == "no measure":
        monkeypatch.setattr(pairs, "_pair", fail)
    elif state == "no write":
        monkeypatch.setattr(pairs, "_write", fail)
    elif state == "no counts":
        monkeypatch.setattr(usage_anchor, "counts_of", fail)
    ask.session = "another-session"  # The first one has an open hold.
    assert run() == off
    assert len(rows(ask.folder)) == (1 if state == "on" else 0)


@pytest.mark.parametrize(
    ("setting", "variable", "expected"),
    [
        (None, None, False),
        ("true", None, True),
        ("false", None, False),
        ("true", "0", False),
        ("false", "1", True),
    ],
)
def test_one_setting_switches_the_record_on(tmp_path, monkeypatch, setting, variable, expected):
    path = tmp_path / "config.yaml"
    path.write_text(f"estimate_pairs: {{enabled: {setting}}}\n" if setting else "{}\n")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    monkeypatch.setattr(config_loader, "_config", None)
    if variable:
        monkeypatch.setenv("TOKENPAK_ESTIMATE_PAIRS", variable)
    assert pairs.is_enabled() is expected
    assert (pairs.before({}, None) is not None) is expected


def test_the_saved_setting_names_the_restart(tmp_path, monkeypatch, capsys):
    """The proxy reads the file once, so only a new start uses the setting."""
    monkeypatch.setenv("TOKENPAK_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setattr(config_loader, "_config", None)
    assert run_set("estimate_pairs.enabled", "true") == 0
    assert "Restart the proxy" in capsys.readouterr().out
    monkeypatch.setattr(config_loader, "_config", None)
    assert pairs.is_enabled()


def test_the_check_reports_a_name_that_the_proxy_does_not_read(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("estimate_pairs.enabled: true\n")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    monkeypatch.setattr(config_loader, "_config", None)
    assert not pairs.is_enabled()
    (problem,) = check_settings({"estimate_pairs.enabled": True})
    assert "no effect as one name" in str(problem)
    assert check_settings({"estimate_pairs": {"enabled": True}}) == []


def test_a_thread_that_does_not_start_is_no_error(monkeypatch):
    monkeypatch.setattr(pairs, "_worker", None)
    monkeypatch.setattr(pairs.threading, "Thread", fail)
    pairs.after(pairs._Before(SESSION, {}, None), **answer(b"{}", MODEL))
    assert pairs._jobs.empty() and pairs._waiting_bytes == 0


# -- One request, without a proxy --------------------------------------------------------


def answer(body, model, by="openai", usage=None, **observed):
    return {
        "body": body,
        "sent": body,
        "model": model,
        "provider": by,
        "target_url": "https://provider.invalid/v1/x",
        "usage": usage,
        "observed": observed,
        "started_at": time.time(),
    }


def measure(body, model, by="openai", usage=None, url=None, **observed):
    before = pairs._Before(SESSION, usage_anchor.counts_of(SESSION), None)
    given = answer(body, model, by, usage, **observed)
    return pairs._pair(pairs._Job(before, **{**given, "target_url": url or given["target_url"]}))


@pytest.mark.parametrize(
    ("route", "provider_name", "body", "usage", "total"),
    [
        (
            "anthropic_messages",
            "anthropic",
            {"messages": [{"role": "user", "content": "hello"}]},
            {"input_tokens": 3, "cache_read_input_tokens": 4, "cache_creation_input_tokens": 5},
            12,
        ),
        (
            "openai_chat",
            "openai",
            {"messages": [{"role": "user", "content": "hello"}]},
            {"prompt_tokens": 9},
            9,
        ),
        ("codex_responses", "openai-codex", {"input": "hello"}, {"input_tokens": 9}, 9),
        (
            "google_generate",
            "google",
            {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
            {"promptTokenCount": 9},
            9,
        ),
        (
            "google_chat",
            "google",
            {"messages": [{"role": "user", "content": "hello"}]},
            {"prompt_tokens": 9},
            9,
        ),
    ],
)
def test_each_route_has_its_name_and_its_whole_count(route, provider_name, body, usage, total):
    row = measure(json.dumps(body).encode(), "model-x", provider_name, usage)
    assert (row["route"], row["provider_input"], row["target"]) == (route, total, "other")


def test_a_body_that_is_no_conversation_has_no_row():
    assert measure(b'{"requests": []}', MODEL) is None
    assert measure(b"no json", MODEL) is None


def test_the_shape_names_the_largest_part():
    body = {
        "input": [say("hello"), secret_reasoning(40_000)],
        "tools": [{"type": "function", "name": "t"}],
    }
    assert measure(json.dumps(body).encode(), MODEL)["shape"] == "opaque"
    assert pairs._shape_class(text=4, tools=3, files=3) == "mixed"
    assert pairs._shape_class(text=0, tools=0) == "mixed"


@pytest.mark.parametrize(
    ("model", "stored"),
    [
        ("C:/work/billing_ledger.py", "other"),
        ("gpt-4o billing_ledger", "other"),
        ("gpt-4o/billing_ledger.py", "other"),
        ("gpt-4o\x1b", "other"),
        ("\ud800", "other"),
        ("", "other"),
        ("gpt-4o", "gpt-4o"),
        ("gpt-4o-2024-08-06", "gpt-4o"),
        ("models/gemini-2.5-pro", "gemini-2.5-pro"),
    ],
)
def test_only_the_name_of_a_known_model_is_stored(model, stored):
    row = measure(b'{"input": "hello"}', model)
    assert row["model"] == stored
    assert "billing" not in json.dumps(row)


@pytest.mark.parametrize(
    ("by", "url", "target"),
    [
        ("openai", "https://api.openai.com/v1/responses", "provider"),
        ("openai", "https://EU.api.openai.com.:443/v1/responses", "provider"),
        ("openai-codex", "https://chatgpt.com/backend-api/codex/responses", "provider"),
        ("anthropic", "https://api.anthropic.com/v1/messages", "provider"),
        ("google", "https://generativelanguage.googleapis.com/v1beta/x", "provider"),
        ("openai", "http://127.0.0.1:9/v1", "loopback"),
        ("openai", "http://127.0.0.2:9/v1", "loopback"),
        ("openai", "http://localhost:9/v1", "loopback"),
        ("openai", "http://LOCALHOST.:9/v1", "loopback"),
        ("openai", "http://[::1]:9/v1", "loopback"),
        ("openai", "http://[::ffff:127.0.0.3]:9/v1", "loopback"),
        ("openai", "https://gateway.example/api.openai.com/v1", "other"),
        ("openai", "https://api.openai.com.example/v1", "other"),
        ("openai", "https://notopenai.com/v1", "other"),
        ("openai", "http://192.168.1.5:9/v1", "other"),
        ("openai", "https://generativelanguage.googleapis.com/v1beta/openai", "other"),
        ("openai", "http://[broken/v1", "other"),
    ],
)
def test_only_the_official_address_of_the_provider_counts_as_it(by, url, target):
    body = b'{"messages": [{"role": "user", "content": "hello"}]}'
    assert measure(body, MODEL, by, url=url)["target"] == target


@pytest.mark.parametrize("observation", guard_cases.CODEX_OBSERVATIONS)
@pytest.mark.parametrize("new", [0.0, 1.0])
def test_the_live_observations_are_labelled_cases(observation, new):
    """The new encrypted items stay apart, because their real size is not known."""
    before, body = guard_cases.build_codex_observation_bodies(observation, new_opaque_fraction=new)
    usage = {"input_tokens": observation.previous_request_input}
    usage_anchor.record_completed(
        before, MODEL, SESSION, usage, provider="openai-codex", started_at=1.0
    )
    row = measure(body, MODEL, "openai-codex")
    assert row["standalone"] == observation.projected_input
    assert row["counted_before"] == observation.previous_request_input
    assert row["opaque"] == observation.opaque_chars // 4
    assert row["new_opaque"] == (row["opaque"] if new else 0)
    assert (row["estimate"] > 2 * row["counted_before"], row["history"]) == (True, "continued")


def test_what_does_not_fit_is_counted_and_not_kept(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    before = pairs._Before(SESSION, {}, (1, 1, 0, 0))
    body = b'{"input": "hello"}'
    monkeypatch.setattr(pairs, "_MOST_BYTES", len(body) - 1)
    pairs.after(before, **answer(body, MODEL))
    pairs.after(before, **answer(body, MODEL))
    monkeypatch.setattr(pairs, "_MOST_BYTES", 1_000)
    pairs.after(before, **answer(body, MODEL, by="custom"))  # No count to trust.
    pairs.after(before, **answer(body, MODEL))
    assert pairs.flush()
    assert [row["skipped_before"] for row in rows(tmp_path)] == [2]


OFFICIAL = "https://api.openai.com/v1/responses"


def test_a_count_of_another_server_is_in_no_later_evidence(monkeypatch, tmp_path):
    """The guard finds a count by session and model, also when another server gave it."""
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_ESTIMATE_PAIRS", "1")
    first = json.dumps({"input": [say("hello")]}).encode()
    later = json.dumps({"input": [say("hello"), say("hi", "assistant"), say("next")]}).encode()

    def send(body, url, model="gpt-4o", session=SESSION, counted=9_000):
        usage = {"input_tokens": counted}
        before = pairs._Before(session, usage_anchor.counts_of(session), None)
        sent = {**answer(body, model, usage=usage), "target_url": url}
        pairs.note_count(session, model, usage, "openai", url)
        usage_anchor.record_completed(
            body, model, session, usage, provider="openai", started_at=sent["started_at"]
        )
        pairs.after(before, **sent)
        assert pairs.flush()
        return rows(tmp_path)[-1]

    assert send(first, OFFICIAL, session="clean")["target"] == "provider"
    for number, url in enumerate(("http://127.0.0.1:9/v1", "https://gateway.example/v1")):
        session = f"{SESSION}-{number}"
        assert send(first, url, session=session)["target"] == ("loopback", "other")[number]
        for _ in range(2):
            found = send(later, OFFICIAL, session=session, counted=30)
            assert found["target"] == "other"
        assert send(later, OFFICIAL, MODEL, session)["target"] == "provider"
    assert send(later, OFFICIAL, session="clean")["target"] == "provider"
    # A request without a session has no earlier count.
    send(first, "http://127.0.0.1:9/v1", session="")
    assert send(first, OFFICIAL, session="")["target"] == "provider"


@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [False, True])
def test_a_count_from_before_the_guard_was_on_is_noted(ask, monkeypatch, stream):
    """The guard keeps the counts of answers while it is off. Then there is no pair."""
    monkeypatch.setenv("TOKENPAK_ESTIMATE_PAIRS", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    assert ask([say("hello")], counted=9_000, stream=stream)[0] == 200
    assert rows(ask.folder) == []
    assert usage_anchor.counts_of(SESSION)
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setattr(pairs, "_target", lambda *_: "provider")
    assert ask([say("hello"), say("hi", "assistant"), say("next")], stream=stream)[0] == 200
    ask.session = "clean"
    assert ask([say("hello")], stream=stream)[0] == 200
    found = [(row["counted_before"], row["target"]) for row in rows(ask.folder)]
    assert found == [(9_000, "other"), (None, "provider")]


@pytest.mark.needs_proxy
def test_with_the_setting_off_nothing_is_noted_or_looked_at(ask, monkeypatch):
    looked = []
    monkeypatch.setattr(pairs, "_target", lambda *given: looked.append(given) or "other")
    monkeypatch.setattr(pairs, "after", lambda *given, **_: looked.append(given))
    assert ask([say("hello")])[0] == 200
    assert usage_anchor.counts_of(SESSION)
    assert (looked, pairs._mixed) == ([], {})
    assert not (ask.folder / pairs.FILE).exists()


def test_the_notes_are_bounded_and_no_error_leaves(monkeypatch):
    monkeypatch.setenv("TOKENPAK_ESTIMATE_PAIRS", "1")
    monkeypatch.setattr(pairs, "_MOST_MIXED", 2)
    for number in range(5):
        pairs.note_count(f"s{number}", MODEL, {"input_tokens": 1}, "openai", "http://127.0.0.1:9")
    assert len(pairs._mixed) == 2
    pairs.note_count(SESSION, MODEL, None, "openai", "http://127.0.0.1:9")  # No count is kept.
    monkeypatch.setattr(pairs, "_target", fail)
    pairs.note_count(SESSION, MODEL, {"input_tokens": 1}, "openai", "http://127.0.0.1:9")
    assert len(pairs._mixed) == 2


def test_old_rows_go(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    now = time.time()
    monkeypatch.setattr(pairs, "_KEEP_ROWS", 3)
    for age in (pairs._KEEP_SECONDS + 5, 60, 50, 40, 30):
        pairs._write({"estimator": 1, "age": age}, now - age)
    assert [row["age"] for row in rows(tmp_path)] == [50, 40, 30]


@pytest.mark.needs_proxy
def test_a_start_with_the_setting_off_removes_old_rows(tmp_path, request):
    home = tmp_path / "home"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TOKENPAK_HOME", str(home))
        for name in ("old", "new"):
            pairs._write({"estimator": 1, "name": name}, time.time())
        with closing(sqlite3.connect(home / pairs.FILE)) as conn, conn:
            too_old = time.time() - pairs._KEEP_SECONDS - 5
            conn.execute("UPDATE estimate_pairs SET ts = ? WHERE id = 1", (too_old,))
    request.getfixturevalue("proxy")
    assert not pairs.is_enabled()
    assert [row["name"] for row in rows(home)] == ["new"]


def test_a_start_makes_no_file_and_survives_a_damaged_one(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    pairs.forget_old()
    assert not (tmp_path / pairs.FILE).exists()
    (tmp_path / pairs.FILE).write_bytes(b"no database" * 200)
    pairs.forget_old()


def test_a_changed_estimate_needs_a_new_version():
    """If this fails, raise ``ESTIMATOR_VERSION`` and write the new numbers here."""
    tools = [{"type": "function", "name": "check", "parameters": {"type": "object"}}]
    call = {"type": "function_call", "call_id": "c", "name": "check", "arguments": "{}"}
    result = {"type": "function_call_output", "call_id": "c", "output": "r" * 400}
    image = {"type": "input_image", "file_id": "file-1"}
    first = [say("q" * 4_000), secret_reasoning(8_000)]
    then = [*first, call, result, {"role": "user", "content": [image]}]
    old, new = (json.dumps({"input": items, "tools": tools}).encode() for items in (first, then))
    usage_anchor.record_completed(
        old, MODEL, SESSION, {"input_tokens": 1_500}, provider="openai", started_at=1.0
    )
    row = measure(new, MODEL)
    names = ("estimate", "standalone", "anchored", "allowance", "opaque")
    assert (estimator.ESTIMATOR_VERSION, *(row[name] for name in names)) == (
        1,
        51_320,
        51_320,
        1_625,
        48_169,
        2_000,
    )


# -- The report --------------------------------------------------------------------------


def row(real=100_000, estimate=110_000, **more):
    return {
        "estimator": 1,
        "route": "codex_responses",
        "model": MODEL,
        "window": None,
        "target": "provider",
        "sent_as_measured": True,
        "provider_input": real,
        "missing_usage": real is None,
        "estimate": estimate,
        "standalone": estimate,
        "anchored": None,
        "output_allowance": 1_000,
        "estimate_allowance": 0,
        "estimate_encrypted": 0,
        "shape": "opaque",
        "history": "continued",
        "rewritten_prefix": False,
        "model_change": False,
        "compaction": "",
        "new_opaque": 0,
        "cache": "warm",
        "skipped_before": 0,
        **more,
    }


def text(*found):
    return guard_pairs.report(list(found), TokenPakGuardConfig())


def test_a_small_group_has_no_numbers():
    shown = text(*[row()] * 19)
    assert "| codex_responses | opaque | too few | — |" in shown and "+10" not in shown
    assert f"| codex_responses | {MODEL} | too few |" in shown
    assert "19" not in shown.split("### Live observations")[0]
    shown = text(*[row()] * 20)
    assert "+10 / +10 / +10; mean 10; too low 0 of 20 " in shown
    assert f"| codex_responses | {MODEL} | 20 |" in shown
    assert "| too few |" in shown  # No earlier count in any row.


def test_the_report_counts_the_crossings_of_the_present_limits():
    """A hold is at 500,000 and a hard stop at 1,000,000, with the output."""
    shown = text(
        *[row()] * 20,
        *[row(230_000, 500_000)] * 7,
        *[row(600_000, 480_000)] * 2,
        *[row(230_000, 1_100_000, estimate_encrypted=900_000)],
    )
    line = next(one for one in shown.split("Crossings")[-1].splitlines() if "| opaque |" in one)
    assert "| 30 | hold → send: 2; send → hold: 8 |" in line


def test_each_table_says_whose_sample_it_is_and_what_is_missing():
    shown = text(*[row()] * 20)
    assert shown.count("### ") == shown.count("One user's sample.") - 1  # And one in the header.
    assert shown.count("PARTIAL") == 1  # The live observations.
    shown = text(*[row()] * 20, row(None), row(skipped_before=3))
    assert "PARTIAL: 1 without a complete provider count, 3 not measured." in shown
    assert shown.count("PARTIAL") == shown.count("### ") + 1


def test_a_small_incomplete_section_has_no_numbers():
    for found in ([row(None)] * 19, [*[row()] * 17, row(None), row(skipped_before=17)]):
        shown = text(*found).split("### Live observations")[0]
        assert shown.count("PARTIAL: some requests") == shown.count("### ") + 1
        assert not {"17", "18", "19"} & set(shown.replace(".", " ").split())


def test_rows_without_a_target_are_skipped_with_one_line():
    old = {name: value for name, value in row().items() if name != "target"}
    shown = text(*[old] * 20)
    assert shown.count("of an earlier version") == 1 and "No rows." in shown
    shown = text(*[old] * 20, *[row()] * 20)
    assert shown.count("of an earlier version") == 1 and "Pairs: 20." in shown
    assert "of an earlier version" not in text(*[row()] * 20)


MIXED = [row(target="loopback")] * 20 + [row(target="other")] * 20


def test_versions_and_test_data_stay_apart():
    shown = text(*[row()] * 20, *[row(estimator=2)] * 5, *MIXED)
    heads = [line for line in shown.splitlines() if line.startswith("## ")]
    assert heads == [
        "## Requests to a provider, estimator version 1",
        "## Requests to a provider, estimator version 2",
        "## Test data (loopback), estimator version 1",
        "## Other targets, not evidence, estimator version 1",
    ]
    assert "not evidence about real use" in shown.split(heads[2])[1].split(heads[3])[0]
    assert "gave these counts or earlier ones" in shown.split(heads[3])[1]
    assert "not evidence" not in shown.split(heads[2])[0]


def test_the_live_observations_are_in_no_error():
    shown = text()
    assert "No rows." in shown
    assert "| obs_1 | 497,358 | 233,006 | 2.1 | 1,042,088 |" in shown
    assert shown.count("| obs_") == 6


def test_the_script_only_reads(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["guard_pairs"])
    assert guard_pairs.main() == 1
    assert "estimate_pairs.enabled" in capsys.readouterr().err
    assert not (tmp_path / pairs.FILE).exists()
    pairs._write(row(), time.time())
    assert guard_pairs.main() == 0
    assert "| too few |" in capsys.readouterr().out
    with closing(sqlite3.connect(tmp_path / pairs.FILE)) as conn, conn:
        conn.execute("DROP TABLE estimate_pairs")
    assert guard_pairs.main() == 1

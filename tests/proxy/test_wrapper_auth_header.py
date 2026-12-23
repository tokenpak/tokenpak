# SPDX-License-Identifier: Apache-2.0
"""``X-TokenPak-Auth`` lets a client in and leaves ``Authorization`` to the provider."""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from tests.proxy._stored_files import read_files
from tokenpak.core import config_loader
from tokenpak.proxy import server as proxy_server
from tokenpak.proxy.proxy_auth import PROXY_AUTH_ENV_VAR, check_proxy_auth, hash_token
from tokenpak.proxy.spend_guard import pending
from tokenpak.sdk.wrappers import wrap_anthropic, wrap_openai

TOKEN = "proxy-token-for-tests"
PROVIDER = "Bearer provider-key"
REMOTE = "10.20.30.40"
OPENAI = "https://api.openai.com/v1/chat/completions"
CHAT = {"model": "gpt-5.5", "messages": [{"role": "user", "content": "hi"}]}


def decide(headers, env=None, client=REMOTE):
    return check_proxy_auth(
        client, headers, env={PROXY_AUTH_ENV_VAR: TOKEN} if env is None else env
    )


@pytest.mark.parametrize(
    "headers",
    [
        {"X-TokenPak-Auth": TOKEN},
        {"x-tokenpak-auth": f" {TOKEN} "},
        {"X-TokenPak-Auth": TOKEN, "Authorization": PROVIDER},
        {"X-TokenPak-Auth": TOKEN, "Authorization": ""},
        {"X-TokenPak-Auth": "wrong", "Authorization": f"Bearer {TOKEN}"},
        {"Authorization": f"bearer  {TOKEN}"},
    ],
)
def test_one_correct_header_is_enough(headers):
    decision = decide(headers)
    assert decision.allowed and decision.user_id_hash == hash_token(TOKEN)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-TokenPak-Auth": ""},
        {"X-TokenPak-Auth": "wrong"},
        {"X-TokenPak-Auth": TOKEN[:-1]},
        {"X-TokenPak-Auth": TOKEN + "x"},
        {"X-TokenPak-Auth": f"Bearer {TOKEN}"},
        {"X-TokenPak-Auth": "t\u00f6ken", "Authorization": "Bearer t\u00f6ken"},
        {"X-TokenPak-Auth": None},
        {"Authorization": TOKEN},
        {"Authorization": f"Basic {TOKEN}"},
        {"X-TokenPak-Auth-Token": TOKEN},
    ],
)
def test_everything_else_is_refused(headers):
    decision = decide(headers)
    assert (decision.allowed, decision.status_code, decision.user_id_hash) == (False, 401, None)


def test_the_header_opens_no_gate_that_is_closed():
    sent = {"X-TokenPak-Auth": TOKEN}
    assert decide(sent, env={}).status_code == 403
    assert decide({"X-TokenPak-Auth": ""}, env={PROXY_AUTH_ENV_VAR: " "}).status_code == 403
    only_local = {PROXY_AUTH_ENV_VAR: TOKEN, "TOKENPAK_PROXY_AUTH_REQUIRE_LOCALHOST": "1"}
    assert decide(sent, env=only_local).status_code == 403
    assert decide({"X-TokenPak-Auth": "wrong"}, client="127.0.0.1").mode == "localhost"


# ---------------------------------------------------------------------------
# Through the proxy
# ---------------------------------------------------------------------------


@pytest.fixture
def remote(recording_proxy, monkeypatch):
    """The proxy as a client on another computer sees it."""
    monkeypatch.setenv(PROXY_AUTH_ENV_VAR, TOKEN)
    monkeypatch.setattr(
        proxy_server, "_check_proxy_auth", lambda _ip, headers: check_proxy_auth(REMOTE, headers)
    )
    return recording_proxy


def sent_on(proxy) -> httpx.Headers:
    (request,) = proxy.received
    assert TOKEN not in f"{request.url} {request.headers.raw} {request.content!r}"
    assert not [name for name in request.headers if name.startswith(("x-tokenpak", "x-tpk"))]
    return request.headers


@pytest.mark.parametrize(
    ("url", "credential"),
    [
        (OPENAI, {"Authorization": PROVIDER}),
        ("https://api.openai.com/v1/responses", {"Authorization": PROVIDER}),
        ("https://api.anthropic.com/v1/messages", {"Authorization": PROVIDER}),
        ("https://api.anthropic.com/v1/messages", {"x-api-key": "provider-key"}),
        ("https://api.anthropic.com/v1/messages/batches", {"x-api-key": "provider-key"}),
        (
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-pro:generateContent",
            {"x-goog-api-key": "provider-key"},
        ),
    ],
)
def test_the_provider_gets_its_own_credential_and_no_proxy_token(remote, url, credential):
    answer = remote.send("POST", url, CHAT, {"X-TokenPak-Auth": TOKEN, **credential})
    assert answer.status == 200, answer.body
    headers = sent_on(remote)
    assert {name: headers[name] for name in credential} == credential


@pytest.mark.parametrize("again", [f"Bearer {TOKEN}", TOKEN, f" bearer {TOKEN} "])
def test_the_token_in_both_headers_stays_here(remote, again):
    sent = {"X-TokenPak-Auth": TOKEN, "Authorization": again, "x-api-key": "provider-key"}
    answer = remote.send("POST", "https://api.anthropic.com/v1/messages", CHAT, sent)
    assert answer.status == 200, answer.body
    headers = sent_on(remote)
    assert headers["x-api-key"] == "provider-key" and "authorization" not in headers


def test_the_bearer_token_works_as_before(remote):
    sent = {"Authorization": f"Bearer {TOKEN}", "x-api-key": "provider-key"}
    answer = remote.send("POST", "https://api.anthropic.com/v1/messages", CHAT, sent)
    assert answer.status == 200 and "authorization" not in sent_on(remote)


def raw(proxy, *lines: tuple[str, str]) -> int:
    """Send a request whose header lines can have the same name."""
    body = json.dumps(CHAT).encode()
    with closing(http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=30)) as client:
        client.putrequest("POST", "https://api.anthropic.com/v1/messages")
        lines = (*lines, ("Content-Type", "application/json"), ("Content-Length", str(len(body))))
        for name, value in lines:
            client.putheader(name, value)
        client.endheaders(body)
        return client.getresponse().status


@pytest.mark.parametrize("last", [f"Bearer {TOKEN}", f"bearer  {TOKEN}", f"Bearer Bearer {TOKEN}"])
@pytest.mark.parametrize("first", [PROVIDER, f"Bearer {TOKEN}"])
def test_no_line_of_two_takes_the_token_to_a_provider(remote, first, last):
    """The gate reads the first line, and the last one goes on."""
    lines = [("X-TokenPak-Auth", TOKEN), ("x-api-key", "provider-key")]
    assert raw(remote, *lines, ("Authorization", first), ("Authorization", last)) == 200
    assert "authorization" not in sent_on(remote)


def test_a_local_client_does_not_send_the_token_to_a_provider(recording_proxy, monkeypatch):
    monkeypatch.setenv(PROXY_AUTH_ENV_VAR, TOKEN)
    lines = [("Authorization", f"Bearer {TOKEN}"), ("x-api-key", "provider-key")]
    assert raw(recording_proxy, *lines) == 200
    assert "authorization" not in sent_on(recording_proxy)


@pytest.mark.parametrize("value", [f"Bearer x{TOKEN}", f"Bearer {TOKEN}x"])
def test_a_provider_key_like_the_token_goes_on(recording_proxy, monkeypatch, value):
    monkeypatch.setenv(PROXY_AUTH_ENV_VAR, TOKEN)
    assert raw(recording_proxy, ("Authorization", value)) == 200
    (request,) = recording_proxy.received
    assert request.headers["authorization"] == value


@pytest.mark.parametrize("sent", ["wrong", "", "t\u00f6ken"])
def test_a_wrong_token_gets_an_answer_and_reaches_no_provider(remote, sent):
    for name in ("X-TokenPak-Auth", "Authorization"):
        value = sent if name.startswith("X") else f"Bearer {sent}"
        answer = remote.send("POST", OPENAI, CHAT, {name: value})
        assert answer.status == 401, answer.body
    assert remote.received == []


def test_a_local_client_needs_no_token_and_its_header_stays_here(recording_proxy):
    sent = {"X-TokenPak-Auth": TOKEN, "Authorization": PROVIDER}
    assert recording_proxy.send("POST", OPENAI, CHAT, sent).status == 200
    assert sent_on(recording_proxy)["authorization"] == PROVIDER


class Client:
    """As much of an OpenAI or Anthropic client as the wrappers need."""

    def __init__(self, path: str, credential: dict[str, str]) -> None:
        self.path = path
        self.base_url = "https://provider.invalid"
        self._custom_headers: dict[str, str] = {}
        self.credential = credential
        self.chat = self.responses = self.messages = self
        self.completions = self

    def create(self, **body):
        return httpx.post(
            f"{self.base_url}{self.path}",
            json=body,
            headers={**self.credential, **self._custom_headers},
            timeout=20,
        )


@pytest.mark.parametrize(
    ("wrap", "path", "credential"),
    [
        (wrap_openai, "/chat/completions", {"Authorization": PROVIDER}),
        (wrap_anthropic, "/v1/messages", {"x-api-key": "provider-key"}),
    ],
)
def test_the_python_wrappers_reach_a_proxy_on_another_computer(remote, wrap, path, credential):
    proxy = f"http://127.0.0.1:{remote.port}"
    client = wrap(Client(path, credential), base_url=proxy, session_id="s1", auth_token=TOKEN)
    answer = client.completions.create(**CHAT)
    assert answer.status_code == 200, answer.text
    headers = sent_on(remote)
    assert {name: headers[name] for name in credential} == credential


# ---------------------------------------------------------------------------
# On disk
# ---------------------------------------------------------------------------


def stored(home: Path, text: str) -> list[str]:
    return [path.name for path, content in read_files(home).items() if text.encode() in content]


def test_no_file_holds_the_token_of_a_held_request(recording_proxy, tmp_path, monkeypatch):
    guard = {"enabled": True, "block_tokens": 1_000, "warn_tokens": 500}
    (tmp_path / "config.json").write_text(json.dumps({"spend_guard": guard}))
    monkeypatch.setattr(config_loader, "_config", None)
    long = {**CHAT, "messages": [{"role": "user", "content": "some words " * 20_000}]}
    sent = {"X-TokenPak-Auth": TOKEN, "X-TokenPak-Session": "held-1", "Authorization": PROVIDER}
    assert recording_proxy.send("POST", OPENAI, long, sent).status == 402
    assert stored(tmp_path, "held-1")
    assert stored(tmp_path, TOKEN) == []


def test_no_file_holds_the_token_of_a_failed_request(recording_proxy, tmp_path):
    def broken(_request):
        raise httpx.ReadError("broken")

    recording_proxy.answer = broken
    sent = {"X-TokenPak-Auth": TOKEN, "X-TokenPak-Session": "failed-1", "Authorization": PROVIDER}
    assert recording_proxy.send("POST", OPENAI, CHAT, sent).status >= 500
    assert list((tmp_path / "home" / "recovery").rglob("*.json"))
    assert stored(tmp_path, TOKEN) == []


OLD = {"X-TokenPak-Auth": TOKEN, "X-TPK-Key": TOKEN, "X-TokenPak-Agent": "a"}


def older_store(path: Path, headers: list[object], *, version: int = 1, size: int = 2) -> None:
    """A store of an older TokenPak with one held request for each item of *headers*."""
    store = pending.PendingStore(str(path))
    for number in range(len(headers)):
        assert store.store(
            session_id=f"s{number}",
            provider="openai",
            model="m",
            projected_tokens=1,
            projected_cost_usd=0.0,
            body=os.urandom(size),
            headers={"Content-Type": "application/json"},
            target_url=OPENAI,
            ttl_seconds=60,
        )
    pending.reset_schema_cache_for_testing()
    with closing(sqlite3.connect(path)) as conn:
        for number, value in enumerate(headers):
            conn.execute(
                "UPDATE pending_requests SET raw_request_headers=? WHERE session_id=?",
                (value if isinstance(value, str) else json.dumps(value), f"s{number}"),
            )
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()


def kept(path: Path) -> list[object]:
    """The headers after this TokenPak has opened the store."""
    pending.PendingStore(str(path)).get_by_session("s0")
    pending.reset_schema_cache_for_testing()
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("SELECT raw_request_headers FROM pending_requests ORDER BY rowid")
        return [json.loads(text) for (text,) in rows]


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize(("rows", "size"), [(1, 2), (1, 6_000), (20, 50_000), (50, 300)])
def test_an_older_store_loses_the_tokens_that_it_has(tmp_path, version, rows, size):
    path = tmp_path / "spend_guard.db"
    older_store(path, [OLD] * rows, version=version, size=size)
    assert stored(tmp_path, TOKEN)
    assert kept(path) == [{"X-TokenPak-Agent": "a"}] * rows
    assert stored(tmp_path, TOKEN) == []


def test_a_request_that_was_deleted_before_leaves_no_token(tmp_path):
    path = tmp_path / "spend_guard.db"
    older_store(path, [OLD] * 3, size=6_000)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA secure_delete = OFF")  # Some builds of SQLite have it on.
        conn.execute("DELETE FROM pending_requests")
        conn.commit()
    assert stored(tmp_path, TOKEN)
    assert kept(path) == [] and stored(tmp_path, TOKEN) == []


def test_headers_that_cannot_be_read_go(tmp_path):
    path = tmp_path / "spend_guard.db"
    cut = json.dumps(OLD)[:-1]
    older_store(path, [cut, [OLD], "[" * 100_000, "", "null", '"x"', OLD])
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "UPDATE pending_requests SET raw_request_headers=CAST(? AS TEXT) WHERE session_id='s3'",
            (b'{"X-TokenPak-Auth": "\xff' + TOKEN.encode() + b'"}',),
        )
        conn.commit()
    assert kept(path) == [{}] * 6 + [{"X-TokenPak-Agent": "a"}]
    assert stored(tmp_path, TOKEN) == []


def test_a_store_that_cannot_be_written_again_is_tried_at_the_next_start(tmp_path):
    path = tmp_path / "spend_guard.db"
    older_store(path, [OLD] * 20, size=6_000)
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        real = conn.execute

        class Full:
            """The disk has no room for the second copy."""

            in_transaction = property(lambda _self: conn.in_transaction)
            commit = conn.commit

            def execute(self, sql, *values):
                if sql == "VACUUM":
                    raise sqlite3.OperationalError("database or disk is full")
                return real(sql, *values)

        pending._ensure_schema(Full())
        assert real("PRAGMA user_version").fetchone() == (1,)
    assert kept(path) == [{"X-TokenPak-Agent": "a"}] * 20
    assert stored(tmp_path, TOKEN) == []


def test_a_reader_of_the_old_pages_does_not_end_the_work(tmp_path):
    path = tmp_path / "spend_guard.db"
    older_store(path, [OLD] * 20, size=50_000)
    with closing(sqlite3.connect(path, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM pending_requests").fetchone()
        assert kept(path) == [{"X-TokenPak-Agent": "a"}] * 20
        reader.execute("COMMIT")
    assert kept(path) == [{"X-TokenPak-Agent": "a"}] * 20
    assert stored(tmp_path, TOKEN) == []

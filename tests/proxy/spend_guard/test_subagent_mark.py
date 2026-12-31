# SPDX-License-Identifier: Apache-2.0
"""``requests.is_subagent`` says who sent a request, and the state of a session is the lead's.

A sub-agent of Claude Code or Codex has the session of its lead. So the last row of a session
can be that of a sub-agent, with another context, cache and time.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
from argparse import Namespace
from contextlib import closing
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional

import httpx
import pytest

from tests.proxy.spend_guard.test_reroute_limit_precedence import _isolated, _Rig  # noqa: F401
from tests.proxy.spend_guard.test_thread_holds import LEAD, SMALL, A, _Client
from tests.proxy.test_upstream_attempt_records import loopback_only  # noqa: F401
from tokenpak.cli.commands import dashboard, reroute, status
from tokenpak.companion.mcp import tools
from tokenpak.proxy import monitor
from tokenpak.proxy import reroute as engine
from tokenpak.proxy.forecast_endpoint import _build_session_economics_response
from tokenpak.sdk.client import TokenPakClient
from tokenpak.status import binding, worker
from tokenpak.telemetry.pricing import PricingCatalog

pytestmark = pytest.mark.needs_proxy

KINDS = ["codex_responses", "claude"]
CLAUDE = "claude-cli/2.1.139 (external, cli)"
CODEX_MARK = "x-openai-subagent"
Headers = list[tuple[str, str]]


class _Session:
    """A lead and a sub-agent behind the proxy. The provider reports the size that a test asks for."""

    def __init__(self, tmp_path: Path, kind: str, setenv: Callable[[str, str], None]) -> None:
        self.kind, self.path = kind, tmp_path / "monitor.db"
        self.size = self.cached = 0
        self.run = tmp_path / "run"
        session = self

        class _Provider(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["Content-Length"]))
                raw = json.dumps(session.answer()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args: Any) -> None:
                pass

        self.provider = ThreadingHTTPServer(("127.0.0.1", 0), _Provider)
        threading.Thread(target=self.provider.serve_forever, daemon=True).start()
        # The proxy reads these at its start.
        for name in ("ANTHROPIC", "OPENAI", "OPENAI_CHAT", "OPENAI_RESPONSES", "OPENAI_CODEX"):
            url = f"http://127.0.0.1:{self.provider.server_address[1]}"
            setenv(f"TOKENPAK_UPSTREAM_{name}", url)
        self.rig = _Rig(tmp_path)
        self.client = _Client(self.rig, kind)
        self.base = f"http://127.0.0.1:{self.rig.proxy.port}"
        setenv("TOKENPAK_PROXY_URL", self.base)
        setenv("TOKENPAK_PORT", str(self.rig.proxy.port))

    def close(self) -> None:
        self.client.http.close()
        self.rig.close()
        self.provider.shutdown()
        self.provider.server_close()

    def answer(self) -> dict[str, Any]:
        """What a provider says about an input of this size, with this part from the cache."""
        if self.kind == "claude":
            usage = {
                "input_tokens": self.size - self.cached - 1000,
                "cache_read_input_tokens": self.cached,
                "cache_creation_input_tokens": 1000,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 1000,
                    "ephemeral_1h_input_tokens": 0,
                },
                "output_tokens": 5,
            }
            content = [{"type": "text", "text": "ok"}]
            return {"type": "message", "role": "assistant", "content": content, "usage": usage}
        usage = {
            "input_tokens": self.size,
            "input_tokens_details": {"cached_tokens": self.cached},
            "output_tokens": 5,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": self.size + 5,
        }
        return {"id": "resp_1", "object": "response", "output": [], "usage": usage}

    def headers(self, agent: str) -> Headers:
        headers = self.client.headers(agent)
        if self.kind == "claude":
            return [*headers, ("User-Agent", CLAUDE)]
        return headers if agent == LEAD else [*headers, (CODEX_MARK, "collab_spawn")]

    def ask(
        self,
        agent: str,
        size: int,
        large: str = "",
        headers: Optional[Headers] = None,
        cached: Optional[int] = None,
    ) -> httpx.Response:
        self.size, self.cached = size, size - 1010 if cached is None else cached
        headers = self.headers(agent) if headers is None else headers
        # The path names the provider, because the address of the test does not show it.
        path = "/p/anthropic/v1/messages" if self.kind == "claude" else "/p/openai/v1/responses"
        return self.post(path, self.client.body(SMALL, large=large), headers)

    def post(self, path: str, body: dict[str, Any], headers: Headers) -> httpx.Response:
        key = ("X-Api-Key" if self.kind == "claude" else "Authorization", "sk-" + "test")
        if self.kind != "claude":
            key = (key[0], "Bearer " + key[1])
        response = httpx.post(self.base + path, json=body, headers=[key, *headers], timeout=30)
        assert self.rig.proxy.monitor.flush()
        return response

    def marks(self) -> list[Any]:
        with closing(sqlite3.connect(self.path)) as conn:
            return [row[0] for row in conn.execute("SELECT is_subagent FROM requests ORDER BY id")]

    def an_hour_passes(self) -> None:
        _age(self.path, 1)
        for file in self.run.glob("status/*.json"):
            saved = json.loads(file.read_text())
            for name in {"cache_observed_at", "generated_at", "updated_at"} & saved.keys():
                saved[name] -= 3600
            file.write_text(json.dumps(saved))


def _age(path: Path, hours: float) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        for number, at in conn.execute("SELECT id, timestamp FROM requests").fetchall():
            earlier = datetime.fromisoformat(at) - timedelta(hours=hours)
            conn.execute(
                "UPDATE requests SET timestamp = ? WHERE id = ?", (earlier.isoformat(), number)
            )


@pytest.fixture
def session(tmp_path, monkeypatch, loopback_only):  # noqa: F811
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "90")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    monkeypatch.setenv(binding.ENV, str(tmp_path / "run"))
    binding.write_session(LEAD)
    made: list[_Session] = []

    def make(kind: str) -> _Session:
        made.append(_Session(tmp_path, kind, monkeypatch.setenv))
        return made[-1]

    yield make
    for one in made:
        one.close()


# -- What each reader shows ---------------------------------------------------


def _economics(payload: dict[str, Any]) -> dict[str, Any]:
    state = payload["state"]
    numbers = ("context_tokens", "base_tokens", "context_growth_ewma", "burn_tokens_per_turn")
    return {
        **{name: state[name]["value"] for name in numbers},
        "an hour ago": state["idle_seconds"]["value"] > 3500,
        "cache": state["cache_state"],
        "slope": state["burn_slope"],
        "runway": payload["runway"],
    }


def _status(s: _Session) -> dict[str, Any]:
    return _economics(status._session_economics_json(s.base))


def _status_line(s: _Session) -> dict[str, Any]:
    assert worker.refresh(s.run, s.base, "proxy")
    saved = json.loads((s.run / "status" / f"{LEAD}.json").read_text())
    return _economics(saved["session_economics"])


def _dashboard(s: _Session) -> dict[str, Any]:
    return _economics(dashboard._collect_session_economics(s.rig.proxy.port))


def _companion_tool(s: _Session) -> dict[str, Any]:
    return _economics(json.loads(tools._handle_session_economics(None, {"session_id": LEAD})))


def _sdk(s: _Session) -> dict[str, Any]:
    with TokenPakClient(s.base) as client:
        return _economics(client.session_economics(session_id=LEAD))


def _decision(shown: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": shown["model"],
        "cache": shown["cache_state"],
        "history": shown["tokens"]["history"],
        "an hour ago": shown["seconds_since_last_turn"] > 3500,
    }


def _sdk_question(s: _Session) -> dict[str, Any]:
    with TokenPakClient(s.base) as client:
        return _decision(client.reroute("", session_id=LEAD))


def _command(run: Callable[[Namespace], int], s: _Session, **options: Any) -> dict[str, Any]:
    from contextlib import redirect_stdout
    from io import StringIO

    with redirect_stdout(StringIO()) as out:
        assert run(Namespace(json=True, db=str(s.path), **options)) == 0
    return json.loads(out.getvalue())


def _reroute_check(s: _Session) -> dict[str, Any]:
    return _decision(_command(reroute.cmd_reroute_check, s, session=LEAD))


def _reroute_status(s: _Session) -> dict[str, Any]:
    (found,) = _command(reroute.cmd_reroute_status, s, hours=24)["scan"]["sessions"]
    return found


READERS = {
    reader.__name__: reader
    for reader in (
        _status,
        _status_line,
        _dashboard,
        _companion_tool,
        _sdk,
        _sdk_question,
        _reroute_check,
        _reroute_status,
    )
}


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("kind", KINDS)
def test_a_reader_shows_the_main_conversation_also_after_a_sub_agent(session, kind, reader):
    s, read = session(kind), READERS[reader]
    s.ask(LEAD, 40_000, large="ledger")
    s.ask(LEAD, 60_000, large="ledger")
    s.an_hour_passes()
    before = read(s)
    sizes = {before.get(name) for name in ("context_tokens", "history", "latest_input_tokens")}
    assert max(size or 0 for size in sizes) > 20_000, before
    assert before.get("an hour ago", True)
    assert before.get("cache", before.get("cache_state")) == (
        "unknown" if kind != "claude" and "slope" in before else "expired"
    )
    for size in (5000, 7000):
        assert s.ask(A, size).status_code == 200
    assert read(s) == before
    # The next request of the lead counts at once.
    s.ask(LEAD, 61_000, large="ledger again")
    after = read(s)
    assert after != before and after.get("an hour ago") is not True


@pytest.mark.parametrize("kind", KINDS)
def test_the_totals_have_the_requests_of_all_agents(session, kind):
    s = session(kind)
    s.ask(LEAD, 60_000)
    with TokenPakClient(s.base) as client:
        alone = client.session_economics(session_id=LEAD)
        s.ask(A, 5000)
        both = client.session_economics(session_id=LEAD)
    assert both["session"]["turns_observed"] == 2
    assert both["recorded_usage"]["requests_total"] == 2
    for name in ("input_tokens", "output_tokens", "cache_read_tokens"):
        assert both["facts"][name]["value"] > alone["facts"][name]["value"]
    assert both["facts"]["cache_read_tokens"]["value"] == 58_990 + 3990


# -- What is stored -----------------------------------------------------------


def _claude(version: str, *more: tuple[str, str]) -> Headers:
    return [("X-Claude-Code-Session-Id", LEAD), ("User-Agent", version), *more]


def _codex(thread: Optional[str], *more: tuple[str, str]) -> Headers:
    return [("session-id", LEAD), *([("thread-id", thread)] if thread else []), *more]


AGENT = ("X-Claude-Code-Agent-Id", A)
SENT = {
    "claude": [
        (_claude(CLAUDE), 0),
        (_claude("claude-cli/2.2.0 (external, sdk-cli)"), 0),
        (_claude("claude-cli/10.0.1"), 0),
        (_claude(CLAUDE, AGENT), 1),
        (_claude("another-client/1.0", AGENT), 1),
        # This version does not mark its sub-agents, and the others say no version.
        (_claude("claude-cli/2.1.138 (external, cli)"), None),
        (_claude("claude-cli/1.99.999 (external, cli)"), None),
        (_claude("claude-cli/" + "9" * 5000 + ".1.1"), None),
        (_claude("claude-cli/3"), None),
        (_claude("another-client/9.9.9"), None),
        (_claude(CLAUDE, ("X-Claude-Code-Agent-Id", "")), None),
        ([("X-TokenPak-Session", LEAD)], None),
        ([], None),
    ],
    "codex_responses": [
        (_codex(LEAD), 0),
        (_codex(A, (CODEX_MARK, "collab_spawn")), 1),
        (_codex(LEAD, (CODEX_MARK, "review")), 1),
        (_codex(None, (CODEX_MARK, "review")), 1),
        # A kind of agent that nobody knows here, and a thread that is not the main one.
        (_codex(LEAD, (CODEX_MARK, "compact")), None),
        (_codex(LEAD, (CODEX_MARK, "")), None),
        (_codex(A), None),
        (_codex(None), None),
        (_codex("not a thread"), None),
        (_codex(LEAD, ("thread-id", A)), None),
        ([("thread-id", LEAD)], None),
        ([("X-TokenPak-Session", LEAD)], None),
    ],
}


@pytest.mark.parametrize("kind", KINDS)
def test_the_mark_comes_from_the_headers(session, kind):
    s = session(kind)
    for headers, _ in SENT[kind]:
        assert s.ask("", 5000, headers=headers).status_code == 200
    assert s.marks() == [mark for _, mark in SENT[kind]]


def test_the_row_of_a_batch_has_the_mark(session):
    s = session("claude")
    params = {"model": "claude-sonnet-4-5", "max_tokens": 16}
    params["messages"] = [{"role": "user", "content": SMALL}]
    batch = {"requests": [{"custom_id": "one", "params": params}]}
    for agent in (LEAD, A):
        response = s.post("/p/anthropic/v1/messages/batches", batch, s.headers(agent))
        assert response.status_code == 200, response.text[:300]
    assert s.marks() == [0, 1]


@pytest.mark.parametrize("kind", KINDS)
def test_only_the_mark_is_stored(session, kind):
    """No name of an agent, and nothing of the text, goes into the ledger."""
    s = session(kind)
    s.ask(A, 5000)
    with closing(sqlite3.connect(s.path)) as conn:
        conn.row_factory = sqlite3.Row
        (row,) = conn.execute("SELECT * FROM requests").fetchall()
    assert row["is_subagent"] == 1
    assert A not in map(str, tuple(row)) and SMALL not in str(tuple(row))


# -- Session Reroute ----------------------------------------------------------


def _state(response: httpx.Response) -> str:
    assert response.status_code == 200, response.text[:300]
    return response.headers["X-TokenPak-Reroute-Cache-State"]


@pytest.mark.parametrize("share", [0.2, 1, 2])
@pytest.mark.parametrize("kind", KINDS)
def test_a_sub_agent_does_not_hide_an_expired_cache(session, kind, share):
    s = session(kind)
    s.ask(LEAD, 20_000)
    s.an_hour_passes()
    assert s.ask(A, int(20_000 * share)).status_code == 200
    assert _state(s.ask(LEAD, 20_000, large="ledger")) == "expired"
    assert _state(s.ask(LEAD, 20_000, large="ledger")) == "warm"


@pytest.mark.parametrize("kind", KINDS)
def test_without_a_mark_the_latest_row_counts(session, kind):
    s = session(kind)
    unknown = [pair for pair in s.headers(LEAD) if pair[0] not in ("User-Agent", "thread-id")]
    s.ask(LEAD, 30_000, headers=unknown)
    s.an_hour_passes()
    assert _state(s.ask(LEAD, 30_000, large="ledger", headers=unknown)) == "expired"
    s.an_hour_passes()
    s.ask(LEAD, 5000, headers=unknown)
    assert _state(s.ask(LEAD, 30_000, large="ledger", headers=unknown)) == "warm"
    assert s.marks() == [None] * 4


# -- Older ledgers, and sessions without a mark -------------------------------


def _ledger(path: Path, marks: Optional[list[Any]]) -> None:
    """Four requests of a session. Without *marks*, a ledger of an earlier version."""
    with pytest.MonkeyPatch.context() as patch:
        if marks is None:
            patch.setattr(monitor, "_REQUEST_MIGRATIONS", monitor._REQUEST_MIGRATIONS[:-1])
        monitor.Monitor(str(path))
    start = datetime.now() - timedelta(minutes=30)
    sizes = [40_000, 5000, 60_000, 7000]
    names = (
        "timestamp, model, session_id, status_code, input_tokens, output_tokens, estimated_cost, "
        "cache_read_tokens, cache_creation_tokens, ttl_attribution, cost_basis, "
        "provider_usage_source, provider_usage_provider, provider_input_tokens, "
        "provider_output_tokens, provider_cache_read_tokens, provider_cache_creation_tokens"
    )
    with closing(sqlite3.connect(path)) as conn, conn:
        for number, size in enumerate(sizes):
            at = (start + timedelta(minutes=number)).isoformat()
            model = "claude-sonnet-4-5" if number % 2 == 0 else "claude-haiku-4-5"
            own = (at, model, LEAD, 200, 10, 5, 0.01 * size, size - 1010, 1000, "5m")
            counts = ("provider_bill", "provider_usage_object", "anthropic", 10, 5, size - 1010)
            conn.execute(
                f"INSERT INTO requests ({names}) VALUES ({', '.join('?' * 17)})",
                (*own, *counts, 1000),
            )
        if marks is not None:
            conn.executemany(
                "UPDATE requests SET is_subagent = ? WHERE id = ?",
                [(mark, number) for number, mark in enumerate(marks, 1)],
            )


def _all_readers(path: Path) -> str:
    now = datetime.now().astimezone()
    shown = [
        _build_session_economics_response(LEAD, path, now=now).to_dict(),
        engine.scan_recent_reroute_opportunities(path),
    ]
    for model in ("", "claude-sonnet-4-5", "claude-haiku-4-5"):
        shown.append(
            engine._read_session_cache_context(path, LEAD, model=model, now_epoch=now.timestamp())
        )
    return json.dumps(shown, sort_keys=True, default=str)


@pytest.fixture
def one_clock(monkeypatch):
    """The readers of the cases below see the same moment."""

    class _Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 30, 12, 0, tzinfo=tz)

    monkeypatch.setattr(sys.modules[__name__], "datetime", _Fixed)
    monkeypatch.setattr(engine, "datetime", _Fixed)
    monkeypatch.setattr(engine.time, "time", lambda: _Fixed(2026, 12, 30, 12, 0).timestamp())


@pytest.mark.parametrize("marks", [[None] * 4, [1] * 4, [2, -1, None, "x"]])
def test_a_session_without_a_mark_or_with_sub_agents_alone_reads_as_before(
    tmp_path, one_clock, marks
):
    _ledger(tmp_path / "old.db", None)
    _ledger(tmp_path / "new.db", marks)
    expected = _all_readers(tmp_path / "old.db")
    assert json.loads(expected)[0]["state"]["context_tokens"]["value"] == 7000
    assert expected.replace("old.db", "new.db") == _all_readers(tmp_path / "new.db")


@pytest.mark.parametrize("known", [0, None])
def test_a_marked_row_does_not_count_beside_others(tmp_path, one_clock, known):
    _ledger(tmp_path / "monitor.db", [known, 1, known, 1])
    economics, scan, *contexts = json.loads(_all_readers(tmp_path / "monitor.db"))
    assert economics["state"]["context_tokens"]["value"] == 60_000
    assert economics["facts"]["cost_usd"]["value"] == pytest.approx(0.01 * 112_000)
    assert scan["sessions"][0]["model"] == "claude-sonnet-4-5" and scan["sessions"][0]["turns"] == 2
    # The lead did not use the third model, so it has no cache there.
    assert [found[0] for found in contexts] == ["expired", "expired", "cold"]
    assert {found[3] for found in contexts} == {"claude-sonnet-4-5"}


@pytest.mark.parametrize("lead", [0, None])
def test_the_scan_leaves_out_a_main_conversation_before_its_window(tmp_path, lead):
    """The sub-agent then does not stand in for it. Without a main conversation, it counts."""
    path = tmp_path / "monitor.db"
    _ledger(path, [lead, 1, lead, 1])
    with closing(sqlite3.connect(path)) as conn, conn:
        earlier = (datetime.now() - timedelta(hours=2)).isoformat()
        conn.execute("UPDATE requests SET timestamp = ? WHERE is_subagent IS NOT 1", (earlier,))
        conn.execute(
            "INSERT INTO requests (timestamp, model, session_id, status_code, input_tokens, "
            "is_subagent) VALUES (?, 'claude-haiku-4-5', 'agents only', 200, 5000, 1)",
            (datetime.now().isoformat(),),
        )

    def sizes(hours: int) -> dict[str, int]:
        found = engine.scan_recent_reroute_opportunities(path, hours=hours)
        assert found["sessions_scanned"] == len(found["sessions"])
        return {one["session_id"]: one["latest_input_tokens"] for one in found["sessions"]}

    assert sizes(1) == {"agents only": 5000}
    assert sizes(3) == {LEAD: 10, "agents only": 5000}


def test_caps_on_the_spend_count_all_agents(tmp_path, one_clock):
    """The lead spent 1,000 dollars and its sub-agents 120. The limits for one request differ."""
    from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

    _ledger(tmp_path / "monitor.db", [0, 1, 0, 1])
    now = datetime.now().astimezone()

    def runway(**limits: Any) -> tuple[Any, ...]:
        config = SpendGuardConfig(
            rolling_caps_enabled=False, block_cost_usd=limits.pop("block_cost_usd", 0), **limits
        )
        shown = _build_session_economics_response(
            LEAD, tmp_path / "monitor.db", now=now, spend_guard_config=config
        ).runway
        return shown.turns, shown.binding_constraint.value

    assert runway(session_block_cost_usd=1_050) == (0, "budget")
    # The last request of the lead cost 600 dollars, that of the sub-agent 70.
    assert runway(block_cost_usd=500) == (0, "budget")


@pytest.mark.parametrize("own", [1, 2])
@pytest.mark.parametrize("limit", ["hard_block_cost_usd", "block_cost_usd"])
def test_a_sub_agent_does_not_change_the_limit_for_one_request(tmp_path, one_clock, limit, own):
    from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

    path = tmp_path / "monitor.db"
    _ledger(path, [0, 1, 0, 1])
    config = SpendGuardConfig(rolling_caps_enabled=False, **{"block_cost_usd": 0, limit: 300})

    def shown() -> tuple[Any, ...]:
        now = datetime.now().astimezone()
        found = _build_session_economics_response(LEAD, path, now=now, spend_guard_config=config)
        return found.runway.turns, found.runway.guard_state.value

    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM requests WHERE id = 1 AND ? = 1", (own,))
    beside = shown()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM requests WHERE is_subagent = 1")
    assert beside == shown()
    held = "hard_stop" if limit.startswith("hard") else "soft_block"
    assert beside[1] == ("unknown" if own == 1 else held)


def test_one_request_of_the_main_conversation_hides_no_reached_cap(tmp_path, one_clock):
    from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

    path = tmp_path / "monitor.db"
    _ledger(path, [0, 1, 0, 1])
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM requests WHERE id > 2")
        conn.execute("UPDATE requests SET estimated_cost = 0.6")

    def shown(session: float) -> tuple[Any, ...]:
        config = SpendGuardConfig(
            rolling_caps_enabled=False, block_cost_usd=0.8, session_block_cost_usd=session
        )
        now = datetime.now().astimezone()
        found = _build_session_economics_response(LEAD, path, now=now, spend_guard_config=config)
        return found.runway.turns, found.runway.guard_state.value

    assert shown(1.0) == (0, "soft_block")
    assert shown(9.0) == (None, "unknown")

    # The last answer of the main conversation stopped before the provider gave its counts.
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "UPDATE requests SET provider_usage_source = NULL, provider_input_tokens = NULL, "
            "provider_output_tokens = NULL, provider_cache_read_tokens = NULL, "
            "provider_cache_creation_tokens = NULL WHERE is_subagent = 0"
        )
    assert shown(1.0) == (0, "soft_block")
    assert shown(9.0) == (None, "unknown")


def test_a_sub_agent_without_a_price_hides_only_the_totals(tmp_path, one_clock, monkeypatch):
    """The dollar limit for one request still counts for the main conversation."""
    from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

    prices = SimpleNamespace(version="1", updated="2026-12-29", get_model=str)
    monkeypatch.setattr(PricingCatalog, "load", lambda: prices)
    path = tmp_path / "monitor.db"
    _ledger(path, [0, 1, 0, 1])
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "UPDATE requests SET cost_basis = 'provider_usage_rate_estimate', "
            "pricing_source = CASE is_subagent WHEN 1 THEN 'inferred' ELSE 'seed' END"
        )

    def shown(**limits: Any) -> tuple[Any, ...]:
        config = SpendGuardConfig(rolling_caps_enabled=False, **{"block_cost_usd": 0, **limits})
        now = datetime.now().astimezone()
        found = _build_session_economics_response(LEAD, path, now=now, spend_guard_config=config)
        runway = found.runway.turns, found.runway.guard_state.value
        return runway, found.state.burn_usd_per_turn.value, found.facts.cost_usd.value

    limits = {"hard_block_cost_usd": 500}, {"block_cost_usd": 500}, {"session_block_cost_usd": 900}
    both = [shown(**limit) for limit in limits]
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM requests WHERE is_subagent = 1")
    alone = [shown(**limit) for limit in limits]
    assert alone == [((0, state), 500, 1000) for state in ("hard_stop", "soft_block", "soft_block")]
    # The cap on the spend of the session needs the price of each request.
    assert both == [
        ((0, "hard_stop"), None, None),
        ((0, "soft_block"), None, None),
        ((None, "unknown"), None, None),
    ]


def test_an_older_ledger_gets_the_column_and_no_row_is_written_again(tmp_path):
    path = tmp_path / "monitor.db"
    _ledger(path, None)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 20000) "
            "INSERT INTO requests (timestamp, model, session_id) "
            "SELECT '2026-12-01T10:00:00', 'm', 's' || i FROM n"
        )
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        size = conn.execute("PRAGMA page_size").fetchone()[0]
    old = path.read_bytes()
    monitor.Monitor(str(path))
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert conn.execute("SELECT DISTINCT is_subagent FROM requests").fetchall() == [(None,)]
        assert conn.execute("SELECT COUNT(*) FROM requests").fetchone() == (20_004,)
    new = path.read_bytes()
    pages = range(0, max(len(old), len(new)), size)
    assert len(pages) > 200
    assert sum(old[at : at + size] != new[at : at + size] for at in pages) < 5


_START = """
import sys
from tokenpak.proxy import monitor
ledger = monitor.Monitor(sys.argv[1])
for number in range(20):
    ledger.log(sys.argv[2], 1, 1, 0.0, 1, 200, "/", session_id="s", is_subagent=number % 2)
assert ledger.stop(timeout=30) and not ledger.dropped_row_count()
"""


@pytest.mark.timeout(120)
def test_several_processes_can_start_at_once(tmp_path):
    path = tmp_path / "monitor.db"
    _ledger(path, None)
    started = [
        subprocess.Popen(
            [sys.executable, "-c", _START, str(path), f"p{number}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        for number in range(3)
    ]
    try:
        for process in started:
            output, _ = process.communicate(timeout=100)
            assert process.returncode == 0, output.decode(errors="replace")[-2000:]
    finally:
        for process in started:
            process.kill()
            process.wait()
    with closing(sqlite3.connect(path)) as conn:
        found = conn.execute(
            "SELECT model, SUM(is_subagent), COUNT(is_subagent) FROM requests "
            "WHERE session_id = 's' GROUP BY model ORDER BY model"
        ).fetchall()
    assert found == [("p0", 10, 20), ("p1", 10, 20), ("p2", 10, 20)]


def test_a_ledger_that_cannot_be_changed_still_reads(tmp_path, one_clock):
    path = tmp_path / "monitor.db"
    _ledger(path, None)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    expected = _all_readers(path)
    path.chmod(0o444)
    try:
        with pytest.raises(sqlite3.OperationalError):
            monitor.Monitor(str(path))
        assert _all_readers(path) == expected
    finally:
        path.chmod(0o644)

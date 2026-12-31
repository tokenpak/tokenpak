# SPDX-License-Identifier: Apache-2.0
"""Run the functions of TokenPak that store something, each with the text ``MARK``.

``test_policy_names_each_store.py`` starts this file with a new home, in a new process,
because some modules read the place of the home when they are imported. Nothing leaves this
computer: the provider is a function, and each other address is refused.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import shlex
import socket
import sys
from contextlib import redirect_stdout
from importlib.util import find_spec
from pathlib import Path

MARK = "where is my green umbrella"
MODEL = "claude-sonnet-4-6"
CONFIG = """\
spend_guard: {block_cost_usd: 0.2}
estimate_pairs: {enabled: true}
"""


def tokenpak(*words: str) -> str:
    from tokenpak._cli_core import build_parser

    args = build_parser().parse_args([*words])
    with redirect_stdout(io.StringIO()) as shown:
        assert not args.func(args), words
    return shown.getvalue()


def question(text: str = MARK, before: str = "") -> dict:
    turns = [{"role": "user", "content": f"Review the list: {MARK}."}]
    turns += [{"role": "assistant", "content": f"Done. {before}"}]
    turns += [{"role": "user", "content": f"Now a new task: {text}"}]
    return {"model": MODEL, "max_tokens": 64, "messages": turns}


def requests_and_a_transfer() -> None:
    """A request that is answered, one that fails, and one that is held and transferred."""
    import httpx

    from tokenpak.proxy import execution_ledger, monitor, server

    def provider(request: httpx.Request) -> httpx.Response:
        if b"fail" in request.read():
            raise httpx.ReadError("the line is dead")
        usage = {"input_tokens": 20, "output_tokens": 2}
        answer = {"type": "message", "role": "assistant", "model": MODEL, "usage": usage}
        return httpx.Response(200, json={**answer, "content": [{"type": "text", "text": MARK}]})

    proxy = server.ProxyServer(host="127.0.0.1", port=0)
    proxy._connection_pool._make_client = lambda: httpx.Client(
        transport=httpx.MockTransport(provider), trust_env=False
    )
    proxy.start(blocking=False)

    def send(body: dict, session: str = "one") -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=30)
        headers = {"x-api-key": "test", "X-Claude-Code-Session-Id": session}
        headers["Content-Type"] = "application/json"
        connection.request("POST", "/v1/messages", json.dumps(body), headers)
        answer = connection.getresponse()
        status, content = answer.status, json.loads(answer.read())
        connection.close()
        return status, content

    assert send(question())[0] == 200
    assert send(question(f"{MARK} fail"))[0] >= 500
    for session in ("open", "one"):  # The first one stays open.
        status, held = send(question(before="number " * 90_000), session)
        assert status == 402, (status, held)
    hold = ("reroute", "transfer", "--hold-id", held["error"]["pending_id"])
    shown = tokenpak(*hold, "--destination", "new-session")
    [line] = [line for line in shown.splitlines() if line.endswith(" --confirm")]
    tokenpak(*shlex.split(line, posix=os.name != "nt")[1:])
    prove_and_test(proxy.port)
    execution_ledger.begin_plan("plan", request_id="one")
    proxy.stop()
    monitor._stop_db_write_queue(timeout=10)


def prove_and_test(port: int) -> None:
    from tokenpak.cli.commands import test
    from tokenpak.prove.adapter import ArmConfig
    from tokenpak.prove.runner import run_proof
    from tokenpak.prove.scenario import Scenario, Turn

    arm = {"name": "one", "platform": "api", "provider": "anthropic", "model": MODEL}
    arm |= {"base_url": f"http://127.0.0.1:{port}", "api_key_env": "SOME_KEY"}
    run_proof(Scenario("one", turns=[Turn(1, "first", MARK)], matrix=[arm]), live=False)
    test._map_platform_to_adapter = lambda *_: [ArmConfig(**arm)]
    test._SCENARIOS["one"] = {"name": "one", "system": "", "turns": [("first", MARK)]}
    with redirect_stdout(io.StringIO()):
        test.run_test("api", "anthropic", MODEL, "one")


def the_companion(home: Path) -> None:
    from tokenpak import _paths
    from tokenpak.companion import _titles
    from tokenpak.companion.budget.tracker import BudgetTracker
    from tokenpak.companion.journal.store import JournalStore
    from tokenpak.companion.recall.store import RecallStore
    from tokenpak.proxy import app_endpoints

    companion = _paths.companion_write_dir()
    app_endpoints._record_handoff("one", f"{MARK}\nHANDOFF_MARKER: {MARK}")
    assert _titles.record_first_prompt_title("one", MARK, journal_dir=companion)
    BudgetTracker(companion / "budget.db").record(10, session_id="one")
    journal = JournalStore(companion / "journal.db")
    journal.start_session("one")
    journal.add_entry("one", "note", MARK)
    names = dict.fromkeys(("pak_id", "pak_type", "source_type", "authority", "content_hash"), "a")
    RecallStore.open().upsert_pak(**names, title=MARK, summary=MARK)


def the_other_stores(home: Path) -> None:
    from tokenpak import _paths
    from tokenpak.context.store import ContextStore
    from tokenpak.debug import capture
    from tokenpak.orchestration.handoff import HandoffManager
    from tokenpak.proxy import reroute
    from tokenpak.telemetry.error_logger import ErrorLogger
    from tokenpak.telemetry.pipeline import TelemetryPipeline
    from tokenpak.telemetry.storage import TelemetryDB

    reroute.persist_handoff_pak({"title": MARK}, MARK, reroute.load_reroute_config(), "one")
    HandoffManager().create_handoff("one", "two", what_was_done=MARK)
    ContextStore(home / "ctx_store.db").put(MARK.encode(), writer="one", recipients=["two"])
    if find_spec("pydantic"):  # the dispatch extra
        from tokenpak.orchestration.dispatch.ledger.db import RunLedger

        RunLedger()
    for mode in (capture.CaptureMode.ENCRYPTED, capture.CaptureMode.HASH_ONLY):
        capture.capture("one", question(), {}, mode=mode)
    ErrorLogger().log_error("one", ValueError(MARK))
    db = TelemetryDB(_paths.under("telemetry.db"))
    TelemetryPipeline(storage=db).process({"provider": "anthropic", "query": MARK, **question()})
    tokenpak("template", "add", "one", "--content", MARK)
    folder = home.parent / "project"
    folder.mkdir()
    (folder / "a.md").write_text(f"# One\n\n{MARK}\n" * 9, encoding="utf-8")
    tokenpak("index", str(folder))


def only_this_computer(connect):
    def checked(self, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1", "localhost"):
            raise OSError(f"no request may leave this computer: {address[0]}")
        return connect(self, address)

    return checked


if __name__ == "__main__":
    socket.socket.connect = only_this_computer(socket.socket.connect)
    home = Path(sys.argv[1])
    home.mkdir()
    (home / "config.yaml").write_text(CONFIG, encoding="utf-8")
    requests_and_a_transfer()
    the_companion(home)
    the_other_stores(home)

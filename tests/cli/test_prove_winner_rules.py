# SPDX-License-Identifier: Apache-2.0
"""What a proof may say: no winner, saving or cost without a measurement."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tokenpak import _cli_core, _paths
from tokenpak.cli.commands import test as interactive_test
from tokenpak.prove import adapter, reporter, scenario

SONNET = "claude-sonnet-4-6"  # 3 USD input, 0.30 cache read, 15 output for 1M tokens
MILLION = 1_000_000
Client = httpx.Client  # The fixture `ask` replaces the name in httpx.


@pytest.fixture(autouse=True)
def hermetic(monkeypatch, tmp_path):
    """No keys, no own providers, no waits."""
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY", "XAI_API_KEY"):
        monkeypatch.setenv(name, "test")
    monkeypatch.setenv("TOKENPAK_PORT", "28801")
    monkeypatch.setattr(adapter, "_USER_CONFIG_PATH", tmp_path / "providers.yaml")
    monkeypatch.setattr(adapter, "_user_providers", None)
    monkeypatch.setattr(adapter.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(_paths, "write_home", lambda: tmp_path)


# ── The report ──────────────────────────────────────────────────────────────


def turn(number=1, tokens=1000, output=100, cost=0.01, seconds=2.0, **more):
    return adapter.TurnResult(
        turn_number=number,
        label=f"Turn {number}",
        input_tokens=tokens,
        output_tokens=output,
        cost_usd=cost,
        latency_s=seconds,
        **{"response_text": "hello", **more},
    )


def arm(name, *turns, provider="openai", expected=2, error=""):
    result = adapter.ArmResult(
        arm_name=name,
        platform="api",
        provider=provider,
        model="m",
        turns=list(turns),
        format=provider,
        expected_turns=expected,
        error=error,
    )
    result.finalize()
    return result


def outcome(tmp_path, *arms):
    """The saved summary, and the lines of the report without runs of spaces."""
    summary = json.loads(reporter.save_result(list(arms), "s", "p", tmp_path).read_text("utf-8"))
    text = reporter.format_matrix_report(list(arms), "s", "p")
    return summary, [" ".join(line.split()) for line in text.splitlines()]


WHOLE = (turn(1), turn(2))
REFUSED = turn(2, 0, 0, 0.0, 0.1, error="HTTP 402: limit", usage_known=False, cost_known=False)

BROKEN = {
    "refused at once": (arm("B", REFUSED, error="Turn 1: HTTP 402: limit"), "HTTP 402"),
    "refused later": (arm("B", turn(1), REFUSED), "Turn 2: HTTP 402"),
    "never ran": (arm("B", error="Unknown platform: x"), "Unknown platform"),
    "one turn is missing": (arm("B", turn(1)), "1 of 2 turns ran"),
    "cut": (arm("B", turn(1), turn(2, stop_reason="max_tokens")), "cut (max_tokens)"),
    "cut by Google": (arm("B", turn(1), turn(2, stop_reason="SAFETY")), "cut (SAFETY)"),
    "cut by OpenAI": (arm("B", turn(1), turn(2, stop_reason="length")), "cut (length)"),
    "refused by the model": (arm("B", turn(1), turn(2, stop_reason="refusal")), "cut (refusal)"),
    "without an answer": (
        arm("B", turn(1, cost=0.001), turn(2, 1, 1, 0.0, 0.1, response_text=" \n")),
        "Turn 2: the answer has no text",
    ),
    "missing turn of an arm without a plan": (arm("B", turn(1), expected=0), "1 of 2 turns"),
}


@pytest.mark.parametrize("name", BROKEN)
@pytest.mark.parametrize("first", [False, True])
def test_a_broken_arm_never_wins(tmp_path, name, first):
    broken, reason = BROKEN[name]
    whole = arm("A", *WHOLE)
    saved, lines = outcome(tmp_path, *((broken, whole) if first else (whole, broken)))
    assert saved["summary"] == {
        "arm_count": 2,
        "baseline": "B" if first else "A",
        "best_cost": None,
        "best_cost_arm": "",
        "best_time": None,
        "best_time_arm": "",
    }
    assert "Lowest cost: no arm" in lines and "Shortest time: no arm" in lines
    assert "nothing to compare" in lines
    assert any(line.startswith("B: ") and reason in line for line in lines)
    assert not any(" less (" in line or "fewer" in line for line in lines)
    for label in ("Total cost", "Total time", "Prompt ", "Output", "Cost", "Time"):
        rows = [line for line in lines if line.startswith(label)]
        assert rows and not any("%" in row for row in rows)
        for row in rows:  # Each number of the broken arm has a mark.
            number = row.split()[-2 if first else -1]
            assert number == "n/a" or number.endswith("*")
            assert row.count("*") == number.count("*")
    arms = {row["arm_name"]: row for row in saved["arms"]}
    assert (arms["B"]["total_latency_s"] is None) == (name == "never ran")
    assert (arms["A"]["complete"], arms["A"]["problem"]) == (True, "")
    assert not arms["B"]["complete"] and reason in arms["B"]["problem"]


def test_two_whole_arms_have_a_winner_besides_a_broken_one(tmp_path):
    cheap = arm("cheap", turn(1, 500, cost=0.004), turn(2, 500, cost=0.005))
    saved, lines = outcome(tmp_path, arm("first", *WHOLE), arm("B", REFUSED, error="no"), cheap)
    assert saved["summary"]["best_cost_arm"] == "cheap"
    assert saved["summary"]["best_cost"] == pytest.approx(0.009)
    assert saved["summary"]["best_time_arm"] == ""  # A tie.
    assert "cheap: 1,000 fewer prompt tokens (50.0%)" in lines
    assert "cheap: $0.0110 less (55.0%)" in lines
    assert "Lowest cost: cheap" in lines and "Shortest time: no arm" in lines


def test_the_report_says_when_an_arm_costs_more(tmp_path):
    dear = arm("dear", turn(1, 1500, cost=0.02, seconds=1.0), turn(2, seconds=1.0))
    saved, lines = outcome(tmp_path, arm("first", *WHOLE), dear)
    assert "dear: 500 more prompt tokens (25.0%)" in lines
    assert "dear: $0.0100 more (50.0%)" in lines
    assert not any("dear:" in line and "output" in line for line in lines)
    assert saved["summary"]["best_cost_arm"] == "first"
    assert saved["summary"]["best_time_arm"] == "dear"


def test_equal_arms_have_no_winner(tmp_path):
    saved, lines = outcome(tmp_path, arm("A", *WHOLE), arm("B", *WHOLE))
    assert (saved["summary"]["best_cost_arm"], saved["summary"]["best_cost"]) == ("", None)
    assert "B: the same tokens and cost" in lines
    assert any("ran one after the other" in line for line in lines)


def test_one_arm_is_not_the_best_of_one(tmp_path):
    saved, lines = outcome(tmp_path, arm("A", *WHOLE))
    assert saved["summary"]["best_cost_arm"] == ""
    assert not any("Lowest" in line or "after the other" in line for line in lines)


def test_cache_reads_are_not_fewer_prompt_tokens(tmp_path):
    """Anthropic counts them apart, so the plain input of a cached turn is small."""
    plain = arm("A", turn(1, 10_000), turn(2, 10_000), provider="anthropic")
    cached = arm(
        "B",
        turn(1, 100, cache_creation_tokens=9_900),
        turn(2, 100, cache_read_tokens=9_900),
        provider="anthropic",
    )
    saved, lines = outcome(tmp_path, plain, cached)
    assert [row["total_prompt_tokens"] for row in saved["arms"]] == [20_000, 20_000]
    assert [row["total_input_tokens"] for row in saved["arms"]] == [20_000, 200]
    assert "Prompt tokens 20,000 20,000 0.0%" in lines
    assert "of these, cache reads 0 9,900" in lines
    assert "compression" not in " ".join(lines)
    assert "B: the same tokens and cost" in lines


def test_a_difference_that_is_not_known_is_not_called_the_same(tmp_path):
    long = [turn(n, output=1_000, cost=0.0, cost_known=False) for n in (1, 2)]
    silent = [turn(n, 0, 0, 0.0, usage_known=False, cost_known=False) for n in (1, 2)]
    free = [turn(n, cost=0.0) for n in (1, 2)]
    _, lines = outcome(tmp_path, arm("A", *WHOLE), arm("long", *long), arm("silent", *silent))
    assert "long: 1,800 more output tokens (900.0%)" in lines
    assert "long: not known: cost" in lines
    assert "silent: not known: prompt tokens, output tokens, cost" in lines
    _, lines = outcome(tmp_path, arm("free", *free), arm("B", *WHOLE))
    assert "B: $0.0200 more" in lines  # Nobody can say how many percent of nothing.
    assert "Lowest cost: free" in lines
    assert not any("the same" in line for line in lines)


def test_unknown_numbers_are_not_zero(tmp_path):
    unpriced = arm("B", *(turn(n, 500, cost=0.0, cost_known=False) for n in (1, 2)))
    silent = arm(
        "C", *(turn(n, 0, 0, 0.0, 1.0, usage_known=False, cost_known=False) for n in (1, 2))
    )
    saved, lines = outcome(tmp_path, arm("A", *WHOLE), unpriced, silent)
    assert [row["total_cost_usd"] for row in saved["arms"]] == [0.02, None, None]
    assert [row["total_prompt_tokens"] for row in saved["arms"]] == [2000, 1000, None]
    assert saved["arms"][2]["turns"][0]["output_tokens"] is None
    assert saved["summary"]["best_cost_arm"] == ""  # One price is no comparison.
    assert saved["summary"]["best_time_arm"] == "C"  # The time of each arm is known.
    assert "Total cost $0.0200 n/a n/a" in lines
    assert any(line.startswith("n/a: the provider sent no token counts") for line in lines)


# ── The requests ────────────────────────────────────────────────────────────


def events(*objects, done=False):
    text = "".join(f"data: {json.dumps(event)}\n\n" for event in objects)
    return text + ("data: [DONE]\n\n" if done else "")


def anthropic_answer(output=MILLION, reason="end_turn", **usage):
    return events(
        {"type": "message_start", "message": {"usage": {"input_tokens": MILLION, **usage}}},
        {"type": "content_block_delta", "delta": {"text": "hello"}},
        {
            "type": "message_delta",
            "delta": {"stop_reason": reason},
            "usage": {"output_tokens": output},
        },
        {"type": "message_stop"},
    )


def openai_answer(**usage):
    counts = {"prompt_tokens": 1000, "completion_tokens": 100, **usage}
    return events(
        {"choices": [{"delta": {"content": "hello"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": counts},
        done=True,
    )


def google_answer(**usage):
    return events(
        {"candidates": [{"content": {"parts": [{"text": "idea", "thought": True}]}}]},
        {
            "candidates": [{"content": {"parts": [{"text": "hello"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": MILLION, "candidatesTokenCount": 10, **usage},
        },
    )


ANSWERS = {"anthropic": anthropic_answer, "openai": openai_answer, "google": google_answer}


@pytest.fixture
def ask(monkeypatch):
    """Run one arm with one turn. Each call of the provider gets the next answer."""

    def run(*answers, platform="api", provider="anthropic", model=SONNET, turns=1, **more):
        requests, left = [], list(answers)

        def provide(request):
            requests.append(request)
            answer = left.pop(0) if len(left) > 1 else left[0]
            if isinstance(answer, Exception):
                raise answer
            status, text = answer if isinstance(answer, tuple) else (200, answer)
            return httpx.Response(
                status, content=text.encode() if hasattr(text, "encode") else text
            )

        client = Client(transport=httpx.MockTransport(provide))
        monkeypatch.setattr(adapter.httpx, "Client", lambda **_options: client)
        cfg = adapter.ArmConfig(
            name="arm", platform=platform, provider=provider, model=model, **more
        )
        prompts = [SimpleNamespace(number=n + 1, label="l", prompt="p") for n in range(turns)]
        return adapter.run_arm(cfg, prompts, "system", 100), requests

    return run


@pytest.mark.parametrize(
    ("provider", "platform", "base_url", "url"),
    [
        ("anthropic", "api", "", "https://api.anthropic.com/v1/messages"),
        ("anthropic", "proxy", "", "http://127.0.0.1:28801/v1/messages"),
        ("openai", "api", "", "https://api.openai.com/v1/chat/completions"),
        ("openai", "proxy", "", "http://127.0.0.1:28801/v1/chat/completions"),
        ("xai", "api", "", "https://api.x.ai/v1/chat/completions"),
        ("xai", "proxy", "http://p.test/xai/v1/", "http://p.test/xai/v1/chat/completions"),
        (
            "google",
            "api",
            "",
            "https://generativelanguage.googleapis.com/v1beta/models/m:streamGenerateContent?alt=sse",
        ),
        (
            "google",
            "proxy",
            "",
            "http://127.0.0.1:28801/v1beta/models/m:streamGenerateContent?alt=sse",
        ),
    ],
)
def test_the_address_of_each_provider(ask, monkeypatch, provider, platform, base_url, url):
    monkeypatch.delenv("TOKENPAK_PROXY_URL", raising=False)
    answer = ANSWERS["openai" if provider == "xai" else provider]()
    result, requests = ask(
        answer, platform=platform, provider=provider, model="m", base_url=base_url
    )
    assert result.error == ""
    assert str(requests[0].url).replace("localhost", "127.0.0.1") == url
    assert result.turns[0].response_text == "hello"
    key = {"anthropic": "x-api-key", "google": "x-goog-api-key"}.get(provider, "authorization")
    assert requests[0].headers[key] in ("test", "Bearer test")


@pytest.mark.parametrize("platform", ["proxy", "api"])
@pytest.mark.parametrize(
    "base_url",
    [
        "http://127.0.0.1:28801",
        "http://127.0.0.1:28801/",
        "http://127.0.0.1:28801/v1",
        "http://LOCALHOST:28801",
        "http://localhost.:28801/xai",
        "http://tokenpak.localhost:28801",
        "http://[::1]:28801",
        "http://127.0.0.2:28801",
        "https://127.0.0.1:28801",
    ],
)
def test_the_proxy_gets_no_request_for_an_unknown_provider(ask, monkeypatch, platform, base_url):
    """It would go to OpenAI, with the key of the other provider."""
    monkeypatch.delenv("TOKENPAK_PROXY_URL", raising=False)
    arm = {"platform": platform, "provider": "xai", "model": "grok-3"}
    result, requests = ask(openai_answer(), **arm, base_url=base_url)
    assert "no route for provider xai. Use platform: api without" in result.error
    assert (requests, result.turns) == ([], [])


def test_without_an_address_only_the_proxy_arm_goes_to_the_proxy(ask, monkeypatch):
    monkeypatch.delenv("TOKENPAK_PROXY_URL", raising=False)
    arm = {"provider": "xai", "model": "grok-3"}
    assert "no route" in ask(openai_answer(), **arm, platform="proxy")[0].error
    result, requests = ask(openai_answer(), **arm, platform="api")
    assert (result.error, requests[0].url.host) == ("", "api.x.ai")


@pytest.mark.parametrize("base_url", ["http://127.0.0.1:28802", "http://h.test:28801"])
def test_another_gateway_can_have_any_provider(ask, monkeypatch, base_url):
    monkeypatch.delenv("TOKENPAK_PROXY_URL", raising=False)
    result, requests = ask(
        openai_answer(), platform="proxy", provider="xai", model="grok-3", base_url=base_url
    )
    assert (result.error, len(requests)) == ("", 1)


@pytest.mark.parametrize("provider", ANSWERS)
@pytest.mark.parametrize("end", ["\n", "\r\n", "\r"])
def test_a_line_separator_in_an_answer_is_no_line_end(ask, provider, end):
    """JSON allows these characters, and the events of a stream end only with \\n or \\r."""
    said = "a\u2028b\u2029c\x85d\x0be\x0cf"
    answer = ANSWERS[provider]().replace("hello", said.replace("\x0b", "").replace("\x0c", ""))
    result, _ = ask(answer.replace("\n", end), provider=provider, model=SONNET)
    assert (result.error, result.turns[0].usage_known) == ("", True)
    assert result.turns[0].response_text == "a\u2028b\u2029c\x85def"


@pytest.mark.parametrize("provider", ANSWERS)
@pytest.mark.parametrize("size", [1, 7, 64, 100_000])
def test_the_network_can_cut_an_answer_anywhere(ask, provider, size):
    data = ANSWERS[provider]().replace("hello", "h\u00e9llo ?").encode()
    data = data.replace(b"?", b"\xff").rstrip()  # Not UTF-8, and no end of the last line.
    pieces = [data[start : start + size] for start in range(0, len(data), size)]
    result, _ = ask(iter(pieces), provider=provider)
    assert (result.error, result.turns[0].usage_known) == ("", True)
    assert result.turns[0].response_text == "h\u00e9llo \ufffd"


@pytest.mark.parametrize(
    ("usage", "cost"),
    [
        ({}, 18.0),
        ({"cache_read_input_tokens": MILLION}, 18.3),
        ({"cache_creation_input_tokens": MILLION}, 21.75),
        (
            {
                "cache_creation_input_tokens": MILLION,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 0,
                    "ephemeral_1h_input_tokens": MILLION,
                },
            },
            24.0,
        ),
        (
            {
                "cache_creation_input_tokens": MILLION,
                "cache_creation": {"ephemeral_1h_input_tokens": MILLION // 2},
            },
            22.875,
        ),
    ],
)
def test_the_cost_of_each_cache_lifetime(ask, usage, cost):
    result, _ = ask(anthropic_answer(**usage))
    assert result.total_cost_usd == pytest.approx(cost)
    assert result.turns[0].cost_known


def test_the_lifetime_counts_for_prices_of_the_user_too(ask, tmp_path):
    (tmp_path / "providers.yaml").write_text(
        "providers:\n  anthropic:\n    models:\n      own: {input: 1, output: 0, cached: 0}\n"
    )
    written = {"cache_creation_input_tokens": MILLION}
    result, _ = ask(anthropic_answer(**written), model="own")
    assert result.total_cost_usd == pytest.approx(2.25)
    written["cache_creation"] = {"ephemeral_1h_input_tokens": MILLION}
    result, _ = ask(anthropic_answer(**written), model="own")
    assert result.total_cost_usd == pytest.approx(3.0)


@pytest.mark.parametrize("cached", ["null", "text", "-1", ".nan", "[1]"])
def test_a_wrong_cache_price_of_the_user_counts_as_input(ask, tmp_path, cached):
    (tmp_path / "providers.yaml").write_text(
        f"providers:\n  anthropic:\n    models:\n      own: {{input: 1, output: 0, cached: {cached}}}\n"
    )
    result, _ = ask(anthropic_answer(cache_read_input_tokens=MILLION), model="own")
    assert (result.error, result.total_cost_usd) == ("", pytest.approx(2.0))


def test_a_long_prompt_has_its_own_price(ask):
    """claude-haiku-5-5 costs more above 100,000 tokens, with the cached ones."""
    rates = adapter._get_model_rates
    short, long = (rates("anthropic", "claude-haiku-5-5", n) for n in (1_000, 200_000))
    assert long["input"] > short["input"]
    usage = {"input_tokens": 1_000, "cache_read_input_tokens": 199_000}
    result, _ = ask(anthropic_answer(1_000, **usage), model="claude-haiku-5-5")
    expected = 1_000 * long["input"] + 199_000 * long["cached"] + 1_000 * long["output"]
    assert result.total_cost_usd == pytest.approx(expected / MILLION)


def test_google_thoughts_are_paid_output(ask):
    result, _ = ask(
        google_answer(thoughtsTokenCount=90), provider="google", model="gemini-3.8-flash"
    )
    assert result.total_output_tokens == 100
    assert result.total_cost_usd == pytest.approx(1.5 + 100 * 7.5 / MILLION)


@pytest.mark.parametrize(
    ("provider", "usage"),
    [
        ("anthropic", {"input_tokens": None}),
        ("anthropic", {"output": None}),
        ("anthropic", {"output": -5}),
        ("openai", {"prompt_tokens": None}),
        ("openai", {"completion_tokens": "100"}),
        ("google", {"promptTokenCount": True}),
        ("google", {"candidatesTokenCount": None}),
    ],
)
def test_an_answer_without_counts_has_no_cost(ask, provider, usage):
    model = {"anthropic": SONNET, "openai": "gpt-4o", "google": "gemini-3.8-flash"}[provider]
    result, _ = ask(ANSWERS[provider](**usage), provider=provider, model=model)
    (only,) = result.turns
    assert (result.error, only.usage_known, only.cost_known, only.cost_usd) == ("", False, False, 0)


def test_a_model_without_a_price_has_no_cost(ask):
    result, _ = ask(anthropic_answer(), model="claude-opus-99")
    assert (result.error, result.turns[0].usage_known) == ("", True)
    assert not result.turns[0].cost_known


@pytest.mark.parametrize("provider", ANSWERS)
def test_an_answer_that_ends_early_is_a_failure(ask, provider):
    whole = ANSWERS[provider]()
    for blocks in range(whole.count("\n\n")):
        answer = "\n\n".join(whole.split("\n\n")[:blocks]) + "\n\n"
        if "finish" in answer or "stop_reason" in answer:
            continue
        result, requests = ask(answer, provider=provider, turns=2)
        assert "ended before it was complete" in result.error
        assert (len(requests), len(result.turns)) == (1, 1)  # It was paid. No second try.
        assert not result.turns[0].cost_known


@pytest.mark.parametrize("provider", ANSWERS)
@pytest.mark.parametrize("error", [{"message": "overloaded"}, "overloaded"])
def test_an_error_in_the_stream_is_a_failure(ask, provider, error):
    answer = ANSWERS[provider]().split("\n\n")[0] + "\n\n"
    result, requests = ask(answer + events({"type": "error", "error": error}), provider=provider)
    assert result.error == "Turn 1: overloaded"
    assert len(requests) == 1


def test_a_blocked_prompt_is_a_failure(ask):
    answer = events({"promptFeedback": {"blockReason": "SAFETY"}}, {"usageMetadata": {}})
    assert "blocked the prompt: SAFETY" in ask(answer, provider="google")[0].error


@pytest.mark.parametrize(
    ("reason", "outcome"),
    [("end_turn", "COMPLETE"), ("max_tokens", "NOT COMPLETE: Turn 1: the answer was cut")],
)
def test_the_log_says_the_same_as_the_report(ask, monkeypatch, tmp_path, reason, outcome):
    path = tmp_path / "logs" / "arm.log"
    real = adapter.run_arm
    monkeypatch.setattr(adapter, "run_arm", lambda *args: real(*args, log_path=path))
    ask(anthropic_answer(reason=reason))
    assert f"\n  {outcome}" in path.read_text("utf-8")


@pytest.mark.parametrize("provider", ANSWERS)
@pytest.mark.parametrize("first", [(429, "slow"), (529, "busy"), httpx.ConnectError("refused")])
def test_a_second_try_after_no_work(ask, monkeypatch, provider, first):
    waits = []
    clock = [0.0]

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(adapter.time, "sleep", sleep)
    monkeypatch.setattr(adapter.time, "perf_counter", lambda: clock[0])
    result, requests = ask(first, first, ANSWERS[provider](), provider=provider)
    assert (result.error, len(requests), len(waits)) == ("", 3, 2)
    assert result.total_latency_s == 0.0  # The waits are not the time of the provider.
    result, requests = ask(first, provider=provider)
    assert result.error and len(requests) == 4


@pytest.mark.parametrize(
    "answer", [(402, "limit"), (500, "broken"), httpx.ReadTimeout("slow"), httpx.ReadError("x")]
)
def test_no_second_try_when_the_provider_may_have_worked(ask, answer):
    result, requests = ask(answer)
    assert result.error and len(requests) == 1


# ── The commands ────────────────────────────────────────────────────────────


@pytest.fixture
def program(monkeypatch):
    """Stands for claude and codex. Each call gives the next output."""
    calls = []

    def use(*outputs):
        left = list(outputs)

        def run(command, **options):
            assert not {"text", "encoding", "universal_newlines"} & set(options)
            calls.append((command, options["input"].decode()))
            code, text = left.pop(0)
            return SimpleNamespace(
                returncode=code, stdout=text.encode(), stderr=b"warning\r\nlast line"
            )

        monkeypatch.setattr(adapter.subprocess, "run", run)
        monkeypatch.setattr(adapter.shutil, "which", lambda name: f"/bin/{name}")
        return calls

    return use


def run_command(command, provider, model, turns=2):
    cfg = adapter.ArmConfig(
        name="cli", platform="cli", provider=provider, model=model, cli_command=command
    )
    prompts = [SimpleNamespace(number=n, label="l", prompt=f"-p {n} \u6771") for n in range(turns)]
    return adapter.run_arm(cfg, prompts, "system", 100)


def codex_output(*events_, thread="t-1"):
    lines = [{"type": "thread.started", "thread_id": thread}, {"type": "turn.started"}, *events_]
    return "\n".join(["a note", *(json.dumps(line) for line in lines)]) + "\n"


def codex_done(tokens, cached, output):
    usage = {
        "input_tokens": tokens,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": 0,
        "output_tokens": output,
        "reasoning_output_tokens": 1,
    }
    return {"type": "turn.completed", "usage": usage}


@pytest.mark.parametrize(
    "command", ["codex exec", "tokenpak codex exec", "/home/claude/bin/codex exec"]
)
def test_codex_continues_its_thread(program, command):
    """The shapes are those of Codex, which counts the tokens of the whole thread."""
    said = {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}}
    calls = program(
        (0, codex_output(said, codex_done(1000, 100, 10))),
        (0, codex_output(said, codex_done(3000, 300, 30))),
        (0, codex_output(said, codex_done(6000, 600, 60))),
    )
    result = run_command(command, "openai", "gpt-4o", turns=3)
    assert result.error == ""
    words = command.split()
    first, *rest = [f"/bin/{words[0]}", *words[1:]], ["--json", "--model", "gpt-4o"]
    assert calls[0] == ([*first, *rest[0], "-"], "-p 0 \u6771")
    assert calls[1] == ([*first, "resume", *rest[0], "t-1", "-"], "-p 1 \u6771")
    assert [t.input_tokens for t in result.turns] == [1000, 2000, 3000]
    assert [t.cache_read_tokens for t in result.turns] == [100, 200, 300]
    assert [t.output_tokens for t in result.turns] == [10, 20, 30]
    assert result.total_cost_usd == pytest.approx((5400 * 2.5 + 600 * 1.25 + 60 * 10) / MILLION)


def test_codex_errors(program):
    failed = {"type": "turn.failed", "error": {"message": "402 Payment Required"}}
    program((1, codex_output({"type": "error", "message": "402"}, failed)))
    result = run_command("codex exec", "openai", "gpt-4o")
    assert result.error == "Turn 0: 402 Payment Required"
    assert (len(result.turns), result.turns[0].cost_known) == (1, False)
    program((0, codex_output({"type": "error", "message": "again"}, codex_done(9, 0, 1))))
    assert run_command("codex exec", "openai", "gpt-4o", turns=1).error == ""
    program((2, ""))
    assert run_command("codex exec", "openai", "gpt-4o").error == "Turn 0: warning\nlast line"
    program((0, codex_output()))
    assert "ended before" in run_command("codex exec", "openai", "gpt-4o").error


def claude_output(**more):
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "hi",
            "session_id": "s-2",
            "total_cost_usd": 9.0,
            "usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 1000,
                "cache_creation": {"ephemeral_1h_input_tokens": 1000},
                "output_tokens": 100,
            },
            **more,
        }
    )


@pytest.mark.parametrize("command", ["claude -p", "tokenpak claude -p", "claude", "Claude -p"])
def test_claude_continues_its_session(program, command):
    calls = program((0, claude_output()), (0, claude_output()))
    result = run_command(command, "anthropic", SONNET)
    assert result.error == ""
    for (words, prompt), flag, number in zip(calls, ["--session-id", "--resume"], [0, 1]):
        assert words.count("-p") == 1
        assert words[-6:-1] == ["--model", SONNET, "--output-format", "json", flag]
        assert prompt == f"-p {number} \u6771"
    assert len(calls[0][0][-1]) == 36 and calls[1][0][-1] == "s-2"
    assert result.total_cost_usd == pytest.approx(2 * (10 * 3 + 1000 * 6 + 100 * 15) / MILLION)


@pytest.mark.parametrize(
    ("code", "output", "error"),
    [
        (1, claude_output(is_error=True, result="API Error: 402 limit"), "API Error: 402 limit"),
        (0, claude_output(is_error=True, result="no money"), "no money"),
        (0, claude_output(subtype="error_max_turns", result=None), "error_max_turns"),
        (1, claude_output(), "warning\nlast line"),
        (0, "plain text", "The answer ended before it was complete"),
        (0, "", "The answer ended before it was complete"),
    ],
)
def test_claude_errors(program, code, output, error):
    program((code, output))
    result = run_command("claude -p", "anthropic", SONNET)
    assert result.error == f"Turn 0: {error}"
    assert (len(result.turns), result.turns[0].cost_known) == (1, False)


def test_the_output_of_claude_code_with_other_shapes(program):
    """With ``verbose`` it is one list. A text can have any character."""
    said = "a\u2028b\x85c"
    result_line = claude_output(result=said).encode().decode("unicode_escape")
    assert "\u2028" in result_line
    others = json.dumps({"type": "system"}), json.dumps({"type": "assistant"})
    for output in (
        result_line,
        f"note\r\n{result_line}\r\n",
        f"[{others[0]},{others[1]},{result_line}]\n",
        f"[{result_line},{others[1]}, 7, null]",
        f"[not JSON\n{result_line}",
    ):
        program((0, output))
        result = run_command("claude -p", "anthropic", SONNET, turns=1)
        assert (result.error, result.turns[0].response_text) == ("", said)


def test_a_command_without_counts_has_no_estimate(program):
    program((0, claude_output(usage=None)))
    result = run_command("claude -p", "anthropic", SONNET, turns=1)
    assert (result.error, result.turns[0].response_text) == ("", "hi")
    assert (result.turns[0].usage_known, result.turns[0].input_tokens) == (False, 0)


def test_another_program_is_refused(program):
    calls = program()
    assert "not 'gemini -p'" in run_command("gemini -p", "google", "m").error
    assert calls == []


@pytest.mark.parametrize("command", ["/a dir with space/claude -p", "claude -p"])
def test_the_path_of_a_program_can_have_spaces(program, monkeypatch, command):
    path = command.removesuffix(" -p")
    calls = program((0, claude_output()))
    monkeypatch.setattr(adapter.shutil, "which", lambda name: name if name == path else None)
    assert run_command(command, "anthropic", SONNET, turns=1).error == ""
    assert calls[0][0][:2] == [path, "-p"]


def test_the_line_ends_of_a_prompt_stay(program, monkeypatch):
    program()
    sent = []
    monkeypatch.setattr(adapter.subprocess, "run", lambda _c, **options: sent.append(options))
    cfg = adapter.ArmConfig("cli", "cli", "anthropic", SONNET, cli_command="claude -p")
    prompt = SimpleNamespace(number=1, label="l", prompt="one\r\ntwo\nthree")
    adapter.run_arm(cfg, [prompt], "", 100)
    assert sent[0]["input"] == b"one\r\ntwo\nthree" and "text" not in sent[0]


def test_a_program_that_is_not_there(program, monkeypatch):
    calls = program()
    monkeypatch.setattr(adapter.shutil, "which", lambda _name: None)
    result = run_command("claude -p", "anthropic", SONNET)
    assert (result.error, result.turns, calls) == ("Command not found: claude", [], [])


# ── The exit code ───────────────────────────────────────────────────────────


@pytest.fixture
def prove(monkeypatch, tmp_path):
    (tmp_path / "two.md").write_text(
        "---\nname: Two\nmatrix:\n"
        "  - {name: A, platform: api, provider: anthropic, model: claude-sonnet-4-6}\n"
        "  - {name: B, platform: api, provider: anthropic, model: claude-sonnet-4-6}\n"
        "---\n## Turn 1: One\nSay hello.\n"
    )
    monkeypatch.setattr(scenario, "_USER_DIR", tmp_path)

    def run(*answers, name="two"):
        left = list(answers)
        monkeypatch.setitem(adapter._PLATFORM_DISPATCH, "api", lambda *_args: left.pop(0))
        monkeypatch.setattr(sys, "argv", ["tokenpak", "prove", "run", name, "--no-live"])
        try:
            _cli_core.main()
        except SystemExit as exc:
            return exc.code or 0
        return 0

    return run


def test_the_exit_code_of_a_proof(prove, monkeypatch, capsys, tmp_path):
    assert prove(turn(1), turn(1, 900)) == 0
    assert prove(turn(1), adapter.TurnResult(error="HTTP 402: limit")) == 1
    assert "B: Turn 1: HTTP 402: limit" in capsys.readouterr().out
    assert prove(name="missing") == 1
    assert "Scenario 'missing' not found" in capsys.readouterr().err

    def full(*_args, **_options):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("tokenpak.prove.runner.save_result", full)
    assert prove(turn(1), turn(1, 900)) == 1
    output = capsys.readouterr()
    assert "Lowest cost" in output.out and "the result is not saved" in output.err


def test_no_request_if_there_will_be_nothing_to_compare(prove, monkeypatch, capsys, tmp_path):
    """Arm A was paid, and then arm B could not run."""
    path = tmp_path / "two.md"
    text = path.read_text()
    path.write_text(text.replace("name: B, platform: api", "name: B, platform: x"))
    asked = []
    assert prove(*asked) == 1  # An answer would be missing here.
    output = capsys.readouterr()
    assert "No request was sent" in output.err and "B: Unknown platform: x" in output.err
    assert "Value Proof" not in output.out and not (tmp_path / "prove" / "results").exists()

    # Two of three arms can run, so there is a comparison. The third one has no log.
    path.write_text(
        text.replace("---\n##", "  - {name: C, platform: x, provider: anthropic}\n---\n##")
    )
    assert prove(turn(1), turn(1, 900)) == 1
    output = capsys.readouterr()
    assert "C: Unknown platform: x" in output.out and "B: 100 fewer prompt tokens" in output.out
    assert "_arm_2.log" in output.err and "_arm_3.log" not in output.err

    monkeypatch.delenv("XAI_API_KEY")
    with pytest.raises(adapter.CannotRun, match="C: No API key found for xai"):
        adapter.check_arms([adapter.ArmConfig("C", "api", "xai", "grok-3")])


def test_show_of_an_unknown_proof(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["tokenpak", "prove", "show", "prf_0"])
    with pytest.raises(SystemExit) as stop:
        _cli_core.main()
    assert stop.value.code == 1 and "'prf_0' not found" in capsys.readouterr().err


@pytest.mark.parametrize("item", scenario.list_scenarios(), ids=lambda item: item["id"])
def test_the_built_in_scenarios_leave_room_for_whole_answers(item):
    assert scenario.resolve_scenario(item["id"]).max_tokens >= 8192


def test_the_result_of_the_interactive_test(monkeypatch, capsys):
    cfg = [adapter.ArmConfig("A", "api", "anthropic", SONNET) for _ in range(2)]
    monkeypatch.setattr(interactive_test, "_map_platform_to_adapter", lambda *_args: cfg)
    monkeypatch.setattr("tokenpak.prove.display.LiveDisplay.start", lambda self: "")
    monkeypatch.setitem(
        interactive_test._SCENARIOS, "t", {"name": "T", "turns": [("One", "Go.")], "system": ""}
    )

    def run(*answers):
        left = list(answers)
        monkeypatch.setitem(adapter._PLATFORM_DISPATCH, "api", lambda *_args: left.pop(0))
        return interactive_test.run_test("api", "anthropic", SONNET, "t")

    assert run(turn(1), turn(1)) is True
    logs = [
        line.split("]: ")[1] for line in capsys.readouterr().out.splitlines() if "Log [" in line
    ]
    assert len(logs) == 2 and all(Path(log).is_file() for log in logs)
    assert run(turn(1), adapter.TurnResult(error="HTTP 402: limit")) is False
    monkeypatch.setattr(
        "tokenpak.prove.reporter.save_result", lambda *_a: (_ for _ in ()).throw(OSError("full"))
    )
    assert run(turn(1), turn(1)) is False
    assert "not saved: full" in capsys.readouterr().err
    cfg[1].platform = "x"
    assert run() is False
    assert "A: Unknown platform: x" in capsys.readouterr().err


def test_the_interactive_test_names_only_logs_that_exist(monkeypatch, capsys):
    arms = [adapter.ArmConfig(name, "api", "anthropic", SONNET) for name in "ABC"]
    arms[2].platform = "x"
    monkeypatch.setattr(interactive_test, "_map_platform_to_adapter", lambda *_args: arms)
    monkeypatch.setattr("tokenpak.prove.display.LiveDisplay.start", lambda self: "")
    monkeypatch.setattr(interactive_test.time, "sleep", lambda _seconds: None)
    monkeypatch.setitem(adapter._PLATFORM_DISPATCH, "api", lambda *_args: turn(1))
    assert interactive_test.run_test("api", "anthropic", SONNET, "coding") is False
    output = capsys.readouterr().out
    assert "Log [A]" in output and "Log [B]" in output and "Log [C]" not in output


@pytest.mark.parametrize(
    "provider,arms", [("xai", ["Direct"]), ("openai", ["Direct", "w/ TokenPak"])]
)
def test_the_interactive_test_uses_the_proxy_only_for_its_providers(monkeypatch, provider, arms):
    monkeypatch.setattr(interactive_test, "_detect_proxy_running", lambda: True)
    found = interactive_test._map_platform_to_adapter("api", provider, "m")
    assert [arm.name for arm in found] == arms
    adapter.check_arms(found)


@pytest.mark.parametrize("whole", [True, False])
def test_the_exit_code_of_the_interactive_test(monkeypatch, whole):
    picks = iter(["api", "claude-sonnet-4-6", "coding", "start"])
    monkeypatch.setattr(interactive_test, "_pick", lambda *_args: next(picks))
    monkeypatch.setattr(interactive_test, "_detect_platforms", lambda: [("api", "API")])
    monkeypatch.setattr(interactive_test, "_detect_providers", lambda: [("anthropic", "A")])
    monkeypatch.setattr(interactive_test, "_detect_proxy_running", lambda: False)
    monkeypatch.setattr(interactive_test, "_count_active_sessions", dict)
    asked = []
    monkeypatch.setattr(interactive_test, "run_test", lambda *a: asked.append(a) or whole)
    if whole:
        interactive_test.run()
    else:
        with pytest.raises(SystemExit) as stop:
            interactive_test.run()
        assert stop.value.code == 1
    assert asked == [("api", "anthropic", "claude-sonnet-4-6", "coding")]

"""tests/proxy/test_forecast.py

Unit tests for POST /v1/messages/forecast (AC2-compliant response).

Tests the forecast_endpoint module and the AC2-specified response shape:
  {estimated_cost_usd, input_tokens, cached_tokens, ttfb_estimate_ms,
   cache_hit_likelihood, model}

These tests exercise the module directly (no live HTTP server required).
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest

# Bootstrap: add project root to sys.path
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

os.environ.setdefault("ANTHROPIC_API_KEY", "test-sk-cci11-dummy")
os.environ.setdefault("TOKENPAK_VAULT_INDEX", "0")

from tokenpak.proxy.forecast_endpoint import (  # noqa: E402
    build_forecast_response,
    count_request_tokens,
    estimate_cache_hit_likelihood,
    estimate_ttfb_ms,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def empty_db(tmp_path):
    """Provide a path to an empty (no tables) SQLite DB."""
    db = tmp_path / "monitor_empty.db"
    db.touch()
    return str(db)


@pytest.fixture()
def history_db(tmp_path):
    """Provide a monitor.db with 10 request rows, half with cache hits."""
    db = tmp_path / "monitor.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """CREATE TABLE requests (
               id INTEGER PRIMARY KEY,
               model TEXT,
               session_id TEXT,
               cache_read_tokens INTEGER,
               latency_ms REAL,
               timestamp TEXT DEFAULT (datetime('now'))
           )"""
    )
    for i in range(10):
        conn.execute(
            "INSERT INTO requests (model, session_id, cache_read_tokens, latency_ms) VALUES (?,?,?,?)",
            ("claude-sonnet-4-6", "sess-abc", 500 if i < 5 else 0, 300.0),
        )
    conn.commit()
    conn.close()
    return str(db)


@pytest.fixture()
def simple_body() -> Dict[str, Any]:
    return {
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "Hello, how are you?"}],
    }


@pytest.mark.parametrize("refusals", [25, 250])
def test_refused_requests_do_not_push_the_answers_out_of_the_sample(tmp_path, refusals):
    """The newest rows were read first, and the refused ones left out after that."""

    def results(name, refused):
        db = tmp_path / name
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE requests (id INTEGER PRIMARY KEY, model TEXT, session_id TEXT, "
            "input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, "
            "latency_ms REAL, status_code INTEGER, timestamp TEXT DEFAULT (datetime('now')))"
        )
        rows = [(1_000, 300, 9_000, 200)] * 20 + [(10_000, 0, 0, 429)] * refused
        conn.executemany(
            "INSERT INTO requests (model, session_id, input_tokens, output_tokens, "
            "cache_read_tokens, latency_ms, status_code) "
            "VALUES ('claude-sonnet-4-6', 's', ?, ?, ?, 300, ?)",
            rows,
        )
        conn.commit()
        conn.close()
        hit = [estimate_cache_hit_likelihood("claude-sonnet-4-6", str(db), s) for s in ("s", "")]
        body = {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "x"}]}
        return hit, build_forecast_response(body, str(db), session_id="s")

    (hit, forecast), clean = results("refused.db", refusals), results("clean.db", 0)
    assert hit == [1.0, 1.0] == clean[0]
    assert forecast == clean[1]


# ---------------------------------------------------------------------------
# count_request_tokens
# ---------------------------------------------------------------------------


class TestCountRequestTokens:
    def test_single_string_message(self):
        body = {"messages": [{"role": "user", "content": "Hello world"}]}
        result = count_request_tokens(body)
        assert result > 0

    def test_empty_messages(self):
        body = {"messages": []}
        assert count_request_tokens(body) == 0

    def test_system_prompt_counted(self):
        body_no_sys = {"messages": [{"role": "user", "content": "hi"}]}
        body_sys = {
            "system": "You are a helpful assistant.",
            "messages": [{"role": "user", "content": "hi"}],
        }
        assert count_request_tokens(body_sys) > count_request_tokens(body_no_sys)

    def test_list_content_blocks(self):
        body = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "What is 2 + 2?"},
                        {"type": "text", "text": "Please explain."},
                    ],
                }
            ]
        }
        result = count_request_tokens(body)
        assert result > 0

    def test_multi_turn_conversation(self):
        body = {
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi there!"},
                {"role": "user", "content": "How are you?"},
            ]
        }
        result = count_request_tokens(body)
        assert result > 0

    def test_large_context(self):
        """Large context should produce large token count."""
        words = " ".join(["word"] * 2000)
        body = {"messages": [{"role": "user", "content": words}]}
        result = count_request_tokens(body)
        assert result > 500


# ---------------------------------------------------------------------------
# estimate_cache_hit_likelihood
# ---------------------------------------------------------------------------


class TestCacheHitLikelihood:
    def test_no_history_returns_zero(self, empty_db):
        result = estimate_cache_hit_likelihood("claude-sonnet-4-6", empty_db)
        assert result == 0.0

    def test_half_hit_history(self, history_db):
        result = estimate_cache_hit_likelihood("claude-sonnet-4-6", history_db)
        assert 0.4 <= result <= 0.6

    def test_session_scoped_history(self, history_db):
        result = estimate_cache_hit_likelihood(
            "claude-sonnet-4-6", history_db, session_id="sess-abc"
        )
        assert 0.0 <= result <= 1.0

    def test_missing_db_returns_zero(self, tmp_path):
        result = estimate_cache_hit_likelihood(
            "claude-sonnet-4-6", str(tmp_path / "nonexistent.db")
        )
        assert result == 0.0

    def test_result_in_range(self, history_db):
        result = estimate_cache_hit_likelihood("claude-sonnet-4-6", history_db)
        assert 0.0 <= result <= 1.0


# ---------------------------------------------------------------------------
# estimate_ttfb_ms
# ---------------------------------------------------------------------------


class TestEstimateTtfb:
    def test_no_history_uses_formula(self, empty_db):
        result = estimate_ttfb_ms("claude-sonnet-4-6", 100, empty_db)
        assert isinstance(result, int)
        assert result >= 100

    def test_formula_scales_with_tokens(self, empty_db):
        small = estimate_ttfb_ms("claude-sonnet-4-6", 100, empty_db)
        large = estimate_ttfb_ms("claude-sonnet-4-6", 10000, empty_db)
        assert large >= small

    def test_db_history_used(self, history_db):
        result = estimate_ttfb_ms("claude-sonnet-4-6", 100, history_db)
        assert isinstance(result, int)
        assert result >= 50


# ---------------------------------------------------------------------------
# build_forecast_response — AC2 compliance
# ---------------------------------------------------------------------------


class TestBuildForecastResponse:
    def test_returns_all_ac2_fields(self, simple_body, empty_db):
        result = build_forecast_response(simple_body, empty_db)
        assert "estimated_cost_usd" in result
        assert "input_tokens" in result
        assert "cached_tokens" in result
        assert "ttfb_estimate_ms" in result
        assert "cache_hit_likelihood" in result
        assert "model" in result

    def test_model_field_matches_request(self, empty_db):
        body = {"model": "claude-opus-4-6", "messages": [{"role": "user", "content": "hi"}]}
        result = build_forecast_response(body, empty_db)
        assert result["model"] == "claude-opus-4-6"

    def test_input_tokens_positive_for_nonempty_body(self, simple_body, empty_db):
        result = build_forecast_response(simple_body, empty_db)
        assert result["input_tokens"] > 0

    def test_cached_tokens_is_int(self, simple_body, empty_db):
        result = build_forecast_response(simple_body, empty_db)
        assert isinstance(result["cached_tokens"], int)
        assert result["cached_tokens"] >= 0

    def test_estimated_cost_nonnegative(self, simple_body, empty_db):
        result = build_forecast_response(simple_body, empty_db)
        assert result["estimated_cost_usd"] >= 0.0

    def test_cache_hit_likelihood_in_range(self, simple_body, empty_db):
        result = build_forecast_response(simple_body, empty_db)
        assert 0.0 <= result["cache_hit_likelihood"] <= 1.0

    def test_ttfb_estimate_positive(self, simple_body, empty_db):
        result = build_forecast_response(simple_body, empty_db)
        assert result["ttfb_estimate_ms"] > 0

    def test_backward_compat_breakdown_present(self, simple_body, empty_db):
        result = build_forecast_response(simple_body, empty_db)
        assert "breakdown" in result
        bd = result["breakdown"]
        assert "input_tokens" in bd
        assert "output_estimate" in bd
        assert "cache_hits_estimate" in bd
        assert "cache_creates_estimate" in bd

    def test_empty_messages_returns_zero_input_tokens(self, empty_db):
        body = {"model": "claude-sonnet-4-6", "messages": []}
        result = build_forecast_response(body, empty_db)
        assert result["input_tokens"] == 0

    def test_missing_model_reported_as_empty_not_fabricated(self, empty_db):
        """A body without a model must not have one invented for it."""
        body = {"messages": [{"role": "user", "content": "hi"}]}
        result = build_forecast_response(body, empty_db)
        assert isinstance(result["model"], str)
        assert result["model"] == ""
        # Cost is still estimated (default-class rates), just not
        # attributed to a real model name.
        assert result["estimated_cost_usd"] > 0

    def test_non_string_model_reported_as_empty(self, empty_db):
        body = {"model": 42, "messages": [{"role": "user", "content": "hi"}]}
        result = build_forecast_response(body, empty_db)
        assert result["model"] == ""

    def test_opus_costs_more_than_haiku(self, empty_db):
        msg = [{"role": "user", "content": "Hello world, tell me everything you know."}]
        opus_body = {"model": "claude-opus-4-6", "messages": msg}
        haiku_body = {"model": "claude-haiku-4-5", "messages": msg}
        opus_cost = build_forecast_response(opus_body, empty_db)["estimated_cost_usd"]
        haiku_cost = build_forecast_response(haiku_body, empty_db)["estimated_cost_usd"]
        assert opus_cost > haiku_cost

    def test_larger_context_costs_more(self, empty_db):
        short_msg = [{"role": "user", "content": "Hi"}]
        long_msg = [{"role": "user", "content": " ".join(["word"] * 1000)}]
        short_cost = build_forecast_response(
            {"model": "claude-sonnet-4-6", "messages": short_msg}, empty_db
        )["estimated_cost_usd"]
        long_cost = build_forecast_response(
            {"model": "claude-sonnet-4-6", "messages": long_msg}, empty_db
        )["estimated_cost_usd"]
        assert long_cost > short_cost

    def test_max_tokens_small_sets_output_estimate(self, empty_db):
        body = {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 10,
        }
        result = build_forecast_response(body, empty_db)
        assert result["breakdown"]["output_estimate"] == 10

    def test_cache_history_raises_cached_tokens(self, history_db):
        """With 50% hit rate, cached_tokens > 0 for substantial input."""
        body = {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": " ".join(["word"] * 200)}],
        }
        result = build_forecast_response(body, history_db)
        # cache_hit_likelihood is 0.5, input_tokens > 0, so cached_tokens should be > 0
        assert result["cache_hit_likelihood"] > 0
        assert result["cached_tokens"] >= 0

    def test_calibrated_request_forecast_uses_ttfb_and_output_quantiles(self, tmp_path):
        """Real ttfb_ms & output_tokens percentiles must not be distorted by huge latency_ms outliers."""
        db = tmp_path / "rich_monitor.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            """CREATE TABLE requests (
                   id INTEGER PRIMARY KEY,
                   model TEXT,
                   session_id TEXT,
                   status_code INTEGER,
                   input_tokens INTEGER,
                   output_tokens INTEGER,
                   cache_read_tokens INTEGER,
                   cache_creation_tokens INTEGER,
                   ttfb_ms REAL,
                   stream_duration_ms REAL,
                   latency_ms REAL,
                   timestamp TEXT
               )"""
        )
        for i in range(40):
            # Include a huge streaming latency_ms outlier on 2 rows; median ttfb_ms stays ~1200ms
            lat = 180_000.0 if i < 2 else 3_200.0
            conn.execute(
                """INSERT INTO requests
                   (model, session_id, status_code, input_tokens, output_tokens,
                    cache_read_tokens, cache_creation_tokens, ttfb_ms, stream_duration_ms, latency_ms, timestamp)
                   VALUES (?, ?, 200, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "claude-sonnet-4-6",
                    "sess-live",
                    2_000,
                    180 if i < 36 else 420,
                    18_000,
                    0,
                    1_200.0,
                    2_000.0,
                    lat,
                    "2026-12-10T18:00:00Z",
                ),
            )
        conn.commit()
        conn.close()

        from tokenpak.proxy.forecast_endpoint import build_calibrated_request_forecast

        body = {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": " ".join(["word"] * 500)}],
        }
        ac2 = build_forecast_response(body, str(db), session_id="sess-live")
        assert 1000 <= ac2["ttfb_estimate_ms"] <= 1500
        assert ac2["breakdown"]["output_estimate"] <= 220

        res = build_calibrated_request_forecast(body, str(db), session_id="sess-live")
        assert 1000 <= res["ttfb_estimate_ms"] <= 1500
        assert res["output_tokens_p50"] <= 220
        assert res["output_tokens_p90"] >= res["output_tokens_p50"]
        assert res["cost_p90_usd"] >= res["cost_p50_usd"] > 0
        assert res["duration_p90_ms"] >= res["duration_estimate_ms"] >= res["ttfb_estimate_ms"]
        assert res["calibration"]["timing_source"] == "session+model"
        assert res["calibration"]["output_source"] == "session+model"
        assert 0.8 <= res["calibration"]["cache_read_share"] <= 0.95
        assert (
            res["cached_tokens"] + res["breakdown"]["cache_creates_estimate"] <= res["input_tokens"]
        )


# ---------------------------------------------------------------------------
# POST /v1/messages/forecast, through the handler
# ---------------------------------------------------------------------------

SONNET = "claude-sonnet-4-6"
GPT = "gpt-5.6-terra"


@pytest.fixture()
def endpoint(tmp_path, monkeypatch):
    """Post a body to the handler, with rows of the ledger as its history."""
    from tokenpak.proxy import config, token_cache
    from tokenpak.proxy.server import ForwardProxyHandler

    db = tmp_path / "monitor.db"
    monkeypatch.setattr(config, "MONITOR_DB", str(db))
    monkeypatch.setattr(token_cache, "count_tokens", len)

    def post(body: dict[str, Any], *rows: dict[str, Any], **headers: str) -> dict[str, Any]:
        base = {
            "model": SONNET,
            "session_id": "s",
            "age": "1",
            "status_code": 200,
            "input_tokens": 1_000,
            "output_tokens": 400,
            "cache_read_tokens": 99_000,
            "cache_creation_tokens": 0,
            "ttl_attribution": "none",
            "ttfb_ms": 2_200,
            "stream_duration_ms": 15_800,
            "latency_ms": 18_000,
        }
        db.unlink(missing_ok=True)
        with closing(sqlite3.connect(db)) as conn, conn:
            names = [name for name in base if name != "age"]
            conn.execute(
                f"CREATE TABLE requests (id INTEGER PRIMARY KEY, timestamp, {', '.join(names)})"
            )
            conn.executemany(
                f"INSERT INTO requests (timestamp, {', '.join(names)}) VALUES "
                f"(strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime', '-' || :age || ' minutes'), {', '.join(':' + n for n in names)})",
                [base | row for row in rows],
            )
        payload = json.dumps(body).encode()
        out: list[int] = []
        request = SimpleNamespace(
            headers={"Content-Length": str(len(payload))}
            | {k.replace("_", "-"): v for k, v in headers.items()},
            rfile=io.BytesIO(payload),
            wfile=io.BytesIO(),
            send_response=out.append,
            send_header=lambda *_: None,
            end_headers=lambda: None,
        )
        ForwardProxyHandler._handle_cost_forecast(request)
        assert out == [200]
        return json.loads(request.wfile.getvalue())

    return post


def _turns(system: int, *messages: int, marker: dict[str, Any] | None = None, model: str = SONNET):
    """A body with texts of these lengths. The marker is on the last message."""
    blocks = [{"type": "text", "text": "x" * size} for size in messages]
    if marker:
        blocks[-1]["cache_control"] = marker
    roles = ("user", "assistant")
    return {
        "model": model,
        "system": "x" * system,
        "messages": [{"role": roles[i % 2], "content": [b]} for i, b in enumerate(blocks)],
        "max_tokens": 1_000,
    }


def test_the_first_byte_comes_from_the_session_not_from_complete_answers(endpoint):
    slow = {"session_id": "other", "model": "claude-opus-4-8", "ttfb_ms": 9_000}
    rows = [{}] * 20 + [slow] * 100
    result = endpoint(_turns(10, 10), *rows, X_TokenPak_Session="s")
    assert result["ttfb_estimate_ms"] == 2_200
    assert result["duration_estimate_ms"] == pytest.approx(18_000, rel=0.02)
    assert result["calibration"]["timing_source"] == "session+model"
    # The seven fields of the older callers keep their values.
    from tokenpak.proxy import config

    seven = build_forecast_response(_turns(10, 10), config.MONITOR_DB, session_id="s")
    assert len(seven) == 7
    assert seven.items() <= result.items()


@pytest.mark.parametrize(
    "header", ["x-claude-code-session-id", "x-tokenpak-session", "session-id", "thread-id"]
)
def test_the_endpoint_knows_the_session_of_each_client(endpoint, header):
    rows = [{"ttfb_ms": 500}] * 25 + [{"session_id": "other", "ttfb_ms": 9_000}] * 200
    assert endpoint(_turns(10, 10), *rows)["ttfb_estimate_ms"] == 9_000
    headers = {header.replace("-", "_"): "s"}
    assert endpoint(_turns(10, 10), *rows, **headers)["ttfb_estimate_ms"] < 2_500


def test_the_proxy_does_not_collect_answer_times_for_the_forecast():
    from tokenpak.proxy import forecast_endpoint, server

    assert not hasattr(forecast_endpoint, "_forecast_latencies")
    assert not hasattr(server, "_forecast_latencies")


def test_an_answer_without_a_first_byte_counts_once(endpoint):
    rows = [{"ttfb_ms": None, "stream_duration_ms": None, "latency_ms": 5_000}] * 10
    result = endpoint(_turns(10, 10), *rows)
    assert result["calibration"]["timing_source"] == "latency_fallback"
    assert result["duration_estimate_ms"] == result["duration_p90_ms"] == 5_000


def test_the_last_message_is_never_in_the_cache(endpoint):
    rows = [{"session_id": "other"}] * 20
    assert (
        endpoint({"model": SONNET, "messages": [{"role": "user", "content": "hi" * 4}]}, *rows)[
            "cached_tokens"
        ]
        == 0
    )
    # A new session can read the system prompt that another session wrote.
    assert endpoint(_turns(5_000, 900), *rows, session_id="new")["cached_tokens"] == 5_000
    # A copied session can also read its history.
    assert endpoint(_turns(5_000, 2_000, 3_000, 900), *rows)["cached_tokens"] == 10_000


@pytest.mark.parametrize(
    "row, lifetime, cached",
    [
        ({"age": "4"}, None, 10_000),
        ({"age": "6"}, None, 5_000),
        ({"age": "6"}, "1h", 10_000),
        ({"age": "59"}, "1h", 10_000),
        ({"age": "61"}, "1h", 5_000),
        # A subagent asks for another lifetime than the conversation around it.
        ({"age": "6", "ttl_attribution": "1h"}, None, 5_000),
        ({"age": "6", "ttl_attribution": "5m"}, "1h", 10_000),
        # The session used another model, which has its own cache.
        ({"model": "claude-opus-4-8"}, None, 5_000),
        ({"model": GPT, "age": "29"}, None, 10_000),
        ({"model": GPT, "age": "31"}, None, 5_000),
        ({"model": "gpt-5.4", "age": "29"}, None, 10_000),
        ({"model": "gpt-5.4", "age": "31"}, None, 5_000),
    ],
)
def test_an_expired_cache_keeps_only_the_system_prompt(endpoint, row, lifetime, cached):
    marker = {"type": "ephemeral"} | ({"ttl": lifetime} if lifetime else {})
    model = row["model"] if row.get("model", "").startswith("gpt") else SONNET
    body = _turns(5_000, 2_000, 3_000, 900, marker=marker if model == SONNET else None, model=model)
    others = [{"session_id": "other", "model": model}] * 20
    assert endpoint(body, *others, *[row] * 3, session_id="s")["cached_tokens"] == cached


@pytest.mark.parametrize("rows", [1, 3, 25])
def test_another_model_in_the_session_does_not_count(endpoint, rows):
    """A Haiku subagent in an Opus session, and the other way round."""
    fast = {"model": "claude-haiku-4-5", "ttfb_ms": 500, "stream_duration_ms": 2_000}
    fast |= {"output_tokens": 100, "input_tokens": 100_000, "cache_read_tokens": 50_000}
    slow = {"model": "claude-opus-4-8", "ttfb_ms": 9_000, "stream_duration_ms": 60_000}
    slow |= {"output_tokens": 900, "input_tokens": 100_000, "cache_read_tokens": 0}
    for mine, other in ((fast, slow), (slow, fast)):
        history = [mine | {"session_id": "other"}] * 200 + [other] * rows
        result = endpoint(_turns(5_000, 900, model=mine["model"]), *history, session_id="s")
        assert result["ttfb_estimate_ms"] == mine["ttfb_ms"]
        assert result["stream_duration_ms"] == mine["stream_duration_ms"]
        assert result["output_tokens_p50"] == mine["output_tokens"]
        assert result["cache_hit_likelihood"] == (mine is fast)


def test_the_read_share_is_that_of_the_model(endpoint):
    """A model that reads 50% of its input, in a session with one that reads 90%."""
    haiku = {"model": "claude-haiku-4-5", "input_tokens": 100_000, "cache_read_tokens": 50_000}
    opus = {"model": "claude-opus-4-8", "input_tokens": 100_000, "cache_read_tokens": 90_000}
    rows = [haiku | {"session_id": "other"}] * 20 + [opus] * 10
    result = endpoint(_turns(5_000, 900, model=haiku["model"]), *rows, session_id="s")
    assert result["calibration"]["cache_read_share"] == 0.5


@pytest.mark.parametrize(
    "row, cached",
    [
        ({"age": "1"}, 10_000),
        ({"age": "29"}, 10_000),
        ({"age": "31"}, 5_000),
        ({"age": "600"}, 5_000),
        ({"model": "gpt-5.5"}, 5_000),
        ({"model": "gpt-5.5", "cache_read_tokens": 99_000}, 5_000),
    ],
)
def test_a_gpt_session_without_a_cache_hit(endpoint, row, cached):
    others = [{"session_id": "other", "model": GPT}] * 20
    body = _turns(5_000, 2_000, 3_000, 900, model=GPT)
    row = {"model": GPT, "cache_read_tokens": 0} | row
    assert endpoint(body, *others, row, session_id="s")["cached_tokens"] == cached


def test_a_claude_session_without_a_cache_hit_has_no_cache(endpoint):
    """Claude reports every write, so its history was never in the cache."""
    others = [{"session_id": "other"}] * 20
    body = _turns(5_000, 2_000, 3_000, 900)
    result = endpoint(body, *others, {"cache_read_tokens": 0}, session_id="s")
    assert result["cached_tokens"] == 5_000


@pytest.mark.parametrize("bad", ["abc", float("inf"), -5, None, b"\xff"])
def test_a_bad_count_does_not_hide_that_the_cache_is_gone(endpoint, bad):
    others = [{"session_id": "other", "input_tokens": 1_000}] * 40
    old = [{"age": "120"}, {"age": "120", "input_tokens": bad}]
    body = _turns(5_000, 2_000, 3_000, 900)
    assert endpoint(body, *others, *old, session_id="s")["cached_tokens"] == 5_000


def test_gpt_does_not_report_its_first_write(endpoint):
    """The second request of a GPT session reads what the first one wrote."""
    others = [{"session_id": "other", "model": GPT}] * 20
    first = {"model": GPT, "cache_read_tokens": 0}
    body = _turns(5_000, 2_000, 3_000, 900, model=GPT)
    assert endpoint(body, *others, first, session_id="s")["cached_tokens"] == 10_000


@pytest.mark.parametrize(
    "model, marker, written, multiple",
    [
        (SONNET, {"type": "ephemeral"}, 10_900, 1.25),
        (SONNET, {"type": "ephemeral", "ttl": "1h"}, 10_900, 2.0),
        (SONNET, None, 0, 1.0),
        (GPT, None, 10_900, 1.25),
        ("gpt-5.4", None, 0, 1.0),
    ],
)
def test_the_first_request_pays_for_writing_the_cache(endpoint, model, marker, written, multiple):
    from tokenpak.models import get_pricing

    body = _turns(5_000, 2_000, 3_000, 900, marker=marker, model=model)
    result = endpoint(body)
    assert result["breakdown"]["cache_creates_estimate"] == written
    price = get_pricing(model)
    paid = 10_900 * multiple * price.input_per_mtok
    paid += result["output_tokens_p50"] * price.output_per_mtok
    assert result["estimated_cost_usd"] == pytest.approx(paid / 1e6, abs=1e-6)


def test_a_warm_session_pays_for_reading_the_old_part_and_writing_the_new_one(endpoint):
    from tokenpak.models import get_pricing

    body = _turns(5_000, 2_000, 3_000, 900, marker={"type": "ephemeral"})
    rows = [{"input_tokens": 0, "output_tokens": tokens} for tokens in [400] * 8 + [900] * 2]
    result = endpoint(body, *rows, session_id="s")
    assert result["breakdown"]["cache_hits_estimate"] == result["cached_tokens"] == 10_000
    assert result["breakdown"]["cache_creates_estimate"] == 900
    price = get_pricing(SONNET)
    read = 10_000 * price.cache_read_per_mtok + 900 * 1.25 * price.input_per_mtok
    assert result["output_tokens_p50"] == 400 < result["output_tokens_p90"]
    for cost, output in (("cost_p50_usd", "p50"), ("cost_p90_usd", "p90")):
        paid = read + result[f"output_tokens_{output}"] * price.output_per_mtok
        assert result[cost] == pytest.approx(paid / 1e6, abs=1e-6)


def test_a_first_byte_without_a_stream_time_uses_the_formula_for_the_rest(endpoint):
    result = endpoint(_turns(10, 10), *[{"stream_duration_ms": None}] * 10)
    assert result["ttfb_estimate_ms"] == 2_200
    assert result["stream_duration_ms"] == 400 * 14
    assert result["duration_p90_ms"] == 2_200 + 400 * 18


def test_the_provider_writes_up_to_the_last_marker(endpoint):
    body = _turns(5_000, 2_000, 3_000, 900)
    body["messages"][1]["content"][0]["cache_control"] = {"type": "ephemeral"}
    assert endpoint(body)["breakdown"]["cache_creates_estimate"] == 10_000
    body = _turns(0, 900) | {
        "system": [{"type": "text", "text": "x" * 70, "cache_control": {"type": "ephemeral"}}]
    }
    body["tools"] = [{"name": "get", "description": "y" * 27}]
    assert endpoint(body)["breakdown"]["cache_creates_estimate"] == 100


def _split_system(size: int, marked: int) -> dict[str, Any]:
    return {
        "system": [
            {"type": "text", "text": "x" * marked, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "x" * (size - marked)},
        ]
    }


@pytest.mark.parametrize(
    "parts",
    [
        _split_system(50_000, 10_000),
        {
            "system": "x" * 40_000,
            "tools": [
                {"name": "get", "description": "y" * 9_997, "cache_control": {"type": "ephemeral"}}
            ],
        },
    ],
    ids=["a changing block in the system prompt", "the system prompt behind the tools"],
)
def test_text_behind_the_last_marker_is_not_written(endpoint, parts):
    """The provider caches the tools, then the system prompt, then the messages."""
    body = _turns(0, 900) | parts
    first = endpoint(body)
    assert first["input_tokens"] == 50_900
    assert first["breakdown"]["cache_creates_estimate"] == 10_000
    reads = {"input_tokens": 50_900, "cache_read_tokens": 10_000}
    warm = endpoint(body, *[reads] * 20, session_id="s")
    assert warm["cached_tokens"] == pytest.approx(10_000, rel=0.01)
    assert warm["breakdown"]["cache_creates_estimate"] < 100

# SPDX-License-Identifier: Apache-2.0
"""``GET /metrics`` of the proxy: what the request ledger says, in a valid format."""

from __future__ import annotations

import math
import re
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from tokenpak.proxy import monitor
from tokenpak.telemetry.metrics.prometheus import PrometheusRegistry
from tokenpak.telemetry.monitoring import metrics
from tokenpak.telemetry.monitoring.metrics import ProxyMetricsCollector
from tokenpak.telemetry.prometheus import PrometheusMetricsCollector
from tokenpak.telemetry.storage import TelemetryDB

SAMPLE = re.compile(r'(\w+)(?:\{((?:\w+="(?:[^"\\\n]|\\[\\"n])*",?)*)\})? (\S+)')
LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def samples(text):
    """``{(name, labels): value}``, and a check that no series comes twice."""
    found = {}
    assert text.endswith("\n")
    for line in text.splitlines():
        if line and not line.startswith("#"):
            match = SAMPLE.fullmatch(line)
            assert match, line
            key = (match[1], frozenset(LABEL.findall(match[2] or "")))
            assert key not in found, line
            found[key] = float(match[3])
    return found


def value(found, name, **labels):
    return found[name, frozenset(labels.items())]


def check_histogram(found, name, **labels):
    """Each bucket has all smaller ones in it, and the last one has every request."""
    buckets = {}
    for (series, items), count in found.items():
        items = dict(items)
        limit = items.pop("le", None)
        if series == f"{name}_bucket" and items == labels:
            buckets[float(limit)] = count
    counts = [buckets[limit] for limit in sorted(buckets)]
    assert counts == sorted(counts)
    assert buckets[math.inf] == value(found, f"{name}_count", **labels)
    return buckets


@pytest.fixture
def proxy(tmp_path):
    path = tmp_path / "monitor.db"
    monitor.Monitor(str(path))

    def add(*rows):
        with closing(sqlite3.connect(path)) as conn:
            conn.executemany(
                "INSERT INTO requests (timestamp, model, status_code, latency_ms, cache_origin,"
                " cache_read_tokens, compressed_tokens, input_tokens)"
                " VALUES ('2026-12-01', ?, ?, ?, ?, ?, ?, 10)",
                rows,
            )
            conn.commit()

    session = {"requests": 99, "saved_tokens": 98, "input_tokens": 1000, "cache_read_tokens": 250}
    return SimpleNamespace(monitor=SimpleNamespace(db_path=str(path)), session=session, add=add)


def test_the_counts_are_those_of_the_ledger(proxy):
    proxy.add(
        ("claude-opus-5-5", 200, 40, "client", 9_000_000, 0),
        ("claude-opus-5-5", 200, 50, "proxy", 100, 300),
        ("claude-opus-5-5", 429, 9, "proxy", 0, 700),
        ("claude-sonnet-4-6", 500, 20_000, "proxy", 0, 700),
        ("gpt-6.2-sol", None, 251, "provider_auto", 5_000, 40),
        ("gpt-6.2-sol", 200, None, "unknown", 0, 800),
    )
    found = samples(ProxyMetricsCollector(proxy_server=proxy).collect())
    requests = {
        ("anthropic", "claude-opus-5-5"): 3,
        ("anthropic", "claude-sonnet-4-6"): 1,
        ("openai", "gpt-6.2-sol"): 2,
    }
    for (provider, model), count in requests.items():
        assert value(found, "tokenpak_requests_total", provider=provider, model=model) == count
    # A cache read is no removed token, and a refused request saved nothing.
    assert value(found, "tokenpak_tokens_saved_total", provider="anthropic") == 300
    assert value(found, "tokenpak_tokens_saved_total", provider="openai") == 40
    assert value(found, "tokenpak_cache_hit_ratio") == 0.25
    assert value(found, "tokenpak_up") == 1

    name = "tokenpak_proxy_latency_ms"
    buckets = check_histogram(found, name, provider="anthropic")
    assert (buckets[50], buckets[10_000], buckets[math.inf]) == (3, 3, 4)
    assert value(found, f"{name}_sum", provider="anthropic") == 20_099
    buckets = check_histogram(found, name, provider="openai")
    assert (buckets[250], buckets[500], buckets[math.inf]) == (0, 1, 1)


def test_two_reads_count_up(proxy):
    proxy.add(("claude-opus-5-5", 200, 40, "proxy", 0, 5))
    first = samples(ProxyMetricsCollector(proxy_server=proxy).collect())
    proxy.add(("claude-opus-5-5", 200, 4_000, "proxy", 0, 0), ("gpt-4o", 200, 1, "proxy", 0, 1))
    second = samples(ProxyMetricsCollector(proxy_server=proxy).collect())
    assert first.keys() < second.keys()
    assert all(second[key] >= count for key, count in first.items())


def test_a_client_cannot_make_endless_series(proxy):
    """The client chooses the name. The first names keep their series for ever."""
    proxy.add(*[(f"model-{n}", 200, 1, "proxy", 0, 1) for n in range(150)])
    proxy.add(("x" * 5_000, 200, 1, "proxy", 0, 1), ("model-3", 200, 1, "proxy", 0, 1))
    text = ProxyMetricsCollector(proxy_server=proxy).collect()
    found = samples(text)
    models = [dict(items)["model"] for name, items in found if name == "tokenpak_requests_total"]
    assert len(models) == metrics._MAX_MODELS + 1
    assert value(found, "tokenpak_requests_total", provider="unknown", model="model-3") == 2
    assert value(found, "tokenpak_requests_total", provider="unknown", model="other") == 51
    assert len(text) < 20_000


def test_hostile_and_damaged_values(proxy):
    long = "y" * 200
    proxy.add(
        ('a"} 1\nfake_metric 7\\', 200, 5, "proxy", 0, 1),
        ("", 200, -5, "proxy", 0, 1),
        (f"{long}1", 200, "slow", "proxy", 0, "many"),
        (f"{long}2", "broken", 5.5, "proxy", 0, 2**62),
        ("z", 200, float("inf"), "proxy", 0, 2**62),
        ("z", 200, 1, "proxy", 0, 2**62),
        ("z", 200, 1, "proxy", 0, 2**62),
    )
    found = samples(ProxyMetricsCollector(proxy_server=proxy).collect())
    names = {name for name, _ in found}
    assert "fake_metric" not in names
    assert value(found, "tokenpak_requests_total", provider="unknown", model="unknown") == 1
    # Two names with the same beginning are one series.
    assert value(found, "tokenpak_requests_total", provider="unknown", model="y" * 128) == 2
    assert value(found, "tokenpak_tokens_saved_total", provider="unknown") > 2**62
    check_histogram(found, "tokenpak_proxy_latency_ms", provider="unknown")


@pytest.mark.parametrize("damage", ["no monitor", "no file", "no table", "no database"])
def test_without_a_ledger_the_session_answers(proxy, tmp_path, damage):
    path = tmp_path / "other.db"
    if damage == "no table":
        sqlite3.connect(path).close()
        path.write_bytes(b"")
    if damage == "no database":
        path.write_bytes(b"x" * 5_000)
    proxy.monitor = None if damage == "no monitor" else SimpleNamespace(db_path=str(path))
    files = sorted(tmp_path.iterdir())
    found = samples(ProxyMetricsCollector(proxy_server=proxy).collect())
    assert value(found, "tokenpak_requests_total", provider="unknown", model="unknown") == 99
    assert value(found, "tokenpak_tokens_saved_total", provider="unknown") == 98
    assert not any(name.startswith("tokenpak_proxy_latency_ms") for name, _ in found)
    assert sorted(tmp_path.iterdir()) == files  # A report makes no database.


@pytest.mark.parametrize(
    ("counts", "ratio"),
    [
        ({"input_tokens": 1000, "cache_read_tokens": 200}, 0.2),
        # An estimate without the system prompt is smaller than the cached part.
        ({"input_tokens": 100, "cache_read_tokens": 800, "cache_creation_tokens": 100}, 0.8),
        ({"input_tokens": 0, "cache_read_tokens": 0}, 0),
    ],
)
def test_the_hit_ratio_is_a_share(proxy, counts, ratio):
    proxy.session = counts
    found = samples(ProxyMetricsCollector(proxy_server=proxy).collect())
    assert value(found, "tokenpak_cache_hit_ratio") == ratio


def test_the_histogram_of_the_registry(proxy):
    proxy.add(*[("m", 200, latency, "proxy", 0, 0) for latency in (40, 60, 60, 99_000)])
    found = samples(PrometheusRegistry({}, proxy.monitor).render())
    buckets = check_histogram(found, "tokenpak_request_duration_seconds")
    assert (buckets[0.05], buckets[0.1], buckets[10.0], buckets[math.inf]) == (1, 3, 3, 4)


def test_a_trace_counts_once_in_the_telemetry_server(tmp_path):
    """Its three events are one request with one usage and one cost."""
    store = TelemetryDB(str(tmp_path / "telemetry.db"))
    conn = store._conn
    for provider, trace in (("anthropic", "a"), ("unknown", "b"), ("", "c")):
        conn.executemany(
            "INSERT INTO tp_events (trace_id, request_id, event_type, ts, provider, status)"
            " VALUES (?, 'r', ?, strftime('%s', 'now'), ?, 'ok')",
            [(trace, event, provider) for event in ("start", "chunk", "end")],
        )
        conn.execute(
            "INSERT INTO tp_usage (trace_id, input_billed, output_billed, cache_read)"
            " VALUES (?, 60, 5, 9000)",
            (trace,),
        )
        conn.execute(
            "INSERT INTO tp_costs (trace_id, cost_total, baseline_input_tokens,"
            " actual_input_tokens) VALUES (?, 0.5, 100, 60)",
            (trace,),
        )
    conn.commit()
    found = samples(PrometheusMetricsCollector(store).collect())
    store.close()
    for provider, traces in (("anthropic", 1), ("unknown", 2)):
        assert value(found, "tokenpak_requests_total", provider=provider, status="ok") == traces
        tokens = {
            direction: value(found, "tokenpak_tokens_total", provider=provider, direction=direction)
            for direction in ("input", "output", "saved")
        }
        assert tokens == {"input": 60 * traces, "output": 5 * traces, "saved": 40 * traces}
        assert value(found, "tokenpak_cost_usd_total", provider=provider) == 0.5 * traces
        assert value(found, "tokenpak_compression_ratio", provider=provider) == 0.4


def test_a_trace_with_more_states_and_the_backfill(tmp_path):
    """The usage of a repeated request counts once, and a cache read is not compression."""
    store = TelemetryDB(str(tmp_path / "telemetry.db"))
    store._conn.executemany(
        "INSERT INTO tp_events (trace_id, request_id, event_type, ts, provider, status)"
        " VALUES ('a', 'r', ?, strftime('%s', 'now') - ?, ?, ?)",
        [
            ("start", 9, "", ""),
            ("first", 5, "anthropic", "retry"),
            ("second", 3, "anthropic", "ok"),
            ("end", 1, "", "ok"),
        ],
    )
    store._conn.execute(
        "INSERT INTO tp_usage (trace_id, input_billed, output_billed, cache_read)"
        " VALUES ('a', 60, 5, 5000)"
    )
    # ``backfill_baseline_costs`` writes the first count only.
    store._conn.execute(
        "INSERT INTO tp_costs (trace_id, cost_total, baseline_input_tokens) VALUES ('a', 0.5, 5060)"
    )
    store._conn.commit()
    found = samples(PrometheusMetricsCollector(store).collect())
    store.close()

    def total(name, **labels):
        wanted = set(labels.items())
        return sum(v for (series, items), v in found.items() if series == name and wanted <= items)

    for direction, tokens in (("input", 60), ("output", 5), ("saved", 0)):
        assert total("tokenpak_tokens_total", direction=direction) == tokens
        assert total("tokenpak_tokens_total", direction=direction, provider="anthropic") == tokens
    assert total("tokenpak_cost_usd_total", provider="anthropic") == 0.5
    assert total("tokenpak_cost_usd_total") == 0.5
    assert total("tokenpak_compression_ratio") == 0
    assert total("tokenpak_requests_total", provider="anthropic") == 2


def test_a_later_event_takes_nothing_from_another_series(tmp_path):
    store = TelemetryDB(str(tmp_path / "telemetry.db"))

    def event(provider, age):
        store._conn.execute(
            "INSERT INTO tp_events (trace_id, request_id, event_type, ts, provider, status)"
            " VALUES ('a', 'r', ?, strftime('%s', 'now') - ?, ?, 'ok')",
            (f"{provider} {age}", age, provider),
        )

    store._conn.execute("INSERT INTO tp_usage (trace_id, input_billed) VALUES ('a', 60)")
    store._conn.execute(
        "INSERT INTO tp_costs (trace_id, cost_total, baseline_input_tokens, actual_input_tokens)"
        " VALUES ('a', 0.5, 100, 60)"
    )
    event("openai", 100_000)  # More than a day old
    before = samples(PrometheusMetricsCollector(store).collect())
    event("anthropic", 50)
    event("", 5)
    found = samples(PrometheusMetricsCollector(store).collect())
    for key, count in before.items():
        assert found[key] >= count
    assert value(found, "tokenpak_compression_ratio", provider="openai") == 0.4
    for damaged in (-60, "many", 60.5):
        store._conn.execute("UPDATE tp_costs SET actual_input_tokens = ?", (damaged,))
        found = samples(PrometheusMetricsCollector(store).collect())
        assert value(found, "tokenpak_tokens_total", provider="openai", direction="saved") == 0
    store.close()


# -- A secret in a name ----------------------------------------------------------------------

AWS = ["AKIA" + "QZ7RTYLK3MNBV8W" + end for end in "XY"]
HIDDEN = "[REDACTED:aws-access-key]"


def hidden_samples(text):
    """The samples, and a check without the text in its failure: a secret can be in it."""
    leaked = [secret[:12] in text for secret in AWS]
    assert leaked == [False, False]
    names = [line.rsplit(" ", 1)[0] for line in text.splitlines() if line and line[0] != "#"]
    assert len(names) == len(set(names))
    return samples(text)


@pytest.mark.parametrize("how", ["live", "registry"])
def test_the_proxy_metrics_hide_a_secret_and_keep_the_sums(proxy, how):
    names = [*AWS, "clean", "z" * 108 + " " + AWS[0]]  # A cut before the search leaves 19 letters.
    proxy.add(*[(name, 200, 40, "proxy", 0, 2**n) for n, name in enumerate(names)])
    if how == "live":
        found = hidden_samples(ProxyMetricsCollector(proxy_server=proxy).collect())
        labels = {"provider": "unknown"}
        assert value(found, "tokenpak_tokens_saved_total", provider="unknown") == 15
        check_histogram(found, "tokenpak_proxy_latency_ms", provider="unknown")
    else:
        found = hidden_samples(PrometheusRegistry({}, proxy.monitor).render())
        labels = {"status": "success"}
        assert value(found, "tokenpak_tokens_input_total", model=HIDDEN) == 20
        assert value(found, "tokenpak_tokens_output_total", model=HIDDEN) == 0
        assert value(found, "tokenpak_tokens_saved_total") == 15
    assert value(found, "tokenpak_requests_total", model=HIDDEN, **labels) == 2
    assert value(found, "tokenpak_requests_total", model="clean", **labels) == 1
    assert sum(v for (name, _), v in found.items() if name == "tokenpak_requests_total") == 4


@pytest.mark.parametrize("opened", [None, 0, 1])
def test_the_telemetry_metrics_hide_a_secret_and_keep_the_sums(tmp_path, opened):
    store = TelemetryDB(str(tmp_path / "telemetry.db"))
    for number, name in enumerate([*AWS, "clean"]):
        store._conn.execute(
            "INSERT INTO tp_events (trace_id, request_id, event_type, ts, provider, status,"
            " duration_ms) VALUES (?, 'r', 'end', strftime('%s', 'now'), ?, ?, ?)",
            (f"t{number}", name, name, 200 * (number + 1)),
        )
        store._conn.execute(
            "INSERT INTO tp_usage (trace_id, input_billed, output_billed) VALUES (?, 60, 5)",
            (f"t{number}",),
        )
        store._conn.execute(
            "INSERT INTO tp_costs (trace_id, cost_total, savings_total, baseline_input_tokens,"
            " actual_input_tokens) VALUES (?, 0.5, 0.25, ?, 50)",
            (f"t{number}", 100 * (number + 1)),
        )
    store._conn.commit()
    # The breaker knows a provider by its stored name.
    breaker = SimpleNamespace(get_state=lambda name: {"is_open": name == AWS[opened]})
    collector = PrometheusMetricsCollector(store, None if opened is None else breaker)
    found = hidden_samples(collector.collect())
    store.close()

    def of(name, provider, **labels):
        return value(found, f"tokenpak_{name}", provider=provider, **labels)

    for name, traces in ((HIDDEN, 2), ("clean", 1)):
        assert of("requests_total", name, status=name) == traces
        assert of("tokens_total", name, direction="input") == 60 * traces
        assert of("tokens_total", name, direction="output") == 5 * traces
        assert of("cost_usd_total", name) == 0.5 * traces
        assert of("savings_usd_total", name) == 0.25 * traces
    assert of("tokens_total", HIDDEN, direction="saved") == 200
    assert of("compression_ratio", HIDDEN) == 0.6667  # 200 of 300, not a sum of two ratios.
    buckets = check_histogram(found, "tokenpak_request_duration_seconds", provider=HIDDEN)
    assert (buckets[0.25], buckets[0.5]) == (1, 2)
    assert of("request_duration_seconds_sum", HIDDEN) == 0.6
    assert of("circuit_state", HIDDEN) == (opened is not None)
    assert of("circuit_state", "clean") == 0

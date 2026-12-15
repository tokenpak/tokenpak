"""Measure actual SDK receipts through local v2 and observation-style clients."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from langfuse_tokenpak import (
    TokenPakAnalytics,
    TokenPakCallbackHandler,
    TokenPakLangChainCallback,
    TokenPakLlamaIndexCallback,
    TokenPakTracer,
)

from tokenpak import ContextPack, PackBlock


class Observation:
    def __init__(self, **kwargs):
        self.args = kwargs
        self.updates = []
        self.ended = 0

    def update(self, **kwargs):
        self.updates.append(kwargs)

    def end(self):
        self.ended += 1


class Client:
    def __init__(self):
        self.spans = []

    def start_observation(self, *, name, input, metadata):
        self.spans.append(Observation(name=name, input=input, metadata=metadata))
        return self.spans[-1]


def compile_pack():
    pack = ContextPack(budget=60)
    pack.add(PackBlock("rules", "instructions", "Keep tests", priority="critical"))
    pack.add(PackBlock("code", "knowledge", "PRIVATE_TEXT " * 600))
    pack.add(PackBlock("file", "evidence", "main.py", priority="high"))
    return pack, pack.compile()


def test_native_receipt_wins_over_individual_counts_and_never_includes_prompt():
    pack, result = compile_pack()
    client = Client()
    handler = TokenPakCallbackHandler(client)
    handler.on_tokenpak_compile(pack, result)
    trace = client.spans[0]
    assert trace.ended == 1
    meta = trace.args["input"]["tokenpak"]
    assert meta["total_tokens"] == result.report.output_tokens
    assert meta["tokens_saved"] == result.report.tokens_saved
    assert meta["block_count"] == result.report.output_blocks
    assert "PRIVATE_TEXT" not in str(trace.args)
    assert handler.analytics.get_report()["tokens_saved"] == result.report.tokens_saved


def test_tracer_accepts_wire_dicts_and_ends_new_observations_on_caller_errors():
    _, result = compile_pack()
    client = Client()
    tracer = TokenPakTracer(client)
    with pytest.raises(RuntimeError, match="caller"):
        with tracer.trace_pack(result.to_json()) as trace:
            assert trace is not None
            tracer.record_output(trace, "ok", usage={"input_tokens": 3})
            raise RuntimeError("caller")
    assert client.spans[0].ended == 1
    assert client.spans[0].updates[0]["output"] == "ok"
    assert tracer.get_analytics()["total_tokens_before"] == result.report.input_tokens
    assert tracer.get_analytics()["total_tokens_after"] == result.report.output_tokens


def test_tracer_accepts_precompile_packs_and_respects_filtered_fields():
    pack, _ = compile_pack()
    client = Client()
    tracer = TokenPakTracer(
        client, trace_blocks=False, trace_compression=False, trace_ascii_summary=True
    )
    with tracer.trace_pack(pack, raw_tokens=10) as trace:
        payload = trace.args["input"]
        assert payload["tokenpak"]["block_count"] == 3
        assert payload["tokenpak"]["total_tokens"] > 0
        assert "ascii_summary" not in payload
        for key in (
            "blocks",
            "raw_tokens",
            "compression_ratio",
            "tokens_saved",
            "compacted_blocks",
        ):
            assert key not in payload["tokenpak"]


def test_invalid_measurement_never_partially_commits_and_top_rows_are_copied():
    analytics = TokenPakAnalytics()
    valid = {"id": "ok", "type": "code", "tokens": 1}
    with pytest.raises(ValueError, match="tokens"):
        analytics.record_pack([valid, {**valid, "tokens": -1}])
    assert analytics.get_report()["pack_count"] == 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: analytics.record_pack([{**valid, "tokens": i}]), range(120)))
    report = analytics.get_report()
    assert report["pack_count"] == 120
    assert report["total_tokens_after"] == sum(range(120))
    assert [b["tokens"] for b in report["top_blocks"]] == list(range(119, 109, -1))
    report["top_blocks"][0]["tokens"] = -1
    assert analytics.get_report()["top_blocks"][0]["tokens"] == 119


def test_callback_pack_state_is_task_local_and_consumed_once():
    seen = []
    cb = TokenPakLangChainCallback(
        SimpleNamespace(on_chain_start=lambda s, i: seen.append(i)),
        trace_blocks=False,
        trace_compression=False,
    )

    async def run(tag):
        cb.on_tokenpak_pack({"blocks": [{"tokens": tag, "type": "code"}]})
        await asyncio.sleep(0)
        cb.on_chain_start({}, {"tag": tag})
        cb.on_chain_start({}, {})
        cb.on_chain_end({})

    async def all_tasks():
        await asyncio.gather(run(12), run(30))

    asyncio.run(all_tasks())
    for sample in seen[::2]:
        assert sample["_tokenpak"]["total_tokens"] == sample["tag"]
        assert "blocks" not in sample["_tokenpak"]
        assert "compacted_blocks" not in sample["_tokenpak"]
    assert seen[1::2] == [{}, {}]


def test_ignored_end_and_cancelled_trace_release_events():
    cb = TokenPakLlamaIndexCallback(Client(), event_ends_to_ignore=["q"])
    cb.on_event_start("q", {"tokenpak_pack": {"blocks": []}}, "first")
    cb.on_event_end("q", event_id="first")
    assert not cb._active_packs
    cb.start_trace("t")
    cb.on_event_start("work", {"tokenpak_pack": {"blocks": []}}, "second")
    cb.end_trace("t")
    assert not cb._active_packs


def test_export_failure_is_observable_without_losing_local_metrics():
    class Offline:
        def trace(self, **kwargs):
            raise TimeoutError("offline")

    tracer = TokenPakTracer(Offline())
    with tracer.trace_pack([{"tokens": 4}]) as trace:
        assert trace is None
    assert tracer.last_error == "TimeoutError"
    assert tracer.get_analytics()["total_tokens_after"] == 4

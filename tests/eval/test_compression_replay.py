# SPDX-License-Identifier: Apache-2.0
"""``scripts/eval/compression_replay.py``: what shorter tool outputs cost and save."""

from __future__ import annotations

import copy
import json
import socket
from pathlib import Path

import pytest

from scripts.eval import compression_replay as replay
from scripts.eval.compression_replay import Output, Policy, Request, Run, Task
from tokenpak.models._cache_pricing import RateTable
from tokenpak.telemetry.pricing_rates import calculate_request_cost

OPUS = "claude-opus-5-5"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_args, **_options):
        raise AssertionError("the replay must not use a network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def task(size=8_000, kept=500, *, turns=10, model=OPUS, needed=False, new="write_5m", **more):
    """One large output in the second request. The prompt only grows."""
    requests = [Request(output=100, **{new: 10_000})]
    for turn in range(1, turns):
        tokens = size if turn == 1 else 0
        before = requests[-1].prompt if new != "uncached" else 0
        added = {new: 200 + tokens + (requests[-1].prompt if new == "uncached" else 0)}
        requests.append(Request(read=before, output=100, **added))
        if tokens:
            output = {"tool": "Bash", "kind": "text", "ok": True, **more}
            end = requests[-1].prompt
            requests[-1].outputs = [
                Output(tokens=tokens, kept=kept, end=end, needed=needed, **output)
            ]
    return Task("one", model, Run(requests, True))


def run(one: Task, **policy) -> replay.Result:
    return replay.replay(one, Policy(**policy), RateTable())


# ── The prices ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("model", [OPUS, "gpt-6.2-sol", "gemini-3.5-pro"])
def test_the_baseline_has_the_prices_of_the_catalog(model):
    one = task(model=model)
    one.baseline.requests[0].write_1h = 3_000
    expected = sum(
        calculate_request_cost(
            model,
            r.uncached,
            r.read,
            r.write_5m + r.write_1h,
            r.output,
            cache_creation_5m_tokens=r.write_5m,
            cache_creation_1h_tokens=r.write_1h,
        )
        for r in one.baseline.requests
    )
    assert run(one).baseline_usd == pytest.approx(expected, abs=1e-5)


def test_reasoning_has_the_price_of_output():
    one, other = task(), task()
    one.baseline.requests[0].reasoning = 500
    other.baseline.requests[0].output += 500
    assert run(one).baseline_usd == pytest.approx(run(other).baseline_usd)


@pytest.mark.parametrize(
    ("new", "price"), [("write_5m", "write_5m"), ("write_1h", "write_1h"), ("uncached", "input")]
)
def test_a_shortened_output_is_written_once_less_and_read_less_later(new, price):
    found = run(task(new=new))
    rates = RateTable().rates(OPUS, 1_000)
    later = rates.input if new == "uncached" else rates.read
    assert found.saving * 1e6 == pytest.approx(7_500 * (getattr(rates, price) + 8 * later))
    assert (found.shortened, found.removed_tokens) == (1, 7_500)


def test_a_smaller_prompt_can_have_the_lower_price_step():
    """Claude Haiku 5.5 costs more above 100,000 tokens."""
    one = task(size=60_000, kept=0, model="claude-haiku-5-5")
    for request in one.baseline.requests[1:]:
        request.read += 40_000
        for output in request.outputs:
            output.end += 40_000
    rates = RateTable().rates("claude-haiku-5-5", 120_000)
    low = RateTable().rates("claude-haiku-5-5", 50_000)
    assert low.read < rates.read
    assert run(one).saving * 1e6 > 60_000 * (rates.write_5m + 8 * rates.read) * 1.2


def claude_code(*, turns=10, small=600, needed=False, new="write_1h") -> Task:
    """As Claude Code records it: the last 2 tokens of a prompt are never in the cache."""
    requests = [Request(uncached=2, output=100, **{new: 20_000})]
    for turn in range(1, turns):
        last, size = requests[-1].prompt, small + (8_000 if turn == 1 else 0)
        requests.append(Request(read=last - 2, uncached=2, output=100, **{new: size}))
        if turn == 1:
            end = requests[-1].prompt
            requests[-1].outputs = [Output("Bash", "text", True, 8_000, 500, end, needed)]
    return Task("one", OPUS, Run(requests, True))


@pytest.mark.parametrize("new", ["write_5m", "write_1h"])
@pytest.mark.parametrize("small", [100, 600, 3_000, 9_000])
def test_the_last_tokens_of_a_prompt_are_not_cached(new, small):
    """The output ends 2 tokens after the cached part. All other tokens of it are read."""
    found = run(claude_code(new=new, small=small))
    rates = RateTable().rates(OPUS, 1_000)
    write = getattr(rates, new)
    later = 7_498 * rates.read + 2 * write + 7 * 7_500 * rates.read
    assert found.saving * 1e6 == pytest.approx(7_500 * write + later, rel=1e-6)


def test_a_question_with_uncached_last_tokens():
    without, asked = run(claude_code()), run(claude_code(needed=True))
    rates = RateTable().rates(OPUS, 1_000)
    part = 100 + 4_096
    cost = (28_602 - 7_500) * rates.read + part * rates.write_1h + 100 * rates.output
    assert (without.saving - asked.saving) * 1e6 == pytest.approx(cost + 8 * part * rates.read)


def test_an_expired_cache_writes_the_short_output_again():
    one = task()
    late = one.baseline.requests[6]
    late.write_5m, late.read = late.prompt, 0
    rates = RateTable().rates(OPUS, 1_000)
    more = 7_500 * (rates.write_5m - rates.read)
    assert (run(one).saving - run(task()).saving) * 1e6 == pytest.approx(more)


def test_after_a_compaction_the_output_is_gone():
    one = task()
    one.baseline.requests += [Request(write_5m=5_000, read=10_000), Request(read=19_000)]
    assert run(one).saving == pytest.approx(run(task()).saving)


# ── Losing the cached prompt ─────────────────────────────────────────────────


def test_a_change_in_the_history_costs_more_than_it_saves():
    one = task(size=2_000, kept=1_000, turns=12)
    for request in one.baseline.requests[1:]:  # A long prompt after the output.
        request.read += 80_000 if not request.outputs else 0
    now, late = run(one), run(one, in_history=5)
    assert now.saving > 0 > late.saving
    rates = RateTable().rates(OPUS, 1_000)
    lost = 80_000 * (rates.write_5m - rates.read) / 1e6
    assert late.saving < -0.95 * lost
    tasks = [copy.deepcopy(one) for _ in range(40)]
    report = replay.evaluate(tasks, Policy(in_history=5))
    assert report["verdict"] == "NO-GO"
    assert report["usd"]["saving_share"] < 0 and report["break_even_recovery_rate"] == 0


def test_an_output_that_never_becomes_short_costs_and_counts_nothing():
    for turns in (3, 6):  # The output is in request 2. With 5 it would be short in request 7.
        found = run(task(turns=turns, needed=True), in_history=5)
        assert (found.saving, found.shortened, found.recoveries) == (0, 0, 0)
    assert run(task(turns=7, needed=True), in_history=5).recoveries == 1
    one = task(turns=4)  # The client made its history shorter before that.
    one.baseline.requests += [Request(write_5m=5_000), *(Request(read=5_000) for _ in range(8))]
    assert run(one, in_history=5).shortened == 0


def test_the_limit_is_for_shortening_at_once():
    reports = [replay.evaluate(replay.example(3), Policy(in_history=n)) for n in (0, 5)]
    limits = [report["usd"]["saving_share_limit"] for report in reports]
    assert limits[0] == limits[1] > reports[0]["usd"]["saving_share"]


def test_the_loss_of_the_cached_prompt_is_the_dearest_one():
    found, rates = run(task()), RateTable().rates(OPUS, 1_000)
    read = task().baseline.requests[-1].read - 7_500
    assert found.prefix_loss_usd * 1e6 == pytest.approx(read * (rates.write_5m - rates.read))


# ── Questions for a removed part ─────────────────────────────────────────────


def test_a_question_costs_a_whole_request():
    without = run(task())
    rates = RateTable().rates(OPUS, 1_000)
    prompt = 10_200 + 500
    for tokens, policy in ((100, {}), (150, {"call_tokens": 150})):  # The middle answer has 100.
        part = tokens + 4_096
        cost = prompt * rates.read + part * rates.write_5m + tokens * rates.output
        asked = run(task(needed=True), **policy)
        expected = cost + 8 * part * rates.read
        assert (without.saving - asked.saving) * 1e6 == pytest.approx(expected)
        assert asked.recoveries == 1 and without.recoveries == 0


def test_questions_can_cost_more_than_the_output():
    one = task(size=1_500, kept=700, needed=True)
    for request in one.baseline.requests:
        request.read += 60_000
    one.baseline.requests[1].outputs[0].end += 60_000
    assert run(one, recovery_rate=0.0).saving > 0 > run(one).saving


def test_the_break_even_rate_is_where_the_saving_is_zero():
    tasks = [task(size=4_000, kept=2_500, turns=3) for _ in range(3)]
    rate = replay.evaluate(tasks, Policy())["break_even_recovery_rate"]
    assert 0 < rate < 1
    total = sum(run(one, recovery_rate=rate).saving for one in tasks)
    assert total == pytest.approx(0, abs=1e-9)


# ── What is never shortened ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "more",
    [
        {"kind": "source"},
        {"kind": "diff"},
        {"kind": "structured"},
        {"kind": "image"},
        {"ok": False},
        {"tool": "Read"},
        {"tool": "Edit"},
        {"tool": "mcp__x__y"},
        {"size": 999, "kept": 10},
    ],
    ids=str,
)
def test_other_outputs_stay_as_they_are(more):
    found = run(task(**more))
    assert (found.saving, found.shortened) == (0, 0)
    assert run(task(**more), remove_all=True).saving == 0


def test_an_mcp_tool_counts_only_if_it_is_named():
    assert run(task(tool="mcp__x__y"), tools=("mcp__x__y",)).shortened == 1


def test_the_replay_does_not_change_the_trace():
    tasks = replay.example(3, needed=1)
    before = copy.deepcopy(tasks)
    replay.evaluate(tasks, Policy(in_history=2))
    assert tasks == before


# ── The verdict ──────────────────────────────────────────────────────────────


def failed_checks(report) -> list[str]:
    return [check["name"] for check in report["checks"] if not check["ok"]]


def test_go_needs_two_runs_with_the_same_goals():
    tasks = replay.with_second_run(replay.example(), Policy())
    report = replay.evaluate(tasks, Policy())
    assert (report["verdict"], failed_checks(report)) == ("GO", [])
    usd = report["usd"]
    assert usd["baseline_per_completed_task"] == pytest.approx(usd["baseline"] / 40)
    # A second run says the same as the computed one, if nothing else changes.
    computed = replay.evaluate(replay.example(), Policy())
    assert usd["candidate"] == pytest.approx(computed["usd"]["candidate"])
    assert failed_checks(computed) == [
        "completed tasks",
        "completed tasks that fail now",
        "saving for each completed task",
    ]


def test_a_failed_task_is_no_go_also_if_it_is_cheap():
    tasks = replay.with_second_run(replay.example(), Policy(), failed=1)
    report = replay.evaluate(tasks, Policy())
    assert failed_checks(report) == ["completed tasks"]
    usd = report["usd"]
    assert usd["candidate_per_completed_task"] == pytest.approx(usd["candidate"] / 39)


def test_the_report_of_two_runs_shows_only_what_was_measured():
    tasks = replay.with_second_run(replay.example(45), Policy(), failed=5)
    for number, one in enumerate(tasks):  # 5 others reach their goal only in the second run.
        one.baseline.completed = number < 40
        for request in one.candidate.requests:
            request.seconds *= 3
    report = replay.evaluate(tasks, Policy())
    values = {check["name"]: check["value"] for check in report["checks"]}
    assert values["completed tasks"] == "40, 40 before"
    assert values["recoveries"] == "a part of the second run"
    assert values["completed tasks that fail now"] == "5"
    assert failed_checks(report) == ["completed tasks that fail now"]
    assert report["shortened_outputs"] is report["removed_tokens"] is None
    assert report["added_seconds_per_task"] == {"p50": 160.0, "p95": 160.0}
    text = replay.markdown(report)
    assert "Shortened outputs: not measured." in text and "160.00 s in the middle" in text
    assert report["usd"]["saving_share_limit"] is None


def test_another_cache_lifetime_is_no_saving():
    tasks = replay.example(40)
    for one in tasks:
        requests = copy.deepcopy(one.baseline.requests)
        one.candidate = Run(requests, True)  # The same tokens, written for 5 minutes.
        for request in one.baseline.requests:
            request.write_5m, request.write_1h = 0, request.write_5m
    report = replay.evaluate(tasks, Policy())
    assert report["usd"]["saving_share"] > 0.1
    assert failed_checks(report) == ["tasks with another cache lifetime"]


def test_the_report_shows_what_is_left_out():
    tasks = [task(kind=kind) for kind in ("text", "source", "source")] + [task(ok=False)]
    tasks.append(task(tool="Read", kind="source"))
    report = replay.evaluate(tasks, Policy())
    expected = {"text": 8_000, "source": 16_000, "failed": 8_000}
    assert {k: n for k, n in report["output_tokens_by_kind"].items() if n} == expected
    assert "shorter): text 25%, source 50%, failed 25%." in replay.markdown(report)


def test_the_limit_counts_only_the_computed_tasks():
    tasks = [*replay.example(2), *replay.with_second_run(replay.example(2), Policy())]
    limit = replay.evaluate(tasks, Policy())["usd"]["saving_share_limit"]
    expected = replay.evaluate(replay.example(2), Policy())["usd"]["saving_share_limit"]
    assert limit == pytest.approx(expected)


def test_few_tasks_and_small_savings_are_no_go():
    tasks = replay.with_second_run(replay.example(29), Policy())
    assert failed_checks(replay.evaluate(tasks, Policy())) == ["tasks", "completed tasks"]
    tasks = replay.with_second_run(replay.example(40), Policy())
    for number, one in enumerate(tasks):  # 29 of 40 reach their goal in both runs.
        one.baseline.completed = one.candidate.completed = number < 29
    assert failed_checks(replay.evaluate(tasks, Policy())) == ["completed tasks"]
    small = [task(size=1_000, kept=900, turns=30) for _ in range(40)]
    for number, one in enumerate(small):
        one.id = str(number)
    report = replay.evaluate(replay.with_second_run(small, Policy()), Policy())
    assert "saving for each completed task" in failed_checks(report)


def test_outputs_without_a_known_need_are_no_go():
    report = replay.evaluate(replay.example(40, needed=0), Policy())
    assert "recoveries" not in failed_checks(report)
    unknown = replay.example(40)
    unknown[0].baseline.requests[1].outputs[0].needed = None
    report = replay.evaluate(unknown, Policy())
    assert "recoveries" in failed_checks(report)
    assert "recoveries" not in failed_checks(replay.evaluate(unknown, Policy(recovery_rate=0.1)))
    assert "recoveries" in failed_checks(replay.evaluate(unknown, Policy(recovery_rate=0.9)))


# ── The trace ────────────────────────────────────────────────────────────────


def test_the_trace_comes_back_the_same():
    tasks = replay.with_second_run(replay.example(2, needed=1), Policy())
    data = json.loads(json.dumps(replay.dump_trace(tasks)))
    assert replay.parse_trace(data) == tasks


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(schema="other"),
        lambda d: d.update(tasks=[]),
        lambda d: d.update(tasks=5),
        lambda d: d["tasks"].append(d["tasks"][0]),
        lambda d: d["tasks"][0].update(model="no-such-model"),
        lambda d: d["tasks"][0].update(candidate=[1]),
        lambda d: d["tasks"][0].update(candidate={}),
        lambda d: d["tasks"][0].update(candidate=False),
        lambda d: d["tasks"][0].update(candidate={"requests": [{}]}),
        lambda d: d["tasks"][0].update(candidate={"requests": [{"cache_read": 5, "read": 1}]}),
        lambda d: d["tasks"][0]["baseline"]["requests"][1].pop("read"),
        lambda d: d["tasks"][0]["baseline"]["requests"][1].pop("output"),
        lambda d: d["tasks"][0]["baseline"]["requests"][1].pop("write_1h"),
        lambda d: d["tasks"][0].update(note="x"),
        lambda d: d.update(note="x"),
        lambda d: d["tasks"][0]["baseline"].update(complete=True),
        lambda d: d["tasks"][0]["baseline"]["requests"][0].update(seconds=1),
        lambda d: d["tasks"][0]["baseline"]["requests"][1]["outputs"][0].update(size=1),
        lambda d: d["tasks"][0]["baseline"].update(requests=[]),
        lambda d: d["tasks"][0]["baseline"].update(completed=1),
        lambda d: d["tasks"][0]["baseline"]["requests"][0].update(read=-1),
        lambda d: d["tasks"][0]["baseline"]["requests"][0].update(read=1.5),
        lambda d: d["tasks"][0]["baseline"]["requests"][0].update(read=True),
        lambda d: d["tasks"][0]["baseline"]["requests"][0].update(read=10**400),
        lambda d: d["tasks"][0]["baseline"]["requests"][1]["outputs"][0].update(kept=10**6),
        lambda d: d["tasks"][0]["baseline"]["requests"][1]["outputs"][0].update(end=1),
        lambda d: d["tasks"][0]["baseline"]["requests"][1]["outputs"][0].update(kind="other"),
        lambda d: d["tasks"][0]["baseline"]["requests"][1]["outputs"][0].update(needed="no"),
        lambda d: d["tasks"][0]["baseline"]["requests"][1]["outputs"][0].pop("tokens"),
    ],
)
def test_a_wrong_trace_is_refused(tmp_path, change, capsys):
    data = replay.dump_trace(replay.example(2))
    change(data)
    with pytest.raises(replay.TraceError):
        replay.parse_trace(data)
    path = tmp_path / "trace.json"
    path.write_text(json.dumps(data))
    assert replay.main([str(path)]) == 2
    assert capsys.readouterr().err.startswith("error: ")


# ── Sessions of Claude Code ──────────────────────────────────────────────────


def session(path: Path, *steps) -> Path:
    """*steps*: (tool, input, output text, is_error). The last answer says the last text."""
    lines, prompt = [], 5_000

    def add(kind, content, **more):
        when = f"2026-12-01T00:{len(lines):02}:00.000Z"
        message = {"role": kind, "content": content, **more}
        lines.append(json.dumps({"type": kind, "timestamp": when, "message": message}))

    def usage(new):
        return {
            "input_tokens": 2,
            "cache_creation_input_tokens": new,
            "cache_read_input_tokens": prompt,
            "cache_creation": {"ephemeral_1h_input_tokens": new, "ephemeral_5m_input_tokens": 0},
            "output_tokens": 50,
        }

    add("user", "do it")
    new = 100
    for number, step in enumerate(steps):
        if isinstance(step, str):
            add(
                "assistant",
                [{"type": "text", "text": step}],
                id="end",
                model=OPUS,
                usage=usage(new),
            )
            break
        tool, options, text, error = step
        call = {"type": "tool_use", "id": f"t{number}", "name": tool, "input": options}
        for part in ([{"type": "thinking", "thinking": "x"}], [call]):  # Two lines, one answer.
            add("assistant", part, id=f"m{number}", model=OPUS, usage=usage(new))
        prompt += new + 2
        result = {"type": "tool_result", "tool_use_id": f"t{number}", "content": text}
        add("user", [{**result, "is_error": error}])
        new = 60 + len(text) // 3
    path.write_text("not json\n" + "\n".join(lines) + "\n5\n", encoding="utf-8")
    return path


LOG = "\n".join(
    f"tests/unit/test_{chr(97 + i % 26) * 4}_{i}.py::case_{chr(97 + i % 7)} PASSED"
    for i in range(400)
)


def outputs(path: Path) -> list[Output]:
    found = replay.read_claude_code(path)
    assert found is not None
    return [output for request in found.baseline.requests for output in request.outputs]


def test_a_session_gives_counts_and_no_text(tmp_path, capsys):
    path = session(
        tmp_path / "secret-name.jsonl", ("Bash", {"command": "pytest"}, LOG, False), "ok"
    )
    found = replay.read_claude_code(path)
    assert [r.write_1h for r in found.baseline.requests] == [100, 60 + len(LOG) // 3]
    (output,) = outputs(path)
    assert (output.tool, output.kind, output.ok, output.needed) == ("Bash", "text", True, False)
    assert output.tokens == pytest.approx(len(LOG) / 3, rel=0.01)
    assert output.kept < output.tokens / 2
    trace = tmp_path / "trace.json"
    assert replay.main(["--claude-code", str(path), "--write-trace", str(trace)]) == 0
    capsys.readouterr()
    assert not any(word in trace.read_text() for word in ("secret", "pytest", "PASSED", "do it"))
    assert replay.main([str(trace), "--output", str(tmp_path / "report")]) == 0
    report = json.loads((tmp_path / "report" / "report.json").read_text())
    assert (report["verdict"], report["shortened_outputs"]) == ("NO-GO", 1)
    assert "NO-GO" in (tmp_path / "report" / "report.md").read_text()


NAME = LOG.split()[2 * 200]  # tests/unit/test_ssss_200.py::case_e, in the removed part


@pytest.mark.parametrize(
    ("said", "needed"),
    [
        (f"See {NAME} now", True),
        (f"The slow one is {NAME}.", True),
        ("Look into test_ssss_200.py, please", True),
        (f"See {LOG.split()[-2]} now", False),  # The end stays.
        ("All completed, nothing Interesting. COMPLETED", False),  # Usual words.
    ],
)
def test_a_later_answer_with_a_removed_name_needs_the_output(tmp_path, said, needed):
    log = f"{LOG}\n".replace(NAME, f"{NAME} completed Interesting COMPLETED")
    path = session(tmp_path / "s.jsonl", ("Bash", {"command": "pytest"}, log, False), said)
    assert [output.needed for output in outputs(path)] == [needed]


@pytest.mark.parametrize(
    "call",
    [
        ("Bash", {"command": f'pytest "{NAME}" -x'}),
        ("Bash", {"command": f"cd x\n{NAME}"}),
        ("Read", {"file_path": "C:\\x\\tests\\unit\\test_ssss_200.py"}),
        ("Edit", {"edits": [{"old": ["test_ssss_200.py:12"]}]}),
    ],
    ids=str,
)
def test_a_later_tool_call_with_a_removed_name(tmp_path, call):
    first = ("Bash", {"command": "pytest"}, LOG, False)
    path = session(tmp_path / "s.jsonl", first, (*call, "done", False), "ok")
    assert [output.needed for output in outputs(path)] == [True, None]


def test_odd_lines_are_left_out(tmp_path):
    path = session(tmp_path / "s.jsonl", ("Bash", {"command": "pytest"}, LOG, False), "ok")
    expected = outputs(path)
    good = path.read_text(encoding="utf-8").splitlines()
    when = {"timestamp": "2026-12-01T00:00:00Z"}
    usage = {"input_tokens": "5", "cache_creation": [], "output_tokens": None}
    call = {"type": "tool_use", "id": [1], "input": ["x", 5, None]}
    odd = [
        {"type": "assistant", "message": {"content": "text", "usage": usage}, **when},
        {"type": "assistant", "message": {"content": [call, "x"], "usage": 5}, **when},
        {"type": "assistant", "message": {"content": [call], "usage": {"input_tokens": 0}}, **when},
        {"type": "user", "message": {"content": 5}, **when},
        {"type": "user", "message": {"content": [5, {"type": "text", "text": None}]}, **when},
        {"type": "user", "message": "x", **when},
        {"type": ["user"], "message": {}, **when},
        {"type": "user", "message": {"content": "x"}, "timestamp": 5},
        {"type": "user", "message": {"content": "x"}, "timestamp": "0001-01-01T00:00:00"},
        {"type": "assistant", "message": {"usage": {"input_tokens": 10**400}}, **when},
        {"type": "assistant", "message": {"usage": {"input_tokens": 10**12}}, **when},
    ]
    nested = {"type": "assistant", "message": {"content": [{**call, "input": "@"}]}, **when}
    deep = [json.dumps(nested).replace('"@"', "[" * n + "]" * n) for n in (900, 3_000)]
    lines = ["[" * 100_000, *deep, *map(json.dumps, odd), *good]
    path.write_text("\n".join(lines), encoding="utf-8")
    assert outputs(path) == expected


def test_two_sessions_with_one_file_name(tmp_path):
    files = []
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        call = ("Bash", {"command": "pytest"}, LOG, False)
        files.append(str(session(tmp_path / name / "s.jsonl", call, "ok")))
    trace = tmp_path / "trace.json"
    assert replay.main(["--claude-code", *files, "--write-trace", str(trace)]) == 0
    assert replay.main([str(trace)]) == 0


def test_a_subagent_file_from_its_own_folder(tmp_path, monkeypatch):
    for name, count in (("subagents", 1), ("other", 0)):
        (tmp_path / name).mkdir()
        call = ("Bash", {"command": "pytest"}, LOG, False)
        path = session(tmp_path / name / "agent-1.jsonl", call, "ok")
        text = path.read_text(encoding="utf-8").replace('{"type"', '{"isSidechain": true, "type"')
        path.write_text(text, encoding="utf-8")
        monkeypatch.chdir(tmp_path / name)
        assert bool(replay.read_claude_code(Path("agent-1.jsonl"))) == bool(count)


@pytest.mark.parametrize(
    ("tool", "command", "text", "kind"),
    [
        ("Read", "", LOG, "source"),
        ("Grep", "", LOG, "source"),
        ("Bash", "cat a.py", LOG, "source"),
        ("Bash", "cd x && sed -n 1,20p a.py", LOG, "source"),
        ("Bash", "cd x\nhead a.py", LOG, "source"),
        ("Bash", "for f in *; do cat $f; done", LOG, "source"),
        ("Bash", "git -C x show HEAD:a.py", LOG, "source"),
        ("Bash", "rg word", LOG, "source"),
        ("PowerShell", "Get-Content a.py", LOG, "source"),
        ("PowerShell", "Get-ChildItem *.py | Get-Content", LOG, "source"),
        ("Bash", "ssh host cat a.py", LOG, "source"),
        ("Bash", "docker exec x cat a.py", LOG, "source"),
        ("Bash", "find . -name '*.py' | xargs cat", LOG, "source"),
        ("Bash", "find . | xargs head -5 a.py", LOG, "source"),
        ("Bash", "if true; then cat a.py; fi", LOG, "source"),
        ("Bash", "/bin/cat a.py", LOG, "source"),
        ("Bash", "/usr/bin/head a.py", LOG, "source"),
        ("Bash", "time A=1 sed p a.py", LOG, "source"),
        ("Bash", "A=1 tail a.py", LOG, "source"),
        ("Bash", "diff a.py b.py", LOG, "diff"),
        ("Bash", "ssh host 'cat a.py'", LOG, "source"),
        ("Bash", 'ssh host "sed -n 1,9p a.py"', LOG, "source"),
        ("Bash", "bash -c 'cat a.py'", LOG, "source"),
        ("PowerShell", 'pwsh -c "gc a.py"', LOG, "source"),
        ("Bash", "cat<a.py", LOG, "source"),
        ("Bash", "git cat-file -p HEAD:a.py", LOG, "source"),
        ("Bash", "timeout 5 head a.py", LOG, "source"),
        ("Bash", "cmd /c type a.py", LOG, "source"),
        ("Bash", "cat build.log", LOG, "text"),
        ("Bash", "tail -200 logs/build.log", LOG, "text"),
        ("Bash", "grep ERROR app.log", LOG, "text"),
        ("Bash", "cat build.log a.py", LOG, "source"),
        ("Bash", "make 2>&1 | cat", LOG, "text"),
        ("Bash", "pytest |& grep x", LOG, "text"),
        ("Bash", "make", "[INFO] start\n" + LOG, "text"),
        ("Bash", "make", "[1/240] start\n" + LOG, "text"),
        ("Bash", "make", '[{"a": 1}]', "structured"),
        ("Bash", "git " + "-c " * 5_000, LOG, "text"),
        ("Bash", "make |grep x", LOG, "text"),
        ("Bash", "make 2>&1 | sed s/a/b/ | awk 1", LOG, "text"),
        ("Bash", "npm run type check", LOG, "text"),
        ("Bash", "pytest concat.py catalog.py", LOG, "text"),
        ("Bash", "git diff", LOG, "diff"),
        ("Bash", "gh pr view", "diff --git a/x b/x\n" + LOG, "diff"),
        ("Bash", "gh api x", '{"a": 1}', "structured"),
        ("Bash", "pytest | tail -50", LOG, "text"),
        ("mcp__a__b", "", LOG, "text"),
    ],
)
def test_the_kind_of_an_output(tmp_path, tool, command, text, kind):
    path = session(tmp_path / "s.jsonl", (tool, {"command": command}, text, False), "ok")
    (output,) = outputs(path)
    assert output.kind == kind
    if kind != "text":
        assert output.kept == output.tokens


def test_an_error_and_an_image(tmp_path):
    image = [{"type": "text", "text": "x" * 9_000}, {"type": "image", "source": {}}]
    path = session(
        tmp_path / "s.jsonl",
        ("Bash", {"command": "make"}, LOG, True),
        ("mcp__a__b", {}, image, False),
        "ok",
    )
    one, two = outputs(path)
    assert not one.ok and two.kind == "image"


def test_a_file_without_requests(tmp_path, capsys):
    (tmp_path / "s.jsonl").write_text('{"type": "user"}\n[]\n{"type": "assistant", "message": 5}\n')
    assert replay.read_claude_code(tmp_path / "s.jsonl") is None
    assert replay.main(["--claude-code", str(tmp_path / "s.jsonl")]) == 2
    assert "no sessions" in capsys.readouterr().err


def test_a_file_that_cannot_be_read(tmp_path, capsys):
    for path in (tmp_path, tmp_path / "none.jsonl", tmp_path / "*.jsonl"):
        assert replay.main(["--claude-code", str(path)]) == 2
        assert capsys.readouterr().err.startswith("error: ")


def test_shorten():
    short, removed = replay.shorten("\n".join(f"step {n} of 900" for n in range(900)))
    assert short.splitlines() == ["step 0 of 900", "[898 similar lines]", "step 899 of 900"]
    assert len(removed.splitlines()) == 898
    lines = [f"line {'ghijklmnop'[n % 10] * (n // 10 + 1)}" for n in range(300)]
    lines[150] = "ERROR: here"
    short, removed = replay.shorten("\n".join(lines), 60)
    kept = short.splitlines()
    assert kept[:10] == lines[:10] and kept[-30:] == lines[-30:]
    assert kept[10:12] == ["[259 lines removed]", "ERROR: here"] and len(kept) == 42
    assert sorted(removed.splitlines() + [line for line in kept if line in lines]) == sorted(lines)
    assert replay.shorten("a\nb") == ("a\nb", "")
    for keep in range(1, 8):
        assert len(replay.shorten("\n".join(lines), keep)[0].splitlines()) <= keep + 1


# ── The command ──────────────────────────────────────────────────────────────


def test_self_test(tmp_path, capsys):
    assert replay.main(["--self-test", "--output", str(tmp_path)]) == 0
    reports = json.loads((tmp_path / "report.json").read_text())
    assert [report["verdict"] for report in reports.values()] == ["GO", "NO-GO", "NO-GO", "NO-GO"]
    text = (tmp_path / "report.md").read_text()
    assert text.count("# Shorter tool outputs: ") == 4
    assert json.dumps(reports) == json.dumps(json.loads(json.dumps(replay.self_test())))


def test_the_prices_of_another_model(tmp_path, capsys):
    path = tmp_path / "trace.json"
    path.write_text(json.dumps(replay.dump_trace(replay.example(2))))
    costs = []
    for more in ([], ["--price-as", "gpt-6.2-sol"]):
        assert replay.main([str(path), "--output", str(tmp_path), *more]) == 0
        costs.append(json.loads((tmp_path / "report.json").read_text())["usd"]["baseline"])
    assert costs[0] != costs[1]


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["a.json", "--self-test"],
        ["a.json", "--recovery-rate", "1.5"],
        ["a.json", "--recovery-rate", "nan"],
        ["a.json", "--min-tokens", "0"],
        ["a.json", "--keep-lines", "0"],
        ["a.json", "--in-history", "-1"],
    ],
)
def test_wrong_arguments(arguments):
    with pytest.raises(SystemExit) as error:
        replay.main(arguments)
    assert error.value.code == 2

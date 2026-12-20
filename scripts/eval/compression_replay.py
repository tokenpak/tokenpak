#!/usr/bin/env python3
"""Offline replay: do shorter tool outputs cost less for each completed task?

The input is a trace of recorded sessions with token counts and no text. For each task
there is the recorded run (the baseline) and a candidate in which large, successful
outputs of commands are shortened. The candidate is a second recorded run, or it is
computed from the baseline:

* Each recorded request says how many tokens the provider read from its cache, wrote to
  it, or took without a cache. A shortened output is no longer written once and no
  longer read in each later request.
* ``in_history`` shortens an output only some requests later. This changes the start of
  the prompt, so the provider must write everything after this place again.
* If the model needs a removed part, it asks for it: one more request with the whole
  prompt, one more answer, and the part stays in the prompt from then on.

The report compares the dollars for each completed task and says GO or NO-GO. The limits
are the constants below. Nothing here contacts a network or changes how TokenPak works.

    python scripts/eval/compression_replay.py --self-test
    python scripts/eval/compression_replay.py --claude-code ~/.claude/projects/x/*.jsonl \\
        --write-trace trace.json
    python scripts/eval/compression_replay.py trace.json --output report
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import statistics
import sys
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Sequence

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tokenpak.models import get_pricing  # noqa: E402
from tokenpak.models._cache_pricing import RateTable  # noqa: E402

SCHEMA = "tokenpak-compression-trace/1"

# The limits for GO. Each one must hold.
MIN_TASKS = 30
MIN_SAVING = 0.02  # of the dollars for each completed task
MAX_DEARER_TASKS = 0.25  # share of tasks that cost more
MAX_NEW_FAILURES = 0.05  # share of the completed tasks that fail in the second run
MAX_RECOVERY = 0.5  # share of the recovery rate at which the saving is zero
PREFIX_LOSSES = 0.05  # share of tasks that lose their whole cached prompt once

KINDS = ("text", "source", "diff", "structured", "image")
_PROMPT = ("uncached", "write_5m", "write_1h", "read")  # The four prices of a prompt.
_TOO_MANY = 10**12
ELIGIBLE_TOOLS = ("Bash", "PowerShell")


# --------------------------------------------------------------------------
# The trace
# --------------------------------------------------------------------------


@dataclass
class Output:
    """One tool output that a request sends for the first time."""

    tool: str
    kind: str
    ok: bool
    tokens: int
    kept: int  # tokens of the shortened form
    end: int  # where it ends in the prompt of this request, in tokens
    needed: Optional[bool] = None  # whether the model needs a removed part later


@dataclass
class Request:
    """One request with the counts of the provider."""

    uncached: int = 0
    write_5m: int = 0
    write_1h: int = 0
    read: int = 0
    output: int = 0
    reasoning: int = 0  # only if ``output`` does not have them
    seconds: float = 0.0
    outputs: list[Output] = field(default_factory=list)

    @property
    def prompt(self) -> int:
        return self.uncached + self.write_5m + self.write_1h + self.read


@dataclass
class Run:
    requests: list[Request]
    completed: Optional[bool] = None


@dataclass
class Task:
    id: str
    model: str
    baseline: Run
    candidate: Optional[Run] = None


class TraceError(ValueError):
    """The trace is not usable. The message says where."""


def _has_price(model: str) -> bool:
    info = get_pricing(model)
    return info is not None and info.source != "inferred"  # That one is a guess.


def _count(data: dict[str, Any], key: str, place: str, default: Any = 0) -> int:
    value = data.get(key, default)
    if type(value) is not int or not 0 <= value < _TOO_MANY:
        raise TraceError(f"{place}: {key} must be a whole number from 0")
    return value


def _flag(data: dict[str, Any], key: str, place: str) -> Optional[bool]:
    value = data.get(key)
    if value is not None and type(value) is not bool:
        raise TraceError(f"{place}: {key} must be true, false or null")
    return value


def _known(data: dict[str, Any], keys: str, place: str) -> None:
    """A wrong name would count as zero, and zero is cheap."""
    if unknown := sorted(set(map(str, data)) - set(keys.split())):
        raise TraceError(f"{place}: unknown: {', '.join(unknown)}")


def _items(data: dict[str, Any], key: str, place: str) -> list[dict[str, Any]]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise TraceError(f"{place}: {key} must be a list of objects")
    return value


def _output(data: dict[str, Any], prompt: int, place: str) -> Output:
    _known(data, "tool kind ok tokens kept end needed", place)
    tool, kind, ok = data.get("tool"), data.get("kind", "text"), data.get("ok", True)
    if not isinstance(tool, str) or kind not in KINDS or type(ok) is not bool:
        raise TraceError(f"{place}: tool, kind or ok is wrong")
    found = Output(
        tool=tool,
        kind=kind,
        ok=ok,
        tokens=_count(data, "tokens", place, None),
        kept=_count(data, "kept", place, data.get("tokens")),
        end=_count(data, "end", place, prompt),
        needed=_flag(data, "needed", place),
    )
    if found.kept > found.tokens or not found.tokens <= found.end <= prompt:
        raise TraceError(f"{place}: kept, tokens, end and the prompt do not fit together")
    return found


def _run(data: Any, place: str) -> Run:
    if not isinstance(data, dict):
        raise TraceError(f"{place}: an object is required")
    _known(data, "requests completed", place)
    requests = []
    for number, item in enumerate(_items(data, "requests", place), 1):
        here = f"{place}, request {number}"
        _known(item, f"{' '.join(_PROMPT)} output reasoning milliseconds outputs", here)
        request = Request()
        for key in (*_PROMPT, "output"):  # A count that is missing would look like a saving.
            setattr(request, key, _count(item, key, here, None))
        request.reasoning = _count(item, "reasoning", here)
        if not request.prompt:
            raise TraceError(f"{here}: the prompt has no tokens")
        request.seconds = _count(item, "milliseconds", here) / 1000
        request.outputs = [
            _output(entry, request.prompt, f"{here}, output {index}")
            for index, entry in enumerate(_items(item, "outputs", here), 1)
        ]
        requests.append(request)
    if not requests:
        raise TraceError(f"{place}: no requests")
    return Run(requests, _flag(data, "completed", place))


def parse_trace(data: Any) -> list[Task]:
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise TraceError(f"the trace must have the schema {SCHEMA}")
    _known(data, "schema tasks", "trace")
    tasks = []
    for number, item in enumerate(_items(data, "tasks", "trace"), 1):
        place = f"task {number}"
        _known(item, "id model baseline candidate", place)
        name, model = item.get("id"), item.get("model")
        if not isinstance(name, str) or not isinstance(model, str) or not _has_price(model):
            raise TraceError(f"{place}: id, or a model with a known price, is missing")
        candidate = item.get("candidate")
        tasks.append(
            Task(
                id=name,
                model=model,
                baseline=_run(item.get("baseline"), f"{place}, baseline"),
                candidate=None if candidate is None else _run(candidate, f"{place}, candidate"),
            )
        )
    if len({task.id for task in tasks}) != len(tasks) or not tasks:
        raise TraceError("the trace has no tasks, or two with one id")
    return tasks


def dump_trace(tasks: Iterable[Task]) -> dict[str, Any]:
    def run(value: Run) -> dict[str, Any]:
        requests = []
        for request in value.requests:
            always = (*_PROMPT, "output")
            entry = {key: item for key, item in asdict(request).items() if item or key in always}
            if seconds := entry.pop("seconds", 0):
                entry["milliseconds"] = round(seconds * 1000)
            requests.append(entry)
        return {"completed": value.completed, "requests": requests}

    return {
        "schema": SCHEMA,
        "tasks": [
            {
                "id": task.id,
                "model": task.model,
                "baseline": run(task.baseline),
                **({"candidate": run(task.candidate)} if task.candidate else {}),
            }
            for task in tasks
        ],
    }


# --------------------------------------------------------------------------
# The replay
# --------------------------------------------------------------------------


@dataclass
class Policy:
    """How the candidate shortens outputs, and what a recovery costs."""

    tools: tuple[str, ...] = ELIGIBLE_TOOLS
    min_tokens: int = 1_000
    in_history: int = 0  # 0: at once. Otherwise: so many requests later
    recovery_rate: Optional[float] = None  # None: ``needed`` of the trace
    remove_all: bool = False  # nothing stays of an output: the limit of every method
    recovery_tokens: int = 4_096  # one ranged read of 16 KiB
    call_tokens: Optional[int] = None  # the question; None: the middle answer of the task
    trim_seconds: float = 0.005

    def eligible(self, output: Output) -> bool:
        """Never source text, a diff, an error, an image or structured data."""
        return (
            output.ok
            and output.kind == "text"
            and output.tool in self.tools
            and output.tokens >= self.min_tokens
            and self.kept(output) < output.tokens
        )

    def kept(self, output: Output) -> int:
        return 0 if self.remove_all else output.kept


@dataclass
class Result:
    task: str
    baseline_usd: float
    candidate_usd: float
    baseline_completed: Optional[bool]
    candidate_completed: Optional[bool]
    measured: bool = False
    shortened: int = 0
    removed_tokens: int = 0
    recoveries: float = 0.0
    unknown_needs: int = 0
    prefix_loss_usd: float = 0.0  # the dearest single loss of the cached prompt
    added_seconds: float = 0.0

    @property
    def saving(self) -> float:
        return self.baseline_usd - self.candidate_usd


def _usd(prices: RateTable, model: str, request: Request | dict[str, float]) -> float:
    """The dollars for one request. The counts of a computed request can be fractions."""
    counts = request if isinstance(request, dict) else asdict(request)
    rates = prices.rates(model, int(sum(counts[key] for key in _PROMPT)))
    return (
        counts["uncached"] * rates.input
        + counts["write_5m"] * rates.write_5m
        + counts["write_1h"] * rates.write_1h
        + counts["read"] * rates.read
        + (counts["output"] + counts["reasoning"]) * rates.output
    ) / 1_000_000


def _new_kind(request: Request) -> str:
    """Where new tokens of this request are counted."""
    return "write_1h" if request.write_1h else "write_5m" if request.write_5m else "uncached"


def _remove(counts: dict[str, float], start: int, end: int, new: str) -> None:
    """Take the tokens from *start* to *end* off the prices that this place has.

    The places are those of the recorded prompt: first what the provider read from its
    cache, then the new tokens.
    """
    cached = max(0.0, min(end, counts["read_end"]) - start)
    counts["read"] = max(0.0, counts["read"] - cached)
    rest = end - start - cached
    for key in (new, "write_1h", "write_5m", "uncached"):
        taken = min(rest, counts[key])
        counts[key] -= taken
        rest -= taken


def replay(task: Task, policy: Policy, prices: RateTable) -> Result:
    runs = (task.baseline, task.candidate or task.baseline)
    result = Result(
        task=task.id,
        baseline_usd=math.fsum(_usd(prices, task.model, request) for request in runs[0].requests),
        candidate_usd=0.0,
        baseline_completed=runs[0].completed,
        candidate_completed=task.candidate.completed if task.candidate else None,
        measured=task.candidate is not None,
    )
    if task.candidate is not None:
        seconds = [math.fsum(request.seconds for request in run.requests) for run in runs]
        result.added_seconds = seconds[1] - seconds[0]
    question = policy.call_tokens
    if question is None:
        question = int(statistics.median(r.output + r.reasoning for r in task.baseline.requests))
    waiting: list[tuple[int, Output]] = []  # with the request that has the short form first
    removed: list[tuple[int, int]] = []  # start and end in the recorded prompt
    added: list[tuple[int, float]] = []  # parts that the model asked for: start, tokens
    costs: list[float] = []
    last = 0
    for index, request in enumerate(runs[1].requests):
        if request.prompt < 0.9 * last:  # The client made its history shorter.
            waiting, removed, added = [], [], []
        last = request.prompt
        counts: dict[str, float] = asdict(request)
        new = _new_kind(request)
        if task.candidate is None:
            found = filter(policy.eligible, request.outputs)
            waiting += [(index + policy.in_history, output) for output in found]
        shortened = [output for first, output in waiting if first == index]
        if policy.in_history and shortened:  # All after the first change is new again.
            lost = max(0.0, counts["read"] - min(o.end - o.tokens for o in shortened))
            counts["read"] -= lost
            counts[new] += lost
        counts["read_end"] = counts["read"]
        removed += [
            (output.end - output.tokens + policy.kept(output), output.end) for output in shortened
        ]
        for start, end in removed:
            _remove(counts, start, end, new)
        for start, tokens in added:
            # An earlier request wrote this part. It is in the cache if the place is.
            counts["read" if start < counts["read_end"] else new] += tokens
        costs.append(_usd(prices, task.model, counts))
        prompt = sum(counts[key] for key in _PROMPT)
        rates = prices.rates(task.model, int(prompt))
        again = {"write_5m": rates.write_5m, "write_1h": rates.write_1h, "uncached": rates.input}
        loss = counts["read"] * (again[new] - rates.read) / 1_000_000
        result.prefix_loss_usd = max(result.prefix_loss_usd, loss)

        for output in shortened:
            size = output.tokens - policy.kept(output)
            result.shortened += 1
            result.removed_tokens += size
            result.added_seconds += policy.trim_seconds
            result.unknown_needs += output.needed is None
            weight = policy.recovery_rate
            if weight is None:
                weight = float(output.needed is True)
            if not weight:
                continue
            # The model asks for the part: the same prompt, the question and the part.
            part = question + min(size, policy.recovery_tokens)
            extra = {**counts, "output": question, "reasoning": 0, "read": prompt}
            extra |= {"uncached": 0, "write_5m": 0, "write_1h": 0}
            if new == "uncached" and not request.read:  # No cache at all.
                extra |= {"read": 0, "uncached": prompt}
            extra[new] += part
            costs.append(weight * _usd(prices, task.model, extra))
            result.recoveries += weight
            result.added_seconds += weight * request.seconds
            added.append((output.end - output.tokens, weight * part))
    result.candidate_usd = math.fsum(costs)
    return result


# --------------------------------------------------------------------------
# The report
# --------------------------------------------------------------------------


def _percentile(values: Sequence[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def _per_completed(total: float, completed: Sequence[Optional[bool]]) -> Optional[float]:
    if None in completed or not any(completed):
        return None
    return total / sum(map(bool, completed))


def _lower_bound(results: Sequence[Result]) -> float:
    """The 5% limit of the mean saving for a task, from 2,000 samples with a fixed seed."""
    generator = random.Random(0)
    savings = [result.saving for result in results]
    means = [statistics.fmean(generator.choices(savings, k=len(savings))) for _ in range(2_000)]
    return _percentile(means, 0.05)


def _lifetimes(run: Run) -> set[str]:
    """Another lifetime of the cache has another price. This is no effect of shorter outputs."""
    return {key for key in ("write_5m", "write_1h") for r in run.requests if getattr(r, key)}


def _kinds(tasks: Iterable[Task], policy: Policy) -> dict[str, int]:
    """The output tokens of the tools of *policy*, by kind. Only ``text`` becomes shorter."""
    found = dict.fromkeys((*KINDS, "failed"), 0)
    for task in tasks:
        for output in (output for request in task.baseline.requests for output in request.outputs):
            if output.tool in policy.tools:
                found[output.kind if output.ok else "failed"] += output.tokens
    return found


def evaluate(tasks: Sequence[Task], policy: Policy) -> dict[str, Any]:
    prices = RateTable()
    results = [replay(task, policy, prices) for task in tasks]
    count = len(results)
    before = sum(result.baseline_usd for result in results)
    after = sum(result.candidate_usd for result in results)
    completed = [[r.baseline_completed for r in results], [r.candidate_completed for r in results]]
    each = [_per_completed(before, completed[0]), _per_completed(after, completed[1])]
    share = 1 - each[1] / each[0] if each[0] and each[1] is not None else None

    # Between no recovery and one for each output, the saving falls in a straight line, but
    # for prompts near a price step.
    computed = [task for task in tasks if task.candidate is None]
    computed_usd = sum(result.baseline_usd for result in results if not result.measured)

    def saving(**changed: Any) -> float:
        other = replace(policy, **changed)
        return sum(replay(task, other, prices).saving for task in computed)

    ends = [saving(recovery_rate=0.0), saving(recovery_rate=1.0)]
    most = saving(recovery_rate=0.0, remove_all=True, in_history=0) if computed else None
    shortened = sum(result.shortened for result in results)
    recovered = sum(result.recoveries for result in results)
    break_even = None
    if shortened:
        lost = ends[0] - ends[1]
        break_even = 0.0 if ends[0] <= 0 else 1.0 if ends[0] >= lost else ends[0] / lost
    rate = recovered / shortened if shortened else None
    unknown = sum(result.unknown_needs for result in results)
    if policy.recovery_rate is not None:
        unknown = 0

    losses = PREFIX_LOSSES * sum(result.prefix_loss_usd for result in results)
    deltas = [-result.saving for result in results]
    dearer = sum(delta > 1e-9 for delta in deltas) / count
    bound = _lower_bound(results)
    known = not any(None in column for column in completed)
    done = [sum(map(bool, column)) for column in completed]
    worse = sum(bool(one) and not two for one, two in zip(*completed))
    other_cache = sum(
        _lifetimes(task.baseline) != _lifetimes(task.candidate) for task in tasks if task.candidate
    )
    checks = [
        ("tasks", count >= MIN_TASKS, f"{count}", f"at least {MIN_TASKS}"),
        (
            "completed tasks",
            known and done[1] >= done[0] >= MIN_TASKS,
            f"{done[1]}, {done[0]} before" if known else "not measured",
            f"at least {MIN_TASKS}, and not fewer than before",
        ),
        (
            "completed tasks that fail now",
            known and worse <= MAX_NEW_FAILURES * done[0],
            f"{worse}" if known else "not measured",
            f"at most {MAX_NEW_FAILURES:.0%}",
        ),
        ("tasks with another cache lifetime", not other_cache, f"{other_cache}", "none"),
        (
            "saving for each completed task",
            share is not None and share >= MIN_SAVING,
            "not measured" if share is None else f"{share:.1%}",
            f"at least {MIN_SAVING:.0%}",
        ),
        ("5% limit of the mean saving", bound > 0, f"${bound:.4f}", "above 0"),
        (
            "tasks that cost more",
            dearer <= MAX_DEARER_TASKS,
            f"{dearer:.0%}",
            f"at most {MAX_DEARER_TASKS:.0%}",
        ),
        (
            "recoveries",
            not shortened
            or (not unknown and rate is not None and rate <= MAX_RECOVERY * (break_even or 0)),
            f"{unknown} outputs not measured"
            if unknown
            else f"{rate:.0%}"
            if rate is not None
            else "none"
            if computed
            else "a part of the second run",
            "no limit" if break_even is None else f"at most {MAX_RECOVERY * break_even:.0%}",
        ),
        (
            f"saving if {PREFIX_LOSSES:.0%} of the tasks lose their cached prompt once",
            before - after > losses,
            f"${before - after - losses:.4f}",
            "above 0",
        ),
    ]
    return {
        "verdict": "GO" if all(check[1] for check in checks) else "NO-GO",
        "checks": [dict(zip(("name", "ok", "value", "limit"), check)) for check in checks],
        "policy": asdict(policy),
        "tasks": count,
        "measured_tasks": sum(result.measured for result in results),
        "usd": {
            "baseline": before,
            "candidate": after,
            "saving_share": (before - after) / before if before else 0.0,
            "saving_share_limit": most / computed_usd
            if most is not None and computed_usd
            else None,
            "baseline_per_completed_task": each[0],
            "candidate_per_completed_task": each[1],
            "change_per_task_p50": _percentile(deltas, 0.5),
            "change_per_task_p95": _percentile(deltas, 0.95),
        },
        "output_tokens_by_kind": _kinds(tasks, policy),
        "shortened_outputs": shortened if computed else None,
        "removed_tokens": sum(r.removed_tokens for r in results) if computed else None,
        "recovery_rate": rate,
        "break_even_recovery_rate": break_even,
        "added_seconds_per_task": {
            "p50": _percentile([result.added_seconds for result in results], 0.5),
            "p95": _percentile([result.added_seconds for result in results], 0.95),
        },
    }


def markdown(report: dict[str, Any]) -> str:
    usd, rate = report["usd"], report["break_even_recovery_rate"]
    kinds = report["output_tokens_by_kind"]
    parts = [f"{name} {n / sum(kinds.values()):.0%}" for name, n in kinds.items() if n]
    limit = usd["saving_share_limit"]

    def dollars(value: Optional[float]) -> str:
        return "not measured" if value is None else f"${value:.4f}"

    rows = [
        ("Cost of all tasks", dollars(usd["baseline"]), dollars(usd["candidate"])),
        (
            "Cost for each completed task",
            dollars(usd["baseline_per_completed_task"]),
            dollars(usd["candidate_per_completed_task"]),
        ),
    ]
    lines = [
        f"# Shorter tool outputs: {report['verdict']}",
        "",
        "| Limit | Result | Needed | |",
        "|---|---|---|---|",
        *(
            f"| {c['name']} | {c['value']} | {c['limit']} | {'yes' if c['ok'] else '**no**'} |"
            for c in report["checks"]
        ),
        "",
        "| | Baseline | Candidate |",
        "|---|---|---|",
        *(f"| {name} | {one} | {two} |" for name, one, two in rows),
        "",
        f"- Tasks: {report['tasks']}, {report['measured_tasks']} of them with two recorded runs.",
        f"- Saving over all tasks: {usd['saving_share']:.2%}.",
        "- Output tokens of these tools, by kind (only `text` becomes shorter): "
        + (", ".join(parts) or "none")
        + ".",
        "- Saving if nothing at all stayed of the large `text` outputs and the model never asked: "
        + ("not computed." if limit is None else f"{limit:.2%}."),
        f"- Change for one task: {usd['change_per_task_p50']:+.4f} dollars in the middle, "
        f"{usd['change_per_task_p95']:+.4f} for the worst 5%.",
        "- Shortened outputs: "
        + (
            "not measured."
            if report["shortened_outputs"] is None
            else f"{report['shortened_outputs']}, {report['removed_tokens']:,} tokens removed."
        ),
        "- Saving is zero at a recovery rate of "
        + ("(not computed)." if rate is None else f"{rate:.0%}."),
        f"- More time for one task: {report['added_seconds_per_task']['p50']:.2f} s in the "
        f"middle, {report['added_seconds_per_task']['p95']:.2f} s for the worst 5%.",
    ]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Sessions of Claude Code
# --------------------------------------------------------------------------

_CHARS_PER_TOKEN = 1.5  # The fewest. The middle of 3,153 outputs of Claude Opus is 2.4.
KEEP_LINES = 120
_ALERT = re.compile(r"error|warn|fail|exception|traceback|panic|denied", re.IGNORECASE)
_NUMBERS = re.compile(r"0x[0-9a-f]+|[0-9a-f]{12,}|\d+", re.IGNORECASE)
_WORD = re.compile(r"[\w./\\:@-]+")
# Commands that print files or parts of files. Some of them only cut other output after a
# pipe, and some are also usual words, so these count only where a command can start.
_QUOTES = "'\"`"
_START = (
    rf"(?:^|[;&({{\n{_QUOTES}]|\b(?:do|then|else|exec|time|sudo|xargs|timeout\s+\S+|cmd\s+/c)\b)"
    r"\s*(?:\w+=\S*\s+)*"
)
_FOLDER = r"(?:[\w.~/-]*/)?"
_READS = re.compile(
    rf"{_START}{_FOLDER}(?:head|tail|less|more|type|nl)\s"
    rf"|(?:^|[\s;&|({{{_QUOTES}])(?:get-content|gc)(?:\s|$)"
    rf"|(?:^|[;&({{{_QUOTES}]|[^|\s]\s)\s*{_FOLDER}"
    r"(?:cat|bat|sed|awk|grep|egrep|rg|findstr|select-string|sls)(?:[\s<]|$)"
    r"|git\s+(?:-\S+\s+(?:[^-\s]\S*\s+)?)*(?:show|grep|blame|cat-file)\b",
    re.IGNORECASE,
)
_ENDING = re.compile(r"\w\.([a-z]\w{0,9})\b", re.IGNORECASE)
_LOGS = {"log", "out", "err", "txt"}
_DIFF = re.compile(r"^(diff --git |@@ -\d|--- \S.*\n\+\+\+ )", re.MULTILINE)
_DIFFS = re.compile(rf"git\s.*\bdiff\b|(?:^|[\s;&|({_QUOTES}]){_FOLDER}diff\s", re.IGNORECASE)
_STRUCTURED = re.compile(r"\s*(?:\{|\[\s*[\[{\"\]])")  # Not "[INFO]" or "[1/20]".


def shorten(text: str, keep: int = KEEP_LINES) -> tuple[str, str]:
    """A short form of the output of a command, and the removed part.

    Lines that differ only in numbers become the first and the last of them. If more than
    *keep* lines are left, a sixth of them comes from the start, a half from the end, and
    a third are lines about a problem.
    """
    lines = text.splitlines()
    kept: list[str] = []
    removed: list[str] = []
    index = 0
    while index < len(lines):
        shape = _NUMBERS.sub("0", lines[index])
        stop = index + 1
        while stop < len(lines) and _NUMBERS.sub("0", lines[stop]) == shape:
            stop += 1
        if stop - index > 3:
            removed += lines[index + 1 : stop - 1]
            kept += [lines[index], f"[{stop - index - 2} similar lines]", lines[stop - 1]]
        else:
            kept += lines[index:stop]
        index = stop
    if len(kept) > keep:
        head, tail = keep // 6, keep // 2
        middle = kept[head : len(kept) - tail]
        alerts = [line for line in middle if _ALERT.search(line)]
        removed += [line for line in middle if not _ALERT.search(line)]
        removed += alerts[keep // 3 :]
        alerts = alerts[: keep // 3]
        note = f"[{len(middle) - len(alerts)} lines removed]"
        kept = [*kept[:head], note, *alerts, *kept[len(kept) - tail :]]
    return "\n".join(kept), "\n".join(removed)


def _kind(tool: str, command: str, text: str) -> str:
    if tool not in ELIGIBLE_TOOLS and not tool.startswith("mcp__"):
        return "source"
    if _READS.search(command.replace("|&", "|")):
        endings = {ending.lower() for ending in _ENDING.findall(command)}
        if not endings or endings - _LOGS:
            return "source"
    if _DIFF.search(text) or _DIFFS.search(command):
        return "diff"
    if _STRUCTURED.match(text):
        return "structured"
    return "text"


def _blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict)]


def _strings(value: Any) -> Iterator[str]:
    """Each text in the arguments of a tool call."""
    left = [value]
    while left:
        item = left.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, (dict, list)):
            left += item.values() if isinstance(item, dict) else item


def _names(text: str) -> set[str]:
    """The words of 8 or more characters that can be a name in code, and parts of paths."""
    found = set()
    for word in _WORD.findall(text):
        for part in (word, *re.split(r"[/\\:]+", word)):
            part = part.strip("./\\:-")
            # "completed", "Completed" and "COMPLETED" are usual words, "maxTokens" is a name.
            plain = part.isalpha() and (part[1:].islower() or part.isupper())
            if len(part) >= 8 and not plain:
                found.add(part)
    return found


def _tokens(usage: Any, key: str) -> int:
    value = usage.get(key) if isinstance(usage, dict) else None
    return value if type(value) is int and 0 < value < _TOO_MANY else 0


def _entries(path: Path) -> Iterator[tuple[dict[str, Any], dict[str, Any], float]]:
    """The messages. A damaged line, or one of another kind, is left out."""
    subagent = "subagents" in path.resolve().parts
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                entry = json.loads(line)
                message = entry.get("message")
                if entry.get("type") not in ("user", "assistant"):
                    continue
                if entry.get("isSidechain") and not subagent:
                    continue
                when = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00"))
                seconds = when.timestamp()
            except (ValueError, LookupError, AttributeError, TypeError, OSError, ArithmeticError):
                continue
            except RecursionError:
                continue
            if isinstance(message, dict):
                yield entry, message, seconds


def read_claude_code(path: Path, keep: int = KEEP_LINES) -> Optional[Task]:
    """One session. Only counts, names of tools and a hash of the path stay.

    ``needed`` is an estimate: a later answer has a name of 8 or more characters that the
    model could see only in the removed part. It misses a part that the model used without
    such a name, and it can find a name that the model used by accident.
    The whole session gets the price of the model with the most requests.
    """
    requests: dict[str, Request] = {}
    models: dict[str, int] = {}
    calls: dict[str, tuple[str, str]] = {}
    waiting: list[tuple[Output, int]] = []  # with the number of characters
    watched: list[tuple[Output, set[str]]] = []
    seen: set[str] = set()
    other, last_prompt, last_output, asked = 0, 0, 0, 0.0
    for entry, message, when in _entries(path):
        blocks = _blocks(message.get("content"))
        if entry["type"] == "user":
            asked = when
            for block in blocks:
                if block.get("type") != "tool_result":
                    other += len(str(block.get("text") or ""))
                    seen.update(_names(str(block.get("text") or "")))
                    continue
                tool, command = calls.get(str(block.get("tool_use_id")), ("", ""))
                parts = _blocks(block.get("content"))
                text = "\n".join(str(part["text"]) for part in parts if "text" in part)
                image = any(part.get("type") == "image" for part in parts)
                kind = "image" if image else _kind(tool, command, text)
                short, removed = shorten(text, keep) if kind == "text" else (text, "")
                found = Output(tool, kind, not block.get("is_error"), 0, 0, 0)
                found.kept = min(len(short), len(text))
                names = _names(text)
                for _, missing in watched:
                    missing -= names  # The model can see them here.
                if removed:
                    watched.append((found, _names(removed) - _names(short) - seen))
                    found.needed = False
                seen |= names
                waiting.append((found, len(text)))
            continue
        usage, name = message.get("usage") or {}, str(message.get("id"))
        counts = {
            "uncached": _tokens(usage, "input_tokens"),
            "written": _tokens(usage, "cache_creation_input_tokens"),
            "read": _tokens(usage, "cache_read_input_tokens"),
        }
        if not any(counts.values()) or message.get("model") == "<synthetic>":
            continue
        for block in blocks:
            said = str(block.get("text") or "")
            if block.get("type") == "tool_use":
                given = block.get("input")
                said = "\n".join(_strings(given))
                line = given.get("command") if isinstance(given, dict) else None
                calls[str(block.get("id"))] = (str(block.get("name")), str(line or ""))
            names = _names(said)
            for output, missing in watched:
                if missing & names:
                    output.needed = True
            seen |= names
        request = requests.get(name)
        if request is None:
            models[str(message.get("model"))] = models.get(str(message.get("model")), 0) + 1
            long = _tokens(usage.get("cache_creation"), "ephemeral_1h_input_tokens")
            long = min(long, counts["written"])
            request = requests[name] = Request(
                uncached=counts["uncached"],
                write_5m=counts["written"] - long,
                write_1h=long,
                read=counts["read"],
            )
            # The new tokens are known. Share them out by the number of characters.
            chars = other + sum(size for _, size in waiting)
            new = max(0, request.prompt - last_prompt - last_output)
            scale = min(1 / _CHARS_PER_TOKEN, new / chars if chars else 0)
            end = request.prompt
            for output, size in reversed(waiting):
                output.tokens = int(size * scale)
                output.kept = min(output.tokens, int(output.kept * scale))
                output.end, end = end, end - output.tokens
            request.outputs = [output for output, _ in waiting]
            waiting, other, last_prompt = [], 0, request.prompt
        request.output = last_output = _tokens(usage, "output_tokens")
        request.seconds = max(0.0, min(600.0, when - asked))
    if not requests:
        return None
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8", "replace")).hexdigest()[:12]
    return Task(digest, max(models, key=lambda key: models[key]), Run(list(requests.values())))


# --------------------------------------------------------------------------
# Self-test
# --------------------------------------------------------------------------


def example(tasks: int = 40, *, needed: int = 0, turns: int = 20) -> list[Task]:
    """Made-up sessions with a large test log in the second request.

    In *needed* of the tasks the model needs a removed part.
    """
    found = []
    for number in range(tasks):
        prompt, requests = 20_000, [Request(write_5m=20_000, output=300, seconds=4.0)]
        for turn in range(1, turns):
            size = 8_000 + 10 * number if turn == 1 else 300
            request = Request(write_5m=300 + size, read=prompt, output=300, seconds=4.0)
            prompt = request.prompt
            kept = 600 if turn == 1 else size
            request.outputs = [Output("Bash", "text", True, size, kept, prompt, number < needed)]
            requests.append(request)
        found.append(Task(f"example-{number}", "claude-opus-5-5", Run(requests, True)))
    return found


def with_second_run(tasks: Sequence[Task], policy: Policy, *, failed: int = 0) -> list[Task]:
    """The same tasks as if somebody had recorded the candidate too. *failed* runs of them fail."""
    found = []
    for number, task in enumerate(tasks):
        requests = []
        removed = 0
        for request in task.baseline.requests:
            change = sum(o.tokens - o.kept for o in request.outputs if policy.eligible(o))
            requests.append(
                Request(
                    write_5m=request.write_5m - change,
                    read=request.read - removed,
                    output=request.output,
                    seconds=request.seconds,
                )
            )
            removed += change
        candidate = Run(requests, number >= failed)
        found.append(Task(task.id, task.model, task.baseline, candidate))
    return found


def self_test() -> dict[str, dict[str, Any]]:
    """Four cases with a known answer."""
    policy = Policy()
    cases = {
        "stable prompt, two runs, same goals": (with_second_run(example(), policy), policy, "GO"),
        "one goal less": (with_second_run(example(), policy, failed=1), policy, "NO-GO"),
        "goals not measured": (example(), policy, "NO-GO"),
        "shortened later, in the history": (example(), Policy(in_history=12), "NO-GO"),
    }
    reports = {}
    for name, (tasks, used, verdict) in cases.items():
        tasks = parse_trace(json.loads(json.dumps(dump_trace(tasks))))
        reports[name] = report = evaluate(tasks, used)
        if report["verdict"] != verdict:
            raise SystemExit(f"self-test: {name}: {report['verdict']}, expected {verdict}")
    if reports["shortened later, in the history"]["usd"]["saving_share"] >= 0:
        raise SystemExit("self-test: a change of the history must cost more")
    return reports


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Offline replay of shorter tool outputs.")
    parser.add_argument("trace", nargs="?", type=Path, help=f"JSON file with the schema {SCHEMA}")
    parser.add_argument("--claude-code", nargs="+", type=Path, metavar="JSONL")
    parser.add_argument("--keep-lines", type=int, default=KEEP_LINES, help="for --claude-code")
    parser.add_argument("--write-trace", type=Path, help="save the trace without text")
    parser.add_argument("--output", type=Path, help="folder for report.json and report.md")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--in-history", type=int, default=0, metavar="REQUESTS")
    parser.add_argument("--min-tokens", type=int, default=1_000)
    parser.add_argument("--recovery-rate", type=float, help="from 0 to 1; default: the trace")
    parser.add_argument("--mcp-tool", action="append", default=[], help="also this MCP tool")
    parser.add_argument("--price-as", metavar="MODEL", help="use the prices of another model")
    args = parser.parse_args(argv)
    if sum(map(bool, (args.trace, args.claude_code, args.self_test))) != 1:
        parser.error("give one of: a trace, --claude-code, --self-test")
    if (
        min(args.min_tokens, args.keep_lines) < 1
        or args.in_history < 0
        or not 0 <= (args.recovery_rate or 0) <= 1
    ):
        parser.error("--min-tokens, --keep-lines, --in-history or --recovery-rate is out of range")
    if args.self_test:
        reports = self_test()
        text = "\n".join(f"## {name}\n\n{markdown(report)}" for name, report in reports.items())
        return _write(reports, text, args.output)
    if args.claude_code:
        try:
            found = [read_claude_code(path, args.keep_lines) for path in args.claude_code]
        except OSError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        tasks = [task for task in found if task and _has_price(task.model)]
        if left_out := len(found) - len(tasks):
            print(f"{left_out} files without requests or with an unknown model", file=sys.stderr)
    else:
        try:
            tasks = parse_trace(json.loads(args.trace.read_text(encoding="utf-8")))
        except (OSError, ValueError, RecursionError) as error:
            print(f"error: {args.trace}: {error}", file=sys.stderr)
            return 2
    if not tasks:
        print("error: no sessions with a known model", file=sys.stderr)
        return 2
    if args.price_as:
        if not _has_price(args.price_as):
            parser.error(f"no price for {args.price_as}")
        for task in tasks:
            task.model = args.price_as
    if args.write_trace:
        args.write_trace.write_text(json.dumps(dump_trace(tasks)) + "\n", encoding="utf-8")
    policy = Policy(
        tools=(*ELIGIBLE_TOOLS, *args.mcp_tool),
        min_tokens=args.min_tokens,
        in_history=args.in_history,
        recovery_rate=args.recovery_rate,
    )
    report = evaluate(tasks, policy)
    return _write(report, markdown(report), args.output)


def _write(report: Any, text: str, folder: Optional[Path]) -> int:
    data = json.dumps(report, indent=2)
    if folder is None:
        print(text)
        print(data)
        return 0
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "report.json").write_text(data + "\n", encoding="utf-8")
    (folder / "report.md").write_text(text, encoding="utf-8")
    print(f"{folder / 'report.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Exercise full status with synthetic HTTP responses and no live services."""

import io
import json
import sys
from types import SimpleNamespace

import pytest

from tests.json_strict import loads_strict
from tokenpak.cli.commands import savings, status

MISSING = object()
LARGE = 10**400
NONFINITE = (float("nan"), float("inf"), -float("inf"))
WRONG_TYPES = (None, [], [1], {}, {"x": 1}, "0", "\ud800")
BAD_NUMBERS = (MISSING, *WRONG_TYPES, True, False, -1, *NONFINITE)
CONCURRENCY = {"enabled": True, "effective_cap": 1, "max_parallel_subagents": 4}


@pytest.fixture
def serve(monkeypatch):
    def set_health(health=MISSING, *, wire=None):
        paths = []

        def urlopen(url, *, timeout):
            path = url.split("/", 3)[-1]
            paths.append(path)
            if path == "health" and wire is not None:
                return io.BytesIO(wire)
            if path == "health" and health is not MISSING:
                return io.BytesIO(json.dumps(health).encode("utf-8"))
            if path == "stats/session":
                return io.BytesIO(b'{"errors": 0}')
            raise OSError("synthetic unavailable response")

        monkeypatch.setattr(status.urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(status, "_print_session_economics_block", lambda _: None)
        return paths

    return set_health


def with_field(payload, field, value):
    if value is MISSING:
        return {key: item for key, item in payload.items() if key != field}
    return {**payload, field: value}


@pytest.mark.parametrize("value", [*BAD_NUMBERS, "unhealthy", "unknown", 0, 1.5, LARGE])
@pytest.mark.parametrize("minimal", [False, True])
def test_unknown_status(serve, capsys, value, minimal):
    serve(with_field({}, "status", value))
    status.run_full(minimal=minimal)
    assert ("Health unknown" if minimal else "— unknown") in capsys.readouterr().out


@pytest.mark.parametrize("value", ["ok", "degraded", "shutting_down"])
def test_known_status(serve, capsys, value):
    serve({"status": value})
    status.run_full()
    assert f"— {value}" in capsys.readouterr().out
    status.run_full(minimal=True)
    assert "Active" in capsys.readouterr().out


@pytest.mark.parametrize("value", [*BAD_NUMBERS, "true", 0, 1, 1.5, LARGE, False, True])
def test_degradation_flag(serve, capsys, value):
    serve(with_field({"status": "ok"}, "is_degraded", value))
    status.run_full(minimal=True)
    assert ("DEGRADED" if value is True else "Active") in capsys.readouterr().out


@pytest.mark.parametrize(
    ("value", "expected"),
    [(value, "unknown") for value in BAD_NUMBERS]
    + [(0, "0m"), (3660.9, "1h 1m"), (LARGE, f"{LARGE // 3600}h {(LARGE % 3600) // 60}m")],
)
def test_uptime(serve, capsys, value, expected):
    serve(with_field({}, "uptime_seconds", value))
    status.run_full()
    assert f"{'✅  Uptime':<28}{expected}\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("value", "suffix"),
    [(value, "") for value in (*BAD_NUMBERS, LARGE)]
    + [(0, "  (ratio 0.000)"), (0.75, "  (ratio 0.750)")],
)
def test_compression_ratio(serve, capsys, value, suffix):
    serve(with_field({}, "compression_ratio_avg", value))
    status.run_full()
    assert f"{'Avg Compression:':<28}unknown{suffix}\n" in capsys.readouterr().out


@pytest.mark.parametrize("value", [*BAD_NUMBERS, 0, 1, 0.5, LARGE])
def test_invalid_concurrency_block(serve, capsys, value):
    serve(with_field({}, "agent_concurrency", value))
    status.run_full()
    assert "Agent concurrency" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "value", [v for v in BAD_NUMBERS if v is not True] + [0, 1, 0.5, LARGE, "true"]
)
def test_disabled_or_invalid_concurrency_flag(serve, capsys, value):
    serve({"agent_concurrency": with_field(CONCURRENCY, "enabled", value)})
    status.run_full()
    assert "Agent concurrency" not in capsys.readouterr().out


@pytest.mark.parametrize("field", ["effective_cap", "max_parallel_subagents"])
@pytest.mark.parametrize("value", [*BAD_NUMBERS, 0, 1.5])
def test_invalid_cap(serve, capsys, field, value):
    serve({"agent_concurrency": with_field(CONCURRENCY, field, value)})
    status.run_full()
    assert "Agent concurrency" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "field", ["in_flight", "queued", "rejected_queue_full", "rejected_wait_timeout"]
)
@pytest.mark.parametrize("value", [*BAD_NUMBERS[1:], 1.5])
def test_invalid_concurrency_count(serve, capsys, field, value):
    serve({"agent_concurrency": with_field(CONCURRENCY, field, value)})
    status.run_full()
    assert "Agent concurrency" not in capsys.readouterr().out


@pytest.mark.parametrize("value", [*WRONG_TYPES, 0, 1, -1, 1.5, *NONFINITE, LARGE])
def test_invalid_serial_flag(serve, capsys, value):
    serve({"agent_concurrency": with_field(CONCURRENCY, "degraded_serial", value)})
    status.run_full()
    assert "Agent concurrency" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("snapshot", "icon", "row"),
    [
        (
            CONCURRENCY,
            "✅",
            "cap 1 (serial — degraded, configured 4) — 0 in flight, 0 queued, 0 busy/refused",
        ),
        (
            dict(
                CONCURRENCY,
                effective_cap=4,
                degraded_serial=False,
                in_flight=0,
                queued=2,
                rejected_queue_full=3,
                rejected_wait_timeout=5,
            ),
            "✅",
            "cap 4 — 0 in flight, 2 queued, 8 busy/refused",
        ),
        (
            dict(
                CONCURRENCY,
                degraded_serial=True,
                in_flight=2,
                queued=0,
                rejected_queue_full=0,
                rejected_wait_timeout=0,
            ),
            "⚠️",
            "cap 1 (serial — degraded, configured 4) — 2 in flight, 0 queued, 0 busy/refused",
        ),
        (
            dict(
                CONCURRENCY,
                effective_cap=LARGE,
                max_parallel_subagents=LARGE,
                in_flight=LARGE,
                queued=LARGE,
                rejected_queue_full=LARGE,
                rejected_wait_timeout=LARGE,
            ),
            "✅",
            f"cap {LARGE} — {LARGE} in flight, {LARGE} queued, {2 * LARGE} busy/refused",
        ),
    ],
)
def test_valid_and_legacy_concurrency(serve, capsys, snapshot, icon, row):
    serve({"agent_concurrency": snapshot})
    status.run_full()
    assert f"{icon + '  Agent concurrency':<28}{row}" in capsys.readouterr().out


def test_busy_total_exceeding_decimal_digit_limit(serve, capsys):
    limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
    if not limit:
        pytest.skip("Python has no active integer conversion limit")
    count = 9 * 10 ** (limit - 1)
    serve(
        {
            "agent_concurrency": dict(
                CONCURRENCY, rejected_queue_full=count, rejected_wait_timeout=count
            )
        }
    )
    status.run_full()
    assert "Agent concurrency" not in capsys.readouterr().out


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("payload", [MISSING, None, [], [1], "ok", 0, True])
def test_unavailable_health(serve, capsys, payload, raw):
    paths = serve(payload)
    with pytest.raises(SystemExit) as exc:
        status.run_full(raw=raw)
    assert exc.value.code == 1
    assert "TokenPak proxy unreachable" in capsys.readouterr().out
    assert paths == ["health"]


@pytest.mark.parametrize(
    "wire",
    [
        b"",
        b"\xff",
        b"{",
        b"9" * 5000,
        b"[" * 100_000 + b"]" * 100_000,
        b'{"x":' * 100_000 + b"0" + b"}" * 100_000,
    ],
)
def test_unreadable_health(serve, wire):
    serve(wire=wire)
    with pytest.raises(SystemExit) as exc:
        status.run_full()
    assert exc.value.code == 1


def test_raw_preserves_payload(serve, capsys):
    health = {
        "status": ["\ud800"],
        "uptime_seconds": -1.25,
        "agent_concurrency": [1],
        "extra": {"values": [False, 0, 0.0, LARGE, "Infinity", None, [], {}]},
    }
    serve(health)
    status.run_full(raw=True)
    payload = loads_strict(capsys.readouterr().out)
    assert payload == {
        "health": health,
        "session": {"errors": 0},
        "degradation": None,
    }
    # Equality alone does not distinguish bool, int, and float.
    assert json.dumps(payload["health"], sort_keys=True) == json.dumps(health, sort_keys=True)


@pytest.mark.parametrize(("opening", "closing"), [("[", "]"), ('{"nested":', "}")])
def test_raw_preserves_deep_health(serve, capsys, opening, closing):
    health = {"value": json.loads(opening * 650 + "0" + closing * 650)}
    serve(health)
    status.run_full(raw=True)
    expected = {"health": health, "session": {"errors": 0}, "degradation": None}
    assert capsys.readouterr().out == json.dumps(expected, indent=2) + "\n"


@pytest.mark.parametrize("value", NONFINITE, ids=["nan", "pos-inf", "neg-inf"])
def test_raw_serializes_nonfinite_health_as_null(serve, capsys, value):
    health = {"status": ["\ud800"], "uptime_seconds": value, "agent_concurrency": [1]}
    serve(health)
    status.run_full(raw=True)
    assert loads_strict(capsys.readouterr().out) == {
        "health": {**health, "uptime_seconds": None},
        "session": {"errors": 0},
        "degradation": None,
    }


def test_verbose_savings_delegates_to_full_status(serve, capsys):
    serve({"status": [], "agent_concurrency": [1]})
    savings.run_savings_cmd(SimpleNamespace(verbose=True))
    output = capsys.readouterr().out
    assert "Status (Full)" in output
    assert "— unknown" in output

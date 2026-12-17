from codecs import BOM_UTF8
from datetime import datetime, timedelta, timezone
from math import isnan
from pathlib import Path

import pytest

from tokenpak.cli import request_explorer
from tokenpak.cli.request_explorer import (
    age_label,
    cache_pct,
    get_request_by_id,
    load_requests,
    status_label,
    to_view,
)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for row in rows:
            f.write(__import__("json").dumps(row) + "\n")


def test_load_requests_skips_malformed(tmp_path: Path):
    path = tmp_path / "requests.jsonl"
    path.write_text('{bad json}\n{"id": "ok"}\n')
    rows = load_requests(path=path)
    assert len(rows) == 1
    assert rows[0]["id"] == "ok"


@pytest.mark.parametrize("prefix", [b"", BOM_UTF8])
def test_get_request_by_id_file_prefix(tmp_path: Path, prefix: bytes):
    path = tmp_path / "requests.jsonl"
    assert get_request_by_id("first", path=path) is None
    path.write_bytes(
        prefix + b'{"id":"first"}\r\n{invalid}\r' + BOM_UTF8 + b'{"id":"embedded"}\n{"id":"last"}'
    )
    assert load_requests(path, limit=1) == [{"id": "last"}]
    assert get_request_by_id("embedded", path=path) is None
    assert get_request_by_id("first", path=path) == {"id": "first"}


def test_get_request_by_id(tmp_path: Path):
    path = tmp_path / "requests.jsonl"
    _write_jsonl(path, [{"id": "r1"}, {"id": "r2"}])
    row = get_request_by_id("r2", path=path)
    assert row is not None
    assert row["id"] == "r2"


def test_cache_pct_and_status():
    view = to_view(
        {"id": "r", "model": "m", "input_tokens": 100, "output_tokens": 10, "cache_read": 25}
    )
    assert cache_pct(view) == 25.0
    assert status_label(view) == "cached"


def test_status_error():
    view = to_view({"id": "r", "model": "m", "status": "error"})
    assert status_label(view) == "error"


def test_age_label_seconds():
    ts = (datetime.now(timezone.utc) - timedelta(seconds=12)).isoformat()
    assert age_label(ts).endswith("s")


def test_age_label_minutes():
    ts = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
    assert age_label(ts).endswith("m")


@pytest.mark.parametrize(
    ("fields", "expected", "show", "tail"),
    [
        pytest.param(
            {"saved_cost": 10**400},
            10**400,
            f"${10**400}.0000",
            f"${10**400}.00",
            id="positive-overflow",
        ),
        pytest.param(
            {"saved_cost": -(10**400)},
            -(10**400),
            f"${-(10**400)}.0000",
            f"${-(10**400)}.0000",
            id="negative-overflow",
        ),
        pytest.param(
            {"saved_cost": 2**53 + 1},
            2**53 + 1,
            "$9007199254740993.0000",
            "$9007199254740993.00",
            id="positive-rounding",
        ),
        pytest.param(
            {"saved_cost": -(2**53 + 1)},
            -(2**53 + 1),
            "$-9007199254740993.0000",
            "$-9007199254740993.0000",
            id="negative-rounding",
        ),
        ({"saved_cost": 7}, 7.0, "$7.0000", "$7.00"),
        ({"saved_cost": -7}, -7.0, "$-7.0000", "$-7.0000"),
        ({"saved_cost": 0.125}, 0.125, "$0.1250", "$0.12"),
        ({"saved_cost": 0.009}, 0.009, "$0.0090", "$0.0090"),
        ({"saved_cost": -0.0}, -0.0, "$-0.0000", "$-0.0000"),
        ({"saved_cost": True}, 1.0, "$1.0000", "$1.00"),
        ({"saved_cost": False}, 0.0, "$0.0000", "$0.0000"),
        (
            {"saved_cost": "9007199254740993"},
            float(2**53),
            "$9007199254740992.0000",
            "$9007199254740992.00",
        ),
        ({"saved_cost": "0.125"}, 0.125, "$0.1250", "$0.12"),
        ({"saved_cost": "invalid"}, 0.0, "$0.0000", "$0.0000"),
        ({"saved_cost": []}, 0.0, "$0.0000", "$0.0000"),
        ({"saved_cost": {}}, 0.0, "$0.0000", "$0.0000"),
        ({"saved_cost": None}, 0.0, "$0.0000", "$0.0000"),
        ({}, 0.0, "$0.0000", "$0.0000"),
        ({"saved_cost": float("nan")}, float("nan"), "$nan", "$nan"),
        ({"saved_cost": float("inf")}, float("inf"), "$inf", "$inf"),
        ({"saved_cost": float("-inf")}, float("-inf"), "$-inf", "$-inf"),
    ],
)
@pytest.mark.parametrize("surface", ["view", "show", "tail"])
def test_recorded_saved_cost(tmp_path, monkeypatch, capsys, fields, expected, show, tail, surface):
    path = tmp_path / "requests.jsonl"
    _write_jsonl(path, [{"id": "req", "model": "model", **fields}])
    monkeypatch.setattr(request_explorer, "REQUESTS_PATH", path)

    if surface == "view":
        saved = to_view(load_requests()[0]).saved_cost
        assert type(saved) is type(expected)
        if isinstance(expected, float) and isnan(expected):
            assert isnan(saved)
        else:
            assert saved == expected
        return

    from tokenpak._cli_core import build_parser

    argv = ["requests", "show", "req"] if surface == "show" else ["requests", "tail", "--once"]
    args = build_parser().parse_args(argv)
    args.func(args)
    lines = capsys.readouterr().out.splitlines()
    if surface == "show":
        assert lines[-1] == f"  Saved:   {show}"
    else:
        assert lines[-1].split()[-3] == tail


def test_saved_cost_float_coercion_error():
    class BrokenFloat:
        def __float__(self):
            raise RuntimeError("conversion failed")

    assert to_view({"saved_cost": BrokenFloat()}).saved_cost == 0.0

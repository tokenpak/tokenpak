"""The fixed offline corpus for the default, lossless compression command."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

TESTS = Path(__file__).resolve().parents[2] / "tests"
MANIFEST = TESTS / "fixtures/golden/manifest.json"
COUNT = 500


def variations(value: Any) -> Iterator[tuple[str, str]]:
    """Generate 25 exact input and expected-output pairs from a public fixture."""
    compact = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    pretty = json.dumps(value, ensure_ascii=False, indent=2)
    quoted = json.dumps(compact, ensure_ascii=False)
    turn = {"role": "user", "content": compact}
    # The reference outputs are constructed directly, independently of TokenPak.
    yield compact, compact
    yield pretty, compact
    yield "\ufeff" + pretty.replace("\n", "\r\n"), compact
    yield " \t" + pretty + "\n", compact
    yield json.dumps(value, indent="\t"), json.dumps(value, separators=(",", ":"))
    yield (
        json.dumps(value, indent=1, sort_keys=True),
        json.dumps(value, separators=(",", ":"), sort_keys=True),
    )
    for wrapped in (
        [turn, {"role": "assistant", "content": "Continue"}, turn],
        {"arguments": compact, "type": "function_call"},
        {"result": value, "state": "complete"},
        [{"role": "tool", "content": pretty}],
        {"parts": [{"text": "Keep  two spaces.\n"}, {"data": value}]},
        {"event": "response", "payload": value, "usage": {"input": 0, "output": 1}},
    ):
        yield json.dumps(wrapped, indent=2), json.dumps(wrapped, separators=(",", ":"))
    yield (
        "[ -0, 4.200e-012, 9007199254740993, " + compact + " ]",
        ("[-0,4.200e-012,9007199254740993," + compact + "]"),
    )
    yield r'[ "\u00e9\/end", ' + quoted + " ]", r'["\u00e9\/end",' + quoted + "]"
    # Logs, ambiguous JSON and plain text must pass through byte-for-byte.
    for raw in (
        pretty[:-1],
        pretty[: len(pretty) // 2] + '"partial',
        '{"body": ' + compact + ', "body": null}',
        compact + "\n" + compact + "\n",
        "data: " + compact + "\n\ndata: [DONE]\n\n",
        "### Request\n\n~~~json\n" + pretty + "\n~~~\n",
        "event: response\r\nbody: |\r\n  " + compact + "\r\n",
        "payload = " + quoted + "\n",
        "--- old\n+++ new\n@@ -1 +1 @@\n-null\n+" + compact + "\n",
        "\ufeffINFO  received\t" + compact + "\r\n",
        "# Keep all whitespace\n\n" + pretty + "\n\n  End.  ",
    ):
        yield raw, raw


def cases() -> Iterator[tuple[str, str]]:
    sources = json.loads(MANIFEST.read_bytes())
    if len(sources) != 20 or len(set(sources)) != len(sources):
        raise ValueError("Incomplete fixture manifest")
    for source in sources:
        path = (TESTS / source).resolve()
        if not path.is_relative_to(TESTS) or path.suffix != ".json":
            raise ValueError("Expected a test fixture")
        yield from variations(json.loads(path.read_bytes()))

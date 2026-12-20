# SPDX-License-Identifier: Apache-2.0
"""CLI tests for `tokenpak context` toolkit subcommands (isolated, zero live-home writes)."""

from __future__ import annotations

import json
from pathlib import Path

from tokenpak._cli_core import build_parser


def test_cli_context_status_and_packcheck(capsys) -> None:
    parser = build_parser()
    args = parser.parse_args(["context", "status", "--json"])
    assert args.func(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["codec_version"] == "0.1"
    assert "hybrid_pak" in out["capabilities"]

    args2 = parser.parse_args(["context", "packcheck", "--json"])
    assert args2.func(args2) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["ok"] is True
    assert len(out2["samples"]) == 4


def test_cli_context_store_put_and_resolve(tmp_path: Path, capsys) -> None:
    parser = build_parser()
    store_path = tmp_path / "ctx.db"
    blob_file = tmp_path / "sample.txt"
    blob_file.write_bytes(b"compact reference artifact bytes")

    put_args = parser.parse_args(
        [
            "context",
            "store",
            "put",
            "--store",
            str(store_path),
            "--file",
            str(blob_file),
            "--writer",
            "agent_a",
            "--recipient",
            "agent_b",
            "--summary",
            "sample artifact",
            "--json",
        ]
    )
    assert put_args.func(put_args) == 0
    put_out = json.loads(capsys.readouterr().out)
    assert put_out["bytes"] == 32

    res_args = parser.parse_args(
        [
            "context",
            "store",
            "resolve",
            "--store",
            str(store_path),
            "--sha256",
            put_out["sha256"],
            "--recipient",
            "agent_b",
        ]
    )
    assert res_args.func(res_args) == 0


def test_cli_context_store_errors_are_one_line(tmp_path: Path, capsys) -> None:
    good, damaged, missing = tmp_path / "a.db", tmp_path / "b.db", tmp_path / "none" / "c.db"
    file, prompt = tmp_path / "file.txt", tmp_path / "prompt.json"
    damaged.write_bytes(b"not a database" * 100)
    file.write_bytes(b"body")
    prompt.write_text(json.dumps({"chunks": [{"kind": "log", "text": "x"}]}), encoding="utf-8")
    put = ["store", "put", "--file", str(file), "--writer", "w", "--recipient", "r"]
    resolve = ["store", "resolve", "--sha256", "0" * 64, "--recipient", "r"]
    hook = ["hook", "--recipient", "r", "--prompt-json", str(prompt)]
    for words, code in (
        ([*put, "--store", str(good), "--ttl", "0"], "invalid_ttl"),
        ([*put, "--store", str(good), "--recipient", " "], "invalid_recipients"),
        ([*put, "--store", str(damaged)], "store_unavailable"),
        ([*resolve, "--store", str(damaged)], "store_unavailable"),
        ([*resolve, "--store", str(missing)], "not_resolvable"),
        ([*hook, "--store", str(damaged)], "store_unavailable"),
        ([*hook, "--store", str(good), "--ttl", "nan"], "invalid_ttl"),
    ):
        args = build_parser().parse_args(["context", *words])
        assert args.func(args) == 1
        out, error = capsys.readouterr()
        assert out == "" and json.loads(error)["error"] == code
    assert not missing.parent.exists()  # A lookup creates nothing.


def test_cli_context_eval_and_route_eval(tmp_path: Path, capsys) -> None:
    parser = build_parser()
    eval_file = tmp_path / "eval.json"
    items = []
    for i in range(12):
        lbl = "code_change" if i % 2 == 0 else "qa_verdict"
        items.append(
            {
                "item_id": f"i{i}",
                "cluster": f"c{i % 6}",
                "handoff_type": "H1",
                "top": lbl,
                "probs": {lbl: 0.8, "ops_action": 0.2},
                "tokens": 1000,
            }
        )
    cand = [dict(row, tokens=300) for row in items]
    eval_file.write_text(
        json.dumps({"reference": items, "repeat": items, "candidates": {"hybrid": cand}}),
        encoding="utf-8",
    )

    eval_args = parser.parse_args(
        [
            "context",
            "eval",
            "--input",
            str(eval_file),
            "--draws",
            "200",
            "--max-cost-ratio",
            "0.5",
            "--json",
        ]
    )
    assert eval_args.func(eval_args) == 0
    ev = json.loads(capsys.readouterr().out)
    assert ev["arms"]["hybrid"]["verdicts"]["pareto_pass"] is True

    route_file = tmp_path / "route.json"
    dev_f = [[2.0, -2.0], [-2.0, 2.0]] * 10
    dev_l = [False, True] * 10
    dev_p = [True, False] * 10
    route_file.write_text(
        json.dumps(
            {
                "dev": {"features": dev_f, "local_correct": dev_l, "peer_correct": dev_p},
                "test": {
                    "features": [[2.0, -2.0], [-2.0, 2.0]],
                    "local_correct": [False, True],
                    "peer_correct": [True, False],
                },
            }
        ),
        encoding="utf-8",
    )
    r_args = parser.parse_args(
        ["context", "route-eval", "--input", str(route_file), "--max-ratio", "1.0", "--json"]
    )
    assert r_args.func(r_args) == 0
    ro = json.loads(capsys.readouterr().out)
    assert ro["routed_accuracy"] == 100.0


def test_cli_context_hook(tmp_path: Path, capsys) -> None:
    parser = build_parser()
    store_db = tmp_path / "hook_ctx.db"
    prompt_file = tmp_path / "handoff.json"
    prompt_file.write_text(
        json.dumps(
            {
                "static_prefix": "You are a coding assistant.",
                "task": "Fix the failing unit test.",
                "chunks": [
                    {"kind": "diff", "text": "x" * 2000},
                    {"kind": "logs", "text": "y" * 2000},
                ],
            }
        ),
        encoding="utf-8",
    )
    h_args = parser.parse_args(
        [
            "context",
            "hook",
            "--store",
            str(store_db),
            "--recipient",
            "agent-1",
            "--prompt-json",
            str(prompt_file),
            "--json",
        ]
    )
    assert h_args.func(h_args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["chunks_stored"] == 2
    assert out["bytes_saved"] > 3000
    assert "You are a coding assistant." in out["prompt"]
    assert "ctx://" in out["prompt"]


def test_cli_context_store_without_an_action_shows_status(capsys) -> None:
    # `tokenpak ica ctx` with no action showed the toolkit status and exited 0.
    parser = build_parser()
    args = parser.parse_args(["context", "store"])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert out.startswith("TokenPak Context Toolkit (codec v0.1)")
    assert "blocked" not in out

# SPDX-License-Identifier: Apache-2.0
"""When compression applies, the blocks say what is left of each input message.

Each block had ``final_chars`` 0 and was shown as removed, also when its text was
still there. The messages that were really removed had no block.
"""

import json
from unittest.mock import patch

import pytest

from tokenpak import _cli_core
from tokenpak.compression.pipeline import CompressionPipeline
from tokenpak.services.preview import PreviewBlock, PreviewInvariantError, run_preview

SAME = "Deployment manifest v1: replicas=3, image=svc:1.2.3, port=8080, region=us-east-1. " * 8
PATH = "/srv/application/services/payments/handlers/refund_handler.py"

#: Different enough, so that none counts as a duplicate of another one.
TASKS = [
    f"Please open {PATH} and tell me which exceptions it raises for a missing order.",
    f"Our nightly job failed while it imported {PATH} on the second worker machine.",
    f"Write three short unit tests with mocked gateways for {PATH} before the review.",
    f"Who changed {PATH} last week, and was the ticket number in the commit message?",
]


def user(text):
    return {"role": "user", "content": text}


def preview(*messages):
    result = run_preview(json.dumps(messages), input_source="test")
    assert result.state.value == "measured", result.reason
    return result


def sizes(result):
    return [(b.order, b.raw_chars, b.final_chars, b.retained) for b in result.blocks]


def test_duplicates_are_removed_and_the_rest_stays():
    tail = "Now summarise the drift between the revisions."
    result = preview(user(SAME), {"role": "assistant", "content": "Done."}, user(SAME), user(tail))
    assert result.applied
    assert sizes(result) == [
        (0, len(SAME), 0, False),
        (1, 5, 5, True),
        (2, len(SAME), len(SAME), True),
        (3, len(tail), len(tail), True),
    ]
    assert [b.segment_type for b in result.blocks] == ["user", "assistant_context", "user", "user"]
    assert len({b.block_id for b in result.blocks}) == 4


def test_a_shorter_message_is_retained_with_its_new_size():
    """The first message gets the list of the short names, so it can become larger."""
    result = preview(*map(user, ["Go.", *TASKS]))
    assert result.applied and all(b.retained for b in result.blocks)
    first, *others = result.blocks
    assert first.final_chars > first.raw_chars == 3
    assert all(0 < b.final_chars < b.raw_chars for b in others)


@pytest.mark.parametrize(
    "messages",
    [
        [user(SAME)] * 6 + [user("Now summarise.")],
        [user("Go."), *map(user, TASKS)],
        [*map(user, TASKS), user(TASKS[0])],
        [user(SAME), user(SAME + "x"), user("")],
        [user([{"type": "text", "text": SAME}]), user([{"type": "text", "text": SAME}])],
        [user("yes"), user("no"), user("yes")],
        [user("")],
    ],
)
def test_the_blocks_add_up_to_the_totals(messages):
    result = preview(*messages)
    assert [b.order for b in result.blocks] == list(range(len(messages)))
    assert sum(b.raw_chars // 4 for b in result.blocks) == result.input_tokens
    assert sum(b.final_chars // 4 for b in result.blocks) == result.output_tokens
    assert result.applied == (result.saved_tokens > 0)
    if not result.applied:
        assert all(b.retained and b.raw_chars == b.final_chars for b in result.blocks)


def test_a_removed_block_has_no_text():
    block = PreviewBlock("b", "user", 0, raw_chars=9, final_chars=9, retained=False)
    result = preview(user(SAME), user(SAME))
    with pytest.raises(PreviewInvariantError, match="is removed but has 9"):
        type(result)(**{**vars(result), "blocks": [block]})


def test_the_pipeline_knows_where_each_message_comes_from(tmp_path):
    pipeline = CompressionPipeline(instruction_table_path=str(tmp_path / "table.json"))
    messages = [user(SAME), user(f"Read {PATH} then {PATH} then {PATH} now"), user(SAME)]
    result = pipeline.run(messages, tools=[{"name": "read"}], dry_run=True)
    assert result.sources == [1, 2]
    path, same, tools = result.segments
    assert (path.raw_len, path.final_len) == (
        len(messages[1]["content"]),
        len(result.messages[0]["content"]),
    )
    assert path.raw_hash != path.final_hash
    assert (same.raw_len, same.final_len) == (len(SAME), len(SAME))
    assert same.raw_hash == same.final_hash
    assert tools.segment_type == "tool_schema" and tools.raw_len == tools.final_len > 0

    repeated = user("again")  # The same object twice.
    assert pipeline.run([repeated, user("x"), repeated], dry_run=True).sources == [1, 2]
    assert pipeline.run([], dry_run=True).sources == []


def test_no_blocks_when_nobody_knows_where_the_messages_went(tmp_path):
    pipeline = CompressionPipeline(instruction_table_path=str(tmp_path / "table.json"))
    pipeline.add_hook(lambda messages: messages[1:])
    assert pipeline.run([user("one"), user("two")], dry_run=True).sources is None
    with patch("tokenpak.compression.pipeline.CompressionPipeline", return_value=pipeline):
        result = preview(user(SAME), user("two"))
    assert result.applied and result.blocks == []


def test_what_the_command_shows(capsys, monkeypatch, tmp_path):
    source = tmp_path / "chat.json"
    source.write_text(json.dumps([user(SAME), user("Go."), user(SAME)]), encoding="utf-8")

    def run(*flags):
        monkeypatch.setattr("sys.argv", ["tokenpak", "preview", "--file", str(source), *flags])
        _cli_core.main()
        return [" ".join(line.split()) for line in capsys.readouterr().out.splitlines()]

    lines = run()
    assert "Retained blocks (2):" in lines and "Removed blocks (1):" in lines
    raw = run("--raw")
    assert "Applied: yes" in raw
    assert sum(line.endswith(f"{len(SAME)} chars (removed)") for line in raw) == 1
    assert sum(line.endswith("3 chars (retained, now 3)") for line in raw) == 1
    source.write_text(json.dumps([*map(user, TASKS)]), encoding="utf-8")
    assert any(" chars → " in line or " chars -> " in line for line in run())


def test_the_totals_say_that_they_leave_out_tool_results(capsys, tmp_path):
    """450 tokens for a conversation with 36,000 characters of output look like a saving."""
    path = tmp_path / "talk.json"
    result = {"type": "tool_result", "tool_use_id": "t", "content": "row 1\n" * 1_000}

    def shown(*messages):
        path.write_text(json.dumps(messages), encoding="utf-8")
        with patch("sys.argv", ["tokenpak", "preview", "--file", str(path)]):
            try:
                _cli_core.main()
            except SystemExit as exc:
                assert not exc.code
        return [line.split() for line in capsys.readouterr().out.splitlines() if "counted" in line]

    ((*words, count, _characters),) = shown(user(SAME), {"role": "user", "content": [result]})
    assert " ".join(words) == "Not counted: other parts and rounding"
    assert 6_000 < int(count.strip("(~").replace(",", "")) < 8_000
    parts = [{"type": "text", "text": text} for text in TASKS]
    assert shown(*map(user, TASKS), user(parts)) == shown(user("Go."), user("Yes")) == []

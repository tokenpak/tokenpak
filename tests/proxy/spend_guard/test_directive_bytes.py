"""Taking a directive out of a request must not change the rest of the request."""

from __future__ import annotations

import json
import time

import pytest

from tokenpak.proxy.tokenpak_guard import directive as directive_module
from tokenpak.proxy.tokenpak_guard._transition import read_turn, strip_turn
from tokenpak.proxy.tokenpak_guard.directive import (
    _strip_expected_merged_directive,
    parse_and_strip_directive,
    parse_directive,
)
from tokenpak.proxy.tokenpak_guard.orchestrator import (
    _final_without_directives,
    evaluate,
    prepare_inbound,
)
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

from .test_framed_replies import QUEUED

#: Numbers, escapes, spaces and a lone surrogate that JSON output writes in another way.
REST = r'"a": 1e5 , "b":0.70,"c":[0.12345678901234567890123,-0,1E-7],"d":"\u00e9 é \/ \ud83d"'
#: A place for the text of the user, with an earlier directive in the history.
FORMS = {
    "claude text": '{"model":"m",%s,"messages":[{"role":"user","content":"[TPK: allow] old"},'
    '{"role":"assistant","content":"ok"},{"role":"user","content":"@"}],"z": 2.50}',
    "claude blocks": '{"model":"m",%s,"messages":[{"role":"user","content":'
    '[{"type":"text","text":"<system-reminder>x</system-reminder>"},{"type":"text","text":"@"}]}]}',
    "openai chat": '{"model":"m",%s,"messages":[{"role":"system","content":"s"},'
    '{"role":"user","content":"@"}]}',
    "openai input text": '{"model":"m","input":"@",%s}',
    "openai input list": '{"model":"m",%s,"input":[{"type":"message","role":"user",'
    '"content":[{"type":"input_text","text":"@"}]}]}',
    "gemini": '{"contents":[{"role":"user","parts":[{"text":"@"}]}],%s}',
    "gemini one part": '{"contents":{"parts":{"text":"@"}},%s}',
}
#: The JSON text of a directive, with what follows it.
TAGS = [
    "[TPK: allow=once] ",
    "[TIP: allow=once]",
    r"\n\t [tpk: allow=once]\r\n\u0020",
    r"\u005bTPK\u003a allow=once\u005D ",
    r"[TPK: allow=once reason=\"caf\u00e9 \ud83d\ude00 é 😀 \\ \/\"] ",
    r"[TPK: allow=once reason=\ud83d] ",
    r"[TPK: allow=once reason=\"[ABC-1] for [B]\" max=$5] ",
    "[TPK: allow=once reason='a [1] b'] ",
]
forms = pytest.mark.parametrize("form", FORMS.values(), ids=FORMS.keys())
tags = pytest.mark.parametrize("tag", TAGS)


def _request(form: str, text: str) -> bytes:
    return (form % REST).replace("@", text).encode()


@forms
@tags
@pytest.mark.parametrize("words", [r"Fix \u00e9 é \"q\" \ud83d\ude00 \udc00 1e5 it", ""])
def test_only_the_directive_leaves_the_request(form, tag, words):
    directive, body = parse_and_strip_directive(_request(form, tag + words))
    assert directive is not None and directive.allow_scope == "once"
    assert body == _request(form, words)
    assert parse_and_strip_directive(body) == (None, body)


@forms
@tags
def test_only_the_expected_directive_leaves_a_transformed_request(form, tag):
    request = _request(form, tag + "Fix it")
    expected, _ = parse_directive(json.loads(f'"{tag}"'))
    assert expected is not None
    stripped = _strip_expected_merged_directive(request, expected)
    assert stripped == _request(form, "Fix it")


def test_a_number_without_a_finite_value_still_refuses_a_transformed_request():
    request = b'{"n":1e400,"input":"[TPK: allow=once] Fix it"}'
    expected, _ = parse_directive("[TPK: allow=once]")
    assert expected is not None
    assert _strip_expected_merged_directive(request, expected) is None


def test_two_directives_leave_one_message():
    form = '{"n":1e5,"messages":[{"role":"user","content":[{"text":"%sA"}, {"text":"B"}, {"text":"%sC"}]}]}'
    body = (form % ("[TPK: max=$2] ", "[TPK: cancel]\\n")).encode()
    directive, rest = parse_and_strip_directive(body)
    assert directive is not None and directive.cancel and directive.max_cost_usd == 2
    assert rest == (form % ("", "")).encode()


@pytest.mark.parametrize(
    "body",
    [
        # Some readers take the first one of two equal keys, so no copy may stay.
        '{"n":1,"messages":[{"role":"user","content":"[TPK: allow=once] A","content":"[TPK: allow=once] A"}]}',
        '{"n":1,"input":"[TPK: allow=once] B","input":"[TPK: allow=once] A"}',
        # The checks after this step refuse the Infinity that JSON output writes.
        '{"n":1e400,"input":"[TPK: allow=once] A"}',
        # Too deep for the reader that knows the positions.
        '{"n":1,"x":' + "[" * 600 + "]" * 600 + ',"input":"[TPK: allow=once] A"}',
    ],
    ids=["key twice", "input twice", "not finite", "deep"],
)
def test_an_unclear_request_is_written_again_without_the_directive(body):
    own = json.loads(body)
    directive, rest = parse_and_strip_directive(body.encode())
    assert directive is not None and directive.allow_scope == "once"
    if "messages" in own:
        own["messages"][0]["content"] = "A"
    else:
        own["input"] = "A"
    assert rest == json.dumps(own).encode()


#: The JSON text of an example in a sentence, in each spelling that a client can send.
EXAMPLES = [
    "[TPK: reason=café]",
    r"[TPK: reason=caf\u00e9]",
    r"[TPK: reason=\"\ud83d\ude00 😀 \/ \\\"]",
    r"\u005bTIP: max=$9]",
    r"[TPK: reason=\ud83d]",
    "[TPK: reason=é",
    "[TPK: max=$5 reason=café]",  # The same as the directive.
]


@forms
@pytest.mark.parametrize("example", EXAMPLES)
@pytest.mark.parametrize("tag", ["[TPK: max=$5 reason=café] ", r"[TPK: max=$5 reason=caf\u00e9]\n"])
def test_an_example_in_a_sentence_changes_no_other_byte(forward, form, example, tag):
    words = f"Explain {example}, and é \\u00e9 {example}"
    body = _request(form, tag + words)
    assert parse_and_strip_directive(body)[1] == _request(form, words)
    assert forward(body) == _request(form, words)


def test_a_directive_in_another_text_keeps_the_bytes():
    form = '{"n":0.70,"messages":[{"role":"user","content":[{"text":"%sA"},{"text":"%s B"}]}]}'
    for other in ("[TPK: reason=é]", r"\u005bTPK: allow=once]"):
        body = (form % ("[TPK: allow=once] ", other)).encode()
        assert parse_and_strip_directive(body)[1] == (form % ("", other)).encode()


@pytest.mark.parametrize("escapes", [False, True], ids=["letters", "escapes"])
def test_a_transform_with_another_spelling(escapes):
    """The check after the transforms compares the texts and not their spelling."""

    def body(*texts: str, escapes: bool = escapes) -> bytes:
        parts = [{"type": "text", "text": text} for text in texts]
        turn = {"messages": [{"role": "user", "content": parts}]}
        return json.dumps(turn, ensure_ascii=escapes).encode()

    def final(words: str, *texts: str) -> bytes | None:
        request, clean = (body(text, escapes=not escapes) for text in (tag + words, words))
        return _final_without_directives(request, request, clean, body(*texts))

    tag = "[TPK: allow=once reason=café] "
    example = f"Explain {tag}"
    assert final(example, example) == body(example)
    assert final("Explain", tag + "Explain") == body("Explain")
    # A transform made a copy, so nobody knows which one is the directive.
    assert final(example, tag, example) is None
    assert final(example, example, example) is None


def test_bytes_that_are_no_utf8_do_not_keep_the_directive():
    body = b'{"n":1e5,"x":"\xff","input":"[TPK: allow=once] A"}'
    directive, rest = parse_and_strip_directive(body)
    assert directive is not None
    assert rest == '{"n":1e5,"x":"\ufffd","input":"A"}'.encode()


def test_a_request_without_a_directive_is_the_same_object():
    body = _request(FORMS["claude text"], "Fix it")
    assert parse_and_strip_directive(body)[1] is body


@pytest.fixture
def forward(tmp_path):
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False

    def run(body: bytes) -> bytes:
        context = prepare_inbound(body, "m", "s", {}, config=config).context
        assert context is not None and context.tip_directive is not None
        return context.forward_body

    return run


@forms
@pytest.mark.parametrize(
    "tag",
    [
        "[TPK: max=$5] ",
        "[TPK: max=2k_tokens]\\n",
        "[TPK: allow=once] ",
        "[TPK: allow=once max=$5] ",
    ],
)
def test_the_guard_sends_the_other_bytes_as_they_came(forward, form, tag):
    assert forward(_request(form, tag + "Explain")) == _request(form, "Explain")


BLOCK = '{"type":"%s","text":"%s"}'
MERGED = {
    "claude": ('{"messages":[{"role":"user","content":[%s]}],"n":1e5}', "text"),
    "openai chat": (
        '{"messages":[{"role":"system","content":"s"},{"role":"user","content":[%s]}],"n":1e5}',
        "text",
    ),
    "openai input": ('{"input":[{"role":"user","content":[%s]}],"n":1e5}', "input_text"),
}


@pytest.mark.parametrize(("form", "kind"), MERGED.values(), ids=MERGED.keys())
@pytest.mark.parametrize("comma", [",", " ,\n "])
@pytest.mark.parametrize(
    ("texts", "left"),
    [
        (["A", "[TPK: max=$5] B"], ["A", "B"]),
        (["[TPK: max=$5] A", "[TPK: max=2k_tokens] B"], ["A", "B"]),
        (["[TPK: max=$5]", "B"], ["B"]),
        (["A", "[TPK: max=$5]", "[TPK: allow=once] ", "B [TPK: max=$5]"], ["A", "B [TPK: max=$5]"]),
        (["A", "[TPK: max=$5]"], ["A"]),  # A provider refuses an empty text.
        (["[TPK: max=$5]"], [""]),
    ],
)
def test_a_merged_turn_keeps_its_other_bytes(forward, form, kind, comma, texts, left):
    def body(parts: list[str]) -> bytes:
        return (form % comma.join(BLOCK % (kind, part) for part in parts)).encode()

    # A directive in the newest text makes the guard read the whole turn.
    if "TPK" not in texts[-1] or texts[-1].startswith("B"):
        texts, left = [*texts, "[TPK: max=$9] C"], [*left, "C"]
    # A space of the client in front of a comma stays when the text behind it goes away.
    assert forward(body(texts)).replace(b"} ]", b"}]") == body(left)


#: Background information of the client, as JSON text.
DATE = "<system-reminder>Today is Sunday.</system-reminder>"
DONE = r"<task-notification id='4'>\nDone \u00e9\n</task-notification >"
EXAMPLE = "<system-reminder>[TPK: cancel] Say [TPK: max=$1] or [TPK: allow=once].</system-reminder>"
IN_FRONT = [
    DATE,
    DATE + r"\n",
    r" \n" + DATE + r"\r\n\t\u0020",
    DATE + DATE,
    DATE + r"\n\n" + DONE + r"\n",
    EXAMPLE + r"\n",
    DATE + EXAMPLE + " ",
]
in_front = pytest.mark.parametrize("front", IN_FRONT)


@forms
@in_front
@pytest.mark.parametrize(
    "tag",
    [
        "[TPK: max=$5] ",
        r"\u005bTIP: max=2k_tokens\u005D\r\n",
        "[TPK: estimate]",
        "[TPK: allow=once max=$5] ",
        "[TPK: reroute=skip max=$5] ",
        "[TPK: max=$5] [TPK: max=$6] ",
    ],
)
def test_a_directive_behind_background_text_leaves_alone(forward, form, front, tag):
    for words in (r"Fix \u00e9 \"it\"", "", r"Explain it.\n" + DATE, "Explain " + EXAMPLE):
        assert forward(_request(form, front + tag + words)) == _request(form, front + words)


@forms
@in_front
def test_only_a_cancel_behind_background_text_is_read_and_cut(form, front):
    for words in (r"Fix \u00e9 \"it\"", "", "Explain " + EXAMPLE):
        request = _request(form, front + r"\u005bTPK: cancel] \n" + words)
        directive, body = parse_and_strip_directive(request)
        assert directive is not None and directive.cancel
        assert body == _request(form, front + words)
        for tag in (
            "[TPK: allow=once] ",
            "[TPK: bypass]",
            "[TPK: reroute=skip] ",
            "[TPK: max=$5] ",
        ):
            request = _request(form, front + tag + words)
            assert parse_and_strip_directive(request) == (None, request)


@forms
@pytest.mark.parametrize(
    "text",
    [
        *(front + "Explain it." for front in IN_FRONT),
        EXAMPLE,
        DATE + "Explain [TPK: max=$5] it.",
        DATE + "<note>x</note> [TPK: max=$5] Explain it.",
        "<system-reminder>Today [TPK: max=$5] Explain it.",
        "<system-reminder [TPK: max=$5] Explain it.",
    ],
)
def test_a_directive_in_background_text_or_in_a_sentence_stays(tmp_path, form, text):
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    body = _request(form, text)
    context = prepare_inbound(body, "m", "s", {}, config=config).context
    assert context is not None and context.tip_directive is None
    assert context.forward_body is body


@in_front
def test_each_text_of_a_merged_turn_loses_its_directive(forward, front):
    result = '{"type":"tool_result","tool_use_id":"a","content":"output"}'
    form = '{"messages":[{"role":"user","content":[%s]}],"n":1e5}'
    waiting = json.dumps(QUEUED)[1:-1]

    def body(tag: str, alone: str) -> bytes:
        texts = [front + tag + "A", waiting % (tag + "B"), front + alone, front + tag + "C"]
        return (form % ",".join([result, *(BLOCK % ("text", text) for text in texts)])).encode()

    assert forward(body("[TPK: max=$5] ", "[TPK: max=$5]")) == body("", "")


@pytest.mark.parametrize("front", ["", DATE + "\n", DATE + DATE], ids=["none", "one", "two"])
@pytest.mark.parametrize(
    ("reply", "kind"),
    [("yes", "replay"), ("no", "cancel"), ("Hm.", "reprompt")],
)
@pytest.mark.parametrize("apart", [False, True])
def test_a_held_question_with_such_a_text_gets_its_reply(tmp_path, front, reply, kind, apart):
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False

    def send(tag: str, *replies: str) -> bytes:
        texts = [{"type": "text", "text": front + tag + "Explain it."}]
        more = [{"type": "text", "text": text} for text in replies]
        contents = [texts, more] if apart and more else [texts + more]
        messages = [{"role": "user", "content": content} for content in contents]
        return json.dumps({"model": "claude-opus-5-5", "messages": messages}).encode()

    def run(body: bytes):
        return evaluate(body, "claude-opus-5-5", "s", {}, config=config)

    assert run(send("[TPK: max=1_tokens] ")).kind == "block"
    outcome = run(send("[TPK: max=1_tokens] ", reply))
    assert outcome.kind == kind
    if kind == "replay":
        assert outcome.body == send("")


@pytest.mark.parametrize(
    ("front", "found"),
    [
        ("<system-reminder>" + "x" * 10_000_000, False),
        ("<system-reminder" + "x" * 10_000_000, False),
        ("<system-reminder>" + "x" * 10_000_000 + "</system-reminder>", True),
        ("<system-reminder>x</system-reminder>" * 200_000, True),
    ],
    ids=["without an end", "without a bracket", "long", "many"],
)
def test_long_background_text_takes_linear_time(front, found):
    body = ('{"n":1.50,"input":"%s [TPK: max=$5] A"}' % front).encode()
    began = time.perf_counter()
    turn = read_turn(body)
    assert (turn.parts[-1].tip is not None) is found
    assert strip_turn(body, turn) == (body.replace(b"[TPK: max=$5] ", b"") if found else body)
    assert time.perf_counter() - began < 20  # A quadratic search takes hours.


def test_a_message_that_was_only_a_directive_goes_away_with_its_comma(forward):
    form = '{"messages":[ {"role":"user","content":"A"}%s , {"role":"user","content":"%sB"} ],"n":0.70}'
    lone = ' , {"role":"user","content":[{"text":"[TPK: max=$5]"},{"text":"[TPK: max=$6] "}]}'
    assert forward((form % (lone, "[TPK: max=$5] ")).encode()) == (form % ("", "")).encode()


def test_another_python_version_falls_back_to_the_old_way(monkeypatch):
    monkeypatch.delattr(directive_module.scanner, "py_make_scanner")
    body = b'{"n":1.50,"input":"[TPK: allow=once] A"}'
    assert parse_and_strip_directive(body)[1] == b'{"n": 1.5, "input": "A"}'


def test_both_of_two_equal_keys_count_after_a_transform():
    request = b'{"input":"[TPK: allow=once] A"}'
    twice = b'{"input":"[TPK: allow=once] A","input":"A"}'
    assert _final_without_directives(request, request, b'{"input":"A"}', twice) is None


def test_many_directives_without_an_end_take_linear_time():
    text = "[TPK: allow=once] A" + "[TPK:" * 200_000
    began = time.perf_counter()
    _, rest = parse_and_strip_directive(('{"n":1.50,"input":"%s"}' % text).encode())
    assert rest == ('{"n":1.50,"input":"%s"}' % text[18:]).encode()
    assert time.perf_counter() - began < 20  # A quadratic search takes minutes.

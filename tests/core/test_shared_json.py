# SPDX-License-Identifier: Apache-2.0
"""Readers of one request share one parsed body, with the results of ``json.loads``."""

from __future__ import annotations

import json
import threading

import pytest

from tokenpak.core import shared_json

BODIES = {
    "plain": '{"model": "café 東京", "n": [1, 2.5, null, true]}'.encode(),
    "no object": b"[1, 2]",
    "a number": b"7",
    "byte order mark": b'\xef\xbb\xbf{"model": "m"}',
    "utf-16": '{"model": "m"}'.encode("utf-16"),
    "utf-16 without a mark": '{"model": "m"}'.encode("utf-16-le"),
    "utf-32": '{"model": "m"}'.encode("utf-32"),
    "a byte that is not utf-8": b'{"model": "m\xff"}',
    "a surrogate as bytes": b'{"model": "\xed\xa0\x80"}',
    "a surrogate as an escape": b'{"model": "\\ud800"}',
    "the same key twice": b'{"model": "a", "model": "b"}',
    "not json": b'{"model": ',
    "empty": b"",
    "too deep": b"[" * 100_000,
}
WAYS = [None, "strict", "replace"]


def _result(function, *args):
    try:
        return repr(function(*args))
    except Exception as exc:
        return type(exc), str(exc)


def _plain(body, errors):
    return json.loads(body if errors is None else body.decode("utf-8", errors))


@pytest.mark.parametrize("first", WAYS)
@pytest.mark.parametrize("body", BODIES.values(), ids=BODIES)
def test_each_way_to_read_gives_the_result_of_json(body, first):
    with shared_json.shared():
        for errors in (first, *WAYS, *WAYS):
            assert _result(shared_json.read, body, errors) == _result(_plain, body, errors)
    for errors in WAYS:
        assert _result(shared_json.read, body, errors) == _result(_plain, body, errors)


@pytest.fixture
def parsed(monkeypatch):
    """The bodies that ``json.loads`` gets from the shared parser."""
    seen = []

    def loads(body):
        seen.append(body)
        return original(body)

    original = json.loads
    monkeypatch.setattr(shared_json.json, "loads", loads)
    return seen


def test_one_parse_for_all_readers(parsed):
    body = BODIES["plain"]
    with shared_json.shared():
        first = shared_json.read(body)
        assert shared_json.read(bytes(bytearray(body)), "replace") is first
        assert shared_json.read(body, "strict") is first
        shared_json.forget()
        assert shared_json.read(body) is not first
    assert len(parsed) == 2
    shared_json.read(body)
    shared_json.read(body)
    assert len(parsed) == 4


def test_the_last_three_bodies_are_kept(parsed):
    with shared_json.shared():
        for number in (1, 2, 3, 1, 4, 4, 2, 1):
            assert shared_json.read(b"[%d]" % number) == [number]
    assert parsed == [b"[1]", b"[2]", b"[3]", b"[4]", b"[1]"]


def test_a_body_that_can_change_is_not_kept(parsed):
    body = bytearray(b"[1]")
    with shared_json.shared():
        assert shared_json.read(body) == [1]
        body[1:2] = b"2"
        assert shared_json.read(body) == [2]
        assert shared_json.read("[3]") == [3]
    assert len(parsed) == 3


def test_a_request_keeps_nothing_after_its_end(parsed):
    with pytest.raises(KeyError), shared_json.shared():
        shared_json.read(b"[1]")
        with shared_json.shared():  # a held request that is sent inside another one
            shared_json.read(b"[1]")
        shared_json.read(b"[1]")
        raise KeyError
    assert len(parsed) == 2
    assert shared_json._kept.bodies is None


def test_threads_do_not_share():
    with shared_json.shared():
        mine = shared_json.read(b"[1]")
        other = []

        def run():
            other.append(shared_json.read(b"[1]"))  # work beside a request shares nothing
            with shared_json.shared():
                other.append(shared_json.read(b"[1]"))

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        assert other == [mine, mine] and all(value is not mine for value in other)
        assert shared_json.read(b"[1]") is mine

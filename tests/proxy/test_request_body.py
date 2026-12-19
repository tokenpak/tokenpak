# SPDX-License-Identifier: Apache-2.0
"""The provider gets each request body complete, and a small body cannot fill the memory."""

from __future__ import annotations

import gzip
import io
import json
import socket
import threading
import time
import tracemalloc
from email.message import Message
from types import SimpleNamespace

import pytest
import zstandard

from tokenpak.proxy import server
from tokenpak.proxy.request_body import BodyTooLarge, decode_body, read_chunked

BODY = json.dumps(
    {
        "model": "claude-opus-5-5",
        "max_tokens": 5,
        "messages": [{"role": "user", "content": "x" * 99}],
    }
).encode()
HEAD = b"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\nx-api-key: k\r\nConnection: close\r\n"
CHUNKED = b"Transfer-Encoding: chunked\r\n\r\n"


def _chunks(body, size=40, extension=b"", trailers=b""):
    pieces = [body[i : i + size] for i in range(0, len(body), size)]
    framed = [b"%X%s\r\n%s\r\n" % (len(piece), extension, piece) for piece in pieces]
    return b"".join(framed) + b"0\r\n" + trailers + b"\r\n"


def _send(proxy, data, end=False):
    """Send these bytes as they are, and return the status and the body of the answer."""
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=20) as client:
        client.sendall(data)
        if end:
            client.shutdown(socket.SHUT_WR)
        answer = b""
        while piece := client.recv(65536):
            answer += piece
    head, _, body = answer.partition(b"\r\n\r\n")
    return int(head.split()[1]), body


@pytest.mark.parametrize("coding", [b"chunked", b"Chunked "])
def test_the_name_of_the_coding_can_have_capitals(recording_proxy, coding):
    head = HEAD + b"Transfer-Encoding: %s\r\n\r\n" % coding
    assert _send(recording_proxy, head + _chunks(BODY))[0] == 200
    assert json.loads(recording_proxy.received[0].content) == json.loads(BODY)


@pytest.mark.parametrize(
    "sent",
    [
        _chunks(BODY),
        _chunks(BODY, size=len(BODY)),
        _chunks(BODY, extension=b";name=value"),
        _chunks(BODY, trailers=b"X-Checksum: 1\r\nX-Other: 2\r\n"),
    ],
    ids=["chunks", "one-chunk", "extension", "trailers"],
)
def test_the_provider_gets_a_body_that_the_client_sends_in_chunks(recording_proxy, sent):
    assert _send(recording_proxy, HEAD + CHUNKED + sent)[0] == 200
    (request,) = recording_proxy.received
    assert json.loads(request.content) == json.loads(BODY)
    assert request.headers["content-length"] == str(len(request.content))
    assert "transfer-encoding" not in request.headers


@pytest.mark.parametrize(
    "size", [b"Content-Length:  %d \r\n", b"Content-Length: %d\r\ncontent-length: %d\r\n"]
)
def test_a_size_with_spaces_or_the_same_size_twice_is_right(recording_proxy, size):
    size = size.replace(b"%d", b"%d" % len(BODY))
    assert _send(recording_proxy, HEAD + size + b"\r\n" + BODY)[0] == 200
    (request,) = recording_proxy.received
    assert json.loads(request.content) == json.loads(BODY)
    assert request.headers["content-length"] == str(len(request.content))


@pytest.mark.parametrize("size", [(1 << 32) + 1, 10**13, int("9" * 24)])
def test_a_size_that_no_memory_has_gets_an_answer(recording_proxy, size):
    status, answer = _send(recording_proxy, HEAD + b"Content-Length: %d\r\n\r\n" % size)
    assert status == 413
    message = json.loads(answer)["error"]["message"]
    assert message == "The request body is larger than 4,294,967,296 bytes."
    assert recording_proxy.received == []


def test_chunks_and_compression_work_together(recording_proxy):
    head = HEAD + b"Content-Encoding: gzip\r\n" + CHUNKED
    assert _send(recording_proxy, head + _chunks(gzip.compress(BODY)))[0] == 200
    (request,) = recording_proxy.received
    assert json.loads(request.content) == json.loads(BODY)
    assert "content-encoding" not in request.headers


def test_a_local_endpoint_reads_a_body_in_chunks(recording_proxy):
    head = HEAD.replace(b"/v1/messages", b"/v1/messages/count_tokens")
    status, answer = _send(recording_proxy, head + CHUNKED + _chunks(BODY))
    assert status == 200
    assert json.loads(answer)["input_tokens"] > 5
    assert recording_proxy.received == []


@pytest.mark.parametrize(
    "sent",
    [
        b"Content-Length: 3\r\n" + CHUNKED + _chunks(BODY),
        b"Transfer-Encoding: gzip, chunked\r\n\r\n" + _chunks(BODY),
        CHUNKED + b"zz\r\nabc\r\n0\r\n\r\n",
        CHUNKED + b"+3\r\nabc\r\n0\r\n\r\n",
        CHUNKED + b"-3\r\nabc\r\n0\r\n\r\n",
        CHUNKED + b"3\r\nabcd\r\n0\r\n\r\n",
        CHUNKED + b"ff\r\nabc",
        CHUNKED + b"3\r\nabc\r\n",
        CHUNKED,
        b"Content-Length: abc\r\n\r\n" + BODY,
        b"Content-Length: -5\r\n\r\n" + BODY,
        b"Content-Length: 1_0\r\n\r\n" + BODY,
        b"Content-Length: \xb2\r\n\r\n" + BODY,
        b"Content-Length: 3\r\nContent-Length: %d\r\n\r\n" % len(BODY) + BODY,
        b"Transfer-Encoding: chunked\r\nTransfer-Encoding: gzip\r\n\r\n" + _chunks(BODY),
        CHUNKED + _chunks(BODY)[:-2],
        CHUNKED + _chunks(BODY, trailers=b"a: b\r\n" * 100),
        b"Content-Length: 5000\r\n\r\n" + BODY,
    ],
    ids=[
        "two-sizes",
        "two-codings",
        "size-is-text",
        "plus",
        "minus",
        "chunk-too-long",
        "cut-chunk",
        "no-last-chunk",
        "no-chunk",
        "length-is-text",
        "length-below-zero",
        "length-with-underscore",
        "length-is-no-plain-digit",
        "two-lengths",
        "two-coding-lines",
        "no-end",
        "too-many-trailers",
        "cut-body",
    ],
)
def test_a_body_with_a_wrong_size_does_not_go_to_the_provider(recording_proxy, sent):
    status, answer = _send(recording_proxy, HEAD + sent, end=True)
    assert status == 400
    assert json.loads(answer)["error"]["type"] == "invalid_request_body"
    assert recording_proxy.received == []


def test_a_refused_target_has_its_own_error(recording_proxy):
    """The proxy does not read the body of a request that it refuses anyway."""
    head = HEAD.replace(b"POST /", b"POST http://not-allowed.example/")
    status, answer = _send(recording_proxy, head + CHUNKED + b"zz\r\n", end=True)
    assert status == 403
    assert json.loads(answer)["error"]["type"] != "invalid_request_body"


def test_a_body_that_was_put_together_has_one_size():
    handler = object.__new__(server._ProxyHandler)
    handler.command, handler.rfile = "POST", io.BytesIO(_chunks(BODY))
    handler.headers = Message()
    handler.headers["Transfer-Encoding"] = "chunked"
    for _ in range(2):
        assert handler._accept_body_framing()
    assert handler.headers.items() == [("Content-Length", str(len(BODY)))]
    assert handler.rfile.read() == BODY


def _zstd_without_size(body):
    compressor = zstandard.ZstdCompressor().compressobj()
    return compressor.compress(body) + compressor.flush()


COMPRESS = {
    "gzip": ("gzip", gzip.compress),
    "zstd": ("zstd", zstandard.ZstdCompressor().compress),
    "zstd-without-size": ("zstd", _zstd_without_size),
}


@pytest.mark.parametrize("form", [*COMPRESS, "chunks"])
def test_a_body_above_the_limit_gets_413(recording_proxy, monkeypatch, form):
    monkeypatch.setenv("TOKENPAK_MAX_DECOMPRESSED_REQUEST_BYTES", str(len(BODY) - 1))
    if form == "chunks":
        sent = CHUNKED + _chunks(BODY)
    else:
        encoding, compress = COMPRESS[form]
        body = compress(BODY)
        sent = b"Content-Encoding: %s\r\n" % encoding.encode()
        sent += b"Content-Length: %d\r\n\r\n" % len(body) + body
    status, answer = _send(recording_proxy, HEAD + sent)
    assert status == 413
    error = json.loads(answer)["error"]
    assert error["type"] == "request_too_large"
    assert "TOKENPAK_MAX_DECOMPRESSED_REQUEST_BYTES" in error["message"]
    assert recording_proxy.received == []
    monkeypatch.setenv("TOKENPAK_MAX_DECOMPRESSED_REQUEST_BYTES", str(len(BODY)))
    assert _send(recording_proxy, HEAD + sent)[0] == 200


@pytest.mark.parametrize("form", COMPRESS)
def test_a_small_body_cannot_fill_the_memory(monkeypatch, form):
    monkeypatch.setenv("TOKENPAK_MAX_DECOMPRESSED_REQUEST_BYTES", "1000000")
    encoding, compress = COMPRESS[form]
    bomb = compress(bytes(30_000_000))
    assert len(bomb) < 40_000
    tracemalloc.start()
    try:
        with pytest.raises(BodyTooLarge):
            decode_body(bomb, encoding)
        assert tracemalloc.get_traced_memory()[1] < 3_000_000
    finally:
        tracemalloc.stop()


def test_chunks_above_the_limit_are_not_kept():
    source = io.BytesIO(_chunks(bytes(4_000_000), size=1_000_000))
    tracemalloc.start()
    try:
        with pytest.raises(BodyTooLarge):
            read_chunked(source, 1_000_000)
        assert tracemalloc.get_traced_memory()[1] < 3_000_000
    finally:
        tracemalloc.stop()
    assert source.read() == b"", "the client can send all of it and read the refusal"


@pytest.mark.parametrize("size", [1_000, 4_001])
def test_the_proxy_does_not_read_a_body_without_end(size):
    source = io.BytesIO(_chunks(bytes(9_000), size=size))
    with pytest.raises(BodyTooLarge):
        read_chunked(source, 1_000)
    assert source.tell() < 4_100


@pytest.mark.parametrize("limit", ["", "x", "0", "-1"])
def test_a_wrong_limit_does_not_stop_the_proxy(monkeypatch, limit):
    monkeypatch.setenv("TOKENPAK_MAX_DECOMPRESSED_REQUEST_BYTES", limit)
    if limit in ("0", "-1"):
        assert decode_body(gzip.compress(b"a"), "gzip") == (b"a", True)
        with pytest.raises(BodyTooLarge):
            decode_body(gzip.compress(b"ab"), "gzip")
    else:
        assert decode_body(gzip.compress(BODY), "GZIP ") == (BODY, True)


def test_a_body_in_several_parts_is_complete_or_an_error():
    assert decode_body(gzip.compress(b"a") + gzip.compress(b"b"), "gzip") == (b"ab", True)
    for body, encoding in [
        (gzip.compress(BODY)[:-9], "gzip"),
        (zstandard.compress(BODY)[:-9], "zstd"),
        (_zstd_without_size(BODY)[:-9], "zstd"),
        (zstandard.compress(b"a") + zstandard.compress(b"b"), "zstd"),
        (_zstd_without_size(b"a") + _zstd_without_size(b"b"), "zstd"),
        (_zstd_without_size(b"") + _zstd_without_size(b"b"), "zstd"),
        (_zstd_without_size(BODY) + b"x" * 9, "zstd"),
        (b"not compressed", "zstd"),
        (b"not compressed", "gzip"),
        (BODY, "br"),
    ]:
        with pytest.raises(ValueError) as caught:
            decode_body(body, encoding)
        assert not isinstance(caught.value, BodyTooLarge)


@pytest.fixture
def tunnel(recording_proxy, monkeypatch):
    """``tunnel(provider, early)``: a client connection through CONNECT to this provider."""
    monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
    closing = []

    def connect(provider, early=b""):
        listener = socket.create_server(("127.0.0.1", 0))

        def serve():
            connection, _ = listener.accept()
            with connection:
                provider(connection)

        threading.Thread(target=serve, daemon=True).start()
        client = socket.create_connection(("127.0.0.1", recording_proxy.port), timeout=30)
        closing.extend((listener, client))
        address = b"127.0.0.1:%d" % listener.getsockname()[1]
        client.sendall(b"CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n" % (address, address) + early)
        answer = b""
        while not answer.endswith(b"\r\n\r\n"):
            answer += client.recv(1)
        assert b" 200 " in answer.splitlines()[0]
        return client

    yield connect
    for item in closing:
        item.close()


def _read_all(connection):
    data = b""
    while piece := connection.recv(1 << 20):
        data += piece
    return data


DATA = bytes(range(256)) * 40_000


def test_a_tunnel_loses_no_data_when_a_side_reads_slowly(tunnel, monkeypatch):
    received = []

    def provider(connection):
        time.sleep(0.5)
        received.append(_read_all(connection))
        connection.sendall(DATA)

    # A socket can take a part of the data only.
    send = socket.socket.send
    monkeypatch.setattr(socket.socket, "send", lambda self, data: send(self, data[:50_000]))
    client = tunnel(provider)
    client.sendall(DATA)
    client.shutdown(socket.SHUT_WR)
    time.sleep(0.5)
    assert _read_all(client) == DATA
    assert received == [DATA]


def test_a_tunnel_without_data_ends_after_two_minutes(tunnel, monkeypatch):
    late = threading.Event()
    clock = SimpleNamespace(
        time=lambda: time.time() + 121 * late.is_set(), sleep=time.sleep, monotonic=time.monotonic
    )
    monkeypatch.setattr(server, "time", clock)
    ended = threading.Event()
    client = tunnel(lambda connection: (_read_all(connection), ended.set()))
    time.sleep(0.1)
    assert not ended.is_set()
    late.set()
    assert _read_all(client) == b""
    assert ended.wait(5)


def test_a_tunnel_keeps_data_that_comes_with_the_request(tunnel):
    client = tunnel(
        lambda connection: connection.sendall(connection.recv(100) + b" back"), b"early"
    )
    assert _read_all(client) == b"early back"

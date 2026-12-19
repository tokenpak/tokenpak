# SPDX-License-Identifier: Apache-2.0
"""Read the body of a client request: chunked bodies and compressed bodies, with a size limit."""

from __future__ import annotations

import gzip
import io
import os
import re
from typing import BinaryIO

LIMIT_ENV = "TOKENPAK_MAX_DECOMPRESSED_REQUEST_BYTES"
_DEFAULT_LIMIT = 64 * 1024 * 1024
_PIECE = 64 * 1024
_CHUNK_SIZE = re.compile(rb"([0-9A-Fa-f]{1,15})[ \t]*(;[^\r\n]*)?\r?\n")


class BodyTooLarge(ValueError):
    """The body is larger than the limit after it was put together or decompressed."""

    def __init__(self, limit: int) -> None:
        super().__init__(
            f"The request body is larger than {limit:,} bytes. Set {LIMIT_ENV} to change the limit."
        )


def body_limit() -> int:
    """The most bytes of a body whose full size the client does not declare."""
    try:
        return max(1, int(os.environ.get(LIMIT_ENV, _DEFAULT_LIMIT)))
    except ValueError:
        return _DEFAULT_LIMIT


def read_chunked(source: BinaryIO, limit: int) -> bytes:
    """Read a body that the client sends in chunks (RFC 9112, section 7.1).

    A body above the limit is read to its end but not kept, so that the client
    can read the refusal.
    """
    body = bytearray()
    size = 0
    while True:
        head = _CHUNK_SIZE.fullmatch(source.readline(_PIECE))
        if head is None:
            raise ValueError("A chunk of the request body has no valid size.")
        left = int(head[1], 16)
        if not left:
            break
        size += left
        while left:
            piece = source.read(min(left, _PIECE))
            if not piece:
                break  # the end of the input, not of the chunk
            left -= len(piece)
            if size <= limit:
                body += piece
        if source.readline(3) not in (b"\r\n", b"\n"):
            raise ValueError("A chunk of the request body does not have its size.")
    while source.readline(_PIECE) not in (b"\r\n", b"\n", b""):
        pass  # fields after the last chunk
    if size > limit:
        raise BodyTooLarge(limit)
    return bytes(body)


def decode_body(body: bytes, content_encoding: str) -> tuple[bytes, bool]:
    """Decode a supported HTTP request body for safe JSON processing.

    Native Codex currently sends Responses API bodies as zstd. Once decoded,
    the proxy forwards ordinary JSON and removes Content-Encoding rather than
    pretending the modified body is still compressed. A small body can become
    very large, so no step uses more memory than the limit.
    """
    encoding = content_encoding.strip().lower()
    if not body or encoding in {"", "identity"}:
        return body, False
    limit = body_limit()
    try:
        if encoding == "gzip":
            return _gunzip(body, limit), True
        if encoding == "zstd":
            return _unzstd(body, limit), True
    except BodyTooLarge:
        raise
    except Exception as exc:
        raise ValueError("request body could not be decoded") from exc
    raise ValueError("unsupported request content encoding")


def _gunzip(body: bytes, limit: int) -> bytes:
    decoded = bytearray()
    with gzip.GzipFile(fileobj=io.BytesIO(body)) as source:
        while piece := source.read(_PIECE):
            if len(decoded) + len(piece) > limit:
                raise BodyTooLarge(limit)
            decoded += piece
    return bytes(decoded)


def _unzstd(body: bytes, limit: int) -> bytes:
    import zstandard

    decoder = zstandard.ZstdDecompressor()
    # A declared size replaces max_output_size, so it needs its own check.
    if zstandard.frame_content_size(body) > limit:
        raise BodyTooLarge(limit)
    try:
        return decoder.decompress(body, max_output_size=limit, allow_extra_data=False)
    except zstandard.ZstdError:
        size = 0
        with decoder.stream_reader(body) as source:
            while piece := source.read(_PIECE):
                size += len(piece)
                if size > limit:
                    raise BodyTooLarge(limit) from None
        raise

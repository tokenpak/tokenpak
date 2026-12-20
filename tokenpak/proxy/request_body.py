# SPDX-License-Identifier: Apache-2.0
"""Read the body of a client request: chunked bodies and compressed bodies, with a size limit."""

from __future__ import annotations

__all__: list[str] = []

import gzip
import io
import os
import re
from typing import BinaryIO

LIMIT_ENV = "TOKENPAK_MAX_DECOMPRESSED_REQUEST_BYTES"
_DEFAULT_LIMIT = 64 * 1024 * 1024
_PIECE = 64 * 1024
_CHUNK_SIZE = re.compile(rb"([0-9A-Fa-f]+)[ \t]*(;[^\r\n]*)?\r?\n")
#: A buffer for a larger body could not be made, and the client would get no answer.
MOST_DECLARED = 1 << 32


class BodyTooLarge(ValueError):
    """The body is larger than the limit after it was put together or decompressed."""

    def __init__(self, limit: int) -> None:
        change = "" if limit == MOST_DECLARED else f" Set {LIMIT_ENV} to change the limit."
        super().__init__(f"The request body is larger than {limit:,} bytes.{change}")


def body_limit() -> int:
    """The most bytes of a body whose full size the client does not declare."""
    try:
        return max(1, int(os.environ.get(LIMIT_ENV, _DEFAULT_LIMIT)))
    except ValueError:
        return _DEFAULT_LIMIT


def read_chunked(source: BinaryIO, limit: int) -> bytes:
    """Read a body that the client sends in chunks (RFC 9112, section 7.1).

    A client reads the refusal of a body above the limit when it has sent the
    body. So the rest is read, up to four times the limit, but not kept.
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
        if size > 4 * limit:
            raise BodyTooLarge(limit)
        while left:
            piece = source.read(min(left, _PIECE))
            if not piece:
                break  # the end of the input, not of the chunk
            left -= len(piece)
            if size <= limit:
                body += piece
        if source.readline(3) not in (b"\r\n", b"\n"):
            raise ValueError("A chunk of the request body does not have its size.")
    for _ in range(100):  # fields after the last chunk
        if source.readline(_PIECE) in (b"\r\n", b"\n"):
            break
    else:
        raise ValueError("The request body has no end.")
    if size > limit:
        raise BodyTooLarge(limit)
    return bytes(body)


def decode_body(body: bytes, content_encoding: str) -> tuple[bytes, bool]:
    """Decode a supported HTTP request body for safe JSON processing.

    Native Codex currently sends Responses API bodies as zstd. Once decoded,
    the proxy forwards ordinary JSON and removes Content-Encoding rather than
    pretending the modified body is still compressed. A small body can become
    very large, so no step uses much more memory than the limit.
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
    size = 0
    with decoder.stream_reader(body, read_across_frames=True) as source:
        while piece := source.read(_PIECE):
            size += len(piece)
            if size > limit:
                raise BodyTooLarge(limit)
    # The reader above does not see that a body is cut. This call does, but it
    # decodes only the first frame.
    decoded = decoder.decompress(body, max_output_size=size or 1)
    if len(decoded) != size:
        raise ValueError("The body has more than one frame.")
    return decoded

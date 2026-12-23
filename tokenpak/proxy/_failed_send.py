# SPDX-License-Identifier: Apache-2.0
"""What is known about a request to the provider that failed.

The type of an exception does not tell whether an answer had begun, or whether
the request used a connection that had been idle. ``Send`` keeps these facts for
one send. An exception object cannot keep them, because a transport can raise the
same one for a later send.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

try:
    from h2.errors import ErrorCodes
    from h2.events import ConnectionTerminated, StreamReset
except ImportError:  # Without h2, all connections use HTTP/1.1.
    ConnectionTerminated = StreamReset = None  # type: ignore[assignment,misc]

# No part of the request left this host. True only while no answer has begun.
NOT_SENT_EXCEPTIONS: tuple[type[Exception], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
)


@dataclass(slots=True)
class Send:
    """The facts about one send. Each send gets a new object."""

    # The answer that had begun when the send failed.
    answer: httpx.Response | None = None
    # A failure of the body that the caller handled inside ``ConnectionPool.stream``.
    # The pool does not see it otherwise.
    handled_error: Exception | None = None


def _http2_event(exc: BaseException) -> object:
    """The event of ``h2`` that ended a request.

    ``httpcore`` gives it as the argument of the error that ``httpx`` wraps.
    """
    cause = exc.__cause__
    return cause.args[0] if cause is not None and cause.args else None


def _stream_id(exc: BaseException) -> int:
    """The HTTP/2 stream of the request that failed, or 1, the lowest, if unknown."""
    try:
        trace = exc.request.extensions["trace"]  # type: ignore[attr-defined]
    except (AttributeError, KeyError, RuntimeError):  # RuntimeError: no request is set.
        return 1
    return getattr(trace, "stream_id", None) or 1


def stream_was_refused(exc: BaseException) -> bool:
    """Whether the provider refused the HTTP/2 stream before any processing.

    RFC 9113, section 8.7: REFUSED_STREAM guarantees this, and so does a GOAWAY
    whose last stream is before this one.
    """
    event = _http2_event(exc)
    if ConnectionTerminated is not None and isinstance(event, ConnectionTerminated):
        return event.last_stream_id is not None and event.last_stream_id < _stream_id(exc)
    return (
        StreamReset is not None
        and isinstance(event, StreamReset)
        and event.remote_reset
        and event.error_code == ErrorCodes.REFUSED_STREAM
    )


def _was_closed(exc: BaseException) -> bool:
    """Whether the other side closed the connection without an error."""
    if not isinstance(exc, httpx.RemoteProtocolError):
        return False
    event = _http2_event(exc)
    if ConnectionTerminated is not None and isinstance(event, ConnectionTerminated):
        return event.error_code == ErrorCodes.NO_ERROR
    # The texts of httpcore and h11. Other protocol errors, such as the end of one
    # HTTP/2 stream or an answer that is not HTTP, come on an open connection.
    return str(exc).startswith(("Server disconnected", "peer closed connection"))


def _was_reset(exc: BaseException) -> bool:
    """Whether the operating system reported the loss of an open connection."""
    if not isinstance(exc, (httpx.ReadError, httpx.WriteError)):
        return False
    # ``httpcore`` raises its error again "from None", so the cause is only the
    # context. A custom transport can make a chain with a cycle.
    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, ConnectionError):
            return True
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    return False


def origin(url: str) -> str:
    """The scheme, host and port of *url*, also when it names no port."""
    parts = httpx.URL(url)
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    return f"{parts.scheme}://{parts.host}:{port}"


def connection_ended(exc: BaseException) -> bool:
    """Whether the connection itself ended. A timeout or a stream error is no such end."""
    return _was_closed(exc) or _was_reset(exc)


def was_not_processed(exc: BaseException, answer: httpx.Response | None) -> bool:
    """Whether the provider certainly did no work for the request that failed."""
    return answer is None and (isinstance(exc, NOT_SENT_EXCEPTIONS) or stream_was_refused(exc))

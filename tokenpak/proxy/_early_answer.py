# SPDX-License-Identifier: Apache-2.0
"""End an HTTP/2 upload that the provider has already answered or refused.

``httpcore`` looks at an answer only after it has sent the whole body. If the
provider refuses a large request early, the send waits for permission to go on,
until the read limit. ``httpcore`` has no public way to see the refusal, so this
module replaces two of its private methods. If ``httpcore`` does not look as
expected, nothing is replaced, and such a request ends at the read limit.

The async server does not need this, because it uses only HTTP/1.1.
"""

from __future__ import annotations

import functools
import logging
from typing import Any

from h2.events import ResponseReceived, StreamEnded, StreamReset
from h2.exceptions import NoAvailableStreamIDError

logger = logging.getLogger(__name__)

_REPLACED = ("_wait_for_outgoing_flow", "_send_request_body")
# The methods that this module relies on, with names that they must use.
_EXPECTED = {
    "_wait_for_outgoing_flow": "_h2_state local_flow_control_window _receive_events",
    "_send_request_body": "_send_stream_data",
    "_send_stream_data": "_wait_for_outgoing_flow",
    "_receive_events": "_events",
    "_response_closed": "_events _used_all_stream_ids close",
    "is_available": "_used_all_stream_ids",
    "handle_request": "_max_streams_semaphore get_next_available_stream_id _receive_response",
}


class _UploadCut(Exception):
    """The rest of the body has no use."""


def _is_error(events: Any) -> bool:
    """Whether *events* are a complete answer with an error status."""
    return any(isinstance(event, StreamEnded) for event in events) and any(
        int(dict(event.headers)[b":status"]) >= 400
        for event in events
        if isinstance(event, ResponseReceived)
    )


def _wait_for_outgoing_flow(self: Any, request: Any, stream_id: int) -> int:
    while True:
        events = self._events.get(stream_id, ())
        if any(isinstance(event, StreamReset) for event in events):
            raise _UploadCut
        state = self._h2_state
        flow: int = min(state.local_flow_control_window(stream_id), state.max_outbound_frame_size)
        if flow != 0:
            return flow
        if _is_error(events):
            raise _UploadCut
        self._receive_events(request)


def _no_stream(connection: Any) -> int:
    # The request that asks holds a place, which ``httpcore`` does not give back here.
    connection._max_streams_semaphore.release()
    raise NoAvailableStreamIDError("an upload on this connection was cut")


def install(connection: Any) -> bool:
    """Replace the methods of *connection*, the class of ``httpcore`` for HTTP/2."""
    try:
        codes = {name: getattr(connection, name).__code__ for name in _EXPECTED}
        expected = all(set(_EXPECTED[n].split()) <= set(c.co_names) for n, c in codes.items())
        expected &= all(
            codes[name].co_varnames[: codes[name].co_argcount] == ("self", "request", "stream_id")
            for name in _REPLACED
        )
    except AttributeError:
        expected = False
    if not expected:
        logger.warning("This httpcore is unknown: early HTTP/2 refusals end at the read limit.")
        return False
    send_request_body = connection._send_request_body

    def _send_request_body(self: Any, request: Any, stream_id: int) -> None:
        try:
            send_request_body(self, request, stream_id)
        except _UploadCut:
            # No other request may use this connection. It closes after its last stream.
            self._h2_state.get_next_available_stream_id = functools.partial(_no_stream, self)
            self._used_all_stream_ids = True

    connection._wait_for_outgoing_flow = _wait_for_outgoing_flow
    connection._send_request_body = _send_request_body
    return True

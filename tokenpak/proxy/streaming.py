"""
TokenPak SSE / Streaming utilities.

Provides:
- extract_sse_tokens(): parse SSE bytes → usage dict
- _extract_sse_tokens(): legacy alias used by runtime/proxy.py
- StreamUsage: dataclass for streaming usage metrics
- StreamHandler: buffered stream handler with gzip support
- iter_sse_events(): iterate parsed events from SSE bytes

Merged from proxy/ and agent.proxy/.
"""

__all__ = (
    "IncrementalUsageTracker",
    "StreamHandler",
    "StreamUsage",
    "extract_sse_tokens",
    "iter_sse_events",
)

import io
import json
import logging
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Dict, Iterator

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# StreamUsage dataclass (merged from agent.proxy.streaming)
# ---------------------------------------------------------------------------


@dataclass
class StreamUsage:
    """Usage metrics extracted from streaming response."""

    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    def to_dict(self) -> Dict[str, int]:
        return {
            "output_tokens": self.output_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
        }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _extract_sse_usage(sse_bytes: bytes) -> dict[str, object] | None:
    """Return the provider's cumulative usage object from an SSE copy.

    The stream itself is never rewritten. Anthropic splits usage between
    ``message_start`` and ``message_delta``; OpenAI Responses puts the final
    object under ``response.completed.response.usage``; Gemini uses
    ``usageMetadata``. Later cumulative values win while fields emitted only
    at stream start are retained. The output count of ``message_start`` is no
    count of the answer, which comes later, so it is left out.
    """
    merged: dict[str, object] = {}
    found = False
    for event in iter_sse_events(sse_bytes):
        if not isinstance(event, Mapping):
            continue

        candidates: list[object] = []
        if event.get("type") == "message_start":
            message = event.get("message")
            usage = message.get("usage") if isinstance(message, Mapping) else None
            if isinstance(usage, Mapping):
                candidates.append({k: v for k, v in usage.items() if k != "output_tokens"})

        candidates.extend((event.get("usage"), event.get("usageMetadata")))
        response = event.get("response")
        if isinstance(response, Mapping):
            candidates.extend((response.get("usage"), response.get("usageMetadata")))

        for candidate in candidates:
            if isinstance(candidate, Mapping):
                merged.update({str(key): value for key, value in candidate.items()})
                found = True
    return merged if found else None


#: The fields that lead to generated text in the answers of all providers.
_GENERATED = frozenset(
    (
        *("delta", "message", "content", "parts"),
        *("text", "refusal", "reasoning", "reasoning_content", "thinking", "summary", "code"),
        *("tool_calls", "function", "function_call", "functionCall", "executableCode"),
        *("name", "arguments", "partial_json", "input", "args"),
    )
)


def _generated_chars(value: object) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(map(_generated_chars, value))
    # The provider writes the result of a tool that it runs. It is no output.
    if not isinstance(value, Mapping) or str(value.get("type")).endswith("_tool_result"):
        return 0
    return sum(
        len(json.dumps(part, ensure_ascii=False))
        if part and name in ("input", "args") and isinstance(part, Mapping)
        else _generated_chars(part)
        for name, part in value.items()
        if name in _GENERATED
        # Some servers send the same reasoning in both fields.
        and not (name == "reasoning" and value.get("reasoning_content"))
    )


def received_output_tokens(answer: bytes, *, streaming: bool) -> int:
    """Estimate the output from the text of an answer, at four characters per token.

    For an answer without an output count: a Chat Completions stream reports none
    unless the client asks for it, and a stream that stops early has no end.
    Output that the provider does not send, such as hidden reasoning, is missing.
    """
    # The other fields repeat the text, or they are settings of the request.
    if streaming:
        messages = iter_sse_events(answer)
        parts = ("delta", "content_block", "choices", "candidates")
    else:
        try:
            messages = [json.loads(answer)]
        except ValueError:
            return 0
        parts = ("choices", "candidates", "content", "output")
    chars = sum(
        _generated_chars([message.get(name) for name in parts])
        for message in messages
        if isinstance(message, Mapping) and message.get("type") != "response.audio.delta"
    )
    return (chars + 3) // 4


def stream_has_error(answer: bytes) -> bool:
    """Whether the provider sent an error in a stream that started with status 200."""
    return any(
        isinstance(message, Mapping)
        and (message.get("error") or message.get("type") in ("error", "response.failed"))
        for message in iter_sse_events(answer)
    )


def decode_received(received: bytes, encoding: str) -> bytes:
    """Decode a stream that can stop at any byte. Return ``b""`` for unreadable data."""
    import httpx

    try:
        return httpx.Response(200, headers={"Content-Encoding": encoding}, content=received).content
    except Exception:
        if encoding.strip().lower() != "zstd":
            return b""
    # httpx refuses zstd data without an end, unlike gzip data.
    decoded = b""
    try:
        import zstandard

        while received:
            frame = zstandard.ZstdDecompressor().decompressobj()
            decoded += frame.decompress(received)
            received = frame.unused_data
    except Exception:
        logger.debug("zstd stream is not readable", exc_info=True)
    return decoded


#: Stands for ``data: [DONE]``, which is not JSON. So no JSON value can be equal to it.
_DONE = object()
#: The last events of a stream, by the end of the request path: the text to look for, and
#: the type of the event. Gemini has no such event.
_END_EVENTS: dict[str, dict[bytes, object]] = {
    "/v1/messages": {b"message_stop": "message_stop"},
    "/chat/completions": {b"[DONE]": _DONE},
    "/responses": {
        b"response.completed": "response.completed",
        b"response.incomplete": "response.incomplete",
        b"response.failed": "response.failed",
    },
}
#: The most bytes to look at for the end. The client waits for its error during this check.
_END_LIMIT = 2_000_000


def _decoded_up_to_limit(received: bytes, encoding: str) -> bytes:
    """Decode a gzip or deflate stream that broke off. Return ``b""`` over the limit.

    This stops after the part that passes the limit. A part of 1 KB decodes to 1.1 MB at most.
    """
    import httpx

    decoded = bytearray()
    parts = (received[at : at + 1024] for at in range(0, len(received), 1024))
    try:
        headers = {"Content-Encoding": encoding}
        for part in httpx.Response(200, headers=headers, content=parts).iter_bytes():
            decoded += part
            if len(decoded) > _END_LIMIT:
                return b""
    except Exception:
        logger.debug("the encoded stream is not readable")
        return b""
    return bytes(decoded)


def _sse_event(frame: bytes) -> object:
    """The JSON value of one complete SSE event, ``{}`` without data, None if not readable."""
    text = b"\n".join(line[5:] for line in frame.split(b"\n") if line.startswith(b"data:"))
    if text.strip() == b"[DONE]":
        return {"type": _DONE}
    try:
        return json.loads(text) if text.strip() else {}
    except (ValueError, RecursionError):
        return None


def _gemini_reason(value: object, name: str) -> bool:
    reason = value.get(name) if isinstance(value, Mapping) else None
    reason = reason.strip() if isinstance(reason, str) else ""
    return bool(reason) and not reason.endswith("_UNSPECIFIED")


def _gemini_finished(events: Iterable[object]) -> bool:
    """Whether the prompt is blocked, or each candidate has a reason in its last event."""
    finished: dict[str | None, bool] = {}  # by index, and None for the prompt
    for event in events:
        candidates = event.get("candidates") or [] if isinstance(event, Mapping) else None
        if not isinstance(event, Mapping) or not isinstance(candidates, list):
            return False  # It can hold a part of a candidate.
        if _gemini_reason(event.get("promptFeedback"), "blockReason"):
            finished[None] = True
        for candidate in candidates:
            index = candidate.get("index") if isinstance(candidate, Mapping) else None
            finished[str(index or 0)] = _gemini_reason(candidate, "finishReason")
    return bool(finished) and all(finished.values())


def stream_end_received(received: bytes, url: str, encoding: str = "") -> bool:
    """Whether a stream that broke off already had the end marker of the protocol of ``url``.

    The end of the protocol does not mean that the answer is complete or good: a stream
    also ends with ``response.failed``, at a length limit or at a content filter. So this
    only names the phase of a failure. It is not for usage or cost.
    """
    path = url.partition("?")[0].rstrip("/")
    gemini = path.endswith(":streamGenerateContent")
    ends = next((ends for end, ends in _END_EVENTS.items() if path.endswith(end)), {})
    encoding = encoding.strip().lower()
    packed = encoding in ("gzip", "deflate")
    if not packed and encoding not in ("", "identity"):  # A small part could become huge.
        return False
    long = len(received) > _END_LIMIT
    # An end marker is at the end. For Gemini, and to decode, all of the stream is necessary.
    if not (gemini or ends) or (long and (gemini or packed)):
        return False
    data = _decoded_up_to_limit(received, encoding) if packed else received[-_END_LIMIT:]
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if gemini and data[:64].lstrip().startswith(b"["):  # without ``alt=sse``
        try:
            return _gemini_finished(json.loads(data))
        except (ValueError, RecursionError):  # cut, or too deep to read
            return False
    # A client ignores the part after the last blank line, because that event is not complete.
    *frames, rest = data.split(b"\n\n")
    if gemini:
        # A comment holds no text of the answer, but a data line does, also if it is cut.
        cut = any(line and b"data:".startswith(line[:5]) for line in rest.split(b"\n"))
        return not cut and _gemini_finished(map(_sse_event, frames))
    for frame in frames[1:] if long else frames:
        if any(text in frame for text in ends):
            event = _sse_event(frame)
            if isinstance(event, Mapping) and event.get("type") in ends.values():
                return True
    return False


def _usage_int(usage: Mapping[str, object], *names: str) -> int | None:
    for name in names:
        value = usage.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _sse_data_payload(line: str) -> str | None:
    """Return an SSE data payload, accepting the optional post-colon space."""
    line = line.strip()
    if not line.startswith("data:"):
        return None
    payload = line[5:]
    return payload[1:] if payload.startswith(" ") else payload


def extract_sse_tokens(sse_bytes: bytes) -> Dict[str, int]:
    """
    Extract token usage metrics from raw SSE stream bytes.

    Supports:
    - Anthropic: message_start (cache tokens) + message_delta (output tokens)
    - OpenAI: usage.completion_tokens

    Returns dict with keys:
        output_tokens, cache_read_input_tokens, cache_creation_input_tokens,
        cache_creation_ephemeral_1h_input_tokens,
        cache_creation_ephemeral_5m_input_tokens

    The ``cache_creation_ephemeral_*`` keys are populated from the
    ``usage.cache_creation`` sub-object when Anthropic includes the per-TTL
    breakdown (extended cache feature). They default to 0 otherwise — additive,
    backward-compatible with existing callers that only read the flat total.
    """
    result: Dict[str, int] = {
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_creation_ephemeral_1h_input_tokens": 0,
        "cache_creation_ephemeral_5m_input_tokens": 0,
    }
    usage = _extract_sse_usage(sse_bytes)
    if usage is None:
        return result

    output_tokens = _usage_int(
        usage,
        "output_tokens",
        "completion_tokens",
        "candidatesTokenCount",
        "candidates_token_count",
    )
    if output_tokens is not None:
        result["output_tokens"] = output_tokens

    cache_read_tokens = _usage_int(
        usage,
        "cache_read_input_tokens",
        "cachedContentTokenCount",
        "cached_content_token_count",
    )
    if cache_read_tokens is None:
        details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
        if isinstance(details, Mapping):
            cache_read_tokens = _usage_int(details, "cached_tokens")
    if cache_read_tokens is not None:
        result["cache_read_input_tokens"] = cache_read_tokens

    cache_creation_tokens = _usage_int(usage, "cache_creation_input_tokens")
    if cache_creation_tokens is not None:
        result["cache_creation_input_tokens"] = cache_creation_tokens

    cache_creation = usage.get("cache_creation")
    if isinstance(cache_creation, Mapping):
        one_hour = _usage_int(cache_creation, "ephemeral_1h_input_tokens")
        five_minutes = _usage_int(cache_creation, "ephemeral_5m_input_tokens")
        if one_hour is not None:
            result["cache_creation_ephemeral_1h_input_tokens"] = one_hour
        if five_minutes is not None:
            result["cache_creation_ephemeral_5m_input_tokens"] = five_minutes

    return result


def _extract_sse_stop_reason(sse_bytes: bytes) -> str:
    """
    Extract the final ``stop_reason`` from raw SSE stream bytes.

    Anthropic streams carry the stop reason in the ``message_delta`` event
    (``delta.stop_reason``). This is a read-only observation on the buffered
    stream copy - the forwarded bytes are never modified. Returns the last
    non-empty stop_reason seen (streams emit exactly one in practice), or
    ``""`` when the stream contains none (e.g. errored / truncated streams,
    non-Anthropic providers).
    """
    stop_reason = ""
    try:
        text = sse_bytes.decode("utf-8", errors="replace")
        for line in text.splitlines():
            data_str = _sse_data_payload(line)
            if data_str is None:
                continue
            if data_str == "[DONE]":
                continue
            try:
                event = json.loads(data_str)
            except (ValueError, RecursionError):
                continue
            if event.get("type") != "message_delta":
                continue
            delta = event.get("delta")
            if isinstance(delta, dict):
                value = delta.get("stop_reason")
                if value:
                    stop_reason = str(value)
    except Exception:
        # Fail-open: stop_reason observation must never break stream handling.
        return stop_reason
    return stop_reason


# Legacy name used by runtime/proxy.py
_extract_sse_tokens = extract_sse_tokens


def iter_sse_events(stream_bytes: bytes) -> Iterator[Dict[str, Any]]:
    """Yield parsed JSON events from raw SSE bytes.

    Gemini sends one JSON list of the same events when the URL has no ``alt=sse``.
    """
    text = stream_bytes.decode("utf-8", errors="replace")
    if text[:64].lstrip().startswith("["):
        # One entry at a time, because a stream can stop before the end of the list.
        decoder, at = json.JSONDecoder(), text.index("[") + 1
        while True:
            while text[at : at + 1] in (",", " ", "\r", "\n", "\t"):
                at += 1
            try:
                event, at = decoder.raw_decode(text, at)
            except (ValueError, RecursionError):  # cut, or too deep to read
                return
            yield event
    for line in text.splitlines():
        data_str = _sse_data_payload(line)
        if data_str is None:
            continue
        if data_str == "[DONE]":
            continue
        try:
            yield json.loads(data_str)
        except (ValueError, RecursionError):
            continue


# ---------------------------------------------------------------------------
# StreamHandler (merged from agent.proxy.streaming)
# ---------------------------------------------------------------------------


class StreamHandler:
    """
    Handles streaming responses with buffering and metrics extraction.

    Supports gzip decompression and chunk-by-chunk forwarding.
    """

    def __init__(self, content_encoding: str = ""):
        self._buffer = io.BytesIO()
        self._chunk_count = 0
        self._decompressor = None
        # Line-level buffer: accumulates partial text until a newline arrives.
        # Prevents cross-chunk SSE parse failures when a data: line is split
        # across two recv() calls.
        self._line_buffer: str = ""

        if "gzip" in content_encoding:
            self._decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)

    def process_chunk(self, chunk: bytes) -> bytes:
        """Process a chunk: decompress if needed, buffer for later analysis.

        Cross-chunk SSE lines are held in self._line_buffer until a newline
        arrives, then flushed into self._buffer as a complete line.
        """
        self._chunk_count += 1
        if self._decompressor:
            try:
                chunk = self._decompressor.decompress(chunk)
            except Exception:
                pass
        if chunk:
            text = chunk.decode("utf-8", errors="replace")
            self._line_buffer += text
            # Flush all complete lines into the byte buffer; keep the remainder.
            while "\n" in self._line_buffer:
                line, self._line_buffer = self._line_buffer.split("\n", 1)
                self._buffer.write((line + "\n").encode("utf-8"))
        return chunk

    def get_buffer(self) -> bytes:
        """Get all buffered data, flushing any partial line held in the line buffer."""
        if self._line_buffer:
            self._buffer.write(self._line_buffer.encode("utf-8"))
            self._line_buffer = ""
        return self._buffer.getvalue()

    def extract_usage(self) -> Dict[str, int]:
        """Extract usage metrics from buffered stream."""
        return extract_sse_tokens(self.get_buffer())

    @property
    def chunk_count(self) -> int:
        """Number of chunks processed."""
        return self._chunk_count


# ---------------------------------------------------------------------------
# IncrementalUsageTracker (live output-token count mid-stream)
# ---------------------------------------------------------------------------


class IncrementalUsageTracker:
    """Tracks ``output_tokens`` from ``message_delta`` events as chunks arrive.

    A read-only observation on the bytes already being forwarded to the
    client — never mutates or delays them. Feed it each raw chunk as it is
    written; ``output_tokens`` reflects the greatest cumulative value the
    provider has sent so far this stream. Provider observations may arrive
    out of order, but the live count never decreases. This does not change
    the end-of-stream ``extract_sse_tokens()`` semantics.

    Cleartext SSE only. A ``content-encoding: gzip`` stream cannot be
    decompressed incrementally chunk-by-chunk (``zlib`` needs the whole
    frame in general, and a partial gzip member does not decode to valid
    UTF-8 text), so callers should not feed gzip-encoded chunks — the
    tracker would just fail its per-line ``json.loads`` calls and the count
    would stay at 0 until the caller stops feeding it. The persisted,
    end-of-stream token count (via ``extract_sse_tokens`` on the fully
    buffered + decoded stream) is unaffected either way; this class only
    powers the *live, in-flight* count, not anything written to monitor.db.
    """

    def __init__(self) -> None:
        self._line_buffer: str = ""
        self.output_tokens: int = 0

    def feed(self, chunk: bytes) -> int:
        """Feed one raw chunk; return the live ``output_tokens`` count so far."""
        if not chunk:
            return self.output_tokens
        try:
            text = chunk.decode("utf-8", errors="replace")
        except Exception:
            return self.output_tokens
        self._line_buffer += text
        while "\n" in self._line_buffer:
            line, self._line_buffer = self._line_buffer.split("\n", 1)
            payload = _sse_data_payload(line)
            if payload is None or payload == "[DONE]":
                continue
            try:
                event = json.loads(payload)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict) or event.get("type") != "message_delta":
                continue
            usage = event.get("usage")
            if isinstance(usage, Mapping):
                value = _usage_int(usage, "output_tokens", "completion_tokens")
                if value is not None:
                    self.output_tokens = max(self.output_tokens, value)
        return self.output_tokens

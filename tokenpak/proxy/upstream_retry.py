# SPDX-License-Identifier: Apache-2.0
"""Bounded upstream retry policy for proxy send failures.

The policy is deliberately request-boundary scoped: it may retry before any
client-visible output, but it never restarts a stream after headers or chunks
have been emitted.

A request that the provider can have processed is never sent again, because the
provider can charge for each send. Only these are repeated: a send that did not
reach the provider, an explicit refusal (429, 503), and a GET or HEAD request.
"""

from __future__ import annotations

__all__ = (
    "NON_RETRYABLE_UPSTREAM_STATUSES",
    "RETRYABLE_UPSTREAM_EXCEPTIONS",
    "RETRYABLE_UPSTREAM_STATUSES",
    "RateLimitBackoff",
    "RetryDecision",
    "UpstreamRetryPolicy",
    "UpstreamTruncatedJSONError",
    "build_terminal_recovery_payload",
    "extract_tip_plan_id",
    "local_json_body_is_valid",
    "persist_failed_request_metadata",
    "request_is_deterministic",
    "response_has_truncated_json",
)

import hashlib
import json
import logging
import os
import re
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

import httpx

from tokenpak import _paths
from tokenpak.core import shared_json
from tokenpak.proxy._failed_send import was_not_processed
from tokenpak.proxy.handlers.rate_limit import RateLimitBackoff
from tokenpak.proxy.url_credentials import without_credentials

_logger = logging.getLogger(__name__)

# Failures of the transport. ``was_not_processed`` names those with a known outcome.
RETRYABLE_UPSTREAM_EXCEPTIONS: tuple[type[Exception], ...] = (
    httpx.RemoteProtocolError,
    httpx.LocalProtocolError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.ConnectError,
    httpx.TimeoutException,
)
# A body with a bad encoding, or an error while closing. After a refusal, the
# status decides. Alone they allow no other send, also not for a GET.
_ANSWER_EXCEPTIONS = (httpx.DecodingError, httpx.CloseError)

RETRYABLE_UPSTREAM_STATUSES = frozenset({429, 502, 503, 504})
# A gateway got no good answer from the server behind it, which can have done the work.
_UNKNOWN_OUTCOME_STATUSES = frozenset({502, 504})
# The provider refused the request. This stays true when the body breaks off.
_REFUSED_STATUSES = frozenset({429, 503})
NON_RETRYABLE_UPSTREAM_STATUSES = frozenset({400, 401, 403, 404})

_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "openai-api-key",
        "anthropic-api-key",
        "x-goog-api-key",
        "cookie",
        "set-cookie",
    }
)


@dataclass(frozen=True)
class RetryDecision:
    """Decision returned by :class:`UpstreamRetryPolicy`."""

    should_retry: bool
    delay_seconds: float = 0.0
    reason: str = ""


_CHARGE_NOTE = (
    "The provider may have processed and charged the request, so TokenPak did not "
    "send it again. If you send it again, the provider can charge it again."
)


def _failure_message(exc: BaseException, outcome_unknown: bool) -> str:
    """Tell the client about a failure of the transport, without the text of *exc*."""
    if not outcome_unknown:
        return f"The request to the provider failed ({type(exc).__name__})."
    if isinstance(exc, httpx.TimeoutException):
        return f"The provider did not answer in time. {_CHARGE_NOTE}"
    return f"The provider gave no complete answer ({type(exc).__name__}). {_CHARGE_NOTE}"


def _with_charge_note(envelope: bytes) -> bytes:
    """Add the note to an error body that TokenPak made for a gateway error."""
    data = json.loads(envelope)
    data["error"]["message"] = f"{data['error']['message']} {_CHARGE_NOTE}"
    return json.dumps(data, ensure_ascii=False).encode()


def _refusal_before(answer: httpx.Response | None) -> httpx.Response | None:
    """The refusal (429 or 503) that broke off, with a complete body."""
    if answer is None or answer.status_code not in _REFUSED_STATUSES:
        return None
    about_body = {b"content-type", b"content-length", b"content-encoding", b"transfer-encoding"}
    return httpx.Response(
        answer.status_code,
        # The bytes, because a provider can send text that is not ASCII.
        headers=[item for item in answer.headers.raw if item[0].lower() not in about_body],
        json={
            "error": {
                "type": "upstream_error",
                "message": (
                    f"The provider refused the request with HTTP {answer.status_code}. "
                    "The rest of its answer did not arrive."
                ),
            }
        },
    )


class UpstreamTruncatedJSONError(Exception):
    """Raised when upstream returns truncated JSON after retries are exhausted."""


def _header_get(headers: Mapping[str, object] | None, name: str) -> Optional[str]:
    if not headers:
        return None
    wanted = name.lower()
    for key, value in headers.items():
        if str(key).lower() == wanted:
            return str(value)
    return None


def _parse_retry_after(raw: object) -> Optional[float]:
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if value < 0:
        return None
    return value


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _looks_jsonish(headers: Mapping[str, object] | None, body: bytes | None) -> bool:
    content_type = (_header_get(headers, "content-type") or "").lower()
    if "json" in content_type:
        return True
    stripped = (body or b"").lstrip()
    return stripped.startswith((b"{", b"["))


def local_json_body_is_valid(
    body: bytes | None, headers: Mapping[str, object] | None = None
) -> bool:
    """Return False only for clearly JSON request bodies that fail local parse."""

    if not body or not _looks_jsonish(headers, body):
        return True
    try:
        shared_json.read(body, "strict")
    except Exception:
        return False
    return True


def request_is_deterministic(
    body: bytes | None, headers: Mapping[str, object] | None = None
) -> bool:
    """Detect request-level deterministic mode without mutating the body."""

    deterministic_header = _header_get(headers, "x-tokenpak-deterministic")
    if deterministic_header and deterministic_header.strip().lower() in {"1", "true", "on"}:
        return True
    if not body:
        return False
    lowered = body[:8192].lower()
    if b"[tip:" in lowered and b"deterministic=on" in lowered:
        return True
    try:
        data = shared_json.read(body, "strict")
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    tokenpak = data.get("tokenpak")
    if isinstance(tokenpak, dict) and tokenpak.get("deterministic") is True:
        return True
    metadata = data.get("metadata")
    if isinstance(metadata, dict):
        md_tokenpak = metadata.get("tokenpak")
        if isinstance(md_tokenpak, dict) and md_tokenpak.get("deterministic") is True:
            return True
        if metadata.get("deterministic") is True:
            return True
    return False


def extract_tip_plan_id(
    headers: Mapping[str, object] | None,
    body: bytes | None,
    request_id: str,
) -> str:
    """Extract a stable plan id when present, else derive one from request id."""

    for name in (
        "x-tokenpak-plan-id",
        "x-tip-plan-id",
        "x-tokenpak-tip-plan-id",
        "tip-plan-id",
    ):
        value = _header_get(headers, name)
        if value:
            return value
    if body:
        try:
            data = shared_json.read(body, "strict")
        except Exception:
            data = None
        if isinstance(data, dict):
            for key in ("tip_plan_id", "plan_id", "request_plan_id"):
                value = data.get(key)
                if value:
                    return str(value)
            metadata = data.get("metadata")
            if isinstance(metadata, dict):
                for key in ("tip_plan_id", "plan_id", "request_plan_id"):
                    value = metadata.get(key)
                    if value:
                        return str(value)
    return f"tip-plan-{request_id}"


def remaining_content_encoding(headers: httpx.Headers) -> str:
    """The codings that are still on a body which HTTPX has decoded, or ``""``.

    ``content`` and ``iter_bytes`` remove the codings that this HTTPX
    installation knows, and leave the others. The answer to the client must name
    only those, or the client tries to decode the body a second time.
    """
    from httpx._decoders import SUPPORTED_DECODERS

    return ", ".join(
        coding
        for coding in headers.get_list("content-encoding", split_commas=True)
        if coding.strip().lower() not in SUPPORTED_DECODERS
    )


def client_headers(
    headers: httpx.Headers | Mapping[str, str], *, decoded: bool = True
) -> list[tuple[str, str]]:
    """The headers of the provider for the client, in their order.

    Headers about the connection are left out. Latin-1 keeps each byte of a value:
    a provider can send other text, and ``send_header`` accepts only Latin-1. A
    value with a line break is left out: HTTP/2 can carry one, and in HTTP/1 it
    would be a new header. With ``decoded``, the body is the one that HTTPX gives.
    """
    headers = httpx.Headers(headers)
    headers.encoding = "latin-1"
    dropped = {"connection", "keep-alive", "transfer-encoding", "content-length"}
    if decoded:
        dropped.add("content-encoding")
    sent = [(name, value) for name, value in headers.multi_items() if name not in dropped]
    if decoded and (encoding := remaining_content_encoding(headers)):
        sent.append(("content-encoding", encoding))
    return [(name, value) for name, value in sent if not re.search(r"[\r\n\0]", name + value)]


def response_has_truncated_json(
    status_code: int,
    headers: Mapping[str, object] | None,
    body: bytes | None,
) -> bool:
    """Return True for invalid/truncated upstream JSON received before output."""

    content_encoding = (_header_get(headers, "content-encoding") or "").lower()
    if content_encoding and content_encoding != "identity":
        return False
    if status_code >= 400 or not body or not _looks_jsonish(headers, body):
        return False
    try:
        json.loads(body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        msg = exc.msg.lower()
        return (
            "unterminated" in msg
            or "expecting value" in msg
            or "expecting ',' delimiter" in msg
            or "expecting property name" in msg
        )
    except UnicodeDecodeError:
        return True
    return False


@dataclass
class UpstreamRetryPolicy:
    """Shared bounded retry behavior for streaming and non-streaming sends."""

    max_attempts: int = 3
    retry_enabled: bool = True
    deterministic: bool = False
    local_request_valid: bool = True
    backoff: RateLimitBackoff | None = None
    client_handles_rate_limits: bool = False
    # GET and HEAD: a second send has no further effect.
    safe_method: bool = False
    # The user approved one send. HTTP 503 does not prove that no work was done,
    # so only a 429 or a send that did not reach the provider is repeated.
    approved_once: bool = False

    @classmethod
    def from_env(
        cls,
        body: bytes | None = None,
        headers: Mapping[str, object] | None = None,
        *,
        target_url: str | None = None,
        method: str | None = None,
    ) -> "UpstreamRetryPolicy":
        raw_attempts = os.environ.get("TOKENPAK_UPSTREAM_RETRIES", "3")
        try:
            max_attempts = max(1, int(raw_attempts))
        except ValueError:
            max_attempts = 3
        deterministic = request_is_deterministic(body, headers)
        local_valid = local_json_body_is_valid(body, headers)
        # Codex handles the limits of a ChatGPT plan itself. Repeating those
        # requests here hides the answer of the provider behind up to two
        # 60-second waits. Select by the resolved endpoint, never by a client
        # header or model name.
        client_handles_rate_limits = False
        if isinstance(target_url, str):
            try:
                target = httpx.URL(target_url)
                client_handles_rate_limits = (
                    target.scheme in {"http", "https"}
                    and target.host == "chatgpt.com"
                    and target.path == "/backend-api/codex/responses"
                )
            except (httpx.InvalidURL, ValueError, UnicodeError):
                pass
        return cls(
            max_attempts=max_attempts,
            retry_enabled=not deterministic and local_valid,
            deterministic=deterministic,
            local_request_valid=local_valid,
            client_handles_rate_limits=client_handles_rate_limits,
            safe_method=method in ("GET", "HEAD"),
            backoff=RateLimitBackoff(
                base_wait=_float_env("TOKENPAK_UPSTREAM_RETRY_BASE_WAIT", 0.2),
                max_wait=_float_env("TOKENPAK_UPSTREAM_RETRY_MAX_WAIT", 60.0),
                jitter_factor=0.0,
            ),
        )

    @property
    def retryable_exceptions(self) -> tuple[type[Exception], ...]:
        """The exceptions that ``retry_for_exception`` can allow to repeat."""
        if self.safe_method:
            return RETRYABLE_UPSTREAM_EXCEPTIONS
        return (*RETRYABLE_UPSTREAM_EXCEPTIONS, *_ANSWER_EXCEPTIONS)

    def is_retryable_exception(self, exc: Exception) -> bool:
        """Whether *exc* is a failure of the transport. ``retry_for_exception`` decides."""
        return isinstance(exc, RETRYABLE_UPSTREAM_EXCEPTIONS)

    def outcome_unknown(self, exc: BaseException, answer: httpx.Response | None = None) -> bool:
        """Whether the provider can have processed the request that failed with *exc*.

        *answer* is the answer to this send that had begun.
        """
        if self.safe_method:
            return False
        if answer is not None:
            return answer.status_code not in _REFUSED_STATUSES
        return isinstance(
            exc, (*self.retryable_exceptions, UpstreamTruncatedJSONError)
        ) and not was_not_processed(exc, answer)

    def status_outcome_unknown(self, status_code: int | None) -> bool:
        """Whether an answer leaves open that the provider processed the request."""
        return not self.safe_method and status_code in _UNKNOWN_OUTCOME_STATUSES

    @property
    def sends_once(self) -> bool:
        """Whether the request has one send, which then gets a new connection."""
        return (
            self.max_attempts <= 1 or self.approved_once or self._blocked_reason(False) is not None
        )

    def _blocked_reason(self, stream_started: bool) -> Optional[str]:
        if self.deterministic:
            return "deterministic_mode"
        if not self.local_request_valid:
            return "invalid_local_request_json"
        if stream_started:
            return "client_output_already_started"
        if not self.retry_enabled:
            return "retry_disabled"
        return None

    def _delay(self, attempt: int, retry_after: object = None) -> float:
        backoff = self.backoff or RateLimitBackoff(base_wait=0.2, max_wait=2.5, jitter_factor=0.0)
        return backoff.wait_time(attempt, retry_after=_parse_retry_after(retry_after))

    def retry_for_exception(
        self,
        exc: Exception,
        attempt: int,
        *,
        stream_started: bool,
        answer: httpx.Response | None = None,
    ) -> RetryDecision:
        blocked = self._blocked_reason(stream_started)
        if blocked:
            return RetryDecision(False, reason=blocked)
        if (
            answer is not None
            and answer.status_code in _REFUSED_STATUSES
            and isinstance(exc, self.retryable_exceptions)
        ):
            return self.retry_for_response(
                answer.status_code, answer.headers, attempt, stream_started=stream_started
            )
        if not self.is_retryable_exception(exc):
            return RetryDecision(False, reason="non_retryable_exception")
        if self.outcome_unknown(exc, answer):
            return RetryDecision(False, reason="outcome_unknown")
        if attempt >= self.max_attempts - 1:
            return RetryDecision(False, reason="attempts_exhausted")
        return RetryDecision(
            True,
            delay_seconds=self._delay(attempt),
            reason=type(exc).__name__,
        )

    def retry_for_response(
        self,
        status_code: int,
        headers: Mapping[str, object] | None,
        attempt: int,
        *,
        stream_started: bool,
    ) -> RetryDecision:
        blocked = self._blocked_reason(stream_started)
        if blocked:
            return RetryDecision(False, reason=blocked)
        if self.preserve_rate_limit_response(status_code):
            return RetryDecision(False, reason="client_handles_rate_limit")
        if status_code in NON_RETRYABLE_UPSTREAM_STATUSES:
            return RetryDecision(False, reason=f"non_retryable_http_{status_code}")
        if status_code not in RETRYABLE_UPSTREAM_STATUSES:
            return RetryDecision(False, reason=f"non_retryable_http_{status_code}")
        if self.status_outcome_unknown(status_code):
            return RetryDecision(False, reason="outcome_unknown")
        if self.approved_once and status_code != 429:
            return RetryDecision(False, reason="approved_for_one_send")
        if attempt >= self.max_attempts - 1:
            return RetryDecision(False, reason="attempts_exhausted")
        retry_after = _header_get(headers, "retry-after") if status_code == 429 else None
        return RetryDecision(
            True,
            delay_seconds=self._delay(attempt, retry_after=retry_after),
            reason=f"http_{status_code}",
        )

    def preserve_rate_limit_response(self, status_code: int) -> bool:
        """Whether the client gets this answer at once and unchanged."""
        return self.client_handles_rate_limits and status_code == 429

    def retry_for_truncated_json(
        self,
        attempt: int,
        *,
        stream_started: bool,
    ) -> RetryDecision:
        blocked = self._blocked_reason(stream_started)
        if blocked:
            return RetryDecision(False, reason=blocked)
        if not self.safe_method:
            return RetryDecision(False, reason="outcome_unknown")
        if attempt >= self.max_attempts - 1:
            return RetryDecision(False, reason="attempts_exhausted")
        return RetryDecision(
            True,
            delay_seconds=self._delay(attempt),
            reason="truncated_upstream_json",
        )


def build_terminal_recovery_payload(
    *,
    request_id: str,
    tip_plan_id: str,
    error_type: str,
    message: str,
    stream_started: bool,
    recovery_record: str | None = None,
) -> dict[str, Any]:
    """Build the structured terminal recovery error envelope."""

    error = {
        "type": error_type,
        "message": message,
        "request_id": request_id,
        "tip_plan_id": tip_plan_id,
        "recovery_status": "terminally_failed",
        "retryable": False,
        "stream_started": stream_started,
        "continue_later": True,
    }
    if recovery_record:
        error["recovery_record"] = recovery_record
    return {"error": error}


def _redact_headers(headers: Mapping[str, object] | None) -> dict[str, str]:
    if not headers:
        return {}
    return {
        str(key): str(value)
        for key, value in headers.items()
        if str(key).lower() not in _SENSITIVE_HEADERS
    }


def _windows_recovery_sddl() -> str:
    """Build a protected DACL for the process user and system administrators."""
    if sys.platform != "win32":
        raise OSError("Windows recovery ACLs are only available on Windows")
    import ctypes
    from ctypes import wintypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security.OpenProcessToken.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    )
    security.GetTokenInformation.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    security.ConvertSidToStringSidW.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    )
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.LocalFree.argtypes = (wintypes.HLOCAL,)
    kernel.LocalFree.restype = wintypes.HLOCAL

    token = wintypes.HANDLE()
    token_query = 0x0008
    token_user = 1
    if not security.OpenProcessToken(wintypes.HANDLE(-1), token_query, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        security.GetTokenInformation(token, token_user, None, 0, ctypes.byref(size))
        if not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        info = ctypes.create_string_buffer(size.value)
        if not security.GetTokenInformation(token, token_user, info, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        # TOKEN_USER starts with a SID pointer. Keep its backing buffer alive.
        sid = ctypes.cast(info, ctypes.POINTER(ctypes.c_void_p))[0]
        sid_text = wintypes.LPWSTR()
        if not security.ConvertSidToStringSidW(sid, ctypes.byref(sid_text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return f"D:P(A;;FA;;;{sid_text.value})(A;;FA;;;SY)(A;;FA;;;BA)"
        finally:
            kernel.LocalFree(sid_text)
    finally:
        kernel.CloseHandle(token)


class _UnsafeWindowsRecoveryPath(PermissionError):
    pass


@contextmanager
def _open_windows_recovery_path(
    path: Path, *, directory: bool, acl: bool = False, share_write: bool = False
) -> Iterator[int | None]:
    """Open the actual object and deny rename or deletion while it is in use."""
    if sys.platform != "win32":
        raise OSError("Windows recovery handles are only available on Windows")
    import ctypes
    from ctypes import wintypes

    class FileInformation(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("times", wintypes.FILETIME * 3),
            ("volume_serial", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandle.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(FileInformation),
    )
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    access = 0x80  # FILE_READ_ATTRIBUTES
    if acl:
        access |= 0x60000  # READ_CONTROL | WRITE_DAC
    share = 0x01 | (0x02 if share_write else 0)  # FILE_SHARE_READ | FILE_SHARE_WRITE
    flags = 0x02200000  # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT
    handle = kernel.CreateFileW(str(path), access, share, None, 3, flags, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = FileInformation()
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if (
            info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or bool(info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory
            or (not directory and info.links != 1)
        ):
            raise _UnsafeWindowsRecoveryPath("Unsafe Windows recovery path identity")
        yield handle
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def _windows_recovery_directory(path: Path) -> Iterator[Path]:
    # Check each component before creating anything below it and keep it open
    # through publication. Never resolve a reparse point to its target.
    absolute = Path(os.path.abspath(path))
    if absolute == absolute.parent:
        raise PermissionError("Windows recovery directory cannot be a volume root")
    with ExitStack() as stack:
        for directory in (*reversed(absolute.parents), absolute):
            try:
                stack.enter_context(_open_windows_recovery_path(directory, directory=True))
            except FileNotFoundError:
                directory.mkdir(exist_ok=True)
                stack.enter_context(_open_windows_recovery_path(directory, directory=True))
        yield absolute


def _set_windows_recovery_acl(path: Path, sddl: str, *, directory: bool = False) -> None:
    if sys.platform != "win32":
        raise OSError("Windows recovery ACLs are only available on Windows")
    import ctypes
    from ctypes import wintypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    )
    security.SetKernelObjectSecurity.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
    )
    security.GetKernelObjectSecurity.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    security.GetSecurityDescriptorControl.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    )
    kernel.LocalFree.argtypes = (wintypes.HLOCAL,)
    kernel.LocalFree.restype = wintypes.HLOCAL

    descriptor = ctypes.c_void_p()
    if not security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # A handle-based ACL update affects only this object, without
        # propagating changes to unrelated children of a configured directory.
        with _open_windows_recovery_path(
            path, directory=directory, acl=True, share_write=True
        ) as handle:
            dacl_security_information = 0x00000004
            if not security.SetKernelObjectSecurity(handle, dacl_security_information, descriptor):
                raise ctypes.WinError(ctypes.get_last_error())
            size = wintypes.DWORD()
            security.GetKernelObjectSecurity(
                handle, dacl_security_information, None, 0, ctypes.byref(size)
            )
            if not size.value:
                raise ctypes.WinError(ctypes.get_last_error())
            actual = ctypes.create_string_buffer(size.value)
            if not security.GetKernelObjectSecurity(
                handle, dacl_security_information, actual, size, ctypes.byref(size)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            control = wintypes.WORD()
            revision = wintypes.DWORD()
            if not security.GetSecurityDescriptorControl(
                actual, ctypes.byref(control), ctypes.byref(revision)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            if not control.value & 0x1000:  # SE_DACL_PROTECTED
                raise PermissionError("Windows recovery path did not retain a protected DACL")
    finally:
        kernel.LocalFree(descriptor)


def _is_windows_recovery_record(path: Path) -> bool:
    try:
        with path.open(encoding="utf-8") as record:
            payload = json.load(record)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(payload, dict)
        and isinstance(payload.get("request_id"), str)
        and f"{payload['request_id']}.json" == path.name
        and payload.get("supports_hidden_replay") is False
        and isinstance(payload.get("continue_requires_visible_turn"), bool)
        and isinstance(payload.get("recovery_status"), str)
        and isinstance(payload.get("created_at"), (int, float))
        and isinstance(payload.get("body_sha256"), str)
        and isinstance(payload.get("body_preview_utf8"), str)
    )


def _protect_windows_recovery_records(directory: Path, sddl: str) -> None:
    for candidate in directory.iterdir():
        if not candidate.name.lower().endswith(".json"):
            continue
        with ExitStack() as stack:
            try:
                stack.enter_context(_open_windows_recovery_path(candidate, directory=False))
            except FileNotFoundError:
                continue
            except _UnsafeWindowsRecoveryPath:
                # Leave unsafe entries alone. Publication refuses any collision.
                continue
            if _is_windows_recovery_record(candidate):
                _set_windows_recovery_acl(candidate, sddl)


def _write_windows_recovery_record(path: Path, text: str) -> None:
    operation = "validate recovery directory"
    try:
        with _windows_recovery_directory(path.parent) as directory:
            path = directory / path.name
            operation = "protect recovery directory"
            sddl = _windows_recovery_sddl()
            _set_windows_recovery_acl(directory, sddl, directory=True)
            operation = "protect existing recovery records"
            _protect_windows_recovery_records(directory, sddl)
            operation = "create recovery staging file"
            record = tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False)
            staged_path = Path(record.name)
            try:
                with record:
                    operation = "protect staged recovery record"
                    _set_windows_recovery_acl(staged_path, sddl)
                    operation = "write staged recovery record"
                    record.write(text)
                operation = "publish recovery record"
                # Windows rename fails atomically if the destination exists.
                # A prior record keeps its identity even for a repeated request ID.
                staged_path.rename(path)
            finally:
                staged_path.unlink(missing_ok=True)
    except OSError:
        # Exception details can include a request-controlled filename.
        _logger.warning("Could not %s", operation)
        raise


def _write_posix_recovery_record(path: Path, text: str) -> None:
    # Stage each write in a private file and replace the record after closing it.
    record = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False)
    staged_path = Path(record.name)
    try:
        with record:
            record.write(text)
        staged_path.replace(path)
    finally:
        staged_path.unlink(missing_ok=True)


_RECOVERY_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_WINDOWS_RECOVERY_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", re.IGNORECASE)


def _valid_recovery_request_id(request_id: str) -> bool:
    return (
        isinstance(request_id, str)
        and request_id not in {".", ".."}
        and _RECOVERY_REQUEST_ID.fullmatch(request_id) is not None
        and _WINDOWS_RECOVERY_DEVICE.fullmatch(request_id.partition(".")[0]) is None
    )


def _recovery_dir() -> Path:
    return Path(
        os.path.expanduser(
            os.environ.get(
                "TOKENPAK_UPSTREAM_RECOVERY_DIR",
                str(_paths.write_home() / "recovery" / "upstream"),
            )
        )
    )


def _prepare_recovery_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def persist_failed_request_metadata(
    *,
    request_id: str,
    tip_plan_id: str,
    target_url: str,
    method: str,
    headers: Mapping[str, object] | None,
    body: bytes | None,
    stream_started: bool,
    recovery_status: str,
    error_type: str,
    error_message: str,
) -> Optional[Path]:
    """Persist redacted metadata when the request ID can name a recovery record."""

    if not _valid_recovery_request_id(request_id):
        _logger.warning("Could not validate recovery record name")
        return None

    try:
        recovery_dir = _recovery_dir()
        path = recovery_dir / f"{request_id}.json"
        if path.resolve().parent != recovery_dir.resolve():
            raise PermissionError("Recovery record resolves outside its directory")
    except (OSError, RuntimeError):
        _logger.warning("Could not validate recovery record path")
        return None

    try:
        body_bytes = body or b""
        payload = {
            "request_id": request_id,
            "tip_plan_id": tip_plan_id,
            "target_url": without_credentials(target_url),
            "method": method,
            "headers": _redact_headers(headers),
            "body_sha256": hashlib.sha256(body_bytes).hexdigest() if body else "",
            "body_bytes": len(body_bytes),
            "body_preview_utf8": body_bytes[:2048].decode("utf-8", errors="replace"),
            "stream_started": stream_started,
            "recovery_status": recovery_status,
            "error_type": error_type,
            "error_message": error_message[:1000],
            "created_at": time.time(),
            "supports_hidden_replay": False,
            "continue_requires_visible_turn": stream_started,
        }
        if os.environ.get("TOKENPAK_RETRY_PERSIST_BODY", "0") == "1":
            payload["body_utf8"] = body_bytes.decode("utf-8", errors="replace")
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        if os.name == "nt":
            _write_windows_recovery_record(path, text)
        else:
            _prepare_recovery_dir(recovery_dir)
            _write_posix_recovery_record(path, text)
        return path
    except OSError:
        if os.name != "nt":
            _logger.warning("Could not write recovery record")
        return None

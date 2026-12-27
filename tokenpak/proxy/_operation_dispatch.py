"""Single POST for a host with verified identity and an operation budget.

Private integration boundary. The ordinary proxy does not yet have a trusted
source of stable operation IDs. A host must authenticate and admit the request,
pin the account, effective endpoint and provider headers, then call this once.
Never derive authority from an inbound plan ID, retry hint or session header.

The ledger is the guarantee, not the transport. The claim is committed before
the send and says ``uncertain``. Only this module's proof that no request byte
left can release it. A crash, a cancellation or any other error changes nothing.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

import httpx

from ._operation_ledger import Claim, LedgerUnavailable, Operation, OperationLedger
from .connection_pool import ConnectionPool
from .execution_ledger import hash_request

_FORBIDDEN_HEADER_NAMES: frozenset[str] = frozenset(
    {"host", ":authority", "content-length", "transfer-encoding", "connection", "expect"}
)

# RFC 9110 HTTP field-name token grammar (matching h11).
_RFC9110_FIELD_NAME_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")


@dataclass(frozen=True)
class Attempt:
    operation: Operation
    claim: Claim
    response: httpx.Response | None = field(default=None, repr=False)


class UncertainSend(RuntimeError):
    """Transport failed after request bytes may have left the proxy."""

    def __init__(self, attempt: Attempt) -> None:
        self.attempt = attempt
        super().__init__(f"Provider outcome unknown. Keep reference {attempt.claim.reference}.")


class PreSendFailure(RuntimeError):
    """Provable pre-send failure before any request bytes left the proxy.

    The operation claim has been transitioned to ``unsent`` and its capacity
    reservation released, allowing a normal policy-checked retry.
    """

    def __init__(self, attempt: Attempt, *, reason: str) -> None:
        self.attempt = attempt
        self.reason = reason
        super().__init__(
            f"Request definitively unsent before dispatch ({reason}); "
            f"reservation released for reference {attempt.claim.reference}."
        )


class _SendTrace:
    """``httpx`` trace hook that tells whether request bytes may have left.

    ``httpcore`` reports each step before it takes it. Only the steps that open
    a direct connection are known to send nothing of the request, so any other
    step counts as a possible send, including a proxy's CONNECT.
    """

    _NOTHING_SENT = (
        "connection.connect_tcp.",
        "connection.connect_unix_socket.",
        "connection.start_tls.",
    )

    def __init__(self) -> None:
        self.connecting = False
        self.may_have_sent = False

    def __call__(self, name: str, info: Mapping[str, object]) -> None:
        if name.startswith(self._NOTHING_SENT):
            self.connecting = True
        else:
            self.may_have_sent = True

    def proves_unsent(self, exc: Exception) -> bool:
        """Whether *exc* ended the attempt while the connection was being opened."""
        return (
            isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
            and self.connecting
            and not self.may_have_sent
        )


def _redact_request_target(raw_path: str) -> str:
    """Hash the query string so that secrets in it never reach disk or repr."""
    path, _, query = raw_path.partition("?")
    return f"{path}?sha256={hash_request(query.encode('ascii'))[:16]}" if query else path


def _validate_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Refuse what the transport would refuse later, while nothing is claimed yet."""
    outgoing = dict(headers)
    for name, value in outgoing.items():
        if type(name) is not str or type(value) is not str:
            raise ValueError("Headers must be str name/value pairs in single-send dispatch")
        if not value.isascii() or not _RFC9110_FIELD_NAME_RE.fullmatch(name):
            raise ValueError("Invalid header name or non-ASCII value in single-send dispatch")
        if value != value.strip(" \t"):
            raise ValueError("Header values must not have leading or trailing whitespace")
        if any((ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F for c in value):
            raise ValueError("Invalid control character in header value for single-send dispatch")
        if name.lower() in _FORBIDDEN_HEADER_NAMES:
            raise ValueError("Forbidden authority or framing header in single-send dispatch")
    return outgoing


def _endpoint(url: str) -> httpx.URL:
    """Return the normalized HTTPS endpoint that is both recorded and sent."""
    if type(url) is not str:
        raise ValueError("Expected a fixed provider endpoint")
    target = httpx.URL(url)
    if target.scheme != "https" or not target.host or target.userinfo or target.fragment:
        raise ValueError("Expected an absolute HTTPS endpoint without userinfo or fragment")
    if target.port is not None and not 1 <= target.port <= 65535:
        raise ValueError("Expected a valid destination port in 1..65535")
    # One endpoint must not become two destinations by its spelling. A second
    # parse drops the default port of HTTPS://host:443, and ``raw_path`` gives an
    # empty path its slash.
    target = httpx.URL(str(target))
    return httpx.URL(f"https://{target.netloc.decode('ascii')}{target.raw_path.decode('ascii')}")


@contextmanager
def send_once(
    ledger: OperationLedger,
    pool: ConnectionPool,
    *,
    operation_id: str,
    caller: str,
    project: str,
    account: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    reserve: int,
    ttl: int,
    repeat_of: str | None = None,
) -> Iterator[Attempt]:
    """Reserve before opening the connection, including for streamed replies.

    The host owns all scope fields. Deduplication keys on
    ``(caller, project, operation_id)`` so cross-provider failover/reroute
    cannot double-bill the same logical operation, while ``effective_http_authority``
    and ``request_target`` are recorded on the claim for verification and
    reconciliation. An attempt without a response was held or refused.

    A connection that never opened (DNS, TCP, TLS handshake) releases the
    reservation and raises ``PreSendFailure``. Any other error before the
    response raises ``UncertainSend``. Errors while the host reads the response
    reach it unchanged. Neither they nor a cancellation touch the claim.
    """
    if type(body) is not bytes or type(account) is not str or not account.strip():
        raise ValueError("Expected immutable outbound bytes and a verified account")
    target = _endpoint(url)
    outgoing = _validate_headers(headers)
    # Length-prefix the first field so account and endpoint cannot be confused.
    scope = account.encode("utf-8")
    operation = Operation(
        operation_id,
        caller,
        project,
        hash_request(len(scope).to_bytes(8, "big") + scope + str(target).encode("utf-8")),
        hash_request(body),
        effective_http_authority=target.netloc.decode("ascii"),
        request_target=_redact_request_target(target.raw_path.decode("ascii")),
    )
    # The client and the request exist before the claim, so that a full pool or
    # an invalid request claims nothing.
    with pool.single_send_client() as client:
        trace = _SendTrace()
        request = client.build_request(
            "POST", target, headers=outgoing, content=body, extensions={"trace": trace}
        )
        claim = ledger.claim(operation, reserve=reserve, ttl=ttl, repeat_of=repeat_of)
        attempt = Attempt(operation, claim)
        if not claim.dispatch or claim.reference is None:
            yield attempt
            return
        try:
            response = client.send(request, stream=True)
        except Exception as exc:
            if not trace.proves_unsent(exc):
                raise UncertainSend(attempt) from exc
            try:
                ledger.mark_unsent(operation, reference=claim.reference)
            except LedgerUnavailable:
                # Still reserved, so the host must hear "uncertain".
                raise UncertainSend(attempt) from exc
            unsent = replace(claim, dispatch=False, state="unsent")
            raise PreSendFailure(Attempt(operation, unsent), reason=type(exc).__name__) from exc
        try:
            yield replace(attempt, response=response)
        finally:
            response.close()

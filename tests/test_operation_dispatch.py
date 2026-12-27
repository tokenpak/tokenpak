# SPDX-License-Identifier: Apache-2.0
"""Send operations to a real TLS server on loopback that counts what arrives."""

from __future__ import annotations

import datetime
import ipaddress
import socket
import ssl
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from tokenpak.proxy._operation_dispatch import PreSendFailure, UncertainSend, _endpoint, send_once
from tokenpak.proxy._operation_ledger import (
    Balance,
    LedgerUnavailable,
    OperationConflict,
    OperationLedger,
)
from tokenpak.proxy.connection_pool import ConnectionPool, PoolConfig

BODY = b'{"input":"synthetic text"}'
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nanswer"


@pytest.fixture(scope="module")
def certificate(tmp_path_factory) -> Path:
    """A self-signed certificate for 127.0.0.1 with its key in one file."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "loopback test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    address = x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(address, critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = tmp_path_factory.mktemp("tls") / "loopback.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    return path


class Provider:
    """Counts TCP connections and complete requests. *reply* gets each socket."""

    def __init__(self, certificate: Path | None, alpn: tuple[str, ...] = ()) -> None:
        self.connections = 0
        self.arrivals: list[tuple[str, bytes]] = []
        self.arrived = threading.Event()
        self.hung_up = threading.Event()
        self.release = threading.Event()
        self.reply = lambda sock: sock.sendall(OK)
        self._tls = None
        if certificate is not None:
            self._tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            self._tls.load_cert_chain(certificate)
            if alpn:
                self._tls.set_alpn_protocols(list(alpn))
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.address = "127.0.0.1:%d" % self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                sock, _ = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _serve(self, sock: socket.socket) -> None:
        try:
            sock.settimeout(30)
            if self._tls is not None:
                sock = self._tls.wrap_socket(sock, server_side=True)
            with sock:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += sock.recv(65536) or self._stop()
                head, _, body = data.partition(b"\r\n\r\n")
                fields = head.lower().split(b"\r\n")
                length = next((int(f[15:]) for f in fields if f.startswith(b"content-length:")), 0)
                while len(body) < length:
                    body += sock.recv(65536) or self._stop()
                self.arrivals.append((head.split(b"\r\n")[0].decode(), body))
                self.arrived.set()
                self.reply(sock)
                # Leave the connection open, so that a second send would show.
                if not sock.recv(1):
                    self.hung_up.set()
        except (OSError, EOFError):
            self.hung_up.set()

    @staticmethod
    def _stop() -> bytes:
        raise EOFError

    def close(self) -> None:
        self.release.set()
        self._listener.close()


def trusting_pool(certificate: Path, **config) -> ConnectionPool:
    pool = ConnectionPool(PoolConfig(**config))
    pool._http1_ssl_context = ssl.create_default_context(cafile=str(certificate))
    return pool


class Host:
    """One trusted host with a ledger, a pool and the provider it sends to."""

    def __init__(self, tmp_path: Path, certificate: Path) -> None:
        self.certificate = certificate
        self.provider = Provider(certificate)
        self.ledger = OperationLedger.create(tmp_path / "operations.sqlite", capacity=100)
        self.pool = trusting_pool(certificate)
        self.options = dict(
            operation_id="original",
            caller="alice",
            project="alpha",
            account="billing-a",
            url=f"https://{self.provider.address}/v1/messages",
            headers={"Content-Type": "application/json"},
            body=BODY,
            reserve=40,
            ttl=300,
        )

    def restarted(self, **kwargs) -> OperationLedger:
        return OperationLedger(self.ledger.path, self.ledger.ledger_id, **kwargs)

    def send(self, ledger: OperationLedger | None = None, **changed):
        return send_once(ledger or self.restarted(), self.pool, **{**self.options, **changed})

    def assert_still_uncertain(self, reference: str, *, arrivals: int) -> None:
        """A restarted host must refuse the repeat and still count the spend."""
        with self.send() as repeat:
            assert repeat.response is None and not repeat.claim.dispatch
            assert (repeat.claim.state, repeat.claim.reference) == ("held", reference)
        with self.send(self.restarted(clock=lambda: time.time() + 10**6)) as late:
            assert late.response is None and not late.claim.dispatch
            assert (late.claim.state, late.claim.reference) == ("expired", reference)
        with self.send(operation_id="unrelated", body=b"unrelated", reserve=61) as over:
            assert over.response is None and over.claim.state == "capacity"
        assert self.restarted().balance() == Balance(100, 40, 0)
        assert len(self.provider.arrivals) == arrivals

    def assert_no_client_left(self) -> None:
        deadline = time.monotonic() + 10
        while self.pool.metrics()["client_slots_used"] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert self.pool.metrics()["client_slots_used"] == 0


@pytest.fixture
def host(tmp_path, certificate, monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    host = Host(tmp_path, certificate)
    try:
        yield host
        host.assert_no_client_left()
    finally:
        host.provider.close()
        host.pool.close()


# --- One send, whatever the answer says ------------------------------------


@pytest.mark.parametrize("status", [200, 307, 308, 408, 429, 500, 503])
def test_any_answer_and_its_retry_hint_cause_one_arrival_and_settle_once(host, status):
    hint = f"Retry-After: 0\r\nLocation: {host.options['url']}\r\nContent-Length: 4\r\n\r\nbusy"
    host.provider.reply = lambda sock: sock.sendall(f"HTTP/1.1 {status} X\r\n{hint}".encode())
    with host.send() as first:
        assert first.response.status_code == status and first.response.read() == b"busy"
    assert host.provider.arrivals == [("POST /v1/messages HTTP/1.1", BODY)]
    host.assert_still_uncertain(first.claim.reference, arrivals=1)

    evidence = dict(reference=first.claim.reference, evidence_id="invoice-0123", actual=27)
    assert host.ledger.reconcile(first.operation, **evidence)
    assert not host.restarted().reconcile(first.operation, **evidence)
    with pytest.raises(OperationConflict):
        host.ledger.reconcile(first.operation, **{**evidence, "actual": 28})
    with host.send() as settled:
        assert settled.response is None and settled.claim.state == "settled"
    assert host.ledger.balance() == Balance(100, 0, 27)
    assert len(host.provider.arrivals) == host.provider.connections == 1


def test_concurrent_attempts_with_one_id_cause_one_arrival(host):
    barrier = threading.Barrier(8, timeout=30)

    def submit(_):
        ledger = host.restarted()
        barrier.wait()
        with host.send(ledger) as attempt:
            return attempt.claim.reference, attempt.response is not None

    with ThreadPoolExecutor(8) as executor:
        results = list(executor.map(submit, range(8)))
    assert len({reference for reference, _ in results}) == 1
    assert sum(sent for _, sent in results) == 1
    host.assert_still_uncertain(results[0][0], arrivals=1)


# --- Process death ----------------------------------------------------------

_CHILD = """
import ssl, sys, time
from pathlib import Path
from tokenpak.proxy._operation_dispatch import send_once
from tokenpak.proxy._operation_ledger import OperationLedger
from tokenpak.proxy.connection_pool import ConnectionPool
path, ledger_id, certificate, point = sys.argv[1:]
def wait_for_the_kill():
    print("ready", flush=True)
    time.sleep(120)
if point == "claimed":
    claim = OperationLedger.claim
    def claim_and_wait(*args, **kwargs):
        assert claim(*args, **kwargs).dispatch
        wait_for_the_kill()
    OperationLedger.claim = claim_and_wait
pool = ConnectionPool()
pool._http1_ssl_context = ssl.create_default_context(cafile=certificate)
print("started", flush=True)
with send_once(OperationLedger(Path(path), ledger_id), pool, **%r) as attempt:
    assert next(attempt.response.iter_raw()) == b"part"
    wait_for_the_kill()
"""


@pytest.mark.parametrize(
    ("point", "arrivals"), [("claimed", 0), ("sent", 1), ("streaming", 1)], ids=lambda v: str(v)
)
def test_killed_process_leaves_the_operation_uncertain(host, point, arrivals):
    provider = host.provider

    def reply(sock):
        if point == "streaming":
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\npart")
        provider.release.wait(60)

    provider.reply = reply
    child = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            _CHILD % host.options,
            str(host.ledger.path),
            host.ledger.ledger_id,
            str(host.certificate),
            point,
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "started"
        if point == "sent":
            assert provider.arrived.wait(60)
        else:
            assert child.stdout.readline().strip() == "ready"
    finally:
        child.kill()
        child.wait(30)
        child.stdout.close()
    provider.release.set()
    provider.reply = lambda sock: sock.sendall(OK)
    with host.send() as held:
        assert held.response is None and held.claim.state == "held"
    record = host.restarted().get_claim(held.claim.reference)
    assert record.status == "uncertain" and record.reserved == 40
    host.assert_still_uncertain(held.claim.reference, arrivals=arrivals)


# --- Broken and cancelled sends ---------------------------------------------


def test_partial_stream_then_disconnect_stays_uncertain(host):
    def reply(sock):
        sock.sendall(b"HTTP/1.1 200 OK\r\nRetry-After: 0\r\nContent-Length: 99\r\n\r\npart")
        sock.shutdown(socket.SHUT_RDWR)

    host.provider.reply = reply
    with pytest.raises(httpx.TransportError), host.send() as attempt:
        for chunk in attempt.response.iter_raw():
            assert chunk == b"part"
    host.assert_still_uncertain(attempt.claim.reference, arrivals=1)
    assert host.provider.connections == 1


@pytest.mark.parametrize("before", [b"", b"HTTP/1.1 200", b"not http\r\n\r\n"])
def test_disconnect_before_the_answer_stays_uncertain(host, before):
    def reply(sock):
        sock.sendall(before)
        sock.shutdown(socket.SHUT_RDWR)

    host.provider.reply = reply
    with pytest.raises(UncertainSend) as failure, host.send():
        pytest.fail("no response")
    reference = failure.value.attempt.claim.reference
    assert reference in str(failure.value)
    host.assert_still_uncertain(reference, arrivals=1)
    assert host.provider.connections == 1


def test_answer_timeout_stays_uncertain(host):
    host.pool = trusting_pool(host.certificate, read_timeout=0.3)
    host.provider.reply = lambda sock: host.provider.release.wait(30)
    with pytest.raises(UncertainSend) as failure, host.send():
        pytest.fail("no response")
    assert isinstance(failure.value.__cause__, httpx.ReadTimeout)
    host.assert_still_uncertain(failure.value.attempt.claim.reference, arrivals=1)


class Cancelled(BaseException):
    """Like ``asyncio.CancelledError`` or ``KeyboardInterrupt``."""


@pytest.mark.parametrize("error", [None, Cancelled, BrokenPipeError])
def test_client_cancel_mid_stream_stays_uncertain_and_closes_the_connection(host, error):
    host.provider.reply = lambda sock: sock.sendall(
        b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\npart"
    )
    try:
        with host.send() as attempt:
            assert next(attempt.response.iter_raw()) == b"part"
            if error is not None:
                raise error
    except (Cancelled, BrokenPipeError) as caught:
        assert type(caught) is error
    assert attempt.response.is_closed and host.provider.hung_up.wait(10)
    host.assert_still_uncertain(attempt.claim.reference, arrivals=1)


@pytest.mark.parametrize("sent", [False, True])
def test_cancellation_around_the_send_is_never_taken_as_unsent(host, monkeypatch, sent):
    real_send = httpx.Client.send

    def cancelled(self, *args, **kwargs):
        if sent:
            real_send(self, *args, **kwargs)
        raise Cancelled

    with monkeypatch.context() as patch:
        patch.setattr(httpx.Client, "send", cancelled)
        with pytest.raises(Cancelled), host.send():
            pytest.fail("no response")
    with host.send() as held:
        assert held.claim.state == "held"
    host.assert_still_uncertain(held.claim.reference, arrivals=int(sent))


@pytest.mark.parametrize(
    "steps",
    [
        [],
        ["connection.connect_tcp.started", "http11.send_request_headers.started"],
        ["connection.connect_tcp.started", "some_future_step.started"],
    ],
    ids=["no step", "sending", "unknown step"],
)
def test_connect_error_without_proof_stays_uncertain(host, monkeypatch, steps):
    failure = httpx.ConnectError("no evidence of where this happened")

    def broken(client, request, **kwargs):
        for step in steps:
            request.extensions["trace"](step, {})
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(httpx.Client, "send", broken)
        with pytest.raises(UncertainSend) as caught, host.send():
            pytest.fail("no response")
    assert caught.value.__cause__ is failure
    host.assert_still_uncertain(caught.value.attempt.claim.reference, arrivals=0)


# --- Provable pre-send failures ----------------------------------------------


def _closed_port() -> str:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        return "https://127.0.0.1:%d/" % listener.getsockname()[1]


@pytest.mark.parametrize("failure", ["refused", "name", "certificate", "handshake timeout"])
def test_connection_that_never_opens_releases_the_reservation(host, failure):
    trusted, silent = host.pool, None
    url = host.options["url"]
    if failure == "refused":
        url = _closed_port()
    elif failure == "name":
        url = "https://provider.invalid/"
    elif failure == "certificate":
        host.pool = ConnectionPool()
    else:
        silent = socket.create_server(("127.0.0.1", 0))
        url = "https://127.0.0.1:%d/" % silent.getsockname()[1]
        host.pool = trusting_pool(host.certificate, connect_timeout=0.3)
    try:
        with pytest.raises(PreSendFailure) as caught, host.send(url=url):
            pytest.fail("no connection")
    finally:
        if silent is not None:
            silent.close()
    unsent = caught.value.attempt.claim
    assert unsent.state == "unsent" and not unsent.dispatch
    assert host.restarted().balance() == Balance(100, 0, 0)
    assert host.provider.arrivals == []

    host.pool = trusted
    with pytest.raises(OperationConflict), host.send(body=b"other"):
        pytest.fail("the ID stays bound to its request")
    if url != host.options["url"]:
        with pytest.raises(OperationConflict), host.send():
            pytest.fail("the ID stays bound to its destination")
        host.options["operation_id"] = "new"
    with host.send() as retried:
        assert retried.response.read() == b"answer"
    assert retried.claim.reference != unsent.reference
    assert host.restarted().get_claim(unsent.reference).status == "unsent"
    host.assert_still_uncertain(retried.claim.reference, arrivals=1)


def test_failed_release_of_an_unsent_operation_reports_uncertain(host, monkeypatch):
    def unavailable(*args, **kwargs):
        raise LedgerUnavailable("full disk")

    with monkeypatch.context() as patch:
        patch.setattr(OperationLedger, "mark_unsent", unavailable)
        with pytest.raises(UncertainSend) as caught, host.send(url=_closed_port()):
            pytest.fail("no connection")
    host.assert_still_uncertain(caught.value.attempt.claim.reference, arrivals=0)


def test_bytes_to_a_proxy_are_not_a_provable_pre_send_failure(host, monkeypatch):
    proxy = Provider(None)
    proxy.reply = lambda sock: sock.sendall(b"HTTP/1.1 502 No\r\nContent-Length: 0\r\n\r\n")
    monkeypatch.setenv("HTTPS_PROXY", f"http://{proxy.address}")
    try:
        with pytest.raises(UncertainSend) as caught, host.send():
            pytest.fail("no tunnel")
        assert [line.split()[0] for line, _ in proxy.arrivals] == ["CONNECT"]
        host.assert_still_uncertain(caught.value.attempt.claim.reference, arrivals=0)
    finally:
        proxy.close()


# --- What an ID is bound to ---------------------------------------------------


def test_same_id_with_another_request_or_destination_never_sends(host):
    other = Provider(host.certificate)
    try:
        with host.send() as first:
            assert first.response.read() == b"answer"
        with pytest.raises(OperationConflict), host.send(body=b"mutated"):
            pytest.fail("another request")
        for changed in (
            {"url": f"https://{other.address}/v1/messages"},
            {"url": host.options["url"] + "/other"},
            {"account": "billing-b"},
        ):
            with host.send(**changed) as held:
                assert held.response is None and held.claim.state == "held"
                assert held.claim.reference == first.claim.reference
                assert held.claim.effective_http_authority == host.provider.address
                assert held.claim.request_target == "/v1/messages"
        assert other.arrivals == [] and other.connections == 0
        host.assert_still_uncertain(first.claim.reference, arrivals=1)
    finally:
        other.close()


@pytest.mark.parametrize("field", ["caller", "project"])
def test_same_id_of_another_caller_or_project_is_another_operation(host, field):
    with host.send() as first:
        first.response.read()
    with host.send(**{field: "someone-else"}) as other:
        assert other.response.read() == b"answer"
    assert other.claim.reference != first.claim.reference
    with pytest.raises(OperationConflict):
        host.ledger.reconcile(
            other.operation, reference=first.claim.reference, evidence_id="bill", actual=1
        )
    assert host.restarted().balance() == Balance(100, 80, 0)
    for changed in ({}, {field: "someone-else"}):
        with host.send(**changed) as held:
            assert held.response is None and held.claim.state == "held"
    assert len(host.provider.arrivals) == 2


def test_deliberate_repeat_needs_a_new_id_approval_and_its_own_capacity(host):
    with host.send() as first:
        first.response.read()
    reference = first.claim.reference
    with host.send(operation_id="second") as ambiguous:
        assert ambiguous.response is None and ambiguous.claim.state == "ambiguous"
        assert ambiguous.claim.reference == reference
    with host.send(operation_id="second", repeat_of=reference) as asked:
        assert asked.response is None and asked.claim.state == "approval_required"
    proposals = []

    def approve(proposal):
        proposals.append((proposal.reference, proposal.reserved, proposal.reserve))
        return "grant-1"

    approving = host.restarted(approve_repeat=approve)
    with host.send(approving, operation_id="second", repeat_of=reference, reserve=61) as over:
        assert over.response is None and over.claim.state == "capacity"
    assert proposals == [] and len(host.provider.arrivals) == 1
    with host.send(approving, operation_id="second", repeat_of=reference) as fresh:
        assert fresh.response.read() == b"answer" and fresh.claim.reference != reference
    assert proposals == [(reference, 40, 40)]
    assert host.restarted().balance() == Balance(100, 80, 0)
    with host.send(approving, operation_id="third", repeat_of=reference, reserve=5) as reused:
        assert reused.response is None and reused.claim.state == "approval_required"
    assert len(host.provider.arrivals) == 2


@pytest.mark.parametrize(
    ("alias", "same"),
    [
        ("HTTPS://Provider.invalid:443/v1/messages", "https://provider.invalid/v1/messages"),
        ("https://provider.invalid/a/../v1/messages", "https://provider.invalid/v1/messages"),
        ("https://provider.invalid", "https://provider.invalid/"),
        ("HTTPS://provider.invalid:443?m=A%2FB", "https://provider.invalid/?m=A%2FB"),
    ],
)
def test_spellings_of_one_endpoint_are_one_destination(alias, same):
    assert str(_endpoint(alias)) == str(_endpoint(same)) == same


def test_query_secret_is_sent_but_never_stored(host):
    with host.send(url=host.options["url"] + "?key=synthetic-secret") as attempt:
        attempt.response.read()
    assert host.provider.arrivals[0][0] == "POST /v1/messages?key=synthetic-secret HTTP/1.1"
    assert attempt.claim.request_target.startswith("/v1/messages?sha256=")
    assert "synthetic-secret" not in repr(attempt)
    for path in host.ledger.path.parent.glob("operations.sqlite*"):
        assert b"synthetic-secret" not in path.read_bytes()


# --- Refusals before the claim, and the pool ------------------------------------


@pytest.mark.parametrize(
    "changed",
    [
        {"url": "http://127.0.0.1/"},
        {"url": "https://name@127.0.0.1/"},
        {"url": "https://127.0.0.1/#part"},
        {"url": "https://127.0.0.1:0/"},
        {"url": "/v1/messages"},
        {"url": None},
        {"body": bytearray(b"mutable")},
        {"account": " "},
        {"operation_id": ""},
        {"headers": {"HOST": "elsewhere.invalid"}},
        {"headers": {":authority": "elsewhere.invalid"}},
        {"headers": {"Content-Length": "1"}},
        {"headers": {"Transfer-Encoding": "chunked"}},
        {"headers": {"Expect": "100-continue"}},
        {"headers": {"Bad Name": "x"}},
        {"headers": {"X-Test": "a\r\nb"}},
        {"headers": {"X-Test": " padded"}},
        {"headers": {"X-Test": "\u00e9"}},
        {"headers": {"X-Test": b"bytes"}},
    ],
    ids=str,
)
def test_invalid_input_claims_and_sends_nothing(host, changed):
    with pytest.raises(ValueError), host.send(**changed):
        pytest.fail("invalid input")
    assert host.ledger.balance() == Balance(100, 0, 0) and host.provider.connections == 0


def test_full_or_closed_pool_claims_nothing(host):
    slots = [host.pool._client_slots.acquire(blocking=False) for _ in range(64)]
    assert all(slots)
    with pytest.raises(httpx.PoolTimeout), host.send():
        pytest.fail("no client")
    host.pool._client_slots.release(64)
    closed = host.pool
    closed.close()
    with pytest.raises(RuntimeError, match="closed"), host.send():
        pytest.fail("closed pool")
    assert host.ledger.balance() == Balance(100, 0, 0) and host.provider.connections == 0


def test_corrupt_store_sends_nothing(host):
    host.ledger.path.write_bytes(b"damaged")
    with pytest.raises(LedgerUnavailable), host.send():
        pytest.fail("corrupt store")
    assert host.provider.connections == 0


def test_shutdown_during_a_send_lets_it_finish_and_closes_its_client(host):
    with host.send() as attempt:
        host.pool.close()
        assert attempt.response.read() == b"answer"
    host.assert_no_client_left()


def test_single_sends_share_nothing_with_ordinary_requests(host):
    """HTTP/1.1 only, no retries, and a new connection for each operation."""
    host.provider.close()
    host.provider = provider = Provider(host.certificate, alpn=("h2", "http/1.1"))
    url = f"https://{provider.address}/v1/messages"
    assert host.pool.http2_enabled
    ordinary = host.pool._get_client("ordinary.invalid")
    assert ordinary._transport._pool._http2
    with host.pool.single_send_client() as client:
        assert client is not ordinary
        assert not client._transport._pool._http2 and client._transport._pool._retries == 0
        assert not client.follow_redirects
    assert host.pool._ssl_context is not host.pool._http1_ssl_context
    for number in range(2):
        with host.send(url=url, operation_id=f"op-{number}", body=b"%d" % number) as attempt:
            assert attempt.response.http_version == "HTTP/1.1"
            attempt.response.read()
    assert provider.connections == len(provider.arrivals) == 2
    assert list(host.pool._clients.values()) == [ordinary]
    # Free the ordinary client, so the fixture can count the single-send ones.
    host.pool.close()

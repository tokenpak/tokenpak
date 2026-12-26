# Holding a potentially charged operation

The private module `tokenpak.proxy._operation_ledger` is an opt-in candidate for
a trusted host. The default proxy has no connection to this ledger. The tests
use synthetic arrivals and evidence. They cannot establish provider charges.

## Authority and accounting

Each ledger represents one fixed capacity in host-defined integer units.
The host owns a private local directory, provisions a fresh absolute database
path once and persists the resulting ledger ID separately. Every process in
the same accounting domain must reopen that same path with that ID. A missing,
incompatible or replaced store requires operator review. Restoring a stale
copy of the same ledger can lose newer claims. A cutover, restore or downgrade
requires quiescing all senders and reconciling outstanding operations first.

The host must identify the caller, project, destination and immutable operation
ID through a trusted channel. Client headers alone cannot establish any of
these. Deduplication is keyed by `(caller, project, operation_id)`
so reroute or failover across providers cannot double-bill the
same logical operation. An ID stays bound to its destination, also when the
first attempt was provably not sent, so another destination then needs a new ID. Bind the SHA-256 digest of the exact final outbound
request bytes, including any request variation that affects execution. Reusing
an `operation_id` with a different payload digest raises an explicit
`OperationConflict` error (never silent replay). Each claim records
`effective_http_authority` and a query-redacted `request_target` (raw query
parameters are replaced by a SHA-256 digest so URL credentials never hit disk
or logs) for verification and provider reconciliation, while keeping
caller/project/operation/grant/evidence IDs hashed and omitting raw payloads.
Each dispatch attempt retains an immutable `reference` row and consumed repeat
grants are persisted in a separate immutable `consumed_grants` table so
pre-send retries never break historical `repeat_of` links or forget consumed
grants. Treat the ledger and its SQLite side files as private records.

## Sending and recovery

* A claim reserves the full projected amount and records an unresolved
  (`uncertain`) operation under one SQLite write lock. Only the caller
  receiving `dispatch=True` may send, once, after the transaction commits.
* **Provable pre-send vs uncertain boundary:** A provable pre-send transport
  failure (DNS resolution error, TCP connect refused/timeout, or local TLS
  handshake failure before any request bytes reach the wire, with TLS 0-RTT and
  transparent client retries disabled) transitions the claim to definitively
  `unsent`, releases its capacity reservation, raises `PreSendFailure`, and
  allows a normal policy-checked retry.
* Any failure after request bytes may have left the proxy (write/read error,
  timeout, partial stream, retry hint, interrupted process, or unknown
  exception) stays `uncertain` and raises `UncertainSend`. A retry with the
  same `(caller, project, operation_id)` — even after failover to a different
  provider — returns `held`, `expired` or `settled` and the original opaque
  reference alongside `effective_http_authority` and `request_target`. Expiry
  changes the label only and never authorizes automatic replay. A storage or
  authority failure fails closed.
* A new ID with an identical unresolved request in the same scope returns
  `ambiguous` with a reference. The fingerprint cannot identify a prior
  result, merge records or prove a charge. Unattended callers must stop.
* A deliberate repeat needs a new ID, the unresolved reference, separate
  capacity and an informed approval. The host verifies the complete
  `Repeat` proposal, including the potential original charge, new exposure,
  request and destination. It returns a unique grant ID or declines. The
  store rechecks the original, the grant and capacity after approval. The
  previous reservation survives. A grant can admit only one fresh claim.
* Only the trusted host may reconcile verified provider evidence for that
  exact operation and reference. An evidence ID is unique within the ledger.
  Repeating the same report has no effect. Recording zero requires explicit
  evidence of no charge. An actual charge can exceed its reservation. The
  balance then reflects the overage and blocks further unaffordable claims.

The host is responsible for approval and evidence verification, projecting
cost, and preventing retries inside the transport. The ledger retains operation
and settlement identities indefinitely and totals them under the writer lock.
There is no budget reset, automatic pruning, rolling window or integration
with production Guard balances. These limits require review before activation.

## Single-send boundary

The private `tokenpak.proxy._operation_dispatch.send_once` context manager
binds a host-approved account and HTTPS endpoint to an immutable POST body.
The recorded destination is the endpoint that is sent, with a normalized host,
port and path. Headers are validated before the claim. Authority and framing
headers (`Host`, `:authority`, `Content-Length`, `Transfer-Encoding`,
`Connection`, `Expect`) are refused.

The ledger is the guarantee. The transport only has to avoid a second send of
its own, so `ConnectionPool.single_send_client()` lends a new client for each
operation. That client has a new connection, speaks HTTP/1.1 only (`httpcore`
can send a request again after an HTTP/2 `GOAWAY`), follows no redirects and
has no transport retries. It is closed on every exit. Each operation therefore
pays for one new TLS handshake. Requests without an operation ID do not use
this path. The client takes one of the pool's client slots, also while the
host decides about a deliberate repeat.

The context manager yields a claim with no response for a hold or refusal.

* `PreSendFailure`: the direct connection never opened (`httpx.ConnectError`
  or `httpx.ConnectTimeout`, and `httpcore` reported no step beyond DNS, TCP and
  TLS). The attempt is `unsent` and its reservation is released.
* `UncertainSend`: any other error before the response headers, including an
  error behind an HTTP proxy, or a failure to record `unsent`. It carries the
  attempt reference.
* An error while the host reads the response reaches the host unchanged. The
  operation stays `uncertain`, as it does after a cancellation or a process
  exit at any point after the claim. Reading a complete response never proves a
  charge or settles it.

Supply only host-generated or validated headers for this account. Any
provider-specific choice affecting billing or routing belongs to the account
identity. A raw client request cannot supply these arguments safely. Note also
that while TokenPak hashes query strings before storing `request_target` on
disk or in `repr`, enabling HTTPX/httpcore `INFO` logging in the host process
can still emit full upstream request URLs (including query parameters); hosts
should avoid URL-query credentials or filter HTTPX request loggers. The
main proxy does not call this module. A future host must prove authentic
identity, capacity, consent, final privacy checks and provider evidence before
it can enable this path.

# Local task access in the companion

This internal pilot covers one owner and one work item per service instance.
It is off on ordinary launches. It introduces no model-facing commands, shared
journal, network service or deployment mechanism.

## Trust and identity

The host verifies the caller and provides an immutable policy, the current
assignment version and an audit sink. A binding belongs to an organization,
workspace, project, repository, work item and task. It also identifies the
principal, client, session and role. Matching paths, project names, shared
homes and client-supplied fields confer no authority. The trusted host opts in
by calling `_Connection.bind_task` directly. No JSON-RPC method can do this.
The connection requires a live session marker under its original launch
directory at binding and on each use. The shared marker and the session ID
cached for ordinary journal tools are insufficient. A mismatched marker,
missing marker or failed session lookup invalidates that binding. The service
audits a denial without exposing the lookup error. The host can bind again
after verifying the session. An interrupted lookup or a callback that
re-enters the service also records a denial before the error propagates.

Normal end of input ends task access before queued tools finish. An
interrupted read or broken input also ends task access and discards queued
calls without waiting for a running tool.

The host owns the clock and supplies short-lived assignments. Expiration is
exclusive and expressed in Unix seconds. If the clock goes backwards, the
service denies access until the clock reaches its last observed time. Access
denials and rejected policy changes use an unavailable timestamp when the
clock fails or moves backwards. Each replacement policy advances the
assignment version for the whole work item. The host must supply current policy
when restarting. This in-memory pilot has no persistent grant cache.

## Grant checks

An operation needs permission from the organization, the delegator, the live
assignment and the resource's explicit audience. An empty grant set denies
access. Discovery, shared reads, sending, artifact reads, forwarding, review,
policy and deployment are separate rights. A role label confers none on its
own. The pilot refuses policy and deployment operations even if all four grant
sets name them. External merge decisions also remain outside this service.

Only resources explicitly registered for the task are visible to this service.
Each has an owner, audience and expiration. The task pointer uses the task ID
as its resource ID. A message recipient must currently have read access.
Forwarding additionally checks the sender's own read or artifact access, the
recipient's corresponding access and the exact recipient and destination pair.
An external provider needs a separately approved destination ID.

A trusted handler supplies the operation, right and exact resource together.
The service runs the local operation under the same lock as policy changes.
Handlers and the audit sink must finish promptly. A callback that re-enters
the same service on its own thread raises an error. Callbacks must never wait
on another thread that needs the service. Any queued work or replay needs a
fresh check at delivery. A permission check cannot serve as a reusable ticket
for later work.

## Reassignment and revocation

A previous assignment cannot read, write or replay after a policy change.
An unexpired, continuously assigned caller with current discovery rights can
obtain the replacement task ID and version. The caller needs a new binding to
act on it. Removing an actor invalidates existing bindings even if that same
actor is assigned again. An operation already inside the lock can finish
before removal takes effect. Revocation cannot recall a delivered copy.

If the clock fails during a valid replacement, the service suspends all
assignments and invalidates all bindings. The host must retry the replacement
when its clock recovers. The failed installation and revoked bindings have an
unavailable timestamp. Clock exception details stay out of denial errors.
A clock interruption propagates after the service attempts the audit. A valid
replacement suspends the old grants even if the host catches the interruption.

The trusted audit sink receives time, scope, policy version, binding version
where applicable, actor, action, known resource ID and outcome. Authorized
deliveries also name the recipient and destination. It receives no message
bodies, unknown resource names or callback results. Policy installation,
rejected replacements and removals are recorded. The service attempts to
audit every removal even if a callback fails. It propagates the first
interruption after those attempts. If a replacement fails during
auditing, all grants stay suspended until the host installs a newer policy
version. The next installation identifies removals from the last policy
whose complete audit succeeded. A failed attempt consumes its version and
cannot create grants. If a sink recorded part of a failed batch, it may see
a removal again under the next version. Suspended bindings remain unusable.

## Isolation limits

Personal journals and Paks stay outside the task service. Existing local tools
keep their existing behavior. This pilot cannot isolate people who share an OS
account, direct file access or the host process. Team use requires a separately
authenticated service. Discovery, durable delivery and cross-client exchange
remain separate work.

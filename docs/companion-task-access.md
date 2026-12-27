# Local task access in the companion

This internal pilot covers one owner and one work item per service instance.
It is off on ordinary launches. A trusted local host can use a separate
discovery connection and a [local mailbox](companion-task-events.md).
No network service or deployment mechanism is included.

## Trust and identity

The host verifies the caller and provides an immutable policy, the current
assignment version and an audit sink. A binding belongs to an organization,
workspace, project, repository, work item and task. It also identifies the
principal, client, session and role. Matching paths, project names, shared
homes and client-supplied fields confer no authority. A policy can list folder IDs. They
only refuse [records of other projects](companion-task-events.md#references-to-client-messages-off)
and grant nothing. The trusted host opts in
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
when restarting. The service keeps grant decisions in memory. The mailbox
does not persist grants alongside messages.

## Grant checks

An operation needs permission from the organization, the delegator, the live
assignment and the resource's explicit audience. An empty grant set denies
access. Discovery, shared reads, sending, artifact reads, forwarding, review,
[capture](companion-task-events.md#references-to-client-messages-off), policy
and deployment are separate rights. A role label confers none on its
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
interruption after those attempts. Audit sinks must treat an `install` event
as provisional until `TaskService(...)` or `replace()` returns cleanly: if a
subsequent removal audit in the same batch fails, all grants stay suspended
and the new policy version is never activated. If a replacement fails during
auditing, all grants stay suspended until the host installs a newer policy
version. The next installation identifies removals from the last policy
whose complete audit succeeded. A failed attempt consumes its version and
cannot create grants. If a sink recorded part of a failed batch, it may see
a removal again under the next version. Suspended bindings remain unusable.

## Local discovery

The host creates a dedicated `_Connection.for_discovery` with a verified
assignment and a callback returning an immutable tuple of `SharedSummary`
records. This connection exposes only `related_sessions` and `shared_digest`.
Ordinary MCP connections expose neither tool. A task client cannot switch to
personal journal, Pak or search operations through the discovery connection.

The host selects a reviewed summary for each explicitly shared resource. It
must assign stable, opaque resource IDs and preserve record order. It must
exclude private material and check that each label describes the text.
The companion cannot infer whether someone pasted a private comment into
evidence. Returned text is untrusted data and never grants authority.

The default independent review shows only requirements, evidence and verified
revisions. The host can explicitly select the broader working view, which also
includes milestones, handoffs and open questions. Neither accepts raw journal
entries, accounting events, author rationales or proposed verdicts.

Discovery requires a current assignment and discovery rights on the task.
Each selected item must also have matching resource metadata and current
discovery and read grants. The service checks these before ranking, grouping,
counting or applying a cursor. It does not return sequence numbers or use a
worktree path for selection.

`related_sessions` returns the most recent eligible summary per session,
newest first, up to eight. The trusted host calls `task_digest` on start,
resume and compaction using `start`, `resume` and `compact`. A local caller can
pull the same digest with `shared_digest`. A fresh digest shows the newest
eight summaries in order and the latest visible verified revision. Each
summary is limited to 768 bytes as an ASCII-escaped JSON string. Supplying
the previous `cursor` as `after` returns up to eight subsequent summaries.
`more` indicates further updates. A missing or no-longer-visible cursor
returns a fresh digest. The host retains the cursor.

This interface does not activate client hooks, synchronize history or export
summaries to a model provider. Those integrations require separate checks.

## Isolation limits

Personal journals and Paks stay outside the task service. Existing local tools
keep their existing behavior. This pilot cannot isolate people who share an OS
account, direct file access or the host process. Team use requires a separately
authenticated service. The local mailbox persists accepted messages.
Cross-machine transport and client notifications remain separate work.

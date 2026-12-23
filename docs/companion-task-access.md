# Local task access in the companion

This internal pilot covers one owner and one work item per service instance.
It is off on ordinary launches. It introduces no model-facing commands, shared
journal, network service or deployment mechanism.

## Trust and identity

The host verifies the caller and provides an immutable policy, the current
assignment version and an audit sink. A binding belongs to an organization,
workspace, project, repository, work item and task. It also identifies the
principal, client, session and role. Matching paths, project names, shared
homes and client-supplied fields confer no authority. The connection checks its
live session on binding and on every operation. A closed connection loses access.

The host owns the clock and supplies short-lived assignments. Expiration is
exclusive and expressed in Unix seconds. Each replacement policy advances the
assignment version for the whole work item. The host must supply current policy
when restarting. This in-memory pilot has no persistent grant cache.

## Grant checks

An operation needs permission from the organization, the delegator, the live
assignment and the resource's explicit audience. An empty grant set denies
access. Discovery, shared reads, sending, artifact reads, forwarding, review,
policy and deployment are separate rights. A role label confers none on its
own. A task grant cannot authorize an external merge, policy edit or deployment.

Only resources explicitly registered for the task are visible to this service.
Each has an owner, audience and expiration. The task pointer uses the task ID
as its resource ID. A message recipient must currently have read access.
Forwarding additionally checks the sender's own read or artifact access, the
recipient's corresponding access and the exact recipient and destination pair.
An external provider needs a separately approved destination ID.

A trusted handler supplies the operation, right and exact resource together.
The service runs the local operation under the same lock as policy changes.
Handlers and the audit sink must finish promptly and avoid re-entering the
service. Any queued work or replay needs a fresh check at delivery. A permission
check cannot serve as a reusable ticket for later work.

## Reassignment and revocation

A previous assignment cannot read, write or replay after a policy change.
An unexpired, continuously assigned caller with current discovery rights can
obtain the replacement task ID and version. The caller needs a new binding to
act on it. Removing an actor invalidates existing bindings even if that same
actor is assigned again. An operation already inside the lock can finish
before removal takes effect. Revocation cannot recall a delivered copy.

The trusted audit sink receives time, scope, policy version, actor, action,
known resource ID and outcome. Authorized deliveries also name the recipient
and destination. It receives no message bodies, unknown resource names or
callback results. Audit failure prevents access and leaves removals in effect.

## Isolation limits

Personal journals and Paks stay outside the task service. Existing local tools
keep their existing behavior. This pilot cannot isolate people who share an OS
account, direct file access or the host process. Team use requires a separately
authenticated service. Discovery, durable delivery and cross-client exchange
remain separate work.

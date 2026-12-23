# Local task messages

The companion pilot stores direct messages for one owner in a dedicated local
SQLite file. The trusted host supplies a private directory, the path, the
current [task policy](companion-task-access.md) and the session check. Ordinary
launches never create a message store. The host must supply the current policy
again on restart.

## Addressing and retries

Each message has one sender and one named recipient. Both identities include
the principal, client, session and role. A new assignee cannot read the earlier
occupant's direct messages. A restart can resume the inbox only with the same
verified identity and current grants. The task scope also includes the
organization, workspace, project, repository and work item.

An offline draft keeps its original assignment version. It has no effect
before acceptance. A sender reuses the same retry ID for an identical request.
The service rechecks the sender's assignment and sending rights and the
recipient's reading rights on every submission, including retries. It rejects
a changed recipient, message, kind, revision or reply link under the same key.
A busy or failed transaction gives no receipt. Retrying a committed message
returns its original event ID even if the first response was lost.

The log assigns acceptance order within each task. A sender can calculate the
parent event ID before uploading a draft. A reply names that exact parent and
the original thread. Only replies between the same two parties in reverse
direction can join a thread. An early reply stays out of view until every
link reaches the thread root. When an ancestor arrives, the waiting branch
becomes visible in the same transaction, parents first. Delivery order places
those newly visible messages after any earlier device checkpoint.

## Reading and recovery

Inbox pages contain at most 50 messages. Reading a page does not acknowledge
any message. Each explicit acknowledgement affects one recipient and event.
The recovery view retains acknowledged messages and linked answers through
restart and context compaction. A filter can show just unread items.

Each device has a separate position. It receives the next page again until
it confirms a contiguous list of saved event IDs. An unavailable cursor
restarts from the first authorized page. Confirming a position never clears
unread items. A message, receipt or reply cannot resolve a finding, authorize
a send to a provider or change a release decision.

The database stores message text locally in plain text. Treat it as private
and treat received text as untrusted. The host must protect the file and its
SQLite side files. Direct file access or a shared OS account defeats this
isolation. Revocation prevents future service reads and retries but cannot
recall copies already delivered. There is no automatic pruning, evidence
export, cross-machine transport or client wake-up in this storage layer.

# Local task messages

The companion pilot stores direct messages for one owner in a dedicated local
SQLite file. The trusted host supplies a private directory, the path, the
current [task policy](companion-task-access.md) and the session check. Ordinary
launches never create a message store. The host must supply the current policy
again on restart.

## Local interfaces

The trusted host creates a dedicated `_Connection.for_messaging` with an
absolute private store path, a verified task, actor, assignment version,
recipient aliases and a source of approved discovery summaries. Both
interfaces share the same live session marker and current access policy.
A lost marker, a closed connection or a change of assignment stops future
operations. A recipient alias selects one host-provided identity. It grants
no access. The host must keep aliases stable within an assignment.

The host can call `connection.task_cli` with one operation name and one JSON
object on standard input. It returns a JSON result on standard output and
a nonzero exit status on failure. Keeping the body off the command line also
keeps it out of shell history. The unbound module cannot create authority
from the environment. Ordinary launches have no task message connection.

The dedicated MCP connection accepts the same object as `tools/call`
arguments. It also supports the two scoped discovery tools. Neither a
personal connection nor a discovery-only connection offers the four
message operations. No hook, provider call or automatic delivery is enabled.

| Operation | Input | Result |
|---|---|---|
| `send` | `recipient` alias, `retry_id`, `body`, `expected_version` | Queued event ID and thread ID |
| `inbox` | Optional `limit` from 1 to 50 and `after` event ID. Choose either `unread_only` or `thread_id` for a filtered view. | Current assignment version and an authorized page of messages |
| `reply` | Incoming `parent_id`, `retry_id`, `body`, `expected_version` | Queued event ID in the original thread |
| `ack` | Incoming `event_id` and `expected_version` | Acknowledgement of that one event |
| `evidence` (optional) | Incoming `event_id` alone | One verified, untrusted UTF-8 attachment, its SHA-256 and revision |
| `pull` (optional) | Incoming `event_id` alone | One untrusted message with evidence still restricted |
| `catch_up` (optional) | Optional `limit` from 1 to 50 | The next device page in delivery order, including acknowledgements |
| `confirm_catch_up` (optional) | `expected_version` and a contiguous list of saved `event_ids` | The last checkpointed ID for this device |

The version travels with the original draft. It must match the host's current
assignment. The host supplies the version to senders without inbox access.
Messages and replies can include a `revision` and a `kind` of `message`,
`question`, `finding` or `update`. The local reply operation looks up the
parent's sender and thread from the current recipient's visible messages.
Its caller cannot redirect the reply. The lower-level store can still link
previously authorized offline drafts in either arrival order.

An inbox read leaves the item unread. Only an affirmative check from the
trusted recipient host sets `displayed` to true. The value stays unknown
without proof of presentation. The next linked reply sets `answered`.
Acknowledgements, replies, claims and author reports provide no independent
verdict. The interfaces leave `independently_resolved` unknown.

## Exact local evidence

This pilot accepts message text and revision labels as untrusted data.
It does not dereference paths, attachments or IDs in a body. Every message
reports `evidence` as `restricted`. The inbox, thread and recovery views
never load attachments. A host with the full local v2 bridge may inject
`TaskEvidence` into `for_messaging` for a separately authorized pull.
The default remains off. Bulk reads, cache, search, general context tools,
provider export and external forwarding are unavailable on this connection.

The host must protect a dedicated mailbox, receiver trust file and context
store outside ordinary client and provider access. It binds a verified
`ReceiverBinding` to the same project and client as the recipient and owns
the mapping between task and physical workspace. The sender uses the
existing signed v2 mailbox with the event ID as the exact manifest ID, the
sender principal as issuer, the original sender session and revision, and
`evidence_facts(draft)` as required facts. These cover all accepted fields,
including the assignment version, full task and actor identities, message
body and thread links. A revision is mandatory for evidence.

The trusted host supplies an immutable `EvidencePin` for each approved event
and must preserve those pins across restarts. It independently verifies the
manifest SHA-256, the first artifact digest and the complete ordered list of
source digests before granting access. An empty list explicitly declares
original or separately cleared material. Unknown provenance requires
withholding the pin. Up to eight sources can accompany one attachment.
The signed manifest must name exactly that list, starting with the attachment.
No tool argument supplies these approvals.

Register every digest as an artifact resource. Both parties need artifact
access. The sender also needs forwarding rights to the exact recipient and
`local_destination(binding)` on each resource. The service checks those
rights, the live assignment and message audience at each pull. The bridge
claims all grants together under a private identifier and rechecks them
after reading at most 16 KiB. Only the first artifact can be returned.
The claim identifier, raw sources, continuation and summaries stay private.
Claims are never work assignments. Discovery still requires separately
cleared summaries. If any check fails, verification stays pending.

## Addressing and retries

Each message has one sender and one named recipient. Both identities include
the principal, client, session and role. A new assignee cannot read the earlier
occupant's direct messages. A restart can resume the inbox only with the same
verified identity and current grants. The task scope also includes the
organization, workspace, project, repository and work item.

An offline draft keeps its original assignment version. It has no effect
before acceptance. A sender reuses the same retry ID for an identical request
within the same assignment version. The service rechecks the sender's
assignment and sending rights and the recipient's reading rights on every
submission, including retries. It rejects a changed recipient, message, kind,
revision, reply link or assignment version under the same retry key. A busy or
failed transaction gives no receipt. Retrying a committed message under the
same assignment version returns its original event ID even if the first
response was lost; after reassignment to a new version, submit a fresh retry ID.

The log assigns acceptance order within each task. A sender can calculate the
parent event ID before uploading a draft. A reply names that exact parent and
the original thread. Only replies between the same two parties in reverse
direction can join a thread. An early reply stays out of view until every
link reaches the thread root. When an ancestor arrives, the waiting branch
becomes visible in the same transaction, parents first. Delivery order places
those newly visible messages after any earlier device checkpoint.

## Bounded local updates

To enable explicit recovery, the trusted host passes `UpdateOptions` to
`for_messaging` with an opaque, stable device ID. The default set of
boundaries is empty. Both CLI and MCP can still pull a message, catch up and
confirm a saved page without a hook. To disable recovery on this connection,
omit the option. The stored cursor and unread items survive.

The host may declare only opportunities it actually observes.
`connection.task_update_boundaries()` reports that subset. A host can call
`connection.task_hint(boundary)` at start, resume, handoff and before a
governed action (`before_action`). The pilot also accepts Claude
`UserPromptSubmit` and, when available, `PreToolUse`. Antigravity uses
`PreInvocation`. These are local adapter inputs. The pilot installs no
hooks, polls no idle sessions and makes no model calls. A message arriving
during a long tool waits for the next supported opportunity. Actual client
delivery still requires a live trial.

A hint contains at most eight authorized incoming `event_ids` and an
`unread_at_least` count capped at nine. The indexed query puts the newest
findings first and reads no body text. Routine opportunities with no visible
change produce no output. Start, resume, handoff and pre-action checks
repeat the current hint to recover from missed delivery. An empty inbox
produces no hint. An unavailable check raises an error. Neither outcome
provides release clearance. A hint has no effect on presentation, unread
state, device position or review status.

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

## Private review rehearsal

The separate host-only `ReviewBook` rehearses checks against synthetic
observations. It exposes no CLI, MCP, hook, merge, release or deployment
operation. GitHub owns public verdicts. The pilot sends nothing to GitHub,
including the existence or timing of a private hold. External merges and
merge queues remain outside local enforcement.

The trusted host enrolls a work item once in its private mailbox database.
The organization, workspace, project, repository and work item identify
this record across PR creation, replacement task IDs and rebases. Each
state-changing transition increments a monotonic generation counter and
computes a chained checkpoint commitment (an unkeyed SHA-256 digest over
scope, book identity, generation, previous checkpoint and the ordered hold
rows). No retrospective transition history is stored and `identity` lives in
the same database, so a writer with direct database access could rewrite both
tables consistently; tamper detection therefore relies on the host retaining
the latest checkpoint outside SQLite.

Retain the book's latest checkpoint independently after enrollment and each
accepted transition, or supply `persist_checkpoint` so checkpoint persistence
is invoked inside the review transaction after `check()` and before SQLite
commit. Because a persistence callback can write durably before raising (or
an error can surface around SQLite commit, leaving the commit outcome
uncertain), any exception during or after `persist_checkpoint` is treated as
an uncertain persistence outcome: SQLite attempts rollback, `review_integrity`
is audited (without letting an audit failure mask the divergence error), an
existing `ReviewBook` latches `diverged=True` so no further operations can
succeed on that instance, and `CheckpointDivergenceError` is raised for
ordinary exceptions (non-`Exception` shutdown signals propagate as-is after
latching and attempting the audit). On enrollment (`create`),
`CheckpointDivergenceError` signals that the external checkpoint store may
hold an uncommitted checkpoint: reconcile explicitly by inspecting the
database (if no book row exists, discard the orphan external checkpoint and
enroll cleanly; if the book row committed, adopt its stored checkpoint). Never
re-enroll over an existing book as recovery; reconcile the database and
external checkpoint explicitly before opening a fresh `ReviewBook`.

On restart supply the retained checkpoint to `ReviewBook`. Missing records,
failed transactions, tampered hold rows, mismatched checkpoints and (for
established mailboxes or mailboxes reopened with a retained `store_id`)
non-SQLite or corrupt database files audit `review_integrity` and block a
successful rehearsal (raising `ReviewIntegrityError` on `hold`/`verify`).
Operating modes are explicit:
- **Unwitnessed mode (`require_witness=False`, default):** detects single-side
  rollback, database tampering relative to the retained external checkpoint,
  and preflight/in-lock witness inconsistency (if either observation supplies
  `Authority.expected_checkpoint`, both must supply it and match the database
  checkpoint). Purely local simultaneous rollback of both SQLite and the local
  checkpoint store to an earlier mutually consistent pair cannot be detected
  without an external witness.
- **Witnessed mode (`require_witness=True`):** enrollment (`create`) requires
  `persist_checkpoint` to hand the initial checkpoint to the external witness
  before commit, and when `verify_checkpoint` is configured, enrollment also
  verifies `(checkpoint, 0)` before commit (raising `CheckpointDivergenceError`
  if bootstrap verification fails). Because `persist_checkpoint(cp)` does not
  carry a generation argument, preventing re-enrollment after a joint rollback
  to pre-enrollment requires the host witness to treat generation-0 persistence
  as create-only per scope (refusing to overwrite an existing scope record).
  Every subsequent `hold`, `verify` and `rehearse` requires an independent
  witness outside the rolled-back storage domain — either
  `verify_checkpoint(checkpoint, generation) -> True` or non-`None` matching
  `Authority.expected_checkpoint` across both preflight and in-lock
  observations. Missing, inconsistent or unreachable witness or authority
  observations in either phase audit `review_integrity` and fail closed with
  `ReviewIntegrityError` (`Rehearsal(False)` on `rehearse`).

Each operation requires current read and review rights from the existing
task service. The host supplies the verified actor's numeric account, the
author accounts and the set of eligible independent reviewers. Only the
original reviewer can explicitly place a hold on an accepted, linked
finding at the current revision. A build can still be pending. A retry of
the same event is idempotent. A new finding has its own ID. Acknowledging,
reading or replying to a finding never changes the review record.

An authorized independent reviewer must reproduce a fix for the exact
finding and candidate. The host attests the successful run and supplies
the observed artifact, test recipe and result bytes. The pilot matches
their SHA-256 digests to the candidate, without running the recipe or
storing its contents in the review record. A changed candidate, withdrawn
reviewer or expired verification requires fresh verification.

The host supplies a fresh in-memory observation for each challenge. The
second observation and private record check share the review transaction.
The local rehearsal allows at most five seconds of observation age and
checks session and grant expiry again before commit. The host owns the
current effective GitHub approvals, required count, open-review status,
required checks, human release approval and evidence lifetime. Distinct
authenticated, eligible non-author accounts must approve the exact
organization, repository, PR and full source commit. A passing observation
also requires fresh reproduction of the release artifact and every hold
verified for this candidate, regardless of unread state.

A rehearsal can report only whether those checks passed at that instant.
`action_authorized` and `external_merge_enforced` are always false.
The host must discard the result after inspection. No check can prevent
a later change to an external authority or stand in for live qualification.

## References to client messages (off)

`tokenpak/companion/_task_capture.py` can store references to the messages of one
client source. It is off: no launch, hook, setting, CLI command or MCP tool calls it.
Only a trusted host can use the module.

This contract applies, "Evidence reference contract v1":

> For one enrolled project and one named client source, TokenPak may store
> references to messages: IDs, role, type, position, fingerprint, reply link and
> times. It never stores message text, titles or file paths. Recording needs its own
> permission and is off by default, in Lite and Full. It starts at enrollment, never
> earlier. References stay on this machine, for the enrolled person only, for 30 days
> or until the source permission ends, whichever is first. Withdrawal stops reading
> and writing at once. Removal keeps only scrambled IDs and the last position, so
> that nothing is imported twice. Copies in backups are not covered.

**Enrollment.** The host registers the source as a resource of the task and grants the
actor the `read` and `capture` rights on it. `TaskCapture.enroll(position)` creates three
tables in the existing task database. Before that, the module writes nothing and leaves
the contents and the journal mode as they are. SQLite can still finish the log that
another program left, as at each opening. Older versions ignore the tables. The position
is the present end of the source. Records from an earlier position or time are refused.
Times have whole seconds. The enrollment time is rounded down, so within that second only
the position separates old from new records.

**Ends.** Two end times count. The source permission has one end for all its users. The
membership has one end for each session of a person.

- A saved reference ends after 30 days or with the source permission, whichever is first.
  The end of a membership does not shorten it.
- An enrollment ends with the source permission or the membership, whichever is first.
  After that, each use is refused, also under a new permission. The host must enroll
  again at the present end of the source, so records from the gap are not saved. Saved
  references that have not ended can then be read again by the same session.

Each successful use, whichever it is, applies both ends to all that they cover in the work
item: the source to all its users, the membership to all sources of that session. To adopt
a longer permission, the host calls `enroll` before the old end; the cursor stays. A
longer permission never extends a saved reference.

**Return.** `read(session=...)` and `matches(..., session=...)` name an earlier session of
the same person, client, task and source. "Earlier" means any other session of this
person: the module does not compare their times. The new session must be enrolled
itself. It can only read there, and the ends of those references stay as they are. The
session of another person gives an empty result, like a session that does not exist. A
new task ID or another client has streams of its own, so it does not find earlier
references.

**Project of a record.** `commit` needs the folder ID of each reference, or `None`. The
policy lists the folder IDs of all projects that the host knows, in `folders`. Each folder
must be listed for the project of the task and for no other. Otherwise the whole batch is
refused with "Task access denied" and the cursor stays. The host leaves such records out
and passes over them. Neither the list nor a folder ID is saved. The list changes only
with a new policy version. Saved references stay when their folder leaves the list. After
that, a retry of a saved batch from this folder is refused too. `cursor()` then gives the
saved position.

- `tokenpak/companion/_task_scope.py` makes the IDs, and it is off too. `root_id(path, key)`
  is for the list. `folder_id(path, key, listed)` is for a record: it follows links and
  goes up to the first folder that is listed or has a `.git` entry. So an inner Git
  folder or a second worktree is refused until it is listed. A folder that goes
  away during the search gives no ID. A swap for another folder at that moment is not seen.
- The host must use the folder of the record itself, never the launch folder. A record
  without one gets `None`. An empty or relative path has no ID.
- The search stays on the disk and, on Linux, on the mount of the record's folder. A
  folder of another project that is mounted in a listed one is thus not taken for a part
  of it. A project on a mounted disk needs its own root there. Without `/proc` no folder
  has an ID on Linux.
- An ID is an HMAC-SHA256 value of the disk number and the file number, on Linux also of
  the generation number. A renamed or moved folder keeps it on the same disk. A new folder
  in the old place has another one.
- There is no ID for a missing or unreadable folder, a root, the home folder and the
  folders above it. There is also none on network drives, FAT, exFAT, ReFS, container
  overlays, memory disks, macOS and processors other than x86-64 and ARM64 on Linux.
- The home folder is that of the profile that the host runs in (`Path.home()`).
- On Linux the disk number can change at a restart, so the host makes the list again.
- The list must not keep a deleted folder. The system can use its numbers again after very
  many new folders.
- The list must be complete, and a project name must mean one project in it. The module
  cannot see that the host left out a second project of a folder.

**Saving.** `commit(expected, references, following, folders)` saves the references and moves
the cursor in one transaction. The same batch again returns the same result. A changed
field under the same ID and revision, a gap or a step back is refused. A correction is a
new revision at a later position. An empty batch passes records that are not evidence.
A client file that was rotated or reset needs a new `generation` and its own enrollment.
The module does not compare generations: if a client copies old records into a new file,
the host must start after them.

**Limits of the host.** The host supplies opaque IDs. The format of an ID refuses spaces
and slashes, but a single word passes, so the host must not use a title or a file name
as an ID. It also supplies each type and role, because nothing is inferred.

**Permission and time.** Permission and clock are checked before the write and again
just before the commit. The policy version counts for the whole work item. After one
successful use with a newer version, an older version or clock is refused in the whole
work item, also under another task ID. Before that use, another process does not see the
change. The last check also applies the time limits: what ended before it is not returned.

A successful use sees only the ends of its own source and its own membership. If another
end was shortened, or a permission was withdrawn, and it was restored without a use that
saw it, the database has no trace of it. The enrollment then continues, and records from
the gap can be saved. In that case the host must call `remove` and enroll again.

**Key.** The host supplies a key of 32 random bytes and keeps it outside the database,
its folder and its backups, for example in the credential store of the system. TokenPak
does not store it. The keyed IDs of streams and records are HMAC-SHA256 values with this
key. After an expiry or removal only they stay, and short IDs cannot be guessed from them.
Until then the original record, parent and request IDs and the issuer are also stored as
plain text. The fingerprint is stored as a keyed value too, because the plain hash of a
short message can be guessed.
`TaskCapture.matches` compares it with the SHA-256 of the original. A key check in the
database refuses a different key. If the key is lost, saved references cannot be read
and recording stops for this database for good, also after a removal. Removal still
works. There is no key change.

**Removal.** `remove(path)` clears all references and `remove(path, stream)` those of one
stream. Neither needs a permission or the key. The keyed IDs, the key check and the
cursor stay. The last policy version and clock of the work item stay too, so an older
policy is still refused. Only a complete `remove(path)` clears them. Each conversation,
generation and session is a stream of its own, so the removal of a source needs all its
streams. Removed bytes are overwritten in the database, and the write-ahead log is
emptied. Disk blocks that the log used are not overwritten. The result is false while a
reader still holds old pages; then call it again. After a withdrawal the host must call
`remove`.

Expired references are never returned. Each successful `enroll`, `commit`, `read` or
`cursor` clears those of all streams and empties the log. `TaskCapture.cleaned` then has
the same meaning as the result of `remove`, and the next use tries again. The removal of
one stream does not clear expired references of others. A host that stays idle, or whose
enrollment ended, must call `enroll` or `remove(path)` to clear them.

## Local storage

The database stores message text locally in plain text and requires SQLite
3.24 or later (row values, partial/expression indexes, `INDEXED BY` and
`ON CONFLICT DO UPDATE`). Treat it as private and treat received text as untrusted. The host must protect the
file and its SQLite side files; on Windows, POSIX `0o600` mode bits are
ignored, so file privacy relies on the directory ACLs configured by the host.
Direct file access or a shared OS account defeats this isolation.

To distinguish initial provisioning from loss or replacement of an established
database across restarts, call `TaskMailbox.provision(path)` once (which stages
and initializes the database in a private sibling file and publishes it via a
non-overwriting atomic hard link (`os.link`), never unlinking an existing
database at `path`) and retain its random `store_id` independently, then reopen
with `store_id=...`. Because `provision()` relies on hard links, it requires a
hard-link-capable filesystem (NTFS or standard POSIX filesystems) and fails
closed with `sqlite3.OperationalError` on filesystems without hard-link support
(such as FAT/exFAT or some network/FUSE mounts). Passing `create_if_missing=False`
alone prevents creating a missing file but cannot prove store identity across
restarts without a retained `store_id`. Once a mailbox is established or
reopened with `store_id`, missing, corrupt, non-SQLite or mismatched database
files raise `MailboxUnavailableError` without creating an empty database.
Revocation prevents future service reads and retries but cannot recall copies
already delivered. There is no automatic pruning of messages, evidence export,
cross-machine transport or client wake-up in this storage layer.

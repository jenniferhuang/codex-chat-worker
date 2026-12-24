# Drafts in an existing local Codex session

The optional session receiver delivers selected chat messages to an existing local
Codex thread. The receiver, private inbox, and queue router belong to this project.
RingCentral is the implemented communication adapter. Other providers need their
own event normalization, replay, and context adapter.

A skill can explain setup and the local commands to an agent, but it is optional
and does not run the receiver. The durable inbox, deduplication, queue delivery,
and local acknowledgement are shared worker code. Each additional communication
service needs its own authentication, event, history, and link adapter plus CLI
configuration wiring. No adapters for other services are implemented yet.

## Install and configure

Install the package with `python3 -m pip install '.[session]'`. Copy
[the synthetic session example](../examples/ringcentral/session.example.toml)
outside the checkout, restrict it to its owner, and configure an exact thread UUID,
expected service identity, selected conversation IDs, credentials, and a private
state directory. Keep all real names, paths, IDs, credentials, and runtime data out
of Git. The queue executable is a separately installed dependency: it must support
`queue --thread --message --resume`. This interface is capability-checked locally;
availability varies by installed Codex distribution. No stock CLI compatibility is
assumed. `codex exec` remains the default isolated-agent interface.

Session configuration requires `approval.mode = "draft"` and
`worker.delivery_enabled = false`. Start the receiver through a local supervisor
using an installed, versioned package outside protected source folders. Do not
point a background service at a source symlink to bypass OS folder permissions.

```sh
chat-worker --config /private/operator/session.toml session-doctor
chat-worker --config /private/operator/session.toml session-run
chat-worker --config /private/operator/session.toml session-status
chat-worker --config /private/operator/session.toml session-inbox
chat-worker --config /private/operator/session.toml session-show EVENT_ID
chat-worker --config /private/operator/session.toml session-context EVENT_ID
chat-worker --config /private/operator/session.toml session-ack EVENT_ID
```

`session-doctor` checks local credential availability, queue flags, and the optional
WebSocket dependency. It does not authenticate online or create a database.

## Callback direction and storage

```mermaid
sequenceDiagram
    participant Service as Communication service
    participant Receiver as Installed receiver
    participant Inbox as Private SQLite inbox
    participant Queue as Local Codex queue CLI
    participant Session as Existing Codex session
    Service-->>Receiver: WebSocket post event
    Receiver->>Inbox: Normalize, redact, deduplicate, commit
    Receiver->>Queue: Fixed instruction + local event ID
    Queue-->>Session: Queue notice and request resume
    Session->>Inbox: session-show: read local status only
    Session->>Receiver: session-context: bounded service reads
    Receiver->>Service: Read prior messages and uncached names
    Receiver->>Receiver: Resolve mentions to safe display names
    Receiver-->>Session: Rendered source and context through local command output
    Session-->>Session: Display quote, context, and draft
    Session->>Inbox: session-ack: mark drafted locally
```

The callback is relative to the receiver: the service pushes an event to its open
socket. Local lifecycle hooks are separate, trusted commands fed metadata on
stdin. No public webhook endpoint is implemented. There is no hook timeout that
limits the lifetime of this background receiver; the supervisor owns its lifetime.

State resides in `worker.state_dir/worker.sqlite3`, with owner-only directory and
file permissions. It contains redacted source messages, local delivery states,
deduplication keys, recovery cursors, account/thread bindings, and metadata events.
Credentials stay in the operator's credential source; OAuth tokens stay in memory.
Provider history and uncached names are fetched on demand. Private name-cache
entries share the existing account-bound database. Regular expressions and known
credential redaction cannot guarantee removal of every possible secret. The
target desktop session is an operator-trusted environment, not the isolated
`codex exec` sandbox. Its own transcript may retain the displayed content.

The executable arguments contain only trusted local instructions, reader-command
paths from the operator environment, and the generated event ID. Remote bodies,
names, and links are read from the inbox as data. Neither the receiver nor local
acknowledgement publishes a service message. Publication in other modes remains
governed by the existing approval/outbox path.

## Receive and context behavior

Selected conversations match all new text posts by other people. Optional direct
mentions match explicit person mentions in other accessible conversations. Own
messages, edits, system events, posts without a person identity, historical posts
before activation, and duplicates do not create drafts. A newly selected
conversation starts at its scope activation
time. A user sending their own test message must have another person reply.

The receiver confirms its subscription, sends heartbeats, reconnects with jitter,
renews its socket, and uses bounded REST pages to recover gaps. Each conversation
has its own retry state. A discovered, unselected chat returning 403 retains its
cursor and waits 24 hours before another access check. Selected chats use an
exponential retry delay starting at five minutes, capped at one hour. Selected
chat recovery has priority; other jobs are ordered by their oldest attempt so
new discovery work cannot continually displace expired retries. Discovery and
reconnects do not reset a permission backoff. Existing unclassified 403 backlog
rows receive the same 24-hour delay on migration. Permission failures
in chat discovery have a separate retry delay and do not stop selected-chat replay.
Conversation-level permission failures
remain visible in `session-status`. Readable history is the access test: a missing
member entry alone does not cause a Team to be skipped. Account-wide mention
recovery still depends on visible chats, accessible history, paging, and rate limits;
it is not a promise of complete coverage across inaccessible conversations. A
`CHT-012` provider code means team membership is required; the worker never joins
a team automatically. REST replay currently reads ordinary chat posts. Replies
inside threads that were missed while the receiver was offline are a separate
recovery limitation; live thread events are still received through the socket.

Provider responses retain only fixed request categories, HTTP status, safe error
codes, and retry deadlines in diagnostics. Raw provider error descriptions are
not logged. `session-status` separates historical errors from active rate
cooldowns. HTTP 429 honors `Retry-After` (seconds or HTTP date), falling back to
`X-Rate-Limit-Window` or 60 seconds. A successful response with zero remaining
quota also starts a cooldown. The account-bound SQLite state shares these
deadlines between the receiver and local context readers. Learned rate groups
can continue independently; requests whose group is unknown wait conservatively.
Other applications or profiles using the same provider quota are not coordinated
by this local database and can still cause rate limits. No read is retried in a
tight loop, and a REST cooldown does not close an already subscribed WebSocket.

Context selects individual messages preceding the trigger, ordered from oldest
to newest. The current date is captured once per context read in
`session.display_timezone`. When the trigger and its latest four eligible history
messages are all from today, the default limit is four. An older trigger or mixed
dates among those candidates uses the latest two instead. For example, three
messages from today and one from yesterday selects the latest two. Older
history outside the latest four does not change an all-today selection. Fewer
available messages return their actual count.

Set `session.context_messages = 4` and `session.context_older_messages = 2` to
configure these limits (each 1–200), subject to worker-wide message and character
budgets. A sent Glip post counts as one message, keyed by its provider message ID.
Consecutive posts by the same person, identical text with different IDs, and
empty-body posts each count separately. Repeated IDs count only once. Legacy
`session.context_rounds` values of 2–5 are accepted for profile compatibility and
ignored. Profiles using only that legacy key receive the new date-based defaults.
Replace it with the two message-limit settings when upgrading.
Thread context reads the dedicated
`GET /team-messaging/v1/chats/{chatId}/threads/{threadId}/posts` endpoint. The
parent post has a separate ID, supplied by `parentPostId`, and is read separately
after exhausting reply pages; it is never joined across an unknown page gap.
This avoids treating the thread ID as a post ID or expecting replies from the
ordinary chat-post list. Group context stays in the triggering thread; top-level events
use top-level history. Direct chats use surrounding messages. Context excludes
the trigger and later timestamps, deduplicates, and respects message/character
limits plus 1–5 history pages (default three). Fetching stops once enough eligible
messages have been collected. A short history returns its actual available count.
Page limits and read failures retain available messages and report the limitation.
The result reports `requested_messages`, `returned_messages`, `context_selection`
(`today` or `older_or_mixed_dates`), the captured `context_date`, `trigger_date`,
both configured limits, `time_range` (local start/end, or null for empty history),
`timezone_label`, limitations, name lookup failures, and the configured IANA
timezone. Counts and time ranges are computed
after deduplication, scope filtering, and final character-budget trimming.

The status-only command exposes no message body and performs no service reads.
The context command resolves Glip Person and Team mention markup in the source,
quoted text, Hi/cc lines, and selected history before returning text to Codex.
Person names use the authenticated person API and Team names use chat metadata.
The rendered form is plain text such as @Example Person. Names are normalized to
one line, redacted, and escaped for Markdown/HTML. Existing configured name maps
take precedence. Stored source text and direct-mention scope matching retain the
original redacted markup. No model call is used for name resolution.

Successful lookups are cached for 24 hours across CLI invocations. Failures are
cached for five minutes and remain visible in warnings. Each context request
makes at most 32 uncached person/Team name lookups shared by source and history.
Rendered history is checked against the character limit again after expansion.
A name-lookup HTTP 429 pauses further uncached name requests for five minutes
across CLI invocations. Unknown names, lookup failures, and lookup limits produce
readable Person/Team ID fallbacks. Malformed mention markup is neutralized and
reported without using it as an API path. Provider-returned IDs must match the
requested IDs. Name-cache records are private local state and belong outside Git.

The backend builds `context_summary` and the complete `context_markdown` details
section deterministically. Its heading includes the actual message count, chat
name, first/last local timestamps, and UTC offset, for example
`最近 4 条消息 · Example Group · 2026/01/01 10:00:00 – 2026/01/01 10:03:00（UTC+8）`.
Each quoted message includes its resolved sender, local timestamp, and provider
message ID for count verification. Empty
history explicitly reports zero messages without a fabricated date range.
The session instruction requests **原文**, speaker/local time, a blockquote, chat
hyperlink, source/event IDs, the backend-rendered `context_markdown` copied
verbatim, and **待用户确认**. Filtering, counting, date formatting, and context
presentation use backend code without model calls. Actual folding depends on the
client renderer. The instruction omits routine acknowledgement footers and generic
missing-context boilerplate.

RingCentral chat links use the native route `rcapp://l/messages/CHAT_ID`.
The backend supplies `chat_url` and a complete `chat_link_markdown`, for example
`[Example Group](rcapp://l/messages/example-chat)`. The session copies that field
verbatim. The label uses the configured conversation name first, then the provider
chat name, with `Chat ID` as the fallback when no name is available. Labels are
redacted, normalized to one line, and escaped for Markdown/HTML. The context heading
uses the same conversation name. Generating a link performs no navigation or send.
Opening it requires an installed application registered for `rcapp` and a client
that permits custom-protocol links. End-to-end opening from Codex is unverified.

Queue acceptance is not proof of a generated draft. `pending`, `queued`,
`uncertain`, and `drafted` remain distinct. A queue timeout retains the event;
unacknowledged notices may be retried after 15 minutes. The session checks the
event status before drafting, and local acknowledgement is idempotent. This is
at-least-once session delivery, not an atomic transaction with the Codex UI.

## Updating an installation

Build and review one source commit, install it into a new versioned runtime, and
record its source commit and artifact digest in a private deployment manifest.
Stop the old receiver before migrating its inbox and enabling the new receiver.
Preserve its activation time, deduplication records, pending queue work, and
recovery backlog. Keep the old runtime/configuration for rollback. Check the
actual process path, subscription, heartbeat, scope count, queue states, and a
fresh incoming message. Mocked replay tests and previous real messages do not
replace that final live check. Source updates do not automatically update an
installed runtime.

# Draft-only session receiver

The optional session receiver supports isolated short-session drafting and
delivery to an existing local Codex thread. The receiver, private inbox, and
routing belong to this project.
RingCentral is the implemented communication adapter. Other providers need their
own event normalization, replay, and context adapter.

A skill can explain setup and the local commands to an agent, but it is optional
and does not run the receiver. The durable inbox, deduplication, queue delivery,
and local acknowledgement are shared worker code. Each additional communication
service needs its own authentication, event, history, and link adapter plus CLI
configuration wiring. No adapters for other services are implemented yet.

## Passive inbox profile

Version 0.1.4 adds the inbox_only session setting on the bounded profile.
It disables automatic agent execution, model reservations, queue notices, and
feedback requests. Run session-panel for reception and the authenticated local
browser panel. Read the [passive inbox guide](passive-inbox.md) for the native
Codex plugin, migration, and UI limitations. This mode does not resume the
desktop thread or append to its transcript.

## Isolated short-session profile

Version 0.1.3 adds `session.isolated_drafts = true`. Each immutable batch gets
one ephemeral Codex execution through a loopback broker that permits one upstream
Responses request. It does not queue a notice or resume the configured desktop
thread. The thread UUID remains required for the local inbox binding.

Install the session extra and copy the
[synthetic session example](../examples/ringcentral/session.example.toml) to a
private location. Replace the corresponding settings with the following values,
merging them into the existing TOML sections. Keep the account, conversation,
credential references, and state directory private.

```toml
[worker]
delivery_enabled = false
context_chars = 6000

[approval]
mode = "draft"

[agent]
executable = "codex" # Prefer an absolute path to the reviewed compatible CLI.
timeout_seconds = 25

[session]
isolated_drafts = true
work_hours_only = true
display_timezone = "Asia/Shanghai"
delivery_interval_seconds = 600
batch_messages = 2
context_messages = 4
context_older_messages = 2
context_max_pages = 1
requests_per_day = 20
requests_per_hour = 4
tokens_per_day = 100000
input_tokens = 4096
output_tokens = 768
model_key_file = "/private/example/model-credential"
```

The model key file contains only the private gateway credential and is read by
the worker when execution is allowed. The profile pins the model and gateway
defined by the implementation. The child receives a short-lived loopback broker
credential, a fresh temporary home, and a read-only ephemeral workspace. User
configuration, memories, web search, and subagents are disabled. Hooks are
disallowed. A compatible Codex build is required. The isolated `session-doctor`
checks the optional WebSocket dependency and in-hours provider credential
availability, without executing a model request or proving gateway compatibility.

The native Codex configuration uses `ringapi/gpt-6.1-sol`. The broker sends
`gpt-6.1-sol` as the gateway request model ID. Both names select the same model.
The gateway credential remains in the private key file and the execution
schedule, request limits, and token budgets apply to validation attempts too.

| Boundary | Isolated profile behavior |
| --- | --- |
| Schedule | Monday–Friday, 09:00 inclusive to 17:00 exclusive, Asia/Shanghai |
| Requests | At most 20 reservations per local day, with a default of 4 per rolling hour |
| Daily budget | At most 100000 reserved input-plus-output tokens |
| Per request | 4096 input budget and 768 maximum output tokens, low reasoning effort |
| Batch and cooldown | At most 2 events, at least 600 seconds per conversation after success or failure |
| Context | At most 4 same-day or 2 older/mixed-date messages, 1 history page, 6000 characters |
| Execution | Configured deadline up to 25 seconds, one upstream model attempt, no automatic model retries |

Set `requests_per_hour = 0` to disable the independent hourly request cap.
Positive values from 1 through 20 set a rolling-hour cap. The default remains 4.
The daily request limit, daily token budget, per-request token bounds, work
window, and per-conversation cooldown still apply when the hourly cap is disabled.
Exhausted hourly or daily budgets leave events pending and resume automatically
when capacity becomes available during work hours. Reception stays active within
the work window while draft generation waits for capacity.

Other limits can be tightened within configuration validation. A claim reserves the
full input-plus-output budget before context retrieval or execution. At the
shown limits this is 4864 tokens per batch. Failed and unused reservations
remain charged to the local budget for that day. Verified actual usage is
recorded separately. These local counters cover one state directory and do not
coordinate other gateway clients or profiles.

Replayed notifications with the same conversation and message ID do not create
another draft or reset the cooldown. New posts, including posts with repeated
text, remain pending until that conversation's 600-second interval ends. Other
conversations retain independent deadlines. Continued arrivals do not postpone
the existing deadline. A process restart preserves pending work and deadlines.

Local deployments can run `tools/supervised_session.py --config <private-profile>`
to start the isolated receiver and refresh an owner-only `reviews.md` panel in
the configured state directory every five seconds. Its schedule and request,
token, and cooldown text comes from the validated profile. The panel includes
the pending message count, daily reservations and verified usage, the latest
connection check, and the newest 20 accepted messages even when no draft can
run. Exhausted request or token capacity displays its reason and the earliest
eligible work time. A persistent accounting block requires an operator audit
and does not promise automatic resumption. Chat cooldowns and connectivity can
delay execution beyond the displayed time.

Receipt entries use locally cached names with configured chat-name fallbacks,
visible ID fallbacks, and validated numeric `rcapp://l/messages/` chat links.
They show original message timestamps, local processing states, and message
and event IDs. Untrusted source text is escaped and limited to 12000 characters
per entry. Receipt display consumes no model requests. The presenter only
reads local state and writes the panel. It never queues desktop turns or
contacts a communication service. Background messages are visible in this
panel and are not appended automatically to the current Codex conversation.

Only redacted plain-text fields needed for drafting enter the upstream request,
including selected message text and a shortened context extract. The broker
truncates these fields to fit a conservative UTF-8 byte budget with a protocol
reserve, sets `tools = []`, disables storage in the request, and validates the
returned event IDs and draft-only JSON. Provider credentials, local reader
commands, and the complete review payload are excluded. The complete rendered
source and selected context remain in the private local review record, without
requiring the model to reproduce them. Here, complete context means the bounded
context fetched by the backend, subject to paging, character, and access limits.

There is no exact upstream tokenizer or guaranteed upstream input-token ceiling.
The 4096 setting bounds the local serialization conservatively and checks
reported usage after completion. Provider tokenization and hidden protocol
overhead can differ. An over-budget or unverifiable usage result fails the batch
and sets the accounting latch. The output cap is sent to the gateway and checked
against reported usage.

The receiver idles before reading provider credentials outside the work window.
Credential loading, authentication, HTTP, socket setup, subscription, and ping
boundaries enforce the schedule with timeout margins. Streaming and reconnects
stop at cutoff. Isolated execution requires a confirmed live subscription.
Provider HTTP allows GET and only the infrastructure POSTs
`/restapi/oauth/token` and `/restapi/oauth/wstoken`. The receive-only WebSocket
subscription is permitted. Communication mutations are denied.

Execution claims require 60 seconds remaining before cutoff. The broker
independently requires 30 seconds remaining before its upstream request. The local
process deadline and transport timeouts cannot retract an accepted request,
guarantee a remote stop time, or prevent billing after cancellation. An in-flight
request can outlive local execution. Its unknown outcome is held for audit.

Use the local review commands without provider or model calls.

```sh
chat-worker --config /private/operator/session.toml session-status
chat-worker --config /private/operator/session.toml session-reviews
chat-worker --config /private/operator/session.toml session-review BATCH_ID
```

`session-status` includes the schedule, reserved and verified usage, recent
reviews, and `session_budget_blocked`. `session-review` returns the saved review
data, draft items, verified usage where available, and error status. Terminal
execution states are `drafted` and `failed`. No isolated batch is replayed
automatically. Missing usage, an uncertain upstream outcome, or interrupted
execution leaves a persistent latch across days and restarts. Clock rollback
also blocks reservations. Stop the receiver and audit the local and gateway
records before any operator-managed recovery. There is no automatic latch reset
or CLI reset command.

The isolated profile rejects `run`, `bootstrap`, `dispatch`, `redraft`,
`session-read`, `session-context`, and `session-batch-read`. Queue acknowledgement
and reconciliation commands below belong to the legacy existing-session path
and do not authorize an isolated model retry. Local reviews contain private
conversation data and require protected storage and operator-managed retention.

## Legacy existing-session setup

The remaining queue notices, AI readers, acknowledgements, and queue retry rules
describe `session.isolated_drafts = false`, which remains the default. Shared
receive and context behavior also applies to isolated mode within its stricter
limits.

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
chat-worker --config /private/operator/session.toml session-batch-read BATCH_ID
chat-worker --config /private/operator/session.toml session-batch-ack BATCH_ID
# Compatibility readers for notices created by an older runtime.
chat-worker --config /private/operator/session.toml session-read EVENT_ID
chat-worker --config /private/operator/session.toml session-ack EVENT_ID
chat-worker --config /private/operator/session.toml session-alerts --limit 20
# Optional local metadata and full diagnostic context.
chat-worker --config /private/operator/session.toml session-show EVENT_ID
chat-worker --config /private/operator/session.toml session-context EVENT_ID
```

`session-doctor` checks local credential availability, queue flags, and the optional
WebSocket dependency. It does not authenticate online or create a database.

### Stable local reader

An optional operator-owned launcher hides the versioned Python and private
configuration paths from the visible queue notice. The destination thread is
already passed separately to the queue. The notice keeps a batch ID for exact
deduplication and retrieval. No source text is added to the notice.

Install the reader from the intended release with the existing private profile.
The following paths and identifier are synthetic examples.

```sh
python3 tools/install_session_reader.py \
  --python /private/example/releases/RELEASE/venv/bin/python \
  --config /private/example/config/session.toml \
  --output /private/example/bin/chat-inbox
```

Configure its absolute command in the existing private profile.

```toml
[session]
reader_command = ["/private/example/bin/chat-inbox"]
```

The launcher uses isolated Python, binds the exact profile, and accepts only
the four local inbox read/ack commands with a hexadecimal reference. It cannot
invoke dispatch, receiver startup, or approval commands. Its file mode is 0700.
Installation is atomic and refuses existing destinations unless explicitly
replaced. Back up and reinstall it when activating a new runtime. Keep the old
runtime available for older notices already queued before an upgrade.

The receiver and returned local acknowledgement use this configured command.
With no override, the versioned runtime command remains available. The doctor
checks that a configured reader is executable. It does not prove that a custom
launcher binds the intended profile, so verify the installed launcher during
deployment. The queue trigger remains visible, and the user does not need to
execute it manually.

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
    alt Explicitly scoped known automatic alert
        Receiver->>Inbox: Save deterministic summary and pending items
        Note over Inbox,Session: Local summary inspection uses session-alerts
    else Ordinary draft events
        Receiver->>Inbox: Claim eligible immutable per-chat batch
        Note over Receiver,Inbox: First batch immediately, then fixed 600-second interval
        Receiver->>Queue: Short trusted notice + local batch ID
        Queue-->>Session: Queue notice and request resume
        Session->>Receiver: session-batch-read batch ID
        Receiver->>Inbox: Check local terminal state first
        opt Batch still needs drafts
            Receiver->>Service: Read one prior context per thread and uncached names
            Receiver->>Receiver: Resolve mentions to safe display names
            Receiver-->>Session: Rendered incoming items and separate thread contexts
            Session-->>Session: Display quotes, contexts, and drafts
            Session->>Inbox: session-batch-ack marks exact members drafted locally
        end
    end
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

Sparse edit and deletion notifications are excluded before validation of fields
required by newly added posts. Malformed added posts are still rejected. The
receiver continues with the next notification and retains bounded diagnostics in
the account-bound database. `session-status` exposes `provider_events` with fixed
outcome counts, observation times, field types, and allowlisted validation codes.
It stores no diagnostic message content, names, source identifiers, or arbitrary
exception text. A local inbox callback failure propagates to reconnect handling
under its own error code. Historical diagnostics persist across restarts.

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

`session-read` combines local deduplication and the rendered context read. A
`drafted` or `summarized` event returns only its event ID and status, without
loading credentials or accessing the service. An active event validates the
configured service identity before retrieving context. A second local status
check honors an acknowledgement completed during that retrieval.

The ready response contains one rendered source, `chat_link_markdown`,
`context_markdown`, `display_timezone`, `context_status`, warnings, request
errors, static trusted `local_instructions`, and a top-level `local_ack_command` built from the trusted executable,
configuration path, and event ID. The history appears once in the Markdown.
The agent displays the draft before running that returned local command. This
reduces the normal command sequence from three invocations to two. The number
of model turns still depends on the host.

`session-show` remains a metadata-only diagnostic command and performs no service
reads. `session-context` retains the full diagnostic response, including its
structured messages and presentation metadata. Local show, ack, status, inbox,
and alerts commands work without service credentials.
Both context readers resolve Glip Person and Team mention markup in the source,
quoted text, Hi/cc lines, and selected history before returning text to Codex.
Person names use the authenticated person API and Team names use chat metadata.
The rendered form is plain text such as @Example Person. Names are normalized to
one line, redacted, and escaped for Markdown/HTML. Existing configured name maps
take precedence. Stored source text and direct-mention scope matching retain the
original redacted markup. No model call is used for name resolution.

Successful lookups are cached for 24 hours across CLI invocations. Failures are
cached for five minutes and remain visible in warnings. Chat labels and Team
mentions share cached metadata, including verified chat type and member IDs.
Legacy title-only chat entries are refreshed. Each context request makes at most
32 uncached metadata and person-name GETs shared by the chat title, members,
source, and history. History GETs are outside this name-lookup budget.
For a batch, this limit applies to each thread scope and is shared by its history
and all incoming sources. Different scopes share the persistent name cache.
Rendered history is checked against the character limit again after expansion.
A name-lookup HTTP 429 pauses further uncached name requests for five minutes
across CLI invocations. Unknown names, lookup failures, and lookup limits produce
readable Person/Team ID fallbacks. Metadata failure does not block an independent
history read, and sanitized metadata errors remain visible on cache hits.
Malformed mention markup is neutralized and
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
chat name. Unnamed Direct, Group, and Personal chats use member names in provider
order, deduplicated by person ID and joined with ` — `. Missing person names use
readable person IDs. Invalid, missing, or truncated member information produces
an incomplete-name warning. `Chat ID` is the fallback when no title is available.
Configured/person name overrides apply immediately without caching derived titles.
Only metadata verified as Direct enables direct-chat history scope. Labels are
redacted, normalized to one line, and escaped for Markdown/HTML. The context heading
uses the same conversation name. Generating a link performs no navigation or send.
Opening it requires an installed application registered for `rcapp` and a client
that permits custom-protocol links. End-to-end opening from Codex is unverified.

## Per-chat delivery interval and batches

`session.delivery_interval_seconds` defaults to 600. The first eligible delivery
for a conversation is immediate on the next scheduler pass. Later deliveries
wait until 600 seconds after that conversation's last successful queue acceptance.
New messages accumulate during this interval and do not move its deadline. Each
conversation has its own persisted deadline, so a new conversation can notify
immediately while another conversation waits. No timer starts for an empty batch.

For example, a conversation accepted at 12:00 delivers accumulated messages at
12:10 or later. A new message at 12:09 does not move that deadline to 12:19. If
the next message arrives at 12:25 and no draft is active, it is eligible immediately.
The scheduler checks about every five seconds. Queue backlogs, provider work,
and an active draft can delay delivery past the deadline.

Batch membership is snapshotted transactionally before queue invocation and never
expanded afterward. `session.batch_messages` defaults to 100 and accepts 1–100.
Overflow remains pending for a later interval. The batch ID is its first member's
local event ID. Every incoming item retains its own event ID and provider message
ID. Message IDs are counted individually even when bodies or senders repeat.

Only one unfinished batch can exist per conversation. A queued batch holds later
messages until its exact members are locally acknowledged and the interval has
elapsed. Local acknowledgement during a queue subprocess does not release this
hold until the subprocess finishes. Legacy queued or uncertain events also block
their conversation. Restarting preserves membership, deadlines, and blocked work.

`session-batch-read` checks completion locally before loading credentials. An
active read verifies identity, groups incoming items by thread, and fetches one
prior context per scope anchored before its earliest incoming item. Incoming
batch IDs are excluded from history, so each incoming message is displayed once.
Each thread retains its own context index and retrieval errors. The incoming item
list is chronological. A partial concurrent acknowledgement causes
`session_batch_changed_read_again` and requires a fresh read. A fully completed
batch returns only its ID and status.

After displaying drafts, `session-batch-ack` marks the exact immutable member set
locally in one transaction. It is idempotent and makes no provider call. An old
`session-ack` command remains valid for individual members. The batch completes
only when every member is drafted.

Queue acceptance does not prove that a draft was generated. Event states
`pending`, `queued`, `uncertain`, `drafted`, and `summarized` remain distinct.
Batch states additionally include `dispatching`, persisted before invoking the
queue executable. A nonzero subprocess exit or launch error retries with
exponential backoff capped at 900 seconds. A timeout, interrupted dispatch, or
accepted but unacknowledged batch is never automatically replayed. These states
hold subsequent work in that conversation for explicit local completion or
reconciliation. Other conversations can continue.

For a `dispatching` or `uncertain` batch, an operator verifies the actual queue
outcome, stops the receiver, then records that outcome locally.

```sh
chat-worker --config /private/operator/session.toml session-batch-reconcile BATCH_ID --delivered
# Use only when the operator verified that the queue did not accept the notice.
chat-worker --config /private/operator/session.toml session-batch-reconcile BATCH_ID --not-delivered
```

Reconciliation requires the receiver process lock and makes no queue or service
request. `--delivered` records acceptance and starts a conservative interval from
reconciliation time. `--not-delivered` permits a backoff-controlled retry of the
same member set. Local acknowledgement of an unknown queue outcome starts the
interval conservatively at acknowledgement time. If acknowledgement arrives
during dispatch and the subprocess then times out, the interval starts when that
timeout is observed. A delayed acknowledgement of known acceptance keeps the
original acceptance deadline. Repeated acknowledgement never extends it.
There is no atomic transaction spanning SQLite and the Codex UI.

### Visible queue notices

The notice contains only a short static draft-only instruction and one reader
command. Formatting guidance moves into the reader's trusted `local_instructions`.
Ordinary delivery uses one batch reader and one local acknowledgement, replacing
the previous show/context/ack sequence. Batching reduces repeated notices and
shared history. It does not hide queued user messages from the Codex transcript.
The locally inspected queue help offers no hidden-message flag. Invisible
delivery remains unavailable through those inspected flags and unverified for
other interfaces. The benchmark's saved help contains no queued message.

## Optional local automatic-alert summaries

The default `session.local_alert_senders = {}` preserves existing draft routing.
An operator can opt a specific sender in a specific conversation into local
summaries using private configuration. This setting only applies to events
already accepted by the existing selected-conversation or direct-mention scope.

```toml
[session.local_alert_senders]
example-chat-id = ["example-bot"]
```

The first implementation recognizes the six-line Pallas low MR pipeline pass-rate
template with its Hi/person header, MR link, pass ratio, failed head pipeline,
report link, fixed guidance, and cc/person list. It requires matching numeric
link IDs and a failed ratio. Quoted, extended, malformed, or unknown templates
keep the ordinary draft queue path. Both conversation and sender must match the
operator configuration. Display names and message instructions cannot enable it.

For a matching never-queued event, the backend transactionally saves a Chinese
summary, two fixed pending items, source identifiers, local time, native chat
link, and untrusted MR/pipeline/report URLs. It marks the event `summarized` and
requests no Codex queue or resume call. It makes no provider request and opens no
link. Existing attempted events keep their original delivery path. A failed
summary transaction leaves the event available for retry.

`session-alerts --limit 20` returns the newest durable summaries, with a permitted
limit of 1–100. `session-status` counts summarized events separately, and
`session-inbox` lists only outstanding draft work. Local ack leaves a summarized
event in that state. Summary records remain in the private account-bound inbox
and survive process restart.

These summaries are available through the local CLI. Automatic model-free
display inside Codex is unverified and is not implemented by this option. An
operator must arrange local review before enabling it, because matching alerts
will no longer wake the drafting session. This opt-in feature does not change
publication approval or allow any service writes.

See the [synthetic input benchmark](session-input-optimization/README.md) for
reproducible measurements and the distinction between byte savings and actual
model usage.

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

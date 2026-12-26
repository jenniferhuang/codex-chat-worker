# Bridge contracts and service protocols

The optional `session.reader_command` is an absolute operator-owned command prefix.
It replaces the runtime/configuration prefix in queue notices and returned local
acknowledgement argv. The worker appends an inbox subcommand and a locally
generated reference. The target thread stays in the queue's separate `--thread`
argument. The default preserves the full runtime/configuration prefix.

## Normalized boundary

Transport and provider objects stop at the adapter. The configured provider and tenant alias scope every stored message. The adapter's normalized message has this shape; all identifiers and content below are synthetic. Creation time uses UTC Unix seconds.

```json
{
  "id": "example-question",
  "conversation_id": "example-chat",
  "sender_id": "example-sender",
  "created_at": 1767261600.0,
  "updated_at": "2026-01-01T10:00:00+00:00",
  "text": "When is the example review?"
}
```

Identity is namespaced by provider + tenant alias + conversation + message ID. A fingerprint binds author, timestamps, and normalized text. The worker stores no arbitrary raw provider payload.

The communication adapter supplies:

| Method | Contract |
| --- | --- |
| `identity()` | Return the authenticated sender ID; the worker verifies the configured expected ID |
| `snapshot(conversation_id, known_ids)` | Return a complete recent interval with overlap; raise on an unrecovered gap |
| `get_message(conversation_id, message_id)` | Refresh the original question before sending |
| `send(conversation_id, text)` | Publish text and return the provider's message ID; never silently retry an ambiguous send |

The initial outbox posts into the approved conversation and prefixes the question's provider ID for reference. It does not promise a native threaded reply across all services. Future adapters should expose explicit capabilities for threads, edits, deletions, attachments, reactions, idempotency, and event replay. Unsupported capabilities must remain visible.

The agent adapter accepts bounded conversation messages and a source question, and returns:

```json
{
  "summary": "The example review date was agreed in the conversation.",
  "clarified_question": "What date was agreed for the example review?",
  "answer": "The example review is on Friday.",
  "evidence_ids": ["example-context"],
  "needs_human": false
}
```

Evidence IDs must occur in the supplied context. This checks provenance references, not factual entailment. A manual reviewer still checks that the proposed answer follows from the messages.

## Provider matrix

| Provider | Receive protocol options | Reply/auth design | v0.1 status |
| --- | --- | --- | --- |
| RingCentral Team Messaging | REST polling; WebSocket event subscription; webhook subscriptions where supported | Team Messaging REST; JWT bearer grant to short-lived OAuth token | Polling + reviewed sends; optional draft-only session WebSocket receiver |
| Feishu / Lark | Event callback endpoint or SDK-managed long connection | Tenant/application tokens; message APIs | Contract/design only |
| DingTalk | Stream SDK over a long connection or event callback endpoint | Robot/application API tokens and provider-specific reply APIs | Contract/design only |
| WeCom (企业微信) | Application message callbacks; bot capabilities depend on app/bot type | Application access token and send API; group incoming webhooks are outbound notification channels | Contract/design only |
| Slack | Events API callback or Socket Mode | Bot OAuth token; chat APIs | Contract/design only |
| Microsoft Teams | Agent/bot activities delivered to an authenticated endpoint | Supported Microsoft agent/bot SDK and identity flow | Contract/design only |

Do not treat an incoming notification webhook as a general-purpose receive-and-reply integration. Provider products, app types, permissions, and reply windows differ. Select and verify the concrete app type when implementing an adapter.

## Receive transport requirements

| Transport | Bridge obligations |
| --- | --- |
| REST polling | Bounded paging, overlap recovery, deduplication, rate-limit backoff, explicit bootstrap |
| Outbound WebSocket / Stream | Short-lived auth renewal, heartbeat, reconnect with jitter, subscription confirmation, REST replay after reconnect |
| Public webhook | Verify provider signature/authentication and challenge; enforce replay window; durably enqueue before acknowledgment; keep agent work out of the callback |

Polling and the optional [session WebSocket receiver](desktop-session.md) are implemented here. There is no public webhook listener. Future verified webhook receivers should run behind a deployment-controlled HTTPS ingress. A generic HTTP forwarder does not replace provider-specific verification.

For the session receiver, local status checks return delivery metadata only.
Context responses contain backend-rendered Person/Team mentions in source and
history, preserving message IDs, timestamps, and scope. Name resolution uses
authenticated GET requests to fixed person/chat endpoints with validated IDs,
account-bound TTL caches, bounded lookup counts, and readable ID fallbacks.
Chat labels and Team mentions share the same validated metadata cache. Title
selection uses configured name, provider name, then member-derived names for
unnamed Direct/Group/Personal chats, followed by a readable chat ID fallback.
Metadata and member-name GETs share the 32-request name budget with source and
history rendering. A persisted HTTP 429 cooldown also applies to these reads.
Chat metadata failure leaves history retrieval independent and returns sanitized
diagnostics. Incomplete titles remain visible through warnings. Only verified
Direct metadata enables direct-chat scope.
Names and rendered bodies remain untrusted external data. No service message
write is part of this rendering path.

### Isolated draft execution

With `session.isolated_drafts = true`, routing renders an immutable batch through
the provider context adapter, then invokes
`isolated_drafts.execute(config, payload, guard, stop=...)`. The result contains
`items` with exactly one `{event_id, draft}` per member and verified
`input_tokens` and `output_tokens`. The session attaches the complete rendered
`payload` locally. `ExecutionError` carries a fixed `code`, an
`accounting_uncertain` flag, and verified `usage` when available.

`finish_isolated` stores the review and terminal `drafted` or `failed` state in
the same transaction as budget completion. Reservations are retained on failure.
Startup recovery under the receiver lock fails interrupted reservations and
sets a persistent accounting block. The broker accepts one upstream Responses
request with no tools and no retries. Provider HTTP permits GET and infrastructure
OAuth/token POSTs only. See the
[configuration guide](desktop-session.md#isolated-short-session-profile) for
the schedule, exact allowlist, budget limits, and token/deadline limitations.

The following read, acknowledgement, and queue protocols describe the legacy
existing-session path. Isolated profiles reject the AI-facing readers and use
local `session-reviews` and `session-review BATCH_ID` instead.

### Compact existing-session read

The individual-event notice names one `session-read EVENT_ID` command. For `drafted` or
`summarized` state, it returns only `event_id` and `status` using local state.
An active read validates the service identity and returns `status = "ready"`
with these fields.

| Field | Contract |
| --- | --- |
| `event_id` | The local event requested by the operator command |
| `local_instructions` | Static trusted display and safety guidance, independent of external source fields |
| `source_trust` | Always `untrusted_external_content` |
| `source` | Rendered `message_id`, `sender_name`, `display_time`, and `text` |
| `display_timezone` | Configured IANA timezone |
| `chat_link_markdown` | Backend-rendered named native chat link |
| `context_markdown` | Complete backend-rendered history section, copied verbatim |
| `context_status` | Retrieval result, separate from local delivery status |
| `warnings`, `request_errors` | Material retrieval and rendering limitations |
| `local_ack_command` | Trusted local argv, constructed outside the source data |

The compact response omits the duplicate structured `messages` array and
redundant presentation metadata. `session-context` retains that diagnostic
information for explicit inspection. A concurrent local acknowledgement
completed during retrieval takes precedence over the ready response. The session
displays its draft before invoking the returned local ack command. No command
in this path changes the communication service.

### Per-conversation batch protocol

Ordinary routing queues a short `session-batch-read BATCH_ID` notice. The batch
ID equals its first local event ID. The first eligible batch is immediate on the
next scheduler pass. Subsequent batches wait at least
`session.delivery_interval_seconds` after successful queue acceptance, defaulting
to 600 seconds. New arrivals do not reset this deadline. Conversations have
independent persisted timers. The scheduler checks about every five seconds, and
active work or backlogs can delay a batch.

Membership is claimed under `BEGIN IMMEDIATE` and remains immutable, bounded by
`session.batch_messages`, default 100 with range 1–100. An active batch prevents
overlap for its conversation. Later arrivals and overflow remain pending.
`session-status` includes `batch_states`, `delivery_interval_seconds`, and
`batch_messages`.

`session-status.provider_events` contains cumulative counts for `normalized`,
`ignored_non_added`, `ignored_service`, and `rejected` notifications, plus the
last observation timestamp. The most recent rejected or non-added shape includes
fixed field names and type labels. Rejections include an allowlisted validation
reason. Raw provider values and identifiers are excluded from these diagnostics.
Edit and deletion events are excluded before validating new-post required fields.

| Field | Ready batch read contract |
| --- | --- |
| `batch_id`, `status` | Requested immutable batch ID and `ready` |
| `local_instructions` | Static trusted formatting, safety, and local acknowledgement guidance |
| `local_ack_command` | Trusted argv for `session-batch-ack` of the exact member set |
| `source_trust` | Always `untrusted_external_content` |
| `chat_link_markdown` | Named native chat link, copied verbatim |
| `items` | Chronological incoming items with `event_id`, `message_id`, `sender_name`, `display_time`, `text`, and `context_index` |
| `contexts` | One entry per thread with `thread_id`, timezone, backend `context_markdown`, retrieval status, warnings, and errors |

Each context is anchored before the earliest incoming member of its scope and
excludes every incoming batch ID. Incoming source text appears once. Name lookup
limits are shared by history and incoming sources within each scope. Completed
reads return only `batch_id` and `status = "drafted"` without credentials or
provider access. Active reads verify identity and recheck completion after
retrieval. A concurrent partial acknowledgement fails with
`session_batch_changed_read_again`. A full concurrent acknowledgement returns
completion only.

`session-batch-ack` atomically marks exact members drafted and is idempotent.
Individual `session-ack` commands remain valid, completing the batch after all
members are drafted. Neither command publishes a provider acknowledgement.

Batch states are `pending`, `dispatching`, `queued`, `uncertain`, and `drafted`.
Dispatching is persisted before the queue subprocess. A launch error or nonzero
exit retries with exponential backoff capped at 900 seconds. Accepted, timed-out,
or interrupted dispatches are never automatically replayed. While the receiver
is stopped, an operator can record a verified queue outcome using
`session-batch-reconcile ID --delivered` or `--not-delivered`. The process lock
prevents reconciliation during a live dispatch. This changes local state only.
An accepted reconciliation starts a conservative cooldown from reconciliation
time. A negative reconciliation permits a retry of the same members after
backoff. Local acknowledgement of an unknown outcome also starts a conservative
cooldown, including when acknowledgement precedes a dispatch timeout. A delayed
acknowledgement of known acceptance leaves its original deadline unchanged.
There is no transaction spanning SQLite and the Codex queue.

The inspected queue CLI has no hidden-message flag. Notices are shortened and
batched, and remain visible in the transcript. Other delivery interfaces have
not been verified for invisible notifications.

### Optional deterministic alert protocol

An optional `session.local_alert_senders` map binds exact conversation IDs to
sender IDs. A never-queued event must match both scopes and the complete supported
Pallas template to take the deterministic local-summary path. It becomes
`summarized` and produces no queue/resume request. Summary records include
untrusted source identifiers and links, a Chinese summary, and fixed pending
items. `session-alerts` exposes these records locally. Unknown formats keep
normal draft routing. The default map is empty, and this mode has no automatic
Codex display capability.

## Native agent protocols

| Agent interface | Intended use | Status |
| --- | --- | --- |
| `codex exec` | Independent reasoning calls; JSON Schema output; worker-managed context | Implemented |
| Locally compatible `codex queue` | Event-ID notices to an existing operator-owned thread; local inbox/context/ack commands | Optional draft-only session mode; capability check required |
| Codex app-server | Long-lived threads, streaming events, explicit native approval requests | Design extension |
| Another local agent CLI | Implement the structured draft contract with fixed argv and bounded input | Extension point |

A future app-server adapter must initialize the connection, bind native thread IDs to an exact provider/tenant/conversation, and route native approval events to a trusted review channel. Native tool approval and approval to publish a workplace reply remain separate decisions.

## Primary references

- [Codex non-interactive usage](https://developers.openai.com/codex/noninteractive/)
- [Codex CLI reference](https://developers.openai.com/codex/cli/reference/)
- [Codex app-server protocol](https://developers.openai.com/codex/app-server/)
- [RingCentral Team Messaging posts](https://developers.ringcentral.com/guide/team-messaging/manual/posting)
- [RingCentral WebSocket events](https://developers.ringcentral.com/guide/notifications/websockets/quick-start)
- [Feishu long-connection event subscription](https://open.feishu.cn/document/server-docs/event-subscription-guide/event-subscription-configure-/request-url-configuration-case)
- [DingTalk Stream overview](https://opensource.dingtalk.com/developerpedia/docs/learn/stream/overview/)
- [WeCom developer documentation](https://developer.work.weixin.qq.com/document/)
- [Slack Events API](https://docs.slack.dev/apis/events-api/)
- [Slack Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/)
- [Microsoft 365 Agents SDK](https://learn.microsoft.com/en-us/microsoft-365/agents-sdk/)

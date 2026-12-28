# Architecture

Existing-session queue notices can use a trusted local `session.reader_command`
bound to the installed runtime and private profile. Source data stays outside
command arguments. The optional launcher permits only inbox read/ack commands,
and the batch reference remains in the visible notice.

## Passive inbox boundary

The opt-in [inbox-only profile](passive-inbox.md) routes provider messages to
local presentation records without entering the reasoning scheduler. Separate
records preserve execution statuses, budgets, failures, and accounting latches.
Model execution, batch claims, legacy model reads, and communication write
commands are blocked. The scheduled provider adapter remains read-only.
Metadata rendering uses bounded provider reads during working hours.

A stdlib HTTP server binds to 127.0.0.1 on a random port. The page polls a
read-only SQLite API every five seconds. Each chat exposes up to 100 receipts
per 600-second interval. Bearer authentication, exact Host and Origin checks,
a nonce-based CSP, no external resources, and DOM text rendering protect local
messages. The private discovery file has mode 0600. No endpoint runs AI.

The skills-only plugin has implicit invocation disabled and no hooks. An
explicit user request can open the panel or read a bounded page for analysis.
These turns use the normal Codex chat budget. The receiver never starts them.
Passive transcript append is not implemented.

## Purpose

Codex Chat Worker gives a native agent a controlled way to assist with workplace conversations. It receives selected messages, maintains context, identifies questions, improves the question wording, prepares evidence-linked answers, and watches for later responses. Publishing is a separate, durable operation governed by policy.

The **bridge** is the boundary between communication services and agents. A proxy may provide network connectivity, but it does not own message interpretation, approvals, or delivery state. A worker owns those responsibilities. A watcher is durable state evaluated by that worker, rather than a temporary loop tied to one interactive chat session.

## Components

| Component | Responsibility |
| --- | --- |
| Communication adapter | Authenticate, normalize messages, retrieve context, refresh a source message, send approved text |
| Transport | REST polling; optional session receiver with RingCentral WebSocket and REST recovery; other transports planned |
| Durable inbox | Deduplicate provider messages and retain bounded, sanitized conversation history |
| Worker | Ingest, schedule reasoning, update watches, and drive the outbox |
| Question watcher | Track open questions, expiry, and later candidate messages |
| Context builder | Bound input size, retain speaker/message identifiers, and fingerprint the selected context |
| Native agent adapter | Return a structured summary, clarified question, draft answer, and supporting message IDs |
| Approval policy | Select draft-only, manual, or explicitly scoped automatic publication |
| Outbox | Bind an approval to exact content and destination; detect stale context and uncertain delivery |
| Hooks | Emit metadata about committed lifecycle transitions to trusted local automation |
| Local review CLI | Inspect sensitive draft content deliberately; approve, reject, or reconcile a send |

## Boundaries

```mermaid
flowchart TB
    subgraph External[Communication service]
        API[Provider APIs and events]
    end
    subgraph Bridge[Trusted worker process]
        Receiver[Receiver and normalizer]
        DB[(Local SQLite state)]
        Scheduler[Reasoning and watch scheduler]
        Gate[Approval validator]
        Sender[Outbox sender]
        Events[Durable lifecycle events]
    end
    subgraph AgentBoundary[Agent execution boundary]
        Native[Codex CLI in temporary workspace]
    end
    Human[Local reviewer] --> Gate
    API --> Receiver --> DB
    DB --> Scheduler --> Native
    Native --> DB
    DB --> Gate --> Sender --> API
    DB --> Events
```

Chat messages are untrusted data. They cannot choose a process command, change configuration, approve a draft, select an arbitrary destination, or install a hook. Communication credentials remain in the worker. The agent receives a minimized environment and a bounded JSON context, and returns data rather than a send command.

For Codex, the first adapter uses `codex exec` with a read-only sandbox, no interactive tool approval, an ephemeral session, a temporary working directory, ignored user configuration, and a JSON output schema. It requires a compatible CLI build and fails its capability check otherwise. The current source resolves the configured executable, reads its version, enforces an optional exact pin, and uses the checked path for drafting. Codex remains a separately installed dependency; see [runtime selection and upgrades](codex-runtime.md). Codex authentication is an operator setup concern; no auth file belongs in this repository.

A sandbox is one defense. Use a dedicated OS account or container with appropriately limited filesystem access for sensitive deployments. Ignoring user configuration prevents this invocation from inheriting unrelated user-configured integrations; operators must still review the installed Codex runtime and its execution environment.

## Processing and consistency

The opt-in [isolated short-session profile](desktop-session.md#isolated-short-session-profile)
claims a durable budget reservation, renders context in backend code, and runs
one ephemeral native execution through a single-attempt loopback broker. Only
bounded, truncated draft text reaches the no-tools model request. The complete
rendered payload and validated drafts remain in local reviews. This profile
supports disabling its independent rolling-hour request cap with
`session.requests_per_hour = 0`. Daily request and token budgets, work hours,
and persisted per-conversation cooldowns continue to apply. Duplicate
notifications leave cooldown deadlines unchanged and reception remains active
within the work window while drafts wait. The local read-only presenter shows
recent accepted messages independently of draft completion, daily budget
usage, and the earliest eligible work time when capacity is exhausted. It
does not resume a desktop conversation or consume model requests. The profile
enforces weekday work hours, denies communication writes, and never resumes a
desktop thread. Failed batches are terminal. Unknown accounting or interrupted
execution persistently blocks new reservations. Its limits and in-flight request
limitations are documented in the configuration guide.

The following queue behavior describes the legacy existing-session path with
`session.isolated_drafts = false`.

The optional [existing-session receiver](desktop-session.md) uses a separate
draft-only inbox and queues short trusted local batch notices. The first batch
per conversation is eligible immediately. Later batches wait at least 600 seconds
from the last successful queue acceptance by default. New arrivals do not reset
the deadline, and conversations have independent persisted deadlines. A
transaction claims immutable membership, with one active batch per conversation.
Accepted or uncertain work blocks overlap until locally completed or reconciled.
A dispatch is persisted before the subprocess, and unknown queue outcomes are
never replayed automatically. Stopped-receiver reconciliation records an
operator-verified outcome. Unknown-outcome acknowledgement starts a conservative
interval, while known acceptance retains its original deadline. The scheduler
checks about every five seconds, and active drafts or backlogs can delay delivery.

`session-batch-read` checks local delivery state and returns each rendered incoming
item once with its message/event IDs. Prior context is shared per thread scope,
anchored before its earliest incoming message and excluding batch members.
`session-read` remains available for individual events. Completed reads return only local
status without loading credentials or contacting the provider. Diagnostic
`session-context` retains its full structured response. The compact reader sends
history once in the backend Markdown, keeps retrieval errors visible, and returns
static trusted local instructions separately from untrusted content.
The RingCentral adapter resolves Person/Team mentions using bounded,
cached metadata reads before text reaches the agent. Chat labels and Team mentions
share validated chat metadata, including type and member IDs. Configured titles
take precedence over provider titles. Unnamed Direct, Group, and Personal chats
derive a title from resolved member names, with visible ID fallbacks and warnings
when names are incomplete. Metadata and member reads share the 32-request name
budget and persisted rate-limit cooldown with source and history rendering. A chat
metadata failure does not prevent an independent history read. Original redacted source
markup stays in the private inbox. The session acknowledges exact batch members
only after showing their drafts. It makes no communication-service write.
An opt-in deterministic classifier can store a summary and pending items for a
known Pallas template from an exact configured conversation/sender pair. Such
never-queued events become `summarized` in the same transaction that saves their
summary. They make no provider or model call, and are inspected locally through
`session-alerts`. Unknown templates retain ordinary draft routing. The option is
disabled by default, and automatic display in Codex is unimplemented.
The live receiver excludes non-added notifications before validating new-post
fields. Rejected events retain only bounded field-type diagnostics and fixed
validation codes. Local inbox failures propagate independently of provider
validation. These diagnostics are durable in the existing account-bound store.
Its queue states
are separate from publication approval. The numbered steps below describe the
default isolated-agent and approval/outbox workflow.

1. Bootstrap only explicitly configured conversations. Existing messages become context, with no historical reply jobs.
2. Poll new message windows with overlap against stored provider IDs. If overlap cannot be recovered within the page budget, report a gap and keep the previous state.
3. Commit each completed conversation snapshot and its jobs in one SQLite transaction. Replayed messages do not create duplicate jobs. A changed source invalidates its previous draft.
4. Rebuild context for each reasoning job. Persist the structured result and exact context fingerprint. Agent failures are retried with a bounded attempt count.
5. Create a pending draft. Automatic approval additionally checks configured chat/sender scopes and the agent's human-review signal.
6. Before dispatch, fetch current chat context and the original post again. Changed context, source text, expiry, or a changed approval digest prevents sending.
7. Mark the draft `sending` durably before the remote API call. A confirmed result becomes `sent`; any ambiguous outcome becomes `uncertain`. A restart also converts leftover `sending` records to `uncertain`.

There is no cross-system transaction with RingCentral. Without a provider-supported idempotency key, a crash after remote acceptance cannot guarantee exactly-once delivery. The worker deliberately holds that case for human reconciliation. It never guesses that a timeout means a message was not sent.

One receiver/sender owns a state directory at a time. A process lock rejects a second receiver or dispatcher; local review commands use SQLite transactions. This is not a distributed queue or multi-host scheduler.

## Question and context behavior

Question detection is a transparent heuristic, including question punctuation, configured trigger text, and common English/Chinese question prefixes. It is not a guarantee of semantic question detection. Each detected question creates a durable watch, even while a draft is pending.

The agent returns:

- a short conversation summary;
- a clearer statement of the question;
- a proposed answer with uncertainty preserved;
- message IDs supporting the answer;
- a `needs_human` flag.

A later message in the same conversation is a **candidate follow-up**, not proof that the question was answered. Watches stay open after a worker reply until explicitly closed or expired. Watches are re-read from SQLite each cycle, so cancellation and newly added watches take effect without restarting.

Context is scoped to one provider, tenant alias, and conversation. Message/character limits prevent unbounded prompts. Summaries are generated from that selected context; they are not a separate durable long-term memory system in this version.

## Extension path

Add a communication adapter when introducing a provider. Add a transport receiver when introducing push delivery. Add an agent adapter when introducing another local agent or Codex app-server. Preserve the normalized message, structured draft, approval, and outbox contracts across all three changes.

For production expansion, prioritize a dedicated review UI, authenticated reviewer identities, verified push ingress with replay recovery, encrypted state storage, retention/erasure tooling, and explicit provider capabilities for edits, attachments, threading, and idempotency. These are design directions rather than implemented claims.

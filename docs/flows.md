# Flows and state machines

## Receive, understand, review, reply

```mermaid
sequenceDiagram
    participant Chat as Workplace chat
    participant Bridge as Service adapter
    participant Worker
    participant DB as Local state
    participant Codex as Native agent
    participant Human as Reviewer
    Chat->>Bridge: New question / poll response
    Bridge->>Worker: Normalized message
    Worker->>DB: Deduplicate + context + question job + watch
    Worker->>Codex: Bounded context, source question, output schema
    Codex-->>Worker: Summary, clarified question, answer, evidence
    Worker->>DB: Pending draft and context fingerprint
    Worker-->>Human: draft.ready hook (metadata only)
    Human->>Worker: Inspect draft locally
    Human->>Worker: Approve exact draft ID
    Worker->>DB: Approval digest + reviewer + expiry
    Worker->>Bridge: Refresh chat and original question
    alt Context and approval still valid
        Worker->>DB: Mark sending
        Worker->>Bridge: Send approved text to approved chat
        Bridge->>Chat: Text post
        Bridge-->>Worker: Provider message ID
        Worker->>DB: Mark sent + message.sent hook
    else Source or context changed
        Worker->>DB: Mark stale, require a new draft/review
    end
```

Manual review is local in v0.1. The worker does not send approval notifications or draft content into a workplace chat. The optional hook receives metadata and can integrate a separately authenticated review workflow later. A hook's stdout never authorizes a send.

## Approval modes

| Configuration | Behavior |
| --- | --- |
| `mode = "draft"` | Generate drafts; approval and sending remain disabled |
| `mode = "manual"` | Require an explicit local `approve DRAFT_ID`; default |
| `mode = "auto"` | Require both conversation and sender allowlists; drafts outside scope remain pending |
| `delivery_enabled = false` | No communication-service sends in any mode |

Automatic approval is refused for `needs_human` drafts. Even automatically approved drafts pass the same freshness, expiry, destination, content, and sensitive-output checks. It is not an agent permission to execute arbitrary actions.

## Draft state

```mermaid
stateDiagram-v2
    [*] --> pending: Structured agent result
    pending --> approved: Manual / scoped automatic approval
    pending --> rejected: Reviewer rejects
    approved --> stale: Source or context changes
    approved --> expired: TTL passes
    approved --> blocked: Scope, digest, or output check fails
    approved --> sending: Validation succeeds; durable transition
    sending --> sent: Provider confirms message ID
    sending --> uncertain: Timeout, error, crash, or missing response ID
    uncertain --> sent: Reconcile with an observed remote ID
    uncertain --> pending: Reviewer confirms no send occurred
    stale --> [*]
    rejected --> [*]
    expired --> [*]
    blocked --> [*]
    sent --> [*]
```

Use `redraft DRAFT_ID` for a stale, rejected, expired, or blocked draft. This queues fresh reasoning; it does not reuse the previous approval. A confirmed-unsent uncertain draft returns to pending and must be approved again.

## Watch a question

```mermaid
sequenceDiagram
    participant CLI as Reviewer / question detector
    participant DB as Watch store
    participant Worker
    participant Chat
    CLI->>DB: Open watch(question key, expiry)
    loop Each worker cycle
        Worker->>DB: Load current open watches
        Chat-->>Worker: New human message in selected chat
        Worker->>DB: Record candidate follow-up, deduplicated
        Worker->>DB: Emit watch.candidate metadata
    end
    CLI->>DB: Close watch when resolved
    Note over Worker,DB: Expired/closed watches produce no new candidates
```

Messages from the configured service account are excluded from question detection and watch candidates to reduce feedback loops. This does not identify every other bot; dedicated sender scopes and appropriately selected conversations remain necessary.

## Native agent and lifecycle hooks

```mermaid
flowchart LR
    Commit[Committed state change] --> Event[(Durable event sequence)]
    Event --> Read[events --after SEQUENCE]
    Event --> Hook[Optional trusted command, JSON on stdin]
    Hook --> Success{Exit status}
    Success -->|zero| Cursor[Advance hook cursor]
    Success -->|failure| Retry[Retain cursor; retry next cycle]
```

Hook delivery is at least once. Consumers deduplicate by sequence number. Payloads include event kind, entity IDs, timestamps, and status codes; they exclude credentials, message text, prompts, and draft bodies. Hook commands come only from trusted local configuration and run without a shell. The built-in `events` command offers the same metadata stream without executing a command.

These are worker-owned lifecycle hooks. They do not depend on a particular Codex hook, an undocumented desktop callback, or `codex queue`. A future native-agent hook can feed this event contract after validating its origin and session binding.

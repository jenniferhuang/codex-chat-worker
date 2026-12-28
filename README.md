# Codex Chat Worker

A background worker that connects workplace chat with native agents, maintains conversation context, watches questions, and publishes replies through a configurable approval policy.

The worker is a general bridge between agents and workplace communication services. Communication adapters handle service protocols; agent adapters handle reasoning. RingCentral is the implemented reference communication adapter, and Codex is the implemented native-agent adapter. Integrating another service or agent requires implementing and registering its adapter; see the [adapter contracts](docs/protocols.md) and [extension guide](docs/development.md#implement-another-provider).

```mermaid
flowchart LR
    Chat[Workplace chat] --> Adapter[Communication adapter]
    Adapter --> Inbox[Durable inbox]
    Inbox --> Worker[Worker and question watcher]
    Worker <--> Context[Conversation context]
    Worker --> Agent[Agent adapter: Codex reference implementation]
    Agent --> Draft[Summary, clarified question, draft]
    Draft --> Policy{Approval policy}
    Policy -->|manual| Review[Local human review]
    Policy -->|explicit scoped auto| Outbox[Durable outbox]
    Review --> Outbox
    Outbox --> Refresh[Refresh context and validate approval]
    Refresh --> Adapter
    Worker --> Hooks[Lifecycle hooks and audit events]
```

## Passive inbox and explicit AI

Version 0.1.4 adds a [local Codex plugin and passive inbox](docs/passive-inbox.md).
Messages appear in an automatically refreshed browser panel alongside a Codex
conversation. Background reception makes no model or agent calls and requests
no feedback. AI assistance starts only after an explicit request in Codex.
The current desktop integration does not passively append to the transcript.

The inbox-only profile enforces draft-only operation, weekday 09:00–17:00
Asia/Shanghai reception, persistent 600-second per-chat presentation intervals,
and provider-message deduplication. It preserves existing state and budgets.

## Start with the design

- [Architecture and boundaries](docs/architecture.md)
- [End-to-end flows and state machines](docs/flows.md)
- [Adapter contracts and communication protocols](docs/protocols.md)
- [Approval, security, and privacy](docs/approval-security.md)
- [RingCentral implementation and setup](docs/ringcentral.md)
- [Install a versioned release](docs/install.md)
- [Select, inspect, and upgrade the Codex CLI](docs/codex-runtime.md)
- [Isolated drafts and existing-session configuration](docs/desktop-session.md)
- [Development, verification, and limitations](docs/development.md)

## Implemented capabilities and extension points

| Capability | Status |
| --- | --- |
| Durable inbox, deduplication, context, question watches | Implemented with SQLite |
| Context summary, clarified question, evidence IDs, answer draft | Native Codex adapter; deterministic offline demo |
| Manual approval, draft-only mode, scoped automatic approval | Implemented; manual is the default |
| Refresh before sending; stale approval invalidation | Implemented |
| Delivery uncertainty after a crash or network failure | Held for reconciliation; never retried automatically |
| Lifecycle hooks | Durable events plus an optional trusted local command |
| RingCentral Team Messaging | REST polling and approved text posts; optional draft-only session receiver |
| RingCentral WebSocket | Optional session mode with private inbox, reconnect/replay, mentions, and date-based recent-message limits with message IDs |
| Public webhooks and other chat services | Protocol designs; adapters are not implemented |
| Existing local Codex session | Optional queue notice plus local inbox/context/ack commands; compatible CLI required |
| Isolated short-session drafts | Optional weekday schedule, durable budgets, one model attempt per batch, and local reviews |
| Codex app-server | Future adapter; default reasoning uses isolated `codex exec` calls |

This is an initial reference implementation for a single worker and one service account, with explicitly selected conversations. It does not claim production delivery guarantees or completed integrations for every provider.

## Releases and installation

The **0.1.4 preview** includes a passive inbox, native skills-only Codex plugin,
Python wheel, source archive, and checksums. Read the
[release notes](docs/releases/v0.1.4.md), [installation guide](docs/install.md),
and [passive inbox guide](docs/passive-inbox.md). The package is not published
to PyPI. Earlier automatic profiles remain opt-in and backward compatible.

Codex is installed separately. The current source starts with CLI **0.180.0** as its capability-checked baseline and makes selection visible:

```toml
[agent]
executable = "codex" # Use an absolute, version-specific path for a background worker.
expected_version = "0.180.0" # Optional exact pin; omit or use "" for capability checks only.
```

`chat-worker --config /path/to/private-config.toml agent-info` displays the configured path, resolved binary, actual version, and pin. `doctor` includes the same details with setup checks. The pin and diagnostics are included in v0.1.2. Read the [runtime guide](docs/codex-runtime.md) for configuration, upgrade, and rollback steps.

## Try it without credentials

Python 3.11+ on macOS or Linux is required. The default polling mode has no third-party runtime dependencies. The optional session mode installs the pinned WebSocket dependency with `pip install '.[session]'` from source. Wheel installations can use the session extra described in the installation guide.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
chat-worker demo
python3 -m unittest discover -s tests -v
```

The demo uses a temporary database, a mock agent, and an in-memory chat service. It shows a question, a summary and draft, manual approval, delivery, and a later watch candidate. It never contacts Codex or a communication service.

## Isolated short-session drafts

With `session.isolated_drafts = true`, the receiver prepares local reply drafts
Monday–Friday, 09:00–17:00 **Asia/Shanghai**. It allows at most 20 reserved
requests per local day and 100000 reserved tokens per day. The hourly cap
defaults to 4. Set `session.requests_per_hour = 0` to disable that independent
cap while retaining the daily and per-request budgets.
Each batch contains at most 2 events, with a per-conversation cooldown of at
least 600 seconds. Duplicate notifications do not reset the interval or stop
reception. Pending new posts continue automatically when eligible. Input and
output budgets are 4096 and 768 tokens.

Only redacted, size-bounded text for a no-tools draft request enters the model,
with truncation as needed. The complete backend-rendered review payload stays
local. Drafts, verified usage, and failures are inspected through
`session-reviews` and `session-review BATCH_ID`. No desktop thread is resumed,
no communication write is allowed, and model attempts are never retried. An
unknown accounting outcome blocks further attempts persistently.

The input bound uses a conservative byte budget. An exact upstream input-token
ceiling is unavailable. Local deadlines also cannot guarantee cancellation or
prevent billing for a request already in flight. Read the
[profile limits](docs/desktop-session.md#isolated-short-session-profile) before enabling it.

## RingCentral example

Follow [the setup guide](docs/ringcentral.md). The checked-in configuration contains environment variable names and synthetic identifiers only. Delivery is disabled in that example until you explicitly enable it.

```bash
chat-worker --config /path/to/local-config.toml doctor
chat-worker --config /path/to/local-config.toml bootstrap
chat-worker --config /path/to/local-config.toml run --once
chat-worker --config /path/to/local-config.toml drafts
chat-worker --config /path/to/local-config.toml show DRAFT_ID
chat-worker --config /path/to/local-config.toml approve DRAFT_ID
chat-worker --config /path/to/local-config.toml dispatch
```

`bootstrap` records recent history as context without answering historical questions. `run` receives new messages, maintains watches, prepares drafts, and dispatches eligible approved replies when delivery is enabled. Manual approval is performed through the local CLI. A normal chat message cannot approve a reply.

## Repository hygiene

Credentials are read from the process environment or an explicitly referenced private JSON file. Environment values take precedence; secrets are never copied into the repository. OAuth tokens stay in memory. Runtime databases, local configuration, auth files, logs, and environment files are ignored. Examples contain no real people, conversations, credentials, or captured messages.

Run `python3 tools/check_repository.py` before publishing changes. The scanner checks tracked content for common credential patterns and unsafe artifacts, and validates local documentation links. It is a preventive check, not a proof that arbitrary future content contains no secrets.

## License

Copyright 2026 Jennifer Huang.

The original code, documentation, and examples in this repository are licensed under the [Apache License, Version 2.0](LICENSE). See [NOTICE](NOTICE) for attribution. Third-party dependencies retain their own licenses.

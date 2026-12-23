# Approval, security, and privacy

## Exact approval

An approval binds the draft ID, answer text, provider, tenant, conversation, source message fingerprint, selected context fingerprint, and expiry. Approval does not authorize a replacement answer or another destination.

Every dispatch checks:

1. Delivery is explicitly enabled, the mode permits sending, and the conversation is still configured.
2. The current authenticated service account matches the configured expected identity.
3. The draft is approved, unexpired, and its approval digest still matches.
4. Freshly fetched conversation context and source message match what was reviewed.
5. Automatic approval still satisfies both sender and conversation scopes and has no human-review flag.
6. The answer contains no detected credential pattern or known worker credential value.

There is an unavoidable interval between the final provider read and the send. The initial RingCentral adapter does not have a conditional-send transaction that locks the conversation. Manual review and freshness checks reduce stale replies but cannot eliminate that race.

A source revision with an active or confirmed-sent draft cannot silently create another reply. An unresolved send also holds further reasoning jobs for that source. Reconcile and review the existing draft before requesting another one; a held job is visible in the event stream.

## Secret handling

- Configuration examples contain environment variable **names** or synthetic private-file references. Real credentials are supplied by an operator or secret manager. An optional JSON source is read in memory, uses an exact JWT label, and must match the trusted platform origin; environment values take precedence.
- OAuth access tokens are kept in memory and renewed before expiry. They are never written to SQLite or logs.
- API failures are reduced to fixed error codes and HTTP status codes. Response bodies, tokenized URLs, raw exception messages, and subprocess stderr are not logged.
- Agent and hook subprocesses receive a small environment allowlist; RingCentral, GitHub, and arbitrary worker environment variables are not inherited.
- Known worker credentials and common token/private-key patterns are redacted before chat text is persisted or passed to the agent. This cannot identify every possible sensitive string.
- Runtime state is private local data, ignored by Git, with a private state directory and database permissions where supported. It still contains conversation text and drafts, and is not encrypted by the application. Use protected storage and operator-managed retention/erasure.
- This repository contains original reference code and synthetic fixtures. It does not import private skill state, auth caches, captured conversations, or internal source history.

The repository scan checks tracked text and filenames for common credential patterns, JWT-shaped tokens, private keys, unsafe local configuration, database/auth artifacts, and personal workspace paths. Review the staged file list as well. Pattern scanning is not a substitute for controlling what enters Git history.

## Untrusted content and native agents

Chat text is supplied as JSON data under fixed instructions. It cannot construct subprocess arguments, hook commands, provider URLs, configuration keys, or an approval. Evidence IDs are validated against the actual supplied context. Agent output is parsed and size-checked before persistence.

Codex runs in a temporary workspace with a read-only sandbox and user configuration ignored. It is instructed to reason from the provided messages and not execute tools. A fresh temporary workspace avoids inheriting a project's agent instructions. Authentication still belongs to the operator. For a strong separation from local secrets and network resources, run the agent under a dedicated OS/container boundary; do not assume a prompt or read-only sandbox provides that separation by itself.

The operator-configured Codex executable and hook command are trusted code. The optional hook receives metadata only, runs without a shell, and cannot approve a draft by returning content. Hook consumers should deduplicate the durable event sequence.

## Operational scope

Use a dedicated service account with the minimum required messaging permissions and explicit chat selection. Automatic approval requires a nonempty sender allowlist and a nonempty conversation allowlist. Neither `*` scopes nor implicit all-chat access are accepted.

The local CLI relies on the operating system's user and filesystem access controls. An approval UI shared across users needs authenticated reviewer identities and authorization, which are not implemented.

A stopped worker does not receive events; polling resumes from stored overlap on restart. An unrecoverable gap is reported rather than silently accepted. Polling rate, retention, provider app permissions, and worker process supervision are deployment responsibilities.

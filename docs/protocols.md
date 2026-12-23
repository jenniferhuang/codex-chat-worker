# Bridge contracts and service protocols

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
Names and rendered bodies remain untrusted external data. No service message
write is part of this rendering path.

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

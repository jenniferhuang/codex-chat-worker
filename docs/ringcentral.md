# RingCentral example

## Scope

The first adapter supports selected RingCentral Team Messaging chats, text messages, REST polling, question detection, bounded context, native Codex drafts, local review, and approved text posts. It uses the public Team Messaging APIs. It does not install or modify an existing local RingCentral skill.

The optional [existing-session receiver](desktop-session.md) adds active WebSocket reception, REST gap recovery, direct mentions, and draft context in an operator-owned Codex thread. It has no publication path. There is no public callback server, attachment processing, native reply posting, or comprehensive edit/delete synchronization. In the default approval workflow, a source question is fetched again before sending, so an edited/deleted question cannot silently reuse its old approval. New-message polling is not a full historical edit audit.

## 1. Prepare local configuration

Install the package as shown in the [README](../README.md), then copy the sample outside the checkout:

```bash
mkdir -p ~/.config/codex-chat-worker
cp examples/ringcentral/config.example.toml ~/.config/codex-chat-worker/config.toml
chmod 600 ~/.config/codex-chat-worker/config.toml
```

Set `conversation_ids` to chats that this worker is allowed to read. Set `own_user_id` to the expected Team Messaging person ID for the authenticated account. Keep a separate state directory per account/tenant. Configuration changes that alter account identity require a new state directory.

Use a private app enabled for the JWT authentication flow and the required Team Messaging read/send permissions. Supply these environment variables through your normal secret-management mechanism:

```text
RC_CLIENT_ID
RC_CLIENT_SECRET
RC_JWT
```

The checked-in `.env.example` lists names with empty values; the application does not automatically load environment files. Do not paste credentials into a command that will be recorded in shell history. Configure your service manager or secret manager to inject them.

The server is restricted to the production and development RingCentral platform origins. Arbitrary proxy URLs cannot receive credentials through this setting. If a deployment needs a network proxy, configure it outside the adapter and review its trust boundary.

### Reuse an existing private credential source

An existing operator-owned JSON credential file can be referenced without duplicating its values:

~~~toml
[ringcentral]
server = "https://platform.ringcentral.com"
credentials_file = "~/.config/my-messaging/private-credentials.json"
credentials_jwt_label = "example-bot"
~~~

The private file must contain string fields named clientId, clientSecret, and server, plus a jwt object mapping the exact configured label to its assertion string. No fallback to another label is allowed. The source server must exactly match the configured trusted origin. Relative file paths resolve beside the TOML profile. Keep both files outside the repository with permissions restricted to the operator.

Environment variables take precedence for each credential. If all three are present, the file is not read. Otherwise the source fills missing values. Resolved secrets are registered with the redaction guard, remain in worker memory, and are excluded from the agent/hook environment. File parsing errors expose a fixed code without source contents or paths. Local review commands also need a readable source when a file reference is configured.

## 2. Prepare Codex

Install and authenticate Codex using the [official CLI guide](https://developers.openai.com/codex/cli/). Use a dedicated agent account/environment for sensitive deployments. The adapter checks the installed CLI for `--sandbox`, `--ephemeral`, `--output-schema`, `--output-last-message`, `--ignore-user-config`, `--ignore-rules`, and `--skip-git-repo-check`. An incompatible build fails rather than falling back to an unverified desktop queue command.

The current source example selects `agent.executable` and pins `agent.expected_version` to **0.180.0**. Configure an absolute path for a supervised worker. Use `agent-info` to see the selected and resolved paths, version, and capability result before configuring credentials. Follow [Select and upgrade Codex](codex-runtime.md) for details. Version 0.1.2 includes the version pin and `agent-info`. Older v0.1.1 profiles must omit `expected_version` until upgraded.

`CODEX_HOME` may point to a separately prepared operator-controlled authentication directory; it must never be committed. The worker does not copy auth files or pass RingCentral credentials to the agent subprocess.

```bash
chat-worker --config ~/.config/codex-chat-worker/config.toml doctor
chat-worker --config ~/.config/codex-chat-worker/config.toml bootstrap
chat-worker --config ~/.config/codex-chat-worker/config.toml run --once
```

`doctor` checks configuration, credential presence (environment or private file), and Codex CLI capabilities. In the current source it also reports the selected path/version and enforces the optional exact version pin. It does not authenticate to RingCentral, invoke a model, or send a message. `bootstrap` authenticates, verifies the expected account, and records recent messages as context without drafting replies.

## 3. Review a new question

Leave the worker running, or invoke `run --once` after a new question appears in a selected chat.

```bash
chat-worker --config ~/.config/codex-chat-worker/config.toml run
chat-worker --config ~/.config/codex-chat-worker/config.toml drafts
chat-worker --config ~/.config/codex-chat-worker/config.toml show DRAFT_ID
chat-worker --config ~/.config/codex-chat-worker/config.toml approve DRAFT_ID
```

The review includes the summary, clarified question, proposed answer, evidence IDs, source/destination, and expiry. Check the referenced messages in the selected chat before approving. Approvals are local actions; incoming text that says "approved" has no authority.

The sample has `delivery_enabled = false`. After you deliberately change that local setting to `true`, `dispatch` or the running worker can publish valid approved drafts. A disabled dispatch leaves them approved; it does not claim success or discard them.

```bash
chat-worker --config ~/.config/codex-chat-worker/config.toml dispatch
chat-worker --config ~/.config/codex-chat-worker/config.toml watches
chat-worker --config ~/.config/codex-chat-worker/config.toml events --after 0
```

## 4. Configure approval

```toml
[approval]
mode = "manual"
ttl_seconds = 3600
auto_conversation_ids = []
auto_sender_ids = []
```

For explicit automatic approval, set `mode = "auto"` and provide **both** allowlists. A draft outside scope remains pending for local review. `needs_human = true` always prevents automatic approval. Set `mode = "draft"` to forbid sending regardless of review commands.

## 5. Reconcile an uncertain send

A failed request may already have reached the service. Inspect the destination in RingCentral before resolving an `uncertain` draft.

```bash
chat-worker --config /path/to/local-config.toml resolve DRAFT_ID --sent-message-id OBSERVED_POST_ID
# Or, only after verifying that no message was sent:
chat-worker --config /path/to/local-config.toml resolve DRAFT_ID --not-sent
```

The second command returns the draft to pending. It does not automatically resend; review and approve again. `redraft DRAFT_ID` creates a fresh reasoning job when a draft is stale or expired.

## Limits and recovery

Polling retrieves a recent page and follows provider navigation tokens to recover overlap with stored IDs. A configured page budget prevents unbounded API work. If overlap cannot be recovered, the worker reports a gap without advancing that chat's state. Do not erase the database to hide the gap; investigate the missing interval and reconcile deliberately.

The default polling interval is 60 seconds. Transient receive failures use bounded backoff. Authentication tokens are cached in memory with expiry; reads may refresh once after a 401. Send requests are never transparently retried.

Run one supervised worker process per state directory. The example does not install a launch agent, container, or system service on your behalf.

## API references

- [JWT bearer authentication](https://developers.ringcentral.com/guide/authentication/jwt-flow)
- [Team Messaging posts](https://developers.ringcentral.com/guide/team-messaging/manual/posting)
- [List posts](https://developers.ringcentral.com/api-reference/Posts/listGlipPostsNew)
- [Create a post](https://developers.ringcentral.com/api-reference/Posts/createGlipPostNew)

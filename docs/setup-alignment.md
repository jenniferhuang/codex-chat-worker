# Align an existing SideChat setup

A local messaging skill and this public package can share the same design while having different runtime features. Installing the package does not migrate a running receiver, its database, or its Codex session.

| Concern | Public v0.1.0 package | Existing SideChat-style deployment |
| --- | --- | --- |
| RingCentral receiver | REST polling | May use a persistent WebSocket subscription |
| Read scope | Explicitly selected conversation IDs | May combine selected chats and account-wide direct mentions |
| Draft trigger | Question/trigger-text heuristic and question watches | May route every eligible incoming event |
| Agent | A fresh isolated Codex exec run per job | May queue messages into an existing named Codex session |
| Review | Local CLI, manual by default; draft mode available | May keep all replies as drafts inside the session |
| Persistence | Package-owned SQLite inbox/context/drafts/outbox | Separate skill-owned inbox and queue state |
| Supervision | Operator-managed foreground process or service | Separate launch agent/service, if configured |

The public package does not currently implement account-wide direct mention discovery or routing into an existing desktop session. A configured trigger string matches text inside the selected chats; it does not grant access to other chats or replace structured Person mentions.

## Safe local preparation

1. Read the active SideChat's selected chats, expected account identity, draft policy, agent executable, and current receiver status.
2. Create a private package profile outside Git. Copy scope and identity settings only. Use a new state directory; databases from the two implementations are incompatible.
3. Set approval mode to draft and delivery_enabled to false. Leave the package receiver inactive while the existing receiver owns the scope.
4. Reference the existing credential source as described in [RingCentral setup](ringcentral.md), or inject environment variables. Do not copy credentials into the checkout.
5. Run doctor. It validates local configuration, credential presence, and Codex flags without contacting RingCentral or invoking a model. The current source also reports the selected/resolved executable and version and supports an optional exact pin; use `agent-info` to inspect that selection without messaging credentials. These additions are pending release and are not in v0.1.0. Follow the [runtime guide](codex-runtime.md). Local checks do not establish live authentication or model-account compatibility.
6. Before a migration, close the feature gaps you depend on, test with a dedicated conversation, then stop the old receiver and deliberately bootstrap the replacement. Check the first real incoming event and its draft. Keep sending disabled until review is complete.

Do not claim alignment based solely on matching chat IDs: receive transport, direct mention coverage, session routing, and activation boundaries also need to agree.

## macOS background access

A launch agent may be loaded while its process repeatedly fails to start. Inspect its last exit code and stderr. If macOS reports Operation not permitted while Python opens a script under Documents, the user must grant the relevant Python application access through System Settings → Privacy & Security → Full Disk Access, then restart and verify the service. Do not relocate protected data to circumvent that denial.

Check the actual connection status and a new incoming draft after restart. A synthetic local event proves queue plumbing; it does not prove live RingCentral delivery, recovery completeness, or continuous background operation.

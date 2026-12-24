# Integration and background deployment

The implementation was integrated and deployed on December 24, 2026.

| Area | Verified outcome | Evidence |
| --- | --- | --- |
| Integration and push | All seven local feature branch tips are included in pushed `main` at `ae41bc4fdb2b880216e52f3e1cc8602a91a4398a`. The implementation was committed and fast-forwarded directly into `main` under the operator's integration authorization. | [Implementation commit](https://github.com/jenniferhuang/codex-chat-worker/commit/ae41bc4fdb2b880216e52f3e1cc8602a91a4398a), [integration evidence](integration-verification.json) |
| Remote verification | The implementation workflow passed on Python 3.11 and 3.14, including installation, the complete unit test suite, repository scanning, and the offline demo. | [GitHub Actions run](https://github.com/jenniferhuang/codex-chat-worker/actions/runs/51576442258) |
| Background activation | The existing receiver switched to `0.1.2-ae41bc4fdb2b` at 19:33:54 UTC+8. Exactly one receiver remained subscribed with a fresh heartbeat. | `activation` and `post_cleanup_health` in [integration evidence](integration-verification.json) |
| Delivery policy | The interval is 600 seconds per chat, measured from successful Codex queue acceptance. Arrivals preserve the deadline. Other chats have independent timers. Draft-only remains enabled and external delivery remains disabled. | [Batch state machine](../../src/codex_chat_worker/session_batches.py), [batch tests](../../tests/test_session_batches.py) |
| Preserved state | Configuration bytes and credential references are unchanged. The destination, 12 selected chats, direct mentions, 137 existing inbox records, 17 timers, and two batch members were retained. SQLite integrity passed. | `activation` and `post_cleanup_health` in [integration evidence](integration-verification.json) |
| Installed artifact | All 19 installed package files match the committed source. All 20 installed batching tests passed with network access blocked and synthetic data. | [Installed-runtime verification](integrated-runtime-verification.json) |
| Timing | All 21 package and build inputs match the earlier installed build. Its actual-clock isolated test held at second 599 and accepted the next batch after 600.029 seconds. | [Timing evidence](installed-runtime-verification.json), [verification source](../../tools/verify_installed_batch_runtime.py) |
| Cleanup | Four clean extra worktrees and seven fully integrated local branches were removed with ordinary Git removal commands. The canonical checkout and local `main` remain. Ignored files were privately archived first. | `cleanup` in [integration evidence](integration-verification.json) |
| Release scope | Package metadata remains at 0.1.2, and the existing version tags are unchanged. The deployment is associated with the implementation commit. | `repository` and `build` in [integration evidence](integration-verification.json) |

The installed code remains on the implementation commit. Subsequent evidence
and documentation commits do not require another receiver restart. Local
validation results are saved in [integration-checks.txt](integration-checks.txt).

## Limitations observed during verification

- After activation, the receiver recorded `invalid_provider_event` while
  remaining subscribed with a fresh heartbeat. The stream catches an event
  validation failure and continues processing. The stored error code does not
  identify the rejected event or establish its cause. The diagnostic state was
  preserved, and this integration does not claim to resolve it.
- There are 165 pre-existing `provider_http_403` coverage errors for other
  visible conversations. The selected chats have zero recorded coverage errors.
- A natural same-chat burst spanning the live cooldown has not been observed.
  The controlled installed-code timing test uses synthetic events, a temporary
  database, blocked network access, and a mocked queue. Synthetic messages were
  not injected into the live inbox.
- Shortened queue notices remain visible in Codex. The optional deterministic
  local alert-summary path remains disabled. Actual token and cost reductions
  have not been measured.
- The integrated remote feature branch is retained. Cleanup covers the extra
  local worktrees and fully integrated local feature branches. Private rollback
  runtimes and backups are retained outside the repository.

Private messages, source identifiers, credentials, configuration, runtime
databases, ignored-file archives, and raw API responses are excluded from the
published evidence. Verification made no RingCentral message-send calls.

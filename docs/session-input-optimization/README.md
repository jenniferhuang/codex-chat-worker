# Existing-session input optimization evidence

The December 26, 2026 [compact-reader follow-up](compact-reader-report.md)
records a further notice reduction, provider-event handling repair, checkout
tests, and existing live 10-minute batching evidence. Its
[deployment record](compact-reader-deployment.json) supersedes the runtime
accounts below. The current receiver uses the pushed implementation commit
`c92dd7160b1264cf05ce35261f8a4c17ce710c81`, preserves the existing state and
600-second interval, and remains draft-only. The configured-path notice is
46.74% shorter. The [installed-runtime verification](compact-reader-installed-runtime.json)
passed 200 tests and a complete 600.044-second isolated timing check, with all
19 package files matching the deployment manifest. Earlier deployment accounts
below remain historical records.

## Delivery status

Implementation commit `ae41bc4fdb2b880216e52f3e1cc8602a91a4398a` is integrated
into `main` and pushed to `origin/main`. Its GitHub Actions run passed on Python
3.11 and 3.14. All seven local feature branches were fully integrated. Four
clean extra worktrees and those seven local branches were removed after push
verification. The canonical checkout and local `main` remain.

The existing background receiver was switched to runtime
`0.1.2-ae41bc4fdb2b` on December 24, 2026 at 19:33:54 UTC+8. This runtime was
built from an archive of the implementation commit. Its 19 installed package
files match the committed source, and its 20 installed batching tests pass.
Configuration, credentials references, destination, inbox, batch membership,
and existing delivery timers were preserved. Draft-only behavior remains in
place, with external delivery disabled. Package metadata remains version 0.1.2,
and the existing version tags are unchanged. A public package release was not
created. The comparison baseline remains commit
`609d277d6c228a76d1fb3450b301f8f3419ced8a`.

Current integration, activation, cleanup, and limitations are recorded in the
[integration report](repository-integration.md),
[sanitized integration evidence](integration-verification.json), and
[committed-runtime tests](integrated-runtime-verification.json).

## Earlier local deployment

The following account describes the earlier source-snapshot deployment at
18:32 UTC+8. The committed runtime above supersedes that runtime. The controlled
600-second test below remains applicable because all 21 package and build
inputs were verified byte-identical across the two builds.

The existing launchd service was stopped, updated, and restarted on December 24,
2026 at approximately 18:32 UTC+8. Its executable and working directory point to
the independent installed runtime. Secure copies of the previous configuration,
LaunchAgent, and consistent SQLite database remain outside the repository, along
with the previous runtime and private build manifest.

Only two configuration values were added. All other configuration fields were
preserved, including the credential reference, destination session, 12 selected
conversations, and direct mentions.

```toml
[session]
delivery_interval_seconds = 600
batch_messages = 100
```

The additive migration preserved every existing inbox row and the account,
session, activation, and scope metadata. It seeded 17 conversation timers from
recorded successful queue acceptance. One historical uncertain queue outcome
had already been completed locally, so its completion time was also applied as
a conservative lower bound. The migration therefore does not reset existing
timers. SQLite integrity checks passed.

The restarted receiver confirmed its subscription with a fresh heartbeat, one
matching receiver process, no current stream error, draft approval, and external
delivery disabled. There were 165 existing permission failures for other visible
conversations before deployment. They remain unchanged and limit mention
recovery in those inaccessible chats. No selected conversation had a recovery
error in this check.

Sanitized operational evidence is saved in
[deployment-verification.json](deployment-verification.json). Private messages,
real conversation IDs, credentials, local operator paths, and runtime databases
are excluded. The verification does not inject synthetic events into the live
inbox or send messages on RingCentral.

## Earlier installed-runtime timing verification

The installed wheel passed all 20 batching tests, and all 19 installed package
Python files matched the private deployment manifest. A separate test then used
actual wall and monotonic clocks for a complete 600-second interval. It held
the second batch at second 599 and accepted it after 600.029 seconds. A message
added at second 599 joined that batch without moving the deadline. Closing and
reopening the temporary store preserved the deadline.

This timing check used synthetic messages, an isolated temporary SQLite database,
a mocked queue, and blocked socket creation. It exercised the installed runtime
without credentials, provider requests, actual Codex queue calls, or test events
in the live inbox. See [installed-runtime-verification.json](installed-runtime-verification.json)
and the [verification source](../../tools/verify_installed_batch_runtime.py).

One genuine message arrived naturally after the restart. The background worker
delivered its one-member batch through the new path 3.229 seconds after local
inbox acceptance, and the destination session completed its local draft. This
conversation had been idle for more than 600 seconds. No same-conversation burst
covering the live cooldown has been observed yet. The live observation confirms
ordinary routing, while the isolated installed-runtime test verifies the timing
and merge behavior.

Post-deployment health, configuration preservation, artifact checks, and local
documentation links are recorded in
[post-deployment-verification.txt](post-deployment-verification.txt).

## Results

The comparison benchmark uses synthetic fixtures. Its queue calls and provider
responses are mocked. It blocks socket creation and uses temporary SQLite stores.
No model or tokenizer was invoked. These results measure text size, command
counts, and mocked queue invocations. Actual token usage, cost, latency, and
model-turn savings were not measured.

| Measurement | Baseline | Changed behavior | Evidence |
| --- | --- | --- | --- |
| Visible batch notice characters | 1,604 | 300, a reduction of 81.30% | `batch_notice` in [benchmark.json](benchmark.json) |
| Visible batch notice UTF-8 bytes | 1,618 | 300, a reduction of 81.46% | `batch_notice` in [benchmark.json](benchmark.json) |
| Required CLI commands per ordinary delivery | 3 | 2 | `required_command_sequence` in [benchmark.json](benchmark.json) |
| Copies of each prior-history body in the reader response | 2 | 1 | `context_cases` in [benchmark.json](benchmark.json) |
| Queue calls for 20 same-chat messages | 20 | 3, a reduction of 85% | `batching.twenty_same_chat_messages` in [benchmark.json](benchmark.json) |
| Unit tests | — | 167 passed | [unittest.txt](unittest.txt) |
| Installed package files | — | 19 matched deployment manifest | [installed-runtime-verification.json](installed-runtime-verification.json) |
| Installed batching tests | — | 20 passed | [installed-runtime-verification.json](installed-runtime-verification.json) |
| Actual-clock interval in an isolated database | — | 600.029 seconds, held at second 599 | [installed-runtime-verification.json](installed-runtime-verification.json) |
| Repository, expanded artifact, and whitespace checks | — | See post-deployment results | [post-deployment-verification.txt](post-deployment-verification.txt) |

The routed one-member batch comparison includes the notice, every command
response, returned local instructions, and acknowledgement argv. It excludes
tool envelopes and generated drafts. Both paths retain the same rendered
context and named native chat link.

| Characters in each of four synthetic history bodies | Baseline protocol UTF-8 bytes | Changed protocol UTF-8 bytes | Reduction |
| --- | --- | --- | --- |
| 40 | 5,627 | 2,821 | 49.87% |
| 200 | 7,675 | 3,845 | 49.90% |
| 2,000 | 30,971 | 15,493 | 49.98% |

The benchmark loads the baseline router and renderer directly from Git, then
applies identical fixtures to both versions. It verifies that each history body
appears once after projection and that context selection is unchanged. Absolute
notice sizes depend on the synthetic executable and configuration path lengths.

## Fixed 10-minute rule

The backend implements the following rules through persistent local state.

- Each conversation's first eligible batch is delivered on the next scheduler
  pass. The scheduler checks about every five seconds.
- Later batches wait until at least 600 seconds after that conversation's last
  successful Codex queue acceptance.
- New arrivals accumulate without moving that deadline. Each conversation has
  its own timer. A different conversation can notify immediately.
- One unfinished batch holds the conversation until its exact members are
  locally acknowledged. A dispatch remains active until its subprocess returns,
  including when acknowledgement arrives during that subprocess.
- Membership is immutable after claiming. Every incoming provider message ID
  and local event ID is retained. Duplicated source IDs are deduplicated.
- The default batch limit is 100 messages. Overflow waits for the next interval.
- Restarting preserves deadlines and membership. Unknown queue outcomes require
  explicit local completion or operator reconciliation before the chat proceeds.

The 20-message fixture produces deliveries at simulated seconds 0, 600, and
1,200, containing 1, 10, and 9 messages. Simulated restarts at seconds 400 and 800
leave these deadlines intact. Every source ID is preserved exactly once.

The independent-conversation fixture produces this timeline.

| Simulated seconds | Conversation | Message IDs in accepted batch |
| --- | --- | --- |
| 0 | `example-chat` | `a1` |
| 90 | `example-other` | `b1` |
| 600 | `example-chat` | `a2`, `a3` |
| 690 | `example-other` | `b2`, `b3` |
| 1,200 | `example-chat` | `a4` |

An arrival in `example-chat` at second 599 joins its second-600 batch. It does
not move that batch to second 1,199. A later arrival at second 650 waits until
second 1,200. Active drafts, provider work, queue backlogs, and overflow can delay
delivery beyond the minimum interval. The benchmark simulates immediate local
acknowledgement after each accepted delivery. It does not measure live timing.

## Shorter visible notices

Ordinary delivery now queues a short static notice containing one
`session-batch-read` command. Its output provides trusted formatting guidance
separately from untrusted source data. The session displays the drafts and runs
one local `session-batch-ack` command. Individual-event `session-read` remains
available for compatibility. Completed reads need no credentials or service
access. Full diagnostic context remains available through `session-context`.

The installed queue CLI was inspected using `codex queue --help` only. Its
[saved help](queue-help.txt) exposes no hidden-message option. The shorter
batched notices remain visible in Codex. Invisible notification through other
interfaces has not been verified. No live queue message was sent during this
inspection.

## Optional deterministic alert summaries

An additional opt-in backend path recognizes the complete supported Pallas MR
pipeline alert template for an exact configured conversation and sender. It
saves a Chinese summary and pending items locally without waking Codex. Unknown
templates retain ordinary draft routing. The sender map defaults to empty.

The synthetic 20-alert fixture uses independent conversations to isolate this
behavior from batching. Baseline and current default routing each make 20 mocked
queue calls. Explicit local-summary opt-in makes zero queue calls and saves 20
durable summaries, with zero provider requests. The summaries can be inspected
using `session-alerts`. Automatic model-free display inside Codex is
unimplemented. Local review must be arranged before this option is enabled.
The option remains disabled in the deployed configuration.

## Reproduction

Run from the canonical checkout with the baseline commit available locally.
Python 3.14.3 was used for the saved run. No new dependencies were added.

```sh
python3 -m unittest discover -s tests -v > docs/session-input-optimization/unittest.txt 2>&1
python3 tools/benchmark_session_input.py > docs/session-input-optimization/benchmark.json
python3 tools/check_repository.py
git diff --check
```

The [benchmark source](../../tools/benchmark_session_input.py) can be rerun
without service credentials. Its baseline notice-function SHA-256 is
`f6e57bd13fc5ed507e06b5dfb2cc5b97ad96d47e58512d78993b02c993b3df96`.
The final artifact scan includes tracked and untracked publishable files without
staging them. The latest checks are saved in
[post-deployment-verification.txt](post-deployment-verification.txt). The earlier
[verification.txt](verification.txt) remains a historical pre-deployment record.

## Implementation and test references

- [Batch state machine](../../src/codex_chat_worker/session_batches.py)
- [Session router and compact payloads](../../src/codex_chat_worker/session.py)
- [CLI readers and local acknowledgements](../../src/codex_chat_worker/cli.py)
- [Backend name and context renderer](../../src/codex_chat_worker/ringcentral_session.py)
- [Deterministic alert parser](../../src/codex_chat_worker/session_alerts.py)
- [Batch tests](../../tests/test_session_batches.py)
- [Compact reader and alert tests](../../tests/test_session_optimization.py)
- [Architecture](../architecture.md)
- [Protocol contracts](../protocols.md)
- [Receiver operations and recovery](../desktop-session.md)
- [Synthetic configuration](../../examples/ringcentral/session.example.toml)

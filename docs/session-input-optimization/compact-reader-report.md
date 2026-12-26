# Compact notices and provider-event handling

## December 26, 2026 follow-up

The optional stable reader binds the installed runtime and private configuration
outside the visible queue notice. The destination session is already a separate
queue argument. The notice retains a local read command and batch reference for
exact retrieval and deduplication. The installed queue interface has no verified
hidden-message option, so the trigger remains visible.

The [synthetic comparison](compact-notice-benchmark.json) measures 323 characters
before and 192 after, a reduction of 40.56%. It uses representative synthetic
paths. Absolute sizes depend on the installed reader path. Token usage, cost,
latency, and model-turn savings were not measured.

The reader uses isolated Python with a bound configuration. It accepts only
local inbox read and acknowledgement operations. Tests verify exact argument
binding, shell quoting, owner-only permissions, explicit replacement, symlink
refusal, and rejection of unrelated commands. Service publishing commands are
excluded. Configuration without a reader override remains compatible.

The provider-event repair excludes edit and deletion notifications before
validating fields required for new posts. Malformed new posts remain rejected.
Local inbox failures reach reconnect handling with their own classification.
Bounded diagnostics persist outcome counts, field types, and allowlisted error
codes without provider values. Historical triggering payloads were not retained,
so the exact cause of the earlier invalid_provider_event cannot be proven.

All 196 tests passed in the [checkout test run](compact-reader-tests.txt).
The archived tests also support execution against an installed wheel with
socket creation blocked. Deployment and installed-runtime evidence is recorded
separately after activation.

## Existing live timing evidence

The [sanitized live batch record](live-batch-verification.json) captures two
consecutive deliveries from the same conversation on December 24, 2026. Two
later messages joined one batch after the fixed deadline. Queue acceptance was
607.050622 seconds after the preceding accepted batch. Source IDs were distinct,
membership matched the inbox, and the earlier batch had completed before the
next was claimed. Later arrivals did not reset the deadline.

This is existing live evidence from before the compact-reader deployment. It
does not establish that a fresh burst was observed after this deployment. The
exporter uses read-only SQLite access and omits message content, names, private
IDs, and configuration.

## Reproduction

Run from the canonical checkout with baseline commit 27c881a available.

```sh
python3 -m unittest discover -s tests -v
python3 tools/benchmark_session_notice.py
python3 tools/check_repository.py
git diff --check
```

Deployment must preserve the current profile, credential references, destination,
scope, inbox, batch membership, and existing delivery timers. The reader command
is the only intended configuration addition. Draft approval and disabled external
delivery remain required for this receiver.

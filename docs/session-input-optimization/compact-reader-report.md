# Compact notices and provider-event handling

## December 26, 2026 follow-up

The optional stable reader binds the installed runtime and private configuration
outside the visible queue notice. The destination session is already a separate
queue argument. The notice retains a local read command and batch reference for
exact retrieval and deduplication. The installed queue interface has no verified
hidden-message option, so the trigger remains visible.

The [synthetic comparison](compact-notice-benchmark.json) measures 323 characters
before and 192 after, a reduction of 40.56%. It uses representative synthetic
paths. The [activated configuration](compact-reader-deployment.json) measures
383 characters before and 204 after, a reduction of 46.74%, using the actual
configured paths and a synthetic batch reference. No test notice was queued to
the destination session. Token usage, cost, latency, and model-turn savings were
not measured.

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
GitHub Actions also passed on Python 3.11 and 3.14 for implementation commit
`c92dd7160b1264cf05ce35261f8a4c17ce710c81`. The
[workflow run](https://github.com/jenniferhuang/codex-chat-worker/actions/runs/51890423617)
includes tests, repository scanning, and the local demo. A compact
[CI record](compact-reader-ci.json) preserves those results.

## Verification-tool correction

The first full 600-second check stopped at an assertion comparing monotonic
elapsed time directly with the persisted wall-clock interval. It did not retain
the elapsed readings, so that run does not establish the size or direction of
the discrepancy. The receiver stores its deadline using wall time. The verifier
now checks that persisted deadline and records both clocks independently. Four
regression tests cover small clock drift, an early delivery that rounds to the
deadline, a large clock change, and a late delivery.

All 200 tests passed in the updated
[checkout run](compact-reader-verifier-tests.txt). Verification-tool commit
`6ded6ec4e2fe29c96393325ac6bd0f9a6976e754` was pushed separately. It changes
the test tool and adds tests while leaving all installed runtime source files
unchanged. Its [GitHub Actions run](https://github.com/jenniferhuang/codex-chat-worker/actions/runs/51891809005)
also passed tests, repository scanning, and the local demo on Python 3.11 and
3.14. The [CI record](compact-reader-ci.json) includes both runs.

## Installed-runtime verification

The [installed-runtime record](compact-reader-installed-runtime.json) confirms
that all 19 installed package files match the deployment manifest and all 200
tests passed against that installation. The verification tool matches committed
revision `6ded6ec4e2fe29c96393325ac6bd0f9a6976e754`.

A complete actual-clock test accepted the combined second batch after
600.043721 seconds of wall time and 600.029788 seconds of monotonic time. It
remained held at second 599 and was accepted 0.043432 seconds after the
persisted deadline. A message arriving near the deadline joined that batch
without moving it. Closing and reopening the temporary store preserved the
deadline. No batch was delivered early.

This check used synthetic messages, an isolated temporary database, a mocked
Codex queue, and blocked socket creation. It did not inject messages into the
live inbox or exercise a new RingCentral message burst. The verification-tool
follow-up leaves installed runtime source unchanged and requires no additional
receiver restart.

## Activated background receiver

The implementation commit was pushed to main and built from its Git archive.
The current background receiver was restarted on December 26, 2026 at
11:33:25 UTC+8 using runtime `0.1.2-c92dd7160b12`. The
[activation record](compact-reader-deployment.json) confirms a fresh
subscription, one matching process, and preserved state. All 184 prior inbox
records, 17 batches, and 49 membership records survived unchanged. Existing
delivery timers and protected metadata were preserved. SQLite integrity passed.

Only the reader command was added to the private profile. Credential references,
destination, 12 selected chats, direct mentions, and all other settings were
preserved. Approval remains draft-only, external delivery is disabled, and the
per-chat interval remains 600 seconds with a batch limit of 100.

The first activation attempt failed to read the existing credential source and
automatically restored the previous service. The successful retry retained the
previous macOS LaunchAgent Program and environment while updating the virtual
environment argument and working directory. Credential contents were unchanged.
The underlying operating-system reason for the first failure was not established.

The [post-activation check](compact-reader-post-activation.json) verifies the
LaunchAgent and process agree, the reader matches its committed generator, its
mode is 0700, and seven invalid invocations are rejected before Python runs.
The checks did not read or acknowledge a real inbox event. No RingCentral
message, edit, reaction, or acknowledgement was performed. No public package
release was created.

At December 26, 2026 11:50:59 UTC+8, no new inbox message or batch had arrived
since activation. Provider diagnostics recorded four normalized events, 18
ignored service notifications, and zero rejected events. These counters do not
establish that a new watched message or live message burst was observed.
Provider-event behavior is covered by isolated tests. The earlier live timing
record below remains separately dated.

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

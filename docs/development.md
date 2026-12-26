# Development and validation

## Layout

```text
docs/                       Design, flows, protocols, approval, and setup
src/codex_chat_worker/       Provider-independent core and adapters
examples/ringcentral/        Public-safe live configuration template
examples/demo/               Synthetic fixtures / hook example
tests/                      Offline state, policy, adapter, and CLI tests
tools/check_repository.py   Credential/artifact scan and local-link check
```

Use Python 3.11 or newer on macOS or Linux. The default polling workflow uses the standard library. Optional existing-session reception uses the pinned WebSocket dependency. Receiver/sender locking uses POSIX file locks.

```bash
python3 -m pip install -e .
python3 -m unittest discover -s tests -v
python3 tools/check_repository.py
chat-worker demo
```

Tests use synthetic data, fake service responses, and fake native-agent processes. They do not read real messaging credentials, send live chat messages, or spend model tokens. They cover message replay, bootstrap, watch lifecycle, stale approvals, automatic scope, approval tampering, crash recovery, delivery uncertainty, bounded context, hook cursor behavior, credential-source precedence and origin checks, credential redaction, native subprocess isolation, exact CLI version pins, executable resolution, and offline runtime diagnostics.

## Publish a preview

The [prerelease workflow](../.github/workflows/release.yml) runs on a pushed
`v*.*.*` tag or a manual dispatch naming an existing tag. The tagged source must
contain matching `pyproject.toml` and package versions plus
`docs/releases/vVERSION.md`. Version 0.1.3 therefore requires tag `v0.1.3` and
[its release notes](releases/v0.1.3.md) in that tagged commit. The workflow
checks the tag against `pyproject.toml` and requires the notes file.

On Python 3.11 it installs the build frontend, runs offline unit tests and the
repository checker, builds the wheel and source archive, installs the wheel,
and runs `chat-worker demo` outside the checkout. It generates `SHA256SUMS` and
uses the job's GitHub token with `contents: write` to create a GitHub prerelease
with `--verify-tag`, `--prerelease`, and `--latest=false`. The tagged commit must
be pushed separately before manual dispatch. An existing release with the same
tag requires separate handling because the workflow uses `gh release create`.
No PyPI upload, provider credentials, or model requests are part of publishing.
The separate CI workflow tests Python 3.11 and 3.14. Neither workflow deploys
the receiver or upgrades a private runtime.

## Implement another provider

Implement the `ChatAdapter` protocol, map stable IDs/timestamps to `Message`, expose authenticated identity, and return overlap-complete snapshots. Add provider-specific tests for paging, auth renewal, rate limits, identity mismatch, deleted/edited source messages, and ambiguous sends. Register the adapter explicitly in the CLI. Keep service details out of the core worker.

A push receiver must verify its provider-specific origin, enqueue durably before acknowledgment, and recover missed events after disconnection. Reuse core message normalization and deduplication. Do not call an agent synchronously inside a webhook request.

## Verification boundaries

Repository tests establish offline functional behavior, not live account compatibility. Live RingCentral read and send interoperability still requires operator-supplied credentials, app permissions, and a deliberately selected test conversation. Native Codex model execution similarly requires an authenticated compatible runtime. No such credentials or captured responses belong in fixtures.

Current reference material is linked in [protocols](protocols.md) and [RingCentral setup](ringcentral.md). Run doctor against the installed agent executable before enabling a receiver; it checks required CLI flags but does not establish live account interoperability.

## Known limits

- One receiver/sender process and one provider/account per state directory.
- RingCentral text messages with REST polling or optional draft-only WebSocket session reception. Other providers and public webhook adapters remain planned.
- Recent-message context, not a complete document retrieval or persistent semantic-memory system.
- Question/follow-up heuristics do not establish that a question is resolved.
- No browser review UI, multi-user reviewer authentication, or remote approvals.
- Local state is not application-encrypted; retention is operator-managed.
- A read-only agent sandbox is not a substitute for isolating filesystem secrets.
- No provider-independent exactly-once remote delivery; uncertain sends require reconciliation.
- General historical edits/deletions, attachments, cross-chat summaries, and native threaded replies are outside v0.1.

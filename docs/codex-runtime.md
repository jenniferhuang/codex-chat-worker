# Select and upgrade Codex

Codex is a separately installed, operator-managed dependency. The worker does not bundle, download, or update it. The starting CLI baseline for the current source is **0.180.0**, verified for the required `exec` flags. This is a CLI version, separate from the worker package version. A help/version check does not establish model-account compatibility or live RingCentral interoperability.

The version pin, `agent-info`, and expanded `doctor` report described here are source changes pending a release. They are **not included in the published v0.1.0 artifacts**. Existing v0.1.0 installations support `agent.executable` and capability checks only; omit `expected_version` there because unknown configuration keys are rejected.

## Make the selection explicit

Set these fields in your private TOML profile:

```toml
[agent]
executable = "/opt/codex/0.180.0/bin/codex"
expected_version = "0.180.0"
timeout_seconds = 180
```

The path is illustrative: install Codex separately using the [official CLI guide](https://developers.openai.com/codex/cli/), then use its actual executable path. An absolute path to a retained version-specific installation is recommended for a supervised worker. `~` is expanded. A bare `codex` is resolved from the worker process's PATH, which may differ from an interactive terminal's PATH.

`expected_version` is an exact match, including any prerelease suffix. Set it to an empty string, or omit it, to allow any version that passes the required capability checks. Older profiles remain valid without a pin. The example profile pins the starting baseline so replacement is deliberate.

The adapter resolves symlinks and checks the selected binary's version and required flags before drafting. It then uses that resolved path for the lifetime of the agent instance. An unavailable executable, version mismatch, or missing flag stops drafting; there is no fallback to an app-bundled binary. A running worker must be restarted to load a changed profile or recheck an upgraded CLI. Do not overwrite an executable while the worker is using it.

```mermaid
flowchart LR
    Config[Private agent configuration] --> Resolve[Resolve executable and symlinks]
    Resolve --> Version[Read CLI version]
    Version --> Pin{Optional exact pin matches?}
    Pin -->|yes or no pin| Flags{Required exec flags available?}
    Pin -->|no| Stop[Stop with local error]
    Flags -->|no| Stop
    Flags -->|yes| Draft[Use checked executable for isolated drafts]
```

## Inspect the selected runtime

```bash
chat-worker --config /path/to/private-config.toml agent-info
chat-worker --config /path/to/private-config.toml doctor
```

`agent-info` validates the profile and checks the local CLI without loading messaging credentials, creating worker state, contacting a provider, or invoking a model. A successful report looks like this, with synthetic paths:

```json
{
  "configured_executable": "/opt/codex/0.180.0/bin/codex",
  "resolved_executable": "/opt/codex/0.180.0/bin/codex",
  "version": "0.180.0",
  "expected_version": "0.180.0",
  "version_policy": "exact",
  "baseline_version": "0.180.0",
  "required_flags": "compatible"
}
```

`doctor` includes the same report under `codex`, plus configuration, credential-presence, approval-mode, and delivery checks. It requires messaging credentials to be present but does not authenticate to RingCentral, run a model, or send messages. `codex_version_mismatch`, `codex_executable_not_found`, and `codex_required_flags_unavailable` are examples of fixed local error codes.

## Replace, upgrade, or roll back

1. Retain the previous CLI installation and back up the private profile outside Git. Record its executable path and version with `agent-info`.
2. Stop the worker using its actual supervisor. Provision the candidate CLI through your installation channel, preferably into a separate version-specific location. Authenticate it in the intended operator-controlled environment.
3. Change `agent.executable` and `agent.expected_version` together in the private profile. Run `agent-info`, then `doctor`, using the same environment as the supervised worker. Both must pass before restart.
4. Restart the worker. Keep delivery disabled during validation. Inspect the next real incoming question and its draft before enabling delivery under the configured approval policy. A successful help check alone does not prove a real draft works.
5. To roll back the CLI, stop the worker, restore the old executable and pin, rerun the checks, and restart. CLI rollback does not roll back worker databases or guarantee compatibility with a separately changed package version.

## Existing persistent-session receivers

An existing SideChat-style receiver is a separate implementation. Its queue-capable CLI may be selected with private JSON `codex_bin`, overridden by `RINGCENTRAL_CODEX_BIN`. Those names do not configure this package. This package uses `[agent].executable` and fresh isolated `codex exec` calls.

Inspect that receiver's actual resolver and supervisor before changing it. In the reference skill, an explicit selection is checked for `queue --thread --message --resume`; a bad explicit choice fails instead of falling back. Without an explicit selection, that resolver may try PATH and an app-bundled binary. Its long-running receiver caches configuration, so restart it after changing `codex_bin`. The package's `expected_version` setting does not add a pin to that separate receiver. See [setup alignment](setup-alignment.md) before considering migration.

# Install a release

The v0.1.0 preview supports Python 3.11+ on macOS and Linux. GitHub Releases provides a wheel, a source distribution, and SHA256SUMS. This project is not published to PyPI.

## Install the wheel

Download the wheel and SHA256SUMS from the [v0.1.0 release](https://github.com/jenniferhuang/codex-chat-worker/releases/tag/v0.1.0). To verify the complete checksum file, download the source distribution into the same directory as well.

~~~bash
shasum -a 256 -c SHA256SUMS
python3 -m venv ~/.local/share/codex-chat-worker/venv
~/.local/share/codex-chat-worker/venv/bin/python -m pip install ./codex_chat_worker-0.1.0-py3-none-any.whl
~/.local/share/codex-chat-worker/venv/bin/chat-worker demo
~~~

The demo is offline. No messaging credentials or model account are needed. The package has no third-party runtime dependencies. Codex is a separate executable required for live drafting.

Codex selection and updates are separate from installing or upgrading this Python package. See [Select and upgrade Codex](codex-runtime.md). The current source adds an optional exact CLI version pin, `agent-info`, and path/version details in `doctor`; these additions are pending release and are not included in the v0.1.0 wheel or tagged source. Do not add `expected_version` to a v0.1.0 profile.

## Install from the versioned source

~~~bash
git clone --branch v0.1.0 https://github.com/jenniferhuang/codex-chat-worker.git
cd codex-chat-worker
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/chat-worker demo
~~~

Use an editable install only for development. To upgrade a wheel installation, review the release notes, stop its receiver, install the new wheel with pip's --upgrade option, then run doctor before restarting. Preserve the private configuration and state directory. Downgrades and database migrations are not guaranteed by this preview.

## Configure your own account

Follow [RingCentral setup](ringcentral.md). Keep configuration and state outside the checkout. The example uses manual approval with delivery disabled. A draft-only deployment should also set the approval mode to draft.

Already using a local messaging skill or a persistent Codex worker session? Read [setup alignment](setup-alignment.md) before starting another receiver. Installing this package does not install a Codex skill, register a session, or create a background service.

## How releases are published

The prerelease workflow runs tests, scans tracked files, builds both distributions, smoke-tests the installed wheel, and publishes the artifacts and checksums. A tag must match the package version and have a corresponding document under docs/releases/. All releases from this workflow are marked prereleases. No PyPI token or messaging credential is needed by CI.

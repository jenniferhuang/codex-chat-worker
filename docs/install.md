# Install a release

The 0.1.3 source adds an opt-in
[isolated short-session profile](desktop-session.md#isolated-short-session-profile).
See the [0.1.3 notes](releases/v0.1.3.md) for limits and upgrade considerations.
The commands below target the v0.1.2 artifacts. Use 0.1.3 artifact names only
after that tag has been published and its checksums verified.

The v0.1.2 preview supports Python 3.11+ on macOS and Linux. GitHub Releases provides a wheel, a source distribution, and SHA256SUMS. This project is not published to PyPI.

## Install the wheel

Download all three files from the [v0.1.2 release](https://github.com/jenniferhuang/codex-chat-worker/releases/tag/v0.1.2) into the same directory, then verify and install:

~~~bash
shasum -a 256 -c SHA256SUMS
python3 -m venv ~/.local/share/codex-chat-worker/venv
~/.local/share/codex-chat-worker/venv/bin/python -m pip install ./codex_chat_worker-0.1.2-py3-none-any.whl
~/.local/share/codex-chat-worker/venv/bin/chat-worker demo
~/.local/share/codex-chat-worker/venv/bin/python -c 'from importlib.metadata import version; print(version("codex-chat-worker"))'
~~~

The final command should print 0.1.2. The demo is offline. No messaging credentials or model account are needed. The default polling mode has no third-party runtime dependencies. Existing-session reception requires the pinned WebSocket dependency. Install it with the wheel extra before starting that receiver.

~~~bash
~/.local/share/codex-chat-worker/venv/bin/python -m pip install "./codex_chat_worker-0.1.2-py3-none-any.whl[session]"
~~~

Codex is a separate executable required for live drafting.

Codex selection and updates are separate from installing or upgrading this Python package. See [Select and upgrade Codex](codex-runtime.md). Version 0.1.2 includes an optional exact CLI version pin, `agent-info`, and path/version details in `doctor`. Older v0.1.1 profiles must omit `expected_version` until upgraded.

Extract the source archive for configuration examples and the full guide:

~~~bash
tar -xzf codex_chat_worker-0.1.2.tar.gz
cd codex_chat_worker-0.1.2
~~~

Continue with [RingCentral setup](ringcentral.md) from the extracted directory so the examples are available.

## Install from versioned source

~~~bash
git clone --branch v0.1.2 https://github.com/jenniferhuang/codex-chat-worker.git
cd codex-chat-worker
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/chat-worker demo
~~~

Use an editable install only for development. Follow [the reference adapter guide](ringcentral.md) to configure an account. Keep configuration and state outside the checkout. The example uses manual approval with delivery disabled. A draft-only deployment should also set the approval mode to draft.

## Source, installation, configuration, and state

| Location | Purpose | Version control |
| --- | --- | --- |
| Git checkout | Authoritative source, tests, documentation, and synthetic examples | Commit reviewed changes and identify a release by tag and commit |
| ~/.local/share/codex-chat-worker/venv | Installed application code and Python environment | Recreate from the release wheel; do not commit the environment |
| ~/.config/codex-chat-worker/config.toml | Private account identity, selected conversations, and credential references | Keep outside the checkout; never commit real settings |
| Configured state_dir | SQLite messages, drafts, approvals, watches, and delivery state | Private runtime data; never commit |

Installed Python code is expected in the virtual environment. It is a deployment of this project's source, not built-in Codex functionality. The release wheel is the installation artifact.

A Git pull updates the checkout; it does not upgrade an installed wheel or a separately copied script directory. A wheel upgrade updates that installation; it does not update the checkout. There is no automatic synchronization. Do not edit installed copies to make source changes.

A filesystem symlink points two paths at the same files; a web hyperlink does not. A symlink to a source checkout exposes the deployment to every checkout edit and still follows the operating system's access controls on the real target. Already-running Python processes may retain imported code until restarted. Prefer deploying a reviewed release and restarting deliberately.

## Upgrade and supervise a worker

1. Select a released tag and review its notes. Download and verify the wheel, source archive, and checksums.
2. Stop the receiver through its service manager. Preserve its private configuration and state directory.
3. Install the selected wheel with the deployment environment's Python and pip --upgrade.
4. Check the installed package version with the command above. Record the tag and source commit in the operator's deployment record.
5. Run doctor using that environment's chat-worker and the private profile. For existing-session reception, use session-doctor. These checks validate local setup and capabilities without live authentication.
6. Restart the service, inspect its status and stderr, and verify a new incoming message and draft in a dedicated conversation.

An external supervisor such as launchd must invoke the chosen environment's executable with an absolute path and supply private settings and credentials. The package does not install a launch agent, register a Codex desktop session, or migrate another receiver's database.

An existing macOS LaunchAgent can have a native Python Program distinct from
the virtual environment path in ProgramArguments. The
[December 26 deployment](session-input-optimization/compact-reader-report.md)
preserved that established Program and its environment while switching the
virtual environment argument and working directory. A local doctor check
alone did not establish that the restarted service could access its credential
source. Its fresh provider subscription was verified separately.

Use one receiver per state directory and avoid overlapping receivers for the same scope. Before replacing another implementation, verify the required receive transport, mention coverage, draft triggers, review path, and agent-session behavior. Version 0.1.2 includes selected-chat REST polling and isolated agent calls, plus an optional draft-only existing-session receiver with WebSocket reception, REST gap recovery, and direct mentions in visible chats. Follow [existing-session setup](desktop-session.md) to configure its separate inbox and session binding. Keep approval mode set to draft and delivery disabled for that receiver.

Downgrades and database migrations are not guaranteed by this preview.

## How releases are published

The prerelease workflow runs tests, scans tracked files, builds both distributions, smoke-tests the installed wheel, and publishes artifacts and checksums. A tag must match the package version and have corresponding notes under docs/releases/. Releases are marked prereleases. No PyPI token or messaging credential is needed by CI.

Version 0.1.2 retains earlier release artifacts for rollback. Upgrade an existing-session receiver through its supervisor while preserving its private state directory and configuration. A new package alone does not change its session binding or receive scope.

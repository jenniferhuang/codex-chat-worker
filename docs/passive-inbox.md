# Passive inbox and Chat Inbox plugin

Version 0.1.4 separates automatic reception from explicitly requested AI work.
The receiver makes no model calls, starts no agent, resumes no conversation,
and asks for no feedback. It never sends, reacts, edits, or acknowledges on
RingCentral. Provider reads remain subject to the work window.

## What appears in Codex

Open the local browser panel alongside the current conversation. It refreshes
every five seconds without a model turn and shows chat names, senders, original
text, timestamps, message IDs, event IDs, and clickable rcapp deep links.
Missing names use explicit ID fallbacks. Metadata failures remain visible.
The current desktop integration has no verified passive transcript append path.
This release uses the browser panel.

The panel displays 50 receipts per page with older pages and a current-page
filter. Source text has a 12,000-character limit and a visible truncation notice.
It loads no external links or media automatically. Click a link only when you
choose to visit it.

## Configure reception

Copy the [synthetic inbox profile](../examples/ringcentral/inbox.example.toml)
to a private location. Supply account identity, selected chats, and credential
references there. Preserve the existing state directory during an upgrade.
For an existing bounded deployment, add the following in its session section
and retain all other settings.

~~~toml
[session]
isolated_drafts = true
inbox_only = true
work_hours_only = true
display_timezone = "Asia/Shanghai"
delivery_interval_seconds = 600
~~~

The bounded profile flag retains established schedule and provider-write guards.
No model key is required. Install the session extra and run

~~~bash
chat-worker --config /path/to/private-profile.toml session-doctor
chat-worker --config /path/to/private-profile.toml session-panel
~~~

Reception and metadata resolution run Monday through Friday, 09:00 inclusive
to 17:00 exclusive, Asia/Shanghai. Stored receipts are readable at any time.
The first batch for a chat appears immediately during work hours. Later batches
contain at most 100 messages and wait until 600 seconds after that chat's last
presentation. Duplicate notifications do not reset deadlines. Distinct messages
with repeated text continue after the interval. Deadlines persist across
restarts and are independent between chats.

Previously accepted receipts stay visible without being executed again.
Execution states, terminal failures, retries, model accounting, reservations,
and accounting latches stay unchanged. Existing request and token ceilings
remain configured. Passive handling reserves zero model requests and tokens.
Review pending work before deliberately switching to an automatic profile.

## Install the native Codex plugin

Use a compatible Codex CLI with plugin marketplace support. Extract the release
source archive or Chat Inbox plugin archive. From its top-level directory run

~~~bash
codex plugin marketplace add . --json
codex plugin add chat-inbox@codex-chat-worker --json
~~~

The marketplace manifest is at .agents/plugins/marketplace.json. The plugin
contains only a skill and local read launcher. It has no MCP server, model, or
arrival hook. Implicit invocation is disabled. An open desktop session may need
its next turn or reload to discover the newly installed skill.

The launcher reads the private deployment record at
~/.local/share/codex-chat-worker/deployment.json. Operators supply absolute
runtime, config_path, and state_dir fields. Runtime must be an owner-controlled
release under that directory's releases subdirectory. Configuration and state
stay outside the plugin. The receiver writes a private inbox-panel.json under
state_dir. Its loopback URL fragment is an access capability. Never share it
externally.

Ask Codex to open Chat Inbox to display the panel. Ask explicitly to analyze,
write code, or draft from a message when AI is needed. The skill reads at most
20 local receipts per request and never writes to RingCentral. Manual Codex
turns use the normal chat budget. The worker's token ceiling does not limit
unrelated or explicitly requested Codex turns.

Without the plugin, a trusted operator can open the private panel address in
Codex's browser panel. Explicit local reads require no provider access

~~~bash
chat-worker --config /path/to/private-profile.toml session-local-read --limit 20
~~~

## Supervision and rollback

Run one supervised session-panel process per state directory. It runs the local
panel and scheduled receiver. A restart chooses a new port and token, so reopen
the panel after restarting. Back up private configuration and the database
before upgrading. Additional passive tables do not reinterpret old execution
records. Retain the previous runtime for rollback and review pending events
before re-enabling automatic work.

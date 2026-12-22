# Project instructions

- Keep the architecture and protocol documents consistent with implemented behavior. Clearly identify planned adapters.
- Never commit real credentials, access tokens, private messages, runtime databases, local configuration, agent auth files, or captured API responses. Use synthetic fixtures.
- Native agents produce drafts. Only the worker's approval and outbox path may publish a reply.
- Keep remote chat content out of executable command arguments, configuration, hooks, and approval decisions.
- Preserve manual approval as the default. Automatic approval requires explicit conversation and sender scopes.
- Treat uncertain sends as requiring reconciliation. Do not silently retry them.
- Verify changes with `python3 -m unittest discover -s tests -v` and `python3 tools/check_repository.py`.
- User-requested HTML belongs under `docs/`, with supporting assets and sources beside it.

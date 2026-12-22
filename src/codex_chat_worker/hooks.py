"""At-least-once metadata hooks; command output has no review authority."""

import subprocess

from .models import WorkerError, canonical, fingerprint
from .security import minimal_environment


def deliver_hooks(config, store):
    if not config.hook_command:
        return
    # A changed consumer gets an independent cursor and must deduplicate events.
    key = "hook:" + fingerprint(list(config.hook_command))
    cursor = int(store.meta(key, "0"))
    for event in store.events(cursor, limit=100):
        try:
            result = subprocess.run(list(config.hook_command), input=canonical(event).encode(),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    env=minimal_environment(), timeout=config.hook_timeout, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise WorkerError("hook_execution_failed") from None
        if result.returncode:
            raise WorkerError("hook_execution_failed")
        with store.db:
            store.set_meta(key, event["sequence"])

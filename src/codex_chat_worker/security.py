"""Content minimization, process environment, and receiver locking."""

from contextlib import contextmanager
from dataclasses import replace
import os
from pathlib import Path
import re

from .models import WorkerError


TOKEN_PATTERNS = (
    r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----[\s\S]*?(?:-----END (?:[A-Z]+ )?PRIVATE KEY-----|$)",
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b",
    r"\bsk-[A-Za-z0-9_-]{20,}\b",
    r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b",
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b",
    r"\bAKIA[A-Z0-9]{16}\b",
    r"(?i)\b(?:client_secret|access_token|refresh_token|password)\s*[:=]\s*[^\s,;]{4,}",
)


class SecretGuard:
    def __init__(self, values=()):
        self.values = {v for v in values if v}
        self.patterns = [re.compile(p) for p in TOKEN_PATTERNS]

    def add(self, value):
        if value:
            self.values.add(value)

    def redact(self, text):
        for value in sorted(self.values, key=len, reverse=True):
            text = text.replace(value, "[REDACTED]")
        for pattern in self.patterns:
            text = pattern.sub("[REDACTED]", text)
        return text

    def safe_message(self, message):
        return replace(message, text=self.redact(message.text), original_fingerprint=message.digest)

    def check_output(self, text):
        if self.redact(text) != text:
            raise WorkerError("sensitive_output_blocked")


def minimal_environment(codex=False):
    names = ("PATH", "HOME", "USER", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT")
    env = {name: os.environ[name] for name in names if name in os.environ}
    if codex and os.environ.get("CODEX_HOME"):
        env["CODEX_HOME"] = os.environ["CODEX_HOME"]
    return env


@contextmanager
def process_lock(state_dir: Path):
    try:
        import fcntl
    except ImportError:
        raise WorkerError("process_lock_requires_posix") from None
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = state_dir / "worker.lock"
    with path.open("a") as handle:
        path.chmod(0o600)
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise WorkerError("worker_already_running") from None
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

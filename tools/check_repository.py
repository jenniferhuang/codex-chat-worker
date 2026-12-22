#!/usr/bin/env python3
"""Check tracked publishable text for obvious secrets, artifacts, and broken links."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
PATTERNS = {
    "private-key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "github-token": re.compile(r"(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"),
    "jwt-token": re.compile(r"eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}"),
    "cloud-access-key": re.compile(r"(?:AKIA|ASIA)[A-Z0-9]{16}"),
    "api-key": re.compile(r"sk-(?:proj-)?[A-Za-z0-9_-]{24,}"),
    "slack-token": re.compile(r"xox[baprs]-[A-Za-z0-9-]{20,}"),
    "personal-workspace-path": re.compile(r"/(?:Users|home)/[A-Za-z0-9_.-]+/(?:Documents|\.codex|\.config)/"),
}
ASSIGNMENT = re.compile(
    r'''(?im)^\s*[\w.-]*(?:client_secret|password|api_key|access_token|jwt_token)[\w.-]*\s*[:=]\s*["']?([A-Za-z0-9_+/.=-]{16,})'''
)
BAD_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".pem", ".key", ".log")


def files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "-z"], cwd=ROOT, capture_output=True, check=False
    )
    if result.returncode == 0 and result.stdout:
        return [ROOT / p.decode() for p in result.stdout.split(b"\0") if p]
    return [p for p in ROOT.rglob("*") if p.is_file() and not any(
        part in {".git", ".venv", "__pycache__"} or part.endswith(".egg-info")
        for part in p.relative_to(ROOT).parts
    )]


def check(paths: list[Path]) -> list[str]:
    errors = []
    for path in paths:
        name = path.relative_to(ROOT).as_posix()
        if path.is_symlink():
            errors.append(f"{name}: symlinks are not publishable")
            continue
        if (path.suffix.lower() in BAD_SUFFIXES or path.name in {"auth.json", "config.toml"}
                or (path.name.startswith(".env") and path.name != ".env.example")):
            errors.append(f"{name}: runtime/credential artifact")
        try:
            content = path.read_text(encoding="utf-8")
        except (UnicodeError, OSError):
            errors.append(f"{name}: unexpected binary or unreadable artifact")
            continue
        for kind, pattern in PATTERNS.items():
            if pattern.search(content):
                errors.append(f"{name}: possible {kind}")
        if ASSIGNMENT.search(content):
            errors.append(f"{name}: possible embedded credential assignment")
        if path.suffix == ".md":
            for target in re.findall(r"(?<!!)\[[^\]]+\]\(([^)]+)\)", content):
                target = target.split(" \"", 1)[0].strip("<>")
                parsed = urlsplit(target)
                if parsed.scheme or parsed.netloc or not parsed.path:
                    continue
                resolved = (path.parent / unquote(parsed.path)).resolve()
                if not resolved.is_relative_to(ROOT) or not resolved.exists():
                    errors.append(f"{name}: broken/escaping local link: {target}")
    return errors


if __name__ == "__main__":
    paths = files()
    errors = check(paths)
    for error in errors:
        print(error, file=sys.stderr)
    print(f"Checked {len(paths)} files; {len(errors)} findings. Values are never printed.")
    raise SystemExit(bool(errors))

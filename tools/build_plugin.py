#!/usr/bin/env python3
"""Build the skills-only local marketplace without private runtime data."""

from pathlib import Path
import tomllib
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]


def build(destination=None):
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    destination = Path(destination or ROOT / "dist")
    destination.mkdir(parents=True, exist_ok=True)
    output = destination / f"chat-inbox-{version}.zip"
    paths = [ROOT / ".agents/plugins/marketplace.json"]
    paths += sorted(path for path in (ROOT / "plugins/chat-inbox").rglob("*")
                    if path.is_file() and path.suffix in {".json", ".md", ".yaml", ".py"})
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for path in paths:
            archive.write(path, path.relative_to(ROOT).as_posix())
        archive.writestr("README.md", f"""# Chat Inbox {version}

Extract to a stable local directory. From that directory run

    codex plugin marketplace add . --json
    codex plugin add chat-inbox@codex-chat-worker --json

The receiver must be installed and configured separately. This plugin has no
background hooks or implicit skill invocation. It reads local messages only
after an explicit request. The passive receiver calls no model or agent.
The inbox opens alongside the Codex conversation. Transcript append is not
implemented. Explicit AI requests use the normal Codex chat budget.
No RingCentral writes are allowed. See the source release's passive inbox guide.
""")
    return output


if __name__ == "__main__":
    print(build())

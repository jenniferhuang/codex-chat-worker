"""Explicit local reads. This launcher never calls a communication service."""

import argparse
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", action="store_true")
    parser.add_argument("--before", type=int)
    args = parser.parse_args()
    home = Path.home()
    root = home / ".local/share/codex-chat-worker"
    try:
        deployment = json.loads((root / "deployment.json").read_text())
        if args.panel:
            panel = json.loads((Path(deployment["state_dir"]) / "inbox-panel.json").read_text())
            url = urlsplit(panel["url"])
            if (url.scheme != "http" or url.hostname != "127.0.0.1" or url.path != "/"
                    or not url.fragment.startswith("token=") or not url.port):
                raise ValueError()
            print(json.dumps({"url": panel["url"], "automatic_ai": False}))
            return 0
        runtime = Path(deployment["runtime"]).resolve()
        python = runtime / "venv/bin/python"
        config = Path(deployment["config_path"])
        if (not Path(deployment["runtime"]).is_absolute()
                or not runtime.is_relative_to((root / "releases").resolve())
                or runtime.stat().st_uid != os.getuid() or not python.is_file() or not config.is_absolute()):
            raise ValueError()
        command = [str(python), "-m", "codex_chat_worker", "--config", str(config),
                   "session-local-read", "--limit", "20"]
        if args.before is not None:
            if args.before < 1:
                raise ValueError()
            command += ["--before", str(args.before)]
        return subprocess.run(command, check=False, timeout=15).returncode
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        print(json.dumps({"error": "local_inbox_not_available"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

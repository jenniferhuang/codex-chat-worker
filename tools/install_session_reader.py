#!/usr/bin/env python3
"""Install an owner-only reader bound to an installed Python and private profile."""

import argparse
import os
from pathlib import Path
import shlex
import tempfile


def launcher(python, config):
    command = shlex.join([str(python), "-I", "-m", "codex_chat_worker", "--config", str(config)])
    return f'''#!/bin/sh
# Trusted local reader. Reinstall this launcher when its installed runtime changes.
[ "$#" -eq 2 ] || exit 2
case "$1" in
    session-read|session-ack|session-batch-read|session-batch-ack) ;;
    *) exit 2 ;;
esac
case "$2" in *[!0-9a-f]*|'') exit 2 ;; esac
exec {command} "$@"
'''


def install(python, config, output, replace=False):
    python, config, output = (Path(value).expanduser().absolute() for value in (python, config, output))
    if not python.is_file() or not os.access(python, os.X_OK) or not config.is_file():
        raise ValueError("installed_python_and_profile_required")
    if output.is_symlink() or (output.exists() and not replace):
        raise ValueError("reader_exists_use_replace_after_backup")
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=output.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(launcher(python, config))
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(0o700)
        os.replace(temporary, output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--replace", action="store_true")
    args = parser.parse_args()
    install(args.python, args.config, args.output, args.replace)
    print("local_reader_installed")


if __name__ == "__main__":
    main()

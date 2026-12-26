#!/usr/bin/env python3
"""Measure synthetic notice text with a stable profile-bound reader."""

import ast
import hashlib
import json
from pathlib import Path
import shlex
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from codex_chat_worker.session import draft_instruction


def main():
    baseline = "27c881a"
    source = subprocess.run(["git", "show", baseline + ":src/codex_chat_worker/session.py"],
                            cwd=ROOT, capture_output=True, text=True, check=True).stdout
    function = next(node for node in ast.parse(source).body
                    if isinstance(node, ast.FunctionDef) and node.name == "draft_instruction")
    text = ast.get_source_segment(source, function)
    namespace = {"shlex": shlex}
    exec(compile(text, "<baseline-notice>", "exec"), namespace)
    command = ("/private/example/releases/0.1.2-000000000000/venv/bin/python", "-m", "codex_chat_worker",
               "--config", "/private/example/config/session.toml")
    reader = ("/private/example/bin/chat-inbox",)
    batch_id = "a" * 32
    before = namespace["draft_instruction"](command, batch_id, batch=True)
    after = draft_instruction(reader, batch_id, batch=True)
    sizes = lambda value: {"characters": len(value), "utf8_bytes": len(value.encode())}
    old, new = sizes(before), sizes(after)
    print(json.dumps({"baseline_commit": baseline, "baseline_function_sha256": hashlib.sha256(text.encode()).hexdigest(),
                      "measurement_scope": "synthetic_notice_characters_and_utf8_bytes_only",
                      "before": {"notice": before, **old}, "after": {"notice": after, **new},
                      "reduction_percent": {key: round(100 * (old[key] - new[key]) / old[key], 2) for key in old},
                      "batch_reference_retained": batch_id in after, "destination_session_id_in_notice": False,
                      "versioned_runtime_and_profile_paths_in_notice": False,
                      "network_requests": 0, "model_calls": 0,
                      "limitations": ["Representative synthetic paths affect absolute sizes",
                                      "No token, cost or latency savings measured",
                                      "Notice remains visible through the installed queue interface"]}, indent=2))


if __name__ == "__main__":
    main()

"""The stable local launcher binds a profile and permits only local inbox commands."""

import json
from pathlib import Path
import runpy
import stat
import subprocess
import tempfile
import unittest

INSTALL = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tools/install_session_reader.py"))["install"]


class SessionReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="example reader ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.python = self.root / "example-python"
        # This fake interpreter prints its received argv. It imports no worker
        # and has no provider connection or live state access.
        self.python.write_text('#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n')
        self.python.chmod(0o700)
        self.profile = self.root / "profile's example.toml"
        self.profile.write_text("# synthetic profile\n")
        self.output = self.root / "bin/chat-inbox"
        INSTALL(self.python, self.profile, self.output)

    def test_exact_profile_and_isolated_installed_python_for_every_allowed_command(self):
        for command in ("session-read", "session-ack", "session-batch-read", "session-batch-ack"):
            result = subprocess.run([str(self.output), command, "a" * 32], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout),
                             ["-I", "-m", "codex_chat_worker", "--config", str(self.profile), command, "a" * 32])
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o700)

    def test_rejects_unrelated_operations_and_malformed_argv_without_invocation(self):
        for args in (("dispatch", "a" * 32), ("session-run", "a" * 32), ("session-batch-ack", "$(touch x)"),
                     ("session-batch-read", ""), ("session-read", "abc", "extra"), ()):
            result = subprocess.run([str(self.output), *args], capture_output=True, text=True)
            self.assertEqual((result.returncode, result.stdout), (2, ""))

    def test_existing_launcher_requires_explicit_replacement(self):
        with self.assertRaisesRegex(ValueError, "reader_exists"):
            INSTALL(self.python, self.profile, self.output)
        INSTALL(self.python, self.profile, self.output, replace=True)
        self.assertTrue(self.output.is_file())

    def test_symlink_destination_is_rejected_even_with_replace(self):
        linked = self.root / "linked"
        linked.symlink_to(self.output)
        original = self.output.read_bytes()
        with self.assertRaisesRegex(ValueError, "reader_exists"):
            INSTALL(self.python, self.profile, linked, replace=True)
        self.assertEqual(self.output.read_bytes(), original)

    def test_missing_runtime_or_profile_cannot_install_a_launcher(self):
        with self.assertRaisesRegex(ValueError, "installed_python_and_profile_required"):
            INSTALL(self.root / "absent", self.profile, self.root / "other")

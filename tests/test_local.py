from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

import support  # noqa: F401
from codex_chat_worker.cli import main
from codex_chat_worker.config import Config, load_config
from codex_chat_worker.hooks import deliver_hooks
from codex_chat_worker.models import WorkerError
from codex_chat_worker.security import SecretGuard
from codex_chat_worker.store import Store


class LocalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_sample_config_is_safe_and_loadable(self):
        cfg = load_config(Path(__file__).resolve().parents[1] / "examples/ringcentral/config.example.toml")
        self.assertEqual(cfg.mode, "manual")
        self.assertFalse(cfg.delivery_enabled)
        self.assertTrue(cfg.state_dir.is_absolute())
        self.assertEqual(cfg.codex_expected_version, "0.180.0")

    def test_agent_version_configuration_and_old_profiles(self):
        config = self.root / "profile.toml"
        config.write_text('[worker]\nconversation_ids=["chat"]\n[agent]\nexecutable="custom-codex"\n')
        self.assertEqual(load_config(config).codex_expected_version, "")
        with config.open("a") as stream:
            stream.write('expected_version="0.180.0"\n')
        cfg = load_config(config)
        self.assertEqual(cfg.codex_executable, "custom-codex")
        self.assertEqual(cfg.codex_expected_version, "0.180.0")
        for invalid in (None, 180, "latest", "0.180.*", "0.180.0; command", "x" * 101):
            with self.subTest(value=invalid), self.assertRaisesRegex(WorkerError, "invalid_agent_expected_version"):
                replace(cfg, codex_expected_version=invalid).validate()

    def test_unsafe_config_scopes_origins_and_types_rejected(self):
        for changes in ({"mode": "auto"}, {"conversation_ids": ("*",)}, {"server": "https://example.invalid"},
                        {"delivery_enabled": "false"}, {"poll_seconds": True}, {"client_secret_env": "literal-value"}):
            with self.subTest(changes=changes):
                with self.assertRaises(WorkerError):
                    replace(Config(conversation_ids=("chat",)), **changes).validate()

    def test_unknown_config_typo_fails(self):
        config = self.root / "local.toml"
        config.write_text('[worker]\nconversation_ids=["chat"]\ndelivery_enable=true\n')
        with self.assertRaisesRegex(WorkerError, "unknown_configuration_key"):
            load_config(config)

    def test_state_binding_rejects_different_account(self):
        store = Store(self.root, {"account": "first"})
        store.close()
        with self.assertRaisesRegex(WorkerError, "state_account_binding_mismatch"):
            Store(self.root, {"account": "second"})

    def test_private_state_permissions(self):
        store = Store(self.root)
        self.addCleanup(store.close)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.root / "worker.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_hook_failure_preserves_cursor_then_retries(self):
        store = Store(self.root)
        self.addCleanup(store.close)
        with store.db:
            store.event("draft.ready", "synthetic-id")
        cfg = replace(Config(), hook_command=("trusted-hook",))
        calls = []

        def fail(argv, **kwargs):
            calls.append(json.loads(kwargs["input"]))
            self.assertNotIn("RC_CLIENT_SECRET", kwargs["env"])
            return types.SimpleNamespace(returncode=1)

        with patch("codex_chat_worker.hooks.subprocess.run", side_effect=fail):
            with self.assertRaisesRegex(WorkerError, "hook_execution_failed"):
                deliver_hooks(cfg, store)
        with patch("codex_chat_worker.hooks.subprocess.run", return_value=types.SimpleNamespace(returncode=0)) as runner:
            deliver_hooks(cfg, store)
            self.assertEqual(json.loads(runner.call_args.kwargs["input"])["sequence"], calls[0]["sequence"])
            self.assertEqual(set(calls[0]), {"sequence", "kind", "entity_id", "status", "timestamp"})
            runner.reset_mock()
            deliver_hooks(cfg, store)
            runner.assert_not_called()

    def test_credential_patterns_redact_and_block_output(self):
        guard = SecretGuard(["demo-credential"])
        values = ["ghp_" + "A" * 36, "sk-" + "B" * 30, "eyJ" + "C" * 20 + "." + "D" * 20 + "." + "E" * 20,
                  "-----BEGIN " + "PRIVATE KEY-----\nsynthetic\n-----END " + "PRIVATE KEY-----", "demo-credential"]
        for value in values:
            self.assertEqual(guard.redact(value), "[REDACTED]")
            with self.assertRaises(WorkerError):
                guard.check_output(value)

    def test_demo_is_offline_and_completes(self):
        output = io.StringIO()
        with patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("network forbidden")), \
             patch("subprocess.Popen", side_effect=AssertionError("subprocess forbidden")), redirect_stdout(output):
            self.assertEqual(main(["demo"]), 0)
        self.assertIn("Before approval: pending | sends: 0", output.getvalue())
        self.assertIn("After approval: sent | sends: 1", output.getvalue())

    def test_doctor_missing_environment_does_not_call_network(self):
        cfg = Path(__file__).resolve().parents[1] / "examples/ringcentral/config.example.toml"
        error = io.StringIO()
        with patch.dict(os.environ, {}, clear=True), redirect_stderr(error), \
             patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("network forbidden")):
            self.assertEqual(main(["--config", str(cfg), "doctor"]), 1)
        self.assertEqual(error.getvalue().strip(), "missing_ringcentral_environment")


if __name__ == "__main__":
    unittest.main()

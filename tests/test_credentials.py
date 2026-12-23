from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
from codex_chat_worker.cli import main
from codex_chat_worker.config import Config, load_config
from codex_chat_worker.credential_source import load_credentials
from codex_chat_worker.models import WorkerError
from codex_chat_worker.ringcentral import RingCentralAdapter
from codex_chat_worker.security import SecretGuard


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "private.json"
        self.cfg = Config(conversation_ids=("chat",), credentials_file=self.source,
                          credentials_jwt_label="example-bot")
        self.data = {"clientId": "synthetic-client", "clientSecret": "synthetic-secret",
                     "jwt": {"example-bot": "synthetic-assertion", "other-bot": "other-assertion"},
                     "server": self.cfg.server}
        self.source.write_text(json.dumps(self.data))
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_exact_label_and_known_secret_redaction_without_copying(self):
        before = self.source.read_bytes()
        guard = SecretGuard()
        credentials = RingCentralAdapter(self.cfg, guard).check_environment()
        self.assertEqual(credentials.jwt, "synthetic-assertion")
        self.assertEqual(guard.redact("synthetic-secret synthetic-assertion"), "[REDACTED] [REDACTED]")
        self.assertNotIn("synthetic-secret", repr(credentials))
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(set(os.environ), set())
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["private.json"])

    def test_environment_overrides_file_and_complete_environment_skips_file(self):
        with patch.dict(os.environ, {"RC_CLIENT_SECRET": "environment-secret"}):
            credentials = load_credentials(self.cfg)
            self.assertEqual(credentials.client_secret, "environment-secret")
            self.assertEqual(credentials.jwt, "synthetic-assertion")
        self.source.unlink()
        with patch.dict(os.environ, {"RC_CLIENT_ID": "env-client", "RC_CLIENT_SECRET": "env-secret", "RC_JWT": "env-assertion"}):
            self.assertEqual(load_credentials(self.cfg).source, "environment")

    def test_missing_label_never_selects_another_identity(self):
        with self.assertRaisesRegex(WorkerError, "^credential_source_unreadable_or_invalid$"):
            load_credentials(replace(self.cfg, credentials_jwt_label="unknown-bot"))

    def test_file_server_must_match_trusted_configuration(self):
        for server in ("https://example.invalid", "https://platform.devtest.ringcentral.com", None):
            with self.subTest(server=server):
                self.source.write_text(json.dumps(dict(self.data, server=server)))
                with self.assertRaisesRegex(WorkerError, "^credential_source_server_mismatch$"):
                    load_credentials(self.cfg)

    def test_invalid_source_errors_never_include_content_or_path(self):
        for content in ("synthetic-secret", "[]", json.dumps(dict(self.data, jwt="synthetic-assertion")), "x" * 1_000_001):
            self.source.write_text(content)
            with self.assertRaisesRegex(WorkerError, "^credential_source_unreadable_or_invalid$"):
                load_credentials(self.cfg)
        self.source.unlink()
        with self.assertRaisesRegex(WorkerError, "^credential_source_unreadable_or_invalid$"):
            load_credentials(self.cfg)

    def test_config_resolves_relative_source_and_requires_label(self):
        config = self.root / "profile.toml"
        config.write_text('[worker]\nconversation_ids=["chat"]\n[ringcentral]\ncredentials_file="private.json"\ncredentials_jwt_label="example-bot"\n')
        self.assertEqual(load_config(config).credentials_file, self.source.resolve())
        for changes in ({"credentials_jwt_label": ""}, {"credentials_file": None}):
            with self.assertRaisesRegex(WorkerError, "invalid_credential_source_reference"):
                replace(self.cfg, **changes).validate()

    def test_doctor_file_profile_is_offline_and_does_not_create_state(self):
        config = self.root / "profile.toml"
        state = self.root / "state"
        config.write_text('[worker]\nconversation_ids=["chat"]\nstate_dir="state"\ndelivery_enabled=false\n[approval]\nmode="draft"\n[ringcentral]\ncredentials_file="private.json"\ncredentials_jwt_label="example-bot"\n')
        output, errors = io.StringIO(), io.StringIO()
        with patch("codex_chat_worker.agents.CodexAgent.check", return_value={"version": "0.180.0"}), \
             patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("network forbidden")), \
             redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(main(["--config", str(config), "doctor"]), 0)
        self.assertEqual(json.loads(output.getvalue())["credential_source"], "private_file_with_environment_overrides")
        self.assertFalse(state.exists())
        self.assertNotIn("synthetic-", output.getvalue() + errors.getvalue())


if __name__ == "__main__":
    unittest.main()

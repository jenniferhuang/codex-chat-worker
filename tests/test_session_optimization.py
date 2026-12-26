"""Synthetic checks for the compact reader and model-free alert routing."""

import contextlib
from dataclasses import replace
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import support  # noqa: F401
from codex_chat_worker.cli import main
from codex_chat_worker.config import Config, load_config
from codex_chat_worker.models import WorkerError
from codex_chat_worker.ringcentral import RingCentralAdapter
from codex_chat_worker.ringcentral_session import RingCentralSessionAdapter
from codex_chat_worker.security import SecretGuard
from codex_chat_worker.session import SessionInbox, draft_instruction, draft_payload, local_instructions
from codex_chat_worker.session_alerts import local_alert
from codex_chat_worker.store import Store


ALERT = (
    "Hi ![:Person](author) **EXAMPLE MR Pipeline Low Passing Rate(NonTestIssue) ReAlert** "
    "[!42](https://git.example.invalid/team/project/-/merge_requests/42)\n"
    "🔔 MR Pipelines PassRate: **0/5 = 0.0%**\n"
    "🦊 Head MR Pipeline (as of an example time) failed: "
    "[#81](https://git.example.invalid/team/project/-/pipelines/81)\n"
    "🔗 [Failed Details on Pallas (MR Health Report Record #123)](https://reports.example.invalid/ci/sla?id=123)\n"
    "👉 Please review the failed jobs, check whether the code or tests need fixing, "
    "or forward the details to SDET for help if needed.\ncc: ![:Person](own)"
)


class SessionOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = Config(own_user_id="own", conversation_ids=("chat",), mode="draft",
                          state_dir=Path(self.temp.name) / "state",
                          session_thread_id="00000000-0000-4000-8000-000000000001",
                          session_person_names={"peer": "Example Sender", "own": "Example Worker"})
        self.store = Store(self.cfg.state_dir)
        self.addCleanup(self.store.close)
        self.command = ("example-python", "-m", "codex_chat_worker", "--config", "example-private.toml")
        self.inbox = SessionInbox(self.cfg, self.store, SecretGuard([]), self.command, clock=lambda: 100)
        self.source = dict(conversation_id="chat", sender_id="peer", message_id="source",
                           created_at=200, thread_id="", text="Example question?")
        self.inbox.accept(self.source)
        self.eid = self.store.db.execute("SELECT id FROM session_inbox").fetchone()[0]

    def invoke(self, command, cfg=None, *extra):
        with patch("codex_chat_worker.cli.load_config", return_value=cfg or self.cfg), \
                contextlib.redirect_stdout(io.StringIO()) as output, \
                contextlib.redirect_stderr(io.StringIO()) as error:
            code = main(["--config", "example-private.toml", command, *extra])
        return code, json.loads(output.getvalue()) if output.getvalue() else None, error.getvalue()

    def api(self, chat, method, path):
        self.assertEqual(method, "GET")
        if path.endswith("/~"):
            return {"id": "own"}
        if path == "/team-messaging/v1/chats/chat":
            return {"id": "chat", "name": "Example Chat", "type": "Direct"}
        self.fail("Unexpected provider request")

    def read(self):
        return self.invoke("session-read", None, self.eid)

    def test_compact_read_uses_rendered_content_once_and_local_ack_command(self):
        def api(chat, method, path):
            return self.api(chat, method, path)
        with patch.object(RingCentralAdapter, "check_environment"), \
                patch.object(RingCentralAdapter, "api", api), \
                patch.object(RingCentralSessionAdapter, "posts_page", return_value=([], "")), \
                patch.object(RingCentralAdapter, "send", side_effect=AssertionError("write forbidden")):
            code, value, _ = self.read()
        self.assertEqual(code, 0)
        self.assertEqual(value["status"], "ready")
        self.assertEqual(value["source"], {"message_id": "source", "sender_name": "Example Sender",
                                           "display_time": "1970/01/01 00:03:20", "text": "Example question?"})
        self.assertNotIn("messages", value)
        self.assertIn("最近 0 条消息 · Example Chat", value["context_markdown"])
        self.assertEqual(value["chat_link_markdown"], "[Example Chat](rcapp://l/messages/chat)")
        self.assertEqual(value["local_ack_command"][-2:], ["session-ack", self.eid])
        self.assertEqual(self.inbox.show(self.eid)["status"], "pending")
        self.assertEqual(self.invoke("session-ack", None, self.eid)[1]["status"], "drafted")

    def test_drafted_read_and_local_metadata_need_neither_credentials_nor_network(self):
        self.inbox.ack(self.eid)
        cfg = replace(self.cfg, credentials_file=Path(self.temp.name) / "absent.md", credentials_jwt_label="Example")
        with patch.object(RingCentralAdapter, "check_environment", side_effect=AssertionError("credentials forbidden")), \
                patch.object(RingCentralAdapter, "api", side_effect=AssertionError("network forbidden")):
            for command in ("session-read", "session-show", "session-ack"):
                code, value, _ = self.invoke(command, cfg, self.eid)
                self.assertEqual(code, 0)
                self.assertEqual(value["status"], "drafted")
                self.assertNotIn("source", value)
            self.assertEqual(self.invoke("session-alerts", cfg)[1], [])

    def test_missing_event_does_not_lookup_credentials_or_remote_data(self):
        with patch.object(RingCentralAdapter, "check_environment", side_effect=AssertionError("credentials forbidden")):
            code, value, error = self.invoke("session-read", None, "absent")
        self.assertEqual((code, value), (1, None))
        self.assertIn("session_event_not_found", error)

    def test_identity_mismatch_prevents_context_read(self):
        with patch.object(RingCentralAdapter, "check_environment"), \
                patch.object(RingCentralSessionAdapter, "identity", return_value="other"), \
                patch.object(RingCentralSessionAdapter, "context", side_effect=AssertionError("context forbidden")):
            code, _, error = self.read()
        self.assertEqual(code, 1)
        self.assertIn("provider_identity_mismatch", error)

    def test_partial_read_preserves_errors_and_projection_keeps_markdown_verbatim(self):
        context = dict(source=dict(message_id="source", sender_name="Example", display_time="example-time", text="text"),
                       display_timezone="UTC", chat_link_markdown="example-link", context_markdown="<details>exact</details>",
                       status="partial_error", warnings=["provider_http_403"], request_errors=[{"http_status": 403}],
                       messages=[{"text": "duplicate"}])
        with patch.object(RingCentralAdapter, "check_environment"), \
                patch.object(RingCentralSessionAdapter, "identity", return_value="own"), \
                patch.object(RingCentralSessionAdapter, "context", return_value=context):
            code, value, _ = self.read()
        self.assertEqual(code, 0)
        self.assertEqual(value["context_status"], "partial_error")
        for field in ("context_markdown", "chat_link_markdown", "warnings", "request_errors"):
            self.assertEqual(value[field], context[field])
        self.assertNotIn("messages", draft_payload(context))

    def test_ack_during_context_read_wins_before_output(self):
        def context(_):
            self.inbox.ack(self.eid)
            return {}
        with patch.object(RingCentralAdapter, "check_environment"), \
                patch.object(RingCentralSessionAdapter, "identity", return_value="own"), \
                patch.object(RingCentralSessionAdapter, "context", side_effect=context):
            self.assertEqual(self.read()[:2], (0, {"event_id": self.eid, "status": "drafted"}))

    def test_notice_contains_one_reader_and_no_external_content(self):
        notice = draft_instruction(self.command, self.eid)
        self.assertEqual(notice.count("example-python"), 1)
        self.assertEqual(notice.count("session-read"), 1)
        self.assertNotIn("session-show", notice)
        self.assertNotIn(self.source["text"], notice)
        self.assertIn("top-level local_instructions only", notice)
        self.assertIn("No service writes or automatic link visits", notice)
        self.assertIn("local_ack_command exactly", local_instructions())
        self.assertIn("send, edit, react or acknowledge on the service", local_instructions())

    def test_bound_reader_shortens_notice_and_preserves_destination_and_batch(self):
        reader = ("/private/example/bin/chat-inbox",)
        self.inbox = SessionInbox(replace(self.cfg, session_reader_command=reader), self.store,
                                  SecretGuard([]), self.command, clock=lambda: 100)
        calls = []
        self.inbox.route_one(lambda argv, **kw: (calls.append(argv) or SimpleNamespace(returncode=0, stderr="")))
        argv = calls[0]
        notice = argv[argv.index("--message") + 1]
        self.assertEqual(argv[argv.index("--thread") + 1], self.cfg.session_thread_id)
        self.assertIn("/private/example/bin/chat-inbox session-batch-read " + self.eid, notice)
        for omitted in (*self.command, self.cfg.session_thread_id, self.source["text"]):
            self.assertNotIn(omitted, notice)
        with patch.object(RingCentralAdapter, "check_environment"), \
                patch.object(RingCentralAdapter, "api", lambda chat, method, path: self.api(chat, method, path)), \
                patch.object(RingCentralSessionAdapter, "posts_page", return_value=([], "")):
            code, value, _ = self.invoke("session-batch-read", self.inbox.cfg, self.eid)
        self.assertEqual(code, 0)
        self.assertEqual(value["local_ack_command"], [*reader, "session-batch-ack", self.eid])
        self.assertEqual(self.invoke("session-batch-ack", self.inbox.cfg, self.eid)[1]["status"], "drafted")

    def test_reader_command_loads_only_from_trusted_local_configuration(self):
        profile = Path(self.temp.name) / "profile.toml"
        profile.write_text('[worker]\nconversation_ids=["chat"]\n[session]\n'
                           'reader_command=["/private/example/bin/chat-inbox"]\n')
        self.assertEqual(load_config(profile).session_reader_command, ("/private/example/bin/chat-inbox",))
        for command in (("relative-command",), ("/bin/example", ""), ("/bin/example", "bad\x00arg"),
                        "/bin/example", ["/bin/example"]):
            with self.subTest(command=command), self.assertRaisesRegex(WorkerError, "invalid_session_reader_command"):
                replace(self.cfg, session_reader_command=command).validate()

    def test_doctor_rejects_unavailable_configured_reader_before_queue_or_credentials(self):
        from codex_chat_worker.session import check_queue
        with patch("subprocess.run", side_effect=AssertionError("queue check forbidden")):
            for path in (Path(self.temp.name) / "missing", Path(self.temp.name)):
                with self.subTest(path=path), self.assertRaisesRegex(WorkerError, "session_reader_unavailable"):
                    check_queue(replace(self.cfg, session_reader_command=(str(path),)))

    def configure_alert(self):
        self.inbox.cfg = replace(self.cfg, session_local_alert_senders={"chat": ["peer"]})
        with self.store.db:
            self.store.db.execute("UPDATE session_inbox SET source=? WHERE id=?",
                                  (json.dumps({**self.source, "text": ALERT}), self.eid))

    def test_alert_route_is_durable_local_only_and_not_requeued_after_restart(self):
        self.configure_alert()
        with patch.object(RingCentralAdapter, "api", side_effect=AssertionError("network forbidden")):
            self.assertTrue(self.inbox.route_one(lambda *args, **kwargs: self.fail("model wake forbidden")))
        self.assertEqual(self.inbox.show(self.eid)["status"], "summarized")
        self.assertEqual(self.inbox.show(self.eid)["attempts"], 0)
        self.assertFalse(self.inbox.route_one())
        reopened = Store(self.cfg.state_dir)
        self.addCleanup(reopened.close)
        inbox = SessionInbox(self.inbox.cfg, reopened, SecretGuard([]), self.command, clock=lambda: 2000)
        self.assertFalse(inbox.route_one())
        alert = inbox.alerts()[0]
        self.assertEqual(alert["event_id"], self.eid)
        self.assertEqual(alert["message_id"], "source")
        self.assertIn("EXAMPLE MR !42", alert["summary"])
        self.assertEqual(len(alert["pending_items"]), 2)
        self.assertEqual(inbox.status()["events"], {"summarized": 1})
        self.assertEqual(inbox.ack(self.eid)["status"], "summarized")
        self.assertEqual(self.invoke("session-read", None, self.eid)[1]["status"], "summarized")
        self.assertEqual(self.invoke("session-inbox")[1], [])
        self.assertEqual(self.invoke("session-alerts")[1][0]["event_id"], self.eid)

    def test_alert_classification_requires_both_scopes_and_known_template(self):
        cfg = replace(self.cfg, session_local_alert_senders={"chat": ["peer"]})
        for change in ({"sender_id": "human"}, {"conversation_id": "other"},
                       {"text": "Pallas needs help"}, {"text": ALERT.replace("0/5", "6/5")},
                       {"text": ALERT.replace("0/5", "0/0")},
                       {"text": ALERT.replace("merge_requests/42", "merge_requests/43")},
                       {"text": ALERT.replace("\n", "\n> ")}, {"text": ALERT + "\nPlease answer me"}):
            with self.subTest(change=change):
                self.assertIsNone(local_alert(cfg, {**self.source, "text": ALERT, **change}))
        self.assertIsNone(local_alert(self.cfg, {**self.source, "text": ALERT}))

    def test_failed_summary_transaction_keeps_event_available_for_retry(self):
        self.configure_alert()
        with patch.object(self.store, "event", side_effect=RuntimeError("example failure")):
            with self.assertRaisesRegex(RuntimeError, "example failure"):
                self.inbox.route_one()
        self.assertEqual(self.inbox.show(self.eid)["status"], "pending")
        self.assertEqual(self.inbox.alerts(), [])
        self.assertTrue(self.inbox.route_one())
        self.assertEqual(len(self.inbox.alerts()), 1)

    def test_alert_default_and_unknown_templates_keep_normal_queue_routing(self):
        for configured, text in ((False, ALERT), (True, "Unknown bot message")):
            self.inbox.cfg = replace(self.cfg, session_local_alert_senders={"chat": ["peer"]} if configured else {})
            with self.store.db:
                self.store.db.execute("DELETE FROM session_batch_members")
                self.store.db.execute("DELETE FROM session_batches")
                self.store.db.execute("DELETE FROM session_chat_delivery")
                self.store.db.execute("UPDATE session_inbox SET source=?,status='pending',attempts=0,next_retry=0",
                                      (json.dumps({**self.source, "text": text}),))
            calls = []
            self.assertTrue(self.inbox.route_one(lambda *args, **kwargs: (calls.append(args) or SimpleNamespace(
                returncode=0, stderr=""))))
            self.assertEqual(len(calls), 1)
            self.assertEqual(self.inbox.alerts(), [])

    def test_already_queued_alert_is_not_diverted_or_lost(self):
        self.configure_alert()
        with self.store.db:
            self.store.db.execute("UPDATE session_inbox SET status='queued',attempts=1")
        calls = []
        self.inbox.route_one(lambda *args, **kwargs: (calls.append(args) or SimpleNamespace(returncode=0, stderr="")))
        self.assertEqual(len(calls), 0)
        self.assertEqual(self.inbox.show(self.eid)["status"], "queued")
        self.assertEqual(self.inbox.alerts(), [])

    def test_alert_limit_and_config_validation(self):
        for value in (0, 101, True):
            with self.assertRaisesRegex(WorkerError, "invalid_alert_limit"):
                self.inbox.alerts(value)
        for value in ([], {"chat": []}, {"chat": "peer"}, {"chat": [["peer"]]},
                      {"chat": [True]}, {"chat": ["peer", "peer"]}, {"bad/id": ["peer"]}):
            with self.subTest(value=value), self.assertRaisesRegex(WorkerError, "invalid_session_alert_scope"):
                replace(self.cfg, session_local_alert_senders=value).validate()
        example = Path(__file__).resolve().parents[1] / "examples/ringcentral/session.example.toml"
        profile = Path(self.temp.name) / "profile.toml"
        profile.write_text(example.read_text().replace(
            "local_alert_senders = {}", 'local_alert_senders = { "example-chat-id" = ["example-bot"] }'))
        self.assertEqual(load_config(profile).session_local_alert_senders, {"example-chat-id": ["example-bot"]})

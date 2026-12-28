"""Synthetic regression coverage for passive receipts and the local panel."""

from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import support  # noqa: F401
from codex_chat_worker.cli import main
from codex_chat_worker.config import Config
from codex_chat_worker.inbox_panel import make_server, running_panel
from codex_chat_worker.isolated_drafts import execute
from codex_chat_worker.models import WorkerError
from codex_chat_worker.passive_inbox import read_inbox
from codex_chat_worker.security import SecretGuard
from codex_chat_worker.session import SessionInbox
from codex_chat_worker.store import Store


class PassiveInboxTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.now = datetime(2026, 12, 28, 10, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        self.cfg = Config(own_user_id="own", conversation_ids=("123", "456"), mode="draft",
                          state_dir=self.root / "state", session_isolated_drafts=True, session_inbox_only=True,
                          session_work_hours_only=True, session_thread_id="00000000-0000-4000-8000-000000000001",
                          session_display_timezone="Asia/Shanghai", agent_timeout=25, context_chars=6000,
                          session_batch_messages=2, session_context_max_pages=1).validate()
        self.store = Store(self.cfg.state_dir)
        self.addCleanup(self.store.close)
        self.guard = SecretGuard()
        self.inbox = self.make_inbox()
        self.adapter = SimpleNamespace(render_receipt=Mock(return_value=dict(
            chat_name="Example & Evaluations SDET", sender_name="Example Sender",
            text="Synthetic <img src=x onerror=alert(1)> message", warnings=[])))

    def make_inbox(self):
        return SessionInbox(self.cfg, self.store, self.guard, ("never-run",), clock=lambda: self.now)

    def add(self, identifier="one", conversation="123", text="Repeated synthetic message"):
        return self.inbox.accept(dict(message_id=identifier, conversation_id=conversation,
                                      sender_id="789", created_at=self.now + .01, text=text, thread_id=""))

    def show(self):
        return read_inbox(self.cfg)

    def test_passive_profile_needs_no_model_key_and_rejects_unsafe_profile(self):
        self.assertIsNone(self.cfg.session_model_key_file)
        for changes in ({"session_isolated_drafts": False}, {"delivery_enabled": True},
                        {"session_work_hours_only": False}, {"session_inbox_only": "true"},
                        {"session_delivery_interval_seconds": 1}):
            with self.assertRaises(WorkerError):
                replace(self.cfg, **changes).validate()

    def test_arrival_and_promotion_never_start_model_queue_or_reservation(self):
        with (patch("subprocess.run", side_effect=AssertionError("subprocess forbidden")),
              patch("codex_chat_worker.isolated_drafts.execute", side_effect=AssertionError("model forbidden")),
              patch.object(self.inbox.batches, "claim", side_effect=AssertionError("reservation forbidden"))):
            self.assertTrue(self.add())
            self.assertEqual(self.show()["items"], [])
            self.assertTrue(self.inbox.route_one(adapter=self.adapter))
        item = self.show()["items"][0]
        self.assertEqual(item["chat_name"], "Example & Evaluations SDET")
        self.assertEqual(item["chat_url"], "rcapp://l/messages/123")
        self.assertEqual(item["sender_name"], "Example Sender")
        self.assertIn("<img", item["text"])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM session_executions").fetchone()[0], 0)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM session_batches").fetchone()[0], 0)
        self.assertFalse(self.show()["automatic_ai"])

    def test_direct_execution_and_batch_claim_are_blocked(self):
        self.assertIsNone(self.inbox.batches.claim())
        with self.assertRaisesRegex(WorkerError, "automatic_ai_disabled"):
            execute(self.cfg, {}, self.guard)

    def test_duplicate_notifications_do_not_extend_cooldown_and_repeated_text_continues(self):
        self.add(); self.inbox.route_one()
        self.now += 60
        self.assertFalse(self.add())
        self.assertTrue(self.add("two"))
        self.assertFalse(self.inbox.route_one())
        self.assertEqual(self.show()["waiting_for_interval"], 1)
        self.now += 539
        self.assertTrue(self.add("three"))
        self.assertFalse(self.inbox.route_one())
        self.now += 1
        self.assertTrue(self.inbox.route_one())
        self.assertEqual([i["message_id"] for i in self.show()["items"]], ["three", "two", "one"])
        self.assertEqual(self.show()["waiting_for_interval"], 0)

    def test_restart_and_other_chat_preserve_independent_deadlines(self):
        self.add(); self.inbox.route_one()
        self.now += 100
        self.add("two"); self.add("other", "456")
        self.inbox = self.make_inbox()
        self.assertTrue(self.inbox.route_one())
        self.assertFalse(self.inbox.route_one())
        self.now += 500
        self.assertTrue(self.inbox.route_one())
        self.assertEqual(len(self.show()["items"]), 3)

    def test_outside_hours_stop_and_weekend_do_not_publish_or_resolve_names(self):
        self.add()
        self.assertFalse(self.inbox.route_one(adapter=self.adapter, stop=lambda: True))
        for day, hour in ((28, 8), (28, 17), (26, 10), (27, 10)):
            self.now = datetime(2026, 12, day, hour, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
            self.assertFalse(self.inbox.route_one(adapter=self.adapter))
        self.adapter.render_receipt.assert_not_called()

    def test_baseline_migration_keeps_existing_receipts_and_execution_state(self):
        self.add()
        self.store.db.execute("DELETE FROM meta WHERE key='session.passive_baseline_rowid'")
        self.store.db.execute("UPDATE session_inbox SET status='failed',queue_status='terminal_failure'")
        self.store.set_meta("session_budget_blocked", "existing_accounting_latch")
        self.store.db.commit()
        self.inbox = self.make_inbox()
        self.assertEqual(len(self.show()["items"]), 1)
        self.assertFalse(self.inbox.route_one())
        self.assertEqual(self.store.meta("session_budget_blocked"), "existing_accounting_latch")
        self.assertEqual(self.store.db.execute("SELECT queue_status FROM session_inbox").fetchone()[0], "terminal_failure")

    def test_budget_exhaustion_and_latch_do_not_block_passive_receipts(self):
        self.store.set_meta("session_budget_blocked", "existing_accounting_latch")
        self.store.db.commit()
        self.add(); self.assertTrue(self.inbox.route_one())
        self.assertEqual(len(self.show()["items"]), 1)
        self.assertEqual(self.store.meta("session_budget_blocked"), "existing_accounting_latch")

    def test_passive_startup_preserves_pending_batches_and_reserved_executions(self):
        for index in range(3):
            self.add(str(index))
        db = self.store.db
        events = [row[0] for row in db.execute("SELECT id FROM session_inbox ORDER BY rowid")]
        with db:
            db.execute("INSERT INTO session_batches(id,conversation,status,created_at) VALUES (?,?,?,?)",
                       ("old-pending", "123", "pending", self.now))
            db.executemany("INSERT INTO session_batch_members VALUES (?,?,?)",
                           [("old-pending", event, index) for index, event in enumerate(events)])
            db.execute("INSERT INTO session_executions(batch_id,local_day,created_at,reserved_tokens) VALUES (?,?,?,?)",
                       ("old-reserved", "2026-12-28", self.now, 4864))
        def snapshot():
            return {table: [tuple(row) for row in db.execute("SELECT * FROM " + table + " ORDER BY rowid")]
                    for table in ("session_inbox", "session_batches", "session_batch_members", "session_executions")}
        before = snapshot()
        self.inbox = self.make_inbox()
        self.assertEqual(self.inbox.batches.recover_interrupted(), 0)
        self.assertEqual(snapshot(), before)
        self.assertIsNone(self.store.meta("session_budget_blocked"))

    def test_local_reads_are_read_only_bounded_and_paginated(self):
        for index in range(4):
            self.add(str(index))
        self.inbox.route_one()
        changed = self.store.db.total_changes
        first = read_inbox(self.cfg, limit=2)
        second = read_inbox(self.cfg, limit=2, before=first["next_before"])
        self.assertEqual({i["message_id"] for i in first["items"] + second["items"]}, {"0", "1", "2", "3"})
        self.assertEqual(self.store.db.total_changes, changed)
        for kwargs in ({"limit": 101}, {"limit": True}, {"before": "1 OR 1=1"}, {"before": -1}):
            with self.assertRaises(WorkerError):
                read_inbox(self.cfg, **kwargs)

    def test_local_cli_reads_without_constructing_provider_or_agent(self):
        self.add(); self.inbox.route_one()
        with (patch("codex_chat_worker.cli.load_config", return_value=self.cfg),
              patch("codex_chat_worker.cli.RingCentralAdapter", side_effect=AssertionError("provider forbidden")),
              patch("codex_chat_worker.cli.CodexAgent", side_effect=AssertionError("agent forbidden")),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(main(["--config", "synthetic.toml", "session-local-read"]), 0)
        self.assertEqual(len(json.loads(output.getvalue())["items"]), 1)

    def test_model_and_write_cli_paths_are_rejected(self):
        from contextlib import redirect_stderr
        for command in (["run", "--once"], ["agent-info"], ["dispatch"], ["bootstrap"],
                        ["session-context", "event"], ["session-ack", "event"]):
            with (patch("codex_chat_worker.cli.load_config", return_value=self.cfg),
                  patch("codex_chat_worker.cli.CodexAgent", side_effect=AssertionError("agent forbidden")),
                  redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO())):
                self.assertEqual(main(["--config", "synthetic.toml", *command]), 1)

    def test_panel_auth_host_origin_and_no_write_routes(self):
        self.add(); self.inbox.route_one(adapter=self.adapter)
        with running_panel(self.cfg) as url:
            base, fragment = url.split("#token=")
            path = self.cfg.state_dir / "inbox-panel.json"
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text())["url"], url)
            with urlopen(base, timeout=3) as response:
                html = response.read().decode()
                self.assertNotIn(fragment, html)
                self.assertNotIn("Synthetic <img", html)
                self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
                self.assertIn("textContent", html)
                self.assertNotIn("innerHTML", html)
                self.assertNotIn("__NONCE__", html)
            auth = {"Authorization": "Bearer " + fragment}
            with urlopen(Request(base + "api/inbox", headers=auth), timeout=3) as response:
                self.assertEqual(len(json.load(response)["items"]), 1)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertIsNone(response.headers.get("Access-Control-Allow-Origin"))
            for headers, method, target, code in (
                    ({}, "GET", "api/inbox", 401),
                    ({**auth, "Origin": "https://example.invalid"}, "GET", "api/inbox", 403),
                    ({**auth, "Host": "example.invalid"}, "GET", "api/inbox", 403),
                    (auth, "POST", "api/inbox", 405),
                    (auth, "GET", "api/inbox?limit=200", 400),
                    (auth, "GET", "api/inbox?limit=1&limit=2", 400),
                    (auth, "GET", "api/draft", 404)):
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(base + target, headers=headers, method=method), timeout=3)
                self.assertEqual(error.exception.code, code)
                error.exception.close()
        self.assertFalse(path.exists())

    def test_panel_discovery_failure_closes_unstarted_server(self):
        server, url = make_server(self.cfg)
        with (patch("codex_chat_worker.inbox_panel.make_server", return_value=(server, url)),
              patch("codex_chat_worker.inbox_panel.tempfile.NamedTemporaryFile", side_effect=OSError()),
              patch.object(server, "shutdown") as shutdown):
            with self.assertRaises(OSError), running_panel(self.cfg):
                self.fail("discovery failure must stop startup")
            shutdown.assert_not_called()
        self.assertEqual(server.fileno(), -1)

    def test_long_source_has_explicit_truncation_flag(self):
        self.add(text="x" * 13000); self.inbox.route_one()
        item = self.show()["items"][0]
        self.assertTrue(item["text_truncated"])
        self.assertEqual(len(item["text"]), 12000)

    def test_panel_refuses_an_automatic_or_delivery_profile(self):
        for cfg in (replace(self.cfg, session_inbox_only=False), replace(self.cfg, delivery_enabled=True)):
            with self.assertRaisesRegex(WorkerError, "panel_requires_inbox_only"):
                make_server(cfg)


if __name__ == "__main__":
    unittest.main()

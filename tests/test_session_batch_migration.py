"""Offline regressions for legacy batch migration and concurrent initialization."""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from zoneinfo import ZoneInfo

import support  # noqa: F401
from codex_chat_worker import session_budget as budget
from codex_chat_worker.config import Config
from codex_chat_worker.security import SecretGuard
from codex_chat_worker.session import SessionInbox
from codex_chat_worker.session_batches import SessionBatches
from codex_chat_worker.store import Store


class SessionBatchMigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.isolated = Config(
            own_user_id="own", conversation_ids=("chat", "other"), mode="draft",
            state_dir=root / "state", session_thread_id="00000000-0000-4000-8000-000000000001",
            session_isolated_drafts=True, session_work_hours_only=True, session_batch_messages=2,
            session_display_timezone="Asia/Shanghai", agent_timeout=25, context_chars=6000,
            session_delivery_interval_seconds=600, session_context_max_pages=1,
            session_context_messages=4, session_context_older_messages=2,
            session_model_key_file=root / "unused-synthetic-model-credentials",
        ).validate()
        self.legacy = replace(self.isolated, session_isolated_drafts=False, session_batch_messages=10)
        self.now = datetime(2026, 12, 21, 10, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        self.reopen(self.legacy)

    def reopen(self, cfg):
        if hasattr(self, "store"):
            self.store.close()
        self.store = Store(cfg.state_dir)
        self.addCleanup(self.store.close)
        self.db = self.store.db
        self.inbox = SessionInbox(cfg, self.store, SecretGuard([]),
                                  ("synthetic-reader",), clock=lambda: self.now)

    def add(self, source_id, conversation="chat"):
        post = dict(conversation_id=conversation, message_id=source_id, sender_id="peer",
                    created_at=self.now + 0.01, text="Synthetic source " + source_id, thread_id="")
        self.assertTrue(self.inbox.accept(post))
        return self.db.execute("SELECT id FROM session_inbox WHERE conversation=? AND source_id=?",
                               (conversation, source_id)).fetchone()[0]

    def pending(self, count=3):
        ids = [self.add(str(index)) for index in range(count)]
        batch = self.inbox.batches.claim()
        self.inbox.batches.finish(batch, "pending", "failed", "failed")
        return ids

    def rows(self, table):
        return [dict(row) for row in self.db.execute("SELECT * FROM " + table + " ORDER BY rowid")]

    def assert_no_budget(self):
        self.assertEqual(self.rows("session_executions"), [])
        self.assertIsNone(self.store.meta("session_budget_clock"))
        self.assertEqual(budget.blocked(self.db), "")

    def finish(self, batch):
        self.assertTrue(self.inbox.batches.finish_isolated(batch["id"], dict(
            input_tokens=12, output_tokens=7,
            items=[dict(event_id=event["id"], draft="Synthetic local draft")
                   for event in self.inbox.batches.events(batch["id"])])))

    def legacy_index(self):
        with self.db:
            self.db.execute("DROP INDEX session_batch_active_v2")
            self.db.execute("CREATE UNIQUE INDEX session_batch_active ON session_batches(conversation) "
                            "WHERE status!='drafted'")

    def test_restart_releases_oversized_pending_without_data_loss_or_reservation(self):
        self.pending()
        original = self.rows("session_inbox")
        self.reopen(self.isolated)
        self.assertEqual(self.rows("session_inbox"), original)
        self.assertEqual(self.rows("session_batches"), [])
        self.assertEqual(self.rows("session_batch_members"), [])
        self.assert_no_budget()
        for event in original:
            self.assertFalse(self.inbox.accept(self.inbox.show(event["id"])["source"]))
        self.assertIsNone(self.inbox.batches.claim())
        self.assert_no_budget()

    def test_every_migrated_event_finishes_in_bounded_batches_with_cooldown(self):
        ids = self.pending(5)
        sources = [row["source"] for row in self.rows("session_inbox")]
        self.now += 60
        self.reopen(self.isolated)
        self.assert_no_budget()
        claimed = []
        sizes = []
        for _ in range(3):
            batch = self.inbox.batches.claim()
            members = self.inbox.batches.events(batch["id"])
            claimed.extend(event["id"] for event in members)
            sizes.append(len(members))
            self.finish(batch)
            self.assertIsNone(self.inbox.batches.claim())
            self.now += 600
        self.assertEqual(claimed, ids)
        self.assertEqual(sizes, [2, 2, 1])
        events = self.rows("session_inbox")
        self.assertEqual([event["source"] for event in events], sources)
        self.assertTrue(all(event["status"] == "drafted" and event["attempts"] == 2 for event in events))
        self.assertEqual(budget.totals(self.db, self.now)["reserved_tokens_today"], 3 * 4864)
        self.assertIsNone(self.inbox.batches.claim())

    def test_migration_keeps_later_batch_and_member_retry_deadlines(self):
        ids = self.pending()
        with self.db:
            self.db.execute("UPDATE session_batches SET next_retry=?", (self.now + 120,))
            self.db.execute("UPDATE session_inbox SET next_retry=? WHERE id=?", (self.now + 180, ids[0]))
        original = self.rows("session_inbox")
        self.reopen(self.isolated)
        for before, after in zip(original, self.rows("session_inbox")):
            self.assertEqual(after, {**before, "next_retry": max(before["next_retry"], self.now + 120)})
        self.now += 119
        self.assertIsNone(self.inbox.batches.claim())
        self.assert_no_budget()
        self.now += 1
        batch = self.inbox.batches.claim()
        self.assertEqual([event["id"] for event in self.inbox.batches.events(batch["id"])], ids[1:])
        self.assertEqual(self.inbox.show(ids[0])["status"], "pending")

    def test_completed_and_summarized_members_are_preserved_and_not_replayed(self):
        ids = self.pending(4)
        with self.db:
            self.db.execute("UPDATE session_inbox SET status='drafted',drafted_at=? WHERE id=?", (self.now, ids[0]))
            self.db.execute("UPDATE session_inbox SET status='summarized' WHERE id=?", (ids[1],))
        original = self.rows("session_inbox")[:2]
        self.now += 60
        self.reopen(self.isolated)
        self.assertEqual(self.rows("session_inbox")[:2], original)
        batch = self.inbox.batches.claim()
        self.assertEqual([event["id"] for event in self.inbox.batches.events(batch["id"])], ids[2:])
        self.finish(batch)
        self.now += 600
        self.assertIsNone(self.inbox.batches.claim())
        self.assertEqual(self.rows("session_inbox")[:2], original)

    def test_legacy_profile_keeps_original_pending_membership(self):
        ids = self.pending()
        original = self.rows("session_batches"), self.rows("session_batch_members")
        self.reopen(replace(self.legacy, session_batch_messages=2))
        self.assertEqual((self.rows("session_batches"), self.rows("session_batch_members")), original)
        self.now += 60
        batch = self.inbox.batches.claim()
        self.assertEqual([event["id"] for event in self.inbox.batches.events(batch["id"])], ids)
        self.assert_no_budget()

    def test_tightened_isolated_limit_rebuilds_only_unreserved_pending_work(self):
        self.reopen(replace(self.isolated, session_requests_per_hour=1))
        with self.db:
            self.assertTrue(budget.reserve(self.db, self.inbox.cfg, "prior", self.now))
            self.assertTrue(budget.finish(self.db, self.inbox.cfg, "prior", dict(input_tokens=1, output_tokens=1)))
        ids = [self.add("first"), self.add("second")]
        self.assertIsNone(self.inbox.batches.claim())
        self.assertEqual(len(self.rows("session_batch_members")), 2)
        original = self.rows("session_executions")
        self.reopen(replace(self.isolated, session_batch_messages=1, session_requests_per_hour=1))
        self.assertEqual(self.rows("session_executions"), original)
        self.assertEqual(self.rows("session_batch_members"), [])
        self.now += 3600
        batch = self.inbox.batches.claim()
        self.assertEqual([event["id"] for event in self.inbox.batches.events(batch["id"])], ids[:1])
        self.assertEqual(self.inbox.show(ids[1])["attempts"], 0)
        self.assertEqual(len(self.rows("session_executions")), 2)

    def test_queued_uncertain_and_dispatching_batches_remain_unchanged(self):
        self.pending()
        self.add("waiting")
        self.now += 600
        for status in ("queued", "uncertain", "dispatching"):
            with self.subTest(status=status):
                with self.db:
                    self.db.execute("UPDATE session_batches SET status=?", (status,))
                    self.db.execute("UPDATE session_inbox SET status=? WHERE source_id!='waiting'",
                                    ("uncertain" if status == "dispatching" else status,))
                original = [self.rows(table) for table in ("session_inbox", "session_batches", "session_batch_members")]
                self.reopen(self.isolated)
                self.assertIsNone(self.inbox.batches.claim())
                self.assertEqual([self.rows(table) for table in
                                  ("session_inbox", "session_batches", "session_batch_members")], original)
                self.assert_no_budget()

    def test_oversized_pending_with_unresolved_or_failed_member_never_reserves(self):
        ids = self.pending()
        self.now += 600
        for status in ("queued", "uncertain", "failed"):
            with self.subTest(status=status):
                with self.db:
                    self.db.execute("UPDATE session_inbox SET status=? WHERE id=?", (status, ids[0]))
                original = [self.rows(table) for table in ("session_inbox", "session_batches", "session_batch_members")]
                self.reopen(self.isolated)
                self.assertIsNone(self.inbox.batches.claim())
                self.assertEqual([self.rows(table) for table in
                                  ("session_inbox", "session_batches", "session_batch_members")], original)
                self.assert_no_budget()

    def test_unbatched_legacy_blockers_hold_pending_work_until_ack_and_cooldown(self):
        for status, size in (("queued", 3), ("uncertain", 2)):
            with self.subTest(status=status):
                state = self.isolated.state_dir.parent / status
                self.reopen(replace(self.legacy, state_dir=state))
                ids = self.pending(size)
                blocker = self.add("unbatched-blocker")
                with self.db:
                    self.db.execute("UPDATE session_inbox SET status=? WHERE id=?", (status, blocker))
                original = self.rows("session_batches"), self.rows("session_batch_members")
                self.now += 600
                self.reopen(replace(self.isolated, state_dir=state))
                self.assertIsNone(self.inbox.batches.claim())
                self.assertEqual((self.rows("session_batches"), self.rows("session_batch_members")), original)
                self.assert_no_budget()
                other = self.add("other-chat", "other")
                other_batch = self.inbox.batches.claim()
                self.assertEqual(other_batch["id"], other)
                self.finish(other_batch)
                self.inbox.ack(blocker)
                self.now += 599
                self.assertIsNone(self.inbox.batches.claim())
                self.now += 1
                batch = self.inbox.batches.claim()
                self.assertEqual([event["id"] for event in self.inbox.batches.events(batch["id"])], ids[:2])

    def test_existing_execution_prevents_release_and_replay(self):
        ids = self.pending()
        with self.db:
            self.assertTrue(budget.reserve(self.db, self.isolated, ids[0], self.now))
        self.now += 600
        for status in ("reserved", "failed", "drafted"):
            with self.subTest(status=status):
                with self.db:
                    self.db.execute("UPDATE session_executions SET status=?", (status,))
                original = [self.rows(table) for table in
                            ("session_inbox", "session_batches", "session_batch_members", "session_executions")]
                self.reopen(self.isolated)
                self.assertIsNone(self.inbox.batches.claim())
                self.assertEqual([self.rows(table) for table in
                                  ("session_inbox", "session_batches", "session_batch_members", "session_executions")],
                                 original)

    def test_reconciled_oversized_batch_is_rebuilt_on_claim_without_restart(self):
        ids = [self.add(str(index)) for index in range(3)]
        self.inbox.batches.claim()
        self.reopen(self.isolated)
        self.assertIsNone(self.inbox.batches.claim())
        self.inbox.batches.reconcile(ids[0], False)
        self.now += 60
        batch = self.inbox.batches.claim()
        self.assertEqual([event["id"] for event in self.inbox.batches.events(batch["id"])], ids[:2])
        self.assertEqual(self.inbox.show(ids[2])["status"], "pending")
        self.assertEqual(len(self.rows("session_executions")), 1)

    def test_legacy_index_migrates_and_failed_batch_does_not_block_new_work(self):
        self.pending()
        with self.db:
            self.db.execute("UPDATE session_batches SET status='failed'")
            self.db.execute("UPDATE session_inbox SET status='failed'")
        self.legacy_index()
        self.reopen(self.isolated)
        indexes = {row["name"] for row in self.db.execute("PRAGMA index_list(session_batches)")}
        self.assertNotIn("session_batch_active", indexes)
        self.assertIn("session_batch_active_v2", indexes)
        later = self.add("later")
        self.assertEqual(self.inbox.batches.claim()["id"], later)
        for status in ("pending", "dispatching", "queued", "uncertain"):
            with self.subTest(status=status), self.assertRaises(sqlite3.IntegrityError), self.db:
                self.db.execute("INSERT INTO session_batches(id,conversation,status,created_at) VALUES (?,?,?,?)",
                                ("duplicate-" + status, "chat", status, self.now))

    def test_reinitialization_does_not_recreate_current_index(self):
        original = self.db.execute("PRAGMA schema_version").fetchone()[0]
        for _ in range(3):
            SessionBatches(self.inbox)
        self.assertEqual(self.db.execute("PRAGMA schema_version").fetchone()[0], original)

    def test_failed_migration_rolls_back_index_and_event_changes_together(self):
        self.pending()
        self.legacy_index()
        with self.db:
            self.db.execute("CREATE TRIGGER synthetic_migration_failure BEFORE DELETE ON session_batches "
                            "BEGIN SELECT RAISE(ABORT,'synthetic migration failure'); END")
        original = [self.rows(table) for table in ("session_inbox", "session_batches", "session_batch_members")]
        self.inbox.cfg = self.isolated
        with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic migration failure"):
            SessionBatches(self.inbox)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual([self.rows(table) for table in
                          ("session_inbox", "session_batches", "session_batch_members")], original)
        indexes = {row["name"] for row in self.db.execute("PRAGMA index_list(session_batches)")}
        self.assertIn("session_batch_active", indexes)
        self.assertNotIn("session_batch_active_v2", indexes)
        self.assert_no_budget()

    def test_concurrent_initializers_serialize_legacy_index_migration(self):
        self.legacy_index()
        self.concurrent_initializers()

    def test_concurrent_initializers_serialize_first_schema_creation(self):
        with self.db:
            for table in ("session_batch_members", "session_batches", "session_chat_delivery", "session_executions"):
                self.db.execute("DROP TABLE " + table)
        self.concurrent_initializers()

    def concurrent_initializers(self):
        paused, release, second_attempt, second_done = (threading.Event() for _ in range(4))
        errors, observed = [], []
        path = self.isolated.state_dir / "worker.sqlite3"

        def initialize(first):
            db = sqlite3.connect(path, timeout=5)
            db.row_factory = sqlite3.Row
            try:
                def trace(statement):
                    upper = statement.strip().upper()
                    if first and upper.startswith("CREATE UNIQUE INDEX") and not paused.is_set():
                        observed.append(db.in_transaction)
                        paused.set()
                        if not release.wait(5):
                            errors.append("first initializer was never released")
                    if not first and (upper.startswith("BEGIN") or upper.startswith("CREATE")):
                        second_attempt.set()
                db.set_trace_callback(trace)
                SessionBatches(SimpleNamespace(db=db, cfg=self.isolated))
            except Exception as failure:
                errors.append(repr(failure))
            finally:
                db.close()
                if not first:
                    second_done.set()

        first = threading.Thread(target=initialize, args=(True,), daemon=True)
        second = threading.Thread(target=initialize, args=(False,), daemon=True)
        first.start()
        try:
            self.assertTrue(paused.wait(5), "first initializer did not reach index creation")
            second.start()
            self.assertTrue(second_attempt.wait(5), "second initializer did not attempt initialization")
            self.assertEqual(observed, [True], "index migration must hold a write transaction")
            self.assertFalse(second_done.wait(0.05), "second initializer bypassed the migration transaction")
        finally:
            release.set()
            first.join(6)
            if second.ident is not None:
                second.join(6)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(second_done.is_set())
        self.assertIsNotNone(self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='session_batch_active_v2'").fetchone())


if __name__ == "__main__":
    unittest.main()

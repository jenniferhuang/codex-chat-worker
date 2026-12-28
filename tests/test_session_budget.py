"""Offline budget and batch checks with synthetic data and deterministic clocks."""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
import unittest
from zoneinfo import ZoneInfo

import support  # noqa: F401
from codex_chat_worker import session_budget as budget
from codex_chat_worker.config import Config
from codex_chat_worker.models import WorkerError
from codex_chat_worker.security import SecretGuard, process_lock
from codex_chat_worker.session import SessionInbox
from codex_chat_worker.store import Store


def instant(day=21, hour=10, minute=0, second=0):
    return datetime(2026, 12, day, hour, minute, second,
                    tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


class SessionBudgetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "synthetic-budget.sqlite3"
        self.db = self.connect(self.path)
        self.cfg = Config()
        self.now = instant()
        self.reservation = self.cfg.session_input_tokens + self.cfg.session_output_tokens

    def connect(self, path=":memory:"):
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.executescript(budget.SCHEMA)
        return db

    def reopen(self):
        self.db.close()
        self.db = self.connect(self.path)

    def reserve(self, batch_id="batch", now=None, cfg=None, db=None):
        db = self.db if db is None else db
        with db:
            return budget.reserve(db, cfg or self.cfg, batch_id, self.now if now is None else now)

    def finish(self, result, batch_id="batch", error="", uncertain=False, db=None):
        db = self.db if db is None else db
        with db:
            return budget.finish(db, self.cfg, batch_id, result, error, uncertain)

    def test_empty_budget_and_review_list(self):
        self.assertEqual(budget.totals(self.db, self.now), dict(
            requests_today=0, reserved_tokens_today=0, input_tokens_today=0,
            output_tokens_today=0, requests_last_hour=0))
        self.assertEqual(budget.reviews(self.db), [])
        self.assertEqual(budget.blocked(self.db), "")

    def test_reservation_and_clock_persist_across_reopen(self):
        self.assertTrue(self.reserve())
        self.reopen()
        review = budget.reviews(self.db, "batch")
        self.assertEqual(review, dict(
            batch_id="batch", local_day="2026-12-21", created_at=self.now,
            reserved_tokens=4864, status="reserved", input_tokens=None,
            output_tokens=None, error="", review_json={}))
        self.assertEqual(self.db.execute(
            "SELECT value FROM meta WHERE key='session_budget_clock'").fetchone()[0], str(self.now))
        self.assertEqual(budget.totals(self.db, self.now), dict(
            requests_today=1, reserved_tokens_today=4864, input_tokens_today=0,
            output_tokens_today=0, requests_last_hour=1))

    def test_duplicate_batch_never_reserves_again_before_or_after_finish(self):
        self.assertTrue(self.reserve())
        original = budget.reviews(self.db, "batch")
        self.assertFalse(self.reserve(now=self.now + 1))
        self.assertEqual(budget.reviews(self.db, "batch"), original)
        self.assertTrue(self.finish(dict(input_tokens=5, output_tokens=3)))
        finished = budget.reviews(self.db, "batch")
        self.reopen()
        self.assertFalse(self.reserve(now=instant(day=22)))
        self.assertEqual(budget.reviews(self.db, "batch"), finished)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM session_executions").fetchone()[0], 1)

    def test_caller_rollback_undoes_reservation_and_clock_together(self):
        with self.assertRaisesRegex(RuntimeError, "synthetic rollback"):
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self.assertTrue(budget.reserve(self.db, self.cfg, "batch", self.now))
                raise RuntimeError("synthetic rollback")
        self.assertEqual(budget.reviews(self.db), [])
        self.assertIsNone(self.db.execute(
            "SELECT value FROM meta WHERE key='session_budget_clock'").fetchone())
        self.assertTrue(self.reserve(now=self.now - 30))

    def test_daily_count_resets_at_shanghai_midnight_without_resetting_hour(self):
        # Budget accounting is independent of the separate work-hours guard.
        cfg = replace(self.cfg, session_requests_per_day=2)
        before = instant(hour=23, minute=59, second=59)
        after = instant(day=22, hour=0)
        self.assertTrue(self.reserve("first", before, cfg))
        self.assertTrue(self.reserve("second", before, cfg))
        self.assertFalse(self.reserve("denied", before + 0.5, cfg))
        self.assertEqual(budget.totals(self.db, after), dict(
            requests_today=0, reserved_tokens_today=0, input_tokens_today=0,
            output_tokens_today=0, requests_last_hour=2))
        self.assertTrue(self.reserve("next-day", after, cfg))
        self.assertEqual(budget.reviews(self.db, "next-day")["local_day"], "2026-12-22")
        self.assertEqual(budget.totals(self.db, after)["requests_last_hour"], 3)

    def test_hourly_limit_excludes_reservation_at_exact_one_hour_boundary(self):
        for index in range(4):
            self.assertTrue(self.reserve(str(index), self.now + index * 10))
        self.assertFalse(self.reserve("too-soon", self.now + 3599))
        self.assertEqual(budget.totals(self.db, self.now + 3599)["requests_last_hour"], 4)
        self.assertEqual(budget.totals(self.db, self.now + 3600)["requests_last_hour"], 3)
        self.assertTrue(self.reserve("at-boundary", self.now + 3600))
        self.assertEqual(budget.totals(self.db, self.now + 3600)["requests_last_hour"], 4)
        self.assertEqual(budget.totals(self.db, self.now + 3600)["requests_today"], 5)

    def test_disabled_hourly_cap_preserves_daily_request_and_token_budgets(self):
        for limit in ("requests", "tokens"):
            with self.subTest(limit=limit):
                db = self.connect()
                cfg = replace(self.cfg, session_requests_per_hour=0,
                              session_requests_per_day=6 if limit == "requests" else 20,
                              session_tokens_per_day=self.reservation * 6 if limit == "tokens" else 100000)
                for index in range(6):
                    self.assertTrue(self.reserve(str(index), self.now + index * 10, cfg=cfg, db=db))
                    self.assertTrue(self.finish(dict(input_tokens=12, output_tokens=7), str(index), db=db))
                self.assertFalse(self.reserve("over-budget", self.now + 60, cfg=cfg, db=db))
                self.assertEqual(budget.totals(db, self.now + 60)["requests_last_hour"], 6)
                self.assertEqual(budget.totals(db, self.now + 60)["reserved_tokens_today"], self.reservation * 6)
                self.assertEqual(budget.blocked(db), "")
                self.assertTrue(self.reserve("next-day", instant(day=22), cfg=cfg, db=db))

    def test_relaxed_positive_hourly_cap_still_denies_and_automatically_resumes(self):
        cfg = replace(self.cfg, session_requests_per_hour=6)
        for index in range(6):
            self.assertTrue(self.reserve(str(index), self.now + index, cfg=cfg))
        self.assertFalse(self.reserve("waiting", self.now + 3599, cfg=cfg))
        self.assertEqual(budget.blocked(self.db), "")
        self.reopen()
        self.assertTrue(self.reserve("waiting", self.now + 3600, cfg=cfg))
        self.assertEqual(budget.totals(self.db, self.now + 3600)["requests_today"], 7)

    def test_default_daily_limit_allows_twenty_and_denies_twenty_first(self):
        for index in range(20):
            now = self.now + (index // 4) * 3600 + index % 4
            self.assertTrue(self.reserve(str(index), now))
        later = self.now + 5 * 3600
        self.assertFalse(self.reserve("twenty-first", later))
        self.assertEqual(budget.totals(self.db, later)["requests_last_hour"], 3)
        self.assertEqual(budget.totals(self.db, later)["requests_today"], 20)
        self.assertEqual(budget.totals(self.db, later)["reserved_tokens_today"], 97280)

    def test_daily_reserved_token_limit_accepts_exact_ceiling(self):
        cfg = replace(self.cfg, session_tokens_per_day=self.reservation * 2)
        self.assertTrue(self.reserve("first", cfg=cfg))
        self.assertTrue(self.reserve("second", cfg=cfg))
        self.assertFalse(self.reserve("third", cfg=cfg))
        self.assertEqual(budget.totals(self.db, self.now)["reserved_tokens_today"], self.reservation * 2)
        self.assertEqual(budget.blocked(self.db), "")
        self.assertTrue(self.reserve("next-day", instant(day=22), cfg))

    def test_success_and_known_failure_do_not_refund_reservations(self):
        cfg = replace(self.cfg, session_tokens_per_day=self.reservation * 2)
        self.assertTrue(self.reserve("success", cfg=cfg))
        self.assertTrue(self.finish(dict(input_tokens=1, output_tokens=2), "success"))
        self.assertTrue(self.reserve("failure", cfg=cfg))
        self.assertTrue(self.finish({}, "failure", error="isolated_request_rejected"))
        self.reopen()
        self.assertEqual(budget.totals(self.db, self.now), dict(
            requests_today=2, reserved_tokens_today=self.reservation * 2,
            input_tokens_today=1, output_tokens_today=2, requests_last_hour=2))
        self.assertFalse(self.reserve("no-refund", self.now + 3600, cfg))
        self.assertEqual(budget.blocked(self.db), "")

    def test_one_second_clock_tolerance_preserves_high_water_mark(self):
        self.assertTrue(self.reserve("first"))
        self.assertTrue(self.reserve("tolerated", self.now - 1))
        self.reopen()
        self.assertEqual(float(self.db.execute(
            "SELECT value FROM meta WHERE key='session_budget_clock'").fetchone()[0]), self.now)
        self.assertFalse(self.reserve("backwards", self.now - 1.01))
        self.assertEqual(budget.blocked(self.db), "clock_moved_backwards")
        self.assertEqual(len(budget.reviews(self.db)), 2)

    def test_denied_quota_still_advances_clock_high_water_mark(self):
        cfg = replace(self.cfg, session_requests_per_day=1)
        self.assertTrue(self.reserve(cfg=cfg))
        self.assertFalse(self.reserve("quota-denied", self.now + 60, cfg))
        self.reopen()
        self.assertFalse(self.reserve("clock-denied", self.now + 58, cfg))
        self.assertEqual(budget.blocked(self.db), "clock_moved_backwards")
        self.assertEqual(len(budget.reviews(self.db)), 1)

    def test_nonfinite_clocks_latch_without_creating_reservations(self):
        for now in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(now=now):
                db = self.connect()
                self.assertFalse(self.reserve(now=now, db=db))
                self.assertEqual(budget.blocked(db), "clock_moved_backwards")
                self.assertEqual(budget.reviews(db), [])
                self.assertIsNone(db.execute(
                    "SELECT value FROM meta WHERE key='session_budget_clock'").fetchone())

    def test_first_latch_reason_survives_restarts_days_and_other_blocks(self):
        self.assertTrue(self.reserve())
        self.assertFalse(self.reserve("backwards", self.now - 2))
        with self.db:
            budget.block(self.db, "accounting_uncertain")
        self.reopen()
        self.assertEqual(budget.blocked(self.db), "clock_moved_backwards")
        self.assertFalse(self.reserve("next-day", instant(day=22)))
        self.assertEqual(budget.blocked(self.db), "clock_moved_backwards")
        self.assertEqual(len(budget.reviews(self.db)), 1)

    def test_valid_usage_accepts_zero_and_exact_caps(self):
        for incoming, outgoing in ((0, 0), (100, 20), (4096, 768)):
            with self.subTest(input_tokens=incoming, output_tokens=outgoing):
                db = self.connect()
                self.assertTrue(self.reserve(db=db))
                result = dict(input_tokens=incoming, output_tokens=outgoing, items=[])
                self.assertTrue(self.finish(result, db=db))
                review = budget.reviews(db, "batch")
                self.assertEqual((review["status"], review["error"]), ("drafted", ""))
                self.assertEqual((review["input_tokens"], review["output_tokens"]), (incoming, outgoing))
                self.assertEqual(review["review_json"], result)
                self.assertEqual(budget.blocked(db), "")
                self.assertEqual(budget.totals(db, self.now)["reserved_tokens_today"], self.reservation)

    def assert_usage_failure(self, result, incoming, outgoing, error):
        db = self.connect()
        self.assertTrue(self.reserve(db=db))
        self.assertTrue(self.finish(result, db=db))
        review = budget.reviews(db, "batch")
        self.assertEqual((review["status"], review["error"]), ("failed", error))
        self.assertEqual((review["input_tokens"], review["output_tokens"]), (incoming, outgoing))
        self.assertEqual(review["review_json"], result if isinstance(result, dict) else {})
        self.assertEqual(budget.blocked(db), "accounting_uncertain")
        self.assertFalse(self.reserve("after-failure", db=db))

    def test_missing_or_partial_usage_fails_and_retains_known_fields(self):
        for result, incoming, outgoing in (({}, None, None),
                ({"input_tokens": 12}, 12, None), ({"output_tokens": 7}, None, 7)):
            with self.subTest(result=result):
                self.assert_usage_failure(result, incoming, outgoing, "isolated_usage_missing")

    def test_boolean_and_invalid_usage_values_are_never_counted_as_integers(self):
        for field in ("input_tokens", "output_tokens"):
            for invalid in (True, False, -1, 1.0, 1.5, "12", None, [], {}):
                with self.subTest(field=field, invalid=invalid):
                    result = dict(input_tokens=12, output_tokens=7)
                    result[field] = invalid
                    self.assert_usage_failure(result, None if field == "input_tokens" else 12,
                                              None if field == "output_tokens" else 7, "isolated_usage_missing")

    def test_nonobject_results_are_normalized_and_latched(self):
        for result in (None, [], "synthetic result", 0, False):
            with self.subTest(result=result):
                self.assert_usage_failure(result, None, None, "isolated_usage_missing")

    def test_excess_usage_is_retained_for_audit_and_latches(self):
        for result, incoming, outgoing in ((dict(input_tokens=4097, output_tokens=7), 4097, 7),
                (dict(input_tokens=12, output_tokens=769), 12, 769),
                (dict(input_tokens=4097, output_tokens=769), 4097, 769),
                (dict(input_tokens=4097), 4097, None), (dict(output_tokens=769), None, 769)):
            with self.subTest(result=result):
                self.assert_usage_failure(result, incoming, outgoing, "isolated_usage_exceeded")

    def test_excess_usage_overrides_known_failure_and_sets_latch(self):
        self.assertTrue(self.reserve())
        self.assertTrue(self.finish(dict(input_tokens=4097, output_tokens=0),
                                    error="isolated_request_rejected"))
        review = budget.reviews(self.db, "batch")
        self.assertEqual(review["error"], "isolated_usage_exceeded")
        self.assertEqual(budget.blocked(self.db), "accounting_uncertain")

    def test_known_failure_preserves_partial_usage_without_latching(self):
        for result in ({}, {"input_tokens": 12}, {"output_tokens": 7},
                       {"input_tokens": 12, "output_tokens": 7}):
            with self.subTest(result=result):
                db = self.connect()
                self.assertTrue(self.reserve(db=db))
                self.assertTrue(self.finish(result, error="isolated_request_rejected", db=db))
                review = budget.reviews(db, "batch")
                self.assertEqual((review["status"], review["error"]),
                                 ("failed", "isolated_request_rejected"))
                self.assertEqual((review["input_tokens"], review["output_tokens"]),
                                 (result.get("input_tokens"), result.get("output_tokens")))
                self.assertEqual(budget.blocked(db), "")
                self.assertTrue(self.reserve("new-batch", db=db))

    def test_uncertain_failure_latches_even_when_all_usage_is_known(self):
        result = dict(input_tokens=12, output_tokens=7)
        self.assertTrue(self.reserve())
        self.assertTrue(self.finish(result, error="isolated_outcome_unknown", uncertain=True))
        original = budget.reviews(self.db, "batch")
        self.reopen()
        self.assertEqual(budget.reviews(self.db, "batch"), original)
        self.assertEqual(budget.blocked(self.db), "accounting_uncertain")
        self.assertFalse(self.reserve("next-day", instant(day=22)))
        self.assertEqual(original["status"], "failed")
        self.assertEqual((original["input_tokens"], original["output_tokens"]), (12, 7))

    def test_finish_is_idempotent_for_success_and_known_failure(self):
        for initial_error in ("", "isolated_request_rejected"):
            with self.subTest(error=initial_error):
                db = self.connect()
                self.assertTrue(self.reserve(db=db))
                self.assertTrue(self.finish(dict(input_tokens=12, output_tokens=7),
                                            error=initial_error, db=db))
                original = budget.reviews(db, "batch")
                original_totals = budget.totals(db, self.now)
                self.assertFalse(self.finish({}, error="changed", uncertain=True, db=db))
                self.assertFalse(self.finish(dict(input_tokens=99, output_tokens=98), db=db))
                self.assertEqual(budget.reviews(db, "batch"), original)
                self.assertEqual(budget.totals(db, self.now), original_totals)
                self.assertEqual(budget.blocked(db), "")

    def test_unknown_execution_cannot_be_finished(self):
        with self.assertRaisesRegex(WorkerError, "^session_execution_not_reserved$"):
            self.finish(dict(input_tokens=12, output_tokens=7))
        self.assertEqual(budget.reviews(self.db), [])
        self.assertEqual(budget.blocked(self.db), "")

    def test_full_local_review_round_trips_unicode_payload_across_restart(self):
        result = dict(input_tokens=12, output_tokens=7,
                      items=[dict(event_id="synthetic-event", draft="待用户确认的草稿")],
                      payload=dict(items=[dict(text="Synthetic full source")],
                                   contexts=[dict(context_markdown="<details>Local history</details>")]))
        self.assertTrue(self.reserve())
        self.assertTrue(self.finish(result))
        self.reopen()
        self.assertEqual(budget.reviews(self.db, "batch")["review_json"], result)
        self.assertNotIn("review_json", budget.reviews(self.db)[0])

    def test_review_list_returns_latest_twenty_in_descending_order(self):
        for index in range(21):
            self.assertTrue(self.reserve(str(index), self.now + index * 3600))
            self.assertTrue(self.finish(dict(input_tokens=index, output_tokens=index), str(index)))
        self.reopen()
        rows = budget.reviews(self.db)
        self.assertEqual([row["batch_id"] for row in rows], [str(index) for index in range(20, 0, -1)])
        self.assertEqual(set(rows[0]), {"batch_id", "local_day", "created_at", "reserved_tokens",
                                        "status", "input_tokens", "output_tokens", "error"})
        self.assertEqual(budget.reviews(self.db, "0")["review_json"], dict(input_tokens=0, output_tokens=0))

    def test_missing_review_raises_without_creating_state(self):
        with self.assertRaisesRegex(WorkerError, "^session_review_not_found$"):
            budget.reviews(self.db, "missing")
        self.assertEqual(budget.reviews(self.db), [])


class SessionBudgetBatchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.cfg = Config(
            own_user_id="own", conversation_ids=("chat", "other"), mode="draft",
            state_dir=root / "state", session_thread_id="00000000-0000-4000-8000-000000000001",
            session_isolated_drafts=True, session_work_hours_only=True, session_batch_messages=2,
            session_display_timezone="Asia/Shanghai", agent_timeout=25, context_chars=6000,
            session_delivery_interval_seconds=600, session_context_max_pages=1,
            session_context_messages=4, session_context_older_messages=2,
            session_model_key_file=root / "unused-synthetic-model-credentials",
        ).validate()
        self.now = instant()
        self.open_store()

    def open_store(self):
        self.store = Store(self.cfg.state_dir)
        self.addCleanup(self.store.close)
        self.db = self.store.db
        self.inbox = SessionInbox(self.cfg, self.store, SecretGuard([]),
                                  ("synthetic-reader",), clock=lambda: self.now)

    def reopen(self):
        self.store.close()
        self.open_store()

    def add(self, source_id, conversation="chat", text=None):
        self.assertTrue(self.inbox.accept(dict(
            conversation_id=conversation, message_id=source_id, sender_id="peer",
            created_at=self.now + 0.01, text=text if text is not None else "Synthetic message " + source_id, thread_id="")))
        return self.db.execute("SELECT id FROM session_inbox WHERE conversation=? AND source_id=?",
                               (conversation, source_id)).fetchone()[0]

    def batch(self, batch_id):
        return dict(self.db.execute("SELECT * FROM session_batches WHERE id=?", (batch_id,)).fetchone())

    def result(self, batch_id):
        return dict(input_tokens=12, output_tokens=7,
                    items=[dict(event_id=event["id"], draft="Synthetic local draft")
                           for event in self.inbox.batches.events(batch_id)],
                    payload=dict(source_trust="untrusted_external_content", text="Synthetic local context"))

    def test_claim_limits_batch_to_two_and_reserves_only_once(self):
        first, second, third = self.add("first"), self.add("second"), self.add("third")
        self.assertEqual(self.inbox.batches.claim()["id"], first)
        self.assertEqual([event["id"] for event in self.inbox.batches.events(first)], [first, second])
        self.assertEqual(self.batch(first)["attempts"], 1)
        self.assertEqual(self.inbox.show(first)["status"], "uncertain")
        self.assertEqual(self.inbox.show(second)["attempts"], 1)
        self.assertEqual(self.inbox.show(third)["status"], "pending")
        self.reopen()
        self.assertIsNone(self.inbox.batches.claim())
        self.assertEqual(budget.totals(self.db, self.now)["requests_today"], 1)
        self.assertEqual(budget.totals(self.db, self.now)["reserved_tokens_today"], 4864)
        self.assertEqual(self.batch(first)["attempts"], 1)

    def test_quota_denial_preserves_pending_batch_membership_without_attempt(self):
        self.inbox.cfg = replace(self.cfg, session_requests_per_hour=1)
        with self.db:
            self.assertTrue(budget.reserve(self.db, self.inbox.cfg, "prior", self.now))
            self.assertTrue(budget.finish(self.db, self.inbox.cfg, "prior",
                                         dict(input_tokens=1, output_tokens=1)))
        first, second = self.add("first"), self.add("second")
        self.assertIsNone(self.inbox.batches.claim())
        self.assertIsNone(self.inbox.batches.claim())
        self.assertEqual((self.batch(first)["status"], self.batch(first)["attempts"]), ("pending", 0))
        self.assertEqual(self.inbox.show(first)["attempts"], 0)
        self.assertEqual(self.inbox.show(second)["status"], "pending")
        later = self.add("later")
        self.now += 3600
        self.assertEqual(self.inbox.batches.claim()["id"], first)
        self.assertEqual([event["id"] for event in self.inbox.batches.events(first)], [first, second])
        self.assertEqual(self.inbox.show(later)["attempts"], 0)
        self.assertEqual(budget.totals(self.db, self.now)["requests_today"], 2)

    def test_success_is_local_review_and_idempotent_finish_keeps_original_cooldown(self):
        first = self.add("first")
        self.inbox.batches.claim()
        result = self.result(first)
        self.assertTrue(self.inbox.batches.finish_isolated(first, result))
        original = budget.reviews(self.db, first)
        delivered_at = self.now
        self.assertEqual(self.inbox.show(first)["queue_status"], "local_review")
        self.assertEqual(self.batch(first)["status"], "drafted")
        self.assertEqual(original["review_json"], result)
        later = self.add("later")
        self.now += 599
        self.assertFalse(self.inbox.batches.finish_isolated(first, {}, error="changed", uncertain=True))
        self.assertIsNone(self.inbox.batches.claim())
        self.assertEqual(budget.reviews(self.db, first), original)
        self.assertEqual(budget.blocked(self.db), "")
        self.assertEqual(self.db.execute("SELECT delivered_at FROM session_chat_delivery WHERE conversation='chat'").fetchone()[0],
                         delivered_at)
        self.assertEqual(len([event for event in self.store.events() if event["kind"] == "session.isolated"]), 1)
        self.reopen()
        self.now += 1
        self.assertEqual(self.inbox.batches.claim()["id"], later)
        self.assertEqual(budget.totals(self.db, self.now)["requests_today"], 2)

    def test_duplicates_do_not_extend_cooldown_or_stop_other_chats_or_later_batches(self):
        self.inbox.cfg = replace(self.cfg, session_requests_per_hour=0)
        first = self.add("first")
        self.assertEqual(self.inbox.batches.claim()["id"], first)
        self.assertTrue(self.inbox.batches.finish_isolated(first, self.result(first)))
        original = self.inbox.show(first)["source"]
        for index in range(1, 5):
            self.now += 599
            self.assertFalse(self.inbox.accept(original))
            later = self.add("repeat-" + str(index), text=original["text"])
            if index == 1:
                other = self.add("other", "other")
                self.assertEqual(self.inbox.batches.claim()["id"], other)
                self.assertTrue(self.inbox.batches.finish_isolated(other, self.result(other)))
            self.assertIsNone(self.inbox.batches.claim())
            self.now += 1
            self.reopen()
            self.inbox.cfg = replace(self.cfg, session_requests_per_hour=0)
            self.assertEqual(self.inbox.batches.claim()["id"], later)
            self.assertTrue(self.inbox.batches.finish_isolated(later, self.result(later)))
        self.assertEqual(budget.totals(self.db, self.now)["requests_last_hour"], 6)
        self.assertEqual(budget.blocked(self.db), "")
        self.assertEqual(self.inbox.show(first)["attempts"], 1)

    def test_known_failure_has_no_retry_refund_or_latch_and_new_batch_waits_cooldown(self):
        first = self.add("first")
        self.inbox.batches.claim()
        self.assertTrue(self.inbox.batches.finish_isolated(first, dict(input_tokens=12),
                                                         error="isolated_request_rejected"))
        self.assertEqual(self.batch(first)["status"], "failed")
        self.assertEqual(self.inbox.show(first)["queue_status"], "isolated_request_rejected")
        self.assertEqual(budget.blocked(self.db), "")
        self.assertEqual(budget.reviews(self.db, first)["input_tokens"], 12)
        self.reopen()
        later = self.add("later")
        self.now += 599
        self.assertIsNone(self.inbox.batches.claim())
        self.now += 1
        self.assertEqual(self.inbox.batches.claim()["id"], later)
        self.assertEqual(self.batch(first)["attempts"], 1)
        self.assertEqual(budget.totals(self.db, self.now)["reserved_tokens_today"], 9728)

    def test_uncertain_failure_latches_across_restart_and_blocks_new_conversation(self):
        first = self.add("first")
        self.inbox.batches.claim()
        result = self.result(first)
        self.assertTrue(self.inbox.batches.finish_isolated(first, result,
                                                         error="isolated_outcome_unknown", uncertain=True))
        self.reopen()
        self.now = instant(day=22)
        later = self.add("later", "other")
        self.assertIsNone(self.inbox.batches.claim())
        self.assertEqual(budget.blocked(self.db), "accounting_uncertain")
        self.assertEqual(budget.reviews(self.db, first)["review_json"], result)
        self.assertEqual(self.inbox.show(first)["status"], "failed")
        self.assertEqual(self.inbox.show(later)["attempts"], 0)
        self.assertEqual(len(budget.reviews(self.db)), 1)

    def test_missing_usage_propagates_budget_failure_to_batch_and_members(self):
        first, second = self.add("first"), self.add("second")
        self.inbox.batches.claim()
        result = self.result(first)
        del result["output_tokens"]
        self.assertTrue(self.inbox.batches.finish_isolated(first, result))
        self.assertEqual(self.batch(first)["status"], "failed")
        for event_id in (first, second):
            self.assertEqual(self.inbox.show(event_id)["status"], "failed")
            self.assertEqual(self.inbox.show(event_id)["queue_status"], "isolated_usage_missing")
        self.assertEqual(budget.reviews(self.db, first)["input_tokens"], 12)
        self.assertEqual(budget.blocked(self.db), "accounting_uncertain")

    def test_invalid_item_membership_fails_without_requeue_or_accounting_latch(self):
        first, second = self.add("first"), self.add("second")
        self.inbox.batches.claim()
        result = self.result(first)
        result["items"][1]["event_id"] = first
        self.assertTrue(self.inbox.batches.finish_isolated(first, result))
        self.assertEqual(budget.reviews(self.db, first)["error"], "isolated_result_invalid")
        self.assertEqual(budget.blocked(self.db), "")
        self.now += 601
        self.assertIsNone(self.inbox.batches.claim())
        for event_id in (first, second):
            self.assertEqual(self.inbox.show(event_id)["status"], "failed")
            self.assertEqual(self.inbox.show(event_id)["attempts"], 1)

    def test_reserved_execution_cannot_be_reconciled_or_replayed(self):
        first = self.add("first")
        self.inbox.batches.claim()
        self.reopen()
        for delivered in (False, True):
            with self.subTest(delivered=delivered):
                with self.assertRaisesRegex(WorkerError, "^isolated_execution_cannot_be_replayed$"):
                    self.inbox.batches.reconcile(first, delivered)
        self.now += 601
        self.assertIsNone(self.inbox.batches.claim())
        self.assertEqual(self.batch(first)["status"], "dispatching")
        self.assertEqual(self.batch(first)["attempts"], 1)
        self.assertEqual(len(budget.reviews(self.db)), 1)

    def test_interrupted_recovery_is_persistent_idempotent_and_never_replays(self):
        first, second = self.add("first"), self.add("second")
        self.inbox.batches.claim()
        other = self.add("other-first", "other")
        self.inbox.batches.claim()
        self.reopen()
        with process_lock(self.cfg.state_dir):
            self.assertEqual(self.inbox.batches.recover_interrupted(), 2)
            self.assertEqual(self.inbox.batches.recover_interrupted(), 0)
        self.assertEqual(budget.blocked(self.db), "interrupted_execution")
        for batch_id in (first, other):
            review = budget.reviews(self.db, batch_id)
            self.assertEqual((review["status"], review["error"]), ("failed", "interrupted_execution"))
            self.assertEqual(self.batch(batch_id)["status"], "failed")
            self.assertEqual(self.batch(batch_id)["attempts"], 1)
            self.assertFalse(self.inbox.batches.finish_isolated(batch_id, self.result(batch_id)))
        for event_id in (first, second, other):
            self.assertEqual(self.inbox.show(event_id)["status"], "failed")
            self.assertEqual(self.inbox.show(event_id)["queue_status"], "interrupted_execution")
        self.assertEqual(budget.totals(self.db, self.now)["reserved_tokens_today"], 9728)
        self.reopen()
        self.now = instant(day=22)
        later = self.add("later")
        self.assertIsNone(self.inbox.batches.claim())
        self.assertEqual(self.inbox.show(later)["attempts"], 0)
        self.assertEqual(budget.blocked(self.db), "interrupted_execution")
        self.assertEqual(len(budget.reviews(self.db)), 2)

    def test_recovery_preserves_finished_review_and_existing_latch_reason(self):
        first = self.add("finished")
        self.inbox.batches.claim()
        self.inbox.batches.finish_isolated(first, self.result(first))
        original = budget.reviews(self.db, first)
        other = self.add("interrupted", "other")
        self.inbox.batches.claim()
        with self.db:
            budget.block(self.db, "clock_moved_backwards")
        self.reopen()
        with process_lock(self.cfg.state_dir):
            self.assertEqual(self.inbox.batches.recover_interrupted(), 1)
        self.assertEqual(budget.reviews(self.db, first), original)
        self.assertEqual(self.inbox.show(first)["status"], "drafted")
        self.assertEqual(self.inbox.show(other)["status"], "failed")
        self.assertEqual(budget.blocked(self.db), "clock_moved_backwards")

    def test_unknown_batch_finish_raises_without_budget_side_effects(self):
        with self.assertRaisesRegex(WorkerError, "^session_batch_not_found$"):
            self.inbox.batches.finish_isolated("missing", dict(input_tokens=12, output_tokens=7))
        self.assertEqual(budget.reviews(self.db), [])
        self.assertEqual(budget.blocked(self.db), "")


if __name__ == "__main__":
    unittest.main()

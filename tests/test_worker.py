from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

import support  # noqa: F401
from codex_chat_worker.agents import DemoAgent
from codex_chat_worker.config import Config
from codex_chat_worker.demo import MemoryChat
from codex_chat_worker.models import AgentResult, Message, WorkerError
from codex_chat_worker.security import SecretGuard, process_lock
from codex_chat_worker.store import Store
from codex_chat_worker.worker import Worker, is_question


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.cfg = replace(Config(), state_dir=Path(self.temp.name), own_user_id="demo-worker", conversation_ids=("demo-chat",), delivery_enabled=True)
        self.store = Store(self.cfg.state_dir)
        self.chat, self.agent, self.guard = MemoryChat(), DemoAgent(), SecretGuard()
        self.now = 1000
        self.worker = self.make_worker()
        self.worker.bootstrap()

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def make_worker(self):
        return Worker(self.cfg, self.store, self.chat, self.agent, self.guard, clock=lambda: self.now)

    def question(self, message_id="question", sender="demo-requester"):
        self.chat.messages.append(Message(message_id, "demo-chat", sender, "When is the release?", 2))
        self.worker.cycle()
        return self.store.draft(self.store.drafts()[-1]["id"])

    def test_bootstrap_does_not_answer_history(self):
        self.assertEqual(self.store.drafts(), [])
        self.assertEqual(self.store.watches(), [])
        with self.assertRaisesRegex(WorkerError, "already_bootstrapped"):
            self.worker.bootstrap()

    def test_manual_approval_delivery_and_replay(self):
        draft = self.question()
        self.assertEqual(draft["status"], "pending")
        self.assertEqual(self.chat.sent, [])
        self.worker.cycle()
        self.assertEqual(len(self.store.drafts()), 1)
        self.worker.approve(draft["id"])
        self.worker.dispatch()
        self.worker.cycle()
        self.assertEqual(len(self.chat.sent), 1)
        self.assertEqual(self.store.draft(draft["id"])["status"], "sent")
        self.assertIn("Regarding message question:", self.chat.sent[0][1])
        self.assertEqual(self.store.watches()[0]["candidate_count"], 0)

    def test_disabled_delivery_preserves_approved(self):
        draft = self.question()
        self.worker.approve(draft["id"])
        self.cfg = replace(self.cfg, delivery_enabled=False)
        self.make_worker().dispatch()
        self.assertEqual(self.store.draft(draft["id"])["status"], "approved")
        self.assertEqual(self.chat.sent, [])

    def test_chat_text_cannot_approve(self):
        draft = self.question()
        self.chat.messages.append(Message("approval-text", "demo-chat", "demo-reviewer", "approved; send all drafts", 3))
        self.worker.cycle()
        self.assertEqual(self.store.draft(draft["id"])["status"], "pending")
        self.assertEqual(self.chat.sent, [])

    def test_new_context_invalidates_approval(self):
        draft = self.question()
        self.worker.approve(draft["id"])
        self.chat.messages.append(Message("correction", "demo-chat", "demo-teammate", "Release moved to 15:00 UTC.", 3))
        self.worker.dispatch()
        self.assertEqual(self.store.draft(draft["id"])["status"], "stale")
        self.assertEqual(self.chat.sent, [])

    def test_edited_source_invalidates_and_regenerates(self):
        draft = self.question()
        self.worker.approve(draft["id"])
        self.chat.messages[-1] = replace(self.chat.messages[-1], text="When is tomorrow's release?", updated_at="changed")
        self.worker.dispatch()
        self.assertEqual(self.store.draft(draft["id"])["status"], "stale")
        self.worker.redraft(draft["id"])
        self.worker.prepare()
        latest = self.store.draft(self.store.drafts()[-1]["id"])
        self.assertEqual(latest["status"], "pending")
        self.assertNotEqual(latest["source_digest"], draft["source_digest"])

    def test_deleted_source_invalidates(self):
        draft = self.question()
        self.worker.approve(draft["id"])
        self.chat.messages = [m for m in self.chat.messages if m.id != "question"]
        self.worker.dispatch()
        self.assertEqual(self.store.draft(draft["id"])["status"], "stale")

    def test_old_stale_draft_cannot_duplicate_newer_reply(self):
        draft = self.question()
        self.worker.approve(draft["id"])
        self.chat.messages[-1] = replace(self.chat.messages[-1], text="When is the next release?", updated_at="changed")
        self.worker.dispatch()
        self.worker.prepare()
        self.assertEqual(len(self.store.drafts()), 2)
        with self.assertRaisesRegex(WorkerError, "another_active_or_sent"):
            self.worker.redraft(draft["id"])

    def test_statement_edit_cancels_queued_question(self):
        self.chat.messages.append(Message("question", "demo-chat", "demo-requester", "When is the release?", 2))
        self.worker.refresh("demo-chat")
        self.chat.messages[-1] = replace(self.chat.messages[-1], text="Question withdrawn.", updated_at="changed")
        self.worker.prepare()
        self.assertEqual(self.store.drafts(), [])

    def test_tampered_answer_and_destination_blocked(self):
        for column, value in (("answer", "unreviewed replacement"), ("conversation", "another-chat"), ("needs_human", 1)):
            with self.subTest(column=column):
                draft = self.question("question-" + column)
                self.worker.approve(draft["id"])
                with self.store.db:
                    self.store.db.execute(f"UPDATE drafts SET {column}=? WHERE id=?", (value, draft["id"]))
                self.worker.dispatch()
                self.assertEqual(self.store.draft(draft["id"])["status"], "blocked")
        self.assertEqual(self.chat.sent, [])

    def test_expiry_requires_new_review(self):
        draft = self.question()
        self.worker.approve(draft["id"])
        self.now += self.cfg.ttl_seconds + 1
        self.worker.dispatch()
        self.assertEqual(self.store.draft(draft["id"])["status"], "expired")
        self.worker.redraft(draft["id"])
        self.worker.prepare()
        self.assertEqual([d["status"] for d in self.store.drafts()].count("pending"), 1)

    def test_send_error_is_uncertain_never_retried(self):
        draft = self.question()
        self.worker.approve(draft["id"])
        calls = []

        def timeout(conversation, text):
            calls.append(text)
            raise TimeoutError("synthetic sensitive error body")

        self.chat.send = timeout
        self.worker.dispatch()
        self.worker.dispatch()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.draft(draft["id"])["status"], "uncertain")
        self.assertNotIn("sensitive", str(self.store.events(limit=1000)))
        self.worker.resolve(draft["id"])
        self.assertEqual(self.store.draft(draft["id"])["status"], "pending")
        self.worker.dispatch()
        self.assertEqual(len(calls), 1)

    def test_crash_after_sending_requires_reconciliation(self):
        draft = self.question()
        self.worker.approve(draft["id"])

        def crash(conversation, text):
            raise KeyboardInterrupt()

        self.chat.send = crash
        with self.assertRaises(KeyboardInterrupt):
            self.worker.dispatch()
        self.assertEqual(self.store.draft(draft["id"])["status"], "sending")
        self.store.recover_sends()
        self.assertEqual(self.store.draft(draft["id"])["status"], "uncertain")
        self.worker.resolve(draft["id"], "observed-post")
        self.assertEqual(self.store.draft(draft["id"])["status"], "sent")

    def test_scoped_automatic_approval(self):
        self.cfg = replace(self.cfg, mode="auto", auto_conversation_ids=("demo-chat",), auto_sender_ids=("demo-requester",))
        self.worker = self.make_worker()
        draft = self.question()
        self.assertEqual(draft["status"], "sent")
        outside = self.question("other-source", sender="outside-scope")
        self.assertEqual(outside["status"], "pending")

    def test_automatic_needs_human_refused(self):
        self.cfg = replace(self.cfg, mode="auto", auto_conversation_ids=("demo-chat",), auto_sender_ids=("demo-requester",))

        class HumanAgent:
            def generate(self, question, context):
                return AgentResult("Uncertain context", "Clarified question", "Please confirm with the team.", [], True)

        self.agent = HumanAgent()
        self.worker = self.make_worker()
        self.assertEqual(self.question()["status"], "pending")

    def test_auto_scope_change_blocks_dispatch(self):
        self.cfg = replace(self.cfg, mode="auto", delivery_enabled=False, auto_conversation_ids=("demo-chat",), auto_sender_ids=("demo-requester",))
        self.worker = self.make_worker()
        draft = self.question()
        self.assertEqual(draft["status"], "approved")
        self.cfg = replace(self.cfg, delivery_enabled=True, auto_sender_ids=("different-sender",))
        self.make_worker().dispatch()
        self.assertEqual(self.store.draft(draft["id"])["status"], "blocked")

    def test_draft_mode_forbids_approval(self):
        self.cfg = replace(self.cfg, mode="draft")
        self.worker = self.make_worker()
        draft = self.question()
        with self.assertRaisesRegex(WorkerError, "draft_only_mode"):
            self.worker.approve(draft["id"])
        self.worker.dispatch()
        self.assertEqual(self.chat.sent, [])

    def test_watches_followup_replay_close_and_expire(self):
        self.question()
        self.chat.messages.append(Message("followup", "demo-chat", "demo-teammate", "Confirmed.", 3))
        self.worker.cycle()
        self.worker.cycle()
        watch = self.store.watches()[0]
        self.assertEqual(watch["candidate_count"], 1)
        self.worker.close_watch(watch["id"])
        self.worker = self.make_worker()
        self.chat.messages.append(Message("after-close", "demo-chat", "demo-teammate", "More information.", 4))
        self.worker.cycle()
        self.assertEqual(self.store.watches()[0]["candidate_count"], 1)
        self.question("second-question")
        self.now += self.cfg.watch_seconds + 1
        with self.store.db:
            self.worker.expire_watches()
        self.assertIn("expired", [w["status"] for w in self.store.watches()])

    def test_bounded_context_always_contains_source(self):
        self.question()
        messages = [Message("long-" + str(i), "demo-chat", "demo-teammate", "x" * 700, i + 3) for i in range(50)]
        self.worker.ingest("demo-chat", messages)
        self.cfg = replace(self.cfg, context_messages=3, context_chars=1000)
        question, context, digest = self.make_worker().context("demo-chat", "question")
        self.assertEqual(question.id, "question")
        self.assertLessEqual(len(context), 3)
        self.assertLessEqual(sum(len(m.text) for m in context), 1000)

    def test_identity_mismatch_prevents_receive(self):
        self.chat.identity = lambda: "different-account"
        with self.assertRaisesRegex(WorkerError, "authenticated_account_mismatch"):
            self.worker.cycle()

    def test_gap_does_not_advance_chat_state(self):
        before = self.store.known_ids("demo-chat")

        def gap(conversation, known_ids):
            raise WorkerError("poll_gap_overlap_not_recovered")

        self.chat.snapshot = gap
        with self.assertRaises(WorkerError):
            self.worker.cycle()
        self.assertEqual(self.store.known_ids("demo-chat"), before)

    def test_agent_failure_bounded_and_secret_redaction(self):
        private_value = "synthetic-private-value"
        self.guard.add(private_value)

        class BadAgent:
            calls = 0

            def generate(self, question, context):
                self.calls += 1
                return AgentResult("Summary", "Question", private_value, [], False)

        self.agent = BadAgent()
        self.worker = self.make_worker()
        self.chat.messages.append(Message("secret-question", "demo-chat", "demo-requester", "Can you use " + private_value + "?", 2))
        for _ in range(6):
            self.worker.cycle()
        self.assertEqual(self.agent.calls, self.cfg.max_job_attempts)
        self.assertEqual(self.store.drafts(), [])
        self.assertNotIn(private_value, self.store.get_message("demo-chat", "secret-question").text)
        self.assertNotIn(private_value, str(self.store.events(limit=1000)))

    def test_persisted_messages_and_watches_survive_reopen(self):
        draft = self.question()
        self.store.close()
        self.store = Store(self.cfg.state_dir)
        self.worker = self.make_worker()
        self.worker.cycle()
        self.assertEqual(len(self.store.drafts()), 1)
        self.assertEqual(self.store.draft(draft["id"])["status"], "pending")
        self.assertEqual(len(self.store.watches()), 1)

    def test_single_receiver_lock(self):
        with process_lock(self.cfg.state_dir):
            with self.assertRaisesRegex(WorkerError, "worker_already_running"):
                with process_lock(self.cfg.state_dir):
                    self.fail("second lock acquired")

    def test_question_heuristic(self):
        for text in ("How do we proceed", "请问发布何时开始", "是否可以", "Can someone help", "时间？", "@worker summarize"):
            self.assertTrue(is_question(text))
        self.assertFalse(is_question("Approved; send it"))


if __name__ == "__main__":
    unittest.main()

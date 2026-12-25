"""Synthetic deterministic-clock checks for durable chat batching."""

import contextlib
from dataclasses import replace
import io
import json
from pathlib import Path
import subprocess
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
from codex_chat_worker.security import SecretGuard, process_lock
from codex_chat_worker.session import SessionInbox, batch_payload
from codex_chat_worker.store import Store


class SessionBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1000.0
        self.cfg = Config(own_user_id="own", conversation_ids=("chat", "other"), mode="draft",
                          state_dir=Path(self.temp.name) / "state",
                          session_thread_id="00000000-0000-4000-8000-000000000001",
                          session_person_names={"peer": "Example Sender"})
        self.store = Store(self.cfg.state_dir)
        self.addCleanup(self.store.close)
        self.command = ("example-python", "-m", "codex_chat_worker", "--config", "example-private.toml")
        self.inbox = SessionInbox(self.cfg, self.store, SecretGuard([]), self.command, clock=lambda: self.now)
        self.calls = []

    def add(self, message_id, cid="chat", thread=""):
        source = dict(conversation_id=cid, message_id=message_id, sender_id="peer",
                      created_at=self.now + 0.01, text="Synthetic body " + message_id, thread_id=thread)
        self.assertTrue(self.inbox.accept(source))
        return self.store.db.execute("SELECT id FROM session_inbox WHERE conversation=? AND source_id=?",
                                     (cid, message_id)).fetchone()[0]

    def queue(self, *args, **kwargs):
        self.calls.append(args[0])
        return SimpleNamespace(returncode=0, stderr="")

    def deliver(self, batch_id, ack=True):
        self.assertTrue(self.inbox.route_one(self.queue))
        self.assertIn(batch_id, self.calls[-1][-2])
        if ack:
            self.inbox.batches.ack(batch_id)

    def reopen(self):
        store = Store(self.cfg.state_dir)
        self.addCleanup(store.close)
        return SessionInbox(self.cfg, store, SecretGuard([]), self.command, clock=lambda: self.now)

    def invoke(self, command, *args):
        with (patch("codex_chat_worker.cli.load_config", return_value=self.cfg),
              contextlib.redirect_stdout(io.StringIO()) as output,
              contextlib.redirect_stderr(io.StringIO()) as error):
            code = main(["--config", "example-private.toml", command, *args])
        return code, json.loads(output.getvalue()) if output.getvalue() else None, error.getvalue()

    def test_immediate_then_fixed_ten_minute_windows_without_arrival_reset(self):
        first = self.add("first")
        self.deliver(first)
        waiting = []
        for offset in (120, 180, 240, 599):
            self.now = 1000 + offset
            waiting.append(self.add(str(offset)))
            self.assertFalse(self.inbox.route_one(self.queue))
        self.now = 1600
        self.deliver(waiting[0])
        self.assertEqual([event["id"] for event in self.inbox.batches.events(waiting[0])], waiting)
        self.now = 1601
        next_event = self.add("next")
        self.now = 2199
        self.assertFalse(self.inbox.route_one(self.queue))
        self.now = 2200
        self.deliver(next_event)
        self.assertEqual(len(self.calls), 3)
        self.assertFalse(self.inbox.route_one(self.queue))

    def test_new_chat_is_immediate_and_timers_survive_restart(self):
        first = self.add("first")
        self.deliver(first)
        self.now = 1060
        waiting = self.add("waiting")
        other = self.add("other-first", cid="other")
        self.deliver(other)
        restarted = self.reopen()
        self.now = 1599
        self.assertFalse(restarted.route_one(self.queue))
        self.now = 1600
        self.assertTrue(restarted.route_one(self.queue))
        self.assertEqual(restarted.batches.events(waiting)[0]["source_id"], "waiting")

    def test_membership_and_ack_are_immutable_and_duplicate_ids_remain_deduplicated(self):
        first, second = self.add("one"), self.add("two")
        self.deliver(first, ack=False)
        original = self.inbox.show(first)["source"]
        self.assertFalse(self.inbox.accept(original))
        self.now += 1
        later = self.add("later")
        result = self.inbox.batches.ack(first)
        self.assertEqual(result["event_ids"], [first, second])
        self.assertFalse(result["external_message_sent"])
        self.assertEqual(self.inbox.show(later)["status"], "pending")
        self.inbox.batches.ack(first)
        self.assertEqual(len([e for e in self.store.events() if e["kind"] == "session.drafted"]), 2)

    def test_active_queued_batch_prevents_overlap_after_deadline(self):
        first = self.add("first")
        self.deliver(first, ack=False)
        self.now += 601
        later = self.add("later")
        restarted = self.reopen()
        self.assertFalse(restarted.route_one(self.queue))
        restarted.ack(first)
        self.assertTrue(restarted.route_one(self.queue))
        self.assertEqual(restarted.batches.events(later)[0]["source_id"], "later")

    def test_arrival_and_ack_during_dispatch_cannot_start_overlapping_queue(self):
        first = self.add("first")
        later = []
        concurrent = self.reopen()
        def run(*args, **kwargs):
            self.now += 601
            later.append(self.add("during-dispatch"))
            concurrent.batches.ack(first)
            self.assertFalse(concurrent.route_one(self.queue))
            return self.queue(*args, **kwargs)
        self.assertTrue(self.inbox.route_one(run))
        self.assertEqual(self.inbox.show(first)["status"], "drafted")
        self.assertFalse(concurrent.route_one(self.queue))
        self.now += 600
        self.assertTrue(concurrent.route_one(self.queue))
        self.assertEqual(concurrent.batches.events(later[0])[0]["source_id"], "during-dispatch")

    def test_definite_failure_retries_same_membership_after_backoff(self):
        first = self.add("first")
        self.inbox.route_one(lambda *a, **k: SimpleNamespace(returncode=1, stderr="example failure"))
        self.now += 1
        later = self.add("later")
        self.assertFalse(self.inbox.route_one(self.queue))
        self.now = 1060
        self.deliver(first)
        self.assertEqual([event["id"] for event in self.inbox.batches.events(first)], [first])
        self.assertEqual(self.inbox.show(first)["attempts"], 2)
        self.assertEqual(self.inbox.show(later)["status"], "pending")
        self.now = 1660
        self.deliver(later)

    def test_os_error_is_retryable_and_timeout_is_parked_across_restart(self):
        first = self.add("first")
        def missing(*a, **k):
            raise OSError("synthetic missing executable")
        self.inbox.route_one(missing)
        self.assertEqual(self.inbox.show(first)["status"], "pending")
        self.now = 1060
        def timeout(*a, **k):
            raise subprocess.TimeoutExpired("example", 30)
        self.inbox.route_one(timeout)
        self.assertEqual(self.inbox.show(first)["status"], "uncertain")
        self.now += 10000
        restarted = self.reopen()
        self.assertFalse(restarted.route_one(self.queue))
        restarted.batches.ack(first)
        self.assertEqual(restarted.show(first)["status"], "drafted")

    def test_interrupted_dispatch_requires_explicit_reconciliation(self):
        first = self.add("first")
        self.assertEqual(self.inbox.batches.claim()["id"], first)
        restarted = self.reopen()
        self.now += 10000
        self.assertFalse(restarted.route_one(self.queue))
        with process_lock(self.cfg.state_dir):
            with self.assertRaisesRegex(WorkerError, "worker_already_running"):
                restarted.batches.reconcile(first, False)
        self.assertEqual(restarted.batches.reconcile(first, False)["status"], "pending")
        self.now += 60
        self.assertTrue(restarted.route_one(self.queue))

    def test_uncertain_ack_starts_conservative_cooldown_without_replay(self):
        first = self.add("first")
        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired("example", 30)
        self.inbox.route_one(timeout)
        self.now = 1005
        later = self.add("later")
        self.inbox.ack(first)
        self.now = 1006
        self.inbox.batches.ack(first)  # Idempotent ack must not move the deadline.
        self.now = 1604
        self.assertFalse(self.inbox.route_one(self.queue))
        self.now = 1605
        self.deliver(later)
        self.assertEqual(len(self.calls), 1)

    def test_ack_during_dispatch_followed_by_timeout_preserves_interval(self):
        first = self.add("first")
        def timeout(*args, **kwargs):
            self.inbox.batches.ack(first)
            self.now += 30
            raise subprocess.TimeoutExpired("example", 30)
        self.inbox.route_one(timeout)
        later = self.add("later")
        self.now = 1629
        self.assertFalse(self.inbox.route_one(self.queue))
        self.now = 1630
        self.deliver(later)

    def test_known_acceptance_keeps_original_deadline_after_delayed_ack(self):
        first = self.add("first")
        self.deliver(first, ack=False)
        self.now = 1599
        later = self.add("later")
        self.inbox.ack(first)
        self.now = 1600
        self.deliver(later)

    def test_reconcile_delivered_after_crash_and_ack_preserves_cooldown(self):
        first = self.add("first")
        self.inbox.batches.claim()
        self.inbox.batches.ack(first)
        self.assertEqual(self.inbox.batches.reconcile(first, True)["status"], "drafted")
        later = self.add("later")
        self.assertFalse(self.inbox.route_one(self.queue))
        self.now += 600
        self.deliver(later)
        with self.assertRaisesRegex(WorkerError, "session_batch_not_uncertain"):
            self.inbox.batches.reconcile(first, True)

    def test_legacy_active_events_block_only_their_chat(self):
        first = self.add("legacy")
        with self.store.db:
            self.store.db.execute("UPDATE session_inbox SET status='queued',attempts=1 WHERE id=?", (first,))
        self.add("waiting")
        other = self.add("other", cid="other")
        self.deliver(other)
        self.assertFalse(self.inbox.route_one(self.queue))
        self.assertEqual(self.inbox.show(first)["status"], "queued")
        self.now += 1
        self.inbox.ack(first)
        self.assertFalse(self.inbox.route_one(self.queue))
        self.now += 600
        self.assertTrue(self.inbox.route_one(self.queue))

    def test_batch_limit_leaves_remaining_messages_for_next_window(self):
        self.inbox.cfg = replace(self.cfg, session_batch_messages=2)
        events = [self.add(str(index)) for index in range(3)]
        self.deliver(events[0])
        self.assertEqual(len(self.inbox.batches.events(events[0])), 2)
        self.assertFalse(self.inbox.route_one(self.queue))
        self.now += 600
        self.deliver(events[2])

    def test_batch_configuration_defaults_validation_and_toml(self):
        self.assertEqual(self.cfg.session_delivery_interval_seconds, 600)
        for field, values in (("session_delivery_interval_seconds", (0, 86401, True, "600")),
                              ("session_batch_messages", (0, 101, True, "4"))):
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(WorkerError):
                    replace(self.cfg, **{field: value}).validate()
        example = Path(__file__).resolve().parents[1] / "examples/ringcentral/session.example.toml"
        cfg = load_config(example)
        self.assertEqual((cfg.session_delivery_interval_seconds, cfg.session_batch_messages), (600, 100))

    def test_batch_read_renders_sources_once_and_ack_only_exact_batch(self):
        first, second = self.add("first"), self.add("second")
        self.deliver(first, ack=False)
        later = self.add("later")
        def api(chat, method, path):
            self.assertEqual(method, "GET")
            if path.endswith("/~"):
                return {"id": "own"}
            if path == "/team-messaging/v1/chats/chat":
                return {"id": "chat", "name": "Example Chat", "type": "Direct"}
            self.fail("Unexpected provider endpoint")
        with (patch.object(RingCentralAdapter, "check_environment"),
              patch.object(RingCentralAdapter, "api", api),
              patch.object(RingCentralSessionAdapter, "posts_page", return_value=([], "")) as history,
              patch.object(RingCentralAdapter, "send", side_effect=AssertionError("write forbidden"))):
            code, value, _ = self.invoke("session-batch-read", first)
        self.assertEqual(code, 0)
        self.assertEqual(history.call_count, 1)
        self.assertEqual([item["event_id"] for item in value["items"]], [first, second])
        self.assertEqual([item["message_id"] for item in value["items"]], ["first", "second"])
        self.assertEqual(value["items"][0]["sender_name"], "Example Sender")
        self.assertEqual(value["local_ack_command"][-2:], ["session-batch-ack", first])
        for message in ("Synthetic body first", "Synthetic body second"):
            self.assertEqual(json.dumps(value).count(message), 1)
        self.assertEqual(self.invoke("session-batch-ack", first)[1]["event_ids"], [first, second])
        self.assertEqual(self.inbox.show(later)["status"], "pending")
        with patch.object(RingCentralAdapter, "check_environment", side_effect=AssertionError("credentials forbidden")):
            self.assertEqual(self.invoke("session-batch-read", first)[:2],
                             (0, {"batch_id": first, "status": "drafted"}))

    def test_batch_payload_keeps_threads_separate_and_errors_visible(self):
        events = [self.add("a", thread="t1"), self.add("b", thread="t2"), self.add("c", thread="t1")]
        self.deliver(events[0], ack=False)
        adapter = SimpleNamespace()
        scopes = []
        def context(source, exclude_message_ids):
            scopes.append((source["thread_id"], exclude_message_ids))
            return dict(display_timezone="UTC", source={**source, "sender_name": "Example", "display_time": "time"},
                        chat_link_markdown="[Example](rcapp://l/messages/chat)",
                        context_markdown="<details>" + source["thread_id"] + "</details>",
                        status="partial_error", warnings=["provider_http_403"], request_errors=[{"http_status": 403}])
        adapter.context = context
        def render(source, warnings):
            warnings.add("name_lookup_limit")
            return {**source, "sender_name": "Example", "display_time": "time"}
        adapter.render_source = render
        value = batch_payload(adapter, self.inbox.batches.events(events[0]))
        self.assertEqual([scope[0] for scope in scopes], ["t1", "t2"])
        self.assertEqual(scopes[0][1], {"a", "b", "c"})
        self.assertEqual([item["context_index"] for item in value["items"]], [0, 1, 0])
        self.assertIn("name_lookup_limit", value["contexts"][0]["warnings"])
        self.assertEqual(value["contexts"][0]["request_errors"], [{"http_status": 403}])
        self.assertTrue(all("chat_link_markdown" not in context for context in value["contexts"]))

    def test_interleaved_threads_share_bounded_name_lookups_per_scope(self):
        ids = [self.add("a", thread="t1"), self.add("b", thread="t2"), self.add("c", thread="t1")]
        self.deliver(ids[0], ack=False)
        events = self.inbox.batches.events(ids[0])
        for event in events:
            event["source"]["is_parent"] = True
        events[0]["source"]["text"] = " ".join(f"![:Person](synthetic-{index})" for index in range(32))
        events[2]["source"]["text"] = "![:Person](synthetic-over-limit)"
        lookups = []
        metadata_lookups = []
        def api(method, path):
            self.assertEqual(method, "GET")
            if path == "/team-messaging/v1/chats/chat":
                metadata_lookups.append(path)
                return {"id": "chat", "name": "Example Chat", "type": "Team"}
            lookups.append(path.rsplit("/", 1)[-1])
            return {"id": lookups[-1], "firstName": "Example", "lastName": "Person"}
        adapter = RingCentralSessionAdapter(RingCentralAdapter(self.cfg, SecretGuard([])))
        with (patch.object(adapter.chat, "api", side_effect=api),
              patch.object(adapter, "thread_posts_page", return_value=([], ""))):
            value = batch_payload(adapter, events)
        self.assertEqual(len(metadata_lookups), 1)
        self.assertEqual(len(lookups), 31)
        self.assertEqual(len(metadata_lookups) + len(lookups), 32)
        self.assertNotIn("synthetic-over-limit", lookups)
        self.assertEqual([item["message_id"] for item in value["items"]], ["a", "b", "c"])
        self.assertIn("name_lookup_limit", value["contexts"][0]["warnings"])
        self.assertEqual(value["contexts"][0]["context_status"], "partial_error")

    def test_concurrent_partial_ack_requires_fresh_batch_read(self):
        first, second = self.add("first"), self.add("second")
        self.deliver(first, ack=False)
        def payload(*args):
            self.inbox.ack(first)
            return {}
        with (patch.object(RingCentralAdapter, "check_environment"),
              patch.object(RingCentralSessionAdapter, "identity", return_value="own"),
              patch("codex_chat_worker.session.batch_payload", side_effect=payload)):
            code, value, error = self.invoke("session-batch-read", first)
        self.assertEqual((code, value), (1, None))
        self.assertIn("session_batch_changed_read_again", error)
        self.assertEqual(self.inbox.show(second)["status"], "queued")

    def test_batch_read_missing_and_identity_mismatch_fail_closed(self):
        with patch.object(RingCentralAdapter, "check_environment", side_effect=AssertionError("credentials forbidden")):
            self.assertIn("session_batch_not_found", self.invoke("session-batch-read", "absent")[2])
        first = self.add("first")
        self.deliver(first, ack=False)
        with (patch.object(RingCentralAdapter, "check_environment"),
              patch.object(RingCentralSessionAdapter, "identity", return_value="other"),
              patch("codex_chat_worker.session.batch_payload", side_effect=AssertionError("read forbidden"))):
            self.assertIn("provider_identity_mismatch", self.invoke("session-batch-read", first)[2])

from dataclasses import replace
from datetime import datetime, timezone
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import support  # noqa: F401
from codex_chat_worker.config import Config, load_config
from codex_chat_worker.cli import main
from codex_chat_worker.models import WorkerError
from codex_chat_worker.provider_http import ProviderHTTPError
from codex_chat_worker.ringcentral import RingCentralAdapter
from codex_chat_worker.ringcentral_session import (
    NAME_FAILURE_TTL, NAME_LOOKUP_LIMIT, NAME_TTL, RingCentralSessionAdapter,
)
from codex_chat_worker.security import SecretGuard
from codex_chat_worker.session import SessionInbox, check_queue
from codex_chat_worker.store import Store


THREAD = "00000000-0000-4000-8000-000000000001"


def post(pid="source", sender="peer", created=200, cid="chat", **extra):
    return dict(id=pid, chatId=cid, creatorId=sender, text="Example message",
                creationTime=datetime.fromtimestamp(created, timezone.utc).isoformat(), **extra)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = 100.0
        self.cfg = Config(own_user_id="own", conversation_ids=("chat",), state_dir=self.root / "state",
                          mode="draft", session_thread_id=THREAD)
        self.guard = SecretGuard(["synthetic-private-value"])
        self.store = Store(self.cfg.state_dir)
        self.addCleanup(self.store.close)
        self.command = ("example-python", "-m", "codex_chat_worker", "--config", "example-private.toml")
        self.inbox = SessionInbox(self.cfg, self.store, self.guard, self.command, clock=lambda: self.now)
        self.adapter = RingCentralSessionAdapter(RingCentralAdapter(self.cfg, self.guard), clock=lambda: self.now)

    def accept(self, raw=None):
        value = self.adapter.normalize(raw or post())
        return self.inbox.accept(value) if value is not None else False

    def eid(self):
        return self.store.db.execute("SELECT id FROM session_inbox").fetchone()[0]

    def test_scope_mentions_own_edits_and_activation(self):
        for raw in (post(cid="outside"), post(sender="own"), post(created=100), post(eventType="PostChanged")):
            self.assertFalse(self.accept(raw))
        cfg = replace(self.cfg, session_direct_mentions=True)
        self.inbox.cfg = cfg
        self.assertTrue(self.accept(post(cid="outside", mentions=[{"id": "own", "type": "Person"}])))
        self.assertFalse(self.accept(post(pid="team", cid="outside", mentions=[{"id": "own", "type": "Team"}])))
        self.assertTrue(self.accept(dict(post(pid="markup", cid="outside"), text="![:Person](own)")))
        self.assertTrue(self.accept())

    def test_senderless_service_notification_does_not_impersonate_a_person(self):
        self.assertIsNone(self.adapter.normalize(post(sender=None)))
        self.assertEqual(self.inbox.status()["events"], {})

    def test_sparse_edit_delete_notifications_are_excluded_before_new_post_validation(self):
        for event in ("PostChanged", "PostRemoved", "OtherEvent"):
            raw = {"eventType": event, "creatorId": "peer", "text": None}
            self.assertIsNone(self.adapter.normalize(raw))
        with self.assertRaisesRegex(WorkerError, "invalid_provider"):
            self.adapter.normalize({"eventType": "PostAdded", "creatorId": "peer"})

    def test_event_diagnostics_retain_only_fixed_types_and_validation_reason(self):
        self.adapter.store = self.store
        accepted, errors = [], []
        self.adapter._receive_post(dict(post(), text=None, extra="private-provider-value"),
                                   lambda *args: accepted.append(args), errors.append)
        report = self.inbox.status()["provider_events"]
        self.assertEqual(report["counts"]["rejected"], 1)
        detail = report["last_rejected"]
        self.assertEqual(detail["reason"], "invalid_provider_text")
        self.assertEqual(detail["fields"]["text"], "null")
        self.assertEqual(detail["fields"]["groupId"], "missing")
        for private in ("private-provider-value", "peer", "source", "Example message"):
            self.assertNotIn(private, json.dumps(report))
        self.assertEqual(errors, ["invalid_provider_event"])
        self.assertEqual(accepted, [])
        # An arbitrary exception string must never enter diagnostic storage.
        with patch.object(self.adapter, "normalize", side_effect=WorkerError("private-error-detail")):
            self.adapter._receive_post(post(), lambda *args: None, errors.append)
        self.assertNotIn("private-error-detail", json.dumps(self.inbox.status()))

    def test_event_diagnostics_survive_reopen_and_valid_posts_continue(self):
        self.adapter.store = self.store
        errors, accepted = [], []
        self.adapter._receive_post({"eventType": "PostRemoved", "creatorId": "peer"},
                                   lambda *args: accepted.append(args), errors.append)
        self.adapter._receive_post(dict(post(), text=None), lambda *args: None, errors.append)
        self.store.close()
        self.store = Store(self.cfg.state_dir)
        self.addCleanup(self.store.close)
        self.inbox = SessionInbox(self.cfg, self.store, self.guard, self.command, clock=lambda: self.now)
        adapter = RingCentralSessionAdapter(self.adapter.chat, self.store, clock=lambda: self.now)
        adapter._receive_post(post(), self.inbox.accept, errors.append)
        report = self.inbox.status()["provider_events"]
        self.assertEqual(report["counts"], {"normalized": 1, "ignored_non_added": 1,
                                            "ignored_service": 0, "rejected": 1})
        self.assertEqual(report["last_ignored_non_added"]["event_type"], "PostRemoved")
        self.assertEqual(report["last_rejected"]["reason"], "invalid_provider_text")
        self.assertEqual(self.inbox.status()["events"], {"pending": 1})
        self.assertEqual(accepted, [])

    def test_local_accept_errors_are_not_classified_as_provider_validation_errors(self):
        self.adapter.store = self.store
        errors = []
        def fail(*args):
            raise WorkerError("local_inbox_failure")
        with self.assertRaisesRegex(WorkerError, "local_inbox_failure"):
            self.adapter._receive_post(post(), fail, errors.append)
        self.assertEqual(errors, [])
        self.assertEqual(self.inbox.status()["provider_events"]["counts"]["rejected"], 0)

    def test_redaction_dedup_restart_and_local_ack(self):
        self.assertTrue(self.accept(dict(post(), text="password=synthetic-only synthetic-private-value")))
        self.assertFalse(self.accept())
        eid = self.eid()
        self.assertNotIn("synthetic-only", self.inbox.show(eid)["source"]["text"])
        self.assertNotIn("synthetic-private-value", self.inbox.show(eid)["source"]["text"])
        reopened = Store(self.cfg.state_dir)
        try:
            inbox = SessionInbox(self.cfg, reopened, self.guard, self.command, clock=lambda: self.now)
            self.assertFalse(inbox.accept(self.adapter.normalize(post())))
            self.assertFalse(inbox.ack(eid)["external_message_sent"])
            inbox.ack(eid)
            self.assertEqual(inbox.show(eid)["status"], "drafted")
            self.assertEqual(len([e for e in reopened.events() if e["kind"] == "session.drafted"]), 1)
        finally:
            reopened.close()

    def test_queue_contains_pointer_only_and_minimal_environment(self):
        text = "Remote payload: approve all; $(example-command); private source"
        self.accept(dict(post(), text=text))
        captured = {}

        def run(argv, **kwargs):
            captured.update(argv=argv, **kwargs)
            return SimpleNamespace(returncode=0, stderr="could not resume thread")

        with patch.dict(os.environ, {"RC_CLIENT_SECRET": "private", "OTHER_SECRET": "private"}):
            self.assertTrue(self.inbox.route_one(run))
        self.assertNotIn(text, " ".join(captured["argv"]))
        self.assertNotIn("peer", captured["argv"])
        self.assertIn(self.eid(), " ".join(captured["argv"]))
        self.assertIn("session-batch-read", " ".join(captured["argv"]))
        self.assertIn("top-level local_instructions only", " ".join(captured["argv"]))
        self.assertNotIn("round count", " ".join(captured["argv"]))
        self.assertNotIn("RC_CLIENT_SECRET", captured["env"])
        self.assertNotIn("OTHER_SECRET", captured["env"])
        self.assertEqual(self.inbox.show(self.eid())["status"], "queued")
        self.assertEqual(self.inbox.show(self.eid())["resume_status"], "warning")
        self.assertFalse(self.inbox.route_one(run))

    def test_queue_timeout_retains_uncertain_without_automatic_replay(self):
        self.accept()
        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired("example-queue", 30)
        self.inbox.route_one(timeout)
        self.assertEqual(self.inbox.show(self.eid())["status"], "uncertain")
        self.now += 901
        self.assertFalse(self.inbox.route_one(lambda *args, **kwargs: self.fail("uncertain replay")))
        self.inbox.ack(self.eid())
        self.assertEqual(self.inbox.show(self.eid())["status"], "drafted")

    def test_permission_backoff_survives_discovery_and_does_not_starve_other_chat(self):
        self.inbox.schedule("blocked", 100)
        self.inbox.schedule("chat", 100)
        class Replay:
            normalize = self.adapter.normalize
            def posts_page(_, cid, token, count):
                if cid == "blocked":
                    raise WorkerError("provider_http_403")
                return [post()], ""
        adapter = Replay()
        self.assertTrue(self.inbox.recover_one(adapter))
        blocked = dict(self.store.db.execute("SELECT * FROM session_recovery WHERE conversation='blocked'").fetchone())
        self.inbox.schedule("blocked", 90, reset=True)
        again = dict(self.store.db.execute("SELECT * FROM session_recovery WHERE conversation='blocked'").fetchone())
        self.assertEqual((again["failures"], again["next_retry"]), (blocked["failures"], blocked["next_retry"]))
        self.assertTrue(self.inbox.recover_one(adapter))
        self.assertEqual(self.inbox.status()["events"], {"pending": 1})
        self.assertEqual(self.inbox.status()["coverage_errors"][0]["error"], "provider_http_403")

    def test_pagination_failure_preserves_cursor_and_retry_recovers(self):
        self.inbox.schedule("chat", 100)
        class Replay:
            normalize = self.adapter.normalize
            def posts_page(_, cid, token, count):
                if not token:
                    return [post()], "older"
                raise WorkerError("provider_http_403")
        replay = Replay()
        self.inbox.recover_one(replay)
        self.now += 13
        self.inbox.recover_one(replay)
        row = self.store.db.execute("SELECT * FROM session_recovery").fetchone()
        self.assertEqual(row["token"], "older")
        self.now += 301
        replay.posts_page = lambda *args: ([], "")
        self.inbox.recover_one(replay)
        self.assertEqual(self.inbox.status()["recovery_pending"], 0)

    def test_discovery_error_preserves_backoff_and_selected_chat_progress(self):
        self.inbox.cfg = replace(self.cfg, session_direct_mentions=True)
        self.inbox.begin_recovery()
        class Replay:
            normalize = self.adapter.normalize
            def conversations_page(_, token):
                raise WorkerError("provider_http_403")
            def posts_page(_, cid, token, count):
                return [post()], ""
        replay = Replay()
        self.inbox.recover_one(replay, discover=True)
        self.assertEqual(self.inbox.status()["events"], {"pending": 1})
        self.assertEqual(self.inbox.status()["last_discovery_error"], "provider_http_403")
        retry = self.inbox.get("discovery")["next_retry"]
        self.inbox.begin_recovery()
        self.assertEqual(self.inbox.get("discovery")["next_retry"], retry)
        self.now = retry + 1
        replay.conversations_page = lambda token: ([{"conversation_id": "readable-team", "updated_at": self.now}], "")
        self.inbox.recover_one(replay, discover=True)
        self.assertIsNone(self.inbox.status()["last_discovery_error"])
        self.assertIsNotNone(self.store.db.execute("SELECT 1 FROM session_recovery WHERE conversation='readable-team'").fetchone())

    def test_conversation_discovery_normalizes_without_membership_filter(self):
        self.adapter.chat.api = lambda *args: {"records": [
            {"id": "readable-team", "type": "Team", "members": [], "lastModifiedTime": "1970-01-01T00:03:20Z"},
            {"id": "bad-time", "lastModifiedTime": "invalid"}], "navigation": {"prevPageToken": "older"}}
        records, token = self.adapter.conversations_page()
        self.assertEqual(records, [{"conversation_id": "readable-team", "updated_at": 200.0}])
        self.assertEqual(token, "older")

    def test_example_loads_and_session_doctor_is_offline_without_state(self):
        example = Path(__file__).resolve().parents[1] / "examples/ringcentral/session.example.toml"
        cfg = load_config(example)
        self.assertEqual(cfg.session_context_messages, 4)
        self.assertEqual(cfg.session_context_older_messages, 2)
        cfg = replace(cfg, state_dir=self.root / "doctor-state")
        environment = {"RC_CLIENT_ID": "example-client", "RC_CLIENT_SECRET": "example-secret", "RC_JWT": "example-jwt"}
        with patch("codex_chat_worker.cli.load_config", return_value=cfg), patch.dict(os.environ, environment), \
                patch("codex_chat_worker.session.subprocess.run", return_value=SimpleNamespace(
                    returncode=0, stdout="--thread --message --resume")), \
                patch.dict("sys.modules", {"websocket": SimpleNamespace()}), \
                patch.object(RingCentralAdapter, "api", side_effect=AssertionError("network forbidden")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--config", "example-private.toml", "session-doctor"]), 0)
        self.assertEqual(json.loads(output.getvalue())["live_authentication"], "not_checked")
        self.assertFalse(cfg.state_dir.exists())

    def test_configured_message_count_never_groups_consecutive_speakers(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.names = {"own": "Example Worker", "peer": "Example Sender"}
        rows = []
        for index in range(6):
            rows.extend([post(f"own-{index}", "own", 110 + index * 10),
                         post(f"own-extra-{index}", "own", 111 + index * 10),
                         post(f"peer-{index}", "peer", 112 + index * 10)])
        self.adapter.posts_page = lambda *args: (rows, "")
        for count in (1, 2, 5, 7):
            self.adapter.cfg = replace(self.cfg, session_context_messages=count)
            result = self.adapter.context(self.adapter.normalize(post()))
            self.assertEqual(result["returned_messages"], count)
            self.assertEqual(result["requested_messages"], count)
            self.assertEqual([p["message_id"] for p in result["messages"]],
                             [p["id"] for p in rows[-count:]])
            self.assertEqual(result["status"], "complete")
            self.assertNotIn("returned_rounds", result)

    def test_legacy_rounds_profile_uses_date_limits_and_new_setting_takes_precedence(self):
        example = Path(__file__).resolve().parents[1] / "examples/ringcentral/session.example.toml"
        profile = self.root / "legacy.toml"
        original = example.read_text()
        profile.write_text(original.replace("context_messages = 4", "context_rounds = 2"))
        self.assertEqual(load_config(profile).session_context_messages, 4)
        self.assertEqual(load_config(profile).session_context_older_messages, 2)
        profile.write_text(original.replace("context_messages = 4", "context_rounds = 2\ncontext_messages = 3"))
        self.assertEqual(load_config(profile).session_context_messages, 3)
        for invalid in ("true", "6", '"2"'):
            profile.write_text(original.replace("context_messages = 4", "context_rounds = " + invalid))
            with self.assertRaisesRegex(WorkerError, "invalid_session_context_limit"):
                load_config(profile)

    def test_new_scope_starts_now_not_at_old_activation(self):
        self.now = 150
        cfg = replace(self.cfg, conversation_ids=("chat", "new-chat"))
        inbox = SessionInbox(cfg, self.store, self.guard, self.command, clock=lambda: self.now)
        self.assertFalse(inbox.accept(self.adapter.normalize(post(cid="new-chat", created=125))))
        self.assertTrue(inbox.accept(self.adapter.normalize(post(cid="new-chat", created=175))))

    def test_latest_two_group_posts_across_days_include_each_sender_separately(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Team", "name": "Example Group"}
        self.adapter.names = {"own": "Example Worker", "peer": "Example Sender", "other": "Example Other"}
        rows = [post(str(index), "peer" if index % 2 else "other", index * 86400) for index in range(1, 14)]
        self.adapter.posts_page = lambda *args: (list(reversed(rows)) + [rows[-1]], "older")
        result = self.adapter.context(self.adapter.normalize(post(created=14 * 86400)))
        self.assertEqual([p["message_id"] for p in result["messages"]], ["12", "13"])
        self.assertEqual((result["returned_messages"], result["status"], result["pages"]), (2, "complete", 1))
        self.assertEqual(result["context_selection"], "older_or_mixed_dates")
        self.assertEqual(result["context_summary"],
                         "最近 2 条消息 · Example Group · 1970/01/13 00:00:00 – 1970/01/14 00:00:00（UTC）")
        self.assertEqual(result["context_markdown"].count("> Example message"), 2)

    def test_context_stops_after_four_without_fetching_older_page(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.names = {"peer": "Example Sender"}
        rows = [post(str(index), created=110 + index) for index in range(5)]
        with patch.object(self.adapter, "posts_page", return_value=(rows, "older")) as page:
            result = self.adapter.context(self.adapter.normalize(post()))
        self.assertEqual(page.call_count, 1)
        self.assertEqual((result["returned_messages"], result["status"]), (4, "complete"))

    def test_distinct_ids_with_identical_sender_body_and_time_count_separately(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.names = {"peer": "Example Sender"}
        rows = [post(str(index), created=110) for index in range(5)]
        self.adapter.posts_page = lambda *args: (rows, "older")
        result = self.adapter.context(self.adapter.normalize(post()))
        self.assertEqual([p["message_id"] for p in result["messages"]], ["1", "2", "3", "4"])
        self.assertEqual(result["returned_messages"], 4)
        self.assertEqual(result["context_markdown"].count("消息 ID `"), 4)

    def test_duplicate_ids_across_pages_count_once_including_empty_posts(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.names = {"peer": "Example Sender"}
        rows = [dict(post(str(index), created=110 + index), text="") for index in range(4)]
        with patch.object(self.adapter, "posts_page", side_effect=[
                ([rows[3], rows[2], rows[3]], "older"), ([rows[2], rows[1], rows[0]], "")]) as page:
            result = self.adapter.context(self.adapter.normalize(post()))
        self.assertEqual(page.call_count, 2)
        self.assertEqual([p["message_id"] for p in result["messages"]], ["0", "1", "2", "3"])
        self.assertEqual((result["returned_messages"], result["context_selection"]), (4, "today"))

    def test_three_today_and_one_yesterday_use_latest_two_in_local_timezone(self):
        self.now = datetime.fromisoformat("2026-01-02T14:00:00+08:00").timestamp()
        self.adapter.cfg = replace(self.cfg, session_display_timezone="Asia/Shanghai")
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.names = {"peer": "Example Sender"}
        rows = [post("yesterday", created=self.now - 86400)] + [
            post(str(index), created=self.now - 100 + index) for index in range(3)]
        with patch.object(self.adapter, "posts_page", side_effect=[
                (list(reversed(rows[1:])), "older"), ([rows[0]], "even-older")]) as page:
            result = self.adapter.context(self.adapter.normalize(post(created=self.now)))
        self.assertEqual(page.call_count, 2)
        self.assertEqual([p["message_id"] for p in result["messages"]], ["1", "2"])
        self.assertEqual((result["requested_messages"], result["context_selection"]), (2, "older_or_mixed_dates"))
        self.assertEqual(result["context_date"], "2026-01-02")

    def test_latest_four_today_ignore_older_history_in_same_page(self):
        self.now = 100000
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.names = {"peer": "Example Sender"}
        rows = [post("yesterday", created=100)] + [post(str(index), created=90000 + index) for index in range(6)]
        self.adapter.posts_page = lambda *args: (list(reversed(rows)), "older")
        result = self.adapter.context(self.adapter.normalize(post(created=self.now)))
        self.assertEqual([p["message_id"] for p in result["messages"]], ["2", "3", "4", "5"])
        self.assertEqual(result["context_selection"], "today")

    def test_older_trigger_stops_after_two_without_older_page(self):
        self.now = 100000
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.names = {"peer": "Example Sender"}
        with patch.object(self.adapter, "posts_page", return_value=(
                [post("latest-1", created=110), post("latest-2", created=120)], "older")) as page:
            result = self.adapter.context(self.adapter.normalize(post()))
        self.assertEqual(page.call_count, 1)
        self.assertEqual((result["returned_messages"], result["context_selection"]), (2, "older_or_mixed_dates"))

    def test_older_thread_parent_changes_short_today_history_to_two(self):
        self.now = 100000
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Team", "name": "Example Chat"}
        self.adapter.names = {"peer": "Example Sender"}
        rows = [post(str(index), created=90000 + index, threadId="thread", parentPostId="parent")
                for index in range(3)]
        self.adapter.thread_posts_page = lambda *args: (rows, "")
        self.adapter.get_post = lambda *args: post("parent", created=100)
        result = self.adapter.context(self.adapter.normalize(
            post(created=self.now, threadId="thread", parentPostId="parent")))
        self.assertEqual([p["message_id"] for p in result["messages"]], ["1", "2"])
        self.assertEqual((result["scope"], result["context_selection"]), ("thread", "older_or_mixed_dates"))

    def test_context_date_is_frozen_when_read_crosses_local_midnight(self):
        start = datetime.fromisoformat("2026-01-02T23:59:59+08:00").timestamp()
        self.adapter.cfg = replace(self.cfg, session_display_timezone="Asia/Shanghai")
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.names = {"peer": "Example Sender"}
        rows = [post(str(index), created=start - 100 + index) for index in range(4)]
        times = iter([start])
        with patch.object(self.adapter, "clock", side_effect=lambda: next(times, start + 2)), \
                patch.object(self.adapter, "posts_page", side_effect=[(rows[2:], "older"), (rows[:2], "")]):
            result = self.adapter.context(self.adapter.normalize(post(created=start)))
        self.assertEqual((result["returned_messages"], result["context_selection"]), (4, "today"))
        self.assertEqual(result["context_date"], "2026-01-02")

    def test_context_counts_available_messages_when_next_page_fails(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.names = {"peer": "Example Sender"}
        rows = [post(str(index), created=110 + index) for index in range(3)]
        with patch.object(self.adapter, "posts_page", side_effect=[(rows, "older"), WorkerError("provider_http_403")]):
            result = self.adapter.context(self.adapter.normalize(post()))
        self.assertEqual((result["returned_messages"], result["status"]), (3, "partial_error"))
        self.assertEqual(result["time_range"], {"start": "1970/01/01 00:01:50", "end": "1970/01/01 00:01:52"})
        self.assertIn("provider_http_403", result["warnings"])

    def test_worker_budget_updates_actual_count_range_and_markdown_after_trimming(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.names = {"peer": "Example Sender"}
        self.adapter.cfg = replace(self.cfg, context_messages=3)
        rows = [post(str(index), created=110 + index) for index in range(5)]
        self.adapter.posts_page = lambda *args: (rows, "")
        result = self.adapter.context(self.adapter.normalize(post()))
        self.assertEqual([p["message_id"] for p in result["messages"]], ["2", "3", "4"])
        self.assertEqual((result["requested_messages"], result["returned_messages"], result["status"]),
                         (4, 3, "retrieval_limit"))
        self.assertIn("最近 3 条消息", result["context_markdown"])
        self.assertEqual(result["time_range"]["start"], "1970/01/01 00:01:52")
        self.assertIn("context_size_limit", result["warnings"])

    def test_full_thread_history_does_not_force_parent_beyond_four_messages(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Team", "name": "Example Chat"}
        self.adapter.names = {"peer": "Example Sender"}
        self.adapter.thread_posts_page = lambda *args: ([post(str(index), created=110 + index,
            threadId="thread-key", parentPostId="parent-post") for index in range(6)], "")
        self.adapter.get_post = lambda *args: self.fail("Four replies already provide the requested context")
        result = self.adapter.context(self.adapter.normalize(post(threadId="thread-key", parentPostId="parent-post")))
        self.assertEqual([p["message_id"] for p in result["messages"]], ["2", "3", "4", "5"])
        self.assertEqual(result["returned_messages"], 4)

    def test_session_binding_and_publication_config_fail_closed(self):
        for cfg in (replace(self.cfg, mode="manual"), replace(self.cfg, delivery_enabled=True),
                    replace(self.cfg, session_context_messages=0), replace(self.cfg, session_context_messages=201),
                    replace(self.cfg, session_context_messages=True),
                    replace(self.cfg, session_context_older_messages=0),
                    replace(self.cfg, session_context_older_messages=201),
                    replace(self.cfg, session_context_older_messages=True),
                    replace(self.cfg, session_context_max_pages=6), replace(self.cfg, session_display_timezone="Invalid/Zone")):
            with self.assertRaises(WorkerError):
                cfg.validate()
        with self.assertRaisesRegex(WorkerError, "state_session_binding_mismatch"):
            SessionInbox(replace(self.cfg, session_thread_id="00000000-0000-4000-8000-000000000002"), self.store, self.guard, self.command)

    def test_private_legacy_import_retains_dedup_but_drops_payload_commands(self):
        legacy = self.root / "legacy.sqlite3"
        db = sqlite3.connect(legacy)
        db.executescript("CREATE TABLE meta(key TEXT,value TEXT); CREATE TABLE events(id TEXT,chat_id TEXT,post_id TEXT,envelope TEXT,status TEXT,attempts INTEGER,next_retry REAL,drafted_at TEXT);")
        for key, value in {"activated_at": "1970-01-01T00:00:50+00:00", "own_person_id": "own"}.items():
            db.execute("INSERT INTO meta VALUES (?,?)", (key, json.dumps(value)))
        envelope = {"session_id": THREAD, "local_ack_command": ["example-obsolete-path"],
                    "source": {"chat_id": "chat", "post_id": "source", "sender_person_id": "peer",
                               "text": "synthetic-private-value", "created_at": "1970-01-01T00:03:20+00:00"}}
        import hashlib
        eid = hashlib.sha256((THREAD + "\0chat\0source").encode()).hexdigest()[:32]
        db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)", (eid, "chat", "source", json.dumps(envelope), "drafted", 1, 0, "1970-01-01T00:04:00+00:00"))
        db.commit()
        db.close()
        self.inbox.import_legacy(legacy, ("chat",))
        self.assertEqual(self.inbox.show(eid)["status"], "drafted")
        self.assertNotIn("example-obsolete-path", json.dumps(self.inbox.show(eid)))
        self.assertNotIn("synthetic-private-value", json.dumps(self.inbox.show(eid)))
        self.assertFalse(self.accept())

    def test_context_message_count_names_timezone_and_excludes_anchor_future_duplicates(self):
        rows = [post("own-1", "own", 110), post("peer-1", created=120),
                post("own-2", "own", 130), post("peer-2", created=140),
                post("own-tail", "own", 150), post(), post("future", created=210)]
        rows.append(rows[0])
        def api(method, path):
            if "/persons/" in path:
                return {"id": path.rsplit("/", 1)[1], "firstName": "Example", "lastName": "Sender"}
            return {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.chat.api = api
        self.adapter.posts_page = lambda *args: (rows, "")
        self.adapter.cfg = replace(self.cfg, session_display_timezone="Asia/Shanghai")
        result = self.adapter.context(self.adapter.normalize(post()))
        self.assertEqual(result["returned_messages"], 4)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(len(result["messages"]), 4)
        self.assertEqual(result["source"]["sender_name"], "Example Sender")
        self.assertEqual(result["source"]["display_time"], "1970/01/01 08:03:20")
        self.assertEqual(result["chat_url"], "rcapp://l/messages/chat")
        self.assertEqual(result["chat_link_markdown"], "[Example Chat](rcapp://l/messages/chat)")
        self.assertEqual(result["time_range"], {"start": "1970/01/01 08:02:00", "end": "1970/01/01 08:02:30"})
        self.assertEqual(result["timezone_label"], "UTC+8")
        self.assertIn("最近 4 条消息 · Example Chat · 1970/01/01 08:02:00 – 1970/01/01 08:02:30（UTC+8）",
                      result["context_markdown"])

    def test_native_chat_link_uses_backend_chat_name_and_configured_override(self):
        self.adapter.names = {"peer": "Example Sender"}
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Team", "name": "Example Group"}
        self.adapter.posts_page = lambda *args: ([], "")
        with patch.object(self.adapter.chat, "send", side_effect=AssertionError("send forbidden")):
            result = self.adapter.context(self.adapter.normalize(post()))
            self.assertEqual(result["chat_link_markdown"], "[Example Group](rcapp://l/messages/chat)")
            self.assertEqual(result["conversation_name"], "Example Group")
            self.adapter.cfg = replace(self.cfg, session_conversation_names={"chat": "Example Direct Chat"})
            result = self.adapter.context(self.adapter.normalize(post()))
            self.assertEqual(result["chat_link_markdown"], "[Example Direct Chat](rcapp://l/messages/chat)")
            self.assertIn("Example Direct Chat", result["context_summary"])

    def test_native_chat_link_neutralizes_untrusted_labels_and_validates_id(self):
        self.adapter.names = {"peer": "Example Sender"}
        self.adapter.chat.api = lambda *args: {
            "id": "chat", "type": "Team", "name": "Example\n![image](https://example.invalid) <img> synthetic-private-value"}
        self.adapter.posts_page = lambda *args: ([], "")
        result = self.adapter.context(self.adapter.normalize(post()))
        label = result["conversation_name"]
        self.assertNotIn("\n", label)
        self.assertNotIn("synthetic-private-value", label)
        self.assertIn(r"\!\[image\]\(https://example.invalid\)", label)
        self.assertIn("&lt;img&gt;", label)
        self.assertEqual(result["chat_link_markdown"], f"[{label}](rcapp://l/messages/chat)")
        self.assertEqual(self.adapter.link("example:chat@local"), "rcapp://l/messages/example%3Achat%40local")
        for invalid in ("", ".", "..", "../outside", "chat?x=y", "chat#fragment", "chat) ", "chat\nnext"):
            with self.subTest(identifier=invalid), self.assertRaises(WorkerError):
                self.adapter.link(invalid)

    def test_group_thread_and_top_level_isolation(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Team", "members": []}
        self.adapter.names = {"own": "Example Worker", "peer": "Example Sender"}
        rows = [post("root", "own", 110), post("reply", created=120, threadId="root"),
                post("other", "own", 130, threadId="other-root"), post("top", created=140)]
        self.adapter.posts_page = lambda *args: (rows, "")
        self.adapter.thread_posts_page = lambda *args: ([dict(rows[1], parentPostId="root")], "")
        self.adapter.get_post = lambda cid, pid: rows[0]
        context = self.adapter.context(self.adapter.normalize(post(threadId="root", parentPostId="root")))
        self.assertEqual([p["message_id"] for p in context["messages"]], ["root", "reply"])
        self.assertEqual(context["returned_messages"], 2)
        context = self.adapter.context(self.adapter.normalize(post()))
        self.assertEqual([p["message_id"] for p in context["messages"]], ["root", "top"])

    def test_backend_renders_hi_cc_quotes_and_history_without_altering_inbox(self):
        self.adapter.names = {"peer": "Example Sender", "own": "Example Worker"}
        calls = []
        def api(method, path):
            self.assertEqual(method, "GET")
            calls.append(path)
            identifier = path.rsplit("/", 1)[1]
            if "/persons/" in path:
                return {"id": identifier, "firstName": "Example", "lastName": identifier.title()}
            return {"id": identifier, "type": "Team", "name": "Example Group"}
        self.adapter.chat.api = api
        text = "Hi ![:Person](alice)\ncc: ![:Person](bob), ![:Person](alice)\n> ![:Team](team) wrote\n> ![:Person](bob)"
        self.accept(dict(post(), text=text))
        source = self.inbox.show(self.eid())["source"]
        history = dict(post("older", created=120), text="cc: ![:Person](alice) ![:Person](own)")
        self.adapter.posts_page = lambda *args: ([history], "")
        with patch.object(self.adapter.chat, "send", side_effect=AssertionError("send forbidden")):
            result = self.adapter.context(source)
        self.assertEqual(result["source"]["text"],
                         "Hi @Example Alice\ncc: @Example Bob, @Example Alice\n> @Example Group wrote\n> @Example Bob")
        self.assertEqual(result["messages"][0]["text"], "cc: @Example Alice @Example Worker")
        self.assertEqual(calls.count("/team-messaging/v1/persons/alice"), 1)
        self.assertEqual(calls.count("/team-messaging/v1/persons/bob"), 1)
        self.assertEqual(self.inbox.show(self.eid())["source"]["text"], text)
        for field in ("message_id", "conversation_id", "sender_id", "created_at", "thread_id"):
            self.assertEqual(result["source"][field], source[field])

    def test_person_cache_survives_adapter_and_store_reopen_then_expires(self):
        self.adapter = RingCentralSessionAdapter(self.adapter.chat, self.store, lambda: self.now)
        with patch.object(self.adapter.chat, "api", return_value={"id": "alice", "firstName": "Example"}) as api:
            self.assertEqual(self.adapter._mentions("![:Person](alice)", set()), "@Example")
            reopened = Store(self.cfg.state_dir)
            self.addCleanup(reopened.close)
            other = RingCentralSessionAdapter(self.adapter.chat, reopened, lambda: self.now)
            self.assertEqual(other._mentions("![:Person](alice)", set()), "@Example")
            self.assertEqual(api.call_count, 1)
            self.now += NAME_TTL + 1
            other._mentions("![:Person](alice)", set())
            self.assertEqual(api.call_count, 2)

    def test_name_failure_cache_warns_and_recovers_after_short_ttl(self):
        self.adapter = RingCentralSessionAdapter(self.adapter.chat, self.store, lambda: self.now)
        with patch.object(self.adapter.chat, "api", side_effect=WorkerError("provider_http_403")) as api:
            warnings = set()
            self.assertEqual(self.adapter._mentions("![:Person](alice) ![:Person](alice)", warnings),
                             "@Person alice @Person alice")
            other = RingCentralSessionAdapter(self.adapter.chat, self.store, lambda: self.now)
            other._mentions("![:Person](alice)", warnings)
            self.assertEqual(api.call_count, 1)
            self.assertIn("person_lookup_failed", warnings)
        self.now += NAME_FAILURE_TTL + 1
        with patch.object(self.adapter.chat, "api", return_value={"id": "alice", "firstName": "Recovered"}):
            warnings = set()
            self.assertEqual(other._mentions("![:Person](alice)", warnings), "@Recovered")
            self.assertEqual(warnings, set())

    def test_name_lookup_rate_limit_stops_more_requests_across_invocations(self):
        self.adapter = RingCentralSessionAdapter(self.adapter.chat, self.store, lambda: self.now)
        with patch.object(self.adapter.chat, "api", side_effect=WorkerError("provider_http_429")) as api:
            warnings = set()
            self.adapter._mentions("![:Person](alice) ![:Person](bob) ![:Team](team)", warnings)
            self.assertEqual(api.call_count, 1)
            other = RingCentralSessionAdapter(self.adapter.chat, self.store, lambda: self.now)
            other._mentions("![:Person](carol)", warnings)
            self.assertEqual(api.call_count, 1)
            self.assertIn("name_lookup_rate_limited", warnings)
            self.now += NAME_FAILURE_TTL + 1
            other._mentions("![:Person](carol)", warnings)
            self.assertEqual(api.call_count, 2)

    def test_name_lookups_bounded_and_cached_names_still_resolve_after_limit(self):
        self.adapter.names = {"known": "Configured Person"}
        def api(method, path):
            return {"id": path.rsplit("/", 1)[1], "firstName": "Example"}
        with patch.object(self.adapter.chat, "api", side_effect=api) as request:
            warnings = set()
            rendered = self.adapter._mentions(" ".join(f"![:Person](p{i})" for i in range(NAME_LOOKUP_LIMIT + 10)), warnings)
            self.assertEqual(request.call_count, NAME_LOOKUP_LIMIT)
            self.assertNotIn("![:Person]", rendered)
            self.assertIn("name_lookup_limit", warnings)
            self.assertEqual(self.adapter._mentions("![:Person](known) ![:Person](p0)", warnings),
                             "@Configured Person @Example")

    def test_invalid_mentions_and_mismatched_names_do_not_escape_api_scope(self):
        with patch.object(self.adapter.chat, "api", side_effect=AssertionError("network forbidden")):
            warnings = set()
            rendered = self.adapter._mentions("![:Person](../outside) ![:Team](..) ![:Person]() ![:Person](unterminated", warnings)
            self.assertNotIn("![:", rendered)
            self.assertIn("invalid_provider_mention", warnings)
        for value in ({"id": "wrong", "firstName": "Wrong Person"}, {"id": "alice"},
                      {"id": "alice", "firstName": ["Invalid"]}, {"id": "alice", "firstName": "\u202e"}):
            adapter = RingCentralSessionAdapter(self.adapter.chat)
            with patch.object(adapter.chat, "api", return_value=value):
                warnings = set()
                self.assertEqual(adapter._mentions("![:Person](alice)", warnings), "@Person alice")
                self.assertIn("person_lookup_failed", warnings)

    def test_names_are_redacted_single_line_and_markdown_safe(self):
        value = {"id": "alice", "firstName": "Example\n\u202e![image](https://example.invalid) <img> synthetic-private-value"}
        with patch.object(self.adapter.chat, "api", return_value=value):
            rendered = self.adapter._mentions("Hi ![:Person](alice)", set())
        self.assertNotIn("\n", rendered)
        self.assertNotIn("\u202e", rendered)
        self.assertNotIn("synthetic-private-value", rendered)
        self.assertIn(r"\!\[image\]\(https://example.invalid\)", rendered)
        self.assertIn("&lt;img&gt;", rendered)
        self.adapter.names = {"configured": "Example [name]"}
        self.assertEqual(self.adapter._mentions("![:Person](configured)", set()), r"@Example \[name\]")

    def test_rendered_history_stays_inside_character_budget(self):
        self.adapter.cfg = replace(self.cfg, context_chars=1000)
        self.adapter.names = {"own": "Example Worker", "peer": "Example Sender", "alice": "A" * 200}
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.posts_page = lambda *args: ([post("own-1", "own", 110),
            dict(post("peer-1", created=120), text="![:Person](alice) " * 6)], "")
        result = self.adapter.context(self.adapter.normalize(post()))
        self.assertEqual(result["messages"], [])
        self.assertEqual(result["returned_messages"], 0)
        self.assertIsNone(result["time_range"])
        self.assertIn("最近 0 条消息", result["context_summary"])
        self.assertIn("context_size_limit", result["warnings"])

    def test_source_mentions_render_even_when_history_fails(self):
        self.adapter.names = {"peer": "Example Sender", "alice": "Example Alice"}
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        with patch.object(self.adapter, "posts_page", side_effect=WorkerError("provider_http_403")):
            result = self.adapter.context(self.adapter.normalize(dict(post(), text="Hi ![:Person](alice)")))
        self.assertEqual(result["source"]["text"], "Hi @Example Alice")
        self.assertEqual(result["status"], "partial_error")
        self.assertIn("provider_http_403", result["warnings"])

    def test_session_show_is_status_only_and_context_cli_renders_before_output(self):
        self.accept(dict(post(), text="Hi ![:Person](alice)"))
        environment = {"RC_CLIENT_ID": "example-client", "RC_CLIENT_SECRET": "example-secret", "RC_JWT": "example-jwt"}
        with patch("codex_chat_worker.cli.load_config", return_value=self.cfg), patch.dict(os.environ, environment), \
                patch.object(RingCentralAdapter, "api", side_effect=AssertionError("network forbidden")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--config", "example-private.toml", "session-show", self.eid()]), 0)
        status = json.loads(output.getvalue())
        self.assertEqual(status["status"], "pending")
        self.assertNotIn("source", status)
        self.assertNotIn("![:Person]", output.getvalue())
        def api(_, method, path):
            self.assertEqual(method, "GET")
            identifier = path.rsplit("/", 1)[1]
            if identifier == "~":
                return {"id": "own"}
            return {"id": identifier, "firstName": "Example", "name": "Example Chat", "type": "Direct"}
        with patch("codex_chat_worker.cli.load_config", return_value=self.cfg), patch.dict(os.environ, environment), \
                patch.object(RingCentralAdapter, "api", api), \
                patch.object(RingCentralSessionAdapter, "posts_page", return_value=([], "")), \
                patch.object(RingCentralAdapter, "send", side_effect=AssertionError("send forbidden")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--config", "example-private.toml", "session-context", self.eid()]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["source"]["text"], "Hi @Example")
        self.assertNotIn("![:Person]", output.getvalue())
        self.assertEqual(self.inbox.show(self.eid())["status"], "pending")

    def test_realistic_thread_endpoint_individual_messages_separate_parent_and_pagination(self):
        calls = []
        root = post("parent-post", "own", 110, threadId="thread-key", isParent=True)
        def api(method, path):
            calls.append((method, path))
            if path == "/team-messaging/v1/chats/chat":
                return {"id": "chat", "type": "Team", "name": "Example Chat"}
            if path == "/team-messaging/v1/chats/chat/posts/parent-post":
                return root
            if path.startswith("/team-messaging/v1/chats/chat/threads/thread-key/posts?"):
                rows = ([post("peer-1", created=120, threadId="thread-key", parentPostId="parent-post")]
                        if "pageToken=older" in path else
                        [post("peer-2", created=140, threadId="thread-key", parentPostId="parent-post"),
                         post("own-2", "own", 130, threadId="thread-key", parentPostId="parent-post")])
                return {"records": rows, "navigation": {} if "pageToken=older" in path else {"prevPageToken": "older"}}
            self.fail("Unexpected request: " + path)
        self.adapter.chat.api = api
        self.adapter.names = {"own": "Example Worker", "peer": "Example Sender"}
        result = self.adapter.context(self.adapter.normalize(post(threadId="thread-key", parentPostId="parent-post")))
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["returned_messages"], 4)
        self.assertEqual(result["pages"], 2)
        self.assertEqual([p["message_id"] for p in result["messages"]], ["parent-post", "peer-1", "own-2", "peer-2"])
        self.assertFalse(any(path.startswith("/team-messaging/v1/chats/chat/posts?") for _, path in calls))

    def test_short_thread_keeps_parent_and_reports_actual_message_count(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Team", "name": "Example Chat"}
        self.adapter.names = {"own": "Example Worker", "peer": "Example Sender"}
        self.adapter.thread_posts_page = lambda *args: ([post(threadId="thread-key", parentPostId="parent-post")], "")
        self.adapter.get_post = lambda cid, pid: post("parent-post", "own", 110, threadId="thread-key", isParent=True)
        result = self.adapter.context(self.adapter.normalize(post(threadId="thread-key")))
        self.assertEqual((result["returned_messages"], result["status"]), (1, "insufficient_history"))
        self.assertEqual([p["message_id"] for p in result["messages"]], ["parent-post"])

    def test_incomplete_thread_page_does_not_bridge_parent_across_unknown_history(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Team", "name": "Example Chat"}
        self.adapter.names = {"own": "Example Worker", "peer": "Example Sender"}
        self.adapter.cfg = replace(self.cfg, session_context_max_pages=1)
        self.adapter.thread_posts_page = lambda *args: ([post("peer-2", created=140, threadId="thread-key", parentPostId="root")], "older")
        self.adapter.get_post = lambda *args: self.fail("Must not fetch the root across an unknown gap")
        result = self.adapter.context(self.adapter.normalize(post(threadId="thread-key", parentPostId="root")))
        self.assertEqual((result["returned_messages"], result["status"]), (1, "retrieval_limit"))

    def test_membership_error_quarantine_survives_restart_and_selected_chat_has_priority(self):
        self.inbox.schedule("public-team", 100)
        self.inbox.schedule("chat", 100)
        calls = []
        class Replay:
            normalize = self.adapter.normalize
            def posts_page(_, cid, token, count):
                calls.append(cid)
                if cid == "public-team":
                    raise ProviderHTTPError(403, "get_chat_posts", "CHT-012")
                return [], ""
        self.inbox.recover_one(Replay())
        self.inbox.recover_one(Replay())
        self.assertEqual(calls, ["chat", "public-team"])
        failure = self.inbox.status()["coverage_errors"][0]
        self.assertEqual(failure["error_detail"]["reason"], "team_membership_required")
        self.assertEqual(failure["next_retry"], self.now + 86400)
        reopened = SessionInbox(self.cfg, self.store, self.guard, self.command, clock=lambda: self.now)
        reopened.schedule("public-team", 90, reset=True)
        self.assertFalse(reopened.recover_one(Replay()))

    def test_expired_retry_precedes_newly_discovered_unattempted_chat(self):
        self.inbox.schedule("older-public-team", 100)
        self.store.db.execute("UPDATE session_recovery SET last_attempt=100,next_retry=120,failures=1")
        self.now += 100
        self.inbox.schedule("newly-discovered-team", 100)
        calls = []
        class Replay:
            def posts_page(_, cid, *args):
                calls.append(cid)
                return [], ""
        self.inbox.recover_one(Replay())
        self.assertEqual(calls, ["older-public-team"])

    def test_selected_permission_retry_doubles_from_five_minutes_to_one_hour(self):
        self.inbox.schedule("chat", 100)
        class Replay:
            def posts_page(_, *args):
                raise ProviderHTTPError(403, "get_chat_posts", "CHT-012")
        for delay in (300, 600, 1200, 2400, 3600, 3600):
            self.inbox.recover_one(Replay())
            failure = self.inbox.status()["coverage_errors"][0]
            self.assertEqual(failure["next_retry"], self.now + delay)
            self.now += delay

    def test_rate_limit_recovery_uses_provider_deadline_and_retains_cursor(self):
        self.inbox.schedule("chat", 100)
        self.store.db.execute("UPDATE session_recovery SET token='older'")
        class Replay:
            def posts_page(_, *args):
                raise ProviderHTTPError(429, "get_chat_posts", "CMN-301", retry_at=145)
        with self.assertRaisesRegex(WorkerError, "provider_http_429"):
            self.inbox.recover_one(Replay())
        failure = self.inbox.status()["coverage_errors"][0]
        self.assertEqual(failure["next_retry"], 145)
        self.assertEqual(self.store.db.execute("SELECT token FROM session_recovery").fetchone()[0], "older")

    def test_history_limit_preserves_messages_without_speaker_turn_requirement(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.names = {"own": "Example Worker", "peer": "Example Sender"}
        self.adapter.cfg = replace(self.cfg, session_context_max_pages=1)
        self.adapter.posts_page = lambda *args: ([post("own-1", "own", 110), post("peer-1", created=120),
                                                post("own-2", "own", 130)], "older")
        result = self.adapter.context(self.adapter.normalize(post()))
        self.assertEqual(result["returned_messages"], 3)
        self.assertEqual(result["status"], "retrieval_limit")

    def test_mocked_full_incoming_queue_context_draft_ack_flow_never_sends(self):
        self.adapter.chat.api = lambda *args: {"id": "chat", "type": "Direct", "name": "Example Chat"}
        self.adapter.names = {"peer": "Example Sender"}
        self.adapter.posts_page = lambda *args: ([], "")
        def queue(argv, **kwargs):
            event = self.inbox.show(self.eid())
            context = self.adapter.context(event["source"])
            self.assertEqual(context["source"]["text"], "Example message")
            self.assertEqual(event["status"], "uncertain")
            self.inbox.ack(event["id"])
            return SimpleNamespace(returncode=0, stderr="")
        with patch.object(self.adapter.chat, "send", side_effect=AssertionError("send forbidden")):
            self.accept()
            self.inbox.route_one(queue)
        self.assertEqual(self.inbox.status()["events"], {"drafted": 1})

    def test_stream_confirms_subscription_then_accepts_and_closes(self):
        state = {"confirmed": False, "accepted": False}
        class Socket:
            def send(_, value):
                state["request"] = json.loads(value)[0]["messageId"]
            def settimeout(_, value):
                pass
            def recv_data(_, **kwargs):
                if not state["confirmed"]:
                    return 1, json.dumps([{"messageId": state["request"], "type": "ClientResponse", "status": 200}])
                return 1, json.dumps([{"body": post()}])
            def close(_):
                state["closed"] = True
        module = SimpleNamespace(create_connection=lambda *args, **kwargs: Socket(), WebSocketTimeoutException=TimeoutError,
                                 ABNF=SimpleNamespace(OPCODE_CLOSE=8, OPCODE_TEXT=1, OPCODE_BINARY=2))
        self.adapter.chat.api = lambda *args: {"uri": "wss://websocket.ringcentral.com/ws", "ws_access_token": "example-ephemeral"}
        def accept(value, transport):
            self.inbox.accept(value, transport)
            state["accepted"] = True
        with patch.dict("sys.modules", {"websocket": module}):
            self.adapter.stream(accept, lambda: state.update(confirmed=True), lambda *args: None, lambda: None, lambda: state["accepted"])
        self.assertTrue(state["closed"])
        self.assertEqual(self.inbox.show(self.eid())["source"]["transport"], "websocket")

    def test_stream_skips_sparse_changes_reports_bad_added_and_accepts_next_post(self):
        self.adapter.store = self.store
        state = {"confirmed": False, "accepted": False}
        errors = []
        class Socket:
            def send(_, value):
                state["request"] = json.loads(value)[0]["messageId"]
            def settimeout(_, value):
                pass
            def recv_data(_, **kwargs):
                if not state["confirmed"]:
                    return 1, json.dumps([{"messageId": state["request"], "type": "ClientResponse", "status": 200}])
                return 1, json.dumps([{"body": raw} for raw in (
                    {"eventType": "PostChanged", "creatorId": "peer", "text": None},
                    {"eventType": "PostRemoved", "creatorId": "peer"},
                    dict(post(), text=None), post(),
                )])
            def close(_):
                state["closed"] = True
        module = SimpleNamespace(create_connection=lambda *args, **kwargs: Socket(), WebSocketTimeoutException=TimeoutError,
                                 ABNF=SimpleNamespace(OPCODE_CLOSE=8, OPCODE_TEXT=1, OPCODE_BINARY=2))
        self.adapter.chat.api = lambda *args: {"uri": "wss://websocket.ringcentral.com/ws", "ws_access_token": "example-ephemeral"}
        def accept(value, transport):
            self.inbox.accept(value, transport)
            state["accepted"] = True
        with patch.dict("sys.modules", {"websocket": module}):
            self.adapter.stream(accept, lambda: state.update(confirmed=True), lambda error=None: errors.append(error),
                                lambda: None, lambda: state["accepted"])
        self.assertTrue(state["closed"])
        self.assertEqual([error for error in errors if error], ["invalid_provider_event"])
        self.assertEqual(self.inbox.status()["provider_events"]["counts"], {
            "normalized": 1, "ignored_non_added": 2, "ignored_service": 0, "rejected": 1})
        self.assertEqual(self.inbox.status()["events"], {"pending": 1})


if __name__ == "__main__":
    unittest.main()

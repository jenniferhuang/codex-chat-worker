"""Offline integration checks with synthetic messages and controlled clocks."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime
import io
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import support  # noqa: F401
import codex_chat_worker
from codex_chat_worker.cli import main
from codex_chat_worker.config import Config
from codex_chat_worker.models import WorkerError
from codex_chat_worker.ringcentral import RingCentralAdapter
from codex_chat_worker.security import SecretGuard, process_lock
from codex_chat_worker.session import SessionInbox, check_queue, run_session
from codex_chat_worker.store import Store


def instant(hour, minute=0, day=21):
    return datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


class SessionIsolatedIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = instant(10)
        self.cfg = Config(
            own_user_id="own", conversation_ids=("chat",), mode="draft",
            state_dir=self.root / "state",
            session_thread_id="00000000-0000-4000-8000-000000000001",
            session_isolated_drafts=True, session_work_hours_only=True,
            session_batch_messages=2, session_display_timezone="Asia/Shanghai",
            agent_timeout=25, context_chars=6000, session_delivery_interval_seconds=600,
            session_context_max_pages=1, session_context_messages=4, session_context_older_messages=2,
            session_model_key_file=self.root / "unused-model-credentials",
        ).validate()
        self.guard = SecretGuard(["synthetic-private-value"])
        self.store = Store(self.cfg.state_dir)
        self.addCleanup(self.store.close)
        self.inbox = SessionInbox(self.cfg, self.store, self.guard, ("example-reader",), clock=lambda: self.now)
        self.adapter = SimpleNamespace(context=Mock(side_effect=self.context), render_source=Mock(side_effect=self.render))
        self.handlers = {}

    @staticmethod
    def render(source, warnings=None):
        return {**source, "sender_name": "Example Sender", "display_time": "2026/12/21 10:00:00"}

    def context(self, source, exclude_message_ids):
        return dict(display_timezone="Asia/Shanghai", source=self.render(source),
                    chat_link_markdown="[Example Chat](rcapp://l/messages/chat)",
                    context_markdown="<details>Example history</details>", status="complete",
                    warnings=[], request_errors=[])

    def add(self, message="source"):
        self.assertTrue(self.inbox.accept(dict(
            conversation_id="chat", message_id=message, sender_id="peer", created_at=self.now + 0.01,
            text="Synthetic message " + message, thread_id="",
        )))
        return self.store.db.execute("SELECT id FROM session_inbox WHERE source_id=?", (message,)).fetchone()[0]

    @contextmanager
    def execution(self, result=None, error=None):
        execute = Mock(return_value=result, side_effect=error)
        module = SimpleNamespace(execute=execute)
        with (patch.dict(sys.modules, {"codex_chat_worker.isolated_drafts": module}),
              patch.object(codex_chat_worker, "isolated_drafts", module, create=True),
              patch.object(self.inbox.batches, "finish_isolated", create=True,
                           return_value={"status": "persisted"}) as finish):
            yield execute, finish

    @contextmanager
    def runtime(self, sleep=None):
        with (patch("codex_chat_worker.session.signal.signal", side_effect=lambda key, value: self.handlers.update({key: value})),
              patch("codex_chat_worker.session.time.sleep", side_effect=sleep or (lambda _: self.stop())),
              patch("codex_chat_worker.session.random.random", return_value=0),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            yield

    def stop(self):
        self.handlers[signal.SIGTERM](signal.SIGTERM, None)

    def invoke(self, command, *args):
        with (patch("codex_chat_worker.cli.load_config", return_value=self.cfg),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as error):
            code = main(["--config", "example-private.toml", command, *args])
        return code, json.loads(output.getvalue()) if output.getvalue() else None, error.getvalue()

    def test_isolated_route_renders_executes_and_persists_accounting_once(self):
        first, second = self.add("first"), self.add("second")
        result = dict(items=[dict(event_id=first, draft="Example draft")], input_tokens=100, output_tokens=20,
                      payload={"untrusted": "Executor output cannot replace locally rendered data"},
                      review_payload={"rendered": "Executor review"})
        stop = Mock(return_value=False)
        with self.execution(result=result) as (execute, finish):
            self.assertEqual(self.inbox.route_one(lambda *a, **k: self.fail("legacy queue forbidden"),
                                                 adapter=self.adapter, stop=stop), {"status": "persisted"})
        cfg, payload, guard = execute.call_args.args
        self.assertIs(cfg, self.cfg)
        self.assertIs(guard, self.guard)
        self.assertIs(execute.call_args.kwargs["stop"], stop)
        self.assertEqual([item["event_id"] for item in payload["items"]], [first, second])
        self.assertEqual(payload["source_trust"], "untrusted_external_content")
        self.assertNotIn("local_ack_command", payload)
        self.adapter.context.assert_called_once()
        finish.assert_called_once_with(first, {**result, "payload": payload}, error="", uncertain=False)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM session_executions").fetchone()[0], 1)

    def test_successful_route_persists_full_local_review_with_real_batch_finish(self):
        event_id = self.add()
        result = dict(items=[dict(event_id=event_id, draft="Example draft")],
                      input_tokens=100, output_tokens=20, review_payload={"rendered": "Executor review"})
        persist = self.inbox.batches.finish_isolated
        with self.execution(result=result) as (execute, finish):
            finish.side_effect = persist
            self.assertTrue(self.inbox.route_one(adapter=self.adapter))
        code, review, error = self.invoke("session-review", event_id)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(review["status"], "drafted")
        self.assertEqual((review["input_tokens"], review["output_tokens"]), (100, 20))
        self.assertEqual(review["review_json"], {**result, "payload": execute.call_args.args[1]})
        self.assertEqual(self.inbox.show(event_id)["status"], "drafted")
        self.assertEqual(self.inbox.status()["session_budget_blocked"], "")

    def test_failed_route_persists_verified_usage_and_blocks_reexecution(self):
        event_id = self.add()
        failure = WorkerError("synthetic-private-value")
        failure.code = "isolated_test_error"
        failure.accounting_uncertain = True
        failure.usage = {"input_tokens": 100, "output_tokens": 20}
        persist = self.inbox.batches.finish_isolated
        with self.execution(error=failure) as (execute, finish):
            finish.side_effect = persist
            self.assertTrue(self.inbox.route_one(adapter=self.adapter))
            payload = execute.call_args.args[1]
            self.now += 601
            self.add("next")
            self.assertFalse(self.inbox.route_one(adapter=self.adapter))
        execute.assert_called_once()
        code, review, error = self.invoke("session-review", event_id)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual((review["status"], review["error"]), ("failed", "isolated_test_error"))
        self.assertEqual((review["input_tokens"], review["output_tokens"]), (100, 20))
        self.assertEqual(review["review_json"], {**failure.usage, "payload": payload})
        self.assertEqual(self.inbox.show(event_id)["status"], "failed")
        self.assertEqual(self.inbox.status()["session_budget_blocked"], "accounting_uncertain")
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM session_executions").fetchone()[0], 1)

    def test_execution_errors_preserve_known_and_uncertain_accounting(self):
        for uncertain in (False, True):
            with self.subTest(uncertain=uncertain):
                event_id = self.add(str(uncertain))
                failure = WorkerError("isolated_test_error synthetic-private-value")
                failure.accounting_uncertain = uncertain
                failure.usage = {"input_tokens": 100, "output_tokens": 20}
                with self.execution(error=failure) as (execute, finish):
                    self.inbox.route_one(adapter=self.adapter)
                finish.assert_called_once_with(event_id, {**failure.usage, "payload": execute.call_args.args[1]},
                                               error="isolated_test_error [REDACTED]", uncertain=uncertain)
                # Keep this interface-focused test independent of batch finishing.
                with self.store.db:
                    self.store.db.execute("UPDATE session_batches SET status='drafted'")
                    self.store.db.execute("UPDATE session_inbox SET status='drafted'")

    def test_executor_error_code_and_partial_verified_usage_are_preserved(self):
        for usage in ({}, {"input_tokens": 100}, {"output_tokens": 20}):
            with self.subTest(usage=usage):
                event_id = self.add(str(len(usage)) + str(usage.get("input_tokens", 0)))
                failure = WorkerError("synthetic-private-value")
                failure.code = "isolated_test_error"
                failure.accounting_uncertain = True
                failure.usage = usage
                with self.execution(error=failure) as (execute, finish):
                    self.inbox.route_one(adapter=self.adapter)
                finish.assert_called_once_with(event_id, {**usage, "payload": execute.call_args.args[1]},
                                               error="isolated_test_error", uncertain=True)
                with self.store.db:
                    self.store.db.execute("UPDATE session_batches SET status='drafted'")
                    self.store.db.execute("UPDATE session_inbox SET status='drafted'")

    def test_isolated_configuration_enforces_bounds_without_changing_legacy_limits(self):
        for key, invalid in (("agent_timeout", 26), ("session_delivery_interval_seconds", 599),
                             ("context_chars", 6001), ("session_context_max_pages", 2),
                             ("session_context_messages", 5), ("session_context_older_messages", 3)):
            with self.subTest(key=key):
                with self.assertRaisesRegex(WorkerError, "isolated_drafts_require_bounded_draft_profile"):
                    replace(self.cfg, **{key: invalid}).validate()
                replace(self.cfg, session_isolated_drafts=False, **{key: invalid}).validate()
        self.assertIs(self.cfg.validate(), self.cfg)

    def test_context_failure_is_persisted_without_model_execution(self):
        event_id = self.add()
        self.adapter.context.side_effect = WorkerError("provider_http_403")
        with self.execution() as (execute, finish):
            self.inbox.route_one(adapter=self.adapter)
        execute.assert_not_called()
        finish.assert_called_once_with(event_id, None, error="provider_http_403", uncertain=False)

    def test_hourly_cap_can_be_disabled_or_relaxed_without_relaxing_other_bounds(self):
        self.assertEqual(self.cfg.session_requests_per_hour, 4)
        for value in (0, 1, 4, 6, 20):
            with self.subTest(hourly=value):
                cfg = replace(self.cfg, session_requests_per_hour=value).validate()
                self.assertEqual(cfg.session_requests_per_day, 20)
                self.assertEqual(cfg.session_tokens_per_day, 100000)
                self.assertTrue(cfg.session_work_hours_only)
                self.assertFalse(cfg.delivery_enabled)
        for key, values in (("session_requests_per_hour", (-1, 21, True, 0.0, "0")),
                            ("session_requests_per_day", (0, 21)),
                            ("session_tokens_per_day", (0, 100001)),
                            ("session_input_tokens", (4097,)),
                            ("session_output_tokens", (769,))):
            for value in values:
                with self.subTest(key=key, value=value):
                    with self.assertRaisesRegex(WorkerError, "invalid_session_limits"):
                        replace(self.cfg, **{key: value}).validate()

    def test_unexpected_execution_failure_is_conservative_and_hides_details(self):
        event_id = self.add()
        with self.execution(error=ValueError("synthetic-private-detail")) as (execute, finish):
            self.inbox.route_one(adapter=self.adapter)
        finish.assert_called_once_with(event_id, {"payload": execute.call_args.args[1]},
                                       error="isolated_execution_failed", uncertain=True)

    def test_stop_or_cutoff_after_context_prevents_execution(self):
        for cutoff in (False, True):
            with self.subTest(cutoff=cutoff):
                self.now = instant(10)
                event_id = self.add(str(cutoff))
                stopped = False
                def context(*args, **kwargs):
                    nonlocal stopped
                    stopped = True
                    if cutoff:
                        self.now = instant(17)
                    return self.context(*args, **kwargs)
                self.adapter.context.side_effect = context
                with self.execution() as (execute, finish):
                    self.inbox.route_one(adapter=self.adapter, stop=lambda: stopped)
                execute.assert_not_called()
                self.assertEqual(finish.call_args.args[0], event_id)
                self.assertEqual(finish.call_args.args[1]["payload"]["items"][0]["event_id"], event_id)
                self.assertEqual(finish.call_args.kwargs, dict(
                    error="outside_work_hours" if cutoff else "isolated_execution_stopped", uncertain=False))
                with self.store.db:
                    self.store.db.execute("UPDATE session_batches SET status='drafted'")
                    self.store.db.execute("UPDATE session_inbox SET status='drafted'")

    def test_absent_adapter_stopped_or_closed_window_never_claims(self):
        self.add()
        with patch.object(self.inbox.batches, "claim", side_effect=AssertionError("claim forbidden")):
            self.assertFalse(self.inbox.route_one())
            self.assertFalse(self.inbox.route_one(adapter=self.adapter, stop=lambda: True))
            self.now = instant(17)
            self.assertFalse(self.inbox.route_one(adapter=self.adapter))

    def test_accept_schedule_and_recovery_are_idle_outside_work_hours(self):
        self.inbox.cfg = replace(self.cfg, session_direct_mentions=True)
        self.inbox.begin_recovery()
        before = dict(self.store.db.execute("SELECT * FROM session_recovery").fetchone())
        discovery = self.inbox.get("discovery")
        self.now = instant(17)
        self.assertFalse(self.inbox.accept({}))
        self.assertFalse(self.inbox.schedule("another-chat", 0))
        self.assertFalse(self.inbox.begin_recovery())
        self.assertFalse(self.inbox.recover_one(SimpleNamespace(), discover=True))
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM session_recovery").fetchone()), before)
        self.assertEqual(self.inbox.get("discovery"), discovery)

    def test_recovery_response_at_cutoff_keeps_cursor_and_discards_acceptance(self):
        self.inbox.schedule("chat", self.now)
        def page(*args):
            self.now = instant(17)
            return [{"unused": "synthetic"}], "next-page"
        adapter = SimpleNamespace(posts_page=page, normalize=Mock(side_effect=AssertionError("acceptance forbidden")))
        self.assertFalse(self.inbox.recover_one(adapter))
        row = self.store.db.execute("SELECT * FROM session_recovery").fetchone()
        self.assertEqual((row["token"], row["failures"]), ("", 0))

    def test_startup_recovers_under_lock_and_idles_without_identity(self):
        self.now = instant(17)
        def recovered():
            with self.assertRaisesRegex(WorkerError, "worker_already_running"):
                with process_lock(self.cfg.state_dir):
                    self.fail("lock missing")
        with (self.runtime(),
              patch.object(self.inbox.batches, "recover_interrupted", create=True, side_effect=recovered) as recover):
            run_session(self.inbox, SimpleNamespace())
        recover.assert_called_once_with()
        self.assertEqual(self.inbox.get("connection"), "stopped")

    def test_startup_recovers_reserved_execution_with_real_batch_recovery(self):
        event_id = self.add()
        self.assertEqual(self.inbox.batches.claim()["id"], event_id)
        self.now = instant(17)
        with self.runtime():
            run_session(self.inbox, SimpleNamespace())
        review = self.store.db.execute("SELECT status,error FROM session_executions WHERE batch_id=?",
                                       (event_id,)).fetchone()
        self.assertEqual(tuple(review), ("failed", "interrupted_execution"))
        self.assertEqual(self.inbox.show(event_id)["status"], "failed")
        self.assertEqual(self.inbox.status()["session_budget_blocked"], "interrupted_execution")

    def test_waits_for_open_window_then_verifies_identity_and_streams(self):
        self.now = instant(8, 59)
        seen = []
        def sleep(_):
            seen.append(self.inbox.get("connection"))
            self.now = instant(9)
        adapter = SimpleNamespace(identity=Mock(return_value="own"), stream=Mock(side_effect=lambda *args: self.stop()))
        with self.runtime(sleep), patch.object(self.inbox.batches, "recover_interrupted", create=True):
            run_session(self.inbox, adapter)
        self.assertEqual(seen, ["outside_work_hours"])
        adapter.identity.assert_called_once_with()
        adapter.stream.assert_called_once()

    def test_isolated_maintenance_waits_for_subscription_and_receives_stop(self):
        observations = {}
        def stream(accept, confirmed, heartbeat, maintenance, stopped):
            maintenance()
            observations["before_confirmation"] = route.call_count
            confirmed()
            maintenance()
            observations["adapter"] = route.call_args.kwargs["adapter"]
            observations["stop_before_cutoff"] = route.call_args.kwargs["stop"]()
            self.now = instant(17)
            observations["stream_stop"] = stopped()
            observations["model_stop"] = route.call_args.kwargs["stop"]()
            maintenance()
            self.stop()
        adapter = SimpleNamespace(identity=lambda: "own", stream=stream)
        with (self.runtime(), patch.object(self.inbox.batches, "recover_interrupted", create=True),
              patch.object(self.inbox, "route_one") as route, patch.object(self.inbox, "recover_one"),
              patch("codex_chat_worker.session.deliver_hooks", side_effect=AssertionError("hooks forbidden"))):
            run_session(self.inbox, adapter)
        route.assert_called_once()
        self.assertEqual(observations["before_confirmation"], 0)
        self.assertIs(observations["adapter"], adapter)
        self.assertFalse(observations["stop_before_cutoff"])
        self.assertTrue(observations["stream_stop"])
        self.assertTrue(observations["model_stop"])

    def test_disconnected_isolated_sessions_never_route_offline(self):
        adapter = SimpleNamespace(identity=Mock(side_effect=WorkerError("provider_http_403")))
        with (self.runtime(), patch.object(self.inbox.batches, "recover_interrupted", create=True),
              patch.object(self.inbox, "route_one", side_effect=AssertionError("offline model forbidden"))):
            run_session(self.inbox, adapter)
        adapter.identity.assert_called_once_with()

    def test_relaxed_hourly_limit_keeps_streaming_and_drafting_every_ten_minutes(self):
        self.inbox.cfg = replace(self.cfg, session_requests_per_hour=0).validate()
        start, ids = self.now, []
        previous = None

        def stream(accept, confirmed, heartbeat, maintenance, stopped):
            nonlocal previous
            confirmed()
            for index in range(6):
                self.now = start + index * 600
                if previous is not None:
                    self.assertFalse(accept(previous))
                previous = dict(conversation_id="chat", message_id=str(index), sender_id="peer",
                                created_at=self.now + 0.01, text="Repeated synthetic content", thread_id="")
                self.assertTrue(accept(previous))
                maintenance()
                self.assertFalse(stopped())
                self.assertEqual(self.inbox.get("connection"), "subscribed")
                ids.append(self.store.db.execute(
                    "SELECT id FROM session_inbox WHERE source_id=?", (str(index),)).fetchone()[0])
                self.assertEqual(self.inbox.show(ids[-1])["status"], "drafted")
            self.stop()

        def draft(cfg, payload, guard, **kwargs):
            return dict(input_tokens=100, output_tokens=20,
                        items=[dict(event_id=item["event_id"], draft="Synthetic draft")
                               for item in payload["items"]])

        adapter = SimpleNamespace(identity=lambda: "own", stream=stream,
                                  context=self.adapter.context, render_source=self.adapter.render_source)
        persist = self.inbox.batches.finish_isolated
        with (self.runtime(), self.execution() as (execute, finish),
              patch.object(self.inbox, "recover_one"),
              patch("codex_chat_worker.session.time.monotonic", side_effect=lambda: self.now),
              patch("codex_chat_worker.session.deliver_hooks", side_effect=AssertionError("hooks forbidden"))):
            execute.side_effect = draft
            finish.side_effect = persist
            run_session(self.inbox, adapter)
        self.assertEqual(execute.call_count, 6)
        self.assertEqual(len(set(ids)), 6)
        self.assertEqual(self.inbox.status()["budget"]["requests_last_hour"], 6)
        self.assertEqual(self.inbox.status()["session_budget_blocked"], "")

    def test_daily_budget_exhaustion_keeps_receiving_new_and_repeated_text_posts(self):
        self.inbox.cfg = replace(self.cfg, session_requests_per_hour=0).validate()
        with self.store.db:
            self.store.db.executemany(
                "INSERT INTO session_executions(batch_id,local_day,created_at,reserved_tokens,status) "
                "VALUES (?, '2026-12-21', ?, 4864, 'drafted')",
                [("prior-" + str(i), self.now - 100 + i) for i in range(20)])

        def stream(accept, confirmed, heartbeat, maintenance, stopped):
            confirmed()
            for index in range(3):
                self.now += 601
                post = dict(conversation_id="chat", message_id=str(index), sender_id="peer",
                            created_at=self.now, text="Repeated synthetic content", thread_id="")
                self.assertTrue(accept(post))
                self.assertFalse(accept(post))
                maintenance()
                heartbeat()
                self.assertFalse(stopped())
                self.assertEqual(self.inbox.get("connection"), "subscribed")
            self.stop()

        adapter = SimpleNamespace(identity=lambda: "own", stream=stream)
        with (self.runtime(), self.execution() as (execute, finish),
              patch.object(self.inbox, "recover_one"),
              patch("codex_chat_worker.session.time.monotonic", side_effect=lambda: self.now),
              patch("codex_chat_worker.session.deliver_hooks", side_effect=AssertionError("hooks forbidden"))):
            run_session(self.inbox, adapter)
        execute.assert_not_called()
        self.assertEqual(self.store.db.execute(
            "SELECT COUNT(*) FROM session_inbox WHERE status='pending'").fetchone()[0], 3)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM session_executions").fetchone()[0], 20)

    def test_cutoff_after_identity_prevents_streaming(self):
        def identity():
            self.now = instant(17)
            return "own"
        with self.runtime(), patch.object(self.inbox.batches, "recover_interrupted", create=True):
            run_session(self.inbox, SimpleNamespace(identity=identity))

    def test_isolated_cli_rejects_legacy_routes_before_credentials_or_state(self):
        for command, args in (("run", ()), ("bootstrap", ()), ("dispatch", ()), ("redraft", ("example",)),
                              ("session-read", ("example",)), ("session-context", ("example",)),
                              ("session-batch-read", ("example",))):
            with self.subTest(command=command), \
                    patch("codex_chat_worker.cli.RingCentralAdapter", side_effect=AssertionError("provider forbidden")):
                code, value, error = self.invoke(command, *args)
            self.assertEqual((code, value), (1, None))
            self.assertIn("isolated_drafts_require_session_executor", error)

    def test_cli_run_does_not_eagerly_read_provider_credentials(self):
        self.cfg = replace(self.cfg, credentials_file=self.root / "unused-provider-credentials", credentials_jwt_label="example")
        real_get = os.environ.get
        def get(name, *args):
            if name in (self.cfg.client_id_env, self.cfg.client_secret_env, self.cfg.jwt_env):
                self.fail("credential environment read")
            return real_get(name, *args)
        with (patch("codex_chat_worker.session.check_queue", return_value={}),
              patch("codex_chat_worker.session.run_session") as run,
              patch.object(RingCentralAdapter, "check_environment", side_effect=AssertionError("credentials forbidden")),
              patch.object(os.environ, "get", side_effect=get)):
            self.assertEqual(self.invoke("session-run")[0], 0)
        run.assert_called_once()

    def test_offhours_doctor_skips_credentials_and_legacy_queue_without_state(self):
        self.cfg = replace(self.cfg, state_dir=self.root / "doctor-state")
        with (patch("codex_chat_worker.cli.is_open", return_value=False),
              patch.object(RingCentralAdapter, "check_environment", side_effect=AssertionError("credentials forbidden")),
              patch("codex_chat_worker.session.subprocess.run", side_effect=AssertionError("queue forbidden")),
              patch.dict(sys.modules, {"websocket": SimpleNamespace()})):
            for command in ("session-doctor", "doctor"):
                code, result, error = self.invoke(command)
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(result["executor"], "isolated")
                self.assertEqual(result["credentials"], "deferred_outside_work_hours")
                self.assertEqual(result["live_authentication"], "not_checked")
        self.assertFalse(self.cfg.state_dir.exists())

    def test_reviews_and_status_are_local_and_expose_budget_and_schedule(self):
        event_id = self.add()
        self.assertEqual(self.inbox.batches.claim()["id"], event_id)
        with patch.object(RingCentralAdapter, "check_environment", side_effect=AssertionError("credentials forbidden")):
            code, review_list, error = self.invoke("session-reviews")
            self.assertEqual((code, error), (0, ""))
            self.assertEqual(review_list[0]["batch_id"], event_id)
            self.assertEqual(self.invoke("session-review", event_id)[1]["status"], "reserved")
            self.assertIn("session_review_not_found", self.invoke("session-review", "missing")[2])
            code, status, error = self.invoke("session-status")
        self.assertEqual((code, error), (0, ""))
        self.assertTrue(status["isolated_drafts"])
        self.assertEqual(status["schedule"]["timezone"], "Asia/Shanghai")
        self.assertEqual(status["schedule"]["start"], "09:00")
        self.assertEqual(status["schedule"]["end"], "17:00")
        self.assertEqual(status["budget"]["requests_per_day"], 20)
        self.assertEqual(status["reviews"][0]["batch_id"], event_id)
        self.assertEqual(status["session_budget_blocked"], "")
        with self.store.db:
            self.store.set_meta("session_budget_blocked", "uncertain_execution")
        with patch.object(RingCentralAdapter, "check_environment", side_effect=AssertionError("credentials forbidden")):
            code, status, error = self.invoke("session-status")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(status["session_budget_blocked"], "uncertain_execution")

    def test_isolated_check_queue_uses_only_websocket_dependency(self):
        with (patch("codex_chat_worker.session.subprocess.run", side_effect=AssertionError("queue forbidden")),
              patch.dict(sys.modules, {"websocket": SimpleNamespace()})):
            self.assertEqual(check_queue(self.cfg)["executor"], "isolated")
        with patch.dict(sys.modules, {"websocket": None}), self.assertRaisesRegex(WorkerError, "install_session_dependency_extra"):
            check_queue(self.cfg)

"""Offline presenter checks using synthetic local data."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import support  # noqa: F401
from codex_chat_worker.config import Config
from codex_chat_worker.session_budget import SCHEMA


SPEC = importlib.util.spec_from_file_location(
    "supervised_session", Path(__file__).resolve().parents[1] / "tools" / "supervised_session.py")
presenter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(presenter)


class SupervisedSessionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "synthetic.sqlite3"
        self.output = self.root / "panel" / "reviews.md"
        self.cfg = replace(Config(), session_requests_per_hour=0,
                           session_display_timezone="Asia/Shanghai")
        self.now = datetime(2026, 12, 28, 16, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executescript(SCHEMA)
            db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("INSERT INTO meta VALUES (?,?)", ("session.connection", json.dumps("subscribed")))
            db.execute("CREATE TABLE session_inbox (id TEXT PRIMARY KEY, status TEXT NOT NULL, "
                       "conversation TEXT NOT NULL DEFAULT '123', source_id TEXT NOT NULL DEFAULT 'message', "
                       "source TEXT NOT NULL DEFAULT '{}')")
            db.executemany("INSERT INTO session_inbox(id,status) VALUES (?,?)",
                           [("one", "pending"), ("two", "pending"), ("three", "drafted")])

    def test_policy_uses_configured_hourly_daily_token_and_cooldown_limits(self):
        text = presenter.render([], "subscribed", "", 2, self.cfg)
        for expected in ("每小时不单独限次", "每天最多 20 次", "100000 tokens",
                         "4096 tokens", "768 tokens", "600 秒", "待处理消息 2 条",
                         "周一至周五 09:00–17:00（Asia/Shanghai）"):
            self.assertIn(expected, text)
        limited = replace(self.cfg, session_requests_per_hour=6, session_requests_per_day=12,
                          session_tokens_per_day=80000, session_input_tokens=2048,
                          session_output_tokens=256, session_delivery_interval_seconds=900)
        text = presenter.render([], "subscribed", "", 0, limited)
        for expected in ("每小时最多 6 次", "每天最多 12 次", "80000 tokens",
                         "2048 tokens", "256 tokens", "900 秒"):
            self.assertIn(expected, text)
        self.assertNotIn("每小时不单独限次", text)

    def test_native_and_web_chat_links_are_allowed_only_for_numeric_chat_ids(self):
        for target in ("rcapp://l/messages/12345", "https://app.ringcentral.com/l/messages/12345"):
            self.assertEqual(presenter.chat_link(f"[Example Chat]({target})"),
                             f"[Example Chat]({target})")
        for target in ("javascript:alert(1)", "rcapp://l/messages/123?execute=true",
                       "rcapp://l/messages/123/other", "rcapp://l/messages/example",
                       "https://app.ringcentral.com.evil.example/l/messages/123"):
            value = f"[Example Chat]({target})"
            self.assertEqual(presenter.chat_link(value), presenter.plain(value))

    def test_untrusted_labels_and_messages_cannot_embed_active_markdown(self):
        value = "![remote](https://example.invalid/image) <script>bad</script>\n[run](javascript:bad)"
        text = presenter.quote(value)
        self.assertNotIn("![remote]", text)
        self.assertNotIn("<script>", text)
        self.assertTrue(all(line.startswith("> ") for line in text.splitlines()))
        self.assertEqual(presenter.chat_link("[<b>Example</b>](rcapp://l/messages/123)"),
                         "[\\<b\\>Example\\</b\\>](rcapp://l/messages/123)")

    def test_snapshot_reports_pending_count_and_latch_without_database_writes(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO meta VALUES ('session_budget_blocked','accounting_uncertain')")
        before = self.database.read_bytes()
        rows, connection, latch, pending, monitoring = presenter.snapshot(self.database, self.now)
        self.assertEqual((rows, connection, latch, pending), ([], "subscribed", "accounting_uncertain", 2))
        self.assertEqual(len(monitoring["receipts"]), 3)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertIn("accounting\\_uncertain", presenter.render(rows, connection, latch, pending, self.cfg))

    def monitor(self, **usage):
        value = dict(now=self.now, usage=dict(requests_today=0, reserved_tokens_today=0,
                     requests_last_hour=0, input_tokens_today=0, output_tokens_today=0),
                     receipts=[], hourly_times=[])
        value["usage"].update(usage)
        return value

    def test_daily_request_and_token_limits_explain_next_workday_without_latch(self):
        cfg = replace(self.cfg, session_work_hours_only=True)
        monitoring = self.monitor(requests_today=20, reserved_tokens_today=97280)
        text = presenter.render([], "subscribed", "", 43, cfg, monitoring)
        for expected in ("20 / 20", "97280 / 100000", "今日模型请求数已达上限",
                         "今日剩余预留 token 不足一次请求", "2026/12/29 09:00:00",
                         "新消息收录不消耗模型请求", "待处理消息 43 条"):
            self.assertIn(expected, text)

    def test_daily_budget_wait_skips_weekend_and_honors_unrestricted_schedule(self):
        monitoring = self.monitor(requests_today=20)
        monitoring["now"] = datetime(2027, 1, 1, 16, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        cfg = replace(self.cfg, session_work_hours_only=True)
        self.assertIn("2027/01/04 09:00:00", presenter.budget_status(cfg, monitoring, ""))
        self.assertIn("2027/01/02 00:00:00", presenter.budget_status(
            replace(cfg, session_work_hours_only=False), monitoring, ""))

    def test_hourly_wait_uses_correct_reservation_when_more_than_cap_exist(self):
        cfg = replace(self.cfg, session_requests_per_hour=2, session_work_hours_only=True)
        monitoring = self.monitor(requests_last_hour=3)
        monitoring["hourly_times"] = [self.now - 60, self.now - 1800, self.now - 3500]
        self.assertIn("2026/12/28 16:30:00", presenter.budget_status(cfg, monitoring, ""))
        self.assertIn("需要人工核对", presenter.budget_status(cfg, monitoring, "accounting_uncertain"))
        self.assertNotIn("预计", presenter.budget_status(cfg, monitoring, "accounting_uncertain"))

    def test_unavailable_work_window_and_available_budget_have_distinct_messages(self):
        cfg = replace(self.cfg, session_work_hours_only=True)
        monitoring = self.monitor()
        self.assertIn("模型预算可用", presenter.budget_status(cfg, monitoring, ""))
        monitoring["now"] += 3600
        self.assertIn("2026/12/29 09:00:00", presenter.budget_status(cfg, monitoring, ""))
        self.assertIn("工作时间外", presenter.budget_status(cfg, monitoring, ""))

    def test_recent_pending_receipts_use_cached_names_links_and_escaped_content(self):
        source = dict(sender_id="456", created_at=self.now, text="![remote](https://example.invalid/x)")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE session_inbox SET source=? WHERE id='one'", (json.dumps(source),))
            db.executemany("INSERT INTO meta VALUES (?,?)", [
                ("session.name.Team.123", json.dumps(dict(name="Example Chat"))),
                ("session.name.Person.456", json.dumps(dict(name="Example Sender")))])
        before = self.database.read_bytes()
        rows, connection, latch, pending, monitoring = presenter.snapshot(self.database, self.now)
        text = presenter.render(rows, connection, latch, pending, self.cfg, monitoring)
        for expected in ("## 最近收录消息", "[Example Chat](rcapp://l/messages/123)",
                         "Example Sender", "本地状态为 pending", "2026/12/28 16:00:00",
                         "event ID: one", "message ID: message", "不会自动追加后台消息"):
            self.assertIn(expected, text)
        self.assertNotIn("![remote]", text)
        self.assertEqual(self.database.read_bytes(), before)

    def test_receipt_limit_and_malformed_source_do_not_hide_other_messages(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executemany("INSERT INTO session_inbox(id,status) VALUES (?, 'pending')",
                           [(str(i),) for i in range(30)])
            db.execute("UPDATE session_inbox SET source='invalid' WHERE id='29'")
        *_, monitoring = presenter.snapshot(self.database, self.now)
        self.assertEqual(len(monitoring["receipts"]), 19)
        self.assertEqual(monitoring["receipts"][0]["id"], "28")

    def test_export_is_private_atomic_and_unchanged_content_is_not_rewritten(self):
        self.assertTrue(presenter.export(self.database, self.output, self.cfg))
        modified = self.output.stat().st_mtime_ns
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
        self.assertFalse(presenter.export(self.database, self.output, self.cfg))
        self.assertEqual(self.output.stat().st_mtime_ns, modified)
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE session_inbox SET status='drafted' WHERE id='one'")
        self.assertTrue(presenter.export(self.database, self.output, self.cfg))
        self.assertIn("待处理消息 1 条", self.output.read_text())

    def test_export_failure_preserves_previous_panel_and_removes_temporary_file(self):
        presenter.export(self.database, self.output, self.cfg)
        before = self.output.read_bytes()
        with patch.object(presenter.os, "replace", side_effect=OSError("synthetic failure")):
            with self.assertRaises(OSError):
                presenter.export(self.database, self.output, replace(self.cfg, session_requests_per_hour=6))
        self.assertEqual(self.output.read_bytes(), before)
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])

    def test_review_renders_source_draft_ids_and_native_chat_link(self):
        payload = dict(chat_link_markdown="[Example Chat](rcapp://l/messages/123)",
                       items=[dict(sender_name="Example Sender", display_time="2026/12/21 10:00:00",
                                   text="Synthetic source", event_id="event", message_id="message")],
                       contexts=[])
        review = dict(payload=payload, items=[dict(event_id="event", draft="示例草稿")])
        row = dict(batch_id="batch", status="drafted", input_tokens=10, output_tokens=5, error="",
                   review_json=json.dumps(review))
        text = presenter.render([row], "subscribed", "", 0, self.cfg)
        for expected in ("[Example Chat](rcapp://l/messages/123)", "> Synthetic source",
                         "> 示例草稿", "event ID: event", "message ID: message", "**待用户确认**"):
            self.assertIn(expected, text)


if __name__ == "__main__":
    unittest.main()

from datetime import datetime
import unittest
from zoneinfo import ZoneInfo

import support  # noqa: F401
from codex_chat_worker.context import context_limit, render_context


def message(created, text="Example text"):
    value = datetime.fromisoformat(created)
    return {"message_id": "example-message", "created_at": value.timestamp(),
            "display_time": value.strftime("%Y/%m/%d %H:%M:%S"),
            "sender_name": "Example Sender", "text": text}


class ContextTests(unittest.TestCase):
    def policy(self, rows, source="2026-01-02T12:00:00+08:00", now="2026-01-02T13:00:00+08:00"):
        return context_limit(rows, datetime.fromisoformat(source).timestamp(), ZoneInfo("Asia/Shanghai"),
                             datetime.fromisoformat(now).timestamp(), 4, 2)

    def test_all_latest_four_today_use_four_ignoring_older_history(self):
        rows = [message("2026-01-01T10:00:00+08:00")] + [
            message(f"2026-01-02T10:0{index}:00+08:00") for index in range(4)]
        policy = self.policy(rows)
        self.assertEqual((policy["requested_messages"], policy["context_selection"]), (4, "today"))
        self.assertEqual(policy["context_date"], "2026-01-02")

    def test_mixed_latest_four_use_latest_two(self):
        rows = [message("2026-01-01T23:59:59+08:00")] + [
            message(f"2026-01-02T10:0{index}:00+08:00") for index in range(3)]
        self.assertEqual(self.policy(rows)["requested_messages"], 2)

    def test_old_event_is_compared_to_current_day_not_trigger_day(self):
        rows = [message("2026-01-01T10:00:00+08:00") for _ in range(4)]
        policy = self.policy(rows, source="2026-01-01T12:00:00+08:00")
        self.assertEqual(policy["requested_messages"], 2)
        self.assertEqual(policy["trigger_date"], "2026-01-01")

    def test_local_midnight_and_short_same_day_history(self):
        rows = [message("2026-01-01T23:59:59+08:00")]
        self.assertEqual(self.policy(rows, source="2026-01-02T00:00:01+08:00")["requested_messages"], 2)
        rows = [message("2026-01-02T00:00:00+08:00")]
        self.assertEqual(self.policy(rows, now="2026-01-01T16:00:01+00:00")["requested_messages"], 4)

    def test_each_rendered_post_has_a_message_id(self):
        result = render_context([message("2026-01-01T10:00:00+08:00")], "Example Group",
                                ZoneInfo("Asia/Shanghai"), 0)
        self.assertIn("消息 ID `example-message`", result["context_markdown"])

    def test_empty_history_reports_zero_and_no_date_range(self):
        result = render_context([], "Example Group", ZoneInfo("Asia/Shanghai"), 0)
        self.assertEqual(result["returned_messages"], 0)
        self.assertIsNone(result["time_range"])
        self.assertEqual(result["context_summary"], "最近 0 条消息 · Example Group · 无历史消息（UTC+8）")
        self.assertEqual(result["context_markdown"].count("<details>"), 1)

    def test_single_message_uses_actual_time_once_in_summary(self):
        rows = [message("2026-01-01T10:00:00+08:00")]
        result = render_context(rows, "Example Group", ZoneInfo("Asia/Shanghai"), 0)
        self.assertEqual(result["time_range"], {"start": "2026/01/01 10:00:00", "end": "2026/01/01 10:00:00"})
        self.assertEqual(result["context_summary"], "最近 1 条消息 · Example Group · 2026/01/01 10:00:00（UTC+8）")

    def test_cross_day_range_and_multiline_quotes_are_rendered_by_backend(self):
        rows = [message("2026-01-01T23:59:00+08:00", "first\n\n> quoted"),
                message("2026-01-02T00:01:00+08:00")]
        result = render_context(rows, "Example Group", ZoneInfo("Asia/Shanghai"), 0)
        self.assertEqual(result["context_summary"],
                         "最近 2 条消息 · Example Group · 2026/01/01 23:59:00 – 2026/01/02 00:01:00（UTC+8）")
        self.assertIn("> first\n> \n> &gt; quoted", result["context_markdown"])
        self.assertIn("**Example Sender**  (2026/01/01 23:59:00)", result["context_markdown"])

    def test_external_html_cannot_close_details_or_inject_markup(self):
        rows = [message("2026-01-01T10:00:00+00:00", "</details><img src=example> &amp; @Example")]
        result = render_context(rows, "Example </summary><img> & Group", ZoneInfo("UTC"), 0)
        markdown = result["context_markdown"]
        self.assertEqual(markdown.count("</summary>"), 1)
        self.assertEqual(markdown.count("</details>"), 1)
        self.assertNotIn("<img", markdown)
        self.assertIn("&amp; @Example", markdown)
        self.assertNotIn("&amp;amp;", markdown)

    def test_half_hour_offset_and_dst_transition_are_explicit(self):
        result = render_context([message("2026-01-01T10:00:00+05:30")], "Example Group", ZoneInfo("Asia/Kolkata"), 0)
        self.assertEqual(result["timezone_label"], "UTC+5:30")
        result = render_context([message("2026-03-08T01:59:00-05:00"), message("2026-03-08T03:01:00-04:00")],
                                "Example Group", ZoneInfo("America/New_York"), 0)
        self.assertEqual(result["timezone_label"], "UTC-5 → UTC-4")


if __name__ == "__main__":
    unittest.main()

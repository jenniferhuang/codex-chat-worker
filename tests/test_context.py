from datetime import datetime
import unittest
from zoneinfo import ZoneInfo

import support  # noqa: F401
from codex_chat_worker.context import render_context


def message(created, text="Example text"):
    value = datetime.fromisoformat(created)
    return {"created_at": value.timestamp(), "display_time": value.strftime("%Y/%m/%d %H:%M:%S"),
            "sender_name": "Example Sender", "text": text}


class ContextTests(unittest.TestCase):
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

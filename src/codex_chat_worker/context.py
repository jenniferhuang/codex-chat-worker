"""Deterministic presentation of already-rendered, bounded session history."""

from datetime import datetime
from html import escape


def context_limit(messages, source_created_at, zone, now, today_limit, older_limit):
    """Choose a post limit from the latest candidates in one calendar timezone."""
    today = datetime.fromtimestamp(now, zone).date()
    trigger_date = datetime.fromtimestamp(source_created_at, zone).date()
    candidates = messages[-today_limit:]
    same_day = trigger_date == today and all(
        datetime.fromtimestamp(post["created_at"], zone).date() == today for post in candidates)
    return {"requested_messages": today_limit if same_day else older_limit,
            "context_selection": "today" if same_day else "older_or_mixed_dates",
            "context_date": today.isoformat(), "trigger_date": trigger_date.isoformat(),
            "context_today_messages": today_limit, "context_older_messages": older_limit}


def offset_label(value):
    seconds = int(value.utcoffset().total_seconds())
    if not seconds:
        return "UTC"
    hours, minutes = divmod(abs(seconds) // 60, 60)
    return f"UTC{'+' if seconds > 0 else '-'}{hours}" + (f":{minutes:02d}" if minutes else "")


def render_context(messages, conversation_name, zone, anchor):
    """Count and date only the messages actually returned to the session."""
    dates = [datetime.fromtimestamp(post["created_at"], zone) for post in messages]
    offsets = list(dict.fromkeys(offset_label(value) for value in dates))
    timezone = " → ".join(offsets) if offsets else offset_label(datetime.fromtimestamp(anchor, zone))
    time_range = ({"start": dates[0].strftime("%Y/%m/%d %H:%M:%S"),
                   "end": dates[-1].strftime("%Y/%m/%d %H:%M:%S")} if dates else None)
    span = (time_range["start"] if time_range["start"] == time_range["end"]
            else time_range["start"] + " – " + time_range["end"]) if time_range else "无历史消息"
    summary = f"最近 {len(messages)} 条消息 · {conversation_name} · {span}（{timezone}）"
    lines = ["<details><summary>" + escape(summary) + "</summary>", ""]
    for post in messages:
        lines.append(f"**{post['sender_name']}**  ({post['display_time']}) · 消息 ID `{post['message_id']}`")
        # Neutralize raw HTML without double-escaping rendered mention names.
        body = post["text"].replace("<", "&lt;").replace(">", "&gt;")
        lines.extend("> " + line for line in body.split("\n"))
        lines.append("")
    lines.append("</details>")
    return {"returned_messages": len(messages), "time_range": time_range,
            "timezone_label": timezone, "context_summary": summary,
            "context_markdown": "\n".join(lines)}

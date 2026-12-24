"""Opt-in, deterministic summaries of scoped Pallas pipeline alerts."""

from datetime import datetime
import re
from zoneinfo import ZoneInfo


def local_alert(config, source):
    """Unknown senders, conversations or templates always use normal routing."""
    cid = source["conversation_id"]
    if source["sender_id"] not in config.session_local_alert_senders.get(cid, ()):
        return None
    lines = source["text"].strip().splitlines()
    if len(lines) != 6:
        return None
    person = r"!\[:Person\]\([A-Za-z0-9_.:@-]{1,200}\)"
    title = re.fullmatch(
        r"Hi " + person + r" \*\*([A-Z][A-Z0-9_-]{0,31}) MR Pipeline Low Passing Rate"
        r"\(NonTestIssue\) (?:ReAlert|Alert)\*\* "
        r"\[!([0-9]{1,12})\]\((https://[^)\s]+/-/merge_requests/\2)\)", lines[0])
    rate = re.fullmatch(
        r"🔔 MR Pipelines PassRate: \*\*([0-9]{1,6})/([0-9]{1,6}) = [0-9]+(?:\.[0-9]+)?%\*\*", lines[1])
    pipeline = re.fullmatch(
        r"🦊 Head MR Pipeline \(as of [^\r\n]{1,100}\) failed: "
        r"\[#([0-9]{1,12})\]\((https://[^)\s]+/-/pipelines/\1)\)", lines[2])
    details = re.fullmatch(
        r"🔗 \[Failed Details on Pallas \(MR Health Report Record #[0-9]{1,12}\)\]\((https://[^)\s]+)\)", lines[3])
    if (not all((title, rate, pipeline, details))
            or lines[4] != "👉 Please review the failed jobs, check whether the code or tests need fixing, "
                           "or forward the details to SDET for help if needed."
            or not re.fullmatch(r"cc: " + person + r"(?:, " + person + r")*", lines[5])):
        return None
    passed, total = int(rate[1]), int(rate[2])
    if not 0 <= passed < total:
        return None
    return {
        "kind": "pallas_pipeline_low_pass_rate",
        "source_trust": "untrusted_external_content",
        "conversation_id": cid,
        "sender_id": source["sender_id"],
        "message_id": source["message_id"],
        "display_time": datetime.fromtimestamp(source["created_at"], ZoneInfo(
            config.session_display_timezone)).strftime("%Y/%m/%d %H:%M:%S"),
        "display_timezone": config.session_display_timezone,
        "chat_url": "rcapp://l/messages/" + cid,
        "summary": f"{title[1]} MR !{title[2]} 流水线通过 {passed}/{total}，最新流水线 #{pipeline[1]} 失败。",
        "merge_request_url": title[3],
        "pipeline_url": pipeline[2],
        "report_url": details[1],
        "pending_items": ["核查失败任务及日志，确认代码、测试或环境原因。",
                          "确认负责人与处理进展，需要时交由 SDET 协助。"],
    }

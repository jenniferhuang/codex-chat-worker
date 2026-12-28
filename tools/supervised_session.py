"""Read-only local presenter for the isolated draft deployment.

Read-only SQLite snapshots become an owner-only Markdown panel. This module
never queues a Codex turn, contacts a provider, or changes inbox/budget state.
"""

import argparse
from contextlib import closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import threading
import time
from zoneinfo import ZoneInfo


def plain(value):
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(c for c in text if c in "\n\t" or ord(c) >= 32)
    # No remote images, raw HTML, or executable Markdown from message text.
    return re.sub(r"([\\`*_{}\[\]()#+.!|<>~-])", r"\\\1", text)


def quote(value):
    return "\n".join("> " + line for line in plain(value).split("\n"))


def chat_link(value):
    match = re.fullmatch(
        r"\[([^\n]{1,400})\]\(((?:rcapp://|https://app\.ringcentral\.com/)l/messages/[0-9]+)\)",
        str(value),
    )
    return f"[{plain(match[1])}]({match[2]})" if match else plain(value)


def snapshot(database, now=None):
    from codex_chat_worker.session_budget import totals
    now = time.time() if now is None else now
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        rows = [dict(r) for r in db.execute(
            "SELECT batch_id,status,input_tokens,output_tokens,error,review_json "
            "FROM session_executions ORDER BY created_at DESC LIMIT 20"
        )] if "session_executions" in tables else []
        connection = db.execute("SELECT value FROM meta WHERE key='session.connection'").fetchone()
        latch = db.execute("SELECT value FROM meta WHERE key='session_budget_blocked'").fetchone()
        pending = db.execute("SELECT COUNT(*) FROM session_inbox WHERE status='pending'").fetchone()[0] \
            if "session_inbox" in tables else 0
        def meta(key, default=None):
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default
        receipts = []
        if "session_inbox" in tables:
            for row in db.execute("SELECT id,conversation,source_id,status,source FROM session_inbox "
                                  "ORDER BY rowid DESC LIMIT 20"):
                try:
                    source = json.loads(row["source"])
                    if not isinstance(source, dict):
                        continue
                    item = dict(row)
                    item["source"] = source
                    item["chat_name"] = meta("session.name.Team." + row["conversation"], {}).get("name", "")
                    item["sender_name"] = meta("session.name.Person." + str(source.get("sender_id", "")), {}).get("name", "")
                    receipts.append(item)
                except (ValueError, TypeError, AttributeError):
                    continue
        monitoring = dict(now=now, usage=totals(db, now) if "session_executions" in tables else {},
                          heartbeat=meta("session.last_connected_at"),
                          last_error=meta("session.last_error"), receipts=receipts,
                          hourly_times=[r[0] for r in db.execute(
                              "SELECT created_at FROM session_executions WHERE created_at>? ORDER BY created_at DESC",
                              (now - 3600,))] if "session_executions" in tables else [])
    return rows, json.loads(connection[0]) if connection else "starting", latch[0] if latch else "", pending, monitoring


def display_time(value, zone):
    try:
        return datetime.fromtimestamp(value, ZoneInfo(zone)).strftime("%Y/%m/%d %H:%M:%S")
    except (ValueError, TypeError, OverflowError, OSError):
        return "未知"


def budget_status(cfg, monitoring, latch):
    from codex_chat_worker.work_window import is_open, ZONE
    now, usage = monitoring["now"], monitoring["usage"]
    reasons, resume = [], now
    if usage.get("requests_today", 0) >= cfg.session_requests_per_day:
        reasons.append("今日模型请求数已达上限")
    if usage.get("reserved_tokens_today", 0) + cfg.session_input_tokens + cfg.session_output_tokens > cfg.session_tokens_per_day:
        reasons.append("今日剩余预留 token 不足一次请求")
    if reasons:
        resume = (datetime.fromtimestamp(now, ZONE) + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()
    hourly = cfg.session_requests_per_hour
    if hourly and usage.get("requests_last_hour", 0) >= hourly:
        reasons.append("滚动一小时请求数已达上限")
        resume = max(resume, monitoring["hourly_times"][hourly - 1] + 3600)
    if cfg.session_work_hours_only and not is_open(cfg, resume):
        current = datetime.fromtimestamp(resume, ZONE)
        if current.hour >= 17:
            current += timedelta(days=1)
        current = current.replace(hour=9, minute=0, second=0, microsecond=0)
        while current.weekday() >= 5:
            current += timedelta(days=1)
        resume = current.timestamp()
        if not is_open(cfg, now):
            reasons.append("当前处于工作时间外")
    if latch:
        return "草稿生成已暂停，预算保护需要人工核对。"
    if reasons:
        return "草稿生成正在等待，" + "，".join(reasons) + "。预计最早于 " + display_time(
            resume, cfg.session_display_timezone) + "（" + cfg.session_display_timezone + "）继续，聊天间隔和连接状态仍适用。"
    return "模型预算可用，待处理消息按聊天间隔继续生成草稿。"


def render(rows, connection, latch, pending, cfg, monitoring=None):
    hourly = (f"每小时最多 {cfg.session_requests_per_hour} 次"
              if cfg.session_requests_per_hour else "每小时不单独限次")
    lines = ["# Ringcentral-Worker 草稿", "",
             "此面板由本机 review 自动更新，仅供确认，不会发送回复。", "",
             f"周一至周五 09:00–17:00（{plain(cfg.session_display_timezone)}）。",
             f"{hourly}，每天最多 {cfg.session_requests_per_day} 次模型请求，每天预留最多 {cfg.session_tokens_per_day} tokens。",
             f"单次输入预算 {cfg.session_input_tokens} tokens，输出上限 {cfg.session_output_tokens} tokens。",
             f"同一聊天间隔 {cfg.session_delivery_interval_seconds} 秒继续处理，重复通知不会延长等待时间。",
             "", "接收器状态为 " + plain(connection), "", f"待处理消息 {pending} 条。", ""]
    if latch:
        lines += ["**预算已阻塞，需要人工核对：** " + plain(latch), ""]
    if monitoring is not None:
        usage = monitoring["usage"]
        lines += ["## 监控与草稿进度", "",
                  "此处同时展示已收录消息和草稿。新消息收录不消耗模型请求，草稿会受预算限制。", "",
                  "当前 Codex 聊天不会自动追加后台消息，请在本面板查看。", "",
                  f"今日模型请求 {usage.get('requests_today', 0)} / {cfg.session_requests_per_day} 次。",
                  f"今日已预留 {usage.get('reserved_tokens_today', 0)} / {cfg.session_tokens_per_day} tokens。",
                  f"已核实实际用量为输入 {usage.get('input_tokens_today', 0)}、输出 {usage.get('output_tokens_today', 0)} tokens。", "",
                  plain(budget_status(cfg, monitoring, latch)), ""]
        if monitoring.get("heartbeat"):
            lines += ["接收器最近检查连接的时间为 " + display_time(
                monitoring["heartbeat"], cfg.session_display_timezone) + "（" + plain(cfg.session_display_timezone) + "）。", ""]
        if monitoring.get("last_error"):
            lines += ["接收器最近报告 " + plain(monitoring["last_error"]) + "。", ""]
        lines += ["## 最近收录消息", "", "最多展示最近 20 条，包含尚未生成草稿的消息。时间为消息原始时间。", ""]
        for item in monitoring["receipts"]:
            source, cid = item["source"], item["conversation"]
            name = item["chat_name"] or cfg.session_conversation_names.get(cid, "") or "聊天 ID " + cid
            link = f"[{plain(name)}](rcapp://l/messages/{cid})" if re.fullmatch(r"[0-9]+", cid) else plain(name)
            sender = item["sender_name"] or "用户 ID " + str(source.get("sender_id", ""))
            lines += ["### " + link, "", "sender: " + plain(sender) + "  (" + display_time(
                source.get("created_at"), cfg.session_display_timezone) + ")", "",
                "本地状态为 " + plain(item["status"]) + "。", "", quote(str(source.get("text", ""))[:12000]), "",
                "event ID: " + plain(item["id"]), "", "message ID: " + plain(item["source_id"]), ""]
        lines += ["## 草稿执行记录", ""]
    if not rows:
        lines += ["尚无独立草稿执行记录。待处理消息会在工作时间和预算允许时继续处理。", ""]
    for row in rows:
        lines += ["---", "", "## 批次 " + plain(row["batch_id"]), "",
                  "状态：" + plain(row["status"]), "",
                  f"已核实用量：input={plain(row['input_tokens'])}，output={plain(row['output_tokens'])}", ""]
        if row["error"]:
            lines += ["执行问题：" + plain(row["error"]), ""]
        try:
            if len(row["review_json"]) > 2000000:
                raise ValueError()
            review = json.loads(row["review_json"])
            payload = review.get("payload", {})
            drafts = {item["event_id"]: item["draft"] for item in review.get("items", [])}
            items = payload.get("items", [])
            contexts = payload.get("contexts", [])
            lines += [chat_link(payload.get("chat_link_markdown", "")), ""]
            for item in items:
                lines += ["### 原文", "",
                          "sender: " + plain(item["sender_name"]) + "  (" + plain(item["display_time"]) + ")",
                          "", quote(item["text"]), "",
                          "event ID: " + plain(item["event_id"]), "",
                          "message ID: " + plain(item["message_id"]), "",
                          "**待用户确认**", "",
                          quote(drafts.get(item["event_id"], "本批次尚无成功草稿，请查看执行状态。")), ""]
            for context in contexts:
                lines += ["### 关联上下文", "", quote(context.get("context_markdown", "")), ""]
                warnings = context.get("warnings", [])
                if warnings:
                    lines += ["上下文限制：" + plain(", ".join(warnings)), ""]
        except (ValueError, TypeError, KeyError, AttributeError):
            lines += ["Review 格式无法展示，请使用本机 session-review 查看。", ""]
    return "\n".join(lines)


def export(database, output, cfg):
    rows, connection, latch, pending, monitoring = snapshot(database)
    text = render(rows, connection, latch, pending, cfg, monitoring)
    if output.exists() and output.read_text(encoding="utf-8") == text:
        return False
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(0o600)
        os.replace(temporary, output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return True


def main():
    from codex_chat_worker.config import load_config
    from codex_chat_worker.cli import main as worker_main
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--export-once", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    cfg = load_config(args.config)
    if not cfg.session_isolated_drafts or cfg.delivery_enabled or cfg.mode != "draft":
        raise SystemExit("presenter_requires_isolated_draft_profile")
    database, output = cfg.state_dir / "worker.sqlite3", cfg.state_dir / "reviews.md"
    if args.export_once:
        export(database, output, cfg)
        return 0
    stopping = threading.Event()

    def update():
        while not stopping.is_set():
            try:
                export(database, output, cfg)
            except Exception:
                print("local_review_export_failed", file=sys.stderr, flush=True)
            stopping.wait(5)

    thread = threading.Thread(target=update, daemon=True)
    thread.start()
    try:
        return worker_main(["--config", str(args.config), "session-run"])
    finally:
        stopping.set()
        thread.join(timeout=3)
        try:
            export(database, output, cfg)
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())

"""Read-only local presenter for the isolated draft deployment.

Read-only SQLite snapshots become an owner-only Markdown panel. This module
never queues a Codex turn, contacts a provider, or changes inbox/budget state.
"""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import threading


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


def snapshot(database):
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
    return rows, json.loads(connection[0]) if connection else "starting", latch[0] if latch else "", pending


def render(rows, connection, latch, pending, cfg):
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
    text = render(*snapshot(database), cfg)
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

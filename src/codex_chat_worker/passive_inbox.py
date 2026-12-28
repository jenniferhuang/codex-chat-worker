"""Local receipt presentation without agent, queue, model, or service writes."""

from contextlib import closing
from datetime import datetime
import json
import sqlite3
import time
from zoneinfo import ZoneInfo

from .models import WorkerError, canonical
from .session_budget import totals
from .work_window import is_open


SCHEMA = """
CREATE TABLE IF NOT EXISTS session_passive_receipts (
 event_id TEXT PRIMARY KEY REFERENCES session_inbox(id), shown_at REAL NOT NULL,
 rendered TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS session_passive_delivery (
 conversation TEXT PRIMARY KEY, shown_at REAL NOT NULL);
"""


def initialize(inbox):
    with inbox.db:
        inbox.db.executescript(SCHEMA)
        inbox.db.execute("BEGIN IMMEDIATE")
        if inbox.get("passive_baseline_rowid") is None:
            # Existing receipts stay readable. Their execution states, usage,
            # retry deadlines and accounting latch remain unchanged.
            maximum = inbox.db.execute("SELECT COALESCE(MAX(rowid),0) FROM session_inbox").fetchone()[0]
            inbox.set("passive_baseline_rowid", maximum)


def promote(inbox, *, adapter=None, stop=lambda: False):
    cfg, db, now = inbox.cfg, inbox.db, inbox.clock()
    if stop() or not is_open(cfg, now):
        return False
    baseline = inbox.get("passive_baseline_rowid", 0)
    row = db.execute(
        "SELECT i.conversation FROM session_inbox i WHERE i.rowid>? "
        "AND NOT EXISTS(SELECT 1 FROM session_passive_receipts p WHERE p.event_id=i.id) "
        "AND NOT EXISTS(SELECT 1 FROM session_passive_delivery d WHERE d.conversation=i.conversation "
        "AND d.shown_at+?>?) ORDER BY i.rowid LIMIT 1",
        (baseline, cfg.session_delivery_interval_seconds, now)).fetchone()
    if row is None:
        return False
    members = db.execute(
        "SELECT i.id,i.source FROM session_inbox i WHERE i.conversation=? AND i.rowid>? "
        "AND NOT EXISTS(SELECT 1 FROM session_passive_receipts p WHERE p.event_id=i.id) "
        "ORDER BY i.rowid LIMIT 100", (row[0], baseline)).fetchall()
    receipts = []
    for member in members:
        if stop() or not is_open(cfg, inbox.clock()):
            return False
        source = json.loads(member["source"])
        rendered = {}
        if adapter is not None:
            try:
                rendered = adapter.render_receipt(source)
            except WorkerError as error:
                rendered = {"warnings": [inbox.guard.redact(str(error))]}
        receipts.append((member["id"], now, canonical(rendered)))
    if stop() or not is_open(cfg, inbox.clock()):
        return False
    with db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT shown_at FROM session_passive_delivery WHERE conversation=?", (row[0],)).fetchone()
        if current and current[0] + cfg.session_delivery_interval_seconds > now:
            return False
        db.executemany("INSERT OR IGNORE INTO session_passive_receipts VALUES (?,?,?)", receipts)
        db.execute("INSERT INTO session_passive_delivery VALUES (?,?) ON CONFLICT(conversation) "
                   "DO UPDATE SET shown_at=MAX(shown_at,excluded.shown_at)", (row[0], now))
    return True


def read_inbox(cfg, *, limit=50, before=None):
    """Bounded, read-only local data for the panel and explicit user requests."""
    if (type(limit) is not int or not 1 <= limit <= 100
            or before is not None and (type(before) is not int or before < 1)):
        raise WorkerError("invalid_local_read_limit")
    database = cfg.state_dir / "worker.sqlite3"
    if not database.exists():
        return {"items": [], "connection": "not_started", "automatic_ai": False,
                "inbox_only": cfg.session_inbox_only, "source_trust": "untrusted_external_content"}
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

            def meta(key, default=None):
                row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                try:
                    return json.loads(row[0]) if row else default
                except (ValueError, TypeError):
                    return default

            passive = "session_passive_receipts" in tables
            join = " LEFT JOIN session_passive_receipts p ON p.event_id=i.id " if passive else " "
            rendered_column = "p.rendered" if passive else "'{}'"
            where, parameters = "1=1", []
            if cfg.session_inbox_only and passive:
                where += " AND (i.rowid<=? OR p.event_id IS NOT NULL)"
                parameters.append(meta("session.passive_baseline_rowid", 0))
            if before is not None:
                where += " AND i.rowid<?"
                parameters.append(before)
            rows = db.execute(
                "SELECT i.rowid AS sequence,i.*," + rendered_column + " AS rendered FROM session_inbox i"
                + join + "WHERE " + where + " ORDER BY i.rowid DESC LIMIT ?", (*parameters, limit)).fetchall()
            items, malformed = [], 0
            for row in rows:
                try:
                    source, rendered = json.loads(row["source"]), json.loads(row["rendered"] or "{}")
                    if not isinstance(source, dict) or not isinstance(rendered, dict):
                        raise ValueError()
                    cid, sender = row["conversation"], str(source.get("sender_id", ""))
                    def cached(kind, identifier):
                        entry = meta("session.name." + kind + "." + identifier, {})
                        return entry.get("name", "") if isinstance(entry, dict) else ""
                    try:
                        created = datetime.fromtimestamp(source["created_at"], ZoneInfo(cfg.session_display_timezone)).strftime("%Y/%m/%d %H:%M:%S")
                    except (KeyError, ValueError, TypeError, OSError, OverflowError):
                        created = "未知"
                    text = str(rendered.get("text", source.get("text", "")))
                    items.append(dict(
                        sequence=row["sequence"], event_id=row["id"], message_id=row["source_id"],
                        conversation_id=cid, status=row["status"], display_time=created,
                        chat_name=str(rendered.get("chat_name") or cfg.session_conversation_names.get(cid)
                                      or cached("Team", cid) or "聊天 ID " + cid)[:400],
                        chat_url="rcapp://l/messages/" + cid if cid.isascii() and cid.isdigit() else "",
                        sender_name=str(rendered.get("sender_name") or cfg.session_person_names.get(sender)
                                        or cached("Person", sender) or "用户 ID " + sender)[:400],
                        text=text[:12000], text_truncated=len(text) > 12000,
                        warnings=rendered.get("warnings", []),
                    ))
                except (ValueError, TypeError, AttributeError):
                    malformed += 1
            hidden = db.execute(
                "SELECT COUNT(*) FROM session_inbox i WHERE i.rowid>? AND NOT EXISTS "
                "(SELECT 1 FROM session_passive_receipts p WHERE p.event_id=i.id)",
                (meta("session.passive_baseline_rowid", 0),)).fetchone()[0] if passive else 0
            return dict(items=items, source_trust="untrusted_external_content",
                        inbox_only=cfg.session_inbox_only, automatic_ai=not cfg.session_inbox_only,
                        connection=meta("session.connection", "not_started"), waiting_for_interval=hidden,
                        timezone=cfg.session_display_timezone, malformed_receipts=malformed,
                        delivery_interval_seconds=cfg.session_delivery_interval_seconds,
                        usage=totals(db, time.time()) if "session_executions" in tables else {},
                        next_before=rows[-1]["sequence"] if len(rows) == limit else None)
    except sqlite3.Error:
        raise WorkerError("local_inbox_unavailable") from None

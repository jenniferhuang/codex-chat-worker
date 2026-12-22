"""Private SQLite state. Multi-step mutations use the caller's transaction."""

from pathlib import Path
import json
import os
import sqlite3
import time

from .models import Message, WorkerError, canonical


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages (
 conversation TEXT NOT NULL, id TEXT NOT NULL, sender TEXT NOT NULL,
 text TEXT NOT NULL, created REAL NOT NULL, updated TEXT NOT NULL, digest TEXT NOT NULL,
 PRIMARY KEY (conversation, id));
CREATE INDEX IF NOT EXISTS message_time ON messages(conversation, created, id);
CREATE TABLE IF NOT EXISTS jobs (
 conversation TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
 PRIMARY KEY (conversation, source));
CREATE TABLE IF NOT EXISTS drafts (
 id TEXT PRIMARY KEY, provider TEXT NOT NULL, tenant TEXT NOT NULL,
 conversation TEXT NOT NULL, source TEXT NOT NULL, sender TEXT NOT NULL,
 source_digest TEXT NOT NULL, context_digest TEXT NOT NULL,
 summary TEXT NOT NULL, clarified_question TEXT NOT NULL, answer TEXT NOT NULL,
 evidence_ids TEXT NOT NULL, needs_human INTEGER NOT NULL,
 status TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
 approval_digest TEXT NOT NULL DEFAULT '', approval_kind TEXT NOT NULL DEFAULT '',
 reviewer TEXT NOT NULL DEFAULT '', remote_id TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS watches (
 id TEXT PRIMARY KEY, conversation TEXT NOT NULL, source TEXT NOT NULL,
 created REAL NOT NULL, expires REAL NOT NULL, status TEXT NOT NULL,
 UNIQUE(conversation, source));
CREATE TABLE IF NOT EXISTS candidates (
 watch_id TEXT NOT NULL, message_id TEXT NOT NULL, PRIMARY KEY(watch_id, message_id));
CREATE TABLE IF NOT EXISTS events (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
 entity_id TEXT NOT NULL, status TEXT NOT NULL, timestamp REAL NOT NULL);
"""


class Store:
    def __init__(self, state_dir: Path, binding=None):
        state_dir = Path(state_dir).expanduser()
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        state_dir.chmod(0o700)
        path = state_dir / "worker.sqlite3"
        # Create with private permissions before SQLite can put content in it.
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        path.chmod(0o600)
        self.db = sqlite3.connect(path, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.executescript(SCHEMA)
        if binding is not None:
            saved = self.meta("account_binding")
            value = canonical(binding)
            if saved is not None and saved != value:
                self.db.close()
                raise WorkerError("state_account_binding_mismatch")
            with self.db:
                self.set_meta("account_binding", value)

    def close(self):
        self.db.close()

    def meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key, value):
        self.db.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

    def event(self, kind, entity_id="", status="", now=None):
        self.db.execute("INSERT INTO events(kind,entity_id,status,timestamp) VALUES (?,?,?,?)",
                        (kind, entity_id, status, time.time() if now is None else now))

    def events(self, after=0, limit=100):
        return [dict(row) for row in self.db.execute("SELECT * FROM events WHERE sequence>? ORDER BY sequence LIMIT ?", (after, limit))]

    def known_ids(self, conversation):
        return {row[0] for row in self.db.execute("SELECT id FROM messages WHERE conversation=?", (conversation,))}

    def get_message(self, conversation, message_id):
        row = self.db.execute("SELECT * FROM messages WHERE conversation=? AND id=?", (conversation, message_id)).fetchone()
        return self.message_from_row(row) if row else None

    @staticmethod
    def message_from_row(row):
        return Message(row["id"], row["conversation"], row["sender"], row["text"], row["created"], row["updated"], row["digest"])

    def recent(self, conversation, limit):
        rows = self.db.execute("SELECT * FROM messages WHERE conversation=? ORDER BY created DESC,id DESC LIMIT ?", (conversation, limit)).fetchall()
        return [self.message_from_row(row) for row in reversed(rows)]

    def put_message(self, message):
        self.db.execute("""INSERT INTO messages VALUES (?,?,?,?,?,?,?) ON CONFLICT(conversation,id)
            DO UPDATE SET sender=excluded.sender,text=excluded.text,created=excluded.created,
            updated=excluded.updated,digest=excluded.digest""",
            (message.conversation_id, message.id, message.sender_id, message.text, message.created_at, message.updated_at, message.digest))

    def draft(self, draft_id):
        row = self.db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if row is None:
            raise WorkerError("draft_not_found")
        value = dict(row)
        value["evidence_ids"] = json.loads(value["evidence_ids"])
        value["needs_human"] = bool(value["needs_human"])
        return value

    def drafts(self):
        return [dict(row) for row in self.db.execute("SELECT id,conversation,source,status,expires FROM drafts ORDER BY created,rowid")]

    def transition(self, draft_id, old_status, status, error=""):
        changed = self.db.execute("UPDATE drafts SET status=?,error=? WHERE id=? AND status=?", (status, error, draft_id, old_status)).rowcount
        if changed:
            self.event("draft." + status, draft_id, error)
        return bool(changed)

    def recover_sends(self):
        with self.db:
            for row in self.db.execute("SELECT id FROM drafts WHERE status='sending'").fetchall():
                self.transition(row[0], "sending", "uncertain", "interrupted_send")

    def watches(self):
        return [dict(row) for row in self.db.execute("""SELECT watches.*,
            (SELECT COUNT(*) FROM candidates WHERE watch_id=watches.id) AS candidate_count
            FROM watches ORDER BY created,id""")]

"""Durable per-conversation session batches with a fixed delivery cooldown."""

import json

from .models import WorkerError
from .security import process_lock


SCHEMA = """
CREATE TABLE IF NOT EXISTS session_chat_delivery (
 conversation TEXT PRIMARY KEY, delivered_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS session_batches (
 id TEXT PRIMARY KEY, conversation TEXT NOT NULL, status TEXT NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0, next_retry REAL NOT NULL DEFAULT 0,
 created_at REAL NOT NULL, delivered_at REAL);
CREATE UNIQUE INDEX IF NOT EXISTS session_batch_active
 ON session_batches(conversation) WHERE status != 'drafted';
CREATE TABLE IF NOT EXISTS session_batch_members (
 batch_id TEXT NOT NULL REFERENCES session_batches(id),
 event_id TEXT NOT NULL UNIQUE REFERENCES session_inbox(id),
 position INTEGER NOT NULL, PRIMARY KEY(batch_id, position));
"""


class SessionBatches:
    def __init__(self, inbox):
        self.inbox, self.db = inbox, inbox.db
        self.db.executescript(SCHEMA)

    def events(self, batch_id):
        if not self.db.execute("SELECT 1 FROM session_batches WHERE id=?", (batch_id,)).fetchone():
            raise WorkerError("session_batch_not_found")
        return [dict(row, source=json.loads(row["source"])) for row in self.db.execute(
            "SELECT i.* FROM session_batch_members m JOIN session_inbox i ON i.id=m.event_id "
            "WHERE m.batch_id=? ORDER BY m.position", (batch_id,))]

    def record_delivery(self, conversation):
        self.db.execute(
            "INSERT INTO session_chat_delivery VALUES (?,?) ON CONFLICT(conversation) "
            "DO UPDATE SET delivered_at=MAX(delivered_at,excluded.delivered_at)",
            (conversation, self.inbox.clock()))

    def claim(self):
        now, cfg = self.inbox.clock(), self.inbox.cfg
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            # A process may die after queue acceptance and before persisting the
            # result. Never automatically replay a dispatching/uncertain batch.
            batch = self.db.execute(
                "SELECT * FROM session_batches WHERE status='pending' AND next_retry<=? ORDER BY rowid LIMIT 1",
                (now,)).fetchone()
            if batch is None:
                row = self.db.execute(
                    "SELECT i.* FROM session_inbox i WHERE i.status='pending' AND i.next_retry<=? "
                    "AND NOT EXISTS(SELECT 1 FROM session_batch_members m WHERE m.event_id=i.id) "
                    "AND NOT EXISTS(SELECT 1 FROM session_batches b WHERE b.conversation=i.conversation AND b.status!='drafted') "
                    "AND NOT EXISTS(SELECT 1 FROM session_inbox x WHERE x.conversation=i.conversation "
                    "AND x.status IN ('queued','uncertain')) "
                    "AND NOT EXISTS(SELECT 1 FROM session_chat_delivery d WHERE d.conversation=i.conversation AND d.delivered_at+?>?) "
                    "ORDER BY i.rowid LIMIT 1", (now, cfg.session_delivery_interval_seconds, now)).fetchone()
                if row is None:
                    return None
                members = self.db.execute(
                    "SELECT i.id FROM session_inbox i WHERE i.conversation=? AND i.status='pending' AND i.next_retry<=? "
                    "AND NOT EXISTS(SELECT 1 FROM session_batch_members m WHERE m.event_id=i.id) "
                    "ORDER BY i.rowid LIMIT ?", (row["conversation"], now, cfg.session_batch_messages)).fetchall()
                self.db.execute(
                    "INSERT INTO session_batches(id,conversation,status,created_at) VALUES (?,?,'pending',?)",
                    (row["id"], row["conversation"], now))
                self.db.executemany("INSERT INTO session_batch_members VALUES (?,?,?)",
                                    [(row["id"], member["id"], index) for index, member in enumerate(members)])
                batch = self.db.execute("SELECT * FROM session_batches WHERE id=?", (row["id"],)).fetchone()
            self.db.execute("UPDATE session_batches SET status='dispatching',attempts=attempts+1 WHERE id=?", (batch["id"],))
            self.db.execute(
                "UPDATE session_inbox SET status='uncertain',attempts=attempts+1 WHERE status!='drafted' AND id IN "
                "(SELECT event_id FROM session_batch_members WHERE batch_id=?)", (batch["id"],))
            return dict(batch, attempts=batch["attempts"] + 1)

    def finish(self, batch, status, queue, resume):
        now = self.inbox.clock()
        retry = now + min(900, 30 * 2 ** min(batch["attempts"], 5)) if status == "pending" else 0
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                "UPDATE session_inbox SET status=?,queue_status=?,resume_status=?,next_retry=? "
                "WHERE status NOT IN ('drafted','summarized') AND id IN "
                "(SELECT event_id FROM session_batch_members WHERE batch_id=?)",
                (status, queue, resume, retry, batch["id"]))
            outstanding = self.db.execute(
                "SELECT 1 FROM session_batch_members m JOIN session_inbox i ON i.id=m.event_id "
                "WHERE m.batch_id=? AND i.status!='drafted' LIMIT 1", (batch["id"],)).fetchone()
            if status == "queued" or (status == "uncertain" and not outstanding):
                # An ack can arrive during dispatch even if the subprocess later
                # times out. Keep a conservative interval from this observation.
                self.record_delivery(batch["conversation"])
            self.db.execute(
                "UPDATE session_batches SET status=?,next_retry=?,delivered_at=? WHERE id=?",
                (status if outstanding else "drafted", retry, now if status == "queued" else None, batch["id"]))
            self.inbox.store.event("session.queue", batch["id"], queue)

    def complete(self, event_id):
        # Called inside the caller's acknowledgement transaction. A batch stays
        # active during the queue subprocess even if its draft finishes quickly.
        completed = self.db.execute(
            "SELECT id,conversation,status FROM session_batches WHERE status NOT IN ('dispatching','drafted') AND id IN "
            "(SELECT batch_id FROM session_batch_members WHERE event_id=?) AND NOT EXISTS "
            "(SELECT 1 FROM session_batch_members m JOIN session_inbox i ON i.id=m.event_id "
            "WHERE m.batch_id=session_batches.id AND i.status!='drafted')", (event_id,)).fetchall()
        for batch in completed:
            if batch["status"] == "uncertain":
                self.record_delivery(batch["conversation"])
            self.db.execute("UPDATE session_batches SET status='drafted' WHERE id=?", (batch["id"],))

    def ack(self, batch_id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            events = self.events(batch_id)
            for event in events:
                if event["status"] != "drafted":
                    self.db.execute("UPDATE session_inbox SET status='drafted',drafted_at=? WHERE id=?",
                                    (self.inbox.clock(), event["id"]))
                    self.inbox.store.event("session.drafted", event["id"], "drafted")
            self.complete(events[0]["id"])
        return {"batch_id": batch_id, "status": "drafted", "event_ids": [event["id"] for event in events],
                "external_message_sent": False}

    def reconcile(self, batch_id, delivered):
        """Record an operator-verified queue outcome while the receiver is stopped."""
        with process_lock(self.inbox.cfg.state_dir):
            row = self.db.execute("SELECT * FROM session_batches WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise WorkerError("session_batch_not_found")
            if row["status"] not in {"dispatching", "uncertain"}:
                raise WorkerError("session_batch_not_uncertain")
            self.finish(dict(row), "queued" if delivered else "pending",
                        "reconciled_accepted" if delivered else "reconciled_not_delivered", "unknown")
        return {"batch_id": batch_id, "status": self.db.execute(
            "SELECT status FROM session_batches WHERE id=?", (batch_id,)).fetchone()[0],
                "external_message_sent": False}

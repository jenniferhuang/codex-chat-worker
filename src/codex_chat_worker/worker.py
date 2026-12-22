"""Durable receive, reasoning, approval, watch, and outbox workflow."""

from dataclasses import replace
import re
import time
import uuid

from .models import WorkerError, canonical, fingerprint


def is_question(text, trigger="@worker"):
    return bool("?" in text or "？" in text or (trigger and trigger.casefold() in text.casefold())
                or re.match(r"(?i)^\s*(how\b|what\b|why\b|when\b|where\b|who\b|can\b|could\b|does\b|请问|如何|怎么|是否|为什么)", text))


def approval_digest(draft):
    fields = ("id", "provider", "tenant", "conversation", "source", "sender", "source_digest", "context_digest",
              "summary", "clarified_question", "answer", "evidence_ids", "needs_human", "created", "expires",
              "approval_kind", "reviewer")
    return fingerprint({key: draft[key] for key in fields})


class Worker:
    def __init__(self, config, store, chat, agent, guard, clock=time.time):
        self.cfg = config.validate()
        self.store, self.chat, self.agent, self.guard, self.clock = store, chat, agent, guard, clock

    def verify_identity(self):
        if self.chat.identity() != self.cfg.own_user_id:
            raise WorkerError("authenticated_account_mismatch")

    def bootstrap(self):
        self.verify_identity()
        if any(self.store.meta("boot:" + c) for c in self.cfg.conversation_ids):
            raise WorkerError("already_bootstrapped")
        for conversation in self.cfg.conversation_ids:
            messages = self.chat.snapshot(conversation, None)
            self.ingest(conversation, messages, schedule=False)

    def ingest(self, conversation, messages, schedule=True):
        if conversation not in self.cfg.conversation_ids or any(m.conversation_id != conversation for m in messages):
            raise WorkerError("message_outside_configured_scope")
        now = self.clock()
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            self.expire_watches(now)
            for raw in sorted(messages, key=lambda m: (m.created_at, m.id)):
                message = self.guard.safe_message(raw)
                old = self.store.get_message(conversation, message.id)
                if old and old.digest == message.digest:
                    continue
                self.store.put_message(message)
                if old:
                    for row in self.store.db.execute("SELECT id,status FROM drafts WHERE conversation=? AND source=? AND status IN ('pending','approved')", (conversation, message.id)).fetchall():
                        self.store.transition(row["id"], row["status"], "stale", "source_changed")
                self.store.event("message.updated" if old else "message.received", message.id, now=now)
                if not schedule or message.sender_id == self.cfg.own_user_id:
                    continue
                if old is None:
                    watches = self.store.db.execute("SELECT * FROM watches WHERE conversation=? AND status='open' AND created<=? AND source<>?",
                                                    (conversation, message.created_at, message.id)).fetchall()
                    for watch in watches:
                        changed = self.store.db.execute("INSERT OR IGNORE INTO candidates VALUES (?,?)", (watch["id"], message.id)).rowcount
                        if changed:
                            self.store.event("watch.candidate", watch["id"], now=now)
                if is_question(message.text, self.cfg.trigger_text):
                    self.store.db.execute("""INSERT INTO jobs(conversation,source,status) VALUES (?,?,'pending')
                        ON CONFLICT(conversation,source) DO UPDATE SET status='pending',attempts=0,error=''""", (conversation, message.id))
                    watch_id = uuid.uuid4().hex
                    changed = self.store.db.execute("INSERT OR IGNORE INTO watches VALUES (?,?,?,?,?,'open')",
                                                   (watch_id, conversation, message.id, message.created_at, now + self.cfg.watch_seconds)).rowcount
                    if changed:
                        self.store.event("watch.opened", watch_id, now=now)
                elif old:
                    self.store.db.execute("UPDATE jobs SET status='cancelled' WHERE conversation=? AND source=?", (conversation, message.id))
            self.store.set_meta("boot:" + conversation, "1")

    def expire_watches(self, now=None):
        now = self.clock() if now is None else now
        rows = self.store.db.execute("SELECT id FROM watches WHERE status='open' AND expires<=?", (now,)).fetchall()
        for row in rows:
            self.store.db.execute("UPDATE watches SET status='expired' WHERE id=?", (row[0],))
            self.store.event("watch.expired", row[0], now=now)

    def refresh(self, conversation):
        if not self.store.meta("boot:" + conversation):
            raise WorkerError("bootstrap_required")
        messages = self.chat.snapshot(conversation, self.store.known_ids(conversation))
        self.ingest(conversation, messages)

    def context(self, conversation, source_id):
        source = self.store.get_message(conversation, source_id)
        if source is None:
            raise WorkerError("source_not_found")
        recent = self.store.recent(conversation, self.cfg.context_messages)
        # Always reserve space for the question, even when it predates the window.
        chosen = [replace(source, text=source.text[:self.cfg.context_chars])]
        remaining = self.cfg.context_chars - len(chosen[0].text)
        for message in reversed(recent):
            if message.id == source_id or len(chosen) >= self.cfg.context_messages or remaining <= 0:
                continue
            bounded = replace(message, text=message.text[:remaining])
            chosen.append(bounded)
            remaining -= len(bounded.text)
        chosen.sort(key=lambda m: (m.created_at, m.id))
        digest = fingerprint([{ "id": m.id, "digest": m.digest, "text": m.text} for m in chosen])
        question = next(m for m in chosen if m.id == source_id)
        return question, chosen, digest

    def prepare(self):
        jobs = self.store.db.execute("SELECT * FROM jobs WHERE status='pending' AND attempts<? ORDER BY rowid LIMIT 20", (self.cfg.max_job_attempts,)).fetchall()
        for job in jobs:
            if job["conversation"] not in self.cfg.conversation_ids:
                continue
            with self.store.db:
                self.store.db.execute("UPDATE jobs SET attempts=attempts+1 WHERE conversation=? AND source=?", (job["conversation"], job["source"]))
            try:
                current = self.chat.get_message(job["conversation"], job["source"])
                if current is None or current.conversation_id != job["conversation"]:
                    raise WorkerError("source_changed_or_deleted")
                self.ingest(job["conversation"], [current], schedule=False)
                question, context, digest = self.context(job["conversation"], job["source"])
                if question.sender_id == self.cfg.own_user_id or not is_question(question.text, self.cfg.trigger_text):
                    with self.store.db:
                        self.store.db.execute("UPDATE jobs SET status='cancelled' WHERE conversation=? AND source=?", (job["conversation"], job["source"]))
                    continue
                existing = self.store.db.execute("""SELECT status FROM drafts WHERE conversation=? AND source=?
                    AND (status IN ('sending','uncertain') OR (source_digest=? AND status IN ('pending','approved','sent')))
                    LIMIT 1""", (question.conversation_id, question.id, question.digest)).fetchone()
                if existing:
                    with self.store.db:
                        self.store.db.execute("UPDATE jobs SET status='held',error='source_has_existing_draft' WHERE conversation=? AND source=?", (question.conversation_id, question.id))
                        self.store.event("job.held", question.id, "source_has_existing_draft")
                    continue
                result = self.agent.generate(question, context)
                from .agents import validate_result
                validate_result(result, context)
                for value in (result.summary, result.clarified_question, result.answer):
                    self.guard.check_output(value)
                now = self.clock()
                draft_id = uuid.uuid4().hex
                answer = f"Regarding message {question.id}:\n\n{result.answer}"
                with self.store.db:
                    self.store.db.execute("""INSERT INTO drafts
                        (id,provider,tenant,conversation,source,sender,source_digest,context_digest,summary,clarified_question,
                         answer,evidence_ids,needs_human,status,created,expires)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)""",
                        (draft_id, self.cfg.provider, self.cfg.tenant, question.conversation_id, question.id, question.sender_id,
                         question.digest, digest, result.summary, result.clarified_question, answer, canonical(result.evidence_ids),
                         int(result.needs_human), now, now + self.cfg.ttl_seconds))
                    self.store.db.execute("UPDATE jobs SET status='done',error='' WHERE conversation=? AND source=?", (question.conversation_id, question.id))
                    self.store.event("draft.ready", draft_id, now=now)
                if self.cfg.mode == "auto" and self.automatic_scope(self.store.draft(draft_id)):
                    self.approve(draft_id, reviewer="scoped-policy", automatic=True)
            except WorkerError as error:
                with self.store.db:
                    self.store.db.execute("UPDATE jobs SET error=? WHERE conversation=? AND source=?", (str(error), job["conversation"], job["source"]))
                    self.store.event("job.failed", job["source"], str(error))

    def automatic_scope(self, draft):
        return (self.cfg.mode == "auto" and draft["conversation"] in self.cfg.auto_conversation_ids
                and draft["sender"] in self.cfg.auto_sender_ids and not draft["needs_human"])

    def approve(self, draft_id, reviewer="local-user", automatic=False):
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            draft = self.store.draft(draft_id)
            if self.cfg.mode == "draft":
                raise WorkerError("draft_only_mode")
            if draft["status"] != "pending":
                raise WorkerError("draft_not_pending")
            if draft["expires"] <= self.clock():
                raise WorkerError("draft_expired_redraft_required")
            if draft["conversation"] not in self.cfg.conversation_ids:
                raise WorkerError("draft_outside_configured_scope")
            if automatic and not self.automatic_scope(draft):
                raise WorkerError("automatic_approval_outside_scope")
            self.guard.check_output(draft["answer"])
            draft.update(approval_kind="auto" if automatic else "manual", reviewer=reviewer)
            self.store.db.execute("UPDATE drafts SET status='approved',approval_digest=?,approval_kind=?,reviewer=? WHERE id=? AND status='pending'",
                                  (approval_digest(draft), draft["approval_kind"], reviewer, draft_id))
            self.store.event("draft.approved", draft_id, draft["approval_kind"])

    def dispatch(self):
        if not self.cfg.delivery_enabled or self.cfg.mode == "draft":
            return
        self.verify_identity()
        ids = [row[0] for row in self.store.db.execute("SELECT id FROM drafts WHERE status='approved' ORDER BY created,id")]
        for draft_id in ids:
            draft = self.store.draft(draft_id)
            problem = self.approval_problem(draft)
            if problem:
                self.hold(draft_id, *problem)
                continue
            self.refresh(draft["conversation"])
            current = self.chat.get_message(draft["conversation"], draft["source"])
            if current is None or current.conversation_id != draft["conversation"] or current.digest != draft["source_digest"]:
                self.hold(draft_id, "stale", "source_changed_or_deleted")
                continue
            _, _, digest = self.context(draft["conversation"], draft["source"])
            if digest != draft["context_digest"]:
                self.hold(draft_id, "stale", "context_changed")
                continue
            # Atomic claim serializes with local reviewers. Recheck the entire
            # approval under a write transaction before committing 'sending'.
            with self.store.db:
                self.store.db.execute("BEGIN IMMEDIATE")
                draft = self.store.draft(draft_id)
                problem = self.approval_problem(draft)
                if problem:
                    self.store.transition(draft_id, "approved", *problem)
                    continue
                if not self.store.transition(draft_id, "approved", "sending"):
                    continue
            try:
                remote_id = self.chat.send(draft["conversation"], draft["answer"])
                if not isinstance(remote_id, str) or not remote_id:
                    raise WorkerError("send_missing_message_id")
            except Exception:
                # A provider or transport exception is ambiguous after send.
                # Persist no raw exception or response text.
                with self.store.db:
                    self.store.transition(draft_id, "sending", "uncertain", "send_outcome_unknown")
                continue
            with self.store.db:
                self.store.db.execute("UPDATE drafts SET remote_id=? WHERE id=? AND status='sending'", (remote_id, draft_id))
                self.store.transition(draft_id, "sending", "sent")
                self.store.event("message.sent", draft_id)

    def approval_problem(self, draft):
        if draft["status"] != "approved":
            return "blocked", "approval_no_longer_active"
        if draft["expires"] <= self.clock():
            return "expired", "approval_expired"
        if (draft["provider"], draft["tenant"]) != (self.cfg.provider, self.cfg.tenant) or draft["conversation"] not in self.cfg.conversation_ids:
            return "blocked", "destination_outside_scope"
        if draft["approval_digest"] != approval_digest(draft):
            return "blocked", "approval_content_changed"
        if draft["approval_kind"] == "auto" and not self.automatic_scope(draft):
            return "blocked", "automatic_scope_changed"
        if draft["approval_kind"] not in {"manual", "auto"}:
            return "blocked", "invalid_approval_kind"
        try:
            self.guard.check_output(draft["answer"])
        except WorkerError:
            return "blocked", "sensitive_output_blocked"
        return None

    def hold(self, draft_id, status, error):
        with self.store.db:
            self.store.transition(draft_id, "approved", status, error)

    def reject(self, draft_id):
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            draft = self.store.draft(draft_id)
            if draft["status"] not in {"pending", "approved"}:
                raise WorkerError("draft_cannot_be_rejected")
            self.store.transition(draft_id, draft["status"], "rejected")

    def redraft(self, draft_id):
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            draft = self.store.draft(draft_id)
            if draft["status"] not in {"stale", "rejected", "expired", "blocked"} and not (draft["status"] == "pending" and draft["expires"] <= self.clock()):
                raise WorkerError("draft_cannot_be_requeued")
            if draft["conversation"] not in self.cfg.conversation_ids:
                raise WorkerError("draft_outside_configured_scope")
            existing = self.store.db.execute("""SELECT id FROM drafts WHERE conversation=? AND source=? AND id<>?
                AND status IN ('pending','approved','sending','uncertain','sent') LIMIT 1""",
                (draft["conversation"], draft["source"], draft_id)).fetchone()
            if existing:
                raise WorkerError("source_has_another_active_or_sent_draft")
            self.store.db.execute("UPDATE jobs SET status='pending',attempts=0,error='' WHERE conversation=? AND source=?", (draft["conversation"], draft["source"]))
            self.store.db.execute("UPDATE drafts SET status='replaced' WHERE id=?", (draft_id,))
            self.store.event("draft.requeued", draft_id)

    def resolve(self, draft_id, sent_message_id=None):
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            draft = self.store.draft(draft_id)
            if draft["status"] != "uncertain":
                raise WorkerError("draft_not_uncertain")
            self.store.db.execute("UPDATE drafts SET status=?,remote_id=?,approval_digest='',approval_kind='',reviewer='' WHERE id=?",
                                  ("sent" if sent_message_id else "pending", sent_message_id or "", draft_id))
            self.store.event("draft.reconciled", draft_id, "sent" if sent_message_id else "not_sent")

    def close_watch(self, watch_id):
        with self.store.db:
            changed = self.store.db.execute("UPDATE watches SET status='closed' WHERE id=? AND status='open'", (watch_id,)).rowcount
            if not changed:
                raise WorkerError("open_watch_not_found")
            self.store.event("watch.closed", watch_id)

    def cycle(self):
        self.verify_identity()
        with self.store.db:
            self.expire_watches()
        for conversation in self.cfg.conversation_ids:
            self.refresh(conversation)
        self.prepare()
        self.dispatch()

"""Local review CLI. Only run/dispatch own the receiver/sender process lock."""

import argparse
import getpass
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from .agents import CodexAgent
from .config import load_config
from .demo import run_demo
from .hooks import deliver_hooks
from .models import WorkerError
from .ringcentral import RingCentralAdapter, provider_id
from .security import SecretGuard, process_lock
from .store import Store
from .worker import Worker
from .work_window import is_open


def parser():
    result = argparse.ArgumentParser(description="Native-agent workplace chat bridge")
    result.add_argument("--config", help="Private operator-owned TOML configuration")
    commands = result.add_subparsers(dest="command", required=True)
    for name in ("demo", "doctor", "agent-info", "bootstrap", "drafts", "dispatch", "watches"):
        commands.add_parser(name)
    for name in ("session-run", "session-panel", "session-status", "session-inbox", "session-doctor", "session-reviews"):
        commands.add_parser(name)
    local = commands.add_parser("session-local-read")
    local.add_argument("--limit", type=int, default=50)
    local.add_argument("--before", type=int)
    for name in ("session-show", "session-context", "session-read", "session-ack",
                 "session-batch-read", "session-batch-ack", "session-review"):
        command = commands.add_parser(name)
        command.add_argument("id")
    alerts = commands.add_parser("session-alerts")
    alerts.add_argument("--limit", type=int, default=20)
    reconcile = commands.add_parser("session-batch-reconcile")
    reconcile.add_argument("id")
    outcome = reconcile.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--delivered", action="store_true")
    outcome.add_argument("--not-delivered", action="store_true")
    run = commands.add_parser("run")
    run.add_argument("--once", action="store_true")
    for name in ("show", "approve", "reject", "redraft", "close-watch"):
        command = commands.add_parser(name)
        command.add_argument("id")
    events = commands.add_parser("events")
    events.add_argument("--after", type=int, default=0)
    events.add_argument("--limit", type=int, default=100)
    resolve = commands.add_parser("resolve")
    resolve.add_argument("id")
    outcome = resolve.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--sent-message-id")
    outcome.add_argument("--not-sent", action="store_true")
    return result


def display(value):
    # JSON escapes terminal control characters in untrusted message text.
    print(json.dumps(value, ensure_ascii=False, indent=2))


def run_locked(args, cfg, worker, store):
    with process_lock(cfg.state_dir):
        store.recover_sends()
        if args.command == "bootstrap":
            worker.bootstrap()
            deliver_hooks(cfg, store)
            print("bootstrap_complete")
        elif args.command == "dispatch":
            worker.dispatch()
            deliver_hooks(cfg, store)
            print("dispatch_cycle_complete")
        else:
            failures = 0
            while True:
                try:
                    worker.cycle()
                    deliver_hooks(cfg, store)
                    failures = 0
                    if args.once:
                        print("worker_cycle_complete")
                        return
                except WorkerError as error:
                    if args.once:
                        raise
                    print(str(error), file=sys.stderr)
                    failures = min(failures + 1, 5)
                time.sleep(min(900, cfg.poll_seconds * (2 ** failures)))


def main(argv=None):
    args = parser().parse_args(argv)
    if args.command == "demo":
        run_demo()
        return 0
    if not args.config:
        parser().error("--config is required for this command")
    store = None
    try:
        cfg = load_config(args.config)
        if args.command == "session-panel":
            from .inbox_panel import serve_worker
            return serve_worker(cfg, args.config)
        if args.command == "session-local-read":
            from .passive_inbox import read_inbox
            display(read_inbox(cfg, limit=args.limit, before=args.before))
            return 0
        if cfg.session_inbox_only and args.command not in {
                "session-run", "session-status", "session-inbox", "session-doctor",
                "session-show", "session-reviews", "session-review", "session-alerts", "doctor"}:
            raise WorkerError("inbox_only_disallows_agent_and_write_commands")
        if cfg.session_isolated_drafts and args.command in {
                "run", "bootstrap", "dispatch", "redraft", "session-read", "session-context", "session-batch-read"}:
            raise WorkerError("isolated_drafts_require_session_executor")
        agent = CodexAgent(cfg.codex_executable, cfg.agent_timeout, cfg.codex_expected_version)
        if args.command == "agent-info":
            display(agent.check())
            return 0
        # Scheduled sessions register secrets inside the guarded provider
        # credential loader when a connection is allowed.
        guard = SecretGuard(() if cfg.session_work_hours_only else
                            (os.environ.get(name, "") for name in (cfg.client_id_env, cfg.client_secret_env, cfg.jwt_env)))
        chat = RingCentralAdapter(cfg, guard)
        # Register file-backed secret values before any local review/output check.
        credentials = (chat.check_environment() if cfg.credentials_file is not None
                       and not args.command.startswith("session-") and is_open(cfg, margin=30) else None)
        if args.command.startswith("session-") or cfg.session_isolated_drafts and args.command == "doctor":
            from .ringcentral_session import RingCentralSessionAdapter
            from .session import SessionInbox, batch_payload, check_queue, draft_payload, local_instructions, run_session
            from .session_budget import reviews
            if not cfg.session_thread_id:
                raise WorkerError("session_requires_draft_only")
            if args.command in {"session-run", "session-doctor", "doctor"}:
                report = check_queue(cfg)
                if args.command in {"session-doctor", "doctor"}:
                    if is_open(cfg, margin=30):
                        chat.check_environment()
                        report["credentials"] = "present"
                    else:
                        report["credentials"] = "deferred_outside_work_hours"
                    display(report)
                    return 0
            binding = {"provider": cfg.provider, "server": cfg.server, "tenant": cfg.tenant, "own_user_id": cfg.own_user_id}
            store = Store(cfg.state_dir, binding)
            chat.attach_store(store)
            command = (sys.executable, "-m", "codex_chat_worker", "--config", str(Path(args.config).expanduser().resolve()))
            inbox = SessionInbox(cfg, store, guard, command)
            adapter = RingCentralSessionAdapter(chat, store)
            if args.command == "session-run":
                run_session(inbox, adapter)
            elif args.command == "session-status":
                display({**inbox.status(), "provider_http": chat.state.status(time.time())})
            elif args.command == "session-show":
                # Deduplication needs no remote body or name lookup. Only the
                # context command exposes source text, after backend rendering.
                value = inbox.show(args.id)
                display({key: value[key] for key in ("id", "status", "attempts", "next_retry",
                                                    "queue_status", "resume_status", "drafted_at")})
            elif args.command == "session-batch-read":
                events = inbox.batches.events(args.id)
                active = [event for event in events if event["status"] != "drafted"]
                if not active:
                    display({"batch_id": args.id, "status": "drafted"})
                    return 0
                chat.check_environment()
                if adapter.identity() != cfg.own_user_id:
                    raise WorkerError("provider_identity_mismatch")
                value = batch_payload(adapter, active)
                current = [event for event in inbox.batches.events(args.id) if event["status"] != "drafted"]
                if not current:
                    display({"batch_id": args.id, "status": "drafted"})
                    return 0
                if [event["id"] for event in current] != [event["id"] for event in active]:
                    raise WorkerError("session_batch_changed_read_again")
                display({"batch_id": args.id, "status": "ready",
                         "local_instructions": local_instructions(batch=True),
                         "local_ack_command": [*inbox.command, "session-batch-ack", args.id], **value})
            elif args.command == "session-batch-ack":
                display(inbox.batches.ack(args.id))
            elif args.command == "session-batch-reconcile":
                display(inbox.batches.reconcile(args.id, args.delivered))
            elif args.command in {"session-context", "session-read"}:
                event = inbox.show(args.id)
                if args.command == "session-read" and event["status"] in {"drafted", "summarized"}:
                    display({"event_id": args.id, "status": event["status"]})
                    return 0
                chat.check_environment()
                if adapter.identity() != cfg.own_user_id:
                    raise WorkerError("provider_identity_mismatch")
                value = adapter.context(event["source"])
                if args.command == "session-read":
                    current = inbox.show(args.id)
                    if current["status"] in {"drafted", "summarized"}:
                        display({"event_id": args.id, "status": current["status"]})
                        return 0
                    display({"event_id": args.id, "status": "ready",
                             "local_instructions": local_instructions(),
                             "local_ack_command": [*inbox.command, "session-ack", args.id], **draft_payload(value)})
                else:
                    display({"event_id": args.id, **value})
            elif args.command == "session-ack":
                display(inbox.ack(args.id))
            elif args.command == "session-inbox":
                display([dict(row) for row in store.db.execute(
                    "SELECT id,status,attempts,queue_status,resume_status FROM session_inbox "
                    "WHERE status NOT IN ('drafted','summarized') ORDER BY rowid")])
            elif args.command == "session-alerts":
                display(inbox.alerts(args.limit))
            elif args.command == "session-reviews":
                display(reviews(store.db))
            elif args.command == "session-review":
                display(reviews(store.db, args.id))
            return 0
        if args.command == "doctor":
            credentials = credentials or chat.check_environment()
            codex = agent.check()
            display({"configuration": "ok", "credentials": "present", "credential_source": credentials.source, "codex_flags": "compatible",
                     "codex": codex,
                     "mode": cfg.mode, "delivery_enabled": cfg.delivery_enabled,
                     "live_authentication": "not_checked"})
            return 0
        binding = {"provider": cfg.provider, "server": cfg.server, "tenant": cfg.tenant, "own_user_id": cfg.own_user_id}
        store = Store(cfg.state_dir, binding)
        chat.attach_store(store)
        worker = Worker(cfg, store, chat, agent, guard)
        if args.command in {"bootstrap", "run", "dispatch"}:
            run_locked(args, cfg, worker, store)
        elif args.command == "drafts":
            display(store.drafts())
        elif args.command == "show":
            display(store.draft(args.id))
        elif args.command == "approve":
            worker.approve(args.id, reviewer=getpass.getuser())
            print("draft_approved")
        elif args.command == "reject":
            worker.reject(args.id)
            print("draft_rejected")
        elif args.command == "redraft":
            worker.redraft(args.id)
            print("fresh_reasoning_queued")
        elif args.command == "resolve":
            if args.sent_message_id:
                provider_id(args.sent_message_id)
            worker.resolve(args.id, args.sent_message_id)
            print("uncertain_send_reconciled")
        elif args.command == "watches":
            with store.db:
                worker.expire_watches()
            display(store.watches())
        elif args.command == "close-watch":
            worker.close_watch(args.id)
            print("watch_closed")
        elif args.command == "events":
            if args.after < 0 or not 1 <= args.limit <= 1000:
                raise WorkerError("invalid_event_range")
            display(store.events(args.after, args.limit))
        return 0
    except WorkerError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error):
        print("local_io_or_database_error", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())

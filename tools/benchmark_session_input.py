#!/usr/bin/env python3
"""Compare synthetic session input sizes and queue calls without service access."""

import argparse
import ast
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from codex_chat_worker.config import Config
from codex_chat_worker.ringcentral import RingCentralAdapter
from codex_chat_worker.ringcentral_session import RingCentralSessionAdapter
from codex_chat_worker.security import SecretGuard
from codex_chat_worker.session import SessionInbox, batch_payload, draft_instruction, draft_payload, local_instructions
from codex_chat_worker.store import Store

BASELINE = "609d277d6c228a76d1fb3450b301f8f3419ced8a"
COMMAND = ("/opt/example/releases/0.1.2/venv/bin/python", "-m", "codex_chat_worker",
           "--config", "/private/operator/session.toml")
EVENT_ID = "0" * 32
NOW = datetime(2026, 1, 1, 12, tzinfo=timezone.utc).timestamp()
ALERT = (
    "Hi ![:Person](example-author) **EXAMPLE MR Pipeline Low Passing Rate(NonTestIssue) ReAlert** "
    "[!42](https://git.example.invalid/team/project/-/merge_requests/42)\n"
    "🔔 MR Pipelines PassRate: **0/5 = 0.0%**\n"
    "🦊 Head MR Pipeline (as of 2026/01/01 12:00:00 UTC) failed: "
    "[#81](https://git.example.invalid/team/project/-/pipelines/81)\n"
    "🔗 [Failed Details on Pallas (MR Health Report Record #123)]"
    "(https://reports.example.invalid/ci/sla?id=123)\n"
    "👉 Please review the failed jobs, check whether the code or tests need fixing, "
    "or forward the details to SDET for help if needed.\ncc: ![:Person](example-worker)"
)


def baseline_file(revision, path):
    return subprocess.run(["git", "show", f"{revision}:{path}"], cwd=ROOT,
                          check=True, capture_output=True, text=True).stdout


def baseline_module(revision, filename):
    source = baseline_file(revision, "src/codex_chat_worker/" + filename + ".py")
    module = ModuleType("codex_chat_worker._benchmark_baseline_" + filename)
    module.__package__ = "codex_chat_worker"
    exec(compile(source, "<baseline-" + filename + ">", "exec"), module.__dict__)
    return module, source


def serialized(value):
    # Match the CLI display function, including its final newline.
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def sizes(text):
    return {"characters": len(text), "utf8_bytes": len(text.encode("utf-8"))}


def comparison(before, after):
    old, new = sizes(before), sizes(after)
    return {"before": old, "after": new, "reduction_percent": {
        name: round(100 * (old[name] - new[name]) / old[name], 2) for name in old}}


def config(path):
    return Config(own_user_id="example-worker", conversation_ids=("example-chat",), mode="draft",
                  state_dir=path, session_thread_id="00000000-0000-4000-8000-000000000001",
                  session_person_names={"example-worker": "Example Worker", "example-bot": "Example Bot",
                                        "example-peer": "Example Sender"})


def context_case(cfg, body_chars, baseline, old_adapter_class):
    source = dict(conversation_id="example-chat", sender_id="example-peer", message_id="example-source",
                  created_at=NOW, thread_id="", text="Could you confirm the example review schedule?")
    records, markers = [], []
    for index in range(4):
        marker = f"Example history {index + 1:02d} "
        markers.append(marker)
        body = (marker + "合成内容 example " * (body_chars // 10 + 1))[:body_chars]
        records.append(dict(id=f"example-history-{index}", chatId="example-chat", creatorId="example-peer",
                            creationTime=datetime.fromtimestamp(NOW - 60 * (4 - index), timezone.utc).isoformat(), text=body))
    calls = []

    def api(method, path):
        calls.append((method, path))
        assert method == "GET", "Provider write attempted"
        if path == "/team-messaging/v1/chats/example-chat":
            return {"id": "example-chat", "name": "Example Group", "type": "Team"}
        if path.startswith("/team-messaging/v1/chats/example-chat/posts?"):
            return {"records": list(reversed(records))}
        raise AssertionError("Unexpected provider endpoint")

    def adapter(cls):
        chat = RingCentralAdapter(cfg, SecretGuard([]))
        chat.api = api
        return cls(chat, clock=lambda: NOW)

    previous_context = adapter(old_adapter_class).context(source)
    baseline_gets = len(calls)
    current_context = adapter(RingCentralSessionAdapter).context(source)
    assert current_context == previous_context, "Context selection or rendering changed"
    assert current_context["status"] == "complete"
    assert current_context["returned_messages"] == 4
    before = {"event_id": EVENT_ID, **previous_context}
    after = {"event_id": EVENT_ID, "status": "ready", "local_instructions": local_instructions(),
             "local_ack_command": [*COMMAND, "session-ack", EVENT_ID], **draft_payload(current_context)}
    batch = {"batch_id": EVENT_ID, "status": "ready", "local_instructions": local_instructions(batch=True),
             "local_ack_command": [*COMMAND, "session-batch-ack", EVENT_ID],
             **batch_payload(adapter(RingCentralSessionAdapter),
                             [{"id": EVENT_ID, "source_id": source["message_id"], "source": source}])}
    old, new, batched = serialized(before), serialized(after), serialized(batch)
    assert batch["contexts"][0]["context_markdown"] == previous_context["context_markdown"]
    assert after["context_markdown"] == before["context_markdown"]
    assert after["chat_link_markdown"] == before["chat_link_markdown"] == batch["chat_link_markdown"]
    for marker in markers:
        assert old.count(marker) == 2
        assert new.count(marker) == batched.count(marker) == 1
    show = serialized(dict(id=EVENT_ID, status="queued", attempts=1, next_retry=0.0,
                           queue_status="accepted", resume_status="requested", drafted_at=None))
    ack = serialized(dict(event_id=EVENT_ID, status="drafted", external_message_sent=False))
    batch_ack = serialized(dict(batch_id=EVENT_ID, status="drafted", event_ids=[EVENT_ID], external_message_sent=False))
    old_protocol = baseline.draft_instruction(COMMAND, EVENT_ID) + show + old + ack
    return {"history_messages": 4, "characters_per_history_body": body_chars,
            "single_read_response": comparison(old, new),
            "notice_and_all_command_responses": comparison(old_protocol, draft_instruction(COMMAND, EVENT_ID) + new + ack),
            "routed_one_member_batch_notice_and_all_command_responses": comparison(
                old_protocol, draft_instruction(COMMAND, EVENT_ID, batch=True) + batched + batch_ack),
            "history_body_copies": {"before": 2, "after": 1},
            "baseline_and_current_context_equal": True, "named_native_link_preserved": True,
            "mocked_provider_gets_per_context_excluding_identity": baseline_gets, "provider_writes": 0}


def alert_batch(cfg, count, inbox_class, enabled):
    conversations = tuple(f"example-alert-chat-{index}" for index in range(count))
    cfg = replace(cfg, conversation_ids=conversations, session_local_alert_senders=
                  {cid: ["example-bot"] for cid in conversations} if enabled else {})
    store = Store(cfg.state_dir)
    try:
        inbox = inbox_class(cfg, store, SecretGuard([]), COMMAND, clock=lambda: 1)
        for index, cid in enumerate(conversations):
            assert inbox.accept(dict(conversation_id=cid, sender_id="example-bot",
                                     message_id=f"example-alert-{index}", created_at=NOW, thread_id="", text=ALERT))
        calls = []

        def queue(*args, **kwargs):
            calls.append(args)
            return SimpleNamespace(returncode=0, stderr="")

        while inbox.route_one(queue):
            pass
        summaries = inbox.alerts(limit=100) if hasattr(inbox, "alerts") else []
        assert len(summaries) == (count if enabled else 0)
        assert len(calls) == (0 if enabled else count)
        states = {row[0]: row[1] for row in store.db.execute("SELECT status,COUNT(*) FROM session_inbox GROUP BY status")}
        return {"events_in_independent_chats": count, "queue_invocations": len(calls),
                "durable_local_summaries": len(summaries), "event_states": states,
                "provider_requests": 0, "provider_writes": 0}
    finally:
        store.close()


def timeline(cfg, arrivals, end, inbox_class):
    cfg = replace(cfg, conversation_ids=tuple(sorted({cid for _, cid, _ in arrivals})))
    clock = [NOW - 1]
    store = Store(cfg.state_dir)
    inbox = inbox_class(cfg, store, SecretGuard([]), COMMAND, clock=lambda: clock[0])
    deliveries = []
    try:
        def queue(*args, **kwargs):
            deliveries.append({"at_seconds": int(clock[0] - NOW)})
            return SimpleNamespace(returncode=0, stderr="")

        for tick in sorted(set(range(0, end + 1, 5)) | {arrival[0] for arrival in arrivals}):
            clock[0] = NOW + tick
            if tick in (400, 800):
                store.close()
                store = Store(cfg.state_dir)
                inbox = inbox_class(cfg, store, SecretGuard([]), COMMAND, clock=lambda: clock[0])
            for offset, cid, mid in arrivals:
                if offset == tick:
                    assert inbox.accept(dict(conversation_id=cid, sender_id="example-peer", message_id=mid,
                                             created_at=clock[0] + .001, thread_id="", text="Synthetic body " + mid))
            while inbox.route_one(queue):
                queued = store.db.execute("SELECT id,conversation,source_id FROM session_inbox WHERE status='queued' ORDER BY rowid").fetchall()
                assert queued
                deliveries[-1].update(chat=queued[0]["conversation"], message_ids=[row["source_id"] for row in queued])
                if hasattr(inbox, "batches"):
                    inbox.batches.ack(queued[0]["id"])
                else:
                    for row in queued:
                        inbox.ack(row["id"])
        expected = sorted((cid, mid) for _, cid, mid in arrivals)
        actual = sorted((row["chat"], mid) for row in deliveries for mid in row["message_ids"])
        assert expected == actual, "Missing or duplicate source IDs"
        if hasattr(inbox, "batches"):
            last = {}
            for row in deliveries:
                assert row["chat"] not in last or row["at_seconds"] - last[row["chat"]] >= 600
                last[row["chat"]] = row["at_seconds"]
        return {"incoming_messages": len(arrivals), "queue_invocations": len(deliveries),
                "all_source_ids_preserved_once": True, "simulated_restarts_at_seconds": [400, 800],
                "deliveries": deliveries}
    finally:
        store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default=BASELINE)
    parser.add_argument("--alert-count", type=int, default=20, choices=range(1, 101), metavar="1..100")
    args = parser.parse_args()
    baseline, source = baseline_module(args.baseline, "session")
    renderer, _ = baseline_module(args.baseline, "ringcentral_session")
    function = next(node for node in ast.parse(source).body
                    if isinstance(node, ast.FunctionDef) and node.name == "draft_instruction")
    function_hash = hashlib.sha256(ast.get_source_segment(source, function).encode()).hexdigest()
    assert baseline_file(args.baseline, "src/codex_chat_worker/context.py") == (ROOT / "src/codex_chat_worker/context.py").read_text()
    same_chat = [(offset, "example-chat", f"example-post-{index:02d}") for index, offset in enumerate(
        [0, *range(30, 301, 30), *range(630, 871, 30)])]
    independent = [(0, "example-chat", "a1"), (60, "example-chat", "a2"),
                   (90, "example-other", "b1"), (120, "example-other", "b2"),
                   (599, "example-chat", "a3"), (650, "example-chat", "a4"),
                   (689, "example-other", "b3")]
    with tempfile.TemporaryDirectory() as directory, patch("socket.socket", side_effect=AssertionError("Network access forbidden")):
        root = Path(directory)
        batching = {}
        for name, arrivals in (("twenty_same_chat_messages", same_chat), ("independent_chats", independent)):
            before = timeline(config(root / (name + "-before")), arrivals, 1200, baseline.SessionInbox)
            after = timeline(config(root / (name + "-after")), arrivals, 1200, SessionInbox)
            batching[name] = {"before": before, "after": after, "queue_invocation_reduction_percent":
                              round(100 * (before["queue_invocations"] - after["queue_invocations"]) / before["queue_invocations"], 2)}
        result = {
            "measurement_scope": "synthetic_protocol_bytes_and_mocked_queue_invocations_only",
            "baseline_commit": args.baseline, "baseline_notice_function_sha256": function_hash,
            "python_version": platform.python_version(), "fixtures": "synthetic_only",
            "network_connections": 0, "service_messages_sent": 0,
            "notice": comparison(baseline.draft_instruction(COMMAND, EVENT_ID), draft_instruction(COMMAND, EVENT_ID)),
            "batch_notice": comparison(baseline.draft_instruction(COMMAND, EVENT_ID), draft_instruction(COMMAND, EVENT_ID, batch=True)),
            "required_command_sequence": {"before": ["session-show", "session-context", "session-ack"],
                                          "single_event_after": ["session-read", "session-ack"],
                                          "batch_after": ["session-batch-read", "session-batch-ack"],
                                          "count_reduction_percent_per_delivery": 33.33},
            "context_cases": [context_case(config(root / "context"), length, baseline, renderer.RingCentralSessionAdapter)
                              for length in (40, 200, 2000)],
            "batching": batching,
            "alert_batch": {"baseline": alert_batch(config(root / "alerts-before"), args.alert_count, baseline.SessionInbox, False),
                            "default_current": alert_batch(config(root / "alerts-default"), args.alert_count, SessionInbox, False),
                            "opt_in_local_summaries": alert_batch(config(root / "alerts-opt-in"), args.alert_count, SessionInbox, True)},
            "limitations": ["No model invocation or tokenizer was used",
                            "No real token, cost, model-turn or latency savings measured",
                            "Byte totals include returned local instructions and ack argv, exclude tool envelopes and generated drafts",
                            "Queue invocations represent mocked delivery attempts with simulated immediate local acknowledgement",
                            "Synthetic command paths affect absolute notice size",
                            "Local summaries require operator opt-in and are not displayed automatically in Codex",
                            "No live runtime or configuration was changed"],
        }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

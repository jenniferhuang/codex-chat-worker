"""A complete, synthetic, network-free workflow."""

from dataclasses import replace
from pathlib import Path
import tempfile

from .agents import DemoAgent
from .config import Config
from .models import Message
from .security import SecretGuard
from .store import Store
from .worker import Worker


class MemoryChat:
    def __init__(self):
        self.messages = [Message("release-note", "demo-chat", "demo-teammate", "Staging release: 14:00 UTC.", 1)]
        self.sent = []

    def identity(self):
        return "demo-worker"

    def snapshot(self, conversation_id, known_ids):
        return [m for m in self.messages if m.conversation_id == conversation_id]

    def get_message(self, conversation_id, message_id):
        return next((m for m in self.messages if m.conversation_id == conversation_id and m.id == message_id), None)

    def send(self, conversation_id, text):
        message_id = "demo-sent-" + str(len(self.sent) + 1)
        self.sent.append((conversation_id, text))
        self.messages.append(Message(message_id, conversation_id, self.identity(), text, 4 + len(self.sent)))
        return message_id


def run_demo():
    with tempfile.TemporaryDirectory(prefix="chat-worker-demo-") as directory:
        cfg = replace(Config(), state_dir=Path(directory), own_user_id="demo-worker", conversation_ids=("demo-chat",), delivery_enabled=True)
        store = Store(cfg.state_dir)
        try:
            chat = MemoryChat()
            worker = Worker(cfg, store, chat, DemoAgent(), SecretGuard())
            worker.bootstrap()
            chat.messages.append(Message("release-question", "demo-chat", "demo-requester", "When is the staging release?", 2))
            worker.cycle()
            draft = store.draft(store.drafts()[0]["id"])
            print("OFFLINE DEMO — synthetic data, no service or model calls")
            print("Summary:", draft["summary"])
            print("Clarified question:", draft["clarified_question"])
            print("Draft:", draft["answer"])
            print("Before approval:", draft["status"], "| sends:", len(chat.sent))
            worker.approve(draft["id"], reviewer="demo-reviewer")
            worker.dispatch()
            print("After approval:", store.draft(draft["id"])["status"], "| sends:", len(chat.sent))
            chat.messages.append(Message("human-followup", "demo-chat", "demo-teammate", "Confirmed in the release calendar.", 10))
            worker.cycle()
            watch = store.watches()[0]
            print("Watch:", watch["status"], "| later human candidates:", watch["candidate_count"])
            print("Events recorded:", len(store.events(limit=1000)))
        finally:
            store.close()

"""Provider-independent data and adapter contracts."""

from dataclasses import asdict, dataclass, field
import hashlib
import json
from typing import Protocol


class WorkerError(Exception):
    """A fixed, safe-to-display error code; never wrap raw service errors."""


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def fingerprint(value):
    # Integrity binding for local review, not an authentication mechanism.
    return hashlib.sha256(canonical(value).encode()).hexdigest()


@dataclass(frozen=True)
class Message:
    id: str
    conversation_id: str
    sender_id: str
    text: str
    created_at: float
    updated_at: str = ""
    original_fingerprint: str = field(default="", repr=False)

    @property
    def digest(self):
        if self.original_fingerprint:
            return self.original_fingerprint
        value = asdict(self)
        value.pop("original_fingerprint")
        return fingerprint(value)

    def agent_data(self):
        return {k: v for k, v in asdict(self).items() if k != "original_fingerprint"}


@dataclass(frozen=True)
class AgentResult:
    summary: str
    clarified_question: str
    answer: str
    evidence_ids: list[str]
    needs_human: bool


class ChatAdapter(Protocol):
    def identity(self) -> str: ...

    def snapshot(self, conversation_id: str, known_ids: set[str] | None) -> list[Message]:
        """None bootstraps one recent page; otherwise recover overlap or raise."""
        ...

    def get_message(self, conversation_id: str, message_id: str) -> Message | None: ...

    def send(self, conversation_id: str, text: str) -> str: ...


class AgentAdapter(Protocol):
    def generate(self, question: Message, context: list[Message]) -> AgentResult: ...

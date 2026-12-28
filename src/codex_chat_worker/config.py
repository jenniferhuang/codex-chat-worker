"""Trusted local configuration with references to private credentials."""

from dataclasses import dataclass, field
from pathlib import Path
import re
import tomllib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import WorkerError


@dataclass(frozen=True)
class Config:
    provider: str = "ringcentral"
    tenant: str = "example"
    own_user_id: str = "example-worker"
    conversation_ids: tuple[str, ...] = ()
    state_dir: Path = Path("~/.local/state/codex-chat-worker")
    delivery_enabled: bool = False
    poll_seconds: int = 60
    page_size: int = 100
    max_pages: int = 10
    context_messages: int = 40
    context_chars: int = 20000
    watch_seconds: int = 86400
    max_job_attempts: int = 3
    trigger_text: str = "@worker"
    mode: str = "manual"
    ttl_seconds: int = 3600
    auto_conversation_ids: tuple[str, ...] = ()
    auto_sender_ids: tuple[str, ...] = ()
    server: str = "https://platform.ringcentral.com"
    client_id_env: str = "RC_CLIENT_ID"
    client_secret_env: str = "RC_CLIENT_SECRET"
    jwt_env: str = "RC_JWT"
    credentials_file: Path | None = None
    credentials_jwt_label: str = ""
    codex_executable: str = "codex"
    codex_expected_version: str = ""
    agent_timeout: int = 180
    hook_command: tuple[str, ...] = ()
    hook_timeout: int = 10
    session_thread_id: str = ""
    session_queue_executable: str = "codex"
    session_queue_home: Path | None = None
    session_workdir: Path | None = None
    session_reader_command: tuple[str, ...] = ()
    session_direct_mentions: bool = False
    session_delivery_interval_seconds: int = 600
    session_batch_messages: int = 100
    session_context_messages: int = 4
    session_context_older_messages: int = 2
    session_context_max_pages: int = 3
    session_display_timezone: str = "UTC"
    session_person_names: dict[str, str] = field(default_factory=dict)
    session_conversation_names: dict[str, str] = field(default_factory=dict)
    session_local_alert_senders: dict[str, list[str]] = field(default_factory=dict)
    session_isolated_drafts: bool = False
    session_inbox_only: bool = False
    session_work_hours_only: bool = False
    session_requests_per_day: int = 20
    session_requests_per_hour: int = 4
    session_tokens_per_day: int = 100000
    session_input_tokens: int = 4096
    session_output_tokens: int = 768
    session_model: str = "ringapi/gpt-6.1-sol"
    session_model_base_url: str = "https://ringapi.int.rclabenv.com/v1"
    session_model_key_file: Path | None = None

    def validate(self):
        if self.provider != "ringcentral" or self.mode not in {"draft", "manual", "auto"}:
            raise WorkerError("unsupported_provider_or_mode")
        if self.server not in {"https://platform.ringcentral.com", "https://platform.devtest.ringcentral.com"}:
            raise WorkerError("untrusted_platform_origin")
        ids = (self.tenant, self.own_user_id, *self.conversation_ids, *self.auto_conversation_ids, *self.auto_sender_ids)
        if not self.conversation_ids or any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,200}", v) for v in ids):
            raise WorkerError("invalid_identity_or_scope")
        if len(set(self.conversation_ids)) != len(self.conversation_ids):
            raise WorkerError("duplicate_conversation")
        if self.mode == "auto" and (not self.auto_conversation_ids or not self.auto_sender_ids):
            raise WorkerError("automatic_approval_requires_both_scopes")
        if not set(self.auto_conversation_ids) <= set(self.conversation_ids):
            raise WorkerError("automatic_scope_outside_configured_chats")
        for key, lo, hi in (("poll_seconds", 1, 86400), ("page_size", 1, 250), ("max_pages", 1, 100),
                            ("context_messages", 1, 200), ("context_chars", 1000, 100000),
                            ("watch_seconds", 1, 2592000), ("max_job_attempts", 1, 10),
                            ("ttl_seconds", 1, 86400), ("agent_timeout", 1, 1800), ("hook_timeout", 1, 60)):
            value = getattr(self, key)
            if type(value) is not int or not lo <= value <= hi:
                raise WorkerError("invalid_numeric_configuration")
        if type(self.delivery_enabled) is not bool:
            raise WorkerError("invalid_delivery_flag")
        for name in (self.client_id_env, self.client_secret_env, self.jwt_env):
            if not isinstance(name, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,100}", name):
                raise WorkerError("invalid_environment_reference")
        if (self.credentials_file is not None and not isinstance(self.credentials_file, Path)
                or not isinstance(self.credentials_jwt_label, str)
                or len(self.credentials_jwt_label) > 200 or "\x00" in self.credentials_jwt_label
                or (self.credentials_file is None) != (not self.credentials_jwt_label)):
            raise WorkerError("invalid_credential_source_reference")
        if not isinstance(self.trigger_text, str) or len(self.trigger_text) > 100:
            raise WorkerError("invalid_question_trigger")
        if not isinstance(self.codex_executable, str) or not self.codex_executable.strip() or "\x00" in self.codex_executable:
            raise WorkerError("invalid_agent_executable")
        if (not isinstance(self.codex_expected_version, str)
                or len(self.codex_expected_version) > 100
                or (self.codex_expected_version and not re.fullmatch(
                    r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?",
                    self.codex_expected_version))):
            raise WorkerError("invalid_agent_expected_version")
        if any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in self.hook_command):
            raise WorkerError("invalid_hook_command")
        if not isinstance(self.session_thread_id, str):
            raise WorkerError("invalid_session_thread")
        if any(type(v) is not bool for v in (self.session_isolated_drafts, self.session_inbox_only, self.session_work_hours_only)):
            raise WorkerError("invalid_session_limits")
        if self.session_inbox_only and not self.session_isolated_drafts:
            raise WorkerError("inbox_only_requires_bounded_session_profile")
        # Zero disables the independent hourly cap. Daily request and token
        # budgets still bound execution, including failed reservations.
        for key, low, high in (("session_requests_per_day", 1, 20), ("session_requests_per_hour", 0, 20),
                               ("session_tokens_per_day", 1, 100000), ("session_input_tokens", 1024, 4096),
                               ("session_output_tokens", 128, 768)):
            if type(getattr(self, key)) is not int or not low <= getattr(self, key) <= high:
                raise WorkerError("invalid_session_limits")
        if self.session_isolated_drafts:
            if (not self.session_thread_id or self.mode != "draft" or self.delivery_enabled
                    or not self.session_work_hours_only
                    or any(type(getattr(self, key)) is not int or not low <= getattr(self, key) <= high
                           for key, low, high in (("agent_timeout", 1, 25),
                                                  ("session_delivery_interval_seconds", 600, 86400),
                                                  ("context_chars", 1000, 6000),
                                                  ("session_batch_messages", 1, 2),
                                                  ("session_context_max_pages", 1, 1),
                                                  ("session_context_messages", 1, 4),
                                                  ("session_context_older_messages", 1, 2)))
                    or self.session_display_timezone != "Asia/Shanghai" or self.hook_command):
                raise WorkerError("isolated_drafts_require_bounded_draft_profile")
            if (self.session_model_base_url != "https://ringapi.int.rclabenv.com/v1"
                    or self.session_model != "ringapi/gpt-6.1-sol"
                    or not self.session_inbox_only and (not isinstance(self.session_model_key_file, Path)
                                                       or not self.session_model_key_file.is_absolute())):
                raise WorkerError("invalid_isolated_model_configuration")
        if self.session_thread_id:
            if not re.fullmatch(
                    r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", self.session_thread_id):
                raise WorkerError("invalid_session_thread")
            if self.mode != "draft" or self.delivery_enabled:
                raise WorkerError("session_requires_draft_only")
        if (not isinstance(self.session_queue_executable, str) or not self.session_queue_executable.strip()
                or "\x00" in self.session_queue_executable
                or type(self.session_direct_mentions) is not bool):
            raise WorkerError("invalid_session_configuration")
        for key, lo, hi in (("session_delivery_interval_seconds", 1, 86400), ("session_batch_messages", 1, 100),
                            ("session_context_messages", 1, 200),
                            ("session_context_older_messages", 1, 200), ("session_context_max_pages", 1, 5)):
            if type(getattr(self, key)) is not int or not lo <= getattr(self, key) <= hi:
                raise WorkerError("invalid_session_context_limit")
        try:
            ZoneInfo(self.session_display_timezone)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise WorkerError("invalid_session_timezone") from None
        for value in (self.session_queue_home, self.session_workdir):
            if value is not None and (not isinstance(value, Path) or not value.is_absolute()):
                raise WorkerError("invalid_session_path")
        if (not isinstance(self.session_reader_command, tuple)
                or any(not isinstance(arg, str) or not arg or "\x00" in arg or len(arg) > 4096
                       for arg in self.session_reader_command)
                or (self.session_reader_command and not Path(self.session_reader_command[0]).is_absolute())):
            raise WorkerError("invalid_session_reader_command")
        for mapping in (self.session_person_names, self.session_conversation_names):
            if not isinstance(mapping, dict) or any(
                    not isinstance(k, str) or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,200}", k)
                    or not isinstance(v, str) or len(v) > 200 or any(ord(c) < 32 for c in v)
                    for k, v in mapping.items()):
                raise WorkerError("invalid_session_name_map")
        if not isinstance(self.session_local_alert_senders, dict) or any(
                not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,200}", cid)
                or not isinstance(senders, list) or not senders
                or any(not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,200}", sid)
                       for sid in senders)
                or len(set(senders)) != len(senders)
                for cid, senders in self.session_local_alert_senders.items()):
            raise WorkerError("invalid_session_alert_scope")
        return self


def load_config(path):
    try:
        with Path(path).expanduser().open("rb") as handle:
            data = tomllib.load(handle)
        allowed = {"worker", "approval", "ringcentral", "agent", "hooks", "session"}
        if set(data) - allowed:
            raise WorkerError("unknown_configuration_section")
        mapping = {
            "worker": {key: key for key in ("provider", "tenant", "own_user_id", "conversation_ids", "state_dir", "delivery_enabled", "poll_seconds", "page_size", "max_pages", "context_messages", "context_chars", "watch_seconds", "max_job_attempts", "trigger_text")},
            "approval": {key: key for key in ("mode", "ttl_seconds", "auto_conversation_ids", "auto_sender_ids")},
            "ringcentral": {key: key for key in ("server", "client_id_env", "client_secret_env", "jwt_env", "credentials_file", "credentials_jwt_label")},
            "agent": {"executable": "codex_executable", "expected_version": "codex_expected_version",
                      "timeout_seconds": "agent_timeout"},
            "hooks": {"command": "hook_command", "timeout_seconds": "hook_timeout"},
            "session": {name: "session_" + name for name in (
                "thread_id", "queue_executable", "queue_home", "workdir", "reader_command", "direct_mentions",
                "delivery_interval_seconds", "batch_messages",
                "context_messages", "context_older_messages", "context_max_pages",
                "display_timezone", "person_names", "conversation_names", "local_alert_senders",
                "isolated_drafts", "inbox_only", "work_hours_only", "requests_per_day", "requests_per_hour",
                "tokens_per_day", "input_tokens", "output_tokens", "model", "model_base_url", "model_key_file")},
        }
        # Accept older private profiles while switching their default to four
        # individual messages. A round count cannot be converted to a post count.
        mapping["session"]["context_rounds"] = None
        values = {}
        for section, fields in mapping.items():
            block = data.get(section, {})
            if not isinstance(block, dict) or set(block) - set(fields):
                raise WorkerError("unknown_configuration_key")
            for name, value in block.items():
                target = fields[name]
                if target is None:
                    if type(value) is not int or not 2 <= value <= 5:
                        raise WorkerError("invalid_session_context_limit")
                    continue
                if target in {"conversation_ids", "auto_conversation_ids", "auto_sender_ids", "hook_command",
                              "session_reader_command"}:
                    if not isinstance(value, list):
                        raise WorkerError("invalid_configuration_list")
                    value = tuple(value)
                values[target] = value
        state = Path(values.get("state_dir", Config.state_dir)).expanduser()
        if not state.is_absolute():
            state = Path(path).expanduser().resolve().parent / state
        values["state_dir"] = state
        if "credentials_file" in values:
            source = Path(values["credentials_file"]).expanduser()
            if not source.is_absolute():
                source = Path(path).expanduser().resolve().parent / source
            values["credentials_file"] = source
        for key in ("session_queue_home", "session_workdir", "session_model_key_file"):
            if key in values:
                location = Path(values[key]).expanduser()
                if not location.is_absolute():
                    location = Path(path).expanduser().resolve().parent / location
                values[key] = location
        return Config(**values).validate()
    except WorkerError:
        raise
    except (OSError, ValueError, TypeError):
        raise WorkerError("configuration_unreadable_or_invalid") from None

"""Original text-only adapter using RingCentral's public Team Messaging REST API."""

import base64
from dataclasses import dataclass, field
from datetime import datetime
import json
import math
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .credential_source import load_credentials
from .models import Message, WorkerError
from .provider_http import ProviderState, request_kind
from .work_window import require_open


HTTP_TIMEOUT = 30
ISOLATED_POST_PATHS = frozenset({
    "/restapi/oauth/token", "/restapi/oauth/wstoken",
})


def provider_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,200}", value):
        raise WorkerError("invalid_provider_identifier")
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass
class HTTPResult:
    status: int
    value: object
    headers: dict = field(default_factory=dict)

    def __iter__(self):
        # Preserve compatibility with small two-value test/custom transports.
        return iter((self.status, self.value))


class HTTPTransport:
    def __init__(self):
        self.opener = build_opener(NoRedirect())

    def request(self, method, url, headers, data=None):
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=HTTP_TIMEOUT) as response:
                body = response.read(2_000_001)
                if len(body) > 2_000_000:
                    raise WorkerError("provider_response_too_large")
                return HTTPResult(response.status, json.loads(body), dict(response.headers))
        except HTTPError as error:
            with error:
                try:
                    body = error.read(2_000_001)
                    value = json.loads(body) if len(body) <= 2_000_000 else None
                except (OSError, ValueError, UnicodeError):
                    value = None
                return HTTPResult(error.code, value, dict(error.headers or {}))
        except (OSError, URLError, ValueError):
            raise WorkerError("provider_transport_or_json_error") from None


class RingCentralAdapter:
    def __init__(self, config, guard, transport=None, clock=time.monotonic, wall_clock=time.time):
        self.cfg = config.validate()
        self.guard, self.transport, self.clock = guard, transport or HTTPTransport(), clock
        self.token, self.expires = "", 0
        self.wall_clock, self.state = wall_clock, ProviderState()

    def attach_store(self, store):
        self.state = ProviderState(store.db)

    def _require_request_allowed(self, method, path):
        require_open(self.cfg, self.wall_clock(), margin=HTTP_TIMEOUT)
        if (self.cfg.session_isolated_drafts and method != "GET"
                and not (method == "POST" and path in ISOLATED_POST_PATHS)):
            raise WorkerError("isolated_provider_write_denied")

    def _request(self, method, path, headers, data=None, auth=False):
        self._require_request_allowed(method, path)
        kind = request_kind(method, path)
        self.state.check(kind, self.wall_clock())
        self._require_request_allowed(method, path)
        response = self.transport.request(method, self.cfg.server + path, headers, data)
        status, value = response
        failure = self.state.observe(kind, status, value, getattr(response, "headers", {}), self.wall_clock(), auth)
        return status, value, failure

    def check_environment(self):
        require_open(self.cfg, self.wall_clock(), margin=HTTP_TIMEOUT)
        credentials = load_credentials(self.cfg)
        for value in (credentials.client_id, credentials.client_secret, credentials.jwt):
            self.guard.add(value)
        return credentials

    def authenticate(self):
        self._require_request_allowed("POST", "/restapi/oauth/token")
        credentials = self.check_environment()
        client_id, secret, assertion = credentials.client_id, credentials.client_secret, credentials.jwt
        basic = base64.b64encode((client_id + ":" + secret).encode()).decode()
        self.guard.add(basic)
        status, value, failure = self._request("POST", "/restapi/oauth/token",
            {"Authorization": "Basic " + basic, "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}).encode(), auth=True)
        if status != 200:
            raise failure or WorkerError("provider_auth_http_" + str(status))
        try:
            token = value["access_token"]
            lifetime = float(value["expires_in"])
            if not isinstance(token, str) or not token or not math.isfinite(lifetime) or lifetime <= 0 or "\n" in token or "\r" in token:
                raise ValueError()
        except (KeyError, TypeError, ValueError):
            raise WorkerError("invalid_provider_token_response") from None
        self.token, self.expires = token, self.clock() + max(0, lifetime - 60)
        self.guard.add(token)

    def api(self, method, path, payload=None, allow_missing=False):
        self._require_request_allowed(method, path)
        self.state.check(request_kind(method, path), self.wall_clock())
        if not self.token or self.clock() >= self.expires:
            self.authenticate()
        body = json.dumps(payload).encode() if payload is not None else None
        for attempt in range(2 if method == "GET" else 1):
            status, value, failure = self._request(method, path,
                {"Authorization": "Bearer " + self.token, "Accept": "application/json", "Content-Type": "application/json"}, body)
            if 200 <= status < 300:
                if not isinstance(value, dict):
                    raise WorkerError("invalid_provider_object")
                return value
            if allow_missing and status == 404:
                return None
            if status == 401 and method == "GET" and attempt == 0:
                self.authenticate()
                continue
            raise failure or WorkerError("provider_http_" + str(status))

    def identity(self):
        return provider_id(self.api("GET", "/team-messaging/v1/persons/~").get("id"))

    @staticmethod
    def normalize(value, expected_conversation=None):
        try:
            message_id, sender = provider_id(value["id"]), provider_id(value["creatorId"])
            # The public post model has used groupId as well as chatId.
            conversation = provider_id(value.get("chatId", value.get("groupId")))
            if value.get("chatId") is not None and value.get("groupId") is not None and value["chatId"] != value["groupId"]:
                raise WorkerError("provider_conversation_mismatch")
            if expected_conversation is not None and conversation != expected_conversation:
                raise WorkerError("provider_conversation_mismatch")
            text = value.get("text", "")
            if not isinstance(text, str) or len(text) > 200000:
                raise WorkerError("invalid_provider_text")
            created = datetime.fromisoformat(value["creationTime"].replace("Z", "+00:00"))
            if created.tzinfo is None:
                raise ValueError()
            updated = value.get("lastModifiedTime", "")
            if not isinstance(updated, str) or len(updated) > 100:
                raise ValueError()
            return Message(message_id, conversation, sender, text, created.timestamp(), updated)
        except WorkerError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError):
            raise WorkerError("invalid_provider_message") from None

    def snapshot(self, conversation_id, known_ids):
        provider_id(conversation_id)
        if conversation_id not in self.cfg.conversation_ids:
            raise WorkerError("chat_outside_configured_scope")
        base = "/team-messaging/v1/chats/" + quote(conversation_id, safe="") + "/posts"
        pending, visited, messages = [None], set(), {}
        overlap = False
        for _ in range(self.cfg.max_pages):
            if not pending:
                break
            token = pending.pop(0)
            visited.add(token)
            params = {"recordCount": self.cfg.page_size}
            if token is not None:
                params["pageToken"] = token
            value = self.api("GET", base + "?" + urlencode(params))
            records = value.get("records")
            if not isinstance(records, list) or len(records) > 1000:
                raise WorkerError("invalid_provider_page")
            for record in records:
                message = self.normalize(record, conversation_id)
                messages.setdefault(message.id, message)
                overlap = overlap or (known_ids is not None and message.id in known_ids)
            if known_ids is None or overlap:
                return sorted(messages.values(), key=lambda m: (m.created_at, m.id))
            navigation = value.get("navigation", {})
            if not isinstance(navigation, dict):
                raise WorkerError("invalid_provider_navigation")
            # Providers expose navigation tokens rather than stable offsets.
            # Visit each direction once; never follow a returned URI/host.
            for key in ("prevPageToken", "nextPageToken"):
                candidate = navigation.get(key)
                if candidate is not None:
                    if not isinstance(candidate, str) or len(candidate) > 8192:
                        raise WorkerError("invalid_provider_page_token")
                    if candidate and candidate not in visited and candidate not in pending:
                        pending.append(candidate)
        if known_ids or pending:
            raise WorkerError("poll_gap_overlap_not_recovered")
        return sorted(messages.values(), key=lambda m: (m.created_at, m.id))

    def get_message(self, conversation_id, message_id):
        if conversation_id not in self.cfg.conversation_ids:
            raise WorkerError("chat_outside_configured_scope")
        value = self.api("GET", "/team-messaging/v1/posts/" + quote(provider_id(message_id), safe=""), allow_missing=True)
        return self.normalize(value, conversation_id) if value is not None else None

    def send(self, conversation_id, text):
        provider_id(conversation_id)
        self._require_request_allowed("POST", "/team-messaging/v1/chats/" + conversation_id + "/posts")
        if conversation_id not in self.cfg.conversation_ids or not self.cfg.delivery_enabled:
            raise WorkerError("delivery_not_enabled_for_chat")
        self.guard.check_output(text)
        value = self.api("POST", "/team-messaging/v1/chats/" + quote(conversation_id, safe="") + "/posts", {"text": text})
        return provider_id(value.get("id"))

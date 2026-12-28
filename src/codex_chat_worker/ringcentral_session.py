"""RingCentral push/replay and bounded context for the generic session inbox."""

from datetime import datetime
import json
import math
import re
import time
import unicodedata
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
import uuid
from zoneinfo import ZoneInfo

from .context import context_limit, render_context
from .models import WorkerError
from .provider_http import ProviderHTTPError
from .ringcentral import provider_id
from .work_window import is_open, require_open


MENTION = re.compile(r"!\[:(Person|Team)\]\(([^)\r\n]*)\)", re.IGNORECASE)
NAME_TTL = 24 * 60 * 60
NAME_FAILURE_TTL = 5 * 60
NAME_LOOKUP_LIMIT = 32
EVENT_ERRORS = frozenset({
    "invalid_provider_identifier", "provider_conversation_mismatch", "invalid_provider_text",
    "invalid_provider_message", "invalid_provider_mentions",
})
EVENT_FIELDS = ("id", "creatorId", "chatId", "groupId", "type", "eventType", "text",
                "creationTime", "lastModifiedTime", "threadId", "parentPostId", "mentions")
EVENT_OUTCOMES = ("normalized", "ignored_non_added", "ignored_service", "rejected")


def event_shape(raw):
    """Return a bounded diagnostic containing no provider values or identifiers."""
    def kind(key):
        if key not in raw:
            return "missing"
        value = raw[key]
        if value is None:
            return "null"
        return {str: "string", bool: "boolean", int: "number", float: "number",
                list: "array", dict: "object"}.get(type(value), "other")
    event = raw.get("eventType", "missing")
    return {"event_type": event if event in ("PostAdded", "PostChanged", "PostRemoved", "missing") else "other",
            "fields": {key: kind(key) for key in EVENT_FIELDS}}


def plain_name(value):
    return " ".join("".join(" " if unicodedata.category(c).startswith("C") else c for c in value).split())[:200]


def display_name(value):
    """Keep provider names on one line and inert in Markdown/HTML."""
    value = plain_name(value)
    value = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\\x60*_{}\[\]()!#|~])", r"\\\1", value)


class RingCentralSessionAdapter:
    def __init__(self, adapter, store=None, clock=time.time):
        self.chat, self.cfg, self.guard = adapter, adapter.cfg, adapter.guard
        self.names = dict(self.cfg.session_person_names)
        self.store, self.clock, self.name_cache = store, clock, {}
        self.name_lookups = 0

    def _cached(self, key):
        value = self.name_cache.get(key)
        if value is None and self.store is not None:
            try:
                value = json.loads(self.store.meta(key, "null"))
            except (TypeError, ValueError):
                value = None
        now = self.clock()
        if (isinstance(value, dict) and isinstance(value.get("expires_at"), (int, float))
                and now < value["expires_at"] <= now + NAME_TTL
                and isinstance(value.get("name"), str) and len(value["name"]) <= 200
                and isinstance(value.get("failed"), bool)):
            self.name_cache[key] = value
            return value
        return None

    def _cache(self, key, name, failed=False, **fields):
        entry = {"name": name, "failed": failed,
                 "expires_at": self.clock() + (NAME_FAILURE_TTL if failed else NAME_TTL), **fields}
        self.name_cache[key] = entry
        if self.store is not None:
            with self.store.db:
                self.store.set_meta(key, json.dumps(entry))
        return entry

    @staticmethod
    def _name_id(identifier, warnings):
        try:
            provider_id(identifier)
            if identifier in {".", ".."}:
                raise WorkerError("invalid_provider_identifier")
            return True
        except WorkerError:
            warnings.add("invalid_provider_mention")
            return False

    def _lookup_allowed(self, warnings):
        if self.name_lookups >= NAME_LOOKUP_LIMIT:
            warnings.add("name_lookup_limit")
            return False
        if self._cached("session.name.cooldown") is not None:
            warnings.add("name_lookup_rate_limited")
            return False
        self.name_lookups += 1
        return True

    @staticmethod
    def _valid_request_error(detail):
        return (isinstance(detail, dict) and (not detail or (
            set(detail) == {"http_status", "request", "provider_code", "reason", "retry_at", "deferred"}
            and type(detail.get("http_status")) is int and 400 <= detail["http_status"] <= 599
            and detail.get("request") == "get_chat_info"
            and isinstance(detail.get("provider_code"), str)
            and (not detail["provider_code"] or re.fullmatch(r"[A-Z][A-Z0-9_-]{1,63}", detail["provider_code"]))
            and detail.get("reason") in ("team_membership_required", "rate_limited", "provider_rejected")
            and type(detail.get("retry_at")) in (int, float)
            and math.isfinite(detail["retry_at"]) and detail["retry_at"] >= 0
            and isinstance(detail.get("deferred"), bool))))

    def _lookup_failure(self, error, warnings, request):
        # Persist diagnostic codes only, never arbitrary provider response text.
        code = str(error)
        code = code if re.fullmatch(r"provider_[a-z0-9_]{1,80}", code) else "provider_name_unavailable"
        detail = {}
        if isinstance(error, ProviderHTTPError):
            raw = error.details()
            detail = {"http_status": error.status, "request": request,
                      "provider_code": raw["provider_code"] if re.fullmatch(
                          r"[A-Z][A-Z0-9_-]{1,63}", raw["provider_code"]) else "",
                      "reason": raw["reason"], "retry_at": raw["retry_at"], "deferred": raw["deferred"]}
        if code == "provider_http_429":
            self._cache("session.name.cooldown", "", failed=True)
            warnings.add("name_lookup_rate_limited")
        return code, detail

    def _plain(self, name):
        return plain_name(self.guard.redact(plain_name(self.guard.redact(name))))

    def _person_name(self, identifier, warnings):
        if not self._name_id(identifier, warnings):
            return "Person invalid ID"
        configured = self._plain(self.names.get(identifier, ""))
        if configured:
            return configured
        key = "session.name.Person." + identifier
        entry = self._cached(key)
        if entry is None:
            if not self._lookup_allowed(warnings):
                return "Person " + identifier
            try:
                value = self.chat.api("GET", "/team-messaging/v1/persons/" + quote(identifier, safe=""))
                if not isinstance(value, dict) or str(value.get("id")) != identifier:
                    raise WorkerError("provider_name_identity_mismatch")
                parts = [value.get(k) or "" for k in ("firstName", "lastName")]
                if any(not isinstance(part, str) for part in parts):
                    raise WorkerError("invalid_provider_name")
                name = self._plain(" ".join(parts))
                if not name:
                    raise WorkerError("provider_name_unavailable")
                entry = self._cache(key, name)
            except WorkerError as error:
                self._lookup_failure(error, warnings, "get_person_info")
                entry = self._cache(key, "", failed=True)
        if entry["failed"]:
            warnings.add("person_lookup_failed")
        return self._plain(entry["name"]) or "Person " + identifier

    def _chat_info(self, identifier, warnings, errors=None):
        empty = {"name": "", "failed": True, "chat_type": "", "members": [],
                 "members_incomplete": True, "error": "", "request_error": {}}
        if not self._name_id(identifier, warnings):
            return empty
        key = "session.name.Team." + identifier
        entry = self._cached(key)
        # Refresh legacy title-only entries so direct-chat scope and member titles
        # can never depend on which presentation performed the first lookup.
        if entry is not None and not (
                isinstance(entry.get("chat_type"), str)
                and entry["chat_type"] in {"", "everyone", "team", "group", "direct", "personal"}
                and isinstance(entry.get("members"), list) and len(entry["members"]) <= NAME_LOOKUP_LIMIT
                and all(isinstance(m, str) and re.fullmatch(r"[A-Za-z0-9_.:@-]{1,200}", m)
                        and m not in {".", ".."} for m in entry["members"])
                and len(set(entry["members"])) == len(entry["members"])
                and isinstance(entry.get("members_incomplete"), bool)
                and isinstance(entry.get("error"), str)
                and (not entry["error"] or re.fullmatch(r"provider_[a-z0-9_]{1,80}", entry["error"]))
                and self._valid_request_error(entry.get("request_error"))):
            entry = None
        if entry is None:
            if not self._lookup_allowed(warnings):
                return empty
            try:
                value = self.chat.api("GET", "/team-messaging/v1/chats/" + quote(identifier, safe=""))
                if not isinstance(value, dict) or str(value.get("id")) != identifier:
                    raise WorkerError("provider_conversation_mismatch")
                name = value.get("name") or ""
                if not isinstance(name, str):
                    raise WorkerError("invalid_provider_name")
                name = self._plain(name)
                kind = str(value.get("type", "")).casefold()
                kind = kind if kind in {"everyone", "team", "group", "direct", "personal"} else ""
                members, incomplete = [], False
                if not name and kind in {"direct", "group", "personal"}:
                    raw = value.get("members")
                    incomplete = not isinstance(raw, list) or not raw or len(raw) > NAME_LOOKUP_LIMIT
                    for member in (raw[:NAME_LOOKUP_LIMIT] if isinstance(raw, list) else []):
                        mid = member.get("id") if isinstance(member, dict) else None
                        if not isinstance(mid, str) or not self._name_id(mid, warnings):
                            incomplete = True
                        elif mid not in members:
                            members.append(mid)
                entry = self._cache(key, name, chat_type=kind, members=members,
                                    members_incomplete=incomplete, error="", request_error={})
            except WorkerError as error:
                code, detail = self._lookup_failure(error, warnings, "get_chat_info")
                entry = self._cache(key, "", failed=True, chat_type="", members=[],
                                    members_incomplete=True, error=code, request_error=detail)
        if entry["failed"]:
            warnings.add("team_lookup_failed")
            if entry["error"]:
                warnings.add(entry["error"])
            if errors is not None and entry["request_error"] and entry["request_error"] not in errors:
                errors.append(entry["request_error"])
        return entry

    def _conversation_title(self, identifier, info, warnings, fallback="Chat"):
        configured = self._plain(self.cfg.session_conversation_names.get(identifier, ""))
        if configured:
            return configured
        if info["name"]:
            return self._plain(info["name"])
        if info["chat_type"] in {"direct", "group", "personal"}:
            members = [self._person_name(mid, warnings) for mid in info["members"]]
            if info["members_incomplete"] or any(name == "Person " + mid for name, mid in zip(members, info["members"])):
                warnings.add("conversation_name_incomplete")
            if members:
                title = " — ".join(members)
                if len(title) > 200:
                    warnings.add("conversation_name_incomplete")
                return self._plain(title)
        warnings.add("conversation_name_unavailable")
        return fallback + " " + identifier

    def _name(self, kind, identifier, warnings):
        if kind == "Person":
            return display_name(self._person_name(identifier, warnings))
        if not self._name_id(identifier, warnings):
            return "Team invalid ID"
        configured = self._plain(self.cfg.session_conversation_names.get(identifier, ""))
        if configured:
            return display_name(configured)
        info = self._chat_info(identifier, warnings)
        return display_name(self._conversation_title(identifier, info, warnings, "Team"))

    def _mentions(self, text, warnings):
        def replace(match):
            return "@" + self._name(match[1].title(), match[2], warnings)
        text = MENTION.sub(replace, text)
        # Malformed mention syntax must not survive as a Markdown image either.
        text, malformed = re.subn(r"!\[:(Person|Team)\]", r"@\1", text, flags=re.IGNORECASE)
        if malformed:
            warnings.add("invalid_provider_mention")
        return self.guard.redact(text)

    def identity(self):
        return self.chat.identity()

    @staticmethod
    def link(conversation):
        identifier = provider_id(conversation)
        if identifier in {".", ".."}:
            raise WorkerError("invalid_provider_identifier")
        return "rcapp://l/messages/" + quote(identifier, safe="")

    def normalize(self, raw, conversation=None):
        if not isinstance(raw, dict) or raw.get("type", "TextMessage") != "TextMessage":
            return None
        # Edit/delete notifications can omit fields required by a new post.
        # This receiver only drafts newly added posts, so exclude them first.
        if raw.get("eventType", "PostAdded") != "PostAdded":
            return None
        # Some service notifications have TextMessage type but no person actor.
        if raw.get("creatorId") is None:
            return None
        raw = dict(raw)
        if conversation is not None:
            raw.setdefault("chatId", conversation)
        message = self.guard.safe_message(self.chat.normalize(raw, conversation))
        thread = raw.get("threadId") or ""
        if thread:
            provider_id(thread)
        parent = raw.get("parentPostId") or ""
        if parent:
            provider_id(parent)
        mentions = raw.get("mentions") or []
        if not isinstance(mentions, list):
            raise WorkerError("invalid_provider_mentions")
        mentioned = any(isinstance(m, dict) and str(m.get("id", "")) == self.cfg.own_user_id
                        and str(m.get("type", "Person")).casefold() == "person" for m in mentions)
        mentioned = mentioned or bool(re.search(
            r"!\[:Person\]\(" + re.escape(self.cfg.own_user_id) + r"\)", raw.get("text", "")))
        return {"message_id": message.id, "conversation_id": message.conversation_id,
                "sender_id": message.sender_id, "created_at": message.created_at,
                "text": message.text, "thread_id": thread, "parent_post_id": parent,
                "is_parent": raw.get("isParent") is True, "directly_mentioned": mentioned,
                "added": raw.get("eventType", "PostAdded") == "PostAdded"}

    def _observe_event(self, raw, outcome, error=None):
        if self.store is None:
            return
        key = "session.provider_events"
        with self.store.db:
            saved = json.loads(self.store.meta(key, "{}"))
            counts = {name: saved.get("counts", {}).get(name, 0) for name in EVENT_OUTCOMES}
            counts[outcome] += 1
            saved["counts"] = counts
            saved["last_observed_at"] = self.clock()
            if outcome in {"rejected", "ignored_non_added"}:
                detail = {**event_shape(raw), "observed_at": self.clock()}
                if outcome == "rejected":
                    detail["reason"] = str(error) if str(error) in EVENT_ERRORS else "invalid_provider_message"
                saved["last_" + outcome] = detail
            self.store.set_meta(key, json.dumps(saved, sort_keys=True))

    def _receive_post(self, raw, accept, heartbeat):
        try:
            post = self.normalize(raw)
        except WorkerError as error:
            self._observe_event(raw, "rejected", error)
            heartbeat("invalid_provider_event")
            return
        if post is None:
            outcome = "ignored_non_added" if raw.get("eventType", "PostAdded") != "PostAdded" else "ignored_service"
            self._observe_event(raw, outcome)
            return
        self._observe_event(raw, "normalized")
        # Local inbox failures must reach the reconnect handler with their own
        # error, rather than being misreported as invalid remote content.
        accept(post, "websocket")

    def page(self, path, token="", count=100):
        params = {"recordCount": count}
        if token:
            params["pageToken"] = token
        value = self.chat.api("GET", path + "?" + urlencode(params))
        records, nav = value.get("records"), value.get("navigation") or {}
        if (not isinstance(records, list) or len(records) > 1000 or not isinstance(nav, dict)
                or any(not isinstance(p, dict) for p in records)):
            raise WorkerError("invalid_provider_page")
        token = nav.get("prevPageToken") or ""
        if not isinstance(token, str) or len(token) > 8192:
            raise WorkerError("invalid_provider_page_token")
        return records, token

    def posts_page(self, conversation, token="", count=100):
        return self.page("/team-messaging/v1/chats/" + quote(provider_id(conversation), safe="") + "/posts", token, count)

    def thread_posts_page(self, conversation, thread, token="", count=50):
        return self.page("/team-messaging/v1/chats/" + quote(provider_id(conversation), safe="")
                         + "/threads/" + quote(provider_id(thread), safe="") + "/posts", token, count)

    def get_post(self, conversation, message):
        value = self.chat.api("GET", "/team-messaging/v1/chats/" + quote(provider_id(conversation), safe="")
                              + "/posts/" + quote(provider_id(message), safe=""))
        if str(value.get("id")) != message:
            raise WorkerError("provider_message_mismatch")
        return value

    def conversations_page(self, token=""):
        raw, next_token = self.page("/team-messaging/v1/chats", token, 250)
        records = []
        for value in raw:
            try:
                created = datetime.fromisoformat(value["lastModifiedTime"].replace("Z", "+00:00"))
                if created.tzinfo is None:
                    continue
                records.append({"conversation_id": provider_id(str(value["id"])), "updated_at": created.timestamp()})
            except (KeyError, TypeError, ValueError, AttributeError, WorkerError):
                continue
        return records, next_token

    def _person(self, person, warnings):
        return self._name("Person", person, warnings)

    def render_source(self, post, warnings):
        zone = ZoneInfo(self.cfg.session_display_timezone)
        return {**post, "sender_name": self._person(post["sender_id"], warnings),
                "text": self._mentions(post["text"], warnings),
                "display_time": datetime.fromtimestamp(post["created_at"], zone).strftime("%Y/%m/%d %H:%M:%S")}

    def render_receipt(self, post):
        """Resolve bounded presentation metadata without history or a model."""
        self.name_lookups = 0
        warnings = set()
        info = self._chat_info(post["conversation_id"], warnings)
        title = self._conversation_title(post["conversation_id"], info, warnings)
        def mention(match):
            kind, identifier = match[1].title(), match[2]
            if kind == "Person":
                name = self._person_name(identifier, warnings)
            else:
                name = self._conversation_title(identifier, self._chat_info(identifier, warnings), warnings, "Team")
            return "@" + name
        # The browser renders textContent. Keep names as plain text here.
        text = self.guard.redact(MENTION.sub(mention, post["text"]))
        return {**post, "sender_name": self._person_name(post["sender_id"], warnings),
                "text": text, "chat_name": title,
                "warnings": sorted(warnings)}

    def context(self, source, exclude_message_ids=()):
        self.name_lookups = 0
        cid, anchor = source["conversation_id"], source["created_at"]
        warnings, records, tokens, errors = set(), {}, set(), []
        zone = ZoneInfo(self.cfg.session_display_timezone)
        # Freeze the date once so a slow read crossing midnight is consistent.
        now = self.clock()

        def selection():
            ordered = sorted(records.values(), key=lambda p: (p["created_at"], p["message_id"]))
            policy = context_limit(ordered, anchor, zone, now, self.cfg.session_context_messages,
                                   self.cfg.session_context_older_messages)
            return ordered, policy

        _, policy = selection()
        requested = policy["requested_messages"]
        token, exhausted, pages = "", False, 0
        chat = self._chat_info(cid, warnings, errors)
        title = self._conversation_title(cid, chat, warnings)
        direct = chat["chat_type"] == "direct"
        thread = source.get("thread_id", "")
        scope = "thread" if thread else ("direct_chat" if direct else "chat")
        try:
            parent = source.get("parent_post_id") or (source["message_id"] if source.get("is_parent") else "")

            def include(value):
                post = self.normalize(value, cid)
                if (post is None or post["message_id"] == source["message_id"]
                        or post["message_id"] in exclude_message_ids or post["created_at"] >= anchor):
                    return
                if scope == "thread" and post["thread_id"] != thread and post["message_id"] != parent:
                    return
                if scope == "chat" and post["thread_id"]:
                    return
                records.setdefault(post["message_id"], post)

            for pages in range(1, self.cfg.session_context_max_pages + 1):
                raw, next_token = (self.thread_posts_page(cid, thread, token, 50) if scope == "thread"
                                   else self.posts_page(cid, token, 50))
                for value in raw:
                    if scope == "thread" and value.get("threadId") == thread and value.get("parentPostId"):
                        candidate = provider_id(value["parentPostId"])
                        if parent and parent != candidate:
                            raise WorkerError("provider_thread_parent_mismatch")
                        parent = candidate
                    include(value)
                _, policy = selection()
                requested = policy["requested_messages"]
                # Replies and their parent are separate resources. Only add the
                # parent at the end, never across an unknown pagination gap.
                if scope == "thread" and not next_token and len(records) < requested:
                    if not parent:
                        original = self.get_post(cid, source["message_id"])
                        if original.get("threadId") != thread:
                            raise WorkerError("provider_thread_mismatch")
                        parent = original.get("parentPostId") or (source["message_id"] if original.get("isParent") else "")
                    if parent and parent != source["message_id"] and parent not in records:
                        root = self.get_post(cid, parent)
                        if root.get("threadId") not in (None, "", thread):
                            raise WorkerError("provider_thread_mismatch")
                        include(root)
                _, policy = selection()
                requested = policy["requested_messages"]
                token = next_token
                exhausted = not token
                if len(records) >= requested or exhausted:
                    break
                if token in tokens:
                    raise WorkerError("provider_history_pagination_stalled")
                tokens.add(token)
        except WorkerError as error:
            warnings.add(str(error))
            if isinstance(error, ProviderHTTPError):
                errors.append(error.details())
        def bounded(posts):
            while posts and (len(posts) > self.cfg.context_messages
                             or sum(len(p["text"]) for p in posts) > self.cfg.context_chars):
                warnings.add("context_size_limit")
                posts = posts[1:]
            return posts

        ordered, policy = selection()
        requested = policy["requested_messages"]
        selected = bounded(ordered[-requested:])

        rendered_source = self.render_source(source, warnings)
        messages = [self.render_source(p, warnings) for p in selected]
        # Expanded names must also respect the history character budget.
        messages = bounded(messages)
        status = ("partial_error" if warnings - {"context_size_limit"} else
                  "complete" if len(messages) == requested and not warnings else
                  "retrieval_limit" if not exhausted or warnings else "insufficient_history")
        presentation = render_context(messages, plain_name(self.guard.redact(str(title))), zone, anchor)
        conversation_name = display_name(self.guard.redact(str(title)))
        chat_url = self.link(cid)
        return {"source_trust": "untrusted_external_content", "source": rendered_source,
                "conversation_name": conversation_name, "chat_url": chat_url,
                "chat_link_markdown": f"[{conversation_name}]({chat_url})",
                "scope": scope, "display_timezone": self.cfg.session_display_timezone,
                **policy, **presentation,
                "status": status, "warnings": sorted(warnings), "request_errors": errors,
                "pages": pages, "messages": messages}

    def stream(self, accept, confirmed, heartbeat, maintenance, stopped):
        require_open(self.cfg, self.clock(), margin=15)
        if stopped():
            return
        try:
            import websocket
        except ImportError:
            raise WorkerError("install_session_dependency_extra") from None
        token = self.chat.api("POST", "/restapi/oauth/wstoken")
        parts = urlsplit(str(token.get("uri") or ""))
        secret = token.get("ws_access_token")
        if (parts.scheme != "wss" or not parts.hostname or not parts.hostname.endswith(".ringcentral.com")
                or parts.username or parts.password or not isinstance(secret, str) or not secret):
            raise WorkerError("invalid_provider_websocket_token")
        self.guard.add(secret)
        query = dict(parse_qsl(parts.query))
        query["access_token"] = secret
        uri = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
        require_open(self.cfg, self.clock(), margin=15)
        ws = websocket.create_connection(uri, timeout=15)
        try:
            ws.settimeout(5)
            request_id = str(uuid.uuid4())
            require_open(self.cfg, self.clock(), margin=5)
            ws.send(json.dumps([{"type": "ClientRequest", "messageId": request_id, "method": "POST",
                                 "path": "/restapi/v1.0/subscription/"},
                                {"eventFilters": ["/team-messaging/v1/posts"],
                                 "deliveryMode": {"transportType": "WebSocket"}}]))
            started = last_received = last_ping = time.monotonic()
            subscribed = False
            while not stopped():
                if not is_open(self.cfg, self.clock(), margin=5):
                    return
                now = time.monotonic()
                if not subscribed and now - started > 30 or now - last_received > 90:
                    raise WorkerError("provider_websocket_heartbeat_timeout")
                if now - started > 3000:
                    return
                if now - last_ping >= 25:
                    require_open(self.cfg, self.clock(), margin=5)
                    ws.ping()
                    last_ping = now
                try:
                    require_open(self.cfg, self.clock(), margin=5)
                    opcode, raw = ws.recv_data(control_frame=True)
                    last_received = time.monotonic()
                except websocket.WebSocketTimeoutException:
                    opcode, raw = None, None
                if stopped() or not is_open(self.cfg, self.clock()):
                    return
                if opcode == websocket.ABNF.OPCODE_CLOSE:
                    raise WorkerError("provider_websocket_closed")
                if opcode in (websocket.ABNF.OPCODE_TEXT, websocket.ABNF.OPCODE_BINARY):
                    if len(raw) > 2_000_000:
                        raise WorkerError("provider_response_too_large")
                    try:
                        frame = json.loads(raw)
                    except (ValueError, UnicodeError):
                        continue
                    header = frame[0] if isinstance(frame, list) and frame and isinstance(frame[0], dict) else {}
                    if header.get("messageId") == request_id and header.get("type") in ("ClientResponse", "ClientRequest"):
                        if not 200 <= int(header.get("status") or 0) < 300:
                            raise WorkerError("provider_subscription_rejected")
                        if not subscribed:
                            confirmed()
                        subscribed = True
                    if subscribed:
                        for item in frame if isinstance(frame, list) else [frame]:
                            if stopped() or not is_open(self.cfg, self.clock()):
                                return
                            if isinstance(item, dict) and isinstance(item.get("body"), dict):
                                self._receive_post(item["body"], accept, heartbeat)
                if subscribed:
                    if stopped() or not is_open(self.cfg, self.clock()):
                        return
                    heartbeat()
                if stopped() or not is_open(self.cfg, self.clock()):
                    return
                maintenance()
        finally:
            ws.close()

"""RingCentral push/replay and bounded context for the generic session inbox."""

from datetime import datetime
import json
import re
import time
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
import uuid
from zoneinfo import ZoneInfo

from .models import WorkerError
from .ringcentral import provider_id


def select_rounds(posts, own, requested):
    turns = []
    for post in sorted(posts, key=lambda p: (p["created_at"], p["message_id"])):
        side = post["sender_id"] == own
        if not turns or turns[-1][0] != side:
            turns.append((side, []))
        turns[-1][1].append(post)
    pairs = [i for i in range(len(turns) - 1) if turns[i][0] and not turns[i + 1][0]]
    chosen = pairs[-requested:]
    start = chosen[0] if chosen else max(0, len(turns) - 1)
    return [post for _, turn in turns[start:] for post in turn], len(chosen)


class RingCentralSessionAdapter:
    def __init__(self, adapter):
        self.chat, self.cfg, self.guard = adapter, adapter.cfg, adapter.guard
        self.names = dict(self.cfg.session_person_names)

    def identity(self):
        return self.chat.identity()

    @staticmethod
    def link(conversation):
        return "https://app.ringcentral.com/l/messages/" + quote(provider_id(conversation), safe="")

    def normalize(self, raw, conversation=None):
        if not isinstance(raw, dict) or raw.get("type", "TextMessage") != "TextMessage":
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
        mentions = raw.get("mentions") or []
        if not isinstance(mentions, list):
            raise WorkerError("invalid_provider_mentions")
        mentioned = any(isinstance(m, dict) and str(m.get("id", "")) == self.cfg.own_user_id
                        and str(m.get("type", "Person")).casefold() == "person" for m in mentions)
        mentioned = mentioned or bool(re.search(
            r"!\[:Person\]\(" + re.escape(self.cfg.own_user_id) + r"\)", raw.get("text", "")))
        return {"message_id": message.id, "conversation_id": message.conversation_id,
                "sender_id": message.sender_id, "created_at": message.created_at,
                "text": message.text, "thread_id": thread, "directly_mentioned": mentioned,
                "added": raw.get("eventType", "PostAdded") == "PostAdded"}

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
        if person not in self.names:
            try:
                value = self.chat.api("GET", "/team-messaging/v1/persons/" + quote(provider_id(person), safe=""))
                if str(value.get("id")) != person:
                    raise WorkerError("provider_person_mismatch")
                self.names[person] = " ".join(str(value.get(k) or "").strip() for k in ("firstName", "lastName")).strip()
            except WorkerError:
                warnings.add("person_lookup_failed")
                self.names[person] = ""
        return self.guard.redact(self.names[person] or "Person " + person)

    def context(self, source):
        cid, anchor = source["conversation_id"], source["created_at"]
        warnings, records, tokens = set(), {}, set()
        scope, title = "unavailable", self.cfg.session_conversation_names.get(cid, "Chat " + cid)
        selected, count, token, boundary, pages = [], 0, "", False, 0
        try:
            chat = self.chat.api("GET", "/team-messaging/v1/chats/" + quote(provider_id(cid), safe=""))
            if str(chat.get("id")) != cid:
                raise WorkerError("provider_conversation_mismatch")
            title = self.cfg.session_conversation_names.get(cid) or chat.get("name") or title
            direct = str(chat.get("type", "")).casefold() == "direct"
            thread = source.get("thread_id", "")
            scope = "direct_chat" if direct else ("thread" if thread else "chat")
            for pages in range(1, self.cfg.session_context_max_pages + 1):
                raw, next_token = self.posts_page(cid, token, 50)
                for value in raw:
                    post = self.normalize(value, cid)
                    if post is None or post["message_id"] == source["message_id"] or post["created_at"] >= anchor:
                        continue
                    if scope == "thread" and post["thread_id"] != thread and post["message_id"] != thread:
                        continue
                    if scope == "chat" and post["thread_id"]:
                        continue
                    records.setdefault(post["message_id"], post)
                selected, count = select_rounds(list(records.values()), self.cfg.own_user_id, self.cfg.session_context_rounds)
                oldest = min(records.values(), key=lambda p: (p["created_at"], p["message_id"])) if records else None
                boundary = not next_token or bool(selected and oldest and selected[0] != oldest)
                token = next_token
                if count >= self.cfg.session_context_rounds and boundary or not token:
                    break
                if token in tokens:
                    raise WorkerError("provider_history_pagination_stalled")
                tokens.add(token)
        except WorkerError as error:
            warnings.add(str(error))
        # A leftmost turn at an unknown page boundary may be incomplete.
        if not boundary and selected and count:
            selected, count = select_rounds(selected, self.cfg.own_user_id, max(0, count - 1)) if count > 1 else ([], 0)
        while selected and (len(selected) > self.cfg.context_messages
                            or sum(len(p["text"]) for p in selected) > self.cfg.context_chars):
            warnings.add("context_size_limit")
            if count > 1:
                selected, count = select_rounds(selected, self.cfg.own_user_id, count - 1)
            else:
                selected, count = [], 0
        zone = ZoneInfo(self.cfg.session_display_timezone)

        def display(post):
            return {**post, "sender_name": self._person(post["sender_id"], warnings),
                    "display_time": datetime.fromtimestamp(post["created_at"], zone).strftime("%Y/%m/%d %H:%M:%S")}

        rendered_source, messages = display(source), [display(p) for p in selected]
        status = ("partial_error" if warnings - {"context_size_limit"} else
                  "complete" if count == self.cfg.session_context_rounds and boundary and not warnings else
                  "retrieval_limit" if token or warnings else "insufficient_history")
        return {"source_trust": "untrusted_external_content", "source": rendered_source,
                "conversation_name": self.guard.redact(str(title))[:200], "chat_url": self.link(cid),
                "scope": scope, "display_timezone": self.cfg.session_display_timezone,
                "requested_rounds": self.cfg.session_context_rounds, "returned_rounds": count,
                "status": status, "warnings": sorted(warnings), "pages": pages, "messages": messages}

    def stream(self, accept, confirmed, heartbeat, maintenance, stopped):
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
        ws = websocket.create_connection(uri, timeout=15)
        try:
            request_id = str(uuid.uuid4())
            ws.send(json.dumps([{"type": "ClientRequest", "messageId": request_id, "method": "POST",
                                 "path": "/restapi/v1.0/subscription/"},
                                {"eventFilters": ["/team-messaging/v1/posts"],
                                 "deliveryMode": {"transportType": "WebSocket"}}]))
            ws.settimeout(5)
            started = last_received = last_ping = time.monotonic()
            subscribed = False
            while not stopped():
                now = time.monotonic()
                if not subscribed and now - started > 30 or now - last_received > 90:
                    raise WorkerError("provider_websocket_heartbeat_timeout")
                if now - started > 3000:
                    return
                if now - last_ping >= 25:
                    ws.ping()
                    last_ping = now
                try:
                    opcode, raw = ws.recv_data(control_frame=True)
                    last_received = time.monotonic()
                except websocket.WebSocketTimeoutException:
                    opcode, raw = None, None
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
                            if isinstance(item, dict) and isinstance(item.get("body"), dict):
                                try:
                                    post = self.normalize(item["body"])
                                    if post:
                                        accept(post, "websocket")
                                except WorkerError:
                                    heartbeat("invalid_provider_event")
                if subscribed:
                    heartbeat()
                maintenance()
        finally:
            ws.close()

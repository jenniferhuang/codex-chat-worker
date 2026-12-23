"""Safe provider diagnostics and cooldowns shared by local reader processes."""

from datetime import timezone
from email.utils import parsedate_to_datetime
import json
import math
import re

from .models import WorkerError


class ProviderHTTPError(WorkerError):
    def __init__(self, status, request, provider_code="", retry_at=0, deferred=False, auth=False):
        super().__init__(("provider_auth_http_" if auth else "provider_http_") + str(status))
        self.status, self.request, self.provider_code = status, request, provider_code
        self.retry_at, self.deferred = retry_at, deferred

    def details(self):
        return {"http_status": self.status, "request": self.request,
                "provider_code": self.provider_code,
                "reason": "team_membership_required" if self.provider_code == "CHT-012" else
                          "rate_limited" if self.status == 429 else "provider_rejected",
                "retry_at": self.retry_at, "deferred": self.deferred}


def request_kind(method, path):
    path = path.split("?", 1)[0]
    routes = ((r"/restapi/oauth/token", "oauth_token"),
              (r"/restapi/oauth/wstoken", "websocket_token"),
              (r"/team-messaging/v1/chats/[^/]+/threads/[^/]+/posts", "thread_posts"),
              (r"/team-messaging/v1/chats/[^/]+/posts/[^/]+", "chat_post"),
              (r"/team-messaging/v1/chats/[^/]+/posts", "chat_posts"),
              (r"/team-messaging/v1/chats/[^/]+", "chat_info"),
              (r"/team-messaging/v1/chats", "chat_list"),
              (r"/team-messaging/v1/persons/[^/]+", "person_info"),
              (r"/team-messaging/v1/posts/[^/]+", "post_info"))
    return method.lower() + "_" + next((name for pattern, name in routes if re.fullmatch(pattern, path)), "other")


def error_code(value):
    if not isinstance(value, dict):
        return ""
    errors = value.get("errors")
    for item in [value] + (errors if isinstance(errors, list) else []):
        code = item.get("errorCode") if isinstance(item, dict) else None
        if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_-]{1,63}", code):
            return code
    return ""


def seconds(value, default=0):
    try:
        result = float(value)
        return result if math.isfinite(result) and 0 <= result <= 31_536_000 else default
    except (TypeError, ValueError):
        return default


def retry_delay(headers, now):
    value = headers.get("retry-after")
    delay = seconds(value, -1)
    if delay >= 0:
        return max(1, delay)
    if isinstance(value, str):
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            delay = seconds(date.timestamp() - now, -1)
            if delay >= 0:
                return max(1, delay)
        except (ValueError, TypeError, OverflowError):
            pass
    return max(1, seconds(headers.get("x-rate-limit-window"), 60))


class ProviderState:
    """The account-bound worker DB coordinates receiver and session-context reads."""
    def __init__(self, db=None):
        self.db = db
        self.routes, self.limits = {}, {}
        if db is not None:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS provider_routes (request TEXT PRIMARY KEY, rate_group TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS provider_limits (rate_group TEXT PRIMARY KEY, blocked_until REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS provider_errors (request TEXT PRIMARY KEY, observed REAL NOT NULL, detail TEXT NOT NULL);
            """)

    def check(self, request, now):
        if self.db is None:
            group = self.routes.get(request)
            deadline = max((v for k, v in self.limits.items() if group is None or k in (group, "unknown")), default=0)
        else:
            row = self.db.execute("SELECT rate_group FROM provider_routes WHERE request=?", (request,)).fetchone()
            group = row[0] if row else None
            deadline = self.db.execute(
                "SELECT MAX(blocked_until) FROM provider_limits WHERE ? IS NULL OR rate_group IN (?, 'unknown')",
                (group, group)).fetchone()[0] or 0
        if deadline > now:
            raise ProviderHTTPError(429, request, retry_at=deadline, deferred=True)

    def observe(self, request, status, value, headers, now, auth=False):
        headers = {str(k).lower(): str(v) for k, v in headers.items()}
        group = headers.get("x-rate-limit-group", "unknown")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", group):
            group = "unknown"
        retry_at = 0
        if status == 429 or (headers.get("x-rate-limit-remaining") == "0" and "x-rate-limit-window" in headers):
            retry_at = now + retry_delay(headers, now)
        failure = ProviderHTTPError(status, request, error_code(value), retry_at, auth=auth) if status >= 400 else None
        if self.db is None:
            if group != "unknown":
                self.routes[request] = group
            if retry_at:
                self.limits[group] = max(retry_at, self.limits.get(group, 0))
        else:
            with self.db:
                if group != "unknown":
                    self.db.execute("INSERT INTO provider_routes VALUES (?,?) ON CONFLICT(request) DO UPDATE SET rate_group=excluded.rate_group",
                                    (request, group))
                if retry_at:
                    self.db.execute("INSERT INTO provider_limits VALUES (?,?) ON CONFLICT(rate_group) DO UPDATE SET blocked_until=MAX(blocked_until,excluded.blocked_until)",
                                    (group, retry_at))
                if failure:
                    self.db.execute("INSERT INTO provider_errors VALUES (?,?,?) ON CONFLICT(request) DO UPDATE SET observed=excluded.observed,detail=excluded.detail",
                                    (request, now, json.dumps(failure.details())))
        return failure

    def status(self, now):
        if self.db is None:
            return {"active_cooldowns": [{"rate_group": k, "retry_at": v} for k, v in self.limits.items() if v > now],
                    "historical_errors": []}
        return {"active_cooldowns": [dict(r) for r in self.db.execute(
                    "SELECT rate_group,blocked_until AS retry_at FROM provider_limits WHERE blocked_until>?", (now,))],
                "historical_errors": [{"request": r[0], "observed_at": r[1], **json.loads(r[2])} for r in self.db.execute(
                    "SELECT request,observed,detail FROM provider_errors ORDER BY observed DESC")]}

from dataclasses import replace
from email.message import Message
from email.utils import formatdate
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError

import support  # noqa: F401
from codex_chat_worker.config import Config
from codex_chat_worker.provider_http import ProviderHTTPError, ProviderState, error_code, retry_delay
from codex_chat_worker.ringcentral import HTTPResult, HTTPTransport, RingCentralAdapter
from codex_chat_worker.security import SecretGuard
from codex_chat_worker.store import Store


class FakeHTTP:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def request(self, *args):
        self.calls.append(args)
        if not self.responses:
            raise AssertionError("Unexpected provider request")
        return self.responses.pop(0)


class ProviderHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = replace(Config(), state_dir=Path(self.temp.name), conversation_ids=("chat",))
        self.now = 100.0
        self.store = Store(self.cfg.state_dir)
        self.addCleanup(self.store.close)

    def adapter(self, transport, store=None):
        result = RingCentralAdapter(self.cfg, SecretGuard(), transport, clock=lambda: self.now, wall_clock=lambda: self.now)
        result.attach_store(store or self.store)
        result.token, result.expires = "synthetic-bearer", 1000
        return result

    def test_transport_keeps_status_headers_and_bounded_error_object(self):
        headers = Message()
        headers["Retry-After"] = "45"
        headers["X-Rate-Limit-Group"] = "medium"
        body = {"errors": [{"errorCode": "CHT-012", "message": "The requester must be team member."}]}
        failure = HTTPError("https://example.invalid", 403, "Forbidden", headers, io.BytesIO(json.dumps(body).encode()))
        transport = HTTPTransport()
        transport.opener = Mock()
        transport.opener.open.side_effect = failure
        response = transport.request("GET", "https://example.invalid", {})
        self.assertEqual(response.status, 403)
        self.assertEqual(response.headers["Retry-After"], "45")
        self.assertEqual(error_code(response.value), "CHT-012")

    def test_transport_preserves_http_status_when_error_body_cannot_be_read(self):
        body = Mock()
        body.closed = False
        body.read.side_effect = OSError("truncated synthetic response")
        failure = HTTPError("https://example.invalid", 429, "Too Many Requests",
                            {"Retry-After": "45"}, body)
        transport = HTTPTransport()
        transport.opener = Mock()
        transport.opener.open.side_effect = failure
        response = transport.request("GET", "https://example.invalid", {})
        self.assertEqual((response.status, response.value), (429, None))
        self.assertEqual(response.headers["Retry-After"], "45")

    def test_error_diagnostics_have_request_category_and_code_without_raw_service_text(self):
        http = FakeHTTP(HTTPResult(403, {"errors": [{"errorCode": "CHT-012", "message": "private service detail"}]}))
        with self.assertRaises(ProviderHTTPError) as caught:
            self.adapter(http).api("GET", "/team-messaging/v1/chats/private-chat/posts?recordCount=1")
        self.assertEqual(str(caught.exception), "provider_http_403")
        self.assertEqual(caught.exception.details()["reason"], "team_membership_required")
        self.assertEqual(caught.exception.details()["request"], "get_chat_posts")
        stored = self.store.db.execute("SELECT detail FROM provider_errors").fetchone()[0]
        self.assertNotIn("private service detail", stored)
        self.assertNotIn("private-chat", stored)

    def test_shared_429_cooldown_blocks_second_process_and_resumes_after_retry_after(self):
        first = self.adapter(FakeHTTP(HTTPResult(429, {"errorCode": "CMN-301"},
                    {"Retry-After": "45", "X-Rate-Limit-Group": "medium"})))
        with self.assertRaises(ProviderHTTPError) as caught:
            first.api("GET", "/team-messaging/v1/chats/chat/posts")
        self.assertEqual(caught.exception.retry_at, 145)
        second_store = Store(self.cfg.state_dir)
        self.addCleanup(second_store.close)
        http = FakeHTTP((200, {"id": "own"}))
        second = self.adapter(http, second_store)
        with self.assertRaises(ProviderHTTPError) as deferred:
            second.identity()
        self.assertTrue(deferred.exception.deferred)
        self.assertEqual(http.calls, [])
        self.now = 146
        self.assertEqual(second.identity(), "own")
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(second.state.status(self.now)["active_cooldowns"], [])
        self.assertEqual(len(second.state.status(self.now)["historical_errors"]), 1)

    def test_known_other_rate_group_continues_while_medium_is_paused(self):
        http = FakeHTTP(HTTPResult(200, {"id": "own"}, {"X-Rate-Limit-Group": "light"}),
                        HTTPResult(429, {}, {"X-Rate-Limit-Group": "medium", "Retry-After": "45"}),
                        HTTPResult(200, {"id": "own"}))
        adapter = self.adapter(http)
        self.assertEqual(adapter.identity(), "own")
        with self.assertRaises(ProviderHTTPError):
            adapter.api("GET", "/team-messaging/v1/chats/chat/posts")
        self.assertEqual(adapter.identity(), "own")
        self.assertEqual(len(http.calls), 3)

    def test_zero_remaining_on_success_prevents_an_extra_request_until_window_ends(self):
        http = FakeHTTP(HTTPResult(200, {"records": []}, {"X-Rate-Limit-Group": "medium",
                        "X-Rate-Limit-Remaining": "0", "X-Rate-Limit-Window": "60"}),
                        HTTPResult(200, {"records": []}))
        adapter = self.adapter(http)
        adapter.api("GET", "/team-messaging/v1/chats/chat/posts")
        with self.assertRaises(ProviderHTTPError) as caught:
            adapter.api("GET", "/team-messaging/v1/chats/other/posts")
        self.assertTrue(caught.exception.deferred)
        self.assertEqual(len(http.calls), 1)
        self.now = 161
        adapter.api("GET", "/team-messaging/v1/chats/chat/posts")
        self.assertEqual(len(http.calls), 2)

    def test_retry_after_seconds_http_date_and_safe_fallbacks(self):
        self.assertEqual(retry_delay({"retry-after": "45"}, 100), 45)
        self.assertEqual(retry_delay({"retry-after": formatdate(145, usegmt=True)}, 100), 45)
        for value in ("nan", "inf", "-20", "invalid"):
            self.assertEqual(retry_delay({"retry-after": value, "x-rate-limit-window": "30"}, 100), 30)
        self.assertEqual(retry_delay({}, 100), 60)
        self.assertEqual(error_code({"errorCode": "raw private message"}), "")


if __name__ == "__main__":
    unittest.main()

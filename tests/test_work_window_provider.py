"""Synthetic provider boundary tests with credentials and networking replaced."""

from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import support  # noqa: F401
from codex_chat_worker.config import Config
from codex_chat_worker.models import WorkerError
from codex_chat_worker.ringcentral import RingCentralAdapter
from codex_chat_worker.ringcentral_session import RingCentralSessionAdapter


class SyntheticHTTP:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def request(self, *args):
        self.calls.append(args)
        if not self.responses:
            raise AssertionError("Unexpected synthetic HTTP request")
        response = self.responses.pop(0)
        return response() if callable(response) else response


class WorkWindowProviderTests(unittest.TestCase):
    def setUp(self):
        self.now = self.at("2026-12-21T10:00:00")
        self.monotonic = 100
        self.credentials = SimpleNamespace(client_id="synthetic-client",
                                           client_secret="demo-secret", jwt="synthetic-assertion")
        credentials = patch("codex_chat_worker.ringcentral.load_credentials", return_value=self.credentials)
        self.load_credentials = credentials.start()
        self.addCleanup(credentials.stop)
        for target in ("urllib.request.OpenerDirector.open", "socket.create_connection"):
            network = patch(target, side_effect=AssertionError("Real network forbidden"))
            network.start()
            self.addCleanup(network.stop)

    @staticmethod
    def at(value):
        return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()

    def advance(self, value, result=None):
        self.now = self.at(value)
        return result

    def adapter(self, *responses, isolated=False, cached=True, **changes):
        cfg = replace(Config(), conversation_ids=("chat",), session_work_hours_only=True)
        if isolated:
            cfg = replace(cfg, session_isolated_drafts=True, mode="draft",
                          session_thread_id="11111111-1111-1111-1111-111111111111",
                          session_batch_messages=2, session_display_timezone="Asia/Shanghai",
                          agent_timeout=25, context_chars=6000, session_context_max_pages=1,
                          session_model_key_file=Path("/synthetic/model-key"))
        http = SyntheticHTTP(responses)
        adapter = RingCentralAdapter(replace(cfg, **changes), Mock(), http,
                                     clock=lambda: self.monotonic, wall_clock=lambda: self.now)
        if cached:
            adapter.token, adapter.expires = "synthetic-bearer", 1000
        return adapter

    def test_weekdays_and_shanghai_boundaries_use_http_wall_clock(self):
        for value, allowed in (("2026-12-21T08:59:59", False),
                               ("2026-12-21T09:00:00", True),
                               ("2026-12-25T16:59:29", True),
                               ("2026-12-25T16:59:30", False),
                               ("2026-12-25T17:00:00", False),
                               ("2026-12-26T10:00:00", False),
                               ("2026-12-27T10:00:00", False)):
            with self.subTest(value=value):
                self.now = self.at(value)
                adapter = self.adapter((200, {"id": "own"}))
                if allowed:
                    self.assertEqual(adapter.identity(), "own")
                else:
                    with self.assertRaisesRegex(WorkerError, "^outside_work_hours$"):
                        adapter.identity()
                    self.assertEqual(adapter.transport.calls, [])
        self.load_credentials.assert_not_called()

    def test_offhours_all_entry_points_precede_credentials_auth_and_http(self):
        self.now = self.at("2026-12-21T17:00:00")
        operations = (lambda a: a.check_environment(), lambda a: a.authenticate(),
                      lambda a: a.api("GET", "/team-messaging/v1/chats"),
                      lambda a: a.api("POST", "/restapi/oauth/wstoken"),
                      lambda a: a._request("GET", "/team-messaging/v1/chats", {}),
                      lambda a: a._request("POST", "/restapi/oauth/token", {}, auth=True),
                      lambda a: a.send("chat", "draft"))
        for isolated in (False, True):
            for cached in (False, True):
                for index, operation in enumerate(operations):
                    with self.subTest(isolated=isolated, cached=cached, operation=index):
                        adapter = self.adapter(isolated=isolated, cached=cached)
                        adapter.state = Mock()
                        with self.assertRaisesRegex(WorkerError, "^outside_work_hours$"):
                            operation(adapter)
                        adapter.state.check.assert_not_called()
                        self.assertEqual(adapter.transport.calls, [])
        self.load_credentials.assert_not_called()

    def test_offhours_api_does_not_attempt_authentication(self):
        self.now = self.at("2026-12-26T10:00:00")
        adapter = self.adapter(cached=False)
        with patch.object(adapter, "authenticate") as authenticate:
            with self.assertRaisesRegex(WorkerError, "^outside_work_hours$"):
                adapter.identity()
        authenticate.assert_not_called()

    def test_disabled_work_window_preserves_auth_and_delivery(self):
        self.now = self.at("2026-12-26T20:00:00")
        adapter = self.adapter((200, {"access_token": "synthetic-token", "expires_in": 3600}),
                               (200, {"id": "sent"}), cached=False,
                               session_work_hours_only=False, delivery_enabled=True)
        self.assertEqual(adapter.send("chat", "reviewed"), "sent")
        self.assertEqual([call[0] for call in adapter.transport.calls], ["POST", "POST"])

    def test_isolation_allows_reads_and_exact_infrastructure_posts(self):
        adapter = self.adapter((200, {"access_token": "synthetic-token", "expires_in": 3600}),
                               (200, {"id": "own"}), (200, {"ws_access_token": "synthetic-ws"}),
                               isolated=True, cached=False)
        self.assertEqual(adapter.identity(), "own")
        self.assertEqual(adapter.api("POST", "/restapi/oauth/wstoken"), {"ws_access_token": "synthetic-ws"})
        self.assertEqual([(c[0], c[1].removeprefix(adapter.cfg.server)) for c in adapter.transport.calls],
                         [("POST", "/restapi/oauth/token"), ("GET", "/team-messaging/v1/persons/~"),
                          ("POST", "/restapi/oauth/wstoken")])

    def test_isolation_denies_mutations_at_api_and_raw_request_before_auth(self):
        requests = [(method, path) for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
                    for path in ("/team-messaging/v1/chats/chat/posts", "/restapi/v1.0/subscription/")]
        requests += [("POST", path) for path in ("/restapi/oauth/token/", "/restapi/oauth/wstoken/../posts",
                                                  "/restapi/oauth/token?method=DELETE", "/other/oauth/token")]
        requests += [("DELETE", "/restapi/oauth/token"), ("PUT", "/restapi/oauth/wstoken"),
                     ("post", "/restapi/oauth/token")]
        for method, path in requests:
            for raw in (False, True):
                with self.subTest(method=method, path=path, raw=raw):
                    adapter = self.adapter(isolated=True, cached=False)
                    with patch.object(adapter, "authenticate") as authenticate:
                        with self.assertRaisesRegex(WorkerError, "^isolated_provider_write_denied$"):
                            if raw:
                                adapter._request(method, path, {}, auth=True)
                            else:
                                adapter.api(method, path, {"text": "draft"})
                    authenticate.assert_not_called()
                    self.assertEqual(adapter.transport.calls, [])
        self.load_credentials.assert_not_called()

    def test_send_is_denied_even_if_api_is_replaced(self):
        adapter = self.adapter(isolated=True)
        with patch.object(adapter, "api") as api:
            with self.assertRaisesRegex(WorkerError, "^isolated_provider_write_denied$"):
                adapter.send("chat", "draft")
        api.assert_not_called()
        adapter.guard.check_output.assert_not_called()

    def test_credential_read_crossing_cutoff_cannot_authenticate(self):
        adapter = self.adapter(cached=False)
        self.load_credentials.side_effect = lambda cfg: self.advance("2026-12-21T17:00:00", self.credentials)
        with self.assertRaisesRegex(WorkerError, "^outside_work_hours$"):
            adapter.authenticate()
        self.assertEqual(adapter.transport.calls, [])

    def test_raw_dispatch_rechecks_after_provider_state(self):
        adapter = self.adapter()
        adapter.state = Mock()
        adapter.state.check.side_effect = lambda *args: self.advance("2026-12-21T17:00:00")
        with self.assertRaisesRegex(WorkerError, "^outside_work_hours$"):
            adapter._request("GET", "/team-messaging/v1/chats", {})
        self.assertEqual(adapter.transport.calls, [])

    def test_auth_response_crossing_cutoff_cannot_dispatch_original_read(self):
        adapter = self.adapter(lambda: self.advance("2026-12-21T17:00:00",
                               (200, {"access_token": "synthetic-token", "expires_in": 3600})), cached=False)
        with self.assertRaisesRegex(WorkerError, "^outside_work_hours$"):
            adapter.identity()
        self.assertEqual(len(adapter.transport.calls), 1)

    def test_401_crossing_cutoff_does_not_refresh_or_retry(self):
        adapter = self.adapter(lambda: self.advance("2026-12-21T17:00:00", (401, {})))
        with self.assertRaisesRegex(WorkerError, "^outside_work_hours$"):
            adapter.identity()
        self.assertEqual(len(adapter.transport.calls), 1)
        self.load_credentials.assert_not_called()

    def test_pagination_crossing_cutoff_does_not_fetch_another_page(self):
        page = {"records": [], "navigation": {"prevPageToken": "older"}}
        adapter = self.adapter(lambda: self.advance("2026-12-21T17:00:00", (200, page)))
        with self.assertRaisesRegex(WorkerError, "^outside_work_hours$"):
            adapter.snapshot("chat", {"known"})
        self.assertEqual(len(adapter.transport.calls), 1)

    def stream_fixture(self, **changes):
        adapter = self.adapter(isolated=True, **changes)
        session = RingCentralSessionAdapter(adapter, clock=lambda: self.now)
        socket = Mock()
        module = SimpleNamespace(create_connection=Mock(return_value=socket),
                                 WebSocketTimeoutException=TimeoutError,
                                 ABNF=SimpleNamespace(OPCODE_CLOSE=8, OPCODE_TEXT=1, OPCODE_BINARY=2))
        websocket = patch.dict("sys.modules", {"websocket": module})
        websocket.start()
        self.addCleanup(websocket.stop)
        api = patch.object(adapter, "api", return_value={"uri": "wss://websocket.ringcentral.com/ws",
                                                        "ws_access_token": "synthetic-ephemeral"})
        token = api.start()
        self.addCleanup(api.stop)
        callbacks = [Mock(), Mock(), Mock(), Mock(), Mock(return_value=False)]
        return session, socket, module, token, callbacks

    def test_offhours_stream_and_reconnect_attempts_do_not_get_tokens_or_connect(self):
        session, socket, module, token, callbacks = self.stream_fixture()
        for value in ("2026-12-21T08:59:59", "2026-12-21T17:00:00", "2026-12-26T10:00:00"):
            self.now = self.at(value)
            for _ in range(2):
                with self.assertRaisesRegex(WorkerError, "^outside_work_hours$"):
                    session.stream(*callbacks)
        token.assert_not_called()
        module.create_connection.assert_not_called()
        self.load_credentials.assert_not_called()
        socket.send.assert_not_called()

    def test_stopped_stream_does_not_start_setup(self):
        session, socket, module, token, callbacks = self.stream_fixture()
        callbacks[-1].return_value = True
        session.stream(*callbacks)
        token.assert_not_called()
        module.create_connection.assert_not_called()

    def test_token_acquisition_crossing_cutoff_prevents_websocket_setup(self):
        session, socket, module, token, callbacks = self.stream_fixture()
        token.side_effect = lambda *args: self.advance("2026-12-21T17:00:00", token.return_value)
        with self.assertRaisesRegex(WorkerError, "^outside_work_hours$"):
            session.stream(*callbacks)
        module.create_connection.assert_not_called()

    def test_connection_crossing_cutoff_closes_without_subscribing(self):
        session, socket, module, token, callbacks = self.stream_fixture()
        module.create_connection.side_effect = lambda *a, **kw: self.advance("2026-12-21T17:00:00", socket)
        with self.assertRaisesRegex(WorkerError, "^outside_work_hours$"):
            session.stream(*callbacks)
        socket.send.assert_not_called()
        socket.close.assert_called_once()

    def test_ping_and_receive_have_independent_cutoff_checks(self):
        for boundary in ("ping", "receive"):
            with self.subTest(boundary=boundary):
                self.now = self.at("2026-12-21T10:00:00")
                session, socket, module, token, callbacks = self.stream_fixture()
                def monotonic():
                    self.advance("2026-12-21T17:00:00")
                    return 125 if boundary == "ping" else 101
                ticks = iter((lambda: 100, monotonic))
                with patch("codex_chat_worker.ringcentral_session.time.monotonic",
                           side_effect=lambda: next(ticks)()):
                    with self.assertRaisesRegex(WorkerError, "^outside_work_hours$"):
                        session.stream(*callbacks)
                socket.ping.assert_not_called()
                socket.recv_data.assert_not_called()
                socket.close.assert_called_once()

    def test_receive_crossing_cutoff_discards_frame_and_stops_callbacks(self):
        session, socket, module, token, callbacks = self.stream_fixture()
        socket.recv_data.side_effect = lambda **kw: self.advance("2026-12-21T17:00:00",
                                                               (1, json.dumps([{"body": {"id": "late"}}])))
        session.stream(*callbacks)
        socket.close.assert_called_once()
        for callback in callbacks[:-1]:
            callback.assert_not_called()

    def test_idle_stream_closes_before_receive_can_cross_cutoff(self):
        session, socket, module, token, callbacks = self.stream_fixture()
        socket.send.side_effect = lambda *args: self.advance("2026-12-21T16:59:55")
        session.stream(*callbacks)
        socket.recv_data.assert_not_called()
        socket.ping.assert_not_called()
        socket.close.assert_called_once()

    def test_open_isolated_stream_subscribes_pings_and_stops_at_cutoff(self):
        session, socket, module, token, callbacks = self.stream_fixture()
        def receive(**kwargs):
            request = json.loads(socket.send.call_args.args[0])[0]["messageId"]
            return 1, json.dumps([{"messageId": request, "type": "ClientResponse", "status": 200}])
        socket.recv_data.side_effect = receive
        callbacks[3].side_effect = lambda: self.advance("2026-12-21T17:00:00")
        with patch("codex_chat_worker.ringcentral_session.time.monotonic", side_effect=[100, 125, 125]):
            session.stream(*callbacks)
        token.assert_called_once_with("POST", "/restapi/oauth/wstoken")
        socket.ping.assert_called_once()
        callbacks[1].assert_called_once()
        callbacks[2].assert_called_once_with()
        socket.close.assert_called_once()
        self.assertEqual(json.loads(socket.send.call_args.args[0])[0]["path"], "/restapi/v1.0/subscription/")


if __name__ == "__main__":
    unittest.main()

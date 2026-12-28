"""Synthetic executor checks. Optional native smoke has no external network."""

from dataclasses import replace
import io
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

import support  # noqa: F401
from codex_chat_worker.config import Config
from codex_chat_worker import isolated_drafts as module
from codex_chat_worker.security import SecretGuard


class IsolatedDraftTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.key = self.root / "model.key"
        self.key.write_text("synthetic-model-value")
        self.key.chmod(0o600)
        self.cfg = replace(Config(), session_batch_messages=2, agent_timeout=25,
                           session_model_key_file=self.key)
        self.guard = SecretGuard()
        self.items = [{"event_id": "event-a", "draft": "收到，我先确认一下具体情况。"}]
        self.payload = {"items": [{"event_id": "event-a", "sender_name": "Example",
                                  "display_time": "2026/12/21 10:00:00", "text": "Example source",
                                  "context_index": 0}],
                        "contexts": [{"context_markdown": "Example context"}]}

    def response(self, **changes):
        value = dict(status="completed", usage=dict(input_tokens=500, output_tokens=30),
                     output=[dict(type="message", role="assistant", content=[
                         dict(type="output_text", text=json.dumps({"items": self.items}, ensure_ascii=False))])])
        return {**value, **changes}

    def test_payload_is_small_redacted_and_restricted(self):
        self.guard.add("private-example")
        self.payload["items"][0]["text"] = "private-example" + "示例" * 10000
        self.payload["items"][0]["ignored"] = "never forward"
        body, ids = module.request_body(self.cfg, self.payload, self.guard)
        self.assertLessEqual(len(body), self.cfg.session_input_tokens - 512)
        self.assertEqual(ids, ["event-a"])
        self.assertNotIn(b"private-example", body)
        self.assertNotIn(b"never forward", body)
        value = json.loads(body)
        self.assertEqual(value["tools"], [])
        self.assertFalse(value["store"])
        self.assertEqual(value["max_output_tokens"], 768)
        self.assertTrue(json.loads(value["input"])["truncated"])

    def test_request_maps_native_model_name_to_gateway_identifier(self):
        body, _ = module.request_body(self.cfg, self.payload, self.guard)
        self.assertEqual(json.loads(body)["model"], "gpt-6.1-sol")
        self.assertEqual(self.cfg.session_model, "ringapi/gpt-6.1-sol")

    def test_malformed_payloads_are_rejected(self):
        cases = [None, {}, {"items": []}, {"items": [None]}, {"items": [{"event_id": []}]},
                 {"items": [{"event_id": ""}]}, {"items": [{"event_id": "a", "text": 3}]},
                 {"items": [{"event_id": "a"}], "contexts": [{"context_markdown": 1}]},
                 {"items": [{"event_id": "a", "context_index": True}]},
                 {"items": [{"event_id": "a", "context_index": 2}], "contexts": []}]
        for payload in cases:
            with self.subTest(payload=payload), self.assertRaises(module.ExecutionError):
                module.request_body(self.cfg, payload, self.guard)

    def test_output_requires_exact_ids_plain_nonempty_drafts(self):
        cases = [{}, {"items": []}, {"items": [{"event_id": "wrong", "draft": "ok"}]},
                 {"items": [{"event_id": "event-a", "draft": "\x00"}]},
                 {"items": [{"event_id": "event-a", "draft": " "}]},
                 {"items": [{"event_id": [], "draft": "ok"}]}]
        for value in cases:
            with self.subTest(value=value), self.assertRaises(module.ExecutionError):
                module.validate_items(value, ["event-a"])

    def test_usage_preserved_when_output_is_invalid(self):
        responses = [self.response(status="incomplete"), self.response(output=[{"type": "function_call"}]),
                     self.response(output=[])]
        self.guard.add("sensitive-draft")
        responses.append(self.response(output=[dict(type="message", role="assistant", content=[
            dict(type="output_text", text="sensitive-draft")])]))
        for response in responses:
            with self.subTest(response=response), self.assertRaises(module.ExecutionError) as caught:
                module.response_result(response, self.cfg, ["event-a"], self.guard)
            self.assertEqual(caught.exception.usage, dict(input_tokens=500, output_tokens=30))
            self.assertFalse(caught.exception.accounting_uncertain)

    def test_invalid_or_excess_usage_latches_and_preserves_valid_fields(self):
        cases = [(dict(input_tokens=True, output_tokens=3), {"output_tokens": 3}),
                 (dict(input_tokens=100, output_tokens=-1), {"input_tokens": 100}),
                 (dict(input_tokens=4097, output_tokens=30), dict(input_tokens=4097, output_tokens=30)),
                 (dict(input_tokens=30, output_tokens=769), dict(input_tokens=30, output_tokens=769))]
        for usage, expected in cases:
            with self.subTest(usage=usage), self.assertRaises(module.ExecutionError) as caught:
                module.response_result(self.response(usage=usage), self.cfg, ["event-a"], self.guard)
            self.assertTrue(caught.exception.accounting_uncertain)
            self.assertEqual(caught.exception.usage, expected)

    def test_reasoning_is_discarded_from_review(self):
        response = self.response()
        response["output"].insert(0, dict(type="reasoning", summary=["synthetic hidden content"]))
        result, _ = module.response_result(response, self.cfg, ["event-a"], self.guard)
        self.assertEqual(result, dict(items=self.items, input_tokens=500, output_tokens=30))
        self.assertNotIn("synthetic hidden", json.dumps(result))

    def test_redirect_is_uncertain_and_never_followed(self):
        with self.assertRaises(module.ExecutionError) as caught:
            module.NoRedirect().redirect_request(None, None, None, None, None, None)
        self.assertTrue(caught.exception.accounting_uncertain)

    def test_credentials_must_be_private_and_execution_must_be_in_window(self):
        with patch.object(module, "require_open", side_effect=module.ExecutionError("closed")):
            with self.assertRaisesRegex(module.ExecutionError, "closed"):
                module.execute(self.cfg, self.payload, self.guard)
        self.key.chmod(0o644)
        with patch.object(module, "require_open"), patch.object(module, "Broker") as broker:
            with self.assertRaisesRegex(module.ExecutionError, "credentials_unavailable"):
                module.execute(self.cfg, self.payload, self.guard)
            broker.assert_not_called()

    def test_broker_authorizes_and_allows_one_upstream_attempt(self):
        body, ids = module.request_body(self.cfg, self.payload, self.guard)
        with patch.object(module, "require_open"), patch.object(module, "upstream", return_value=self.response()) as upstream:
            with module.Broker(self.cfg, body, ids, "synthetic", self.guard, lambda: False, time.monotonic()+10) as broker:
                url = f"http://127.0.0.1:{broker.server.server_port}/v1/responses"
                opener = build_opener(ProxyHandler({}))
                with self.assertRaises(HTTPError) as bad:
                    opener.open(Request(url, data=b"{}"))
                self.assertEqual(bad.exception.code, 403)
                bad.exception.close()
                request = Request(url, data=b"{}", headers={"Authorization": "Bearer "+broker.token})
                with opener.open(request) as response:
                    self.assertIn(b"response.completed", response.read())
                with self.assertRaises(HTTPError) as repeated:
                    opener.open(request)
                self.assertEqual(repeated.exception.code, 429)
                repeated.exception.close()
                upstream.assert_called_once()
                self.assertEqual(json.loads(upstream.call_args.args[1])["model"], "gpt-6.1-sol")

    def test_sealed_broker_rejects_request_with_delayed_body(self):
        body, ids = module.request_body(self.cfg, self.payload, self.guard)
        with patch.object(module, "require_open"), patch.object(module, "upstream") as upstream:
            with module.Broker(self.cfg, body, ids, "synthetic", self.guard, lambda: False, time.monotonic()+10) as broker:
                with socket.create_connection(("127.0.0.1", broker.server.server_port), timeout=2) as client:
                    headers = ("POST /v1/responses HTTP/1.0\r\n"
                               "Authorization: Bearer " + broker.token + "\r\nContent-Length: 2\r\n\r\n{")
                    client.sendall(headers.encode())
                    self.assertEqual(broker.seal(), (False, None, None))
                    client.sendall(b"}")
                    self.assertIn(b"503", client.recv(4096).split(b"\r\n", 1)[0])
                self.assertEqual(broker.seal(), (False, None, None))
                upstream.assert_not_called()

    def test_native_failure_with_upstream_in_flight_is_uncertain(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        clients = []

        def pending_upstream(*args):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic upstream release timed out")
            return self.response()

        class FailedProcess:
            returncode = 1
            stdin = None

            def poll(process):
                if not entered.wait(3):
                    raise RuntimeError("synthetic request did not start")
                return process.returncode

        def launch(argv, **kwargs):
            provider = next(value for value in argv if value.startswith("model_providers.chat_worker="))
            url = re.search(r'base_url="([^"]+)"', provider).group(1) + "/responses"

            def client_request():
                request = Request(url, data=b"{}", headers={
                    "Authorization": "Bearer " + kwargs["env"]["CHAT_WORKER_LOCAL_KEY"]})
                try:
                    with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
                        response.read()
                except OSError:
                    pass
                finally:
                    finished.set()

            client = threading.Thread(target=client_request, daemon=True)
            clients.append(client)
            client.start()
            process = FailedProcess()
            process.stdin = io.BytesIO()
            return process

        with (patch.object(module, "require_open"),
              patch.object(module.shutil, "which", return_value="/synthetic/codex"),
              patch.object(module, "upstream", side_effect=pending_upstream) as upstream,
              patch.object(module.subprocess, "Popen", side_effect=launch)):
            try:
                with self.assertRaises(module.ExecutionError) as caught:
                    module.execute(self.cfg, self.payload, self.guard)
                self.assertTrue(caught.exception.accounting_uncertain)
                self.assertEqual(caught.exception.usage, {})
                self.assertFalse(finished.is_set())
                upstream.assert_called_once()
            finally:
                release.set()
                for client in clients:
                    client.join(timeout=3)
            self.assertTrue(finished.is_set())

    @unittest.skipUnless(os.environ.get("CHAT_WORKER_NATIVE_SMOKE"), "optional installed native CLI smoke")
    def test_installed_native_cli_with_fake_upstream(self):
        cfg = replace(self.cfg, codex_executable=os.environ["CHAT_WORKER_NATIVE_SMOKE"])
        native_popen = module.subprocess.Popen
        with tempfile.TemporaryFile() as diagnostics:
            def launch(*args, **kwargs):
                kwargs["stderr"] = diagnostics
                return native_popen(*args, **kwargs)
            with (patch.object(module, "require_open"),
                  patch.object(module, "upstream", return_value=self.response()) as upstream,
                  patch.object(module.subprocess, "Popen", side_effect=launch)):
                try:
                    result = module.execute(cfg, self.payload, self.guard)
                except module.ExecutionError:
                    diagnostics.seek(0)
                    self.fail(diagnostics.read().decode(errors="replace")[-8000:])
                self.assertEqual(result["items"], self.items)
                upstream.assert_called_once()

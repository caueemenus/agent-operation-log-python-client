import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request

sys.path.insert(0, str(Path(__file__).parents[1] / "examples"))
from agent_client import AgentClient, AgentClientError, AgentHTTPError, _NoRedirectHandler


class Handler(BaseHTTPRequestHandler):
    batches = []
    single = []
    redirect_authorization = []
    redirect_target = ""
    mode = "online"

    def log_message(self, *_args):
        pass

    def _json(self, status, value):
        raw = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0) or b"{}")
        if self.path.endswith(("/operations/batch", "/operations:batch")):
            Handler.batches.append(body)
            if Handler.mode == "offline":
                self._json(503, {"title": "unavailable"})
                return
            if Handler.mode == "unauthorized":
                self._json(401, {"title": "invalid_token"})
                return
            if Handler.mode.startswith("batch_"):
                self._json(int(Handler.mode.split("_", 1)[1]), {"title": "temporary test response"})
                return
            results = []
            for i, item in enumerate(body["operations"]):
                result = "conflict" if item["idempotency_key"] == "conflict" else (
                    "invalid" if item["idempotency_key"] == "invalid" else "accepted")
                results.append({"index": i, "idempotency_key": item["idempotency_key"], "result": result})
            self._json(200, {"results": results})
        elif self.path.endswith("/operations"):
            Handler.single.append((self.headers.get("Idempotency-Key"), body))
            if Handler.mode == "single_empty":
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if Handler.mode == "single_null":
                self._json(200, None)
                return
            if Handler.mode == "single_malformed":
                raw = b'{"result":'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if Handler.mode.startswith("single_"):
                self._json(int(Handler.mode.split("_", 1)[1]), {"title": "temporary test response"})
                return
            self._json(201, {"result": "accepted", "operation": body})
        elif self.path.endswith("/heartbeat"):
            self._json(200, {"last_seen_at": "2026-01-01T00:00:00Z", "online_state": "online"})
        else:
            self._json(200, {"ok": True})

    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", Handler.redirect_target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/redirect-target":
            Handler.redirect_authorization.append(self.headers.get("Authorization"))
            self._json(200, {"ok": True})
            return
        if self.path == "/missing":
            self._json(404, {"title": "not_found"})
            return
        self._json(200, {"subwindow": {}, "account": {}, "platform": {}, "online_state": "unknown"})


class AgentClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Handler.batches = []
        Handler.single = []
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        Handler.redirect_target = f"{cls.base}/redirect-target"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()

    def setUp(self):
        Handler.mode = "online"
        self.tmp = tempfile.TemporaryDirectory()
        self.queue = Path(self.tmp.name) / "outbox.json"
        self.client = AgentClient(self.base, token="not-a-real-token", queue_path=self.queue)

    def tearDown(self):
        self.tmp.cleanup()

    def op(self, key):
        return {"operation_type": "tool_call", "status": "succeeded", "summary": f"safe {key}",
                "details": {"count": 1}}

    def test_base_url_security_validation(self):
        for url in (
            "https://api.example.invalid",
            "https://api.example.invalid/v1",
            "http://localhost:8080",
            "http://127.0.0.1:8080",
            "http://[::1]:8080",
        ):
            with self.subTest(url=url):
                client = AgentClient(url, token="not-a-real-token")
                self.assertEqual(client.base_url, url)

        for url in (
            "http://api.example.invalid",
            "http://192.168.1.2:8080",
            "http://localhost.evil.invalid",
            "https://user:pass@api.example.invalid",
            "https://api.example.invalid?token=secret",
            "https://api.example.invalid#fragment",
            "https://api.example.invalid:bad",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                AgentClient(url, token="not-a-real-token")

    def test_offline_online_batch_and_partial_retention(self):
        Handler.mode = "offline"
        self.client.queue_operation(self.op("a"), "a")
        self.client.queue_operation(self.op("conflict"), "conflict")
        self.client.queue_operation(self.op("invalid"), "invalid")
        self.assertEqual(len(json.loads(self.queue.read_text())["items"]), 3)

        Handler.mode = "online"
        result = self.client.flush_queue()
        self.assertEqual((result["accepted"], result["conflict"], result["invalid"]), (1, 1, 1))
        self.assertEqual([x["idempotency_key"] for x in json.loads(self.queue.read_text())["items"]], ["conflict", "invalid"])

    def test_transient_5xx_write_is_queued_once_for_idempotent_replay(self):
        Handler.mode = "single_503"
        before = len(Handler.single)
        result = self.client.write_operation(self.op("service-unavailable"), "stable-503-key")
        self.assertEqual(result, {"result": "queued", "idempotency_key": "stable-503-key"})
        self.assertEqual(len(Handler.single) - before, 1, "the failed write must not be retried inline")
        queued = json.loads(self.queue.read_text())["items"]
        self.assertEqual(queued, [{"idempotency_key": "stable-503-key", **self.op("service-unavailable")}])

        Handler.mode = "online"
        result = self.client.flush_queue()
        self.assertEqual(result["accepted"], 1)
        replay = Handler.batches[-1]["operations"][0]
        first_key, first_body = Handler.single[-1]
        self.assertEqual(first_key, replay["idempotency_key"])
        self.assertEqual(first_key, "stable-503-key")
        self.assertEqual(first_body, {k: v for k, v in replay.items() if k != "idempotency_key"})
        self.assertEqual(json.loads(self.queue.read_text())["items"], [])

    def test_empty_or_malformed_2xx_write_is_queued_for_explicit_same_key_replay(self):
        for mode, key in (("single_empty", "stable-empty-key"),
                          ("single_null", "stable-null-key"),
                          ("single_malformed", "stable-malformed-key")):
            with self.subTest(mode=mode):
                Handler.mode = mode
                operation = self.op(mode)
                before_single = len(Handler.single)
                before_batches = len(Handler.batches)

                result = self.client.write_operation(operation, key)

                self.assertEqual(result, {"result": "queued", "idempotency_key": key})
                self.assertEqual(len(Handler.single) - before_single, 1,
                                 "an ambiguous 2xx write must not be retried inline")
                self.assertEqual(len(Handler.batches), before_batches,
                                 "replay must wait for an explicit flush")
                queued = json.loads(self.queue.read_text())["items"]
                self.assertEqual(queued, [{"idempotency_key": key, **operation}])

                Handler.mode = "online"
                result = self.client.flush_queue()

                self.assertEqual(result["accepted"], 1)
                self.assertEqual(len(Handler.batches) - before_batches, 1)
                replay = Handler.batches[-1]["operations"][0]
                first_key, first_body = Handler.single[before_single]
                self.assertEqual(first_key, key)
                self.assertEqual(replay["idempotency_key"], key)
                self.assertEqual(first_body, {k: v for k, v in replay.items() if k != "idempotency_key"})
                self.assertEqual(json.loads(self.queue.read_text())["items"], [])

    def test_4xx_write_is_not_queued_and_5xx_queueing_can_be_disabled(self):
        Handler.mode = "single_422"
        with self.assertRaises(AgentHTTPError) as caught:
            self.client.write_operation(self.op("invalid"), "invalid-key")
        self.assertEqual(caught.exception.status, 422)
        self.assertFalse(self.queue.exists(), "terminal validation errors must remain caller-visible")

        Handler.mode = "single_503"
        with self.assertRaises(AgentHTTPError) as caught:
            self.client.write_operation(self.op("no-queue"), "no-queue-key", queue_on_failure=False)
        self.assertEqual(caught.exception.status, 503)
        self.assertFalse(self.queue.exists())

        Handler.mode = "single_null"
        with self.assertRaises(AgentClientError):
            self.client.write_operation(self.op("ambiguous-no-queue"), "ambiguous-no-queue-key", queue_on_failure=False)
        self.assertFalse(self.queue.exists())

    def test_batch_5xx_preserves_every_item_for_a_later_explicit_flush(self):
        self.client.queue_operation(self.op("first"), "first-key")
        self.client.queue_operation(self.op("second"), "second-key")
        before = json.loads(self.queue.read_text())["items"]
        Handler.mode = "batch_503"
        result = self.client.flush_queue()
        self.assertEqual(result["server_error"], 503)
        self.assertNotIn("http_error", result)
        self.assertEqual((result["sent"], result["accepted"], result["retained"]), (0, 0, 2))
        self.assertEqual(json.loads(self.queue.read_text())["items"], before)

    def test_http_auth_error_is_not_misreported_as_offline_and_keeps_queue(self):
        self.client.queue_operation(self.op("revoked"), "revoked-token-backlog")
        Handler.mode = "unauthorized"

        result = self.client.flush_queue()

        self.assertEqual(result.get("http_error"), 401)
        self.assertNotIn("offline", result)
        self.assertEqual(result["retained"], 1)
        self.assertEqual(len(json.loads(self.queue.read_text())["items"]), 1)

    def test_secret_is_not_queued_and_http_error_is_not_retried_as_offline(self):
        self.client.queue_operation({"operation_type": "other", "status": "succeeded",
                                     "summary": "Bearer abcdefghijkl",
                                     "details": {"password": "super-secret", "note": "sk-abcdefghijklmnop"}}, "safe")
        raw = self.queue.read_text()
        self.assertNotIn("super-secret", raw)
        self.assertNotIn("sk-abcdefghijklmnop", raw)
        self.assertNotIn("Bearer abcdefghijkl", raw)
        with self.assertRaises(AgentHTTPError):
            self.client._request("GET", "/missing")

    def test_redirect_is_not_followed_or_sent_authorization(self):
        Handler.redirect_authorization = []
        with self.assertRaises(AgentHTTPError) as caught:
            self.client._request("GET", "/redirect")
        self.assertEqual(caught.exception.status, 302)
        self.assertEqual(Handler.redirect_authorization, [])

    def test_https_to_http_redirect_is_refused(self):
        request = Request("https://api.example.invalid/v1", headers={"Authorization": "Bearer test-token"})
        redirected = _NoRedirectHandler().redirect_request(
            request, None, 302, "Found", {}, f"{self.base}/redirect-target")
        self.assertIsNone(redirected)

    def test_same_key_is_idempotent_and_mismatch_is_retained_error(self):
        self.client.queue_operation(self.op("same"), "same")
        self.client.queue_operation(self.op("same"), "same")
        with self.assertRaises(Exception):
            self.client.queue_operation(self.op("different"), "same")
        self.assertEqual(len(json.loads(self.queue.read_text())["items"]), 1)

    def test_single_request_does_not_put_key_in_body(self):
        self.client.write_operation(self.op("single"), "single-key")
        key, body = Handler.single[-1]
        self.assertEqual(key, "single-key")
        self.assertNotIn("idempotency_key", body)

    def test_malformed_queue_is_not_overwritten(self):
        self.queue.write_text('{"version":1,"items":"broken"}')
        with self.assertRaises(Exception):
            self.client.queue_operation(self.op("new"), "new")
        self.assertEqual(self.queue.read_text(), '{"version":1,"items":"broken"}')

    def test_secret_idempotency_key_rejected(self):
        with self.assertRaises(ValueError):
            self.client.queue_operation(self.op("new"), "swt_abcdefghijklm")

    def test_posix_lock_prevents_duplicate_writes(self):
        errors = []
        def add(i):
            try:
                self.client.queue_operation(self.op(str(i)), f"k-{i}")
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=add, args=(i,)) for i in range(10)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertFalse(errors)
        self.assertEqual(len(json.loads(self.queue.read_text())["items"]), 10)
        self.assertEqual(os.stat(self.queue).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(Path(str(self.queue) + ".lock")).st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()

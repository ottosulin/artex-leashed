#!/usr/bin/env python3
from __future__ import annotations

import http.client
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import vertex_proxy


class _MockVertexState:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.fail_first_401: bool = False
        self.attempts: int = 0


def _make_mock_vertex(state: _MockVertexState) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

        def do_POST(self) -> None:  # noqa: N802
            state.attempts += 1
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
            state.requests.append(
                {
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "user_project": self.headers.get("x-goog-user-project"),
                    "anthropic_beta": self.headers.get("anthropic-beta"),
                    "body": body,
                }
            )
            if state.fail_first_401 and state.attempts == 1:
                err = json.dumps({"error": {"code": 401, "message": "expired"}}).encode()
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

            if self.path.endswith(":streamRawPredict"):
                chunks = [
                    b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","usage":{"input_tokens":12,"output_tokens":0,"cache_read_input_tokens":3}}}\n\n',
                    b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"OK"}}\n\n',
                    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":4}}\n\n',
                    b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
                ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for c in chunks:
                    self.wfile.write(f"{len(c):x}\r\n".encode("ascii") + c + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                return

            resp = json.dumps(
                {
                    "id": "msg_vrtx_test",
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "OK"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


class VertexProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.log_path = Path(self.tmp.name) / "logs" / "vertex.jsonl"
        self.mock_state = _MockVertexState()
        self.mock_server = _make_mock_vertex(self.mock_state)
        self.mock_thread = threading.Thread(
            target=self.mock_server.serve_forever, daemon=True
        )
        self.mock_thread.start()
        self.mock_port = self.mock_server.server_address[1]

        self.token_counter = 0

        def fake_fetch() -> str:
            self.token_counter += 1
            return f"gcp-token-{self.token_counter}"

        self.token_provider = vertex_proxy.GcloudTokenProvider(fetcher=fake_fetch)
        self.proxy_token = "ephemeral-test-token-1234567890"
        self.config = vertex_proxy.ProxyConfig(
            project_id="demo-vertex-project",
            location="global",
            allowed_models=frozenset({"claude-opus-4-6", "claude-sonnet-4-6"}),
            proxy_token=self.proxy_token,
            listen_host="127.0.0.1",
            listen_port=0,
            log_file=self.log_path,
            log_bodies=True,
            upstream_base_url=f"http://127.0.0.1:{self.mock_port}",
        )
        self.proxy = vertex_proxy.VertexProxyServer(self.config, self.token_provider)
        self.proxy_port = self.proxy.server_address[1]
        self.proxy_thread = threading.Thread(
            target=self.proxy.serve_forever, daemon=True
        )
        self.proxy_thread.start()

    def tearDown(self) -> None:
        self.proxy.shutdown()
        self.proxy.server_close()
        self.mock_server.shutdown()
        self.mock_server.server_close()
        self.tmp.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.proxy_port, timeout=10)
        try:
            hdrs = dict(headers or {})
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
                hdrs["Content-Length"] = str(len(raw))
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_location_to_host_mapping(self) -> None:
        self.assertEqual(
            vertex_proxy.vertex_host_for_location("global"),
            "aiplatform.googleapis.com",
        )
        self.assertEqual(
            vertex_proxy.vertex_host_for_location("eu"),
            "aiplatform.eu.rep.googleapis.com",
        )
        self.assertEqual(
            vertex_proxy.vertex_host_for_location("us"),
            "aiplatform.us.rep.googleapis.com",
        )
        self.assertEqual(
            vertex_proxy.vertex_host_for_location("us-east5"),
            "us-east5-aiplatform.googleapis.com",
        )

    def test_refuses_google_application_credentials_env(self) -> None:
        with self.assertRaises(vertex_proxy.ProxyConfigError):
            vertex_proxy.refuse_static_sa_key_env(
                {"GOOGLE_APPLICATION_CREDENTIALS": "/tmp/sa-key.json"}
            )
        vertex_proxy.refuse_static_sa_key_env({})

    def test_healthz_requires_no_auth(self) -> None:
        status, raw = self._request("GET", "/healthz")
        self.assertEqual(status, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["project"], "demo-vertex-project")
        self.assertEqual(data["allowed_models"], ["claude-opus-4-6", "claude-sonnet-4-6"])

    def test_rejects_missing_and_wrong_token(self) -> None:
        for hdrs in ({}, {"x-api-key": "wrong-token-value"}):
            status, _ = self._request(
                "POST",
                "/v1/messages",
                {"model": "claude-opus-4-6", "max_tokens": 16, "messages": []},
                headers=hdrs,
            )
            self.assertEqual(status, 401)
        self.assertEqual(len(self.mock_state.requests), 0)

    def test_rejects_expired_ttl(self) -> None:
        self.config.started_at = time.monotonic() - self.config.max_ttl_seconds - 5
        status, raw = self._request(
            "POST",
            "/v1/messages",
            {"model": "claude-opus-4-6", "max_tokens": 16, "messages": []},
            headers={"x-api-key": self.proxy_token},
        )
        self.assertEqual(status, 401)
        self.assertIn("expired", raw.decode("utf-8"))

    def test_rejects_disallowed_model(self) -> None:
        status, _ = self._request(
            "POST",
            "/v1/messages",
            {"model": "claude-haiku-4-5", "max_tokens": 16, "messages": []},
            headers={"x-api-key": self.proxy_token},
        )
        self.assertEqual(status, 403)
        self.assertEqual(len(self.mock_state.requests), 0)

    def test_non_streaming_translation_and_logging(self) -> None:
        status, raw = self._request(
            "POST",
            "/v1/messages",
            {
                "model": "claude-opus-4-6",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers={
                "x-api-key": self.proxy_token,
                "anthropic-beta": "interleaved-thinking-2025-05-14",
            },
        )
        self.assertEqual(status, 200)
        resp_json = json.loads(raw.decode("utf-8"))
        self.assertEqual(resp_json["content"][0]["text"], "OK")

        self.assertEqual(len(self.mock_state.requests), 1)
        up = self.mock_state.requests[0]
        self.assertEqual(
            up["path"],
            "/v1/projects/demo-vertex-project/locations/global/publishers/anthropic/models/claude-opus-4-6:rawPredict",
        )
        self.assertEqual(up["authorization"], "Bearer gcp-token-1")
        self.assertEqual(up["user_project"], "demo-vertex-project")
        self.assertEqual(up["anthropic_beta"], "interleaved-thinking-2025-05-14")
        self.assertNotIn("model", up["body"])
        self.assertEqual(up["body"]["anthropic_version"], "vertex-2023-10-16")

        mode = stat.S_IMODE(os.stat(self.log_path).st_mode)
        self.assertEqual(mode, 0o600)
        lines = self.log_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual(entry["status"], 200)
        self.assertEqual(entry["stop_reason"], "end_turn")
        self.assertEqual(entry["input_tokens"], 10)
        self.assertEqual(entry["output_tokens"], 2)

    def test_streaming_sse_and_log_extraction(self) -> None:
        status, raw = self._request(
            "POST",
            "/v1/messages",
            {
                "model": "claude-sonnet-4-6",
                "max_tokens": 64,
                "stream": True,
                "messages": [{"role": "user", "content": "stream"}],
            },
            headers={"Authorization": f"Bearer {self.proxy_token}"},
        )
        self.assertEqual(status, 200)
        text = raw.decode("utf-8")
        self.assertIn("event: message_start", text)
        self.assertIn("event: message_stop", text)
        self.assertTrue(
            self.mock_state.requests[0]["path"].endswith(
                "/models/claude-sonnet-4-6:streamRawPredict"
            )
        )

        entry = json.loads(
            self.log_path.read_text(encoding="utf-8").strip().splitlines()[-1]
        )
        self.assertTrue(entry["stream"])
        self.assertEqual(entry["stop_reason"], "end_turn")
        self.assertEqual(entry["input_tokens"], 12)
        self.assertEqual(entry["output_tokens"], 4)
        self.assertEqual(entry["cache_read_input_tokens"], 3)

    def test_retries_once_on_upstream_401(self) -> None:
        self.mock_state.fail_first_401 = True
        status, _ = self._request(
            "POST",
            "/v1/messages",
            {
                "model": "claude-opus-4-6",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "retry"}],
            },
            headers={"x-api-key": self.proxy_token},
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(self.mock_state.requests), 2)
        self.assertEqual(self.mock_state.requests[0]["authorization"], "Bearer gcp-token-1")
        self.assertEqual(self.mock_state.requests[1]["authorization"], "Bearer gcp-token-2")


if __name__ == "__main__":
    unittest.main(verbosity=2)

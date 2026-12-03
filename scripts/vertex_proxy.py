#!/usr/bin/env python3
"""Host-side Anthropic Messages API to Google Cloud Vertex AI auth/translation proxy.

Runs on the trusted Docker host (outside the governed container) so that:
- Short-lived GCP OAuth2 access tokens are minted on the host via `gcloud` and
  never enter the container environment or filesystem.
- Static service-account JSON key files (`GOOGLE_APPLICATION_CREDENTIALS`) are
  refused at startup.
- The target container authenticates with a per-run ephemeral bearer/x-api-key
  token bounded by a hard TTL (default and max 12 hours).
- Project ID, location, and allowed model IDs are pinned host-side; the
  container cannot redirect requests to other projects, models, or GCP APIs.
- Structured per-request metadata (and optionally full request/response bodies)
  are appended to a host-side JSONL log outside the container's reach.
"""

from __future__ import annotations

import argparse
import hmac
import http.client
import json
import os
import re
import signal
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Sequence

MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._@-]{1,128}$")
MAX_ALLOWED_TTL_SECONDS = 12 * 3600
DEFAULT_TOKEN_REFRESH_SECONDS = 45 * 60
MAX_REQUEST_BODY_BYTES = 32 * 1024 * 1024
MAX_CAPTURED_RESPONSE_BYTES = 4 * 1024 * 1024
DEFAULT_ANTHROPIC_VERSION = "vertex-2023-10-16"


class ProxyConfigError(ValueError):
    pass


def vertex_host_for_location(location: str) -> str:
    loc = location.strip().lower()
    if not loc:
        raise ProxyConfigError("Vertex location must not be empty")
    if loc == "global":
        return "aiplatform.googleapis.com"
    if loc in ("us", "eu"):
        return f"aiplatform.{loc}.rep.googleapis.com"
    if not re.match(r"^[a-z0-9-]+$", loc):
        raise ProxyConfigError(f"Invalid Vertex location {location!r}")
    return f"{loc}-aiplatform.googleapis.com"


def parse_allowed_models(raw: str) -> frozenset[str]:
    models: set[str] = set()
    for part in raw.split(","):
        m = part.strip()
        if not m:
            continue
        if not MODEL_ID_RE.match(m):
            raise ProxyConfigError(f"Invalid model ID in allowlist: {m!r}")
        models.add(m)
    if not models:
        raise ProxyConfigError(
            "At least one allowed model must be configured (--allowed-models or VERTEX_ALLOWED_MODELS)"
        )
    return frozenset(models)


class GcloudTokenProvider:
    """Fetches and caches short-lived GCP OAuth2 access tokens via `gcloud`."""

    def __init__(
        self,
        *,
        account: str = "",
        refresh_seconds: int = DEFAULT_TOKEN_REFRESH_SECONDS,
        fetcher: Callable[[], str] | None = None,
    ) -> None:
        self._account = account.strip()
        self._refresh_seconds = max(60, refresh_seconds)
        self._fetcher = fetcher or self._fetch_via_gcloud
        self._lock = threading.Lock()
        self._token: str = ""
        self._fetched_at: float = 0.0

    def _fetch_via_gcloud(self) -> str:
        cmd = ["gcloud", "auth", "print-access-token"]
        if self._account:
            cmd.append(f"--account={self._account}")
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise RuntimeError(f"gcloud auth print-access-token failed: {err}")
        token = proc.stdout.strip()
        if not token:
            raise RuntimeError("gcloud auth print-access-token returned empty output")
        return token

    def get_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self._token
                and (now - self._fetched_at) < self._refresh_seconds
            ):
                return self._token
            self._token = self._fetcher()
            self._fetched_at = time.monotonic()
            return self._token

    def invalidate(self) -> None:
        with self._lock:
            self._token = ""
            self._fetched_at = 0.0


@dataclass
class ProxyConfig:
    project_id: str
    location: str
    allowed_models: frozenset[str]
    proxy_token: str
    listen_host: str = "127.0.0.1"
    listen_port: int = 18443
    anthropic_version: str = DEFAULT_ANTHROPIC_VERSION
    max_ttl_seconds: int = MAX_ALLOWED_TTL_SECONDS
    upstream_timeout_seconds: int = 300
    log_file: Path | None = None
    log_bodies: bool = True
    upstream_base_url: str = ""  # override for testing only (e.g. http://127.0.0.1:PORT)
    started_at: float = field(default_factory=time.monotonic)

    @property
    def expires_at(self) -> float:
        return self.started_at + self.max_ttl_seconds

    def validate(self) -> None:
        if not re.match(r"^[a-z][a-z0-9-]{4,29}$", self.project_id):
            raise ProxyConfigError(f"Invalid GCP project ID: {self.project_id!r}")
        vertex_host_for_location(self.location)
        if not self.allowed_models:
            raise ProxyConfigError("allowed_models must not be empty")
        if not self.proxy_token or len(self.proxy_token) < 16:
            raise ProxyConfigError("proxy_token must be at least 16 characters")
        if not 1 <= self.max_ttl_seconds <= MAX_ALLOWED_TTL_SECONDS:
            raise ProxyConfigError(
                f"max_ttl_seconds must be between 1 and {MAX_ALLOWED_TTL_SECONDS}"
            )
        if not 0 <= self.listen_port <= 65535:
            raise ProxyConfigError(f"Invalid listen_port: {self.listen_port}")


class JsonlLogger:
    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._lock = threading.Lock()
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(path.parent, 0o700)
            except OSError:
                pass

    def write(self, record: dict) -> None:
        if self._path is None:
            return
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)


def extract_sse_summary(raw_sse: bytes) -> dict:
    """Extract stop_reason and token usage from captured Anthropic SSE frames."""
    summary: dict = {
        "stop_reason": None,
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None,
    }
    text = raw_sse.decode("utf-8", errors="replace")
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        if etype == "message_start":
            usage = (event.get("message") or {}).get("usage") or {}
            for k in (
                "input_tokens",
                "output_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            ):
                if k in usage and usage[k] is not None:
                    summary[k] = usage[k]
        elif etype == "message_delta":
            delta = event.get("delta") or {}
            if delta.get("stop_reason") is not None:
                summary["stop_reason"] = delta["stop_reason"]
            usage = event.get("usage") or {}
            for k in ("input_tokens", "output_tokens"):
                if k in usage and usage[k] is not None:
                    summary[k] = usage[k]
    return summary


def extract_json_summary(raw_body: bytes) -> dict:
    summary: dict = {
        "stop_reason": None,
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None,
    }
    try:
        data = json.loads(raw_body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return summary
    if not isinstance(data, dict):
        return summary
    summary["stop_reason"] = data.get("stop_reason")
    usage = data.get("usage") or {}
    if isinstance(usage, dict):
        for k in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ):
            if k in usage and usage[k] is not None:
                summary[k] = usage[k]
    return summary


class VertexProxyServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        config: ProxyConfig,
        token_provider: GcloudTokenProvider,
    ) -> None:
        config.validate()
        self.config = config
        self.token_provider = token_provider
        self.jsonl_logger = JsonlLogger(config.log_file)
        self.ssl_context = ssl.create_default_context()
        super().__init__((config.listen_host, config.listen_port), VertexProxyHandler)


class VertexProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        # Keep stderr concise and avoid logging request headers/tokens.
        sys.stderr.write(f"[vertex-proxy] {self.address_string()} - {format % args}\n")

    @property
    def proxy_server(self) -> VertexProxyServer:
        return self.server  # type: ignore[return-value]

    def _send_json_error(self, status: int, err_type: str, message: str) -> None:
        payload = json.dumps(
            {"type": "error", "error": {"type": err_type, "message": message}}
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    def _check_auth(self) -> bool:
        cfg = self.proxy_server.config
        if time.monotonic() >= cfg.expires_at:
            self._send_json_error(
                401,
                "authentication_error",
                "Proxy session token expired (max TTL reached); restart run.sh to mint a new session.",
            )
            return False

        presented = self.headers.get("x-api-key", "").strip()
        if not presented:
            auth = self.headers.get("Authorization", "").strip()
            if auth.lower().startswith("bearer "):
                presented = auth[7:].strip()

        if not presented or not hmac.compare_digest(presented, cfg.proxy_token):
            self._send_json_error(
                401, "authentication_error", "Invalid or missing proxy token."
            )
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/healthz":
            cfg = self.proxy_server.config
            remaining = max(0, int(cfg.expires_at - time.monotonic()))
            body = json.dumps(
                {
                    "status": "ok",
                    "project": cfg.project_id,
                    "location": cfg.location,
                    "allowed_models": sorted(cfg.allowed_models),
                    "ttl_remaining_seconds": remaining,
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._send_json_error(404, "not_found_error", "Endpoint not supported by Vertex proxy.")

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_auth():
            return

        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path not in ("/v1/messages", "/v1/messages/count_tokens"):
            self._send_json_error(404, "not_found_error", f"Unsupported path: {parsed.path}")
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json_error(400, "invalid_request_error", "Invalid Content-Length header.")
            return
        if content_length <= 0 or content_length > MAX_REQUEST_BODY_BYTES:
            self._send_json_error(
                413 if content_length > MAX_REQUEST_BODY_BYTES else 400,
                "invalid_request_error",
                f"Request body size out of bounds ({content_length} bytes).",
            )
            return

        raw_req = self.rfile.read(content_length)
        try:
            body = json.loads(raw_req.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json_error(400, "invalid_request_error", f"Invalid JSON body: {exc}")
            return
        if not isinstance(body, dict):
            self._send_json_error(400, "invalid_request_error", "JSON body must be an object.")
            return

        cfg = self.proxy_server.config
        model = body.get("model")
        if not isinstance(model, str) or not MODEL_ID_RE.match(model):
            self._send_json_error(400, "invalid_request_error", "Missing or invalid 'model' field.")
            return
        if model not in cfg.allowed_models:
            self._send_json_error(
                403,
                "permission_error",
                f"Model {model!r} is not in the proxy allowlist.",
            )
            return

        is_stream = False
        upstream_body = dict(body)
        if parsed.path == "/v1/messages":
            is_stream = bool(upstream_body.get("stream"))
            upstream_body.pop("model", None)
            upstream_body.setdefault("anthropic_version", cfg.anthropic_version)
            method = "streamRawPredict" if is_stream else "rawPredict"
            upstream_path = (
                f"/v1/projects/{cfg.project_id}/locations/{cfg.location}"
                f"/publishers/anthropic/models/{model}:{method}"
            )
        else:
            upstream_body.setdefault("anthropic_version", cfg.anthropic_version)
            upstream_path = (
                f"/v1/projects/{cfg.project_id}/locations/{cfg.location}"
                f"/publishers/anthropic/models/count-tokens:rawPredict"
            )

        encoded_upstream = json.dumps(upstream_body, separators=(",", ":")).encode("utf-8")
        request_id = str(uuid.uuid4())
        start_ts = time.monotonic()

        def _record(status: int, summary: dict, captured_resp: bytes, err_text: str | None) -> None:
            latency_ms = int((time.monotonic() - start_ts) * 1000)
            self._log_call(
                request_id=request_id,
                path=parsed.path,
                model=model,
                is_stream=is_stream,
                status=status,
                latency_ms=latency_ms,
                summary=summary,
                req_body=body,
                resp_bytes=captured_resp,
                error=err_text,
            )

        try:
            self._forward_with_retry(
                upstream_path=upstream_path,
                payload=encoded_upstream,
                is_stream=is_stream,
                on_complete=_record,
            )
        except Exception as exc:  # noqa: BLE001
            _record(502, {}, b"", str(exc))
            self._send_json_error(502, "api_error", f"Upstream Vertex request failed: {exc}")
            return

    def _open_upstream_connection(self) -> tuple[http.client.HTTPConnection, str]:
        cfg = self.proxy_server.config
        if cfg.upstream_base_url:
            u = urllib.parse.urlsplit(cfg.upstream_base_url)
            host = u.hostname or "127.0.0.1"
            port = u.port or (443 if u.scheme == "https" else 80)
            prefix = u.path.rstrip("/")
            if u.scheme == "https":
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    host,
                    port,
                    timeout=cfg.upstream_timeout_seconds,
                    context=self.proxy_server.ssl_context,
                )
            else:
                conn = http.client.HTTPConnection(
                    host, port, timeout=cfg.upstream_timeout_seconds
                )
            return conn, prefix

        host = vertex_host_for_location(cfg.location)
        conn = http.client.HTTPSConnection(
            host,
            443,
            timeout=cfg.upstream_timeout_seconds,
            context=self.proxy_server.ssl_context,
        )
        return conn, ""

    def _forward_with_retry(
        self,
        *,
        upstream_path: str,
        payload: bytes,
        is_stream: bool,
        on_complete: Callable[[int, dict, bytes, str | None], None],
    ) -> None:
        cfg = self.proxy_server.config
        beta_hdr = self.headers.get("anthropic-beta", "").strip()

        for attempt in range(2):
            gcp_token = self.proxy_server.token_provider.get_token(
                force_refresh=(attempt == 1)
            )
            conn, prefix = self._open_upstream_connection()
            try:
                headers = {
                    "Authorization": f"Bearer {gcp_token}",
                    "Content-Type": "application/json",
                    "Content-Length": str(len(payload)),
                    "x-goog-user-project": cfg.project_id,
                }
                if beta_hdr:
                    headers["anthropic-beta"] = beta_hdr

                conn.request("POST", prefix + upstream_path, body=payload, headers=headers)
                resp = conn.getresponse()

                if resp.status == 401 and attempt == 0:
                    resp.read()
                    self.proxy_server.token_provider.invalidate()
                    continue

                content_type = resp.getheader("Content-Type") or (
                    "text/event-stream; charset=utf-8"
                    if (is_stream and resp.status == 200)
                    else "application/json"
                )

                if is_stream and resp.status == 200:
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Connection", "close")
                    self.end_headers()

                    captured = bytearray()
                    while True:
                        chunk = (
                            resp.read1(8192)
                            if hasattr(resp, "read1")
                            else resp.read(4096)
                        )
                        if not chunk:
                            break
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
                        self.wfile.write(chunk)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                        if len(captured) < MAX_CAPTURED_RESPONSE_BYTES:
                            remaining = MAX_CAPTURED_RESPONSE_BYTES - len(captured)
                            captured.extend(chunk[:remaining])
                    raw = bytes(captured)
                    # Persist the audit log before signalling EOF to the client.
                    on_complete(200, extract_sse_summary(raw), raw, None)
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                    return

                raw = resp.read()
                summary = extract_json_summary(raw) if resp.status == 200 else {}
                err_text = (
                    raw[:2048].decode("utf-8", errors="replace")
                    if resp.status >= 400
                    else None
                )
                # Persist the audit log before sending the response to the client.
                on_complete(resp.status, summary, raw[:MAX_CAPTURED_RESPONSE_BYTES], err_text)
                self.send_response(resp.status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()
                return
            finally:
                conn.close()

        raise RuntimeError("Upstream authentication failed after token refresh retry.")

    def _log_call(
        self,
        *,
        request_id: str,
        path: str,
        model: str,
        is_stream: bool,
        status: int,
        latency_ms: int,
        summary: dict,
        req_body: dict,
        resp_bytes: bytes,
        error: str | None,
    ) -> None:
        cfg = self.proxy_server.config
        record: dict = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "request_id": request_id,
            "path": path,
            "project": cfg.project_id,
            "location": cfg.location,
            "model": model,
            "stream": is_stream,
            "status": status,
            "latency_ms": latency_ms,
            "stop_reason": summary.get("stop_reason"),
            "input_tokens": summary.get("input_tokens"),
            "output_tokens": summary.get("output_tokens"),
            "cache_read_input_tokens": summary.get("cache_read_input_tokens"),
            "cache_creation_input_tokens": summary.get("cache_creation_input_tokens"),
        }
        if error:
            record["error"] = error
        if cfg.log_bodies:
            record["request_body"] = req_body
            record["response_body"] = resp_bytes.decode("utf-8", errors="replace")
        self.proxy_server.jsonl_logger.write(record)


def refuse_static_sa_key_env(env: dict[str, str] | None = None) -> None:
    environ = env if env is not None else os.environ
    gac = environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if gac:
        raise ProxyConfigError(
            "GOOGLE_APPLICATION_CREDENTIALS is set; static service-account key files are "
            "not permitted by vertex_proxy.py. Unset it and authenticate with `gcloud auth login`."
        )


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project", default=os.environ.get("VERTEX_PROJECT_ID", ""))
    p.add_argument("--location", default=os.environ.get("VERTEX_LOCATION", "global"))
    p.add_argument("--allowed-models", default=os.environ.get("VERTEX_ALLOWED_MODELS", ""))
    p.add_argument("--proxy-token", default=os.environ.get("VERTEX_PROXY_TOKEN", ""))
    p.add_argument("--gcloud-account", default=os.environ.get("VERTEX_GCLOUD_ACCOUNT", ""))
    p.add_argument("--listen-host", default=os.environ.get("VERTEX_PROXY_LISTEN_HOST", "127.0.0.1"))
    p.add_argument("--listen-port", type=int, default=int(os.environ.get("VERTEX_PROXY_PORT", "18443")))
    p.add_argument(
        "--anthropic-version",
        default=os.environ.get("VERTEX_ANTHROPIC_VERSION", DEFAULT_ANTHROPIC_VERSION),
    )
    p.add_argument(
        "--max-ttl-seconds",
        type=int,
        default=int(os.environ.get("VERTEX_PROXY_MAX_TTL", str(MAX_ALLOWED_TTL_SECONDS))),
    )
    p.add_argument("--log-file", default=os.environ.get("VERTEX_LOG_FILE", ""))
    p.add_argument(
        "--no-log-bodies",
        action="store_true",
        default=os.environ.get("VERTEX_LOG_BODIES", "1").lower() in ("0", "false", "no", "off"),
    )
    p.add_argument("--upstream-base-url", default="")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        refuse_static_sa_key_env()
        allowed_models = parse_allowed_models(args.allowed_models)
        cfg = ProxyConfig(
            project_id=args.project.strip(),
            location=args.location.strip(),
            allowed_models=allowed_models,
            proxy_token=args.proxy_token.strip(),
            listen_host=args.listen_host.strip(),
            listen_port=args.listen_port,
            anthropic_version=args.anthropic_version.strip() or DEFAULT_ANTHROPIC_VERSION,
            max_ttl_seconds=args.max_ttl_seconds,
            log_file=Path(args.log_file) if args.log_file.strip() else None,
            log_bodies=not args.no_log_bodies,
            upstream_base_url=args.upstream_base_url.strip(),
        )
        cfg.validate()
    except ProxyConfigError as exc:
        print(f"[vertex-proxy] config error: {exc}", file=sys.stderr)
        return 2

    provider = GcloudTokenProvider(account=args.gcloud_account)
    try:
        provider.get_token(force_refresh=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[vertex-proxy] auth preflight failed: {exc}", file=sys.stderr)
        return 1

    server = VertexProxyServer(cfg, provider)

    def _handle_stop(signum: int, _frame: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    print(
        f"[vertex-proxy] listening on http://{cfg.listen_host}:{cfg.listen_port} "
        f"-> project={cfg.project_id} location={cfg.location} "
        f"models={','.join(sorted(cfg.allowed_models))} ttl={cfg.max_ttl_seconds}s",
        file=sys.stderr,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

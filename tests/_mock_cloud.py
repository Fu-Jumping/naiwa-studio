"""Shared local mock OpenAI-compatible image edit server for offline automated tests."""

from __future__ import annotations

import base64
import io
import json
import threading
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from PIL import Image

MOCK_API_KEY = "sk-test-local-mock-12345678"
MOCK_MODEL = "mock-image-edit"


def _parse_size(raw: str) -> tuple[int, int]:
    parts = str(raw or "").lower().split("x", 1)
    if len(parts) == 2 and parts[0].strip().isdigit() and parts[1].strip().isdigit():
        w = max(64, min(2048, int(parts[0].strip())))
        h = max(64, min(2048, int(parts[1].strip())))
        return w, h
    return 896, 1184


class LocalMockCloudServer:
    """Thread-safe loopback mock server implementing `GET /v1/models` and `POST /v1/images/edits`."""

    def __init__(self, expected_key: str = MOCK_API_KEY) -> None:
        self.expected_key = expected_key
        self._counter = 0
        self._lock = threading.Lock()
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                auth = self.headers.get("Authorization") or ""
                if auth != f"Bearer {owner.expected_key}":
                    raw = b'{"error":"invalid api key"}'
                    self.send_response(HTTPStatus.UNAUTHORIZED)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if self.path.rstrip("/").endswith("/models"):
                    raw = json.dumps(
                        {"data": [{"id": MOCK_MODEL}, {"id": "gpt-image-1"}]}
                    ).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(HTTPStatus.NOT_FOUND)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                auth = self.headers.get("Authorization") or ""
                if auth != f"Bearer {owner.expected_key}":
                    raw = b'{"error":"invalid api key"}'
                    self.send_response(HTTPStatus.UNAUTHORIZED)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length)
                ctype = (self.headers.get("Content-Type") or "").replace("\r", "").replace("\n", "")
                msg = BytesParser(policy=email_default_policy).parsebytes(
                    f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + raw_body
                )
                fields: dict[str, str] = {}
                if msg.is_multipart():
                    for part in msg.iter_parts():
                        if part.get_filename():
                            continue
                        name = part.get_param("name", header="content-disposition") or ""
                        if name:
                            fields[name] = part.get_payload(decode=True).decode("utf-8", errors="replace")

                w, h = _parse_size(fields.get("size", "896x1184"))
                with owner._lock:
                    owner._counter += 1
                    idx = owner._counter
                color = ((idx * 53 + 70) % 220 + 20, (idx * 97 + 110) % 220 + 20, (idx * 37 + 150) % 220 + 20)
                buf = io.BytesIO()
                Image.new("RGB", (w, h), color).save(buf, "PNG")
                b64_png = base64.b64encode(buf.getvalue()).decode("ascii")
                raw = json.dumps({"data": [{"b64_json": b64_png}]}).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._httpd.server_address[1])
        self.api_base = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> "LocalMockCloudServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)

    def configure_server(self, naiwa_server: Any, model: str = MOCK_MODEL) -> None:
        naiwa_server.storage.update_settings(
            {
                "channel": "cloud_ref",
                "onboarding_done": True,
                "cloud_api_base": self.api_base,
                "cloud_api_key": self.expected_key,
                "cloud_model": model,
            }
        )

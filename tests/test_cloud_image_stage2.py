from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import requests
from PIL import Image

from app.backends import CloudAPIError, CloudRefBackend, _mime_from_bytes, _prepare_cloud_reference_inputs
from app.cloud_parsers import POLLINATIONS_RATE_LIMIT_MD5
from app.prompt_compiler import CompiledTask, compile_cloud_instruction
from app.server import create_server

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_png(path: Path, size: tuple[int, int] = (128, 128), color: tuple[int, int, int] = (60, 150, 220), *, noise: bool = False) -> Path:
    if noise:
        raw = os.urandom(size[0] * size[1] * 3)
        im = Image.frombytes("RGB", size, raw)
    else:
        im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    path.write_bytes(buf.getvalue())
    return path


class _Stage2ImageMockServer:
    def __init__(self, out_png: bytes) -> None:
        self.out_png = out_png
        self.out_b64 = base64.b64encode(out_png).decode("ascii")
        self.lock = threading.Lock()
        self.hits: dict[str, int] = {}
        self.last_bodies: dict[str, bytes] = {}
        self.last_headers: dict[str, dict[str, str]] = {}
        self.reject_image_bracket = False
        self.reject_multipart = False
        self.reject_quality_400 = False
        self.return_html_200 = False
        self.return_err_200 = False
        self.return_410 = False
        self.chat_sse_mode = False
        self.slow_delay_sec = 0.0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> "_Stage2ImageMockServer":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)

    def _record(self, key: str, headers: Any, body: bytes = b"") -> int:
        with self.lock:
            n = self.hits.get(key, 0) + 1
            self.hits[key] = n
            self.last_headers[key] = {k.lower(): v for k, v in dict(headers).items()}
            if body:
                self.last_bodies[key] = body
            return n

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, code: int, obj: Any) -> None:
                self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                n = outer._record(f"GET {parsed.path}", self.headers)
                if parsed.path.startswith("/api/v1/tasks/"):
                    if n == 1:
                        self._send_json(200, {"output": {"task_status": "RUNNING"}})
                    else:
                        self._send_json(200, {"output": {"task_status": "SUCCEEDED", "results": [{"url": f"{outer.base}/img/out.png"}]}})
                    return
                if parsed.path == "/bfl/poll":
                    self._send_json(200, {"status": "Ready", "result": {"sample": f"{outer.base}/img/out.png"}})
                    return
                if parsed.path == "/fal/status":
                    self._send_json(200, {"status": "COMPLETED"})
                    return
                if parsed.path == "/fal/result":
                    self._send_json(200, {"images": [{"url": f"{outer.base}/img/out.png"}]})
                    return
                if parsed.path.startswith("/prompt/"):
                    self._send(200, outer.out_png, "image/png")
                    return
                if parsed.path == "/history/p1":
                    self._send_json(200, {"p1": {"outputs": {"9": {"images": [{"filename": "c_out.png", "subfolder": "", "type": "output"}]}}}})
                    return
                if parsed.path == "/view":
                    self._send(200, outer.out_png, "image/png")
                    return
                if parsed.path == "/img/out.png":
                    self._send(200, outer.out_png, "image/png")
                    return
                self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length) if length > 0 else b""
                parsed = urllib.parse.urlsplit(self.path)
                outer._record(f"POST {parsed.path}", self.headers, body)
                if outer.slow_delay_sec > 0:
                    time.sleep(outer.slow_delay_sec)
                if outer.return_html_200:
                    self._send(200, b"<html><body>Attention Required Cloudflare</body></html>", "text/html")
                    return
                if outer.return_err_200:
                    self._send_json(200, {"code": 500, "msg": "insufficient_quota"})
                    return
                if outer.return_410:
                    self._send_json(410, {"error": {"message": "DEPRECATED_MODEL_KEY"}})
                    return

                if parsed.path == "/v1/images/edits":
                    ctype = (self.headers.get("Content-Type") or "").lower()
                    if outer.reject_multipart and "multipart/form-data" in ctype:
                        self._send_json(415, {"error": {"message": "multipart unsupported, send json"}})
                        return
                    if outer.reject_image_bracket and b'name="image[]"' in body:
                        self._send_json(422, {"error": {"message": "missing required field: image"}})
                        return
                    if outer.reject_quality_400 and b'name="quality"' in body:
                        self._send_json(400, {"error": {"message": "Unknown parameter: 'quality'"}})
                        return
                    self._send_json(200, {"data": [{"b64_json": outer.out_b64}]})
                    return

                if parsed.path == "/v1/images/generations":
                    self._send_json(200, {"data": [{"b64_json": outer.out_b64}]})
                    return

                if parsed.path == "/v1/chat/completions":
                    if outer.chat_sse_mode:
                        sse = (
                            f'data: {{"choices":[{{"delta":{{"content":"![img](data:image/png;base64,{outer.out_b64})"}}}}]}}\n\n'
                            "data: [DONE]\n\n"
                        ).encode("utf-8")
                        self._send(200, sse, "text/event-stream")
                    else:
                        self._send_json(
                            200,
                            {
                                "choices": [
                                    {
                                        "message": {
                                            "images": [{"image_url": {"url": f"data:image/png;base64,{outer.out_b64}"}}]
                                        }
                                    }
                                ]
                            },
                        )
                    return

                if parsed.path.endswith(":generateContent"):
                    self._send_json(
                        200,
                        {
                            "candidates": [
                                {
                                    "content": {
                                        "parts": [
                                            {"thought": True, "inlineData": {"mimeType": "image/png", "data": "THOUGHT"}},
                                            {"inlineData": {"mimeType": "image/png", "data": outer.out_b64}},
                                        ]
                                    }
                                }
                            ]
                        },
                    )
                    return

                if parsed.path == "/api/v1/services/aigc/text2image/image-synthesis":
                    self._send_json(200, {"output": {"task_id": "ds-img-1", "task_status": "PENDING"}})
                    return

                if parsed.path == "/v1/flux-pro-1.1":
                    self._send_json(200, {"id": "b1", "polling_url": f"{outer.base}/bfl/poll"})
                    return

                if parsed.path == "/fal-ai/flux/dev":
                    self._send_json(
                        200,
                        {"status_url": f"{outer.base}/fal/status", "response_url": f"{outer.base}/fal/result"},
                    )
                    return

                if parsed.path == "/prompt":
                    self._send_json(200, {"prompt_id": "p1"})
                    return

                self._send_json(404, {"error": f"unknown {parsed.path}"})

        return Handler


class TestCloudImageStage2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.out_png = _make_png(self.tmp_dir / "sample_out.png", (64, 64), (40, 180, 120)).read_bytes()
        self.mock = _Stage2ImageMockServer(self.out_png).start()

    def tearDown(self) -> None:
        self.mock.stop()
        self._tmp.cleanup()

    def _task(self, refs: list[Path], strategy: str = "blank_canvas_first") -> CompiledTask:
        return CompiledTask(
            target_char_ids=["naiwa"],
            label="大奶蛙",
            reference_strategy=strategy,
            canvas_size=(1024, 1024),
            canvas_color=(255, 255, 255),
            reference_images=refs,
            instruction="在 <image1> 空白画布上全新构图，保持 <image2> 的角色特征，参考 <image3> 的画风。",
        )

    def test_cloud_ref_compression_drop_blank_canvas_and_prompt_rewrite(self) -> None:
        refs = [_make_png(self.tmp_dir / f"big_{i}.png", (1600, 1600), noise=True) for i in range(6)]
        raw_total = sum(p.stat().st_size for p in refs)
        self.assertGreater(raw_total, 8_000_000)

        task = self._task(refs)
        processed, tmp_files, dropped = _prepare_cloud_reference_inputs(task, self.tmp_dir / "prep", drop_blank_canvas=True)
        try:
            self.assertTrue(dropped)
            self.assertEqual(len(processed), 6)
            compressed_total = sum(p.stat().st_size for p in processed)
            self.assertLess(compressed_total, 8_000_000)
            for p in processed:
                self.assertIn(_mime_from_bytes(p), ("image/png", "image/jpeg", "image/webp"))
        finally:
            for tp in tmp_files:
                tp.unlink(missing_ok=True)

        rewritten = compile_cloud_instruction(task, protocol="openai_edits", dropped_blank_canvas=True)
        self.assertNotIn("<image1>", rewritten)
        self.assertNotIn("<image2>", rewritten)
        self.assertIn("第 1 张参考图", rewritten)
        self.assertIn("第 2 张参考图", rewritten)

    def test_edits_field_fallback_json_fallback_and_unknown_param_strip(self) -> None:
        r1 = _make_png(self.tmp_dir / "r1.png")
        r2 = _make_png(self.tmp_dir / "r2.png")
        task = self._task([r1, r2])

        # 1) image[] rejected with 422 -> fallback to repeated `image`
        self.mock.reject_image_bracket = True
        b = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-t", "cloud_model": "openai/gpt-image-1"})
        res = b.generate_image(task, self.tmp_dir / "o1.png")
        self.assertEqual(res.width, 64)
        self.assertEqual(self.mock.hits["POST /v1/images/edits"], 2)
        self.assertIn(b'name="image"', self.mock.last_bodies["POST /v1/images/edits"])
        self.assertNotIn(b'name="image[]"', self.mock.last_bodies["POST /v1/images/edits"])

        # 2) quality rejected with 400 Unknown parameter -> stripped and retried once
        self.mock.reject_image_bracket = False
        self.mock.reject_quality_400 = True
        self.mock.hits.clear()
        b.generate_image(task, self.tmp_dir / "o2.png")
        self.assertEqual(self.mock.hits["POST /v1/images/edits"], 2)
        self.assertNotIn(b'name="quality"', self.mock.last_bodies["POST /v1/images/edits"])

        # 3) multipart rejected with 415 -> JSON `images` fallback
        self.mock.reject_quality_400 = False
        self.mock.reject_multipart = True
        self.mock.hits.clear()
        b.generate_image(task, self.tmp_dir / "o3.png")
        parsed_json = json.loads(self.mock.last_bodies["POST /v1/images/edits"].decode("utf-8"))
        self.assertIsInstance(parsed_json["images"], list)

    def test_multi_protocols_chat_sse_gemini_dashscope_bfl_fal_comfy_pollinations(self) -> None:
        r1 = _make_png(self.tmp_dir / "ref.png")
        task = self._task([r1])

        # OpenAI Chat JSON (OpenRouter message.images)
        b_chat = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-t", "cloud_model": "m", "cloud_protocol": "openai_chat"})
        self.assertEqual(b_chat.generate_image(task, self.tmp_dir / "chat.png").width, 64)

        # OpenAI Chat SSE Markdown data URI
        self.mock.chat_sse_mode = True
        self.assertEqual(b_chat.generate_image(task, self.tmp_dir / "chat_sse.png").width, 64)
        self.mock.chat_sse_mode = False

        # Gemini Native (isolates thought: true)
        b_gem = CloudRefBackend({"cloud_api_base": self.mock.base, "cloud_api_key": "AIzaTestKey1234567890", "cloud_model": "gemini-2.5-flash-image", "cloud_protocol": "gemini_native"})
        self.assertEqual(b_gem.generate_image(task, self.tmp_dir / "gem.png").width, 64)
        self.assertIn("x-goog-api-key", self.mock.last_headers["POST /v1beta/models/gemini-2.5-flash-image:generateContent"])

        # DashScope async image
        b_ds = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/api/v1", "cloud_api_key": "sk-ds", "cloud_model": "wanx2.1-t2i-turbo", "cloud_protocol": "dashscope_image"})
        self.assertEqual(b_ds.generate_image(task, self.tmp_dir / "ds.png").width, 64)
        self.assertEqual(self.mock.last_headers["POST /api/v1/services/aigc/text2image/image-synthesis"]["x-dashscope-async"], "enable")

        # BFL Flux (x-key + polling_url)
        b_bfl = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "bfl-k", "cloud_model": "flux-pro-1.1", "cloud_protocol": "bfl_flux"})
        self.assertEqual(b_bfl.generate_image(task, self.tmp_dir / "bfl.png").width, 64)
        self.assertEqual(self.mock.last_headers["POST /v1/flux-pro-1.1"]["x-key"], "bfl-k")
        self.assertNotIn("x-key", self.mock.last_headers["GET /img/out.png"])

        # Fal Queue (Authorization: Key + status_url/response_url)
        b_fal = CloudRefBackend({"cloud_api_base": self.mock.base, "cloud_api_key": "fal-k", "cloud_model": "fal-ai/flux/dev", "cloud_protocol": "fal_queue"})
        self.assertEqual(b_fal.generate_image(task, self.tmp_dir / "fal.png").width, 64)
        self.assertEqual(self.mock.last_headers["POST /fal-ai/flux/dev"]["authorization"], "Key fal-k")

        # ComfyUI (/prompt -> /history -> /view)
        b_cfy = CloudRefBackend({"cloud_api_base": self.mock.base, "cloud_api_key": "", "cloud_model": "default", "cloud_protocol": "comfyui"})
        self.assertEqual(b_cfy.generate_image(task, self.tmp_dir / "cfy.png").width, 64)

        # Pollinations GET binary + MD5 sentinel block
        b_pol = CloudRefBackend({"cloud_api_base": self.mock.base, "cloud_api_key": "", "cloud_model": "flux", "cloud_protocol": "pollinations"})
        self.assertEqual(b_pol.generate_image(task, self.tmp_dir / "pol.png").width, 64)
        with patch("app.cloud_parsers.hashlib.md5") as m_md5:
            m_md5.return_value.hexdigest.return_value = POLLINATIONS_RATE_LIMIT_MD5
            with self.assertRaises(CloudAPIError):
                b_pol.generate_image(task, self.tmp_dir / "pol_bad.png")

    def test_error_traps_410_heartbeat_and_cloud_pool_concurrency(self) -> None:
        r1 = _make_png(self.tmp_dir / "r_err.png")
        task = self._task([r1])
        b = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-e", "cloud_model": "gpt-image-1"}, data_dir=self.tmp_dir / "audit_d")

        # HTTP 200 HTML blocked
        self.mock.return_html_200 = True
        with self.assertRaises(CloudAPIError) as ctx_h:
            b.generate_image(task, self.tmp_dir / "h.png")
        self.assertEqual(ctx_h.exception.category, "network")
        self.mock.return_html_200 = False

        # HTTP 200 inner error blocked
        self.mock.return_err_200 = True
        with self.assertRaises(CloudAPIError) as ctx_e:
            b.generate_image(task, self.tmp_dir / "e.png")
        self.assertEqual(ctx_e.exception.category, "billing")
        self.mock.return_err_200 = False

        # 410 DEPRECATED_MODEL_KEY zero retry
        self.mock.return_410 = True
        self.mock.hits.clear()
        with self.assertRaises(CloudAPIError) as ctx_410:
            b.generate_image(task, self.tmp_dir / "d410.png")
        self.assertEqual(ctx_410.exception.category, "deprecated")
        self.assertEqual(self.mock.hits["POST /v1/images/edits"], 1)
        self.mock.return_410 = False

        # Heartbeat progress ticks during slow cloud wait
        self.mock.slow_delay_sec = 2.3
        ticks: list[tuple[int, str]] = []
        b.generate_image(task, self.tmp_dir / "hb.png", progress_cb=lambda c, t, m: ticks.append((c, m)))
        self.mock.slow_delay_sec = 0.0
        self.assertTrue(any("已等待" in m for _, m in ticks))

        # Audit log written without raw key
        audit_file = self.tmp_dir / "audit_d" / "logs" / "cloud_audit.jsonl"
        self.assertTrue(audit_file.is_file())
        self.assertNotIn("sk-e", audit_file.read_text(encoding="utf-8"))

        # JobManager cloud job completes even while gpu_lock is held by a local GPU job!
        prev_upd = os.environ.get("NAIWA_DISABLE_UPDATE_CHECK")
        os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = "1"
        srv = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=self.tmp_dir / "srv_d")
        try:
            srv.storage.update_settings({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-pool", "cloud_model": "gpt-image-1"})
            srv.gpu_lock.acquire()
            try:
                snap = srv.jobs.submit_generation({"charIds": ["naiwa"], "channel": "cloud_ref", "creationType": "sticker", "ratio": "1:1"})
                deadline = time.time() + 10.0
                job = snap
                while time.time() < deadline:
                    job = srv.jobs.get_job(snap["id"])
                    if job and job["status"] in ("completed", "failed", "cancelled"):
                        break
                    time.sleep(0.05)
                self.assertEqual(job["status"], "completed")
            finally:
                srv.gpu_lock.release()
        finally:
            srv.shutdown_workers(timeout=2.0)
            srv.server_close()
            if prev_upd is None:
                os.environ.pop("NAIWA_DISABLE_UPDATE_CHECK", None)
            else:
                os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = prev_upd


if __name__ == "__main__":
    unittest.main()

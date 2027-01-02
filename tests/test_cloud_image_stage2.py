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

from app import cloud_http, cloud_image_profiles as cip
from app.backends import (
    CloudAPIError,
    CloudRefBackend,
    _extract_response_bytes,
    _mime_from_bytes,
    _parse_unknown_param_name,
    _prepare_cloud_reference_inputs,
    _safe_http_request,
    _terminate_subproc,
    _use_single_pose_char_ref,
)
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
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)
        self.out_png = _make_png(self.tmp_dir / "sample_out.png", (64, 64), (40, 180, 120)).read_bytes()
        self.mock = _Stage2ImageMockServer(self.out_png).start()
        self.addCleanup(self.mock.stop)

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

    def test_img02_img03_img08_img18_cs_img05_img13_refs_and_guards(self) -> None:
        # IMG-02: direct_style_embed puts style board at idx=0 (keep 16:9) & char sheet at idx=1 (crop front.png)
        char_dir = self.tmp_dir / "char_naifen"
        char_dir.mkdir()
        sheet = _make_png(char_dir / "sheet.png", (960, 540), (60, 200, 80))
        _make_png(char_dir / "front.png", (400, 400), (255, 180, 0))
        board = _make_png(self.tmp_dir / "board.png", (1280, 720), (220, 40, 220))
        t_direct = CompiledTask(
            target_char_ids=["naifen"],
            label="奶粉",
            reference_strategy="direct_style_embed",
            canvas_size=(896, 1184),
            canvas_color=(255, 255, 255),
            reference_images=[board, sheet],
            style_ref_is_board=True,
            instruction="test",
        )
        proc_d, tmp_d, dropped_d = _prepare_cloud_reference_inputs(t_direct, self.tmp_dir / "prep_d", drop_blank_canvas=True)
        try:
            self.assertFalse(dropped_d)
            with Image.open(proc_d[0]) as im0, Image.open(proc_d[1]) as im1:
                self.assertGreater(im0.width, im0.height * 1.5)  # board stayed wide 16:9
                self.assertEqual(im1.width, im1.height)  # naifen front.png square
                px1 = im1.convert("RGB").getpixel((im1.width // 2, im1.height // 2))
                self.assertGreater(px1[0], 200)
                self.assertGreater(px1[1], 140)
                self.assertLess(px1[2], 60)
        finally:
            for tp in tmp_d:
                tp.unlink(missing_ok=True)

        # IMG-03: _parse_unknown_param_name never matches bare "n" or strips core fields
        self.assertIsNone(_parse_unknown_param_name("This model is not supported on this endpoint."))
        self.assertEqual(_parse_unknown_param_name("Parameter background is not supported."), "background")
        self.assertEqual(_parse_unknown_param_name("Unknown parameter: 'output-format'"), "output-format")
        self.assertIsNone(_parse_unknown_param_name("Unknown parameter: 'prompt'"))
        self.assertIsNone(_parse_unknown_param_name("Unrecognized request argument: 'model'"))
        self.assertIsNone(_parse_unknown_param_name("Unrecognized field 'size'"))
        self.assertEqual(_parse_unknown_param_name("Unknown parameter: 'n'"), "n")

        # IMG-08: _effective_auth_mode matches cloud_http.resolve_default_auth_mode
        for proto in ("comfyui", "pollinations"):
            b = CloudRefBackend({"cloud_api_base": f"{self.mock.base}", "cloud_api_key": "sk-opt", "cloud_protocol": proto})
            self.assertEqual(b._effective_auth_mode(proto), cloud_http.resolve_default_auth_mode(proto, self.mock.base, "auto"))
            self.assertEqual(b._effective_auth_mode(proto), "none")

        # IMG-18: naigou 3:4 sticker uses single pose front crop
        t_ng = CompiledTask(
            target_char_ids=["naigou"],
            label="奶狗",
            reference_strategy="solid_white_canvas",
            canvas_size=(896, 1184),
            canvas_color=(255, 255, 255),
            reference_images=[sheet],
            instruction="",
        )
        self.assertTrue(_use_single_pose_char_ref(t_ng, "naigou"))

        # CS-IMG-05 & CS-IMG-13: white-on-transparent PNG stays PNG (not blank white JPEG), <15px padded, LRU cache hits
        alpha_im = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        for x in range(16, 48):
            for y in range(16, 48):
                alpha_im.putpixel((x, y), (255, 255, 255, 255))
        buf_a = io.BytesIO()
        alpha_im.save(buf_a, "PNG")
        alpha_bytes = buf_a.getvalue()
        cache = cip.RefImagePrepCache()
        res1 = cache.prepare(alpha_bytes, max_edge=1024, allow_alpha=True)
        res2 = cache.prepare(alpha_bytes, max_edge=1024, allow_alpha=True)
        self.assertTrue(res1.preserved_alpha)
        self.assertEqual(res1.mime, "image/png")
        self.assertEqual(cache.hits, 1)
        self.assertEqual(res1.data, res2.data)

        tiny_buf = io.BytesIO()
        Image.new("RGB", (10, 10), (20, 100, 200)).save(tiny_buf, "PNG")
        tiny_res = cache.prepare(tiny_buf.getvalue(), max_edge=1024)
        self.assertTrue(tiny_res.padded_min_edge)
        self.assertGreaterEqual(min(tiny_res.width, tiny_res.height), 15)

        # CS-IMG-05 fallback when allow_alpha=False on white-on-transparent graphic
        flat_safe = cache.prepare(alpha_bytes, max_edge=1024, allow_alpha=False)
        with Image.open(io.BytesIO(flat_safe.data)) as fim:
            ext = fim.convert("RGB").getextrema()
            self.assertTrue(any(lo < 250 for lo, _ in ext))

    def test_img05_strict_400_json_guard_and_img12_zero_ref_prompt(self) -> None:
        r1 = _make_png(self.tmp_dir / "r5.png")
        task = self._task([r1])
        calls: list[dict[str, Any]] = []

        def _fake_safe_send(method: str, url: str, **kw: Any) -> Any:
            calls.append({"method": method, "url": url, "headers": kw.get("headers") or {}, "has_json": "json" in kw})
            if len(calls) == 1:
                return type("R", (), {"status_code": 400, "headers": {"Content-Type": "application/json"}, "text": '{"error":{"message":"upstream returned invalid json"}}', "content": b'{"error":{"message":"upstream returned invalid json"}}'})()
            raise AssertionError("Must NOT resend JSON request on generic 400 containing 'json'!")

        b = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-j", "cloud_model": "gpt-image-1"})
        with patch.object(b, "_safe_send", side_effect=_fake_safe_send):
            with self.assertRaises(CloudAPIError):
                b.generate_image(task, self.tmp_dir / "o5.png")
        self.assertEqual(len(calls), 1)

        # IMG-12: pure T2I (dall-e-3) strips reference tags/phrases and warns user
        gen_bodies: list[dict[str, Any]] = []

        def _fake_gen_send(method: str, url: str, **kw: Any) -> Any:
            gen_bodies.append(kw.get("json") or {})
            raw_ok = json.dumps({"data": [{"b64_json": self.mock.out_b64}]}).encode("utf-8")
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "text": raw_ok.decode("utf-8"), "content": raw_ok})()

        b_dalle = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-d", "cloud_model": "dall-e-3"})
        with patch.object(b_dalle, "_safe_send", side_effect=_fake_gen_send):
            res = b_dalle.generate_image(task, self.tmp_dir / "dalle.png")
        self.assertNotIn("<image", gen_bodies[0]["prompt"])
        self.assertNotIn("参考图", gen_bodies[0]["prompt"])
        self.assertTrue(any("不支持附带参考图" in w for w in (res.warnings or [])))

    def test_cs_img01_img04_img06_img09_img11_img12_routing_and_contracts(self) -> None:
        r1 = _make_png(self.tmp_dir / "rr1.png")
        r2 = _make_png(self.tmp_dir / "rr2.png")
        r3 = _make_png(self.tmp_dir / "rr3.png")
        r4 = _make_png(self.tmp_dir / "rr4.png")
        r5 = _make_png(self.tmp_dir / "rr5.png")
        task = self._task([r1, r2, r3, r4])

        # IMG-01 integration
        self.assertEqual(cloud_http.resolve_cloud_image_protocol("https://api.siliconflow.cn/v1", "Kwai-Kolors/Kolors"), "openai_generations")
        self.assertEqual(cloud_http.resolve_cloud_image_protocol("https://ark.cn-beijing.volces.com/api/v3", "doubao-seedream-4-0"), "openai_generations")
        self.assertEqual(cloud_http.resolve_cloud_image_protocol("https://proxy.example.com/v1beta", "gemini-2.5-flash-image"), "gemini_native")

        # CS-IMG-12: normalize_image_size & validate_seedream_params
        self.assertEqual(cip.normalize_image_size("1536×1024"), "1536x1024")
        self.assertEqual(cip.normalize_image_size("1536*1024"), "1536x1024")
        self.assertEqual(cip.normalize_image_size("2k"), "2K")
        self.assertEqual(cip.validate_seedream_params("2048x2048"), [])
        self.assertTrue(cip.validate_seedream_params("512x512"))  # area too small
        self.assertTrue(cip.validate_seedream_params("2048x2048", image_resolution="2K"))  # mutually exclusive
        self.assertTrue(cip.validate_seedream_params("2048x2048", background="transparent", output_format="jpeg"))
        self.assertEqual(set(cip.strip_unsupported_seedream_keys({"prompt": "ok", "webSearch": True, "tools": []})), {"prompt"})

        # IMG-11: DashScope `*` precedes gpt-image check; full 8-ratio sizes for Ark Seedream 4.0
        self.assertIn("*", cip.map_image_size(896, 1184, "dashscope_image", "https://dashscope.aliyuncs.com/api/v1", "gpt-image-1"))
        self.assertEqual(cip.map_image_size(1536, 640, "openai_generations", "https://ark.cn-beijing.volces.com/api/v3", "doubao-seedream-4-0"), "3024x1296")
        self.assertEqual(cip.map_image_size(1536, 640, "openai_generations", "https://aihubmix.com/v1", "doubao-seedream-4-0"), "2K")

        # CS-IMG-01: SiliconFlow sends image/image2/image3 + batch_size (omits n)
        sf_bodies: list[dict[str, Any]] = []
        ok_json = json.dumps({"data": [{"b64_json": self.mock.out_b64}]}).encode("utf-8")

        def _cap_ok(method: str, url: str, **kw: Any) -> Any:
            sf_bodies.append({"url": url, "body": kw.get("json") or {}, "headers": kw.get("headers") or {}})
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "text": ok_json.decode("utf-8"), "content": ok_json})()

        b_sf = CloudRefBackend({"cloud_api_base": "https://api.siliconflow.cn/v1", "cloud_api_key": "sk-sf", "cloud_model": "Qwen/Qwen-Image-Edit-2509"})
        warns_sf: list[str] = []
        with patch.object(b_sf, "_safe_send", side_effect=_cap_ok):
            b_sf._run_openai_generations(
                "https://api.siliconflow.cn/v1", "sk-sf", task, "draw", "1024x1024", "turbo",
                [r1, r2, r3, r4], allow_loopback=False, cancel_event=None, warnings_out=warns_sf,
            )
        self.assertEqual(sf_bodies[-1]["body"]["batch_size"], 1)
        self.assertNotIn("n", sf_bodies[-1]["body"])
        self.assertIn("image", sf_bodies[-1]["body"])
        self.assertIn("image2", sf_bodies[-1]["body"])
        self.assertIn("image3", sf_bodies[-1]["body"])
        self.assertTrue(any("最多支持 3 张" in w for w in warns_sf))

        # CS-IMG-09: AiHubMix Doubao uses tier size + response_format=url + single-ref string
        b_ah = CloudRefBackend({"cloud_api_base": "https://aihubmix.com/v1", "cloud_api_key": "sk-ah", "cloud_model": "doubao-seedream-4-0"})
        with patch.object(b_ah, "_safe_send", side_effect=_cap_ok):
            b_ah._run_openai_generations(
                "https://aihubmix.com/v1", "sk-ah", task, "draw", "2K", "turbo",
                [r1], allow_loopback=False, cancel_event=None,
            )
        self.assertEqual(sf_bodies[-1]["body"]["size"], "2K")
        self.assertEqual(sf_bodies[-1]["body"]["response_format"], "url")
        self.assertIsInstance(sf_bodies[-1]["body"]["image"], str)

        # IMG-04 & CS-IMG-06: DashScope model-table routing & proxy subpath poll URL
        for m_sync in ("qwen-image-max", "z-image-turbo", "wan2.7-image", "wan2.6-image"):
            route = cip.resolve_dashscope_route(m_sync, has_refs=False)
            self.assertTrue(route.is_sync, m_sync)
            self.assertIn("multimodal-generation/generation", route.endpoint_suffix)
        for m_i2i in ("wanx2.1-imageedit", "wan2.5-i2i-preview"):
            route = cip.resolve_dashscope_route(m_i2i, has_refs=True)
            self.assertFalse(route.is_sync, m_i2i)
            self.assertIn("image2image/image-synthesis", route.endpoint_suffix)
        self.assertEqual(cip.resolve_dashscope_route("qwen-mt-image", has_refs=True).body_family, "mt_translate")
        poll_sub = CloudRefBackend._build_dashscope_poll_url(
            "https://relay.example.com/dashscope/api/v1/services/aigc/image2image/image-synthesis",
            "tid-99",
        )
        self.assertEqual(poll_sub, "https://relay.example.com/dashscope/api/v1/tasks/tid-99")

        # 4-char + style board on DashScope drops blank canvas so no ref is evicted by blank slot 0
        t_ds5 = self._task([r1, r2, r3, r4, r5])
        t_ds5 = CompiledTask(
            target_char_ids=["a", "b", "c", "d"],
            label="四人",
            reference_strategy="blank_canvas_first",
            canvas_size=(1344, 768),
            canvas_color=(255, 255, 255),
            reference_images=[r1, r2, r3, r4, r5],
            style_ref_is_board=True,
            instruction="在 <image1> 空白画布上画 <image2> <image3> <image4> <image5> 和 <image6>",
        )
        proc_ds, tmp_ds, dropped_ds = _prepare_cloud_reference_inputs(t_ds5, self.tmp_dir / "prep_ds", drop_blank_canvas=True)
        try:
            self.assertTrue(dropped_ds)
            self.assertEqual(len(proc_ds), 5)
        finally:
            for tp in tmp_ds:
                tp.unlink(missing_ok=True)

    def test_img07_img09_img10_cs_img04_cs_img07_cs_img11_protocols(self) -> None:
        r1 = _make_png(self.tmp_dir / "pr1.png")
        r2 = _make_png(self.tmp_dir / "pr2.png")
        task = self._task([r1, r2])
        ok_json = json.dumps({"data": [{"b64_json": self.mock.out_b64}]}).encode("utf-8")

        # IMG-07 & IMG-09: bfl_flux strips duplicate v1/ and sends input_image + input_image_2 + poll query key
        seen: list[dict[str, Any]] = []
        poll_params: list[Any] = []

        def _fake_bfl(method: str, url: str, **kw: Any) -> Any:
            seen.append({"url": url, "body": kw.get("json"), "params": kw.get("params")})
            raw = json.dumps({"id": "b1", "polling_url": f"{self.mock.base}/bfl/poll"}).encode("utf-8")
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "text": raw.decode(), "content": raw})()

        def _fake_poll(poll_url: str, headers: dict[str, str], **kw: Any) -> dict[str, Any]:
            poll_params.append(kw.get("params"))
            return {"bytes": ok_json, "ctype": "application/json", "payload": {"data": []}, "headers": {}, "traces": {}}

        b_bfl = CloudRefBackend({
            "cloud_api_base": f"{self.mock.base}/v1",
            "cloud_api_key": "k-bfl",
            "cloud_model": "v1/flux-kontext-pro",
            "cloud_protocol": "bfl_flux",
            "cloud_auth_mode": "query_key",
        })
        with patch.object(b_bfl, "_safe_send", side_effect=_fake_bfl), patch.object(b_bfl, "_poll_async_image", side_effect=_fake_poll):
            b_bfl._run_bfl_or_fal("bfl_flux", f"{self.mock.base}/v1", "k-bfl", task, "draw", [r1, r2], allow_loopback=True, cancel_event=None, progress_cb=None)
        self.assertTrue(seen[-1]["url"].endswith("/v1/flux-kontext-pro"))
        self.assertNotIn("/v1/v1/", seen[-1]["url"])
        self.assertIn("input_image", seen[-1]["body"])
        self.assertIn("input_image_2", seen[-1]["body"])
        self.assertEqual(poll_params[-1], {"key": "k-bfl"})

        # IMG-07: fal_queue multi-ref sends ONLY image_urls and fails clearly if response_url missing
        def _fake_fal(method: str, url: str, **kw: Any) -> Any:
            seen.append({"url": url, "body": kw.get("json"), "params": kw.get("params")})
            raw = json.dumps({"status_url": f"{self.mock.base}/fal/status"}).encode("utf-8")
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "text": raw.decode(), "content": raw})()

        b_fal = CloudRefBackend({"cloud_api_base": self.mock.base, "cloud_api_key": "k-fal", "cloud_model": "fal-ai/flux/edit", "cloud_protocol": "fal_queue"})
        with patch.object(b_fal, "_safe_send", side_effect=_fake_fal), patch.object(b_fal, "_poll_async_image", side_effect=_fake_poll):
            with self.assertRaises(CloudAPIError) as ctx_fal:
                b_fal._run_bfl_or_fal("fal_queue", self.mock.base, "k-fal", task, "draw", [r1, r2], allow_loopback=True, cancel_event=None, progress_cb=None)
        self.assertIn("response_url", str(ctx_fal.exception))
        self.assertIn("image_urls", seen[-1]["body"])
        self.assertNotIn("image_url", seen[-1]["body"])

        # IMG-07: pollinations respects exact_url, strips /prompt & preserves query params
        pol_urls: list[str] = []

        def _fake_pol_req(method: str, url: str, **kw: Any) -> Any:
            pol_urls.append(url)
            resp = type("R", (), {"status_code": 200, "headers": {"Content-Type": "image/png"}, "content": self.out_png, "text": ""})()
            return type("Res", (), {"response": resp})()

        b_pol = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/prompt?foo=1", "cloud_protocol": "pollinations"})
        with patch("app.backends.cloud_http.request_with_policy", side_effect=_fake_pol_req):
            b_pol._run_pollinations(f"{self.mock.base}/prompt?foo=1", "", task, "cute frog", 42, allow_loopback=True, cancel_event=None, exact_url=False)
            b_pol._run_pollinations(f"{self.mock.base}/custom-fixed", "", task, "cute frog", 42, allow_loopback=True, cancel_event=None, exact_url=True)
        self.assertNotIn("/prompt/prompt/", pol_urls[0])
        self.assertIn("foo=1", pol_urls[0])
        self.assertNotIn("?foo=1/prompt", pol_urls[0])
        self.assertTrue(pol_urls[1].endswith("/custom-fixed"))

        # CS-IMG-07 & IMG-07 & CS-IMG-11: ComfyUI node_errors, client prompt_id, query-base URL, UI->API workflow & version-gated cancel
        self.assertEqual(
            cip.build_comfyui_url("http://127.0.0.1:8188?token=abc", "/view", {"filename": "c.png", "key": "k1"}),
            "http://127.0.0.1:8188/view?token=abc&filename=c.png&key=k1",
        )
        formatted = cip.format_comfyui_prompt_error({
            "error": {"message": "Prompt outputs failed validation"},
            "node_errors": {"5": {"class_type": "KSampler", "errors": [{"message": "Invalid steps", "details": "expected int"}]}},
        })
        self.assertIn("节点 5（KSampler）", formatted)
        self.assertIn("Invalid steps", formatted)

        ui_wf = {
            "nodes": [
                {"id": 1, "type": "LoadImage", "mode": 0, "inputs": [], "widgets_values": ["old.png"]},
                {"id": 2, "type": "CLIPTextEncode", "mode": 0, "inputs": [{"name": "text", "widget": {"name": "text"}, "link": None}], "widgets_values": ["old prompt"]},
                {"id": 3, "type": "KSampler", "mode": 0, "inputs": [{"name": "positive", "link": 10}], "widgets_values": {"seed": 1}},
            ],
            "links": [[10, 2, 0, 3, 0, "CONDITIONING"]],
        }
        api_wf = cip.convert_comfyui_ui_to_api(ui_wf)
        patched_wf, bound = cip.inject_comfyui_prompt_and_refs(api_wf, "new prompt", ["uploaded.png"], seed=77)
        self.assertEqual(bound, 1)
        self.assertEqual(patched_wf["1"]["inputs"]["image"], "uploaded.png")
        self.assertEqual(patched_wf["2"]["inputs"]["text"], "new prompt")
        self.assertEqual(patched_wf["3"]["inputs"]["seed"], 77)

        # Cancel version gate: < 0.3.57 only calls /queue delete, >= 0.3.57 also calls /interrupt
        cancel_calls: list[str] = []

        def _make_ver_mock(ver: str):
            def _req(method: str, url: str, **kw: Any) -> Any:
                cancel_calls.append(f"{method} {urllib.parse.urlsplit(url).path}")
                raw = json.dumps({"system": {"comfyui_version": ver}}).encode("utf-8")
                return type("Res", (), {"response": type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": raw, "text": raw.decode(), "_naiwa_decoded": True})()})()
            return _req

        b_cfy = CloudRefBackend({"cloud_api_base": self.mock.base, "cloud_protocol": "comfyui"})
        with patch.object(b_cfy, "_safe_send", side_effect=lambda m, u, **kw: (cancel_calls.append(f"{m} {urllib.parse.urlsplit(u).path}"), type("R", (), {"status_code": 200})())[1]), \
             patch("app.backends.cloud_http.request_with_policy", side_effect=_make_ver_mock("0.3.50")):
            b_cfy.cancel_remote_task("comfyui", "pid-old", base=self.mock.base, allow_loopback=True)
        self.assertIn("POST /queue", cancel_calls)
        self.assertNotIn("POST /interrupt", cancel_calls)

        cancel_calls.clear()
        with patch.object(b_cfy, "_safe_send", side_effect=lambda m, u, **kw: (cancel_calls.append(f"{m} {urllib.parse.urlsplit(u).path}"), type("R", (), {"status_code": 200})())[1]), \
             patch("app.backends.cloud_http.request_with_policy", side_effect=_make_ver_mock("0.3.57")):
            b_cfy.cancel_remote_task("comfyui", "pid-new", base=self.mock.base, allow_loopback=True)
        self.assertIn("POST /queue", cancel_calls)
        self.assertIn("POST /interrupt", cancel_calls)

        # IMG-10 & CS-IMG-04: gemini_native strips google/, surfaces NO_IMAGE, and blocks >20 MB payload
        gem_seen: list[str] = []

        def _fake_gem(method: str, url: str, **kw: Any) -> Any:
            gem_seen.append(url)
            raw = json.dumps({"candidates": [{"finishReason": "NO_IMAGE", "content": {"parts": []}}]}).encode("utf-8")
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "text": raw.decode(), "content": raw})()

        b_gem = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "k-g", "cloud_model": "google/gemini-2.5-flash-image", "cloud_protocol": "gemini_native"})
        with patch.object(b_gem, "_safe_send", side_effect=_fake_gem):
            with self.assertRaises(CloudAPIError) as ctx_g:
                b_gem._run_gemini_native(f"{self.mock.base}/v1", "k-g", task, "draw", [r1], allow_loopback=True, cancel_event=None)
        self.assertIn("gemini-2.5-flash-image:generateContent", gem_seen[0])
        self.assertNotIn("google%2F", gem_seen[0])
        self.assertNotIn("/v1/v1beta", gem_seen[0])
        self.assertIn("NO_IMAGE", str(ctx_g.exception))

        with patch.object(b_gem, "_safe_send") as m_never_sent:
            with self.assertRaises(CloudAPIError) as ctx_20m:
                b_gem._run_gemini_native(f"{self.mock.base}/v1", "k-g", task, "A" * 20_500_000, [r1], allow_loopback=True, cancel_event=None)
        self.assertEqual(ctx_20m.exception.category, "payload")
        m_never_sent.assert_not_called()

    def test_prov03_img06_img13_img14_img16_img17_prov09_prov10_prov12_net_edge(self) -> None:
        r1 = _make_png(self.tmp_dir / "p1.png")
        task = self._task([r1])
        ok_json = json.dumps({"data": [{"b64_json": self.mock.out_b64}]}).encode("utf-8")

        # CS-PROV-03: 429 insufficient_quota -> billing, ZERO retry (1 hit)
        hits_q = 0

        def _fake_429_quota(method: str, url: str, **kw: Any) -> Any:
            nonlocal hits_q
            hits_q += 1
            raw = b'{"error":{"code":"insufficient_quota","message":"You exceeded your current quota"}}'
            return type("R", (), {"status_code": 429, "headers": {"Content-Type": "application/json"}, "text": raw.decode(), "content": raw})()

        b_q = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-quota-1", "cloud_model": "gpt-image-1"}, data_dir=self.tmp_dir / "aud_q")
        with patch.object(b_q, "_safe_send", side_effect=_fake_429_quota):
            with self.assertRaises(CloudAPIError) as ctx_q:
                b_q.generate_image(task, self.tmp_dir / "q.png")
        self.assertEqual(ctx_q.exception.category, "billing")
        self.assertEqual(hits_q, 1)

        # CS-PROV-03: HTTP 200 inner billing error fails over to same-domain backup_base
        failover_urls: list[str] = []

        def _fake_200_bill_then_ok(method: str, url: str, **kw: Any) -> Any:
            failover_urls.append(url)
            if len(failover_urls) == 1:
                raw = json.dumps({"error": {"code": "insufficient_quota", "message": "余额不足，请充值"}}).encode("utf-8")
                return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "text": raw.decode(), "content": raw})()
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "text": ok_json.decode(), "content": ok_json})()

        b_fb = CloudRefBackend({
            "cloud_api_base": f"{self.mock.base}/v1",
            "cloud_backup_base": f"{self.mock.base}/bk/v1",
            "cloud_api_key": "sk-fb-1234",
            "cloud_model": "gpt-image-1",
        }, data_dir=self.tmp_dir / "aud_fb")
        with patch.object(b_fb, "_safe_send", side_effect=_fake_200_bill_then_ok):
            b_fb.generate_image(task, self.tmp_dir / "fb.png")
        self.assertEqual(len(failover_urls), 2)
        self.assertIn("/bk/v1/", failover_urls[1])

        # IMG-16: Unrelated backup domain does NOT receive primary API key without cloud_backup_api_key
        b_xdom = CloudRefBackend({
            "cloud_api_base": f"{self.mock.base}/v1",
            "cloud_backup_base": "https://other-vendor.example/v1",
            "cloud_api_key": "sk-primary-secret",
            "cloud_model": "gpt-image-1",
        })
        seen_xdom: list[str] = []

        def _fake_xdom(method: str, url: str, **kw: Any) -> Any:
            seen_xdom.append(url)
            raw = b'{"error":{"message":"rate limit"}}'
            return type("R", (), {"status_code": 403, "headers": {"Content-Type": "application/json"}, "text": raw.decode(), "content": raw})()

        with patch.object(b_xdom, "_safe_send", side_effect=_fake_xdom):
            with self.assertRaises(CloudAPIError):
                b_xdom.generate_image(task, self.tmp_dir / "xdom.png")
        self.assertEqual(len(seen_xdom), 1)

        # IMG-13: HTTP 200 inner rate_limit retries on single key
        rl_hits = 0

        def _fake_200_rl(method: str, url: str, **kw: Any) -> Any:
            nonlocal rl_hits
            rl_hits += 1
            if rl_hits == 1:
                raw = json.dumps({"error": {"message": "rate limit exceeded"}}).encode("utf-8")
                return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "text": raw.decode(), "content": raw})()
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "text": ok_json.decode(), "content": ok_json})()

        b_rl = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-rl-ok", "cloud_model": "gpt-image-1"})
        with patch.object(b_rl, "_safe_send", side_effect=_fake_200_rl), patch("app.backends.time.sleep"):
            b_rl.generate_image(task, self.tmp_dir / "rl.png")
        self.assertEqual(rl_hits, 2)

        # IMG-14: binary PNG with finish-reason: SAFETY blocked
        b_saf = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-saf", "cloud_model": "gpt-image-1"})
        with patch.object(b_saf, "_safe_send", return_value=type("R", (), {"status_code": 200, "headers": {"Content-Type": "image/png", "finish-reason": "SAFETY"}, "content": self.out_png, "text": ""})()):
            with self.assertRaises(CloudAPIError) as ctx_s:
                b_saf.generate_image(task, self.tmp_dir / "saf.png")
        self.assertEqual(ctx_s.exception.category, "safety")

        # IMG-17: RuntimeError decode failure writes terminal "failed" audit record (never stuck at pending)
        aud_dir = self.tmp_dir / "aud_17"
        b_17 = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-17-tail", "cloud_model": "gpt-image-1"}, data_dir=aud_dir)
        corrupt_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nCORRUPT").decode("ascii")
        bad_json = json.dumps({"data": [{"b64_json": corrupt_b64}]}).encode("utf-8")
        with patch.object(b_17, "_safe_send", return_value=type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": bad_json, "text": bad_json.decode()})()):
            with self.assertRaises(CloudAPIError):
                b_17.generate_image(task, self.tmp_dir / "bad17.png")
        aud_lines = [json.loads(line) for line in (aud_dir / "logs" / "cloud_audit.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(aud_lines[-1].get("status"), "failed")
        # CS-PROV-09: key_receipt masked, raw key absent
        self.assertEqual(aud_lines[-1]["key_receipt"]["masked"], "****tail")
        self.assertNotIn("sk-17-tail", (aud_dir / "logs" / "cloud_audit.jsonl").read_text(encoding="utf-8"))

        # CS-PROV-12: adaptive recompression retries on HTTP 413 up to 2 rounds
        p413_hits = 0

        def _fake_413_then_ok(method: str, url: str, **kw: Any) -> Any:
            nonlocal p413_hits
            p413_hits += 1
            if p413_hits <= 2:
                return type("R", (), {"status_code": 413, "headers": {"Content-Type": "application/json"}, "text": '{"error":{"message":"Payload Too Large"}}', "content": b'{"error":{"message":"Payload Too Large"}}'})()
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "text": ok_json.decode(), "content": ok_json})()

        b_413 = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-413", "cloud_model": "gpt-image-1"})
        with patch.object(b_413, "_safe_send", side_effect=_fake_413_then_ok):
            res_413 = b_413.generate_image(task, self.tmp_dir / "ok413.png")
        self.assertEqual(p413_hits, 3)
        self.assertTrue(any("413" in w for w in (res_413.warnings or [])))

        # CS-PROV-09: KeyPoolState rotates & cools down failing key
        kp = cip.KeyPoolState()
        sc = kp.scope_hash("openai_edits", "https://api.example.com/v1")
        kp.mark_failure(sc, "k1", "billing")
        self.assertEqual(kp.ordered_candidates(sc, ["k1", "k2"])[0], (1, "k2"))
        kp.mark_success(sc, 1, "k2")
        self.assertEqual(kp.ordered_candidates(sc, ["k1", "k2"])[0], (1, "k2"))

        # CS-PROV-10: custom header & body safety
        hdrs_c, w_h = cip.sanitize_custom_headers({"X-Trace": "ok", "Bad\rHeader": "1", "中文头": "v", "Host": "evil.com", "X-Custom-API-Key": "leak"})
        self.assertEqual(hdrs_c, {"X-Trace": "ok"})
        self.assertGreaterEqual(len(w_h), 3)
        merged_b, w_b = cip.merge_custom_body({"model": "real", "prompt": "hi"}, {"model": "evil", "prompt": "hack", "extra_opt": 123})
        self.assertEqual(merged_b["model"], "real")
        self.assertEqual(merged_b["prompt"], "hi")
        self.assertEqual(merged_b["extra_opt"], 123)
        self.assertGreaterEqual(len(w_b), 2)

        # CS-IMG-08: default sync timeout >= 300s
        self.assertGreaterEqual(cip.IMAGE_WIRE_PROFILES["openai_edits"].default_read_timeout, 300.0)
        self.assertTrue(callable(getattr(b_413, "cancel_remote_task", None)))

        # CS-NET-01: _extract_response_bytes MUST propagate compression-bomb RuntimeError
        import zstandard as zstd
        bomb_zstd = zstd.ZstdCompressor().compress(b"A" * (40 * 1024 * 1024))
        fake_bomb = type("R", (), {"headers": {"Content-Encoding": "zstd"}, "content": bomb_zstd, "raw": None, "_naiwa_decoded": False})()
        with self.assertRaises(RuntimeError):
            _extract_response_bytes(fake_bomb)

        # CS-NET-05: _safe_http_request rejects loopback when allow_loopback=False & metadata IP even under proxy mode
        with self.assertRaises(RuntimeError):
            _safe_http_request("GET", f"{self.mock.base}/v1/models", pinned_ip="127.0.0.1", allow_loopback=False)
        with patch("app.backends._should_use_proxy", return_value=True):
            with self.assertRaises(RuntimeError):
                _safe_http_request("GET", "https://api.example.com/v1/models", pinned_ip="169.254.169.254")
            with self.assertRaises(RuntimeError):
                _safe_http_request("GET", "https://api.example.com/v1/models", pinned_ip="127.0.0.1")

        # CS-NET-03: _terminate_subproc delegates to app.process_registry.terminate_process_tree
        with patch("app.backends.terminate_process_tree") as m_tree:
            fake_proc = object()
            _terminate_subproc(fake_proc)  # type: ignore[arg-type]
            m_tree.assert_called_once_with(fake_proc)

        # IMG-06: cross-protocol backup failover (openai_edits -> dashscope_image) re-prepares refs & prompt cleanly
        xp_calls: list[dict[str, Any]] = []

        def _fake_cross_proto(method: str, url: str, **kw: Any) -> Any:
            xp_calls.append({"url": url, "json": kw.get("json"), "data": kw.get("data")})
            if len(xp_calls) == 1:
                raw = b'{"error":{"message":"unavailable"}}'
                return type("R", (), {"status_code": 404, "headers": {"Content-Type": "application/json"}, "content": raw, "text": raw.decode()})()
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": ok_json, "text": ok_json.decode()})()

        b_xp = CloudRefBackend({
            "cloud_api_base": f"{self.mock.base}/v1",
            "cloud_backup_base": f"{self.mock.base}/api/v1/services/aigc/multimodal-generation/generation",
            "cloud_api_key": "sk-xp",
            "cloud_model": "qwen-image-max",
            "cloud_protocol": "auto",
        })
        with patch.object(b_xp, "_resolve_protocol", side_effect=["openai_edits", "openai_edits", "dashscope_image"]), \
             patch.object(b_xp, "_safe_send", side_effect=_fake_cross_proto):
            b_xp.generate_image(task, self.tmp_dir / "xp.png")
        self.assertEqual(len(xp_calls), 2)
        self.assertIn("messages", xp_calls[1]["json"]["input"])
        ds_text = xp_calls[1]["json"]["input"]["messages"][0]["content"][-1]["text"]
        self.assertNotIn("<image", ds_text)

        # IMG-18: echo-only response gives clear Chinese explanation (not "数据为空")
        b_echo = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-echo", "cloud_model": "gpt-image-1"})
        echo_b64 = base64.b64encode(r1.read_bytes()).decode("ascii")
        echo_resp = json.dumps({"data": [{"b64_json": echo_b64}]}).encode("utf-8")
        with patch.object(b_echo, "_safe_send", return_value=type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": echo_resp, "text": echo_resp.decode()})()), \
             patch("app.backends.cloud_parsers.extract_media_candidates", return_value={"items": [{"bytes": r1.read_bytes()}], "warnings": []}), \
             patch("app.backends.cloud_parsers.InputFingerprintBlacklist.is_blocked_bytes", return_value=True):
            with self.assertRaises(CloudAPIError) as ctx_echo:
                b_echo.generate_image(task, self.tmp_dir / "echo.png")
        self.assertIn("仅回显了输入参考图", str(ctx_echo.exception))

        # CS-EDGE-06: GBK / UTF-16 error messages decoded cleanly without mojibake or null bytes
        gbk_raw = '{"error":{"message":"余额不足，请充值"}}'.encode("gbk")
        gbk_resp = type("R", (), {"status_code": 402, "headers": {"Content-Type": "application/json; charset=gbk"}, "content": gbk_raw, "text": "", "_naiwa_decoded": True})()
        with self.assertRaises(CloudAPIError) as ctx_gbk:
            b_413._check_and_unwrap_response(gbk_resp, protocol="openai_edits")
        self.assertIn("余额不足", str(ctx_gbk.exception))

        u16_raw = '{"error":{"message":"UTF16 鉴权失败"}}'.encode("utf-16")
        u16_resp = type("R", (), {"status_code": 401, "headers": {"Content-Type": "application/json; charset=utf-16"}, "content": u16_raw, "text": "", "_naiwa_decoded": True})()
        with self.assertRaises(CloudAPIError) as ctx_u16:
            b_413._check_and_unwrap_response(u16_resp, protocol="openai_edits")
        self.assertIn("鉴权失败", str(ctx_u16.exception))
        self.assertNotIn("\x00", str(ctx_u16.exception))

        # PARSE-16: empty items surfaces extracted["warnings"]
        with patch.object(b_413, "_safe_send", return_value=type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": b"{}", "text": "{}"})()), \
             patch("app.backends.cloud_parsers.extract_media_candidates", return_value={"items": [], "warnings": ["压缩包已损坏"]}):
            with self.assertRaises(CloudAPIError) as ctx_p16:
                b_413.generate_image(task, self.tmp_dir / "p16.png")
        self.assertIn("压缩包已损坏", str(ctx_p16.exception))

        # IMG-18: echo-only result & exact_url immutability
        b_imm = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_backup_base": f"{self.mock.base}/bk/v1#", "cloud_api_key": "sk-imm", "cloud_model": "gpt-image-1"})
        orig_exact = b_imm.exact_url
        with patch.object(b_imm, "_safe_send", return_value=type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": ok_json, "text": ok_json.decode()})()):
            b_imm.generate_image(task, self.tmp_dir / "imm.png")
        self.assertEqual(b_imm.exact_url, orig_exact)

    def test_audit_fixes_p0_p1_p2_p3(self) -> None:
        from app.backends import _same_credential_domain, same_credential_domain

        # P0-2: same_credential_domain blocks scheme downgrade, port mismatch, hosting & multi-label public suffixes
        self.assertIs(_same_credential_domain, same_credential_domain)
        self.assertFalse(same_credential_domain("https://api.example.com/v1", "http://api.example.com/v1"))
        self.assertFalse(same_credential_domain("http://api.example.com/v1", "https://api.example.com/v1"))
        self.assertFalse(same_credential_domain("https://api.example.com:8443/v1", "https://api.example.com/v1"))
        for bad_a, bad_b in (
            ("https://a.workers.dev/v1", "https://b.workers.dev/v1"),
            ("https://a.pages.dev/v1", "https://b.pages.dev/v1"),
            ("https://a.vercel.app/v1", "https://b.vercel.app/v1"),
            ("https://a.netlify.app/v1", "https://b.netlify.app/v1"),
            ("https://a.github.io/v1", "https://b.github.io/v1"),
            ("https://a.aliyuncs.com/v1", "https://b.aliyuncs.com/v1"),
            ("https://a.amazonaws.com/v1", "https://b.amazonaws.com/v1"),
            ("https://a.azurewebsites.net/v1", "https://b.azurewebsites.net/v1"),
            ("https://a.cloudfront.net/v1", "https://b.cloudfront.net/v1"),
            ("https://a.co.uk/v1", "https://b.co.uk/v1"),
            ("https://a.org.uk/v1", "https://b.org.uk/v1"),
            ("https://a.co.kr/v1", "https://b.co.kr/v1"),
            ("https://a.com.cn/v1", "https://b.com.cn/v1"),
            ("https://a.net.cn/v1", "https://b.net.cn/v1"),
            ("https://a.org.cn/v1", "https://b.org.cn/v1"),
            ("https://a.gov.cn/v1", "https://b.gov.cn/v1"),
            ("https://a.edu.cn/v1", "https://b.edu.cn/v1"),
            ("https://a.co.jp/v1", "https://b.co.jp/v1"),
            ("https://a.com.au/v1", "https://b.com.au/v1"),
        ):
            self.assertFalse(same_credential_domain(bad_a, bad_b), f"Must isolate {bad_a} vs {bad_b}")
        self.assertTrue(same_credential_domain("https://relay.example.com/a/v1", "https://relay.example.com/b/v1"))
        self.assertTrue(same_credential_domain("https://a.example.com/v1", "https://b.example.com/v1"))
        self.assertTrue(same_credential_domain("https://a.foo.co.uk/v1", "https://b.foo.co.uk/v1"))
        self.assertTrue(same_credential_domain("https://api.example.com:443/v1", "https://api.example.com/v1"))

        # P1-4: custom relay + seedream ref support unified across wire profile, supports_refs & _run_openai_generations
        relay_base = "https://my-relay.example.com/v1"
        sd_model = "doubao-seedream-3-0-t2i"
        self.assertEqual(cip.resolve_image_wire_profile("openai_generations", relay_base, sd_model).protocol_id, "openai_generations")
        self.assertTrue(cip.resolve_image_wire_profile("openai_generations", relay_base, sd_model).supports_refs_default)
        self.assertTrue(cip.resolve_image_request_supports_refs("openai_generations", relay_base, sd_model, has_refs=True))
        r1 = _make_png(self.tmp_dir / "audit_r1.png", size=(1200, 1200), noise=True)
        task = self._task([r1])
        task.canvas_size = (768, 1344)
        ok_b64 = base64.b64encode(_make_png(self.tmp_dir / "audit_ok.png", size=(64, 64)).read_bytes()).decode("ascii")
        ok_json = json.dumps({"data": [{"b64_json": ok_b64}]}).encode("utf-8")

        b_sd = CloudRefBackend({
            "cloud_api_base": f"{self.mock.base}/v1",
            "cloud_api_key": "sk-sd",
            "cloud_model": sd_model,
            "cloud_protocol": "openai_generations",
        })
        sd_captured: dict[str, Any] = {}

        def _cap_sd(method: str, url: str, **kw: Any) -> Any:
            sd_captured.update(kw.get("json") or {})
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": ok_json, "text": ok_json.decode()})()

        with patch.object(b_sd, "_safe_send", side_effect=_cap_sd):
            res_sd = b_sd.generate_image(task, self.tmp_dir / "sd_out.png")
        self.assertIn("image", sd_captured)
        self.assertFalse(any("不支持附带参考图" in w for w in (res_sd.warnings or [])))

        # P1-5: DashScope wan2.6-image custom_body bool parsing, ratio-preserving 1K/2K/4K & zero top-level leak
        b_wan = CloudRefBackend({
            "cloud_api_base": f"{self.mock.base}/api/v1",
            "cloud_api_key": "sk-wan",
            "cloud_model": "wan2.6-image",
            "cloud_protocol": "dashscope_image",
            "cloud_custom_body": {
                "enable_interleave": "false",
                "image_resolution": "4K",
                "source_lang": "en",
                "target_lang": "zh",
            },
        })
        wan_body: dict[str, Any] = {}
        wan_warns: list[str] = []

        def _cap_wan(method: str, url: str, **kw: Any) -> Any:
            wan_body.update(kw.get("json") or {})
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": ok_json, "text": ok_json.decode()})()

        with patch.object(b_wan, "_safe_send", side_effect=_cap_wan):
            b_wan._run_dashscope_image(
                f"{self.mock.base}/api/v1", "sk-wan", task, "draw", "768*1344", [r1],
                allow_loopback=True, cancel_event=None, progress_cb=None, warnings_out=wan_warns,
            )
        self.assertIs(wan_body["parameters"]["enable_interleave"], False)
        pw_s, ph_s = wan_body["parameters"]["size"].split("*")
        self.assertLess(int(pw_s), int(ph_s), f"Expected portrait size for 768x1344, got {wan_body['parameters']['size']}")
        for leaked_k in ("enable_interleave", "image_resolution", "imageResolution", "source_lang", "target_lang"):
            self.assertNotIn(leaked_k, wan_body)
        # Invalid bool string ignored with warning
        b_wan_bad = CloudRefBackend({
            "cloud_api_base": f"{self.mock.base}/api/v1",
            "cloud_api_key": "sk-wan",
            "cloud_model": "wan2.6-image",
            "cloud_protocol": "dashscope_image",
            "cloud_custom_body": {"enable_interleave": "maybe", "image_resolution": "1K"},
        })
        bad_warns: list[str] = []
        wan_body.clear()
        with patch.object(b_wan_bad, "_safe_send", side_effect=_cap_wan):
            b_wan_bad._run_dashscope_image(
                f"{self.mock.base}/api/v1", "sk-wan", task, "draw", "768*1344", [r1],
                allow_loopback=True, cancel_event=None, progress_cb=None, warnings_out=bad_warns,
            )
        self.assertNotIn("enable_interleave", wan_body["parameters"])
        self.assertTrue(any("enable_interleave" in w for w in bad_warns))
        self.assertEqual(wan_body["parameters"]["size"], "592*1024")

        # P1-6: ComfyUI UI->API conversion handles missing object_info AND linked seed + randomize placeholder
        ksampler_ui = {
            "nodes": [
                {
                    "id": 3,
                    "type": "KSampler",
                    "mode": 0,
                    "inputs": [
                        {"name": "model", "link": 1},
                        {"name": "positive", "link": 2},
                        {"name": "negative", "link": 3},
                        {"name": "latent_image", "link": 4},
                        {"name": "seed", "widget": {"name": "seed"}, "link": None},
                        {"name": "steps", "widget": {"name": "steps"}, "link": None},
                        {"name": "cfg", "widget": {"name": "cfg"}, "link": None},
                        {"name": "sampler_name", "widget": {"name": "sampler_name"}, "link": None},
                        {"name": "scheduler", "widget": {"name": "scheduler"}, "link": None},
                        {"name": "denoise", "widget": {"name": "denoise"}, "link": None},
                    ],
                    "widgets_values": [12345, "randomize", 20, 7.0, "euler", "normal", 1.0],
                },
                {"id": 9, "type": "Dummy", "mode": 0, "inputs": [], "widgets_values": []},
            ],
            "links": [[1, 9, 0, 3, 0, "MODEL"], [2, 9, 0, 3, 1, "CONDITIONING"], [3, 9, 0, 3, 2, "CONDITIONING"], [4, 9, 0, 3, 3, "LATENT"]],
        }
        api_no_oi = cip.convert_comfyui_ui_to_api(ksampler_ui, object_info=None, seed=99)
        self.assertEqual(api_no_oi["3"]["inputs"]["seed"], 99)
        self.assertEqual(api_no_oi["3"]["inputs"]["steps"], 20)
        self.assertEqual(api_no_oi["3"]["inputs"]["cfg"], 7.0)
        self.assertEqual(api_no_oi["3"]["inputs"]["sampler_name"], "euler")

        ksampler_linked_seed = json.loads(json.dumps(ksampler_ui))
        ksampler_linked_seed["nodes"][0]["inputs"][4]["link"] = 5
        ksampler_linked_seed["links"].append([5, 9, 0, 3, 4, "INT"])
        oi_ks = {
            "KSampler": {
                "input_order": {
                    "required": ["model", "positive", "negative", "latent_image", "seed", "steps", "cfg", "sampler_name", "scheduler", "denoise"]
                }
            }
        }
        api_linked = cip.convert_comfyui_ui_to_api(ksampler_linked_seed, object_info=oi_ks, seed=99)
        self.assertEqual(api_linked["3"]["inputs"]["seed"], ["9", 0])
        self.assertEqual(api_linked["3"]["inputs"]["steps"], 20)
        self.assertEqual(api_linked["3"]["inputs"]["cfg"], 7.0)
        self.assertEqual(api_linked["3"]["inputs"]["sampler_name"], "euler")

        # P2: _run_comfyui fetches /object_info/KSampler for UI workflows, aborts on /upload/image 500,
        # forwards ?key= on exact_url=True POST /prompt, and cancel_remote_task() sends a single active key
        b_cfy = CloudRefBackend({
            "cloud_api_base": f"{self.mock.base}/prompt",
            "cloud_exact_url": True,
            "cloud_auth_mode": "query_key",
            "cloud_api_key": "ck1,ck2",
            "cloud_model": "my-ckpt.safetensors",
            "cloud_protocol": "comfyui",
            "comfyui_workflow": {
                "nodes": [
                    {"id": 1, "type": "LoadImage", "mode": 0, "inputs": [], "widgets_values": ["OLD_PLACEHOLDER.png"]},
                    *ksampler_ui["nodes"],
                ],
                "links": ksampler_ui["links"],
            },
        })
        oi_fetched: list[str] = []

        def _fake_oi_get(method: str, url: str, **kw: Any) -> Any:
            oi_fetched.append(urllib.parse.urlsplit(url).path)
            raw = json.dumps(oi_ks).encode("utf-8") if url.endswith("KSampler") or "/KSampler?" in url else b"{}"
            return type("Res", (), {"response": type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": raw, "text": raw.decode(), "_naiwa_decoded": True})()})()

        def _fail_upload_500(method: str, url: str, **kw: Any) -> Any:
            if "/upload/image" in url:
                return type("R", (), {"status_code": 500, "headers": {"Content-Type": "text/plain"}, "content": b"disk full", "text": "disk full"})()
            raise AssertionError("Must NOT POST /prompt after /upload/image returned HTTP 500!")

        with patch("app.backends.cloud_http.request_with_policy", side_effect=_fake_oi_get), \
             patch.object(b_cfy, "_safe_send", side_effect=_fail_upload_500):
            with self.assertRaises(CloudAPIError) as up_ctx:
                b_cfy._run_comfyui(
                    f"{self.mock.base}/prompt", "ck1", task, "draw", 7,
                    allow_loopback=True, cancel_event=None, progress_cb=None, img_paths=[r1], exact_url=True,
                )
        self.assertEqual(up_ctx.exception.status_code, 500)
        self.assertIn("/object_info/KSampler", oi_fetched)

        b_cfy_noimg = CloudRefBackend({
            "cloud_api_base": f"{self.mock.base}/prompt",
            "cloud_exact_url": True,
            "cloud_auth_mode": "query_key",
            "cloud_api_key": "ck1,ck2",
            "cloud_model": "my-ckpt.safetensors",
            "cloud_protocol": "comfyui",
        })
        seen_prompt_params: list[Any] = []

        def _cap_prompt(method: str, url: str, **kw: Any) -> Any:
            seen_prompt_params.append((url, kw.get("params"), kw.get("headers")))
            raw = b"{}"
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": raw, "text": "{}"})()

        with patch.object(b_cfy_noimg, "_safe_send", side_effect=_cap_prompt):
            b_cfy_noimg._run_comfyui(
                f"{self.mock.base}/prompt", "ck1", task, "draw", 7,
                allow_loopback=True, cancel_event=None, progress_cb=None, img_paths=[], exact_url=True,
            )
        self.assertEqual(seen_prompt_params[0][1], {"key": "ck1"})

        cancel_hdrs: list[tuple[str, dict[str, str]]] = []
        b_cancel_pool = CloudRefBackend({
            "cloud_api_base": self.mock.base,
            "cloud_protocol": "comfyui",
            "cloud_auth_mode": "bearer",
            "cloud_api_key": "ck1,ck2",
        })
        b_cancel_pool._active_remote_task = {
            "protocol": "comfyui",
            "task_id": "pid-pool",
            "base": self.mock.base,
            "allow_loopback": True,
            "cancelled": False,
        }
        with patch.object(b_cancel_pool, "_safe_send", side_effect=lambda m, u, **kw: (cancel_hdrs.append((u, kw.get("headers") or {})), type("R", (), {"status_code": 200})())[1]), \
             patch("app.backends.cloud_http.request_with_policy", return_value=type("Res", (), {"response": type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": b"{}", "text": "{}"})()})()):
            b_cancel_pool.cancel_remote_task()
        self.assertEqual(cancel_hdrs[0][1].get("Authorization"), "Bearer ck1")

        # P2: _run_openai_edits HTTP 400 "Image too large" does NOT downgrade image[] -> image
        r2 = _make_png(self.tmp_dir / "audit_r2.png", size=(128, 128))
        edit_calls: list[list[tuple[str, Any]]] = []

        def _fake_400_big(method: str, url: str, **kw: Any) -> Any:
            edit_calls.append(kw.get("files") or [])
            raw = b'{"error":{"message":"Image too large to process"}}'
            return type("R", (), {"status_code": 400, "headers": {"Content-Type": "application/json"}, "content": raw, "text": raw.decode()})()

        b_ed = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-ed", "cloud_model": "gpt-image-1"})
        with patch.object(b_ed, "_safe_send", side_effect=_fake_400_big):
            with self.assertRaises(CloudAPIError):
                b_ed._run_openai_edits(f"{self.mock.base}/v1", "sk-ed", task, "edit", "1024x1024", "turbo", [r1, r2], allow_loopback=True, cancel_event=None)
        self.assertEqual(len(edit_calls), 1)

        # P2: cancel during ReadTimeout / RequestException writes status="cancelled" in audit log
        for exc_cls in (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
            aud_dir = self.tmp_dir / f"aud_cancel_{exc_cls.__name__}"
            ev = threading.Event()
            b_can = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-c", "cloud_model": "gpt-image-1"}, data_dir=aud_dir)

            def _raise_cancelled(method: str, url: str, _ev=ev, _cls=exc_cls, **kw: Any) -> Any:
                _ev.set()
                raise _cls("cancelled mid-flight")

            with patch.object(b_can, "_safe_send", side_effect=_raise_cancelled):
                with self.assertRaises(InterruptedError):
                    b_can.generate_image(task, self.tmp_dir / "can.png", cancel_event=ev)
            rows = [json.loads(ln) for ln in (aud_dir / "logs" / "cloud_audit.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(rows[-1]["status"], "cancelled")

        # P2: low-coverage thin white text on transparent 2000x2000 PNG gets neutral matte & preserved_alpha=False
        thin_im = Image.new("RGBA", (2000, 2000), (0, 0, 0, 0))
        for x in range(100, 140):
            for y in range(100, 140):
                thin_im.putpixel((x, y), (255, 255, 255, 255))
        t_buf = io.BytesIO()
        thin_im.save(t_buf, "PNG")
        thin_res = cip.RefImagePrepCache().prepare(t_buf.getvalue(), max_edge=1024, allow_alpha=False)
        self.assertFalse(thin_res.preserved_alpha)
        self.assertEqual(thin_res.mime, "image/png")
        with Image.open(io.BytesIO(thin_res.data)) as out_im:
            ext = out_im.convert("RGB").getextrema()
            self.assertTrue(any(lo < 250 for lo, _ in ext))
            self.assertTrue(any(hi >= 254 for _, hi in ext))

        # P3: primary 413 recompress followed by failover to backup base re-prepares full-res refs
        big_src = _make_png(self.tmp_dir / "audit_big.png", size=(1600, 1600), noise=True)
        task_big = self._task([big_src])
        seen_sizes: list[tuple[int, int]] = []

        def _fail_413_then_401_then_ok(method: str, url: str, **kw: Any) -> Any:
            files = kw.get("files") or []
            if files:
                fh = files[0][1][1]
                pos = fh.tell()
                data_b = fh.read()
                fh.seek(pos)
                with Image.open(io.BytesIO(data_b)) as im:
                    seen_sizes.append(im.size)
            if len(seen_sizes) == 1:
                return type("R", (), {"status_code": 413, "headers": {"Content-Type": "application/json"}, "content": b'{"error":{"message":"payload too large"}}', "text": '{"error":{"message":"payload too large"}}'})()
            if len(seen_sizes) == 2:
                return type("R", (), {"status_code": 401, "headers": {"Content-Type": "application/json"}, "content": b'{"error":{"message":"bad key"}}', "text": '{"error":{"message":"bad key"}}'})()
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": ok_json, "text": ok_json.decode()})()

        b_re = CloudRefBackend({
            "cloud_api_base": f"{self.mock.base}/v1",
            "cloud_backup_base": f"{self.mock.base}/bk/v1",
            "cloud_api_key": "sk-re",
            "cloud_model": "gpt-image-1",
        })
        with patch.object(b_re, "_safe_send", side_effect=_fail_413_then_401_then_ok):
            b_re.generate_image(task_big, self.tmp_dir / "reprep.png")
        self.assertEqual(len(seen_sizes), 3)
        self.assertGreater(max(seen_sizes[2]), max(seen_sizes[1]))

    def test_cloud_security_backend_and_profile_regressions(self) -> None:
        from app.backends import _is_loopback_host, _release_comfyui_vram_if_running

        # 1. is_volc_ark_host enforces strict volces.com/bytepluses.com domain boundaries (no bare ark.*)
        self.assertFalse(cip.is_volc_ark_host("https://ark.myrelay.com/v1"))
        self.assertTrue(cip.is_volc_ark_host("https://ark.cn-beijing.volces.com/api/v3"))
        self.assertTrue(cip.is_volc_ark_host("https://ark.ap-southeast.bytepluses.com/api/v3"))
        self.assertEqual(
            cip.map_image_size(1024, 1024, "openai_generations", "https://ark.myrelay.com/v1", "flux-dev"),
            "1024x1024",
        )

        # 2. _safe_http_request validates target URL even with use_proxy=True & pinned_ip="", and closes raw stream
        with patch("app.backends._should_use_proxy", return_value=True):
            with self.assertRaises(RuntimeError):
                _safe_http_request("GET", "http://169.254.169.254/latest/meta-data/", pinned_ip="")

        ev = threading.Event()
        r_closed = _safe_http_request(
            "GET", f"{self.mock.base}/img/out.png", pinned_ip="127.0.0.1", allow_loopback=True, cancel_event=ev
        )
        self.assertEqual(r_closed.content, self.out_png)
        self.assertIsNone(getattr(r_closed, "_naiwa_isolated_sess", None))
        self.assertTrue(getattr(r_closed.raw, "closed", True))

        # 3. _is_loopback_host never trusts DNS answers pointing external domains at 127.0.0.1
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
            self.assertFalse(_is_loopback_host("https://rebind-attacker.example.com/v1"))
        self.assertTrue(_is_loopback_host("http://127.0.0.1:8188"))
        self.assertTrue(_is_loopback_host("http://localhost.:8188"))

        # 4. _release_comfyui_vram_if_running skips non-loopback endpoints
        with patch("app.backends._probe_comfyui") as m_probe:
            _release_comfyui_vram_if_running("http://192.168.1.50:8188")
            m_probe.assert_not_called()

        # 5. CloudRefBackend scrubs semicolon/newline key-pool members & URL query tokens in errors + audit JSONL
        r1 = _make_png(self.tmp_dir / "sec_r1.png")
        task = self._task([r1])
        aud_sec = self.tmp_dir / "aud_sec"
        b_sec = CloudRefBackend(
            {
                "cloud_api_base": f"{self.mock.base}/v1?token=url_query_secret_998877",
                "cloud_api_key": "pool_secret_alpha_111;pool_secret_beta_222\npool_secret_gamma_333",
                "cloud_model": "gpt-image-1",
            },
            tmp_dir=self.tmp_dir,
            data_dir=aud_sec,
        )

        def _echo_pool_secrets(method: str, url: str, **kw: Any) -> Any:
            raw = (
                '{"error":{"message":"invalid pool_secret_beta_222 and url_query_secret_998877"}}'
            ).encode("utf-8")
            return type("R", (), {"status_code": 400, "headers": {"Content-Type": "application/json"}, "content": raw, "text": raw.decode()})()

        with patch.object(b_sec, "_safe_send", side_effect=_echo_pool_secrets):
            with self.assertRaises(CloudAPIError) as ctx_sec:
                b_sec.generate_image(task, self.tmp_dir / "sec_fail.png")
        self.assertNotIn("pool_secret_beta_222", str(ctx_sec.exception))
        self.assertNotIn("url_query_secret_998877", str(ctx_sec.exception))
        aud_text = (aud_sec / "logs" / "cloud_audit.jsonl").read_text(encoding="utf-8")
        for leaked in ("pool_secret_alpha_111", "pool_secret_beta_222", "pool_secret_gamma_333", "url_query_secret_998877"):
            self.assertNotIn(leaked, aud_text)

        # 6. Builtin TimeoutError (e.g. decode_response_content wall/idle timeout) classified as category="timeout"
        aud_to = self.tmp_dir / "aud_timeout"
        b_to = CloudRefBackend(
            {"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-to-1", "cloud_model": "gpt-image-1"},
            tmp_dir=self.tmp_dir,
            data_dir=aud_to,
        )
        with patch.object(b_to, "_safe_send", side_effect=TimeoutError("读取响应体超过总时限。")):
            with self.assertRaises(CloudAPIError) as ctx_to:
                b_to.generate_image(task, self.tmp_dir / "to.png")
        self.assertEqual(ctx_to.exception.category, "timeout")
        to_rows = [json.loads(ln) for ln in (aud_to / "logs" / "cloud_audit.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(to_rows[-1]["status"], "timeout")

        # 7. Relative image URL returned after failover to backup_base resolves against backup_base
        rel_json = json.dumps({"data": [{"url": "/img/out.png"}]}).encode("utf-8")
        dl_bases: list[str | None] = []
        orig_dl = CloudRefBackend._download_cloud_image

        def _spy_dl(self_b: CloudRefBackend, img_url: str, allow_loopback: bool, cancel_event: Any, **kw: Any) -> bytes:
            dl_bases.append(kw.get("api_base"))
            return orig_dl(self_b, img_url, allow_loopback, cancel_event, **kw)

        call_n = {"n": 0}

        def _fail_primary_then_rel(method: str, url: str, **kw: Any) -> Any:
            call_n["n"] += 1
            if call_n["n"] == 1:
                raw = b'{"error":{"message":"primary down"}}'
                return type("R", (), {"status_code": 404, "headers": {"Content-Type": "application/json"}, "content": raw, "text": raw.decode()})()
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": rel_json, "text": rel_json.decode()})()

        b_rel = CloudRefBackend(
            {
                "cloud_api_base": f"{self.mock.base}/dead/v1",
                "cloud_backup_base": f"{self.mock.base}/v1",
                "cloud_api_key": "sk-rel",
                "cloud_model": "gpt-image-1",
            },
            tmp_dir=self.tmp_dir,
        )
        with patch.object(b_rel, "_safe_send", side_effect=_fail_primary_then_rel), \
             patch.object(CloudRefBackend, "_download_cloud_image", _spy_dl):
            res_rel = b_rel.generate_image(task, self.tmp_dir / "rel_bk.png")
        self.assertTrue(res_rel.output_path.is_file())
        self.assertEqual(dl_bases, [f"{self.mock.base}/v1"])

    def test_wave2_backend_profiles_and_presets_regressions(self) -> None:
        from app import cloud_http as ch

        # 1. presets/image_models.json schema/protocol/default consistency with cloud_image_profiles & cloud_http
        preset_path = Path(__file__).resolve().parent.parent / "presets" / "image_models.json"
        preset_data = json.loads(preset_path.read_text(encoding="utf-8"))
        self.assertEqual(preset_data.get("schema_version"), "2.0")
        proto_ids = [p["id"] for p in preset_data.get("protocols", [])]
        self.assertEqual(len(proto_ids), len(set(proto_ids)))
        self.assertIn(preset_data["defaults"]["protocol"], proto_ids)
        for p_item in preset_data["protocols"]:
            pid = p_item["id"]
            if pid == "auto":
                continue
            self.assertIn(pid, cip.IMAGE_WIRE_PROFILES, f"Missing wire profile for {pid}")
            self.assertEqual(
                ch.resolve_default_auth_mode(pid, p_item["default_api_base"], "auto"),
                p_item["default_auth_mode"],
                f"Auth mode mismatch for {pid}",
            )
            if pid == "dashscope_image":
                hints = p_item.get("model_routing_hints") or {}
                for m in hints.get("multimodal_sync_models", []):
                    self.assertTrue(cip.resolve_dashscope_route(m).is_sync, m)
                for m in hints.get("legacy_t2i_async_models", []):
                    self.assertFalse(cip.resolve_dashscope_route(m).is_sync, m)
                for m in hints.get("translation_models", []):
                    self.assertEqual(cip.resolve_dashscope_route(m).family, "mt_translate", m)
                for ep in hints.get("compatible_endpoints", []):
                    self.assertEqual(ch.resolve_cloud_image_protocol(ep, "", "auto"), "dashscope_image", ep)

        # 2. _safe_http_request rejects malformed IPv6 URL with RuntimeError (not raw ValueError)
        with self.assertRaises(RuntimeError):
            _safe_http_request("GET", "http://[::bad/v1", pinned_ip="127.0.0.1", allow_loopback=True)

        # 3. _poll_async_image & _run_dashscope_image tolerate non-dict `output` (list/string) without AttributeError
        b_poll = CloudRefBackend(
            {"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-p", "cloud_model": "wanx2.1-t2i-turbo"},
            tmp_dir=self.tmp_dir,
        )
        list_out_raw = json.dumps({"status": "SUCCEEDED", "output": ["https://cdn.example.com/ok.png"]}).encode()
        fake_poll_resp = type(
            "R",
            (),
            {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": list_out_raw, "text": list_out_raw.decode()},
        )()
        with patch("app.cloud_http.request_with_policy", return_value=type("A", (), {"response": fake_poll_resp})()):
            polled = b_poll._poll_async_image(
                f"{self.mock.base}/tasks/1", {}, allow_loopback=True, cancel_event=None, protocol="dashscope_image", progress_cb=None
            )
            self.assertEqual(polled["payload"]["output"], ["https://cdn.example.com/ok.png"])

        r1 = _make_png(self.tmp_dir / "w2_r1.png")
        task = self._task([r1])
        ds_list_raw = json.dumps({"output": ["sync-list-result"]}).encode()
        ds_resp = type(
            "R",
            (),
            {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": ds_list_raw, "text": ds_list_raw.decode()},
        )()
        with patch.object(b_poll, "_safe_send", return_value=ds_resp):
            _rb, _ct, pl, _h, _tr = b_poll._run_dashscope_image(
                f"{self.mock.base}/api/v1", "sk-p", task, "draw", "1024*1024", [], allow_loopback=True, cancel_event=None, progress_cb=None
            )
            self.assertEqual(pl["output"], ["sync-list-result"])

        # 4. _run_comfyui tolerates non-dict outputs & passes api_base=root_base on /view download
        b_cfy = CloudRefBackend(
            {
                "cloud_api_base": "https://primary.example/comfy",
                "cloud_backup_base": f"{self.mock.base}/comfy",
                "cloud_api_key": "sk-cfy",
                "cloud_model": "ckpt.safetensors",
                "cloud_protocol": "comfyui",
            },
            tmp_dir=self.tmp_dir,
        )
        sub_raw = json.dumps({"prompt_id": "pid-w2"}).encode()
        hist_raw = json.dumps(
            {
                "pid-w2": {
                    "status": {"completed": True},
                    "outputs": {
                        "bad_node": ["not-a-dict"],
                        "save_node": {"images": [{"filename": "out.png", "subfolder": "", "type": "output"}]},
                    },
                }
            }
        ).encode()
        sub_resp = type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": sub_raw, "text": sub_raw.decode()})()
        hist_resp = type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": hist_raw, "text": hist_raw.decode()})()
        seen_api_bases: list[str | None] = []

        def _fake_cfy_dl(self_b: CloudRefBackend, img_url: str, allow_loopback: bool, cancel_event: Any, **kw: Any) -> bytes:
            seen_api_bases.append(kw.get("api_base"))
            return self.out_png

        with (
            patch.object(b_cfy, "_safe_send", return_value=sub_resp),
            patch("app.cloud_http.request_with_policy", return_value=type("A", (), {"response": hist_resp})()),
            patch.object(CloudRefBackend, "_download_cloud_image", _fake_cfy_dl),
        ):
            v_bytes, _vmime, _, _, _ = b_cfy._run_comfyui(
                f"{self.mock.base}/comfy", "sk-cfy", task, "draw", 42, allow_loopback=True, cancel_event=None, progress_cb=None
            )
        self.assertEqual(v_bytes, self.out_png)
        self.assertEqual(seen_api_bases, [f"{self.mock.base}/comfy"])

        # 5. generate_image accepts trailing-dot `localhost.` loopback host via _is_loopback_host
        b_ldot = CloudRefBackend(
            {
                "cloud_api_base": f"http://localhost.:{self.mock.server.server_address[1]}/v1",
                "cloud_api_key": "sk-ldot",
                "cloud_model": "gpt-image-1",
            },
            tmp_dir=self.tmp_dir,
        )
        prog_ticks: list[int] = []
        res_ldot = b_ldot.generate_image(task, self.tmp_dir / "ldot.png", progress_cb=lambda p, t, m: prog_ticks.append(p))
        self.assertTrue(res_ldot.output_path.is_file())
        self.assertTrue(prog_ticks and prog_ticks[-1] == 100)

        # 6. _encode_ref_bytes scales 16-bit PNG (I;16 + tRNS) properly instead of clamping to white, and UI->API handles bad mode
        i16_buf = io.BytesIO()
        Image.new("I;16", (64, 64), 8192).save(i16_buf, format="PNG", transparency=0)
        prep16 = cip._encode_ref_bytes(i16_buf.getvalue(), max_edge=512, quality=90, allow_alpha=True, min_edge=15, protect_tall=True)
        with Image.open(io.BytesIO(prep16.data)) as pi16:
            self.assertEqual(pi16.mode, "RGB")
            self.assertLess(pi16.getpixel((0, 0))[0], 50)
        conv = cip.convert_comfyui_ui_to_api({"nodes": [{"id": 1, "type": "CLIPTextEncode", "mode": "bad"}], "links": [[1, 1, "bad"]]})
        self.assertIn("1", conv)

    def test_wave3_local_backends_comfyui_and_profile_edge_regressions(self) -> None:
        import os as _os
        import sys as _sys
        from app.backends import (
            LocalQwenBackend,
            LocalSDCppBackend,
            _decode_subprocess_line,
            _prepare_local_reference_inputs,
            _release_comfyui_vram_if_running,
        )

        # 1. Subprocess GBK + UTF-8 decoding (Windows sd-cli.exe / qil.exe error lines)
        if _os.name == "nt":
            gbk_line = "错误：无法打开模型文件 D:\\奶蛙\\qwen.gguf".encode("gb18030")
            self.assertEqual(_decode_subprocess_line(gbk_line), "错误：无法打开模型文件 D:\\奶蛙\\qwen.gguf")
        utf8_line = "进度：第 4/8 步".encode("utf-8")
        self.assertEqual(_decode_subprocess_line(utf8_line), "进度：第 4/8 步")

        # Live LocalSDCppBackend subprocess emitting GBK error line (no garbled \ufffd!)
        if _os.name == "nt":
            fake_sd = self.tmp_dir / "fake_sd_gbk.py"
            fake_sd.write_text(
                "import sys\n"
                "sys.stdout.buffer.write('错误：显存不足无法装载模型\\n'.encode('gb18030'))\n"
                "sys.stdout.buffer.flush()\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            sd_be = LocalSDCppBackend({}, self.tmp_dir)
            with self.assertRaises(RuntimeError) as cm_gbk:
                sd_be._run_sdcpp_command(
                    Path(_sys.executable),
                    [_sys.executable, str(fake_sd)],
                    self.tmp_dir / "gbk_out.png",
                    est_total_sec=5.0,
                )
            self.assertIn("显存不足无法装载模型", str(cm_gbk.exception))
            self.assertNotIn("\ufffd", str(cm_gbk.exception))

        # 2. Orphan process guard: unexpected exception inside wait loop terminates live child before unregister
        # Only fail the first wait() call so terminate_process_tree()'s real wait() reaps cleanly on Linux/POSIX CI.
        fake_sleep = self.tmp_dir / "fake_sleep.py"
        fake_sleep.write_text("import time; time.sleep(30)\n", encoding="utf-8")
        captured_procs: list[Any] = []
        q_be = LocalQwenBackend({}, self.tmp_dir)
        orig_popen_wait = __import__("subprocess").Popen.wait
        wait_fired = {"n": 0}

        def _boom_once_wait(self_p: Any, *a: Any, **kw: Any) -> Any:
            wait_fired["n"] += 1
            if wait_fired["n"] == 1:
                raise RuntimeError("wait_boom")
            return orig_popen_wait(self_p, *a, **kw)

        with patch("app.backends.subprocess.Popen.wait", new=_boom_once_wait):
            with self.assertRaisesRegex(RuntimeError, "wait_boom"):
                q_be._run_qil_command(
                    Path(_sys.executable),
                    [_sys.executable, str(fake_sleep)],
                    self.tmp_dir / "orphan_out.png",
                    est_total_sec=5.0,
                    proc_register=lambda p: captured_procs.append(p) if p is not None else None,
                )
        self.assertTrue(captured_procs)
        self.assertIsNotNone(captured_procs[0].poll(), "child subprocess must be terminated on unexpected exception")

        # 3. _prepare_local_reference_inputs cleans up temp canvas/crops if a later ref fails
        leak_dir = self.tmp_dir / "local_leak_guard"
        leak_dir.mkdir()
        good_ref = _make_png(self.tmp_dir / "good_ref_w3.png")
        bad_task = CompiledTask(
            target_char_ids=["naiwa", "naidan"],
            label="t",
            reference_strategy="blank_canvas_first",
            canvas_size=(512, 512),
            canvas_color=(255, 255, 255),
            reference_images=[good_ref, self.tmp_dir / "nonexistent_ref.png"],
            instruction="test",
        )
        with self.assertRaises(FileNotFoundError):
            _prepare_local_reference_inputs(bad_task, leak_dir)
        self.assertEqual(list(leak_dir.iterdir()), [])

        # 4. _release_comfyui_vram_if_running: port 0 ignored; default 8188 matches explicit --port 8188 or flagless default
        seen_cmds: list[str] = []
        with (
            patch("app.backends._probe_comfyui", side_effect=[True, True, False]),
            patch("app.backends.platform.system", return_value="Windows"),
            patch("app.backends.shutil.which", return_value="pwsh"),
            patch("app.backends.subprocess.run", side_effect=lambda cmd, **kw: seen_cmds.append(cmd[-1])),
        ):
            _release_comfyui_vram_if_running("http://127.0.0.1:0")
            self.assertEqual(seen_cmds, [])
            _release_comfyui_vram_if_running("http://127.0.0.1:8188")
        self.assertEqual(len(seen_cmds), 1)
        self.assertIn(r"(?:--port(?:\s+|=))8188(?:\s|$)", seen_cmds[0])
        self.assertIn("-notmatch '--port", seen_cmds[0])

        # 5. ComfyUI: Reroute passthrough, FluxGuidance/BasicGuider prompt trace, bool seed preservation, non-list links, bad mode & empty workflow
        wf_rr = {
            "nodes": [
                {"id": 1, "type": "CLIPTextEncode", "mode": 0, "inputs": [], "widgets_values": ["old"]},
                {"id": 2, "type": "Reroute", "mode": 0, "inputs": [{"name": "", "link": 10}]},
                {"id": 3, "type": "FluxGuidance", "mode": 0, "inputs": [{"name": "conditioning", "link": 11}], "widgets_values": [3.5]},
                {"id": 4, "type": "KSampler", "mode": 0, "inputs": [{"name": "positive", "link": 12}], "widgets_values": [42, "fixed", 20]},
            ],
            "links": [
                [10, 1, 0, 2, 0, "CONDITIONING"],
                [11, 2, 0, 3, 0, "CONDITIONING"],
                [12, 3, 0, 4, 0, "CONDITIONING"],
            ],
        }
        api_rr = cip.convert_comfyui_ui_to_api(wf_rr)
        self.assertEqual(api_rr["3"]["inputs"]["conditioning"], ["1", 0])
        patched_rr, _ = cip.inject_comfyui_prompt_and_refs(api_rr, "NEW_FLUX_PROMPT", seed=77)
        self.assertEqual(patched_rr["1"]["inputs"]["text"], "NEW_FLUX_PROMPT")

        wf_bool = {"1": {"class_type": "CustomNode", "inputs": {"seed": True}}}
        patched_bool, _ = cip.inject_comfyui_prompt_and_refs(wf_bool, "hi", seed=99)
        self.assertIs(patched_bool["1"]["inputs"]["seed"], True)

        with self.assertRaises(ValueError):
            cip.convert_comfyui_ui_to_api({"nodes": "corrupt"})

        # _run_comfyui tolerates mode="bad" and rejects empty workflow cleanly with CloudAPIError
        task_w3 = self._task([good_ref])
        b_empty_wf = CloudRefBackend(
            {"cloud_api_base": f"{self.mock.base}/comfy", "cloud_protocol": "comfyui", "comfyui_workflow": {"nodes": [], "links": []}},
            tmp_dir=self.tmp_dir,
        )
        with self.assertRaises(CloudAPIError):
            b_empty_wf._run_comfyui(f"{self.mock.base}/comfy", "", task_w3, "draw", 1, allow_loopback=True, cancel_event=None, progress_cb=None)

        b_bad_mode = CloudRefBackend(
            {
                "cloud_api_base": f"{self.mock.base}/comfy",
                "cloud_protocol": "comfyui",
                "comfyui_workflow": {"nodes": [{"id": 1, "type": "CLIPTextEncode", "mode": "bad", "widgets_values": ["x"]}], "links": []},
            },
            tmp_dir=self.tmp_dir,
        )
        sub_empty_pid = type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": b"{}", "text": "{}"})()
        with patch.object(b_bad_mode, "_safe_send", return_value=sub_empty_pid):
            _rb, _ct, _pl, _h, _tr = b_bad_mode._run_comfyui(
                f"{self.mock.base}/comfy", "", task_w3, "draw", 1, allow_loopback=True, cancel_event=None, progress_cb=None
            )

        # 6. _poll_async_image reads nested data.status / task.status
        b_nested = CloudRefBackend(
            {"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-p", "cloud_model": "wanx2.1-t2i-turbo"},
            tmp_dir=self.tmp_dir,
        )
        fail_raw = json.dumps({"done": True, "data": {"status": "failed", "message": "nested boom"}}).encode("utf-8")
        fail_resp = type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": fail_raw, "text": fail_raw.decode()})()
        with patch("app.cloud_http.request_with_policy", return_value=type("A", (), {"response": fail_resp})()):
            with self.assertRaisesRegex(CloudAPIError, "nested boom"):
                b_nested._poll_async_image(
                    f"{self.mock.base}/tasks/1", {}, allow_loopback=True, cancel_event=None, protocol="dashscope_image", progress_cb=None
                )

        # 7. image_has_real_transparency supports La/RGBa/PA without ValueError
        im_la_t = Image.new("LA", (8, 8), (120, 0)).convert("La")
        im_rgba_t = Image.new("RGBA", (8, 8), (120, 60, 30, 0)).convert("RGBa")
        self.assertTrue(cip.image_has_real_transparency(im_la_t))
        self.assertTrue(cip.image_has_real_transparency(im_rgba_t))

        # 8. _encode_ref_bytes: RGB+tRNS converts to RGBA before resize; allow_alpha=False & CMYK never bypass via kept_original
        trns_im = Image.new("RGB", (128, 128), (10, 20, 30))
        for x in range(64, 128):
            for y in range(128):
                trns_im.putpixel((x, y), (220, 40, 40))
        trns_buf = io.BytesIO()
        trns_im.save(trns_buf, format="PNG", transparency=(10, 20, 30))
        prep_trns = cip._encode_ref_bytes(trns_buf.getvalue(), max_edge=32, quality=90, allow_alpha=True, min_edge=15, protect_tall=True)
        self.assertTrue(prep_trns.preserved_alpha)
        with Image.open(io.BytesIO(prep_trns.data)) as out_trns:
            self.assertEqual(out_trns.mode, "RGBA")
            self.assertEqual(out_trns.getpixel((2, 2))[3], 0)
            self.assertEqual(out_trns.getpixel((28, 28))[3], 255)

        small_alpha = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
        for x in range(8, 24):
            for y in range(8, 24):
                small_alpha.putpixel((x, y), (20, 40, 60, 255))
        small_alpha_buf = io.BytesIO()
        small_alpha.save(small_alpha_buf, format="PNG", optimize=True)
        prep_flat = cip._encode_ref_bytes(small_alpha_buf.getvalue(), max_edge=512, quality=95, allow_alpha=False, min_edge=15, protect_tall=True)
        self.assertFalse(prep_flat.kept_original)
        self.assertFalse(prep_flat.preserved_alpha)
        with Image.open(io.BytesIO(prep_flat.data)) as out_flat:
            self.assertEqual(out_flat.mode, "RGB")

        cmyk_buf = io.BytesIO()
        Image.new("CMYK", (32, 32), (0, 120, 120, 0)).save(cmyk_buf, format="JPEG", quality=60)
        prep_cmyk = cip._encode_ref_bytes(cmyk_buf.getvalue(), max_edge=512, quality=95, allow_alpha=False, min_edge=15, protect_tall=True)
        self.assertFalse(prep_cmyk.kept_original)
        with Image.open(io.BytesIO(prep_cmyk.data)) as out_cmyk:
            self.assertEqual(out_cmyk.mode, "RGB")

    def test_wave4_comfyui_cycles_pipe_posix_and_local_sdcpp_redteam(self) -> None:
        from app.backends import (
            LocalSDCppBackend,
            _decode_subprocess_line,
            _normalize_local_seed,
            _pipe_bytes_available,
            _trim_subprocess_buf,
        )

        # 1. ComfyUI Reroute cycle, 1200-node deep Reroute chain (no RecursionError), bypassed fallback, unhashable link ID
        wf_cyc = {
            "nodes": [
                {"id": 1, "type": "Reroute", "inputs": [{"name": "", "link": 1}]},
                {"id": 2, "type": "Reroute", "inputs": [{"name": "", "link": 2}]},
                {"id": 3, "type": "KSampler", "inputs": [{"name": "positive", "link": 1}]},
            ],
            "links": [[1, 2, 0, 1, 0, "*"], [2, 1, 0, 2, 0, "*"]],
        }
        api_cyc = cip.convert_comfyui_ui_to_api(wf_cyc)
        self.assertEqual(api_cyc["3"]["inputs"], {})

        nodes_1200 = [{"id": 0, "type": "CLIPTextEncode", "inputs": [], "widgets_values": ["hi"]}]
        links_1200: list[Any] = []
        for k in range(1, 1201):
            nodes_1200.append({"id": k, "type": "Reroute", "inputs": [{"name": "", "link": k}]})
            links_1200.append([k, k - 1, 0, k, 0, "*"])
        nodes_1200.append({"id": 1201, "type": "KSampler", "inputs": [{"name": "positive", "link": 1201}]})
        links_1200.append([1201, 1200, 0, 1201, 0, "*"])
        api_1200 = cip.convert_comfyui_ui_to_api({"nodes": nodes_1200, "links": links_1200})
        self.assertEqual(api_1200["1201"]["inputs"]["positive"], ["0", 0])

        # Depth-30 bypassed diamond DAG leading to a muted dead-end must finish in O(V+E) (<0.2s), not O(2^N)
        diamond_nodes: list[dict[str, Any]] = [{"id": 0, "type": "CLIPTextEncode", "mode": 2, "inputs": []}]
        diamond_links: list[Any] = []
        lid_seq = 1
        for d in range(1, 31):
            l1, l2 = lid_seq, lid_seq + 1
            lid_seq += 2
            diamond_nodes.append(
                {"id": d, "type": "FluxGuidance", "mode": 4, "inputs": [{"name": "a", "link": l1}, {"name": "b", "link": l2}]}
            )
            diamond_links.append([l1, d - 1, 0, d, 0, "*"])
            diamond_links.append([l2, d - 1, 0, d, 1, "*"])
        diamond_nodes.append({"id": 31, "type": "KSampler", "mode": 0, "inputs": [{"name": "positive", "link": lid_seq}]})
        diamond_links.append([lid_seq, 30, 0, 31, 0, "*"])
        t_dag = time.monotonic()
        api_dag = cip.convert_comfyui_ui_to_api({"nodes": diamond_nodes, "links": diamond_links})
        self.assertLess(time.monotonic() - t_dag, 0.2)
        self.assertEqual(api_dag["31"]["inputs"], {})

        # Unhashable link ID in corrupt JSON must not raise TypeError
        api_bad_lid = cip.convert_comfyui_ui_to_api(
            {"nodes": [{"id": 1, "type": "KSampler", "inputs": [{"name": "model", "link": []}]}], "links": [[[], 1, 0]]}
        )
        self.assertEqual(api_bad_lid["1"]["inputs"], {})

        # 2. ComfyUI FluxGuidance/BasicGuider cycle, missing link, and linked `text` node injection
        wf_fg_cyc = {
            "1": {"class_type": "BasicGuider", "inputs": {"conditioning": ["2", 0]}},
            "2": {"class_type": "FluxGuidance", "inputs": {"conditioning": ["1", 0]}},
            "3": {"class_type": "SamplerCustomAdvanced", "inputs": {"guider": ["1", 0]}},
            "4": {"class_type": "CLIPTextEncode", "inputs": {"text": "fallback_old"}},
        }
        p_fg, _ = cip.inject_comfyui_prompt_and_refs(wf_fg_cyc, "NEW_CYCLE_FALLBACK")
        self.assertEqual(p_fg["4"]["inputs"]["text"], "NEW_CYCLE_FALLBACK")

        wf_linked_txt = {
            "10": {"class_type": "StringLiteral", "inputs": {"text": "old_linked_str"}},
            "11": {"class_type": "CLIPTextEncode", "inputs": {"text": ["10", 0]}},
            "12": {"class_type": "KSampler", "inputs": {"positive": ["11", 0]}},
        }
        p_lt, _ = cip.inject_comfyui_prompt_and_refs(wf_linked_txt, "LINKED_PROMPT_OK")
        self.assertEqual(p_lt["10"]["inputs"]["text"], "LINKED_PROMPT_OK")

        # 3. _trim_subprocess_buf avoids slicing mid-UTF-8 char (no Windows GBK mojibake on >16KB UTF-8 output)
        big_utf8 = ("奶" * 6000).encode("utf-8")
        trimmed_u8 = _trim_subprocess_buf(big_utf8, 8192)
        dec_u8 = _decode_subprocess_line(trimmed_u8)
        self.assertTrue(dec_u8 and set(dec_u8) == {"奶"}, f"unexpected mojibake: {dec_u8[:20]!r}")
        # Valid GBK oversized buffer stays intact without stripping
        big_gbk = ("错误" * 4500).encode("gb18030")
        trimmed_gbk = _trim_subprocess_buf(big_gbk, 8192)
        self.assertEqual(len(trimmed_gbk), 8192)

        # 4. POSIX _pipe_bytes_available handles poll() and ValueError (fd >= 1024) gracefully
        class _FakePoller:
            def __init__(self, events: list[Any]) -> None:
                self._events = events

            def register(self, fd: int, mask: int) -> None:
                del fd, mask

            def poll(self, timeout_ms: int) -> list[Any]:
                del timeout_ms
                return self._events

        fake_select_poll = type("S", (), {"POLLIN": 1, "POLLHUP": 16, "POLLERR": 8, "poll": staticmethod(lambda: _FakePoller([(2048, 1)]))})
        with patch("app.backends.os.name", "posix"), patch.dict("sys.modules", {"select": fake_select_poll}):
            self.assertEqual(_pipe_bytes_available(2048), 4096)

        fake_select_overflow = type("S", (), {"select": staticmethod(lambda *a, **k: (_ for _ in ()).throw(ValueError("fd out of range")))})
        with patch("app.backends.os.name", "posix"), patch.dict("sys.modules", {"select": fake_select_overflow}):
            self.assertIsNone(_pipe_bytes_available(2048))

        # 5. LocalSDCppBackend strips NUL bytes from prompt_file & coerces bool seed cleanly
        self.assertNotIsInstance(_normalize_local_seed(True), bool)
        self.assertEqual(_normalize_local_seed(42), 42)
        r1 = _make_png(self.tmp_dir / "sd_nul_ref.png")
        nul_task = CompiledTask(
            target_char_ids=["naiwa"],
            label="t",
            reference_strategy="direct_style_embed",
            canvas_size=(512, 512),
            canvas_color=(255, 255, 255),
            reference_images=[r1],
            instruction="hello\x00world",
        )
        captured_prompt_text: list[str] = []
        captured_seed_arg: list[str] = []

        def _fake_sd_run(*, cmd: list[str], **kw: Any) -> tuple[int, int]:
            del kw
            pf = Path(cmd[cmd.index("--prompt-file") + 1])
            captured_prompt_text.append(pf.read_text(encoding="utf-8"))
            captured_seed_arg.append(cmd[cmd.index("-s") + 1])
            return (512, 512)

        sd_be = LocalSDCppBackend({}, self.tmp_dir)
        with (
            patch.object(sd_be, "_require_sdcpp_and_models", return_value=(self.tmp_dir / "sd-cli", {"dit_turbo_path": "d", "llm_path": "l", "vae_path": "v"})),
            patch.object(sd_be, "_resolve_vram_budget_gb", return_value=8.0),
            patch.object(sd_be, "_resolve_sdcpp_backend", return_value=None),
            patch("app.backends._release_comfyui_vram_if_running"),
            patch.object(sd_be, "_run_sdcpp_command", side_effect=_fake_sd_run),
        ):
            sd_be.generate_image(nul_task, self.tmp_dir / "sd_nul_out.png", seed=True)  # type: ignore[arg-type]
        self.assertEqual(captured_prompt_text, ["helloworld"])
        self.assertTrue(captured_seed_arg[0].isdigit())

        # 6. _poll_async_image: outer HTTP envelope `status=success` + inner `data.status=running` keeps polling,
        #    and nested `data.error` surfaces cleanly on failure
        b_env = CloudRefBackend(
            {"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-env", "cloud_model": "wanx2.1-t2i-turbo"},
            tmp_dir=self.tmp_dir,
        )
        p1_raw = json.dumps({"status": "success", "data": {"status": "running"}}).encode("utf-8")
        p2_raw = json.dumps({"status": "ok", "data": {"status": "failed", "error": "inner quota boom"}}).encode("utf-8")
        r_p1 = type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": p1_raw, "text": p1_raw.decode()})()
        r_p2 = type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": p2_raw, "text": p2_raw.decode()})()
        with (
            patch("app.cloud_http.request_with_policy", side_effect=[type("A", (), {"response": r_p1})(), type("A", (), {"response": r_p2})()]),
            patch("app.backends.time.sleep"),
        ):
            with self.assertRaisesRegex(CloudAPIError, "inner quota boom"):
                b_env._poll_async_image(
                    f"{self.mock.base}/tasks/env", {}, allow_loopback=True, cancel_event=None, protocol="dashscope_image", progress_cb=None
                )

    def test_r1_pkg06_image_profile_regressions(self) -> None:
        # R1-135: ComfyUI bypassed multi-output node matches output slot/type (LoraLoader MODEL vs CLIP)
        wf_bypass = {
            "nodes": [
                {"id": 1, "type": "CheckpointLoaderSimple", "mode": 0, "inputs": [], "outputs": [{"name": "MODEL", "type": "MODEL"}, {"name": "CLIP", "type": "CLIP"}]},
                {
                    "id": 2,
                    "type": "LoraLoader",
                    "mode": 4,
                    "inputs": [
                        {"name": "model", "type": "MODEL", "link": 1},
                        {"name": "clip", "type": "CLIP", "link": 2},
                    ],
                    "outputs": [
                        {"name": "MODEL", "type": "MODEL", "links": [3]},
                        {"name": "CLIP", "type": "CLIP", "links": [4]},
                    ],
                },
                {"id": 3, "type": "KSampler", "mode": 0, "inputs": [{"name": "model", "link": 3}]},
                {"id": 4, "type": "CLIPTextEncode", "mode": 0, "inputs": [{"name": "clip", "link": 4}], "widgets_values": ["hi"]},
            ],
            "links": [
                [1, 1, 0, 2, 0, "MODEL"],
                [2, 1, 1, 2, 1, "CLIP"],
                [3, 2, 0, 3, 0, "MODEL"],
                [4, 2, 1, 4, 0, "CLIP"],
            ],
        }
        api_bp = cip.convert_comfyui_ui_to_api(wf_bypass)
        self.assertEqual(api_bp["3"]["inputs"]["model"], ["1", 0])
        self.assertEqual(api_bp["4"]["inputs"]["clip"], ["1", 1])

        # R1-136: object_info optional link socket (MASK) must NOT shift widgets_values
        wf_opt_link = {
            "nodes": [
                {"id": 1, "type": "GrowMask", "mode": 0, "inputs": [{"name": "mask", "link": None}], "widgets_values": [42]},
            ],
            "links": [],
        }
        oi_opt = {
            "GrowMask": {
                "input": {"required": {}, "optional": {"mask": ["MASK"], "grow_by": ["INT", {"default": 0}]}},
                "input_order": {"required": [], "optional": ["mask", "grow_by"]},
            }
        }
        api_opt = cip.convert_comfyui_ui_to_api(wf_opt_link, object_info=oi_opt)
        self.assertNotIn("mask", api_opt["1"]["inputs"])
        self.assertEqual(api_opt["1"]["inputs"]["grow_by"], 42)

        # R1-137: prompt fallback must NOT overwrite KSampler.negative CLIPTextEncode
        wf_neg = {
            "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "bad quality, blurry"}},
            "2": {"class_type": "CLIPTextEncode", "inputs": {"text": ["99", 0]}},
            "3": {"class_type": "KSampler", "inputs": {"positive": ["2", 0], "negative": ["1", 0]}},
        }
        patched_neg, _ = cip.inject_comfyui_prompt_and_refs(wf_neg, "USER_PROMPT")
        self.assertEqual(patched_neg["1"]["inputs"]["text"], "bad quality, blurry")

        # R1-172: validate_seedream_params rejects zero & negative dimensions while keeping omitted (0, 0) valid
        self.assertEqual(cip.validate_seedream_params(), [])
        self.assertTrue(cip.validate_seedream_params("0x1024"))
        self.assertTrue(cip.validate_seedream_params("0x0"))
        self.assertTrue(cip.validate_seedream_params("1024x0"))
        self.assertTrue(cip.validate_seedream_params(width=-100, height=500))
        self.assertTrue(cip.validate_seedream_params(width=1024, height=0))

        # R1-173: RefImagePrepCache max_edge=0 does not collapse 100x100 to 15x15; mode "I" >65535 scales without clipping
        buf_100 = io.BytesIO()
        Image.new("RGB", (100, 100), (80, 120, 160)).save(buf_100, format="PNG")
        prep_zero = cip.RefImagePrepCache().prepare(buf_100.getvalue(), max_edge=0)
        self.assertEqual((prep_zero.width, prep_zero.height), (100, 100))
        self.assertFalse(prep_zero.padded_min_edge)

        im_hdr_i = Image.new("I", (16, 16), 100000)
        for x in range(8, 16):
            for y in range(16):
                im_hdr_i.putpixel((x, y), 200000)
        buf_hdr = io.BytesIO()
        im_hdr_i.save(buf_hdr, format="TIFF")
        prep_hdr = cip._encode_ref_bytes(buf_hdr.getvalue(), max_edge=512, quality=95, allow_alpha=False, min_edge=15, protect_tall=True)
        with Image.open(io.BytesIO(prep_hdr.data)) as out_hdr:
            lo_r, hi_r = out_hdr.convert("L").getextrema()
            self.assertLess(lo_r, 150)
            self.assertGreater(hi_r, 240)

        # R1-174: KeyPoolState.mark_failure handles NaN / Inf retry_after with 30s fallback (not 300s)
        kp = cip.KeyPoolState()
        kp.mark_failure("s1", "k-nan", "rate_limit", retry_after=float("nan"), now=100.0)
        kp.mark_failure("s1", "k-inf", "rate_limit", retry_after=float("inf"), now=100.0)
        self.assertEqual(kp._cooldowns[("s1", kp._key_fp("k-nan"))].cooldown_until, 130.0)
        self.assertEqual(kp._cooldowns[("s1", kp._key_fp("k-inf"))].cooldown_until, 130.0)

        # R1-176: merge_custom_body case-insensitive protected/core key check
        merged_ci, warns_ci = cip.merge_custom_body({"model": "m1", "prompt": "p1"}, {"MODEL": "evil", "Prompt": "evil2", "seed": 7})
        self.assertNotIn("MODEL", merged_ci)
        self.assertNotIn("Prompt", merged_ci)
        self.assertEqual(merged_ci["seed"], 7)
        self.assertEqual(len(warns_ci), 2)

        # R1-177: build_comfyui_url handles bare host:port & optional override_query
        self.assertEqual(cip.build_comfyui_url("127.0.0.1:8188", "/prompt"), "http://127.0.0.1:8188/prompt")
        self.assertEqual(cip.build_comfyui_url("localhost:8188", "/prompt"), "http://localhost:8188/prompt")
        self.assertEqual(
            cip.build_comfyui_url("http://127.0.0.1:8188?token=abc&path=evil", "/v2/userdata", {"path": "workflows"}, override_query=True),
            "http://127.0.0.1:8188/v2/userdata?token=abc&path=workflows",
        )

        # R1-178: compare_semver handles prerelease & build metadata
        self.assertEqual(cip.compare_semver("0.3.57-rc1", "0.3.57"), -1)
        self.assertEqual(cip.compare_semver("0.3.57", "0.3.57-rc1"), 1)
        self.assertEqual(cip.compare_semver("0.3.57-alpha.2", "0.3.57-alpha.10"), -1)
        self.assertEqual(cip.compare_semver("0.3.57+build.1", "0.3.57"), 0)

        # R1-179: filter_safe_comfyui_workflow_paths rejects colons & control characters
        safe_wfs = cip.filter_safe_comfyui_workflow_paths(
            ["ok/wf.json", "C:/evil/a.json", "C:wf.json", "http://evil/a.json", "foo\nbar.json", "a\x7fb.json"]
        )
        self.assertEqual(safe_wfs, ["ok/wf.json"])

    def test_r2_pkg03_comfyui_regressions(self) -> None:
        # R2-047: build_comfyui_url merges path query without double '?' or duplicate token
        self.assertEqual(
            cip.build_comfyui_url(
                "http://127.0.0.1:8188/prompt?token=sec",
                "/view?filename=a.png",
                extra_query={"token": "sec"},
            ),
            "http://127.0.0.1:8188/view?token=sec&filename=a.png",
        )
        self.assertEqual(
            cip.build_comfyui_url(
                "http://127.0.0.1:8188/prompt?token=sec",
                "/view?filename=a.png&type=output",
                extra_query={"filename": "b.png"},
                override_query=True,
            ),
            "http://127.0.0.1:8188/view?token=sec&type=output&filename=b.png",
        )

        # R2-050(a): explicit control_after_generate in object_info.input_order must not shift steps/cfg
        wf_ctrl = {
            "nodes": [
                {
                    "id": 1,
                    "type": "KSampler",
                    "mode": 0,
                    "inputs": [],
                    "widgets_values": [42, "randomize", 20, 7.5],
                }
            ],
            "links": [],
        }
        oi_ctrl = {
            "KSampler": {
                "input": {
                    "required": {
                        "seed": ["INT", {"default": 0}],
                        "control_after_generate": [["fixed", "increment", "decrement", "randomize"]],
                        "steps": ["INT", {"default": 20}],
                        "cfg": ["FLOAT", {"default": 8.0}],
                    },
                    "optional": {},
                },
                "input_order": {
                    "required": ["seed", "control_after_generate", "steps", "cfg"],
                    "optional": [],
                },
            }
        }
        api_ctrl = cip.convert_comfyui_ui_to_api(wf_ctrl, object_info=oi_ctrl, seed=777)
        self.assertEqual(api_ctrl["1"]["inputs"], {"seed": 777, "steps": 20, "cfg": 7.5})

        # Fallback path without object_info also avoids shifting when control_after_generate widget is listed
        wf_ctrl_fb = {
            "nodes": [
                {
                    "id": 1,
                    "type": "KSampler",
                    "mode": 0,
                    "inputs": [
                        {"name": "seed", "widget": {"name": "seed"}, "link": None},
                        {"name": "control_after_generate", "widget": {"name": "control_after_generate"}, "link": None},
                        {"name": "steps", "widget": {"name": "steps"}, "link": None},
                        {"name": "cfg", "widget": {"name": "cfg"}, "link": None},
                    ],
                    "widgets_values": [42, "fixed", 25, 6.5],
                }
            ],
            "links": [],
        }
        api_fb = cip.convert_comfyui_ui_to_api(wf_ctrl_fb)
        self.assertEqual(api_fb["1"]["inputs"], {"seed": 42, "steps": 25, "cfg": 6.5})

        # R2-050(b): ConditioningConcat traverses conditioning_to/conditioning_from/conditioning_2 without touching negative
        wf_concat = {
            "1": {"class_type": "KSampler", "inputs": {"positive": ["2", 0], "negative": ["5", 0]}},
            "2": {"class_type": "ConditioningConcat", "inputs": {"conditioning_to": ["4", 0], "conditioning_from": ["6", 0]}},
            "4": {"class_type": "CLIPTextEncode", "inputs": {"text": "old positive"}},
            "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "keep negative"}},
            "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "aux positive"}},
        }
        patched_c, _ = cip.inject_comfyui_prompt_and_refs(wf_concat, "NEW PROMPT")
        self.assertEqual(patched_c["4"]["inputs"]["text"], "NEW PROMPT")
        self.assertEqual(patched_c["5"]["inputs"]["text"], "keep negative")

        # Even when positive upstream text is linked, ConditioningConcat negative branch stays protected
        wf_concat_linked = {
            "1": {"class_type": "KSampler", "inputs": {"positive": ["2", 0], "negative": ["3", 0]}},
            "2": {"class_type": "ConditioningConcat", "inputs": {"conditioning_to": ["4", 0], "conditioning_from": ["6", 0]}},
            "3": {"class_type": "ConditioningConcat", "inputs": {"conditioning_to": ["5", 0], "conditioning_from": ["7", 0]}},
            "4": {"class_type": "CLIPTextEncode", "inputs": {"text": ["99", 0]}},
            "6": {"class_type": "CLIPTextEncode", "inputs": {"text": ["98", 0]}},
            "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "keep negative 1"}},
            "7": {"class_type": "CLIPTextEncode", "inputs": {"text": "keep negative 2"}},
        }
        patched_cl, _ = cip.inject_comfyui_prompt_and_refs(wf_concat_linked, "NEW PROMPT")
        self.assertEqual(patched_cl["5"]["inputs"]["text"], "keep negative 1")
        self.assertEqual(patched_cl["7"]["inputs"]["text"], "keep negative 2")

    def test_r3_pkg02_backends_and_profiles_regressions(self) -> None:
        # R3-011: ComfyUI _download_cloud_image failure marks billed_or_submitted=True and does NOT failover
        posted_prompts: list[str] = []

        def _comfy_safe_send(method: str, url: str, **kw: Any):
            del kw
            if method == "POST" and "/prompt" in url:
                posted_prompts.append(url)
                r = requests.Response()
                r.status_code = 200
                r.headers["Content-Type"] = "application/json"
                r._content = b'{"prompt_id":"pid-comfy-r3"}'
                return r
            raise AssertionError(f"Unexpected _safe_send: {method} {url}")

        def _comfy_req_policy(method: str, url: str, **kw: Any):
            del method, kw
            r = requests.Response()
            r.status_code = 200
            r.headers["Content-Type"] = "application/json"
            if "/object_info/" in url:
                r._content = b"{}"
            elif "/history/pid-comfy-r3" in url:
                r._content = json.dumps(
                    {"pid-comfy-r3": {"outputs": {"7": {"images": [{"filename": "out.png", "subfolder": "", "type": "output"}]}}}}
                ).encode("utf-8")
            else:
                r._content = b"{}"
            return cloud_http.HttpAttemptResult(response=r)

        be_comfy = CloudRefBackend(
            {
                "cloud_api_base": "https://comfy1.example.com",
                "cloud_api_key": "",
                "cloud_model": "v1-5.safetensors",
                "cloud_protocol": "comfyui",
                "cloud_backup_urls": ["https://comfy2.example.com"],
            }
        )
        task_c = self._task([])
        with patch.object(be_comfy, "_safe_send", side_effect=_comfy_safe_send), patch(
            "app.backends.cloud_http.request_with_policy", side_effect=_comfy_req_policy
        ), patch(
            "app.backends.cloud_media.download_media_safely",
            side_effect=requests.exceptions.ConnectionError("Connection refused (WinError 10061)"),
        ):
            with self.assertRaises(CloudAPIError) as cm_c:
                be_comfy.generate_image(task_c, self.tmp_dir / "comfy_r3.png")
        self.assertTrue(cm_c.exception.billed_or_submitted)
        self.assertEqual(cm_c.exception.category, "network")
        self.assertEqual(cm_c.exception.trace_ids.get("prompt_id"), "pid-comfy-r3")
        self.assertEqual(len(posted_prompts), 1)

        # R3-019: _run_openai_edits does NOT retry image[]->image on safety rejection or JSON-only rejection
        ref1 = _make_png(self.tmp_dir / "r3_ref1.png")
        ref2 = _make_png(self.tmp_dir / "r3_ref2.png")
        be_ed = CloudRefBackend(
            {
                "cloud_api_base": "https://relay.example.com/v1",
                "cloud_api_key": "sk-test",
                "cloud_model": "gpt-image-1",
                "cloud_protocol": "openai_edits",
            }
        )
        sent_modes_safety: list[Any] = []

        def _send_safety(method: str, url: str, **kw: Any):
            del method, url
            if "files" in kw:
                sent_modes_safety.append([f[0] for f in kw["files"]])
            else:
                sent_modes_safety.append("json")
            r = requests.Response()
            r.status_code = 400
            r.headers["Content-Type"] = "application/json"
            r._content = json.dumps(
                {"error": {"message": "Your request was rejected by our safety system: image violates policy"}}
            ).encode("utf-8")
            return r

        with patch.object(be_ed, "_safe_send", side_effect=_send_safety):
            with self.assertRaises(CloudAPIError) as cm_saf:
                be_ed._run_openai_edits(
                    "https://relay.example.com/v1",
                    "sk-test",
                    task_c,
                    "edit",
                    "1024x1024",
                    "high",
                    [ref1, ref2],
                    allow_loopback=False,
                    cancel_event=None,
                )
        self.assertEqual(cm_saf.exception.category, "safety")
        self.assertEqual(sent_modes_safety, [["image[]", "image[]"]])

        sent_modes_json_only: list[Any] = []

        def _send_json_only(method: str, url: str, **kw: Any):
            del method, url
            r = requests.Response()
            r.headers["Content-Type"] = "application/json"
            if "files" in kw:
                sent_modes_json_only.append([f[0] for f in kw["files"]])
                r.status_code = 400
                r._content = json.dumps(
                    {"error": {"message": "unsupported media type: expected application/json, missing image field"}}
                ).encode("utf-8")
            else:
                sent_modes_json_only.append("json")
                r.status_code = 200
                r._content = json.dumps({"data": [{"b64_json": self.mock.out_b64}]}).encode("utf-8")
            return r

        with patch.object(be_ed, "_safe_send", side_effect=_send_json_only):
            be_ed._run_openai_edits(
                "https://relay.example.com/v1",
                "sk-test",
                task_c,
                "edit",
                "1024x1024",
                "high",
                [ref1, ref2],
                allow_loopback=False,
                cancel_event=None,
            )
        self.assertEqual(sent_modes_json_only, [["image[]", "image[]"], "json"])

        # R3-020: _run_gemini_native ignores empty/non-image/SVG inlineData stubs and surfaces finishReason safety error
        be_gem = CloudRefBackend(
            {
                "cloud_api_base": "https://generativelanguage.googleapis.com/v1beta",
                "cloud_api_key": "AIzaTest",
                "cloud_model": "gemini-2.5-flash-image",
                "cloud_protocol": "gemini_native",
            }
        )
        for bad_inline in (
            {"mimeType": "text/plain", "data": ""},
            {"mimeType": "text/plain", "data": "aGVsbG8="},
            {"mimeType": "image/svg+xml", "data": "PHN2Zz48L3N2Zz4="},
            {"mimeType": "image/png", "data": "   "},
        ):
            r_gem = requests.Response()
            r_gem.status_code = 200
            r_gem.headers["Content-Type"] = "application/json"
            r_gem._content = json.dumps(
                {"candidates": [{"finishReason": "BLOCKED", "content": {"parts": [{"inlineData": bad_inline}]}}]}
            ).encode("utf-8")
            with patch.object(be_gem, "_safe_send", return_value=r_gem):
                with self.assertRaises(CloudAPIError) as cm_g:
                    be_gem._run_gemini_native(
                        "https://generativelanguage.googleapis.com/v1beta",
                        "AIzaTest",
                        task_c,
                        "draw",
                        [],
                        allow_loopback=False,
                        cancel_event=None,
                    )
            self.assertEqual(cm_g.exception.category, "safety")

        # R3-021: Reject dot-segment task_id/prompt_id and unsafe model paths in _run_bfl_or_fal
        for bad_id in (".", "..", "a/b", "a?b=1", "a#frag", "a%2fb", "bad\x00id"):
            with self.assertRaises(CloudAPIError) as cm_ds:
                CloudRefBackend._build_dashscope_poll_url(
                    "https://dashscope.aliyuncs.com/api/v1/services/aigc/text2image/image-synthesis",
                    bad_id,
                )
            self.assertEqual(cm_ds.exception.category, "relay")
            self.assertTrue(cm_ds.exception.billed_or_submitted)

        r_bad_pid = requests.Response()
        r_bad_pid.status_code = 200
        r_bad_pid.headers["Content-Type"] = "application/json"
        r_bad_pid._content = b'{"prompt_id":".."}'
        with patch.object(be_comfy, "_safe_send", return_value=r_bad_pid):
            with self.assertRaises(CloudAPIError) as cm_pid:
                be_comfy._run_comfyui(
                    "https://comfy1.example.com",
                    "",
                    task_c,
                    "test",
                    42,
                    allow_loopback=False,
                    cancel_event=None,
                    progress_cb=None,
                )
        self.assertEqual(cm_pid.exception.category, "relay")
        self.assertTrue(cm_pid.exception.billed_or_submitted)

        for proto_bf, bad_m in (
            ("fal_flux", "/fal-ai/flux?admin=1"),
            ("bfl_flux", "/v1/flux-pro/../admin"),
            ("fal_flux", "//evil.example/flux"),
            ("bfl_flux", "flux#frag"),
        ):
            be_bf = CloudRefBackend(
                {
                    "cloud_api_base": "https://queue.fal.run",
                    "cloud_api_key": "k",
                    "cloud_model": bad_m,
                    "cloud_protocol": proto_bf,
                }
            )
            with self.assertRaises(CloudAPIError) as cm_bf:
                be_bf._run_bfl_or_fal(
                    proto_bf,
                    "https://queue.fal.run",
                    "k",
                    task_c,
                    "draw",
                    [],
                    allow_loopback=False,
                    cancel_event=None,
                    progress_cb=None,
                )
            self.assertEqual(cm_bf.exception.category, "config")

        # R3-027: build_comfyui_url collapses leading // without dropping first path segment
        self.assertEqual(
            cip.build_comfyui_url("http://127.0.0.1:8188/prompt", "//view?filename=a.png"),
            "http://127.0.0.1:8188/view?filename=a.png",
        )
        self.assertEqual(
            cip.build_comfyui_url("http://127.0.0.1:8188/prompt", "//history/123"),
            "http://127.0.0.1:8188/history/123",
        )

    def test_r4_pkg02_backends_regressions(self) -> None:
        from app.backends import same_credential_domain

        task_c = self._task([])

        # R4-007: Expanded multi-tenant hosting and multi-label ccTLD denylists in same_credential_domain
        cross_tenant_pairs = (
            ("https://a.azurefd.net/v1", "https://b.azurefd.net/v1"),
            ("https://a.azureedge.net/v1", "https://b.azureedge.net/v1"),
            ("https://a.ngrok.dev/v1", "https://b.ngrok.dev/v1"),
            ("https://a.ngrok.pro/v1", "https://b.ngrok.pro/v1"),
            ("https://a.qcloud.com/v1", "https://b.qcloud.com/v1"),
            ("https://a.ondigitalocean.app/v1", "https://b.ondigitalocean.app/v1"),
            ("https://a.googleusercontent.com/v1", "https://b.googleusercontent.com/v1"),
            ("https://a.com.my/v1", "https://b.com.my/v1"),
            ("https://a.com.ph/v1", "https://b.com.ph/v1"),
            ("https://a.com.eg/v1", "https://b.com.eg/v1"),
            ("https://a.co.ke/v1", "https://b.co.ke/v1"),
        )
        for u1, u2 in cross_tenant_pairs:
            self.assertFalse(same_credential_domain(u1, u2), msg=f"Must isolate {u1} vs {u2}")
        self.assertTrue(same_credential_domain("https://api.example.com/v1", "https://backup.example.com/v1"))
        self.assertTrue(same_credential_domain("https://api.shop.com.my/v1", "https://backup.shop.com.my/v1"))

        # R4-013: _run_gemini_native validates model path segment when exact_url=False (and skips when exact_url=True)
        for bad_gm in ("../../v1/other?key=evil#frag", "models/..", "gemini/sub", "gemini%2fbad", "gemini\x00", "models/"):
            be_bad_g = CloudRefBackend(
                {
                    "cloud_api_base": "https://generativelanguage.googleapis.com/v1beta",
                    "cloud_api_key": "AIzaTest",
                    "cloud_model": bad_gm,
                    "cloud_protocol": "gemini_native",
                }
            )
            with self.assertRaises(CloudAPIError) as cm_gm:
                be_bad_g._run_gemini_native(
                    "https://generativelanguage.googleapis.com/v1beta",
                    "AIzaTest",
                    task_c,
                    "draw",
                    [],
                    allow_loopback=False,
                    cancel_event=None,
                )
            self.assertEqual(cm_gm.exception.category, "config")

        be_exact_g = CloudRefBackend(
            {
                "cloud_api_base": "https://proxy.example.com/custom/generate",
                "cloud_api_key": "AIzaTest",
                "cloud_model": "vendor/gemini?v=2",
                "cloud_protocol": "gemini_native",
                "cloud_exact_url": True,
            }
        )
        seen_exact_urls: list[str] = []

        def _ok_gemini_send(method: str, url: str, **_kw: Any) -> requests.Response:
            del method
            seen_exact_urls.append(url)
            r = requests.Response()
            r.status_code = 200
            r.headers["Content-Type"] = "application/json"
            r._content = json.dumps(
                {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": self.mock.out_b64}}]}}]}
            ).encode("utf-8")
            return r

        with patch.object(be_exact_g, "_safe_send", side_effect=_ok_gemini_send):
            be_exact_g._run_gemini_native(
                "https://proxy.example.com/custom/generate",
                "AIzaTest",
                task_c,
                "draw",
                [],
                allow_loopback=False,
                cancel_event=None,
            )
        self.assertEqual(seen_exact_urls, ["https://proxy.example.com/custom/generate"])

        # R4-038: _run_openai_edits does NOT run JSON or image[]->image fallback on billing/safety/auth/rate_limit errors
        ref1 = _make_png(self.tmp_dir / "r4_ref1.png")
        ref2 = _make_png(self.tmp_dir / "r4_ref2.png")
        be_ed = CloudRefBackend(
            {
                "cloud_api_base": "https://relay.example.com/v1",
                "cloud_api_key": "sk-test",
                "cloud_model": "gpt-image-1",
                "cloud_protocol": "openai_edits",
            }
        )
        no_fb_cases = (
            ("billing", {"error": {"code": "insufficient_quota", "message": "expected application/json: insufficient_quota"}}),
            ("safety", {"error": {"code": "content_policy_violation", "message": "content_policy_violation; expected json"}}),
            ("auth", {"error": {"code": "invalid_api_key", "message": "invalid_api_key; expected application/json"}}),
            ("rate_limit", {"error": {"code": "rate_limit_exceeded", "message": "rate_limit_exceeded for field image[]"}}),
        )
        for exp_cat, err_body in no_fb_cases:
            sent_modes: list[Any] = []

            def _send_err(method: str, url: str, _eb: dict[str, Any] = err_body, _sm: list[Any] = sent_modes, **kw: Any) -> requests.Response:
                del method, url
                _sm.append([f[0] for f in kw["files"]] if "files" in kw else "json")
                r = requests.Response()
                r.status_code = 400
                r.headers["Content-Type"] = "application/json"
                r._content = json.dumps(_eb).encode("utf-8")
                return r

            with patch.object(be_ed, "_safe_send", side_effect=_send_err):
                with self.assertRaises(CloudAPIError) as cm_nf:
                    be_ed._run_openai_edits(
                        "https://relay.example.com/v1",
                        "sk-test",
                        task_c,
                        "edit",
                        "1024x1024",
                        "high",
                        [ref1, ref2],
                        allow_loopback=False,
                        cancel_event=None,
                    )
            self.assertEqual(cm_nf.exception.category, exp_cat)
            self.assertEqual(sent_modes, [["image[]", "image[]"]], msg=f"Must not fallback on {exp_cat}")

        # R4-039: generate_image rejects stub STOP candidates (text/plain empty or image/svg+xml) alongside IMAGE_SAFETY
        for stub_inline in (
            {"mimeType": "text/plain", "data": ""},
            {"mimeType": "image/svg+xml", "data": "PHN2Zz48L3N2Zz4="},
        ):
            be_chat = CloudRefBackend(
                {
                    "cloud_api_base": "https://relay.example.com/v1",
                    "cloud_api_key": "sk-test",
                    "cloud_model": "gemini-2.5-flash-image",
                    "cloud_protocol": "openai_chat",
                }
            )
            stub_payload = {
                "choices": [{"message": {"content": f"data:image/png;base64,{self.mock.out_b64}"}}],
                "candidates": [
                    {"finishReason": "STOP", "content": {"parts": [{"inlineData": stub_inline}]}},
                    {"finishReason": "IMAGE_SAFETY", "content": {"parts": []}},
                ],
            }
            raw_stub = json.dumps(stub_payload).encode("utf-8")
            out_blocked = self.tmp_dir / f"r4_stub_{stub_inline['mimeType'].replace('/', '_').replace('+', '_')}.png"
            with patch.object(
                be_chat,
                "_run_openai_chat",
                return_value=(raw_stub, "application/json", stub_payload, {"Content-Type": "application/json"}, {}),
            ):
                with self.assertRaises(CloudAPIError) as cm_stub:
                    be_chat.generate_image(task_c, out_blocked)
            self.assertEqual(cm_stub.exception.category, "safety")
            self.assertFalse(out_blocked.exists())

        # R4-042: _run_bfl_or_fal allows custom/empty model names when exact_url=True
        for proto_ex, custom_m in (("fal_flux", "vendor/flux?v=2"), ("bfl_flux", "vendor/flux?v=2"), ("bfl_flux", "")):
            be_ex = CloudRefBackend(
                {
                    "cloud_api_base": "https://proxy.example.com/fixed-endpoint",
                    "cloud_api_key": "k",
                    "cloud_model": custom_m,
                    "cloud_protocol": proto_ex,
                    "cloud_exact_url": True,
                }
            )
            seen_bf_urls: list[str] = []

            def _ok_bf_send(method: str, url: str, _su: list[str] = seen_bf_urls, **_kw: Any) -> requests.Response:
                del method
                _su.append(url)
                r = requests.Response()
                r.status_code = 200
                r.headers["Content-Type"] = "application/json"
                r._content = json.dumps({"images": [{"url": f"data:image/png;base64,{self.mock.out_b64}"}]}).encode("utf-8")
                return r

            with patch.object(be_ex, "_safe_send", side_effect=_ok_bf_send):
                be_ex._run_bfl_or_fal(
                    proto_ex,
                    "https://proxy.example.com/fixed-endpoint",
                    "k",
                    task_c,
                    "draw",
                    [],
                    allow_loopback=False,
                    cancel_event=None,
                    progress_cb=None,
                )
            self.assertEqual(seen_bf_urls, ["https://proxy.example.com/fixed-endpoint"])

    def test_r5_pkg02_backends_regressions(self) -> None:
        from app.backends import same_credential_domain

        task_c = self._task([])
        ref1 = _make_png(self.tmp_dir / "r5_ref1.png")
        ref2 = _make_png(self.tmp_dir / "r5_ref2.png")

        # R5-035: same_credential_domain blocks Azure multi-tenant suffixes and sibling ccTLDs
        for u1, u2 in (
            ("https://a.openai.azure.com/v1", "https://b.openai.azure.com/v1"),
            ("https://a.azure-api.net/v1", "https://b.azure-api.net/v1"),
            ("https://a.org.my/v1", "https://b.org.my/v1"),
            ("https://a.net.my/v1", "https://b.net.my/v1"),
            ("https://a.net.ph/v1", "https://b.net.ph/v1"),
            ("https://a.org.ph/v1", "https://b.org.ph/v1"),
            ("https://a.edu.eg/v1", "https://b.edu.eg/v1"),
            ("https://a.or.ke/v1", "https://b.or.ke/v1"),
        ):
            self.assertFalse(same_credential_domain(u1, u2), msg=f"Must isolate {u1} vs {u2}")
        self.assertTrue(same_credential_domain("https://a.openai.azure.com/v1", "https://a.openai.azure.com/v2"))
        self.assertTrue(same_credential_domain("https://api.orgA.org.my/v1", "https://bak.orgA.org.my/v1"))

        # R5-004 (sites 6 & 7): _run_dashscope_image and _run_comfyui reject boolean/non-string task_id/prompt_id
        be_ds = CloudRefBackend(
            {
                "cloud_api_base": "https://dashscope.aliyuncs.com/api/v1",
                "cloud_api_key": "sk-ds",
                "cloud_model": "wanx2.1-t2i-turbo",
                "cloud_protocol": "dashscope_image",
            }
        )
        r_ds_bool = requests.Response()
        r_ds_bool.status_code = 200
        r_ds_bool.headers["Content-Type"] = "application/json"
        r_ds_bool._content = json.dumps({"output": {"task_id": True}}).encode("utf-8")
        with (
            patch.object(be_ds, "_safe_send", return_value=r_ds_bool),
            patch.object(be_ds, "_poll_async_image", side_effect=AssertionError("must not poll True task_id")),
        ):
            be_ds._run_dashscope_image(
                "https://dashscope.aliyuncs.com/api/v1",
                "sk-ds",
                task_c,
                "draw",
                "1024*1024",
                [],
                allow_loopback=False,
                cancel_event=None,
                progress_cb=None,
            )

        r_ds_fb = requests.Response()
        r_ds_fb.status_code = 200
        r_ds_fb.headers["Content-Type"] = "application/json"
        r_ds_fb._content = json.dumps({"output": {"task_id": True}, "task_id": "real_ds_img_1"}).encode("utf-8")
        polled_ds_urls: list[str] = []
        with (
            patch.object(be_ds, "_safe_send", return_value=r_ds_fb),
            patch.object(
                be_ds,
                "_poll_async_image",
                side_effect=lambda u, *a, **k: (
                    polled_ds_urls.append(u),
                    {"bytes": b"{}", "ctype": "application/json", "payload": {}, "headers": {}, "traces": {}},
                )[1],
            ),
        ):
            be_ds._run_dashscope_image(
                "https://dashscope.aliyuncs.com/api/v1",
                "sk-ds",
                task_c,
                "draw",
                "1024*1024",
                [],
                allow_loopback=False,
                cancel_event=None,
                progress_cb=None,
            )
        self.assertEqual(len(polled_ds_urls), 1)
        self.assertTrue(polled_ds_urls[0].endswith("/tasks/real_ds_img_1"))

        be_cf = CloudRefBackend(
            {
                "cloud_api_base": "http://127.0.0.1:8188",
                "cloud_api_key": "",
                "cloud_model": "model.safetensors",
                "cloud_protocol": "comfyui",
            }
        )
        r_cf_bool = requests.Response()
        r_cf_bool.status_code = 200
        r_cf_bool.headers["Content-Type"] = "application/json"
        r_cf_bool._content = json.dumps({"prompt_id": True}).encode("utf-8")
        with (
            patch.object(be_cf, "_safe_send", return_value=r_cf_bool),
            patch("app.cloud_http.request_with_policy", side_effect=AssertionError("must not poll /history/True")),
        ):
            be_cf._run_comfyui(
                "http://127.0.0.1:8188",
                "",
                task_c,
                "draw",
                42,
                allow_loopback=True,
                cancel_event=None,
                progress_cb=None,
            )

        # R5-006: generate_image does NOT forward primary cloud_custom_headers to unrelated backup host
        be_fo = CloudRefBackend(
            {
                "cloud_api_base": "https://primary.example.com/v1",
                "cloud_backup_base": "https://unrelated-backup.other.net/v1",
                "cloud_api_key": "sk-primary-secret",
                "cloud_backup_api_key": "sk-backup-secret",
                "cloud_model": "gpt-image-1",
                "cloud_protocol": "openai_generations",
                "cloud_custom_headers": {
                    "X-Tenant-Id": "secret-tenant-A",
                    "Ocp-Apim-Subscription-Key": "azure-sub-key-1234",
                },
            }
        )
        seen_fo: list[tuple[str, dict[str, str]]] = []

        def _fake_fo_send(method: str, url: str, **kw: Any) -> requests.Response:
            del method
            hdrs = dict(kw.get("headers") or {})
            seen_fo.append((url, hdrs))
            r = requests.Response()
            r.headers["Content-Type"] = "application/json"
            if "primary.example.com" in url:
                r.status_code = 429
                r._content = json.dumps({"error": {"code": "insufficient_quota", "message": "quota exceeded"}}).encode("utf-8")
            else:
                r.status_code = 200
                r._content = json.dumps({"data": [{"b64_json": self.mock.out_b64}]}).encode("utf-8")
            return r

        out_fo = self.tmp_dir / "r5_failover.png"
        with (
            patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            patch.object(be_fo, "_safe_send", side_effect=_fake_fo_send),
        ):
            be_fo.generate_image(task_c, out_fo)
        self.assertEqual(len(seen_fo), 2)
        self.assertIn("primary.example.com", seen_fo[0][0])
        self.assertEqual(seen_fo[0][1].get("X-Tenant-Id"), "secret-tenant-A")
        self.assertEqual(seen_fo[0][1].get("Ocp-Apim-Subscription-Key"), "azure-sub-key-1234")
        self.assertIn("unrelated-backup.other.net", seen_fo[1][0])
        self.assertEqual(seen_fo[1][1].get("Authorization"), "Bearer sk-backup-secret")
        self.assertNotIn("X-Tenant-Id", seen_fo[1][1])
        self.assertNotIn("Ocp-Apim-Subscription-Key", seen_fo[1][1])

        # R5-008: OpenAI edits/generations/chat do NOT strip optional params on billing/safety 400 errors
        be_ed = CloudRefBackend(
            {
                "cloud_api_base": "https://relay.example.com/v1",
                "cloud_api_key": "sk-test",
                "cloud_model": "gpt-image-1",
                "cloud_protocol": "openai_edits",
            }
        )
        for exp_cat, err_body in (
            ("billing", {"error": {"code": "insufficient_quota", "message": "quality is not supported (insufficient_quota)"}}),
            ("safety", {"error": {"code": "content_policy_violation", "message": "quality is not supported (content_policy_violation)"}}),
        ):
            ed_calls: list[int] = []

            def _send_ed_block(method: str, url: str, _eb: dict[str, Any] = err_body, _c: list[int] = ed_calls, **_kw: Any) -> requests.Response:
                del method, url
                _c.append(1)
                r = requests.Response()
                r.status_code = 400
                r.headers["Content-Type"] = "application/json"
                r._content = json.dumps(_eb).encode("utf-8")
                return r

            with patch.object(be_ed, "_safe_send", side_effect=_send_ed_block):
                with self.assertRaises(CloudAPIError) as cm_e8:
                    be_ed._run_openai_edits(
                        "https://relay.example.com/v1", "sk-test", task_c, "edit", "1024x1024", "high", [ref1],
                        allow_loopback=False, cancel_event=None,
                    )
            self.assertEqual(cm_e8.exception.category, exp_cat)
            self.assertEqual(len(ed_calls), 1)

        be_gen = CloudRefBackend(
            {
                "cloud_api_base": "https://relay.example.com/v1",
                "cloud_api_key": "sk-test",
                "cloud_model": "gpt-image-1",
                "cloud_protocol": "openai_generations",
            }
        )
        gen_calls: list[int] = []

        def _send_gen_block(method: str, url: str, **_kw: Any) -> requests.Response:
            del method, url
            gen_calls.append(1)
            r = requests.Response()
            r.status_code = 400
            r.headers["Content-Type"] = "application/json"
            r._content = json.dumps({"error": {"code": "insufficient_quota", "message": "quality is not supported"}}).encode("utf-8")
            return r

        with patch.object(be_gen, "_safe_send", side_effect=_send_gen_block):
            with self.assertRaises(CloudAPIError) as cm_g8:
                be_gen._run_openai_generations(
                    "https://relay.example.com/v1", "sk-test", task_c, "draw", "1024x1024", "high", [],
                    allow_loopback=False, cancel_event=None,
                )
        self.assertEqual(cm_g8.exception.category, "billing")
        self.assertEqual(len(gen_calls), 1)

        be_or = CloudRefBackend(
            {
                "cloud_api_base": "https://openrouter.ai/api/v1",
                "cloud_api_key": "sk-or",
                "cloud_model": "google/gemini-2.5-flash-image",
                "cloud_protocol": "openai_chat",
            }
        )
        chat_calls: list[int] = []

        def _send_chat_block(method: str, url: str, **_kw: Any) -> requests.Response:
            del method, url
            chat_calls.append(1)
            r = requests.Response()
            r.status_code = 400
            r.headers["Content-Type"] = "application/json"
            r._content = json.dumps({"error": {"code": "insufficient_quota", "message": "modalities is not supported"}}).encode("utf-8")
            return r

        with patch.object(be_or, "_safe_send", side_effect=_send_chat_block):
            with self.assertRaises(CloudAPIError) as cm_c8:
                be_or._run_openai_chat(
                    "https://openrouter.ai/api/v1", "sk-or", task_c, "draw", [],
                    allow_loopback=False, cancel_event=None,
                )
        self.assertEqual(cm_c8.exception.category, "billing")
        self.assertEqual(len(chat_calls), 1)

        # R5-029: _run_openai_edits blocks 415 JSON fallback on non-fallback categories, allows genuine 415 fallback
        for exp_cat, hdrs_415, body_415 in (
            ("billing", {"Content-Type": "application/json"}, {"error": {"code": "insufficient_quota", "message": "quota exceeded"}}),
            ("safety", {"Content-Type": "application/json"}, {"error": {"code": "content_policy_violation", "message": "blocked"}}),
            ("auth", {"Content-Type": "application/json"}, {"error": {"code": "invalid_api_key", "message": "bad key"}}),
            ("rate_limit", {"Content-Type": "application/json"}, {"error": {"code": "rate_limit_exceeded", "message": "too many requests"}}),
            ("network", {"Content-Type": "application/json", "cf-mitigated": "challenge"}, {"error": {"message": "challenge"}}),
        ):
            modes_415: list[str] = []

            def _send_415_block(
                method: str,
                url: str,
                _h: dict[str, str] = hdrs_415,
                _b: dict[str, Any] = body_415,
                _m: list[str] = modes_415,
                **kw: Any,
            ) -> requests.Response:
                del method, url
                _m.append("multipart" if "files" in kw else "json")
                r = requests.Response()
                r.status_code = 415
                for hk, hv in _h.items():
                    r.headers[hk] = hv
                r._content = json.dumps(_b).encode("utf-8")
                return r

            with patch.object(be_ed, "_safe_send", side_effect=_send_415_block):
                with self.assertRaises(CloudAPIError) as cm_415:
                    be_ed._run_openai_edits(
                        "https://relay.example.com/v1", "sk-test", task_c, "edit", "1024x1024", "high", [ref1, ref2],
                        allow_loopback=False, cancel_event=None,
                    )
            self.assertEqual(cm_415.exception.category, exp_cat)
            self.assertEqual(modes_415, ["multipart"], msg=f"415 {exp_cat} must not double-submit JSON")

        modes_415_ok: list[str] = []

        def _send_415_ok(method: str, url: str, **kw: Any) -> requests.Response:
            del method, url
            mode = "multipart" if "files" in kw else "json"
            modes_415_ok.append(mode)
            r = requests.Response()
            r.headers["Content-Type"] = "application/json"
            if mode == "multipart":
                r.status_code = 415
                r._content = json.dumps({"error": {"message": "Unsupported Media Type"}}).encode("utf-8")
            else:
                r.status_code = 200
                r._content = json.dumps({"data": [{"b64_json": self.mock.out_b64}]}).encode("utf-8")
            return r

        with patch.object(be_ed, "_safe_send", side_effect=_send_415_ok):
            be_ed._run_openai_edits(
                "https://relay.example.com/v1", "sk-test", task_c, "edit", "1024x1024", "high", [ref1],
                allow_loopback=False, cancel_event=None,
            )
        self.assertEqual(modes_415_ok, ["multipart", "json"])

        # R5-010: generate_image rejects RECITATION and BLOCKED Gemini finishReason
        for fr in ("RECITATION", "BLOCKED"):
            be_fr = CloudRefBackend(
                {
                    "cloud_api_base": "https://relay.example.com/v1",
                    "cloud_api_key": "sk-test",
                    "cloud_model": "gemini-2.5-flash-image",
                    "cloud_protocol": "openai_chat",
                }
            )
            fr_payload = {
                "choices": [{"message": {"content": f"data:image/png;base64,{self.mock.out_b64}"}}],
                "candidates": [{"finishReason": fr, "content": {"parts": []}}],
            }
            raw_fr = json.dumps(fr_payload).encode("utf-8")
            out_fr = self.tmp_dir / f"r5_fr_{fr}.png"
            with (
                patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
                patch.object(
                    be_fr,
                    "_run_openai_chat",
                    return_value=(raw_fr, "application/json", fr_payload, {"Content-Type": "application/json"}, {}),
                ),
            ):
                with self.assertRaises(CloudAPIError) as cm_fr:
                    be_fr.generate_image(task_c, out_fr)
            self.assertEqual(cm_fr.exception.category, "safety")
            self.assertFalse(out_fr.exists())


if __name__ == "__main__":
    unittest.main()

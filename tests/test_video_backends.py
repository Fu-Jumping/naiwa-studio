from __future__ import annotations

import base64
import io
import json
import re
import shutil
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import requests
from PIL import Image

from app.backends import _resolve_safe_public_ips
from app.presets_loader import load_presets
from app.prompt_compiler import compile_video_prompt
from app.video_backends import (
    DashScopeWanAdapter,
    MiniMaxVideoAdapter,
    OpenAIVideoAdapter,
    VALID_VIDEO_MODES,
    VideoGenRequest,
    VolcSeedanceAdapter,
    _parse_openai_size,
    _resolution_ratio_to_dashscope_size,
    compute_poll_timeout_sec,
    create_video_backend,
    download_video_safely,
    estimate_video_cost,
    load_video_models_catalog,
    normalize_video_error,
    prepare_video_init_image_b64,
    test_video_connection,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PHOSPHOR_CSS = REPO_ROOT / "app" / "web" / "vendor" / "phosphor" / "regular" / "style.css"
FAKE_MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41" + b"\x00" * 64


class _MockVideoServer:
    """Thread-safe loopback mock server capturing requests for all 4 cloud video APIs."""

    def __init__(self) -> None:
        self.requests_log: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.poll_counts: dict[str, int] = {}
        self.deleted_tasks: list[str] = []
        self.force_401 = False
        self.openai_return_direct_url = False
        self.openai_reject_multipart_t2v = False
        self.direct_video_url = ""
        self.redir_target_url = ""
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> "_MockVideoServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)

    def _record(self, method: str, path: str, query: str, headers: dict[str, str], body: bytes) -> None:
        with self.lock:
            self.requests_log.append(
                {
                    "method": method,
                    "path": path,
                    "query": query,
                    "headers": {k.lower(): v for k, v in headers.items()},
                    "body": body,
                }
            )

    def _next_poll(self, key: str) -> int:
        with self.lock:
            cnt = self.poll_counts.get(key, 0) + 1
            self.poll_counts[key] = cnt
            return cnt

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_bytes(self, code: int, data: bytes, ctype: str = "video/mp4") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length") or "0")
                return self.rfile.read(length) if length > 0 else b""

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                outer._record("GET", parsed.path, parsed.query, dict(self.headers), b"")
                if outer.force_401:
                    self._send_json(401, {"message": "invalid_api_key"})
                    return

                # Fake media endpoint
                if parsed.path == "/media/ok.mp4":
                    self._send_bytes(200, FAKE_MP4)
                    return
                if parsed.path == "/media/html":
                    self._send_bytes(200, b"<html>error</html>", "text/html")
                    return
                if parsed.path == "/media/json":
                    self._send_json(200, {"error": "not a video"})
                    return
                if parsed.path == "/media/text":
                    self._send_bytes(200, b"error text", "text/plain; charset=utf-8")
                    return
                if parsed.path == "/media/redir-no-loc":
                    self.send_response(302)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if parsed.path == "/media/redir-loop":
                    self.send_response(302)
                    self.send_header("Location", f"{outer.base}/media/redir-loop")
                    self.end_headers()
                    return
                if parsed.path == "/media/empty.mp4":
                    self._send_bytes(200, b"")
                    return
                if parsed.path == "/media/big.mp4":
                    self._send_bytes(200, b"x" * 2048)
                    return
                if parsed.path == "/media/redir-cross":
                    self.send_response(302)
                    self.send_header("Location", outer.redir_target_url)
                    self.end_headers()
                    return

                # DashScope
                if parsed.path == "/api/v1/tasks/naiwa-connectivity-probe":
                    self._send_json(404, {"code": "TaskNotFound", "message": "not found"})
                    return
                if parsed.path.startswith("/api/v1/tasks/"):
                    cnt = outer._next_poll(parsed.path)
                    if cnt == 1:
                        self._send_json(200, {"output": {"task_status": "RUNNING"}})
                    else:
                        self._send_json(
                            200,
                            {"output": {"task_status": "SUCCEEDED", "video_url": f"{outer.base}/media/ok.mp4"}},
                        )
                    return

                # MiniMax V2
                if parsed.path == "/v2/query/video_generation/naiwa_probe":
                    self._send_json(404, {"base_resp": {"status_code": 2013, "status_msg": "task not found"}})
                    return
                if parsed.path.startswith("/v2/query/video_generation/"):
                    cnt = outer._next_poll(parsed.path)
                    if cnt == 1:
                        self._send_json(200, {"task": {"status": "running"}})
                    else:
                        self._send_json(
                            200,
                            {"task": {"status": "succeeded", "content": {"url": f"{outer.base}/media/ok.mp4"}}},
                        )
                    return

                # MiniMax V1
                if parsed.path == "/v1/query/video_generation":
                    qs = urllib.parse.parse_qs(parsed.query)
                    tid = (qs.get("task_id") or [""])[0]
                    if tid == "naiwa_probe":
                        self._send_json(200, {"base_resp": {"status_code": 0}, "status": "Fail"})
                        return
                    cnt = outer._next_poll(tid)
                    if cnt == 1:
                        self._send_json(200, {"base_resp": {"status_code": 0}, "status": "Processing"})
                    else:
                        self._send_json(200, {"base_resp": {"status_code": 0}, "status": "Success", "file_id": "file-v1-99"})
                    return
                if parsed.path == "/v1/files/retrieve":
                    self._send_json(
                        200,
                        {"base_resp": {"status_code": 0}, "file": {"download_url": f"{outer.base}/media/ok.mp4"}},
                    )
                    return

                # Volcengine Ark
                if parsed.path == "/api/v3/contents/generations/tasks":
                    self._send_json(200, {"items": []})
                    return
                if parsed.path.startswith("/api/v3/contents/generations/tasks/"):
                    tid = parsed.path.rsplit("/", 1)[-1]
                    if tid == "volc-cancel":
                        self._send_json(200, {"status": "running"})
                        return
                    cnt = outer._next_poll(tid)
                    if cnt == 1:
                        self._send_json(200, {"status": "queued"})
                    else:
                        self._send_json(
                            200,
                            {"status": "succeeded", "content": {"video_url": f"{outer.base}/media/ok.mp4"}},
                        )
                    return

                # OpenAI /v1/videos
                if parsed.path == "/v1/models":
                    self._send_json(200, {"data": [{"id": "sora-2"}]})
                    return
                if parsed.path == "/v1/videos/oai-1/content":
                    auth = self.headers.get("Authorization") or ""
                    if not auth.startswith("Bearer "):
                        self._send_json(401, {"error": {"message": "missing auth"}})
                        return
                    self._send_bytes(200, FAKE_MP4)
                    return
                if parsed.path.startswith("/v1/videos/"):
                    cnt = outer._next_poll(parsed.path)
                    if cnt == 1:
                        self._send_json(200, {"status": "in_progress", "progress": 40})
                    elif outer.openai_return_direct_url:
                        self._send_json(200, {"status": "completed", "video_url": outer.direct_video_url})
                    else:
                        self._send_json(200, {"status": "completed", "progress": 100})
                    return

                self._send_json(404, {"message": f"unknown path {parsed.path}"})

            def do_POST(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                body = self._read_body()
                outer._record("POST", parsed.path, parsed.query, dict(self.headers), body)
                if outer.force_401:
                    self._send_json(401, {"message": "unauthorized"})
                    return

                if parsed.path in (
                    "/api/v1/services/aigc/video-generation/video-synthesis",
                    "/api/v1/services/aigc/image2video/video-synthesis",
                ):
                    self._send_json(200, {"output": {"task_id": "ds-task-1", "task_status": "PENDING"}})
                    return
                if parsed.path == "/v2/video_generation":
                    self._send_json(200, {"task_id": "mm-v2-1"})
                    return
                if parsed.path == "/v1/video_generation":
                    self._send_json(200, {"base_resp": {"status_code": 0}, "task_id": "mm-v1-1"})
                    return
                if parsed.path == "/api/v3/contents/generations/tasks":
                    payload = json.loads(body.decode("utf-8"))
                    tid = "volc-cancel" if "cancel-me" in json.dumps(payload) else "volc-1"
                    self._send_json(200, {"id": tid})
                    return
                if parsed.path == "/v1/videos":
                    ctype = (self.headers.get("Content-Type") or "").lower()
                    if outer.openai_reject_multipart_t2v and "multipart/form-data" in ctype and b"input_reference" not in body:
                        self._send_json(415, {"error": {"message": "unsupported media type"}})
                        return
                    self._send_json(200, {"id": "oai-1", "status": "queued"})
                    return

                self._send_json(404, {"message": f"unknown POST {parsed.path}"})

            def do_DELETE(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                outer._record("DELETE", parsed.path, parsed.query, dict(self.headers), b"")
                if parsed.path.startswith("/api/v3/contents/generations/tasks/"):
                    tid = parsed.path.rsplit("/", 1)[-1]
                    with outer.lock:
                        outer.deleted_tasks.append(tid)
                    self._send_json(200, {"deleted": True})
                    return
                self._send_json(404, {"message": "not found"})

        return Handler


class TestVideoCatalogAndCost(unittest.TestCase):
    def test_video_models_catalog_integrity(self) -> None:
        cat = load_video_models_catalog(REPO_ROOT)
        self.assertEqual(cat.get("schema_version"), "2.0")
        providers = cat.get("providers") or []
        provider_ids = [p["id"] for p in providers]
        self.assertEqual(provider_ids, ["dashscope_wan", "minimax_video", "volc_seedance", "openai_video"])

        phosphor_icons = set(re.findall(r"\.ph\.(ph-[a-z0-9-]+):before", PHOSPHOR_CSS.read_text(encoding="utf-8")))
        all_models: dict[str, set[str]] = {}
        for p in providers:
            models = p.get("models") or []
            self.assertGreaterEqual(len(models), 2)
            mids = [m["id"] for m in models]
            self.assertEqual(len(mids), len(set(mids)), f"Duplicate model ids in {p['id']}")
            all_models[p["id"]] = set(mids)
            self.assertIn(p["default_model"], all_models[p["id"]])
            for m in models:
                self.assertTrue(set(m["modes"]).issubset(VALID_VIDEO_MODES))
                self.assertLessEqual(int(m["min_duration"]), int(m["default_duration"]))
                self.assertLessEqual(int(m["default_duration"]), int(m["max_duration"]))
                self.assertIn(m["default_resolution"], m["resolutions"])
                if "allowed_durations" in m:
                    self.assertIn(m["default_duration"], m["allowed_durations"])

        motions = cat.get("motion_presets") or []
        self.assertEqual(len(motions), 8)
        motion_ids = [m["id"] for m in motions]
        self.assertEqual(len(motion_ids), len(set(motion_ids)))
        for mp in motions:
            self.assertIn(mp.get("icon"), phosphor_icons, f"Invalid icon {mp.get('icon')} in {mp.get('id')}")
            if mp.get("hand_use") != "none":
                self.assertTrue(str(mp.get("armless_text") or "").strip())
                self.assertTrue(str(mp.get("quadruped_text") or "").strip())

        defaults = cat["defaults"]
        self.assertIn(defaults["provider"], all_models)
        self.assertIn(defaults["model"], all_models[defaults["provider"]])
        self.assertIn(defaults["motion_preset_id"], set(motion_ids))

    def test_cost_estimation_and_timeouts(self) -> None:
        cat = load_video_models_catalog(REPO_ROOT)
        silent = estimate_video_cost(cat, "dashscope_wan", "wan2.6-i2v-flash", 5, "720P", generate_audio=False)
        audio = estimate_video_cost(cat, "dashscope_wan", "wan2.6-i2v-flash", 5, "720P", generate_audio=True)
        self.assertTrue(silent["known"])
        self.assertAlmostEqual(silent["estimated_cny"], 0.75, places=2)
        self.assertAlmostEqual(audio["estimated_cny"], 1.50, places=2)
        self.assertFalse(silent["high_cost_warning"])

        long_est = estimate_video_cost(cat, "dashscope_wan", "happywan", 20, "720P", generate_audio=False)
        self.assertTrue(long_est["high_cost_warning"])
        self.assertAlmostEqual(long_est["estimated_cny"], 12.0, places=2)

        mm_v2 = estimate_video_cost(cat, "minimax_video", "MiniMax-H3-Lite", 10, "480P")
        self.assertEqual(mm_v2["currency"], "USD")
        self.assertAlmostEqual(mm_v2["estimated_amount"], 0.25, places=4)
        self.assertAlmostEqual(mm_v2["estimated_cny"], 1.80, places=2)

        mm_clip = estimate_video_cost(cat, "minimax_video", "MiniMax-Hailuo-02", 6, "512P")
        self.assertEqual(mm_clip["estimated_amount"], 0.10)
        self.assertAlmostEqual(mm_clip["estimated_cny"], 0.72, places=2)

        unknown = estimate_video_cost(cat, "openai_video", "custom-future-model", 16, "720P")
        self.assertFalse(unknown["known"])
        self.assertTrue(unknown["high_cost_warning"])

        self.assertEqual(compute_poll_timeout_sec(5), 600.0)
        self.assertEqual(compute_poll_timeout_sec(15), 900.0)
        self.assertEqual(compute_poll_timeout_sec(30), 1200.0)


class TestVideoAdapters(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.first_img = self.tmp_dir / "first.png"
        self.last_img = self.tmp_dir / "last.png"
        self.rgba_img = self.tmp_dir / "alpha.png"
        Image.new("RGB", (512, 384), (120, 180, 220)).save(self.first_img, "PNG")
        Image.new("RGB", (512, 384), (220, 180, 120)).save(self.last_img, "PNG")
        rgba = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
        rgba.paste((255, 0, 0, 255), (30, 30, 90, 90))
        rgba.save(self.rgba_img, "PNG")
        self.mock = _MockVideoServer().start()
        self.cdn_mock = _MockVideoServer().start()
        self.mock.redir_target_url = f"{self.cdn_mock.base}/media/ok.mp4"

    def tearDown(self) -> None:
        self.cdn_mock.stop()
        self.mock.stop()
        self._tmp.cleanup()

    def test_dashscope_fl2v_kf2v_and_workspace_guard(self) -> None:
        # Workspace domain guard rejects public domains for happywan / wan3.0-video
        for model in ("happywan", "wan3.0-video"):
            for bad_base in ("https://dashscope.aliyuncs.com/api/v1", "https://dashscope-intl.aliyuncs.com/api/v1"):
                adapter = DashScopeWanAdapter({"video_api_base": bad_base, "video_api_key": "test-key", "video_model": model})
                with self.assertRaises(ValueError) as ctx:
                    adapter.validate_request(VideoGenRequest(prompt="眨眼", mode="i2v", first_frame=self.first_img), model)
                self.assertIn("maas.aliyuncs.com", str(ctx.exception))

        # wan2.7-i2v FL2V uses official unified input.media schema (no img_url / task_type="kf2v")
        adapter = create_video_backend(
            {
                "video_provider": "dashscope_wan",
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_api_key": "ds-secret-1234",
                "video_model": "wan2.7-i2v",
            }
        )
        adapter.poll_interval_min = 0.01
        adapter.poll_interval_max = 0.02
        out_mp4 = self.tmp_dir / "ds_fl2v.mp4"
        res = adapter.generate_video(
            VideoGenRequest(
                prompt="平滑过渡",
                mode="fl2v",
                first_frame=self.first_img,
                last_frame=self.last_img,
                duration_sec=5,
                resolution="720P",
                ratio="16:9",
                negative_prompt="模糊",
            ),
            out_mp4,
        )
        self.assertEqual(res.bytes_size, len(FAKE_MP4))
        post = next(r for r in self.mock.requests_log if r["method"] == "POST")
        self.assertEqual(post["headers"].get("x-dashscope-async"), "enable")
        self.assertEqual(post["path"], "/api/v1/services/aigc/video-generation/video-synthesis")
        body = json.loads(post["body"].decode("utf-8"))
        self.assertNotIn("task_type", body["parameters"])
        self.assertFalse(body["parameters"]["prompt_extend"])
        self.assertEqual(body["parameters"]["resolution"], "720P")
        self.assertEqual(body["parameters"]["ratio"], "16:9")
        self.assertEqual(body["input"]["negative_prompt"], "模糊")
        self.assertNotIn("img_url", body["input"])
        self.assertNotIn("last_frame_url", body["input"])
        self.assertEqual([m["type"] for m in body["input"]["media"]], ["first_frame", "last_frame"])
        self.assertTrue(body["input"]["media"][0]["url"].startswith("data:image/jpeg;base64,"))
        self.assertTrue(body["input"]["media"][1]["url"].startswith("data:image/jpeg;base64,"))

        # wan3.0-video / happywan / wan2.7-r2v also use unified input.media schema
        adapter.submit_task(
            VideoGenRequest(prompt="角色参考", mode="r2v", ref_images=[self.first_img, self.last_img], ratio="9:16"),
            "wan2.7-r2v",
        )
        r2v27_body = json.loads([r for r in self.mock.requests_log if r["method"] == "POST"][-1]["body"].decode("utf-8"))
        self.assertNotIn("reference_urls", r2v27_body["input"])
        self.assertEqual([m["type"] for m in r2v27_body["input"]["media"]], ["reference_image", "reference_image"])
        self.assertEqual(r2v27_body["parameters"]["ratio"], "9:16")

        ws_adapter = DashScopeWanAdapter(
            {
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_api_key": "ds-secret-1234",
                "video_model": "wan3.0-video",
            }
        )
        ws_adapter.submit_task(VideoGenRequest(prompt="文生", mode="t2v", ratio="1:1"), "wan3.0-video")
        w3_body = json.loads([r for r in self.mock.requests_log if r["method"] == "POST"][-1]["body"].decode("utf-8"))
        self.assertNotIn("media", w3_body["input"])
        self.assertEqual(w3_body["parameters"]["resolution"], "720P")
        self.assertEqual(w3_body["parameters"]["ratio"], "1:1")

        ws_adapter.submit_task(
            VideoGenRequest(prompt="过渡", mode="fl2v", first_frame=self.first_img, last_frame=self.last_img),
            "happywan",
        )
        hw_body = json.loads([r for r in self.mock.requests_log if r["method"] == "POST"][-1]["body"].decode("utf-8"))
        self.assertEqual([m["type"] for m in hw_body["input"]["media"]], ["first_frame", "last_frame"])
        self.assertNotIn("task_type", hw_body["parameters"])

        # wan2.6-r2v uses reference_urls + parameters.size (no resolution)
        adapter.submit_task(
            VideoGenRequest(prompt="参考", mode="r2v", ref_images=[self.first_img], resolution="1080P", ratio="9:16"),
            "wan2.6-r2v",
        )
        r2v26_body = json.loads([r for r in self.mock.requests_log if r["method"] == "POST"][-1]["body"].decode("utf-8"))
        self.assertIn("reference_urls", r2v26_body["input"])
        self.assertEqual(r2v26_body["parameters"]["size"], "1080*1920")
        self.assertNotIn("resolution", r2v26_body["parameters"])

        # legacy wan2.6-t2v uses parameters.size (no resolution)
        adapter.submit_task(
            VideoGenRequest(prompt="文生", mode="t2v", resolution="480P", ratio="3:4"),
            "wan2.6-t2v",
        )
        t2v26_body = json.loads([r for r in self.mock.requests_log if r["method"] == "POST"][-1]["body"].decode("utf-8"))
        self.assertEqual(t2v26_body["parameters"]["size"], "544*720")
        self.assertNotIn("resolution", t2v26_body["parameters"])

        # legacy wan2.6-i2v-flash keeps img_url + parameters.resolution
        adapter.submit_task(
            VideoGenRequest(prompt="眨眼", mode="i2v", first_frame=self.first_img, resolution="720P"),
            "wan2.6-i2v-flash",
        )
        i2v26_body = json.loads([r for r in self.mock.requests_log if r["method"] == "POST"][-1]["body"].decode("utf-8"))
        self.assertIn("img_url", i2v26_body["input"])
        self.assertEqual(i2v26_body["parameters"]["resolution"], "720P")

        # wan2.2-kf2v-flash routes to dedicated image2video endpoint
        adapter.submit_task(
            VideoGenRequest(prompt="过渡", mode="fl2v", first_frame=self.first_img, last_frame=self.last_img),
            "wan2.2-kf2v-flash",
        )
        last_post = [r for r in self.mock.requests_log if r["method"] == "POST"][-1]
        self.assertEqual(last_post["path"], "/api/v1/services/aigc/image2video/video-synthesis")
        self.assertEqual(_resolution_ratio_to_dashscope_size("720P", "4:3"), "1088*832")
        self.assertEqual(_resolution_ratio_to_dashscope_size("720P", "adaptive"), "1280*720")

        # Connectivity probe
        ok = test_video_connection({"video_provider": "dashscope_wan", "video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "ds-ok"})
        self.assertTrue(ok["ok"])
        self.mock.force_401 = True
        bad = test_video_connection({"video_provider": "dashscope_wan", "video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "ds-bad"})
        self.assertFalse(bad["ok"])
        self.assertNotIn("ds-bad", bad["message"])

    def test_minimax_v2_and_v1_routing_and_rules(self) -> None:
        adapter = MiniMaxVideoAdapter(
            {"video_api_base": self.mock.base, "video_api_key": "mm-secret-5678", "video_model": "MiniMax-H3-Lite"}
        )
        adapter.poll_interval_min = 0.01
        adapter.poll_interval_max = 0.02

        # Mutual exclusion guard in V2
        with self.assertRaises(ValueError):
            adapter.validate_request(
                VideoGenRequest(
                    prompt="冲突测试",
                    mode="i2v",
                    first_frame=self.first_img,
                    ref_images=[self.last_img],
                ),
                "MiniMax-H3-Lite",
            )

        # V2 r2v with adaptive ratio coerces to concrete ratio
        out_v2 = self.tmp_dir / "mm_v2.mp4"
        res_v2 = adapter.generate_video(
            VideoGenRequest(
                prompt="开心眨眼",
                mode="r2v",
                ref_images=[self.first_img],
                duration_sec=4,
                resolution="480P",
                ratio="adaptive",
            ),
            out_v2,
        )
        self.assertEqual(res_v2.task_id, "mm-v2-1")
        v2_post = next(r for r in self.mock.requests_log if r["path"] == "/v2/video_generation")
        v2_body = json.loads(v2_post["body"].decode("utf-8"))
        self.assertEqual(v2_body["response_format"], "task")
        self.assertNotEqual(v2_body["ratio"], "adaptive")
        self.assertEqual(v2_body["content"][1]["role"], "reference_image")

        # V2 t2v also never sends adaptive ratio
        adapter.submit_task(VideoGenRequest(prompt="纯文生成", mode="t2v", ratio="adaptive"), "MiniMax-H3")
        t2v_post = [r for r in self.mock.requests_log if r["path"] == "/v2/video_generation"][-1]
        self.assertNotEqual(json.loads(t2v_post["body"].decode("utf-8"))["ratio"], "adaptive")

        # V1 auto-routing with files/retrieve
        out_v1 = self.tmp_dir / "mm_v1.mp4"
        res_v1 = adapter.generate_video(
            VideoGenRequest(
                prompt="轻柔晃动",
                mode="i2v",
                first_frame=self.first_img,
                duration_sec=6,
                resolution="512P",
                model="MiniMax-Hailuo-02",
            ),
            out_v1,
        )
        self.assertEqual(res_v1.task_id, "mm-v1-1")
        self.assertTrue(any(r["path"] == "/v1/files/retrieve" for r in self.mock.requests_log))
        self.assertEqual(out_v1.read_bytes(), FAKE_MP4)

    def test_volc_seedance_and_server_cancel(self) -> None:
        adapter = VolcSeedanceAdapter(
            {
                "video_api_base": f"{self.mock.base}/api/v3",
                "video_api_key": "volc-secret-9999",
                "video_model": "doubao-seedance-2-6-flash-261215",
            }
        )
        adapter.poll_interval_min = 0.01
        adapter.poll_interval_max = 0.02

        out_mp4 = self.tmp_dir / "volc.mp4"
        res = adapter.generate_video(
            VideoGenRequest(prompt="点头", mode="i2v", first_frame=self.first_img, duration_sec=5, resolution="720p"),
            out_mp4,
        )
        self.assertEqual(res.bytes_size, len(FAKE_MP4))
        post = next(r for r in self.mock.requests_log if r["method"] == "POST")
        body = json.loads(post["body"].decode("utf-8"))
        self.assertFalse(body["watermark"])
        self.assertTrue(body["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

        # Cancel mid-poll triggers DELETE /contents/generations/tasks/{id}
        cancel_ev = threading.Event()
        def _trigger_cancel() -> None:
            time.sleep(0.05)
            cancel_ev.set()

        t = threading.Thread(target=_trigger_cancel, daemon=True)
        t.start()
        with self.assertRaises(InterruptedError):
            adapter.generate_video(
                VideoGenRequest(prompt="cancel-me", mode="t2v", duration_sec=5),
                self.tmp_dir / "volc_cancel.mp4",
                cancel_event=cancel_ev,
            )
        t.join(timeout=1.0)
        self.assertIn("volc-cancel", self.mock.deleted_tasks)

        self.assertTrue(
            test_video_connection(
                {"video_provider": "volc_seedance", "video_api_base": f"{self.mock.base}/api/v3", "video_api_key": "vk"}
            )["ok"]
        )

    def test_openai_multipart_and_relay_fallback(self) -> None:
        adapter = OpenAIVideoAdapter(
            {"video_api_base": f"{self.mock.base}/v1", "video_api_key": "sk-oai-test-1234", "video_model": "sora-2"}
        )
        adapter.poll_interval_min = 0.01
        adapter.poll_interval_max = 0.02

        out_mp4 = self.tmp_dir / "oai.mp4"
        res = adapter.generate_video(
            VideoGenRequest(prompt="微笑眨眼", mode="i2v", first_frame=self.first_img, duration_sec=4, resolution="720x1280"),
            out_mp4,
        )
        self.assertEqual(res.bytes_size, len(FAKE_MP4))
        post = next(r for r in self.mock.requests_log if r["path"] == "/v1/videos")
        self.assertIn(b'name="seconds"', post["body"])
        self.assertIn(b"\r\n\r\n4\r\n", post["body"])
        # Extract uploaded JPEG and confirm exact dimensions match 720x1280
        start = post["body"].index(b"\xff\xd8\xff")
        end = post["body"].rindex(b"\xff\xd9") + 2
        with Image.open(io.BytesIO(post["body"][start:end])) as uploaded:
            self.assertEqual(uploaded.size, (720, 1280))

        # Verify relay direct URL download does NOT send Bearer auth to a different origin
        self.mock.openai_return_direct_url = True
        self.mock.direct_video_url = f"{self.cdn_mock.base}/media/ok.mp4"
        out_relay = self.tmp_dir / "oai_relay.mp4"
        adapter.generate_video(
            VideoGenRequest(prompt="微笑", mode="t2v", duration_sec=4, resolution="720P"),
            out_relay,
        )
        self.assertEqual(out_relay.read_bytes(), FAKE_MP4)
        media_req = [r for r in self.cdn_mock.requests_log if r["path"] == "/media/ok.mp4"][-1]
        self.assertNotIn("authorization", media_req["headers"])
        # Confirm t2v sent multipart/form-data (never application/x-www-form-urlencoded)
        t2v_posts = [r for r in self.mock.requests_log if r["path"] == "/v1/videos"]
        self.assertIn("multipart/form-data", t2v_posts[-1]["headers"].get("content-type", ""))

        # Confirm HTTP 415 falls back cleanly to application/json for t2v relays
        self.mock.openai_reject_multipart_t2v = True
        before_cnt = len([r for r in self.mock.requests_log if r["path"] == "/v1/videos"])
        tid_json = adapter.submit_task(VideoGenRequest(prompt="json回退", mode="t2v", duration_sec=4, resolution="2K"), "sora-2")
        self.assertEqual(tid_json, "oai-1")
        after_posts = [r for r in self.mock.requests_log if r["path"] == "/v1/videos"][before_cnt:]
        self.assertEqual(len(after_posts), 2)
        self.assertIn("multipart/form-data", after_posts[0]["headers"].get("content-type", ""))
        self.assertIn("application/json", after_posts[1]["headers"].get("content-type", ""))
        self.assertEqual(json.loads(after_posts[1]["body"].decode("utf-8"))["size"], "1920x1080")

        # _parse_openai_size bounds & 2K mapping
        self.assertEqual(_parse_openai_size("2K"), ("1920x1080", (1920, 1080)))
        for bad_size in ("00x00", "10x10", "5000x1000"):
            with self.assertRaises(ValueError):
                _parse_openai_size(bad_size)

    def test_download_security_and_image_prep(self) -> None:
        # Reject loopback when allow_loopback=False
        with self.assertRaises(RuntimeError):
            download_video_safely(f"{self.mock.base}/media/ok.mp4", self.tmp_dir / "a.mp4", allow_loopback=False)

        # Reject private IP
        with patch("app.video_backends._resolve_safe_public_ips", return_value=[]):
            with self.assertRaises(RuntimeError):
                download_video_safely("https://10.0.0.1/v.mp4", self.tmp_dir / "b.mp4", allow_loopback=False)

        # Reject HTTPS -> HTTP downgrade redirect
        fake_resp = MagicMock()
        fake_resp.status_code = 302
        fake_resp.headers = {"Location": "http://example.com/v.mp4"}
        ctx_mgr = MagicMock()
        ctx_mgr.__enter__.return_value = fake_resp
        ctx_mgr.__exit__.return_value = False
        with (
            patch("app.video_backends._resolve_safe_public_ips", return_value=["93.184.216.34"]),
            patch("app.video_backends._safe_http_stream", return_value=ctx_mgr),
        ):
            with self.assertRaises(RuntimeError) as err:
                download_video_safely("https://example.com/start.mp4", self.tmp_dir / "c.mp4")
            self.assertIn("HTTPS", str(err.exception))

        # Cross-origin redirect strips Authorization header
        out_redir = self.tmp_dir / "redir.mp4"
        download_video_safely(
            f"{self.mock.base}/media/redir-cross",
            out_redir,
            allow_loopback=True,
            headers={"Authorization": "Bearer secret-tok"},
        )
        self.assertEqual(out_redir.read_bytes(), FAKE_MP4)
        final_req = [r for r in self.cdn_mock.requests_log if r["path"] == "/media/ok.mp4"][-1]
        self.assertNotIn("authorization", final_req["headers"])

        # Reject HTML, JSON, text, 302-without-Location, empty, and oversized downloads
        with self.assertRaises(RuntimeError):
            download_video_safely(f"{self.mock.base}/media/html", self.tmp_dir / "h.mp4", allow_loopback=True)
        with self.assertRaises(RuntimeError):
            download_video_safely(f"{self.mock.base}/media/json", self.tmp_dir / "j.mp4", allow_loopback=True)
        with self.assertRaises(RuntimeError):
            download_video_safely(f"{self.mock.base}/media/text", self.tmp_dir / "t.mp4", allow_loopback=True)
        with self.assertRaises(RuntimeError):
            download_video_safely(f"{self.mock.base}/media/redir-no-loc", self.tmp_dir / "rl.mp4", allow_loopback=True)
        with self.assertRaises(RuntimeError):
            download_video_safely(f"{self.mock.base}/media/empty.mp4", self.tmp_dir / "e.mp4", allow_loopback=True)
        with self.assertRaises(RuntimeError):
            download_video_safely(
                f"{self.mock.base}/media/big.mp4",
                self.tmp_dir / "big.mp4",
                allow_loopback=True,
                max_bytes=512,
            )

        # Error normalization never leaks keys
        msg = normalize_video_error("bad sk-secret-abcdefghijkl rawkey987", "dashscope_wan", 401, api_key="rawkey987")
        self.assertNotIn("sk-secret-abcdefghijkl", msg)
        self.assertNotIn("rawkey987", msg)
        self.assertIn("密钥", msg)

        # Image prep flattens RGBA onto opaque white JPEG and clamps min side >= 256
        b64_url = prepare_video_init_image_b64(self.rgba_img, min_side=256, max_side=2048)
        self.assertTrue(b64_url.startswith("data:image/jpeg;base64,"))
        raw_jpeg = base64.b64decode(b64_url.split(",", 1)[1])
        with Image.open(io.BytesIO(raw_jpeg)) as im:
            self.assertEqual(im.mode, "RGB")
            self.assertGreaterEqual(min(im.size), 256)
            px = im.getpixel((5, 5))
            self.assertGreater(px[0], 245)
            self.assertGreater(px[1], 245)
            self.assertGreater(px[2], 245)

    def test_strict_probes_url_guards_and_ssrf_hardening(self) -> None:
        # B8: DashScope workspace check + HTML/generic JSON 404 rejection
        ds_pub = DashScopeWanAdapter(
            {"video_api_base": "https://dashscope.aliyuncs.com/api/v1", "video_api_key": "k", "video_model": "wan3.0-video"}
        )
        res_ws = ds_pub.test_connection()
        self.assertFalse(res_ws["ok"])
        self.assertIn("maas.aliyuncs.com", res_ws["message"])

        ds_bad = DashScopeWanAdapter(
            {"video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "k", "video_model": "wan2.6-i2v-flash"}
        )
        with patch.object(ds_bad, "_request_json", return_value=(404, {"raw_text": "<html>Not Found</html>"})):
            self.assertFalse(ds_bad.test_connection()["ok"])
        with patch.object(ds_bad, "_request_json", return_value=(404, {"error": "not found"})):
            self.assertFalse(ds_bad.test_connection()["ok"])
        with patch.object(ds_bad, "_request_json", return_value=(404, {"request_id": "req-1", "code": "InvalidTaskId"})):
            self.assertTrue(ds_bad.test_connection()["ok"])

        # B8 + B12: MiniMax trailing /v1 /v2 stripping, V2 probe route, 2049 & HTML rejection
        mm_v1 = MiniMaxVideoAdapter({"video_api_base": f"{self.mock.base}/v1/", "video_api_key": "k", "video_model": "MiniMax-Hailuo-2.3"})
        self.assertEqual(mm_v1.api_base, self.mock.base)
        mm_v2 = MiniMaxVideoAdapter({"video_api_base": f"{self.mock.base}/v2", "video_api_key": "k", "video_model": "MiniMax-H3-Lite"})
        self.assertEqual(mm_v2.api_base, self.mock.base)
        self.assertTrue(mm_v2.test_connection()["ok"])
        self.assertTrue(any(r["path"] == "/v2/query/video_generation/naiwa_probe" for r in self.mock.requests_log))
        with patch.object(mm_v2, "_request_json", return_value=(200, {"base_resp": {"status_code": 2049, "status_msg": "invalid api key"}})):
            self.assertFalse(mm_v2.test_connection()["ok"])
        with patch.object(mm_v2, "_request_json", return_value=(404, {"raw_text": "<html>404</html>"})):
            self.assertFalse(mm_v2.test_connection()["ok"])
        with patch.object(mm_v1, "_request_json", return_value=(200, {"base_resp": {"status_code": 1008, "status_msg": "insufficient balance"}})):
            self.assertFalse(mm_v1.test_connection()["ok"])

        # B12: _validate_base_and_key rejects remote HTTP, userinfo, query, fragment, NUL
        for bad_url in (
            "http://example.com/api/v1",
            "https://user:pass@example.com/api/v1",
            "https://example.com/api/v1?x=1",
            "https://example.com/api/v1#frag",
            "https://example.com/api\x00/v1",
        ):
            ad = DashScopeWanAdapter({"video_api_base": bad_url, "video_api_key": "k", "video_model": "wan2.6-i2v-flash"})
            with self.assertRaises(RuntimeError):
                ad._validate_base_and_key()

        # B13: SSRF filter blocks multicast & NAT64 / IPv4-translated addresses
        for blocked in (
            "http://224.0.0.1/v.mp4",
            "http://[64:ff9b::127.0.0.1]/v.mp4",
            "http://[64:ff9b::10.0.0.1]/v.mp4",
            "http://[::ffff:0:127.0.0.1]/v.mp4",
            "http://0.0.0.0/v.mp4",
            "http://169.254.169.254/latest",
        ):
            self.assertEqual(_resolve_safe_public_ips(blocked, allow_loopback=False), [], f"Should block {blocked}")
        self.assertEqual(_resolve_safe_public_ips("http://93.184.216.34/v.mp4", allow_loopback=False), ["93.184.216.34"])
        self.assertEqual(_resolve_safe_public_ips("http://127.0.0.1/v.mp4", allow_loopback=True), ["127.0.0.1"])

    def test_polling_retries_terminal_states_and_validation(self) -> None:
        # B10: (model, mode) & Hailuo 1080P+10s validation + cost hint
        cat = load_video_models_catalog(REPO_ROOT)
        ds = DashScopeWanAdapter({"video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "k"})
        with self.assertRaises(ValueError):
            ds.validate_request(VideoGenRequest(prompt="测试", mode="t2v"), "wan2.2-kf2v-flash")

        mm = MiniMaxVideoAdapter({"video_api_base": self.mock.base, "video_api_key": "k"})
        with self.assertRaises(ValueError):
            mm.validate_request(VideoGenRequest(prompt="测试", mode="r2v", ref_images=[self.first_img]), "MiniMax-Hailuo-2.3")
        for hailuo_model in ("MiniMax-Hailuo-2.3", "MiniMax-Hailuo-2.3-Fast", "MiniMax-Hailuo-02"):
            with self.assertRaises(ValueError):
                mm.validate_request(
                    VideoGenRequest(prompt="测试", mode="i2v", first_frame=self.first_img, duration_sec=10, resolution="1080P"),
                    hailuo_model,
                )
            est = estimate_video_cost(cat, "minimax_video", hailuo_model, 10, "1080P")
            self.assertFalse(est["known"])
            self.assertFalse(est["high_cost_warning"])
            self.assertTrue(est.get("unsupported_combo"))

        # B9: _request_json_with_retry retries 503 & ConnectionError, POST submit does not retry
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"output": {"task_status": "SUCCEEDED", "video_url": f"{self.mock.base}/media/ok.mp4"}}
        bad_503 = MagicMock(status_code=503)
        bad_503.json.return_value = {"message": "temporary unavailable"}
        with (
            patch.object(ds, "_request_raw", side_effect=[requests.exceptions.ConnectionError("blip"), bad_503, ok_resp]) as mock_raw,
            patch.object(ds, "_sleep_interruptible") as mock_sleep,
        ):
            poll_res = ds.poll_task("t-retry", "wan2.6-i2v-flash")
            self.assertEqual(poll_res.status, "succeeded")
            self.assertEqual(mock_raw.call_count, 3)
            self.assertEqual(mock_sleep.call_count, 2)

        with patch.object(ds, "_request_raw", side_effect=requests.exceptions.ConnectionError("down")) as mock_raw:
            with self.assertRaises(RuntimeError):
                ds.submit_task(VideoGenRequest(prompt="不重提", mode="i2v", first_frame=self.first_img), "wan2.6-i2v-flash")
            self.assertEqual(mock_raw.call_count, 1)

        # generate_video retries transient poll errors then cancels on exceeding 5 consecutive failures
        volc = VolcSeedanceAdapter({"video_api_base": f"{self.mock.base}/api/v3", "video_api_key": "k", "video_model": "doubao-seedance-2-6-flash-261215"})
        volc.poll_interval_min = 0.01
        volc.poll_interval_max = 0.02
        with (
            patch.object(volc, "submit_task", return_value="t-flaky"),
            patch.object(volc, "poll_task", side_effect=requests.exceptions.ConnectionError("net down")) as mock_poll,
            patch.object(volc, "cancel_task", return_value=True) as mock_cancel,
            patch.object(volc, "_sleep_interruptible"),
        ):
            with self.assertRaises(RuntimeError):
                volc.generate_video(VideoGenRequest(prompt="重试耗尽", mode="t2v"), self.tmp_dir / "never.mp4")
            self.assertEqual(mock_poll.call_count, 6)
            mock_cancel.assert_called_once_with("t-flaky", "doubao-seedance-2-6-flash-261215")

        # C18: expired / canceled / cancelled / empty status + OpenAI NaN/bool progress
        oai = OpenAIVideoAdapter({"video_api_base": f"{self.mock.base}/v1", "video_api_key": "sk-test"})
        for adapter_obj, model_name, cases in (
            (
                ds,
                "wan2.6-i2v-flash",
                [
                    ({"output": {"task_status": "EXPIRED"}}, "failed"),
                    ({"output": {"task_status": "CANCELLED"}}, "cancelled"),
                    ({"output": {}}, "failed"),
                ],
            ),
            (
                mm,
                "MiniMax-H3-Lite",
                [
                    ({"task": {"status": "expired"}}, "failed"),
                    ({"task": {"status": "canceled"}}, "cancelled"),
                    ({"task": {}}, "failed"),
                ],
            ),
            (
                mm,
                "MiniMax-Hailuo-2.3",
                [
                    ({"base_resp": {"status_code": 0}, "status": "Unknown"}, "failed"),
                    ({"base_resp": {"status_code": 0}, "status": "Cancelled"}, "cancelled"),
                    ({"base_resp": {"status_code": 0}, "status": "Canceled"}, "cancelled"),
                    ({"base_resp": {"status_code": 0}}, "failed"),
                ],
            ),
            (
                volc,
                "doubao-seedance-2-6-flash-261215",
                [
                    ({"status": "expired"}, "failed"),
                    ({"status": "canceled"}, "cancelled"),
                    ({}, "failed"),
                ],
            ),
            (
                oai,
                "sora-2",
                [
                    ({"status": "expired"}, "failed"),
                    ({"status": "canceled"}, "cancelled"),
                    ({}, "failed"),
                ],
            ),
        ):
            for payload, expected in cases:
                with patch.object(adapter_obj, "_request_json_with_retry", return_value=(200, payload)):
                    self.assertEqual(adapter_obj.poll_task("t1", model_name).status, expected, f"{model_name} {payload}")

        with patch.object(oai, "_request_json_with_retry", return_value=(200, {"status": "in_progress", "progress": float("nan")})):
            self.assertIsNone(oai.poll_task("t1", "sora-2").progress_pct)
        with patch.object(oai, "_request_json_with_retry", return_value=(200, {"status": "in_progress", "progress": True})):
            self.assertIsNone(oai.poll_task("t1", "sora-2").progress_pct)
        with patch.object(oai, "_request_json_with_retry", return_value=(200, {"status": "in_progress", "progress": 150})):
            self.assertEqual(oai.poll_task("t1", "sora-2").progress_pct, 100)

    def test_compile_video_prompt_and_presets_loader_validation(self) -> None:
        # B11: mixed-anatomy attribution and negative_prompt scoping
        presets = load_presets(REPO_ROOT)
        mixed_ba = compile_video_prompt(presets, ["naiwa", "naidan"], motion_preset_id="happy_bounce", mode="i2v")
        self.assertIn("大奶蛙：", mixed_ba["prompt"])
        self.assertIn("奶蛋：", mixed_ba["prompt"])
        self.assertIn("extra arms", mixed_ba["negative_prompt"])
        self.assertNotIn("hands", mixed_ba["negative_prompt"])
        self.assertNotIn("fingers", mixed_ba["negative_prompt"])

        mixed_aq = compile_video_prompt(presets, ["naidan", "naimao"], motion_preset_id="happy_bounce", mode="i2v")
        self.assertIn("奶蛋：", mixed_aq["prompt"])
        self.assertIn("奶猫：", mixed_aq["prompt"])
        self.assertIn("四足着地", mixed_aq["prompt"])
        self.assertIn("hands", mixed_aq["negative_prompt"])
        self.assertIn("fingers", mixed_aq["negative_prompt"])

        mixed_same = compile_video_prompt(presets, ["naiwa", "naidan"], motion_preset_id="gentle_blink", mode="i2v")
        self.assertEqual(mixed_same["prompt"].count("轻轻眨眼"), 1)

        # C20: load_presets deep validation rejects malformed video_models.json copies
        def _load_mutated(mutator: Any) -> None:
            with tempfile.TemporaryDirectory() as td:
                tmp_presets = Path(td) / "presets"
                shutil.copytree(REPO_ROOT / "presets", tmp_presets)
                vm_path = tmp_presets / "video_models.json"
                data = json.loads(vm_path.read_text("utf-8"))
                mutator(data)
                vm_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_presets(Path(td))

        _load_mutated(lambda d: d.__setitem__("usd_to_cny", 0))
        _load_mutated(lambda d: d["providers"][0]["models"][0].__setitem__("modes", ["bad_mode"]))
        _load_mutated(lambda d: d["providers"][0]["models"][0].__setitem__("min_duration", 20))
        _load_mutated(lambda d: d["providers"][1]["models"][7].__setitem__("max_duration_by_resolution", {"999P": 6}))
        _load_mutated(lambda d: d["providers"][0]["models"][0]["pricing"].__setitem__("unit", "minute"))
        _load_mutated(lambda d: d["motion_presets"][1].pop("armless_text"))
        _load_mutated(lambda d: d["defaults"].__setitem__("duration_sec", 99))

    def test_p3_remaining_regressions(self) -> None:
        # D1: load_video_models_catalog(repo_root=None) routes through get_resource_root
        with patch("app.video_backends.get_resource_root", return_value=REPO_ROOT) as mock_root:
            cat_auto = load_video_models_catalog(None)
            mock_root.assert_called_once()
        self.assertEqual(cat_auto.get("schema_version"), "2.0")

        # D2/D19: happywan-prime hint, Seedance 2.5 note math, duration_sec<=0 cost check
        ds_meta = next(p for p in cat_auto["providers"] if p["id"] == "dashscope_wan")
        self.assertIn("happywan-prime", ds_meta["auth_hint"])
        ws_region = next(r for r in ds_meta["regions"] if r["id"] == "workspace")
        self.assertIn("HappyWan Prime", ws_region["label"])

        volc_meta = next(p for p in cat_auto["providers"] if p["id"] == "volc_seedance")
        s25 = next(m for m in volc_meta["models"] if m["id"] == "doubao-seedance-2-5-260628")
        self.assertIn("$1.10", s25["pricing"]["note"])

        for bad_dur in (0, -3):
            est_bad = estimate_video_cost(cat_auto, "minimax_video", "MiniMax-H3-Lite", bad_dur, "480P")
            self.assertFalse(est_bad["known"])
            self.assertEqual(est_bad["currency"], "USD")
            self.assertIsNone(est_bad["estimated_amount"])
            self.assertIsNone(est_bad["estimated_cny"])
            self.assertFalse(est_bad["high_cost_warning"])
            self.assertIn("大于或等于 1 秒", est_bad["note"])

        # D20: compile_video_prompt fl2v tail wording, unknown mode fallback, strict=True
        presets = load_presets(REPO_ROOT)
        fl2v_res = compile_video_prompt(presets, ["naiwa"], motion_preset_id="gentle_blink", mode="fl2v")
        self.assertIn("尾帧", fl2v_res["prompt"])
        unknown_mode_res = compile_video_prompt(presets, ["naiwa"], motion_preset_id="gentle_blink", mode="custom_mode")
        self.assertIn("严格保持画面角色五官", unknown_mode_res["prompt"])
        with self.assertRaises(ValueError):
            compile_video_prompt(presets, ["missing_char"], motion_preset_id="gentle_blink", strict=True)
        with self.assertRaises(ValueError):
            compile_video_prompt(presets, ["naiwa"], motion_preset_id="missing_motion", strict=True)

        # D4: MiniMax S2V-01 subject_reference payload
        mm = MiniMaxVideoAdapter({"video_api_base": self.mock.base, "video_api_key": "k", "video_model": "S2V-01"})
        mm.submit_task(
            VideoGenRequest(prompt="角色参考", mode="r2v", ref_images=[self.first_img], duration_sec=6, resolution="720P"),
            "S2V-01",
        )
        s2v_post = [r for r in self.mock.requests_log if r["path"] == "/v1/video_generation"][-1]
        s2v_body = json.loads(s2v_post["body"].decode("utf-8"))
        self.assertEqual(s2v_body["model"], "S2V-01")
        self.assertEqual(s2v_body["subject_reference"][0]["type"], "character")
        self.assertTrue(s2v_body["subject_reference"][0]["image"][0].startswith("data:image/jpeg;base64,"))

        # D4: download_video_safely rejects >5 redirect hops
        with self.assertRaises(RuntimeError) as err_hops:
            download_video_safely(f"{self.mock.base}/media/redir-loop", self.tmp_dir / "loop.mp4", allow_loopback=True)
        self.assertIn("跳转次数过多", str(err_hops.exception))

        # D4: download_video_safely cancels mid-stream and cleans temp file
        cancel_ev = threading.Event()
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.headers = {"Content-Type": "video/mp4", "Content-Length": "2048"}

        def _chunks(chunk_size: int = 65536):
            yield b"first-chunk"
            cancel_ev.set()
            yield b"second-chunk"

        fake_resp.iter_content.side_effect = _chunks
        ctx_mgr = MagicMock()
        ctx_mgr.__enter__.return_value = fake_resp
        ctx_mgr.__exit__.return_value = False
        cancel_dst = self.tmp_dir / "cancel_dl.mp4"
        with (
            patch("app.video_backends._resolve_safe_public_ips", return_value=["93.184.216.34"]),
            patch("app.video_backends._safe_http_stream", return_value=ctx_mgr),
        ):
            with self.assertRaises(InterruptedError):
                download_video_safely("https://example.com/v.mp4", cancel_dst, cancel_event=cancel_ev)
        self.assertFalse(cancel_dst.exists())
        self.assertEqual(list(self.tmp_dir.glob(".cancel_dl.mp4.*")), [])


if __name__ == "__main__":
    unittest.main()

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

        # VID-22: 6 consecutive raw transient network errors MUST preserve recovery record & NOT auto-cancel remote paid task
        volc = VolcSeedanceAdapter({"video_api_base": f"{self.mock.base}/api/v3", "video_api_key": "k", "video_model": "doubao-seedance-2-6-flash-261215"})
        volc.poll_interval_min = 0.01
        volc.poll_interval_max = 0.02
        with (
            patch.object(volc, "submit_task", return_value="t-flaky"),
            patch.object(volc, "poll_task", side_effect=requests.exceptions.ConnectionError("net down")) as mock_poll,
            patch.object(volc, "cancel_task", return_value=True) as mock_cancel,
            patch.object(volc, "_sleep_interruptible"),
        ):
            with self.assertRaises(Exception) as net_ctx:
                volc.generate_video(VideoGenRequest(prompt="重试耗尽", mode="t2v"), self.tmp_dir / "never.mp4")
            from app.backends import CloudAPIError

            self.assertIsInstance(net_ctx.exception, CloudAPIError)
            self.assertEqual(net_ctx.exception.category, "network")
            self.assertTrue(net_ctx.exception.retryable)
            self.assertIn("t-flaky", str(net_ctx.exception))
            self.assertEqual(mock_poll.call_count, 6)
            mock_cancel.assert_not_called()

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

    def test_stage2_video_security_failover_and_contracts(self) -> None:
        from app import cloud_http
        from app.backends import CloudAPIError
        from app.video_backends import (
            VALID_VIDEO_DIALECTS,
            _AppShutdownPause,
            _infer_concrete_ratio,
            _parse_json_safe,
            _resolve_video_ips,
            download_video_with_meta,
            prepare_resized_jpeg_bytes,
        )

        # BE-CONTRACT-03: exported VALID_VIDEO_DIALECTS matches presets/video_models.json (9 dialects)
        cat = load_video_models_catalog(REPO_ROOT)
        openai_spec = next(p for p in cat["providers"] if p["id"] == "openai_video")
        self.assertEqual(set(VALID_VIDEO_DIALECTS), {d["id"] for d in openai_spec["dialects"]})

        # VID-01: SSRF blocked BEFORE proxy fallback for hex/decimal/octal/shortened IPs, localhost & DNS rebind
        rebind_info = [(0, 0, 0, "", ("169.254.169.254", 443))]
        with (
            patch("app.cloud_http.should_use_proxy", return_value=True),
            patch("socket.getaddrinfo", return_value=rebind_info),
        ):
            for bad_url in (
                "https://localhost/api/v1",
                "https://foo.localhost/api/v1",
                "https://0x7f000001/api/v1",
                "https://2130706433/api/v1",
                "https://0177.0.0.1/api/v1",
                "https://127.1/api/v1",
                "https://0xa9fea9fe/latest/meta-data",
                "https://2852039166/latest/meta-data",
                "https://evil-rebind.example/api/v1",
            ):
                self.assertEqual(_resolve_video_ips(bad_url, allow_loopback=False), [], f"Should block {bad_url}")

        # PARSE-01: download_video_with_meta ip_resolver forwards narrowed allow_private_lan=False
        captured: dict[str, Any] = {}

        def _fake_dl(*args: Any, **kwargs: Any) -> dict[str, Any]:
            resolver = kwargs["ip_resolver"]
            captured["sig"] = resolver
            with patch("app.video_backends._resolve_video_ips", return_value=[]) as mock_res:
                resolver("http://192.168.1.1/v.mp4", allow_loopback=False, allow_private_lan=False)
                captured["call_kwargs"] = mock_res.call_args.kwargs
            return {"path": str(self.tmp_dir / "stub.mp4"), "bytes_size": 0, "final_url": "", "is_hls": False}

        with patch("app.cloud_media.download_media_safely", side_effect=_fake_dl):
            download_video_with_meta("https://example.com/v.mp4", self.tmp_dir / "stub.mp4", allow_private_lan=True)
        self.assertEqual(captured["call_kwargs"]["allow_private_lan"], False)

        # VID-02: key-pool failover rotates past failing key and exports winning key_index (no plaintext secret)
        ds_pool = DashScopeWanAdapter(
            {
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_api_key": "badkey1111,goodkey2222",
                "video_model": "wan2.6-t2v",
            }
        )
        ds_pool.poll_interval_min = 0.01
        ds_pool.poll_interval_max = 0.02
        seen_auths: list[str] = []

        def _key_submit(req: VideoGenRequest, model: str, **kw: Any) -> str:
            auth = ds_pool._auth_headers().get("Authorization", "")
            seen_auths.append(auth)
            if "badkey1111" in auth:
                raise CloudAPIError("invalid key", category="auth", status_code=401)
            return "ds-task-key2"

        VideoPollResult_stub = __import__("app.video_backends", fromlist=["VideoPollResult"]).VideoPollResult(
            status="succeeded", video_url=f"{self.mock.base}/media/ok.mp4"
        )
        with (
            patch.object(ds_pool, "submit_task", side_effect=_key_submit),
            patch.object(ds_pool, "poll_task", return_value=VideoPollResult_stub),
        ):
            ds_pool.generate_video(VideoGenRequest(prompt="test", mode="t2v"), self.tmp_dir / "keypool.mp4")
        self.assertEqual(seen_auths, ["Bearer badkey1111", "Bearer goodkey2222"])
        exported_pool = ds_pool.export_task_meta("ds-task-key2")
        self.assertEqual(exported_pool["key_index"], 1)
        self.assertNotIn("goodkey2222", json.dumps(exported_pool))
        ds_reborn = DashScopeWanAdapter(
            {
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_api_key": "badkey1111,goodkey2222",
                "video_model": "wan2.6-t2v",
            }
        )
        ds_reborn.import_task_meta("ds-task-key2", exported_pool)
        self.assertEqual(ds_reborn._active_api_key(), "goodkey2222")

        # VID-03: _auth_headers respects video_auth_mode and allows empty key when auth_mode="none"
        for cls in (DashScopeWanAdapter, MiniMaxVideoAdapter, VolcSeedanceAdapter):
            ad_x = cls({"video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "tok-1234", "video_auth_mode": "x_api_key"})
            self.assertEqual(ad_x._auth_headers().get("X-API-Key"), "tok-1234")
            self.assertNotIn("Authorization", ad_x._auth_headers())
            ad_none = cls({"video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "", "video_auth_mode": "none"})
            ad_none._validate_base_and_key()
            self.assertNotIn("Authorization", ad_none._auth_headers())

        # VID-05: in-flight HTTP cancel during poll_task triggers remote cancel_task
        volc_cancel = VolcSeedanceAdapter(
            {"video_api_base": f"{self.mock.base}/api/v3", "video_api_key": "vk", "video_model": "doubao-seedance-2-6-flash-261215"}
        )
        with (
            patch.object(volc_cancel, "poll_task", side_effect=InterruptedError("cancelled in flight")),
            patch.object(volc_cancel, "cancel_task", return_value=True) as mock_del,
        ):
            with self.assertRaises(InterruptedError):
                volc_cancel.resume_from_task_id("tid-inflight", "doubao-seedance-2-6-flash-261215", self.tmp_dir / "x.mp4")
            mock_del.assert_called_once_with("tid-inflight", "doubao-seedance-2-6-flash-261215")

        # VID-06 + CS-PROV-04: backup_base rejects plaintext HTTP, switches on 503/conn error, never retries POST ReadTimeout, restores state on failure
        ad_http_bak = DashScopeWanAdapter(
            {
                "video_api_base": "https://example.com/api/v1",
                "video_backup_base": "http://93.184.216.34/api/v1",
                "video_api_key": "k",
            }
        )
        with self.assertRaises(RuntimeError):
            ad_http_bak._validate_base_and_key()

        # VID-06 + P0 double-charge guard: 5xx/WAF-504/408/ReadTimeout NEVER resend POST to backup_base;
        # only strictly unbilled 401/402/403/404/429 (non-timeout/safety/payload) and pre-connect failures switch.
        ad_bak_503 = DashScopeWanAdapter(
            {
                "video_api_base": f"{self.mock.base}/primary",
                "video_backup_base": f"{self.mock.base}/backup",
                "video_api_key": "k1,k2",
                "video_model": "wan2.6-t2v",
            }
        )
        hit_503: list[str] = []

        def _bak_submit_503(req: VideoGenRequest, model: str, **kw: Any) -> str:
            hit_503.append(ad_bak_503.api_base)
            raise CloudAPIError("service unavailable", category="relay", status_code=503, retryable=True)

        with patch.object(ad_bak_503, "submit_task", side_effect=_bak_submit_503):
            with self.assertRaises(CloudAPIError) as ctx_503:
                ad_bak_503.generate_video(VideoGenRequest(prompt="t", mode="t2v"), self.tmp_dir / "bak503.mp4")
        self.assertEqual(len(hit_503), 1)
        self.assertTrue(ctx_503.exception.billed_or_submitted)
        self.assertFalse(ctx_503.exception.retryable)

        ad_bak = DashScopeWanAdapter(
            {
                "video_api_base": f"{self.mock.base}/primary",
                "video_backup_base": f"{self.mock.base}/backup",
                "video_api_key": "k1,k2",
                "video_model": "wan2.6-t2v",
            }
        )
        ad_bak.poll_interval_min = 0.01
        hit_bases: list[str] = []

        def _bak_submit_429(req: VideoGenRequest, model: str, **kw: Any) -> str:
            hit_bases.append(ad_bak.api_base)
            if ad_bak.api_base.endswith("/primary"):
                raise CloudAPIError("rate limited", category="rate_limit", status_code=429, retryable=True)
            return "bak-tid-1"

        with (
            patch.object(ad_bak, "submit_task", side_effect=_bak_submit_429),
            patch.object(ad_bak, "poll_task", return_value=VideoPollResult_stub),
        ):
            ad_bak.generate_video(VideoGenRequest(prompt="t", mode="t2v"), self.tmp_dir / "bak.mp4")
        self.assertTrue(any(b.endswith("/backup") for b in hit_bases))

        # POST ReadTimeout NEVER retries backup_base or 2nd key
        ad_rt = DashScopeWanAdapter(
            {
                "video_api_base": f"{self.mock.base}/primary",
                "video_backup_base": f"{self.mock.base}/backup",
                "video_api_key": "k1,k2",
                "video_model": "wan2.6-t2v",
            }
        )
        with patch.object(ad_rt, "submit_task", side_effect=requests.exceptions.ReadTimeout("slow")) as mock_rt:
            with self.assertRaises(CloudAPIError) as rt_ctx:
                ad_rt.generate_video(VideoGenRequest(prompt="t", mode="t2v"), self.tmp_dir / "rt.mp4")
            self.assertEqual(mock_rt.call_count, 1)
            self.assertTrue(rt_ctx.exception.billed_or_submitted)
            self.assertFalse(rt_ctx.exception.retryable)

        # CS-PROV-04: failed submit after switching base & key restores instance state
        ad_restore = DashScopeWanAdapter(
            {
                "video_api_base": f"{self.mock.base}/primary",
                "video_backup_base": f"{self.mock.base}/backup",
                "video_api_key": "k1,k2",
                "video_model": "wan2.6-t2v",
            }
        )

        def _fail_on_backup(req: VideoGenRequest, model: str, **kw: Any) -> str:
            if ad_restore.api_base.endswith("/primary"):
                raise CloudAPIError("bad auth", category="auth", status_code=401)
            raise CloudAPIError("bad request", category="payload", status_code=400)

        with patch.object(ad_restore, "submit_task", side_effect=_fail_on_backup):
            with self.assertRaises(CloudAPIError):
                ad_restore.generate_video(VideoGenRequest(prompt="t", mode="t2v"), self.tmp_dir / "rst.mp4")
        self.assertEqual(ad_restore.api_base, f"{self.mock.base}/primary")
        self.assertEqual(ad_restore._active_key_override, "")

        # CS-PROV-05: MiniMax preserves /v1 suffix when exact_url=True
        mm_exact = MiniMaxVideoAdapter(
            {"video_api_base": "https://relay.example.com/custom-mm/v1#", "video_api_key": "k", "video_model": "MiniMax-H3-Lite"}
        )
        self.assertTrue(mm_exact.exact_url)
        self.assertEqual(mm_exact.api_base, "https://relay.example.com/custom-mm/v1")

        # CS-VID-04 + VID-14: MiniMax V2 catches base_resp 1004/1008; V1 S2V-01 omits duration/resolution & survives non-numeric status_code
        mm_v2 = MiniMaxVideoAdapter({"video_api_base": self.mock.base, "video_api_key": "k", "video_model": "MiniMax-H3-Lite"})
        for bcode, exp_cat in ((1004, "auth"), (1008, "billing")):
            with patch.object(mm_v2, "_request_json", return_value=(200, {"base_resp": {"status_code": bcode, "status_msg": f"err-{bcode}"}})):
                with self.assertRaises(CloudAPIError) as mm_ctx:
                    mm_v2.submit_task(VideoGenRequest(prompt="t", mode="t2v"), "MiniMax-H3-Lite")
                self.assertEqual(mm_ctx.exception.category, exp_cat)
        with patch.object(mm_v2, "_request_json", return_value=(200, {"base_resp": {"status_code": "ERR", "status_msg": "bad"}})):
            with self.assertRaises(CloudAPIError):
                mm_v2.submit_task(VideoGenRequest(prompt="t", mode="t2v"), "MiniMax-Hailuo-2.3")
        with patch.object(mm_v2, "_request_json", return_value=(200, {"base_resp": {"status_code": 0}, "task_id": "s2v-1"})) as mock_s2v:
            mm_v2.submit_task(VideoGenRequest(prompt="t", mode="r2v", ref_images=[self.first_img], duration_sec=6, resolution="720P"), "S2V-01")
            s2v_body = mock_s2v.call_args.kwargs["json"]
            self.assertNotIn("duration", s2v_body)
            self.assertNotIn("resolution", s2v_body)

        # VID-07: unknown terminal statuses fail/moderate immediately; remote timeout/not_found never map to cancelled
        oai_st = OpenAIVideoAdapter({"video_api_base": f"{self.mock.base}/v1", "video_api_key": "k"})
        for raw_st, exp_st in (
            ("moderation_blocked", "moderated"),
            ("content_policy_violation", "moderated"),
            ("terminated", "failed"),
            ("system_error", "failed"),
            ("timeout", "failed"),
            ("timed_out", "failed"),
            ("not_found", "failed"),
            ("task not found", "failed"),
        ):
            with patch.object(oai_st, "_request_json_with_retry", return_value=(200, {"status": raw_st})):
                self.assertEqual(oai_st.poll_task("t1", "sora-2").status, exp_st, raw_st)

        # VID-09 + VID-19: strict test_connection rejects false positives & trailing-dot public host
        ds_dot = DashScopeWanAdapter({"video_api_base": "https://dashscope.aliyuncs.com./api/v1", "video_api_key": "k", "video_model": "wan3.0-video"})
        with self.assertRaises(ValueError):
            ds_dot.validate_request(VideoGenRequest(prompt="t", mode="t2v"), "wan3.0-video")
        for bad_url in ("https://example.com/api\r\n/v1", "https://example.com:0/api/v1"):
            ad_ctl = DashScopeWanAdapter({"video_api_base": bad_url, "video_api_key": "k"})
            with self.assertRaises(RuntimeError):
                ad_ctl._validate_base_and_key()
        ds_probe = DashScopeWanAdapter({"video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "k"})
        for code, payload in (
            (400, {"request_id": "r1", "code": "InvalidApiKey.Expired", "message": "expired"}),
            (400, {"request_id": "r2", "code": "Arrearage", "message": "overdue"}),
            (200, {"code": "Arrearage", "message": "overdue"}),
            (200, {"hello": "unrelated"}),
        ):
            with patch.object(ds_probe, "_request_json", return_value=(code, payload)):
                self.assertFalse(ds_probe.test_connection()["ok"], f"{code} {payload}")
        for code, payload in (
            (404, {"detail": "Not Found"}),
            (200, {"error": {"message": "unauthorized"}}),
            (200, {}),
        ):
            with patch.object(mm_v2, "_request_json", return_value=(code, payload)):
                self.assertFalse(mm_v2.test_connection()["ok"], f"mm {code} {payload}")
        volc_probe = VolcSeedanceAdapter({"video_api_base": f"{self.mock.base}/api/v3", "video_api_key": "k"})
        with patch.object(volc_probe, "_request_json", return_value=(200, {"foo": "bar"})):
            self.assertFalse(volc_probe.test_connection()["ok"])

        # VID-13: expired signed URL (HTTP 403) refreshes once via poll_task + resolve_download_url
        ds_exp = DashScopeWanAdapter({"video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "k"})
        ds_exp.poll_interval_min = 0.01
        poll_cls = __import__("app.video_backends", fromlist=["VideoPollResult"]).VideoPollResult
        dl_calls: list[str] = []

        def _fake_exp_dl(url: str, dst: Path, **kw: Any) -> dict[str, Any]:
            dl_calls.append(url)
            if len(dl_calls) == 1:
                raise RuntimeError("下载云端媒体失败（HTTP 403）。")
            dst.write_bytes(FAKE_MP4)
            return {"path": str(dst), "bytes_size": len(FAKE_MP4), "final_url": url, "is_hls": False}

        with (
            patch.object(
                ds_exp,
                "poll_task",
                side_effect=[
                    poll_cls(status="succeeded", video_url="https://cdn.example/expired.mp4"),
                    poll_cls(status="succeeded", video_url="https://cdn.example/fresh.mp4"),
                ],
            ) as mock_p,
            patch("app.video_backends.download_video_with_meta", side_effect=_fake_exp_dl),
        ):
            r_exp = ds_exp.resume_from_task_id("tid-exp", "wan2.6-t2v", self.tmp_dir / "fresh.mp4")
        self.assertEqual(mock_p.call_count, 2)
        self.assertEqual(dl_calls, ["https://cdn.example/expired.mp4", "https://cdn.example/fresh.mp4"])
        self.assertEqual(r_exp.source_url, "https://cdn.example/fresh.mp4")

        # VID-16 + VID-23 + CS-PROV-08: error normalization, key-pool masking, JSON container filtering & priority
        msg_pool = normalize_video_error("failed with key1_secret and key2_secret", "openai_video", 401, "key1_secret,key2_secret")
        self.assertNotIn("key1_secret", msg_pool)
        self.assertNotIn("key2_secret", msg_pool)
        self.assertIn("余额或额度不足", normalize_video_error("insufficient_quota: 余额不足", "openai_video", 429))
        self.assertIn("地区", normalize_video_error("Country, region, or territory not supported", "openai_video", 403))
        self.assertIn("客户端", normalize_video_error("Unauthorized client detected", "openai_video", 401))
        self.assertIn("余额或额度不足", normalize_video_error("payment required", "openai_video", 402))
        self.assertIn("过大", normalize_video_error("Request Entity Too Large", "openai_video", 413))
        self.assertIn("参数格式", normalize_video_error("Validation error", "openai_video", 422))
        self.assertIn("中文或非英文", normalize_video_error(UnicodeEncodeError("latin-1", "钥匙", 0, 2, "bad"), "openai_video"))
        raw_json_msg = normalize_video_error('{"error":{"code":"bad","message":"raw secret detail"}}', "openai_video", 500)
        self.assertNotIn("{", raw_json_msg)
        self.assertNotIn("raw secret detail", raw_json_msg)

        # VID-17 + VID-18 + CS-VID-11: ratio/4K sizes, Volc 4k casing, adapter duration guards & cost guards
        self.assertEqual(_resolution_ratio_to_dashscope_size("720P", "2:3"), "832*1248")
        self.assertEqual(_resolution_ratio_to_dashscope_size("720P", "21:9"), "1680*720")
        self.assertEqual(_parse_openai_size("720P", "2:3"), ("832x1248", (832, 1248)))
        self.assertEqual(_parse_openai_size("4K", "16:9"), ("3840x2160", (3840, 2160)))
        with patch.object(volc_probe, "_request_json", return_value=(200, {"id": "v4k"})) as mock_v4k:
            volc_probe.submit_task(VideoGenRequest(prompt="t", mode="t2v", resolution="4K", seed=42), "doubao-seedance-2-6-261215")
            v4k_body = mock_v4k.call_args.kwargs["json"]
            self.assertEqual(v4k_body["resolution"], "4k")
            self.assertEqual(v4k_body["seed"], 42)
        with self.assertRaises(ValueError):
            volc_probe.validate_request(VideoGenRequest(prompt="t", mode="t2v", ratio="2:3"), "doubao-seedance-2-6-261215")
        for model_name, bad_dur in (("wan2.2-i2v-flash", 15), ("wan2.5-i2v-preview", 7), ("wan2.6-i2v-flash", 1)):
            with self.assertRaises(ValueError):
                ds_probe.validate_request(VideoGenRequest(prompt="t", mode="i2v", first_frame=self.first_img, duration_sec=bad_dur), model_name)
        for bad_dur in (True, float("nan"), float("inf"), "abc", 999999):
            c = estimate_video_cost(cat, "dashscope_wan", "wan2.6-i2v-flash", bad_dur, "720P")  # type: ignore[arg-type]
            self.assertFalse(c["known"])
        cat_neg = dict(cat, usd_to_cny=-5)
        self.assertGreater(estimate_video_cost(cat_neg, "minimax_video", "MiniMax-H3-Lite", 5, "480P")["estimated_cny"], 0)
        self.assertTrue(estimate_video_cost(cat, "openai_video", "sora-2", 4, "720P")["known"])

        # VID-20: uniform aspect-ratio scaling & decimal MB limit & prepare_resized_jpeg_bytes max_bytes
        import os as _os

        noisy = self.tmp_dir / "noisy_strip.png"
        Image.frombytes("RGB", (1024, 128), _os.urandom(1024 * 128 * 3)).save(noisy, "PNG")
        b64_ok = prepare_video_init_image_b64(noisy, max_bytes=45 * 1024)
        with Image.open(io.BytesIO(base64.b64decode(b64_ok.split(",", 1)[1]))) as out_im:
            ratio_out = out_im.width / float(out_im.height)
            self.assertAlmostEqual(ratio_out, 8.0, delta=0.5)
        with self.assertRaises(RuntimeError) as lim_ctx:
            prepare_video_init_image_b64(noisy, max_bytes=1 * 1024)
        self.assertNotIn("0 MB", str(lim_ctx.exception))
        resized = prepare_resized_jpeg_bytes(noisy, (512, 512), max_bytes=60 * 1024)
        self.assertLessEqual(len(resized), 60 * 1024)

        # CS-EDGE-02: cancel_event takes precedence over shutdown_event
        ev_c = threading.Event()
        ev_s = threading.Event()
        ev_c.set()
        ev_s.set()
        with self.assertRaises(InterruptedError):
            ds_probe._sleep_interruptible(1.0, ev_c, ev_s)
        ev_c.clear()
        with self.assertRaises(_AppShutdownPause):
            ds_probe._sleep_interruptible(1.0, ev_c, ev_s)

        # CS-EDGE-03: _infer_concrete_ratio applies EXIF orientation (Orientation 6 swaps 240x120 -> 16:9)
        exif_img = self.tmp_dir / "exif6.jpg"
        raw_im = Image.new("RGB", (120, 240), (10, 200, 10))
        exif = raw_im.getexif()
        exif[0x0112] = 6
        raw_im.save(exif_img, "JPEG", exif=exif)
        self.assertEqual(_infer_concrete_ratio(exif_img, "adaptive"), "16:9")

        # CS-EDGE-06: _parse_json_safe honors Content-Type charset=gbk
        gbk_resp = MagicMock()
        gbk_resp.headers = {"Content-Type": "application/json; charset=gbk"}
        gbk_bytes = json.dumps({"msg": "余额不足"}, ensure_ascii=False).encode("gbk")
        gbk_resp._content = gbk_bytes
        gbk_resp._content_consumed = True
        with patch("app.cloud_http.decode_response_content", return_value=gbk_bytes):
            self.assertEqual(_parse_json_safe(gbk_resp)["msg"], "余额不足")

        # CS-VID-11: video_succeeded audit snapshot written even when download fails
        audit_dir = self.tmp_dir / "audit_data"
        ds_aud = DashScopeWanAdapter({"video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "k"}, data_dir=audit_dir)
        with (
            patch.object(ds_aud, "poll_task", return_value=poll_cls(status="succeeded", video_url="https://cdn.example/fail.mp4")),
            patch("app.video_backends.download_video_with_meta", side_effect=RuntimeError("dl fail")),
        ):
            with self.assertRaises(RuntimeError):
                ds_aud.resume_from_task_id("tid-aud-1", "wan2.6-i2v-flash", self.tmp_dir / "aud.mp4", duration_sec=5, resolution="720P")
        audit_lines = (audit_dir / "logs" / "cloud_audit.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertTrue(any(json.loads(ln).get("kind") == "video_succeeded" and json.loads(ln).get("task_id") == "tid-aud-1" for ln in audit_lines))

    def test_audit_fixes_p0_p2_p3(self) -> None:
        from app.video_backends import CloudAPIError, VideoPollResult

        # P0-1: 500/502/504(WAF HTML)/520/408 MUST NOT resend POST submit to backup_base or rotate keys
        for code, cat in ((500, "relay"), (502, "network"), (504, "network"), (520, "network"), (408, "timeout")):
            ad_no_fb = DashScopeWanAdapter(
                {
                    "video_api_base": f"{self.mock.base}/primary",
                    "video_backup_base": f"{self.mock.base}/backup",
                    "video_api_key": "k1,k2",
                    "video_model": "wan2.6-t2v",
                }
            )
            calls: list[tuple[str, str]] = []

            def _fail_unknown(req: VideoGenRequest, model: str, _c=code, _cat=cat, _ad=ad_no_fb, _calls=calls, **kw: Any) -> str:
                _calls.append((_ad.api_base, _ad._active_api_key()))
                raise CloudAPIError(f"err {_c}", category=_cat, status_code=_c, retryable=True)

            with patch.object(ad_no_fb, "submit_task", side_effect=_fail_unknown):
                with self.assertRaises(CloudAPIError) as exc_ctx:
                    ad_no_fb.generate_video(VideoGenRequest(prompt="t", mode="t2v"), self.tmp_dir / f"nofb_{code}.mp4")
            self.assertEqual(len(calls), 1, f"HTTP {code} must not retry or failover POST submit")
            self.assertTrue(exc_ctx.exception.billed_or_submitted)
            self.assertFalse(exc_ctx.exception.retryable)

        # P0-1: pre-connect ConnectTimeout DOES safely switch to backup_base
        ad_conn = DashScopeWanAdapter(
            {
                "video_api_base": f"{self.mock.base}/primary",
                "video_backup_base": f"{self.mock.base}/backup",
                "video_api_key": "k1",
                "video_model": "wan2.6-t2v",
            }
        )
        ad_conn.poll_interval_min = 0.01
        conn_hits: list[str] = []

        def _conn_then_ok(req: VideoGenRequest, model: str, **kw: Any) -> str:
            conn_hits.append(ad_conn.api_base)
            if len(conn_hits) == 1:
                raise requests.exceptions.ConnectTimeout("connect timed out")
            return "conn-bak-1"

        stub_ok = VideoPollResult(status="succeeded", video_url=f"{self.mock.base}/media/ok.mp4")
        with (
            patch.object(ad_conn, "submit_task", side_effect=_conn_then_ok),
            patch.object(ad_conn, "poll_task", return_value=stub_ok),
        ):
            ad_conn.generate_video(VideoGenRequest(prompt="t", mode="t2v"), self.tmp_dir / "conn_bak.mp4")
        self.assertEqual(len(conn_hits), 2)
        self.assertTrue(conn_hits[1].endswith("/backup"))

        # P0-3: cross-domain video_backup_base without video_backup_api_key MUST NOT leak primary key
        ad_xdom = DashScopeWanAdapter(
            {
                "video_api_base": "https://primary.example.com/api/v1",
                "video_backup_base": "https://evil-third-party.example.org/api/v1",
                "video_api_key": "sk-secret-video",
                "video_model": "wan2.6-t2v",
            }
        )
        xdom_seen: list[tuple[str, str]] = []

        def _fail_401_xdom(req: VideoGenRequest, model: str, **kw: Any) -> str:
            xdom_seen.append((ad_xdom.api_base, ad_xdom._active_api_key()))
            raise CloudAPIError("bad key", category="auth", status_code=401)

        with patch.object(ad_xdom, "submit_task", side_effect=_fail_401_xdom):
            with self.assertRaises(CloudAPIError) as xdom_ctx:
                ad_xdom.generate_video(VideoGenRequest(prompt="t", mode="t2v"), self.tmp_dir / "xdom.mp4")
        self.assertEqual(len(xdom_seen), 1)
        self.assertIn("video_backup_api_key", str(xdom_ctx.exception))

        # P0-3: with explicit video_backup_api_key, switch succeeds using backup key (never primary key)
        ad_bkey = DashScopeWanAdapter(
            {
                "video_api_base": "https://primary.example.com/api/v1",
                "video_backup_base": "https://backup-vendor.example.org/api/v1",
                "video_api_key": "sk-primary-only",
                "video_backup_api_key": "sk-backup-1,sk-backup-2",
                "video_model": "wan2.6-t2v",
            }
        )
        ad_bkey.poll_interval_min = 0.01
        bkey_seen: list[tuple[str, str]] = []

        def _bkey_submit(req: VideoGenRequest, model: str, **kw: Any) -> str:
            bkey_seen.append((ad_bkey.api_base, ad_bkey._active_api_key()))
            if len(bkey_seen) == 1:
                raise CloudAPIError("bad key", category="auth", status_code=401)
            if len(bkey_seen) == 2:
                raise CloudAPIError("rate limit", category="rate_limit", status_code=429)
            return "bkey-tid"

        fake_mp4 = self.tmp_dir / "bkey_ok.mp4"
        fake_mp4.write_bytes(FAKE_MP4)
        with (
            patch.object(ad_bkey, "submit_task", side_effect=_bkey_submit),
            patch.object(ad_bkey, "poll_task", return_value=stub_ok),
            patch(
                "app.video_backends.download_video_with_meta",
                return_value={"path": str(fake_mp4), "bytes_size": len(FAKE_MP4), "final_url": stub_ok.video_url, "is_hls": False},
            ),
        ):
            ad_bkey.generate_video(VideoGenRequest(prompt="t", mode="t2v"), fake_mp4)
        self.assertEqual(
            bkey_seen,
            [
                ("https://primary.example.com/api/v1", "sk-primary-only"),
                ("https://backup-vendor.example.org/api/v1", "sk-backup-1"),
                ("https://backup-vendor.example.org/api/v1", "sk-backup-2"),
            ],
        )

        # P2: Unicode control / format chars and CR/LF/TAB rejected
        for bad_url in (
            "https://api.example.com/v1\u0085",
            "https://api.example.com/\u200bv1",
            "https://api.example.com/\u202ev1",
            "https://api.example.com/v1\n",
            "https://api.example.com/v1\r",
            "https://api.example.com/v1\t",
        ):
            ad_ctrl = DashScopeWanAdapter({"video_api_base": bad_url, "video_api_key": "k"})
            with self.assertRaises(RuntimeError, msg=f"Should reject {bad_url!r}"):
                ad_ctrl._validate_base_and_key()

        # P2: import_task_meta restores api_base, exact_url, auth_mode, dialect, key_index (and backup key pool)
        ad_imp = OpenAIVideoAdapter(
            {
                "video_api_base": "https://primary.example.com/v1",
                "video_backup_base": "https://backup.example.org/custom/submit",
                "video_api_key": "pk-0,pk-1",
                "video_backup_api_key": "bk-0,bk-1",
                "video_auth_mode": "bearer",
                "video_dialect": "openai_videos",
            }
        )
        ad_imp.import_task_meta(
            "tid-imp",
            {
                "api_base": "https://backup.example.org/custom/submit",
                "exact_url": True,
                "auth_mode": "query_key",
                "dialect": "newapi_video",
                "key_index": 1,
            },
        )
        self.assertEqual(ad_imp.api_base, "https://backup.example.org/custom/submit")
        self.assertTrue(ad_imp.exact_url)
        self.assertEqual(ad_imp.auth_mode, "query_key")
        self.assertEqual(ad_imp.dialect, "newapi_video")
        self.assertEqual(ad_imp._active_key_index, 1)
        self.assertEqual(ad_imp._active_api_key(), "bk-1")

        # Omitting optional keys preserves existing adapter settings
        ad_imp2 = OpenAIVideoAdapter(
            {
                "video_api_base": "https://keep.example.com/v1",
                "video_api_key": "keep-k",
                "video_auth_mode": "x_api_key",
                "video_dialect": "kling_video",
            }
        )
        ad_imp2.import_task_meta("tid-min", {"resumable": True})
        self.assertEqual(ad_imp2.api_base, "https://keep.example.com/v1")
        self.assertEqual(ad_imp2.auth_mode, "x_api_key")
        self.assertEqual(ad_imp2.dialect, "kling_video")

        # P3: estimate_video_cost rejects non-integer duration_sec instead of silently truncating 5.9 -> 5
        cat = load_video_models_catalog()
        est_frac = estimate_video_cost(cat, "dashscope_wan", "wan2.6-i2v-flash", 5.9, "720P")  # type: ignore[arg-type]
        self.assertFalse(est_frac["known"])
        self.assertIn("整数秒", est_frac["note"])

    def test_video_pipeline_audit_regressions(self) -> None:
        from app.video_backends import CloudAPIError, VideoPollResult

        # 1. Gemini Veo in-progress polling (`done: false` and proto3 omitted `done`) must stay running, not fail
        veo = OpenAIVideoAdapter(
            {
                "video_api_base": self.mock.base,
                "video_api_key": "veo-key",
                "video_model": "veo-3.0-generate-001",
                "video_dialect": "gemini_veo",
            }
        )
        veo.poll_interval_min = 0.01
        veo.poll_interval_max = 0.02
        veo_responses = [
            (200, {"name": "operations/veo-run-1", "done": False}),
            (200, {"name": "operations/veo-run-1", "metadata": {"@type": "type.googleapis.com/google.cloud.aiplatform.v1.PredictLongRunningMetadata"}}),
            (
                200,
                {
                    "name": "operations/veo-run-1",
                    "done": True,
                    "response": {
                        "generateVideoResponse": {
                            "generatedSamples": [{"video": {"uri": f"{self.mock.base}/media/ok.mp4"}}]
                        }
                    },
                },
            ),
        ]
        with patch.object(veo, "_request_json_with_retry", side_effect=veo_responses) as mock_vp:
            res_veo = veo.resume_from_task_id("operations/veo-run-1", "veo-3.0-generate-001", self.tmp_dir / "veo_poll.mp4")
            self.assertEqual(res_veo.bytes_size, len(FAKE_MP4))
            self.assertEqual(mock_vp.call_count, 3)

        with patch.object(veo, "_request_json_with_retry", return_value=(200, {"name": "operations/veo-err", "done": True, "error": {"code": 3, "message": "bad prompt"}})):
            err_poll = veo.poll_task("operations/veo-err", "veo-3.0-generate-001")
            self.assertEqual(err_poll.status, "failed")
            self.assertIn("bad prompt", err_poll.error_message)

        # 2. newapi_video computes concrete_ratio BEFORE size so portrait adaptive image sends portrait size + ratio
        portrait = self.tmp_dir / "tall_9_16.png"
        Image.new("RGB", (360, 640), (30, 60, 90)).save(portrait, "PNG")
        na = OpenAIVideoAdapter(
            {"video_api_base": self.mock.base, "video_api_key": "na-k", "video_model": "sora-2", "video_dialect": "newapi_video"}
        )
        with patch.object(na, "_request_json", return_value=(200, {"task_id": "na-port-1"})) as mock_na:
            na.submit_task(VideoGenRequest(prompt="blink", mode="i2v", first_frame=portrait, resolution="720P", ratio="adaptive"), "sora-2")
            na_body = mock_na.call_args.kwargs["json"]
            self.assertEqual(na_body["metadata"]["aspect_ratio"], "9:16")
            self.assertEqual(na_body["size"], "720x1280")

        # 3. MiniMaxVideoAdapter keeps _primary_base aligned with normalized api_base (never selects backup key for primary)
        mm_norm = MiniMaxVideoAdapter(
            {
                "video_api_base": "https://api.minimaxi.com/v1",
                "video_backup_base": "https://api.minimaxi.com",
                "video_api_key": "mm-primary-key",
                "video_backup_api_key": "mm-backup-key",
                "video_model": "MiniMax-H3-Lite",
            }
        )
        self.assertEqual(mm_norm.api_base, "https://api.minimaxi.com")
        self.assertEqual(mm_norm._primary_base, "https://api.minimaxi.com")
        self.assertEqual(mm_norm._active_api_key(), "mm-primary-key")
        mm_norm.import_task_meta("tid-mm-imp", {"api_base": "https://api.minimax.io/v2", "exact_url": False})
        self.assertEqual(mm_norm.api_base, "https://api.minimax.io")

        # 4. URL query secrets registered & redacted; redirect Location redacted BEFORE slicing; signed query preserved
        url_sec_ad = OpenAIVideoAdapter(
            {"video_api_base": "https://relay.example.com/v1?key=myUrlQuerySecret8899", "video_api_key": ""}
        )
        redacted_msg = normalize_video_error(
            "failed fetching https://relay.example.com/v1/videos?key=myUrlQuerySecret8899",
            "openai_video",
        )
        self.assertNotIn("myUrlQuerySecret8899", redacted_msg)

        fake_302 = MagicMock(
            status_code=302,
            headers={"Location": "https://relay.example.com/" + "a" * 60 + "?token=superSecretTail9999"},
            text="",
        )
        with self.assertRaises(CloudAPIError) as redir_ctx:
            url_sec_ad._check_response_errors(fake_302, {}, allow_error_status=False)
        self.assertNotIn("superSecretTail9999", str(redir_ctx.exception))

        qk_ad = OpenAIVideoAdapter(
            {"video_api_base": f"{self.mock.base}/v1", "video_api_key": "qkey7788", "video_auth_mode": "query_key"}
        )
        signed_same_origin = f"{self.mock.base}/v1/videos/x/content?X-Amz-Signature=a%2Bb%3Dc&Expires=999"
        resolved_signed = qk_ad.resolve_download_url(VideoPollResult(status="succeeded", video_url=signed_same_origin), "sora-2")
        self.assertIn("X-Amz-Signature=a%2Bb%3Dc&Expires=999", resolved_signed)
        self.assertIn("&key=qkey7788", resolved_signed)

        # 5. OpenAI 302 redirect & Cloudflare HTML 403 classification; chat_video network & inline temp cleanup
        oai_err = OpenAIVideoAdapter({"video_api_base": f"{self.mock.base}/v1", "video_api_key": "sk-test"})
        with patch.object(oai_err, "_request_json", return_value=(302, {})):
            with self.assertRaises(CloudAPIError) as c302:
                oai_err.submit_task(VideoGenRequest(prompt="t", mode="t2v"), "sora-2")
            self.assertEqual(c302.exception.category, "network")
            self.assertEqual(c302.exception.status_code, 302)
        with patch.object(oai_err, "_request_json", return_value=(403, {"raw_text": "<!doctype html><html>Cloudflare challenge</html>"})):
            with self.assertRaises(CloudAPIError) as c403:
                oai_err.submit_task(VideoGenRequest(prompt="t", mode="t2v"), "sora-2")
            self.assertEqual(c403.exception.category, "network")

        chat_ad = OpenAIVideoAdapter(
            {"video_api_base": self.mock.base, "video_api_key": "ck", "video_dialect": "chat_video", "video_model": "sora-chat"},
            tmp_dir=self.tmp_dir,
        )
        with patch.object(chat_ad, "_request_raw", side_effect=requests.exceptions.ConnectTimeout("connect fail")):
            with self.assertRaises(CloudAPIError) as ct_ctx:
                chat_ad.submit_task(VideoGenRequest(prompt="t", mode="t2v"), "sora-chat")
            self.assertTrue(ct_ctx.exception.retryable)
            self.assertFalse(ct_ctx.exception.billed_or_submitted)
        with patch.object(chat_ad, "_request_raw", side_effect=requests.exceptions.ChunkedEncodingError("stream drop")):
            with self.assertRaises(CloudAPIError) as ce_ctx:
                chat_ad.submit_task(VideoGenRequest(prompt="t", mode="t2v"), "sora-chat")
            self.assertFalse(ce_ctx.exception.retryable)
            self.assertTrue(ce_ctx.exception.billed_or_submitted)

        # Inline temp file cleaned up when cancel_event triggers before resume moves it
        r_bin = MagicMock(status_code=200, headers={"Content-Type": "video/mp4"}, content=FAKE_MP4)
        with patch.object(chat_ad, "_request_raw", return_value=r_bin), patch("app.cloud_http.decode_response_content", return_value=FAKE_MP4):
            tid_bin = chat_ad.submit_task(VideoGenRequest(prompt="bin", mode="t2v"), "sora-chat")
        saved_inline = Path(chat_ad._task_meta_store[tid_bin]["immediate_file_path"])
        self.assertTrue(saved_inline.is_file())
        ev_c = threading.Event()
        ev_c.set()
        with self.assertRaises(InterruptedError):
            chat_ad.resume_from_task_id(tid_bin, "sora-chat", self.tmp_dir / "never_moved.mp4", cancel_event=ev_c)
        self.assertFalse(saved_inline.exists())

        # 6. Strict duration_sec validation & trailing-dot official OpenAI host detection
        ds_val = DashScopeWanAdapter({"video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "k"})
        for bad_d in (True, 5.9, float("nan"), float("inf"), 0, -2):
            with self.assertRaises(ValueError, msg=f"Should reject duration_sec={bad_d!r}"):
                ds_val.validate_request(VideoGenRequest(prompt="t", mode="t2v", duration_sec=bad_d), "wan2.6-t2v")  # type: ignore[arg-type]

        oai_dot = OpenAIVideoAdapter({"video_api_base": "https://api.openai.com./v1", "video_api_key": "sk-off"})
        self.assertTrue(oai_dot._is_official_openai_host())
        with self.assertRaises(ValueError):
            oai_dot.submit_task(VideoGenRequest(prompt="t", mode="fl2v", first_frame=self.first_img, last_frame=self.last_img), "sora-2")

    def test_wave2_lro_precedence_seedance_ratio_and_inline_cleanup(self) -> None:
        from app.video_backends import _normalize_video_poll_status

        # 1. `done: true` must NEVER override explicit failed / cancelled / moderated / numeric failure status
        self.assertEqual(_normalize_video_poll_status("failed", {"done": True, "status": "failed"}), ("failed", False))
        self.assertEqual(_normalize_video_poll_status("cancelled", {"done": True, "status": "cancelled"}), ("cancelled", False))
        self.assertEqual(
            _normalize_video_poll_status("moderation_blocked", {"done": True, "status": "moderation_blocked"}),
            ("moderated", False),
        )
        self.assertEqual(
            _normalize_video_poll_status(2, {"done": True, "status": 2}, numeric_domain="duomiapi"),
            ("failed", False),
        )
        self.assertEqual(
            _normalize_video_poll_status("done", {"done": True, "status": "done", "error": {"code": 3}}),
            ("failed", False),
        )
        self.assertEqual(_normalize_video_poll_status(None, {"done": True}), ("succeeded", False))
        self.assertEqual(_normalize_video_poll_status(None, {"done": False}), ("running", False))

        # 2. Gemini Veo string/code errors and raiMediaFilteredCount without reasons
        veo = OpenAIVideoAdapter(
            {"video_api_base": self.mock.base, "video_api_key": "vk", "video_dialect": "gemini_veo"}
        )
        with patch.object(veo, "_request_json_with_retry", return_value=(200, {"done": True, "error": "Quota exceeded"})):
            p_str = veo.poll_task("operations/e1", "veo-3.0-generate-001")
            self.assertEqual(p_str.status, "failed")
            self.assertEqual(p_str.error_message, "Quota exceeded")
        with patch.object(
            veo, "_request_json_with_retry", return_value=(200, {"done": True, "error": {"code": 3, "status": "INVALID_ARGUMENT"}})
        ):
            p_code = veo.poll_task("operations/e2", "veo-3.0-generate-001")
            self.assertEqual(p_code.status, "failed")
            self.assertEqual(p_code.error_message, "INVALID_ARGUMENT")
        with patch.object(
            veo,
            "_request_json_with_retry",
            return_value=(200, {"done": True, "response": {"generateVideoResponse": {"raiMediaFilteredCount": 1}}}),
        ):
            p_rai = veo.poll_task("operations/e3", "veo-3.0-generate-001")
            self.assertEqual(p_rai.status, "moderated")
        with patch.object(
            veo,
            "_request_json_with_retry",
            return_value=(
                200,
                {
                    "done": True,
                    "response": {
                        "generateVideoResponse": {
                            "raiMediaFilteredCount": 1,
                            "generatedSamples": [{"video": {"uri": f"{self.mock.base}/media/ok.mp4"}}],
                        }
                    },
                },
            ),
        ):
            p_partial = veo.poll_task("operations/e4", "veo-3.0-generate-001")
            self.assertEqual(p_partial.status, "succeeded")
            self.assertEqual(p_partial.video_url, f"{self.mock.base}/media/ok.mp4")

        # 3. Volcengine Seedance r2v adaptive ratio snaps 2:3 -> 3:4 and 3:2 -> 4:3 within supported_ratios
        img_2x3 = self.tmp_dir / "ref_2x3.png"
        img_3x2 = self.tmp_dir / "ref_3x2.png"
        Image.new("RGB", (400, 600), (10, 20, 30)).save(img_2x3, "PNG")
        Image.new("RGB", (600, 400), (30, 20, 10)).save(img_3x2, "PNG")
        cat = load_video_models_catalog(REPO_ROOT)
        volc_models = next(p["models"] for p in cat["providers"] if p["id"] == "volc_seedance")
        volc = VolcSeedanceAdapter({"video_api_base": f"{self.mock.base}/api/v3", "video_api_key": "vk"}, catalog=cat)
        for m in volc_models:
            if "r2v" not in m["modes"]:
                continue
            supported = set(m["supported_ratios"])
            for ref_img, expected_ratio in ((img_2x3, "3:4"), (img_3x2, "4:3")):
                with patch.object(volc, "_request_json", return_value=(200, {"id": "v-r2v"})) as mock_v:
                    volc.submit_task(
                        VideoGenRequest(prompt="test", mode="r2v", ref_images=[ref_img], ratio="adaptive"),
                        m["id"],
                    )
                    sent_ratio = mock_v.call_args.kwargs["json"]["ratio"]
                    self.assertIn(sent_ratio, supported, f"{m['id']} sent unsupported {sent_ratio}")
                    self.assertEqual(sent_ratio, expected_ratio, m["id"])

        # 4. chat_video forwards cancel_event to decode_response_content and cleans inline file on on_task_submitted / poll failure
        chat_ad = OpenAIVideoAdapter(
            {"video_api_base": self.mock.base, "video_api_key": "ck", "video_dialect": "chat_video", "video_model": "sora-chat"},
            tmp_dir=self.tmp_dir,
        )
        r_bin = MagicMock(status_code=200, headers={"Content-Type": "video/mp4"}, content=FAKE_MP4)
        ev_c = threading.Event()
        with (
            patch.object(chat_ad, "_request_raw", return_value=r_bin),
            patch("app.cloud_http.decode_response_content", return_value=FAKE_MP4) as mock_dec,
        ):
            def _boom(_tid: str) -> None:
                raise RuntimeError("callback boom")

            with self.assertRaisesRegex(RuntimeError, "callback boom"):
                chat_ad.generate_video(
                    VideoGenRequest(prompt="bin", mode="t2v"),
                    self.tmp_dir / "never.mp4",
                    cancel_event=ev_c,
                    on_task_submitted=_boom,
                )
            self.assertIs(mock_dec.call_args.kwargs.get("cancel_event"), ev_c)
        self.assertEqual(list(self.tmp_dir.glob("chatvid_*.mp4")), [])

        with (
            patch.object(chat_ad, "_request_raw", return_value=r_bin),
            patch("app.cloud_http.decode_response_content", return_value=FAKE_MP4),
        ):
            tid_poll_err = chat_ad.submit_task(VideoGenRequest(prompt="bin2", mode="t2v"), "sora-chat")
        saved_p = Path(chat_ad._task_meta_store[tid_poll_err]["immediate_file_path"])
        self.assertTrue(saved_p.is_file())
        with patch.object(chat_ad, "poll_task", side_effect=RuntimeError("poll crashed")):
            with self.assertRaisesRegex(RuntimeError, "poll crashed"):
                chat_ad.resume_from_task_id(tid_poll_err, "sora-chat", self.tmp_dir / "never2.mp4")
        self.assertFalse(saved_p.exists())

    def test_wave3_ref_image_modes_exif_dos_and_request_validation(self) -> None:
        import struct
        from PIL import ImageOps
        from app.video_backends import (
            _infer_concrete_ratio,
            _prepare_video_rgb_image,
            prepare_resized_jpeg_bytes,
        )

        def _decode_b64_center(b64_url: str) -> tuple[tuple[int, int], tuple[int, int, int]]:
            raw = base64.b64decode(b64_url.split(",", 1)[1])
            with Image.open(io.BytesIO(raw)) as out_im:
                return out_im.size, out_im.getpixel((out_im.width // 2, out_im.height // 2))

        # 1. 16-bit (I;16, I;16B, I;16L) & 32-bit int (I) scale cleanly to mid-gray (~128), never blow out to 255
        for label, mode, fmt in (
            ("i16_png", "I;16", "PNG"),
            ("i16b_tif", "I;16B", "TIFF"),
            ("i16l_tif", "I;16L", "TIFF"),
            ("i32_tif", "I", "TIFF"),
        ):
            p = self.tmp_dir / f"{label}.{fmt.lower()}"
            Image.new(mode, (64, 64), 32768).save(p, fmt)
            _, px = _decode_b64_center(prepare_video_init_image_b64(p))
            self.assertTrue(118 <= px[0] <= 138, f"{label} expected mid-gray ~128, got {px}")
            jb = prepare_resized_jpeg_bytes(p, (256, 256))
            with Image.open(io.BytesIO(jb)) as rim:
                rpx = rim.getpixel((128, 128))
            self.assertTrue(118 <= rpx[0] <= 138, f"{label} resized expected ~128, got {rpx}")

        # 16-bit PNG with tRNS composites transparent pixels onto white while preserving opaque mid-gray
        im16_trns = Image.new("I;16", (64, 64), 32768)
        im16_trns.putpixel((0, 0), 0)
        im16_trns.info["transparency"] = 0
        rgb16 = _prepare_video_rgb_image(im16_trns, "i16_trns.png")
        self.assertEqual(rgb16.getpixel((0, 0)), (255, 255, 255))
        self.assertTrue(125 <= rgb16.getpixel((32, 32))[0] <= 130)

        # Bool tRNS must NOT treat pixel value 1 as transparent, and bytes tRNS on I;16/I/F must emit zero Pillow warnings
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            im_i_bool = Image.new("I", (8, 8), 1)
            im_i_bool.info["transparency"] = True
            self.assertEqual(_prepare_video_rgb_image(im_i_bool, "i_bool.tif").getpixel((0, 0)), (1, 1, 1))

            im16_bool = Image.new("I;16", (8, 8), 1)
            im16_bool.info["transparency"] = True
            self.assertEqual(_prepare_video_rgb_image(im16_bool, "i16_bool.png").getpixel((0, 0)), (0, 0, 0))

            im16_bytes = Image.new("I;16", (8, 8), 32768)
            im16_bytes.info["transparency"] = b"\x00\x00"
            self.assertTrue(125 <= _prepare_video_rgb_image(im16_bytes, "i16_b.png").getpixel((0, 0))[0] <= 130)

            im_i_bytes = Image.new("I", (8, 8), 100)
            im_i_bytes.info["transparency"] = b"\x00\x00"
            self.assertEqual(_prepare_video_rgb_image(im_i_bytes, "i_b.png").getpixel((0, 0)), (100, 100, 100))

            im_f_bytes = Image.new("F", (8, 8), 0.5)
            im_f_bytes.info["transparency"] = b"\x00\x00"
            self.assertTrue(125 <= _prepare_video_rgb_image(im_f_bytes, "f_b.tif").getpixel((0, 0))[0] <= 130)

        # Constant F > 255 with a hidden non-(0,0) NaN must still map NaN to 0 (not 255)
        f_const_nan = Image.frombytes("F", (2, 2), struct.pack("<4f", 300.0, 300.0, float("nan"), 300.0))
        f_const_rgb = _prepare_video_rgb_image(f_const_nan, "f_const_nan.tif")
        self.assertEqual(f_const_rgb.getpixel((0, 0)), (255, 255, 255))
        self.assertEqual(f_const_rgb.getpixel((0, 1)), (0, 0, 0))

        # Dropped info["transparency"] during exif_transpose must be restored before RGBA compositing
        l_drop = Image.new("L", (16, 16), 50)
        l_drop.info["transparency"] = 50
        def _drop_trns(im_arg: Image.Image) -> Image.Image:
            cp = im_arg.copy()
            cp.info.pop("transparency", None)
            return cp
        with patch("app.video_backends._safe_exif_transpose", side_effect=_drop_trns):
            l_restored = _prepare_video_rgb_image(l_drop, "l_drop.png")
        self.assertEqual(l_restored.getpixel((8, 8)), (255, 255, 255))

        # 2. 32-bit float (F): [0..1] maps 0.5 -> ~128 (never crushed to 0); negative-only, all-NaN, all-Inf & mixed stay safe
        f_unit = self.tmp_dir / "f_unit.tiff"
        Image.new("F", (64, 64), 0.5).save(f_unit, "TIFF")
        _, fpx = _decode_b64_center(prepare_video_init_image_b64(f_unit))
        self.assertTrue(118 <= fpx[0] <= 138, f"F [0..1] expected ~128, got {fpx}")

        for fname, vals, exp_range in (
            ("neg", [-10.0, -6.0, -4.0, -2.0], (0, 255)),
            ("all_nan", [float("nan")] * 4, (0, 0)),
            ("all_inf", [float("inf")] * 4, (255, 255)),
            ("mixed", [-10.0, -5.0, float("inf"), float("nan")], (0, 255)),
        ):
            fim = Image.frombytes("F", (2, 2), struct.pack("<4f", *vals))
            frgb = _prepare_video_rgb_image(fim, f"{fname}.tiff")
            self.assertEqual(frgb.mode, "RGB")
            self.assertEqual(frgb.size, (2, 2))
            self.assertTrue(exp_range[0] <= frgb.getpixel((0, 0))[0] <= exp_range[1], fname)

        # 3. Premultiplied La/RGBa, PA, L+tRNS, RGB+tRNS & CMYK composite onto opaque white RGB cleanly
        la_pre = Image.new("LA", (32, 32), (100, 128)).convert("La")
        la_rgb = _prepare_video_rgb_image(la_pre, "premul.la")
        self.assertEqual(la_rgb.getpixel((16, 16)), (177, 177, 177))

        rgba_pre = Image.new("RGBA", (32, 32), (200, 100, 50, 128)).convert("RGBa")
        rgba_rgb = _prepare_video_rgb_image(rgba_pre, "premul.rgba")
        self.assertEqual(rgba_rgb.getpixel((16, 16)), (227, 177, 152))

        l_trns_p = self.tmp_dir / "l_trns.png"
        Image.new("L", (64, 64), 50).save(l_trns_p, "PNG", transparency=50)
        _, lpx = _decode_b64_center(prepare_video_init_image_b64(l_trns_p))
        self.assertGreater(lpx[0], 245)

        rgb_trns_p = self.tmp_dir / "rgb_trns.png"
        Image.new("RGB", (64, 64), (10, 20, 30)).save(rgb_trns_p, "PNG", transparency=(10, 20, 30))
        _, rpx_t = _decode_b64_center(prepare_video_init_image_b64(rgb_trns_p))
        self.assertGreater(rpx_t[0], 245)

        cmyk_p = self.tmp_dir / "cmyk.jpg"
        Image.new("CMYK", (64, 64), (0, 255, 255, 0)).save(cmyk_p, "JPEG")
        cmyk_sz, _ = _decode_b64_center(prepare_video_init_image_b64(cmyk_p))
        self.assertEqual(cmyk_sz, (256, 256))

        # 4. _infer_concrete_ratio honors EXIF orientation WITHOUT decoding pixels via ImageOps.exif_transpose,
        #    and survives DecompressionBombError
        exif_p = self.tmp_dir / "exif6_nodcd.jpg"
        raw_e = Image.new("RGB", (120, 240), (20, 120, 220))
        ex = raw_e.getexif()
        ex[0x0112] = 6
        raw_e.save(exif_p, "JPEG", exif=ex)
        with patch.object(ImageOps, "exif_transpose", side_effect=AssertionError("must not decode full pixels")):
            self.assertEqual(_infer_concrete_ratio(exif_p, "adaptive"), "16:9")
        with patch("app.video_backends.Image.open", side_effect=Image.DecompressionBombError("bomb")):
            self.assertEqual(_infer_concrete_ratio(exif_p, "adaptive"), "1:1")

        # 5. Huge reference image DoS, corrupt image files, and bad target_size raise clean ValueError
        fake_huge = MagicMock()
        fake_huge.size = (20000, 20000)
        with self.assertRaisesRegex(ValueError, "超出安全上限"):
            _prepare_video_rgb_image(fake_huge, "huge.png")
        with patch("app.video_backends.Image.open", side_effect=Image.DecompressionBombError("bomb")):
            with self.assertRaisesRegex(ValueError, "超出安全上限"):
                prepare_video_init_image_b64(self.first_img)

        corrupt_p = self.tmp_dir / "corrupt.png"
        corrupt_p.write_bytes(b"not-a-valid-image")
        with self.assertRaisesRegex(ValueError, "损坏或格式不受支持"):
            prepare_video_init_image_b64(corrupt_p)
        with self.assertRaisesRegex(ValueError, "损坏或格式不受支持"):
            prepare_resized_jpeg_bytes(corrupt_p, (256, 256))
        with self.assertRaises(FileNotFoundError):
            prepare_video_init_image_b64(self.tmp_dir / "missing.png")

        for bad_sz in ((0, 256), (-1, 256), (True, 256), (float("nan"), 256), (20000, 20000)):
            with self.assertRaises(ValueError, msg=f"bad target_size={bad_sz!r}"):
                prepare_resized_jpeg_bytes(self.first_img, bad_sz)  # type: ignore[arg-type]

        # 6. validate_request rejects blank/non-path first/last frames, dict/generator/bytearray/str ref_images, and None/empty elements
        volc = VolcSeedanceAdapter({"video_api_base": f"{self.mock.base}/api/v3", "video_api_key": "vk"})
        for bad_req in (
            VideoGenRequest(prompt="t", mode="i2v", first_frame=""),  # type: ignore[arg-type]
            VideoGenRequest(prompt="t", mode="i2v", first_frame=123),  # type: ignore[arg-type]
            VideoGenRequest(prompt="t", mode="fl2v", first_frame=self.first_img, last_frame="   "),  # type: ignore[arg-type]
            VideoGenRequest(prompt="t", mode="fl2v", first_frame=self.first_img, last_frame=456),  # type: ignore[arg-type]
            VideoGenRequest(prompt="t", mode="r2v", ref_images=[None]),  # type: ignore[list-item]
            VideoGenRequest(prompt="t", mode="r2v", ref_images=[self.first_img, ""]),  # type: ignore[list-item]
            VideoGenRequest(prompt="t", mode="r2v", ref_images=str(self.first_img)),  # type: ignore[arg-type]
            VideoGenRequest(prompt="t", mode="r2v", ref_images=bytearray(b"a.png")),  # type: ignore[arg-type]
            VideoGenRequest(prompt="t", mode="r2v", ref_images={str(self.first_img): 1}),  # type: ignore[arg-type]
            VideoGenRequest(prompt="t", mode="r2v", ref_images=(p for p in [self.first_img])),  # type: ignore[arg-type]
        ):
            with self.assertRaises(ValueError):
                volc.validate_request(bad_req, "doubao-seedance-2-6-flash-261215")
        # Tuple of valid Paths IS accepted as Sequence without crashing
        volc.validate_request(
            VideoGenRequest(prompt="t", mode="r2v", ref_images=(self.first_img,)),  # type: ignore[arg-type]
            "doubao-seedance-2-6-flash-261215",
        )

    def test_wave4_exif_metadata_strip_corrupt_headers_headers_ci_and_shutdown(self) -> None:
        import struct
        import sys as _sys
        import zlib
        from app.video_backends import (
            CloudAPIError,
            VideoPollResult,
            _AppShutdownPause,
            _infer_concrete_ratio,
            _parse_json_safe,
            _prepare_video_rgb_image,
            prepare_resized_jpeg_bytes,
        )

        # 1. WebP & PNG EXIF orientation=6 honored without pixel decode; corrupt/out-of-range EXIF & SyntaxError/struct.error survive cleanly
        for fmt, ext in (("WEBP", "webp"), ("PNG", "png"), ("JPEG", "jpg")):
            p = self.tmp_dir / f"w4_exif6.{ext}"
            im = Image.new("RGB", (120, 240), (10, 120, 220))
            ex = im.getexif()
            ex[0x0112] = 6
            ex[0x010F] = "SecretCamMake"
            ex[0x0110] = "SecretCamModel"
            ex[0x8825] = {1: "N", 2: (37.0, 46.0, 29.0), 3: "W", 4: (122.0, 25.0, 9.0)}
            save_kw: dict[str, Any] = {"exif": ex.tobytes()}
            if fmt == "JPEG":
                save_kw["comment"] = b"PRIVATE_GPS_COMMENT_SECRET"
            im.save(p, fmt, **save_kw)
            self.assertEqual(_infer_concrete_ratio(p, "adaptive"), "16:9", fmt)

            # Output JPEG from BOTH prepare_video_init_image_b64 & prepare_resized_jpeg_bytes MUST strip EXIF/GPS/camera/comment
            b64_url = prepare_video_init_image_b64(p)
            raw_init = base64.b64decode(b64_url.split(",", 1)[1])
            self.assertNotIn(b"SecretCamMake", raw_init, fmt)
            self.assertNotIn(b"SecretCamModel", raw_init, fmt)
            self.assertNotIn(b"PRIVATE_GPS_COMMENT_SECRET", raw_init, fmt)
            with Image.open(io.BytesIO(raw_init)) as oim:
                self.assertEqual(dict(oim.getexif()), {}, fmt)
                self.assertNotIn("comment", oim.info, fmt)

            raw_res = prepare_resized_jpeg_bytes(p, (320, 180))
            self.assertNotIn(b"SecretCamMake", raw_res, fmt)
            self.assertNotIn(b"PRIVATE_GPS_COMMENT_SECRET", raw_res, fmt)
            with Image.open(io.BytesIO(raw_res)) as rim:
                self.assertEqual(dict(rim.getexif()), {}, fmt)

        # Out-of-range / non-int EXIF orientation and SyntaxError / struct.error / zlib.error in Image.open
        for bad_exc in (SyntaxError("bad png"), struct.error("short"), zlib.error("bad stream")):
            with patch("app.video_backends.Image.open", side_effect=bad_exc):
                if not isinstance(bad_exc, zlib.error):
                    self.assertEqual(_infer_concrete_ratio(self.first_img, "adaptive"), "1:1")
                with self.assertRaisesRegex(ValueError, "损坏或格式不受支持"):
                    prepare_video_init_image_b64(self.first_img)

        fake_non_int_orient = MagicMock()
        fake_non_int_orient.__enter__.return_value = fake_non_int_orient
        fake_non_int_orient.size = (120, 240)
        for bad_o in (0, 9, True, "6", (6,)):
            fake_non_int_orient.getexif.return_value = {0x0112: bad_o}
            with patch("app.video_backends.Image.open", return_value=fake_non_int_orient):
                self.assertEqual(_infer_concrete_ratio(self.first_img, "adaptive"), "9:16", repr(bad_o))

        # 2. I;16N native-endian tRNS, mode P with RGBA palette (`has_transparency_data` without info["transparency"]),
        #    and malformed L/RGB/P transparency metadata handled cleanly
        im_16n = Image.new("I;16N", (8, 8), 256)
        im_16n.info["transparency"] = (256).to_bytes(2, _sys.byteorder)
        self.assertEqual(_prepare_video_rgb_image(im_16n, "i16n.tif").getpixel((0, 0)), (255, 255, 255))
        rgba_src = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
        rgba_src.paste((200, 50, 50, 255), (4, 4, 12, 12))
        p_rgba = rgba_src.quantize(colors=16)
        self.assertNotIn("transparency", p_rgba.info)
        self.assertTrue(getattr(p_rgba, "has_transparency_data", False))
        p_rgb_out = _prepare_video_rgb_image(p_rgba, "p_rgba.png")
        self.assertEqual(p_rgb_out.getpixel((0, 0)), (255, 255, 255))
        self.assertEqual(p_rgb_out.getpixel((8, 8)), (200, 50, 50))
        for m, bad_t in (("L", b"\x00\x01\x02"), ("RGB", b"\x00"), ("P", "bad")):
            im_bad_t = Image.new(m, (8, 8), 10 if m != "RGB" else (10, 20, 30))
            im_bad_t.info["transparency"] = bad_t
            res_rgb = _prepare_video_rgb_image(im_bad_t, f"{m}_bad_t.png")
            self.assertEqual(res_rgb.mode, "RGB")

        # 3. _request_raw forwards allow_loopback & allow_private_lan to _safe_http_request
        ds_lan = DashScopeWanAdapter(
            {
                "video_api_base": "http://nas.home/api/v1",
                "video_api_key": "k",
                "allow_private_cloud_relay": True,
            }
        )
        with (
            patch("app.video_backends._resolve_video_ips", return_value=["192.168.1.50"]),
            patch("app.video_backends._safe_http_request", return_value=MagicMock(status_code=200)) as mock_sreq,
        ):
            ds_lan._request_raw("GET", "http://nas.home/api/v1/tasks/1")
            self.assertEqual(mock_sreq.call_args.kwargs.get("allow_private_lan"), True)
            self.assertEqual(mock_sreq.call_args.kwargs.get("allow_loopback"), False)

        # 4. Case-insensitive RETRY-AFTER header honored in _request_json_with_retry; _parse_json_safe does NOT bypass size-limit RuntimeError
        oai_ci = OpenAIVideoAdapter({"video_api_base": f"{self.mock.base}/v1", "video_api_key": "sk-ci"})
        r429_upper = MagicMock(status_code=429, headers={"RETRY-AFTER": "3"}, text='{"message":"rate limited"}')
        r429_upper.json.return_value = {"message": "rate limited"}
        r200_ok = MagicMock(status_code=200, headers={"CONTENT-TYPE": "application/json"}, text='{"status":"completed"}')
        r200_ok.json.return_value = {"status": "completed"}
        with (
            patch.object(oai_ci, "_request_raw", side_effect=[r429_upper, r200_ok]),
            patch.object(oai_ci, "_sleep_interruptible") as mock_slp,
        ):
            st, _ = oai_ci._request_json_with_retry("GET", f"{self.mock.base}/v1/videos/1", max_retries=2)
            self.assertEqual(st, 200)
            self.assertAlmostEqual(mock_slp.call_args.args[0], 3.0, places=2)

        bomb_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        bomb_resp.json.side_effect = AssertionError("must not fall back to unbounded resp.json()")
        with patch("app.cloud_http.decode_response_content", side_effect=RuntimeError("响应体积超出安全上限（32 MB）。")):
            with self.assertRaisesRegex(RuntimeError, "安全上限"):
                _parse_json_safe(bomb_resp)

        # 5. generate_video stops failover immediately when cancel_event / shutdown_event sets during 429;
        #    resume_from_task_id wakes immediately from poll_task on shutdown_event WITHOUT calling cancel_task
        ds_fail = DashScopeWanAdapter(
            {
                "video_api_base": f"{self.mock.base}/primary",
                "video_backup_base": f"{self.mock.base}/backup",
                "video_api_key": "k1,k2",
                "video_model": "wan2.6-t2v",
            }
        )
        ev_cancel_mid = threading.Event()
        sub_calls = [0]

        def _cancel_after_first(req: VideoGenRequest, model: str, **kw: Any) -> str:
            sub_calls[0] += 1
            ev_cancel_mid.set()
            raise CloudAPIError("rate limit", category="rate_limit", status_code=429)

        with patch.object(ds_fail, "submit_task", side_effect=_cancel_after_first):
            with self.assertRaises(InterruptedError):
                ds_fail.generate_video(VideoGenRequest(prompt="t", mode="t2v"), self.tmp_dir / "c.mp4", cancel_event=ev_cancel_mid)
        self.assertEqual(sub_calls[0], 1)

        volc_sd = VolcSeedanceAdapter({"video_api_base": f"{self.mock.base}/api/v3", "video_api_key": "vk"})
        ev_sd = threading.Event()

        def _slow_poll(tid: str, model: str, *, cancel_event: Any = None, **kw: Any) -> VideoPollResult:
            self.assertIsNotNone(cancel_event)
            ev_sd.set()
            if cancel_event.is_set():
                raise InterruptedError("stopped by shutdown")
            return VideoPollResult(status="running")

        with (
            patch.object(volc_sd, "poll_task", side_effect=_slow_poll),
            patch.object(volc_sd, "cancel_task") as mock_no_cancel,
        ):
            with self.assertRaises(_AppShutdownPause):
                volc_sd.resume_from_task_id("tid-sd", "doubao-seedance-2-6-flash-261215", self.tmp_dir / "sd.mp4", shutdown_event=ev_sd)
            mock_no_cancel.assert_not_called()

        # 6. OpenAI relative video_url resolves cleanly when api_base has query string; MiniMax prefixed H3 r2v ratio;
        #    chat_video forwards MAX_VIDEO_DOWNLOAD_BYTES to _request_raw
        oai_q = OpenAIVideoAdapter(
            {"video_api_base": "https://relay.example.com/v1?api-version=2025-01-01", "video_api_key": "sk-q"}
        )
        resolved_rel = oai_q.resolve_download_url(VideoPollResult(status="succeeded", video_url="videos/99/content"), "sora-2")
        self.assertEqual(resolved_rel, "https://relay.example.com/v1/videos/99/content")
        self.assertIn("Authorization", oai_q.get_download_headers("videos/99/content", model="sora-2"))

        mm_pref = MiniMaxVideoAdapter({"video_api_base": self.mock.base, "video_api_key": "mk"})
        self.assertTrue(mm_pref._needs_explicit_ratio_in_r2v("minimax/MiniMax-H3-Lite"))

        chat_cap = OpenAIVideoAdapter(
            {"video_api_base": self.mock.base, "video_api_key": "ck", "video_dialect": "chat_video", "video_model": "sora-chat"},
            tmp_dir=self.tmp_dir,
        )
        r_vid = MagicMock(status_code=200, headers={"Content-Type": "video/mp4"}, content=FAKE_MP4)
        with (
            patch.object(chat_cap, "_request_raw", return_value=r_vid) as mock_chat_raw,
            patch("app.cloud_http.decode_response_content", return_value=FAKE_MP4),
        ):
            tid_c = chat_cap.submit_task(VideoGenRequest(prompt="v", mode="t2v"), "sora-chat")
            from app.video_backends import MAX_VIDEO_DOWNLOAD_BYTES

            self.assertEqual(mock_chat_raw.call_args.kwargs.get("max_decompressed_bytes"), MAX_VIDEO_DOWNLOAD_BYTES)
            # Clean up inline temp file created by submit_task
            p_c = Path(chat_cap._task_meta_store[tid_c]["immediate_file_path"])
            p_c.unlink(missing_ok=True)

        # 7. chat_video allows >32MB application/octet-stream direct MP4, while capping non-video octet-stream at 32MB
        r_oct = MagicMock(status_code=200, headers={"Content-Type": "application/octet-stream"}, content=FAKE_MP4)
        with (
            patch.object(chat_cap, "_request_raw", return_value=r_oct),
            patch("app.cloud_http.decode_response_content", return_value=FAKE_MP4) as mock_dec_oct,
        ):
            tid_o = chat_cap.submit_task(VideoGenRequest(prompt="v", mode="t2v"), "sora-chat")
            self.assertEqual(mock_dec_oct.call_args.kwargs.get("max_decompressed_bytes"), MAX_VIDEO_DOWNLOAD_BYTES)
            Path(chat_cap._task_meta_store[tid_o]["immediate_file_path"]).unlink(missing_ok=True)

        # 8. Expired-link 403 refresh in resume_from_task_id honors shutdown_event via _CombinedStopEvent
        ev_exp_sd = threading.Event()
        volc_exp = VolcSeedanceAdapter({"video_api_base": self.mock.base, "video_api_key": "vk"})
        poll_calls = {"n": 0}

        def _exp_poll(tid: str, model: str, *, cancel_event: Any = None, **kw: Any) -> VideoPollResult:
            poll_calls["n"] += 1
            if poll_calls["n"] == 1:
                return VideoPollResult(status="succeeded", video_url="https://cdn.example.com/expired.mp4")
            self.assertIsNotNone(cancel_event)
            ev_exp_sd.set()
            if cancel_event.is_set():
                raise InterruptedError("stopped during expired-link refresh")
            return VideoPollResult(status="running")

        with (
            patch.object(volc_exp, "poll_task", side_effect=_exp_poll),
            patch("app.cloud_media.download_media_safely", side_effect=RuntimeError("HTTP 403 Forbidden")),
        ):
            with self.assertRaises(_AppShutdownPause):
                volc_exp.resume_from_task_id(
                    "tid-exp-sd",
                    "doubao-seedance-2-6-flash-261215",
                    self.tmp_dir / "exp_sd.mp4",
                    shutdown_event=ev_exp_sd,
                )

    def test_wave1_chat_video_magic_streaming_and_cross_drive_move(self) -> None:
        import errno as _errno
        import gzip
        import os as _os
        from app.backends import CloudAPIError

        chat_dir = self.tmp_dir / "chat_w1"
        chat_dir.mkdir()
        chat_ad = OpenAIVideoAdapter(
            {"video_api_base": self.mock.base, "video_api_key": "ck", "video_dialect": "chat_video", "video_model": "sora-chat"},
            tmp_dir=chat_dir,
        )

        # 1. B-10: Reject JSON / corrupt / HTML masquerading as Content-Type: video/mp4 (streaming path!)
        for bad_payload in (b'{"error":"quota exceeded"}', b"NOT_A_REAL_VIDEO_PAYLOAD" * 8, b"<html>WAF block</html>"):
            r_bad_vid = MagicMock(status_code=200, headers={"Content-Type": "video/mp4"})
            r_bad_vid.raw = io.BytesIO(bad_payload)
            with patch.object(chat_ad, "_request_raw", return_value=r_bad_vid):
                with self.assertRaises(CloudAPIError):
                    chat_ad.submit_task(VideoGenRequest(prompt="bad vid", mode="t2v"), "sora-chat")
            self.assertEqual(list(chat_dir.glob("chatvid_*")), [])
            self.assertEqual(list(chat_dir.glob(".chatvid_*")), [])

        # 2. B-10: Reject invalid bytes on `it.get("bytes")` and `data_uri` branches
        r_json_fake = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        r_json_fake.raw = io.BytesIO(b"{}")
        with (
            patch.object(chat_ad, "_request_raw", return_value=r_json_fake),
            patch("app.cloud_parsers.extract_media_candidates", return_value={"items": [{"bytes": b'{"error":"bad"}'}]}),
        ):
            with self.assertRaises(CloudAPIError):
                chat_ad.submit_task(VideoGenRequest(prompt="bad bytes", mode="t2v"), "sora-chat")
        self.assertEqual(list(chat_dir.glob("chatvid_*")), [])

        bad_b64 = base64.b64encode(b'{"error":"fake video data uri"}').decode("ascii")
        sse_bad_uri = f'data: {{"choices":[{{"delta":{{"content":"data:video/mp4;base64,{bad_b64}"}}}}]}}\n\ndata: [DONE]\n\n'.encode("utf-8")
        r_bad_uri = MagicMock(status_code=200, headers={"Content-Type": "text/event-stream"})
        r_bad_uri.raw = io.BytesIO(sse_bad_uri)
        with patch.object(chat_ad, "_request_raw", return_value=r_bad_uri):
            with self.assertRaises(CloudAPIError):
                chat_ad.submit_task(VideoGenRequest(prompt="bad uri", mode="t2v"), "sora-chat")
        self.assertEqual(list(chat_dir.glob("chatvid_*")), [])

        # 3. B-10: Direct `video/mp4` streams in bounded chunks straight to disk and rejects gzip bomb
        stream_chunks = [FAKE_MP4, b"\x00" * 1024, b"\x11" * 1024]
        r_stream_ok = MagicMock(status_code=200, headers={"Content-Type": "video/mp4"})
        r_stream_ok.raw = io.BytesIO(b"".join(stream_chunks))
        with patch.object(chat_ad, "_request_raw", return_value=r_stream_ok):
            tid_ok = chat_ad.submit_task(VideoGenRequest(prompt="stream ok", mode="t2v"), "sora-chat")
        saved_stream_p = Path(chat_ad._task_meta_store[tid_ok]["immediate_file_path"])
        self.assertTrue(saved_stream_p.is_file())
        self.assertEqual(saved_stream_p.read_bytes(), b"".join(stream_chunks))

        # Gzip bomb on direct video/mp4 aborted cleanly with zero leftover files
        bomb_gz = gzip.compress(FAKE_MP4 + b"\x00" * (2 * 1024 * 1024))
        r_bomb = MagicMock(status_code=200, headers={"Content-Type": "video/mp4", "Content-Encoding": "gzip"})
        r_bomb.raw = io.BytesIO(bomb_gz)
        with (
            patch.object(chat_ad, "_request_raw", return_value=r_bomb),
            patch("app.video_backends.MAX_VIDEO_DOWNLOAD_BYTES", 128 * 1024),
        ):
            with self.assertRaisesRegex(RuntimeError, "安全上限"):
                chat_ad.submit_task(VideoGenRequest(prompt="bomb", mode="t2v"), "sora-chat")
        self.assertEqual([p for p in chat_dir.glob("chatvid_*") if p != saved_stream_p], [])
        self.assertEqual(list(chat_dir.glob(".chatvid_*")), [])

        # 4. B-06: resume_from_task_id uses cross_drive_atomic_move (EXDEV copy+replace + locked source unlink ok)
        dst_moved = self.tmp_dir / "moved_exdev.mp4"
        real_replace = _os.replace
        exdev_state = {"triggered": False}

        def _exdev_on_first(src_p: object, dst_p: object) -> None:
            if not exdev_state["triggered"] and Path(src_p).resolve() == saved_stream_p.resolve():
                exdev_state["triggered"] = True
                raise OSError(_errno.EXDEV, "Invalid cross-device link")
            real_replace(src_p, dst_p)  # type: ignore[arg-type]

        real_unlink = Path.unlink

        def _locked_src_unlink(path_self: Path, *a: Any, **k: Any) -> None:
            if path_self.resolve() == saved_stream_p.resolve():
                raise PermissionError("source still scanned by AV")
            real_unlink(path_self, *a, **k)

        with (
            patch("os.replace", side_effect=_exdev_on_first),
            patch.object(Path, "unlink", _locked_src_unlink),
            patch("app.fs_utils.time.sleep"),
        ):
            res_mv = chat_ad.resume_from_task_id(tid_ok, "sora-chat", dst_moved)
        self.assertTrue(exdev_state["triggered"])
        self.assertEqual(res_mv.mp4_path, dst_moved)
        self.assertEqual(dst_moved.read_bytes(), b"".join(stream_chunks))
        saved_stream_p.unlink(missing_ok=True)

        # 5. B-10: ambiguous `application/octet-stream` multi-chunk JSON ending in <128B tail succeeds,
        #    and >32MB non-video stream aborts right at 32MB without re-sniffing mid-stream `ftyp`
        json_obj = {
            "choices": [
                {
                    "message": {
                        "content": (
                            "Generated video ready: "
                            + ("a" * 140)
                            + f" {self.mock.base}/media/ok.mp4"
                        )
                    }
                }
            ]
        }
        json_bytes = json.dumps(json_obj).encode("utf-8")
        self.assertGreater(len(json_bytes), 200)
        self.assertLess(len(json_bytes) - 200, 128)
        r_split_json = MagicMock(status_code=200, headers={"Content-Type": "application/octet-stream"})
        r_split_json.iter_content.return_value = iter([json_bytes[:200], json_bytes[200:]])
        with patch.object(chat_ad, "_request_raw", return_value=r_split_json):
            tid_split = chat_ad.submit_task(VideoGenRequest(prompt="split json", mode="t2v"), "sora-chat")
        self.assertEqual(chat_ad._immediate_urls.get(tid_split), f"{self.mock.base}/media/ok.mp4")

        yielded_count = {"n": 0}

        def _oversized_non_video_chunks(chunk_size: int = 65536):
            for idx in range(540):
                yielded_count["n"] += 1
                # Include a mid-stream chunk starting with ftyp header to prove sniffing runs once on header only
                if idx == 10:
                    yield FAKE_MP4 + (b"Z" * (65536 - len(FAKE_MP4)))
                else:
                    yield b"{" + (b"x" * 65535)

        r_big_oct = MagicMock(status_code=200, headers={"Content-Type": "application/octet-stream"})
        r_big_oct.iter_content.side_effect = _oversized_non_video_chunks
        with patch.object(chat_ad, "_request_raw", return_value=r_big_oct):
            with self.assertRaisesRegex(RuntimeError, "安全上限"):
                chat_ad.submit_task(VideoGenRequest(prompt="big non-video", mode="t2v"), "sora-chat")
        self.assertEqual(yielded_count["n"], 513, f"Expected immediate abort at chunk 513 (32MB+64KB), got {yielded_count['n']}")
        self.assertEqual(list(chat_dir.glob("chatvid_*")), [])
        self.assertEqual(list(chat_dir.glob(".chatvid_*")), [])


if __name__ == "__main__":
    unittest.main()

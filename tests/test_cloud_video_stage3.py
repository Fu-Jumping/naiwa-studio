"""Stage 3 verification: official adapter fixes, 8 relay video dialects, transcoder & crash recovery."""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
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
from PIL import Image, ImageDraw

from app.presets_loader import load_presets
from app.server import VideoJobManager
from app.storage import StudioStorage
from app.video_backends import (
    CloudAPIError,
    DashScopeWanAdapter,
    MiniMaxVideoAdapter,
    OpenAIVideoAdapter,
    VideoGenRequest,
    VolcSeedanceAdapter,
    _parse_openai_size,
    prepare_resized_jpeg_bytes,
)
from app.video_transcoder import (
    ensure_webview_playable_mp4,
    find_ffmpeg_executable,
    probe_video_info,
    remux_hls_to_mp4,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FAKE_MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41" + b"\x00" * 64


def _synthesize_real_mp4(
    ffmpeg_exe: Path,
    dst: Path,
    *,
    vcodec: str = "mpeg4",
    extra_args: tuple[str, ...] = (),
) -> bytes:
    cmd = [
        str(ffmpeg_exe),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x120:rate=12",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=44100",
        "-t",
        "1.2",
        "-c:v",
        vcodec,
        *extra_args,
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-shortest",
        str(dst),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not dst.is_file():
        raise RuntimeError(f"Failed to synthesize {vcodec} MP4: {res.stderr}")
    return dst.read_bytes()


class _MultiDialectMockServer:
    """Loopback server emulating Kling, Gemini Veo, Duomi, Grsai, Suchuang, NewAPI/Kie, Chat SSE & OpenAI 422."""

    def __init__(self, mp4_bytes: bytes = FAKE_MP4) -> None:
        self.mp4_bytes = mp4_bytes
        self.requests_log: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.poll_counts: dict[str, int] = {}
        self.delay_media_sec = 0.0
        self.duomi_status = 3
        self.veo_rai_block = False
        self.serve_corrupt_mp4 = False
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> "_MultiDialectMockServer":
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

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_bytes(self, code: int, data: bytes, ctype: str) -> None:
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

                if parsed.path == "/media/ok.mp4":
                    if outer.delay_media_sec > 0:
                        time.sleep(outer.delay_media_sec)
                    if outer.serve_corrupt_mp4:
                        # Passes MP4 magic header check (`ftypisom`) but fails FFmpeg demux/probe!
                        self._send_bytes(200, b"\x00\x00\x00\x18ftypisom" + b"GARBAGE" * 16, "video/mp4")
                        return
                    self._send_bytes(200, outer.mp4_bytes, "video/mp4")
                    return

                # DashScope poll for VideoJobManager concurrency/recovery/corrupt tests
                if parsed.path.startswith("/api/v1/tasks/"):
                    tid = parsed.path.rsplit("/", 1)[-1]
                    if tid.startswith("slow-"):
                        time.sleep(0.25)
                    self._send_json(
                        200,
                        {"output": {"task_status": "SUCCEEDED", "video_url": f"{outer.base}/media/ok.mp4"}},
                    )
                    return

                # Kling poll
                if parsed.path.startswith("/v1/videos/image2video/"):
                    self._send_json(
                        200,
                        {
                            "code": 0,
                            "data": {
                                "task_status": "succeed",
                                "task_result": {"videos": [{"url": f"{outer.base}/media/ok.mp4"}]},
                            },
                        },
                    )
                    return

                # Gemini Veo poll
                if parsed.path.startswith("/operations/") or parsed.path.startswith("/models/"):
                    if outer.veo_rai_block:
                        self._send_json(
                            200,
                            {
                                "done": True,
                                "response": {
                                    "generateVideoResponse": {
                                        "raiMediaFilteredReasons": ["blocked_by_safety_policy"]
                                    }
                                },
                            },
                        )
                        return
                    self._send_json(
                        200,
                        {
                            "done": True,
                            "response": {
                                "generateVideoResponse": {
                                    "generatedSamples": [{"video": {"uri": f"{outer.base}/media/ok.mp4"}}]
                                }
                            },
                        },
                    )
                    return

                # Duomi poll (FIX-5: 2=failed, 3=succeeded)
                if parsed.path.startswith("/api/video/status/"):
                    self._send_json(
                        200,
                        {
                            "status": outer.duomi_status,
                            "video_url": f"{outer.base}/media/ok.mp4" if outer.duomi_status == 3 else "",
                            "message": "quota error" if outer.duomi_status == 2 else "",
                        },
                    )
                    return

                # Suchuang poll
                if parsed.path == "/api/video/detail":
                    self._send_json(200, {"status": 3, "video_url": f"{outer.base}/media/ok.mp4"})
                    return

                # NewAPI / Kie.ai stringified resultJson
                if parsed.path.startswith("/v1/video/generations/"):
                    self._send_json(
                        200,
                        {
                            "data": {
                                "state": "success",
                                "resultJson": json.dumps({"resultUrls": [f"{outer.base}/media/ok.mp4"]}),
                            }
                        },
                    )
                    return

                # OpenAI poll
                if parsed.path.startswith("/v1/videos/"):
                    self._send_json(200, {"status": "completed", "video_url": f"{outer.base}/media/ok.mp4"})
                    return

                # Volc test_connection returning HTTP 200 HTML trap
                if parsed.path == "/api/v3/contents/generations/tasks":
                    self._send_bytes(200, b"<!doctype html><html>login</html>", "text/html")
                    return

                self._send_json(404, {"message": f"unknown GET {parsed.path}"})

            def do_POST(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                body = self._read_body()
                outer._record("POST", parsed.path, parsed.query, dict(self.headers), body)

                if parsed.path == "/api/v1/services/aigc/video-generation/video-synthesis":
                    self._send_json(200, {"output": {"task_id": f"slow-{time.time_ns()}", "task_status": "PENDING"}})
                    return
                if parsed.path == "/v1/videos/image2video":
                    self._send_json(200, {"code": 0, "data": {"task_id": "kling-1"}})
                    return
                if parsed.path.endswith(":predictLongRunning"):
                    self._send_json(200, {"name": "operations/veo-op-1"})
                    return
                if parsed.path == "/api/video/generate":
                    self._send_json(200, {"task_id": "duomi-1"})
                    return
                if parsed.path == "/v1/video/generations":
                    payload = json.loads(body.decode("utf-8"))
                    if payload.get("webHook") == "-1":
                        self._send_json(200, {"id": "grsai-1"})
                    else:
                        self._send_json(200, {"data": {"task_id": "kie-1"}})
                    return
                if parsed.path == "/v1/draw/result":
                    self._send_json(
                        200,
                        {"status": "succeeded", "results": [{"url": f"{outer.base}/media/ok.mp4"}]},
                    )
                    return
                if parsed.path == "/api/video/submit":
                    self._send_json(200, {"data": {"id": "suchuang-1"}})
                    return
                if parsed.path == "/v1/chat/completions":
                    sse = (
                        'data: {"choices":[{"delta":{"content":"<video src=\\"'
                        + f"{outer.base}/media/ok.mp4"
                        + '\\"></video>"}}]}\n\n'
                        "data: [DONE]\n\n"
                    ).encode("utf-8")
                    self._send_bytes(200, sse, "text/event-stream")
                    return
                if parsed.path == "/v1/videos":
                    ctype = (self.headers.get("Content-Type") or "").lower()
                    if "multipart/form-data" in ctype:
                        self._send_json(422, {"error": {"message": "multipart not supported"}})
                        return
                    self._send_json(200, {"id": "oai-i2v-json"})
                    return

                self._send_json(404, {"message": f"unknown POST {parsed.path}"})

        return Handler


class TestCloudVideoStage3(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.ffmpeg_exe = find_ffmpeg_executable()
        if self.ffmpeg_exe is not None:
            self.real_mp4 = _synthesize_real_mp4(self.ffmpeg_exe, self.tmp_dir / "valid.mp4")
        else:
            self.real_mp4 = FAKE_MP4
        self.mock = _MultiDialectMockServer(self.real_mp4).start()

        # Create a tall portrait image with distinct top & bottom markers to verify no cropping
        self.portrait_img = self.tmp_dir / "portrait.png"
        im = Image.new("RGB", (300, 900), (20, 40, 200))
        draw = ImageDraw.Draw(im)
        draw.rectangle([0, 0, 300, 120], fill=(255, 0, 0))
        draw.rectangle([0, 780, 300, 900], fill=(0, 255, 0))
        im.save(self.portrait_img, "PNG")

    def tearDown(self) -> None:
        self.mock.stop()
        self._tmp.cleanup()

    def test_resize_padding_and_portrait_openai_size(self) -> None:
        jpeg_bytes = prepare_resized_jpeg_bytes(self.portrait_img, (400, 400))
        with Image.open(io.BytesIO(jpeg_bytes)) as padded:
            self.assertEqual(padded.size, (400, 400))
            # Left/right padded regions are white
            lpx = padded.getpixel((10, 200))
            self.assertGreater(lpx[0], 240)
            self.assertGreater(lpx[1], 240)
            self.assertGreater(lpx[2], 240)
            # Top red marker and bottom green marker are BOTH preserved (not cropped!)
            top_px = padded.getpixel((200, 20))
            bot_px = padded.getpixel((200, 380))
            self.assertGreater(top_px[0], 200)
            self.assertLess(top_px[1], 60)
            self.assertGreater(bot_px[1], 200)
            self.assertLess(bot_px[0], 60)

        self.assertEqual(_parse_openai_size("720P", "9:16"), ("720x1280", (720, 1280)))
        self.assertEqual(_parse_openai_size("1080P", "3:4"), ("1080x1920", (1080, 1920)))
        self.assertEqual(_parse_openai_size("720P", "1:1"), ("720x720", (720, 720)))
        self.assertEqual(_parse_openai_size("2K"), ("1920x1080", (1920, 1080)))

    def test_official_adapter_guards(self) -> None:
        # VolcSeedanceAdapter: omit generate_audio on 1.0, lowercase 720P->720p, coerce adaptive on t2v, reject HTML probe
        volc = VolcSeedanceAdapter(
            {"video_api_base": f"{self.mock.base}/api/v3", "video_api_key": "vk-test", "video_model": "doubao-seedance-1-0-pro"}
        )
        with patch.object(volc, "_request_json", return_value=(200, {"id": "v-1"})) as mock_rj:
            volc.submit_task(
                VideoGenRequest(prompt="test", mode="t2v", duration_sec=5, resolution="720P", ratio="adaptive", generate_audio=True),
                "doubao-seedance-1-0-pro",
            )
            sent_body = mock_rj.call_args.kwargs["json"]
            self.assertNotIn("generate_audio", sent_body)
            self.assertEqual(sent_body["resolution"], "720p")
            self.assertNotEqual(sent_body["ratio"], "adaptive")
        probe_volc = volc.test_connection()
        self.assertFalse(probe_volc["ok"])

        # DashScopeWanAdapter: unified schema avoids adaptive on t2v/r2v
        ds = DashScopeWanAdapter(
            {"video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "dk-test", "video_model": "wan2.7-t2v"}
        )
        with patch.object(ds, "_request_json", return_value=(200, {"output": {"task_id": "d-1"}})) as mock_ds:
            ds.submit_task(
                VideoGenRequest(prompt="test", mode="t2v", duration_sec=5, resolution="720P", ratio="adaptive"),
                "wan2.7-t2v",
            )
            ds_body = mock_ds.call_args.kwargs["json"]
            self.assertNotEqual(ds_body["parameters"].get("ratio"), "adaptive")

        # MiniMaxVideoAdapter: regex detects prefixed H3, preserves /api/v1, caps S2V-01 refs to 1
        self.assertTrue(MiniMaxVideoAdapter.is_v2_model("minimax/MiniMax-H3-Lite"))
        mm_api = MiniMaxVideoAdapter(
            {"video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "mk-test", "video_model": "S2V-01"}
        )
        self.assertTrue(mm_api.api_base.endswith("/api/v1"))
        with patch.object(mm_api, "_request_json", return_value=(200, {"base_resp": {"status_code": 0}, "task_id": "m-1"})) as mock_mm:
            mm_api.submit_task(
                VideoGenRequest(prompt="test", mode="r2v", ref_images=[self.portrait_img, self.portrait_img]),
                "S2V-01",
            )
            mm_body = mock_mm.call_args.kwargs["json"]
            self.assertEqual(len(mm_body["subject_reference"][0]["image"]), 1)

    def test_multi_dialect_openai_video_relays(self) -> None:
        # 1. Kling JWT + raw Base64 (no data: prefix)
        kling = OpenAIVideoAdapter(
            {
                "video_api_base": self.mock.base,
                "video_api_key": "ak123|sk456",
                "video_model": "kling-v1-6",
                "video_dialect": "kling_video",
            }
        )
        kling.poll_interval_min = 0.01
        res_k = kling.generate_video(
            VideoGenRequest(prompt="smile", mode="i2v", first_frame=self.portrait_img, duration_sec=5),
            self.tmp_dir / "kling.mp4",
        )
        self.assertEqual(res_k.task_id, "kling-1")
        k_post = next(r for r in self.mock.requests_log if r["path"] == "/v1/videos/image2video")
        auth_val = k_post["headers"]["authorization"]
        self.assertTrue(auth_val.startswith("Bearer ") and len(auth_val.split(".")) == 3)
        k_body = json.loads(k_post["body"].decode("utf-8"))
        self.assertFalse(k_body["image"].startswith("data:"))
        base64.b64decode(k_body["image"], validate=True)

        # 2. Gemini Veo x-goog-api-key + raiMediaFilteredReasons block
        veo = OpenAIVideoAdapter(
            {
                "video_api_base": self.mock.base,
                "video_api_key": "AIzaSyTestVeoKey",
                "video_model": "veo-3.0-generate-001",
                "video_dialect": "gemini_veo",
            }
        )
        veo.poll_interval_min = 0.01
        res_v = veo.generate_video(
            VideoGenRequest(prompt="wave", mode="t2v", duration_sec=5),
            self.tmp_dir / "veo.mp4",
        )
        self.assertEqual(res_v.task_id, "operations/veo-op-1")
        v_post = next(r for r in self.mock.requests_log if r["path"].endswith(":predictLongRunning"))
        self.assertEqual(v_post["headers"].get("x-goog-api-key"), "AIzaSyTestVeoKey")
        self.mock.veo_rai_block = True
        with self.assertRaises(CloudAPIError):
            veo.generate_video(VideoGenRequest(prompt="blocked", mode="t2v", duration_sec=5), self.tmp_dir / "veo_bad.mp4")
        self.mock.veo_rai_block = False

        # 3. Duomi numeric status FIX-5: 2=failed, 3=succeeded
        duomi = OpenAIVideoAdapter(
            {
                "video_api_base": self.mock.base,
                "video_api_key": "dm-key",
                "video_model": "veo-fast",
                "video_dialect": "duomi_video",
            }
        )
        self.mock.duomi_status = 2
        self.assertEqual(duomi.poll_task("duomi-1", "veo-fast").status, "failed")
        self.mock.duomi_status = 3
        self.assertEqual(duomi.poll_task("duomi-1", "veo-fast").status, "succeeded")

        # 4. Grsai webHook: "-1" + POST /v1/draw/result
        grsai = OpenAIVideoAdapter(
            {
                "video_api_base": self.mock.base,
                "video_api_key": "gr-key",
                "video_model": "sora-2",
                "video_dialect": "grsai_video",
            }
        )
        grsai.poll_interval_min = 0.01
        res_g = grsai.generate_video(VideoGenRequest(prompt="jump", mode="t2v"), self.tmp_dir / "grsai.mp4")
        self.assertEqual(res_g.task_id, "grsai-1")
        self.assertTrue(any(r["path"] == "/v1/draw/result" and r["method"] == "POST" for r in self.mock.requests_log))

        # 5. Suchuang form-urlencoded + bare Authorization
        sc = OpenAIVideoAdapter(
            {
                "video_api_base": self.mock.base,
                "video_api_key": "sc-raw-key",
                "video_model": "sora-2",
                "video_dialect": "suchuang_video",
            }
        )
        sc.poll_interval_min = 0.01
        res_sc = sc.generate_video(VideoGenRequest(prompt="blink", mode="t2v"), self.tmp_dir / "sc.mp4")
        self.assertEqual(res_sc.task_id, "suchuang-1")
        sc_post = next(r for r in self.mock.requests_log if r["path"] == "/api/video/submit")
        self.assertEqual(sc_post["headers"]["authorization"], "sc-raw-key")
        self.assertIn("application/x-www-form-urlencoded", sc_post["headers"].get("content-type", ""))

        # 6. NewAPI + Kie.ai stringified resultJson
        newapi = OpenAIVideoAdapter(
            {
                "video_api_base": self.mock.base,
                "video_api_key": "na-key",
                "video_model": "sora-2",
                "video_dialect": "newapi_video",
            }
        )
        newapi.poll_interval_min = 0.01
        res_na = newapi.generate_video(VideoGenRequest(prompt="nod", mode="t2v"), self.tmp_dir / "newapi.mp4")
        self.assertEqual(res_na.task_id, "kie-1")

        # 7. Chat SSE video extraction
        chatv = OpenAIVideoAdapter(
            {
                "video_api_base": self.mock.base,
                "video_api_key": "cv-key",
                "video_model": "sora-chat",
                "video_dialect": "chat_video",
            }
        )
        res_cv = chatv.generate_video(VideoGenRequest(prompt="dance", mode="t2v"), self.tmp_dir / "chatv.mp4")
        self.assertGreater(res_cv.bytes_size, 0)

        # 8. OpenAI i2v 422 multipart -> JSON fallback
        oai = OpenAIVideoAdapter(
            {"video_api_base": f"{self.mock.base}/v1", "video_api_key": "sk-fb", "video_model": "sora-2"}
        )
        tid_fb = oai.submit_task(VideoGenRequest(prompt="fb", mode="i2v", first_frame=self.portrait_img), "sora-2")
        self.assertEqual(tid_fb, "oai-i2v-json")
        oai_posts = [r for r in self.mock.requests_log if r["path"] == "/v1/videos"]
        self.assertEqual(len(oai_posts), 2)
        self.assertIn("application/json", oai_posts[1]["headers"].get("content-type", ""))

    def test_poll_resilience_retry_after_524_404_and_no_timeout_cancel(self) -> None:
        oai = OpenAIVideoAdapter(
            {"video_api_base": f"{self.mock.base}/v1", "video_api_key": "sk-r", "video_model": "sora-2"}
        )
        r404 = MagicMock(status_code=404, headers={}, text='{"message":"not ready"}')
        r404.json.return_value = {"message": "not ready"}
        r429 = MagicMock(status_code=429, headers={"Retry-After": "1"}, text='{"message":"slow down"}')
        r429.json.return_value = {"message": "slow down"}
        r524 = MagicMock(status_code=524, headers={}, text='{"message":"gateway timeout"}')
        r524.json.return_value = {"message": "gateway timeout"}
        rok = MagicMock(status_code=200, headers={}, text='{"status":"completed","video_url":"https://cdn.example/v.mp4"}')
        rok.json.return_value = {"status": "completed", "video_url": "https://cdn.example/v.mp4"}

        with (
            patch.object(oai, "_request_raw", side_effect=[r404, r429, r524, rok]) as mock_raw,
            patch.object(oai, "_sleep_interruptible") as mock_sleep,
        ):
            res = oai.poll_task("t-res", "sora-2")
            self.assertEqual(res.status, "succeeded")
            self.assertEqual(mock_raw.call_count, 4)
            self.assertEqual(mock_sleep.call_count, 3)
            # Retry-After=1 honored
            self.assertAlmostEqual(mock_sleep.call_args_list[1].args[0], 1.0, places=2)

        # Timeout does NOT call cancel_task and exposes task_id
        with (
            patch.object(oai, "cancel_task") as mock_cancel,
            patch("app.video_backends.compute_poll_timeout_sec", return_value=0.01),
        ):
            with self.assertRaises(CloudAPIError) as ctx:
                oai.resume_from_task_id("keep-me-123", "sora-2", self.tmp_dir / "never.mp4", started_at=time.time() - 10.0)
            self.assertIn("keep-me-123", str(ctx.exception))
            mock_cancel.assert_not_called()

    def test_transcoder_codec_probe_hevc_and_hls_remux(self) -> None:
        if self.ffmpeg_exe is None:
            self.skipTest("Local ffmpeg executable not available")

        src = self.tmp_dir / "valid.mp4"
        info = probe_video_info(src, ffmpeg_path=self.ffmpeg_exe)
        self.assertIn("video_codec", info)
        self.assertIn("pix_fmt", info)
        self.assertTrue(info["video_codec"])

        # Synthetic H.264 HLS playlist (real cloud HLS uses H.264/HEVC in MPEG-TS)
        hls_src = self.tmp_dir / "hls_src.mp4"
        _synthesize_real_mp4(
            self.ffmpeg_exe,
            hls_src,
            vcodec="libx264",
            extra_args=("-preset", "ultrafast", "-pix_fmt", "yuv420p"),
        )
        seg_pattern = str(self.tmp_dir / "seg_%03d.ts")
        m3u8_path = self.tmp_dir / "stream.m3u8"
        gen_hls = subprocess.run(
            [
                str(self.ffmpeg_exe),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(hls_src),
                "-c",
                "copy",
                "-f",
                "hls",
                "-hls_time",
                "1",
                "-hls_segment_filename",
                seg_pattern,
                str(m3u8_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(gen_hls.returncode, 0, gen_hls.stderr)
        self.assertTrue(m3u8_path.is_file())
        remuxed = remux_hls_to_mp4(m3u8_path, self.tmp_dir / "remuxed.mp4", ffmpeg_path=self.ffmpeg_exe)
        rinfo = probe_video_info(remuxed, ffmpeg_path=self.ffmpeg_exe)
        self.assertEqual(rinfo["width"], 160)

        # Real HEVC / yuv420p10le transcode -> H.264 / yuv420p / faststart
        real_hevc = self.tmp_dir / "real_hevc10.mp4"
        _synthesize_real_mp4(
            self.ffmpeg_exe,
            real_hevc,
            vcodec="libx265",
            extra_args=("-preset", "ultrafast", "-pix_fmt", "yuv420p10le"),
        )
        did_tx, _warns = ensure_webview_playable_mp4(real_hevc, ffmpeg_path=self.ffmpeg_exe)
        self.assertTrue(did_tx)
        after_tx = probe_video_info(real_hevc, ffmpeg_path=self.ffmpeg_exe)
        self.assertEqual(after_tx["video_codec"], "h264")
        self.assertEqual(after_tx["pix_fmt"], "yuv420p")

    def test_video_job_manager_concurrency_corrupt_reject_and_crash_recovery(self) -> None:
        if self.ffmpeg_exe is None:
            self.skipTest("Local ffmpeg executable not available")

        presets = load_presets(REPO_ROOT)
        data_dir = self.tmp_dir / "mgr_data"
        storage = StudioStorage(REPO_ROOT, presets, data_dir=data_dir)
        storage.update_settings(
            {
                "video_provider": "dashscope_wan",
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_api_key": "sk-mgr-test-1234",
                "video_model": "wan2.6-i2v-flash",
            }
        )
        mgr = VideoJobManager(presets, storage, repo_root=REPO_ROOT)
        try:
            # 1. TRUE Concurrency: Barrier(2) proves both workers run simultaneously!
            conc_barrier = threading.Barrier(2, timeout=3.0)
            in_flight_lock = threading.Lock()
            in_flight = {"cur": 0, "max": 0}
            orig_dl = __import__("app.video_backends", fromlist=["download_video_with_meta"]).download_video_with_meta

            def _barrier_dl(*args: Any, **kwargs: Any) -> dict[str, Any]:
                with in_flight_lock:
                    in_flight["cur"] += 1
                    in_flight["max"] = max(in_flight["max"], in_flight["cur"])
                try:
                    conc_barrier.wait()
                    return orig_dl(*args, **kwargs)
                finally:
                    with in_flight_lock:
                        in_flight["cur"] -= 1

            with patch("app.video_backends.download_video_with_meta", side_effect=_barrier_dl):
                j1 = mgr.submit_video_generation(
                    {"sourceWorkId": "w_seed_101", "mode": "i2v", "durationSec": 4, "resolution": "720P", "autoGif": False}
                )
                j2 = mgr.submit_video_generation(
                    {"sourceWorkId": "w_seed_101", "mode": "i2v", "durationSec": 4, "resolution": "720P", "autoGif": False}
                )
                deadline = time.time() + 15.0
                while time.time() < deadline:
                    s1 = mgr.get_job(j1["id"])
                    s2 = mgr.get_job(j2["id"])
                    if s1 and s2 and s1["status"] == "completed" and s2["status"] == "completed":
                        break
                    time.sleep(0.05)
                else:
                    self.fail("Concurrent video jobs did not complete in time")
            self.assertEqual(storage.list_cloud_video_jobs(), [])
            self.assertGreaterEqual(in_flight["max"], 2)

            # 2. Corrupt MP4 rejected (VID-C2)
            self.mock.serve_corrupt_mp4 = True
            j_bad = mgr.submit_video_generation(
                {"sourceWorkId": "w_seed_101", "mode": "i2v", "durationSec": 4, "resolution": "720P", "autoGif": False}
            )
            deadline = time.time() + 15.0
            while time.time() < deadline:
                sb = mgr.get_job(j_bad["id"])
                if sb and sb["status"] in ("completed", "failed", "cancelled"):
                    break
                time.sleep(0.05)
            sb = mgr.get_job(j_bad["id"])
            assert sb is not None
            self.assertEqual(sb["status"], "failed")
            self.assertIn("损坏", sb["error"] or "")
            self.mock.serve_corrupt_mp4 = False
        finally:
            mgr.shutdown(timeout=3.0)

        # 3. Crash/restart recovery (VID-C5)
        sess_id, run_id, _, _ = storage.begin_run_in_session(None, {"kind": "video", "charIds": ["naiwa"]}, keep_versions=True)
        storage.save_cloud_video_job(
            {
                "job_id": "vjob_recovered_01",
                "task_id": "ds-recover-task",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "mode": "i2v",
                "session_id": sess_id,
                "run_id": run_id,
                "source_work_id": "w_seed_101",
                "char_ids": ["naiwa"],
                "label": "恢复测试视频",
                "source_img_url": "",
                "duration_sec": 4,
                "resolution": "720P",
                "has_audio": False,
                "auto_gif": False,
                "submitted_at": time.time(),
            }
        )
        mgr2 = VideoJobManager(presets, storage, repo_root=REPO_ROOT)
        try:
            deadline = time.time() + 15.0
            while time.time() < deadline:
                sr = mgr2.get_job("vjob_recovered_01")
                if sr and sr["status"] in ("completed", "failed", "cancelled"):
                    break
                time.sleep(0.05)
            sr = mgr2.get_job("vjob_recovered_01")
            assert sr is not None
            self.assertEqual(sr["status"], "completed")
            self.assertEqual(storage.list_cloud_video_jobs(), [])
            self.assertEqual(len(sr["items"]), 1)
        finally:
            mgr2.shutdown(timeout=3.0)


if __name__ == "__main__":
    unittest.main()

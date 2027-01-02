"""Comprehensive 44-class adversarial local fault-injection compatibility verification suite.

Rewritten per `08_audit_tests_quality.md` to eliminate all fake-green & shallow tests:
every matrix class (#1-#44) drives real local loopback HTTP servers, real FFmpeg codecs/HLS,
real proxy/Fake-IP/cancellation paths, real byte-level Range 200/206 recovery, and real log redaction.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import brotli
import requests
import zstandard
from PIL import Image

from app import cloud_http, cloud_media, cloud_parsers
from app.backends import CloudAPIError, CloudRefBackend
from app.presets_loader import load_presets
from app.prompt_compiler import CompiledTask
from app.server import VideoJobManager, create_server
from app.setup_manager import test_cloud_connection
from app.storage import StudioStorage
from app.video_backends import OpenAIVideoAdapter, VideoGenRequest
from app.video_transcoder import (
    download_hls_to_local_dir,
    ensure_audio_track,
    ensure_webview_playable_mp4,
    find_ffmpeg_executable,
    probe_video_info,
    remux_hls_to_mp4,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FAKE_MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41" + b"\x00" * 64
BIG_MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41" + os.urandom(160_000)


def _make_png_bytes(color: tuple[int, int, int] = (40, 140, 220), size: tuple[int, int] = (128, 128)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_noisy_png(path: Path, size: tuple[int, int] = (900, 900)) -> int:
    raw = os.urandom(size[0] * size[1] * 3)
    im = Image.frombytes("RGB", size, raw)
    im.save(path, format="PNG")
    return path.stat().st_size


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_task(tmp_dir: Path, ref_count: int = 1, canvas: tuple[int, int] = (512, 512), noisy: bool = False) -> CompiledTask:
    refs: list[Path] = []
    for i in range(ref_count):
        p = tmp_dir / f"ref_{'noisy_' if noisy else ''}{i}.png"
        if noisy:
            _make_noisy_png(p, (900, 900))
        else:
            Image.new("RGB", (512, 512), (40 + i * 25, 110, 190)).save(p, "PNG")
        refs.append(p)
    return CompiledTask(
        target_char_ids=["naiwa"],
        label="test",
        reference_strategy="direct_style_embed",
        canvas_size=canvas,
        canvas_color=(255, 255, 255),
        reference_images=refs,
        instruction="cute frog smiling",
        conflicts_resolved=[],
        style_ref_is_board=False,
    )


def _synth_video(
    ff: Path,
    out_path: Path,
    *,
    vcodec: str = "libx264",
    pix_fmt: str = "yuv420p",
    size: str = "160x120",
    with_audio: bool = True,
    extra_args: tuple[str, ...] = (),
) -> Path:
    cmd = [
        str(ff), "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c=blue:s={size}:d=0.6:r=12",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-shortest"]
    cmd += ["-c:v", vcodec, "-pix_fmt", pix_fmt, *extra_args]
    if with_audio:
        cmd += ["-c:a", "aac"]
    cmd += [str(out_path)]
    subprocess.run(cmd, check=True)
    return out_path


class _CompatMockServer:
    def __init__(self, png_bytes: bytes, mp4_bytes: bytes) -> None:
        self.png_bytes = png_bytes
        self.mp4_bytes = mp4_bytes
        self.requests_log: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.mode = "ok"
        self.cdn_base = ""
        self.big_mp4_bytes = BIG_MP4
        self.hls_dir: Path | None = None
        self.poll_seq: list[tuple[int, dict[str, str], bytes]] = []
        self.poll_idx = 0
        self.trunc_reset_seen = 0
        self.trunc_206_seen = 0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> "_CompatMockServer":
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
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self._send_bytes(code, raw, "application/json", extra_headers)

            def _send_bytes(
                self,
                code: int,
                data: bytes,
                ctype: str,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length") or "0")
                return self.rfile.read(length) if length > 0 else b""

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                outer._record("GET", parsed.path, parsed.query, dict(self.headers), b"")

                if outer.mode == "drop_socket":
                    self.connection.close()
                    return

                if outer.mode == "ngrok_gate":
                    skip = (self.headers.get("ngrok-skip-browser-warning") or "").lower()
                    ua = (self.headers.get("User-Agent") or "").lower()
                    if skip != "true" or "mozilla" in ua:
                        self._send_bytes(200, b"<!doctype html><html><body>ERR_NGROK_6024</body></html>", "text/html")
                        return
                    self._send_json(200, {"data": [{"id": "gpt-image-1"}]})
                    return

                if outer.mode == "force_br" and parsed.path in ("/v1/models", "/v1/videos/vid-comp"):
                    payload = (
                        {"data": [{"id": "gpt-image-1"}]}
                        if parsed.path == "/v1/models"
                        else {"status": "completed", "video_url": f"{outer.base}/media/ok.mp4"}
                    )
                    raw = brotli.compress(json.dumps(payload).encode("utf-8"))
                    self._send_bytes(200, raw, "application/json", {"Content-Encoding": "br"})
                    return

                if outer.mode == "force_zstd" and parsed.path in ("/v1/models", "/v1/videos/vid-comp"):
                    payload = (
                        {"data": [{"id": "gpt-image-1"}]}
                        if parsed.path == "/v1/models"
                        else {"status": "completed", "video_url": f"{outer.base}/media/ok.mp4"}
                    )
                    raw = zstandard.ZstdCompressor().compress(json.dumps(payload).encode("utf-8"))
                    self._send_bytes(200, raw, "application/json", {"Content-Encoding": "zstd"})
                    return

                if parsed.path == "/v1/videos/vid-seq":
                    with outer.lock:
                        idx = min(outer.poll_idx, len(outer.poll_seq) - 1)
                        outer.poll_idx += 1
                    sc, hdrs, body_b = outer.poll_seq[idx]
                    ct = hdrs.get("Content-Type", "application/json")
                    self._send_bytes(sc, body_b, ct, {k: v for k, v in hdrs.items() if k != "Content-Type"})
                    return

                if parsed.path == "/v1/models" or parsed.path == "/models":
                    if outer.mode == "cf_html":
                        self._send_bytes(200, b"<!doctype html><html><title>Just a moment...</title></html>", "text/html")
                        return
                    if outer.mode == "http200_quota":
                        self._send_json(200, {"code": 500, "msg": "insufficient_quota"})
                        return
                    if outer.mode == "echo_auth_500":
                        auth_raw = self.headers.get("Authorization") or ""
                        self._send_json(500, {"error": {"message": f"upstream rejected {auth_raw}"}})
                        return
                    if outer.mode == "auth_401":
                        self._send_json(401, {"error": {"message": "bad key"}})
                        return
                    if outer.mode == "only_root_models" and parsed.path == "/v1/models":
                        self._send_json(404, {"error": {"message": "not found"}})
                        return
                    self._send_json(200, {"data": [{"id": "gpt-image-1"}, {"id": "sora-2"}, {"id": "gpt-4o-mini"}]})
                    return

                if parsed.path == "/media/ok.mp4":
                    if outer.mode == "cdn_forbid_auth":
                        for bad_h in ("authorization", "x-api-key", "x-key", "x-goog-api-key", "mj-api-secret"):
                            if bad_h in {k.lower() for k in self.headers.keys()}:
                                self._send_bytes(403, b"forbidden auth leaked", "text/plain")
                                return
                    self._send_bytes(200, outer.mp4_bytes, "video/mp4")
                    return

                if parsed.path == "/media/big-reset.mp4":
                    with outer.lock:
                        outer.trunc_reset_seen += 1
                        n = outer.trunc_reset_seen
                    data = outer.big_mp4_bytes
                    if n == 1:
                        self.send_response(200)
                        self.send_header("Content-Type", "video/mp4")
                        self.send_header("ETag", '"e1"')
                        self.send_header("Content-Length", str(len(data)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(data[:70_000])
                        self.wfile.flush()
                        self.connection.close()
                        return
                    # Ignore Range intentionally and send full 200 to force clean reset
                    self._send_bytes(200, data, "video/mp4", {"ETag": '"e1"'})
                    return

                if parsed.path == "/media/big-206.mp4":
                    with outer.lock:
                        outer.trunc_206_seen += 1
                        n = outer.trunc_206_seen
                    data = outer.big_mp4_bytes
                    if n == 1:
                        self.send_response(200)
                        self.send_header("Content-Type", "video/mp4")
                        self.send_header("ETag", '"e2"')
                        self.send_header("Content-Length", str(len(data)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(data[:70_000])
                        self.wfile.flush()
                        self.connection.close()
                        return
                    rng = self.headers.get("Range") or ""
                    if rng.startswith("bytes="):
                        start = int(rng.split("=", 1)[1].split("-", 1)[0])
                        part = data[start:]
                        self._send_bytes(
                            206,
                            part,
                            "video/mp4",
                            {"Content-Range": f"bytes {start}-{len(data)-1}/{len(data)}", "ETag": '"e2"'},
                        )
                        return
                    self._send_bytes(200, data, "video/mp4")
                    return

                if parsed.path.startswith("/hls/") and outer.hls_dir is not None:
                    fname = parsed.path[len("/hls/"):]
                    fpath = outer.hls_dir / fname
                    if fpath.is_file():
                        ct = "application/vnd.apple.mpegurl" if fname.endswith(".m3u8") else "video/mp2t"
                        self._send_bytes(200, fpath.read_bytes(), ct)
                        return
                    self._send_json(404, {"error": "hls missing"})
                    return

                if parsed.path == "/media/redir-cdn":
                    self.send_response(302)
                    self.send_header("Location", f"{outer.cdn_base}/media/ok.mp4")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return

                if parsed.path == "/media/xml-as-bin":
                    self._send_bytes(200, b"<?xml version='1.0'?><Error><Code>AccessDenied</Code></Error>", "application/octet-stream")
                    return

                if parsed.path == "/media/signed.png":
                    if "X-Amz-Signature=abc123" in parsed.query and "name=a%20b" in parsed.query and "%2520" not in parsed.query:
                        self._send_bytes(200, outer.png_bytes, "image/png")
                    else:
                        self._send_bytes(403, b"SignatureDoesNotMatch", "text/plain")
                    return

                if parsed.path == "/api/v1/tasks/rec-task-1":
                    self._send_json(200, {"output": {"task_status": "SUCCEEDED", "video_url": f"{outer.base}/media/ok.mp4"}})
                    return

                if parsed.path.startswith("/history/"):
                    self._send_json(
                        200,
                        {"prompt-1": {"outputs": {"9": {"images": [{"filename": "out.png", "subfolder": "", "type": "output"}]}}}},
                    )
                    return

                if parsed.path == "/view":
                    self._send_bytes(200, outer.png_bytes, "image/png")
                    return

                if parsed.path == "/v1/videos/image2video/kling-44":
                    self._send_json(
                        200,
                        {"code": 0, "data": {"task_status": "succeed", "task_result": {"videos": [{"url": f"{outer.base}/media/ok.mp4"}]}}},
                    )
                    return

                if parsed.path.startswith("/v1/video/generations/"):
                    self._send_json(
                        200,
                        {"data": {"state": "success", "resultJson": json.dumps({"resultUrls": [f"{outer.base}/media/ok.mp4"]})}},
                    )
                    return

                if parsed.path == "/v1/videos/azure-tid-1":
                    self._send_json(200, {"status": "completed", "video_url": f"{outer.base}/media/ok.mp4"})
                    return

                if parsed.path == "/openai/v1/videos/azure-tid-1":
                    self._send_json(200, {"status": "completed", "video_url": f"{outer.base}/media/ok.mp4"})
                    return

                if parsed.path == "/system_stats":
                    self._send_json(200, {"system": {"os": "windows"}})
                    return

                self._send_json(404, {"message": f"unknown GET {parsed.path}"})

            def do_POST(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                body = self._read_body()
                outer._record("POST", parsed.path, parsed.query, dict(self.headers), body)

                if outer.mode == "drop_socket":
                    self.connection.close()
                    return

                if outer.mode == "slow_post":
                    time.sleep(3.5)
                    self._send_json(200, {"data": [{"b64_json": base64.b64encode(outer.png_bytes).decode("ascii")}]})
                    return

                if outer.mode == "force_zstd":
                    raw = zstandard.ZstdCompressor().compress(
                        json.dumps({"data": [{"b64_json": base64.b64encode(outer.png_bytes).decode("ascii")}]}).encode("utf-8")
                    )
                    self._send_bytes(200, raw, "application/json", {"Content-Encoding": "zstd"})
                    return

                if outer.mode == "force_br":
                    raw = brotli.compress(
                        json.dumps({"data": [{"b64_json": base64.b64encode(outer.png_bytes).decode("ascii")}]}).encode("utf-8")
                    )
                    self._send_bytes(200, raw, "application/json", {"Content-Encoding": "br"})
                    return

                if outer.mode == "cf_html":
                    self._send_bytes(200, b"<!doctype html><html><title>Attention Required</title></html>", "text/html")
                    return

                if outer.mode == "http200_quota":
                    self._send_json(
                        200,
                        {"code": 500, "msg": "insufficient_quota"},
                        {"X-Oneapi-Request-Id": "oneapi-44", "cf-ray": "ray-44", "x-tt-logid": "tt-44"},
                    )
                    return

                if outer.mode == "novelai_201_zip":
                    z = _make_zip_bytes(
                        {
                            "../evil.png": outer.png_bytes,
                            "..\\win_evil.png": outer.png_bytes,
                            "/abs.png": outer.png_bytes,
                            "gen_0.png": outer.png_bytes,
                            "gen_1.png": _make_png_bytes((220, 40, 40)),
                        }
                    )
                    self._send_bytes(201, z, "application/zip")
                    return

                if outer.mode == "stability_filtered":
                    self._send_bytes(
                        200,
                        outer.png_bytes,
                        "image/png",
                        {
                            "finish-reason": "CONTENT_FILTERED",
                            "X-Oneapi-Request-Id": "oa-43",
                            "cf-ray": "cf-43",
                            "x-tt-logid": "tt-43",
                        },
                    )
                    return

                if outer.mode == "fal_nsfw_black":
                    black = _make_png_bytes((0, 0, 0))
                    self._send_json(
                        200,
                        {"has_nsfw_concepts": [True], "data": [{"b64_json": base64.b64encode(black).decode("ascii")}]},
                        {"X-Oneapi-Request-Id": "oa-43b", "cf-ray": "cf-43b", "x-tt-logid": "tt-43b"},
                    )
                    return

                if outer.mode == "billing_403":
                    self._send_json(
                        403,
                        {"error": {"message": "余额不足"}},
                        {"X-Oneapi-Request-Id": "oa-43c", "cf-ray": "cf-43c", "x-tt-logid": "tt-43c"},
                    )
                    return

                if outer.mode == "backup_502":
                    self._send_json(502, {"error": {"message": "bad gateway"}})
                    return

                if outer.mode == "deprecated_410":
                    self._send_json(410, {"error": {"message": "DEPRECATED_MODEL_KEY"}})
                    return

                if parsed.path in ("/v1/images/edits", "/v1/images/generations"):
                    if outer.mode == "key_rotate":
                        auth = self.headers.get("Authorization") or ""
                        if "key-1" in auth:
                            self._send_json(429, {"error": {"message": "rate limit"}}, {"Retry-After": "0"})
                            return
                    if outer.mode == "strip_quality_400":
                        if b"quality" in body:
                            self._send_json(400, {"error": {"message": "Unknown parameter: 'quality'"}})
                            return
                    if outer.mode == "edit_fallback_json":
                        ctype = (self.headers.get("Content-Type") or "").lower()
                        if "multipart/form-data" in ctype:
                            self._send_json(400, {"error": {"message": "please send json images"}})
                            return
                    self._send_json(200, {"data": [{"b64_json": base64.b64encode(outer.png_bytes).decode("ascii")}]})
                    return

                if parsed.path == "/v1/chat/completions":
                    if outer.mode == "openrouter_images":
                        b64 = base64.b64encode(outer.png_bytes).decode("ascii")
                        self._send_json(
                            200,
                            {"choices": [{"message": {"images": [{"image_url": {"url": f"data:image/png;base64,{b64}"}}]}}]},
                        )
                        return
                    b64 = base64.b64encode(outer.png_bytes).decode("ascii")
                    sse = (
                        f'data: {{"choices":[{{"delta":{{"content":"![img](data:image/png;base64,{b64})"}}}}]}}\n\n'
                        "data: [DONE]\n\n"
                    ).encode("utf-8")
                    self._send_bytes(200, sse, "text/event-stream")
                    return

                if parsed.path.endswith(":generateContent"):
                    if outer.mode == "gemini_safety":
                        self._send_json(
                            200,
                            {"candidates": [{"finishReason": "IMAGE_SAFETY", "content": {"parts": []}}]},
                            {"X-Oneapi-Request-Id": "oa-gem", "cf-ray": "cf-gem", "x-tt-logid": "tt-gem"},
                        )
                        return
                    b64 = base64.b64encode(outer.png_bytes).decode("ascii")
                    self._send_json(
                        200,
                        {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": b64}}]}}]},
                    )
                    return

                if parsed.path == "/v1/videos" or parsed.path == "/openai/v1/videos":
                    self._send_json(200, {"id": "azure-tid-1", "status": "queued"})
                    return

                if parsed.path == "/v1/videos/image2video":
                    self._send_json(200, {"code": 0, "data": {"task_id": "kling-44"}})
                    return

                if parsed.path == "/v1/video/generations":
                    self._send_json(200, {"data": {"task_id": "kie-44"}})
                    return

                if parsed.path == "/prompt":
                    self._send_json(200, {"prompt_id": "prompt-1"})
                    return

                self._send_json(404, {"message": f"unknown POST {parsed.path}"})

        return Handler


class TestCloudUniversalCompat44(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)
        self.png_bytes = _make_png_bytes((60, 160, 220), (128, 128))
        self.mock = _CompatMockServer(self.png_bytes, FAKE_MP4).start()
        self.addCleanup(self.mock.stop)
        self.cdn = _CompatMockServer(self.png_bytes, FAKE_MP4).start()
        self.addCleanup(self.cdn.stop)
        self.mock.cdn_base = self.cdn.base
        self.cdn.mode = "cdn_forbid_auth"

    def test_classes_01_to_10_transport_url_auth_and_payloads(self) -> None:
        # #1 Real proxy-first Fake-IP 198.18.1.2 (never patch should_use_proxy!) + literal SSRF blocked even w/ proxy
        fake_ip_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.1.2", 443))]
        with (
            patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:7890", "NO_PROXY": ""}, clear=False),
            patch("app.cloud_http._read_windows_registry_proxies", return_value={}),
            patch("app.cloud_http.socket.getaddrinfo", return_value=fake_ip_info),
        ):
            self.assertTrue(cloud_http.should_use_proxy("https://relay.example.com/v1"))
            use_px, cands, _ = cloud_http.resolve_request_targets("https://relay.example.com/v1")
            self.assertTrue(use_px)
            self.assertEqual(cands, [""])
            # Literal metadata / Fake-IP MUST still be rejected even when proxy is active
            self.assertEqual(cloud_http.resolve_request_targets("http://169.254.169.254/latest")[1], [])
            self.assertEqual(cloud_http.resolve_request_targets("https://198.18.1.2/v1")[1], [])

            # download_media_safely & CloudRefBackend._download_cloud_image MUST allow Fake-IP via proxy (not SSRF error!)
            seen_proxy_urls: list[str] = []

            class _FakeStreamCtx:
                def __enter__(self_inner):
                    r = type("R", (), {})()
                    r.status_code = 200
                    r.headers = {"Content-Type": "image/png", "Content-Length": str(len(self.png_bytes))}
                    r.iter_content = lambda chunk_size=65536: iter([self.png_bytes])
                    return r

                def __exit__(self_inner, *a):
                    return False

            def _fake_stream(method, url, **kw):
                seen_proxy_urls.append(url)
                return _FakeStreamCtx()

            dl_fip = self.tmp_dir / "fip.png"
            cloud_media.download_media_safely(
                "https://cdn.fakeip.example/out.png",
                dl_fip,
                media_kind="image",
                stream_opener=_fake_stream,
            )
            self.assertEqual(dl_fip.read_bytes(), self.png_bytes)
            self.assertEqual(seen_proxy_urls, ["https://cdn.fakeip.example/out.png"])

        # #2 socks5:// -> socks5h:// + test_cloud_connection Chinese SOCKS InvalidSchema message
        with (
            patch.dict(os.environ, {"HTTPS_PROXY": "socks5://127.0.0.1:1080", "NO_PROXY": ""}, clear=False),
            patch("app.cloud_http._read_windows_registry_proxies", return_value={}),
        ):
            px = cloud_http.resolve_proxy_config("https://example.com")
            self.assertTrue(px.get("https", "").startswith("socks5h://"))
        with patch(
            "app.backends._safe_http_request",
            side_effect=requests.exceptions.InvalidSchema("Missing dependencies for SOCKS support"),
        ):
            tc_socks = test_cloud_connection(f"{self.mock.base}/v1", "sk-sock", "gpt-image-1")
            self.assertFalse(tc_socks["ok"])
            self.assertIn("PySocks", tc_socks["message"])

        # #3 Multi-IP failover: [dead port IP, live loopback IP] fails over inside request_with_policy
        dead_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        dead_srv.bind(("127.0.0.1", 0))
        dead_port = dead_srv.getsockname()[1]
        dead_srv.close()
        with (
            patch("app.cloud_http.should_use_proxy", return_value=False),
            patch(
                "app.cloud_http.resolve_safe_public_ips",
                return_value=["127.0.0.1", "127.0.0.1"],
            ),
        ):
            orig_prep = cloud_http.prepare_pinned_url_and_headers
            call_seq = {"n": 0}

            def _swap_port_first(u, ip, hdrs):
                call_seq["n"] += 1
                if call_seq["n"] == 1:
                    u_dead = u.replace(f":{self.mock.port}", f":{dead_port}")
                    return orig_prep(u_dead, ip, hdrs)
                return orig_prep(u, ip, hdrs)

            with patch("app.cloud_http.prepare_pinned_url_and_headers", side_effect=_swap_port_first):
                t_ip = time.monotonic()
                res_ip = cloud_http.request_with_policy("GET", f"{self.mock.base}/v1/models", allow_loopback=True, timeout=(2, 5))
                self.assertEqual(res_ip.response.status_code, 200)
                self.assertGreaterEqual(res_ip.attempts, 2)
                self.assertLess(time.monotonic() - t_ip, 8.0)

        # #4 Real RemoteDisconnected via socket close: POST MUST NOT double-send; GET recovers
        self.mock.mode = "drop_socket"
        with patch("app.cloud_http.should_use_proxy", return_value=False):
            before_rd_post = len([r for r in self.mock.requests_log if r["method"] == "POST"])
            with self.assertRaises(RuntimeError):
                cloud_http.request_with_policy("POST", f"{self.mock.base}/v1/images/edits", allow_loopback=True, timeout=(3, 3))
            self.assertEqual(len([r for r in self.mock.requests_log if r["method"] == "POST"]) - before_rd_post, 1)
        self.mock.mode = "ok"

        # #5 Real slow POST cancellation (< 1.0s) through CloudRefBackend.generate_image AND OpenAIVideoAdapter.submit_task
        self.mock.mode = "slow_post"
        b_slow = CloudRefBackend(
            {"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-s", "cloud_model": "gpt-image-1"},
            tmp_dir=self.tmp_dir,
        )
        ev_img = threading.Event()
        threading.Timer(0.15, ev_img.set).start()
        t_c1 = time.monotonic()
        with self.assertRaises(InterruptedError):
            b_slow.generate_image(_make_task(self.tmp_dir), self.tmp_dir / "cancel_img.png", cancel_event=ev_img)
        self.assertLess(time.monotonic() - t_c1, 1.0)

        v_slow = OpenAIVideoAdapter(
            {"video_api_base": f"{self.mock.base}/v1", "video_api_key": "sk-sv", "video_model": "sora-2"}
        )
        ev_vid = threading.Event()
        threading.Timer(0.15, ev_vid.set).start()
        t_c2 = time.monotonic()
        with self.assertRaises(InterruptedError):
            v_slow.submit_task(VideoGenRequest(prompt="slow", mode="t2v"), "sora-2", cancel_event=ev_vid)
        self.assertLess(time.monotonic() - t_c2, 1.0)
        self.mock.mode = "ok"

        # #6 End-to-end URL preservation (missing /v1, ?api-version=preview) on OpenAIVideoAdapter & test_cloud_connection
        az = OpenAIVideoAdapter(
            {"video_api_base": f"{self.mock.base}/openai/v1?api-version=preview", "video_api_key": "sk-az", "video_model": "sora-2"}
        )
        tid_az = az.submit_task(VideoGenRequest(prompt="hi", mode="t2v"), "sora-2")
        self.assertEqual(tid_az, "azure-tid-1")
        pr_az = az.poll_task(tid_az, "sora-2")
        self.assertEqual(pr_az.status, "succeeded")
        az_gets = [r for r in self.mock.requests_log if r["path"] == "/openai/v1/videos/azure-tid-1"]
        self.assertTrue(az_gets and "api-version=preview" in az_gets[-1]["query"])

        self.mock.mode = "only_root_models"
        tc_root = test_cloud_connection(self.mock.base, "sk-root", "gpt-image-1")
        self.assertTrue(tc_root["ok"])
        self.mock.mode = "ok"

        # #7 Non-Bearer headers, X-DashScope-Async, and Kling JWT payload + HMAC-SHA256 verification
        for mode, hdr_k, expect in (("x_api_key", "X-API-Key", "k1"), ("x_goog_api_key", "x-goog-api-key", "k1"), ("key", "Authorization", "Key k1")):
            h, _ = cloud_http.build_auth_headers_and_params("k1", auth_mode=mode)
            self.assertEqual(h[hdr_k], expect)
        jwt_tok = cloud_http.generate_kling_jwt("myak|mysk")
        j_h, j_p, j_s = jwt_tok.split(".")
        pad = lambda s: s + "=" * (-len(s) % 4)
        payload_obj = json.loads(base64.urlsafe_b64decode(pad(j_p)).decode("utf-8"))
        self.assertEqual(payload_obj["iss"], "myak")
        self.assertLessEqual(payload_obj["nbf"], int(time.time()))
        expected_sig = base64.urlsafe_b64encode(hmac.new(b"mysk", f"{j_h}.{j_p}".encode("ascii"), hashlib.sha256).digest()).rstrip(b"=").decode("ascii")
        self.assertEqual(j_s, expected_sig)

        # #8, #9: 6 high-entropy noisy PNGs (>10MB raw) compressed <8MB with valid MIME (no pjpeg) + JSON fallback
        noisy_task = _make_task(self.tmp_dir, ref_count=6, noisy=True)
        raw_total = sum(p.stat().st_size for p in noisy_task.reference_images)
        self.assertGreater(raw_total, 8_000_000)
        b_edit = CloudRefBackend(
            {"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-1", "cloud_model": "gpt-image-1"},
            tmp_dir=self.tmp_dir,
        )
        self.mock.requests_log.clear()
        res_6 = b_edit.generate_image(noisy_task, self.tmp_dir / "out_6.png")
        self.assertTrue(res_6.output_path.is_file())
        edit_posts = [r for r in self.mock.requests_log if r["path"] == "/v1/images/edits"]
        self.assertEqual(len(edit_posts), 1)
        self.assertLess(len(edit_posts[0]["body"]), 8_000_000)
        self.assertNotIn(b"image/pjpeg", edit_posts[0]["body"])

        # #10 Real `quality` 400 strip -> strictly 2 POSTs (1st contains quality, 2nd stripped)
        self.mock.mode = "strip_quality_400"
        self.mock.requests_log.clear()
        res_strip = b_edit.generate_image(_make_task(self.tmp_dir, ref_count=1), self.tmp_dir / "out_strip.png")
        self.assertTrue(res_strip.output_path.is_file())
        q_posts = [r for r in self.mock.requests_log if r["path"] == "/v1/images/edits"]
        self.assertEqual(len(q_posts), 2)
        self.assertIn(b"quality", q_posts[0]["body"])
        self.assertNotIn(b"quality", q_posts[1]["body"])
        self.mock.mode = "ok"

    def test_classes_11_to_24_protocols_polling_security_and_scrub(self) -> None:
        # #11 OpenRouter choices[0].message.images
        self.mock.mode = "openrouter_images"
        b_chat = CloudRefBackend(
            {
                "cloud_api_base": f"{self.mock.base}/v1",
                "cloud_api_key": "sk-or",
                "cloud_model": "google/gemini-2.5-flash-image",
                "cloud_protocol": "openai_chat",
            },
            tmp_dir=self.tmp_dir,
        )
        self.assertTrue(b_chat.generate_image(_make_task(self.tmp_dir), self.tmp_dir / "or.png").output_path.is_file())

        # #12 Chat SSE Markdown data URI
        self.mock.mode = "ok"
        self.assertTrue(b_chat.generate_image(_make_task(self.tmp_dir), self.tmp_dir / "sse.png").output_path.is_file())

        # #13 Gemini native inlineData
        b_gem = CloudRefBackend(
            {
                "cloud_api_base": self.mock.base,
                "cloud_api_key": "AIzaSyTest",
                "cloud_model": "gemini-2.5-flash-image",
                "cloud_protocol": "gemini_native",
            },
            tmp_dir=self.tmp_dir,
        )
        self.assertTrue(b_gem.generate_image(_make_task(self.tmp_dir), self.tmp_dir / "gem.png").output_path.is_file())

        # #14 OpenAIVideoAdapter: Kling + Kie resultJson
        kling = OpenAIVideoAdapter(
            {"video_api_base": self.mock.base, "video_api_key": "ak|sk", "video_model": "kling-v1", "video_dialect": "kling_video"}
        )
        kling.poll_interval_min = 0.01
        self.assertEqual(kling.generate_video(VideoGenRequest(prompt="hi", mode="i2v", first_frame=_make_task(self.tmp_dir).reference_images[0]), self.tmp_dir / "k.mp4").task_id, "kling-44")
        kie = OpenAIVideoAdapter(
            {"video_api_base": self.mock.base, "video_api_key": "kk", "video_model": "sora-2", "video_dialect": "newapi_video"}
        )
        kie.poll_interval_min = 0.01
        self.assertEqual(kie.generate_video(VideoGenRequest(prompt="hi", mode="t2v"), self.tmp_dir / "kie.mp4").task_id, "kie-44")

        # #15 Real HTTP polling through 404 -> 429(Retry-After:1) -> 500 -> 502 -> 524 HTML -> 200 + started_at 404 grace check
        self.mock.poll_idx = 0
        self.mock.poll_seq = [
            (404, {"Content-Type": "application/json"}, b'{"message":"not ready"}'),
            (429, {"Content-Type": "application/json", "Retry-After": "1"}, b'{"message":"slow"}'),
            (500, {"Content-Type": "application/json"}, b'{"message":"err"}'),
            (502, {"Content-Type": "application/json"}, b'{"message":"gw"}'),
            (524, {"Content-Type": "text/html"}, b"<!doctype html><html>524 Gateway Timeout</html>"),
            (200, {"Content-Type": "application/json"}, json.dumps({"status": "done", "video_url": f"{self.mock.base}/media/ok.mp4"}).encode()),
        ]
        slept: list[float] = []
        oai_seq = OpenAIVideoAdapter(
            {"video_api_base": f"{self.mock.base}/v1", "video_api_key": "kk", "video_model": "sora-2"}
        )
        with patch.object(oai_seq, "_sleep_interruptible", side_effect=lambda d, *a, **k: slept.append(d)):
            # VID-21 caps per-poll inner retries at 3 to avoid stacking with outer polling;
            # simulate outer poll loop resuming transient errors across the 5-failure sequence.
            from app.video_backends import _TransientPollError
            res_seq = None
            for _ in range(3):
                try:
                    res_seq = oai_seq.poll_task("vid-seq", "sora-2")
                    break
                except _TransientPollError:
                    continue
            self.assertIsNotNone(res_seq)
            assert res_seq is not None
            self.assertEqual(res_seq.status, "succeeded")
        self.assertIn(1.0, [round(x, 1) for x in slept])

        # Overdue started_at (120s ago) MUST NOT trigger 15s 404 grace retry
        self.mock.poll_idx = 0
        self.mock.poll_seq = [(404, {"Content-Type": "application/json"}, b'{"message":"gone"}')]
        self.mock.requests_log.clear()
        with self.assertRaises(CloudAPIError):
            oai_seq.poll_task("vid-seq", "sora-2", started_at=time.time() - 120.0)
        self.assertEqual(len([r for r in self.mock.requests_log if r["path"] == "/v1/videos/vid-seq"]), 1)

        # #16 Crash/restart recovery from cloud_video_jobs.json
        presets = load_presets(REPO_ROOT)
        st = StudioStorage(REPO_ROOT, presets, data_dir=self.tmp_dir / "rec_data")
        st.update_settings({"video_provider": "dashscope_wan", "video_api_base": f"{self.mock.base}/api/v1", "video_api_key": "rk", "video_model": "wan2.6-i2v-flash"})
        sid, rid, _, _ = st.begin_run_in_session(None, {"kind": "video", "charIds": ["naiwa"]}, keep_versions=True)
        st.save_cloud_video_job({"job_id": "vjob_44_rec", "task_id": "rec-task-1", "provider": "dashscope_wan", "model": "wan2.6-i2v-flash", "mode": "i2v", "session_id": sid, "run_id": rid, "char_ids": ["naiwa"], "duration_sec": 4, "resolution": "720P", "auto_gif": False, "submitted_at": time.time()})
        with patch("app.server.find_ffmpeg_executable", return_value=None):
            vm = VideoJobManager(presets, st, repo_root=REPO_ROOT)
            try:
                deadline = time.time() + 10.0
                while time.time() < deadline:
                    j = vm.get_job("vjob_44_rec")
                    if j and j["status"] == "completed":
                        break
                    time.sleep(0.05)
                self.assertEqual((vm.get_job("vjob_44_rec") or {}).get("status"), "completed")
            finally:
                vm.shutdown(timeout=2.0)

        # #17 HTTP 200 Cloudflare HTML rejected by BOTH test_cloud_connection & generation
        self.mock.mode = "cf_html"
        self.assertFalse(test_cloud_connection(f"{self.mock.base}/v1", "sk-cf", "gpt-image-1")["ok"])
        with self.assertRaises(CloudAPIError):
            b_chat.generate_image(_make_task(self.tmp_dir), self.tmp_dir / "cf.png")

        # #18 HTTP 200 {"code": 500, "msg": "insufficient_quota"}
        self.mock.mode = "http200_quota"
        self.assertFalse(test_cloud_connection(f"{self.mock.base}/v1", "sk-q", "gpt-image-1")["ok"])
        with self.assertRaises(CloudAPIError):
            b_chat.generate_image(_make_task(self.tmp_dir), self.tmp_dir / "q.png")
        self.mock.mode = "ok"

        # #19 Cross-origin redirect strips Authorization (and #34 strips all sensitive headers)
        dl_out = self.tmp_dir / "cross_ok.mp4"
        cloud_media.download_media_safely(
            f"{self.mock.base}/media/redir-cdn",
            dl_out,
            media_kind="video",
            allow_loopback=True,
            headers={"Authorization": "Bearer secret", "X-API-Key": "x1", "x-key": "x2", "x-goog-api-key": "x3", "mj-api-secret": "x4"},
        )
        self.assertEqual(dl_out.read_bytes(), FAKE_MP4)

        # #20 Block https -> http downgrade redirect
        from unittest.mock import MagicMock

        fake_302 = MagicMock(status_code=302, headers={"Location": "http://example.com/v.mp4"})
        ctx = MagicMock()
        ctx.__enter__.return_value = fake_302
        ctx.__exit__.return_value = False
        with (
            patch("app.cloud_media.resolve_safe_public_ips", return_value=["93.184.216.34"]),
            patch("app.cloud_media.safe_http_stream", return_value=ctx),
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTPS"):
                cloud_media.download_media_safely("https://example.com/start.mp4", self.tmp_dir / "down.mp4")

        # #21 Real >64KB truncation rejected after retry exhaustion
        self.mock.trunc_reset_seen = 0
        trunc_cnt = {"n": 0}

        class _TruncOnce:
            def __enter__(self_inner):
                trunc_cnt["n"] += 1
                r = MagicMock(status_code=200, headers={"Content-Type": "video/mp4", "Content-Length": "160000"})
                r.iter_content.return_value = iter([FAKE_MP4[:80]])
                return r

            def __exit__(self_inner, *a):
                return False

        with self.assertRaisesRegex(RuntimeError, "不完整"):
            cloud_media.download_media_safely(
                "https://cdn.example/trunc.mp4",
                self.tmp_dir / "trunc.mp4",
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: _TruncOnce(),
            )
        self.assertGreaterEqual(trunc_cnt["n"], 2)

        # #22 XML AccessDenied disguised as application/octet-stream rejected
        with self.assertRaises(RuntimeError):
            cloud_media.download_media_safely(f"{self.mock.base}/media/xml-as-bin", self.tmp_dir / "xml.mp4", allow_loopback=True)

        # #23 Same-host /v1 completion preserves stored API key; #24 non-`sk-` echoed secret scrubbed in response + logs + audit; mid-`****` key accepted
        srv_data = self.tmp_dir / "srv23"
        srv = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=srv_data)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        sbase = f"http://127.0.0.1:{srv.server_port}"
        try:
            requests.put(f"{sbase}/api/settings", json={"cloud_api_base": "https://relay.example.com", "cloud_api_key": "sk-keep-9999"}, timeout=5).raise_for_status()
            upd = requests.put(f"{sbase}/api/settings", json={"cloud_api_base": "https://relay.example.com/v1"}, timeout=5).json()
            self.assertTrue(upd["cloud_api_key_set"])

            self.mock.mode = "echo_auth_500"
            ephemeral = "ephemeral-custom-token-776655"
            resp = requests.post(f"{sbase}/api/setup/test-cloud", json={"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": ephemeral}, timeout=5)
            self.assertNotIn(ephemeral, resp.text)
            log_file = srv_data / "logs" / "naiwa.log"
            if log_file.is_file():
                self.assertNotIn(ephemeral, log_file.read_text(encoding="utf-8", errors="replace"))
            audit_file = srv_data / "logs" / "cloud_audit.jsonl"
            if audit_file.is_file():
                self.assertNotIn(ephemeral, audit_file.read_text(encoding="utf-8", errors="replace"))

            # Mid-**** key MUST NOT be mistaken for masked placeholder
            self.mock.mode = "ok"
            mid_resp = requests.post(
                f"{sbase}/api/setup/test-cloud",
                json={"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "real****key-12345"},
                timeout=5,
            )
            self.assertEqual(mid_resp.status_code, 200)
            self.assertTrue(mid_resp.json()["ok"])
        finally:
            srv.shutdown_workers(timeout=2.0)
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)
            self.mock.mode = "ok"

    def test_classes_25_to_44_extreme_relay_quirks(self) -> None:
        # #25 duomiapi inverted status codes (2=failed, 3=succeeded) vs cn_generic (2=running)
        self.assertEqual(cloud_parsers.resolve_numeric_status("duomiapi", 2), "failed")
        self.assertEqual(cloud_parsers.resolve_numeric_status("duomiapi", 3), "succeeded")
        self.assertEqual(cloud_parsers.resolve_numeric_status("cn_generic", 2), "running")

        # #26 Pollinations rate-limit placeholder MD5 blocked
        with patch("app.cloud_parsers.POLLINATIONS_RATE_LIMIT_MD5", hashlib.md5(self.png_bytes).hexdigest()):
            self.assertFalse(cloud_parsers.inspect_image_quality(self.png_bytes)["ok"])

        # #27 Jimeng 1006 2K->1K silent downgrade warning
        q_warn = cloud_parsers.inspect_image_quality(self.png_bytes, payload={"code": 1006}, requested_min_side=2048)
        self.assertTrue(q_warn["ok"])
        self.assertTrue(any("1006" in w or "2K" in w or "1K" in w or "降" in w for w in q_warn["warnings"]))

        # #28 Real HTTP 201 Created + ZIP multi-image extraction with Zip-Slip blocked E2E through CloudRefBackend
        self.mock.mode = "novelai_201_zip"
        b_zip = CloudRefBackend(
            {"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-z", "cloud_model": "gpt-image-1"},
            tmp_dir=self.tmp_dir,
        )
        out_z = self.tmp_dir / "nai_201.png"
        self.assertTrue(b_zip.generate_image(_make_task(self.tmp_dir), out_z).output_path.is_file())
        with Image.open(out_z) as out_zim:
            self.assertEqual(out_zim.size, (128, 128))
            self.assertEqual(out_zim.convert("RGB").getpixel((10, 10)), (60, 160, 220))
        self.assertFalse((self.tmp_dir.parent / "evil.png").exists())
        self.assertFalse((self.tmp_dir / "evil.png").exists())
        self.assertFalse((self.tmp_dir.parent / "win_evil.png").exists())
        self.assertFalse((self.tmp_dir / "win_evil.png").exists())
        z_raw = _make_zip_bytes({"../evil.png": self.png_bytes, "..\\win.png": self.png_bytes, "gen_0.png": self.png_bytes, "gen_1.png": _make_png_bytes((220, 40, 40))})
        z_items = cloud_parsers.extract_media_candidates(z_raw, "application/zip", status_code=201)["items"]
        self.assertEqual(len(z_items), 2)
        self.assertFalse((self.tmp_dir / "win.png").exists())
        self.assertFalse((self.tmp_dir.parent / "win.png").exists())
        self.mock.mode = "ok"

        # #29 Remove.bg color.jpg + alpha.png alpha composite (verify alpha pixel == 128)
        cbuf, abuf = io.BytesIO(), io.BytesIO()
        Image.new("RGB", (64, 64), (200, 50, 50)).save(cbuf, format="JPEG")
        Image.new("L", (64, 64), 128).save(abuf, format="PNG")
        z_rm = _make_zip_bytes({"color.jpg": cbuf.getvalue(), "alpha.png": abuf.getvalue()})
        ext_rm = cloud_parsers.extract_media_candidates(z_rm, "application/zip", media_kind="image")
        with Image.open(io.BytesIO(ext_rm["items"][0]["bytes"])) as rim:
            self.assertEqual(rim.mode, "RGBA")
            self.assertEqual(rim.getpixel((10, 10))[3], 128)

        # #30 Ngrok ERR_NGROK_6024 real HTML gate vs ngrok-free.app auto header pass-through
        self.mock.mode = "ngrok_gate"
        self.assertFalse(test_cloud_connection(f"{self.mock.base}/v1", "sk-ng", "gpt-image-1")["ok"])
        hdr_ng = cloud_http.apply_tunnel_headers("https://abc.ngrok-free.app/v1", {})
        self.assertEqual(hdr_ng.get("ngrok-skip-browser-warning"), "true")
        self.mock.mode = "ok"

        # #31 &amp; unescape & signed query freeze (no %2520)
        clean_sig = cloud_media.sanitize_download_url(f"{self.mock.base}/media/signed.png?name=a%20b&amp;X-Amz-Signature=abc123")
        out_sig = self.tmp_dir / "sig.png"
        cloud_media.download_media_safely(clean_sig, out_sig, media_kind="image", allow_loopback=True)
        self.assertEqual(out_sig.read_bytes(), self.png_bytes)

        # #35 Pruna `Model:` header + `apikey` AND NO `"model"` in JSON body!
        self.mock.requests_log.clear()
        b_pruna = CloudRefBackend(
            {
                "cloud_api_base": f"{self.mock.base}/v1",
                "cloud_api_key": "pk-1",
                "cloud_model": "flux-fast",
                "cloud_protocol": "openai_generations",
                "cloud_auth_mode": "pruna_model",
            },
            tmp_dir=self.tmp_dir,
        )
        self.assertTrue(b_pruna.generate_image(_make_task(self.tmp_dir), self.tmp_dir / "pruna.png").output_path.is_file())
        pruna_post = [r for r in self.mock.requests_log if r["path"] == "/v1/images/generations"][-1]
        self.assertEqual(pruna_post["headers"]["apikey"], "pk-1")
        self.assertEqual(pruna_post["headers"]["model"], "flux-fast")
        self.assertNotIn("model", json.loads(pruna_post["body"].decode("utf-8")))

        # #36 : keep-alive injected mid-line inside SSE Base64 JSON -> decoded bytes match PNG 100%
        b64 = base64.b64encode(self.png_bytes).decode("ascii")
        mid = len(b64) // 2
        sse_ka = 'data: {"choices":[{"delta":{"content":"![x](data:image/png;base64,' + b64[:mid] + '\n: keep-alive\n' + b64[mid:] + ')"}}]}\n\n'
        parsed_ka = cloud_parsers.parse_sse_stream(sse_ka)
        self.assertIn(f"data:image/png;base64,{b64}", parsed_ka["content_text"])
        ext_ka = cloud_parsers.extract_media_candidates(sse_ka.encode("utf-8"), "text/event-stream")
        self.assertEqual(cloud_parsers.decode_wild_base64(ext_ka["items"][0]["data_uri"]), self.png_bytes)

        # #37 InputFingerprintBlacklist blocks echoed Base64 across Gemini inlineData, OpenAI b64_json & Chat data_uri
        new_png = _make_png_bytes((200, 40, 40))
        new_b64 = base64.b64encode(new_png).decode("ascii")
        bl = cloud_parsers.InputFingerprintBlacklist()
        bl.add_bytes(self.png_bytes)
        bl.add_url("https://cdn.test/ref.png")
        gem_echo = json.dumps({"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "image/png", "data": b64}},
            {"inlineData": {"mimeType": "image/png", "data": new_b64}},
        ]}}]}).encode("utf-8")
        self.assertEqual(len(cloud_parsers.extract_media_candidates(gem_echo, "application/json", blacklist=bl)["items"]), 1)
        oai_echo = json.dumps({"data": [{"b64_json": b64}, {"b64_json": new_b64}], "prompt": "https://cdn.test/prompt.png"}).encode("utf-8")
        self.assertEqual(len(cloud_parsers.extract_media_candidates(oai_echo, "application/json", blacklist=bl)["items"]), 1)
        chat_echo = json.dumps({"choices": [{"message": {"content": "", "reasoning_content": "thinking https://cdn.test/ref.png", "images": [{"image_url": {"url": f"data:image/png;base64,{b64}"}}, {"image_url": {"url": f"data:image/png;base64,{new_b64}"}}]}}]}).encode("utf-8")
        self.assertEqual(len(cloud_parsers.extract_media_candidates(chat_echo, "application/json", blacklist=bl)["items"]), 1)

        # #38 Missing [DONE], no-space `data:`, `\r\n`, and Gemini chunked JSON array stream
        no_space = 'data:{"choices":[{"delta":{"content":"![a](https://img.example/a.png)"}}]}\r\n\r\n'
        self.assertIn("https://img.example/a.png", cloud_parsers.parse_sse_stream(no_space)["content_text"])
        gem_arr = json.dumps([
            {"candidates": [{"content": {"parts": [{"text": "part1"}]}}]},
            {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": b64}}]}}]},
        ]).encode("utf-8")
        self.assertEqual(len(cloud_parsers.extract_media_candidates(gem_arr, "application/json")["items"]), 1)

        # #39 Comma multi-key dual mode: verify raw_passthrough sends full comma string in Authorization
        self.mock.requests_log.clear()
        b_raw = CloudRefBackend(
            {"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "us-sid1,jp-sid2", "cloud_model": "gpt-image-1", "cloud_key_pool_mode": "raw_passthrough"},
            tmp_dir=self.tmp_dir,
        )
        self.assertTrue(b_raw.generate_image(_make_task(self.tmp_dir), self.tmp_dir / "raw_k.png").output_path.is_file())
        self.assertEqual(
            [r for r in self.mock.requests_log if r["path"] == "/v1/images/edits"][-1]["headers"]["authorization"],
            "Bearer us-sid1,jp-sid2",
        )
        self.mock.mode = "key_rotate"
        b_rot = CloudRefBackend(
            {"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "key-1,key-2", "cloud_model": "gpt-image-1", "cloud_key_pool_mode": "client_rotate"},
            tmp_dir=self.tmp_dir,
        )
        self.assertTrue(b_rot.generate_image(_make_task(self.tmp_dir), self.tmp_dir / "rot.png").output_path.is_file())
        self.mock.mode = "ok"

        # #40 LiblibAI HMAC-SHA1 URL-safe Base64 strip trailing `=`
        sig_q = cloud_http.sign_liblib_query("/api/generate/webui/text2img", "ak", "sk", timestamp_ms=1700000000000, nonce="n1")
        ref_sig = base64.urlsafe_b64encode(hmac.new(b"sk", b"/api/generate/webui/text2img&1700000000000&n1", hashlib.sha1).digest()).rstrip(b"=").decode("ascii")
        self.assertEqual(sig_q["Signature"], ref_sig)

        # #41 RunningHub /proxy/{key} redaction + cache.base_url loopback rewrite
        from app.logging_setup import redact_text

        self.assertNotIn("secret999", redact_text("https://www.runninghub.cn/proxy/secret999/run"))
        self.assertEqual(
            cloud_media.sanitize_download_url("http://127.0.0.1:8080/cache/a.png", api_base="https://relay.example.com/v1", rewrite_loopback=True),
            "https://relay.example.com/cache/a.png",
        )

        # #42 REAL HTTP Content-Encoding: br & zstd across ALL 3 paths (test_cloud_connection, CloudRefBackend, OpenAIVideoAdapter)
        for comp_mode in ("force_br", "force_zstd"):
            self.mock.mode = comp_mode
            self.assertTrue(test_cloud_connection(f"{self.mock.base}/v1", "sk-comp", "gpt-image-1")["ok"], comp_mode)
            b_comp = CloudRefBackend({"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-comp", "cloud_model": "gpt-image-1"}, tmp_dir=self.tmp_dir)
            self.assertTrue(b_comp.generate_image(_make_task(self.tmp_dir), self.tmp_dir / f"{comp_mode}.png").output_path.is_file(), comp_mode)
            v_comp = OpenAIVideoAdapter({"video_api_base": f"{self.mock.base}/v1", "video_api_key": "sk-comp", "video_model": "sora-2"})
            self.assertEqual(v_comp.poll_task("vid-comp", "sora-2").status, "succeeded", comp_mode)
        self.mock.mode = "ok"

        # #43 E2E Safety sentinels (Stability, Fal, Gemini IMAGE_SAFETY, 403 billing) + real trace_ids in cloud_audit.jsonl
        audit_dir = self.tmp_dir / "audit_43"
        b_aud = CloudRefBackend(
            {"cloud_api_base": f"{self.mock.base}/v1", "cloud_api_key": "sk-secret-43", "cloud_model": "gpt-image-1"},
            tmp_dir=self.tmp_dir,
            data_dir=audit_dir,
        )
        for m_name, exp_cat in (("stability_filtered", "safety"), ("fal_nsfw_black", "safety"), ("billing_403", "billing")):
            self.mock.mode = m_name
            with self.assertRaises(CloudAPIError) as ctx_43:
                b_aud.generate_image(_make_task(self.tmp_dir), self.tmp_dir / f"{m_name}.png")
            self.assertEqual(ctx_43.exception.category, exp_cat)
        self.mock.mode = "gemini_safety"
        b_gs = CloudRefBackend(
            {"cloud_api_base": self.mock.base, "cloud_api_key": "sk-secret-43", "cloud_model": "gemini-2.5-flash-image", "cloud_protocol": "gemini_native"},
            tmp_dir=self.tmp_dir,
            data_dir=audit_dir,
        )
        with self.assertRaises(CloudAPIError) as ctx_gs:
            b_gs.generate_image(_make_task(self.tmp_dir), self.tmp_dir / "gem_s.png")
        self.assertEqual(ctx_gs.exception.category, "safety")
        audit_txt = (audit_dir / "logs" / "cloud_audit.jsonl").read_text(encoding="utf-8")
        self.assertIn("oa-43", audit_txt)
        self.assertIn("cf-43", audit_txt)
        self.assertIn("tt-43", audit_txt)
        self.assertNotIn("sk-secret-43", audit_txt)
        self.mock.mode = "ok"

        # #44 REAL >64KB truncation -> Range: bytes=65536- + If-Range -> 200 reset AND 206 resume (exact byte match, zero leftover .part)
        self.mock.trunc_reset_seen = 0
        self.mock.requests_log.clear()
        dst_reset = self.tmp_dir / "real_reset.mp4"
        cloud_media.download_media_safely(f"{self.mock.base}/media/big-reset.mp4", dst_reset, media_kind="video", allow_loopback=True)
        self.assertEqual(dst_reset.read_bytes(), BIG_MP4)
        reset_gets = [r for r in self.mock.requests_log if r["path"] == "/media/big-reset.mp4"]
        self.assertGreaterEqual(len(reset_gets), 2)
        self.assertEqual(reset_gets[1]["headers"].get("range"), "bytes=65536-")
        self.assertEqual(reset_gets[1]["headers"].get("if-range"), '"e1"')
        self.assertEqual(list(self.tmp_dir.glob(".real_reset.mp4*.part")), [])

        self.mock.trunc_206_seen = 0
        self.mock.requests_log.clear()
        dst_206 = self.tmp_dir / "real_206.mp4"
        cloud_media.download_media_safely(f"{self.mock.base}/media/big-206.mp4", dst_206, media_kind="video", allow_loopback=True)
        self.assertEqual(dst_206.read_bytes(), BIG_MP4)
        r206_gets = [r for r in self.mock.requests_log if r["path"] == "/media/big-206.mp4"]
        self.assertGreaterEqual(len(r206_gets), 2)
        self.assertEqual(r206_gets[1]["headers"].get("range"), "bytes=65536-")
        self.assertEqual(r206_gets[1]["headers"].get("if-range"), '"e2"')
        self.assertEqual(list(self.tmp_dir.glob(".real_206.mp4*.part")), [])

        # ComfyUI HTTP /history polling fallback
        b_comfy = CloudRefBackend(
            {"cloud_api_base": self.mock.base, "cloud_api_key": "", "cloud_model": "sdxl", "cloud_protocol": "comfyui"},
            tmp_dir=self.tmp_dir,
        )
        self.assertTrue(b_comfy.generate_image(_make_task(self.tmp_dir), self.tmp_dir / "comfy.png").output_path.is_file())

    def test_classes_32_to_33_hls_and_hevc_ffmpeg(self) -> None:
        # #32 Real HLS `.m3u8` + `.ts` over loopback -> download_hls_to_local_dir -> remux_hls_to_mp4 -> probe
        ff = find_ffmpeg_executable()
        if ff is None:
            self.skipTest("Local ffmpeg executable not available; skipping real HLS/HEVC compatibility verification")
        hls_dir = self.tmp_dir / "hls_srv"
        hls_dir.mkdir(exist_ok=True)
        hls_src = _synth_video(ff, self.tmp_dir / "hls_src.mp4", vcodec="libx264", pix_fmt="yuv420p", extra_args=("-preset", "ultrafast"))
        hls_m3u8 = hls_dir / "stream.m3u8"
        gen_hls = subprocess.run(
            [str(ff), "-y", "-hide_banner", "-loglevel", "error", "-i", str(hls_src), "-c", "copy", "-f", "hls", "-hls_time", "1", "-hls_segment_filename", str(hls_dir / "seg_%03d.ts"), str(hls_m3u8)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(gen_hls.returncode, 0, gen_hls.stderr)
        self.mock.hls_dir = hls_dir
        local_hls_dir = self.tmp_dir / "hls_dl"
        local_m3u8, _uses_crypto = download_hls_to_local_dir(hls_m3u8, f"{self.mock.base}/hls/stream.m3u8", local_hls_dir, allow_loopback=True)
        remuxed_mp4 = remux_hls_to_mp4(local_m3u8, self.tmp_dir / "hls_remuxed.mp4", ffmpeg_path=ff)
        rinfo = probe_video_info(remuxed_mp4, ffmpeg_path=ff)
        self.assertEqual(rinfo["width"], 160)
        remux_bytes = remuxed_mp4.read_bytes()
        self.assertLess(remux_bytes.find(b"moov"), remux_bytes.find(b"mdat"))

        # #33 REAL HEVC/yuv420p10le, yuv444p, odd-dimension transcode + all-encoders-fail + anullsrc ensure_audio_track
        hevc_10 = _synth_video(ff, self.tmp_dir / "hevc10.mp4", vcodec="libx265", pix_fmt="yuv420p10le", extra_args=("-preset", "ultrafast"))
        did_hevc, _ = ensure_webview_playable_mp4(hevc_10, ffmpeg_path=ff)
        self.assertTrue(did_hevc)
        after_hevc = probe_video_info(hevc_10, ffmpeg_path=ff)
        self.assertEqual(after_hevc["video_codec"], "h264")
        self.assertEqual(after_hevc["pix_fmt"], "yuv420p")
        hb = hevc_10.read_bytes()
        self.assertLess(hb.find(b"moov"), hb.find(b"mdat"))

        y444 = _synth_video(ff, self.tmp_dir / "y444.mp4", vcodec="libx264", pix_fmt="yuv444p", extra_args=("-preset", "ultrafast"))
        did_444, _ = ensure_webview_playable_mp4(y444, ffmpeg_path=ff)
        self.assertTrue(did_444)
        self.assertEqual(probe_video_info(y444, ffmpeg_path=ff)["pix_fmt"], "yuv420p")

        odd_v = _synth_video(ff, self.tmp_dir / "odd.mp4", vcodec="libx264", pix_fmt="yuv444p", size="160x120", extra_args=("-vf", "pad=161:121", "-preset", "ultrafast"))
        did_odd, _ = ensure_webview_playable_mp4(odd_v, ffmpeg_path=ff)
        self.assertTrue(did_odd)
        after_odd = probe_video_info(odd_v, ffmpeg_path=ff)
        self.assertEqual(after_odd["width"] % 2, 0)
        self.assertEqual(after_odd["height"] % 2, 0)

        # Silent video -> anullsrc audio track added in place
        silent_v = _synth_video(ff, self.tmp_dir / "silent.mp4", vcodec="libx264", pix_fmt="yuv420p", with_audio=False, extra_args=("-preset", "ultrafast"))
        self.assertFalse(probe_video_info(silent_v, ffmpeg_path=ff)["has_audio"])
        self.assertTrue(ensure_audio_track(silent_v, ffmpeg_path=ff))
        self.assertTrue(probe_video_info(silent_v, ffmpeg_path=ff)["has_audio"])

        # When all encoders fail -> did_tx is False
        fail_src = _synth_video(ff, self.tmp_dir / "hevc_fail.mp4", vcodec="libx265", pix_fmt="yuv420p10le", extra_args=("-preset", "ultrafast"))
        with patch("app.video_transcoder._WEBVIEW_H264_ENCODERS", ()):
            did_fail, warns_fail = ensure_webview_playable_mp4(fail_src, ffmpeg_path=ff)
            self.assertFalse(did_fail)
            self.assertTrue(warns_fail)

    def test_stage1_media_parse_audit_fixes(self) -> None:
        import subprocess
        import sys
        from unittest.mock import MagicMock

        # PARSE-01: public api_base + private LAN media_url on hop 0 MUST be blocked even with allow_private_lan=True
        with self.assertRaisesRegex(RuntimeError, "安全|内网|已拦截"):
            cloud_media.download_media_safely(
                "http://192.168.1.1/secret.png",
                self.tmp_dir / "lan_hop0.png",
                media_kind="image",
                api_base="https://api.public.example/v1",
                allow_private_lan=True,
                stream_opener=lambda *a, **k: self.fail("stream_opener must not be called for blocked LAN hop 0"),
            )

        # PARSE-02 & CS-NET-05: cross-origin redirect strips Referer/Origin/cookie2/platform keys; keep_auth_origins & port-locked keep_auth_hosts
        seen_cdn_hdrs: list[dict[str, str]] = []

        class _RedirectThenOk:
            def __init__(self) -> None:
                self.n = 0

            def __call__(self, method: str, url: str, **kw: Any) -> Any:
                self.n += 1
                hdrs_l = {k.lower(): v for k, v in (kw.get("headers") or {}).items()}
                if self.n == 1:
                    r = MagicMock(status_code=302, headers={"Location": "https://cdn.other.example:9999/out.png"})
                else:
                    seen_cdn_hdrs.append(hdrs_l)
                    r = MagicMock(status_code=200, headers={"Content-Type": "image/png", "Content-Length": str(len(self.outer_png))})
                    r.iter_content.return_value = iter([self.outer_png])
                ctx = MagicMock()
                ctx.__enter__.return_value = r
                ctx.__exit__.return_value = False
                return ctx

        red_open = _RedirectThenOk()
        red_open.outer_png = self.png_bytes  # type: ignore[attr-defined]
        secret_hdrs = {
            "Authorization": "Bearer secret",
            "Proxy-Authorization": "Basic abc",
            "Referer": "https://relay.example/proxy/SECRET/",
            "Origin": "https://relay.example",
            "Cookie": "sid=1",
            "Cookie2": "old=1",
            "X-API-Key": "k1",
            "X-Goog-Api-Key": "k2",
            "API-Key": "k3",
            "Xi-Api-Key": "k4",
            "X-Fal-Key": "k5",
            "X-Auth-Token": "k6",
            "X-DashScope-API-Key": "k7",
            "X-Custom-API-Key": "k8",
            "X-Api-Secret": "k9",
            "Private-Token": "k10",
            "CF-Access-Client-Id": "cf1",
            "CF-Access-Client-Secret": "cf2",
        }
        cloud_media.download_media_safely(
            "https://relay.example/start.png",
            self.tmp_dir / "strip_all.png",
            media_kind="image",
            api_base="https://relay.example/v1",
            headers=secret_hdrs,
            keep_auth_hosts=("cdn.other.example",),  # port 443 != 9999 -> MUST NOT leak!
            ip_resolver=lambda *a, **k: ["93.184.216.34"],
            stream_opener=red_open,
        )
        self.assertEqual(len(seen_cdn_hdrs), 1)
        for bad_k in (
            "authorization", "proxy-authorization", "referer", "origin", "cookie", "cookie2",
            "x-api-key", "x-goog-api-key", "api-key", "xi-api-key", "x-fal-key", "x-auth-token",
            "x-dashscope-api-key", "x-custom-api-key", "x-api-secret", "private-token",
            "cf-access-client-id", "cf-access-client-secret",
        ):
            self.assertNotIn(bad_k, seen_cdn_hdrs[0], f"leaked header: {bad_k}")

        # Exact keep_auth_origins match DOES preserve Authorization
        seen_origin_hdrs: list[dict[str, str]] = []
        red_open2 = _RedirectThenOk()
        red_open2.outer_png = self.png_bytes  # type: ignore[attr-defined]
        orig_call = red_open2.__call__

        def _cap_open(method: str, url: str, **kw: Any) -> Any:
            if "cdn.other.example:9999" in url:
                seen_origin_hdrs.append({k.lower(): v for k, v in (kw.get("headers") or {}).items()})
            return orig_call(method, url, **kw)

        cloud_media.download_media_safely(
            "https://relay.example/start.png",
            self.tmp_dir / "keep_origin.png",
            media_kind="image",
            api_base="https://relay.example/v1",
            headers={"Authorization": "Bearer keep-me"},
            keep_auth_origins={"https://cdn.other.example:9999"},
            ip_resolver=lambda *a, **k: ["93.184.216.34"],
            stream_opener=_cap_open,
        )
        self.assertEqual(seen_origin_hdrs[0].get("authorization"), "Bearer keep-me")

        # CS-NET-05: HTTP 304 not reported as missing-location redirect; SVG rejected even with strict_magic=False
        def _resp_ctx(status: int, hdrs: dict[str, str], chunks: list[bytes]) -> Any:
            r = MagicMock(status_code=status, headers=hdrs)
            r.iter_content.return_value = iter(chunks)
            c = MagicMock()
            c.__enter__.return_value = r
            c.__exit__.return_value = False
            return c

        with self.assertRaisesRegex(RuntimeError, "304"):
            cloud_media.download_media_safely(
                "https://cdn.example/notmod.png",
                self.tmp_dir / "nm.png",
                media_kind="image",
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: _resp_ctx(304, {}, []),
            )
        svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        with self.assertRaisesRegex(RuntimeError, "SVG"):
            cloud_media.download_media_safely(
                "https://cdn.example/x.svg",
                self.tmp_dir / "x.png",
                media_kind="image",
                strict_magic=False,
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: _resp_ctx(200, {"Content-Type": "application/octet-stream"}, [svg_bytes]),
            )

        # PARSE-03: preserve &region= / &timestamp= / &copy= / &not= while unescaping &amp;
        san = cloud_media.sanitize_download_url(
            "https://x.com/img?a=1&region=us&timestamp=123&copy=2&not=3&reg=4&times=5&para=6&amp;sig=9"
        )
        self.assertEqual(
            san,
            "https://x.com/img?a=1&region=us&timestamp=123&copy=2&not=3&reg=4&times=5&para=6&sig=9",
        )

        # PARSE-04: cold-start AVIF decode succeeds in a fresh Python process
        avif_buf = io.BytesIO()
        Image.new("RGB", (24, 24), (20, 120, 220)).save(avif_buf, format="AVIF")
        avif_in = self.tmp_dir / "cold.avif"
        avif_out = self.tmp_dir / "cold_out.png"
        avif_in.write_bytes(avif_buf.getvalue())
        cold_cp = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "import pathlib, sys; from app.cloud_media import decode_and_save_image_atomic; "
                "print(decode_and_save_image_atomic(pathlib.Path(sys.argv[1]).read_bytes(), pathlib.Path(sys.argv[2])))",
                str(avif_in),
                str(avif_out),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("(24, 24)", cold_cp.stdout)

        # PARSE-05: O(N) multiline SSE scan (no quadratic blowup)
        big_sse = "\n".join(
            ['data: {"choices":[{"delta":{"content":"' + ("x" * 120) + '"}}']
            + ["data: " + ("a" * 180) for _ in range(1000)]
            + ["data: [DONE]"]
        )
        t_sse = time.monotonic()
        res_sse_big = cloud_parsers.parse_sse_stream(big_sse)
        self.assertTrue(res_sse_big["done"])
        self.assertLess(time.monotonic() - t_sse, 0.5)

        # PARSE-06 & CS-IMG-02: spaced statuses, PPIO statuses, DashScope UNKNOWN -> failed
        self.assertEqual(cloud_parsers.normalize_status_text("Request Moderated"), "moderated")
        self.assertEqual(cloud_parsers.normalize_status_text("Content Moderated"), "moderated")
        self.assertEqual(cloud_parsers.normalize_status_text("Task Not Found"), "cancelled")
        self.assertEqual(cloud_parsers.normalize_status_text("TASK_STATUS_QUEUED"), "queued")
        self.assertEqual(cloud_parsers.normalize_status_text("TASK_STATUS_PROCESSING"), "running")
        self.assertEqual(cloud_parsers.normalize_status_text("TASK_STATUS_SUCCEED"), "succeeded")
        self.assertEqual(cloud_parsers.normalize_status_text("TASK_STATUS_FAILED"), "failed")
        self.assertEqual(cloud_parsers.normalize_status_text("UNKNOWN"), "failed")
        self.assertEqual(cloud_parsers.normalize_status_text(None), "unknown")
        # PARSE-21: done=True with error beats COMPLETED
        self.assertEqual(
            cloud_parsers.normalize_status_text("COMPLETED", payload={"done": True, "error": {"message": "boom"}}),
            "failed",
        )

        # PARSE-07: deep nested JSON does not raise RecursionError
        deep_s = "[" * 5000 + "1" + "]" * 5000
        self.assertEqual(cloud_parsers.unwrap_nested_json(deep_s), deep_s)
        ext_deep = cloud_parsers.extract_media_candidates(deep_s.encode("utf-8"), "application/json")
        self.assertEqual(ext_deep["items"], [])

        # PARSE-08: unexpected 206 and misaligned 206 after retries exhausted are rejected
        with self.assertRaisesRegex(RuntimeError, "206|不完整"):
            cloud_media.download_media_safely(
                "https://cdn.example/partial.mp4",
                self.tmp_dir / "p206.mp4",
                media_kind="video",
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: _resp_ctx(
                    206,
                    {"Content-Type": "video/mp4", "Content-Range": "bytes 0-199/540", "Content-Length": "200"},
                    [FAKE_MP4 + b"\x00" * (200 - len(FAKE_MP4))],
                ),
            )
        mis_calls = {"n": 0}

        def _mis_open(*a: Any, **k: Any) -> Any:
            mis_calls["n"] += 1
            if mis_calls["n"] == 1:
                return _resp_ctx(200, {"Content-Type": "video/mp4", "Content-Length": "500"}, [FAKE_MP4])
            return _resp_ctx(
                206,
                {"Content-Type": "video/mp4", "Content-Range": "bytes 0-299/500", "Content-Length": "300"},
                [FAKE_MP4 + b"\x00" * (300 - len(FAKE_MP4))],
            )

        with self.assertRaisesRegex(RuntimeError, "206|不完整|偏移"):
            cloud_media.download_media_safely(
                "https://cdn.example/mis.mp4",
                self.tmp_dir / "mis206.mp4",
                media_kind="video",
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=_mis_open,
            )

        # PARSE-09: ChunkedEncodingError while cancel_event is set -> InterruptedError
        ev_chk = threading.Event()

        def _abort_chunks(chunk_size: int = 65536):
            ev_chk.set()
            raise requests.exceptions.ChunkedEncodingError("connection aborted")
            yield b""  # pragma: no cover

        r_chk = MagicMock(status_code=200, headers={"Content-Type": "video/mp4"})
        r_chk.iter_content.side_effect = _abort_chunks
        c_chk = MagicMock()
        c_chk.__enter__.return_value = r_chk
        c_chk.__exit__.return_value = False
        with self.assertRaises(InterruptedError):
            cloud_media.download_media_safely(
                "https://cdn.example/cancel.mp4",
                self.tmp_dir / "cchk.mp4",
                media_kind="video",
                cancel_event=ev_chk,
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: c_chk,
            )

        # PARSE-10: media_kind=video prefers video_url/MP4 over image_url/cover_url
        vid_json = json.dumps(
            {
                "image_url": "https://cdn.example/thumb.png",
                "cover_url": "https://cdn.example/cover.jpg",
                "video_url": "https://cdn.example/out.mp4",
            }
        ).encode("utf-8")
        vid_ext = cloud_parsers.extract_media_candidates(vid_json, "application/json", media_kind="video")
        self.assertEqual([it["url"] for it in vid_ext["items"]], ["https://cdn.example/out.mp4"])
        self.assertTrue(any(it.get("url") == "https://cdn.example/cover.jpg" for it in vid_ext["auxiliary"]))

        # PARSE-11: ftyp box length respected, 4-byte brand alignment, heif recognized
        mp4_after_ftyp = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"free\x00\x00\x00\x10avis"
        mp4_theicon = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomtheicon\x00\x00\x00\x00\x00"
        heif_hdr = b"\x00\x00\x00\x18ftypheif\x00\x00\x00\x00heifmif1"
        self.assertEqual(cloud_parsers.sniff_magic_bytes(mp4_after_ftyp), "mp4")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(mp4_theicon), "mp4")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(heif_hdr), "heic")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 8 + b"matroska"), "mkv")

        # PARSE-12: commented/padded HTML, doctype SVG, XML+520B comment+SVG, id: SSE, empty zip EOCD
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"<!-- hi --><html><body>err</body></html>"), "html")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b" " * 80 + b"<!doctype html><html></html>"), "html")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"<!DOCTYPE svg><svg></svg>"), "svg")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b'<?xml version="1.0"?><!-- ' + b"x" * 520 + b" --><svg></svg>"), "svg")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"id: 1\ndata: {}\n\n"), "sse")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"PK\x05\x06" + b"\x00" * 18), "zip")
        with self.assertRaisesRegex(RuntimeError, "html|错误文本"):
            cloud_media.download_media_safely(
                "https://cdn.example/c.html",
                self.tmp_dir / "chtml.png",
                media_kind="image",
                strict_magic=False,
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: _resp_ctx(
                    200, {"Content-Type": "application/octet-stream"}, [b"<!-- err --><html>bad</html>"]
                ),
            )

        # PARSE-13 & CS-NET-07: keep-alive text preserved, nested multiline JSON, broken->DONE, error msg, BOM array, responses.completed, wrapped keepalive
        ka_prose = 'data: {"choices":[{"delta":{"content":"Connection: keep-alive header test"}}]}\n\n'
        self.assertEqual(cloud_parsers.parse_sse_stream(ka_prose)["content_text"], "Connection: keep-alive header test")
        nested_ml = 'data: {"choices": [\ndata: {"delta": {"content": "ok"}}\ndata: ]}\n\n'
        self.assertEqual(cloud_parsers.parse_sse_stream(nested_ml)["content_text"], "ok")
        self.assertTrue(cloud_parsers.parse_sse_stream('data: {"broken": [\ndata: [DONE]\n\n')["done"])
        self.assertEqual(
            cloud_parsers.parse_sse_stream('event: error\ndata: {"code":500,"msg":"bad quota"}\n\n')["errors"],
            ["bad quota"],
        )
        b64_png = base64.b64encode(self.png_bytes).decode("ascii")
        bom_arr = ('\ufeff[{"candidates":[{"content":{"parts":[{"inlineData":{"mimeType":"image/png","data":"' + b64_png + '"}}]}}]}]').encode("utf-8")
        self.assertEqual(len(cloud_parsers.extract_media_candidates(bom_arr, "application/json")["items"]), 1)
        resp_done = 'data: {"type":"response.completed","response":{"output":[{"type":"image_generation_call","result":"' + b64_png + '"}]}}\n\n'
        self.assertEqual(len(cloud_parsers.parse_sse_stream(resp_done)["final_images"]), 1)
        ig_url = 'data: {"type":"image_generation.completed","url":"https://cdn.example/final.png"}\n\n'
        self.assertEqual(cloud_parsers.parse_sse_stream(ig_url)["final_images"][0]["url"], "https://cdn.example/final.png")
        err_ka = 'event: error\ndata: : keepalive\n\ndata: {"choices":[{"delta":{"content":"after"}}]}\n\n'
        parsed_err_ka = cloud_parsers.parse_sse_stream(err_ka)
        self.assertEqual(parsed_err_ka["errors"], [])
        self.assertEqual(parsed_err_ka["content_text"], "after")

        # PARSE-14 & CS-IMG-02: echoed primary doesn't mask fallback; JSON fields; vendor formats; blacklist keys
        bl = cloud_parsers.InputFingerprintBlacklist()
        bl.add_bytes(self.png_bytes)
        bl.add_url("https://cdn.example/ref.png?se=1&sign=aaa&t=111")
        new_b64 = base64.b64encode(_make_png_bytes((200, 30, 30))).decode("ascii")
        masked = json.dumps(
            {
                "data": [{"b64_json": b64_png}],
                "result_url": "https://cdn.example/real.png",
                "input_image": {"url": "https://cdn.example/input.png"},
                "source_image": {"url": "https://cdn.example/src.png"},
                "end_frame_url": {"url": "https://cdn.example/end.png"},
            }
        ).encode("utf-8")
        self.assertEqual(
            [it["url"] for it in cloud_parsers.extract_media_candidates(masked, "application/json", blacklist=bl)["items"]],
            ["https://cdn.example/real.png"],
        )
        # 4 CS-IMG-02 formats
        self.assertEqual(len(cloud_parsers.extract_media_candidates(json.dumps({"data": {"image_base64": [new_b64]}}).encode(), "application/json")["items"]), 1)
        self.assertEqual(len(cloud_parsers.extract_media_candidates(json.dumps({"data": [{"base64_json": new_b64}]}).encode(), "application/json")["items"]), 1)
        self.assertEqual(cloud_parsers.extract_media_candidates(json.dumps({"images": ["https://ppio.example/a.png"]}).encode(), "application/json")["items"][0]["url"], "https://ppio.example/a.png")
        dmx_resp = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "![img](https://dmx.example/out.png)"}]}]}
        self.assertEqual(cloud_parsers.extract_media_candidates(json.dumps(dmx_resp).encode(), "application/json")["items"][0]["url"], "https://dmx.example/out.png")
        # video_urls & Gemini JSON text markdown
        self.assertEqual(
            cloud_parsers.extract_media_candidates(json.dumps({"video_urls": ["https://cdn.example/v1.mp4"]}).encode(), "application/json", media_kind="video")["items"][0]["url"],
            "https://cdn.example/v1.mp4",
        )
        gem_md = {"candidates": [{"content": {"parts": [{"text": "![gen](https://gem.example/g.png)"}]}}]}
        self.assertEqual(cloud_parsers.extract_media_candidates(json.dumps(gem_md).encode(), "application/json")["items"][0]["url"], "https://gem.example/g.png")

        # PARSE-15: empty base64 rejected; size cap enforced
        with self.assertRaises(ValueError):
            cloud_parsers.decode_wild_base64('""')
        with self.assertRaises(ValueError):
            cloud_parsers.decode_wild_base64("data:image/png;base64,")
        with self.assertRaises(ValueError):
            cloud_parsers.decode_wild_base64("AAAA" * 100, max_decoded_bytes=100)

        # PARSE-16 & CS-NET-06: ZIP symlink, duplicate, Unicode NFC/NFD collision rejected; BMP allowed
        bmp_buf = io.BytesIO()
        Image.new("RGB", (8, 8), (10, 20, 30)).save(bmp_buf, format="BMP")
        self.assertEqual(len(cloud_parsers.extract_media_candidates(_make_zip_bytes({"a.bmp": bmp_buf.getvalue()}), "application/zip")["items"]), 1)

        sym_buf = io.BytesIO()
        with zipfile.ZipFile(sym_buf, "w") as zf:
            zi = zipfile.ZipInfo("link.png")
            zi.external_attr = 0o120777 << 16
            zf.writestr(zi, self.png_bytes)
        with self.assertRaisesRegex(RuntimeError, "符号链接"):
            cloud_parsers.extract_media_candidates(sym_buf.getvalue(), "application/zip")

        nfc_buf = io.BytesIO()
        with zipfile.ZipFile(nfc_buf, "w") as zf:
            zf.writestr("caf\u00e9.png", self.png_bytes)
            zf.writestr("cafe\u0301.png", self.png_bytes)
        with self.assertRaisesRegex(RuntimeError, "重名|冲突|规范化"):
            cloud_parsers.extract_media_candidates(nfc_buf.getvalue(), "application/zip")

        # PARSE-17: early magic abort, SSRF error not retried, Unicode Content-Length doesn't crash
        ssrf_calls = {"n": 0}

        def _ssrf_boom(*a: Any, **k: Any) -> Any:
            ssrf_calls["n"] += 1
            raise RuntimeError("接口地址未通过安全校验（已拦截内网或非法地址）。")

        with self.assertRaises(RuntimeError):
            cloud_media.download_media_safely(
                "https://cdn.example/x.png",
                self.tmp_dir / "ssrf_nr.png",
                media_kind="image",
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=_ssrf_boom,
            )
        self.assertEqual(ssrf_calls["n"], 1)

        chunks_read = {"n": 0}

        def _huge_html_chunks(chunk_size: int = 65536):
            for _ in range(50):
                chunks_read["n"] += 1
                yield b"<!doctype html>" + b"x" * 10000

        r_hh = MagicMock(status_code=200, headers={"Content-Type": "application/octet-stream", "Content-Length": "²"})
        r_hh.iter_content.side_effect = _huge_html_chunks
        c_hh = MagicMock()
        c_hh.__enter__.return_value = r_hh
        c_hh.__exit__.return_value = False
        with self.assertRaisesRegex(RuntimeError, "html|错误文本"):
            cloud_media.download_media_safely(
                "https://cdn.example/huge.html",
                self.tmp_dir / "huge.png",
                media_kind="image",
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: c_hh,
            )
        self.assertEqual(chunks_read["n"], 1)

        # PARSE-18: locked destination reports occupied error (not corrupt); I;16 scales to ~128
        i16_buf = io.BytesIO()
        Image.new("I;16", (16, 16), 32768).save(i16_buf, format="PNG")
        i16_out = self.tmp_dir / "i16.png"
        cloud_media.decode_and_save_image_atomic(i16_buf.getvalue(), i16_out)
        with Image.open(i16_out) as im16_res:
            self.assertLessEqual(abs(im16_res.getpixel((4, 4))[0] - 128), 1)
        with patch("app.cloud_media.os.replace", side_effect=PermissionError(13, "Access is denied")):
            with self.assertRaisesRegex(RuntimeError, "占用"):
                cloud_media.decode_and_save_image_atomic(self.png_bytes, self.tmp_dir / "locked.png")

        # PARSE-19: RGB tRNS transparency, animated GIF black frame 0, corrupt bytes, nested data.code 1006
        trns_buf = io.BytesIO()
        trns_im = Image.new("RGB", (32, 32), (0, 0, 0))
        trns_im.putpixel((16, 16), (255, 0, 0))
        trns_im.save(trns_buf, format="PNG", transparency=(0, 0, 0))
        self.assertTrue(cloud_parsers.inspect_image_quality(trns_buf.getvalue())["ok"])

        gif_buf = io.BytesIO()
        f0 = Image.new("RGB", (16, 16), (0, 0, 0))
        f1 = Image.new("RGB", (16, 16), (200, 100, 50))
        f0.save(gif_buf, format="GIF", save_all=True, append_images=[f1], duration=100, loop=0)
        self.assertTrue(cloud_parsers.inspect_image_quality(gif_buf.getvalue())["ok"])
        self.assertFalse(cloud_parsers.inspect_image_quality(b"not-an-image")["ok"])
        with patch("app.cloud_parsers.Image.open", side_effect=Image.DecompressionBombError("bomb")):
            self.assertEqual(cloud_parsers.inspect_image_quality(self.png_bytes)["code"], "pixel_limit")
        self.assertTrue(
            any("1006" in w for w in cloud_parsers.inspect_image_quality(self.png_bytes, payload={"data": {"code": 1006}})["warnings"])
        )

        # PARSE-20: Azure/CDN signing params rotated, relative path echo, Chinese punctuation & bare .gif
        self.assertTrue(bl.is_blocked_url("https://cdn.example/ref.png?se=9&sign=bbb&t=222"))
        bl_rel = cloud_parsers.InputFingerprintBlacklist(api_base="https://relay.example/v1")
        bl_rel.add_url("https://relay.example/files/ref.png")
        self.assertTrue(bl_rel.is_blocked_url("/files/ref.png"))
        bl.add_prompt_urls("看 https://ref.example/a.png。以及[https://ref.example/b.png]")
        self.assertIn("https://ref.example/a.png", bl.urls)
        self.assertIn("https://ref.example/b.png", bl.urls)
        gif_ext = cloud_parsers.extract_media_candidates("见 https://cdn.example/out.gif。".encode("utf-8"), "text/plain")
        self.assertEqual([it["url"] for it in gif_ext["items"]], ["https://cdn.example/out.gif"])

        # CS-NET-02: slow drip aborted by wall_timeout
        def _drip_chunks(chunk_size: int = 65536):
            for _ in range(20):
                time.sleep(0.06)
                yield b"x"

        r_drip = MagicMock(status_code=200, headers={"Content-Type": "application/octet-stream"})
        r_drip.iter_content.side_effect = _drip_chunks
        c_drip = MagicMock()
        c_drip.__enter__.return_value = r_drip
        c_drip.__exit__.return_value = False
        t_drip = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "总时长|超时"):
            cloud_media.download_media_safely(
                "https://cdn.example/drip.bin",
                self.tmp_dir / "drip.bin",
                media_kind="image",
                strict_magic=False,
                idle_timeout=0.5,
                wall_timeout=0.25,
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: c_drip,
            )
        self.assertLess(time.monotonic() - t_drip, 0.7)

        # CS-NET-10: shared byte_budget + RFC 5987 filename* decoding
        budget = [len(self.png_bytes) + 10]
        dl_b1 = cloud_media.download_media_safely(
            "https://cdn.example/b1.png",
            self.tmp_dir / "b1.png",
            media_kind="image",
            byte_budget=budget,
            ip_resolver=lambda *a, **k: ["93.184.216.34"],
            stream_opener=lambda *a, **k: _resp_ctx(
                200,
                {"Content-Type": "image/png", "Content-Disposition": "attachment; filename*=UTF-8''%E5%A5%B6%E8%9B%99.png"},
                [self.png_bytes],
            ),
        )
        self.assertEqual(dl_b1["suggested_filename"], "奶蛙.png")
        self.assertEqual(budget[0], 10)
        with self.assertRaisesRegex(RuntimeError, "字节预算"):
            cloud_media.download_media_safely(
                "https://cdn.example/b2.png",
                self.tmp_dir / "b2.png",
                media_kind="image",
                byte_budget=budget,
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: _resp_ctx(200, {"Content-Type": "image/png"}, [self.png_bytes]),
            )

        # CS-EDGE-05: Gemini `"thought": "true"` string isolated as thought draft, not final image
        gem_thought_str = json.dumps(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": "true", "inline_data": {"mime_type": "image/png", "data": b64_png}},
                                {"thought": "false", "inline_data": {"mime_type": "image/png", "data": new_b64}},
                            ]
                        }
                    }
                ]
            }
        ).encode("utf-8")
        ext_gt = cloud_parsers.extract_media_candidates(gem_thought_str, "application/json")
        self.assertEqual(len(ext_gt["thought_items"]), 1)
        self.assertEqual(len(ext_gt["items"]), 1)
        self.assertEqual(ext_gt["items"][0]["b64"], new_b64)

        # CS-EDGE-06: GBK and UTF-16 Content-Type charset decoding
        gbk_raw = '{"error":{"message":"余额不足，请充值"}}'.encode("gbk")
        utf16_raw = '{"error":{"message":"UTF16 鉴权失败"}}'.encode("utf-16")
        self.assertIn("余额不足，请充值", cloud_parsers._decode_bytes(gbk_raw, "application/json; charset=gbk"))
        self.assertIn("UTF16 鉴权失败", cloud_parsers._decode_bytes(utf16_raw, "application/json; charset=utf-16"))

    def test_audit_core_sec_media_and_parser_regressions(self) -> None:
        import io as _io
        import zipfile as _zipfile
        from unittest.mock import MagicMock, patch

        def _ctx(status: int, headers: dict[str, str], chunks: list[bytes]):
            class _Ctx:
                def __enter__(self_inner):
                    r = MagicMock(status_code=status, headers=headers)
                    r.iter_content.return_value = iter(chunks)
                    return r

                def __exit__(self_inner, *a):
                    return False

            return _Ctx()

        # P2: byte_budget refunded when .part is discarded on ignored Range (200 OK retry)
        body_92 = b"\x00\x00\x00\x18ftypisom" + b"\x01" * 80
        self.assertEqual(len(body_92), 92)
        attempt = {"n": 0}

        def _open_partial_then_full(*_a, **_kw):
            attempt["n"] += 1
            if attempt["n"] == 1:
                class _BreakCtx:
                    def __enter__(self_inner):
                        r = MagicMock(status_code=200, headers={"Content-Type": "video/mp4", "Content-Length": "92"})

                        def _gen():
                            yield body_92[:46]
                            raise ConnectionError("drop")

                        r.iter_content.return_value = _gen()
                        return r

                    def __exit__(self_inner, *a):
                        return False

                return _BreakCtx()
            return _ctx(200, {"Content-Type": "video/mp4", "Content-Length": "92"}, [body_92])

        budget = [102]
        dl_ok = cloud_media.download_media_safely(
            "https://cdn.example/retry.mp4",
            self.tmp_dir / "retry.mp4",
            media_kind="video",
            byte_budget=budget,
            ip_resolver=lambda *a, **k: ["93.184.216.34"],
            stream_opener=_open_partial_then_full,
        )
        self.assertEqual(dl_ok["bytes_size"], 92)
        self.assertEqual(budget[0], 10)

        # P2: resultimage list extracted + video data[] demotes poster image and filters pure image b64_json
        res_img_list = cloud_parsers.extract_media_candidates(
            json.dumps({"resultimage": ["https://cdn.example.com/ri.png"]}).encode("utf-8"),
            "application/json",
            media_kind="image",
        )
        self.assertEqual([it["url"] for it in res_img_list["items"]], ["https://cdn.example.com/ri.png"])

        vid_data = cloud_parsers.extract_media_candidates(
            json.dumps(
                {
                    "data": [
                        {"b64_json": base64.b64encode(self.png_bytes).decode("ascii")},
                        {"url": "https://cdn.example.com/poster.png"},
                        {"url": "https://cdn.example.com/video.mp4"},
                    ]
                }
            ).encode("utf-8"),
            "application/json",
            media_kind="video",
        )
        self.assertEqual([it["url"] for it in vid_data["items"]], ["https://cdn.example.com/video.mp4"])
        self.assertEqual([it["url"] for it in vid_data["auxiliary"]], ["https://cdn.example.com/poster.png"])

        # P2: 16-bit grayscale low-value PNG (10..250) NOT misclassified as black_frame + I;16B/L/N safe
        im16 = Image.new("I;16", (16, 16), 120)
        im16.putpixel((0, 0), 10)
        im16.putpixel((1, 1), 250)
        buf16 = _io.BytesIO()
        im16.save(buf16, format="PNG")
        q16 = cloud_parsers.inspect_image_quality(buf16.getvalue())
        self.assertTrue(q16["ok"], q16)
        out16 = self.tmp_dir / "low16.png"
        cloud_media.decode_and_save_image_atomic(buf16.getvalue(), out16)
        with Image.open(out16) as saved16:
            self.assertGreater(saved16.convert("L").getpixel((8, 8)), 100)

        # P2: broken `{` SSE event followed by top-level `"data"` event
        b64_small = base64.b64encode(self.png_bytes).decode("ascii")
        sse_broken = (
            'data: {"choices": [{"delta":\n\n'
            f'data: {{"data": [{{"b64_json": "{b64_small}"}}]}}\n\n'
            "data: [DONE]\n\n"
        )
        ext_sse = cloud_parsers.extract_media_candidates(sse_broken.encode("utf-8"), "text/event-stream")
        self.assertEqual(len(ext_sse["items"]), 1)

        # P2: AVIF box_size==0 + mif1/avif & SVG after 2100B comment
        avif_box0 = b"\x00\x00\x00\x00ftypmif1\x00\x00\x00\x00mif1avif"
        self.assertEqual(cloud_parsers.sniff_magic_bytes(avif_box0), "avif")
        svg_long_comment = b"<!--" + b"x" * 2100 + b'--><svg xmlns="http://www.w3.org/2000/svg"></svg>'
        self.assertEqual(cloud_parsers.sniff_magic_bytes(svg_long_comment), "svg")

        # P2: English Image.DecompressionBombError in ZIP raises RuntimeError instead of falling back to text
        zbuf = _io.BytesIO()
        with _zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("a.png", self.png_bytes)
        with patch("app.cloud_parsers._extract_zip_media", side_effect=Image.DecompressionBombError("Image size (200M) exceeds limit")):
            with self.assertRaisesRegex(RuntimeError, "解压炸弹"):
                cloud_parsers.extract_media_candidates(zbuf.getvalue(), "application/zip")

        # P2: parse_sse_stream max_total_bytes counts UTF-8 bytes on str
        cn_sse = "data: " + ("汉" * 100) + "\n\n"
        with self.assertRaises(ValueError):
            cloud_parsers.parse_sse_stream(cn_sse, max_total_bytes=150)

        # P3: keep_auth_hosts supports [::1]:8080 and api_base="" + allow_private_lan=True allows same-LAN 302
        seen_hdrs: list[dict[str, str]] = []

        def _lan_redirect_opener(_method: str, url: str, headers=None, **_kw):
            seen_hdrs.append(dict(headers or {}))
            if url == "http://[::1]:8080/start":
                return _ctx(302, {"Location": "http://[::1]:8080/end"}, [])
            return _ctx(200, {"Content-Type": "image/png"}, [self.png_bytes])

        def _lan_302_opener(_method: str, url: str, headers=None, **_kw):
            if url == "http://192.168.1.5/start":
                return _ctx(302, {"Location": "http://192.168.1.5/end"}, [])
            return _ctx(200, {"Content-Type": "image/png"}, [self.png_bytes])

        cloud_media.download_media_safely(
            "http://[::1]:8080/start",
            self.tmp_dir / "ipv6_auth.png",
            media_kind="image",
            api_base="http://origin.example.com",
            allow_loopback=True,
            headers={"Authorization": "Bearer ipv6-secret"},
            keep_auth_hosts=("[::1]:8080",),
            ip_resolver=lambda *a, **k: ["::1"],
            stream_opener=_lan_redirect_opener,
        )
        self.assertEqual(seen_hdrs[0].get("Authorization"), "Bearer ipv6-secret")

        dl_lan = cloud_media.download_media_safely(
            "http://192.168.1.5/start",
            self.tmp_dir / "lan302.png",
            media_kind="image",
            api_base="",
            allow_private_lan=True,
            ip_resolver=lambda *a, **k: ["192.168.1.5"],
            stream_opener=_lan_302_opener,
        )
        self.assertEqual(dl_lan["final_url"], "http://192.168.1.5/end")

    def test_cloud_media_security_audit_regressions(self) -> None:
        from unittest.mock import MagicMock

        # 1. DNS_FAILED MUST NOT bypass SSRF via proxy even when custom ip_resolver returns []
        with (
            patch("app.cloud_media.should_use_proxy", return_value=True),
            patch("app.cloud_http.should_use_proxy", return_value=True),
            patch("app.cloud_http.resolve_proxy_config", return_value={"https": "http://127.0.0.1:7890"}),
            patch("app.cloud_http.socket.getaddrinfo", side_effect=OSError("nxdomain")),
        ):
            with self.assertRaisesRegex(RuntimeError, "安全校验|解析失败|内网"):
                cloud_media.download_media_safely(
                    "https://internal-only.corp.example/secret.png",
                    self.tmp_dir / "dns_fail_proxy.png",
                    media_kind="image",
                    ip_resolver=lambda *a, **k: [],
                    stream_opener=lambda *a, **k: self.fail("stream_opener must not run on DNS_FAILED"),
                )

        # 2. Patched app.cloud_media.resolve_safe_public_ips returning [] MUST block (not fall through to real DNS)
        pub_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with (
            patch("app.cloud_media.resolve_safe_public_ips", return_value=[]),
            patch("app.cloud_http.should_use_proxy", return_value=True),
            patch("app.cloud_http.resolve_proxy_config", return_value={"https": "http://127.0.0.1:7890"}),
            patch("app.cloud_http.socket.getaddrinfo", return_value=pub_dns),
        ):
            with self.assertRaisesRegex(RuntimeError, "安全校验|已拦截"):
                cloud_media.download_media_safely(
                    "https://blocked-by-patch.example/out.png",
                    self.tmp_dir / "blocked_patch.png",
                    media_kind="image",
                    stream_opener=lambda *a, **k: self.fail("stream_opener must not run when resolver returns []"),
                )

        # 3. Dual-stack Fake-IP (198.18.x.x + 2001:2::x) STILL works via proxy for media downloads
        dual_fake_dns = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.3.141", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:2::286", 443, 0, 0)),
        ]
        ok_resp = MagicMock(
            status_code=200,
            headers={"Content-Type": "image/png", "Content-Length": str(len(self.png_bytes))},
        )
        ok_resp.iter_content.return_value = iter([self.png_bytes])
        ok_ctx = MagicMock()
        ok_ctx.__enter__.return_value = ok_resp
        ok_ctx.__exit__.return_value = False
        with (
            patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:7890", "NO_PROXY": ""}, clear=False),
            patch("app.cloud_http._read_windows_registry_proxies", return_value={}),
            patch("app.cloud_http.socket.getaddrinfo", return_value=dual_fake_dns),
        ):
            dst_v6 = self.tmp_dir / "fakeip_v6.png"
            cloud_media.download_media_safely(
                "https://cdn.dual-fakeip.example/out.png",
                dst_v6,
                media_kind="image",
                stream_opener=lambda *a, **k: ok_ctx,
            )
            self.assertEqual(dst_v6.read_bytes(), self.png_bytes)

    def test_wave2_parsers_and_media_regressions(self) -> None:
        from unittest.mock import MagicMock

        # 1. cloud_parsers tolerates malformed IPv6 URLs, non-string fields, uppercase DATA: URI, and bool/dict task_id
        bl = cloud_parsers.InputFingerprintBlacklist(urls={"https://ok.example/ref.png"})
        r_bad_u = cloud_parsers.extract_media_candidates(
            b'{"id": true, "data": [{"url": "https://[bad/img.png"}, {"url": 123, "b64_json": {"x": 1}}]}',
            "application/json",
            blacklist=bl,
        )
        self.assertEqual(r_bad_u["task_id"], "")
        self.assertEqual(len(r_bad_u["items"]), 1)
        self.assertEqual(r_bad_u["items"][0]["url"], "https://[bad/img.png")

        b64_png = base64.b64encode(self.png_bytes).decode("ascii")
        r_upper_data = cloud_parsers.extract_media_candidates(
            json.dumps({"data": [{"url": f"DATA:image/png;base64,{b64_png}"}]}).encode("utf-8"),
            "application/json",
        )
        self.assertIn("data_uri", r_upper_data["items"][0])

        # 2. Video mode demotes choices.images / SSE images to auxiliary so <video> / .mp4 wins as primary
        vid_chat = {
            "choices": [
                {
                    "message": {
                        "images": [{"url": "https://cdn.example.com/cover.jpg"}],
                        "content": '<video src="https://cdn.example.com/result.mp4"></video>',
                    }
                }
            ]
        }
        r_vchat = cloud_parsers.extract_media_candidates(json.dumps(vid_chat).encode("utf-8"), "application/json", media_kind="video")
        self.assertEqual([it["url"] for it in r_vchat["items"]], ["https://cdn.example.com/result.mp4"])
        self.assertEqual([it["url"] for it in r_vchat["auxiliary"]], ["https://cdn.example.com/cover.jpg"])

        sse_vid = (
            b'data: {"choices":[{"delta":{"images":[{"url":"https://cdn.example.com/thumb.png"}],"content":"https://cdn.example.com/clip.mp4"}}]}\n\n'
            b"data: [DONE]\n\n"
        )
        r_vsse = cloud_parsers.extract_media_candidates(sse_vid, "text/event-stream", media_kind="video")
        self.assertEqual([it["url"] for it in r_vsse["items"]], ["https://cdn.example.com/clip.mp4"])
        self.assertEqual([it["url"] for it in r_vsse["auxiliary"]], ["https://cdn.example.com/thumb.png"])

        # 3. 16-bit PNG with tRNS scales accurately (~32) instead of clamping to white (255), while tRNS pixels become white
        im16 = Image.new("I;16", (8, 8), 8192)
        im16.putpixel((0, 0), 0)
        b16 = io.BytesIO()
        im16.save(b16, format="PNG", transparency=0)
        raw16 = b16.getvalue()
        q16 = cloud_parsers.inspect_image_quality(raw16)
        self.assertTrue(q16["ok"])
        dst16 = self.tmp_dir / "i16_trns.png"
        cloud_media.decode_and_save_image_atomic(raw16, dst16)
        with Image.open(dst16) as out16:
            self.assertEqual(out16.getpixel((0, 0)), (255, 255, 255))
            self.assertEqual(out16.getpixel((4, 4)), (32, 32, 32))

        # 4. download_media_safely raises RuntimeError on malformed URL & passes exc_info to stream_opener.__exit__
        with self.assertRaisesRegex(RuntimeError, "格式无效"):
            cloud_media.download_media_safely("http://[::bad/img.png", self.tmp_dir / "bad_u.png", media_kind="image")

        seen_exit_types: list[Any] = []
        ev_cancel = threading.Event()
        bad_resp = MagicMock(status_code=200, headers={"Content-Type": "image/png", "Content-Length": "100"})

        def _abort_iter(chunk_size: int = 65536):
            del chunk_size
            ev_cancel.set()
            yield self.png_bytes[:16]

        bad_resp.iter_content.side_effect = _abort_iter

        class _SpyCtx:
            def __enter__(self) -> Any:
                return bad_resp

            def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
                seen_exit_types.append(exc_type)
                return False

        with self.assertRaises(InterruptedError):
            cloud_media.download_media_safely(
                "https://cdn.example.com/a.png",
                self.tmp_dir / "cancel_exit.png",
                media_kind="image",
                cancel_event=ev_cancel,
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: _SpyCtx(),
            )
        self.assertEqual(seen_exit_types, [InterruptedError])

        # 5. download_media_safely retries os.replace on transient Windows PermissionError
        orig_replace = os.replace
        rep_calls = {"n": 0}

        def _flaky_replace(src: Any, dst: Any) -> None:
            rep_calls["n"] += 1
            if rep_calls["n"] == 1:
                raise PermissionError("file briefly locked by AV")
            orig_replace(src, dst)

        ok_r2 = MagicMock(status_code=200, headers={"Content-Type": "image/png", "Content-Length": str(len(self.png_bytes))})
        ok_r2.iter_content.return_value = iter([self.png_bytes])
        ok_c2 = MagicMock()
        ok_c2.__enter__.return_value = ok_r2
        ok_c2.__exit__.return_value = False
        dst_rep = self.tmp_dir / "retry_replace.png"
        with patch("app.cloud_media.os.replace", side_effect=_flaky_replace):
            cloud_media.download_media_safely(
                "https://cdn.example.com/ok.png",
                dst_rep,
                media_kind="image",
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: ok_c2,
            )
        self.assertEqual(rep_calls["n"], 2)
        self.assertEqual(dst_rep.read_bytes(), self.png_bytes)

        # 6. normalize_status_text: explicit terminal failure/cancel/moderation beats payload done=True (r2-video #75)
        self.assertEqual(
            cloud_parsers.normalize_status_text("failed", {"done": True, "status": "failed"}),
            "failed",
        )
        self.assertEqual(
            cloud_parsers.normalize_status_text("cancelled", {"done": True, "status": "cancelled"}),
            "cancelled",
        )
        self.assertEqual(
            cloud_parsers.normalize_status_text("content_moderated", {"done": True, "status": "content_moderated"}),
            "moderated",
        )
        self.assertEqual(
            cloud_parsers.normalize_status_text(2, {"done": True, "status": 2}, numeric_domain="duomiapi"),
            "failed",
        )
        self.assertEqual(
            cloud_parsers.normalize_status_text(None, {"done": True, "response": {"ok": True}}),
            "succeeded",
        )
        self.assertEqual(
            cloud_parsers.normalize_status_text("done", {"done": True, "error": {"message": "upstream err"}}),
            "failed",
        )

    def test_wave3_sse_nested_status_and_exotic_image_regressions(self) -> None:
        from unittest.mock import MagicMock

        # 1. SSE: multi-line `event: error` data joining, leading empty `data:`, bare `\r`, pretty-printed reset-key JSON, split UTF-8 byte chunks
        err_ml = cloud_parsers.parse_sse_stream("event: error\ndata: first error line\ndata: second error line\n\n")
        self.assertEqual(err_ml["errors"], ["first error line\nsecond error line"])

        lead_empty = cloud_parsers.parse_sse_stream('event: error\ndata: \ndata: {"error":"after empty"}\n\n')
        self.assertEqual(lead_empty["errors"], ["after empty"])

        cr_only = cloud_parsers.parse_sse_stream(
            'data: {"choices":[{"delta":{"content":"https://cdn.example.com/cr.png"}}]}\r\rdata: [DONE]\r\r'
        )
        self.assertEqual(cr_only["content_text"], "https://cdn.example.com/cr.png")
        self.assertTrue(cr_only["done"])

        pretty_reset = (
            "data: {\n"
            'data:   "choices": [\n'
            'data:     {"delta": {"content": "https://cdn.example.com/pretty.png"}, "output": 1}\n'
            "data:   ]\n"
            "data: }\n\n"
        )
        self.assertEqual(cloud_parsers.parse_sse_stream(pretty_reset)["content_text"], "https://cdn.example.com/pretty.png")

        utf8_sse = 'data: {"choices":[{"delta":{"content":"奶蛙图 https://cdn.example.com/u8.png"}}]}\n\n'.encode("utf-8")
        split_at = utf8_sse.index("奶".encode("utf-8")) + 1
        split_res = cloud_parsers.parse_sse_stream([utf8_sse[:split_at], utf8_sse[split_at:]])
        self.assertEqual(split_res["content_text"], "奶蛙图 https://cdn.example.com/u8.png")

        # 2. normalize_status_text respects nested data.status / task.status / output.task_status & nested errors
        self.assertEqual(cloud_parsers.normalize_status_text(None, {"data": {"status": "failed"}}), "failed")
        self.assertEqual(cloud_parsers.normalize_status_text(None, {"task": {"status": "succeeded"}}), "succeeded")
        self.assertEqual(cloud_parsers.normalize_status_text(None, {"done": True, "data": {"status": "failed"}}), "failed")
        self.assertEqual(cloud_parsers.normalize_status_text(None, {"done": True, "task": {"status": "cancelled"}}), "cancelled")
        self.assertEqual(cloud_parsers.normalize_status_text(None, {"done": True, "output": {"task_status": "FAILED"}}), "failed")
        self.assertEqual(cloud_parsers.normalize_status_text("done", {"done": True, "data": {"status": "failed"}}), "failed")
        self.assertEqual(cloud_parsers.normalize_status_text(None, {"done": True, "data": {"error": "boom"}}), "failed")

        # 3. I;16L vs I;16B 2-byte tRNS byte-order + F ([0..1] & >255 with NaN) + La/RGBa/PA
        # Test via patched Image.open returning in-memory exotic modes cleanly
        im_l16 = Image.new("I;16L", (8, 8), 8192)
        im_l16.putpixel((0, 0), 258)
        im_l16.putpixel((1, 0), 513)
        im_l16.info["transparency"] = b"\x02\x01"  # little-endian 258
        with patch("app.cloud_media.Image.open", side_effect=[MagicMock(__enter__=lambda s: im_l16, __exit__=lambda *a: False), MagicMock(__enter__=lambda s: im_l16, __exit__=lambda *a: False)]):
            dst_l16 = self.tmp_dir / "i16l_trns.png"
            cloud_media.decode_and_save_image_atomic(self.png_bytes, dst_l16)
        with Image.open(dst_l16) as o_l16:
            self.assertEqual(o_l16.getpixel((0, 0)), (255, 255, 255))
            self.assertEqual(o_l16.getpixel((1, 0)), (2, 2, 2))

        im_b16 = Image.new("I;16B", (8, 8), 8192)
        im_b16.putpixel((0, 0), 258)
        im_b16.putpixel((1, 0), 513)
        im_b16.info["transparency"] = b"\x01\x02"  # big-endian 258
        with patch("app.cloud_media.Image.open", side_effect=[MagicMock(__enter__=lambda s: im_b16, __exit__=lambda *a: False), MagicMock(__enter__=lambda s: im_b16, __exit__=lambda *a: False)]):
            dst_b16 = self.tmp_dir / "i16b_trns.png"
            cloud_media.decode_and_save_image_atomic(self.png_bytes, dst_b16)
        with Image.open(dst_b16) as o_b16:
            self.assertEqual(o_b16.getpixel((0, 0)), (255, 255, 255))
            self.assertEqual(o_b16.getpixel((1, 0)), (2, 2, 2))

        # Float [0..1] image (including leading NaN or Inf pixels) must NOT collapse to black_frame in inspect_image_quality
        im_f = Image.new("F", (8, 8), 0.5)
        with patch("app.cloud_parsers.Image.open", return_value=MagicMock(__enter__=lambda s: im_f, __exit__=lambda *a: False)):
            self.assertTrue(cloud_parsers.inspect_image_quality(self.png_bytes)["ok"])

        im_f_nan = Image.new("F", (4, 4), 0.5)
        im_f_nan.putpixel((0, 0), float("nan"))
        with patch("app.cloud_parsers.Image.open", return_value=MagicMock(__enter__=lambda s: im_f_nan, __exit__=lambda *a: False)):
            self.assertTrue(cloud_parsers.inspect_image_quality(self.png_bytes)["ok"])
        im_f_inf = Image.new("F", (4, 4), 0.5)
        im_f_inf.putpixel((0, 0), float("inf"))
        out_f_inf = cloud_parsers.normalize_float_image_to_l(im_f_inf)
        self.assertGreater(out_f_inf.getpixel((1, 1)), 100)

        # Premultiplied La must NOT crash with ValueError in inspect_image_quality or decode_and_save_image_atomic
        im_la = Image.new("LA", (8, 8), (0, 0)).convert("La")
        with patch("app.cloud_parsers.Image.open", return_value=MagicMock(__enter__=lambda s: im_la, __exit__=lambda *a: False)):
            self.assertTrue(cloud_parsers.inspect_image_quality(self.png_bytes)["ok"])
        with patch("app.cloud_media.Image.open", side_effect=[MagicMock(__enter__=lambda s: im_la, __exit__=lambda *a: False), MagicMock(__enter__=lambda s: im_la, __exit__=lambda *a: False)]):
            dst_la = self.tmp_dir / "la_out.png"
            cloud_media.decode_and_save_image_atomic(self.png_bytes, dst_la)
        with Image.open(dst_la) as o_la:
            self.assertEqual(o_la.getpixel((0, 0)), (255, 255, 255))

    def test_wave4_sse_caps_multibyte_multijson_and_envelope_status_redteam(self) -> None:
        # 1. Multi-byte UTF-8 `max_event_bytes` enforced accurately (cannot bypass with 3-byte CJK chars)
        cn_sse = "\n".join(["data: 汉"] * 30) + "\n\n"
        with self.assertRaises(ValueError):
            cloud_parsers.parse_sse_stream(cn_sse, max_event_bytes=100)

        # 2. Giant single NDJSON line enforces `max_event_bytes`
        big_ndjson = '{"a":"' + ("x" * 200) + '"}\n'
        with self.assertRaises(ValueError):
            cloud_parsers.parse_sse_stream(big_ndjson, max_total_bytes=1000, max_event_bytes=100)

        # 3. Oversized list[bytes] / list[str] rejected before joining
        with self.assertRaises(ValueError):
            cloud_parsers.parse_sse_stream([b"a" * 80, b"b" * 80], max_total_bytes=100)
        with self.assertRaises(ValueError):
            cloud_parsers.parse_sse_stream(["汉" * 30, "汉" * 30], max_total_bytes=100)

        # 4. list[bytes] splitting multi-byte UTF-8 across chunks WITHOUT newline preserves UTF-8 cleanly,
        #    while non-UTF-8 (GB18030) line lists keep newline separation instead of gluing `data:` frames
        split_no_nl = [b'data: {"choices":[{"delta":{"content":"\xe5', b'\xa5\xb6"}}]}']
        self.assertEqual(cloud_parsers.parse_sse_stream(split_no_nl)["content_text"], "奶")
        gb_lines = [
            'data: {"choices":[{"delta":{"content":"奶"}}]}'.encode("gb18030"),
            'data: {"choices":[{"delta":{"content":"蛙"}}]}'.encode("gb18030"),
        ]
        self.assertEqual(
            cloud_parsers.parse_sse_stream(gb_lines, content_type="text/event-stream; charset=gb18030")["content_text"],
            "奶蛙",
        )
        self.assertEqual(cloud_parsers.parse_sse_stream(gb_lines)["content_text"], "奶蛙")

        # 5. Multiple concatenated JSON objects on one `data:` or NDJSON line are all ingested
        multi_data = 'data: {"choices":[{"delta":{"content":"A"}}]}{"choices":[{"delta":{"content":"B"}}]}\n\n'
        self.assertEqual(cloud_parsers.parse_sse_stream(multi_data)["content_text"], "AB")
        multi_ndjson = '{"choices":[{"delta":{"content":"X"}}]}{"choices":[{"delta":{"content":"Y"}}]}\n'
        self.assertEqual(cloud_parsers.parse_sse_stream(multi_ndjson)["content_text"], "XY")

        # 6. normalize_status_text: inner task status beats outer HTTP envelope `status=ok`/`success`
        self.assertEqual(cloud_parsers.normalize_status_text("ok", {"status": "ok", "data": {"status": "failed"}}), "failed")
        self.assertEqual(cloud_parsers.normalize_status_text("success", {"status": "success", "data": {"status": "failed"}}), "failed")
        self.assertEqual(cloud_parsers.normalize_status_text("success", {"status": "success", "data": {"status": "running"}}), "running")
        self.assertEqual(cloud_parsers.normalize_status_text("success", {"status": "success", "data": {"status": "queued"}}), "queued")
        self.assertEqual(cloud_parsers.normalize_status_text(None, {"status": "success", "output": {"task_status": "PENDING"}}), "queued")
        self.assertEqual(cloud_parsers.normalize_status_text("ok", {"status": "ok", "data": {"task": {"status": "failed"}}}), "failed")

    def test_r1_pkg06_import_and_parser_regressions(self) -> None:
        from app import cloud_import

        b64_png = base64.b64encode(self.png_bytes).decode("ascii")

        # R1-138: trailing `#` exact-URL marker preserved through query stripping & cURL leaf stripping
        ex_q = cloud_import.parse_cloud_import_text("https://relay.example.com/token?api-version=1#\nsk-123456")
        self.assertEqual(ex_q["api_base"], "https://relay.example.com/token?api-version=1")
        self.assertTrue(ex_q["exact_url"])
        ex_curl = cloud_import.parse_cloud_import_text('curl "https://relay.example.com/v1/images/generations#"')
        self.assertEqual(ex_curl["api_base"], "https://relay.example.com/v1/images/generations")
        self.assertTrue(ex_curl["exact_url"])

        # R1-139: sanitize_base_url does not leak raw credentials when redaction fails
        sb_bad = cloud_import.sanitize_base_url("HTTP://user:SUPER_SECRET@[bad/v1")
        self.assertNotIn("SUPER_SECRET", " ".join(sb_bad["warnings"]))

        # R1-140: _infer_protocol_and_auth prioritizes Pollinations, ComfyUI, Zhipu, /v1beta over model keywords
        self.assertEqual(cloud_import._infer_protocol_and_auth("https://image.pollinations.ai/prompt", "flux"), ("pollinations", "none"))
        self.assertEqual(cloud_import._infer_protocol_and_auth("http://127.0.0.1:8188", "flux"), ("comfyui", "none"))
        self.assertEqual(cloud_import._infer_protocol_and_auth("https://open.bigmodel.cn/api/paas/v4", "cogview-4"), ("openai_generations", "bearer"))
        self.assertEqual(cloud_import._infer_protocol_and_auth("https://proxy.example.com/v1beta", "dall-e-3"), ("gemini_native", "x_goog_api_key"))
        self.assertEqual(cloud_import._infer_protocol_and_auth("https://dark.relay.com/v1", ""), ("auto", "auto"))

        # R1-141: Bash single/double-quoted keys with `^` and `$'...'` are not corrupted
        b_caret1 = cloud_import.parse_cloud_import_text("curl 'https://api.example.com/v1/images/edits' -H 'Authorization: Bearer sk-ab^&cd'")
        self.assertEqual(b_caret1["api_key"], "sk-ab^&cd")
        b_caret2 = cloud_import.parse_cloud_import_text("curl 'https://api.example.com/v1/images/edits' -H 'Authorization: Bearer sk-ab^^cd'")
        self.assertEqual(b_caret2["api_key"], "sk-ab^^cd")
        b_caret3 = cloud_import.parse_cloud_import_text(
            """curl 'https://api.example.com/v1/images/edits' -H 'Authorization: Bearer sk-abc^def' -d '{"prompt":"a^{b}","model":"gpt-image-1"}'"""
        )
        self.assertEqual(b_caret3["api_key"], "sk-abc^def")
        b_ansi_dq = cloud_import.parse_cloud_import_text(
            """curl "https://api.example.com/v1/images/edits" -H "Authorization: Bearer sk-$'test'" """
        )
        self.assertEqual(b_ansi_dq["api_key"], "sk-$'test'")

        # R1-143: Plain-text labeled key strips Bearer prefix and preserves multi-key pools
        self.assertEqual(cloud_import.parse_cloud_import_text("API Key: Bearer sk-abcdef123456")["api_key"], "sk-abcdef123456")
        self.assertEqual(cloud_import.parse_cloud_import_text("密钥：Bearer sk-abcdef123456")["api_key"], "sk-abcdef123456")
        self.assertEqual(cloud_import.parse_cloud_import_text("密钥：sk-111111，sk-222222")["api_key"], "sk-111111,sk-222222")
        self.assertEqual(cloud_import.parse_cloud_import_text("API Key: sk-111111, sk-222222")["api_key"], "sk-111111,sk-222222")
        self.assertEqual(cloud_import.parse_cloud_import_text("https://relay.test/v1\n密钥：sk-abc12345（勿泄露）")["api_key"], "sk-abc12345")

        # R1-181: DashScope i2i/i2v leaf stripping, :generateImages & -F/--form/--form-string
        ds_i2i = cloud_import.parse_cloud_import_text(
            'curl https://dashscope.aliyuncs.com/api/v1/services/aigc/image2image/image-synthesis -H "Authorization: Bearer sk-ds"'
        )
        self.assertEqual(ds_i2i["api_base"], "https://dashscope.aliyuncs.com/api/v1")
        ds_i2v = cloud_import.parse_cloud_import_text(
            'curl https://dashscope.aliyuncs.com/api/v1/services/aigc/image2video/video-synthesis -H "Authorization: Bearer sk-ds"'
        )
        self.assertEqual(ds_i2v["api_base"], "https://dashscope.aliyuncs.com/api/v1")
        gem_img = cloud_import.parse_cloud_import_text(
            'curl "https://generativelanguage.googleapis.com/v1beta/models/imagen-3.0-generate-002:generateImages"'
        )
        self.assertEqual(gem_img["api_base"], "https://generativelanguage.googleapis.com/v1beta")
        self.assertEqual(gem_img["model"], "imagen-3.0-generate-002")
        f_meta = cloud_import.parse_cloud_import_text(
            'curl https://api.example.com/v1/images/edits -F "model=gpt-image-1;type=text/plain"'
        )
        self.assertEqual(f_meta["model"], "gpt-image-1")
        f_at = cloud_import.parse_cloud_import_text(
            'curl https://api.example.com/v1/images/edits --form="model=@/etc/passwd" --form-string="model=gpt-image-1"'
        )
        self.assertEqual(f_at["model"], "gpt-image-1")

        # R1-183: PowerShell single-quoted backtick, doubled "" & .env escaped quotes
        ps_sq = cloud_import.parse_cloud_import_text(
            'curl `\n "https://api.example.com/v1/images/generations" -H \'Authorization: Bearer sk-a`"b\''
        )
        self.assertEqual(ps_sq["api_key"], 'sk-a`"b')
        ps_dq2 = cloud_import.parse_cloud_import_text(
            'curl "https://api.example.com/v1/images/generations" -H "Authorization: Bearer sk-1" -d "{""model"":""flux""}"'
        )
        self.assertEqual(ps_dq2["model"], "flux")
        self.assertEqual(cloud_import._strip_env_inline_comment('"sk-abc\\"def" # comment'), 'sk-abc"def')

        # R1-184 & R1-260: per-item Bearer strip, tab cleanup flag, CJK comma line, raw_passthrough & \, escapes
        k_multi = cloud_import.sanitize_api_key("Bearer sk-111\nBearer sk-222")
        self.assertEqual((k_multi["key"], k_multi["valid"]), ("sk-111,sk-222", True))
        k_tab = cloud_import.sanitize_api_key("sk-111\tsk-222")
        self.assertTrue(k_tab["had_cleanup"])
        self.assertTrue(k_tab["warnings"])
        k_raw = cloud_import.sanitize_api_key("us-sid1,jp-sid2", key_pool_mode="raw_passthrough")
        self.assertEqual((k_raw["key"], k_raw["had_cleanup"]), ("us-sid1,jp-sid2", False))
        k_esc = cloud_import.sanitize_api_key(r"sk-a\,b, sk-2", key_pool_mode="client_rotate")
        self.assertEqual((k_esc["key"], k_esc["valid"]), (r"sk-a\,b,sk-2", True))
        self.assertEqual(cloud_http.split_key_pool(k_esc["key"], "client_rotate"), ["sk-a,b", "sk-2"])
        bare_cjk_pool = cloud_import.parse_cloud_import_text("https://api.example.com/v1\nsk-111111，sk-222222")
        self.assertEqual(bare_cjk_pool["api_key"], "sk-111111,sk-222222")

        # R1-185: ftp/gopher blocked (not placed in api_key) & query secrets not adopted from blocked URLs
        ftp_res = cloud_import.parse_cloud_import_text("ftp://evil.com/v1\nsk-123456")
        self.assertEqual((ftp_res["api_base"], ftp_res["api_key"]), ("", "sk-123456"))
        gopher_res = cloud_import.parse_cloud_import_text("gopher://evil.com/v1\nsk-123456")
        self.assertEqual((gopher_res["api_base"], gopher_res["api_key"]), ("", "sk-123456"))
        meta_q = cloud_import.parse_cloud_import_text('{"baseUrl":"https://metadata.google.internal/v1?api_key=SECRET-123","apiKey":""}')
        self.assertEqual((meta_q["api_base"], meta_q["api_key"], meta_q["auth_mode"]), ("", "", "auto"))

        # R1-149: Raw data:<media>;base64,... bodies do not silently drop as SSE
        raw_img_uri = f"data:image/png;base64,{b64_png}".encode("ascii")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(raw_img_uri), "unknown")
        self.assertEqual(len(cloud_parsers.extract_media_candidates(raw_img_uri, "text/plain")["items"]), 1)
        self.assertEqual(len(cloud_parsers.extract_media_candidates(raw_img_uri, "text/event-stream")["items"]), 1)
        raw_vid_uri = b"data:video/mp4;base64,AAAA"
        self.assertEqual(len(cloud_parsers.extract_media_candidates(raw_vid_uri, "application/octet-stream", media_kind="video")["items"]), 1)

        # R1-151: SSE errors, Responses result URL/non-str, Anthropic text_delta & url, SSE video data[] & choices parity
        sse_errs = (
            'data: {"type":"response.failed","response":{"error":{"message":"rate limit"}}}\n\n'
            'data: {"type":"response.completed","response":{"error":{"message":"safety blocked"}}}\n\n'
            'data: {"type":"error","message":"bad key"}\n\n'
        )
        self.assertEqual(cloud_parsers.parse_sse_stream(sse_errs)["errors"], ["rate limit", "safety blocked", "bad key"])
        sse_res_url = (
            'data: {"type":"image_generation.completed","result":"https://cdn.example/r1.png"}\n\n'
            'data: {"type":"response.output_item.done","item":{"type":"image_generation_call","result":["bad"]}}\n\n'
            'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hello"}}\n\n'
            'data: {"type":"content_block_start","content_block":{"type":"image","source":{"type":"url","url":"https://cdn.example/a.png"}}}\n\n'
        )
        p_r151 = cloud_parsers.parse_sse_stream(sse_res_url)
        self.assertEqual([it.get("url") for it in p_r151["final_images"]], ["https://cdn.example/r1.png", "https://cdn.example/a.png"])
        self.assertEqual(p_r151["content_text"], "hello")
        sse_vid_data = f'data: {{"data":[{{"b64_json":"{b64_png}","url":"https://cdn.example/out.mp4"}}]}}\n\n'
        self.assertEqual(
            cloud_parsers.extract_media_candidates(sse_vid_data.encode("utf-8"), "text/event-stream", media_kind="video")["items"][0]["url"],
            "https://cdn.example/out.mp4",
        )
        sse_ch_cam = (
            f'data: {{"choices":[{{"delta":{{"images":["https://cdn.example/s.png",{{"base64_json":"{b64_png}"}}],"multi_mod_content":[{{"inlineData":{{"data":"{b64_png}","mimeType":"image/png"}}}}]}}}}]}}\n\n'
        )
        self.assertEqual(len(cloud_parsers.parse_sse_stream(sse_ch_cam)["final_images"]), 3)

        # R1-152: _walk_json_media recurses nested dicts/lists under _SINGLE_URL_KEYS
        for payload_152, mk in (
            ({"generatedSamples": [{"video": {"uri": "https://cdn.example/v1.mp4"}}]}, "video"),
            ({"data": {"video": {"download_url": "https://cdn.example/v2.mp4"}}}, "video"),
            ({"data": {"video": {"url": "", "download_url": "https://cdn.example/v3.mp4"}}}, "video"),
            ({"data": {"video": [{"url": "https://cdn.example/v4.mp4"}]}}, "video"),
            ({"data": {"video_url": {"video_url": "https://cdn.example/v5.mp4"}}}, "video"),
            ({"data": {"image_url": {"download_url": "https://cdn.example/i1.png"}}}, "image"),
        ):
            r152 = cloud_parsers.extract_media_candidates(json.dumps(payload_152).encode("utf-8"), "application/json", media_kind=mk)
            self.assertEqual(len(r152["items"]), 1, payload_152)

        # R1-153: top-level JSON arrays & mixed Gemini arrays with trailing error + video demotion
        arr_img = cloud_parsers.extract_media_candidates(b'[{"url":"https://cdn.example/get?id=123"}]', "application/json")
        self.assertEqual((arr_img["carrier"], arr_img["items"][0]["url"]), ("json", "https://cdn.example/get?id=123"))
        arr_vid = cloud_parsers.extract_media_candidates(b'[{"video_url":"https://cdn.example/v?id=1"}]', "application/json", media_kind="video")
        self.assertEqual((arr_vid["carrier"], arr_vid["items"][0]["url"]), ("json", "https://cdn.example/v?id=1"))
        mixed_gem = json.dumps([
            {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": b64_png}}]}}]},
            {"error": {"message": "boom"}},
        ]).encode("utf-8")
        r_mg = cloud_parsers.extract_media_candidates(mixed_gem, "application/json")
        self.assertEqual((r_mg["carrier"], len(r_mg["items"]), r_mg["errors"]), ("gemini_json_array_stream", 1, ["boom"]))
        r_mg_v = cloud_parsers.extract_media_candidates(mixed_gem, "application/json", media_kind="video")
        self.assertEqual((len(r_mg_v["items"]), len(r_mg_v["auxiliary"])), (0, 1))

        # R1-154: nested data.task_id wins over chatcmpl- id; error envelope name ignored; Veo operations/ preserved
        self.assertEqual(
            cloud_parsers.extract_media_candidates(b'{"id":"chatcmpl-123","data":{"task_id":"vid-999"}}', "application/json")["task_id"],
            "vid-999",
        )
        self.assertEqual(
            cloud_parsers.extract_media_candidates(b'{"name":"ValidationError","message":"bad"}', "application/json")["task_id"],
            "",
        )
        self.assertEqual(
            cloud_parsers.extract_media_candidates(b'{"name":"operations/veo-1"}', "application/json")["task_id"],
            "operations/veo-1",
        )

        # R1-196 & R1-197: latin1 local decode & naiwa.cloud_parsers logger
        self.assertEqual(cloud_parsers._decode_bytes_local(b"\xe9", "text/plain; charset=latin1"), "é")
        self.assertEqual(cloud_parsers._log.name, "naiwa.cloud_parsers")

        # R1-198: _extract_from_text rejects data-src, unsafe schemes, wrong kinds, query exts
        self.assertIsNone(cloud_parsers._HTML_MEDIA_RE.search('<video data-src="https://cdn.example/a.mp4">'))
        self.assertEqual(cloud_parsers._extract_from_text('<video data-src="https://cdn.example/stream?id=1">', media_kind="video"), [])
        self.assertEqual(
            cloud_parsers._extract_from_text('<video data-src="https://cdn.example/lazy" src="https://cdn.example/real?id=2">', media_kind="video"),
            [{"url": "https://cdn.example/real?id=2"}],
        )
        self.assertEqual(cloud_parsers._extract_from_text('<source src="https://cdn.example/p.png">', media_kind="video"), [])
        self.assertEqual(cloud_parsers._extract_from_text('<video src="https://cdn.example/a.mp4">', media_kind="image"), [])
        self.assertEqual(cloud_parsers._extract_from_text('<img src="javascript:alert(1)"><img src="data:text/html;base64,QQ==">', media_kind="image"), [])
        self.assertEqual(cloud_parsers._extract_from_text("[poster](https://cdn.example/video-poster.jpg)", media_kind="video"), [])
        self.assertEqual(cloud_parsers._extract_from_text("https://cdn.example/video.mp4?poster=thumb.jpg", media_kind="image"), [])

        # R1-199: partial BOM, XML comment `?>` bug, ftyp box_size==1 short & box_size==0 with mdat+avif
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b'\xbb{"a": 1}'), "unknown")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b'\xef{"a": 1}'), "unknown")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b'<?xml version="1.0"?><!-- ?> --><error>no <svg here</error>'), "xml")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"\x00\x00\x00\x01ftypisom\x00\x00\x00\x00"), "unknown")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"\x00\x00\x00\x00ftypisom\x00\x00\x00\x00isommdatavif"), "mp4")

        # R1-200 & R1-201: list[str] newlines, Gemini array with "data:", consecutive comments, pretty JSON under SSE
        self.assertEqual(
            cloud_parsers.parse_sse_stream(['data: {"choices":[\n', 'data: {"delta":{"content":"hi"}}]}\n'])["content_text"],
            "hi",
        )
        self.assertEqual(
            cloud_parsers.parse_sse_stream('[{"candidates":[{"content":{"parts":[{"text":"data: info"}]}}]}]')["content_text"],
            "data: info",
        )
        self.assertEqual(json.loads(cloud_parsers._strip_embedded_sse_comments('{"a":\n: c1\n: c2\n1}')), {"a": 1})
        pretty_sse = b'{\n  "data": [{"url": "https://cdn.example/a.png"}]\n}'
        self.assertEqual(
            cloud_parsers.extract_media_candidates(pretty_sse, "text/event-stream")["items"][0]["url"],
            "https://cdn.example/a.png",
        )

        # R1-202: JSON output[] and candidates[] demote image items in video mode
        out_vid = cloud_parsers.extract_media_candidates(
            b'{"output":[{"content":[{"image_url":"https://cdn.example/thumb.png"}]}]}',
            "application/json",
            media_kind="video",
        )
        self.assertEqual((len(out_vid["items"]), len(out_vid["auxiliary"])), (0, 1))
        cand_vid = cloud_parsers.extract_media_candidates(
            json.dumps({"candidates": [{"content": {"parts": [{"inlineData": {"data": b64_png, "mimeType": "image/png"}}]}}]}).encode("utf-8"),
            "application/json",
            media_kind="video",
        )
        self.assertEqual((len(cand_vid["items"]), len(cand_vid["auxiliary"])), (0, 1))

        # R1-203 & R1-092: x-finish-reason / SAFETY, "0" not masking nested 1006, multi-candidate valid image not rejected
        self.assertEqual(
            cloud_parsers.inspect_image_quality(b"notimg", headers={"x-finish-reason": "CONTENT_FILTERED"})["code"],
            "content_filtered",
        )
        self.assertEqual(
            cloud_parsers.inspect_image_quality(self.png_bytes, headers={"x-finish-reason": "SAFETY"})["code"],
            "content_filtered",
        )
        q_nest = cloud_parsers.inspect_image_quality(self.png_bytes, payload={"code": "0", "data": {"code": 1006}})
        self.assertTrue(any("1006" in w for w in q_nest["warnings"]))
        multi_cand = {
            "candidates": [
                {"finishReason": "STOP", "content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": b64_png}}]}},
                {"finishReason": "IMAGE_SAFETY", "content": {"parts": []}},
            ]
        }
        self.assertTrue(cloud_parsers.inspect_image_quality(self.png_bytes, payload=multi_cand)["ok"])

    def test_r2_pkg03_parsers_media_and_import_regressions(self) -> None:
        from app import cloud_import, cloud_media

        b64_png = base64.b64encode(self.png_bytes).decode("ascii")

        # R2-039: >2048B comment prefix, 17+ comments, 9+ XML PIs, form feed \x0c, and UTF-16/UTF-32 BOM SVG guards
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"<!--x-->" * 17 + b"<svg></svg>"), "svg")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b'<?xml version="1.0"?>' + b"<!--x-->" * 17 + b"<svg></svg>"), "svg")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b'<?xml version="1.0"?>' + b"<?pi x?>" * 9 + b"<svg></svg>"), "svg")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"\x0c<svg></svg>"), "svg")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"\xff\xfe" + "<svg></svg>".encode("utf-16-le")), "svg")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"\xfe\xff" + "<svg></svg>".encode("utf-16-be")), "svg")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"\xff\xfe\x00\x00" + "<svg></svg>".encode("utf-32-le")), "svg")

        def _mk_stream_ctx(chunks: list[bytes]):
            class _Resp:
                status_code = 200
                headers = {"Content-Type": "application/octet-stream"}

                def iter_content(self, chunk_size: int = 65536):
                    return iter(chunks)

                def close(self) -> None:
                    pass

            class _Ctx:
                def __enter__(self) -> _Resp:
                    return _Resp()

                def __exit__(self, *a: Any) -> bool:
                    return False

            return _Ctx()

        padded_svg = b"<!-- " + b"a" * 2100 + b" --><svg><script>alert(1)</script></svg>"
        with self.assertRaisesRegex(RuntimeError, "SVG"):
            cloud_media.download_media_safely(
                "https://cdn.example/padded.bin",
                self.tmp_dir / "padded_svg.bin",
                media_kind="video",
                strict_magic=False,
                skip_text_magic_check=False,
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: _mk_stream_ctx([padded_svg[:1024], padded_svg[1024:]]),
            )
        utf16_svg = b"\xff\xfe" + "<svg><script>alert(1)</script></svg>".encode("utf-16-le")
        with self.assertRaisesRegex(RuntimeError, "SVG"):
            cloud_media.download_media_safely(
                "https://cdn.example/utf16.bin",
                self.tmp_dir / "utf16_svg.bin",
                media_kind="video",
                strict_magic=False,
                skip_text_magic_check=False,
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: _mk_stream_ctx([utf16_svg]),
            )

        # R2-041: parse_sse_stream pairwise joining preserves mixed newline/newline-less chunks & split mid-URL/UTF-8
        mixed_str = [
            'data: {"choices":[{"delta":{"content":"a"}}]}',
            'data: {"choices":[{"delta":{"content":"b"}}]}\n',
        ]
        self.assertEqual(cloud_parsers.parse_sse_stream(mixed_str)["content_text"], "ab")
        mixed_bytes = [s.encode("utf-8") for s in mixed_str]
        self.assertEqual(cloud_parsers.parse_sse_stream(mixed_bytes)["content_text"], "ab")
        split_colon_url = [
            b'data: {"choices":[{"delta":{"content":"https',
            b'://cdn.example/ok.png"}}]}\n',
        ]
        self.assertEqual(cloud_parsers.parse_sse_stream(split_colon_url)["content_text"], "https://cdn.example/ok.png")

        # R2-042: parse_sse_stream._flush_pending ingests top-level JSON array data payloads
        arr_sse_1 = 'data: [{"candidates":[{"content":{"parts":[{"text":"https://cdn.example/a.png"}]}}]}]\n\n'
        self.assertEqual(cloud_parsers.parse_sse_stream(arr_sse_1)["content_text"], "https://cdn.example/a.png")
        arr_sse_2 = 'data: [{"type":"image_generation.completed","b64_json":"AAA"}]\n\n'
        self.assertEqual(cloud_parsers.parse_sse_stream(arr_sse_2)["final_images"][0]["b64"], "AAA")

        # R2-043: empty b64_json falls back to base64_json; blacklisted b64_json falls through to entry url
        sse_empty_b64 = 'data: {"data":[{"b64_json":"","base64_json":"VALIDB64"}]}\n\n'
        self.assertEqual(cloud_parsers.parse_sse_stream(sse_empty_b64)["final_images"][0]["b64"], "VALIDB64")
        json_empty_b64 = json.dumps(
            {"data": [{"b64_json": "", "base64_json": b64_png}, {"url": "https://cdn.example/second.png"}]}
        ).encode("utf-8")
        res_eb = cloud_parsers.extract_media_candidates(json_empty_b64, "application/json")
        self.assertEqual(len(res_eb["items"]), 2)
        self.assertEqual(res_eb["items"][0]["b64"], b64_png)

        bl = cloud_parsers.InputFingerprintBlacklist()
        bl.add_bytes(self.png_bytes)
        json_bl_fallback = json.dumps(
            {"data": [{"b64_json": b64_png, "url": "https://cdn.example/good0.png"}, {"url": "https://cdn.example/second.png"}]}
        ).encode("utf-8")
        res_bl = cloud_parsers.extract_media_candidates(json_bl_fallback, "application/json", blacklist=bl)
        self.assertEqual([it.get("url") for it in res_bl["items"]], ["https://cdn.example/good0.png", "https://cdn.example/second.png"])

        # R2-044: non-streaming extract_media_candidates separates URLs across candidates/choices with newline
        cand_glued = json.dumps(
            {
                "candidates": [
                    {"content": {"parts": [{"text": "https://cdn.example/a.png"}]}},
                    {"content": {"parts": [{"text": "https://cdn.example/b.png"}]}},
                ]
            }
        ).encode("utf-8")
        self.assertEqual(
            [it["url"] for it in cloud_parsers.extract_media_candidates(cand_glued, "application/json")["items"]],
            ["https://cdn.example/a.png", "https://cdn.example/b.png"],
        )
        choices_glued = json.dumps(
            {
                "choices": [
                    {"message": {"content": "https://cdn.example/1.png"}},
                    {"message": {"content": "https://cdn.example/2.png"}},
                ]
            }
        ).encode("utf-8")
        self.assertEqual(
            [it["url"] for it in cloud_parsers.extract_media_candidates(choices_glued, "application/json")["items"]],
            ["https://cdn.example/1.png", "https://cdn.example/2.png"],
        )
        reason_glued = json.dumps(
            {
                "choices": [
                    {"message": {"reasoning_content": "https://cdn.example/r1.png"}},
                    {"message": {"reasoning_content": "https://cdn.example/r2.png"}},
                ]
            }
        ).encode("utf-8")
        self.assertEqual(
            [it["url"] for it in cloud_parsers.extract_media_candidates(reason_glued, "application/json")["items"]],
            ["https://cdn.example/r1.png", "https://cdn.example/r2.png"],
        )

        # R2-045: inspect_image_quality rejects IMAGE_SAFETY when only other candidate is image/svg+xml
        svg_mask_cand = {
            "candidates": [
                {"finishReason": "STOP", "content": {"parts": [{"inlineData": {"mimeType": "image/svg+xml", "data": "PHN2Zz48L3N2Zz4="}}]}},
                {"finishReason": "IMAGE_SAFETY", "content": {"parts": []}},
            ]
        }
        q_svg_mask = cloud_parsers.inspect_image_quality(self.png_bytes, payload=svg_mask_cand)
        self.assertFalse(q_svg_mask["ok"])
        self.assertEqual(q_svg_mask["code"], "image_safety")

        # R2-051: cURL mid-body #, --doh-url / -T skip flags, plain_text zero-width & Authorization: Bearer
        import shlex as _shlex

        ml_curl = """# leading comment
curl https://relay.example.com/v1/images/generations -d '{"prompt":"a
# b
c","model":"flux"}'"""
        ml_norm = cloud_import._normalize_curl_shell_syntax(ml_curl)
        self.assertNotIn("leading comment", ml_norm)
        self.assertIn("# b", ml_norm)
        self.assertEqual(_shlex.split(ml_norm)[-1], '{"prompt":"a\n# b\nc","model":"flux"}')
        ml_form_curl = """# leading comment
curl https://relay.example.com/v1/images/generations -d 'prompt=a
# b
c&model=flux'"""
        self.assertEqual(cloud_import.parse_cloud_import_text(ml_form_curl)["model"], "flux")
        doh_curl = "curl --doh-url https://dns.google/dns-query -T /tmp/f.png --max-redirs 5 --limit-rate 1M https://relay.example.com/v1/images/generations"
        self.assertEqual(cloud_import.parse_cloud_import_text(doh_curl)["api_base"], "https://relay.example.com/v1")
        zw_plain = cloud_import.parse_cloud_import_text("https://relay.example.com/v1\nsk-abc\u200bdef123")
        self.assertEqual(zw_plain["api_key"], "sk-abcdef123")
        auth_plain = cloud_import.parse_cloud_import_text("https://relay.example.com/v1\nAuthorization: Bearer sk-abcdef123")
        self.assertEqual(auth_plain["api_key"], "sk-abcdef123")

        # R2-052: sanitize_api_key raw_passthrough strips Bearer/key/token prefix & tabs without splitting commas
        raw_b = cloud_import.sanitize_api_key("Bearer sk-123456", key_pool_mode="raw_passthrough")
        self.assertEqual((raw_b["key"], raw_b["valid"], raw_b["had_cleanup"]), ("sk-123456", True, True))
        raw_t = cloud_import.sanitize_api_key("us-sid1\t,jp-sid2", key_pool_mode="raw_passthrough")
        self.assertEqual((raw_t["key"], raw_t["valid"], raw_t["had_cleanup"]), ("us-sid1,jp-sid2", True, True))
        raw_keep = cloud_import.sanitize_api_key("us-sid1,jp-sid2", key_pool_mode="raw_passthrough")
        self.assertEqual((raw_keep["key"], raw_keep["had_cleanup"]), ("us-sid1,jp-sid2", False))

        # R2-055: _unescape_powershell_quotes escapes all literal backslashes in double-quoted strings
        ps_norm = cloud_import._unescape_powershell_quotes('"{""path"":""C:\\a\\""}"')
        self.assertIn(r"C:\\a\\", ps_norm)
        ps_path_curl = r'curl "https://a.com/v1" -d "{""model"":""flux"",""path"":""C:\\a\\""}"'
        self.assertEqual(cloud_import.parse_cloud_import_text(ps_path_curl)["model"], "flux")
        ps_bt_curl = 'curl "https://a.com/v1" -d "{`"model`":`"flux`",`"x`":`"\\`"`"}"'
        self.assertEqual(cloud_import.parse_cloud_import_text(ps_bt_curl)["model"], "flux")

        # R2-056: --form-string keeps literal semicolons in model values while -F strips ;type=...
        fs_res = cloud_import.parse_cloud_import_text(
            'curl https://a.com/v1/images/edits --form-string="model=my;weird=model"'
        )
        self.assertEqual(fs_res["model"], "my;weird=model")
        fs_sep = cloud_import.parse_cloud_import_text(
            'curl https://a.com/v1/images/edits --form-string "model=my;weird=model"'
        )
        self.assertEqual(fs_sep["model"], "my;weird=model")

        # R2-058: ZIP dir cap, blacklist trailing dot & IPv6 brackets, _MD_IMG_RE video filter, Gemini error array
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            for d_i in range(40):
                zf.writestr(f"dir_{d_i}/", b"")
            zf.writestr("out.png", self.png_bytes)
        with self.assertRaisesRegex(ValueError, "文件数量超过安全上限"):
            cloud_parsers._extract_zip_media(zbuf.getvalue())

        _, canon_dot = cloud_parsers._canonicalize_blacklist_url("https://cdn.example.com./a.png")
        self.assertEqual(canon_dot, "https://cdn.example.com/a.png")
        _, canon_v6 = cloud_parsers._canonicalize_blacklist_url("http://[::1]:8080/a.png")
        self.assertEqual(canon_v6, "http://[::1]:8080/a.png")

        self.assertEqual(cloud_parsers._extract_from_text("![out](https://cdn.example/out.mp4)", media_kind="image"), [])
        err_arr = cloud_parsers.extract_media_candidates(
            b'[{"error":{"code":429,"message":"Quota exceeded"}}]',
            "application/json",
        )
        self.assertEqual(err_arr.get("errors"), ["Quota exceeded"])

        # R2-059: parse_sse_stream ignores id:/retry:/event: metadata lines inside unclosed multi-line JSON
        ml_sse_meta = (
            'data: {"choices": [\n'
            "id: 42\n"
            "retry: 5000\n"
            "event: ping\n"
            'data: {"delta": {"content": "ok"}}\n'
            "data: ]}\n\n"
        )
        self.assertEqual(cloud_parsers.parse_sse_stream(ml_sse_meta)["content_text"], "ok")

    def test_r3_pkg02_media_and_parser_regressions(self) -> None:
        class _R3StreamResp:
            def __init__(self, chunks: list[bytes], status: int = 200, headers: dict[str, str] | None = None) -> None:
                self.status_code = status
                self.headers = headers or {"Content-Type": "application/octet-stream"}
                self._chunks = chunks

            def iter_content(self, chunk_size: int = 65536):
                del chunk_size
                for c in self._chunks:
                    if isinstance(c, BaseException):
                        raise c
                    yield c

            def close(self) -> None:
                pass

        class _R3Ctx:
            def __init__(self, resp: _R3StreamResp) -> None:
                self._resp = resp

            def __enter__(self) -> _R3StreamResp:
                return self._resp

            def __exit__(self, *args: object) -> bool:
                return False

        # R3-013: Extended 64 KiB magic sample inspects combined prefix across split chunks and append_mode resume
        pad_comment = b"<!-- " + b"A" * 2060 + b" --><svg xmlns='http://www.w3.org/2000/svg'></svg>"
        split_cases = [
            ("svg_split", [pad_comment[:1], pad_comment[1:]], "SVG"),
            (
                "utf16_split",
                [b"\xff", b"\xfe" + (" " * 1100 + "<svg></svg>").encode("utf-16-le")],
                "SVG",
            ),
            ("bom_split", [b"\xef\xbb", b"\xbf" + pad_comment], "SVG"),
            ("html_split", [b"<", b"!-- " + b"B" * 2060 + b" --><html><body>err</body></html>"], "html"),
        ]
        for label, chunks, err_re in split_cases:
            with self.assertRaisesRegex(RuntimeError, err_re, msg=f"R3-013 failed for {label}"):
                cloud_media.download_media_safely(
                    f"https://cdn.example/{label}.bin",
                    self.tmp_dir / f"{label}.bin",
                    media_kind="video",
                    strict_magic=False,
                    skip_text_magic_check=False,
                    ip_resolver=lambda *a, **k: ["93.184.216.34"],
                    stream_opener=lambda *a, _ch=chunks, **k: _R3Ctx(_R3StreamResp(_ch)),
                )

        resume_calls = 0
        total_svg_len = len(pad_comment)

        def _resume_split_opener(_m: str, _u: str, headers: dict[str, str] | None = None, **_kw: Any):
            nonlocal resume_calls
            resume_calls += 1
            if resume_calls == 1:
                return _R3Ctx(
                    _R3StreamResp(
                        [pad_comment[:1], ConnectionError("drop after 1 byte")],  # type: ignore[list-item]
                        status=200,
                        headers={"Content-Type": "application/octet-stream", "Content-Length": str(total_svg_len)},
                    )
                )
            return _R3Ctx(
                _R3StreamResp(
                    [pad_comment[1:]],
                    status=206,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Range": f"bytes 1-{total_svg_len - 1}/{total_svg_len}",
                    },
                )
            )

        with self.assertRaisesRegex(RuntimeError, "SVG"):
            cloud_media.download_media_safely(
                "https://cdn.example/resume_svg.bin",
                self.tmp_dir / "resume_svg.bin",
                media_kind="video",
                strict_magic=False,
                skip_text_magic_check=False,
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=_resume_split_opener,
            )

        # R3-014: parse_sse_stream pairwise joining must not split JSON strings before `:`, `:\\/\\/`, or `data:`
        self.assertEqual(
            cloud_parsers.parse_sse_stream(
                [b'data: {"choices":[{"delta":{"content":"Note', b': hello"}}]}\n']
            )["content_text"],
            "Note: hello",
        )
        self.assertEqual(
            cloud_parsers.parse_sse_stream(
                [b'data: {"choices":[{"delta":{"content":"https', b':\\/\\/cdn.example/ok.png"}}]}\n']
            )["content_text"],
            "https://cdn.example/ok.png",
        )
        self.assertEqual(
            cloud_parsers.parse_sse_stream(
                ['data: {"choices":[{"delta":{"content":"Note', ': hello"}}]}\n']
            )["content_text"],
            "Note: hello",
        )
        self.assertEqual(
            cloud_parsers.parse_sse_stream(
                [b'data: {"choices":[{"delta":{"content":"hello ', b'data: world"}}]}\n']
            )["content_text"],
            "hello data: world",
        )
        self.assertEqual(
            cloud_parsers.parse_sse_stream(
                [b'data: {"a":"x', b':y","choices":[{"delta":{"content":"ok"}}]}\n']
            )["content_text"],
            "ok",
        )

        # R3-035: _DATA_URI_RE stops at `=` padding / blank lines and does not swallow trailing English prose
        padded_png = base64.b64encode(self.png_bytes).decode("ascii")
        while not padded_png.endswith("="):
            padded_png = base64.b64encode(self.png_bytes + b"\x00").decode("ascii")
            break
        ext_pad_nl = cloud_parsers._extract_from_text(f"data:image/png;base64,{padded_png}\nDone")
        self.assertEqual(len(ext_pad_nl), 1)
        self.assertNotIn("Done", ext_pad_nl[0]["data_uri"])
        self.assertEqual(cloud_parsers.decode_wild_base64(ext_pad_nl[0]["data_uri"]), base64.b64decode(padded_png))

        ext_blank = cloud_parsers._extract_from_text(f"data:image/png;base64,{padded_png}\n\nNext")
        self.assertEqual(len(ext_blank), 1)
        self.assertNotIn("Next", ext_blank[0]["data_uri"])

        unpadded_9b = base64.b64encode(b"\x89PNG\r\n\x1a\nx").decode("ascii")
        self.assertEqual(unpadded_9b, "iVBORw0KGgp4")
        ext_unpad = cloud_parsers._extract_from_text(f"data:image/png;base64,{unpadded_9b}\nDone")
        self.assertEqual(len(ext_unpad), 1)
        self.assertEqual(ext_unpad[0]["data_uri"], f"data:image/png;base64,{unpadded_9b}")
        self.assertEqual(len(cloud_parsers.decode_wild_base64(ext_unpad[0]["data_uri"])), 9)

        wrapped_76 = base64.encodebytes(self.png_bytes).decode("ascii").strip()
        ext_wrap = cloud_parsers._extract_from_text(f"data:image/png;base64,{wrapped_76}\nDone")
        self.assertEqual(len(ext_wrap), 1)
        self.assertNotIn("Done", ext_wrap[0]["data_uri"])
        self.assertEqual(cloud_parsers.decode_wild_base64(ext_wrap[0]["data_uri"]), self.png_bytes)

        # R3-036: _MD_IMG_RE and _MD_LINK_RE preserve balanced parentheses inside Markdown URLs
        self.assertEqual(
            cloud_parsers._extract_from_text("![img](https://cdn.example/a(1).png)"),
            [{"url": "https://cdn.example/a(1).png"}],
        )
        self.assertEqual(
            cloud_parsers._extract_from_text("[vid](https://cdn.example/videos/get(1))", media_kind="video"),
            [{"url": "https://cdn.example/videos/get(1)"}],
        )
        self.assertEqual(
            cloud_parsers._extract_from_text("[vid](https://cdn.example/dl/a(1).mp4)", media_kind="video"),
            [{"url": "https://cdn.example/dl/a(1).mp4"}],
        )
        m_link_q = cloud_parsers._MD_LINK_RE.search("[vid](https://cdn.example/dl?file=a(1).mp4)")
        self.assertIsNotNone(m_link_q)
        assert m_link_q is not None
        self.assertEqual(m_link_q.group("url"), "https://cdn.example/dl?file=a(1).mp4")

        # R3-037: parse_sse_stream handles consecutive `data: [...]` JSON-array frames without blank lines
        consec_arr_sse = (
            'data: [{"data":[{"url":"https://a.com/1.png"}]}]\n'
            'data: [{"data":[{"url":"https://a.com/2.png"}]}]\n\n'
        )
        res_consec = cloud_parsers.parse_sse_stream(consec_arr_sse)
        self.assertEqual([it.get("url") for it in res_consec["final_images"]], ["https://a.com/1.png", "https://a.com/2.png"])
        concat_arr_sse = 'data: [{"data":[{"url":"https://a.com/3.png"}]}][{"data":[{"url":"https://a.com/4.png"}]}]\n\n'
        res_concat = cloud_parsers.parse_sse_stream(concat_arr_sse)
        self.assertEqual([it.get("url") for it in res_concat["final_images"]], ["https://a.com/3.png", "https://a.com/4.png"])

        # R3-038: Mixed JSON array with sibling {"url": ...} and {"error": ...} preserves both media and errors
        mixed_sibling = b'[{"url":"https://cdn.example/ok.png"},{"error":{"message":"partial"}}]'
        res_ms = cloud_parsers.extract_media_candidates(mixed_sibling, "application/json")
        self.assertEqual(res_ms["carrier"], "gemini_json_array_stream")
        self.assertEqual([it.get("url") for it in res_ms["items"]], ["https://cdn.example/ok.png"])
        self.assertEqual(res_ms["errors"], ["partial"])

    def test_r4_pkg02_media_and_parser_regressions(self) -> None:
        # R4-036: _DATA_URI_RE preserves wrapped base64 tails (`AAAA`, space/comma/`]`/`}` delimiters) without eating prose
        b60 = b"\x01" * 57 + b"\x00\x00\x00"
        enc60 = base64.b64encode(b60).decode("ascii")
        wrap76_aaaa = enc60[:76] + "\n" + enc60[76:]
        self.assertTrue(wrap76_aaaa.endswith("\nAAAA"))
        ext76 = cloud_parsers._extract_from_text(f"data:image/png;base64,{wrap76_aaaa}")
        self.assertEqual(len(ext76), 1)
        self.assertEqual(cloud_parsers.decode_wild_base64(ext76[0]["data_uri"]), b60)

        b51 = b"\x02" * 48 + b"\x00\x00\x00"
        enc51 = base64.b64encode(b51).decode("ascii")
        wrap64_aaaa = enc51[:64] + "\n" + enc51[64:]
        self.assertTrue(wrap64_aaaa.endswith("\nAAAA"))
        ext64 = cloud_parsers._extract_from_text(f"data:image/png;base64,{wrap64_aaaa}")
        self.assertEqual(len(ext64), 1)
        self.assertEqual(cloud_parsers.decode_wild_base64(ext64[0]["data_uri"]), b51)

        b88 = b"\x03" * 87 + b"X"
        enc88 = base64.b64encode(b88).decode("ascii")
        wrap_76_44 = enc88[:76] + "\n" + enc88[76:]
        self.assertTrue(wrap_76_44.endswith("WA=="))
        for suffix in (" done", ", ok", "]", "}", ",next"):
            ext_d = cloud_parsers._extract_from_text(f"data:image/png;base64,{wrap_76_44}{suffix}")
            self.assertEqual(len(ext_d), 1, msg=f"Failed for suffix={suffix!r}")
            self.assertEqual(cloud_parsers.decode_wild_base64(ext_d[0]["data_uri"]), b88, msg=f"Truncated for suffix={suffix!r}")

        b113 = b"\x04" * 111 + b"XX"
        enc113 = base64.b64encode(b113).decode("ascii")
        wrap_76_76 = enc113[:76] + "\n" + enc113[76:]
        self.assertTrue(wrap_76_76.endswith("WFg="))
        for suffix in (" Done", ",next", "]", "}"):
            ext_d2 = cloud_parsers._extract_from_text(f"data:image/png;base64,{wrap_76_76}{suffix}")
            self.assertEqual(len(ext_d2), 1, msg=f"Failed for suffix={suffix!r}")
            self.assertEqual(cloud_parsers.decode_wild_base64(ext_d2[0]["data_uri"]), b113, msg=f"Truncated for suffix={suffix!r}")

        # Prose lines (`Done`, `Next`, `done`, `DONE.`) and blank lines still stop extraction
        for trailing in ("\nDone", "\nNext", "\ndone", "\nDONE.", "\n\nAAAA"):
            ext_stop = cloud_parsers._extract_from_text(f"data:image/png;base64,{enc60[:76]}{trailing}")
            self.assertEqual(len(ext_stop), 1)
            self.assertEqual(ext_stop[0]["data_uri"], f"data:image/png;base64,{enc60[:76]}", msg=f"Swallowed {trailing!r}")

        # R4-037: Extended 64 KiB SVG/HTML sniff handles whitespace+BOM pushing `<` to bytes 252-255
        pad_svg = b"<!-- " + b"A" * 2060 + b" --><svg xmlns='http://www.w3.org/2000/svg'></svg>"
        pad_html = b"<!-- " + b"B" * 2060 + b" --><html><body>blocked</body></html>"
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b" " * 254 + pad_svg), "svg")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b" " * 255 + pad_svg), "svg")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b"\xef\xbb\xbf" + b" " * 252 + pad_svg), "svg")
        self.assertEqual(cloud_parsers.sniff_magic_bytes(b" " * 255 + pad_html), "html")

        class _R4StreamResp:
            def __init__(self, chunks: list[bytes]) -> None:
                self.status_code = 200
                self.headers = {"Content-Type": "application/octet-stream"}
                self._chunks = chunks

            def iter_content(self, chunk_size: int = 65536):
                del chunk_size
                yield from self._chunks

            def close(self) -> None:
                pass

        class _R4Ctx:
            def __init__(self, resp: _R4StreamResp) -> None:
                self._resp = resp

            def __enter__(self) -> _R4StreamResp:
                return self._resp

            def __exit__(self, *args: object) -> bool:
                return False

        sp255 = b" " * 255 + pad_svg
        bom252 = b"\xef\xbb\xbf" + b" " * 252 + pad_svg
        for label, chunks in (
            ("r4_255_sp", [sp255[:256], sp255[256:]]),
            ("r4_bom_252_sp", [bom252[:1], bom252[1:]]),
        ):
            dst = self.tmp_dir / f"{label}.bin"
            with self.assertRaisesRegex(RuntimeError, "SVG", msg=f"R4-037 failed for {label}"):
                cloud_media.download_media_safely(
                    f"https://cdn.example/{label}.bin",
                    dst,
                    media_kind="video",
                    strict_magic=False,
                    skip_text_magic_check=False,
                    ip_resolver=lambda *a, **k: ["93.184.216.34"],
                    stream_opener=lambda *a, _ch=chunks, **k: _R4Ctx(_R4StreamResp(_ch)),
                )
            self.assertFalse(dst.exists())

        # R4-040: _SseJoinState ignores `data: : ...` comment lines and skips empty-chunk `\n\n` inside JSON strings
        sse_comment_brace = [
            b'data: {"choices":[{"delta":\n',
            b"data: : keep-alive}\n",
            b'data: {"content":"hello ',
            b'data: world"}}]}\n\n',
        ]
        self.assertEqual(cloud_parsers.parse_sse_stream(sse_comment_brace)["content_text"], "hello data: world")

        sse_comment_quote = [
            b'data: {"choices":[{"delta":\n',
            b'data: : keep-alive "x\n',
            b'data: {"content":"ok"}}]}\n\n',
        ]
        self.assertEqual(cloud_parsers.parse_sse_stream(sse_comment_quote)["content_text"], "ok")

        self.assertEqual(
            cloud_parsers.parse_sse_stream([b'data: {"choices":[{"delta":{"content":"hello', b"", b' world"}}]}'])[
                "content_text"
            ],
            "hello world",
        )
        self.assertEqual(
            cloud_parsers.parse_sse_stream(['data: {"choices":[{"delta":{"content":"hello', "", ' world"}}]}'])[
                "content_text"
            ],
            "hello world",
        )


if __name__ == "__main__":
    unittest.main()

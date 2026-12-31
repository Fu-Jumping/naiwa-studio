from __future__ import annotations

import base64
import hashlib
import hmac
import io
import ipaddress
import json
import os
import socket
import tempfile
import threading
import unittest
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import requests
from PIL import Image

from app.cloud_http import (
    _normalize_proxy_scheme,
    build_auth_headers_and_params,
    build_endpoint_url,
    detect_embedded_error,
    generate_kling_jwt,
    normalize_cloud_url,
    normalized_origin_key,
    request_with_policy,
    resolve_safe_public_ips,
    sign_liblib_query,
    split_key_pool,
    strip_sensitive_headers,
)
from app.cloud_import import parse_cloud_import_text, sanitize_api_key, sanitize_base_url
from app.cloud_media import decode_and_save_image_atomic, download_media_safely, sanitize_download_url
from app.cloud_parsers import (
    POLLINATIONS_RATE_LIMIT_MD5,
    InputFingerprintBlacklist,
    decode_wild_base64,
    extract_media_candidates,
    inspect_image_quality,
    normalize_status_text,
    parse_sse_stream,
    resolve_numeric_status,
    sniff_magic_bytes,
)
from app.logging_setup import redact_text
from app.presets_loader import load_presets
from app.storage import StudioStorage, _validate_cloud_base_url

REPO_ROOT = Path(__file__).resolve().parent.parent
FAKE_MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41" + b"\x00" * 64


def _make_png_bytes(color: tuple[int, int, int] = (20, 140, 220), size: tuple[int, int] = (32, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


class _Stage1MockServer:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.hits: dict[str, int] = {}
        self.last_headers: dict[str, dict[str, str]] = {}
        self.redir_target = ""
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> "_Stage1MockServer":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)

    def _inc(self, path: str, headers: Any) -> int:
        with self.lock:
            n = self.hits.get(path, 0) + 1
            self.hits[path] = n
            self.last_headers[path] = {k.lower(): v for k, v in dict(headers).items()}
            return n

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send(self, code: int, body: bytes, ctype: str = "application/json", extra: dict[str, str] | None = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                if extra:
                    for k, v in extra.items():
                        self.send_header(k, v)
                if extra is None or "Transfer-Encoding" not in extra:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                path = urllib.parse.urlsplit(self.path).path
                outer._inc(f"POST {path}", self.headers)
                if path == "/billing-502":
                    self._send(502, b'{"error":"bad gateway"}')
                    return
                if path == "/billing-504":
                    self._send(504, b'{"error":"timeout"}')
                    return
                if path == "/billing-read-timeout":
                    import time as _t

                    _t.sleep(0.5)
                    self._send(200, b'{"ok":true}')
                    return
                self._send(200, b'{"ok":true}')

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                n = outer._inc(f"GET {parsed.path}", self.headers)
                if parsed.path == "/flaky":
                    if n == 1:
                        self._send(429, b'{"error":"rate limit"}', extra={"Retry-After": "0"})
                    elif n == 2:
                        self._send(500, b'{"error":"temp"}')
                    else:
                        self._send(200, b'{"ok":true,"status":"done"}')
                    return
                if parsed.path == "/early-404":
                    if n == 1:
                        self._send(404, b'{"error":"not yet"}')
                    else:
                        self._send(200, b'{"status":"succeeded"}')
                    return
                if parsed.path == "/redir-strip":
                    self.send_response(302)
                    self.send_header("Location", outer.redir_target)
                    self.end_headers()
                    return
                if parsed.path == "/final-media.mp4":
                    self._send(200, FAKE_MP4, "video/mp4")
                    return
                if parsed.path == "/referer-guarded.mp4":
                    if not self.headers.get("Referer"):
                        self._send(403, b"forbidden", "text/plain")
                    else:
                        self._send(200, FAKE_MP4, "video/mp4")
                    return
                if parsed.path == "/chunked.mp4":
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.end_headers()
                    self.wfile.write(FAKE_MP4[:32])
                    self.wfile.flush()
                    self.wfile.write(FAKE_MP4[32:])
                    return
                if parsed.path == "/fake-xml.mp4":
                    self._send(200, b"<?xml version='1.0'?><Error><Code>AccessDenied</Code></Error>", "application/octet-stream")
                    return
                if parsed.path == "/playlist.m3u8":
                    self._send(200, b"#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:2.0,\nseg0.ts\n", "text/plain")
                    return
                if parsed.path == "/truncated.mp4":
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", "50000")
                    self.end_headers()
                    self.wfile.write(FAKE_MP4[:40])
                    return
                self._send(404, b'{"error":"missing"}')

        return Handler


class TestCloudCoreStage1(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.mock = _Stage1MockServer().start()
        self.cdn = _Stage1MockServer().start()
        self.mock.redir_target = f"{self.cdn.base}/final-media.mp4"

    def tearDown(self) -> None:
        self.mock.stop()
        self.cdn.stop()
        self._tmp.cleanup()

    def test_proxy_normalization_nat64_lan_and_ipv4_first(self) -> None:
        self.assertEqual(_normalize_proxy_scheme("socks5://127.0.0.1:7890"), "socks5h://127.0.0.1:7890")
        self.assertEqual(_normalize_proxy_scheme("socks://127.0.0.1:1080"), "socks5h://127.0.0.1:1080")
        self.assertEqual(_normalize_proxy_scheme("http://u@name:p:ss@127.0.0.1:7890"), "http://u%40name:p%3Ass@127.0.0.1:7890")

        # NAT64 public IPv4 allowed; loopback/private/metadata blocked
        nat64_ips = resolve_safe_public_ips("http://[64:ff9b::93.184.216.34]/a")
        self.assertEqual(len(nat64_ips), 1)
        self.assertEqual(ipaddress.IPv6Address(nat64_ips[0]), ipaddress.IPv6Address("64:ff9b::93.184.216.34"))
        self.assertEqual(resolve_safe_public_ips("http://[64:ff9b::127.0.0.1]/a"), [])
        self.assertEqual(resolve_safe_public_ips("http://[64:ff9b::10.0.0.1]/a"), [])
        self.assertEqual(resolve_safe_public_ips("http://169.254.169.254/latest", allow_private_lan=True), [])
        self.assertEqual(resolve_safe_public_ips("http://192.168.1.20/v1", allow_private_lan=False), [])
        self.assertEqual(resolve_safe_public_ips("http://192.168.1.20/v1", allow_private_lan=True), ["192.168.1.20"])

        # Fake-IP 198.18.1.2 allowed when proxy is configured (proxy-first)
        fake_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with (
            patch("app.cloud_http.should_use_proxy", return_value=True),
            patch("app.cloud_http.resolve_proxy_config", return_value={"http": "http://127.0.0.1:7890"}),
            patch("app.cloud_http.socket.getaddrinfo", return_value=fake_dns),
            patch("app.cloud_http._get_thread_session") as m_sess,
        ):
            fake_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
            fake_resp.json.return_value = {"ok": True}
            m_sess.return_value.request.return_value = fake_resp
            res = request_with_policy("GET", "https://api.example.com/v1/models", allow_loopback=False)
            self.assertEqual(res.response.status_code, 200)
            self.assertTrue(res.used_proxy)

        # IPv4 sorted before IPv6
        fake_infos = [
            (10, 1, 6, "", ("2001:4860:4860::8888", 443, 0, 0)),
            (2, 1, 6, "", ("93.184.216.34", 443)),
        ]
        with patch("app.cloud_http.socket.getaddrinfo", return_value=fake_infos):
            self.assertEqual(resolve_safe_public_ips("https://example.com/v1"), ["93.184.216.34", "2001:4860:4860::8888"])

    def test_anti_double_charge_and_get_resilience(self) -> None:
        # POST NEVER retried on 502, 504, or ReadTimeout
        for path in ("/billing-502", "/billing-504"):
            res = request_with_policy("POST", f"{self.mock.base}{path}", allow_loopback=True, timeout=(5, 5))
            self.assertIn(res.response.status_code, (502, 504))
            self.assertEqual(self.mock.hits.get(f"POST {path}"), 1)

        with self.assertRaises(RuntimeError) as ctx:
            request_with_policy("POST", f"{self.mock.base}/billing-read-timeout", allow_loopback=True, timeout=(2, 0.1))
        self.assertIn("重复扣费", str(ctx.exception))
        self.assertEqual(self.mock.hits.get("POST /billing-read-timeout"), 1)

        # GET retries 429/500 and early 404 grace window
        r_flaky = request_with_policy("GET", f"{self.mock.base}/flaky", allow_loopback=True)
        self.assertEqual(r_flaky.response.status_code, 200)
        self.assertEqual(r_flaky.attempts, 3)

        r_404 = request_with_policy(
            "GET", f"{self.mock.base}/early-404", allow_loopback=True, allow_404_grace_sec=10.0
        )
        self.assertEqual(r_404.response.status_code, 200)
        self.assertEqual(r_404.attempts, 2)

    def test_auth_signing_key_pool_and_url_normalization(self) -> None:
        # FIX-1: LiblibAI HMAC-SHA1 URL-safe base64 stripped trailing `=`
        q = sign_liblib_query("/api/generate/webui/text2img", "ak123", "sk456", timestamp_ms=1700000000000, nonce="n1")
        expected_raw = hmac.new(b"sk456", b"/api/generate/webui/text2img&1700000000000&n1", hashlib.sha1).digest()
        expected_sig = base64.urlsafe_b64encode(expected_raw).rstrip(b"=").decode("ascii")
        self.assertEqual(q["Signature"], expected_sig)
        self.assertNotIn("=", q["Signature"])
        self.assertNotIn("+", q["Signature"])
        self.assertNotIn("/", q["Signature"])

        # Kling HS256 JWT
        tok = generate_kling_jwt("myak|mysk")
        self.assertEqual(len(tok.split(".")), 3)
        hdrs_pruna, _ = build_auth_headers_and_params("pk1", auth_mode="pruna_model", model="p-image-2")
        self.assertEqual(hdrs_pruna["Model"], "p-image-2")
        self.assertEqual(hdrs_pruna["apikey"], "pk1")

        # FIX-4: Comma multi-key dual mode
        self.assertEqual(split_key_pool("us-sid1,jp-sid2", "client_rotate"), ["us-sid1", "jp-sid2"])
        self.assertEqual(split_key_pool("us-sid1,jp-sid2", "raw_passthrough"), ["us-sid1,jp-sid2"])

        # URL normalization & endpoint join
        self.assertEqual(normalize_cloud_url("Https://relay.test/v1/v1/console"), ("https://relay.test/v1", False))
        self.assertEqual(normalize_cloud_url("https://relay.test/custom/path#"), ("https://relay.test/custom/path", True))
        self.assertEqual(
            build_endpoint_url("https://relay.test/v1", "/v1/images/edits"),
            "https://relay.test/v1/images/edits",
        )
        self.assertEqual(
            build_endpoint_url("https://relay.test/custom#", "/v1/images/edits"),
            "https://relay.test/custom",
        )
        self.assertEqual(normalized_origin_key("https://cdn.test:443/a"), normalized_origin_key("https://cdn.test/b"))

    def test_download_header_strip_referer_chunked_truncation_and_hls(self) -> None:
        # Cross-origin redirect strips ALL sensitive headers
        dst = self.tmp_dir / "redir.mp4"
        res = download_media_safely(
            f"{self.mock.base}/redir-strip",
            dst,
            media_kind="video",
            allow_loopback=True,
            headers={
                "Authorization": "Bearer secret-1",
                "X-API-Key": "secret-2",
                "x-key": "secret-3",
                "x-goog-api-key": "secret-4",
                "mj-api-secret": "secret-5",
            },
        )
        self.assertEqual(res["magic"], "mp4")
        cdn_hdrs = self.cdn.last_headers["GET /final-media.mp4"]
        for bad_h in ("authorization", "x-api-key", "x-key", "x-goog-api-key", "mj-api-secret"):
            self.assertNotIn(bad_h, cdn_hdrs)

        # Hotlink 403 triggers Referer retry and succeeds
        dst_ref = self.tmp_dir / "ref.mp4"
        download_media_safely(
            f"{self.mock.base}/referer-guarded.mp4",
            dst_ref,
            media_kind="video",
            api_base=self.mock.base,
            allow_loopback=True,
        )
        self.assertEqual(dst_ref.read_bytes(), FAKE_MP4)

        # Chunked download emits live byte progress text when Content-Length absent
        prog_notes: list[str] = []
        dst_chk = self.tmp_dir / "chk.mp4"
        download_media_safely(
            f"{self.mock.base}/chunked.mp4",
            dst_chk,
            media_kind="video",
            allow_loopback=True,
            progress_cb=lambda c, t, msg: prog_notes.append(msg),
        )
        self.assertTrue(any("已接收" in m for m in prog_notes))

        # Truncated Content-Length rejected
        with self.assertRaises(RuntimeError) as ctx_trunc:
            download_media_safely(
                f"{self.mock.base}/truncated.mp4",
                self.tmp_dir / "trunc.mp4",
                media_kind="video",
                allow_loopback=True,
            )
        self.assertIn("不完整", str(ctx_trunc.exception))

        # XML disguised as octet-stream video rejected by magic bytes
        with self.assertRaises(RuntimeError):
            download_media_safely(
                f"{self.mock.base}/fake-xml.mp4",
                self.tmp_dir / "xml.mp4",
                media_kind="video",
                allow_loopback=True,
            )

        # HLS `#EXTM3U` playlist flagged cleanly
        hls_res = download_media_safely(
            f"{self.mock.base}/playlist.m3u8",
            self.tmp_dir / "pl.mp4",
            media_kind="video",
            allow_loopback=True,
        )
        self.assertTrue(hls_res["is_hls"])

        # `&amp;` unescaped and signed query frozen without re-encoding `%20`
        signed = "https://oss.example/my%20file.mp4?X-Amz-Signature=abc&amp;Expires=999"
        self.assertEqual(
            sanitize_download_url(signed),
            "https://oss.example/my%20file.mp4?X-Amz-Signature=abc&Expires=999",
        )
        self.assertEqual(
            sanitize_download_url("/v1/videos/1/content", api_base="https://relay.example/v1"),
            "https://relay.example/v1/videos/1/content",
        )

    def test_parsers_status_conflicts_sse_zip_and_quality_sentinel(self) -> None:
        # Numeric conflict isolation: duomiapi 2=failed/3=succeeded vs cn_generic 2=running/3=succeeded/4=failed
        self.assertEqual(resolve_numeric_status("duomiapi", 2), "failed")
        self.assertEqual(resolve_numeric_status("duomiapi", 3), "succeeded")
        self.assertEqual(resolve_numeric_status("cn_generic", 2), "running")
        self.assertEqual(resolve_numeric_status("cn_generic", 4), "failed")
        self.assertEqual(resolve_numeric_status("pixverse", 1), "succeeded")
        self.assertEqual(resolve_numeric_status("pixverse", 5), "running")
        self.assertEqual(resolve_numeric_status("hunyuan", 1), "queued")
        self.assertEqual(resolve_numeric_status("hunyuan", 5), "succeeded")
        self.assertEqual(normalize_status_text("SUCCEEDED"), "succeeded")
        self.assertEqual(normalize_status_text("dreaming"), "running")
        self.assertEqual(normalize_status_text("ready"), "succeeded")
        self.assertEqual(normalize_status_text("NOT_START"), "queued")

        # HTTP 200 embedded error detection
        self.assertIsNotNone(detect_embedded_error(200, {"Content-Type": "text/html"}, "<html>CF</html>", None))
        self.assertIsNotNone(detect_embedded_error(200, {}, "", {"code": -38, "msg": "quota"}))
        self.assertIsNotNone(detect_embedded_error(200, {}, "", {"code": 500, "msg": "无可用渠道"}))
        self.assertIsNone(detect_embedded_error(200, {}, "", {"code": 0, "data": {"task_id": "k1"}}))
        self.assertIsNone(detect_embedded_error(200, {}, "", {"code": 10000, "data": {"status": "in_queue"}}, dialect="volc_cv"))
        self.assertEqual(detect_embedded_error(410, {}, "", {"error": "DEPRECATED_MODEL_KEY"})["retryable"], False)

        # SSE keep-alive splice repair + Gemini `thought: true` + `partial_image_b64` isolation
        png_bytes = _make_png_bytes((12, 200, 100))
        b64_ok = base64.b64encode(png_bytes).decode("ascii")
        sse_sample = (
            'data:{"type":"response.image_generation_call.partial_image","partial_image_b64":"AAAA"}\n\n'
            'data:{"candidates":[{"content":{"parts":[{"thought":true,"inlineData":{"mimeType":"image/png","data":"THOUGHT"}},'
            ': keep-alive\n'
            '{"inlineData":{"mimeType":"image/png","data":"' + b64_ok + '"}}]}}]}\n\n'
        )
        parsed = parse_sse_stream(sse_sample)
        self.assertEqual(len(parsed["preview_images"]), 1)
        self.assertEqual(len(parsed["thought_images"]), 1)
        self.assertEqual(len(parsed["final_images"]), 1)
        self.assertEqual(decode_wild_base64(parsed["final_images"][0]["b64"]), png_bytes)

        # Input fingerprint blacklist prevents echoing input reference URLs
        bl = InputFingerprintBlacklist()
        bl.add_url("https://cdn.test/ref.png?sig=1")
        extracted = extract_media_candidates(
            json.dumps(
                {
                    "prompt": "use https://cdn.test/echo.png",
                    "data": [{"url": "https://cdn.test/ref.png?sig=2"}, {"url": "https://cdn.test/out.png?a=1&amp;b=2"}],
                }
            ).encode("utf-8"),
            "application/json",
            blacklist=bl,
        )
        self.assertEqual([it.get("url") for it in extracted["items"]], ["https://cdn.test/out.png?a=1&b=2"])

        # Kie.ai double-encoded resultJson unwrapping
        kie_ext = extract_media_candidates(
            json.dumps({"data": {"resultJson": json.dumps({"resultUrls": ["https://cdn.kie/out.mp4"]})}}).encode("utf-8"),
            "application/json",
            media_kind="video",
        )
        self.assertEqual(kie_ext["items"][0]["url"], "https://cdn.kie/out.mp4")

        # NovelAI 201+ZIP & Zip-Slip rejection + Remove.bg color+alpha composite
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("../evil.png", png_bytes)
            zf.writestr("gen_0.png", png_bytes)
        z_ext = extract_media_candidates(zbuf.getvalue(), "application/zip", status_code=201)
        self.assertEqual(len(z_ext["items"]), 1)
        self.assertEqual(z_ext["items"][0]["bytes"], png_bytes)

        alpha_buf = io.BytesIO()
        Image.new("L", (32, 32), 128).save(alpha_buf, "PNG")
        col_buf = io.BytesIO()
        Image.new("RGB", (32, 32), (255, 0, 0)).save(col_buf, "JPEG")
        rbg_buf = io.BytesIO()
        with zipfile.ZipFile(rbg_buf, "w") as zf:
            zf.writestr("color.jpg", col_buf.getvalue())
            zf.writestr("alpha.png", alpha_buf.getvalue())
        rbg_ext = extract_media_candidates(rbg_buf.getvalue(), "application/zip")
        self.assertEqual(rbg_ext["items"][0]["source"], "zip_alpha_composite")

        # Pollinations MD5 sentinel, pure black frame, and Jimeng 1006 2K->1K warning
        black_png = _make_png_bytes((0, 0, 0))
        self.assertFalse(inspect_image_quality(black_png)["ok"])
        self.assertEqual(inspect_image_quality(black_png)["code"], "black_frame")
        with patch("app.cloud_parsers.hashlib.md5") as m_md5:
            m_md5.return_value.hexdigest.return_value = POLLINATIONS_RATE_LIMIT_MD5
            self.assertEqual(inspect_image_quality(png_bytes)["code"], "rate_limit_placeholder")
        q_warn = inspect_image_quality(png_bytes, payload={"code": 1006}, requested_min_side=2048)
        self.assertTrue(q_warn["ok"])
        self.assertGreaterEqual(len(q_warn["warnings"]), 2)

        # Real CMYK JPEG -> RGB PNG, real EXIF Orientation 6 rotation, and SVG rejection
        cmyk_buf = io.BytesIO()
        Image.new("CMYK", (40, 20), (0, 200, 100, 0)).save(cmyk_buf, format="JPEG")
        out_img = self.tmp_dir / "saved_cmyk.png"
        w, h = decode_and_save_image_atomic(cmyk_buf.getvalue(), out_img)
        self.assertEqual((w, h), (40, 20))
        self.assertEqual(sniff_magic_bytes(out_img.read_bytes()), "png")
        with Image.open(out_img) as saved_im:
            self.assertEqual(saved_im.mode, "RGB")

        exif_buf = io.BytesIO()
        ex_im = Image.new("RGB", (60, 30), (10, 100, 200))
        ex = ex_im.getexif()
        ex[274] = 6  # Rotate 90 CW -> transposed size should be (30, 60)
        ex_im.save(exif_buf, format="JPEG", exif=ex)
        out_ex = self.tmp_dir / "saved_exif.png"
        ew, eh = decode_and_save_image_atomic(exif_buf.getvalue(), out_ex)
        self.assertEqual((ew, eh), (30, 60))

        with self.assertRaises(RuntimeError):
            decode_and_save_image_atomic(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>', self.tmp_dir / "bad.png")

    def test_five_in_one_importer_and_sanitizers(self) -> None:
        key_clean = sanitize_api_key("Bearer \u200b　sk-abc123\n")
        self.assertEqual(key_clean["key"], "sk-abc123")
        self.assertTrue(key_clean["valid"])
        self.assertFalse(sanitize_api_key("sk-中文异常")["valid"])

        self.assertEqual(sanitize_base_url("Https://relay.test/v1/v1/console/token")["url"], "https://relay.test/v1")

        # 1. cURL
        c_res = parse_cloud_import_text(
            'curl https://relay.example/v1/images/generations -H "Authorization: Bearer sk-curl-99999999" -d \'{"model":"gpt-image-1"}\''
        )
        self.assertEqual(c_res["source_type"], "curl")
        self.assertEqual(c_res["api_base"], "https://relay.example/v1")
        self.assertEqual(c_res["api_key"], "sk-curl-99999999")
        self.assertEqual(c_res["model"], "gpt-image-1")

        # 2. cherrystudio://
        cs_b64 = base64.urlsafe_b64encode(json.dumps({"baseUrl": "https://cs.test/v1", "apiKey": "sk-cs-11111111"}).encode()).decode()
        cs_res = parse_cloud_import_text(f"cherrystudio://providers/api-keys?v=1&data={cs_b64}")
        self.assertEqual(cs_res["api_base"], "https://cs.test/v1")
        self.assertEqual(cs_res["api_key"], "sk-cs-11111111")
        self.assertIn("exact_url", cs_res)

        # 3. chatbox://
        cb_res = parse_cloud_import_text(
            f"chatbox://import?config={urllib.parse.quote(json.dumps({'apiHost':'https://cb.test/v1','apiKey':'sk-cb-22222222'}))}"
        )
        self.assertEqual(cb_res["api_base"], "https://cb.test/v1")
        self.assertEqual(cb_res["api_key"], "sk-cb-22222222")
        self.assertIn("exact_url", cb_res)

        # 4. NextChat
        nc_res = parse_cloud_import_text(
            f"https://app.nextchat.dev/#/?settings={urllib.parse.quote(json.dumps({'openaiUrl':'https://nc.test/v1','openaiApiKey':'sk-nc-33333333'}))}"
        )
        self.assertEqual(nc_res["api_base"], "https://nc.test/v1")
        self.assertEqual(nc_res["api_key"], "sk-nc-33333333")
        self.assertIn("exact_url", nc_res)

        # 5. .env & two-line
        env_res = parse_cloud_import_text("OPENAI_BASE_URL=https://env.test/v1\nOPENAI_API_KEY=sk-env-44444444\nOPENAI_MODEL=flux")
        self.assertEqual(env_res["source_type"], "env")
        self.assertEqual(env_res["api_base"], "https://env.test/v1")
        self.assertEqual(env_res["api_key"], "sk-env-44444444")
        self.assertEqual(env_res["model"], "flux")
        self.assertIn("exact_url", env_res)

    def test_storage_credential_scope_persistence_and_redaction(self) -> None:
        presets = load_presets(REPO_ROOT)
        st = StudioStorage(REPO_ROOT, presets, data_dir=self.tmp_dir / "sd")

        # Same host preserves key; DashScope family preserves key; different host clears key!
        st.update_settings({"cloud_api_base": "https://api.example.com", "cloud_api_key": "sk-keep-me-123456"})
        pub_same = st.update_settings({"cloud_api_base": "https://api.example.com/v1"})
        self.assertTrue(pub_same["cloud_api_key_set"])

        pub_diff = st.update_settings({"cloud_api_base": "https://other.example.org/v1"})
        self.assertFalse(pub_diff["cloud_api_key_set"])

        st.update_settings({"video_api_base": "https://dashscope.aliyuncs.com/api/v1", "video_api_key": "sk-ds-keep-999999"})
        pub_ws = st.update_settings({"video_api_base": "https://ws-123.cn-beijing.maas.aliyuncs.com/api/v1"})
        self.assertTrue(pub_ws["video_api_key_set"])

        # Key containing literal **** inside middle is still accepted as fresh key
        pub_mid = st.update_settings({"cloud_api_key": "real****key-12345"})
        self.assertTrue(pub_mid["cloud_api_key_set"])

        # Validation preserves strict rejection for non-empty #frag & unknown query
        with self.assertRaises(ValueError):
            _validate_cloud_base_url("https://example.com/v1#frag")
        self.assertEqual(_validate_cloud_base_url("https://example.com/v1#"), "https://example.com/v1")
        self.assertEqual(
            _validate_cloud_base_url("https://azure.example.com/openai/v1?api-version=preview", allow_query=True),
            "https://azure.example.com/openai/v1?api-version=preview",
        )

        # cloud_video_jobs.json persistence
        st.save_cloud_video_job({"job_id": "vj1", "task_id": "t1", "status": "running"})
        st.update_cloud_video_job("vj1", {"status": "succeeded"})
        self.assertEqual(st.list_cloud_video_jobs()[0]["status"], "succeeded")
        st.remove_cloud_video_job("vj1")
        self.assertEqual(st.list_cloud_video_jobs(), [])

        # VID-L4: video run on multi-character session does NOT overwrite charIds
        sess = st.create_session({"charIds": ["naiwa", "naifen"]})
        st.begin_run_in_session(sess["id"], {"kind": "video", "charIds": ["naiwa"]})
        self.assertEqual(st.get_session(sess["id"])["charIds"], ["naiwa", "naifen"])

        # Extended redaction patterns
        sample = 'AIzaSyFakeKey123456789012345678 FK-12345678 r8_abcd12345678 /proxy/rhSecret99 ?key=qSecret "apiKey": "bodySec" tempUnsaved'
        red = redact_text(sample, extra_secrets=("tempUnsaved",))
        for leak in ("AIzaSyFakeKey", "FK-12345678", "r8_abcd12345678", "rhSecret99", "qSecret", "bodySec", "tempUnsaved"):
            self.assertNotIn(leak, red)

    def test_http01_tunnel_headers_origin_scoping(self) -> None:
        from app.cloud_http import apply_tunnel_headers, safe_http_stream

        with patch.dict(
            os.environ,
            {
                "NAIWA_CF_ACCESS_CLIENT_ID": "FAKE_CF_ID_12345",
                "NAIWA_CF_ACCESS_CLIENT_SECRET": "FAKE_CF_SECRET_67890",
            },
            clear=False,
        ):
            # Default: env CF-Access creds MUST NOT leak to arbitrary URLs or cross-origin redirects
            h_default = apply_tunnel_headers("https://cdn.thirdparty.example/file.png", {})
            self.assertNotIn("CF-Access-Client-Id", h_default)
            self.assertNotIn("CF-Access-Client-Secret", h_default)

            # Matching allowed origin attaches creds; mismatching origin drops them
            h_ok = apply_tunnel_headers(
                "https://relay.example.com:443/v1",
                {},
                allowed_origins={"https://relay.example.com"},
                allow_cf_access_env=True,
            )
            self.assertEqual(h_ok.get("CF-Access-Client-Id"), "FAKE_CF_ID_12345")
            self.assertEqual(h_ok.get("CF-Access-Client-Secret"), "FAKE_CF_SECRET_67890")
            h_bad = apply_tunnel_headers(
                "https://other.example.com/v1",
                {},
                allowed_origins={"https://relay.example.com"},
                allow_cf_access_env=True,
            )
            self.assertNotIn("CF-Access-Client-Id", h_bad)

            # Trailing dot ngrok host still receives anti-interstitial header (HTTP-18)
            h_ng = apply_tunnel_headers("https://abc.ngrok-free.app./v1", {})
            self.assertEqual(h_ng.get("ngrok-skip-browser-warning"), "true")

            # safe_http_stream does NOT leak env CF-Access creds on cross-origin redirect target
            with safe_http_stream("GET", f"{self.cdn.base}/final-media.mp4", allow_loopback=True) as resp:
                self.assertEqual(resp.status_code, 200)
                _ = resp.content
            cdn_hdrs = self.cdn.last_headers["GET /final-media.mp4"]
            self.assertNotIn("cf-access-client-id", cdn_hdrs)
            self.assertNotIn("cf-access-client-secret", cdn_hdrs)

    def test_http02_http06_pac_pointer_and_windows_proxy_parsing(self) -> None:
        import inspect
        from app.cloud_http import _parse_windows_proxy_string, _resolve_windows_pac_proxy, _normalize_proxy_scheme

        # HTTP-02: source contract guarantees raw c_void_p + wstring_at + GlobalFree(wt.HGLOBAL(...))
        pac_src = inspect.getsource(_resolve_windows_pac_proxy)
        self.assertIn('("lpszProxy", ctypes.c_void_p)', pac_src)
        self.assertIn('("lpszProxyBypass", ctypes.c_void_p)', pac_src)
        struct_block = "\n".join(
            ln
            for ln in pac_src.split("class _WINHTTP_PROXY_INFO", 1)[1].split("winhttp =", 1)[0].splitlines()
            if not ln.strip().startswith("#")
        )
        self.assertNotIn("LPWSTR", struct_block)
        self.assertIn("ctypes.wstring_at(info.lpszProxy)", pac_src)
        self.assertIn("kernel32.GlobalFree(wt.HGLOBAL(info.lpszProxy))", pac_src)

        # HTTP-06 & CS-NET-04: WinHTTP / Windows registry formats
        self.assertEqual(
            _parse_windows_proxy_string("http=127.0.0.1:7890;https=127.0.0.1:7891"),
            {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7891"},
        )
        self.assertEqual(
            _parse_windows_proxy_string("socks=127.0.0.1:1080"),
            {"http": "socks5h://127.0.0.1:1080", "https": "socks5h://127.0.0.1:1080"},
        )
        self.assertEqual(
            _parse_windows_proxy_string("PROXY 127.0.0.1:7890; DIRECT"),
            {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"},
        )
        self.assertEqual(
            _parse_windows_proxy_string("127.0.0.1:7890;DIRECT"),
            {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"},
        )
        self.assertEqual(_parse_windows_proxy_string("DIRECT"), {})
        self.assertEqual(_normalize_proxy_scheme("socks=127.0.0.1:1080"), "")
        self.assertEqual(_normalize_proxy_scheme("socks5://127.0.0.1"), "")
        self.assertEqual(_normalize_proxy_scheme("http://127.0.0.1:7890/a@b"), "http://127.0.0.1:7890/a@b")

    def test_http03_http18_http21_http24_ssrf_nfkc_toctou_and_bypass(self) -> None:
        from app.cloud_http import (
            _host_matches_bypass,
            _is_ip_allowed,
            is_loopback_host,
            is_private_lan_ip,
            resolve_proxy_config,
            resolve_request_targets,
            validate_target_url,
        )

        # HTTP-03 & HTTP-24: metadata, NFKC fullwidth, octal/hex/leading-zero, fragment
        blocked_urls = [
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://metadata.google.internal./computeMetadata/v1/",
            "http://metadata.goog/",
            "http://instance-data/",
            "http://169.254.169.254/latest/meta-data/",
            "http://169.254.170.2/v2/credentials",
            "http://100.100.100.200/latest/meta-data/",
            "http://[fd00:ec2::254]/latest/meta-data/",
            "http://ｌｏｃａｌｈｏｓｔ:8080/",
            "http://127。0。0。1:8080/",
            "http://１６９。２５４。１６９。２５４/",
            "http://0177.0.0.1:8080/",
            "http://0x7f000001:8080/",
            "http://08.0.0.1:8080/",
            "http://api.example.com/v1#frag",
        ]
        for bad in blocked_urls:
            ok, _reason = validate_target_url(bad, allow_loopback=False, allow_private_lan=True)
            self.assertFalse(ok, f"Expected blocked: {bad}")

        # Single DNS lookup eliminates TOCTOU flipping & DNS_FAILED is NOT blindly allowed via proxy
        dns_calls = {"n": 0}

        def _flipping_dns(*_args: Any, **_kw: Any) -> list[Any]:
            dns_calls["n"] += 1
            if dns_calls["n"] == 1:
                return [(2, 1, 6, "", ("127.0.0.1", 443))]
            return [(2, 1, 6, "", ("198.18.1.2", 443))]

        with (
            patch("app.cloud_http.should_use_proxy", return_value=True),
            patch("app.cloud_http.socket.getaddrinfo", side_effect=_flipping_dns),
        ):
            _up, cands, _br = resolve_request_targets("https://rebind.example.com/v1")
            self.assertEqual(dns_calls["n"], 1)
            self.assertEqual(cands, [])

        with (
            patch("app.cloud_http.should_use_proxy", return_value=True),
            patch("app.cloud_http.socket.getaddrinfo", side_effect=OSError("nxdomain")),
        ):
            _up, cands, _br = resolve_request_targets("https://unresolvable.example.com/v1")
            self.assertEqual(cands, [])

        # HTTP-21: NAT64 consistency between is_private_lan_ip and _is_ip_allowed
        for nat64_str in ("64:ff9b::10.0.0.1", "64:ff9b:1::10.0.0.1"):
            ip_obj = ipaddress.IPv6Address(nat64_str)
            self.assertTrue(is_private_lan_ip(ip_obj))
            self.assertTrue(_is_ip_allowed(ip_obj, allow_loopback=False, allow_private_lan=True))
            self.assertFalse(_is_ip_allowed(ip_obj, allow_loopback=False, allow_private_lan=False))
        self.assertFalse(is_private_lan_ip(ipaddress.IPv4Address("100.100.100.200")))
        self.assertFalse(is_private_lan_ip(ipaddress.IPv6Address("fd00:ec2::254")))

        # HTTP-18 & CS-NET-04: loopback, origin trailing dot & bypass semantics
        for lp in (
            "http://localhost.:8080/",
            "http://sub.localhost:8080/",
            "http://127.1:8080/",
            "http://0x7f000001:8080/",
            "http://2130706433:8080/",
            "http://[64:ff9b::127.0.0.1]/",
        ):
            self.assertTrue(is_loopback_host(lp), f"Expected loopback: {lp}")
        self.assertEqual(normalized_origin_key("https://cdn.test./a"), normalized_origin_key("https://cdn.test/b"))

        self.assertTrue(_host_matches_bypass("localhost.", ["<local>"]))
        self.assertTrue(_host_matches_bypass("127.0.0.2", ["<local>"]))
        self.assertTrue(_host_matches_bypass("0:0:0:0:0:0:0:1", ["<local>"]))
        self.assertTrue(_host_matches_bypass("foo.localhost", ["<local>"]))
        self.assertTrue(_host_matches_bypass("api.example.com.", ["api.example.com"]))
        self.assertTrue(_host_matches_bypass("::ffff:127.0.0.1", ["127.0.0.0/8"]))
        self.assertTrue(_host_matches_bypass("127.1", ["127.0.0.0/8"]))
        self.assertTrue(_host_matches_bypass("::1", ["[::1]"]))
        self.assertTrue(_host_matches_bypass("::ffff:127.0.0.1", ["[::ffff:127.0.0.0]/104"]))
        self.assertTrue(_host_matches_bypass("0:0:0:0:0:0:0:1", ["::1"]))
        self.assertTrue(_host_matches_bypass("::1", ["0:0:0:0:0:0:0:1"]))
        self.assertFalse(_host_matches_bypass("localhost", ["localhost", "<-loopback>"]))
        self.assertFalse(_host_matches_bypass("example.com", ["*.example.com"]))
        self.assertTrue(_host_matches_bypass("api.example.com", ["*.example.com"]))
        self.assertTrue(_host_matches_bypass("example.com", [".example.com"]))
        self.assertTrue(_host_matches_bypass("https://internal.local:8443/v1", ["internal.local:8443"]))
        self.assertFalse(_host_matches_bypass("https://internal.local:9443/v1", ["internal.local:8443"]))
        self.assertTrue(_host_matches_bypass("http://api.test/v1", ["http://api.test"]))
        self.assertFalse(_host_matches_bypass("https://api.test/v1", ["http://api.test"]))

        with (
            patch.dict(
                os.environ,
                {"SOCKS_PROXY": "socks5://127.0.0.1:1080", "HTTP_PROXY": "", "HTTPS_PROXY": "", "ALL_PROXY": "", "NO_PROXY": "a.test;b.test"},
                clear=False,
            ),
            patch("app.cloud_http._read_windows_registry_proxies", return_value={}),
        ):
            self.assertEqual(resolve_proxy_config("https://a.test/v1"), {})
            self.assertEqual(resolve_proxy_config("https://c.test/v1").get("https"), "socks5h://127.0.0.1:1080")

    def test_http04_cookie_isolation_and_proxy_pool_reconciliation(self) -> None:
        from app.cloud_http import _get_thread_session, reset_thread_session

        seen_cookies: list[str] = []

        class _CookieHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                seen_cookies.append(self.headers.get("Cookie") or "")
                self.send_response(200)
                self.send_header("Set-Cookie", f"tenant={self.headers.get('Authorization', 'x')}; Path=/")
                self.send_header("Content-Type", "application/json")
                body = b'{"ok":true}'
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _CookieHandler)
        th_cookie = threading.Thread(target=srv.serve_forever, daemon=True)
        th_cookie.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/whoami"
            request_with_policy("GET", url, headers={"Authorization": "Bearer key-A"}, allow_loopback=True)
            request_with_policy("GET", url, headers={"Authorization": "Bearer key-B"}, allow_loopback=True)
            self.assertEqual(seen_cookies, ["", ""])

            # Proxy fingerprint change replaces pooled Session cleanly
            s1 = _get_thread_session(key="proxy", trust_env=False, proxy_fingerprint="fp1")
            s2 = _get_thread_session(key="proxy", trust_env=False, proxy_fingerprint="fp2")
            self.assertIsNot(s1, s2)
            reset_thread_session("proxy")
        finally:
            srv.shutdown()
            srv.server_close()
            th_cookie.join(timeout=2.0)

    def test_http09_csnet01_csnet02_streaming_decompression_and_deadlines(self) -> None:
        import gzip
        import time as _t
        import zlib
        import brotli
        import zstandard
        from app.cloud_http import decode_response_content

        raw_ok = b'{"ok":true,"msg":"hello"}' * 20
        bomb_raw = b"A" * (4 * 1024 * 1024)
        raw_def_co = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        raw_def_bytes = raw_def_co.compress(raw_ok) + raw_def_co.flush()
        payloads = {
            "/ok-gzip": ("gzip", gzip.compress(raw_ok)),
            "/ok-deflate": ("deflate", zlib.compress(raw_ok)),
            "/ok-deflate-raw": ("deflate", raw_def_bytes),
            "/ok-br": ("br", brotli.compress(raw_ok)),
            "/ok-zstd": ("zstd", zstandard.ZstdCompressor().compress(raw_ok)),
            "/bomb-gzip": ("gzip", gzip.compress(bomb_raw)),
            "/bomb-deflate": ("deflate", zlib.compress(bomb_raw)),
            "/bomb-br": ("br", brotli.compress(bomb_raw)),
            "/bomb-zstd": ("zstd", zstandard.ZstdCompressor().compress(bomb_raw)),
            "/bad-gzip": ("gzip", b"\x1f\x8bCORRUPT"),
            "/bad-deflate": ("deflate", b"\x78\x9cCORRUPT"),
            "/bad-br": ("br", b"\x81\x01CORRUPT"),
            "/bad-zstd": ("zstd", b"\x28\xb5\x2f\xfdCORRUPT"),
            "/trunc-zstd": ("zstd", zstandard.ZstdCompressor().compress(b"hello" * 50000)[:-5]),
            "/bad-enc": ("unknownzip", b"abc"),
        }

        class _EncHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/drip":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "16")
                    self.end_headers()
                    for _ in range(16):
                        try:
                            self.wfile.write(b"a")
                            self.wfile.flush()
                            _t.sleep(0.06)
                        except OSError:
                            return
                    return
                enc, body = payloads[self.path]
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", enc)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _EncHandler)
        th_enc = threading.Thread(target=srv.serve_forever, daemon=True)
        th_enc.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            for p in ("/ok-gzip", "/ok-deflate", "/ok-deflate-raw", "/ok-br", "/ok-zstd"):
                res = request_with_policy("GET", f"{base}{p}", allow_loopback=True, max_retries=0)
                self.assertEqual(res.response.content, raw_ok, p)
                self.assertEqual(decode_response_content(res.response), raw_ok, p)

            for p in ("/bomb-gzip", "/bomb-deflate", "/bomb-br", "/bomb-zstd"):
                with self.assertRaises(RuntimeError, msg=p):
                    request_with_policy(
                        "GET",
                        f"{base}{p}",
                        allow_loopback=True,
                        max_retries=0,
                        max_decompressed_bytes=1 * 1024 * 1024,
                    )

            for p in ("/bad-gzip", "/bad-deflate", "/bad-br", "/bad-zstd", "/trunc-zstd", "/bad-enc"):
                with self.assertRaises(RuntimeError, msg=p):
                    request_with_policy("GET", f"{base}{p}", allow_loopback=True, max_retries=0)

            # CS-NET-02: wall deadline stops slow-drip stream promptly
            t0 = _t.monotonic()
            with self.assertRaises(RuntimeError):
                request_with_policy(
                    "GET",
                    f"{base}/drip",
                    allow_loopback=True,
                    max_retries=0,
                    timeout=(1.0, 0.2),
                    deadline=_t.time() + 0.30,
                )
            self.assertLess(_t.monotonic() - t0, 0.55)
        finally:
            srv.shutdown()
            srv.server_close()
            th_enc.join(timeout=2.0)

    def test_http12_http13_post429_stream_and_cancel_speed(self) -> None:
        import time as _t

        hits = {"post429": 0}

        class _PolicyHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                hits["post429"] += 1
                self.send_response(429)
                self.send_header("Retry-After", "0")
                self.send_header("Content-Type", "application/json")
                body = b'{"error":"limit"}'
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path == "/slow-cancel":
                    _t.sleep(3.0)
                body = b'{"request_id":"req-stream-1"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _PolicyHandler)
        th_pol = threading.Thread(target=srv.serve_forever, daemon=True)
        th_pol.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            # HTTP-12: POST 429 honors max_retries strictly
            r_def = request_with_policy("POST", f"{base}/p", allow_loopback=True)
            self.assertEqual(r_def.response.status_code, 429)
            self.assertEqual(hits["post429"], 1)

            hits["post429"] = 0
            r_one = request_with_policy("POST", f"{base}/p", allow_loopback=True, max_retries=1)
            self.assertEqual(r_one.response.status_code, 429)
            self.assertEqual(hits["post429"], 2)

            # stream=True does NOT eagerly consume JSON body
            r_st = request_with_policy("GET", f"{base}/fast", allow_loopback=True, stream=True)
            self.assertFalse(r_st.response._content_consumed)
            r_st.response.close()

            # HTTP-13: 10 fast GETs with cancel_event have no 50ms/req penalty
            ev = threading.Event()
            t_fast = _t.monotonic()
            for _ in range(10):
                res = request_with_policy("GET", f"{base}/fast", allow_loopback=True, cancel_event=ev)
                self.assertEqual(res.response.status_code, 200)
            self.assertLess(_t.monotonic() - t_fast, 0.45)

            # Cancelling slow GET aborts quickly and leaves NO lingering naiwa-http-req thread
            ev_cancel = threading.Event()
            threading.Timer(0.10, ev_cancel.set).start()
            t_c = _t.monotonic()
            with self.assertRaises(InterruptedError):
                request_with_policy("GET", f"{base}/slow-cancel", allow_loopback=True, cancel_event=ev_cancel)
            self.assertLess(_t.monotonic() - t_c, 0.8)
            _t.sleep(0.05)
            leaked = [t.name for t in threading.enumerate() if t.name == "naiwa-http-req" and t.is_alive()]
            self.assertEqual(leaked, [])
        finally:
            srv.shutdown()
            srv.server_close()
            th_pol.join(timeout=2.0)

    def test_http10_http11_http15_csprov08_errors_and_redaction(self) -> None:
        from app.cloud_http import _translate_request_exception, parse_retry_after

        # HTTP-15: NaN / Inf rejected
        self.assertIsNone(parse_retry_after("nan"))
        self.assertIsNone(parse_retry_after("inf"))
        self.assertIsNone(parse_retry_after("-inf"))

        # HTTP-11 & CS-PROV-08: timeout query key stripped + non-ASCII translated
        msg_to = _translate_request_exception(
            requests.exceptions.ReadTimeout("timeout"),
            "https://generativelanguage.googleapis.com/v1beta/models/x:generateContent?key=AIzaSyREAL_SECRET_TEST_123",
        )
        self.assertNotIn("AIzaSyREAL_SECRET_TEST_123", msg_to)
        msg_na = _translate_request_exception(
            UnicodeEncodeError("latin-1", "sk-中文", 3, 5, "ordinal not in range(256)"),
            "https://relay.example.com/v1",
        )
        self.assertIn("非英文字符", msg_na)

        # HTTP-10: JSON containing Cloudflare phrase is NOT WAF; empty MiniMax status_code skipped; XML 200 caught
        self.assertIsNone(
            detect_embedded_error(
                200,
                {"Content-Type": "application/json"},
                '{"prompt":"attention required just a moment..."}',
                {"prompt": "attention required just a moment..."},
            )
        )
        self.assertIsNone(detect_embedded_error(200, {}, "", {"base_resp": {"status_code": "", "status_msg": "ok"}}))
        self.assertIsNotNone(detect_embedded_error(200, {}, "", {"code": "RATE_LIMIT_EXCEEDED", "id": "req_1"}))
        self.assertIsNotNone(detect_embedded_error(200, {}, "", {"code": 40001, "data": {"detail": "bad"}}))
        self.assertEqual(
            detect_embedded_error(200, {}, "", {"message": "WEB_RISK_CONTROL_MESSAGE_REJECT_GENERATION"})["category"],
            "safety",
        )
        self.assertIsNotNone(
            detect_embedded_error(200, {"Content-Type": "application/xml"}, "<?xml version='1.0'?><Error><Code>AccessDenied</Code></Error>", None)
        )
        self.assertEqual(
            detect_embedded_error(400, {}, "", {"error": {"message": "content_filtered by safety policy"}})["category"],
            "safety",
        )

        # CS-PROV-08: billing before 429, region before 403, permission, nested extraction, echo poisoning
        err_429_q = detect_embedded_error(429, {}, "", {"error": {"code": "insufficient_quota", "message": "余额不足"}})
        self.assertEqual((err_429_q["category"], err_429_q["retryable"]), ("billing", False))
        self.assertEqual(
            detect_embedded_error(403, {}, "", {"error": {"message": "Country, region, or territory not supported"}})["category"],
            "region",
        )
        self.assertEqual(
            detect_embedded_error(401, {}, "", {"error": {"message": "Unauthorized client detected"}})["category"],
            "permission",
        )
        self.assertEqual(
            detect_embedded_error(400, {}, "", {"error": {"code": "Arrearage", "message": "account overdue"}})["category"],
            "billing",
        )
        self.assertEqual(
            detect_embedded_error(400, {}, "", {"detail": {"error": {"message": "nested boom"}}})["message"],
            "nested boom",
        )
        self.assertIn(
            "field required",
            detect_embedded_error(422, {}, "", {"detail": [{"loc": ["body", "size"], "msg": "field required"}]})["message"],
        )
        self.assertEqual(
            detect_embedded_error(
                400,
                {},
                "",
                {"error": {"message": "bad", "metadata": {"raw": '{"error":{"message":"upstream real msg"}}'}}},
            )["message"],
            "upstream real msg",
        )
        self.assertEqual(
            detect_embedded_error(400, {}, "", {"error": {"message": "Unknown parameter '余额不足' is not valid"}})["category"],
            "payload",
        )

    def test_http14_csnet05_csnet08_http19_csprov06_http20_csprov02_http22_be07_img01_edge06(self) -> None:
        import inspect
        import ssl
        from app.cloud_http import (
            SENSITIVE_HEADERS_LOWER,
            PinnedIPAdapter,
            append_cloud_audit_record,
            decode_bytes_with_charset,
            preview_endpoint_url,
            resolve_cloud_image_protocol,
            resolve_default_auth_mode,
        )

        # HTTP-14 & CS-NET-05 & PARSE-02
        for hdr in (
            "authorization", "proxy-authorization", "x-api-key", "x-goog-api-key",
            "api-key", "xi-api-key", "x-fal-key", "x-auth-token",
            "x-dashscope-api-key", "cf-access-client-id", "cf-access-client-secret",
            "cookie", "cookie2", "referer", "origin", "model",
        ):
            self.assertIn(hdr, SENSITIVE_HEADERS_LOWER)
        stripped = strip_sensitive_headers(
            {
                "Referer": "https://a/proxy/SECRET/",
                "Origin": "https://a",
                "Xi-Api-Key": "s1",
                "X-Fal-Key": "s2",
                "X-Custom-API-Key": "s3",
                "Cookie2": "old=1",
                "Model": "p-image-2",
                "Accept": "image/png",
            }
        )
        self.assertEqual(stripped, {"Accept": "image/png"})
        auth_h, _ = build_auth_headers_and_params(
            "sk-1", extra_headers={"authorization": "Bearer override", "user-agent": "custom"}
        )
        self.assertEqual(len([k for k in auth_h if k.lower() == "authorization"]), 1)
        self.assertEqual(auth_h["authorization"], "Bearer override")
        self.assertEqual(len([k for k in auth_h if k.lower() == "user-agent"]), 1)

        # HTTP-19 & CS-PROV-06 & preview_endpoint_url SSOT
        self.assertEqual(normalize_cloud_url("https://relay.test/v1beta/v1beta"), ("https://relay.test/v1beta", False))
        self.assertEqual(
            build_endpoint_url("https://relay.test/v1", "/v1beta/models/g:generateContent"),
            "https://relay.test/v1beta/models/g:generateContent",
        )
        self.assertEqual(
            build_endpoint_url("https://relay.test/v1", "/api/v1/services/aigc/text2image/image-synthesis"),
            "https://relay.test/api/v1/services/aigc/text2image/image-synthesis",
        )
        self.assertEqual(
            preview_endpoint_url("https://generativelanguage.googleapis.com/v1beta", "/v1/chat/completions", protocol="openai_chat"),
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        )
        self.assertEqual(
            build_endpoint_url("https://gateway.ai.cloudflare.com/v1/acct/gw/openai", "/v1/images/edits"),
            "https://gateway.ai.cloudflare.com/v1/acct/gw/openai/images/edits",
        )

        # HTTP-20 & CS-PROV-02
        self.assertEqual(split_key_pool(",,, ; ； \n "), [])
        self.assertEqual(
            split_key_pool("sk-a\r\nsk-b，sk-a;sk-c；sk-d\\,part"),
            ["sk-a", "sk-b", "sk-c", "sk-d,part"],
        )
        self.assertEqual(split_key_pool("sk-1，sk-2", "raw_passthrough"), ["sk-1，sk-2"])

        # HTTP-22: concurrent JSONL writes + secret with quote/backslash redacted
        audit_dir = self.tmp_dir / "audit"
        secret_q = 'sec"quote\\slash123'
        threads = [
            threading.Thread(
                target=append_cloud_audit_record,
                args=(audit_dir, {"idx": i, "note": f"leaked={secret_q}"}),
                kwargs={"extra_secrets": (secret_q,)},
            )
            for i in range(20)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        lines = (audit_dir / "logs" / "cloud_audit.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 20)
        for ln in lines:
            obj = json.loads(ln)
            self.assertNotIn("quote", obj["note"])

        # HTTP-24: sign_liblib_query strips query string
        self.assertEqual(
            sign_liblib_query("/api/gen?foo=bar", "ak", "sk", timestamp_ms=1, nonce="n"),
            sign_liblib_query("/api/gen", "ak", "sk", timestamp_ms=1, nonce="n"),
        )

        # BE-CONTRACT-07: pruna_model dead branch removed
        self.assertNotIn("pruna_model", inspect.getsource(resolve_default_auth_mode))
        self.assertEqual(resolve_default_auth_mode("auto", "https://api.bfl.ai"), "x_key")

        # IMG-01 & CS-IMG-03
        self.assertEqual(resolve_cloud_image_protocol("https://api.siliconflow.cn/v1", "Kolors"), "openai_generations")
        self.assertEqual(resolve_cloud_image_protocol("api.siliconflow.cn/v1", "FLUX.1-dev"), "openai_generations")
        self.assertEqual(resolve_cloud_image_protocol("https://ark.cn-beijing.volces.com/api/v3", "doubao-seedream-4-0"), "openai_generations")
        self.assertEqual(resolve_cloud_image_protocol("https://proxy.example.com/v1beta", "gemini-2.5-flash-image"), "gemini_native")
        self.assertEqual(resolve_cloud_image_protocol("https://openrouter.ai/api/v1", "flux-kontext-pro"), "openai_chat")
        self.assertEqual(resolve_cloud_image_protocol("https://relay.example.com/v1", "flux-kontext-pro"), "openai_generations")
        self.assertEqual(resolve_cloud_image_protocol("https://relay.example.com/v1", "nano-banana"), "openai_chat")
        self.assertEqual(resolve_cloud_image_protocol("https://maas.qianwenaiapi.com", "qwen-image"), "dashscope_image")
        self.assertEqual(resolve_cloud_image_protocol("https://open.bigmodel.cn/api/paas/v4", "cogview-4"), "openai_generations")

        # CS-NET-08: IP literal omits TLS SNI server_hostname while keeping assert_hostname
        ad_ip = PinnedIPAdapter("93.184.216.34", is_https=True)
        self.assertEqual(ad_ip.poolmanager.connection_pool_kw.get("assert_hostname"), "93.184.216.34")
        self.assertNotIn("server_hostname", ad_ip.poolmanager.connection_pool_kw)
        ad_dom = PinnedIPAdapter("api.example.com", is_https=True)
        self.assertEqual(ad_dom.poolmanager.connection_pool_kw.get("server_hostname"), "api.example.com")
        self.assertEqual(ad_dom.poolmanager.connection_pool_kw.get("assert_hostname"), "api.example.com")
        _ = ssl.CERT_REQUIRED  # keep import checked

        # CS-EDGE-06: decode_bytes_with_charset across GBK, UTF-16, BOMs, fallback
        self.assertEqual(decode_bytes_with_charset("余额不足，请充值".encode("gbk"), "application/json; charset=gbk"), "余额不足，请充值")
        self.assertEqual(decode_bytes_with_charset("UTF16 鉴权失败".encode("utf-16"), "application/json; charset=utf-16"), "UTF16 鉴权失败")
        self.assertEqual(decode_bytes_with_charset("中文BOM".encode("utf-8-sig")), "中文BOM")
        self.assertEqual(decode_bytes_with_charset("余额不足".encode("gb18030")), "余额不足")
        self.assertNotIn("\x00", decode_bytes_with_charset("你好".encode("utf-16-le")))

    def test_http07_http08_http16_http17_http23_e2e06_importer_hardening(self) -> None:
        # HTTP-07: CMD caret, PowerShell backtick, Bash $'...', --json, -e referer skip, compact flags, uppercase HTTPS, multi -d
        cmd_res = parse_cloud_import_text(
            r'curl.exe ^"https://relay.example.com/v1/images/generations^" -H ^"Authorization: Bearer sk-cmd-123456^" -d ^{^\^"model^\^":^\^"gpt-image-1^\^"^}'
        )
        self.assertEqual((cmd_res["api_base"], cmd_res["api_key"], cmd_res["model"]), ("https://relay.example.com/v1", "sk-cmd-123456", "gpt-image-1"))

        ps_res = parse_cloud_import_text(
            'curl `\n  "https://relay.example.com/v1/images/generations" `\n  -H "Authorization: Bearer sk-ps-123456" `\n  -d "{`"model`":`"flux-pro`"}"'
        )
        self.assertEqual((ps_res["api_key"], ps_res["model"]), ("sk-ps-123456", "flux-pro"))

        ansi_res = parse_cloud_import_text(
            """curl https://relay.example.com/v1/chat/completions -H "Authorization: Bearer sk-ansi-1" -d $'{\\"model\\":\\"gpt-image-1\\",\\"note\\":\\"it\\'s ok\\"}'"""
        )
        self.assertEqual((ansi_res["api_key"], ansi_res["model"]), ("sk-ansi-1", "gpt-image-1"))

        ref_res = parse_cloud_import_text(
            'curl -e https://referer.example.com/page HTTPS://relay.example.com/v1/chat/completions -H"Authorization: Bearer sk-ref-1" --json \'{"model":"gpt-image-1"}\''
        )
        self.assertEqual((ref_res["api_base"], ref_res["api_key"], ref_res["model"]), ("https://relay.example.com/v1", "sk-ref-1", "gpt-image-1"))

        md_res = parse_cloud_import_text(
            'curl https://relay.example.com/v1/images/edits -d prompt=cat -d model=dall-e-2 --oauth2-bearer sk-oa2'
        )
        self.assertEqual((md_res["api_key"], md_res["model"], md_res["protocol"]), ("sk-oa2", "dall-e-2", "openai_edits"))

        # HTTP-08 & E2E-06: query secret stripped everywhere, no substring collision, leaf boundaries, .env keys
        leak_curl = parse_cloud_import_text(
            'curl "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-image:generateContent?key=AIzaSyLeak123&api-version=1" -H "Authorization: Bearer sk-other"'
        )
        self.assertNotIn("key=", leak_curl["api_base"])
        self.assertEqual(leak_curl["model"], "gemini-2.5-flash-image")
        self.assertEqual(leak_curl["api_base"], "https://generativelanguage.googleapis.com/v1beta?api-version=1")

        bailian_vid = parse_cloud_import_text(
            'curl https://dashscope.aliyuncs.com/api/v1/services/aigc/video-generation/video-synthesis -H "Authorization: Bearer sk-ds-1"'
        )
        self.assertEqual(bailian_vid["api_base"], "https://dashscope.aliyuncs.com/api/v1")

        mh_res = parse_cloud_import_text('curl https://relay.example.com/api/models-hub/v1 -H "Authorization: Bearer sk-1"')
        self.assertEqual(mh_res["api_base"], "https://relay.example.com/api/models-hub/v1")
        va_res = parse_cloud_import_text('curl https://relay.example.com/videos-api/v1 -H "Authorization: Bearer sk-1"')
        self.assertEqual(va_res["api_base"], "https://relay.example.com/videos-api/v1")

        env_img = parse_cloud_import_text(
            "GEMINI_BASE_URL=https://generativelanguage.googleapis.com/v1beta?key=AIzaSyEnv123\nOPENAI_IMAGE_MODEL=gpt-image-1"
        )
        self.assertNotIn("key=", env_img["api_base"])
        self.assertEqual(env_img["api_key"], "AIzaSyEnv123")
        self.assertEqual(env_img["model"], "gpt-image-1")

        dark_res = parse_cloud_import_text("https://dark.relay.com/v1\nsk-dark-123456")
        self.assertEqual(dark_res["protocol"], "auto")
        bfl_eu = parse_cloud_import_text("https://api.eu.bfl.ai/v1\nbfl-key-123456")
        self.assertEqual(bfl_eu["protocol"], "bfl_flux")

        # HTTP-16: SSRF metadata & CRLF blocked on import
        for bad_imp in (
            "http://0xA9FEA9FE/latest/meta-data\nsk-1",
            "http://2852039166/latest/meta-data\nsk-1",
            "http://[::ffff:169.254.169.254]\nsk-1",
            "http://metadata.google.internal.\nsk-1",
            "http://[fd00:ec2::254]\nsk-1",
            "http://relay.example.com:0/v1\nsk-1",
        ):
            r_imp = parse_cloud_import_text(bad_imp)
            self.assertEqual(r_imp["api_base"], "", f"Expected cleared: {bad_imp}")
        crlf_imp = parse_cloud_import_text('{"baseUrl":"https://relay.example.com/v1\\r\\nX-Evil: 1","apiKey":"sk-1"}')
        self.assertEqual(crlf_imp["api_base"], "")

        # HTTP-17: deep JSON nesting, non-string apiKey, .env comment with curl, CN punctuation, mj-api-secret, appcode
        with self.assertRaises(ValueError):
            parse_cloud_import_text('{"a":' * 3000 + '1' + '}' * 3000)
        j_ns = parse_cloud_import_text('{"baseUrl":"https://relay.example.com/v1","apiKey":["sk-list-1"]}')
        self.assertEqual(j_ns["api_key"], "")
        env_c = parse_cloud_import_text("# curl example\nOPENAI_BASE_URL=https://env.test/v1\nDASHSCOPE_API_KEY=sk-ds-99")
        self.assertEqual((env_c["source_type"], env_c["api_key"]), ("env", "sk-ds-99"))
        plain_cn = parse_cloud_import_text("以下是我的配置：\nhttps://relay.test/v1，密钥：sk-abc123")
        self.assertEqual((plain_cn["api_base"], plain_cn["api_key"]), ("https://relay.test/v1", "sk-abc123"))
        mj_c = parse_cloud_import_text('curl https://mj.test/mj/submit -H "mj-api-secret: mj-sec-1"')
        self.assertEqual((mj_c["api_key"], mj_c["auth_mode"]), ("mj-sec-1", "mj_secret"))
        ac_c = parse_cloud_import_text('curl https://ap.test/v1 -H "Authorization: APPCODE ac-123"')
        self.assertEqual((ac_c["api_key"], ac_c["auth_mode"], ac_c["warnings"]), ("ac-123", "appcode", []))

        # HTTP-23 & CS-PROV-02: Key prefix, truthful space warning, multiline key pool normalization, unsafe URL no proto leak
        k_pref = sanitize_api_key("Key sk-abc123")
        self.assertEqual((k_pref["key"], k_pref["valid"]), ("sk-abc123", True))
        k_sp = sanitize_api_key("sk-abc def")
        self.assertIn("空格", "".join(k_sp["warnings"]))
        k_ml = sanitize_api_key("sk-key1\nsk-key2")
        self.assertEqual((k_ml["key"], k_ml["valid"]), ("sk-key1,sk-key2", True))
        bad_proto = parse_cloud_import_text('curl https://metadata.google.internal/v1/chat/completions -H "Authorization: Bearer sk-bad"')
        self.assertEqual((bad_proto["api_base"], bad_proto["protocol"]), ("", "auto"))

    def test_audit_core_sec_regressions(self) -> None:
        import gzip
        import zstandard
        from app.cloud_http import (
            _classify_error_category,
            _decompress_gzip_or_deflate,
            _decompress_zstd,
            _normalize_proxy_scheme,
            _parse_windows_proxy_string,
            apply_tunnel_headers,
            decode_bytes_with_charset,
            resolve_cloud_image_protocol,
            strip_sensitive_headers,
        )
        from app.cloud_import import parse_cloud_import_text, sanitize_base_url

        # P1: strip_sensitive_headers covers Auth-Token / Session-Token / X-Session-Token
        stripped = strip_sensitive_headers(
            {
                "Auth-Token": "tok1",
                "Session-Token": "tok2",
                "X-Session-Token": "tok3",
                "Content-Type": "application/json",
            }
        )
        self.assertEqual(stripped, {"Content-Type": "application/json"})

        # P1: resolve_cloud_image_protocol precedence
        self.assertEqual(
            resolve_cloud_image_protocol("https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions", "qwen-vl-max"),
            "openai_chat",
        )
        self.assertEqual(
            resolve_cloud_image_protocol("https://dashscope.aliyuncs.com/compatible-mode/v1/images/generations", "gpt-image-1"),
            "openai_generations",
        )
        self.assertEqual(
            resolve_cloud_image_protocol("https://dashscope.aliyuncs.com/compatible-mode/v1/images/edits", "wanx-v1"),
            "openai_edits",
        )
        self.assertEqual(
            resolve_cloud_image_protocol("https://queue.fal.run/fal-ai/foo/images/edits", "flux"),
            "fal_queue",
        )
        self.assertEqual(
            resolve_cloud_image_protocol("https://api.bfl.ai/v1/images/generations", "flux"),
            "bfl_flux",
        )
        self.assertEqual(
            resolve_cloud_image_protocol("https://ark.myrelay.com/v1beta", "gemini-2.5-flash-image"),
            "gemini_native",
        )
        self.assertEqual(
            resolve_cloud_image_protocol("https://ark.cn-beijing.volces.com/api/v3", "seedream"),
            "openai_generations",
        )

        # P1: apply_tunnel_headers refuses explicit empty whitelist and empty env whitelist
        with patch.dict(
            os.environ,
            {
                "NAIWA_CF_ACCESS_CLIENT_ID": "fake-cf-id",
                "NAIWA_CF_ACCESS_CLIENT_SECRET": "fake-cf-secret",
                "NAIWA_CF_ACCESS_ALLOWED_ORIGINS": "",
            },
            clear=False,
        ):
            self.assertNotIn(
                "CF-Access-Client-Id",
                apply_tunnel_headers("https://evil.example.com/", {}, allowed_origins=[], allow_cf_access_env=True),
            )
            self.assertNotIn(
                "CF-Access-Client-Id",
                apply_tunnel_headers("https://evil.example.com/", {}, allowed_origins=None, allow_cf_access_env=True),
            )
        with patch.dict(
            os.environ,
            {
                "NAIWA_CF_ACCESS_CLIENT_ID": "fake-cf-id",
                "NAIWA_CF_ACCESS_CLIENT_SECRET": "fake-cf-secret",
                "NAIWA_CF_ACCESS_ALLOWED_ORIGINS": "https://allowed.example.com",
            },
            clear=False,
        ):
            self.assertEqual(
                apply_tunnel_headers("https://allowed.example.com/v1", {}, allow_cf_access_env=True).get("CF-Access-Client-Id"),
                "fake-cf-id",
            )
            self.assertNotIn(
                "CF-Access-Client-Id",
                apply_tunnel_headers("https://evil.example.com/v1", {}, allow_cf_access_env=True),
            )

        # P1: OpenAI classic HTTP 429 quota exhaustion classified as billing (zero retries)
        self.assertEqual(
            _classify_error_category(429, "You exceeded your current quota, please check your plan and billing details."),
            ("billing", False),
        )
        self.assertEqual(_classify_error_category(429, "Current quota reached"), ("billing", False))

        # P2: proxy userinfo with `/` and path with `@`
        self.assertEqual(
            _normalize_proxy_scheme("http://user:p/w@proxy.example.com:8080"),
            "http://user:p%2Fw@proxy.example.com:8080",
        )
        self.assertEqual(
            _normalize_proxy_scheme("http://user:pass@proxy.example.com:8080/foo@bar"),
            "http://user:pass@proxy.example.com:8080/foo@bar",
        )
        self.assertEqual(
            _normalize_proxy_scheme("http://user:p/w@[::1]:8080/a@b"),
            "http://user:p%2Fw@[::1]:8080/a@b",
        )
        # P3: PAC HTTPS proxy keeps https://
        self.assertEqual(
            _parse_windows_proxy_string("HTTPS proxy.example.com:443"),
            {"http": "https://proxy.example.com:443", "https": "https://proxy.example.com:443"},
        )

        # P2: Zstd >8MB truncation rejected & concatenated Gzip decoded completely
        big_raw = os.urandom(9 * 1024 * 1024)
        big_zstd = zstandard.ZstdCompressor().compress(big_raw)
        self.assertEqual(
            _decompress_zstd((big_zstd[i : i + 65536] for i in range(0, len(big_zstd), 65536)), 16 * 1024 * 1024),
            big_raw,
        )
        trunc_zstd = big_zstd[:-100]
        with self.assertRaisesRegex(RuntimeError, "不完整|损坏"):
            _decompress_zstd((trunc_zstd[i : i + 65536] for i in range(0, len(trunc_zstd), 65536)), 16 * 1024 * 1024)

        cat_gz = gzip.compress(b'{"a":1}') + gzip.compress(b'{"b":2}')
        self.assertEqual(
            _decompress_gzip_or_deflate((cat_gz[i : i + 8] for i in range(0, len(cat_gz), 8)), "gzip", 1024 * 1024),
            b'{"a":1}{"b":2}',
        )
        cat_gz_trunc = gzip.compress(b'{"a":1}') + gzip.compress(b'{"b":2}')[:-5]
        with self.assertRaisesRegex(RuntimeError, "不完整|损坏"):
            _decompress_gzip_or_deflate((cat_gz_trunc,), "gzip", 1024 * 1024)

        # P2: decode_bytes_with_charset BOM-less utf-16 heuristic + whitelist blocks unicode_escape / utf-7
        self.assertEqual(decode_bytes_with_charset(b"\x00a\x00b\x00c\x00d", "text/plain; charset=utf-16"), "abcd")
        self.assertEqual(decode_bytes_with_charset(b"a\x00b\x00c\x00d\x00", "text/plain; charset=utf-16"), "abcd")
        self.assertEqual(decode_bytes_with_charset(b"\\u0041", "text/plain; charset=unicode_escape"), "\\u0041")
        self.assertEqual(decode_bytes_with_charset(b"+ADw-script+AD4-", "text/plain; charset=utf-7"), "+ADw-script+AD4-")

        # P3: cloud_import fixes
        self.assertEqual(sanitize_base_url("https://relay.test/v1\r\nX-Evil: 1")["url"], "")
        q_imp = parse_cloud_import_text('{"baseUrl":"https://relay.test/v1?api-key=secret-qs-999","apiKey":""}')
        self.assertNotIn("secret-qs-999", q_imp["api_base"])
        self.assertEqual(q_imp["api_key"], "secret-qs-999")
        paren_imp = parse_cloud_import_text("https://relay.test/v1\n密钥：sk-abc12345（勿泄露）")
        self.assertEqual(paren_imp["api_key"], "sk-abc12345")
        curl_snake = parse_cloud_import_text('curl https://relay.test/v1/images/generations -d \'{"model":"flux","api_key":"sk-snake-123"}\'')
        self.assertEqual(curl_snake["api_key"], "sk-snake-123")
        ark_relay = parse_cloud_import_text("https://ark.myrelay.com/v1beta\nsk-rel-123")
        self.assertNotEqual(ark_relay["protocol"], "openai_generations")

    def test_cloud_security_audit_regressions(self) -> None:
        import time as _t
        from app.cloud_http import (
            _translate_request_exception,
            extract_url_query_secrets,
            is_cloud_key_optional,
            reset_thread_session,
            resolve_request_targets,
            resolve_url_safety,
            safe_http_stream,
            validate_target_url,
        )

        # 1. IPv6 Fake-IP (2001:2::/48) & dual-stack Fake-IP (198.18.x.x + 2001:2::x)
        dual_fake_dns = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.3.141", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:2::286", 443, 0, 0)),
        ]
        v6_fake_dns = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:2::286", 443, 0, 0))]
        mixed_bad_dns = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:2::286", 443, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ]
        self.assertEqual(
            resolve_url_safety("https://example.com/v1", getaddrinfo_fn=lambda *a, **k: dual_fake_dns).status,
            "FAKE_IP_PROXY_ONLY",
        )
        self.assertEqual(
            resolve_url_safety("https://example.com/v1", getaddrinfo_fn=lambda *a, **k: v6_fake_dns).status,
            "FAKE_IP_PROXY_ONLY",
        )
        self.assertEqual(
            resolve_url_safety("https://example.com/v1", getaddrinfo_fn=lambda *a, **k: mixed_bad_dns).status,
            "BLOCKED",
        )
        # Literal 2001:2::/48 MUST remain blocked even when a proxy is active
        self.assertFalse(validate_target_url("https://[2001:2::1]/v1", allow_loopback=False, allow_private_lan=True)[0])
        with (
            patch("app.cloud_http.should_use_proxy", return_value=True),
            patch("app.cloud_http.resolve_proxy_config", return_value={"https": "http://127.0.0.1:7890"}),
            patch("app.cloud_http.socket.getaddrinfo", return_value=dual_fake_dns),
        ):
            use_px, cands, _ = resolve_request_targets("https://example.com/v1")
            self.assertTrue(use_px)
            self.assertEqual(cands, [""])
            self.assertEqual(resolve_request_targets("https://[2001:2::1]/v1")[1], [])
        with (
            patch("app.cloud_http.should_use_proxy", return_value=False),
            patch("app.cloud_http.socket.getaddrinfo", return_value=dual_fake_dns),
        ):
            self.assertEqual(resolve_request_targets("https://example.com/v1")[1], [])

        # Custom ip_resolver returning [] MUST NOT fall through to real public DNS IPs even under proxy mode
        pub_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with (
            patch("app.cloud_http.should_use_proxy", return_value=True),
            patch("app.cloud_http.resolve_proxy_config", return_value={"https": "http://127.0.0.1:7890"}),
            patch("app.cloud_http.socket.getaddrinfo", return_value=pub_dns),
        ):
            self.assertEqual(
                resolve_request_targets("https://blocked.example/v1", ip_resolver=lambda *a, **k: [])[1],
                [],
            )

        # 2. HTTP/1.1 keep-alive reuse with cancel_event, stalled-body cancel & safe_http_stream pre-header cancel
        class _KeepAliveAndStallHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/keepalive":
                    body = json.dumps({"port": self.client_address[1]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/stalled-body":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    self.wfile.flush()
                    _t.sleep(3.0)
                    try:
                        self.wfile.write(b"x" * 1000)
                    except OSError:
                        pass
                    return
                if self.path == "/slow-headers":
                    _t.sleep(3.0)
                    body = b"ok"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                    except OSError:
                        pass
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveAndStallHandler)
        th_ka = threading.Thread(target=srv.serve_forever, daemon=True)
        th_ka.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            ev_ok = threading.Event()
            seen_ports: set[int] = set()
            t_ka = _t.monotonic()
            for _ in range(10):
                res = request_with_policy("GET", f"{base}/keepalive", allow_loopback=True, cancel_event=ev_ok)
                self.assertEqual(res.response.status_code, 200)
                seen_ports.add(int(res.response.json()["port"]))
            self.assertLess(_t.monotonic() - t_ka, 0.85)
            self.assertEqual(len(seen_ports), 1)
            self.assertEqual([t.name for t in threading.enumerate() if t.name == "naiwa-http-req" and t.is_alive()], [])

            # Stalled body after headers arrives MUST abort promptly on cancel_event
            ev_body = threading.Event()
            threading.Timer(0.10, ev_body.set).start()
            t_b = _t.monotonic()
            with self.assertRaises(InterruptedError):
                request_with_policy(
                    "GET", f"{base}/stalled-body", allow_loopback=True, max_retries=0, cancel_event=ev_body
                )
            self.assertLess(_t.monotonic() - t_b, 0.7)

            # safe_http_stream blocked BEFORE headers MUST abort promptly on cancel_event
            ev_sh = threading.Event()
            threading.Timer(0.10, ev_sh.set).start()
            t_sh = _t.monotonic()
            with self.assertRaises(InterruptedError):
                with safe_http_stream("GET", f"{base}/slow-headers", allow_loopback=True, cancel_event=ev_sh):
                    pass
            self.assertLess(_t.monotonic() - t_sh, 0.7)
        finally:
            reset_thread_session()
            srv.shutdown()
            srv.server_close()
            th_ka.join(timeout=2.0)

        # 3. Query-key `api-key` parity and ephemeral secret redaction in _translate_request_exception
        q_secs, has_cred = extract_url_query_secrets("https://relay.example/v1?api-key=ephemeral_ak_987654")
        self.assertEqual(q_secs, ["ephemeral_ak_987654"])
        self.assertTrue(has_cred)
        self.assertTrue(is_cloud_key_optional("https://relay.example/v1?api-key=ephemeral_ak_987654"))
        red_err = _translate_request_exception(
            requests.exceptions.ConnectionError("failed sending ephemeral_hdr_tok_554433"),
            "https://relay.example/v1",
            extra_secrets=("ephemeral_hdr_tok_554433",),
        )
        self.assertNotIn("ephemeral_hdr_tok_554433", red_err)

    def test_tracked_connection_fast_timeout_and_abort(self) -> None:
        import time as _t
        from app.cloud_http import _SocketTracker, _create_tracked_connection

        # 1. Fast TCP connect to an active loopback listener (with and without tracker)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        port = listener.getsockname()[1]
        stop = threading.Event()

        def _accept_once_loop() -> None:
            listener.settimeout(0.2)
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                    conn.close()
                except socket.timeout:
                    continue
                except OSError:
                    break

        acc_th = threading.Thread(target=_accept_once_loop, daemon=True)
        acc_th.start()
        try:
            t0 = _t.monotonic()
            for idx in range(10):
                tr = _SocketTracker() if idx % 2 == 0 else None
                s = _create_tracked_connection(("127.0.0.1", port), 5.0, None, None, tr)
                self.assertEqual(s.gettimeout(), 5.0)
                s.close()
            self.assertLess(_t.monotonic() - t0, 0.25)

            # 2. Sticky pre-aborted tracker immediately aborts newly created socket
            pre_aborted = _SocketTracker()
            pre_aborted.abort_all()
            with self.assertRaises(OSError):
                _create_tracked_connection(("127.0.0.1", port), 5.0, None, None, pre_aborted)
        finally:
            stop.set()
            listener.close()
            acc_th.join(timeout=2.0)

        # 3. Unbound loopback port respects short connect timeout / refusal and mid-connect abort
        tmp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tmp.bind(("127.0.0.1", 0))
        dead_port = tmp.getsockname()[1]
        tmp.close()

        t_to = _t.monotonic()
        with self.assertRaises((TimeoutError, ConnectionRefusedError)):
            _create_tracked_connection(("127.0.0.1", dead_port), 0.08, None, None, _SocketTracker())
        self.assertLess(_t.monotonic() - t_to, 0.6)

        tr_abort = _SocketTracker()
        threading.Timer(0.08, tr_abort.abort_all).start()
        t_ab = _t.monotonic()
        with self.assertRaises(OSError):
            _create_tracked_connection(("127.0.0.1", dead_port), 2.0, None, None, tr_abort)
        self.assertLess(_t.monotonic() - t_ab, 0.6)

    def test_wave2_transport_socks_cancel_redos_and_error_regressions(self) -> None:
        import errno as _errno
        import time as _t
        import zlib as _zlib
        from app.cloud_http import (
            _SocketTracker,
            _THREAD_LOCAL,
            _create_tracked_connection,
            decode_response_content,
            execute_cancellable_request,
            extract_trace_ids,
            reset_thread_session,
        )
        from app.cloud_import import _decode_bash_ansi_c_quotes

        # 1. SOCKS5 stalled handshake MUST abort promptly on cancel_event (not hang for full socket timeout)
        try:
            import socks as _socks_mod  # noqa: F401
        except ImportError:
            _socks_mod = None
        if _socks_mod is not None:
            socks_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            socks_srv.bind(("127.0.0.1", 0))
            socks_srv.listen(4)
            socks_port = socks_srv.getsockname()[1]
            stop_s = threading.Event()
            held: list[socket.socket] = []

            def _accept_and_hang() -> None:
                socks_srv.settimeout(0.15)
                while not stop_s.is_set():
                    try:
                        c, _ = socks_srv.accept()
                        held.append(c)
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            th_s = threading.Thread(target=_accept_and_hang, daemon=True)
            th_s.start()
            try:
                ev_socks = threading.Event()
                threading.Timer(0.12, ev_socks.set).start()
                t0 = _t.monotonic()
                with self.assertRaises(InterruptedError):
                    execute_cancellable_request(
                        "GET",
                        "http://example.com/",
                        proxies={"http": f"socks5h://127.0.0.1:{socks_port}"},
                        timeout=(3.0, 3.0),
                        cancel_event=ev_socks,
                    )
                self.assertLess(_t.monotonic() - t0, 0.9)
            finally:
                stop_s.set()
                for c in held:
                    try:
                        c.close()
                    except OSError:
                        pass
                socks_srv.close()
                th_s.join(timeout=1.5)
                reset_thread_session()

        # 2. _create_tracked_connection closes socket on non-OSError (inf/nan timeout) & handles select writable+exceptional
        closed_flags: list[bool] = []
        orig_sock_cls = socket.socket

        class _SpySock(orig_sock_cls):
            def close(self) -> None:
                closed_flags.append(True)
                super().close()

        with patch("app.cloud_http.socket.socket", _SpySock):
            with self.assertRaises((OverflowError, ValueError)):
                _create_tracked_connection(("127.0.0.1", 1), float("inf"), None, None, None)
        self.assertTrue(closed_flags, "socket must be closed on non-OSError timeout exception")

        if os.name == "nt":
            fake_sock = MagicMock()
            fake_sock.fileno.return_value = 42
            fake_sock.connect_ex.return_value = getattr(_errno, "WSAEWOULDBLOCK", 10035)
            fake_sock.getsockopt.return_value = 0
            with (
                patch("app.cloud_http.socket.socket", return_value=fake_sock),
                patch("app.cloud_http.select.select", return_value=([], [fake_sock], [fake_sock])),
            ):
                got_s = _create_tracked_connection(("127.0.0.1", 80), 2.0, None, None, None)
                self.assertIs(got_s, fake_sock)
                fake_sock.settimeout.assert_called_with(2.0)

        # 3. Cancelled gzip stream raises InterruptedError (not RuntimeError)
        class _CancelledGzipResp:
            def __init__(self, ev: threading.Event) -> None:
                self.headers = {"Content-Encoding": "gzip"}
                self._ev = ev
                self.raw = self
                self._sent = False

            def read1(self, n: int, decode_content: bool = False) -> bytes:
                del n, decode_content
                if not self._sent:
                    self._sent = True
                    comp = _zlib.compressobj(wbits=16 + _zlib.MAX_WBITS)
                    return comp.compress(b"partial-gzip-payload" * 32)
                self._ev.set()
                return b""

            def close(self) -> None:
                return

        ev_gz = threading.Event()
        with self.assertRaises(InterruptedError):
            decode_response_content(_CancelledGzipResp(ev_gz), cancel_event=ev_gz)  # type: ignore[arg-type]

        # 4. execute_cancellable_request separates trust_env=False and trust_env=True thread sessions
        reset_thread_session()
        try:
            r_no_env = execute_cancellable_request("GET", f"{self.mock.base}/v1/models", trust_env=False, timeout=(2, 2))
            r_no_env.close()
            r_env = execute_cancellable_request("GET", f"{self.mock.base}/v1/models", trust_env=True, timeout=(2, 2))
            r_env.close()
            sess_map = getattr(_THREAD_LOCAL, "sessions", {})
            self.assertIn("direct:plain", sess_map)
            self.assertIn("direct:plain:env", sess_map)
            self.assertFalse(sess_map["direct:plain"].trust_env)
            self.assertTrue(sess_map["direct:plain:env"].trust_env)
        finally:
            reset_thread_session()

        # 5. detect_embedded_error handles float('inf') & doubly nested/list errors; extract_trace_ids ignores bool/dict
        inf_code_err = detect_embedded_error(200, {"Content-Type": "application/json"}, "", {"code": float("inf"), "message": "boom"})
        self.assertIsNotNone(inf_code_err)
        inf_mm_err = detect_embedded_error(200, {"Content-Type": "application/json"}, "", {"base_resp": {"status_code": float("inf"), "status_msg": "mm"}})
        self.assertIsNotNone(inf_mm_err)
        deep_err = detect_embedded_error(200, {"Content-Type": "application/json"}, "", {"error": {"error": {"message": "deep upstream err"}}})
        self.assertIsNotNone(deep_err)
        self.assertIn("deep upstream err", deep_err["message"])
        list_err = detect_embedded_error(200, {"Content-Type": "application/json"}, "", {"error": [{"msg": "list err item"}]})
        self.assertIsNotNone(list_err)
        self.assertIn("list err item", list_err["message"])
        self.assertEqual(extract_trace_ids({}, {"id": True, "data": {"id": {"nested": 1}}, "output": {"task_id": False}}), {})

        # 6. cloud_import: ReDoS fixed, zero secret leak in warnings, malformed deep links, parens & truncated cURL
        t_redos = _t.monotonic()
        _decode_bash_ansi_c_quotes("$'" + "\\" * 200)
        self.assertLess(_t.monotonic() - t_redos, 0.1)

        leak_res = parse_cloud_import_text("https://user:SUPER_SECRET_999@relay.example.com/v1/console\nsk-abc123")
        self.assertEqual(leak_res["api_base"], "")
        self.assertNotIn("SUPER_SECRET_999", " ".join(leak_res["warnings"]))

        sb_res = sanitize_base_url("https://relay.example.com/v1/console?api_key=MY_QSEC_777")
        self.assertNotIn("MY_QSEC_777", " ".join(sb_res["warnings"]))

        with self.assertRaisesRegex(ValueError, "cherrystudio://"):
            parse_cloud_import_text("cherrystudio://[bad/providers?data=abc")
        with self.assertRaisesRegex(ValueError, "chatbox://"):
            parse_cloud_import_text("chatbox://[bad?config=abc")

        paren_url = parse_cloud_import_text("接口地址：(https://api.example.com/v1)\n密钥：sk-test-123456")
        self.assertEqual(paren_url["api_base"], "https://api.example.com/v1")
        exact_hash = parse_cloud_import_text("https://api.example.com/custom/ep#\nsk-test-123456")
        self.assertEqual(exact_hash["api_base"], "https://api.example.com/custom/ep")
        self.assertTrue(exact_hash["exact_url"])

        trunc_curl = parse_cloud_import_text(
            "curl 'https://api.example.com/v1/images/edits' -H 'Authorization: Bearer sk-trunc-999' -d '{\"model\":\"gpt-image-1\""
        )
        self.assertEqual(trunc_curl["api_base"], "https://api.example.com/v1")
        self.assertEqual(trunc_curl["api_key"], "sk-trunc-999")

    def test_wave3_tls_cancel_socks_redaction_and_import_edge_regressions(self) -> None:
        import time as _t
        from app.cloud_http import (
            _THREAD_LOCAL,
            _collect_request_secrets,
            _translate_request_exception,
            execute_cancellable_request,
            reset_thread_session,
        )
        from app.cloud_import import _decode_bash_ansi_c_quotes

        # 1. Direct HTTPS stalled TLS handshake MUST cancel promptly (SSLSocket detached before do_handshake)
        tls_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tls_srv.bind(("127.0.0.1", 0))
        tls_srv.listen(4)
        tls_port = tls_srv.getsockname()[1]
        tls_stop = threading.Event()
        tls_held: list[socket.socket] = []

        def _stall_tls() -> None:
            tls_srv.settimeout(0.15)
            while not tls_stop.is_set():
                try:
                    c, _ = tls_srv.accept()
                    tls_held.append(c)
                    c.settimeout(0.3)
                    try:
                        c.recv(4096)
                    except OSError:
                        pass
                except socket.timeout:
                    continue
                except OSError:
                    break

        th_tls = threading.Thread(target=_stall_tls, daemon=True)
        th_tls.start()
        try:
            ev_tls = threading.Event()
            threading.Timer(0.15, ev_tls.set).start()
            t0 = _t.monotonic()
            with self.assertRaises(InterruptedError):
                execute_cancellable_request(
                    "GET",
                    f"https://127.0.0.1:{tls_port}/",
                    timeout=(3.0, 3.0),
                    cancel_event=ev_tls,
                )
            self.assertLess(_t.monotonic() - t0, 0.9)
        finally:
            tls_stop.set()
            for c in tls_held:
                try:
                    c.close()
                except OSError:
                    pass
            tls_srv.close()
            th_tls.join(timeout=1.5)
            reset_thread_session()

        # 2. HTTPS-over-SOCKS5 stalled TLS handshake + IPv6 SOCKS5 proxy cancel + socks5 vs socks5h rdns
        try:
            import socks as _socks_mod
        except ImportError:
            _socks_mod = None
        if _socks_mod is not None:
            s5_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s5_srv.bind(("127.0.0.1", 0))
            s5_srv.listen(4)
            s5_port = s5_srv.getsockname()[1]
            s5_held: list[socket.socket] = []

            def _socks5_then_stall_tls() -> None:
                try:
                    c, _ = s5_srv.accept()
                    s5_held.append(c)
                    c.settimeout(1.0)
                    c.recv(256)
                    c.sendall(b"\x05\x00")
                    c.recv(256)
                    c.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
                    try:
                        c.recv(4096)
                    except OSError:
                        pass
                    _t.sleep(2.5)
                except OSError:
                    pass

            th_s5 = threading.Thread(target=_socks5_then_stall_tls, daemon=True)
            th_s5.start()
            try:
                ev_s5 = threading.Event()
                threading.Timer(0.18, ev_s5.set).start()
                t0 = _t.monotonic()
                with self.assertRaises(InterruptedError):
                    execute_cancellable_request(
                        "GET",
                        "https://example.com/",
                        proxies={"https": f"socks5h://127.0.0.1:{s5_port}"},
                        timeout=(3.0, 3.0),
                        cancel_event=ev_s5,
                    )
                self.assertLess(_t.monotonic() - t0, 0.9)
            finally:
                for c in s5_held:
                    try:
                        c.close()
                    except OSError:
                        pass
                s5_srv.close()
                th_s5.join(timeout=1.5)
                reset_thread_session()

            # Verify socks5 (rdns=False) vs socks5h (rdns=True) & credential redaction in SOCKS errors
            seen_rdns: list[bool] = []

            def _spy_set_proxy(self_s: Any, proxy_type: Any = None, addr: Any = None, port: Any = None, rdns: bool = True, username: Any = None, password: Any = None) -> None:
                del self_s, proxy_type, addr, port, username, password
                seen_rdns.append(bool(rdns))
                raise _socks_mod.GeneralProxyError("SOCKS auth failed for myuser:UltraSecret99@proxy")

            with patch.object(_socks_mod.socksocket, "set_proxy", _spy_set_proxy):
                for scheme in ("socks5", "socks5h"):
                    with self.assertRaises(Exception) as cm_s:
                        execute_cancellable_request(
                            "GET",
                            "http://example.com/",
                            proxies={"http": f"{scheme}://myuser:UltraSecret99@127.0.0.1:1080"},
                            timeout=(1.0, 1.0),
                            cancel_event=threading.Event(),
                        )
                    self.assertNotIn("UltraSecret99", str(cm_s.exception))
                    reset_thread_session()
            self.assertEqual(seen_rdns, [False, True])

        # 3. Proxy credential redaction (username-only tokens & decoded passwords) + distinct proxy session isolation
        px_secrets = _collect_request_secrets(
            "https://api.example.com/v1",
            proxies={"https": "socks5h://tok_only_999@127.0.0.1:1080", "http": "http://u:p%40ssWord88@127.0.0.1:8080"},
        )
        self.assertIn("tok_only_999", px_secrets)
        self.assertIn("p@ssWord88", px_secrets)
        tr_tok = _translate_request_exception(
            Exception("connect socks5h://tok_only_999@127.0.0.1:1080 failed (pwd=p@ssWord88)"),
            "https://api.example.com/v1",
            extra_secrets=px_secrets,
        )
        self.assertNotIn("tok_only_999", tr_tok)
        self.assertNotIn("p@ssWord88", tr_tok)

        # Two distinct proxy configs get isolated pooled sessions (keyed by proxy:<fp>)
        reset_thread_session()
        try:
            s_p1 = execute_cancellable_request
            del s_p1
            from app.cloud_http import _get_thread_session, _proxy_fingerprint

            fp_a = _proxy_fingerprint({"http": "http://127.0.0.1:8081"})
            fp_b = _proxy_fingerprint({"http": "http://127.0.0.1:8082"})
            sa = _get_thread_session(key=f"proxy:{fp_a}", trust_env=False, proxy_fingerprint=fp_a)
            sb = _get_thread_session(key=f"proxy:{fp_b}", trust_env=False, proxy_fingerprint=fp_b)
            self.assertIsNot(sa, sb)
            sess_map = getattr(_THREAD_LOCAL, "sessions", {})
            self.assertIn(f"proxy:{fp_a}", sess_map)
            self.assertIn(f"proxy:{fp_b}", sess_map)
        finally:
            reset_thread_session()

        # 4. cloud_import: full Bash ANSI-C escapes (\xHH UTF-8, \uHHHH, \UHHHHHHHH, \NNN, \0NNN), odd backslashes
        ansi_hex = parse_cloud_import_text(r"curl 'https://api.example.com/v1/images/edits' -H $'Authorization: Bearer sk-\x61\x62\x63'")
        self.assertEqual(ansi_hex["api_key"], "sk-abc")
        ansi_uni = parse_cloud_import_text(r"curl 'https://api.example.com/v1/images/edits' -H $'Authorization: Bearer sk-\u0061\U00000062\143\0144'")
        self.assertEqual(ansi_uni["api_key"], "sk-abcd")
        self.assertIn("奶", _decode_bash_ansi_c_quotes(r"$'\xe5\xa5\xb6'"))
        ansi_odd = parse_cloud_import_text(r"curl 'https://api.example.com/v1/images/edits' -H $'Authorization: Bearer sk-a\\\'b'")
        self.assertEqual(ansi_odd["api_key"], r"sk-a\'b")

        # 5. cloud_import: PowerShell curl.exe keeps literal `^` in key, CMD `^ ` trailing space continuation, fallback `-H ""` & JSON `\n`
        ps_caret = parse_cloud_import_text(
            'curl.exe "https://api.example.com/v1/images/generations" `  \r\n  -H "Authorization: Bearer sk-ps^caret99" ` \r\n  --data-binary "{`"model`":`"flux-pro`"}"'
        )
        self.assertEqual((ps_caret["api_key"], ps_caret["model"]), ("sk-ps^caret99", "flux-pro"))

        cmd_trail = parse_cloud_import_text(
            'curl ^"https://api.example.com/v1/images/generations^" ^  \r\n  -H ^"Authorization: Bearer sk-cmd-trail^" ^ \r\n  --data-raw ^"^{^\\^"model^\\^":^\\^"dall-e-3^\\^"^}^"'
        )
        self.assertEqual((cmd_trail["api_key"], cmd_trail["model"]), ("sk-cmd-trail", "dall-e-3"))

        fb_empty = parse_cloud_import_text(
            'curl -H "" -H "Authorization: Bearer sk-after-empty" "https://api.example.com/v1/images/edits" -d "{\\"model\\":\\"gpt-image-1\\",\\"p\\":\\"a\\nb\\"}" -H "unclosed'
        )
        self.assertEqual((fb_empty["api_base"], fb_empty["api_key"], fb_empty["model"]), ("https://api.example.com/v1", "sk-after-empty", "gpt-image-1"))

        # 6. cloud_import: cherrystudio:// / chatbox:// URL-safe base64 with embedded %0A newlines & missing/extra padding
        raw_cs = json.dumps({"baseUrl": "https://cs.example.com/v1", "apiKey": "sk-cs-wrap+/?_"}).encode("utf-8")
        b64_cs = base64.urlsafe_b64encode(raw_cs).decode("ascii").rstrip("=")
        wrapped_cs = f"{b64_cs[:12]}%0A{b64_cs[12:]}==="
        res_cs = parse_cloud_import_text(f"cherrystudio://providers/api-keys?v=1&data={wrapped_cs}")
        self.assertEqual((res_cs["api_base"], res_cs["api_key"]), ("https://cs.example.com/v1", "sk-cs-wrap+/?_"))
        res_cb = parse_cloud_import_text(f"chatbox://import?config={wrapped_cs}")
        self.assertEqual((res_cb["api_base"], res_cb["api_key"]), ("https://cs.example.com/v1", "sk-cs-wrap+/?_"))

    def test_wave4_ssl_leak_tunnel_cancel_pac_eviction_and_import_redteam(self) -> None:
        import gc as _gc
        import ssl as _ssl
        import time as _t
        import weakref as _weakref
        from app import cloud_http
        from app.cloud_http import (
            _MAX_THREAD_SESSIONS,
            _SocketTracker,
            _THREAD_LOCAL,
            _attach_ssl_socket_tracker,
            _bind_socket_tracker,
            _get_thread_session,
            _proxy_fingerprint,
            _translate_request_exception,
            execute_cancellable_request,
            reset_thread_session,
        )
        from app.cloud_import import _decode_bash_ansi_c_quotes

        # 1. Dynamic per-context SSLSocket subclasses (e.g. truststore >= 0.10.5 or local subclasses) MUST NOT leak
        try:
            import truststore as _ts
        except ImportError:
            _ts = None
        if _ts is not None:
            wrefs: list[Any] = []
            for _ in range(8):
                ts_ctx = _ts.SSLContext(_ssl.PROTOCOL_TLS_CLIENT)
                orig_cls = ts_ctx._ctx.sslsocket_class
                _attach_ssl_socket_tracker(ts_ctx)
                wrefs.append(_weakref.ref(ts_ctx))
                if orig_cls is not _ssl.SSLSocket:
                    wrefs.append(_weakref.ref(ts_ctx._ctx.sslsocket_class))
                del ts_ctx, orig_cls
            _gc.collect()
            self.assertEqual(sum(1 for r in wrefs if r() is not None), 0)

        dyn_wrefs: list[Any] = []
        for _ in range(8):
            class _DynSSLSocket(_ssl.SSLSocket):
                pass

            dctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_CLIENT)
            dctx.sslsocket_class = _DynSSLSocket
            _attach_ssl_socket_tracker(dctx)
            dyn_wrefs.append(_weakref.ref(dctx))
            dyn_wrefs.append(_weakref.ref(dctx.sslsocket_class))
            del dctx, _DynSSLSocket
        _gc.collect()
        self.assertEqual(sum(1 for r in dyn_wrefs if r() is not None), 0)

        # 2. Shared SSLContext: concurrent attach, wrap_bio/MemoryBIO, do_handshake_on_connect=False & untracked threads
        shared_ctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_CLIENT)
        shared_ctx.check_hostname = False
        shared_ctx.verify_mode = _ssl.CERT_NONE
        attach_errs: list[BaseException] = []

        def _worker_attach() -> None:
            try:
                for _ in range(10):
                    _attach_ssl_socket_tracker(shared_ctx)
            except BaseException as exc:
                attach_errs.append(exc)

        ths = [threading.Thread(target=_worker_attach) for _ in range(4)]
        for th in ths:
            th.start()
        for th in ths:
            th.join(timeout=2.0)
        self.assertEqual(attach_errs, [])
        real_shared_ctx = getattr(shared_ctx, "_ctx", shared_ctx)
        self.assertTrue(getattr(real_shared_ctx.sslsocket_class, "_naiwa_tracked_ssl", False))

        # wrap_bio / MemoryBIO remains completely unaffected
        ssl_obj = shared_ctx.wrap_bio(_ssl.MemoryBIO(), _ssl.MemoryBIO(), server_side=False)
        self.assertIsInstance(ssl_obj, _ssl.SSLObject)

        # do_handshake_on_connect=False registers socket immediately before do_handshake() is called
        s_a, s_b = socket.socketpair()
        try:
            tr = _SocketTracker()
            with _bind_socket_tracker(tr):
                ws = shared_ctx.wrap_socket(s_a, do_handshake_on_connect=False)
                self.assertIn(ws, tr._socks)
                tr.abort_all()
                self.assertEqual(ws.fileno(), -1)
                with self.assertRaises(OSError):
                    ws.do_handshake()
        finally:
            s_b.close()
            try:
                s_a.close()
            except OSError:
                pass

        # Untracked thread sharing the same SSLContext wraps cleanly without interference
        s_u1, s_u2 = socket.socketpair()
        untracked_ok: list[bool] = []

        def _untracked_wrap() -> None:
            ws_u = shared_ctx.wrap_socket(s_u1, do_handshake_on_connect=False)
            try:
                untracked_ok.append(ws_u.fileno() != -1)
            finally:
                ws_u.close()

        th_u = threading.Thread(target=_untracked_wrap)
        th_u.start()
        th_u.join(timeout=2.0)
        s_u2.close()
        self.assertEqual(untracked_ok, [True])

        # 3. HTTPS tunneling proxy (`https://` proxy tunneling `https://` target) TLS stall cancels promptly!
        px_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        px_srv.bind(("127.0.0.1", 0))
        px_srv.listen(4)
        px_port = px_srv.getsockname()[1]
        px_held: list[socket.socket] = []

        def _hang_https_tunnel_proxy() -> None:
            px_srv.settimeout(0.5)
            try:
                c, _ = px_srv.accept()
                px_held.append(c)
                c.settimeout(0.5)
                try:
                    c.recv(4096)
                except OSError:
                    pass
                _t.sleep(2.5)
            except OSError:
                pass

        th_px = threading.Thread(target=_hang_https_tunnel_proxy, daemon=True)
        th_px.start()
        try:
            ev_px = threading.Event()
            threading.Timer(0.15, ev_px.set).start()
            t0 = _t.monotonic()
            with self.assertRaises(InterruptedError):
                execute_cancellable_request(
                    "GET",
                    "https://example.com/",
                    proxies={"https": f"https://127.0.0.1:{px_port}"},
                    timeout=(2.5, 2.5),
                    cancel_event=ev_px,
                )
            self.assertLess(_t.monotonic() - t0, 0.9)
        finally:
            for c in px_held:
                try:
                    c.close()
                except OSError:
                    pass
            px_srv.close()
            th_px.join(timeout=2.0)
            reset_thread_session()

        # 4. Per-thread `proxy:<fp>` LRU eviction caps distinct PAC sessions & closes every evicted session
        reset_thread_session()
        evicted_closed: list[Any] = []
        orig_close_safely = cloud_http._close_session_safely

        def _spy_close_safely(sess_obj: Any) -> None:
            if sess_obj is not None:
                evicted_closed.append(sess_obj)
            orig_close_safely(sess_obj)

        try:
            with patch("app.cloud_http._close_session_safely", side_effect=_spy_close_safely):
                total_distinct = _MAX_THREAD_SESSIONS + 9
                for idx in range(total_distinct):
                    fp = _proxy_fingerprint({"https": f"http://127.0.0.1:{9100 + idx}"})
                    _get_thread_session(key=f"proxy:{fp}", trust_env=False, proxy_fingerprint=fp)
                sess_map = getattr(_THREAD_LOCAL, "sessions", {})
                self.assertEqual(len(sess_map), _MAX_THREAD_SESSIONS)
                self.assertEqual(len(evicted_closed), 9)
        finally:
            reset_thread_session()

        # 5. Proxy userinfo containing literal `@` in password is still redacted in error messages
        red_at = _translate_request_exception(
            Exception("tunnel failed via http://user:p@ssSecret@127.0.0.1:7890/path"),
            "https://api.example.com/v1",
        )
        self.assertNotIn("p@ssSecret", red_at)
        self.assertNotIn("ssSecret", red_at)

        # 6. cloud_import red-team: surrogates/out-of-range escapes, `-d @file`, giant deep-link DoS, no double-unquote, model ctrl chars
        for bad_esc in (r"$'\uD800'", r"$'\uDFFF'", r"$'\UFFFFFFFF'", r"$'\U00110000'"):
            dec_esc = _decode_bash_ansi_c_quotes(bad_esc)
            dec_esc.encode("utf-8")  # must never produce lone surrogates

        at_res = parse_cloud_import_text(
            'curl https://api.example.com/v1/images/edits -H "Authorization: Bearer sk-at-1" -d @/etc/passwd -d "@/tmp/a&model=EVIL_FILE"'
        )
        self.assertEqual((at_res["api_base"], at_res["api_key"], at_res["model"]), ("https://api.example.com/v1", "sk-at-1", ""))

        t_dos = _t.monotonic()
        with self.assertRaisesRegex(ValueError, "体积过大"):
            parse_cloud_import_text("cherrystudio://providers/api-keys?v=1&data=" + ("A" * 600_000))
        self.assertLess(_t.monotonic() - t_dos, 0.15)
        with self.assertRaisesRegex(ValueError, "体积过大"):
            parse_cloud_import_text("chatbox://import?config=" + ("A" * 600_000))

        cb_pct_url = "chatbox://import?config=" + urllib.parse.quote(
            json.dumps({"apiHost": "https://api.example.com/v1", "apiKey": "sk-100%25real"})
        )
        self.assertEqual(parse_cloud_import_text(cb_pct_url)["api_key"], "sk-100%25real")

        ctrl_m = parse_cloud_import_text(
            '{"baseUrl":"https://api.example.com/v1","apiKey":"sk-1","model":"gpt-image-1\\u0000\\r\\nevil"}'
        )
        self.assertEqual(ctrl_m["model"], "gpt-image-1evil")

        # 7. _force_abort_socket unwraps SSLTransport-like wrappers lacking shutdown(); br/zstd preserve TimeoutError
        import socket as _abort_sock
        from app.cloud_http import _decompress_brotli, _decompress_zstd, _force_abort_socket

        inner_events: list[str] = []

        class _InnerSock:
            def shutdown(self, how: int) -> None:
                inner_events.append(f"shutdown:{how}")

            def close(self) -> None:
                inner_events.append("close")

        class _NoShutdownTransport:
            def __init__(self, inner: Any) -> None:
                self.socket = inner

            def close(self) -> None:
                inner_events.append("transport_close")

        _force_abort_socket(_NoShutdownTransport(_InnerSock()))
        self.assertIn("transport_close", inner_events)
        self.assertIn(f"shutdown:{_abort_sock.SHUT_RDWR}", inner_events)
        self.assertIn("close", inner_events)

        def _timeout_iter():
            yield b""
            raise TimeoutError("mid-stream timeout")

        with self.assertRaises(TimeoutError):
            _decompress_brotli(_timeout_iter(), 1024 * 1024)
        with self.assertRaises(TimeoutError):
            _decompress_zstd(_timeout_iter(), 1024 * 1024)

    def test_wave1_storage_hardening_w01_b08_n09_w12_n14(self) -> None:
        import errno as _errno
        import gzip
        import io as _io
        import zipfile
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest.mock import MagicMock, patch
        import brotli
        import zstandard

        from app.cloud_http import append_cloud_audit_record
        from app.cloud_media import download_media_safely, parse_content_disposition_filename
        from app.cloud_parsers import _extract_zip_media

        # 1. W-01: download_media_safely blocks gzip/br/zstd decompression bombs in streaming mode (real HTTP)
        bomb_plain = b"\x00" * (2 * 1024 * 1024)
        bombs = {
            "/bomb-gzip": ("gzip", gzip.compress(bomb_plain)),
            "/bomb-br": ("br", brotli.compress(bomb_plain)),
            "/bomb-zstd": ("zstd", zstandard.ZstdCompressor().compress(bomb_plain)),
        }

        class _BombHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path in bombs:
                    enc, payload = bombs[self.path]
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Encoding", enc)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(404)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _BombHandler)
        t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
        t_srv.start()
        try:
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            for path_k in bombs:
                dst_b = self.tmp_dir / f"w01_{path_k.strip('/')}.mp4"
                with self.assertRaisesRegex(RuntimeError, "安全上限"):
                    download_media_safely(
                        f"{base_url}{path_k}",
                        dst_b,
                        media_kind="video",
                        allow_loopback=True,
                        max_bytes=256 * 1024,
                    )
                self.assertFalse(dst_b.exists())
                self.assertEqual(list(self.tmp_dir.glob(f".{dst_b.name}.*.part")), [])
        finally:
            srv.shutdown()
            srv.server_close()
            t_srv.join(timeout=2.0)

        # 2. B-08: disk-full ENOSPC & disk PermissionError raise immediately with Chinese message & ZERO Range retries
        open_calls = {"n": 0}

        def _fake_stream_open(*a: Any, **k: Any) -> Any:
            open_calls["n"] += 1
            r = MagicMock(
                status_code=200,
                headers={"Content-Type": "image/png", "Content-Length": "4096"},
            )
            r.iter_content.return_value = iter([b"\x89PNG\r\n\x1a\n" + b"x" * 1024])
            cm = MagicMock()
            cm.__enter__.return_value = r
            cm.__exit__.return_value = False
            return cm

        class _EnospcFile:
            def __enter__(self):
                return self

            def __exit__(self, *a: Any):
                return False

            def write(self, data: bytes) -> int:
                raise OSError(_errno.ENOSPC, "No space left on device")

            def flush(self) -> None:
                return None

        dst_full = self.tmp_dir / "disk_full.png"
        with patch("builtins.open", return_value=_EnospcFile()):
            with self.assertRaisesRegex(RuntimeError, "磁盘空间已满"):
                download_media_safely(
                    "https://cdn.example.com/a.png",
                    dst_full,
                    media_kind="image",
                    ip_resolver=lambda *a, **k: ["93.184.216.34"],
                    stream_opener=_fake_stream_open,
                )
        self.assertEqual(open_calls["n"], 1, "Must NOT retry HTTP Range requests on disk-full ENOSPC")

        open_calls["n"] = 0

        class _PermFile(_EnospcFile):
            def write(self, data: bytes) -> int:
                raise PermissionError("Read-only folder")

        with patch("builtins.open", return_value=_PermFile()):
            with self.assertRaisesRegex(RuntimeError, "写入权限"):
                download_media_safely(
                    "https://cdn.example.com/b.png",
                    self.tmp_dir / "disk_ro.png",
                    media_kind="image",
                    ip_resolver=lambda *a, **k: ["93.184.216.34"],
                    stream_opener=_fake_stream_open,
                )
        self.assertEqual(open_calls["n"], 1, "Must NOT retry HTTP Range requests on disk PermissionError")

        # 3. N-09: hardened parse_content_disposition_filename
        self.assertEqual(parse_content_disposition_filename('attachment; filename="CON.mp4"'), "naiwa_CON.mp4")
        self.assertEqual(parse_content_disposition_filename('attachment; filename="nul"'), "naiwa_nul")
        self.assertEqual(parse_content_disposition_filename('attachment; filename="com1.tar.gz"'), "naiwa_com1.tar.gz")
        self.assertEqual(parse_content_disposition_filename('attachment; filename="LPT9.png"'), "naiwa_LPT9.png")
        ads_san = parse_content_disposition_filename('attachment; filename="vid.mp4:evilstream"')
        self.assertNotIn(":", ads_san)
        self.assertEqual(parse_content_disposition_filename('attachment; filename="---evil?.mp4...   "'), "evil.mp4")
        bidi_san = parse_content_disposition_filename('attachment; filename="a\u202e4pm.png"')
        self.assertNotIn("\u202e", bidi_san)
        long_san = parse_content_disposition_filename(f'attachment; filename="{"a" * 180}.mp4"')
        self.assertLessEqual(len(long_san), 120)
        self.assertTrue(long_san.endswith(".mp4"))
        self.assertEqual(
            parse_content_disposition_filename("attachment; filename*=UTF-8''%E5%A5%B6%E8%9B%99.png"),
            "奶蛙.png",
        )

        # 4. W-12: append_cloud_audit_record rotates at max_bytes (keeping .1-.3) and supports state_dir
        rot_state = self.tmp_dir / "audit_state_rot"
        for i in range(12):
            append_cloud_audit_record(
                None,
                {"kind": "image", "idx": i, "pad": "x" * 120},
                state_dir=rot_state,
                max_bytes=220,
                backup_count=3,
            )
        logs_d = rot_state / "logs"
        self.assertTrue((logs_d / "cloud_audit.jsonl").is_file())
        self.assertTrue((logs_d / "cloud_audit.jsonl.1").is_file())
        self.assertTrue((logs_d / "cloud_audit.jsonl.2").is_file())
        self.assertTrue((logs_d / "cloud_audit.jsonl.3").is_file())
        self.assertFalse((logs_d / "cloud_audit.jsonl.4").exists())

        # 5. N-14: _extract_zip_media counts empty dirs and traversal entries BEFORE _MAX_ZIP_ENTRIES
        zbuf_dirs = _io.BytesIO()
        with zipfile.ZipFile(zbuf_dirs, "w") as zf:
            for i in range(40):
                zf.writestr(f"empty_dir_{i}/", b"")
        with self.assertRaisesRegex(ValueError, "超过安全上限"):
            _extract_zip_media(zbuf_dirs.getvalue())

        zbuf_trav = _io.BytesIO()
        with zipfile.ZipFile(zbuf_trav, "w") as zf:
            for i in range(40):
                zf.writestr(f"../escape_{i}.png", b"x")
        with self.assertRaisesRegex(ValueError, "超过安全上限"):
            _extract_zip_media(zbuf_trav.getvalue())


if __name__ == "__main__":
    unittest.main()

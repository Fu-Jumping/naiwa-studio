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
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)
        self.mock = _Stage1MockServer().start()
        self.addCleanup(self.mock.stop)
        self.cdn = _Stage1MockServer().start()
        self.addCleanup(self.cdn.stop)
        self.mock.redir_target = f"{self.cdn.base}/final-media.mp4"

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

            # R1-464: safe_http_stream & download_media_safely attach env CF-Access creds on allowed origin
            # (/redir-strip) and strip/omit them on cross-origin redirect target (/final-media.mp4)
            with safe_http_stream(
                "GET",
                f"{self.mock.base}/redir-strip",
                allow_loopback=True,
                allow_cf_access_env=True,
                cf_access_origins={self.mock.base},
            ) as resp:
                self.assertEqual(resp.status_code, 302)
                redir_loc = resp.headers["Location"]
            origin_hdrs = self.mock.last_headers["GET /redir-strip"]
            self.assertEqual(origin_hdrs.get("cf-access-client-id"), "FAKE_CF_ID_12345")
            self.assertEqual(origin_hdrs.get("cf-access-client-secret"), "FAKE_CF_SECRET_67890")

            with safe_http_stream(
                "GET",
                redir_loc,
                allow_loopback=True,
                allow_cf_access_env=True,
                cf_access_origins={self.mock.base},
            ) as resp2:
                self.assertEqual(resp2.status_code, 200)
                _ = resp2.content
            cdn_hdrs = self.cdn.last_headers["GET /final-media.mp4"]
            self.assertNotIn("cf-access-client-id", cdn_hdrs)
            self.assertNotIn("cf-access-client-secret", cdn_hdrs)

            with patch.dict(os.environ, {"NAIWA_CF_ACCESS_ALLOWED_ORIGINS": self.mock.base}, clear=False):
                self.mock.last_headers.pop("GET /redir-strip", None)
                self.cdn.last_headers.pop("GET /final-media.mp4", None)
                dl_cf = download_media_safely(
                    f"{self.mock.base}/redir-strip",
                    self.tmp_dir / "cf_redir.mp4",
                    media_kind="video",
                    api_base=self.mock.base,
                    allow_loopback=True,
                )
                self.assertEqual(dl_cf["magic"], "mp4")
                self.assertEqual(
                    self.mock.last_headers["GET /redir-strip"].get("cf-access-client-id"),
                    "FAKE_CF_ID_12345",
                )
                self.assertNotIn("cf-access-client-id", self.cdn.last_headers["GET /final-media.mp4"])
                self.assertNotIn("cf-access-client-secret", self.cdn.last_headers["GET /final-media.mp4"])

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
            s5_stop = threading.Event()

            def _socks5_then_stall_tls() -> None:
                s5_srv.settimeout(0.5)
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
                    s5_stop.wait(timeout=2.5)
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
                s5_stop.set()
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
        px_stop = threading.Event()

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
                px_stop.wait(timeout=2.5)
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
            px_stop.set()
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

    def test_r1_pkg05_cloud_http_regressions(self) -> None:
        import ctypes
        import datetime
        import email.utils
        import gzip
        import time as _t
        import zlib
        from app import cloud_http, logging_setup

        # R1-122: Cloud metadata blocklist covers Tencent .com, Azure WireServer, and AWS IPv6 fd00:ec2::/112
        for bad_meta in (
            "http://metadata.tencentyun.com/",
            "http://168.63.129.16/",
            "http://[fd00:ec2::253]/",
            "http://[fd00:ec2::123]/",
            "http://[fd00:ec2::1]/",
        ):
            for lan_flag in (False, True):
                ok, _ = cloud_http.validate_target_url(bad_meta, allow_loopback=False, allow_private_lan=lan_flag)
                self.assertFalse(ok, f"Expected blocked ({lan_flag}): {bad_meta}")
        self.assertFalse(cloud_http.is_private_lan_ip(ipaddress.IPv4Address("168.63.129.16")))
        self.assertFalse(cloud_http.is_private_lan_ip(ipaddress.IPv6Address("fd00:ec2::253")))
        self.assertFalse(cloud_http.is_private_lan_ip(ipaddress.IPv6Address("fd00:ec2::123")))

        # R1-124 & R1-162: PAC strips path/query/fragment/userinfo, sets WinHttpSetTimeouts, and caches results
        if os.name == "nt":
            pac_seen_urls: list[str] = []
            timeout_calls: list[tuple[Any, ...]] = []
            fake_proxy_buf = ctypes.create_unicode_buffer("PROXY 127.0.0.1:7890")
            fake_proxy_addr = ctypes.addressof(fake_proxy_buf)

            fake_winhttp = MagicMock()
            fake_winhttp.WinHttpOpen.return_value = 0x1234

            def _fake_set_timeouts(*args: Any) -> int:
                timeout_calls.append(args)
                return 1

            def _fake_get_proxy(_sess: Any, target_url: str, _opts: Any, info_ptr: Any) -> int:
                pac_seen_urls.append(target_url)
                info_obj = info_ptr._obj
                info_obj.dwAccessType = 3
                info_obj.lpszProxy = fake_proxy_addr
                info_obj.lpszProxyBypass = None
                return 1

            fake_winhttp.WinHttpSetTimeouts.side_effect = _fake_set_timeouts
            fake_winhttp.WinHttpGetProxyForUrl.side_effect = _fake_get_proxy
            fake_kernel32 = MagicMock()

            cloud_http._PAC_CACHE.clear()
            try:
                with (
                    patch.object(ctypes.windll, "winhttp", fake_winhttp),
                    patch.object(ctypes.windll, "kernel32", fake_kernel32),
                ):
                    px1 = cloud_http._resolve_windows_pac_proxy(
                        "https://api.example.com/proxy/SUPER_SECRET/v1?key=AIzaSyLeak999#frag",
                        "http://pac.local/proxy.pac",
                    )
                    px2 = cloud_http._resolve_windows_pac_proxy(
                        "https://api.example.com/other/path?token=ANOTHER_SECRET",
                        "http://pac.local/proxy.pac",
                    )
                self.assertEqual(px1, {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"})
                self.assertEqual(px2, px1)
                self.assertEqual(pac_seen_urls, ["https://api.example.com/"])
                self.assertEqual(timeout_calls, [(0x1234, 2000, 2000, 2000, 2000)])
            finally:
                cloud_http._PAC_CACHE.clear()

        # R1-128: cap stacked Content-Encoding layers (<=3), bound compressed wire bytes (empty-frame bomb), finite wall_timeout
        import types as _types

        stacked = b'{"ok":true}'
        for _ in range(4):
            stacked = zlib.compress(stacked)
        r_stack = _types.SimpleNamespace(
            headers={"Content-Encoding": "deflate, deflate, deflate, deflate"},
            _content_consumed=True,
            _content=stacked,
            _naiwa_decoded=False,
            raw=None,
            close=lambda: None,
        )
        with self.assertRaisesRegex(RuntimeError, "层数"):
            cloud_http.decode_response_content(r_stack, max_decompressed_bytes=4096)  # type: ignore[arg-type]

        empty_gz_bomb = gzip.compress(b"") * 1000
        self.assertGreater(len(empty_gz_bomb), 10000)
        r_empty_bomb = _types.SimpleNamespace(
            headers={"Content-Encoding": "gzip"},
            _content_consumed=True,
            _content=empty_gz_bomb,
            _naiwa_decoded=False,
            raw=None,
            close=lambda: None,
        )
        with self.assertRaisesRegex(RuntimeError, "安全上限"):
            cloud_http.decode_response_content(r_empty_bomb, max_decompressed_bytes=1024)  # type: ignore[arg-type]

        seen_wall: list[Any] = []
        orig_iter_raw = cloud_http._iter_raw_chunks

        def _spy_iter_raw(*args: Any, **kwargs: Any):
            seen_wall.append(kwargs.get("wall_timeout"))
            return orig_iter_raw(*args, **kwargs)

        r_plain = _types.SimpleNamespace(
            headers={},
            _content_consumed=True,
            _content=b"ok",
            _naiwa_decoded=False,
            raw=None,
            close=lambda: None,
        )
        with patch("app.cloud_http._iter_raw_chunks", side_effect=_spy_iter_raw):
            self.assertEqual(cloud_http.decode_response_content(r_plain, idle_timeout=10.0), b"ok")  # type: ignore[arg-type]
        self.assertTrue(seen_wall and seen_wall[0] is not None and seen_wall[0] >= 60.0)

        # R1-129: _mask_quoted_echo preserves English contractions while masking quoted echoes
        self.assertEqual(
            cloud_http._classify_error_category(429, "You're out of quota. We're unable to process your request."),
            ("billing", False),
        )
        self.assertEqual(
            cloud_http._classify_error_category(400, "Your request didn't pass the safety policy. We're sorry."),
            ("safety", False),
        )
        self.assertEqual(
            cloud_http._classify_error_category(400, "参数'余额不足'无效"),
            ("payload", False),
        )

        # R1-130: bare "cloudflare" does not preempt auth/rate_limit/safety while real CF WAF errors still map to network
        self.assertEqual(
            cloud_http._classify_error_category(401, "Invalid API key at Cloudflare AI Gateway"),
            ("auth", False),
        )
        self.assertEqual(
            cloud_http._classify_error_category(429, "Cloudflare rate limit exceeded"),
            ("rate_limit", True),
        )
        self.assertEqual(
            cloud_http._classify_error_category(400, "Blocked by Cloudflare safety policy"),
            ("safety", False),
        )
        self.assertEqual(
            cloud_http._classify_error_category(403, "Cloudflare Turnstile challenge failed"),
            ("network", False),
        )
        self.assertEqual(
            cloud_http._classify_error_category(522, "Cloudflare connection timed out"),
            ("network", False),
        )

        # R1-131: _collect_request_secrets handles list/tuple values and sequence-of-pairs params
        self.assertIn(
            "my-secret-token-9999",
            cloud_http._collect_request_secrets("https://api.example.com/v1", params={"token": ["my-secret-token-9999"]}),
        )
        self.assertIn(
            "my-secret-token-9999",
            cloud_http._collect_request_secrets("https://api.example.com/v1", params=[("token", "my-secret-token-9999")]),
        )

        # R1-132 & R1-133: POST retries rewind seekable `data` streams; GET 429 Retry-After > deadline does NOT fall through
        post_bodies: list[bytes] = []
        get429_hits = {"n": 0}

        class _R1HttpHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length) if length else b""
                post_bodies.append(body)
                if len(post_bodies) == 1:
                    self.send_response(429)
                    self.send_header("Retry-After", "0")
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def do_GET(self) -> None:
                get429_hits["n"] += 1
                self.send_response(429)
                self.send_header("Retry-After", "30")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        r1_srv = ThreadingHTTPServer(("127.0.0.1", 0), _R1HttpHandler)
        r1_th = threading.Thread(target=r1_srv.serve_forever, daemon=True)
        r1_th.start()
        r1_base = f"http://127.0.0.1:{r1_srv.server_address[1]}"
        try:
            bio = io.BytesIO(b"hello-world")
            res_post = request_with_policy("POST", f"{r1_base}/up", data=bio, allow_loopback=True, max_retries=1)
            self.assertEqual(res_post.response.status_code, 200)
            self.assertEqual(post_bodies, [b"hello-world", b"hello-world"])

            t_429 = _t.monotonic()
            res_429 = request_with_policy(
                "GET",
                f"{r1_base}/limit",
                allow_loopback=True,
                max_retries=3,
                deadline=_t.time() + 5.0,
            )
            self.assertEqual(res_429.response.status_code, 429)
            self.assertEqual(res_429.attempts, 1)
            self.assertEqual(get429_hits["n"], 1)
            self.assertLess(_t.monotonic() - t_429, 1.0)
        finally:
            r1_srv.shutdown()
            r1_srv.server_close()
            r1_th.join(timeout=2.0)

        # R1-157: Deterministic SSLError (CERTIFICATE_VERIFY_FAILED) & ProxyError 407 not retried on GET
        for exc_obj in (
            requests.exceptions.SSLError("SSL: CERTIFICATE_VERIFY_FAILED"),
            requests.exceptions.ProxyError("Tunnel connection failed: 407 Proxy Authentication Required"),
        ):
            call_n = {"n": 0}

            def _boom(*_a: Any, **_kw: Any):
                call_n["n"] += 1
                raise exc_obj

            fake_sess = MagicMock()
            fake_sess.request.side_effect = _boom
            with (
                patch("app.cloud_http._get_thread_session", return_value=fake_sess),
                patch("app.cloud_http.reset_thread_session") as m_reset,
                patch("app.cloud_http.should_use_proxy", return_value=False),
            ):
                with self.assertRaises(RuntimeError):
                    request_with_policy("GET", f"{self.mock.base}/v1/models", allow_loopback=True, max_retries=3)
            self.assertEqual(call_n["n"], 1)
            m_reset.assert_called()

        # R1-159, R1-160, R1-163, R1-165, R1-167, R1-168, R1-170, R1-127
        self.assertEqual(_normalize_proxy_scheme("http://127.0.0.1:8080/\x01"), "")
        self.assertEqual(_normalize_proxy_scheme("http://127.0.0.1:8080/\x7f"), "")
        self.assertEqual(
            cloud_http._parse_windows_proxy_string("http://user:a=b@127.0.0.1:7890"),
            {"http": "http://user:a%3Db@127.0.0.1:7890", "https": "http://user:a%3Db@127.0.0.1:7890"},
        )
        self.assertEqual(
            cloud_http._parse_windows_proxy_string("http://127.0.0.1:7890/?mode=1"),
            {"http": "http://127.0.0.1:7890/?mode=1", "https": "http://127.0.0.1:7890/?mode=1"},
        )
        self.assertEqual(
            cloud_http.resolve_url_safety("http://localhost:8188", allow_loopback=True).ips,
            ["127.0.0.1", "::1"],
        )
        _, p_host, _, p_hdrs = cloud_http.prepare_pinned_url_and_headers(
            "https://api.example.com./v1", "93.184.216.34", {}
        )
        self.assertEqual(p_host, "api.example.com")
        self.assertEqual(p_hdrs["Host"], "api.example.com")

        future_utc = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=12)
        naive_http_date = email.utils.format_datetime(future_utc).rsplit(" ", 1)[0]
        ra_secs = cloud_http.parse_retry_after(naive_http_date)
        self.assertIsNotNone(ra_secs)
        self.assertGreater(ra_secs, 5.0)
        self.assertLessEqual(ra_secs, 15.0)

        err_desc = detect_embedded_error(
            200, {"Content-Type": "application/json"}, "", {"code": 21, "description": "Banned prompt word"}
        )
        self.assertIsNotNone(err_desc)
        self.assertEqual(err_desc["message"], "Banned prompt word")
        self.assertIsNone(
            detect_embedded_error(
                200, {"Content-Type": "text/plain"}, "Just a moment... please wait for your image", None
            )
        )

        rot_dir = self.tmp_dir / "audit_rot"
        with patch.object(logging_setup, "LOG_MAX_BYTES", 180), patch.object(logging_setup, "LOG_BACKUP_COUNT", 2):
            for idx in range(8):
                cloud_http.append_cloud_audit_record(rot_dir, {"idx": idx, "msg": "x" * 70})
        logs_d = rot_dir / "logs"
        self.assertTrue((logs_d / "cloud_audit.jsonl").is_file())
        self.assertTrue((logs_d / "cloud_audit.jsonl.1").is_file())
        self.assertTrue((logs_d / "cloud_audit.jsonl.2").is_file())
        self.assertFalse((logs_d / "cloud_audit.jsonl.3").exists())

        self.assertEqual(
            cloud_http.resolve_default_auth_mode("auto", "https://relay.example.com", "auto", model="gemini-2.5-flash-image"),
            "x_goog_api_key",
        )

    def test_r1_pkg05_cloud_media_regressions(self) -> None:
        from app import cloud_media

        png_bytes = _make_png_bytes((30, 150, 220), (32, 32))

        def _mk_ctx(status: int, headers: dict[str, str], chunks: Any):
            class _Ctx:
                def __enter__(self_inner):
                    r = MagicMock(status_code=status, headers=headers)
                    r.iter_content.return_value = iter(chunks) if isinstance(chunks, list) else chunks()
                    return r

                def __exit__(self_inner, *a):
                    return False

            return _Ctx()

        # R1-144 & R1-187: Content-Disposition unsafe codecs, unanchored regex, forbidden chars & reserved names
        for bad_cd in (
            "attachment; filename*=idna''%C3%A9.png",
            "attachment; filename*=punycode''%C3%A9.png",
            "attachment; filename*=undefined''%C3%A9.png",
        ):
            self.assertEqual(cloud_media.parse_content_disposition_filename(bad_cd), "é.png")
        self.assertEqual(cloud_media.parse_content_disposition_filename('attachment; myfilename="bad.png"'), "")
        self.assertNotIn(":", cloud_media.parse_content_disposition_filename('attachment; filename="C:foo.png"'))
        self.assertNotIn(":", cloud_media.parse_content_disposition_filename('attachment; filename="foo.png:bar"'))
        self.assertEqual(cloud_media.parse_content_disposition_filename('attachment; filename="CON.png"'), "_CON.png")
        self.assertEqual(cloud_media.parse_content_disposition_filename('attachment; filename="NUL"'), "_NUL")

        # R1-147: progress_cb exception propagates immediately (no bogus resume retries)
        cb_opens = {"n": 0}

        def _cb_opener(*_a: Any, **_kw: Any):
            cb_opens["n"] += 1
            return _mk_ctx(200, {"Content-Type": "image/png", "Content-Length": str(len(png_bytes))}, [png_bytes[:20], png_bytes[20:]])

        def _bad_cb(_c: int, _t: int, _m: str) -> None:
            raise ValueError("progress_cb bug")

        with self.assertRaisesRegex(ValueError, "progress_cb bug"):
            download_media_safely(
                "https://cdn.example/cb.png",
                self.tmp_dir / "cb.png",
                media_kind="image",
                progress_cb=_bad_cb,
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=_cb_opener,
            )
        self.assertEqual(cb_opens["n"], 1)

        # R1-188: security retry hint gaps, accurate MB formatting, PermissionError vs OSError distinction
        for phrase in ("端口 0", "锚点片段", "内嵌账号密码", "反斜杠", "控制字符", "格式或端口无效", "非法 IP", "主机名不合法"):
            sec_calls = {"n": 0}

            def _sec_fail(*_a: Any, _p: str = phrase, **_kw: Any):
                sec_calls["n"] += 1
                raise RuntimeError(f"接口地址{_p}")

            with self.assertRaises(RuntimeError):
                download_media_safely(
                    "https://cdn.example/sec.png",
                    self.tmp_dir / "sec.png",
                    media_kind="image",
                    ip_resolver=lambda *a, **k: ["93.184.216.34"],
                    stream_opener=_sec_fail,
                )
            self.assertEqual(sec_calls["n"], 1, phrase)

        with self.assertRaisesRegex(RuntimeError, r"0\.5 MB"):
            download_media_safely(
                "https://cdn.example/small.png",
                self.tmp_dir / "small.png",
                media_kind="image",
                max_bytes=512 * 1024,
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: _mk_ctx(200, {"Content-Type": "image/png", "Content-Length": str(600 * 1024)}, []),
            )
        with self.assertRaisesRegex(RuntimeError, r"1\.0 MB"):
            decode_and_save_image_atomic(b"x" * (2 * 1024 * 1024), self.tmp_dir / "big.png", max_bytes=1024 * 1024)
        with patch("app.cloud_media.os.replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(RuntimeError) as ctx_enospc:
                decode_and_save_image_atomic(png_bytes, self.tmp_dir / "enospc.png")
            self.assertNotIn("占用", str(ctx_enospc.exception))

        # R1-189: query-base urljoin, BaseException temp cleanup, 206 resume precheck, empty origin tuple, decoder lock
        self.assertEqual(
            sanitize_download_url("out.png", api_base="https://relay.example.com/v1?token=abc"),
            "https://relay.example.com/v1/out.png",
        )
        self.assertFalse(
            cloud_media._matches_keep_auth(
                urllib.parse.urlsplit(""),
                ("", "", 0),
                ("", "", 0),
                "",
                None,
                {("", "", 0)},
                ("http://",),
            )
        )
        ki_dir = self.tmp_dir / "ki_clean"
        ki_dir.mkdir()

        def _raise_ki_stream(*_a: Any, **_kw: Any):
            def _gen():
                yield png_bytes[:16]
                raise KeyboardInterrupt("user stop")

            return _mk_ctx(200, {"Content-Type": "image/png", "Content-Length": str(len(png_bytes))}, _gen)

        with self.assertRaises(KeyboardInterrupt):
            download_media_safely(
                "https://cdn.example/ki.png",
                ki_dir / "ki.png",
                media_kind="image",
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=_raise_ki_stream,
            )
        self.assertEqual(list(ki_dir.glob("*.part")), [])

        # R1-190: unbounded int() on Content-Range & Content-Length rejected cleanly
        self.assertIsNone(cloud_media._parse_content_range("bytes 0-" + ("9" * 5000) + "/*"))
        with self.assertRaisesRegex(RuntimeError, "安全上限"):
            download_media_safely(
                "https://cdn.example/huge_cl.png",
                self.tmp_dir / "huge_cl.png",
                media_kind="image",
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=lambda *a, **k: _mk_ctx(200, {"Content-Type": "image/png", "Content-Length": "9" * 5000}, []),
            )

        # R1-191: _host_is_private_lan_hint handles trailing-dot & non-standard IPv4 LAN hosts
        self.assertTrue(cloud_media._host_is_private_lan_hint("http://192.168.1.5./a"))
        self.assertTrue(cloud_media._host_is_private_lan_hint("http://0xc0a80105/a"))

        # R1-193: case-insensitive Accept-Encoding check avoids duplicate header
        seen_ae_hdrs: list[dict[str, str]] = []

        def _ae_opener(_m: str, _u: str, headers: dict[str, str] | None = None, **_kw: Any):
            seen_ae_hdrs.append(dict(headers or {}))
            return _mk_ctx(200, {"Content-Type": "image/png", "Content-Length": str(len(png_bytes))}, [png_bytes])

        download_media_safely(
            "https://cdn.example/ae.png",
            self.tmp_dir / "ae.png",
            media_kind="image",
            headers={"accept-encoding": "gzip"},
            ip_resolver=lambda *a, **k: ["93.184.216.34"],
            stream_opener=_ae_opener,
        )
        ae_keys = [k for k in seen_ae_hdrs[0] if k.lower() == "accept-encoding"]
        self.assertEqual(ae_keys, ["accept-encoding"])

        # R1-195: mid-stream drop on 206 without Content-Length resumes via expected_range_len
        body_100 = b"\x00\x00\x00\x18ftypisom" + bytes(range(88))
        self.assertEqual(len(body_100), 100)
        hop_n = {"n": 0}

        def _range_no_cl_opener(_m: str, _u: str, headers: dict[str, str] | None = None, **_kw: Any):
            hop_n["n"] += 1
            if hop_n["n"] == 1:
                def _g1():
                    yield body_100[:50]
                    raise ConnectionError("drop1")

                return _mk_ctx(200, {"Content-Type": "video/mp4", "Content-Length": "100"}, _g1)
            if hop_n["n"] == 2:
                self.assertEqual((headers or {}).get("Range"), "bytes=50-")

                def _g2():
                    yield body_100[50:70]
                    raise ConnectionError("drop2")

                return _mk_ctx(206, {"Content-Type": "video/mp4", "Content-Range": "bytes 50-99/100"}, _g2)
            self.assertEqual((headers or {}).get("Range"), "bytes=70-")
            return _mk_ctx(206, {"Content-Type": "video/mp4", "Content-Range": "bytes 70-99/100"}, [body_100[70:]])

        dst_r195 = self.tmp_dir / "r195.mp4"
        res_r195 = download_media_safely(
            "https://cdn.example/r195.mp4",
            dst_r195,
            media_kind="video",
            ip_resolver=lambda *a, **k: ["93.184.216.34"],
            stream_opener=_range_no_cl_opener,
        )
        self.assertEqual(res_r195["bytes_size"], 100)
        self.assertEqual(dst_r195.read_bytes(), body_100)

        # R1-313: link/junction checks block unsafe targets and _open_temp_binary_file enforces O_EXCL
        ex_file = self.tmp_dir / "already_exists.tmp"
        ex_file.write_bytes(b"old")
        with self.assertRaises(FileExistsError):
            with cloud_media._open_temp_binary_file(ex_file, append_mode=False):
                pass
        with patch("app.cloud_media._is_link_or_junction", side_effect=lambda p: Path(p).name == "link_target.png"):
            with self.assertRaisesRegex(RuntimeError, "符号链接|目录联接"):
                decode_and_save_image_atomic(png_bytes, self.tmp_dir / "link_target.png")
            with self.assertRaisesRegex(RuntimeError, "符号链接|目录联接"):
                download_media_safely(
                    "https://cdn.example/l.png",
                    self.tmp_dir / "link_target.png",
                    media_kind="image",
                    ip_resolver=lambda *a, **k: ["93.184.216.34"],
                    stream_opener=lambda *a, **k: self.fail("should not open stream for link target"),
                )

    def test_r2_pkg03_cloud_http_and_media_regressions(self) -> None:
        import gzip as _gzip
        import zlib as _zlib
        from urllib3 import exceptions as _u3exc
        from app import cloud_import
        from app.cloud_http import (
            QUERY_CREDENTIAL_KEYS,
            URL_SECRET_QUERY_KEYS,
            _classify_error_category,
            _collect_request_secrets,
            _decompress_gzip_or_deflate,
            apply_tunnel_headers,
            build_endpoint_url,
            decode_response_content,
            detect_embedded_error,
            is_pre_connect_network_error,
        )
        from app.cloud_media import download_media_safely, parse_content_disposition_filename
        from app.logging_setup import redact_text

        # R2-037: apply_tunnel_headers never matches empty/hostless sentinel origins on schemeless URLs
        with patch.dict(
            os.environ,
            {
                "NAIWA_CF_ACCESS_CLIENT_ID": "cf-id-r2",
                "NAIWA_CF_ACCESS_CLIENT_SECRET": "cf-sec-r2",
                "NAIWA_CF_ACCESS_ALLOWED_ORIGINS": "my.cf.domain, https://",
            },
            clear=False,
        ):
            for bad_url in ("evil.example.com/v1", "other.host/x", "https://"):
                self.assertNotIn(
                    "CF-Access-Client-Id",
                    apply_tunnel_headers(
                        bad_url,
                        {},
                        cf_access_id="exp-id",
                        cf_access_secret="exp-sec",
                        allowed_origins=["my.cf.domain", "https://"],
                    ),
                )
                self.assertNotIn(
                    "CF-Access-Client-Id",
                    apply_tunnel_headers(
                        bad_url,
                        {},
                        allowed_origins=["my.cf.domain", "https://"],
                        allow_cf_access_env=True,
                    ),
                )
                self.assertNotIn(
                    "CF-Access-Client-Id",
                    apply_tunnel_headers(bad_url, {}, allow_cf_access_env=True),
                )
            h_valid = apply_tunnel_headers(
                "https://my.cf.domain/v1",
                {},
                cf_access_id="exp-id",
                cf_access_secret="exp-sec",
                allowed_origins=["https://my.cf.domain"],
            )
            self.assertEqual(h_valid.get("CF-Access-Client-Id"), "exp-id")

        # R2-038: bare "attention required" does not misclassify billing/auth/payload JSON errors as network
        self.assertEqual(_classify_error_category(400, "Billing attention required on account"), ("payload", False))
        self.assertEqual(_classify_error_category(402, "Account attention required"), ("billing", False))
        self.assertEqual(_classify_error_category(401, "Attention required: verify api key"), ("auth", False))
        emb_400 = detect_embedded_error(
            400,
            {"Content-Type": "application/json"},
            '{"error":{"message":"Billing attention required on account"}}',
            {"error": {"message": "Billing attention required on account"}},
        )
        self.assertIsNotNone(emb_400)
        self.assertEqual(emb_400["category"], "payload")
        self.assertEqual(_classify_error_category(403, "Attention Required! | Cloudflare"), ("network", False))
        self.assertEqual(_classify_error_category(403, "Attention Required", html_waf=True), ("network", False))

        # R2-047: build_endpoint_url merges suffix query params without double '?'
        self.assertEqual(
            build_endpoint_url("https://relay.example.com/v1?key=abc", "/v1/images/generations?api-version=2024"),
            "https://relay.example.com/v1/images/generations?key=abc&api-version=2024",
        )
        self.assertEqual(
            build_endpoint_url("https://relay.example.com/v1?api-version=2025", "/v1/images/generations?api-version=2024"),
            "https://relay.example.com/v1/images/generations?api-version=2025",
        )
        self.assertEqual(
            build_endpoint_url("https://relay.example.com/v1?key=abc", "?alt=sse"),
            "https://relay.example.com/v1?key=abc&alt=sse",
        )

        # R2-048: case-insensitive Content-Encoding on plain dict headers & deflate trailing garbage rejection
        gz_payload = _gzip.compress(b'{"ok":true}')

        class _PlainDictResp:
            def __init__(self, body: bytes, hdrs: dict[str, str]):
                self.headers = hdrs
                self._body = body
                self.raw = io.BytesIO(body)

            def close(self) -> None:
                pass

        self.assertEqual(
            decode_response_content(_PlainDictResp(gz_payload, {"CONTENT-ENCODING": "gzip"})),
            b'{"ok":true}',
        )
        z_good = _zlib.compress(b"hello world")
        self.assertEqual(_decompress_gzip_or_deflate([z_good], "deflate", 1024 * 1024), b"hello world")
        with self.assertRaisesRegex(RuntimeError, "不完整|损坏"):
            _decompress_gzip_or_deflate([z_good + b"GARBAGE"], "deflate", 1024 * 1024)
        with self.assertRaisesRegex(RuntimeError, "不完整|损坏"):
            _decompress_gzip_or_deflate([z_good, b"GARBAGE"], "deflate", 1024 * 1024)
        raw_comp = _zlib.compressobj(wbits=-_zlib.MAX_WBITS)
        raw_def = raw_comp.compress(b"raw deflate ok") + raw_comp.flush()
        self.assertEqual(_decompress_gzip_or_deflate([raw_def], "deflate", 1024 * 1024), b"raw deflate ok")
        with self.assertRaisesRegex(RuntimeError, "不完整|损坏"):
            _decompress_gzip_or_deflate([raw_def + b"GARBAGE"], "deflate", 1024 * 1024)
        with self.assertRaisesRegex(RuntimeError, "不完整|损坏"):
            _decompress_gzip_or_deflate([raw_def, b"GARBAGE"], "deflate", 1024 * 1024)

        # R2-049: _collect_request_secrets covers signed-URL & secret params without mutating URL_SECRET_QUERY_KEYS
        self.assertEqual(QUERY_CREDENTIAL_KEYS, frozenset({"key", "api_key", "apikey", "api-key"}))
        self.assertIn("signature", URL_SECRET_QUERY_KEYS)
        self.assertNotIn("secret", URL_SECRET_QUERY_KEYS)
        secs = _collect_request_secrets(
            "https://bucket.example.com/o.png?X-Amz-Signature=AMZURL99&X-Amz-Algorithm=AWS4-HMAC-SHA256",
            params={
                "X-Amz-Signature": "AMZSECRET99",
                "X-Amz-Security-Token": "SECTOK88",
                "X-Goog-Signature": "GOOGSIG77",
                "OSSAccessKeyId": "OSSKEY66",
                "secret": "SECVAL55",
                "client_secret": "CSEC44",
                "token": "TOKVAL33",
            },
        )
        for expected_s in ("AMZURL99", "AMZSECRET99", "SECTOK88", "GOOGSIG77", "OSSKEY66", "SECVAL55", "CSEC44", "TOKVAL33"):
            self.assertIn(expected_s, secs)
        self.assertNotIn("AWS4-HMAC-SHA256", secs)
        self.assertNotIn("AMZSECRET99", redact_text("Signature mismatch: AMZSECRET99", extra_secrets=secs))

        # R2-054: sanitize_base_url masks x-api-key, secret, and non-api-version query values in warnings
        sb_r2 = cloud_import.sanitize_base_url(
            "Https://relay.example.com/v1?x-api-key=sk-TOPSECRET&secret=MYSEC&foo=bar&api-version=2024-02"
        )
        warn_txt = " ".join(sb_r2["warnings"])
        self.assertNotIn("sk-TOPSECRET", warn_txt)
        self.assertNotIn("MYSEC", warn_txt)
        self.assertNotIn("foo=bar", warn_txt)
        self.assertIn("api-version=2024-02", warn_txt)

        # R2-057: Content-Disposition trims trailing spaces before dots; whitespace Location aborts on hop 1
        self.assertEqual(parse_content_disposition_filename('attachment; filename="a.png   ."'), "a.png")
        ws_loc_calls = {"n": 0}

        def _mk_ctx(status: int, headers: dict[str, str], body_or_gen: Any):
            class _Resp:
                def __init__(self) -> None:
                    self.status_code = status
                    self.headers = headers

                def iter_content(self, chunk_size: int = 65536):
                    return body_or_gen() if callable(body_or_gen) else iter(body_or_gen)

                def close(self) -> None:
                    pass

            class _Ctx:
                def __enter__(self) -> _Resp:
                    return _Resp()

                def __exit__(self, *a: Any) -> bool:
                    return False

            return _Ctx()

        def _ws_loc_opener(_m: str, _u: str, **_kw: Any):
            ws_loc_calls["n"] += 1
            return _mk_ctx(302, {"Location": "   "}, [b""])

        with self.assertRaisesRegex(RuntimeError, "缺少目标地址"):
            download_media_safely(
                "https://cdn.example/redir.png",
                self.tmp_dir / "ws_loc.png",
                media_kind="image",
                ip_resolver=lambda *a, **k: ["93.184.216.34"],
                stream_opener=_ws_loc_opener,
            )
        self.assertEqual(ws_loc_calls["n"], 1)

        # R2-040: HTTP 206 Range resume overshoot discards corrupt .part, clears ETag, and recovers cleanly
        body_100 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * (100 - 12)
        seen_reqs: list[dict[str, str]] = []

        def _overshoot_opener(_m: str, _u: str, headers: dict[str, str] | None = None, **_kw: Any):
            req_h = dict(headers or {})
            seen_reqs.append(req_h)
            n = len(seen_reqs)
            if n == 1:
                def _g1():
                    yield body_100[:50]
                    raise ConnectionError("drop1")

                return _mk_ctx(200, {"Content-Type": "video/mp4", "Content-Length": "100", "ETag": '"v1"'}, _g1)
            if n == 2:
                self.assertEqual(req_h.get("Range"), "bytes=50-")
                self.assertEqual(req_h.get("If-Range"), '"v1"')
                return _mk_ctx(
                    206,
                    {"Content-Type": "video/mp4", "Content-Range": "bytes 50-99/100", "ETag": '"v1"'},
                    [b"X" * 80],
                )
            self.assertNotIn("Range", req_h)
            self.assertNotIn("If-Range", req_h)
            return _mk_ctx(200, {"Content-Type": "video/mp4", "Content-Length": "100"}, [body_100])

        dst_r40 = self.tmp_dir / "r40_overshoot.mp4"
        res_r40 = download_media_safely(
            "https://cdn.example/r40.mp4",
            dst_r40,
            media_kind="video",
            ip_resolver=lambda *a, **k: ["93.184.216.34"],
            stream_opener=_overshoot_opener,
        )
        self.assertEqual(res_r40["bytes_size"], 100)
        self.assertEqual(dst_r40.read_bytes(), body_100)
        self.assertEqual(len(seen_reqs), 3)

        # R2-021 helper in cloud_http: is_pre_connect_network_error handles NameResolutionError & ConnectTimeout
        self.assertFalse(is_pre_connect_network_error(requests.exceptions.ReadTimeout("read timed out")))
        self.assertTrue(is_pre_connect_network_error(requests.exceptions.ConnectTimeout("connect timed out")))
        self.assertFalse(is_pre_connect_network_error(requests.exceptions.ConnectionError("RemoteDisconnected")))
        if hasattr(_u3exc, "NameResolutionError"):
            nr_custom = _u3exc.NameResolutionError("api.example.com", None, OSError("dns lookup boom"))
            wrapped_nr = requests.exceptions.ConnectionError(
                _u3exc.MaxRetryError(None, "/v1", reason=nr_custom)
            )
            self.assertTrue(is_pre_connect_network_error(wrapped_nr))
            nr_gai = _u3exc.NameResolutionError("api.example.com", None, socket.gaierror(11001, "getaddrinfo failed"))
            wrapped_gai = requests.exceptions.ConnectionError(
                _u3exc.MaxRetryError(None, "/v1", reason=nr_gai)
            )
            self.assertTrue(is_pre_connect_network_error(wrapped_gai))

    def test_r3_pkg02_cloud_http_regressions(self) -> None:
        from urllib3 import exceptions as _u3exc
        from app import backends as _be, cloud_http as _ch
        from app.cloud_http import (
            _translate_request_exception,
            is_pre_connect_network_error,
            prepare_pinned_url_and_headers,
            safe_http_stream,
        )

        # R3-012: prepare_pinned_url_and_headers normalizes IDN / fullwidth / IDNA-dot hosts to ASCII/punycode
        p_url, p_host, p_https, p_hdrs = prepare_pinned_url_and_headers("https://例子.测试:8443/v1", "93.184.216.34", {})
        self.assertEqual(p_host, "xn--fsqu00a.xn--0zwm56d")
        self.assertEqual(p_hdrs["Host"], "xn--fsqu00a.xn--0zwm56d:8443")
        self.assertTrue(p_https)
        self.assertTrue(p_url.startswith("https://93.184.216.34:8443/v1"))

        _, fw_host, _, fw_hdrs = prepare_pinned_url_and_headers("https://ａｐｉ.example.com/v1", "93.184.216.34", {})
        self.assertEqual((fw_host, fw_hdrs["Host"]), ("api.example.com", "api.example.com"))
        _, dot_host, _, dot_hdrs = prepare_pinned_url_and_headers("https://example。com/v1", "93.184.216.34", {})
        self.assertEqual((dot_host, dot_hdrs["Host"]), ("example.com", "example.com"))

        seen_hosts: list[str] = []

        class _IdnHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen_hosts.append(str(self.headers.get("Host") or ""))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *args: object) -> None:
                return

        srv_idn = ThreadingHTTPServer(("127.0.0.1", 0), _IdnHandler)
        port_idn = srv_idn.server_address[1]
        th_idn = threading.Thread(target=srv_idn.serve_forever, daemon=True)
        th_idn.start()
        try:
            with patch("app.cloud_http._resolve_proxy_decision", return_value=(False, {})), patch(
                "app.cloud_http.resolve_url_safety",
                return_value=_ch.UrlResolutionResult(status="ALLOWED_IPS", ips=["127.0.0.1"]),
            ):
                res_idn = request_with_policy(
                    "GET",
                    f"http://例子.测试:{port_idn}/",
                    allow_loopback=True,
                    max_retries=0,
                )
                self.assertEqual(res_idn.response.status_code, 200)
                self.assertEqual(seen_hosts, [f"xn--fsqu00a.xn--0zwm56d:{port_idn}"])
                with self.assertRaisesRegex(RuntimeError, "非英文字符"):
                    request_with_policy(
                        "GET",
                        f"http://127.0.0.1:{port_idn}/",
                        headers={"Authorization": "Bearer sk-中文密钥"},
                        allow_loopback=True,
                        max_retries=0,
                    )
        finally:
            _ch.reset_thread_session()
            srv_idn.shutdown()
            srv_idn.server_close()
            th_idn.join(timeout=2.0)

        # R3-026: normalize_cloud_url preserves #/ fragment verbatim and build_endpoint_url keeps non-empty fragments
        self.assertEqual(normalize_cloud_url("https://api.example.com/v1#/"), ("https://api.example.com/v1#/", False))
        self.assertEqual(build_endpoint_url("https://api.example.com/v1#/", "/v1/models"), "https://api.example.com/v1#/")
        self.assertEqual(build_endpoint_url("https://api.example.com/v1#//foo/", "/v1/models"), "https://api.example.com/v1#//foo/")

        # R3-027: build_endpoint_url collapses leading // on suffix without dropping first path segment
        self.assertEqual(
            build_endpoint_url("https://relay.example.com", "//v1/images/generations"),
            "https://relay.example.com/v1/images/generations",
        )
        self.assertEqual(
            build_endpoint_url("https://relay.example.com/v1", "//images/generations"),
            "https://relay.example.com/v1/images/generations",
        )

        # R3-030: detect_embedded_error recognizes 408/413/422/520-524 even when payload has data
        for err_c in (408, 413, 422, 520, 521, 522, 523, 524):
            det = detect_embedded_error(200, {"Content-Type": "application/json"}, "", {"code": err_c, "data": {"x": 1}, "msg": "err"})
            self.assertIsNotNone(det, msg=f"HTTP 200 envelope code={err_c} with data must be detected as error")

        # R3-031: is_pre_connect_network_error checks full exception chain for ReadTimeout
        nc_with_rt_ctx = requests.exceptions.ConnectionError(_u3exc.NewConnectionError(None, "refused"))
        nc_with_rt_ctx.__context__ = requests.exceptions.ReadTimeout("rt")
        self.assertFalse(is_pre_connect_network_error(nc_with_rt_ctx))
        with patch.object(_ch, "is_pre_connect_network_error", None):
            self.assertFalse(_be._is_pre_connect_network_error(nc_with_rt_ctx))

        rt_with_nc_cause = requests.exceptions.ConnectionError(_u3exc.ReadTimeoutError(None, "/", "rt"))
        rt_with_nc_cause.__cause__ = _u3exc.NewConnectionError(None, "refused")
        self.assertFalse(is_pre_connect_network_error(rt_with_nc_cause))
        with patch.object(_ch, "is_pre_connect_network_error", None):
            self.assertFalse(_be._is_pre_connect_network_error(rt_with_nc_cause))

        # R3-032: _translate_request_exception hides _Tracking* internal class names and avoids mid-word truncation
        raw_pool_exc = requests.exceptions.ConnectionError(
            "_TrackingHTTPConnectionPool(host='127.0.0.1', port=1): Max retries exceeded with url: /v1/models "
            "(Caused by NewConnectionError(\"_TrackingHTTPConnection(host='127.0.0.1', port=1): "
            "Failed to establish a new connection: [WinError 10061] No connection could be made\"))"
        )
        tr_ref = _translate_request_exception(raw_pool_exc, "http://127.0.0.1:1/v1/models?key=secret123")
        self.assertTrue(tr_ref.startswith("网络连接失败："))
        self.assertNotIn("_Tracking", tr_ref)
        self.assertNotIn("secret123", tr_ref)
        self.assertIn("拒绝连接", tr_ref)

        long_unknown = requests.exceptions.ConnectionError(
            "_TrackingHTTPSConnectionPool weird custom error " + ("alpha " * 50)
        )
        tr_unk = _translate_request_exception(long_unknown, "https://relay.example.com/v1")
        self.assertTrue(tr_unk.startswith("网络连接失败："))
        self.assertNotIn("_Tracking", tr_unk)
        self.assertTrue(tr_unk.endswith("…"))
        self.assertFalse(tr_unk.endswith("alp…"))

        # R3-033: safe_http_stream canonicalizes hex pinned_ip before preparing pinned URL and session key
        seen_pinned: list[tuple[str, str]] = []

        class _FakeSess:
            def request(self, method: str, req_url: str, **kw: Any):
                seen_pinned.append((req_url, str((kw.get("headers") or {}).get("Host") or "")))
                return MagicMock(__enter__=lambda s: MagicMock(status_code=200), __exit__=lambda s, *a: False)

        seen_keys: list[str] = []

        def _cap_sess(**kw: Any):
            seen_keys.append(str(kw.get("key") or ""))
            return _FakeSess()

        with patch("app.cloud_http._resolve_request_targets_with_proxies", return_value=(False, {}, ["93.184.216.34"], "")), patch(
            "app.cloud_http._get_thread_session", side_effect=_cap_sess
        ):
            with safe_http_stream("GET", "http://example.com/", pinned_ip="0x5db8d822", allow_loopback=False):
                pass
        self.assertEqual(seen_pinned, [("http://93.184.216.34/", "example.com")])
        self.assertEqual(seen_keys, ["direct:http:example.com:93.184.216.34"])

        # R3-034: request_with_policy does NOT retry non-seekable generator data on 429
        recv_bodies: list[bytes] = []

        class _Gen429Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                te = (self.headers.get("Transfer-Encoding") or "").lower()
                if "chunked" in te:
                    chunks_in: list[bytes] = []
                    while True:
                        sz_line = self.rfile.readline().strip()
                        if not sz_line:
                            break
                        sz = int(sz_line.split(b";", 1)[0], 16)
                        if sz == 0:
                            self.rfile.readline()
                            break
                        chunks_in.append(self.rfile.read(sz))
                        self.rfile.readline()
                    body = b"".join(chunks_in)
                else:
                    n = int(self.headers.get("Content-Length") or "0")
                    body = self.rfile.read(n)
                recv_bodies.append(body)
                if len(recv_bodies) == 1:
                    self.send_response(429)
                    self.send_header("Retry-After", "0.02")
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")

            def log_message(self, *args: object) -> None:
                return

        srv_429 = ThreadingHTTPServer(("127.0.0.1", 0), _Gen429Handler)
        port_429 = srv_429.server_address[1]
        th_429 = threading.Thread(target=srv_429.serve_forever, daemon=True)
        th_429.start()
        try:
            with patch("app.cloud_http._resolve_proxy_decision", return_value=(False, {})):
                r_gen = request_with_policy(
                    "POST",
                    f"http://127.0.0.1:{port_429}/v1",
                    allow_loopback=True,
                    max_retries=1,
                    data=(x for x in [b'{"prompt":"hi"}']),
                )
            self.assertEqual(r_gen.attempts, 1)
            self.assertEqual(r_gen.response.status_code, 429)
            self.assertEqual(recv_bodies, [b'{"prompt":"hi"}'])
        finally:
            _ch.reset_thread_session()
            srv_429.shutdown()
            srv_429.server_close()
            th_429.join(timeout=2.0)

    def test_r4_pkg02_cloud_http_regressions(self) -> None:
        # R4-010: detect_embedded_error checks x-finish-reason header as well as finish-reason
        det_xfr = detect_embedded_error(
            200,
            {"x-finish-reason": "SAFETY"},
            "",
            {"data": [{"url": "https://a.com/x.mp4"}]},
        )
        self.assertIsNotNone(det_xfr)
        assert det_xfr is not None
        self.assertEqual(det_xfr["category"], "safety")
        self.assertEqual(det_xfr["raw_code"], "SAFETY")

        det_both_fr = detect_embedded_error(
            200,
            {"finish-reason": "STOP", "x-finish-reason": "CONTENT_FILTERED"},
            "",
            {"data": [{"url": "https://a.com/x.mp4"}]},
        )
        self.assertIsNotNone(det_both_fr)
        assert det_both_fr is not None
        self.assertEqual(det_both_fr["category"], "safety")

        # R4-011: detect_embedded_error normalizes integer-valued floats and zero-padded codes cleanly
        for bad_c, exp_cat in (
            (400.0, "payload"),
            (401.0, "auth"),
            (429.0, "rate_limit"),
            ("0400", "payload"),
            ("0429", "rate_limit"),
            (400.5, "relay"),
            (float("inf"), "relay"),
            (float("-inf"), "relay"),
            (float("nan"), "relay"),
        ):
            det_c = detect_embedded_error(
                200,
                {"Content-Type": "application/json"},
                "",
                {"code": bad_c, "data": {"id": "x"}},
            )
            self.assertIsNotNone(det_c, msg=f"Expected error for code={bad_c!r}")
            assert det_c is not None
            self.assertEqual(det_c["category"], exp_cat, msg=f"Unexpected category for code={bad_c!r}")

        for ok_payload in (
            {"code": 10000.0, "data": {"id": "x"}},
            {"ErrCode": 0.0, "data": {"id": "x"}},
            {"ErrCode": " 0 ", "data": {"id": "x"}},
            {"code": 0.0},
            {"code": 200.0},
            {"code": "0000"},
        ):
            self.assertIsNone(
                detect_embedded_error(200, {"Content-Type": "application/json"}, "", ok_payload),
                msg=f"Unexpected false positive for {ok_payload!r}",
            )

        det_pix_frac = detect_embedded_error(200, {"Content-Type": "application/json"}, "", {"ErrCode": 0.5, "data": {"id": "x"}})
        self.assertIsNotNone(det_pix_frac)
        det_volc_frac = detect_embedded_error(
            200, {"Content-Type": "application/json"}, "", {"code": 10000.5, "data": {"id": "x"}}, dialect="volc_cv"
        )
        self.assertIsNotNone(det_volc_frac)
        self.assertIsNone(
            detect_embedded_error(
                200, {"Content-Type": "application/json"}, "", {"code": 10000.0, "data": {"id": "x"}}, dialect="volc_cv"
            )
        )

        # R4-012: request_with_policy never retries 429 insufficient_quota and honors Retry-After on 503
        def _mk_resp(status: int, body: bytes, hdrs: dict[str, str] | None = None) -> requests.Response:
            r = requests.Response()
            r.status_code = status
            r.headers["Content-Type"] = "application/json"
            for hk, hv in (hdrs or {}).items():
                r.headers[hk] = hv
            r._content = body
            return r

        quota_body = b'{"error":{"code":"insufficient_quota","message":"You exceeded your current quota"}}'
        for method in ("GET", "POST"):
            calls: list[str] = []
            sleeps: list[float] = []

            class _QuotaSess:
                def request(self, m: str, u: str, **_kw: Any) -> requests.Response:
                    del u
                    calls.append(m)
                    return _mk_resp(429, quota_body, {"Retry-After": "1"})

            with (
                patch("app.cloud_http._resolve_request_targets_with_proxies", return_value=(False, {}, ["93.184.216.34"], "")),
                patch("app.cloud_http._get_thread_session", return_value=_QuotaSess()),
                patch("app.cloud_http.time.sleep", side_effect=lambda s: sleeps.append(float(s))),
            ):
                res_q = request_with_policy(method, "https://api.example.com/v1/test", max_retries=2)
            self.assertEqual(len(calls), 1, msg=f"{method} 429 insufficient_quota must not retry")
            self.assertEqual(sleeps, [])
            self.assertEqual(res_q.attempts, 1)
            self.assertEqual(res_q.response.status_code, 429)
            self.assertEqual(res_q.response.json()["error"]["code"], "insufficient_quota")

        # 503 honors Retry-After header before falling back to backoff schedule
        calls_503: list[int] = []
        sleeps_503: list[float] = []

        class _Sess503:
            def request(self, m: str, u: str, **_kw: Any) -> requests.Response:
                del m, u
                calls_503.append(1)
                if len(calls_503) == 1:
                    return _mk_resp(503, b'{"error":{"message":"busy"}}', {"Retry-After": "7"})
                return _mk_resp(200, b'{"ok":true}')

        with (
            patch("app.cloud_http._resolve_request_targets_with_proxies", return_value=(False, {}, ["93.184.216.34"], "")),
            patch("app.cloud_http._get_thread_session", return_value=_Sess503()),
            patch("app.cloud_http.time.sleep", side_effect=lambda s: sleeps_503.append(float(s))),
        ):
            res_503 = request_with_policy("GET", "https://api.example.com/v1/test", max_retries=2)
        self.assertEqual(len(calls_503), 2)
        self.assertEqual(res_503.response.status_code, 200)
        self.assertEqual(len(sleeps_503), 1)
        self.assertGreaterEqual(sleeps_503[0], 7.0)
        self.assertLessEqual(sleeps_503[0], 7.25)

    def test_r5_pkg02_cloud_http_media_and_parser_regressions(self) -> None:
        from app import cloud_http as _ch
        from app import cloud_media as _cm
        from app import cloud_parsers as _cp

        # R5-013: parse_retry_after rejects negative delta-seconds while keeping 0 and past HTTP-Date
        self.assertIsNone(_ch.parse_retry_after("-5"))
        self.assertIsNone(_ch.parse_retry_after("-0.5"))
        self.assertIsNone(_ch.parse_retry_after("-0"))
        self.assertEqual(_ch.parse_retry_after("0"), 0.0)
        self.assertEqual(_ch.parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT"), 0.0)

        # R5-014: detect_embedded_error matches Python floats for string-encoded float codes
        for str_code, exp_cat in (
            ("400.0", "payload"),
            ("400.5", "relay"),
            ("-1.0", "relay"),
            (".5", "relay"),
        ):
            det_s = detect_embedded_error(
                200,
                {"Content-Type": "application/json"},
                "",
                {"code": str_code, "data": {"id": "1"}},
            )
            self.assertIsNotNone(det_s, msg=f"Expected error for code={str_code!r}")
            assert det_s is not None
            self.assertEqual(det_s["category"], exp_cat, msg=f"Wrong category for code={str_code!r}")

        self.assertIsNone(
            detect_embedded_error(200, {"Content-Type": "application/json"}, "", {"ErrCode": "0.0", "data": {"id": "1"}})
        )
        self.assertIsNotNone(
            detect_embedded_error(200, {"Content-Type": "application/json"}, "", {"ErrCode": "0.5", "data": {"id": "1"}})
        )
        self.assertIsNone(
            detect_embedded_error(
                200, {"Content-Type": "application/json"}, "", {"code": "10000.0", "data": {"id": "1"}}, dialect="volc_cv"
            )
        )
        self.assertIsNotNone(
            detect_embedded_error(
                200, {"Content-Type": "application/json"}, "", {"code": "10000.5", "data": {"id": "1"}}, dialect="volc_cv"
            )
        )

        # R5-005: 429 peek failure (>64 KiB or corrupt gzip) never retries POST and never crashes on closed raw stream
        class _RawStream(io.BytesIO):
            def stream(self, amt: int = 65536, decode_content: bool = False):
                del decode_content
                while True:
                    chunk = self.read(amt)
                    if not chunk:
                        break
                    yield chunk

        class _UnseekableStream(io.BytesIO):
            def seek(self, offset: int, whence: int = 0) -> int:
                del offset, whence
                raise OSError("cannot seek")

        def _mk_stream_429(wire_bytes: bytes, hdrs: dict[str, str]) -> requests.Response:
            r = requests.Response()
            r.status_code = 429
            for hk, hv in hdrs.items():
                r.headers[hk] = hv
            r.raw = _RawStream(wire_bytes)
            r._content = False
            r._content_consumed = False
            return r

        big_429 = (
            b'{"error":{"code":"insufficient_quota","message":"quota exceeded","pad":"'
            + (b"A" * 70000)
            + b'"}}'
        )
        big_calls: list[int] = []

        class _Big429Sess:
            def request(self, m: str, u: str, **_kw: Any) -> requests.Response:
                del m, u
                big_calls.append(1)
                return _mk_stream_429(big_429, {"Content-Type": "application/json", "Retry-After": "0.01"})

        with (
            patch("app.cloud_http._resolve_request_targets_with_proxies", return_value=(False, {}, ["93.184.216.34"], "")),
            patch("app.cloud_http._get_thread_session", return_value=_Big429Sess()),
            patch("app.cloud_http.time.sleep"),
        ):
            res_big = request_with_policy("POST", "https://api.example.com/v1/images", max_retries=2, data=b"x")
        self.assertEqual(len(big_calls), 1)
        self.assertEqual(res_big.response.status_code, 429)

        for label, wire, hdrs in (
            ("oversize_unseek", big_429, {"Content-Type": "application/json", "Retry-After": "0.01"}),
            ("bad_gzip_unseek", b"not-valid-gzip-bytes", {"Content-Type": "application/json", "Content-Encoding": "gzip", "Retry-After": "0.01"}),
        ):
            calls_u: list[int] = []

            class _UnseekSess:
                def request(self, m: str, u: str, _w: bytes = wire, _h: dict[str, str] = hdrs, **_kw: Any) -> requests.Response:
                    del m, u
                    calls_u.append(1)
                    return _mk_stream_429(_w, _h)

            with (
                patch("app.cloud_http._resolve_request_targets_with_proxies", return_value=(False, {}, ["93.184.216.34"], "")),
                patch("app.cloud_http._get_thread_session", return_value=_UnseekSess()),
                patch("app.cloud_http.time.sleep"),
            ):
                res_u = request_with_policy(
                    "POST",
                    "https://api.example.com/v1/images",
                    max_retries=2,
                    files={"file": ("a.bin", _UnseekableStream(b"abc"), "application/octet-stream")},
                )
            self.assertEqual(len(calls_u), 1, msg=label)
            self.assertEqual(res_u.response.status_code, 429, msg=label)
            self.assertEqual(res_u.response.content, b"", msg=label)

        # R5-031: 429 peek re-checks deadline before sleeping/retrying and returns already-decoded 429 cleanly
        fake_clock = [1000.0]
        peek_sleeps: list[float] = []
        peek_calls: list[int] = []

        def _slow_decode(resp: requests.Response, **_kw: Any) -> bytes:
            fake_clock[0] += 0.8
            return b'{"error":{"message":"rate limited"}}'

        class _SlowPeekSess:
            def request(self, m: str, u: str, **_kw: Any) -> requests.Response:
                del m, u
                peek_calls.append(1)
                r = requests.Response()
                r.status_code = 429
                r.headers["Content-Type"] = "application/json"
                r.headers["Retry-After"] = "0.5"
                r._content = b'{"error":{"message":"rate limited"}}'
                return r

        with (
            patch("app.cloud_http._resolve_request_targets_with_proxies", return_value=(False, {}, ["93.184.216.34"], "")),
            patch("app.cloud_http._get_thread_session", return_value=_SlowPeekSess()),
            patch("app.cloud_http.decode_response_content", side_effect=_slow_decode),
            patch("app.cloud_http.time.time", side_effect=lambda: fake_clock[0]),
            patch("app.cloud_http.time.sleep", side_effect=lambda s: peek_sleeps.append(float(s))),
        ):
            res_dl = request_with_policy(
                "POST",
                "https://api.example.com/v1/images",
                max_retries=2,
                deadline=1000.7,
                data=b"payload",
            )
        self.assertEqual(len(peek_calls), 1)
        self.assertEqual(peek_sleeps, [])
        self.assertEqual(res_dl.response.status_code, 429)
        self.assertEqual(res_dl.response.json()["error"]["message"], "rate limited")

        # R5-009: cloud_media _parse_retry_after_capped rejects inf/neg; download_media_safely honors 503 Retry-After and skips billing 429 retries
        self.assertEqual(_cm._parse_retry_after_capped("inf"), 0.0)
        self.assertEqual(_cm._parse_retry_after_capped("-inf"), 0.0)
        self.assertEqual(_cm._parse_retry_after_capped("nan"), 0.0)
        self.assertEqual(_cm._parse_retry_after_capped("-5"), 0.0)
        self.assertEqual(_cm._parse_retry_after_capped("4"), 4.0)
        with patch.object(_ch, "parse_retry_after", None):
            self.assertEqual(_cm._parse_retry_after_capped("inf"), 0.0)
            self.assertEqual(_cm._parse_retry_after_capped("-5"), 0.0)

        class _MediaErrResp:
            def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
                self.status_code = status
                self.headers = headers
                self._body = body

            def iter_content(self, chunk_size: int = 65536):
                del chunk_size
                if self._body:
                    yield self._body

            def close(self) -> None:
                pass

        class _MediaCtx:
            def __init__(self, resp: _MediaErrResp) -> None:
                self._resp = resp

            def __enter__(self) -> _MediaErrResp:
                return self._resp

            def __exit__(self, *args: object) -> bool:
                return False

        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            # 503 with Retry-After: 4 sleeps 4.0s
            calls_503m: list[int] = []
            sleeps_503m: list[float] = []

            def _open_503(*_a: Any, **_k: Any) -> _MediaCtx:
                calls_503m.append(1)
                return _MediaCtx(_MediaErrResp(503, {"Retry-After": "4"}, b"busy"))

            with (
                patch("app.cloud_media.time.sleep", side_effect=lambda s: sleeps_503m.append(float(s))),
            ):
                with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
                    download_media_safely(
                        "https://cdn.example/a.png",
                        tdir / "m503.png",
                        ip_resolver=lambda *a, **k: ["93.184.216.34"],
                        stream_opener=_open_503,
                    )
            self.assertEqual(len(calls_503m), 3)
            self.assertEqual(sleeps_503m, [4.0, 4.0])

            # 429 insufficient_quota does NOT retry
            calls_429m: list[int] = []
            sleeps_429m: list[float] = []

            def _open_429_quota(*_a: Any, **_k: Any) -> _MediaCtx:
                calls_429m.append(1)
                return _MediaCtx(
                    _MediaErrResp(
                        429,
                        {"Content-Type": "application/json", "Retry-After": "1"},
                        b'{"error":{"code":"insufficient_quota","message":"quota exceeded"}}',
                    )
                )

            with patch("app.cloud_media.time.sleep", side_effect=lambda s: sleeps_429m.append(float(s))):
                with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                    download_media_safely(
                        "https://cdn.example/b.png",
                        tdir / "m429.png",
                        ip_resolver=lambda *a, **k: ["93.184.216.34"],
                        stream_opener=_open_429_quota,
                    )
            self.assertEqual(len(calls_429m), 1)
            self.assertEqual(sleeps_429m, [])

        # R5-010: inspect_image_quality rejects RECITATION and BLOCKED Gemini finishReason
        buf_png = io.BytesIO()
        Image.new("RGB", (4, 4), (10, 20, 30)).save(buf_png, format="PNG")
        tiny_png = buf_png.getvalue()
        for fr in ("RECITATION", "BLOCKED"):
            qc = inspect_image_quality(
                tiny_png,
                payload={"candidates": [{"finishReason": fr, "content": {"parts": []}}]},
            )
            self.assertFalse(qc["ok"], msg=f"finishReason={fr} must fail quality check")
            self.assertEqual(qc["code"], "image_safety")

        # R5-011: _walk_json_media demotes b64_json/bytesBase64Encoded/binary_data_base64 to auxiliary in video mode
        fake_b64 = base64.b64encode(b"x" * 64).decode("ascii")
        for key_name in ("b64_json", "bytesBase64Encoded", "binary_data_base64"):
            ext_v = extract_media_candidates(
                json.dumps({"data": [{key_name: fake_b64}]}).encode("utf-8"),
                "application/json",
                media_kind="video",
            )
            self.assertEqual(len(ext_v["items"]), 0, msg=f"{key_name} must not stay in primary video items")
            self.assertEqual(len(ext_v["auxiliary"]), 1, msg=f"{key_name} must move to auxiliary in video mode")

        # R5-032: _DATA_URI_RE rejects ALL-CAPS prose words while preserving \nAAAA, \nAAAA., and padded tails ending in '.'
        b60 = b"\x01" * 57 + b"\x00\x00\x00"
        enc60 = base64.b64encode(b60).decode("ascii")
        for prose in (
            "\nDONE",
            "\nNEXT",
            "\nHERE is your image",
            "\nINFO, see above",
            "\nOKAY\n",
            "\nSTOP here",
            "\nWAIT",
            "\nDONEOKAY",
            "\nDONE.",
            "\n\nAAAA",
        ):
            ext_p = _cp._extract_from_text(f"data:image/png;base64,{enc60[:76]}{prose}")
            self.assertEqual(len(ext_p), 1)
            self.assertEqual(ext_p[0]["data_uri"], f"data:image/png;base64,{enc60[:76]}", msg=f"Swallowed {prose!r}")

        for suffix in ("", "."):
            ext_a = _cp._extract_from_text(f"data:image/png;base64,{enc60[:76]}\n{enc60[76:]}{suffix}")
            self.assertEqual(len(ext_a), 1)
            self.assertEqual(decode_wild_base64(ext_a[0]["data_uri"]), b60, msg=f"Truncated AAAA with suffix={suffix!r}")

        b88 = b"\x03" * 87 + b"X"
        enc88 = base64.b64encode(b88).decode("ascii")
        ext_dot = _cp._extract_from_text(f"data:image/png;base64,{enc88[:76]}\n{enc88[76:]}.")
        self.assertEqual(len(ext_dot), 1)
        self.assertEqual(decode_wild_base64(ext_dot[0]["data_uri"]), b88)

        # R5-033: parse_sse_stream does not inject \n\n on empty chunks when JSON depth > 0
        sse_b_mid = [b'data: {"choices":[{"delta":{"content":', b"", b'"hello"}}]}']
        sse_s_mid = ['data: {"choices":[{"delta":{"content":', "", '"hello"}}]}']
        self.assertEqual(parse_sse_stream(sse_b_mid)["content_text"], "hello")
        self.assertEqual(parse_sse_stream(sse_s_mid)["content_text"], "hello")
        sse_b_top = [
            b'data: {"choices":[{"delta":{"content":"a"}}]}',
            b"",
            b'data: {"choices":[{"delta":{"content":"b"}}]}',
        ]
        self.assertEqual(parse_sse_stream(sse_b_top)["content_text"], "ab")


if __name__ == "__main__":
    unittest.main()

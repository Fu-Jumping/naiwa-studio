from __future__ import annotations

import base64
import hashlib
import hmac
import io
import ipaddress
import json
import os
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
        with (
            patch("app.cloud_http.should_use_proxy", return_value=True),
            patch("app.cloud_http.resolve_proxy_config", return_value={"http": "http://127.0.0.1:7890"}),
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


if __name__ == "__main__":
    unittest.main()

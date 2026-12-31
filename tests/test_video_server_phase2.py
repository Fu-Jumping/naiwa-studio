from __future__ import annotations

import io
import json
import os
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

import requests
from PIL import Image

from app.presets_loader import load_presets
from app.prompt_compiler import compile_video_prompt
from app.server import create_server
from app.setup_manager import LocalSetupRunner, _extract_ffmpeg_zip_safe, inspect_environment
from app.video_transcoder import find_ffmpeg_executable

REPO_ROOT = Path(__file__).resolve().parent.parent


def _synthesize_real_mp4(ffmpeg_exe: Path, dst: Path) -> bytes:
    cmd = [
        str(ffmpeg_exe),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x240:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=520:sample_rate=44100",
        "-t",
        "2",
        "-c:v",
        "mpeg4",
        "-q:v",
        "4",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-shortest",
        str(dst),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not dst.is_file():
        raise RuntimeError(f"Failed to synthesize MP4: {res.stderr}")
    return dst.read_bytes()


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


class _Phase2MockServer:
    """Loopback server emulating DashScope video API + downloadable MP4 + mock FFmpeg ZIP."""

    def __init__(self, mp4_bytes: bytes, good_zip: bytes, bad_zip: bytes) -> None:
        self.mp4_bytes = mp4_bytes
        self.good_zip = good_zip
        self.bad_zip = bad_zip
        self.last_video_key = ""
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> "_Phase2MockServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)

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

            def _send_bytes(self, code: int, data: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                outer.last_video_key = str(self.headers.get("Authorization") or "")
                if parsed.path == "/api/v1/tasks/naiwa-connectivity-probe":
                    self._send_json(404, {"code": "TaskNotFound", "message": "not found"})
                    return
                if parsed.path.startswith("/api/v1/tasks/"):
                    self._send_json(
                        200,
                        {"output": {"task_status": "SUCCEEDED", "video_url": f"{outer.base}/media/out.mp4"}},
                    )
                    return
                if parsed.path == "/media/out.mp4":
                    self._send_bytes(200, outer.mp4_bytes, "video/mp4")
                    return
                if parsed.path == "/dl/ffmpeg-good.zip":
                    self._send_bytes(200, outer.good_zip, "application/zip")
                    return
                if parsed.path == "/dl/ffmpeg-slip.zip":
                    self._send_bytes(200, outer.bad_zip, "application/zip")
                    return
                self._send_json(404, {"message": "not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                if length > 0:
                    self.rfile.read(length)
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/api/v1/services/aigc/video-generation/video-synthesis":
                    self._send_json(200, {"output": {"task_id": "ds-p2-1", "task_status": "PENDING"}})
                    return
                self._send_json(404, {"message": "unknown POST"})

        return Handler


class TestVideoServerPhase2(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_upd_disable = os.environ.get("NAIWA_DISABLE_UPDATE_CHECK")
        os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.data_dir = self.tmp_dir / "studio_data"
        self.ffmpeg_exe = find_ffmpeg_executable()
        if self.ffmpeg_exe is not None:
            self.mp4_bytes = _synthesize_real_mp4(self.ffmpeg_exe, self.tmp_dir / "src.mp4")
        else:
            self.mp4_bytes = b"\x00\x00\x00\x18ftypisom" + b"0123456789" * 120
        good_zip = _make_zip_bytes(
            {
                "ffmpeg-master/bin/ffmpeg.exe": b"MZFAKEFFMPEG",
                "ffmpeg-master/doc/readme.txt": b"skip-me",
                "ffmpeg-master/LICENSE.txt": b"LGPL-2.1",
            }
        )
        bad_zip = _make_zip_bytes({"../evil.exe": b"MZEVIL"})
        self.mock = _Phase2MockServer(self.mp4_bytes, good_zip, bad_zip).start()
        self.server = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=self.data_dir)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown_workers(timeout=3.0)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)
        self.mock.stop()
        self._tmp.cleanup()
        if self._prev_upd_disable is None:
            os.environ.pop("NAIWA_DISABLE_UPDATE_CHECK", None)
        else:
            os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = self._prev_upd_disable

    def _wait_job(self, job_id: str, timeout: float = 30.0) -> dict[str, Any]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = requests.get(f"{self.base}/api/jobs/{job_id}", timeout=5)
            r.raise_for_status()
            job = r.json()
            if job["status"] in ("completed", "failed", "cancelled"):
                return job
            time.sleep(0.1)
        self.fail(f"Video job {job_id} did not finish within {timeout}s")

    def test_bootstrap_video_models_and_prompt_compiler_anatomy(self) -> None:
        boot = requests.get(f"{self.base}/api/bootstrap", timeout=5)
        self.assertEqual(boot.status_code, 200)
        data = boot.json()
        self.assertIn("video_models", data["presets"])
        self.assertEqual(len(data["presets"]["video_models"]["providers"]), 4)
        self.assertNotIn("video_api_key", data["settings"])

        presets = load_presets(REPO_ROOT)
        armless_res = compile_video_prompt(
            presets,
            ["naidan"],
            motion_preset_id="happy_bounce",
            custom_motion="挥手拿着咖啡",
            mode="i2v",
        )
        self.assertIn("严禁长出手臂", armless_res["prompt"])
        self.assertIn("多余手臂", armless_res["negative_prompt"])
        self.assertIn("extra arms", armless_res["negative_prompt"])
        self.assertGreaterEqual(len(armless_res["conflicts_resolved"]), 1)

        quad_res = compile_video_prompt(
            presets,
            ["naigou"],
            motion_preset_id="zoom_shock",
            custom_motion="",
            mode="r2v",
        )
        self.assertIn("四足", quad_res["prompt"])
        self.assertIn("主体角色", quad_res["prompt"])
        self.assertIn("extra arms", quad_res["negative_prompt"])

    def test_video_settings_secret_guards_and_diagnostics_scrub(self) -> None:
        secret_key = "sk-video-secret-99887766"
        upd = requests.put(
            f"{self.base}/api/settings",
            json={
                "video_provider": "dashscope_wan",
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_api_key": secret_key,
                "video_model": "wan2.6-i2v-flash",
            },
            timeout=5,
        )
        self.assertEqual(upd.status_code, 200)
        pub = upd.json()
        self.assertNotIn("video_api_key", pub)
        self.assertNotIn(secret_key, upd.text)
        self.assertTrue(pub["video_api_key_set"])
        self.assertTrue(pub["video_api_key_masked"].startswith("****"))

        # Test connectivity reuses key on matching base URL
        ok_res = requests.post(
            f"{self.base}/api/setup/test-video",
            json={"video_provider": "dashscope_wan", "video_api_base": f"{self.mock.base}/api/v1"},
            timeout=5,
        )
        self.assertEqual(ok_res.status_code, 200)
        self.assertTrue(ok_res.json()["ok"])

        # Anti-exfiltration: refuse reusing saved key on a different base URL
        diff_res = requests.post(
            f"{self.base}/api/setup/test-video",
            json={"video_provider": "dashscope_wan", "video_api_base": "https://evil.example.com/api/v1"},
            timeout=5,
        )
        self.assertEqual(diff_res.status_code, 400)

        # Diagnostics ZIP never contains raw video_api_key
        diag = requests.post(f"{self.base}/api/diagnostics/export", timeout=10)
        self.assertEqual(diag.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(diag.content)) as zf:
            for name in zf.namelist():
                txt = zf.read(name).decode("utf-8", errors="ignore")
                self.assertNotIn(secret_key, txt, f"Secret leaked in diagnostics entry {name}")

        # Changing base URL without fresh key clears saved video_api_key
        clr = requests.put(
            f"{self.base}/api/settings",
            json={"video_api_base": "https://dashscope.aliyuncs.com/api/v1"},
            timeout=5,
        )
        self.assertEqual(clr.status_code, 200)
        self.assertFalse(clr.json()["video_api_key_set"])

    def test_http_range_206_416_and_head(self) -> None:
        mp4_file = self.server.storage.outputs_dir / "range_test.mp4"
        mp4_file.write_bytes(self.mp4_bytes)
        url = f"{self.base}/data/outputs/range_test.mp4"
        total = len(self.mp4_bytes)

        r_full = requests.get(url, timeout=5)
        self.assertEqual(r_full.status_code, 200)
        self.assertEqual(r_full.headers.get("Accept-Ranges"), "bytes")
        self.assertEqual(r_full.headers.get("Content-Type"), "video/mp4")
        self.assertEqual(r_full.content, self.mp4_bytes)

        r_head = requests.head(url, headers={"Range": "bytes=0-15"}, timeout=5)
        self.assertEqual(r_head.status_code, 206)
        self.assertEqual(r_head.headers.get("Content-Range"), f"bytes 0-15/{total}")
        self.assertEqual(r_head.headers.get("Content-Length"), "16")
        self.assertEqual(r_head.content, b"")

        r_part = requests.get(url, headers={"Range": "bytes=10-39"}, timeout=5)
        self.assertEqual(r_part.status_code, 206)
        self.assertEqual(r_part.content, self.mp4_bytes[10:40])

        r_open = requests.get(url, headers={"Range": f"bytes={total - 20}-"}, timeout=5)
        self.assertEqual(r_open.status_code, 206)
        self.assertEqual(r_open.content, self.mp4_bytes[-20:])

        r_suffix = requests.get(url, headers={"Range": "bytes=-12"}, timeout=5)
        self.assertEqual(r_suffix.status_code, 206)
        self.assertEqual(r_suffix.content, self.mp4_bytes[-12:])

        r_oob = requests.get(url, headers={"Range": f"bytes={total + 50}-"}, timeout=5)
        self.assertEqual(r_oob.status_code, 416)
        self.assertEqual(r_oob.headers.get("Content-Range"), f"bytes */{total}")

    def test_video_generate_gpu_isolation_clip_gif_orphan_and_no_ffmpeg(self) -> None:
        if self.ffmpeg_exe is None:
            self.skipTest("Local ffmpeg executable not available")

        requests.put(
            f"{self.base}/api/settings",
            json={
                "video_provider": "dashscope_wan",
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_api_key": "sk-vtest-12345678",
                "video_model": "wan2.6-i2v-flash",
            },
            timeout=5,
        ).raise_for_status()

        # Hold gpu_lock to PROVE cloud video queue never blocks on local GPU lock
        self.assertTrue(self.server.gpu_lock.acquire(timeout=1.0))
        try:
            # 1. Short video (5s) -> autoGif defaults True -> MP4 + poster + GIF
            r_short = requests.post(
                f"{self.base}/api/video/generate",
                json={
                    "sourceWorkId": "w_seed_101",
                    "mode": "i2v",
                    "durationSec": 5,
                    "resolution": "720P",
                    "motionPresetId": "gentle_blink",
                },
                timeout=5,
            )
            self.assertEqual(r_short.status_code, 202)
            job_short = self._wait_job(r_short.json()["id"])
            self.assertEqual(job_short["status"], "completed")
            item_short = job_short["items"][0]
            self.assertEqual(item_short["mediaType"], "video")
            self.assertTrue(item_short["video"].endswith(".mp4"))
            self.assertTrue(item_short["poster"].endswith(".png"))
            self.assertTrue(item_short["gif"].endswith(".gif"))

            # Verify orphan guard collects all video media URLs
            with self.server.storage._lock:
                refs = self.server.storage._collect_referenced_data_urls_locked()
            self.assertIn(item_short["video"], refs)
            self.assertIn(item_short["poster"], refs)
            self.assertIn(item_short["gif"], refs)

            # Verify ZIP export includes BOTH MP4 and GIF
            z_resp = requests.post(
                f"{self.base}/api/works/export-zip",
                json={"workIds": [item_short["id"]]},
                timeout=10,
            )
            self.assertEqual(z_resp.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(z_resp.content)) as zf:
                exts = sorted(Path(n).suffix.lower() for n in zf.namelist())
                self.assertEqual(exts, [".gif", ".mp4"])

            # 2. Long video (12s) -> autoGif defaults False -> MP4 + poster, empty GIF
            r_long = requests.post(
                f"{self.base}/api/video/generate",
                json={
                    "sourceWorkId": "w_seed_101",
                    "mode": "i2v",
                    "durationSec": 12,
                    "resolution": "720P",
                },
                timeout=5,
            )
            self.assertEqual(r_long.status_code, 202)
            job_long = self._wait_job(r_long.json()["id"])
            self.assertEqual(job_long["status"], "completed")
            item_long = job_long["items"][0]
            self.assertEqual(item_long["gif"], "")

            # 3. Clip segment [0.4, 1.2] to GIF
            clip_resp = requests.post(
                f"{self.base}/api/video/clip-gif",
                json={"workId": item_long["id"], "startSec": 0.4, "endSec": 1.2, "fps": 10, "width": 240},
                timeout=30,
            )
            self.assertEqual(clip_resp.status_code, 200)
            clip_data = clip_resp.json()
            self.assertTrue(clip_data["gif"].endswith(".gif"))
            gif_path = self.server.storage.resolve_media_url(clip_data["gif"])
            self.assertIsNotNone(gif_path)
            with Image.open(gif_path) as gim:
                self.assertEqual(gim.format, "GIF")
                self.assertGreater(getattr(gim, "n_frames", 1), 1)

            # 4. Graceful behavior when FFmpeg is absent
            with patch("app.server.find_ffmpeg_executable", return_value=None):
                r_nof = requests.post(
                    f"{self.base}/api/video/generate",
                    json={"sourceWorkId": "w_seed_101", "mode": "i2v", "durationSec": 4, "resolution": "720P"},
                    timeout=5,
                )
                self.assertEqual(r_nof.status_code, 202)
                j_nof = self._wait_job(r_nof.json()["id"])
                self.assertEqual(j_nof["status"], "completed")
                self.assertTrue(j_nof["items"][0]["video"].endswith(".mp4"))
                self.assertEqual(j_nof["items"][0]["gif"], "")
                self.assertTrue(any("FFmpeg" in w for w in j_nof["warnings"]))

                clip_fail = requests.post(
                    f"{self.base}/api/video/clip-gif",
                    json={"workId": j_nof["items"][0]["id"], "startSec": 0.0, "endSec": 1.0},
                    timeout=5,
                )
                self.assertEqual(clip_fail.status_code, 400)

            # 5. Deleting video work with ?hard=1 permanently cleans up MP4/poster/GIF files
            vid_file = self.server.storage.resolve_media_url(item_short["video"])
            gif_file = self.server.storage.resolve_media_url(item_short["gif"])
            poster_file = self.server.storage.resolve_media_url(item_short["poster"])
            del_resp = requests.delete(f"{self.base}/api/works/{item_short['id']}?hard=1", timeout=5)
            self.assertEqual(del_resp.status_code, 200)
            self.assertFalse(vid_file.exists())
            self.assertFalse(gif_file.exists())
            self.assertFalse(poster_file.exists())
        finally:
            self.server.gpu_lock.release()

    def test_ffmpeg_installer_and_environment_inspect(self) -> None:
        runner = LocalSetupRunner()
        install_dir = self.tmp_dir / "ff_ok"
        runner.start_ffmpeg(
            install_dir=str(install_dir),
            zip_url_override=f"{self.mock.base}/dl/ffmpeg-good.zip",
        )
        deadline = time.time() + 10.0
        st = runner.get_status()
        while st["running"] and time.time() < deadline:
            time.sleep(0.05)
            st = runner.get_status()
        self.assertEqual(st["status"], "completed")
        self.assertTrue((install_dir / "ffmpeg.exe").is_file())
        self.assertTrue((install_dir / "LICENSE.txt").is_file())
        self.assertFalse((install_dir / "readme.txt").exists())

        # Zip Slip archive rejected cleanly
        slip_zip = self.tmp_dir / "slip.zip"
        slip_zip.write_bytes(self.mock.bad_zip)
        with self.assertRaises(ValueError):
            _extract_ffmpeg_zip_safe(slip_zip, self.tmp_dir / "ff_bad")

        env = inspect_environment(
            REPO_ROOT,
            {
                "ffmpeg_path": str(install_dir / "ffmpeg.exe"),
                "video_provider": "dashscope_wan",
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_api_key": "sk-vid-abc",
                "video_model": "wan2.6-i2v-flash",
            },
            data_dir=self.data_dir,
        )
        self.assertTrue(env["ffmpeg_found"])
        self.assertTrue(env["video_configured"])
        self.assertEqual(env["video_provider"], "dashscope_wan")

    def test_security_validation_cas_bootstrap_and_guards(self) -> None:
        from app.storage import WorkStateConflictError

        # 1. A1 + B3: reject apiBase override and cross-provider mismatch on /api/video/generate
        requests.put(
            f"{self.base}/api/settings",
            json={
                "video_provider": "dashscope_wan",
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_api_key": "sk-vguard-12345678",
                "video_model": "wan2.6-i2v-flash",
            },
            timeout=5,
        ).raise_for_status()
        self.mock.last_video_key = ""
        bad_base = requests.post(
            f"{self.base}/api/video/generate",
            json={"mode": "t2v", "durationSec": 5, "apiBase": "http://127.0.0.1:9/api/v1"},
            timeout=5,
        )
        self.assertEqual(bad_base.status_code, 400)
        self.assertEqual(self.mock.last_video_key, "")

        bad_prov = requests.post(
            f"{self.base}/api/video/generate",
            json={"provider": "minimax_video", "mode": "t2v", "durationSec": 5},
            timeout=5,
        )
        self.assertEqual(bad_prov.status_code, 400)

        # 2. C12: startSec=null & durationSec=1e400 return 400 instead of 500
        mp = self.server.storage.outputs_dir / "cas_src.mp4"
        mp.write_bytes(self.mp4_bytes)
        with self.server.storage._lock:
            self.server.storage._sessions[0]["runs"][0]["items"].append(
                {
                    "id": "wv_cas_test",
                    "mediaType": "video",
                    "charId": "naiwa",
                    "label": "CAS视频",
                    "video": "data/outputs/cas_src.mp4",
                    "image": "",
                    "poster": "",
                    "gif": "",
                    "captionedVideo": "data/outputs/cas_src.mp4",
                    "captionedGif": "",
                    "captionedImage": "",
                }
            )
        r_null = requests.post(
            f"{self.base}/api/video/clip-gif",
            json={"workId": "wv_cas_test", "startSec": None, "endSec": 1.0},
            timeout=5,
        )
        self.assertEqual(r_null.status_code, 400)
        r_inf = requests.post(
            f"{self.base}/api/video/generate",
            data='{"mode":"t2v","durationSec":1e400}',
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        self.assertEqual(r_inf.status_code, 400)

        # 3. C16: rerollWorkId targeting a video work returns 400
        r_reroll = requests.post(
            f"{self.base}/api/generate",
            json={"rerollWorkId": "wv_cas_test", "charIds": ["naiwa"], "ratio": "1:1"},
            timeout=5,
        )
        self.assertEqual(r_reroll.status_code, 400)

        # 4. B7: compare-and-swap conflict in storage and HTTP 409 on mid-clip caption change
        with self.assertRaises(WorkStateConflictError):
            self.server.storage.update_work_media_fields(
                "wv_cas_test",
                {"captionedGif": "data/outputs/nope.gif"},
                expected_fields={"captionedVideo": "data/outputs/other.mp4"},
            )
        if self.ffmpeg_exe is not None:
            orig_clip = __import__("app.server", fromlist=["clip_mp4_to_gif"]).clip_mp4_to_gif

            def _clear_during_clip(src_mp4: Path, dst_gif: Path, **kw: Any) -> Path:
                out = orig_clip(src_mp4, dst_gif, **kw)
                self.server.storage.update_work_media_fields("wv_cas_test", {"captionedVideo": ""})
                return out

            with patch("app.server.clip_mp4_to_gif", side_effect=_clear_during_clip):
                r_conflict = requests.post(
                    f"{self.base}/api/video/clip-gif",
                    json={"workId": "wv_cas_test", "startSec": 0.0, "endSec": 0.8},
                    timeout=30,
                )
            self.assertEqual(r_conflict.status_code, 409)
            item_after = self.server.storage.find_work("wv_cas_test")[2]
            self.assertEqual(item_after["captionedGif"], "")

        # 5. C5: /api/bootstrap exposes activeJobs and activeVideoJobs
        gate = threading.Event()
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs["vjob_fake_active"] = {
                "id": "vjob_fake_active",
                "jobType": "video",
                "status": "running",
                "sessionId": "s_rainy",
                "runId": "r_rainy_1",
                "createdAt": time.time(),
                "items": [],
                "_spec": {"charIds": ["custom_vid_char"]},
            }
            self.server.video_jobs._cancels["vjob_fake_active"] = gate
        boot = requests.get(f"{self.base}/api/bootstrap", timeout=5).json()
        self.assertIn("activeJobs", boot)
        self.assertIn("activeVideoJobs", boot)
        self.assertTrue(any(j["id"] == "vjob_fake_active" for j in boot["activeVideoJobs"]))

        # 6. C15: DELETE /api/custom-characters/<cid> cancels & drains matching video_jobs
        cdir = self.server.storage.custom_chars_dir / "custom_vid_char"
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "sheet.png").write_bytes(b"png")
        with self.server.storage._lock:
            self.server.storage._custom_chars.append(
                {
                    "id": "custom_vid_char",
                    "name": "奶测",
                    "sheet_path": "data/custom_chars/custom_vid_char/sheet.png",
                    "thumb_path": "data/custom_chars/custom_vid_char/sheet.png",
                }
            )
            self.server.storage._atomic_write_json(
                self.server.storage._custom_chars_file, self.server.storage._custom_chars
            )

        def _finish_soon() -> None:
            gate.wait(timeout=2.0)
            with self.server.video_jobs._lock:
                self.server.video_jobs._jobs["vjob_fake_active"]["status"] = "cancelled"

        finisher = threading.Thread(target=_finish_soon, daemon=True)
        finisher.start()
        del_r = requests.delete(f"{self.base}/api/custom-characters/custom_vid_char", timeout=5)
        self.assertEqual(del_r.status_code, 200)
        self.assertTrue(gate.is_set())
        self.assertFalse(cdir.exists())

    def test_ffmpeg_resumable_if_range_416_and_cancel_extract(self) -> None:
        # 1. Cancellable extraction refuses to overwrite dst_dir when cancel_event is set
        cancel_ev = threading.Event()
        cancel_ev.set()
        good_zip = self.tmp_dir / "good_ff.zip"
        good_zip.write_bytes(self.mock.good_zip)
        out_dir = self.tmp_dir / "ff_cancelled"
        with self.assertRaises(InterruptedError):
            _extract_ffmpeg_zip_safe(good_zip, out_dir, cancel_event=cancel_ev)
        self.assertFalse((out_dir / "ffmpeg.exe").exists())

        # 2. HTTP 416 with expected_bytes=0 retries cleanly from byte 0; If-Range sends validator
        payload = b"0123456789ABCDEF" * 64
        seen_headers: list[dict[str, str]] = []
        state = {"step": 0}

        class _RangeHandler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                return

            def do_GET(self) -> None:
                seen_headers.append(
                    {
                        "Range": str(self.headers.get("Range") or ""),
                        "If-Range": str(self.headers.get("If-Range") or ""),
                    }
                )
                state["step"] += 1
                if state["step"] == 1 and self.headers.get("Range"):
                    self.send_response(416)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("ETag", '"v2-etag"')
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            dest = self.tmp_dir / "dl" / "ffmpeg.zip"
            part = dest.with_suffix(".zip.part")
            val = part.with_suffix(".part.validator")
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(b"STALE_OLD_BUILD_BYTES" * 100)
            val.write_text('"v1-etag"', encoding="utf-8")
            runner = LocalSetupRunner()
            runner._download_file_resumable(
                f"http://127.0.0.1:{srv.server_address[1]}/ff.zip",
                dest,
                expected_bytes=0,
                label="FFmpeg",
                base_pct=0,
                span_pct=100,
                models_dir=part.parent,
            )
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(seen_headers[0]["If-Range"], '"v1-etag"')
            self.assertEqual(seen_headers[1]["Range"], "")
            self.assertFalse(val.exists())
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_p3_scrub_preview_zip_env_flag_license_and_setup_reset(self) -> None:
        from app.server import _scrub_obj_secrets

        # D12: 4-7 char secrets scrubbed
        self.assertEqual(_scrub_obj_secrets({"err": "bad key abcd123"}, ["abcd123"]), {"err": "bad key ***"})
        self.assertEqual(_scrub_obj_secrets({"err": "bad key 1234"}, ["1234"]), {"err": "bad key ***"})
        self.assertEqual(_scrub_obj_secrets({"err": "short abc"}, ["abc"]), {"err": "short abc"})

        # D10: Duplicate LICENSE.txt in different archive subdirectories does not collide
        dup_zip = self.tmp_dir / "dup_license.zip"
        dup_zip.write_bytes(
            _make_zip_bytes(
                {
                    "ffmpeg-master/bin/ffmpeg.exe": b"MZFAKEFFMPEG",
                    "ffmpeg-master/LICENSE.txt": b"LGPL-ROOT",
                    "ffmpeg-master/doc/LICENSE.txt": b"LGPL-DOC",
                }
            )
        )
        dup_out = self.tmp_dir / "ff_dup_ok"
        exe_out = _extract_ffmpeg_zip_safe(dup_zip, dup_out)
        self.assertTrue(exe_out.is_file())
        self.assertEqual((dup_out / "LICENSE.txt").read_bytes(), b"LGPL-ROOT")

        # D17: LocalSetupRunner resets ffmpegPath when starting qil or sdcpp installs
        runner = LocalSetupRunner()
        runner._state["ffmpegPath"] = r"D:\stale\ffmpeg.exe"
        fake_qil = self.tmp_dir / "qil.exe"
        fake_qil.write_bytes(b"MZ")
        with patch.object(runner, "_run", return_value=None):
            st_qil = runner.start(fake_qil, models_dir=str(self.tmp_dir / "m1"))
        self.assertEqual(st_qil.get("ffmpegPath"), "")
        with runner._lock:
            runner._state["running"] = False
            runner._state["ffmpegPath"] = r"D:\stale\ffmpeg.exe"
        fake_sd = self.tmp_dir / "sd-cli.exe"
        fake_sd.write_bytes(b"MZ")
        with patch.object(runner, "_run_sdcpp", return_value=None):
            st_sd = runner.start_sdcpp(install_dir=str(self.tmp_dir / "sd1"), existing_sdcpp=fake_sd)
        self.assertEqual(st_sd.get("ffmpegPath"), "")

        # D13: preview_work_caption returns HTTP 400 for existing posterless t2v video
        mp_t2v = self.server.storage.outputs_dir / "t2v_noposter.mp4"
        mp_t2v.write_bytes(self.mp4_bytes)
        cap_mp4 = self.server.storage.captioned_dir / "cap_vid_only.mp4"
        cap_mp4.write_bytes(self.mp4_bytes)
        orig_gif = self.server.storage.outputs_dir / "orig_uncap.gif"
        orig_gif.write_bytes(b"GIF89a")
        with self.server.storage._lock:
            self.server.storage._sessions[0]["runs"][0]["items"].append(
                {
                    "id": "wv_p3_noposter",
                    "mediaType": "video",
                    "charId": "naiwa",
                    "label": "无封面视频",
                    "video": "data/outputs/t2v_noposter.mp4",
                    "image": "",
                    "poster": "",
                    "gif": "",
                    "captionedVideo": "",
                    "captionedGif": "",
                    "captionedImage": "",
                }
            )
            self.server.storage._sessions[0]["runs"][0]["items"].append(
                {
                    "id": "wv_p3_cap_no_capgif",
                    "mediaType": "video",
                    "charId": "naiwa",
                    "label": "仅带字MP4",
                    "video": "data/outputs/t2v_noposter.mp4",
                    "image": "",
                    "poster": "",
                    "gif": "data/outputs/orig_uncap.gif",
                    "captionedVideo": "data/captioned/cap_vid_only.mp4",
                    "captionedGif": "",
                    "captionedImage": "",
                }
            )
        prev_r = requests.post(
            f"{self.base}/api/works/wv_p3_noposter/caption-preview",
            json={"captionStyle": "redbar", "captionText": "hi"},
            timeout=5,
        )
        self.assertEqual(prev_r.status_code, 400)
        self.assertIn("FFmpeg", prev_r.json().get("error", ""))

        # D14: export-zip streams ZIP and does NOT pair captionedVideo with uncaptioned gif
        z_resp = requests.post(
            f"{self.base}/api/works/export-zip",
            json={"workIds": ["wv_p3_cap_no_capgif"]},
            timeout=10,
        )
        self.assertEqual(z_resp.status_code, 200)
        self.assertEqual(z_resp.headers.get("Content-Length"), str(len(z_resp.content)))
        with zipfile.ZipFile(io.BytesIO(z_resp.content)) as zf:
            exts = [Path(n).suffix.lower() for n in zf.namelist()]
            self.assertEqual(exts, [".mp4"])
        # Bounded wait (<=1.0s) so HTTP/1.1 Keep-Alive server `finally: unlink` finishes cleanly on Windows
        deadline_zip = time.monotonic() + 1.0
        while list(self.server.storage.tmp_dir.glob("naiwa_export_*.zip")) and time.monotonic() < deadline_zip:
            time.sleep(0.02)
        self.assertEqual(list(self.server.storage.tmp_dir.glob("naiwa_export_*.zip")), [])

        # D16: env-injected API keys expose *_api_key_from_env=True while saved keys report False
        with patch.dict(
            os.environ,
            {
                "NAIWA_VIDEO_API_BASE": "https://dashscope.aliyuncs.com/api/v1",
                "NAIWA_VIDEO_API_KEY": "sk-env-video-123456",
            },
            clear=False,
        ):
            requests.put(
                f"{self.base}/api/settings",
                json={"video_api_base": "https://dashscope.aliyuncs.com/api/v1", "clear_video_api_key": True},
                timeout=5,
            ).raise_for_status()
            pub_env = requests.get(f"{self.base}/api/settings", timeout=5).json()
            self.assertTrue(pub_env["video_api_key_set"])
            self.assertTrue(pub_env["video_api_key_from_env"])
            requests.put(
                f"{self.base}/api/settings",
                json={"video_api_key": "sk-saved-video-999999"},
                timeout=5,
            ).raise_for_status()
            pub_saved = requests.get(f"{self.base}/api/settings", timeout=5).json()
            self.assertTrue(pub_saved["video_api_key_set"])
            self.assertFalse(pub_saved["video_api_key_from_env"])

    def test_stage3_srv01_04_07_08_09_10_and_cs_vid_edge_fixes(self) -> None:
        from app.backends import CloudAPIError
        from app.video_backends import VideoGenResult, _AppShutdownPause

        # Configure primary + backup video endpoints
        requests.put(
            f"{self.base}/api/settings",
            json={
                "video_provider": "dashscope_wan",
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_backup_base": "https://backup.example.com/api/v1",
                "video_api_key": "sk-s3-video-key",
                "video_model": "wan2.6-i2v-flash",
            },
            timeout=5,
        ).raise_for_status()

        # Prepare image & video works
        src_img = self.server.storage.outputs_dir / "s3_src.png"
        Image.new("RGB", (64, 64), (100, 150, 200)).save(src_img, "PNG")
        ref_img2 = self.server.storage.outputs_dir / "s3_ref2.png"
        Image.new("RGB", (64, 64), (200, 120, 90)).save(ref_img2, "PNG")
        mp4_fake = self.server.storage.outputs_dir / "s3_bad_frame.mp4"
        mp4_fake.write_bytes(self.mp4_bytes)
        with self.server.storage._lock:
            sid = self.server.storage._sessions[0]["id"]
            rid = self.server.storage._sessions[0]["runs"][0]["id"]
            self.server.storage._sessions[0]["runs"][0]["items"].extend(
                [
                    {"id": "w_s3_img1", "charId": "naiwa", "label": "图1", "image": "data/outputs/s3_src.png"},
                    {"id": "w_s3_img2", "charId": "naiwa", "label": "图2", "image": "data/outputs/s3_ref2.png"},
                ]
            )

        # 1. SRV-09 & CS-VID-06: strict validation (refWorkIds string, mp4 frame, bad ratio/res, deleted ref, includeCharSheet cap)
        self.assertEqual(
            requests.post(
                f"{self.base}/api/video/generate",
                json={"mode": "r2v", "model": "wan2.6-r2v", "refWorkIds": "w_s3_img1"},
                timeout=5,
            ).status_code,
            400,
        )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/video/generate",
                json={"mode": "r2v", "model": "wan2.6-r2v", "refUrls": "data/outputs/s3_src.png"},
                timeout=5,
            ).status_code,
            400,
        )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/video/generate",
                json={"mode": "i2v", "model": "wan2.6-i2v-flash", "firstFrameUrl": "data/outputs/s3_bad_frame.mp4"},
                timeout=5,
            ).status_code,
            400,
        )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/video/generate",
                json={"mode": "i2v", "model": "wan2.6-i2v-flash", "sourceWorkId": "w_s3_img1", "ratio": "999:1"},
                timeout=5,
            ).status_code,
            400,
        )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/video/generate",
                json={"mode": "i2v", "model": "wan2.6-i2v-flash", "sourceWorkId": "w_s3_img1", "resolution": "9999K"},
                timeout=5,
            ).status_code,
            400,
        )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/video/generate",
                json={"mode": "r2v", "model": "wan2.6-r2v", "refWorkIds": ["w_does_not_exist"]},
                timeout=5,
            ).status_code,
            400,
        )
        # includeCharSheet respects max_ref_images (wan2.6-r2v default cap <= 4)
        extra_paths: list[str] = []
        for idx in range(4):
            ep = self.server.storage.outputs_dir / f"s3_cap_{idx}.png"
            Image.new("RGB", (32, 32), (idx * 50, 100, 150)).save(ep, "PNG")
            extra_paths.append(f"data/outputs/s3_cap_{idx}.png")
        captured_reqs: list[Any] = []

        def _capture_gen(self_a, req, out_mp4, **kw):
            captured_reqs.append(req)
            out_mp4.write_bytes(self.mp4_bytes)
            return VideoGenResult(
                mp4_path=out_mp4,
                duration_sec=5,
                resolution="720P",
                has_audio=False,
                provider="dashscope_wan",
                model=req.model,
                task_id="tid-cap-1",
                elapsed_sec=0.1,
                bytes_size=len(self.mp4_bytes),
            )

        with patch("app.video_backends.DashScopeWanAdapter.generate_video", _capture_gen):
            r_cap = requests.post(
                f"{self.base}/api/video/generate",
                json={
                    "mode": "r2v",
                    "model": "wan2.6-r2v",
                    "refUrls": extra_paths,
                    "charIds": ["naiwa", "naifen"],
                    "includeCharSheet": True,
                },
                timeout=5,
            )
            self.assertEqual(r_cap.status_code, 202, r_cap.text)
            j_cap = self._wait_job(r_cap.json()["id"])
            self.assertEqual(j_cap["status"], "completed")
            # wan2.6-r2v max_ref_images=5: 4 refUrls + 2 charIds with includeCharSheet trims to 5 (never 6)
            self.assertEqual(len(captured_reqs[0].ref_images), 5)

        # 2. SRV-07: cancel_jobs_for_works matches lastFrameWorkId and refWorkIds
        fl_gate = threading.Event()
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs["v_ref_test"] = {
                "id": "v_ref_test",
                "status": "queued",
                "sessionId": sid,
                "runId": rid,
                "sourceWorkId": "w_s3_img1",
                "_referencedWorkIds": ["w_s3_img1", "w_s3_img2"],
                "items": [],
            }
            self.server.video_jobs._cancels["v_ref_test"] = fl_gate
        self.server.video_jobs.cancel_jobs_for_works(["w_s3_img2"])
        self.assertTrue(fl_gate.is_set())
        self.assertEqual(self.server.video_jobs._jobs["v_ref_test"]["status"], "cancelled")

        # 3. SRV-08: cancel + non-InterruptedError RuntimeError stays cancelled; late on_progress ignored
        j_id_race = "v_race_08"
        ev_race = threading.Event()
        ev_race.set()
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs[j_id_race] = {
                "id": j_id_race,
                "status": "running",
                "sessionId": sid,
                "runId": rid,
                "stageText": "运行中",
                "items": [],
                "warnings": [],
                "traceIds": {},
                "remoteTaskId": "tid-race",
            }
            self.server.video_jobs._cancels[j_id_race] = ev_race
        self.server.video_jobs._handle_job_exception(j_id_race, RuntimeError("aborted socket"))
        self.assertEqual(self.server.video_jobs._jobs[j_id_race]["status"], "cancelled")

        # 4. SRV-01: timeout/network error keeps run_id; orphan rescue unpacks 4-tuple from begin_run_in_session
        j_id_to = "v_timeout_01"
        t_sid, t_rid, _, _ = self.server.storage.begin_run_in_session(sid, {"kind": "video", "charIds": ["naiwa"]})
        self.server.storage.save_cloud_video_job(
            {
                "job_id": j_id_to,
                "task_id": "tid-to-01",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "api_base": f"{self.mock.base}/api/v1",
                "session_id": t_sid,
                "run_id": t_rid,
                "submitted_at": time.time(),
            }
        )
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs[j_id_to] = {
                "id": j_id_to,
                "status": "running",
                "sessionId": t_sid,
                "runId": t_rid,
                "items": [],
                "warnings": [],
                "traceIds": {},
                "remoteTaskId": "tid-to-01",
            }
            self.server.video_jobs._cancels[j_id_to] = threading.Event()
        self.server.video_jobs._handle_job_exception(
            j_id_to, CloudAPIError("请求超时", category="timeout", retryable=True)
        )
        self.assertIsNotNone(self.server.storage.get_run_index(t_sid, t_rid))
        # Now rescue orphan video whose original session/run was deleted
        rescue_job = {
            "id": "v_rescue_01",
            "status": "running",
            "sessionId": "s_gone",
            "runId": "r_gone",
            "sourceWorkId": None,
            "items": [],
            "warnings": [],
            "traceIds": {},
            "remoteTaskId": "tid-rescue-01",
        }
        rescue_mp4 = self.server.storage.outputs_dir / "vid_rescue_01.mp4"
        rescue_mp4.write_bytes(self.mp4_bytes)
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs["v_rescue_01"] = rescue_job
        res_fake = VideoGenResult(
            mp4_path=rescue_mp4,
            duration_sec=2,
            resolution="720P",
            has_audio=False,
            provider="dashscope_wan",
            model="wan2.6-i2v-flash",
            task_id="tid-rescue-01",
            elapsed_sec=0.1,
            bytes_size=len(self.mp4_bytes),
        )
        self.server.video_jobs._finalize_downloaded_video(
            "v_rescue_01",
            rescue_job,
            threading.Event(),
            res_fake,
            rescue_mp4,
            rescue_mp4.name,
            int(time.time()),
            "resc01",
            {"charIds": ["naiwa"], "label": "恢复视频", "ffmpegPath": None, "autoGif": False, "mode": "i2v"},
            lambda c, t, m: None,
        )
        self.assertEqual(rescue_job["status"], "completed")
        self.assertEqual(len(rescue_job["items"]), 1)
        self.assertIsNotNone(self.server.storage.find_work(rescue_job["items"][0]["id"]))
        self.assertTrue(any("自动恢复的云端视频" in w for w in rescue_job["warnings"]))

        # 5. SRV-10: HLS download uses adapter._allow_loopback() and passes model= to get_download_headers
        hls_calls: dict[str, Any] = {}

        class _FakeAdapter:
            def _allow_loopback(self) -> bool:
                return False

            def get_download_headers(self, url: str, model: str = "") -> dict[str, str]:
                hls_calls["model"] = model
                return {"X-Test": "1"}

        def _fake_dl_hls(m3u8_file, src_url, hls_dir, **kw):
            hls_calls["allow_loopback"] = kw.get("allow_loopback")
            return m3u8_file, False

        hls_job = {
            "id": "v_hls_10",
            "model": "wan2.6-i2v-flash",
            "status": "running",
            "sessionId": sid,
            "runId": rid,
            "sourceWorkId": None,
            "items": [],
            "warnings": [],
            "traceIds": {},
        }
        hls_mp4 = self.server.storage.outputs_dir / "vid_hls_10.mp4"
        hls_mp4.write_bytes(self.mp4_bytes)
        hls_res = VideoGenResult(
            mp4_path=hls_mp4,
            duration_sec=2,
            resolution="720P",
            has_audio=False,
            provider="dashscope_wan",
            model="wan2.6-i2v-flash",
            task_id="tid-hls-10",
            elapsed_sec=0.1,
            bytes_size=len(self.mp4_bytes),
            is_hls=True,
            source_url="http://127.0.0.1:9999/master.m3u8",
        )
        with (
            patch("app.server.find_ffmpeg_executable", return_value=Path("fake-ffmpeg")),
            patch("app.video_transcoder.download_hls_to_local_dir", side_effect=_fake_dl_hls),
            patch("app.server.remux_hls_to_mp4", return_value=hls_mp4),
            patch("app.server.probe_video_info", return_value={"duration_sec": 2.0, "has_audio": False}),
            patch("app.server.ensure_webview_playable_mp4", return_value=(False, [])),
            patch("app.server.extract_poster_png", return_value=hls_mp4),
        ):
            self.server.video_jobs._finalize_downloaded_video(
                "v_hls_10",
                hls_job,
                threading.Event(),
                hls_res,
                hls_mp4,
                hls_mp4.name,
                int(time.time()),
                "hls10",
                {"charIds": ["naiwa"], "label": "HLS", "autoGif": False, "_adapter": _FakeAdapter()},
                lambda c, t, m: None,
            )
        self.assertIs(hls_calls.get("allow_loopback"), False)
        self.assertEqual(hls_calls.get("model"), "wan2.6-i2v-flash")

        # 6. CS-VID-02: shutdown during FFmpeg probe keeps MP4, recovery record & run_id intact
        p_sid, p_rid, _, _ = self.server.storage.begin_run_in_session(sid, {"kind": "video", "charIds": ["naiwa"]})
        shut_mp4 = self.server.storage.outputs_dir / "vid_shut_02.mp4"
        shut_mp4.write_bytes(self.mp4_bytes)
        self.server.storage.save_cloud_video_job(
            {
                "job_id": "v_shut_02",
                "task_id": "tid-shut-02",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "api_base": f"{self.mock.base}/api/v1",
                "session_id": p_sid,
                "run_id": p_rid,
                "submitted_at": time.time(),
            }
        )
        shut_job = {
            "id": "v_shut_02",
            "status": "running",
            "sessionId": p_sid,
            "runId": p_rid,
            "sourceWorkId": None,
            "items": [],
            "warnings": [],
            "traceIds": {},
            "remoteTaskId": "tid-shut-02",
        }
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs["v_shut_02"] = shut_job
            self.server.video_jobs._cancels["v_shut_02"] = threading.Event()
        self.server.video_jobs._shutdown.set()
        try:
            with (
                patch("app.server.find_ffmpeg_executable", return_value=Path("fake-ffmpeg")),
                patch("app.server.probe_video_info", side_effect=RuntimeError("rc=1")),
            ):
                self.server.video_jobs._finalize_downloaded_video(
                    "v_shut_02",
                    shut_job,
                    threading.Event(),
                    VideoGenResult(
                        mp4_path=shut_mp4,
                        duration_sec=2,
                        resolution="720P",
                        has_audio=False,
                        provider="dashscope_wan",
                        model="wan2.6-i2v-flash",
                        task_id="tid-shut-02",
                        elapsed_sec=0.1,
                        bytes_size=len(self.mp4_bytes),
                    ),
                    shut_mp4,
                    shut_mp4.name,
                    int(time.time()),
                    "shut02",
                    {"charIds": ["naiwa"], "label": "关机测试", "autoGif": False},
                    lambda c, t, m: None,
                )
        finally:
            self.server.video_jobs._shutdown.clear()
        self.assertEqual(shut_job["status"], "interrupted")
        self.assertTrue(shut_mp4.exists())
        self.assertIsNotNone(self.server.storage.get_run_index(p_sid, p_rid))
        rec_after_shut = next(r for r in self.server.storage.list_cloud_video_jobs() if r["job_id"] == "v_shut_02")
        self.assertEqual(rec_after_shut.get("paused_reason"), "shutdown")
        self.assertEqual(rec_after_shut.get("local_mp4_path"), shut_mp4.name)

        # 7. SRV-04 & CS-EDGE-04 & CS-VID-07 & CS-VID-09: recovery loader hardening, backup_base, auth_mode=none, NaN, dedup, REST endpoints
        self.server.storage.save_cloud_video_job(
            {
                "job_id": "v_nan_ts",
                "task_id": "tid-nan",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "api_base": f"{self.mock.base}/api/v1",
                "submitted_at": "NaN",
            }
        )
        self.server.storage.save_cloud_video_job(
            {
                "job_id": "v_bad_dur",
                "task_id": "tid-baddur",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "api_base": f"{self.mock.base}/api/v1",
                "duration_sec": "five",
                "submitted_at": time.time(),
            }
        )
        self.server.storage.save_cloud_video_job(
            {
                "job_id": "v_backup_ok",
                "task_id": "tid-backup-04",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "api_base": "https://backup.example.com/api/v1",
                "submitted_at": time.time(),
            }
        )
        with patch.object(self.server.video_jobs, "_run_recovered_job_guarded", return_value=None):
            self.server.video_jobs._recover_persisted_jobs()
        remaining_ids = {r["job_id"] for r in self.server.storage.list_cloud_video_jobs()}
        self.assertNotIn("v_nan_ts", remaining_ids)
        self.assertNotIn("v_bad_dur", remaining_ids)
        self.assertIn("v_backup_ok", remaining_ids)
        self.assertIn("v_backup_ok", self.server.video_jobs._jobs)

        # auth_mode="none" keyless recovery eligibility
        ok_keyless, reason_kl, _ = self.server.video_jobs._evaluate_recovery_eligibility(
            {
                "job_id": "v_kl",
                "task_id": "tid-kl",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "api_base": f"{self.mock.base}/api/v1",
                "auth_mode": "none",
                "submitted_at": time.time(),
            },
            {
                "video_provider": "dashscope_wan",
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_api_key": "",
                "video_auth_mode": "none",
            },
            time.time(),
        )
        self.assertTrue(ok_keyless, reason_kl)

        # GET /api/video/recovery-jobs & DELETE /api/video/recovery-jobs/<id> & GET /api/runtime/active-tasks
        rec_list = requests.get(f"{self.base}/api/video/recovery-jobs", timeout=5)
        self.assertEqual(rec_list.status_code, 200)
        self.assertTrue(any(j["jobId"] == "v_backup_ok" for j in rec_list.json()["jobs"]))
        self.assertEqual(requests.delete(f"{self.base}/api/video/recovery-jobs/v_shut_02", timeout=5).status_code, 200)
        self.assertEqual(requests.delete(f"{self.base}/api/video/recovery-jobs/v_shut_02", timeout=5).status_code, 404)
        rt = requests.get(f"{self.base}/api/runtime/active-tasks", timeout=5)
        self.assertEqual(rt.status_code, 200)
        for key in ("hasActive", "total", "video", "videoSubmitting", "image", "transcode", "setup"):
            self.assertIn(key, rt.json())

        # CS-VID-07: _send_json sanitizes NaN to valid strict RFC 8259 JSON
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs["v_nan_resp"] = {
                "id": "v_nan_resp",
                "status": "completed",
                "createdAt": float("nan"),
                "items": [],
            }
        raw_resp = requests.get(f"{self.base}/api/jobs/v_nan_resp", timeout=5)
        self.assertEqual(raw_resp.status_code, 200)
        self.assertNotIn("NaN", raw_resp.text)
        parsed_strict = json.loads(raw_resp.text, parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
        self.assertIsNone(parsed_strict["createdAt"])

        # 8. CS-EDGE-02: cancel atomically deletes recovery record immediately & beats shutdown pause
        self.server.storage.save_cloud_video_job(
            {
                "job_id": "v_cancel_edge",
                "task_id": "tid-ce-02",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "api_base": f"{self.mock.base}/api/v1",
                "submitted_at": time.time(),
            }
        )
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs["v_cancel_edge"] = {
                "id": "v_cancel_edge",
                "status": "running",
                "sessionId": sid,
                "runId": rid,
                "items": [],
                "remoteTaskId": "tid-ce-02",
            }
            self.server.video_jobs._cancels["v_cancel_edge"] = threading.Event()
        self.assertTrue(self.server.video_jobs.cancel_job("v_cancel_edge"))
        self.assertFalse(
            any(r["job_id"] == "v_cancel_edge" for r in self.server.storage.list_cloud_video_jobs())
        )

        # 9. MEDIA-04: clip-gif forwards cancel_event, proc_register, job_id
        if self.ffmpeg_exe is not None:
            with self.server.storage._lock:
                self.server.storage._sessions[0]["runs"][0]["items"].append(
                    {
                        "id": "wv_media04",
                        "mediaType": "video",
                        "charId": "naiwa",
                        "label": "裁剪测试",
                        "video": "data/outputs/s3_bad_frame.mp4",
                        "image": "",
                        "poster": "",
                        "gif": "",
                        "captionedVideo": "",
                        "captionedGif": "",
                    }
                )
            clip_kw: dict[str, Any] = {}

            def _fake_clip(*args, **kw):
                clip_kw.update(kw)
                Path(args[1]).write_bytes(b"GIF89a")
                return Path(args[1])

            with patch("app.server.clip_mp4_to_gif", side_effect=_fake_clip):
                r_clip = requests.post(
                    f"{self.base}/api/video/clip-gif",
                    json={"workId": "wv_media04", "startSec": 0.0, "endSec": 1.0},
                    timeout=5,
                )
            self.assertEqual(r_clip.status_code, 200)
            self.assertIsNotNone(clip_kw.get("cancel_event"))
            self.assertTrue(callable(clip_kw.get("proc_register")))
            self.assertTrue(str(clip_kw.get("job_id") or "").startswith("mjob_"))

        # 10. CS-VID-01: VideoJobManager.shutdown() waits for in-flight submitting POST to save remoteTaskId
        submit_started = threading.Event()
        allow_submit_finish = threading.Event()

        class _SlowSubmitAdapter:
            api_base = f"{self.mock.base}/api/v1"
            exact_url = False
            dialect = "auto"
            auth_mode = "auto"
            key_pool_mode = "client_rotate"

            def export_task_meta(self, tid: str) -> dict[str, Any]:
                return {"key_index": 1}

            def generate_video(self, req, out_mp4, **kw):
                submit_started.set()
                allow_submit_finish.wait(timeout=3.0)
                kw["on_task_submitted"]("tid-inflight-01")
                raise _AppShutdownPause("shutdown")

        from app.video_backends import VideoGenRequest

        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs["v_inflight_01"] = {
                "id": "v_inflight_01",
                "jobType": "video",
                "status": "queued",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "mode": "t2v",
                "sessionId": sid,
                "runId": rid,
                "sourceWorkId": None,
                "items": [],
                "warnings": [],
                "traceIds": {},
                "remoteTaskId": "",
                "submitting": False,
                "cancelRequested": False,
                "_spec": {
                    "adapter": _SlowSubmitAdapter(),
                    "req": VideoGenRequest(prompt="bounce", mode="t2v", duration_sec=5, resolution="720P"),
                    "charIds": ["naiwa"],
                    "label": "在途提交",
                    "sourceImgUrl": "",
                    "autoGif": False,
                },
            }
            self.server.video_jobs._cancels["v_inflight_01"] = threading.Event()
        self.server.video_jobs._pool.submit(self.server.video_jobs._run_job_guarded, "v_inflight_01")
        self.assertTrue(submit_started.wait(timeout=3.0))

        def _release_post() -> None:
            time.sleep(0.15)
            allow_submit_finish.set()

        threading.Thread(target=_release_post, daemon=True).start()
        self.server.video_jobs.shutdown(timeout=3.0)
        self.assertTrue(
            any(r.get("task_id") == "tid-inflight-01" and r.get("key_index") == 1 for r in self.server.storage.list_cloud_video_jobs())
        )

    def test_pause_for_shutdown_and_submit_never_resurrect_cancelled_job(self) -> None:
        sid = self.server.storage.list_sessions()[0]["id"]
        _, rid, _, _ = self.server.storage.begin_run_in_session(sid, {"kind": "video", "charIds": ["naiwa"]})
        jid = "vjob_race_pause_01"
        cancel_ev = threading.Event()
        job = {
            "id": jid,
            "jobType": "video",
            "status": "running",
            "provider": "dashscope_wan",
            "model": "wan2.6-i2v-flash",
            "mode": "t2v",
            "sessionId": sid,
            "runId": rid,
            "sourceWorkId": None,
            "items": [],
            "warnings": [],
            "traceIds": {},
            "remoteTaskId": "tid_race_01",
            "submitting": False,
            "cancelRequested": False,
        }
        self.server.storage.save_cloud_video_job({
            "job_id": jid,
            "task_id": "tid_race_01",
            "provider": "dashscope_wan",
            "model": "wan2.6-i2v-flash",
            "api_base": f"{self.mock.base}/api/v1",
            "submitted_at": time.time(),
        })
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs[jid] = job
            self.server.video_jobs._cancels[jid] = cancel_ev

        # Cancel BEFORE pause -> pause MUST NOT resurrect the record or overwrite status to interrupted
        self.assertTrue(self.server.video_jobs.cancel_job(jid))
        self.server.video_jobs._pause_for_shutdown(jid, job)
        self.assertEqual(job["status"], "cancelled")
        self.assertFalse(any(r.get("job_id") == jid for r in self.server.storage.list_cloud_video_jobs()))

        # Race in on_task_submitted: cancel happens while save_cloud_video_job executes -> post-check removes record
        jid2 = "vjob_race_submit_02"
        cancel_ev2 = threading.Event()
        orig_save = self.server.storage.save_cloud_video_job

        def _save_then_cancel(rec: dict[str, Any]) -> None:
            orig_save(rec)
            if rec.get("job_id") == jid2:
                cancel_ev2.set()

        from app.video_backends import VideoGenRequest

        class _RaceSubmitAdapter:
            api_base = f"{self.mock.base}/api/v1"
            exact_url = False
            dialect = "auto"
            auth_mode = "auto"
            key_pool_mode = "client_rotate"

            def export_task_meta(self, tid: str) -> dict[str, Any]:
                return {}

            def generate_video(self, req, out_mp4, **kw):
                kw["on_task_submitted"]("tid_race_02")
                raise InterruptedError("cancelled")

        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs[jid2] = {
                "id": jid2,
                "jobType": "video",
                "status": "queued",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "mode": "t2v",
                "sessionId": sid,
                "runId": rid,
                "sourceWorkId": None,
                "items": [],
                "warnings": [],
                "traceIds": {},
                "remoteTaskId": "",
                "submitting": False,
                "cancelRequested": False,
                "_spec": {
                    "adapter": _RaceSubmitAdapter(),
                    "req": VideoGenRequest(prompt="test", mode="t2v", duration_sec=5, resolution="720P"),
                    "charIds": ["naiwa"],
                    "label": "竞态测试",
                    "sourceImgUrl": "",
                    "autoGif": False,
                },
            }
            self.server.video_jobs._cancels[jid2] = cancel_ev2
        with patch.object(self.server.storage, "save_cloud_video_job", side_effect=_save_then_cancel):
            self.server.video_jobs._execute_job(jid2)
        self.assertFalse(any(r.get("job_id") == jid2 for r in self.server.storage.list_cloud_video_jobs()))
        self.assertEqual(self.server.video_jobs._jobs[jid2]["status"], "cancelled")

    def test_recovery_reuses_valid_local_mp4_and_rejects_escape(self) -> None:
        sid = self.server.storage.list_sessions()[0]["id"]
        _, rid, _, _ = self.server.storage.begin_run_in_session(sid, {"kind": "video", "charIds": ["naiwa"]})
        local_name = "vid_saved_local_test.mp4"
        local_file = self.server.storage.outputs_dir / local_name
        local_file.write_bytes(self.mp4_bytes)

        # Escape / empty / missing files MUST report hasLocalMp4=False
        for bad_name, expected in (("../outside.mp4", False), ("missing_nope.mp4", False)):
            self.server.storage.save_cloud_video_job({
                "job_id": f"vjob_bad_{abs(hash(bad_name))}",
                "task_id": f"tid_bad_{abs(hash(bad_name))}",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "api_base": f"{self.mock.base}/api/v1",
                "submitted_at": time.time(),
                "local_mp4_path": bad_name,
            })
        jobs_list = self.server.video_jobs.get_recovery_jobs()
        for row in jobs_list:
            if row["jobId"].startswith("vjob_bad_"):
                self.assertFalse(row["hasLocalMp4"])

        # Valid local MP4 skips create_video_backend and finalizes even when submitted_at is >24h old
        jid = "vjob_local_mp4_ok"
        self.server.storage.save_cloud_video_job({
            "job_id": jid,
            "task_id": "tid_local_mp4_ok",
            "provider": "dashscope_wan",
            "model": "wan2.6-i2v-flash",
            "api_base": f"{self.mock.base}/api/v1",
            "mode": "t2v",
            "duration_sec": 2,
            "resolution": "720P",
            "session_id": sid,
            "run_id": rid,
            "char_ids": ["naiwa"],
            "label": "本地复用测试",
            "submitted_at": time.time() - 90000,
            "local_mp4_path": local_name,
        })
        rec_rows = self.server.video_jobs.get_recovery_jobs()
        target_row = next(r for r in rec_rows if r["jobId"] == jid)
        self.assertTrue(target_row["hasLocalMp4"])
        self.assertTrue(target_row["recoverable"])
        self.assertFalse(target_row["expired"])

        rec_full = next(r for r in self.server.storage.list_cloud_video_jobs() if r["job_id"] == jid)
        cancel_ev = threading.Event()
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs[jid] = {
                "id": jid,
                "jobType": "video",
                "status": "queued",
                "provider": "dashscope_wan",
                "model": "wan2.6-i2v-flash",
                "mode": "t2v",
                "sessionId": sid,
                "runId": rid,
                "sourceWorkId": None,
                "items": [],
                "warnings": [],
                "traceIds": {},
                "remoteTaskId": "tid_local_mp4_ok",
                "submitting": False,
                "cancelRequested": False,
            }
            self.server.video_jobs._cancels[jid] = cancel_ev
        with patch("app.server.create_video_backend", side_effect=AssertionError("must not recreate backend when local MP4 exists")):
            self.server.video_jobs._resume_persisted_job(jid, rec_full)
        self.assertEqual(self.server.video_jobs._jobs[jid]["status"], "completed")
        self.assertTrue(self.server.video_jobs._jobs[jid]["items"][0]["video"].endswith(local_name))

    def test_user_path_audit_video_regressions(self) -> None:
        from app.video_backends import VideoGenResult

        requests.put(
            f"{self.base}/api/settings",
            json={
                "video_provider": "dashscope_wan",
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_api_key": "sk-vtest-12345678",
                "video_model": "wan2.6-i2v-flash",
                "allow_private_cloud_relay": True,
            },
            timeout=5,
        )

        # --- UP-14: concurrent retry_recovery_job never double-submits ---
        sid0 = self.server.storage.list_sessions()[0]["id"]
        _, rid0, _, _ = self.server.storage.begin_run_in_session(sid0, {"kind": "video", "charIds": ["naiwa"]})
        rec_jid = "vjob_up14_race"
        self.server.storage.save_cloud_video_job({
            "job_id": rec_jid,
            "task_id": "tid_up14_race",
            "provider": "dashscope_wan",
            "model": "wan2.6-i2v-flash",
            "api_base": f"{self.mock.base}/api/v1",
            "mode": "t2v",
            "duration_sec": 2,
            "resolution": "720P",
            "session_id": sid0,
            "run_id": rid0,
            "char_ids": ["naiwa"],
            "label": "并发恢复",
            "submitted_at": time.time(),
        })
        submit_calls = 0
        submit_lock = threading.Lock()
        barrier = threading.Barrier(4)
        outcomes: list[tuple[int, dict[str, Any]]] = []
        errors: list[Exception] = []
        outcomes_lock = threading.Lock()

        def _fake_pool_submit(fn, *args, **kwargs):
            nonlocal submit_calls
            with submit_lock:
                submit_calls += 1
            return None

        def _worker():
            barrier.wait()
            try:
                res = self.server.video_jobs.retry_recovery_job(rec_jid)
                with outcomes_lock:
                    outcomes.append(res)
            except Exception as exc:
                with outcomes_lock:
                    errors.append(exc)

        with patch.object(self.server.video_jobs._pool, "submit", side_effect=_fake_pool_submit):
            threads = [threading.Thread(target=_worker) for _ in range(4)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=5.0)
        self.assertEqual(errors, [])
        self.assertEqual(submit_calls, 1)
        codes = sorted(c for c, _ in outcomes)
        self.assertEqual(codes, [200, 200, 200, 202])
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs.pop(rec_jid, None)
            self.server.video_jobs._cancels.pop(rec_jid, None)
        self.server.video_jobs._clear_active_ref_urls(rec_jid)
        self.server.storage.remove_cloud_video_job(rec_jid)

        # --- UP-17: T2V honors explicit sessionId & charIds and validates/falls back ---
        s_target = requests.post(f"{self.base}/api/sessions", json={"charIds": ["naifen"]}, timeout=5).json()["id"]
        captured_t2v: list[Any] = []

        class _CaptureAdapter:
            api_base = f"{self.mock.base}/api/v1"
            exact_url = False
            dialect = "auto"
            auth_mode = "auto"
            key_pool_mode = "client_rotate"

            def validate_request(self, req, model):
                return None

            def generate_video(self, req, out_path, **kwargs):
                captured_t2v.append(req)
                out_path.write_bytes(self.mp4_bytes)
                return VideoGenResult(
                    mp4_path=out_path, provider="dashscope_wan", model=req.model, task_id="tid_cap_t2v",
                    duration_sec=req.duration_sec, resolution=req.resolution, has_audio=False,
                    elapsed_sec=0.1, bytes_size=len(self.mp4_bytes), source_url="", is_hls=False, warnings=[],
                )

            mp4_bytes = self.mock.mp4_bytes

        with patch("app.server.create_video_backend", return_value=_CaptureAdapter()):
            bad_sess = requests.post(
                f"{self.base}/api/video/generate",
                json={"mode": "t2v", "model": "wan2.6-t2v", "durationSec": 2, "sessionId": "s_missing_xyz"},
                timeout=5,
            )
            self.assertEqual(bad_sess.status_code, 400)

            ok_t2v = requests.post(
                f"{self.base}/api/video/generate",
                json={"mode": "t2v", "model": "wan2.6-t2v", "durationSec": 2, "sessionId": s_target, "charIds": ["naifen"]},
                timeout=5,
            )
            self.assertEqual(ok_t2v.status_code, 202, ok_t2v.text)
            j_t2v = self._wait_job(ok_t2v.json()["id"])
            self.assertEqual(j_t2v["status"], "completed", j_t2v)
            self.assertEqual(j_t2v["sessionId"], s_target)
            self.assertEqual(j_t2v["items"][0]["charId"], "naifen")

            fb_t2v = requests.post(
                f"{self.base}/api/video/generate",
                json={"mode": "t2v", "model": "wan2.6-t2v", "durationSec": 2, "sessionId": s_target, "charIds": ["deleted_999"]},
                timeout=5,
            )
            self.assertEqual(fb_t2v.status_code, 202, fb_t2v.text)
            j_fb = self._wait_job(fb_t2v.json()["id"])
            self.assertEqual(j_fb["status"], "completed", j_fb)
            self.assertEqual(j_fb["items"][0]["charId"], self.server.presets.defaults["char_id"])

        # --- UP-20: cancel_jobs_for_works protects remote-billed & running soft-delete jobs ---
        def _mk_vjob(jid: str, status: str, remote_tid: str) -> threading.Event:
            ev = threading.Event()
            with self.server.video_jobs._lock:
                self.server.video_jobs._jobs[jid] = {
                    "id": jid, "status": status, "remoteTaskId": remote_tid,
                    "sessionId": None, "runId": None,
                    "sourceWorkId": "w_up20_src", "_referencedWorkIds": ["w_up20_src"], "items": [],
                }
                self.server.video_jobs._cancels[jid] = ev
            return ev

        ev_billed = _mk_vjob("v_billed", "running", "tid_paid")
        ev_run_unsub = _mk_vjob("v_run_unsub", "running", "")
        ev_queued = _mk_vjob("v_queued", "queued", "")
        self.server.video_jobs.cancel_jobs_for_works(["w_up20_src"], hard_delete=False)
        self.assertFalse(ev_billed.is_set())
        self.assertFalse(ev_run_unsub.is_set())
        self.assertTrue(ev_queued.is_set())
        self.server.video_jobs.cancel_jobs_for_works(["w_up20_src"], hard_delete=True)
        self.assertFalse(ev_billed.is_set())
        self.assertTrue(ev_run_unsub.is_set())
        with self.server.video_jobs._lock:
            for k in ("v_billed", "v_run_unsub", "v_queued"):
                self.server.video_jobs._jobs.pop(k, None)
                self.server.video_jobs._cancels.pop(k, None)

        # --- UP-42: useOriginalImage picks uncaptioned image & active URLs protected without deadlock ---
        orig_p = self.server.storage.outputs_dir / "up42_orig.png"
        cap_p = self.server.storage.captioned_dir / "up42_cap.png"
        Image.new("RGB", (64, 64), (100, 120, 140)).save(orig_p, "PNG")
        Image.new("RGB", (64, 64), (200, 80, 80)).save(cap_p, "PNG")
        _, u_rid, _, _ = self.server.storage.begin_run_in_session(s_target, {"charIds": ["naiwa"]})
        self.server.storage.append_item_to_run(
            s_target, u_rid, {
                "id": "w_up42", "charId": "naiwa", "label": "原图开关",
                "image": "data/outputs/up42_orig.png", "captionedImage": "data/captioned/up42_cap.png",
            }
        )
        gate_in_gen = threading.Event()
        release_gen = threading.Event()
        captured_i2v: list[Any] = []

        class _OrigCheckAdapter(_CaptureAdapter):
            def generate_video(self, req, out_path, **kwargs):
                captured_i2v.append(req)
                gate_in_gen.set()
                release_gen.wait(timeout=5.0)
                return super().generate_video(req, out_path, **kwargs)

        with patch("app.server.create_video_backend", return_value=_OrigCheckAdapter()):
            rv_orig = requests.post(
                f"{self.base}/api/video/generate",
                json={"mode": "i2v", "model": "wan2.6-i2v-flash", "sourceWorkId": "w_up42", "durationSec": 2, "useOriginalImage": True},
                timeout=5,
            )
            self.assertEqual(rv_orig.status_code, 202, rv_orig.text)
            self.assertTrue(gate_in_gen.wait(timeout=5.0))
            with self.server.storage._lock:
                refs_protected = self.server.storage._collect_referenced_data_urls_locked()
            self.assertIn("data/outputs/up42_orig.png", refs_protected)
            release_gen.set()
            j_orig = self._wait_job(rv_orig.json()["id"])
            self.assertEqual(j_orig["status"], "completed")
            self.assertEqual(captured_i2v[0].first_frame, orig_p.resolve())
            self.assertEqual(self.server.video_jobs._jobs[j_orig["id"]]["_referencedUrls"], ["data/outputs/up42_orig.png"])
            self.assertNotIn("data/outputs/up42_orig.png", self.server.video_jobs.get_active_referenced_urls())

            captured_i2v.clear()
            gate_in_gen.clear()
            release_gen.set()
            rv_cap = requests.post(
                f"{self.base}/api/video/generate",
                json={"mode": "i2v", "model": "wan2.6-i2v-flash", "sourceWorkId": "w_up42", "durationSec": 2, "useOriginalImage": False},
                timeout=5,
            )
            self.assertEqual(rv_cap.status_code, 202, rv_cap.text)
            j_cap2 = self._wait_job(rv_cap.json()["id"])
            self.assertEqual(j_cap2["status"], "completed")
            self.assertEqual(captured_i2v[0].first_frame, cap_p.resolve())

    def test_up31_url_query_key_recovery_and_adapter_and_up14_discard_lock(self) -> None:
        from app.video_backends import OpenAIVideoAdapter

        # 1. BaseCloudVideoAdapter._validate_base_and_key accepts ?key= and rejects ?sig= / ?token=
        adapter_ok = OpenAIVideoAdapter(
            {
                "video_api_base": "https://relay.example.com/v1?key=VK_QUERY_OK",
                "video_api_key": "",
                "video_model": "sora-2",
                "video_auth_mode": "auto",
            }
        )
        adapter_ok._validate_base_and_key()

        for bad_url in ("https://relay.example.com/v1?sig=ONLY_SIG", "https://relay.example.com/v1?token=ONLY_TOK"):
            adapter_bad = OpenAIVideoAdapter(
                {
                    "video_api_base": bad_url,
                    "video_api_key": "",
                    "video_model": "sora-2",
                    "video_auth_mode": "auto",
                }
            )
            with self.assertRaises(RuntimeError):
                adapter_bad._validate_base_and_key()

        # 2. _evaluate_recovery_eligibility passes cur_base to is_video_key_optional
        now = time.time()
        rec_base = "https://relay.example.com/v1?key=VK_REC_OK"
        rec = {
            "job_id": "vj_qkey",
            "task_id": "tk_qkey",
            "provider": "openai_video",
            "api_base": rec_base,
            "auth_mode": "auto",
            "model": "sora-2",
            "submitted_at": now - 10,
            "duration_sec": 5,
        }
        ok, reason, expired = self.server.video_jobs._evaluate_recovery_eligibility(
            rec,
            {"video_provider": "openai_video", "video_api_base": rec_base, "video_api_key": "", "video_auth_mode": "auto"},
            now,
        )
        self.assertTrue(ok, reason)
        self.assertFalse(expired)

        sig_base = "https://relay.example.com/v1?sig=ONLY_SIG"
        rec_sig = {**rec, "api_base": sig_base}
        ok_sig, reason_sig, _ = self.server.video_jobs._evaluate_recovery_eligibility(
            rec_sig,
            {"video_provider": "openai_video", "video_api_base": sig_base, "video_api_key": "", "video_auth_mode": "auto"},
            now,
        )
        self.assertFalse(ok_sig)
        self.assertIn("API Key", reason_sig)

        # 3. UP-14: discard_recovery_job holds _submit_lock so retry_recovery_job cannot interleave and resurrect it
        self.server.storage.save_cloud_video_job(
            {
                "job_id": "vj_lock_race",
                "task_id": "tk_lock_race",
                "provider": "openai_video",
                "api_base": rec_base,
                "auth_mode": "auto",
                "model": "sora-2",
                "submitted_at": now - 5,
                "duration_sec": 5,
                "mode": "t2v",
            }
        )
        discard_returned = threading.Event()
        discard_result: list[bool] = []
        orig_cancel = self.server.video_jobs.cancel_job
        in_cancel = threading.Event()
        release_cancel = threading.Event()

        def _slow_cancel(jid: str) -> bool:
            if jid == "vj_lock_race":
                in_cancel.set()
                release_cancel.wait(timeout=3.0)
            return orig_cancel(jid)

        retry_outcome: list[tuple[int, dict]] = []
        with patch.object(self.server.video_jobs, "cancel_job", side_effect=_slow_cancel):
            t_disc = threading.Thread(
                target=lambda: (discard_result.append(self.server.video_jobs.discard_recovery_job("vj_lock_race")), discard_returned.set()),
            )
            t_disc.start()
            self.assertTrue(in_cancel.wait(timeout=3.0))
            t_retry = threading.Thread(
                target=lambda: retry_outcome.append(self.server.video_jobs.retry_recovery_job("vj_lock_race")),
            )
            t_retry.start()
            # While discard holds _submit_lock inside cancel_job, retry must remain blocked
            time.sleep(0.15)
            self.assertTrue(t_retry.is_alive(), "retry_recovery_job ran concurrently with discard_recovery_job!")
            release_cancel.set()
            t_disc.join(timeout=3.0)
            t_retry.join(timeout=3.0)

        self.assertEqual(discard_result, [True])
        self.assertEqual(retry_outcome[0][0], 404)
        self.assertNotIn("vj_lock_race", self.server.video_jobs._jobs)

    def test_audit_fixes_video_recovery_local_mp4_over_24h_and_shutdown_races(self) -> None:
        from app.video_backends import VideoGenResult

        sid = self.server.storage.list_sessions()[0]["id"]
        _, rid, _, _ = self.server.storage.begin_run_in_session(sid, {"kind": "video", "charIds": ["naiwa"]})

        # 1. _recover_persisted_jobs on startup MUST NOT expire a valid local_mp4_path older than 24h!
        local_name = "vid_old_paid_keep.mp4"
        local_file = self.server.storage.outputs_dir / local_name
        local_file.write_bytes(self.mp4_bytes)
        old_jid = "vjob_old_paid_24h"
        self.server.storage.save_cloud_video_job({
            "job_id": old_jid,
            "task_id": "tid_old_paid_24h",
            "provider": "dashscope_wan",
            "model": "wan2.6-i2v-flash",
            "api_base": f"{self.mock.base}/api/v1",
            "mode": "t2v",
            "duration_sec": 2,
            "resolution": "720P",
            "session_id": sid,
            "run_id": rid,
            "char_ids": ["naiwa"],
            "label": "超24小时本地MP4恢复",
            "submitted_at": time.time() - 100_000,
            "local_mp4_path": local_name,
        })
        scheduled: list[str] = []
        with patch.object(
            self.server.video_jobs,
            "_run_recovered_job_guarded",
            side_effect=lambda jid, rec: scheduled.append(jid),
        ):
            self.server.video_jobs._recover_persisted_jobs()
            # Give pool thread a brief moment to invoke the patched worker
            deadline = time.monotonic() + 2.0
            while old_jid not in scheduled and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertIn(old_jid, scheduled)
        self.assertTrue(any(r["job_id"] == old_jid for r in self.server.storage.list_cloud_video_jobs()))
        self.assertIsNotNone(self.server.storage.get_run_index(sid, rid))

        # 2. _resume_persisted_job pauses cleanly if shutdown is already set (never recreates backend or deletes record)
        pause_jid = "vjob_resume_shut_pause"
        pause_rec = {
            "job_id": pause_jid,
            "task_id": "tid_resume_shut",
            "provider": "dashscope_wan",
            "model": "wan2.6-i2v-flash",
            "api_base": f"{self.mock.base}/api/v1",
            "submitted_at": time.time(),
            "duration_sec": 2,
        }
        self.server.storage.save_cloud_video_job(pause_rec)
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs[pause_jid] = {
                "id": pause_jid,
                "status": "queued",
                "sessionId": sid,
                "runId": rid,
                "remoteTaskId": "tid_resume_shut",
                "items": [],
                "warnings": [],
                "traceIds": {},
                "cancelRequested": False,
            }
            self.server.video_jobs._cancels[pause_jid] = threading.Event()
        self.server.video_jobs._shutdown.set()
        try:
            with patch("app.server.create_video_backend", side_effect=AssertionError("must not run during shutdown")):
                self.server.video_jobs._resume_persisted_job(pause_jid, pause_rec)
        finally:
            self.server.video_jobs._shutdown.clear()
        self.assertEqual(self.server.video_jobs._jobs[pause_jid]["status"], "interrupted")
        self.assertTrue(any(r["job_id"] == pause_jid for r in self.server.storage.list_cloud_video_jobs()))

        # 3. _finalize_downloaded_video tolerates remove_cloud_video_job OSError after append succeeds
        _, rid_fin, _, _ = self.server.storage.begin_run_in_session(sid, {"kind": "video", "charIds": ["naiwa"]})
        fin_mp4 = self.server.storage.outputs_dir / "vid_fin_rm_err.mp4"
        fin_mp4.write_bytes(self.mp4_bytes)
        fin_job = {
            "id": "vjob_fin_rm_err",
            "status": "running",
            "sessionId": sid,
            "runId": rid_fin,
            "sourceWorkId": None,
            "items": [],
            "warnings": [],
            "traceIds": {},
            "remoteTaskId": "tid_fin_rm_err",
        }
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs["vjob_fin_rm_err"] = fin_job
        with patch.object(self.server.storage, "remove_cloud_video_job", side_effect=OSError("disk busy")):
            self.server.video_jobs._finalize_downloaded_video(
                "vjob_fin_rm_err",
                fin_job,
                threading.Event(),
                VideoGenResult(
                    mp4_path=fin_mp4,
                    duration_sec=2,
                    resolution="720P",
                    has_audio=False,
                    provider="dashscope_wan",
                    model="wan2.6-i2v-flash",
                    task_id="tid_fin_rm_err",
                    elapsed_sec=0.1,
                    bytes_size=len(self.mp4_bytes),
                ),
                fin_mp4,
                fin_mp4.name,
                int(time.time()),
                "finrm1",
                {"charIds": ["naiwa"], "label": "收尾容错", "ffmpegPath": None, "autoGif": False, "mode": "t2v"},
                lambda c, t, m: None,
            )
        self.assertEqual(fin_job["status"], "completed")
        self.assertEqual(len(fin_job["items"]), 1)

        # 4. submit_video_generation rolls back queued job & empty run if _pool.submit raises RuntimeError
        requests.put(
            f"{self.base}/api/settings",
            json={
                "video_provider": "dashscope_wan",
                "video_api_base": f"{self.mock.base}/api/v1",
                "video_api_key": "sk-vshut-12345678",
                "video_model": "wan2.6-t2v",
            },
            timeout=5,
        ).raise_for_status()
        s_vshut = requests.post(f"{self.base}/api/sessions", json={"title": "视频停机回滚", "charIds": ["naiwa"]}, timeout=5).json()
        with patch.object(
            self.server.video_jobs._pool,
            "submit",
            side_effect=RuntimeError("cannot schedule new futures after shutdown"),
        ):
            r_vshut = requests.post(
                f"{self.base}/api/video/generate",
                json={"sessionId": s_vshut["id"], "mode": "t2v", "model": "wan2.6-t2v", "durationSec": 5},
                timeout=5,
            )
        self.assertEqual(r_vshut.status_code, 400)
        self.assertEqual(self.server.storage.get_session(s_vshut["id"])["runs"], [])

    def test_wave2_hls_shutdown_pause_ads_and_runtime_error_http_codes(self) -> None:
        from app.video_backends import VideoGenResult

        sid = self.server.storage.list_sessions()[0]["id"]
        _, rid, _, _ = self.server.storage.begin_run_in_session(sid, {"kind": "video", "charIds": ["naiwa"]})

        # 1. Shutdown pause during HLS pre-remux MUST NOT poison local_mp4_path with raw .m3u8 text
        hls_jid = "vjob_hls_shut_pause"
        hls_mp4 = self.server.storage.outputs_dir / "vid_hls_raw.mp4"
        hls_mp4.write_text("#EXTM3U\n#EXT-X-VERSION:3\nseg0.ts\n", encoding="utf-8")
        # _resolve_valid_local_mp4 must also reject #EXTM3U files and NTFS ADS colons
        self.assertIsNone(self.server.video_jobs._resolve_valid_local_mp4(hls_mp4.name))
        self.assertIsNone(self.server.video_jobs._resolve_valid_local_mp4("vid_ok.mp4:stream"))

        self.server.storage.save_cloud_video_job({
            "job_id": hls_jid,
            "task_id": "tid_hls_shut",
            "provider": "dashscope_wan",
            "model": "wan2.6-i2v-flash",
            "api_base": f"{self.mock.base}/api/v1",
            "submitted_at": time.time(),
            "duration_sec": 2,
            "session_id": sid,
            "run_id": rid,
        })
        hls_job = {
            "id": hls_jid,
            "status": "running",
            "sessionId": sid,
            "runId": rid,
            "sourceWorkId": None,
            "items": [],
            "warnings": [],
            "traceIds": {},
            "remoteTaskId": "tid_hls_shut",
            "cancelRequested": False,
        }
        with self.server.video_jobs._lock:
            self.server.video_jobs._jobs[hls_jid] = hls_job
            self.server.video_jobs._cancels[hls_jid] = threading.Event()

        self.server.video_jobs._shutdown.set()
        try:
            with patch("app.server.find_ffmpeg_executable", return_value=None):
                self.server.video_jobs._finalize_downloaded_video(
                    hls_jid,
                    hls_job,
                    self.server.video_jobs._cancels[hls_jid],
                    VideoGenResult(
                        mp4_path=hls_mp4,
                        duration_sec=2,
                        resolution="720P",
                        has_audio=False,
                        provider="dashscope_wan",
                        model="wan2.6-i2v-flash",
                        task_id="tid_hls_shut",
                        elapsed_sec=0.1,
                        bytes_size=hls_mp4.stat().st_size,
                        is_hls=True,
                        source_url="https://cdn.example/master.m3u8",
                    ),
                    hls_mp4,
                    hls_mp4.name,
                    int(time.time()),
                    "hlsshut",
                    {"charIds": ["naiwa"], "label": "HLS暂停", "ffmpegPath": None, "autoGif": False, "mode": "t2v"},
                    lambda c, t, m: None,
                )
        finally:
            self.server.video_jobs._shutdown.clear()

        self.assertEqual(hls_job["status"], "interrupted")
        self.assertFalse(hls_mp4.exists())
        saved_rec = next(r for r in self.server.storage.list_cloud_video_jobs() if r["job_id"] == hls_jid)
        self.assertNotIn("local_mp4_path", saved_rec)
        self.server.storage.remove_cloud_video_job(hls_jid)

        # 2. Missing video API key on /api/video/generate returns 400 with Chinese guidance (never 500)
        requests.put(
            f"{self.base}/api/settings",
            json={"clear_video_api_key": True, "video_api_base": "https://dashscope.aliyuncs.com/api/v1"},
            timeout=5,
        ).raise_for_status()
        r_nokey = requests.post(
            f"{self.base}/api/video/generate",
            json={"mode": "t2v", "durationSec": 5},
            timeout=5,
        )
        self.assertEqual(r_nokey.status_code, 400)
        self.assertIn("视频接口", r_nokey.json()["error"])

        # 3. Corrupt MP4 on /api/video/clip-gif & /api/works/<id>/caption returns 400 (never 500)
        corrupt_mp4 = self.server.storage.outputs_dir / "corrupt_w2.mp4"
        corrupt_mp4.write_bytes(b"not-a-valid-mp4")
        self.server.storage.append_item_to_run(
            sid,
            rid,
            {
                "id": "wv_corrupt_w2",
                "mediaType": "video",
                "charId": "naiwa",
                "label": "坏视频",
                "image": "assets/showcase/rainy_store_naiwa.png",
                "poster": "assets/showcase/rainy_store_naiwa.png",
                "video": "data/outputs/corrupt_w2.mp4",
                "gif": "",
                "captionedImage": "",
                "captionedVideo": "",
                "captionedGif": "",
                "starred": False,
                "captionStyle": "none",
                "captionText": "",
                "captionConfig": None,
            },
        )
        import contextlib
        import unittest.mock as _umock
        with contextlib.ExitStack() as stack:
            if self.ffmpeg_exe is None:
                stack.enter_context(_umock.patch("app.server.find_ffmpeg_executable", return_value=Path("ffmpeg")))
                stack.enter_context(_umock.patch("app.video_transcoder.find_ffmpeg_executable", return_value=Path("ffmpeg")))
                stack.enter_context(
                    _umock.patch(
                        "app.video_transcoder.probe_video_info",
                        side_effect=RuntimeError("无法读取视频画面尺寸：corrupt_w2.mp4"),
                    )
                )
            r_clip_bad = requests.post(
                f"{self.base}/api/video/clip-gif",
                json={"workId": "wv_corrupt_w2", "startSec": 0, "endSec": 1},
                timeout=10,
            )
            self.assertEqual(r_clip_bad.status_code, 400)
            self.assertIn("无法读取视频", r_clip_bad.json()["error"])

            r_cap_bad = requests.post(
                f"{self.base}/api/works/wv_corrupt_w2/caption",
                json={"captionStyle": "blackbar", "captionText": "测试"},
                timeout=10,
            )
            self.assertEqual(r_cap_bad.status_code, 400)
            self.assertIn("无法读取视频", r_cap_bad.json()["error"])

    def test_wave2_b19_video_caption_gif_cas_and_b29_clip_gif_captioned_dir(self) -> None:
        # 1. B-29: _post_video_clip_gif writes captioned clip GIF into `data/captioned/clip_*.gif` (not outputs/)
        #    and guards dst_gif.stat() against TOCTOU FileNotFoundError!
        sess = self.server.storage.create_session({"title": "Wave2视频回归", "charIds": ["naiwa"]})
        sid = sess["id"]
        _, rid, _, _ = self.server.storage.begin_run_in_session(sid, {"kind": "video", "charIds": ["naiwa"]})
        vid_p = self.server.storage.outputs_dir / "w2_b29_src.mp4"
        vid_p.write_bytes(self.mp4_bytes)
        cap_vid_p = self.server.storage.captioned_dir / "w2_b29_cap.mp4"
        cap_vid_p.write_bytes(self.mp4_bytes)
        self.server.storage.append_item_to_run(
            sid,
            rid,
            {
                "id": "wv_w2_b29",
                "mediaType": "video",
                "charId": "naiwa",
                "label": "带字裁切",
                "image": "assets/showcase/rainy_store_naiwa.png",
                "poster": "assets/showcase/rainy_store_naiwa.png",
                "video": "data/outputs/w2_b29_src.mp4",
                "gif": "",
                "captionedImage": "",
                "captionedVideo": "data/captioned/w2_b29_cap.mp4",
                "captionedGif": "",
                "starred": False,
                "captionStyle": "redbar",
                "captionText": "已配字",
                "captionConfig": None,
            },
        )

        def _fake_clip(src_mp4: Path, dst_gif: Path, **kwargs: Any) -> Path:
            dst_gif.parent.mkdir(parents=True, exist_ok=True)
            dst_gif.write_bytes(b"GIF89aFAKE")
            return dst_gif

        with (
            patch("app.server.find_ffmpeg_executable", return_value=Path("ffmpeg.exe")),
            patch("app.server.clip_mp4_to_gif", side_effect=_fake_clip),
        ):
            r_clip = requests.post(
                f"{self.base}/api/video/clip-gif",
                json={"workId": "wv_w2_b29", "startSec": 0.0, "endSec": 1.0},
                timeout=10,
            )
        self.assertEqual(r_clip.status_code, 200, r_clip.text)
        clip_data = r_clip.json()
        self.assertTrue(clip_data["gif"].startswith("data/captioned/clip_"), clip_data)
        self.assertEqual(clip_data["bytesSize"], len(b"GIF89aFAKE"))

        # 2. B-19: apply_work_caption AND batch_apply_work_caption CAS detect concurrent gif / gifClipWindow change!
        self.server.storage.append_item_to_run(
            sid,
            rid,
            {
                "id": "wv_w2_b19",
                "mediaType": "video",
                "charId": "naiwa",
                "label": "并发CAS",
                "image": "assets/showcase/rainy_store_naiwa.png",
                "poster": "assets/showcase/rainy_store_naiwa.png",
                "video": "data/outputs/w2_b29_src.mp4",
                "gif": "data/outputs/old_gif.gif",
                "gifClipWindow": {"startSec": 0.0, "endSec": 1.0, "fps": 12, "width": 480},
                "captionedImage": "",
                "captionedVideo": "",
                "captionedGif": "",
                "starred": False,
                "captionStyle": "none",
                "captionText": "",
                "captionConfig": None,
            },
        )
        (self.server.storage.outputs_dir / "old_gif.gif").write_bytes(b"GIF89aOLD")
        (self.server.storage.outputs_dir / "new_gif.gif").write_bytes(b"GIF89aNEW")

        def _fake_render_vid_cap(work_id: str, *args: Any, **kwargs: Any):
            # Simulate concurrent clip-gif updating gifClipWindow mid-render!
            self.server.storage.update_work_media_fields(
                work_id,
                {
                    "gif": "data/outputs/new_gif.gif",
                    "gifClipWindow": {"startSec": 0.5, "endSec": 1.5, "fps": 12, "width": 480},
                },
            )
            p_mp4 = self.server.storage.captioned_dir / f"cap_{work_id}_cas.mp4"
            p_gif = self.server.storage.captioned_dir / f"cap_{work_id}_cas.gif"
            p_pos = self.server.storage.captioned_dir / f"cap_{work_id}_cas.png"
            p_mp4.write_bytes(self.mp4_bytes)
            p_gif.write_bytes(b"GIF89aCAP")
            Image.new("RGB", (32, 32), (10, 20, 30)).save(p_pos, "PNG")
            return p_mp4, p_gif, p_pos

        with patch.object(self.server.storage, "_render_video_caption_files", side_effect=_fake_render_vid_cap):
            r_cas = requests.post(
                f"{self.base}/api/works/wv_w2_b19/caption",
                json={"captionStyle": "redbar", "captionText": "竞态测试"},
                timeout=10,
            )
        self.assertEqual(r_cas.status_code, 409, r_cas.text)
        # Orphan rendered files were cleaned up on CAS conflict!
        self.assertFalse((self.server.storage.captioned_dir / "cap_wv_w2_b19_cas.mp4").exists())
        self.assertFalse((self.server.storage.captioned_dir / "cap_wv_w2_b19_cas.gif").exists())

        # Batch caption CAS also skips item when gifClipWindow changed concurrently!
        def _fake_render_vid_cap_batch(work_id: str, *args: Any, **kwargs: Any):
            self.server.storage.update_work_media_fields(
                work_id,
                {"gifClipWindow": {"startSec": 1.0, "endSec": 2.0, "fps": 12, "width": 480}},
            )
            p_mp4 = self.server.storage.captioned_dir / f"cap_{work_id}_bcas.mp4"
            p_gif = self.server.storage.captioned_dir / f"cap_{work_id}_bcas.gif"
            p_pos = self.server.storage.captioned_dir / f"cap_{work_id}_bcas.png"
            p_mp4.write_bytes(self.mp4_bytes)
            p_gif.write_bytes(b"GIF89aBCAP")
            Image.new("RGB", (32, 32), (10, 20, 30)).save(p_pos, "PNG")
            return p_mp4, p_gif, p_pos

        with patch.object(self.server.storage, "_render_video_caption_files", side_effect=_fake_render_vid_cap_batch):
            r_bcas = requests.post(
                f"{self.base}/api/works/batch-caption",
                json={"workIds": ["wv_w2_b19"], "captionStyle": "redbar", "captionText": "批量竞态"},
                timeout=10,
            )
        self.assertEqual(r_bcas.status_code, 200, r_bcas.text)
        self.assertEqual(r_bcas.json()["updated"], 0)
        self.assertIn("wv_w2_b19", r_bcas.json()["skippedIds"])
        self.assertFalse((self.server.storage.captioned_dir / "cap_wv_w2_b19_bcas.mp4").exists())


if __name__ == "__main__":
    unittest.main()

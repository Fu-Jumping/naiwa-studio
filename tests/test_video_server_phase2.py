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

            # 5. Deleting video work cleans up MP4/poster/GIF files
            vid_file = self.server.storage.resolve_media_url(item_short["video"])
            gif_file = self.server.storage.resolve_media_url(item_short["gif"])
            poster_file = self.server.storage.resolve_media_url(item_short["poster"])
            del_resp = requests.delete(f"{self.base}/api/works/{item_short['id']}", timeout=5)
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


if __name__ == "__main__":
    unittest.main()

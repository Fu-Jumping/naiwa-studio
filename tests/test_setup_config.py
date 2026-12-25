from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import requests

from app import setup_manager
from app.server import create_server

REPO_ROOT = Path(__file__).resolve().parent.parent


class _MockCloudAPIHandler(BaseHTTPRequestHandler):
    expected_key = "sk-valid-cloud-secret-9988"
    mode = "ok"  # ok | ok_no_model | unauth | not_found | redirect

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.mode == "redirect":
            self.send_response(HTTPStatus.TEMPORARY_REDIRECT)
            self.send_header("Location", "http://127.0.0.1:8188/system_stats")
            self.end_headers()
            return
        if self.mode == "not_found":
            raw = b'{"error":"not found"}'
            self.send_response(HTTPStatus.NOT_FOUND)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        auth = self.headers.get("Authorization") or ""
        if self.mode == "unauth" or auth != f"Bearer {self.expected_key}":
            raw = b'{"error":"invalid api key"}'
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        models = [{"id": "gpt-image-1"}, {"id": "dall-e-3"}] if self.mode == "ok" else [{"id": "other-model"}]
        raw = json.dumps({"data": models}).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestSetupConfiguration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "studio_data"
        self.server = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=self.data_dir)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        self.cloud_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockCloudAPIHandler)
        self.cloud_port = self.cloud_srv.server_address[1]
        self.cloud_base = f"http://127.0.0.1:{self.cloud_port}/v1"
        self.cloud_thread = threading.Thread(target=self.cloud_srv.serve_forever, daemon=True)
        self.cloud_thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.cloud_srv.shutdown()
        self.cloud_srv.server_close()
        self._tmp.cleanup()

    def test_qil_path_normalization_and_precise_error_messages(self) -> None:
        fake_qil = Path(self._tmp.name) / "qil.exe"
        fake_qil.write_bytes(b"MZ")
        if os.name != "nt":
            fake_qil.chmod(0o755)
        fake_other = Path(self._tmp.name) / "notepad.exe"
        fake_other.write_bytes(b"MZ")

        # Windows "Copy as path" surrounding double/single quotes stripped seamlessly!
        quoted = f'  "{fake_qil}"  '
        self.assertEqual(setup_manager.normalize_qil_path_input(quoted), str(fake_qil))
        self.assertIsNone(setup_manager.describe_qil_path_error(quoted))
        self.assertTrue(setup_manager.is_safe_qil_path(quoted))

        # Specific plain-Chinese rejection reasons
        self.assertIn("网络共享", setup_manager.describe_qil_path_error(r"\\evil-host\share\qil.exe") or "")
        self.assertIn("绝对路径", setup_manager.describe_qil_path_error(r"relative\qil.exe") or "")
        self.assertIn("找不到", setup_manager.describe_qil_path_error(str(Path(self._tmp.name) / "missing_qil.exe")) or "")
        self.assertIn("文件夹", setup_manager.describe_qil_path_error(self._tmp.name) or "")
        self.assertIn("qil.exe", setup_manager.describe_qil_path_error(str(fake_other)) or "")

    def test_qil_doctor_parser_distinguishes_ready_vs_missing_weights(self) -> None:
        ready_out = (
            "GPU        RTX 4060 Laptop GPU · 8.0 GB VRAM · driver 616.92 (ok)\n"
            "profile    compact (8 GB+ (w4a8 encoder))\n"
            "models     E:\\qwen-image-local\\models\n"
            "  [x] uv 0.12.18\n"
            "  [x] ComfyUI engine\n"
            "  [x] qwen_image_2.1_int8_convrot.safetensors (6.76 GB)\n"
            "Ready. Try: qil generate ...\n"
        )
        p_ok = setup_manager._parse_qil_doctor_output(ready_out, 0)
        self.assertTrue(p_ok["ready"])
        self.assertEqual(p_ok["installed_count"], 3)
        self.assertEqual(p_ok["total_count"], 3)
        self.assertEqual(p_ok["missing_items"], [])
        self.assertEqual(p_ok["models_dir"], r"E:\qwen-image-local\models")

        partial_out = (
            "GPU        RTX 4060 Laptop GPU · 8.0 GB VRAM · driver 560.94 (too old)\n"
            "profile    compact (8 GB+)\n"
            "  [x] uv 0.12.18\n"
            "  [ ] ComfyUI engine\n"
            "  [ ] qwen_image_2.1_int8_convrot.safetensors\n"
            "! NVIDIA driver 560.94 is too old: CUDA 13 needs 580 or newer.\n"
            "! Not enough disk space: need about 19.2 GB, 10.0 GB free.\n"
            "Not installed yet: run `qil setup` (about 17.2 GB to download).\n"
        )
        p_miss = setup_manager._parse_qil_doctor_output(partial_out, 0)
        self.assertFalse(p_miss["ready"])
        self.assertFalse(p_miss["driver_ok"])
        self.assertEqual(p_miss["installed_count"], 1)
        self.assertEqual(p_miss["total_count"], 3)
        self.assertEqual(len(p_miss["missing_items"]), 2)
        self.assertEqual(p_miss["download_text"], "17.2 GB")
        self.assertEqual(len(p_miss["problems"]), 2)
        self.assertTrue(any("驱动" in pr for pr in p_miss["problems"]))
        self.assertTrue(any("磁盘" in pr for pr in p_miss["problems"]))

    def test_fresh_gpu_pc_without_qil_never_strands_user_on_broken_local_channel(self) -> None:
        fake_gpu = {"detected": True, "name": "NVIDIA GeForce RTX 4060", "vram_gb": 8.0, "free_vram_gb": 6.5}
        with (
            mock.patch.object(setup_manager, "_detect_gpu", return_value=fake_gpu),
            mock.patch.object(setup_manager, "find_qil_executable", return_value=None),
        ):
            env = setup_manager.inspect_environment(REPO_ROOT, settings={}, data_dir=self.data_dir)
            self.assertTrue(env["can_run_local"])
            self.assertFalse(env["qil_found"])
            self.assertFalse(env["local_ready"])
            # MUST recommend immediately usable "demo", NOT broken "local_qwen"!
            self.assertEqual(env["recommended_channel"], "demo")

        # Same GPU when qil.exe exists BUT weights are missing -> qil_found=True, local_ready=False, recommended="demo"
        fake_qil = Path(self._tmp.name) / "qil.exe"
        fake_qil.write_bytes(b"MZ")
        if os.name != "nt":
            fake_qil.chmod(0o755)
        partial_doc = {
            "checked": True, "ready": False, "profile": "compact", "models_dir": "",
            "runtime_dir": "", "installed_count": 2, "total_count": 7,
            "missing_items": ["ComfyUI engine", "weights"], "checklist": [],
        }
        with (
            mock.patch.object(setup_manager, "_detect_gpu", return_value=fake_gpu),
            mock.patch.object(setup_manager, "find_qil_executable", return_value=fake_qil),
            mock.patch.object(setup_manager, "inspect_qil_doctor", return_value=partial_doc),
        ):
            env2 = setup_manager.inspect_environment(REPO_ROOT, settings={}, data_dir=self.data_dir)
            self.assertTrue(env2["qil_found"])
            self.assertFalse(env2["models_ready"])
            self.assertFalse(env2["local_ready"])
            self.assertEqual(env2["recommended_channel"], "demo")

    def test_cloud_connectivity_endpoint_all_outcomes_and_security(self) -> None:
        # 1. Valid unsaved key + model found -> 200 ok=True
        _MockCloudAPIHandler.mode = "ok"
        r_ok = requests.post(
            f"{self.base}/api/setup/test-cloud",
            json={
                "cloud_api_base": self.cloud_base,
                "cloud_model": "gpt-image-1",
                "cloud_api_key": _MockCloudAPIHandler.expected_key,
            },
            timeout=5,
        )
        self.assertEqual(r_ok.status_code, 200)
        d_ok = r_ok.json()
        self.assertTrue(d_ok["ok"])
        self.assertTrue(d_ok["model_found"])
        self.assertNotIn(_MockCloudAPIHandler.expected_key, r_ok.text)

        # 2. Invalid key -> 401 clear diagnosis, key never echoed
        r_bad = requests.post(
            f"{self.base}/api/setup/test-cloud",
            json={
                "cloud_api_base": self.cloud_base,
                "cloud_model": "gpt-image-1",
                "cloud_api_key": "sk-wrong-secret-00001111",
            },
            timeout=5,
        )
        self.assertEqual(r_bad.status_code, 200)
        self.assertFalse(r_bad.json()["ok"])
        self.assertEqual(r_bad.json()["status_code"], 401)
        self.assertNotIn("sk-wrong-secret-00001111", r_bad.text)

        # 3. 404 missing /v1 helpful hint
        _MockCloudAPIHandler.mode = "not_found"
        r_404 = requests.post(
            f"{self.base}/api/setup/test-cloud",
            json={"cloud_api_base": self.cloud_base, "cloud_api_key": _MockCloudAPIHandler.expected_key},
            timeout=5,
        )
        self.assertEqual(r_404.status_code, 200)
        self.assertFalse(r_404.json()["ok"])
        self.assertIn("/v1", r_404.json()["message"])

        # 4. 307 redirect strictly blocked (SSRF protection)
        _MockCloudAPIHandler.mode = "redirect"
        r_307 = requests.post(
            f"{self.base}/api/setup/test-cloud",
            json={"cloud_api_base": self.cloud_base, "cloud_api_key": _MockCloudAPIHandler.expected_key},
            timeout=5,
        )
        self.assertEqual(r_307.status_code, 200)
        self.assertFalse(r_307.json()["ok"])
        self.assertIn("重定向", r_307.json()["message"])

        # 5. CGNAT / non-public SSRF target rejected with HTTP 400
        r_ssrf = requests.post(
            f"{self.base}/api/setup/test-cloud",
            json={"cloud_api_base": "https://100.64.0.1/v1", "cloud_api_key": "sk-test-12345678"},
            timeout=5,
        )
        self.assertEqual(r_ssrf.status_code, 400)

        # 6. Save valid cloud config, then test reusing stored key with blank input AND block changed Base URL!
        _MockCloudAPIHandler.mode = "ok"
        put = requests.put(
            f"{self.base}/api/settings",
            json={
                "cloud_api_base": self.cloud_base,
                "cloud_model": "gpt-image-1",
                "cloud_api_key": _MockCloudAPIHandler.expected_key,
            },
            timeout=5,
        )
        self.assertEqual(put.status_code, 200)

        # Blank key with SAME base URL -> reuses stored key and succeeds!
        r_reuse = requests.post(
            f"{self.base}/api/setup/test-cloud",
            json={"cloud_api_base": self.cloud_base, "cloud_model": "gpt-image-1", "cloud_api_key": ""},
            timeout=5,
        )
        self.assertEqual(r_reuse.status_code, 200)
        self.assertTrue(r_reuse.json()["ok"])

        # Blank key with DIFFERENT base URL -> MUST reject (never exfiltrate stored key to another host!)
        r_exfil = requests.post(
            f"{self.base}/api/setup/test-cloud",
            json={"cloud_api_base": "https://attacker.example/v1", "cloud_api_key": ""},
            timeout=5,
        )
        self.assertEqual(r_exfil.status_code, 400)

    def test_setup_engine_and_install_status_endpoints(self) -> None:
        # Install status starts idle
        st = requests.get(f"{self.base}/api/setup/install-status", timeout=5)
        self.assertEqual(st.status_code, 200)
        self.assertEqual(st.json()["status"], "idle")

        # Quoted valid qil.exe accepted cleanly by both PUT /api/settings and POST /api/setup/test-engine
        fake_qil = Path(self._tmp.name) / "qil.exe"
        fake_qil.write_bytes(b"MZ")
        if os.name != "nt":
            fake_qil.chmod(0o755)
        res_put = requests.put(
            f"{self.base}/api/settings",
            json={"local_qil_path": f'"{fake_qil}"'},
            timeout=5,
        )
        self.assertEqual(res_put.status_code, 200)
        self.assertEqual(res_put.json()["saved_local_qil_path"], str(fake_qil))

        res_test = requests.post(
            f"{self.base}/api/setup/test-engine",
            json={"local_qil_path": f'"{fake_qil}"'},
            timeout=5,
        )
        self.assertEqual(res_test.status_code, 200)
        self.assertTrue(res_test.json()["qil_found"])

        # Real qil.exe on host (if configured in .env) passes real `qil doctor` check cleanly
        if (REPO_ROOT / ".env").is_file():
            import start as launcher

            with mock.patch.dict(os.environ, {}, clear=False):
                launcher.load_dotenv(REPO_ROOT / ".env")
                real_qil = os.environ.get("NAIWA_QIL_PATH", "").strip()
                if real_qil and Path(real_qil).is_file():
                    real_res = requests.post(
                        f"{self.base}/api/setup/test-engine",
                        json={"local_qil_path": real_qil},
                        timeout=10,
                    )
                    self.assertEqual(real_res.status_code, 200)
                    rd = real_res.json()
                    self.assertTrue(rd["qil_found"])
                    self.assertIsNotNone(rd["qil_doctor"])
                    self.assertTrue(rd["qil_doctor"]["checked"])

    def test_m11_l18_l19_drive_probe_symlink_utf8_stream_and_doctor_fallback(self) -> None:
        import subprocess
        import sys
        import time

        # --- M11: _win_drive_type checked BEFORE Path.exists() for remote drives ---
        probed_exists: list[str] = []
        orig_exists = Path.exists

        def _track_exists(p_self: Path) -> bool:
            probed_exists.append(str(p_self))
            if str(p_self) == "Z:\\":
                raise AssertionError("Path.exists() called on DRIVE_REMOTE drive before _win_drive_type check!")
            return False

        def _fake_drive_type(root: str) -> int:
            return setup_manager.DRIVE_REMOTE if root == "Z:\\" else setup_manager.DRIVE_FIXED

        with (
            mock.patch.object(setup_manager.platform, "system", return_value="Windows"),
            mock.patch.object(setup_manager, "_win_drive_type", side_effect=_fake_drive_type),
            mock.patch.object(setup_manager, "is_safe_qil_path", return_value=False),
            mock.patch.object(setup_manager.shutil, "which", return_value=None),
            mock.patch.object(setup_manager.shutil, "disk_usage", side_effect=OSError("no disk")),
            mock.patch.object(Path, "exists", _track_exists),
        ):
            setup_manager.find_qil_executable(None, app_dir=Path(self._tmp.name))
            setup_manager._detect_disk_recommendation(REPO_ROOT)
        self.assertNotIn("Z:\\", probed_exists)
        _ = orig_exists  # keep reference clarity

        # --- M11: _is_safe_models_dir blocks UNC, DRIVE_REMOTE, and symlink ancestors ---
        self.assertFalse(setup_manager._is_safe_models_dir(r"\\evil-server\share\models"))
        real_sub = Path(self._tmp.name) / "real_models"
        real_sub.mkdir()
        link_sub = Path(self._tmp.name) / "link_models"
        with mock.patch.object(setup_manager, "_win_drive_type", return_value=setup_manager.DRIVE_REMOTE):
            if real_sub.drive:
                self.assertFalse(setup_manager._is_safe_models_dir(str(real_sub)))
        # Symlink ancestor blocked (use real symlink if OS permits, else mock Path.is_symlink)
        try:
            link_sub.symlink_to(real_sub, target_is_directory=True)
            self.assertFalse(setup_manager._is_safe_models_dir(str(link_sub / "sub")))
        except OSError:
            with mock.patch.object(Path, "is_symlink", return_value=True):
                self.assertFalse(setup_manager._is_safe_models_dir(str(real_sub / "sub")))

        # --- L19: inspect_qil_doctor fallback schema includes driver_ok, download_text, problems ---
        for exc in (OSError("spawn failed"), subprocess.TimeoutExpired(cmd="qil", timeout=5)):
            with mock.patch.object(setup_manager.subprocess, "run", side_effect=exc):
                fb = setup_manager.inspect_qil_doctor(Path(self._tmp.name) / "qil.exe")
            self.assertFalse(fb["checked"])
            self.assertFalse(fb["ready"])
            self.assertTrue(fb["driver_ok"])
            self.assertEqual(fb["download_text"], "")
            self.assertEqual(fb["problems"], [])

        # --- L18: LocalSetupRunner decodes split multi-byte UTF-8 CJK characters without U+FFFD ---
        split_script = Path(self._tmp.name) / "split_utf8_qil.py"
        split_script.write_text(
            "import os, sys, time\n"
            "payload = '✓ model:中文权重测试\\n'.encode('utf-8')\n"
            "# Cut right inside the 3-byte UTF-8 sequence of '中'\n"
            "cut = payload.index('中'.encode('utf-8')) + 1\n"
            "fd = sys.stdout.fileno()\n"
            "os.write(fd, payload[:cut])\n"
            "time.sleep(0.06)\n"
            "os.write(fd, payload[cut:])\n",
            encoding="utf-8",
        )
        orig_popen = subprocess.Popen

        def _redirect_popen(cmd, **kwargs):
            return orig_popen([sys.executable, str(split_script)], **kwargs)

        runner = setup_manager.LocalSetupRunner()
        models_dst = Path(self._tmp.name) / "models_l18"
        with mock.patch.object(setup_manager.subprocess, "Popen", side_effect=_redirect_popen):
            runner.start(Path(self._tmp.name) / "qil.exe", models_dir=str(models_dst))
            deadline = time.time() + 5.0
            while time.time() < deadline:
                st = runner.get_status()
                if st["status"] in ("completed", "failed", "cancelled"):
                    break
                time.sleep(0.05)
        final_st = runner.get_status()
        self.assertEqual(final_st["status"], "completed")
        self.assertIn("中文权重测试", final_st["lastLine"])
        self.assertNotIn("\ufffd", final_st["lastLine"])


if __name__ == "__main__":
    unittest.main()

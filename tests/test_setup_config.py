from __future__ import annotations

import json
import os
import tempfile
import threading
import time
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
        self.server.shutdown_workers(timeout=2.0)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)
        self.cloud_srv.shutdown()
        self.cloud_srv.server_close()
        self.cloud_thread.join(timeout=2.0)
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

    def test_fresh_gpu_pc_without_qil_routes_cleanly_in_dual_channel_mode(self) -> None:
        fake_gpu = {"detected": True, "name": "NVIDIA GeForce RTX 4060", "vram_gb": 8.0, "free_vram_gb": 6.5}
        with (
            mock.patch.object(setup_manager, "_detect_gpu", return_value=fake_gpu),
            mock.patch.object(setup_manager, "find_qil_executable", return_value=None),
        ):
            env = setup_manager.inspect_environment(REPO_ROOT, settings={}, data_dir=self.data_dir)
            self.assertTrue(env["can_run_local"])
            self.assertFalse(env["qil_found"])
            self.assertFalse(env["local_ready"])
            self.assertEqual(env["recommended_channel"], "local_qwen")

        # Same GPU when qil.exe exists BUT weights are missing -> qil_found=True, local_ready=False, recommended="local_qwen"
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
            self.assertEqual(env2["recommended_channel"], "local_qwen")

        # Health endpoint exposes synced v0.1.3 version; demo channel rejected; legacy settings.json sanitized
        health = requests.get(f"{self.base}/api/health", timeout=5).json()
        self.assertEqual(health["version"], "0.1.3")
        self.assertEqual(
            requests.put(f"{self.base}/api/settings", json={"channel": "demo"}, timeout=5).status_code,
            400,
        )
        self.assertEqual(
            requests.post(f"{self.base}/api/generate", json={"charIds": ["naiwa"], "channel": "demo"}, timeout=5).status_code,
            400,
        )
        from app.presets_loader import load_presets
        from app.storage import StudioStorage

        with tempfile.TemporaryDirectory() as tmp_legacy:
            ld = Path(tmp_legacy) / "sd"
            ld.mkdir(parents=True, exist_ok=True)
            (ld / "settings.json").write_text(json.dumps({"channel": "demo"}), encoding="utf-8")
            st_legacy = StudioStorage(REPO_ROOT, load_presets(REPO_ROOT), data_dir=ld)
            self.assertEqual(st_legacy.get_internal_settings()["channel"], "local_qwen")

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

    def test_sdcpp_paths_multi_gpu_routing_and_models_discovery(self) -> None:
        tmp_path = Path(self._tmp.name)
        fake_sd = tmp_path / "sd-cli.exe"
        fake_sd.write_bytes(b"MZ")
        if os.name != "nt":
            fake_sd.chmod(0o755)
        fake_other = tmp_path / "other.exe"
        fake_other.write_bytes(b"MZ")

        self.assertEqual(setup_manager.normalize_sdcpp_path_input(f' "{fake_sd}" '), str(fake_sd))
        self.assertIsNone(setup_manager.describe_sdcpp_path_error(f'"{fake_sd}"'))
        self.assertIn("sd-cli.exe", setup_manager.describe_sdcpp_path_error(str(fake_other)) or "")
        self.assertIn("网络共享", setup_manager.describe_sdcpp_path_error(r"\\evil\share\sd-cli.exe") or "")
        self.assertIsNotNone(setup_manager.describe_models_dir_error(r"\\evil\share\models"))
        self.assertIsNone(setup_manager.describe_models_dir_error(str(tmp_path / "models")))

        # Mixed directories: Turbo DiT in dir_a, VLM & VAE in dir_b (reusing qil models dir!)
        dir_a = tmp_path / "models_a"
        dir_b = tmp_path / "models_b"
        (dir_a / "diffusion_models").mkdir(parents=True)
        (dir_b / "text_encoders").mkdir(parents=True)
        (dir_b / "vae").mkdir(parents=True)
        (dir_a / "diffusion_models" / "qwen_image_2.1_turbo_int8_convrot.safetensors").write_bytes(b"dit")
        (dir_b / "text_encoders" / "qwen3vl_8b_w4a8.safetensors").write_bytes(b"llm")
        (dir_b / "vae" / "qwen_image_2.1_vae_bf16.safetensors").write_bytes(b"vae")
        # .part file must NOT count as ready
        (dir_a / "diffusion_models" / "qwen_image_2.1_int8_convrot.safetensors.part").write_bytes(b"partial")

        found = setup_manager.inspect_sdcpp_models([dir_a, dir_b])
        self.assertTrue(found["ready"])
        self.assertTrue(found["has_turbo"])
        self.assertFalse(found["has_base"])
        self.assertEqual(found["installed_count"], 3)
        self.assertEqual(found["missing_items"], [])

        # Missing VLM + VAE reported with download estimate
        miss = setup_manager.inspect_sdcpp_models([dir_a])
        self.assertFalse(miss["ready"])
        self.assertEqual(miss["installed_count"], 1)
        self.assertEqual(len(miss["missing_items"]), 2)
        self.assertTrue(miss["download_text"].endswith("GB"))

        # Multi-GPU routing & VRAM budget table
        self.assertEqual(setup_manager.compute_recommended_sdcpp_vram_gb({"detected": True, "vendor": "nvidia", "vram_gb": 8.0, "free_vram_gb": 4.2}, "auto"), 3.9)
        self.assertEqual(setup_manager.compute_recommended_sdcpp_vram_gb({"detected": True, "vendor": "nvidia", "vram_gb": 6.0, "free_vram_gb": 5.5}, "auto"), 4.5)
        self.assertEqual(setup_manager.compute_recommended_sdcpp_vram_gb({"detected": True, "vendor": "nvidia", "vram_gb": 4.0, "free_vram_gb": 3.8}, "auto"), 3.5)
        self.assertEqual(setup_manager.compute_recommended_sdcpp_vram_gb({"detected": True, "vendor": "amd", "vram_gb": 4.0, "free_vram_gb": 0.0}, "auto"), 4.0)
        self.assertEqual(setup_manager.compute_recommended_sdcpp_vram_gb({"detected": True, "vendor": "intel", "vram_gb": 4.0, "free_vram_gb": 0.0}, "auto"), 4.0)
        self.assertEqual(setup_manager.compute_recommended_sdcpp_vram_gb({"detected": True, "vendor": "nvidia", "vram_gb": 4.0}, "5"), 5.0)

        # Auto-engine resolution matrix
        self.assertEqual(setup_manager.resolve_effective_local_engine("auto", True, True, True, True, True, True), ("qil", "qil"))
        self.assertEqual(setup_manager.resolve_effective_local_engine("auto", False, False, False, True, True, True), ("sdcpp", "sdcpp"))
        self.assertEqual(setup_manager.resolve_effective_local_engine("auto", False, False, False, True, False, False), ("sdcpp", "sdcpp"))
        self.assertEqual(setup_manager.resolve_effective_local_engine("auto", False, False, False, False, False, False), ("none", "none"))
        self.assertEqual(setup_manager.resolve_effective_local_engine("sdcpp", True, True, True, True, False, False), ("sdcpp", "sdcpp"))
        self.assertEqual(setup_manager.resolve_effective_local_engine("qil", False, False, False, True, True, True), ("qil", "qil"))

        # Low-VRAM NVIDIA & AMD GPUs recommend local_qwen (sdcpp); pure CPU recommends cloud_ref
        no_nv = {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0, "driver_version": None, "vendor": None}
        amd_gpu = [{"detected": True, "vendor": "amd", "name": "AMD Radeon RX 6600", "vram_gb": 4.0, "free_vram_gb": 0.0, "driver_version": "31.0", "vram_capped_4gb": True, "vulkan_capable": True}]
        with (
            mock.patch.object(setup_manager, "_detect_gpu", return_value=no_nv),
            mock.patch.object(setup_manager, "_detect_non_nvidia_gpus", return_value=amd_gpu),
            mock.patch.object(setup_manager, "find_qil_executable", return_value=None),
            mock.patch.object(setup_manager, "find_sdcpp_executable", return_value=None),
            mock.patch.object(setup_manager, "collect_sdcpp_model_search_dirs", return_value=[]),
        ):
            env_amd = setup_manager.inspect_environment(REPO_ROOT, settings={}, data_dir=self.data_dir)
            self.assertTrue(env_amd["can_run_local"])
            self.assertTrue(env_amd["sdcpp_eligible"])
            self.assertEqual(env_amd["effective_local_engine"], "sdcpp")
            self.assertEqual(env_amd["preferred_install_engine"], "sdcpp")
            self.assertEqual(env_amd["recommended_channel"], "local_qwen")

        old_nv = {"detected": True, "vendor": "nvidia", "name": "NVIDIA GTX 1650", "vram_gb": 4.0, "free_vram_gb": 3.5, "driver_version": "536.23"}
        with (
            mock.patch.object(setup_manager, "_detect_gpu", return_value=old_nv),
            mock.patch.object(setup_manager, "find_qil_executable", return_value=None),
            mock.patch.object(setup_manager, "find_sdcpp_executable", return_value=fake_sd),
            mock.patch.object(setup_manager, "collect_sdcpp_model_search_dirs", return_value=[dir_a, dir_b]),
        ):
            env_4g = setup_manager.inspect_environment(REPO_ROOT, settings={}, data_dir=self.data_dir)
            self.assertFalse(env_4g["qil_eligible"])
            self.assertTrue(env_4g["sdcpp_ready"])
            self.assertTrue(env_4g["local_ready"])
            self.assertEqual(env_4g["effective_local_engine"], "sdcpp")
            self.assertEqual(env_4g["recommended_channel"], "local_qwen")

        with (
            mock.patch.object(setup_manager, "_detect_gpu", return_value=no_nv),
            mock.patch.object(setup_manager, "_detect_non_nvidia_gpus", return_value=[]),
            mock.patch.object(setup_manager, "find_qil_executable", return_value=None),
            mock.patch.object(setup_manager, "find_sdcpp_executable", return_value=None),
        ):
            env_cpu = setup_manager.inspect_environment(REPO_ROOT, settings={}, data_dir=self.data_dir)
            self.assertFalse(env_cpu["can_run_local"])
            self.assertEqual(env_cpu["effective_local_engine"], "none")
            self.assertEqual(env_cpu["recommended_channel"], "cloud_ref")

        # Settings API & /api/setup/test-engine accept all 4 new keys
        put = requests.put(
            f"{self.base}/api/settings",
            json={
                "local_backend_mode": "sdcpp",
                "local_sdcpp_path": f'"{fake_sd}"',
                "local_sdcpp_models_dir": str(dir_a),
                "local_sdcpp_vram_gb": "4",
            },
            timeout=5,
        )
        self.assertEqual(put.status_code, 200)
        pd = put.json()
        self.assertEqual(pd["local_backend_mode"], "sdcpp")
        self.assertEqual(pd["saved_local_sdcpp_path"], str(fake_sd))
        self.assertEqual(pd["saved_local_sdcpp_models_dir"], str(dir_a))
        self.assertEqual(pd["local_sdcpp_vram_gb"], "4")

        bad_mode = requests.put(f"{self.base}/api/settings", json={"local_backend_mode": "invalid"}, timeout=5)
        self.assertEqual(bad_mode.status_code, 400)
        bad_vram = requests.put(f"{self.base}/api/settings", json={"local_sdcpp_vram_gb": "99"}, timeout=5)
        self.assertEqual(bad_vram.status_code, 400)

        probe = requests.post(
            f"{self.base}/api/setup/test-engine",
            json={
                "local_backend_mode": "sdcpp",
                "local_sdcpp_path": str(fake_sd),
                "local_sdcpp_models_dir": str(dir_a),
                "local_sdcpp_vram_gb": "5",
            },
            timeout=5,
        )
        self.assertEqual(probe.status_code, 200)
        self.assertEqual(probe.json()["effective_local_engine"], "sdcpp")
        self.assertEqual(probe.json()["sdcpp_recommended_vram_gb"], 5.0)

    def test_sdcpp_resumable_downloader_zip_slip_and_cancel(self) -> None:
        import io
        import time
        import zipfile

        tmp_path = Path(self._tmp.name)
        # Prepare a tiny valid ZIP containing sd-cli.exe inside a subfolder
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            zf.writestr("nested/sd-cli.exe", b"MZ-FAKE-SD-CLI")
        zip_bytes = zip_buf.getvalue()

        # Prepare tiny fake weight payload for HTTP 206 resume verification
        dit_payload = b"DIT_0123456789ABCDEF" * 16  # 320 bytes
        llm_payload = b"LLM_XYZ" * 10
        vae_payload = b"VAE_123" * 8
        range_headers_seen: list[str] = []

        files_map = {
            "/sd-cli.zip": zip_bytes,
            "/diffusion_models/qwen_image_2.1_turbo_int8_convrot.safetensors": dit_payload,
            "/text_encoders/qwen3vl_8b_w4a8.safetensors": llm_payload,
            "/vae/qwen_image_2.1_vae_bf16.safetensors": vae_payload,
        }

        class _RangeHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                data = files_map.get(self.path)
                if data is None:
                    self.send_response(HTTPStatus.NOT_FOUND)
                    self.end_headers()
                    return
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    range_headers_seen.append(f"{self.path}:{rng}")
                    start = int(rng.split("=", 1)[1].split("-", 1)[0])
                    if start >= len(data):
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.end_headers()
                        return
                    chunk = data[start:]
                    self.send_response(HTTPStatus.PARTIAL_CONTENT)
                    self.send_header("Content-Length", str(len(chunk)))
                    self.send_header("Content-Range", f"bytes {start}-{len(data)-1}/{len(data)}")
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        dl_srv = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        dl_port = dl_srv.server_address[1]
        dl_thread = threading.Thread(target=dl_srv.serve_forever, daemon=True)
        dl_thread.start()
        try:
            install_root = tmp_path / "sdcpp_install"
            # Seed a partial `.part` file for DiT to verify genuine HTTP 206 resume!
            dit_part = install_root / "models" / "diffusion_models" / "qwen_image_2.1_turbo_int8_convrot.safetensors.part"
            dit_part.parent.mkdir(parents=True, exist_ok=True)
            dit_part.write_bytes(dit_payload[:100])

            fake_specs = {
                k: {**v, "expected_bytes": len(files_map["/" + v["rel"]])}
                for k, v in setup_manager.SDCPP_MODEL_FILES.items()
                if "/" + v["rel"] in files_map
            }
            runner = setup_manager.LocalSetupRunner()
            with mock.patch.dict(setup_manager.SDCPP_MODEL_FILES, fake_specs):
                runner.start_sdcpp(
                    install_dir=str(install_root),
                    source="mirror",
                    speed="turbo",
                    zip_url_override=f"http://127.0.0.1:{dl_port}/sd-cli.zip",
                    zip_expected_bytes=len(zip_bytes),
                    model_url_builder=lambda spec, _src: f"http://127.0.0.1:{dl_port}/{spec['rel']}",
                )
                deadline = time.time() + 8.0
                while time.time() < deadline:
                    st = runner.get_status()
                    if st["status"] in ("completed", "failed", "cancelled"):
                        break
                    time.sleep(0.05)

            st_final = runner.get_status()
            self.assertEqual(st_final["status"], "completed", st_final)
            self.assertEqual(st_final["progressPct"], 100)
            self.assertTrue((install_root / "sdcpp" / "sd-cli.exe").is_file())
            self.assertEqual((install_root / "sdcpp" / "sd-cli.exe").read_bytes(), b"MZ-FAKE-SD-CLI")
            self.assertEqual(
                (install_root / "models" / "diffusion_models" / "qwen_image_2.1_turbo_int8_convrot.safetensors").read_bytes(),
                dit_payload,
            )
            self.assertTrue(any("bytes=100-" in h for h in range_headers_seen), f"Expected HTTP 206 resume, got {range_headers_seen}")

            # Zip Slip archive must be rejected cleanly
            bad_zip = tmp_path / "evil.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.exe", b"BAD")
            with self.assertRaises(ValueError):
                setup_manager._extract_sdcpp_zip_safe(bad_zip, tmp_path / "extract_bad")
        finally:
            dl_srv.shutdown()
            dl_srv.server_close()

    def test_stage2_bc01_bc02_bc10_bc12_setup_security_and_cleanup(self) -> None:
        import hashlib
        import io
        import subprocess
        import time
        import zipfile

        tmp_path = Path(self._tmp.name)

        # --- BC-12: _describe_exe_path_error blocks UNC & (on Windows) DRIVE_REMOTE before Path.exists() ---
        exists_called = False

        def _fail_exists(p_self: Path) -> bool:
            nonlocal exists_called
            exists_called = True
            raise AssertionError("Path.exists() called before UNC/DRIVE_REMOTE check")

        with mock.patch.object(Path, "exists", _fail_exists):
            unc_msg = setup_manager._describe_exe_path_error(
                r"\\evil-server\share\qil.exe", setup_manager.ALLOWED_QIL_NAMES, "程序", r"D:\qil.exe", "qil.exe"
            )
        self.assertIn("网络共享", unc_msg or "")
        self.assertFalse(exists_called)

        if os.name == "nt":
            with (
                mock.patch.object(setup_manager, "_win_drive_type", return_value=setup_manager.DRIVE_REMOTE),
                mock.patch.object(Path, "exists", _fail_exists),
            ):
                msg = setup_manager._describe_exe_path_error(
                    r"Z:\qil.exe", setup_manager.ALLOWED_QIL_NAMES, "程序", r"D:\qil.exe", "qil.exe"
                )
            self.assertIn("网络映射盘", msg or "")
            self.assertFalse(exists_called)

        # --- BC-02: _extract_sdcpp_zip_safe blocks collisions, entry cap, skips symlinks, leaves dst clean ---
        dst_clean = tmp_path / "dst_atomic"
        dst_clean.mkdir()
        dup_zip = tmp_path / "dup.zip"
        with zipfile.ZipFile(dup_zip, "w") as zf:
            zf.writestr("a/sd-cli.exe", b"MZ1")
            zf.writestr("b/sd-cli.exe", b"MZ2")
        with self.assertRaises(ValueError):
            setup_manager._extract_sdcpp_zip_safe(dup_zip, dst_clean)
        self.assertEqual(list(dst_clean.iterdir()), [])

        sym_zip = tmp_path / "sym.zip"
        with zipfile.ZipFile(sym_zip, "w") as zf:
            sym_info = zipfile.ZipInfo("link_evil")
            sym_info.external_attr = (0o120777 << 16)
            zf.writestr(sym_info, b"/etc/passwd")
            zf.writestr("sd-cli.exe", b"MZ-OK")
        exe_out = setup_manager._extract_sdcpp_zip_safe(sym_zip, dst_clean)
        self.assertTrue(exe_out.is_file())
        self.assertFalse((dst_clean / "link_evil").exists())

        # --- BC-01: Content-Range mismatch resets .part, expected_bytes==0 on 416 rejected, SHA-256 mismatch unlinks, HTTPS->HTTP blocked ---
        runner = setup_manager.LocalSetupRunner()
        models_dir = tmp_path / "bc01_models"
        models_dir.mkdir()
        dst_file = models_dir / "w.bin"
        part_file = dst_file.with_suffix(".bin.part")
        part_file.write_bytes(b"0123456789")

        bad_cr = mock.MagicMock()
        bad_cr.__enter__.return_value = bad_cr
        bad_cr.status_code = 206
        bad_cr.headers = {"Content-Range": "bytes 0-9/20", "Content-Length": "10"}
        bad_cr.iter_content.return_value = [b"ABCDEFGHIJ"]
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=bad_cr),
            mock.patch.object(runner._cancel, "wait", return_value=False),
        ):
            with self.assertRaises(RuntimeError) as ctx_cr:
                runner._download_file_resumable("https://cdn.example.com/w.bin", dst_file, 20, "test", 0, 100, models_dir)
        self.assertIn("Content-Range", str(ctx_cr.exception))
        self.assertFalse(part_file.exists())

        # Also verify clean recovery from mismatched 206 -> full 200 without corrupt concatenation
        part_file.write_bytes(b"0123456789")
        full_200 = mock.MagicMock()
        full_200.__enter__.return_value = full_200
        full_200.status_code = 200
        full_200.headers = {"Content-Length": "20"}
        full_200.iter_content.return_value = [b"0123456789ABCDEFGHIJ"]
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", side_effect=[bad_cr, full_200]),
            mock.patch.object(runner._cancel, "wait", return_value=False),
        ):
            runner._download_file_resumable("https://cdn.example.com/w.bin", dst_file, 20, "test", 0, 100, models_dir)
        self.assertEqual(dst_file.read_bytes(), b"0123456789ABCDEFGHIJ")
        dst_file.unlink()

        # HTTP 416 with expected_bytes==0 MUST NOT blindly replace part_file
        part_file.write_bytes(b"corrupt")
        r416 = mock.MagicMock()
        r416.__enter__.return_value = r416
        r416.status_code = 416
        r416.headers = {}
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=r416),
            mock.patch.object(runner._cancel, "wait", return_value=False),
        ):
            with self.assertRaises(RuntimeError):
                runner._download_file_resumable("https://cdn.example.com/w.bin", dst_file, 0, "test", 0, 100, models_dir)
        self.assertFalse(dst_file.exists())
        self.assertFalse(part_file.exists())

        # SHA-256 mismatch deletes .part and fails closed
        ok_resp = mock.MagicMock()
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.status_code = 200
        ok_resp.headers = {"Content-Length": "5"}
        ok_resp.iter_content.return_value = [b"hello"]
        wrong_sha = "0" * 64
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=ok_resp),
            mock.patch.object(runner._cancel, "wait", return_value=False),
        ):
            with self.assertRaises(RuntimeError) as ctx_sha:
                runner._download_file_resumable(
                    "https://cdn.example.com/w.bin", dst_file, 5, "test", 0, 100, models_dir, expected_sha256=wrong_sha
                )
        self.assertIn("SHA-256", str(ctx_sha.exception))
        self.assertFalse(dst_file.exists())
        self.assertFalse(part_file.exists())

        # Matching SHA-256 succeeds cleanly
        good_sha = hashlib.sha256(b"hello").hexdigest()
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=ok_resp),
        ):
            runner._download_file_resumable(
                "https://cdn.example.com/w.bin", dst_file, 5, "test", 0, 100, models_dir, expected_sha256=good_sha
            )
        self.assertEqual(dst_file.read_bytes(), b"hello")

        # HTTPS -> HTTP redirect downgrade rejected
        redir_dg = mock.MagicMock()
        redir_dg.__enter__.return_value = redir_dg
        redir_dg.status_code = 302
        redir_dg.headers = {"Location": "http://cdn.example.com/plain.bin"}
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=redir_dg),
            mock.patch.object(runner._cancel, "wait", return_value=False),
        ):
            with self.assertRaises(RuntimeError) as ctx_dg:
                runner._download_file_resumable("https://cdn.example.com/start.bin", models_dir / "dg.bin", 5, "test", 0, 100, models_dir)
        self.assertIn("HTTPS 到 HTTP 降级", str(ctx_dg.exception))

        # --- BC-10: LocalSetupRunner._run terminates active proc on unexpected monitor exception ---
        import sys

        runner_exc = setup_manager.LocalSetupRunner()
        orig_popen = subprocess.Popen
        spawned: list[subprocess.Popen[bytes]] = []

        def _sleep_popen(cmd, **kwargs):
            if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).lower().endswith("qil.exe"):
                p = orig_popen([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)
                spawned.append(p)
                return p
            return orig_popen(cmd, **kwargs)

        with (
            mock.patch.object(setup_manager.subprocess, "Popen", side_effect=_sleep_popen),
            mock.patch.object(setup_manager, "_measure_models_downloaded_gb", side_effect=RuntimeError("boom")),
        ):
            runner_exc._run(tmp_path / "qil.exe", str(tmp_path / "m_bc10"), "", "mirror", "turbo")
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())
        self.assertEqual(runner_exc.get_status()["status"], "failed")

    def test_low_spec_hardware_boundaries_p1_p2b_p3b_p5(self) -> None:
        tmp_path = Path(self._tmp.name)
        fake_qil = tmp_path / "qil.exe"
        fake_sd = tmp_path / "sd-cli.exe"
        fake_qil.write_bytes(b"MZ")
        fake_sd.write_bytes(b"MZ")
        if os.name != "nt":
            fake_qil.chmod(0o755)
            fake_sd.chmod(0o755)

        # P1: 4 GB NVIDIA with 3.4 GB free converges to 3.1 GB (while 3.8 GB free stays 3.5 GB)
        self.assertEqual(
            setup_manager.compute_recommended_sdcpp_vram_gb(
                {"detected": True, "vendor": "nvidia", "vram_gb": 4.0, "free_vram_gb": 3.4},
                "auto",
            ),
            3.1,
        )
        self.assertEqual(
            setup_manager.compute_recommended_sdcpp_vram_gb(
                {"detected": True, "vendor": "nvidia", "vram_gb": 4.0, "free_vram_gb": 2.1},
                "auto",
            ),
            3.0,
        )

        # P2b: 6 GB NVIDIA busy
        self.assertEqual(
            setup_manager.compute_recommended_sdcpp_vram_gb(
                {"detected": True, "vendor": "nvidia", "vram_gb": 6.0, "free_vram_gb": 3.9},
                "auto",
            ),
            3.6,
        )
        self.assertEqual(
            setup_manager.compute_recommended_sdcpp_vram_gb(
                {"detected": True, "vendor": "nvidia", "vram_gb": 6.0, "free_vram_gb": 2.5},
                "auto",
            ),
            3.5,
        )

        # AMD/Intel entry_igpu classification in _detect_non_nvidia_gpus()
        wmi_rows = [
            {"Name": "Intel(R) UHD Graphics 730", "AdapterRAM": 1073741824, "DriverVersion": "31.0.101.4502"},
            {"Name": "Intel(R) Iris(R) Xe Graphics", "AdapterRAM": 2147483648, "DriverVersion": "31.0.101.4502"},
            {"Name": "Intel(R) Arc(TM) A750 Graphics", "AdapterRAM": 4294967295, "DriverVersion": "31.0.101.4502"},
            {"Name": "AMD Radeon RX 6600", "AdapterRAM": 4294967295, "DriverVersion": "31.0.22023.1014"},
        ]
        with (
            mock.patch.object(setup_manager.platform, "system", return_value="Windows"),
            mock.patch.object(setup_manager.shutil, "which", return_value="pwsh"),
            mock.patch.object(
                setup_manager.subprocess,
                "run",
                return_value=mock.Mock(returncode=0, stdout=json.dumps(wmi_rows)),
            ),
        ):
            detected_others = setup_manager._detect_non_nvidia_gpus()
        by_name = {g["name"]: g for g in detected_others}
        self.assertTrue(by_name["Intel(R) UHD Graphics 730"]["entry_igpu"])
        self.assertTrue(by_name["Intel(R) Iris(R) Xe Graphics"]["entry_igpu"])
        self.assertFalse(by_name["Intel(R) Arc(TM) A750 Graphics"]["entry_igpu"])
        self.assertFalse(by_name["AMD Radeon RX 6600"]["entry_igpu"])
        self.assertEqual(setup_manager.compute_recommended_sdcpp_vram_gb(by_name["Intel(R) UHD Graphics 730"], "auto", system_ram_gb=16.0), 3.5)
        self.assertEqual(setup_manager.compute_recommended_sdcpp_vram_gb(by_name["AMD Radeon RX 6600"], "auto", system_ram_gb=16.0), 4.0)
        self.assertEqual(setup_manager.compute_recommended_sdcpp_vram_gb(by_name["AMD Radeon RX 6600"], "auto", system_ram_gb=12.0), 3.5)

        # P3b: 8 GB NVIDIA with old driver (< 580) + qil.exe installed falls back to sdcpp with plain reason
        old_3060 = {
            "detected": True, "vendor": "nvidia", "name": "NVIDIA GeForce RTX 3060",
            "vram_gb": 8.0, "free_vram_gb": 7.0, "driver_version": "551.86",
        }
        doc_old = {"checked": True, "ready": False, "driver_ok": False, "profile": "compact", "models_dir": "", "runtime_dir": "", "download_text": "", "problems": [], "installed_count": 0, "total_count": 0, "missing_items": [], "checklist": []}
        with (
            mock.patch.object(setup_manager, "_detect_gpu", return_value=old_3060),
            mock.patch.object(setup_manager, "find_qil_executable", return_value=fake_qil),
            mock.patch.object(setup_manager, "inspect_qil_doctor", return_value=doc_old),
            mock.patch.object(setup_manager, "find_sdcpp_executable", return_value=None),
            mock.patch.object(setup_manager, "collect_sdcpp_model_search_dirs", return_value=[]),
        ):
            env_p3b = setup_manager.inspect_environment(REPO_ROOT, settings={}, data_dir=self.data_dir)
        self.assertFalse(env_p3b["qil_eligible"])
        self.assertTrue(env_p3b["nvidia_driver_too_old"])
        self.assertTrue(env_p3b["old_nv_driver_fallback"])
        self.assertEqual(env_p3b["effective_local_engine"], "sdcpp")
        self.assertIn("551.86", env_p3b["local_status_text"])
        self.assertIn("580+", env_p3b["local_status_text"])
        self.assertIn("升级驱动", env_p3b["local_status_text"])

        # P5: Intel UHD entry iGPU + 12 GB RAM recommends cloud_ref by default, with warning & 3.5 GB cap
        no_nv = {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0, "driver_version": None, "vendor": None}
        uhd_gpu = [by_name["Intel(R) UHD Graphics 730"]]
        with (
            mock.patch.object(setup_manager, "_detect_gpu", return_value=no_nv),
            mock.patch.object(setup_manager, "_detect_non_nvidia_gpus", return_value=uhd_gpu),
            mock.patch.object(setup_manager, "_detect_system_ram_gb", return_value=12.0),
            mock.patch.object(setup_manager, "find_qil_executable", return_value=None),
            mock.patch.object(setup_manager, "find_sdcpp_executable", return_value=fake_sd),
            mock.patch.object(setup_manager, "collect_sdcpp_model_search_dirs", return_value=[]),
        ):
            env_p5 = setup_manager.inspect_environment(REPO_ROOT, settings={}, data_dir=self.data_dir)
            self.assertTrue(env_p5["sdcpp_entry_igpu_warning"])
            self.assertTrue(env_p5["sdcpp_low_ram_warning"])
            self.assertEqual(env_p5["sdcpp_recommended_vram_gb"], 3.5)
            self.assertEqual(env_p5["recommended_channel"], "cloud_ref")
            self.assertIn("云端接口", env_p5["local_status_text"])

            # Manual sdcpp override still works when user explicitly selects sdcpp
            env_p5_manual = setup_manager.inspect_environment(
                REPO_ROOT,
                settings={"local_backend_mode": "sdcpp"},
                data_dir=self.data_dir,
            )
            self.assertEqual(env_p5_manual["effective_local_engine"], "sdcpp")

    def test_stage3_storage_roundtrip_guards_trash_and_corruption(self) -> None:
        from app.logging_setup import redact_text
        from app.presets_loader import load_presets
        from app.storage import StudioStorage
        from app.video_backends import VALID_VIDEO_DIALECTS as VB_DIALECTS
        from app import storage as storage_mod

        presets = load_presets(REPO_ROOT)

        # BE-CONTRACT-03: storage reuses video_backends.VALID_VIDEO_DIALECTS (9 items)
        self.assertEqual(storage_mod.VALID_VIDEO_DIALECTS, VB_DIALECTS)
        for stale_d in ("dashscope_wan", "minimax_video", "volc_seedance"):
            self.assertNotIn(stale_d, storage_mod.VALID_VIDEO_DIALECTS)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "sd"
            # SRV-03: .env query secret registered even before settings.json exists
            with mock.patch.dict(os.environ, {"NAIWA_CLOUD_API_BASE": "https://env-q.example.com/v1?key=EnvInitSecret9988"}, clear=False):
                st = StudioStorage(REPO_ROOT, presets, data_dir=d)
            self.assertNotIn("EnvInitSecret9988", redact_text("echo EnvInitSecret9988"))

            # SRV-03 + CS-PROV-01 + UI-01 + CS-PROV-10
            saved = st.update_settings({
                "cloud_api_base": "https://a.example.com/custom-edits?key=RealQueryKey123456#",
                "cloud_backup_base": "https://a-bak.example.com/custom-bak?key=BakQueryKey654321#",
                "cloud_api_key": "sk-key-vendor-a-11111111",
                "cloud_custom_headers": {"X-Tenant": "team-a"},
                "cloud_custom_body": {"enable_interleave": True},
                "video_api_base": "https://va.example.com/v1#",
                "video_backup_base": "https://va-bak.example.com/custom-v#",
                "video_api_key": "sk-vid-vendor-a-22222222",
                "video_custom_headers": {"X-Video-Tag": "v1"},
                "video_custom_body": {"watermark": False},
            })
            self.assertTrue(saved["cloud_exact_url"])
            self.assertTrue(saved["cloud_backup_exact_url"])
            self.assertTrue(saved["video_exact_url"])
            self.assertTrue(saved["video_backup_exact_url"])
            self.assertNotIn("RealQueryKey123456", saved["cloud_api_base"])
            self.assertNotIn("BakQueryKey654321", saved["cloud_backup_base"])

            # Round-trip masked ?key=*** preserves real key on disk!
            st.update_settings({
                "cloud_api_base": "https://a.example.com/custom-edits?key=***",
                "cloud_backup_base": saved["cloud_backup_base"],
            })
            internal = st.get_internal_settings()
            self.assertIn("RealQueryKey123456", internal["cloud_api_base"])
            self.assertIn("BakQueryKey654321", internal["cloud_backup_base"])

            # Switching host with masked ?key=*** MUST fail
            with self.assertRaises(ValueError):
                st.update_settings({"cloud_api_base": "https://b.example.com/v1?key=***"})

            # UI-01 + CS-PROV-01: switching primary host to non-# URL while echoing stale backup clears backup & sticky exact_url & custom headers
            sw = st.update_settings({
                "cloud_api_base": "https://b.example.com/v1",
                "cloud_backup_base": saved["cloud_backup_base"],
                "video_api_base": "https://vb.example.com/v1",
                "video_backup_base": "https://va-bak.example.com/custom-v",
            })
            self.assertEqual(sw["cloud_backup_base"], "")
            self.assertFalse(sw["cloud_backup_exact_url"])
            self.assertFalse(sw["cloud_exact_url"])
            self.assertEqual(sw["cloud_custom_headers"], {})
            self.assertEqual(sw["video_backup_base"], "")
            self.assertFalse(sw["video_backup_exact_url"])
            self.assertFalse(sw["video_exact_url"])
            self.assertEqual(sw["video_custom_headers"], {})

            # CS-PROV-10: forbidden headers / protected body keys rejected
            with self.assertRaises(ValueError):
                st.update_settings({"cloud_custom_headers": {"Authorization": "Bearer hijack"}})
            with self.assertRaises(ValueError):
                st.update_settings({"cloud_custom_headers": {"X-Bad": "ok\r\nInjected: 1"}})
            with self.assertRaises(ValueError):
                st.update_settings({"cloud_custom_headers": {"X-CN": "中文"}})
            with self.assertRaises(ValueError):
                st.update_settings({"cloud_custom_body": {"model": "evil"}})

            # CS-VID-07: bare NaN rejected, remote_task_id deduped and preserved on write failure
            with self.assertRaises(ValueError):
                st._atomic_write_json(d / "nan_test.json", {"bad": float("nan")})
            st.save_cloud_video_job({
                "job_id": "vj_1", "task_id": "tid_dup_1", "provider": "dashscope_wan",
                "api_base": "https://dashscope.aliyuncs.com/api/v1", "submitted_at": 100.0,
            })
            st.save_cloud_video_job({
                "job_id": "vj_2", "task_id": "tid_dup_1", "provider": "dashscope_wan",
                "api_base": "https://dashscope.aliyuncs.com/api/v1", "submitted_at": 101.0,
            })
            self.assertEqual(len(st.list_cloud_video_jobs()), 1)
            self.assertEqual(st.list_cloud_video_jobs()[0]["job_id"], "vj_2")
            with mock.patch.object(st, "_atomic_write_json", side_effect=OSError("disk full")):
                with self.assertRaises(OSError) as ctx_df:
                    st.save_cloud_video_job({
                        "job_id": "vj_3", "task_id": "billed_tid_777", "provider": "dashscope_wan",
                        "api_base": "https://dashscope.aliyuncs.com/api/v1", "submitted_at": 102.0,
                    })
            self.assertIn("billed_tid_777", str(ctx_df.exception))

            # CS-VID-10: soft delete -> trash -> restore -> purge -> expired prune
            old_img = st.outputs_dir / "trash_sample.png"
            old_img.write_bytes(b"\x89PNG\r\n\x1a\n")
            sess = st.create_session({"title": "回收站测试", "charIds": ["naiwa"]})
            sid, rid, _, _ = st.begin_run_in_session(sess["id"], {"kind": "single", "charIds": ["naiwa"], "scene": "测试"})
            st.append_item_to_run(sid, rid, {"id": "w_trash_1", "charId": "naiwa", "label": "大奶蛙", "image": "data/outputs/trash_sample.png"})
            removed_n, _ = st.delete_works(["w_trash_1"])
            self.assertEqual(removed_n, 1)
            self.assertIsNone(st.find_work("w_trash_1"))
            self.assertTrue(old_img.exists())  # Kept safe while in trash
            trash_list = st.list_trash_items()
            self.assertEqual(len(trash_list), 1)
            restored = st.restore_trash_item(trash_list[0]["id"])
            self.assertIsNotNone(restored)
            self.assertIsNotNone(st.find_work("w_trash_1"))
            self.assertEqual(st.list_trash_items(), [])

            # Soft-delete again, then purge -> file unlinked
            st.delete_works(["w_trash_1"])
            tid_item = st.list_trash_items()[0]["id"]
            self.assertTrue(st.purge_trash_item(tid_item))
            self.assertFalse(old_img.exists())

            # Expired trash entry pruned cleanly
            exp_img = st.outputs_dir / "trash_exp.png"
            exp_img.write_bytes(b"\x89PNG\r\n\x1a\n")
            sid2, rid2, _, _ = st.begin_run_in_session(sess["id"], {"kind": "single", "charIds": ["naiwa"]})
            self.assertTrue(
                st.append_item_to_run(sid2, rid2, {"id": "w_trash_exp", "charId": "naiwa", "label": "大奶蛙", "image": "data/outputs/trash_exp.png"})
            )
            self.assertEqual(st.delete_works(["w_trash_exp"])[0], 1)
            self.assertEqual(st.prune_expired_trash(now=time.time() + storage_mod.TRASH_RETENTION_SEC + 10), 1)
            self.assertFalse(exp_img.exists())

            # MEDIA-04: cancelled event stops _render_video_caption_files & batch_apply_work_caption cleanly
            ev_cancel = threading.Event()
            ev_cancel.set()
            with self.assertRaises(InterruptedError):
                st._render_video_caption_files(
                    "w_v1", d / "dummy.mp4", {"style": "redbar", "text": "hi"},
                    generate_gif=False, ffmpeg_path=None, cancel_event=ev_cancel,
                )
            sid3, rid3, _, _ = st.begin_run_in_session(sid2, {"kind": "single", "charIds": ["naiwa"]})
            pic = st.outputs_dir / "cap_cancel.png"
            from PIL import Image
            Image.new("RGB", (64, 64), (255, 255, 255)).save(pic, "PNG")
            self.assertTrue(
                st.append_item_to_run(sid3, rid3, {"id": "w_cap_c", "charId": "naiwa", "label": "大奶蛙", "image": "data/outputs/cap_cancel.png"})
            )
            with self.assertRaises(InterruptedError):
                st.batch_apply_work_caption(["w_cap_c"], "redbar", "测试", cancel_event=ev_cancel)

            # CS-VID-05: protect historical styleRefUrl & video job source_img_url; prune stale tmp/hls_*; symlink-safe unlink
            hist_ref = st.uploads_dir / "hist_ref.png"
            vjob_ref = st.uploads_dir / "vjob_ref.png"
            stale_ref = st.uploads_dir / "stale_ref.png"
            for p in (hist_ref, vjob_ref, stale_ref):
                p.write_bytes(b"img")
                old_t = time.time() - 48 * 3600
                os.utime(p, (old_t, old_t))
            sid_h, r_hist, _, _ = st.begin_run_in_session(sid3, {"kind": "single", "charIds": ["naiwa"], "styleRefUrl": "data/uploads/hist_ref.png"})
            st.begin_run_in_session(sid_h, {"kind": "single", "charIds": ["naiwa"], "styleRefUrl": ""})
            st.save_cloud_video_job({
                "job_id": "vj_ref_keep", "task_id": "tid_ref_1", "provider": "dashscope_wan",
                "api_base": "https://dashscope.aliyuncs.com/api/v1", "source_img_url": "data/uploads/vjob_ref.png",
                "submitted_at": time.time(),
            })
            hls_dir = st.tmp_dir / "hls_dead_abc123"
            hls_dir.mkdir()
            seg = hls_dir / "seg0.ts"
            seg.write_bytes(b"ts")
            old_t = time.time() - 48 * 3600
            os.utime(seg, (old_t, old_t))
            os.utime(hls_dir, (old_t, old_t))
            st._prune_stale_upload_files()
            st._prune_stale_tmp_files()
            self.assertTrue(hist_ref.exists())
            self.assertTrue(vjob_ref.exists())
            self.assertFalse(stale_ref.exists())
            self.assertFalse(hls_dir.exists())

            # Symlink-safe unlink must never delete active target
            active_target = st.outputs_dir / "active_keep.png"
            active_target.write_bytes(b"keep-me")
            self.assertTrue(
                st.append_item_to_run(sid_h, r_hist, {"id": "w_keep", "charId": "naiwa", "label": "蛙", "image": "data/outputs/active_keep.png"})
            )
            alias_link = st.outputs_dir / "alias_unused.png"
            try:
                alias_link.symlink_to(active_target)
            except OSError:
                alias_link = None
            if alias_link is not None:
                with st._lock:
                    st._safe_unlink_data_urls_locked(["data/outputs/alias_unused.png"])
                self.assertTrue(active_target.exists())
                self.assertFalse(alias_link.exists())

        # CS-EDGE-01 + CS-VID-03: invalid UTF-8 backup, corrupt backup, empty sessions.json respected, OSError read-only
        with tempfile.TemporaryDirectory() as td2:
            d2 = Path(td2) / "sd2"
            d2.mkdir(parents=True)
            (d2 / "cloud_video_jobs.json").write_bytes(b"\xff\xfe\x80invalid-utf8")
            (d2 / "sessions.json").write_text("[]", encoding="utf-8")
            (d2 / "settings.json").write_text("{corrupt", encoding="utf-8")
            st2 = StudioStorage(REPO_ROOT, presets, data_dir=d2)
            self.assertEqual(st2.list_cloud_video_jobs(), [])
            self.assertEqual(st2.list_sessions(), [])  # Explicit empty array [] respected!
            baks = [p.name for p in d2.glob("*.corrupt.*.bak")]
            self.assertTrue(any(n.startswith("cloud_video_jobs.json.corrupt.") for n in baks))
            self.assertTrue(any(n.startswith("settings.json.corrupt.") for n in baks))

            # OSError read-only guard refuses subsequent overwrite
            d3 = Path(td2) / "sd3"
            d3.mkdir(parents=True)
            sentinel = d3 / "settings.json"
            sentinel.write_text('{"cloud_model":"keep"}', encoding="utf-8")
            # StudioStorage resolves data_dir; compare against the resolved path so Windows short paths / casing match
            sentinel = sentinel.resolve()
            orig_read = Path.read_text

            def _boom_read(p_self: Path, *args, **kwargs):
                if p_self == sentinel:
                    raise PermissionError("locked")
                return orig_read(p_self, *args, **kwargs)

            with mock.patch.object(Path, "read_text", _boom_read):
                st3 = StudioStorage(REPO_ROOT, presets, data_dir=d3)
            with self.assertRaises(OSError):
                st3.update_settings({"cloud_model": "wipe"})

    def test_stage3_setup_manager_probes_checksum_zip_and_runner_seal(self) -> None:
        import gzip
        import hashlib
        import subprocess
        import sys
        import unicodedata
        import zipfile

        # CS-PROV-07: bucket classification fix
        buckets = setup_manager._classify_model_buckets([
            "gpt-image-1", "wan2.6-image", "wan2.5-i2i-preview", "wanx2.1-t2i-turbo",
            "sora-2", "veo-3.0-generate", "overview-chat-v1", "gpt-image-1",
        ])
        self.assertEqual(buckets["image"], ["gpt-image-1", "wan2.6-image", "wan2.5-i2i-preview", "wanx2.1-t2i-turbo"])
        self.assertEqual(buckets["video"], ["sora-2", "veo-3.0-generate"])
        self.assertEqual(buckets["chat"], ["overview-chat-v1"])

        # Strict model ID extraction skips malformed dict/bool and dedupes
        m_ids, sk = setup_manager._extract_model_ids_strict({
            "data": [{"id": "models/gpt-image-1"}, {"id": "gpt-image-1"}, {"id": {"bad": 1}}, {"id": True}, {"id": ""}]
        })
        self.assertEqual(m_ids, ["gpt-image-1"])
        self.assertEqual(sk, 3)

        # SRV-05: BFL/Fal false positives eliminated + valid missing-task accepted
        ok_bfl_bad, cat_bfl, _ = setup_manager._evaluate_bfl_fal_probe_response("bfl_flux", 400, {"error": "Invalid API key"})
        self.assertFalse(ok_bfl_bad)
        self.assertEqual(cat_bfl, "auth")
        ok_fal_404, _, _ = setup_manager._evaluate_bfl_fal_probe_response("fal_queue", 404, {"detail": "Not Found"})
        self.assertFalse(ok_fal_404)
        ok_bfl_ok, _, _ = setup_manager._evaluate_bfl_fal_probe_response("bfl_flux", 404, {"detail": "Task not found"})
        self.assertTrue(ok_bfl_ok)

        # SRV-11 + CS-NET-06: license.exe ignored, NFC/NFD collision rejected in both extractors
        tmp_path = Path(self._tmp.name)
        ff_zip = tmp_path / "ff_lic.zip"
        with zipfile.ZipFile(ff_zip, "w") as zf:
            zf.writestr("ffmpeg-master/bin/ffmpeg.exe", b"MZ-FF")
            zf.writestr("ffmpeg-master/doc/license.exe", b"BAD")
            zf.writestr("ffmpeg-master/LICENSE.txt", b"LGPL")
        ff_dst = tmp_path / "ff_lic_out"
        setup_manager._extract_ffmpeg_zip_safe(ff_zip, ff_dst)
        names = sorted(p.name for p in ff_dst.iterdir())
        self.assertEqual(names, ["LICENSE.txt", "ffmpeg.exe"])

        nfc_name = unicodedata.normalize("NFC", "café.dll")
        nfd_name = unicodedata.normalize("NFD", "café.dll")
        col_zip = tmp_path / "nfc_nfd.zip"
        with zipfile.ZipFile(col_zip, "w") as zf:
            zf.writestr("sd-cli.exe", b"MZ")
            zf.writestr(nfc_name, b"1")
            zf.writestr(nfd_name, b"2")
        with self.assertRaises(ValueError):
            setup_manager._extract_sdcpp_zip_safe(col_zip, tmp_path / "sd_col_out")
        col_ff_zip = tmp_path / "nfc_nfd_ff.zip"
        with zipfile.ZipFile(col_ff_zip, "w") as zf:
            zf.writestr("ffmpeg.exe", b"MZ")
            zf.writestr(nfc_name, b"1")
            zf.writestr(nfd_name, b"2")
        with self.assertRaises(ValueError):
            setup_manager._extract_ffmpeg_zip_safe(col_ff_zip, tmp_path / "ff_col_out")

        # CS-NET-09: proxy env propagated with local bypass
        with mock.patch("app.cloud_http.resolve_proxy_config", return_value={"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}):
            child_env = setup_manager._build_subprocess_proxy_env({})
        self.assertEqual(child_env["HTTPS_PROXY"], "http://127.0.0.1:7890")
        self.assertIn("127.0.0.1", child_env["NO_PROXY"])

        # CS-NET-03: LocalSetupRunner seal rejects restarts after shutdown + kills grandchild process tree
        runner = setup_manager.LocalSetupRunner()
        runner.shutdown(timeout=0.5)
        with self.assertRaises(RuntimeError):
            runner.start(tmp_path / "qil.exe", str(tmp_path / "m_s"))
        if os.name == "nt":
            with self.assertRaises(RuntimeError):
                runner.start_sdcpp(str(tmp_path / "sd_s"))
            with self.assertRaises(RuntimeError):
                runner.start_ffmpeg(str(tmp_path / "ff_s"))
        else:
            # One-click sdcpp / FFmpeg downloads ship Windows builds only; other platforms fail fast
            with self.assertRaises(ValueError):
                runner.start_sdcpp(str(tmp_path / "sd_s"))
            with self.assertRaises(ValueError):
                runner.start_ffmpeg(str(tmp_path / "ff_s"))

        pid_file = tmp_path / "gc.pid"
        parent_code = (
            "import subprocess, sys, time; "
            f"gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"open({str(pid_file)!r}, 'w').write(str(gc.pid)); "
            "time.sleep(30)"
        )
        parent = subprocess.Popen([sys.executable, "-c", parent_code])
        gc_pid = None
        try:
            wait_dl = time.time() + 4.0
            while time.time() < wait_dl and not pid_file.exists():
                time.sleep(0.05)
            gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
            setup_manager.LocalSetupRunner._terminate_proc(parent)
            time.sleep(0.3)
            self.assertIsNotNone(parent.poll())
            if os.name == "nt":
                chk = subprocess.run(["tasklist", "/FI", f"PID eq {gc_pid}"], capture_output=True)
                # tasklist output is localized (e.g. GBK on zh-CN Windows); decode leniently instead of text=True
                chk_out = chk.stdout.decode("mbcs", errors="replace")
                self.assertNotIn(str(gc_pid), chk_out)
        finally:
            if gc_pid and os.name == "nt":
                subprocess.run(["taskkill", "/F", "/PID", str(gc_pid)], capture_output=True)

        # SRV-06: Fake-IP proxy allows FFmpeg checksum/download; missing official checksum aborts!
        ff_runner = setup_manager.LocalSetupRunner()
        chk_resp = mock.MagicMock()
        chk_resp.__enter__.return_value = chk_resp
        chk_resp.status_code = 200
        chk_resp.headers = {"Content-Type": "text/plain"}
        good_digest = "a" * 64
        chk_resp.iter_content.return_value = [f"{good_digest}  {setup_manager.FFMPEG_WIN_LGPL_ZIP_NAME}\n".encode("utf-8")]
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(True, [""], "")),
            mock.patch("app.backends._safe_http_stream", return_value=chk_resp),
        ):
            self.assertEqual(ff_runner._fetch_ffmpeg_checksum_sha256(), good_digest)

        ff_abort_dir = tmp_path / "ff_abort_no_sha"
        with mock.patch.object(ff_runner, "_fetch_ffmpeg_checksum_sha256", return_value=None):
            ff_runner._run_ffmpeg(ff_abort_dir, setup_manager.FFMPEG_WIN_LGPL_ZIP_URL, used_override=False)
        st_abort = ff_runner.get_status()
        self.assertEqual(st_abort["status"], "failed")
        self.assertIn("校验指纹", st_abort["error"] or "")
        self.assertFalse((ff_abort_dir / "ffmpeg.exe").exists())

        # Local mock HTTP for SRV-03, SRV-05 (?key= only), CS-PROV-07 (Gemini p2 + gzip bomb), CS-PROV-09, CS-PROV-11, CS-EDGE-06, FE-CONTRACT-07
        class _ProbeHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                p = urllib.parse.urlsplit(self.path)
                qs = urllib.parse.parse_qs(p.query)
                if p.path == "/v1beta/models":
                    if qs.get("key") != ["QueryOnlyKey98765"]:
                        raw = b'{"error":{"message":"bad key"}}'
                        self.send_response(401)
                    elif qs.get("pageToken") == ["p2"]:
                        raw = json.dumps({"models": [{"name": "models/imagen-3.0-generate"}]}).encode("utf-8")
                        self.send_response(200)
                    else:
                        raw = json.dumps({"models": [{"name": "models/gemini-2.5-flash"}], "nextPageToken": "p2"}).encode("utf-8")
                        self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if p.path == "/v1/models":
                    if self.headers.get("X-Case") == "echo_q":
                        raw = json.dumps({"error": "bad BareEchoSecret555"}).encode("utf-8")
                        self.send_response(500)
                        self.send_header("Content-Type", "application/json")
                    elif self.headers.get("X-Case") == "gbk":
                        raw = "余额不足，请充值".encode("gbk")
                        self.send_response(502)
                        self.send_header("Content-Type", "text/plain; charset=gbk")
                    elif self.headers.get("X-Case") == "html":
                        raw = b"<!DOCTYPE html><html><body>502 Bad Gateway</body></html>"
                        self.send_response(502)
                        self.send_header("Content-Type", "text/html")
                    elif self.headers.get("X-Case") == "bomb":
                        raw = gzip.compress(b'{"data":[' + b'{"id":"a"},' * 300_000 + b'{"id":"b"}]}')
                        self.send_response(200)
                        self.send_header("Content-Encoding", "gzip")
                        self.send_header("Content-Type", "application/json")
                    else:
                        auth = self.headers.get("Authorization") or ""
                        if auth == "Bearer sk-good-key-1111":
                            raw = json.dumps({"data": [{"id": "gpt-image-1"}, {"id": "wan2.6-image"}]}).encode("utf-8")
                            self.send_response(200)
                        else:
                            raw = b'{"error":"invalid"}'
                            self.send_response(401)
                        self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        import urllib.parse
        psrv = ThreadingHTTPServer(("127.0.0.1", 0), _ProbeHandler)
        pport = psrv.server_address[1]
        pth = threading.Thread(target=psrv.serve_forever, daemon=True)
        pth.start()
        try:
            # SRV-05 + CS-PROV-07 + CS-PROV-11: ?key= only + Gemini page 2
            gem_res = setup_manager.test_cloud_connection(
                f"http://127.0.0.1:{pport}/v1beta?key=QueryOnlyKey98765",
                "",
                "imagen-3.0-generate",
                protocol="gemini_native",
            )
            self.assertTrue(gem_res["ok"], gem_res)
            self.assertTrue(gem_res["model_found"], gem_res)
            self.assertEqual(gem_res["model_count"], 2)

            lst_res = setup_manager.list_cloud_models(
                f"http://127.0.0.1:{pport}/v1beta?key=QueryOnlyKey98765",
                "",
                protocol="gemini_native",
            )
            self.assertTrue(lst_res["ok"])
            self.assertTrue(lst_res["supported"])
            self.assertIn("imagen-3.0-generate", lst_res["models"])
            self.assertIn("zero_charge_notice", lst_res)

            # DashScope honest unsupported list_cloud_models
            ds_lst = setup_manager.list_cloud_models("https://dashscope.aliyuncs.com/api/v1", "sk-ds-1234", protocol="dashscope_image")
            self.assertTrue(ds_lst["ok"])
            self.assertFalse(ds_lst["supported"])

            # SRV-03: echoed bare query secret scrubbed
            echo_res = setup_manager.test_cloud_connection(
                f"http://127.0.0.1:{pport}/v1?key=BareEchoSecret555",
                "",
                custom_headers={"X-Case": "echo_q"},
            )
            self.assertFalse(echo_res["ok"])
            self.assertNotIn("BareEchoSecret555", json.dumps(echo_res, ensure_ascii=False))

            # CS-EDGE-06 + FE-CONTRACT-07: GBK decoded, HTML stripped
            gbk_res = setup_manager.test_cloud_connection(
                f"http://127.0.0.1:{pport}/v1", "sk-any", custom_headers={"X-Case": "gbk"}
            )
            self.assertIn("余额不足", gbk_res["message"])
            html_res = setup_manager.test_cloud_connection(
                f"http://127.0.0.1:{pport}/v1", "sk-any", custom_headers={"X-Case": "html"}
            )
            self.assertNotIn("<html>", html_res["message"].lower())
            self.assertIn("网页", html_res["message"])

            # CS-PROV-07: gzip >2 MB bomb reports payload error, NOT missing /v1
            bomb_res = setup_manager.test_cloud_connection(
                f"http://127.0.0.1:{pport}/v1", "sk-any", custom_headers={"X-Case": "bomb"}
            )
            self.assertFalse(bomb_res["ok"])
            self.assertEqual(bomb_res["error_category"], "payload")
            self.assertIn("过大", bomb_res["message"])

            # CS-PROV-09: multi-key probe with masked key_results
            multi_res = setup_manager.test_cloud_connection(
                f"http://127.0.0.1:{pport}/v1",
                "sk-bad-key-0000,sk-good-key-1111",
                check_all_keys=True,
            )
            self.assertTrue(multi_res["ok"])
            self.assertEqual(len(multi_res["key_results"]), 2)
            self.assertFalse(multi_res["key_results"][0]["ok"])
            self.assertTrue(multi_res["key_results"][1]["ok"])
            self.assertNotIn("sk-good-key-1111", json.dumps(multi_res, ensure_ascii=False))
            self.assertNotIn("sk-bad-key-0000", json.dumps(multi_res, ensure_ascii=False))
        finally:
            psrv.shutdown()
            psrv.server_close()
            pth.join(timeout=2.0)

    def test_bfl_probe_word_boundary_no_false_positives(self) -> None:
        for bad_body in (
            {"error": "invalid parameter"},
            {"detail": "provide a valid endpoint"},
            {"message": "bad provider"},
            {"detail": "width must be integer"},
        ):
            ok, cat, _msg = setup_manager._evaluate_bfl_fal_probe_response("bfl_flux", 422, bad_body)
            self.assertFalse(ok, f"Should reject {bad_body}")
            self.assertEqual(cat, "payload")
        for good_body in (
            {"detail": "missing id"},
            {"detail": "invalid task_id format"},
            {"error": "request_id required"},
        ):
            ok, _cat, _msg = setup_manager._evaluate_bfl_fal_probe_response("bfl_flux", 422, good_body)
            self.assertTrue(ok, f"Should accept {good_body}")

    def test_zip_rejects_windows_trailing_space_dot_and_reserved_names(self) -> None:
        import zipfile

        for bad_pair in (
            {"sd-cli.exe": b"a", "sd-cli.exe ": b"b"},
            {"sd-cli.exe": b"a", "foo.dll": b"b", "foo.dll.": b"c"},
            {"sd-cli.exe": b"a", "CON": b"b"},
            {"sd-cli.exe": b"a", "COM1.txt": b"b"},
            {"sd-cli.exe": b"a", "nul.dll": b"b"},
        ):
            with tempfile.TemporaryDirectory() as tmp:
                zp = Path(tmp) / "bad.zip"
                with zipfile.ZipFile(zp, "w") as zf:
                    for name, data in bad_pair.items():
                        zf.writestr(name, data)
                with self.assertRaises(ValueError, msg=f"sdcpp should reject {bad_pair.keys()}"):
                    setup_manager._extract_sdcpp_zip_safe(zp, Path(tmp) / "out")

        for bad_ff in (
            {"ffmpeg.exe": b"a", "ffmpeg.exe ": b"b"},
            {"ffmpeg.exe": b"a", "foo.dll": b"b", "foo.dll.": b"c"},
            {"ffmpeg.exe": b"a", "PRN.dll": b"b"},
        ):
            with tempfile.TemporaryDirectory() as tmp:
                zp = Path(tmp) / "bad_ff.zip"
                with zipfile.ZipFile(zp, "w") as zf:
                    for name, data in bad_ff.items():
                        zf.writestr(name, data)
                with self.assertRaises(ValueError, msg=f"ffmpeg should reject {bad_ff.keys()}"):
                    setup_manager._extract_ffmpeg_zip_safe(zp, Path(tmp) / "out")

    def test_probe_query_key_replace_empty_model_cap20_and_models_html_fallback(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        import urllib.parse

        seen_paths: list[str] = []

        class _H(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                seen_paths.append(self.path)
                sp = urllib.parse.urlsplit(self.path)
                if sp.path == "/v1/models":
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"not found"}')
                    return
                if sp.path == "/models":
                    if self.headers.get("X-Case") == "html":
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html")
                        self.end_headers()
                        self.wfile.write(b"<!doctype html><html><body>Login</body></html>")
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"data":[{"id":"gpt-image-1"}]}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"data":[{"id":"gpt-image-1"}]}')

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            # 1. Replace existing ?key= rather than duplicating
            setup_manager.test_cloud_connection(
                f"{base}/v1/ok?key=oldKey1234",
                "newKey5678",
                auth_mode="query_key",
                exact_url=True,
            )
            last_q = urllib.parse.parse_qs(urllib.parse.urlsplit(seen_paths[-1]).query)
            self.assertEqual(last_q.get("key"), ["newKey5678"])

            # 2. /v1/models 404 -> /models 200 HTML reports HTML error instead of 404
            html_fb = setup_manager.list_cloud_models(
                f"{base}/v1",
                "sk-html-test",
                custom_headers={"X-Case": "html"},
            )
            self.assertFalse(html_fb["ok"])
            self.assertEqual(html_fb["status_code"], 200)
            self.assertIn("HTML", html_fb["message"])

            # 3. list_cloud_models clean_model="" must not show empty quotes “”
            lm = setup_manager.list_cloud_models(f"{base}/v1", "sk-lm-test")
            self.assertTrue(lm["ok"])
            self.assertNotIn("“”", lm["message"])

            # 4. check_all_keys=True with 25 keys notes cap of 20
            keys_25 = ",".join(f"sk-cap-{i:02d}-abcd" for i in range(25))
            cap_res = setup_manager.test_cloud_connection(
                f"{base}/v1",
                keys_25,
                check_all_keys=True,
            )
            self.assertEqual(cap_res["key_count"], 25)
            self.assertIn("25", cap_res["message"])
            self.assertIn("20", cap_res["message"])
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_storage_trash_atomic_rollback_corrupt_ts_and_dup_id(self) -> None:
        from app.presets_loader import load_presets
        from app.storage import StudioStorage

        presets = load_presets(Path(__file__).resolve().parent.parent)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            st = StudioStorage(Path(__file__).resolve().parent.parent, presets, data_dir=data_dir)
            sess = st.list_sessions()[0]
            sid = sess["id"]
            rid = sess["runs"][1]["id"]
            wid = sess["runs"][1]["items"][0]["id"]
            orig_item = dict(sess["runs"][1]["items"][0])

            # 1. delete_works rollback when second write (sessions.json) fails
            real_write = st._atomic_write_json

            def _fail_sessions(path, payload):
                if path == st._sessions_file:
                    raise OSError("disk full")
                return real_write(path, payload)

            with mock.patch.object(st, "_atomic_write_json", side_effect=_fail_sessions):
                with self.assertRaises(OSError):
                    st.delete_works([wid])
            self.assertEqual(st.list_trash_items(), [])
            self.assertEqual(json.loads(st._trash_file.read_text(encoding="utf-8")) if st._trash_file.is_file() else [], [])

            # 2. Normal soft delete, then restore rollback when trash.json fails
            removed, _ = st.delete_works([wid])
            self.assertEqual(removed, 1)
            tr_id = st.list_trash_items()[0]["id"]

            def _fail_trash(path, payload):
                if path == st._trash_file:
                    raise OSError("readonly trash")
                return real_write(path, payload)

            with mock.patch.object(st, "_atomic_write_json", side_effect=_fail_trash):
                with self.assertRaises(OSError):
                    st.restore_trash_item(tr_id)
            disk_sessions = json.loads(st._sessions_file.read_text(encoding="utf-8"))
            disk_ids = [it["id"] for s in disk_sessions for r in s["runs"] for it in r["items"]]
            self.assertNotIn(wid, disk_ids)

            # 3. Same-ID different-content restore preserves BOTH versions with a new ID
            new_ver = dict(orig_item, label="新版覆盖测试")
            st.append_item_to_run(sid, rid, new_ver)
            restored = st.restore_trash_item(tr_id)
            self.assertEqual(restored["restoredCount"], 1)
            cur_items = [it for s in st.list_sessions() if s["id"] == sid for r in s["runs"] if r["id"] == rid for it in r["items"]]
            labels = {it["label"] for it in cur_items}
            self.assertIn("新版覆盖测试", labels)
            self.assertIn(orig_item["label"], labels)
            self.assertEqual(len({it["id"] for it in cur_items}), len(cur_items))

            # 4. Corrupt deletedAt / NaN expiresAt never crash and expire cleanly
            corrupt_trash = [
                {"id": "tr_bad_ts", "kind": "work", "deletedAt": "notanumber", "expiresAt": float("nan"), "items": []}
            ]
            # Write raw NaN via text to simulate corrupted file
            st._trash = corrupt_trash
            listed = st.list_trash_items()
            self.assertEqual(len(listed), 1)
            with mock.patch.object(st, "_atomic_write_json", wraps=real_write):
                purged = st.prune_expired_trash()
            self.assertEqual(purged, 1)

            # 5. Startup dedup reconciliation removes exact duplicate trash item already in sessions.json
            dup_trash = [
                {
                    "id": "tr_dup_exact",
                    "kind": "work",
                    "deletedAt": time.time(),
                    "expiresAt": time.time() + 3600,
                    "sessionId": sid,
                    "runId": rid,
                    "items": [new_ver],
                    "mediaUrls": [],
                }
            ]
            st._trash_file.write_text(json.dumps(dup_trash, ensure_ascii=False), encoding="utf-8")
            st2 = StudioStorage(Path(__file__).resolve().parent.parent, presets, data_dir=data_dir)
            self.assertEqual(st2.list_trash_items(), [])

    def test_storage_video_backup_key_quarantine_headers_and_body_guard(self) -> None:
        from app.logging_setup import redact_text
        from app.presets_loader import load_presets
        from app.storage import StudioStorage

        presets = load_presets(Path(__file__).resolve().parent.parent)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            st = StudioStorage(Path(__file__).resolve().parent.parent, presets, data_dir=data_dir)

            # 1. video_backup_api_key save/mask/redact/clear/domain-switch clear
            pub = st.update_settings({
                "cloud_api_base": "https://a.example.com/v1",
                "cloud_custom_headers": {"X-Tenant": "tenant-a"},
                "video_api_base": "https://va.example.com/api/v1",
                "video_custom_headers": {"X-Tenant": "vtenant-a"},
                "video_backup_base": "https://vb.example.com/api/v1",
                "video_backup_api_key": "sk-vbackup-secret-123456",
            })
            self.assertTrue(pub["video_backup_api_key_set"])
            self.assertEqual(pub["video_backup_api_key_masked"], "****3456")
            self.assertNotIn("video_backup_api_key", pub)
            self.assertNotIn("sk-vbackup-secret-123456", redact_text("leak sk-vbackup-secret-123456"))

            # Switching primary domain while echoing unchanged headers clears stale tenant headers + backup key
            sw = st.update_settings({
                "cloud_api_base": "https://other-c.example.com/v1",
                "cloud_custom_headers": {"X-Tenant": "tenant-a"},
                "video_api_base": "https://other-v.example.com/api/v1",
                "video_custom_headers": {"X-Tenant": "vtenant-a"},
            })
            self.assertEqual(sw["cloud_custom_headers"], {})
            self.assertEqual(sw["video_custom_headers"], {})
            self.assertFalse(sw["video_backup_api_key_set"])
            self.assertEqual(sw["video_backup_base"], "")

            # Re-set and explicitly clear video_backup_api_key
            st.update_settings({"video_backup_base": "https://vb2.example.com/api/v1", "video_backup_api_key": "sk-vbackup-222222"})
            clr = st.update_settings({"clear_video_backup_api_key": True})
            self.assertFalse(clr["video_backup_api_key_set"])

            # 2. _PROTECTED_CUSTOM_BODY_KEYS rejects image_url & callback_url
            for bad_key in ("image_url", "callback_url"):
                with self.assertRaises(ValueError):
                    st.update_settings({"cloud_custom_body": {bad_key: "https://evil.example.com"}})

            # 3. Malformed cloud_video_jobs.json quarantined ONCE (not re-appended on restart)
            jobs_file = data_dir / "cloud_video_jobs.json"
            q_file = data_dir / "cloud_video_jobs_quarantine.json"
            jobs_file.write_text('[{"bad":"no-job-id"}]', encoding="utf-8")
            StudioStorage(Path(__file__).resolve().parent.parent, presets, data_dir=data_dir)
            StudioStorage(Path(__file__).resolve().parent.parent, presets, data_dir=data_dir)
            q_data = json.loads(q_file.read_text(encoding="utf-8"))
            self.assertEqual(len(q_data), 1)

            # 4. NAIWA_SDCPP_BACKEND reflected in get_internal_settings()
            with mock.patch.dict(os.environ, {"NAIWA_SDCPP_BACKEND": "Vulkan0"}, clear=False):
                self.assertEqual(st.get_internal_settings()["local_sdcpp_backend"], "Vulkan0")

    def test_up04_up05_on_complete_callbacks_and_unified_busy_error(self) -> None:
        import subprocess
        import sys
        import zipfile

        tmp_path = Path(self._tmp.name)
        seen_events: list[tuple[str, dict]] = []

        def _capture(status: dict) -> None:
            # Must NOT deadlock on self._lock when callback reads get_status()
            live = runner.get_status()
            seen_events.append((str(live.get("engine")), live))

        runner = setup_manager.LocalSetupRunner(on_complete=_capture)

        # 1. qil _run completion invokes on_complete outside lock with accurate snapshot fields
        models_qil = tmp_path / "up04_qil_models"
        runtime_qil = tmp_path / "up04_qil_runtime"
        ok_script = tmp_path / "ok_qil.py"
        ok_script.write_text("import sys; print('✓ ready. ok', flush=True)\n", encoding="utf-8")
        orig_popen = subprocess.Popen
        with mock.patch.object(setup_manager.subprocess, "Popen", side_effect=lambda cmd, **kw: orig_popen([sys.executable, str(ok_script)], **kw)):
            runner.start(tmp_path / "qil.exe", models_dir=str(models_qil), runtime_dir=str(runtime_qil))
            if runner._thread is not None:
                runner._thread.join(timeout=5.0)
        self.assertEqual(runner.get_status()["status"], "completed", runner.get_status())
        self.assertEqual(len(seen_events), 1)
        eng, st_qil = seen_events[-1]
        self.assertEqual(eng, "qil")
        self.assertEqual(st_qil["status"], "completed")
        self.assertEqual(st_qil["modelsDir"], str(models_qil))
        self.assertEqual(st_qil["runtimeDir"], str(runtime_qil))
        self.assertEqual(st_qil["sdcppPath"], "")
        self.assertEqual(st_qil["ffmpegPath"], "")

        # 2. sdcpp _run_sdcpp completion invokes on_complete even when callback raises
        sd_exe = tmp_path / "sd-cli.exe"
        sd_exe.write_bytes(b"MZ")
        models_sd = tmp_path / "up04_sd_models"
        sd_dir = tmp_path / "up04_sd_dir"
        boom_events: list[dict] = []

        def _boom(status: dict) -> None:
            boom_events.append(dict(status))
            raise RuntimeError("callback boom")

        runner_sd = setup_manager.LocalSetupRunner(on_complete=_boom)
        with mock.patch.object(runner_sd, "_download_file_resumable", return_value=None):
            with runner_sd._lock:
                runner_sd._state["running"] = True
                runner_sd._state["engine"] = "sdcpp"
                runner_sd._state["modelsDir"] = str(models_sd)
                runner_sd._state["runtimeDir"] = str(sd_dir)
                runner_sd._state["sdcppPath"] = str(sd_exe)
            runner_sd._run_sdcpp([], models_sd, sd_dir, "mirror", sd_exe, None, None)
        st_sd = runner_sd.get_status()
        self.assertEqual(st_sd["status"], "completed")
        self.assertEqual(st_sd["engine"], "sdcpp")
        self.assertEqual(st_sd["modelsDir"], str(models_sd))
        self.assertEqual(st_sd["runtimeDir"], str(sd_dir))
        self.assertEqual(st_sd["sdcppPath"], str(sd_exe))
        self.assertEqual(st_sd["ffmpegPath"], "")
        self.assertEqual(len(boom_events), 1)

        # 3. ffmpeg _run_ffmpeg completion invokes on_complete with accurate ffmpegPath/runtimeDir
        ff_dir = tmp_path / "up04_ffmpeg"
        ff_dir.mkdir()
        ff_zip = ff_dir / "ffmpeg-lgpl-download.zip"
        with zipfile.ZipFile(ff_zip, "w") as zf:
            zf.writestr("bin/ffmpeg.exe", b"MZ-FF")
        ff_events: list[dict] = []
        runner_ff = setup_manager.LocalSetupRunner(on_complete=lambda s: ff_events.append(dict(s)))

        def _write_fake_ff(_url, dest_path, **_kw):
            with zipfile.ZipFile(dest_path, "w") as zf:
                zf.writestr("bin/ffmpeg.exe", b"MZ-FF")

        with mock.patch.object(runner_ff, "_download_file_resumable", side_effect=_write_fake_ff):
            with runner_ff._lock:
                runner_ff._state["running"] = True
                runner_ff._state["engine"] = "ffmpeg"
            runner_ff._run_ffmpeg(ff_dir, "http://127.0.0.1/ff.zip", used_override=True)
        self.assertEqual(len(ff_events), 1)
        self.assertEqual(ff_events[0]["engine"], "ffmpeg")
        self.assertEqual(ff_events[0]["runtimeDir"], str(ff_dir))
        self.assertEqual(ff_events[0]["modelsDir"], "")
        self.assertEqual(ff_events[0]["sdcppPath"], "")
        self.assertTrue(ff_events[0]["ffmpegPath"].endswith("ffmpeg.exe"))

        # 4. UP-05: start / start_sdcpp / start_ffmpeg return unified busy error message
        busy_runner = setup_manager.LocalSetupRunner()
        with busy_runner._lock:
            busy_runner._state["running"] = True
        expected_msg = "已有本地组件安装任务正在运行，请等待完成或先取消"
        with self.assertRaises(ValueError) as ctx1:
            busy_runner.start(tmp_path / "qil.exe", models_dir=str(tmp_path / "m1"))
        self.assertEqual(str(ctx1.exception), expected_msg)
        with self.assertRaises(ValueError) as ctx2:
            busy_runner.start_sdcpp(install_dir=str(tmp_path / "s1"), existing_sdcpp=sd_exe)
        self.assertEqual(str(ctx2.exception), expected_msg)
        with self.assertRaises(ValueError) as ctx3:
            busy_runner.start_ffmpeg(install_dir=str(tmp_path / "f1"), zip_url_override="http://127.0.0.1/ff.zip")
        self.assertEqual(str(ctx3.exception), expected_msg)

    def test_up31_url_query_key_optional_and_inspect_environment(self) -> None:
        from app import cloud_http

        # 1. Shared extract_url_query_secrets ignores masked placeholders and blank values
        self.assertEqual(
            cloud_http.extract_url_query_secrets("https://example.com/v1?key=RealKey123"),
            (["RealKey123"], True),
        )
        self.assertEqual(
            cloud_http.extract_url_query_secrets("https://example.com/v1?api_key=RealKey456"),
            (["RealKey456"], True),
        )
        self.assertEqual(
            cloud_http.extract_url_query_secrets("https://example.com/v1?apikey=RealKey789"),
            (["RealKey789"], True),
        )
        self.assertEqual(
            cloud_http.extract_url_query_secrets("https://example.com/v1?key=****1234"),
            ([], False),
        )
        self.assertEqual(
            cloud_http.extract_url_query_secrets("https://example.com/v1?key=***"),
            ([], False),
        )
        self.assertEqual(
            cloud_http.extract_url_query_secrets("https://example.com/v1?token=NonCredTok"),
            (["NonCredTok"], False),
        )
        self.assertEqual(
            setup_manager._extract_url_query_secrets("https://example.com/v1?key=RealKey123"),
            cloud_http.extract_url_query_secrets("https://example.com/v1?key=RealKey123"),
        )

        # 2. is_cloud_key_optional & is_video_key_optional accept valid URL query keys only
        self.assertTrue(cloud_http.is_cloud_key_optional("https://generativelanguage.googleapis.com/v1beta?key=AIzaReal123", "gemini-2.5-flash-image"))
        self.assertFalse(cloud_http.is_cloud_key_optional("https://generativelanguage.googleapis.com/v1beta?key=****1234", "gemini-2.5-flash-image"))
        self.assertTrue(cloud_http.is_video_key_optional("auto", "https://relay-vid.example.com/api/v1?key=vidReal123"))
        self.assertFalse(cloud_http.is_video_key_optional("auto", "https://relay-vid.example.com/api/v1?key=****1234"))
        self.assertFalse(cloud_http.is_video_key_optional("auto", "https://relay-vid.example.com/api/v1"))
        self.assertTrue(cloud_http.is_video_key_optional("none"))

        # 3. inspect_environment marks cloud_configured / video_configured True for valid ?key= URLs
        no_nv = {"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0, "driver_version": None, "vendor": None}
        with (
            mock.patch.object(setup_manager, "_detect_gpu", return_value=no_nv),
            mock.patch.object(setup_manager, "_detect_non_nvidia_gpus", return_value=[]),
            mock.patch.object(setup_manager, "find_qil_executable", return_value=None),
            mock.patch.object(setup_manager, "find_sdcpp_executable", return_value=None),
        ):
            env_ok = setup_manager.inspect_environment(
                REPO_ROOT,
                settings={
                    "cloud_api_base": "https://generativelanguage.googleapis.com/v1beta?key=AIzaReal123",
                    "cloud_api_key": "",
                    "video_api_base": "https://relay-vid.example.com/api/v1?api_key=vkReal123",
                    "video_api_key": "",
                },
                data_dir=self.data_dir,
            )
            self.assertTrue(env_ok["cloud_configured"])
            self.assertTrue(env_ok["video_configured"])

            env_masked = setup_manager.inspect_environment(
                REPO_ROOT,
                settings={
                    "cloud_api_base": "https://generativelanguage.googleapis.com/v1beta?key=****1234",
                    "cloud_api_key": "",
                    "video_api_base": "https://relay-vid.example.com/api/v1?key=***",
                    "video_api_key": "",
                },
                data_dir=self.data_dir,
            )
            self.assertFalse(env_masked["cloud_configured"])
            self.assertFalse(env_masked["video_configured"])


if __name__ == "__main__":
    unittest.main()

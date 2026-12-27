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

        # Health endpoint exposes synced v0.1.2 version; demo channel rejected; legacy settings.json sanitized
        health = requests.get(f"{self.base}/api/health", timeout=5).json()
        self.assertEqual(health["version"], "0.1.2")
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
            mock.patch("app.backends._resolve_safe_public_ips", return_value=["93.184.216.34"]),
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
            mock.patch("app.backends._resolve_safe_public_ips", return_value=["93.184.216.34"]),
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
            mock.patch("app.backends._resolve_safe_public_ips", return_value=["93.184.216.34"]),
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
            mock.patch("app.backends._resolve_safe_public_ips", return_value=["93.184.216.34"]),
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
            mock.patch("app.backends._resolve_safe_public_ips", return_value=["93.184.216.34"]),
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
            mock.patch("app.backends._resolve_safe_public_ips", return_value=["93.184.216.34"]),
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
            p = orig_popen([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)
            spawned.append(p)
            return p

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


if __name__ == "__main__":
    unittest.main()

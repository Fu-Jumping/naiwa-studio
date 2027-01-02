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
from typing import Any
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
        from app import logging_setup

        with logging_setup._LOCK:
            orig_secrets = set(logging_setup._SECRETS)

        def _restore_secrets() -> None:
            with logging_setup._LOCK:
                logging_setup._SECRETS.clear()
                logging_setup._SECRETS.update(orig_secrets)

        self.addCleanup(_restore_secrets)
        self.addCleanup(lambda: setattr(_MockCloudAPIHandler, "mode", "ok"))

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
            mock.patch.object(setup_manager, "find_sdcpp_executable", return_value=None),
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
            mock.patch.object(setup_manager, "find_sdcpp_executable", return_value=None),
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
        try:
            with mock.patch.object(setup_manager.subprocess, "Popen", side_effect=_redirect_popen):
                runner.start(Path(self._tmp.name) / "qil.exe", models_dir=str(models_dst))
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    st = runner.get_status()
                    if st["status"] in ("completed", "failed", "cancelled"):
                        break
                    time.sleep(0.05)
        finally:
            runner.shutdown(timeout=2.0)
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

        stub_sdcpp_specs = {
            k: {**v, "expected_bytes": 3}
            for k, v in setup_manager.SDCPP_MODEL_FILES.items()
        }
        sdcpp_spec_patch = mock.patch.dict(setup_manager.SDCPP_MODEL_FILES, stub_sdcpp_specs)
        sdcpp_spec_patch.start()
        self.addCleanup(sdcpp_spec_patch.stop)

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
        runner: setup_manager.LocalSetupRunner | None = None
        cancel_runner: setup_manager.LocalSetupRunner | None = None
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

            # Cancellation sub-case: cancelling a running install exits cleanly with status="cancelled"
            cancel_root = tmp_path / "sdcpp_cancel"
            cancel_runner = setup_manager.LocalSetupRunner()
            entered = threading.Event()

            def _slow_dl(*_args: object, **_kwargs: object) -> None:
                entered.set()
                cancel_runner._cancel.wait(timeout=5.0)
                if cancel_runner._cancel.is_set():
                    raise InterruptedError("cancelled")

            with mock.patch.object(cancel_runner, "_download_file_resumable", side_effect=_slow_dl):
                cancel_runner.start_sdcpp(
                    install_dir=str(cancel_root),
                    source="mirror",
                    speed="turbo",
                    zip_url_override=f"http://127.0.0.1:{dl_port}/sd-cli.zip",
                    zip_expected_bytes=len(zip_bytes),
                )
                self.assertTrue(entered.wait(timeout=2.0))
                self.assertTrue(cancel_runner.cancel())
                deadline_c = time.time() + 4.0
                while time.time() < deadline_c:
                    if cancel_runner.get_status()["status"] in ("completed", "failed", "cancelled"):
                        break
                    time.sleep(0.02)
            self.assertEqual(cancel_runner.get_status()["status"], "cancelled")

            # Zip Slip archive must be rejected cleanly
            bad_zip = tmp_path / "evil.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.exe", b"BAD")
            with self.assertRaises(ValueError):
                setup_manager._extract_sdcpp_zip_safe(bad_zip, tmp_path / "extract_bad")
        finally:
            if runner is not None:
                runner.shutdown(timeout=2.0)
            if cancel_runner is not None:
                cancel_runner.shutdown(timeout=2.0)
            dl_srv.shutdown()
            dl_srv.server_close()
            dl_thread.join(timeout=2.0)

    def test_stage2_bc01_bc02_bc10_bc12_setup_security_and_cleanup(self) -> None:
        import hashlib
        import subprocess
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
        parent_kw: dict = {"start_new_session": True} if os.name != "nt" else {}
        parent = subprocess.Popen([sys.executable, "-c", parent_code], **parent_kw)
        gc_pid = None
        try:
            wait_dl = time.time() + 4.0
            while time.time() < wait_dl and not pid_file.exists():
                time.sleep(0.05)
            self.assertTrue(pid_file.exists(), "grandchild pid file not created in time")
            gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
            setup_manager.LocalSetupRunner._terminate_proc(parent)
            poll_dl = time.time() + 2.5
            while time.time() < poll_dl and parent.poll() is None:
                time.sleep(0.03)
            self.assertIsNotNone(parent.poll())
            if os.name == "nt":
                gc_gone = False
                gc_dl = time.time() + 2.5
                while time.time() < gc_dl:
                    chk = subprocess.run(["tasklist", "/FI", f"PID eq {gc_pid}"], capture_output=True)
                    chk_out = chk.stdout.decode("mbcs", errors="replace")
                    if str(gc_pid) not in chk_out:
                        gc_gone = True
                        break
                    time.sleep(0.05)
                self.assertTrue(gc_gone, f"grandchild pid {gc_pid} still alive")
            else:
                with self.assertRaises(ProcessLookupError):
                    os.kill(gc_pid, 0)
        finally:
            if parent.poll() is None:
                try:
                    setup_manager.LocalSetupRunner._terminate_proc(parent)
                except OSError:
                    pass
            try:
                parent.wait(timeout=3.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if gc_pid:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/PID", str(gc_pid)], capture_output=True)
                else:
                    try:
                        os.kill(gc_pid, 9)
                    except OSError:
                        pass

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

        # R5-002: dashscope_image 400/404 probes inspect error messages for auth errors, route mismatch, and word-boundary task IDs
        for code, auth_body in (
            (400, {"code": "InvalidParameter", "message": "Invalid API-key provided"}),
            (400, {"code": "InvalidParameter", "message": "API key required"}),
            (400, {"code": "InvalidParameter", "msg": "Invalid API-key"}),
            (400, {"code": "InvalidParameter", "error": {"message": "Invalid API-key provided"}}),
            (400, {"code": "InvalidParameter", "message": "Missing API-key"}),
            (404, {"code": "TaskNotFound", "message": "Invalid API-key provided"}),
        ):
            raw_b = json.dumps(auth_body).encode("utf-8")
            fake_r = mock.MagicMock(status_code=code, headers={}, content=raw_b, _content=raw_b, _naiwa_decoded=True)
            with mock.patch("app.backends._safe_http_request", return_value=fake_r):
                res_ds = setup_manager._single_key_cloud_probe(
                    clean_base="https://dashscope.aliyuncs.com",
                    probe_url="https://dashscope.aliyuncs.com/api/v1/tasks/00000000-0000-0000-0000-000000000000",
                    clean_model="wanx2.1-t2i-turbo",
                    eff_proto="dashscope_image",
                    raw_auth="bearer",
                    key_optional=False,
                    has_query_key=False,
                    probe_key="sk-ds-bad-12345",
                    all_secrets=("sk-ds-bad-12345",),
                    safe_ips=["93.184.216.34"],
                    allow_loopback=False,
                    allow_private_lan=False,
                    is_exact=False,
                    custom_headers=None,
                    max_bytes=1024 * 1024,
                    max_pages=1,
                )
            self.assertFalse(res_ds["ok"], f"R5-002 should reject auth error {auth_body}: {res_ds}")
            self.assertEqual(res_ds["error_category"], "auth", f"R5-002 expected auth category for {auth_body}: {res_ds}")

        for code, route_body in (
            (404, {"code": "ResourceNotFound", "message": "404 Not Found: route /api/v1/tasks does not exist"}),
            (404, {"code": "ResourceNotFound", "detail": "endpoint not found"}),
            (404, {"code": "ResourceNotFound"}),
            (400, {"code": "InvalidParameter", "message": "unsupported parameter width"}),
        ):
            raw_b = json.dumps(route_body).encode("utf-8")
            fake_r = mock.MagicMock(status_code=code, headers={}, content=raw_b, _content=raw_b, _naiwa_decoded=True)
            with mock.patch("app.backends._safe_http_request", return_value=fake_r):
                res_ds = setup_manager._single_key_cloud_probe(
                    clean_base="https://dashscope.aliyuncs.com",
                    probe_url="https://dashscope.aliyuncs.com/api/v1/tasks/00000000-0000-0000-0000-000000000000",
                    clean_model="wanx2.1-t2i-turbo",
                    eff_proto="dashscope_image",
                    raw_auth="bearer",
                    key_optional=False,
                    has_query_key=False,
                    probe_key="sk-ds-good-12345",
                    all_secrets=("sk-ds-good-12345",),
                    safe_ips=["93.184.216.34"],
                    allow_loopback=False,
                    allow_private_lan=False,
                    is_exact=False,
                    custom_headers=None,
                    max_bytes=1024 * 1024,
                    max_pages=1,
                )
            self.assertFalse(res_ds["ok"], f"R5-002 should reject route/generic error {route_body}: {res_ds}")
            self.assertEqual(res_ds["error_category"], "payload")

        for code, ok_body in (
            (404, {"code": "TaskNotFound", "message": "Task not found."}),
            (400, {"code": "InvalidTaskId", "message": "Invalid id"}),
            (400, {"code": "InvalidParameter.TaskId", "message": "Invalid"}),
            (400, {"code": "InvalidParameter", "message": "Invalid task_id format"}),
            (404, {"code": "ResourceNotFound", "message": "Task 00000000-0000-0000-0000-000000000000 not found"}),
            (400, {"code": "InvalidParameter", "message": "无效的任务ID"}),
        ):
            raw_b = json.dumps(ok_body).encode("utf-8")
            fake_r = mock.MagicMock(status_code=code, headers={}, content=raw_b, _content=raw_b, _naiwa_decoded=True)
            with mock.patch("app.backends._safe_http_request", return_value=fake_r):
                res_ds = setup_manager._single_key_cloud_probe(
                    clean_base="https://dashscope.aliyuncs.com",
                    probe_url="https://dashscope.aliyuncs.com/api/v1/tasks/00000000-0000-0000-0000-000000000000",
                    clean_model="wanx2.1-t2i-turbo",
                    eff_proto="dashscope_image",
                    raw_auth="bearer",
                    key_optional=False,
                    has_query_key=False,
                    probe_key="sk-ds-good-12345",
                    all_secrets=("sk-ds-good-12345",),
                    safe_ips=["93.184.216.34"],
                    allow_loopback=False,
                    allow_private_lan=False,
                    is_exact=False,
                    custom_headers=None,
                    max_bytes=1024 * 1024,
                    max_pages=1,
                )
            self.assertTrue(res_ds["ok"], f"R5-002 should accept task probe error {ok_body}: {res_ds}")
            self.assertIn("百炼生图接口连通成功", res_ds["message"])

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

            # 4. Raw NaN JSON on disk and non-numeric timestamps are pruned cleanly on reload
            raw_nan_trash = (
                '[{"id":"tr_bad_ts","kind":"work","deletedAt":"notanumber","expiresAt":NaN,"items":[]}]'
            )
            st._trash_file.write_text(raw_nan_trash, encoding="utf-8")
            st_nan = StudioStorage(Path(__file__).resolve().parent.parent, presets, data_dir=data_dir)
            self.assertEqual(st_nan.list_trash_items(), [])
            self.assertNotIn("NaN", st_nan._trash_file.read_text(encoding="utf-8"))
            st_nan._trash_file.write_text(
                '[{"id":"tr_bad_ts","kind":"work","deletedAt":"notanumber","expiresAt":"bad","items":[]}]',
                encoding="utf-8",
            )
            st_bad_ts = StudioStorage(Path(__file__).resolve().parent.parent, presets, data_dir=data_dir)
            self.assertEqual(st_bad_ts.list_trash_items(), [])
            st = st_bad_ts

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
        seen_events: list[tuple[str, dict, bool]] = []

        def _capture(status: dict) -> None:
            # Must NOT deadlock on self._lock when callback reads get_status(),
            # and running must still be True until callback returns (R1-283).
            live = runner.get_status()
            seen_events.append((str(status.get("engine")), dict(status), bool(live.get("running"))))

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
        eng, st_qil, was_still_running = seen_events[-1]
        self.assertTrue(was_still_running)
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

    def test_audit_fixes_setup_and_storage_edge_cases(self) -> None:
        from app.presets_loader import load_presets
        from app.storage import StudioStorage

        # 1. _parse_float_safe rejects NaN / Inf / negative
        self.assertEqual(setup_manager._parse_float_safe("NaN"), 0.0)
        self.assertEqual(setup_manager._parse_float_safe("inf"), 0.0)
        self.assertEqual(setup_manager._parse_float_safe("-inf"), 0.0)
        self.assertEqual(setup_manager._parse_float_safe("-12.5"), 0.0)
        self.assertEqual(setup_manager._parse_float_safe("8192"), 8192.0)

        # 2. _detect_non_nvidia_gpus falls back to powershell & catches 0xFFF00000 WMI 4 GB cap
        wmi_rows = [
            {"Name": "AMD Radeon RX 7800 XT", "AdapterRAM": 4293918720, "DriverVersion": "31.0.1"},
            {"Name": "Intel(R) Arc(TM) A770", "AdapterRAM": True, "DriverVersion": "31.0.2"},
        ]

        def _which_only_ps(name: str) -> str | None:
            return r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" if name == "powershell" else None

        with (
            mock.patch.object(setup_manager.platform, "system", return_value="Windows"),
            mock.patch.object(setup_manager.shutil, "which", side_effect=_which_only_ps),
            mock.patch.object(
                setup_manager.subprocess,
                "run",
                return_value=mock.Mock(returncode=0, stdout=json.dumps(wmi_rows)),
            ) as m_run,
        ):
            gpus = setup_manager._detect_non_nvidia_gpus()
        self.assertEqual(len(gpus), 2)
        self.assertTrue(gpus[0]["vram_capped_4gb"])
        self.assertEqual(gpus[1]["vram_gb"], 0.0)
        self.assertEqual(m_run.call_args.kwargs.get("stdin"), setup_manager.subprocess.DEVNULL)

        # 3. _download_file_resumable aborts mid-stream on oversized payload and cleans .part
        tmp_path = Path(self._tmp.name)
        dl_dir = tmp_path / "dl_cap_test"
        dl_dir.mkdir()
        dst_f = dl_dir / "tiny.bin"
        part_f = dst_f.with_suffix(".bin.part")
        chunks_yielded = {"n": 0}

        def _huge_gen(chunk_size: int = 262_144):
            for _ in range(100):
                chunks_yielded["n"] += 1
                yield b"X" * 100

        oversized_resp = mock.MagicMock()
        oversized_resp.__enter__.return_value = oversized_resp
        oversized_resp.status_code = 200
        oversized_resp.headers = {"Content-Length": "50"}
        oversized_resp.iter_content.side_effect = _huge_gen
        runner = setup_manager.LocalSetupRunner()
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=oversized_resp),
            mock.patch.object(runner._cancel, "wait", return_value=False),
        ):
            with self.assertRaises(RuntimeError) as ctx_ov:
                runner._download_file_resumable("https://cdn.example.com/tiny.bin", dst_f, 50, "tiny", 0, 100, dl_dir)
        self.assertIn("上限", str(ctx_ov.exception))
        self.assertFalse(part_f.exists())
        self.assertFalse(dst_f.exists())
        # Must abort on 1st oversized chunk per attempt (<= 6 attempts * 1 chunk = 6, never 600!)
        self.assertLessEqual(chunks_yielded["n"], 6)

        # 4. StudioStorage UTF-8 BOM load, key validation (spaces/length/empty-after-sanitize), ADS & symlink confinement
        presets = load_presets(REPO_ROOT)
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "sd"
            d.mkdir(parents=True)
            (d / "settings.json").write_bytes("\ufeff{\"cloud_model\": \"bom-model-ok\"}".encode("utf-8"))
            st = StudioStorage(REPO_ROOT, presets, data_dir=d)
            self.assertEqual(st.get_internal_settings()["cloud_model"], "bom-model-ok")
            self.assertEqual(list(d.glob("settings.json.corrupt.*.bak")), [])

            st.update_settings({"cloud_api_key": "sk-keep-me-12345678"})
            with self.assertRaises(ValueError):
                st.update_settings({"cloud_api_key": "sk-has space-1234"})
            with self.assertRaises(ValueError):
                st.update_settings({"cloud_api_key": "sk-" + "a" * 5000})
            # Zero-width/delimiter-only input sanitizes to empty and MUST NOT wipe saved key
            st.update_settings({"cloud_api_key": "\u200b\u3000,,,"})
            self.assertEqual(st.get_internal_settings()["cloud_api_key"], "sk-keep-me-12345678")

            # NTFS ADS colon and cross-subdir symlink blocked in resolve_media_url
            out_png = st.outputs_dir / "real_media.png"
            out_png.write_bytes(b"\x89PNG\r\n\x1a\n")
            self.assertIsNone(st.resolve_media_url("data/outputs/real_media.png:stream"))
            sym_cross = st.tmp_dir / "cc_prev_escape.png"
            try:
                sym_cross.symlink_to(out_png)
            except OSError:
                sym_cross = None
            if sym_cross is not None:
                self.assertIsNone(st.resolve_media_url("data/tmp/cc_prev_escape.png"))

            # Long work label truncated safely in ZIP arcname
            sess = st.create_session({"title": "长名导出", "charIds": ["naiwa"]})
            sid, rid, _, _ = st.begin_run_in_session(sess["id"], {"charIds": ["naiwa"]})
            st.append_item_to_run(
                sid,
                rid,
                {"id": "w_long_label_1", "charId": "naiwa", "label": "超长标签" * 40, "image": "data/outputs/real_media.png"},
            )
            grouped, _ = st._collect_works_zip_entries(["w_long_label_1"])
            arcname = grouped[0][1][0][1]
            self.assertLessEqual(len(arcname), 70)

    def test_wave2_ntfs_junction_safety_key_scope_leak_content_range_and_zip_dedup(self) -> None:
        import subprocess
        import sys
        from app import runtime_paths
        from app.presets_loader import load_presets
        from app.storage import StudioStorage

        presets = load_presets(REPO_ROOT)

        # 1. Windows NTFS junction safety: _prune_stale_tmp_files & _remove_dir_no_follow MUST NOT delete target files!
        if os.name == "nt":
            with tempfile.TemporaryDirectory() as td:
                victim_dir = Path(td) / "victim_outside"
                victim_dir.mkdir()
                victim_file = victim_dir / "precious.png"
                victim_file.write_bytes(b"\x89PNG\r\n\x1a\nPRECIOUS")
                st = StudioStorage(REPO_ROOT, presets, data_dir=Path(td) / "studio_data")
                junc_tmp = st.tmp_dir / "stale_junc"
                junc_out = st.outputs_dir / "junc_sub"
                try:
                    subprocess.run(["cmd", "/c", "mklink", "/J", str(junc_tmp), str(victim_dir)], check=True, capture_output=True)
                    subprocess.run(["cmd", "/c", "mklink", "/J", str(junc_out), str(victim_dir)], check=True, capture_output=True)
                    # resolve_media_url must block traversal through NTFS junction
                    self.assertIsNone(st.resolve_media_url("data/outputs/junc_sub/precious.png"))
                    # _remove_dir_no_follow and _prune_stale_tmp_files must remove junction ONLY, never victim files
                    st._remove_dir_no_follow(junc_tmp)
                    self.assertFalse(junc_tmp.exists())
                    self.assertTrue(victim_file.is_file())
                    self.assertEqual(victim_file.read_bytes(), b"\x89PNG\r\n\x1a\nPRECIOUS")
                finally:
                    for jp in (junc_tmp, junc_out):
                        if jp.exists():
                            subprocess.run(["cmd", "/c", "rmdir", str(jp)], check=False, capture_output=True)

        # 2. Cross-host key leak prevention when new key sanitizes to empty ("Bearer ", "\u200b,,,") or masked ("Bearer ***")
        with tempfile.TemporaryDirectory() as td:
            st = StudioStorage(REPO_ROOT, presets, data_dir=Path(td) / "sd_keys")
            st.update_settings({"cloud_api_base": "https://host-a.example/v1", "cloud_api_key": "sk-hostA-secret-9999"})
            # Same-host "Bearer ***" must NOT overwrite key with literal "***"
            st.update_settings({"cloud_api_key": "Bearer ***"})
            self.assertEqual(st.get_internal_settings()["cloud_api_key"], "sk-hostA-secret-9999")
            # Switching host with "Bearer ***" or empty-after-sanitize ("\"\"", "\u200b,,,") MUST clear old host's key (never leak sk-hostA!)
            st.update_settings({"cloud_api_base": "https://host-b.example/v1", "cloud_api_key": "Bearer ***"})
            self.assertEqual(st.get_internal_settings()["cloud_api_key"], "")

            st.update_settings({"cloud_api_base": "https://host-a.example/v1", "cloud_api_key": "sk-hostA-secret-8888"})
            st.update_settings({"cloud_api_base": "https://host-c.example/v1", "cloud_api_key": "\u200b\u3000,,,"})
            self.assertEqual(st.get_internal_settings()["cloud_api_key"], "")

            st.update_settings({"cloud_api_base": "https://host-a.example/v1", "cloud_api_key": "sk-hostA-secret-6666"})
            st.update_settings({"cloud_api_base": "https://host-d.example/v1", "cloud_api_key": '""'})
            self.assertEqual(st.get_internal_settings()["cloud_api_key"], "")

            # Video key same protection
            st.update_settings({"video_api_base": "https://v1.example/api/v1", "video_api_key": "sk-vidA-secret-7777"})
            st.update_settings({"video_api_base": "https://v2.example/api/v1", "video_api_key": "Bearer ***"})
            self.assertEqual(st.get_internal_settings()["video_api_key"], "")

            # 3. ZIP export: two works sharing 48+ char truncated slug & identical tail never collide; None label & intra-work gif dedup
            p1 = st.outputs_dir / "z1.png"
            p2 = st.outputs_dir / "z2.png"
            p3 = st.outputs_dir / "z3.gif"
            p1.write_bytes(b"PNG1")
            p2.write_bytes(b"PNG2")
            p3.write_bytes(b"GIF89a")
            sess = st.create_session({"title": "导出去重", "charIds": ["naiwa"]})
            sid, rid, _, _ = st.begin_run_in_session(sess["id"], {"charIds": ["naiwa"]})
            same_long = "相同前缀" * 20
            st.append_item_to_run(sid, rid, {"id": "w_a_123456", "charId": "naiwa", "label": same_long + "A", "image": "data/outputs/z1.png"})
            st.append_item_to_run(sid, rid, {"id": "w_b_123456", "charId": "naiwa", "label": same_long + "B", "image": "data/outputs/z2.png"})
            st.append_item_to_run(sid, rid, {"id": "wv_dup_gif", "mediaType": "video", "charId": "naiwa", "label": None, "video": "data/outputs/z3.gif", "gif": "data/outputs/z3.gif"})
            grouped, _ = st._collect_works_zip_entries(["w_a_123456", "w_b_123456", "wv_dup_gif"])
            all_names = [name for _, files in grouped for _, name in files]
            self.assertEqual(len(all_names), 4)
            self.assertEqual(len(set(n.casefold() for n in all_names)), 4)
            for nm in all_names:
                self.assertNotIn("None", nm)

        # 4. _download_file_resumable: partial 206 sub-range (bytes 5-9/15) must NOT truncate at 10 bytes when expected_bytes==0!
        tmp_path = Path(self._tmp.name)
        dl_dir = tmp_path / "dl_subrange"
        dl_dir.mkdir()
        dst_sr = dl_dir / "tool.zip"
        part_sr = dst_sr.with_suffix(".zip.part")
        val_sr = part_sr.with_suffix(".part.validator")
        part_sr.write_bytes(b"01234")
        val_sr.write_text('"etag-v1"', encoding="utf-8")

        r_chunk1 = mock.MagicMock()
        r_chunk1.__enter__.return_value = r_chunk1
        r_chunk1.status_code = 206
        r_chunk1.headers = {"Content-Range": "bytes 5-9/15", "Content-Length": "5", "ETag": '"etag-v1"'}
        r_chunk1.iter_content.return_value = [b"56789"]

        r_chunk2 = mock.MagicMock()
        r_chunk2.__enter__.return_value = r_chunk2
        r_chunk2.status_code = 206
        r_chunk2.headers = {"Content-Range": "bytes 10-14/15", "Content-Length": "5", "ETag": '"etag-v1"'}
        r_chunk2.iter_content.return_value = [b"ABCDE"]

        runner = setup_manager.LocalSetupRunner()
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", side_effect=[r_chunk1, r_chunk2]),
            mock.patch.object(runner._cancel, "wait", return_value=False),
        ):
            runner._download_file_resumable("https://cdn.example.com/tool.zip", dst_sr, 0, "tool", 0, 100, dl_dir)
        self.assertEqual(dst_sr.read_bytes(), b"0123456789ABCDE")

        # Invalid Content-Range with wildcard last byte (bytes 5-*/15) rejected
        dst_bad_cr = dl_dir / "bad_cr.bin"
        part_bad = dst_bad_cr.with_suffix(".bin.part")
        part_bad.write_bytes(b"01234")
        r_bad_cr = mock.MagicMock()
        r_bad_cr.__enter__.return_value = r_bad_cr
        r_bad_cr.status_code = 206
        r_bad_cr.headers = {"Content-Range": "bytes 5-*/15", "Content-Length": "10"}
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=r_bad_cr),
            mock.patch.object(runner._cancel, "wait", return_value=False),
        ):
            with self.assertRaises(RuntimeError) as ctx_bcr:
                runner._download_file_resumable("https://cdn.example.com/bad.bin", dst_bad_cr, 15, "bad", 0, 100, dl_dir)
        self.assertIn("Content-Range", str(ctx_bcr.exception))

        # 5. _detect_non_nvidia_gpus strips UTF-8 BOM from PowerShell 5.1 output & falls back to System32 powershell.exe
        with (
            mock.patch.object(setup_manager.platform, "system", return_value="Windows"),
            mock.patch.object(setup_manager.shutil, "which", return_value=None),
            mock.patch.object(Path, "is_file", return_value=True),
            mock.patch.object(
                setup_manager.subprocess,
                "run",
                return_value=mock.Mock(returncode=0, stdout='\ufeff[{"Name":"AMD Radeon RX 6700 XT","AdapterRAM":4293918720,"DriverVersion":"31.0"}]'),
            ),
        ):
            gpus_bom = setup_manager._detect_non_nvidia_gpus()
        self.assertEqual(len(gpus_bom), 1)
        self.assertEqual(gpus_bom[0]["vendor"], "amd")
        self.assertTrue(gpus_bom[0]["vram_capped_4gb"])

        # 6. _is_unsafe_win_filename blocks CONIN$, COM0, illegal chars & control chars
        for bad_nm in ("CONIN$.dll", "CONOUT$.txt", "COM0.dll", "LPT0.dll", "a?b.dll", "a<b.dll", "bad\nname.dll"):
            self.assertTrue(setup_manager._is_unsafe_win_filename(bad_nm), bad_nm)
        self.assertFalse(setup_manager._is_unsafe_win_filename("sd-cli.exe"))

        # 7. runtime_paths.is_frozen() handles empty/None sys._MEIPASS safely
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "_MEIPASS", "", create=True):
            self.assertFalse(runtime_paths.is_frozen())

    def test_wave3_archive_rollback_bomb_resumable_and_storage_recovery(self) -> None:
        import shutil
        import zipfile
        from app.presets_loader import load_presets
        from app.storage import StudioStorage

        tmp_path = Path(self._tmp.name)
        presets = load_presets(REPO_ROOT)

        # 1. Directory entry flood bypasses old post-skip count -> must now be rejected
        flood_zip = tmp_path / "dir_flood.zip"
        with zipfile.ZipFile(flood_zip, "w") as zf:
            for i in range(setup_manager._MAX_SDCPP_ZIP_ENTRIES + 5):
                zf.writestr(f"d{i}/", b"")
            zf.writestr("sd-cli.exe", b"MZ")
        with self.assertRaises(ValueError):
            setup_manager._extract_sdcpp_zip_safe(flood_zip, tmp_path / "flood_out")

        # 2. Backslash directory entry ("sd-cli.exe\\") skipped and never creates 0-byte fake exe
        bs_zip = tmp_path / "bs_dir.zip"
        with zipfile.ZipFile(bs_zip, "w") as zf:
            zf.writestr("sd-cli.exe\\", b"")
        with self.assertRaises(RuntimeError):
            setup_manager._extract_sdcpp_zip_safe(bs_zip, tmp_path / "bs_out")

        # 3. Zip bomb (high compression ratio & streaming total-bytes limit) rejected cleanly
        bomb_zip = tmp_path / "ratio_bomb.zip"
        with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("sd-cli.exe", b"MZ")
            zf.writestr("payload.dll", b"\x00" * (2 * 1024 * 1024))
        with self.assertRaises(ValueError):
            setup_manager._extract_sdcpp_zip_safe(bomb_zip, tmp_path / "bomb_out")

        total_cap_zip = tmp_path / "total_cap.zip"
        with zipfile.ZipFile(total_cap_zip, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("sd-cli.exe", b"MZ" + os.urandom(60_000))
            zf.writestr("part2.dll", os.urandom(60_000))
        with mock.patch.object(setup_manager, "_MAX_SDCPP_ZIP_TOTAL_BYTES", 100_000):
            with self.assertRaises(ValueError):
                setup_manager._extract_sdcpp_zip_safe(total_cap_zip, tmp_path / "total_cap_out")
        self.assertFalse((tmp_path / "total_cap_out" / "sd-cli.exe").exists())

        # 4. Atomic commit rollback: failure mid-commit leaves zero broken exe & restores prior installation
        pkg_zip = tmp_path / "pkg_rb.zip"
        with zipfile.ZipFile(pkg_zip, "w") as zf:
            zf.writestr("ffmpeg.exe", b"NEW-FFMPEG")
            zf.writestr("avcodec.dll", b"NEW-AVCODEC")
            zf.writestr("avutil.dll", b"NEW-AVUTIL")
        ff_dir = tmp_path / "ff_rb_dir"
        ff_dir.mkdir()
        (ff_dir / "ffmpeg.exe").write_bytes(b"OLD-FFMPEG")
        (ff_dir / "avcodec.dll").write_bytes(b"OLD-AVCODEC")

        real_replace = setup_manager._replace_file_with_retry
        call_n = {"n": 0}

        def _fail_on_second(src: Path, dst: Path, *, attempts: int = 8) -> None:
            if dst.parent == ff_dir.resolve() and not src.name.startswith(".") and ".rollback_bak" not in str(src):
                call_n["n"] += 1
                if call_n["n"] == 2:
                    raise PermissionError("locked dll during commit")
            real_replace(src, dst, attempts=attempts)

        with mock.patch.object(setup_manager, "_replace_file_with_retry", side_effect=_fail_on_second):
            with self.assertRaises(PermissionError):
                setup_manager._extract_ffmpeg_zip_safe(pkg_zip, ff_dir)
        # Prior files restored, new unbacked file cleaned up, no partial NEW-FFMPEG left behind!
        self.assertEqual((ff_dir / "ffmpeg.exe").read_bytes(), b"OLD-FFMPEG")
        self.assertEqual((ff_dir / "avcodec.dll").read_bytes(), b"OLD-AVCODEC")
        self.assertFalse((ff_dir / "avutil.dll").exists())

        # 5. _extract_sdcpp_zip_safe honors cancel_event
        ev_c = threading.Event()
        ev_c.set()
        ok_sd_zip = tmp_path / "ok_sd.zip"
        with zipfile.ZipFile(ok_sd_zip, "w") as zf:
            zf.writestr("sd-cli.exe", b"MZ-OK")
        with self.assertRaises(InterruptedError):
            setup_manager._extract_sdcpp_zip_safe(ok_sd_zip, tmp_path / "sd_cancel_out", cancel_event=ev_c)

        # 6. _download_file_resumable rejects oversized 200 Content-Length upfront & mismatched 206 Content-Length vs Content-Range
        dl_dir = tmp_path / "dl_w3"
        dl_dir.mkdir()
        runner = setup_manager.LocalSetupRunner()

        r_big200 = mock.MagicMock()
        r_big200.__enter__.return_value = r_big200
        r_big200.status_code = 200
        r_big200.headers = {"Content-Length": str(setup_manager._MAX_UNKNOWN_DOWNLOAD_BYTES + 1024)}
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=r_big200),
            mock.patch.object(runner._cancel, "wait", return_value=False),
        ):
            with self.assertRaises(RuntimeError) as ctx_200:
                runner._download_file_resumable("https://cdn.example.com/big.bin", dl_dir / "big.bin", 0, "big", 0, 100, dl_dir)
        self.assertIn("安全上限", str(ctx_200.exception))
        r_big200.iter_content.assert_not_called()

        dst_mis = dl_dir / "mis.bin"
        part_mis = dst_mis.with_suffix(".bin.part")
        part_mis.write_bytes(b"01234")
        r_mis206 = mock.MagicMock()
        r_mis206.__enter__.return_value = r_mis206
        r_mis206.status_code = 206
        r_mis206.headers = {"Content-Range": "bytes 5-9/15", "Content-Length": "10"}
        r_recover200 = mock.MagicMock()
        r_recover200.__enter__.return_value = r_recover200
        r_recover200.status_code = 200
        r_recover200.headers = {"Content-Length": "15"}
        r_recover200.iter_content.return_value = [b"0123456789ABCDE"]
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", side_effect=[r_mis206, r_recover200]),
            mock.patch.object(runner._cancel, "wait", return_value=False),
        ):
            runner._download_file_resumable("https://cdn.example.com/mis.bin", dst_mis, 15, "mis", 0, 100, dl_dir)
        r_mis206.iter_content.assert_not_called()
        self.assertEqual(dst_mis.read_bytes(), b"0123456789ABCDE")

        # 7. Storage: transient Windows lock on startup read succeeds on retry without marking read-only
        d_lock = tmp_path / "sd_transient_lock"
        d_lock.mkdir()
        sess_f = (d_lock / "sessions.json").resolve()
        sess_f.write_text(json.dumps([{"id": "s_keep", "title": "保留会话", "runs": [], "activeRunIndex": 0}]), encoding="utf-8")
        orig_read_text = Path.read_text
        lock_hits = {"n": 0}

        def _flaky_read(p_self: Path, *args, **kwargs):
            if p_self == sess_f and lock_hits["n"] < 2:
                lock_hits["n"] += 1
                raise PermissionError("WinError 32 transient AV lock")
            return orig_read_text(p_self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", _flaky_read):
            st_ok = StudioStorage(REPO_ROOT, presets, data_dir=d_lock)
        self.assertEqual([s["id"] for s in st_ok.list_sessions()], ["s_keep"])
        # Writable after transient lock cleared (NOT stuck in read-only!)
        created_s = st_ok.create_session({"title": "可写验证", "charIds": ["naiwa"]})
        self.assertTrue(created_s["id"].startswith("s_"))

        # 8. Storage: malformed inner entries in sessions.json & custom_characters.json backed up and sanitized cleanly
        d_mal = tmp_path / "sd_malformed_inner"
        d_mal.mkdir()
        (d_mal / "sessions.json").write_text(
            json.dumps([
                {"bad": "no_id"},
                {"id": "s_good", "title": "正常", "runs": [{"id": "r1", "items": [{"bad_item": 1}, {"id": "w1", "charId": "naiwa", "image": "assets/showcase/rainy_store_naiwa.png"}]}, {"no_id": True}], "activeRunIndex": 99},
            ]),
            encoding="utf-8",
        )
        (d_mal / "custom_characters.json").write_text(
            json.dumps([{"no_id": True}, {"id": "custom_ok", "name": "奶好"}]),
            encoding="utf-8",
        )
        st_mal = StudioStorage(REPO_ROOT, presets, data_dir=d_mal)
        self.assertEqual([s["id"] for s in st_mal.list_sessions()], ["s_good"])
        self.assertEqual(st_mal.get_session("s_good")["activeRunIndex"], 0)
        self.assertIsNotNone(st_mal.find_work("w1"))
        self.assertEqual([c["id"] for c in st_mal.list_custom_characters()], ["custom_ok"])
        baks_mal = [p.name for p in d_mal.glob("*.corrupt.*.bak")]
        self.assertTrue(any(n.startswith("sessions.json.corrupt.") for n in baks_mal))
        self.assertTrue(any(n.startswith("custom_characters.json.corrupt.") for n in baks_mal))

        # 9. Trash restore: deleted parent session + malformed snapshots + global cross-run ID dedup + concurrent purge/restore
        d_tr = tmp_path / "sd_trash_w3"
        st_tr = StudioStorage(REPO_ROOT, presets, data_dir=d_tr)
        s_a = st_tr.create_session({"title": "会话A", "charIds": ["naiwa"]})
        s_b = st_tr.create_session({"title": "会话B", "charIds": ["naiwa"]})
        _, r_a, _, _ = st_tr.begin_run_in_session(s_a["id"], {"kind": "single", "charIds": ["naiwa"]})
        _, r_b, _, _ = st_tr.begin_run_in_session(s_b["id"], {"kind": "single", "charIds": ["naiwa"]})
        pic_a = st_tr.outputs_dir / "tr_a.png"
        pic_a.write_bytes(b"\x89PNG\r\n\x1a\nA")
        st_tr.append_item_to_run(s_a["id"], r_a, {"id": "w_dup_cross", "charId": "naiwa", "label": "原图", "image": "data/outputs/tr_a.png"})
        st_tr.delete_works(["w_dup_cross"])
        # Parent session s_a was deleted because it became empty and other sessions exist
        self.assertIsNone(st_tr.get_session(s_a["id"]))
        # Another session s_b now holds a live item with the SAME work id "w_dup_cross"
        st_tr.append_item_to_run(s_b["id"], r_b, {"id": "w_dup_cross", "charId": "naiwa", "label": "其他会话占用", "image": "data/outputs/tr_a.png"})
        tr_entry = st_tr.list_trash_items()[0]
        # Restore must recreate parent session AND mint a unique ID so no duplicate work IDs exist across sessions!
        res_tr = st_tr.restore_trash_item(tr_entry["id"])
        self.assertIsNotNone(res_tr)
        all_wids = [it["id"] for s in st_tr.list_sessions() for r in s["runs"] for it in r["items"]]
        self.assertEqual(len(all_wids), len(set(all_wids)), f"Duplicate work IDs after restore: {all_wids}")

        # Malformed sessionSnapshot/runSnapshot missing "id" must never KeyError
        with st_tr._lock:
            st_tr._trash.append({
                "id": "tr_mal_snap",
                "kind": "run",
                "deletedAt": time.time(),
                "expiresAt": time.time() + 3600,
                "sessionId": "s_gone_missing",
                "runId": "r_gone_missing",
                "sessionSnapshot": {"title": "缺ID快照"},
                "runSnapshot": {"items": [{"id": "w_dup_cross", "charId": "naiwa", "label": "重名run项", "image": "data/outputs/tr_a.png"}]},
                "items": [],
                "mediaUrls": [],
            })
        res_mal = st_tr.restore_trash_item("tr_mal_snap")
        self.assertIsNotNone(res_mal)
        self.assertEqual(res_mal["restoredCount"], 1)
        all_wids2 = [it["id"] for s in st_tr.list_sessions() for r in s["runs"] for it in r["items"]]
        self.assertEqual(len(all_wids2), len(set(all_wids2)))

        # Concurrent purge + restore race on the same trash item: exactly one succeeds, zero errors
        st_tr.delete_works(["w_dup_cross"])
        race_tid = st_tr.list_trash_items()[0]["id"]
        race_results: list[tuple[str, Any]] = []
        barrier = threading.Barrier(2)

        def _do_purge() -> None:
            barrier.wait()
            race_results.append(("purge", st_tr.purge_trash_item(race_tid)))

        def _do_restore() -> None:
            barrier.wait()
            race_results.append(("restore", st_tr.restore_trash_item(race_tid)))

        t1 = threading.Thread(target=_do_purge)
        t2 = threading.Thread(target=_do_restore)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        winners = [k for k, v in race_results if v]
        self.assertEqual(len(winners), 1, f"Expected exactly 1 winner in purge vs restore race: {race_results}")

        # 10. ZIP export: Chinese UTF-8 filenames preserved, missing tmp_dir recreated, mid-export deleted file skipped
        zh_p1 = st_tr.outputs_dir / "zh_ok.png"
        zh_p2 = st_tr.outputs_dir / "zh_gone.png"
        zh_p1.write_bytes(b"\x89PNG\r\n\x1a\nZH1")
        zh_p2.write_bytes(b"\x89PNG\r\n\x1a\nZH2")
        s_z = st_tr.create_session({"title": "中文导出", "charIds": ["naiwa"]})
        _, r_z, _, _ = st_tr.begin_run_in_session(s_z["id"], {"kind": "single", "charIds": ["naiwa"]})
        st_tr.append_item_to_run(s_z["id"], r_z, {"id": "w_zh_1", "charId": "naiwa", "label": "奶蛙下雨夜", "image": "data/outputs/zh_ok.png"})
        st_tr.append_item_to_run(s_z["id"], r_z, {"id": "w_zh_2", "charId": "naiwa", "label": "中途消失", "image": "data/outputs/zh_gone.png"})
        shutil.rmtree(st_tr.tmp_dir, ignore_errors=True)
        orig_collect = st_tr._collect_works_zip_entries

        def _collect_then_delete(ids: list[str]):
            res = orig_collect(ids)
            zh_p2.unlink(missing_ok=True)
            return res

        with mock.patch.object(st_tr, "_collect_works_zip_entries", side_effect=_collect_then_delete):
            zpath, written_n, skipped_n = st_tr.build_works_zip_file(["w_zh_1", "w_zh_2"])
        try:
            self.assertEqual(written_n, 1)
            self.assertEqual(skipped_n, 1)
            with zipfile.ZipFile(zpath, "r") as zf:
                znames = zf.namelist()
                self.assertEqual(len(znames), 1)
                self.assertIn("奶蛙下雨夜", znames[0])
                self.assertTrue(zf.infolist()[0].flag_bits & 0x800)
        finally:
            zpath.unlink(missing_ok=True)

        # 11. _composite_to_white_rgb / save_uploaded_style_ref handles 16-bit PNG & RGB+tRNS without clamping to white/black
        import io as _io
        from PIL import Image as _PilImg

        i16_buf = _io.BytesIO()
        im16 = _PilImg.new("I;16", (8, 8), 32768)
        im16.save(i16_buf, format="PNG")
        up16 = st_tr.save_uploaded_style_ref("grad16.png", i16_buf.getvalue())
        p16 = st_tr.resolve_media_url(up16["url"])
        self.assertIsNotNone(p16)
        with _PilImg.open(p16) as saved16:
            px16 = saved16.getpixel((4, 4))
        self.assertTrue(120 <= px16[0] <= 136, f"16-bit PNG should scale to mid-gray ~128, got {px16}")

        trns_buf = _io.BytesIO()
        im_trns = _PilImg.new("RGB", (4, 4), (0, 0, 0))
        im_trns.save(trns_buf, format="PNG", transparency=(0, 0, 0))
        up_trns = st_tr.save_uploaded_style_ref("rgb_trns.png", trns_buf.getvalue())
        p_trns = st_tr.resolve_media_url(up_trns["url"])
        self.assertIsNotNone(p_trns)
        with _PilImg.open(p_trns) as saved_trns:
            self.assertEqual(saved_trns.getpixel((2, 2)), (255, 255, 255))

        from app.storage import _composite_to_white_rgb

        im16_t = _PilImg.new("I;16", (4, 4), 0)
        im16_t.info["transparency"] = b"\x00\x00"
        self.assertEqual(_composite_to_white_rgb(im16_t).getpixel((1, 1)), (255, 255, 255))
        im_la = _PilImg.new("La", (4, 4), (0, 0))
        self.assertEqual(_composite_to_white_rgb(im_la).getpixel((1, 1)), (255, 255, 255))

    def test_wave4_rollback_locked_exe_bak_collision_posix_exe_storage_trash_and_pillow_warnings(self) -> None:
        import io as _io
        import warnings
        import zipfile
        from PIL import Image as _PilImg
        from app.presets_loader import load_presets
        from app.storage import StudioStorage, _composite_to_white_rgb

        tmp_path = Path(self._tmp.name)
        presets = load_presets(REPO_ROOT)

        # 1. _commit_staged_files_atomic: rollback hitting PermissionError on one locked file MUST retry & still roll back remaining files + leave zero .rollback_bak_* orphans
        rb_dir = tmp_path / "rb_partial_lock"
        rb_dir.mkdir()
        (rb_dir / "a.dll").write_bytes(b"OLD-A")
        (rb_dir / "b.dll").write_bytes(b"OLD-B")
        (rb_dir / "ffmpeg.exe").write_bytes(b"OLD-FF")
        pkg_lock = tmp_path / "pkg_lock_w4.zip"
        with zipfile.ZipFile(pkg_lock, "w") as zf:
            zf.writestr("a.dll", b"NEW-A")
            zf.writestr("b.dll", b"NEW-B")
            zf.writestr("new_only.dll", b"NEW-ONLY")
            zf.writestr("ffmpeg.exe", b"NEW-FF")

        real_replace = setup_manager._replace_file_with_retry
        rollback_b_attempts = {"n": 0}

        def _lock_exe_and_b_during_rollback(src: Path, dst: Path, *, attempts: int = 8) -> None:
            if dst.name == "ffmpeg.exe" and ".rollback_bak_" not in str(src):
                raise PermissionError("locked running ffmpeg.exe")
            if dst.name == "b.dll" and ".rollback_bak_" in str(src):
                rollback_b_attempts["n"] += 1
                raise PermissionError("b.dll locked during rollback too")
            real_replace(src, dst, attempts=attempts)

        with mock.patch.object(setup_manager, "_replace_file_with_retry", side_effect=_lock_exe_and_b_during_rollback):
            with self.assertRaises(PermissionError):
                setup_manager._extract_ffmpeg_zip_safe(pkg_lock, rb_dir)
        # Even though b.dll stayed locked during rollback, a.dll MUST still be restored, new_only.dll unlinked, and ffmpeg.exe untouched!
        self.assertGreaterEqual(rollback_b_attempts["n"], 1)
        self.assertEqual((rb_dir / "a.dll").read_bytes(), b"OLD-A")
        self.assertEqual((rb_dir / "ffmpeg.exe").read_bytes(), b"OLD-FF")
        self.assertFalse((rb_dir / "new_only.dll").exists())
        self.assertEqual(list(tmp_path.glob(".rollback_bak_*")), [])

        # 2. Archive containing a literal ".rollback_bak" file MUST NOT collide with backup directory
        bak_zip = tmp_path / "bak_name_collision.zip"
        with zipfile.ZipFile(bak_zip, "w") as zf:
            zf.writestr(".rollback_bak", b"DATA")
            zf.writestr("sd-cli.exe", b"MZ-OK")
        bak_out = tmp_path / "bak_collision_out"
        exe_bak = setup_manager._extract_sdcpp_zip_safe(bak_zip, bak_out)
        self.assertTrue(exe_bak.is_file())
        self.assertEqual((bak_out / ".rollback_bak").read_bytes(), b"DATA")
        self.assertEqual(list(tmp_path.glob(".rollback_bak_*")), [])

        # 3. Cross-platform ZIP binary preference: Linux prefers non-.exe binary; Windows prefers .exe
        dual_sd_zip = tmp_path / "dual_sd.zip"
        with zipfile.ZipFile(dual_sd_zip, "w") as zf:
            zf.writestr("sd-cli.exe", b"WIN-PE")
            zf.writestr("sd-cli", b"ELF-POSIX")
        with mock.patch.object(setup_manager.platform, "system", return_value="Linux"):
            p_lin = setup_manager._extract_sdcpp_zip_safe(dual_sd_zip, tmp_path / "dual_sd_lin")
        self.assertEqual(p_lin.name, "sd-cli")
        with mock.patch.object(setup_manager.platform, "system", return_value="Windows"):
            p_win = setup_manager._extract_sdcpp_zip_safe(dual_sd_zip, tmp_path / "dual_sd_win")
        self.assertEqual(p_win.name, "sd-cli.exe")

        dual_ff_zip = tmp_path / "dual_ff.zip"
        with zipfile.ZipFile(dual_ff_zip, "w") as zf:
            zf.writestr("ffmpeg.exe", b"WIN-FF")
            zf.writestr("ffmpeg", b"ELF-FF")
        with mock.patch.object(setup_manager.platform, "system", return_value="Linux"):
            ff_lin = setup_manager._extract_ffmpeg_zip_safe(dual_ff_zip, tmp_path / "dual_ff_lin")
        self.assertEqual(ff_lin.name, "ffmpeg")

        # 4. restore_trash_item: partially missing & 0-byte corrupted derived media cleared cleanly; corrupt empty trash entry never creates phantom session
        st = StudioStorage(REPO_ROOT, presets, data_dir=tmp_path / "sd_w4_trash")
        orig_ok = st.outputs_dir / "w4_orig_ok.png"
        orig_ok.write_bytes(b"\x89PNG\r\n\x1a\nOK")
        cap_zero = st.captioned_dir / "w4_cap_zero.png"
        cap_zero.write_bytes(b"")  # 0-byte corrupted derivative
        s_t = st.create_session({"title": "部分缺失测试", "charIds": ["naiwa"]})
        _, r_t, _, _ = st.begin_run_in_session(s_t["id"], {"kind": "single", "charIds": ["naiwa"]})
        st.append_item_to_run(
            s_t["id"],
            r_t,
            {
                "id": "w_partial_w4",
                "charId": "naiwa",
                "label": "原图完好",
                "image": "data/outputs/w4_orig_ok.png",
                "captionStyle": "redbar",
                "captionText": "损坏配字",
                "captionedImage": "data/captioned/w4_cap_zero.png",
            },
        )
        st.delete_works(["w_partial_w4"])
        tid_p = st.list_trash_items()[0]["id"]
        res_p = st.restore_trash_item(tid_p)
        self.assertIsNotNone(res_p)
        self.assertEqual(res_p["restoredCount"], 1)
        self.assertIn("data/captioned/w4_cap_zero.png", res_p.get("missingMedia", []))
        found_p = st.find_work("w_partial_w4")
        self.assertIsNotNone(found_p)
        # Dangling 0-byte captionedImage cleared so intact original image renders instead of broken 404
        self.assertEqual(found_p[2]["image"], "data/outputs/w4_orig_ok.png")
        self.assertEqual(found_p[2]["captionedImage"], "")
        self.assertEqual(found_p[2]["captionStyle"], "none")

        # Empty corrupt trash entry does not insert an empty phantom session
        sess_count_before = len(st.list_sessions())
        with st._lock:
            st._trash.append({
                "id": "tr_empty_corrupt_w4",
                "kind": "work",
                "deletedAt": time.time(),
                "expiresAt": time.time() + 3600,
                "sessionId": "s_phantom_w4",
                "runId": "r_phantom_w4",
                "items": [],
                "mediaUrls": [],
            })
        res_empty = st.restore_trash_item("tr_empty_corrupt_w4")
        self.assertIsNotNone(res_empty)
        self.assertEqual(res_empty["restoredCount"], 0)
        self.assertEqual(len(st.list_sessions()), sess_count_before)
        self.assertIsNone(st.get_session("s_phantom_w4"))

        # 5. Malformed trash.json & legacy sessions.json (solidBg + activeRunIndex: null + custom fields)
        d_leg = tmp_path / "sd_w4_legacy"
        d_leg.mkdir()
        (d_leg / "sessions.json").write_text(
            json.dumps([
                {
                    "id": "s_leg_1",
                    "title": "老版本会话",
                    "solidBg": True,
                    "actionPresetId": "hold_hot_drink",
                    "legacyCustomFlag": "preserve-me",
                    "activeRunIndex": None,
                    "runs": [],
                }
            ]),
            encoding="utf-8",
        )
        (d_leg / "trash.json").write_text(
            json.dumps([
                {"bad": "no_id"},
                {"id": "tr_bad_types", "items": 12345, "mediaUrls": "not_a_list", "deletedAt": 1.0, "expiresAt": 2.0},
            ]),
            encoding="utf-8",
        )
        st_leg = StudioStorage(REPO_ROOT, presets, data_dir=d_leg)
        s_loaded = st_leg.get_session("s_leg_1")
        self.assertIsNotNone(s_loaded)
        self.assertEqual(s_loaded["creationType"], "sticker")
        self.assertEqual(s_loaded["outfitPresetId"], "hot_drink")
        self.assertEqual(s_loaded["legacyCustomFlag"], "preserve-me")
        self.assertEqual(s_loaded["activeRunIndex"], 0)
        # sessions.json had no corruption (only valid legacy migration); trash.json was backed up & sanitized
        self.assertEqual(list(d_leg.glob("sessions.json.corrupt.*.bak")), [])
        self.assertTrue(any(p.name.startswith("trash.json.corrupt.") for p in d_leg.glob("*.corrupt.*.bak")))

        # 6. Fail-closed _safe_unlink_data_urls_locked when extra_referenced_urls_provider raises
        guard_file = st.outputs_dir / "provider_err_keep.png"
        guard_file.write_bytes(b"\x89PNG\r\n\x1a\nKEEP")
        st.set_extra_referenced_urls_provider(lambda: (_ for _ in ()).throw(RuntimeError("provider boom")))
        try:
            with st._lock:
                st._safe_unlink_data_urls_locked(["data/outputs/provider_err_keep.png"])
            self.assertTrue(guard_file.is_file())
        finally:
            st.set_extra_referenced_urls_provider(None)
            guard_file.unlink(missing_ok=True)

        # 7. _composite_to_white_rgb emits ZERO Pillow UserWarnings across all exotic modes (including P with RGBA palette & malformed P transparency)
        with warnings.catch_warnings():
            warnings.simplefilter("error", UserWarning)

            im_p_rgba = _PilImg.new("P", (4, 4), 0)
            im_p_rgba.putpalette([10, 20, 30, 0, 200, 100, 50, 255], rawmode="RGBA")
            self.assertEqual(_composite_to_white_rgb(im_p_rgba).getpixel((1, 1)), (255, 255, 255))

            im_p_bytes = _PilImg.new("P", (4, 4), 0)
            im_p_bytes.putpalette([0, 0, 0, 255, 0, 0] + [0] * 762)
            buf_pb = _io.BytesIO()
            im_p_bytes.save(buf_pb, format="PNG", transparency=b"\x00\xff")
            with _PilImg.open(_io.BytesIO(buf_pb.getvalue())) as loaded_pb:
                self.assertEqual(_composite_to_white_rgb(loaded_pb).getpixel((1, 1)), (255, 255, 255))

            im_p_bad = _PilImg.new("P", (4, 4), 0)
            im_p_bad.info["transparency"] = (0, 0, 0)
            self.assertEqual(_composite_to_white_rgb(im_p_bad).mode, "RGB")

            im_i_trns = _PilImg.new("I", (4, 4), 25600)
            im_i_trns.info["transparency"] = 25600
            self.assertEqual(_composite_to_white_rgb(im_i_trns).getpixel((1, 1)), (255, 255, 255))

            for mode_nm, px_val in (("I;16", 32768), ("I;16B", 32768), ("I;16L", 32768), ("F", 128.0), ("PA", (0, 0)), ("RGBa", (0, 0, 0, 0))):
                out_m = _composite_to_white_rgb(_PilImg.new(mode_nm, (4, 4), px_val))
                self.assertEqual(out_m.mode, "RGB", mode_nm)

    def test_r1_pkg04_setup_regressions(self) -> None:
        import urllib.parse

        tmp_path = Path(self._tmp.name)

        # R1-271: 64+ hop fail-closed on _has_junction_or_unc_ancestor & _is_safe_models_dir
        deep = Path("C:\\") if os.name == "nt" else Path("/")
        for i in range(70):
            deep = deep / f"d{i}"
        self.assertTrue(setup_manager._has_junction_or_unc_ancestor(deep))
        self.assertFalse(setup_manager._is_safe_models_dir(str(deep)))

        # R1-271: import_lora_from_local_path re-checks resolved path for UNC/DRIVE_REMOTE
        real_lora = tmp_path / "naiwa_src.safetensors"
        hdr = b'{"__metadata__":{"ok":"1"}}'
        real_lora.write_bytes(len(hdr).to_bytes(8, "little") + hdr + b"\x00" * 16)
        orig_resolve = Path.resolve

        def _fake_unc_resolve(p_self: Path, *args: object, **kwargs: object) -> Path:
            if p_self == real_lora:
                return Path(r"\\evil-host\share\naiwa_src.safetensors")
            return orig_resolve(p_self, *args, **kwargs)

        with mock.patch.object(Path, "resolve", _fake_unc_resolve):
            with self.assertRaises(ValueError):
                setup_manager.import_lora_from_local_path(real_lora, tmp_path / "lora_dst")

        # R1-273 & R1-301a: UTF-8 byte-length cap on CJK stems & colon preserved before basename
        cjk_name = ("奶" * 100) + ".safetensors"
        san_cjk = setup_manager.sanitize_lora_filename(cjk_name)
        self.assertLessEqual(len(san_cjk.encode("utf-8")), 180)
        self.assertTrue(san_cjk.endswith(".safetensors"))
        self.assertFalse(setup_manager._is_safe_lora_filename(cjk_name))
        self.assertEqual(setup_manager.sanitize_lora_filename("naiwa:bad>name.safetensors"), "naiwa_bad_name.safetensors")

        # R1-274: RecursionError guarded & scan matches prefix before reading safetensors header
        nested_hdr = (b"{" * 2) + b'"a":' + (b"[" * 1200) + (b"]" * 1200) + b"}"
        deep_lora = tmp_path / "deep_nest.safetensors"
        deep_lora.write_bytes(len(nested_hdr).to_bytes(8, "little") + nested_hdr + b"\x00" * 16)
        self.assertFalse(setup_manager.is_valid_safetensors_file(deep_lora))

        scan_dir = tmp_path / "scan_loras"
        scan_dir.mkdir()
        (scan_dir / "unrelated_model.safetensors").write_bytes(len(hdr).to_bytes(8, "little") + hdr + b"\x00" * 16)
        variants = [{"id": "naiwa", "name": "大奶蛙", "identity_anchor": "", "lora": {"file_prefixes": ["naiwa"], "default_weight": "bad"}}]
        with mock.patch.object(setup_manager, "is_valid_safetensors_file", return_value=True) as m_val:
            setup_manager.scan_installed_character_loras(variants, [scan_dir])
            m_val.assert_not_called()

        # R1-275: junction dir rejected in collect_lora_search_dirs / scan_installed_character_loras
        junc_dir = tmp_path / "junc_loras"
        junc_dir.mkdir()
        with mock.patch.object(setup_manager.os.path, "isjunction", return_value=True, create=True):
            self.assertEqual(setup_manager.scan_installed_character_loras(variants, [junc_dir]), {})

        # R1-276 & R1-277: ComfyUI /prompt?token=x stripped properly; fal_queue rejects traversal
        comfy_url = setup_manager._build_cloud_probe_url("http://127.0.0.1:8188/prompt?token=x", "", "comfyui", False)
        self.assertEqual(comfy_url, "http://127.0.0.1:8188/system_stats?token=x")
        for bad_model in ("fal-ai/../admin", "fal-ai/a?x=1", "fal-ai/a#b", "fal-ai/a\\b", "fal-ai/a b"):
            with self.assertRaises(ValueError, msg=bad_model):
                setup_manager._build_cloud_probe_url("https://queue.fal.run", bad_model, "fal_queue", False)

        # R1-278 & R1-280: allow_loopback/allow_private_lan forwarded, RuntimeError caught, api-key alias replaced
        captured_calls: list[tuple[str, dict[str, Any]]] = []

        def _fake_safe_req(method: str, url: str, **kwargs: Any) -> mock.MagicMock:
            captured_calls.append((url, kwargs))
            raise RuntimeError("ssrf blocked")

        with mock.patch("app.backends._safe_http_request", side_effect=_fake_safe_req):
            err_res = setup_manager._single_key_cloud_probe(
                clean_base="https://generativelanguage.googleapis.com/v1beta?api-key=OLD1&api_key=OLD2",
                probe_url="https://generativelanguage.googleapis.com/v1beta/models?api-key=OLD1&api_key=OLD2",
                clean_model="imagen-3",
                eff_proto="gemini_native",
                raw_auth="query_key",
                key_optional=False,
                has_query_key=True,
                probe_key="NEW_KEY_99",
                all_secrets=("OLD1", "OLD2", "NEW_KEY_99"),
                safe_ips=["93.184.216.34"],
                allow_loopback=False,
                allow_private_lan=True,
                is_exact=False,
                custom_headers=None,
                max_bytes=1024 * 1024,
                max_pages=2,
            )
        self.assertFalse(err_res["ok"])
        self.assertEqual(err_res["error_category"], "network")
        self.assertEqual(len(captured_calls), 1)
        sent_url, sent_kw = captured_calls[0]
        self.assertEqual(sent_kw["allow_loopback"], False)
        self.assertEqual(sent_kw["allow_private_lan"], True)
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(sent_url).query)
        self.assertEqual(qs, {"api-key": ["NEW_KEY_99"]})

        # R1-284 & R1-286: HTTP 416 missing Content-Range resets .part; permanent 404 fails immediately without retry;
        # Accept-Encoding: identity and cancel_event forwarded; 206 cr_total==0 enforces cr_end + 1
        dl_dir = tmp_path / "dl_r1"
        dl_dir.mkdir()
        dst_416 = dl_dir / "f416.bin"
        part_416 = dst_416.with_suffix(".bin.part")
        part_416.write_bytes(b"12345")
        resp_416 = mock.MagicMock()
        resp_416.__enter__.return_value = resp_416
        resp_416.status_code = 416
        resp_416.headers = {"Content-Range": "bytes */999"}
        runner = setup_manager.LocalSetupRunner()
        seen_hdrs: list[dict[str, str]] = []
        seen_cancel_ev: list[Any] = []

        def _cap_stream(_m: str, _u: str, **kw: Any) -> mock.MagicMock:
            seen_hdrs.append(dict(kw.get("headers") or {}))
            seen_cancel_ev.append(kw.get("cancel_event"))
            return resp_416

        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", side_effect=_cap_stream),
            mock.patch.object(runner._cancel, "wait", return_value=False),
        ):
            with self.assertRaises(RuntimeError):
                runner._download_file_resumable("https://cdn.example.com/f416.bin", dst_416, 5, "f416", 0, 100, dl_dir)
        self.assertFalse(dst_416.exists())
        self.assertFalse(part_416.exists())
        self.assertEqual(seen_hdrs[0].get("Accept-Encoding"), "identity")
        self.assertIs(seen_cancel_ev[0], runner._cancel)

        resp_404 = mock.MagicMock()
        resp_404.__enter__.return_value = resp_404
        resp_404.status_code = 404
        resp_404.headers = {}
        calls_404 = {"n": 0}

        def _stream_404(_m: str, _u: str, **kw: Any) -> mock.MagicMock:
            calls_404["n"] += 1
            return resp_404

        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", side_effect=_stream_404),
        ):
            with self.assertRaises(RuntimeError) as ctx_404:
                runner._download_file_resumable("https://cdn.example.com/miss.bin", dl_dir / "miss.bin", 5, "miss", 0, 100, dl_dir)
        self.assertIn("404", str(ctx_404.exception))
        self.assertEqual(calls_404["n"], 1)

        # R1-284: HTTP 206 with cr_total==0 and no Content-Length rejects truncated body < cr_end + 1
        dst_206_star = dl_dir / "star.bin"
        part_206_star = dst_206_star.with_suffix(".bin.part")
        val_206_star = part_206_star.with_suffix(".part.validator")
        part_206_star.write_bytes(b"01234")
        val_206_star.write_text('"etag-star"', encoding="utf-8")
        r_star = mock.MagicMock()
        r_star.__enter__.return_value = r_star
        r_star.status_code = 206
        r_star.headers = {"Content-Range": "bytes 5-9/*", "ETag": '"etag-star"'}
        r_star.iter_content.return_value = [b"56"]  # short: total 7 < cr_end+1 (10)
        sizes_after_attempt: list[int] = []

        def _stop_after_first(timeout: float | None = None) -> bool:
            sizes_after_attempt.append(part_206_star.stat().st_size if part_206_star.is_file() else -1)
            return True

        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=r_star),
            mock.patch.object(runner._cancel, "wait", side_effect=_stop_after_first),
        ):
            with self.assertRaises(InterruptedError):
                runner._download_file_resumable("https://cdn.example.com/star.bin", dst_206_star, 0, "star", 0, 100, dl_dir)
        self.assertEqual(sizes_after_attempt, [7])
        self.assertFalse(dst_206_star.exists())

        # R1-288: FFmpeg checksum exact match ignores spoofed prefix filename
        bad_dg = "b" * 64
        good_dg = "a" * 64
        chk_body = (
            f"{bad_dg}  evil-{setup_manager.FFMPEG_WIN_LGPL_ZIP_NAME}\n"
            f"{good_dg}  ./{setup_manager.FFMPEG_WIN_LGPL_ZIP_NAME}\n"
        ).encode("utf-8")
        chk_r = mock.MagicMock()
        chk_r.__enter__.return_value = chk_r
        chk_r.status_code = 200
        chk_r.headers = {"Content-Type": "text/plain"}
        chk_r.iter_content.return_value = [chk_body]
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(True, [""], "")),
            mock.patch("app.backends._safe_http_stream", return_value=chk_r),
        ):
            self.assertEqual(runner._fetch_ffmpeg_checksum_sha256(), good_dg)

        # R1-290 & R1-302: _drive_root_exists swallows OSError; inspect_environment survives OSError on rec_models_dir
        with mock.patch.object(Path, "exists", side_effect=OSError("WinError 21")):
            self.assertFalse(setup_manager._drive_root_exists("Q:\\"))

        orig_is_dir = Path.is_dir

        def _boom_rec_is_dir(p_self: Path) -> bool:
            if "qwen-image-local" in str(p_self):
                raise OSError("device not ready")
            return orig_is_dir(p_self)

        with (
            mock.patch.object(setup_manager, "_detect_gpu", return_value={"detected": False, "name": None, "vram_gb": 0.0, "free_vram_gb": 0.0, "driver_version": None, "vendor": None}),
            mock.patch.object(setup_manager, "_detect_non_nvidia_gpus", return_value=[]),
            mock.patch.object(setup_manager, "find_qil_executable", return_value=None),
            mock.patch.object(setup_manager, "find_sdcpp_executable", return_value=None),
            mock.patch.object(Path, "is_dir", _boom_rec_is_dir),
        ):
            env_safe = setup_manager.inspect_environment(REPO_ROOT, settings={}, data_dir=self.data_dir)
        self.assertIn("loras_dir", env_safe)

        # R1-305: list_cloud_models video label for DashScope & empty model not coerced in test_cloud_connection
        ds_vid = setup_manager.list_cloud_models("https://dashscope.aliyuncs.com/api/v1", "sk-ds-1234", protocol="dashscope_image", mode="video")
        self.assertEqual(ds_vid["protocol_label"], "阿里云百炼视频接口")

        # R1-306: trailing-slash /v1/models/ 404 fallback builds /models (no //models), handles non-JSON 200 & lowercase content-type
        r404_ts = mock.MagicMock(status_code=404, headers={}, content=b"", _content=b"", _naiwa_decoded=True)
        r200_txt = mock.MagicMock(status_code=200, headers={"content-type": "text/plain"}, content=b"plain ok", _content=b"plain ok", _naiwa_decoded=True)
        seen_urls_306: list[str] = []

        def _req_306(_m: str, u: str, **_kw: Any) -> mock.MagicMock:
            seen_urls_306.append(u)
            return r404_ts if u.rstrip("/").endswith("/v1/models") else r200_txt

        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_request", side_effect=_req_306),
        ):
            fb_res = setup_manager._single_key_cloud_probe(
                clean_base="https://api.example.com/v1",
                probe_url="https://api.example.com/v1/models/",
                clean_model="",
                eff_proto="openai_edits",
                raw_auth="bearer",
                key_optional=False,
                has_query_key=False,
                probe_key="sk-test-306",
                all_secrets=("sk-test-306",),
                safe_ips=["93.184.216.34"],
                allow_loopback=False,
                allow_private_lan=False,
                is_exact=False,
                custom_headers=None,
                max_bytes=1024 * 1024,
                max_pages=2,
            )
        self.assertEqual(seen_urls_306[-1], "https://api.example.com/models")
        self.assertFalse(fb_res["ok"])
        self.assertEqual(fb_res["status_code"], 200)

        # R1-307: _measure_models_downloaded_gb never calls rglob
        m_dir = tmp_path / "m_307"
        (m_dir / "diffusion_models").mkdir(parents=True)
        (m_dir / "diffusion_models" / "a.safetensors").write_bytes(b"1234")
        with mock.patch.object(Path, "rglob", side_effect=AssertionError("rglob must not be called")):
            self.assertEqual(setup_manager._measure_models_downloaded_gb(m_dir), 0.0)

        # R1-308: _mkdtemp_near falls back to fallback_dir on PermissionError
        fb_dir = tmp_path / "fb_308"
        fb_dir.mkdir()
        real_mkdtemp = setup_manager.tempfile.mkdtemp
        calls_mk: list[str] = []

        def _deny_parent(prefix: str = "", dir: str | None = None) -> str:
            calls_mk.append(str(dir))
            if len(calls_mk) == 1:
                raise PermissionError("root read-only")
            return real_mkdtemp(prefix=prefix, dir=dir)

        with mock.patch.object(setup_manager.tempfile, "mkdtemp", side_effect=_deny_parent):
            td_fb = setup_manager._mkdtemp_near(tmp_path / "unwritable_parent", fb_dir, ".test_")
        try:
            self.assertEqual(td_fb.parent, fb_dir)
        finally:
            td_fb.rmdir()

        # R1-309: _commit_staged_files_atomic logs rollback OSError
        rb_src_dir = tmp_path / "rb_309_src"
        rb_dst_dir = tmp_path / "rb_309_dst"
        rb_src_dir.mkdir()
        rb_dst_dir.mkdir()
        f1 = rb_src_dir / "a.dll"
        f2 = rb_src_dir / "app.exe"
        f1.write_bytes(b"1")
        f2.write_bytes(b"2")
        with (
            mock.patch.object(setup_manager, "_replace_file_with_retry", side_effect=[None, PermissionError("exe locked")]),
            mock.patch.object(setup_manager, "_unlink_file_with_retry", side_effect=PermissionError("dll locked")),
            self.assertLogs("naiwa.setup", level="ERROR") as log_ctx,
        ):
            with self.assertRaises(PermissionError):
                setup_manager._commit_staged_files_atomic([f1, f2], rb_dst_dir.resolve(), rb_src_dir.resolve(), exe_staged_name="app.exe")
        self.assertTrue(any("rollback failed" in msg for msg in log_ctx.output))

        # R1-305 (c): _paginate_gemini_models catches resolve_request_targets errors and caps total model IDs
        with mock.patch("app.cloud_http.resolve_request_targets", side_effect=RuntimeError("dns boom")):
            ids_g, _sk_g, trunc_g = setup_manager._paginate_gemini_models(
                "https://generativelanguage.googleapis.com/v1beta/models",
                {"models": [{"name": "models/m1"}], "nextPageToken": "p2"},
                req_kwargs={},
                allow_loopback=False,
                allow_private_lan=False,
                max_pages=4,
                max_bytes=1024 * 1024,
                safe_http_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call")),
            )
        self.assertEqual(ids_g, ["m1"])
        self.assertTrue(trunc_g)

        many_ids = [{"name": f"models/m{i}"} for i in range(setup_manager._MAX_GEMINI_MODEL_IDS + 5)]
        ids_cap, _sk_cap, trunc_cap = setup_manager._paginate_gemini_models(
            "https://generativelanguage.googleapis.com/v1beta/models",
            {"models": many_ids, "nextPageToken": "p2"},
            req_kwargs={},
            allow_loopback=False,
            allow_private_lan=False,
            max_pages=4,
            max_bytes=1024 * 1024,
            safe_http_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call")),
        )
        self.assertTrue(trunc_cap)
        self.assertGreaterEqual(len(ids_cap), setup_manager._MAX_GEMINI_MODEL_IDS)

    def test_r2_setup_manager_fixes(self) -> None:
        import io
        import subprocess
        import sys
        from app import cloud_http

        tmp_path = Path(self._tmp.name)

        # 1. R2-064 / R1-272: 1-byte truncated weight yields ready=False and is queued by start_sdcpp()
        trunc_dir = tmp_path / "r2_trunc_models"
        (trunc_dir / "vae").mkdir(parents=True)
        (trunc_dir / "vae" / "qwen_image_2.1_vae_bf16.safetensors").write_bytes(b"x")
        ins_trunc = setup_manager.inspect_sdcpp_models([trunc_dir])
        self.assertFalse(ins_trunc["ready"])
        self.assertEqual(ins_trunc["vae_path"], "")
        self.assertEqual(ins_trunc["installed_count"], 0)
        self.assertFalse(ins_trunc["checklist"][2]["ok"])

        fake_sd_r2 = tmp_path / "r2_sd_cli.exe"
        fake_sd_r2.write_bytes(b"MZ")
        runner_trunc = setup_manager.LocalSetupRunner()
        captured_tasks: list[list[tuple]] = []

        def _capture_run_sdcpp(tasks, *args, **kwargs):
            captured_tasks.append(list(tasks))
            with runner_trunc._lock:
                runner_trunc._state.update(running=False, status="completed")

        with mock.patch.object(runner_trunc, "_run_sdcpp", side_effect=_capture_run_sdcpp):
            st_trunc = runner_trunc.start_sdcpp(
                install_dir=str(tmp_path / "r2_trunc_install"),
                models_dir=str(trunc_dir),
                existing_sdcpp=fake_sd_r2,
                existing_models={"vae_path": str(trunc_dir / "vae" / "qwen_image_2.1_vae_bf16.safetensors")},
            )
            if runner_trunc._thread is not None:
                runner_trunc._thread.join(timeout=3.0)
        self.assertEqual(st_trunc["stepsTotal"], 3)
        self.assertEqual([t[0] for t in captured_tasks[0]], ["dit_turbo", "llm", "vae"])

        # 2. R2-067: exiting _run() must NOT clear a newer self._active_proc
        runner_race = setup_manager.LocalSetupRunner()
        sentinel_proc = mock.Mock()
        orig_popen = subprocess.Popen

        def _fast_popen(cmd, **kwargs):
            if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).lower().endswith("qil.exe"):
                return orig_popen([sys.executable, "-c", "print('done')"], **kwargs)
            return orig_popen(cmd, **kwargs)

        def _swap_active_proc(_snap):
            with runner_race._lock:
                runner_race._active_proc = sentinel_proc

        runner_race._on_complete = _swap_active_proc
        with mock.patch.object(setup_manager.subprocess, "Popen", side_effect=_fast_popen):
            runner_race._run(tmp_path / "qil.exe", str(tmp_path / "r2_race_m"), "", "mirror", "turbo")
        self.assertIs(runner_race._active_proc, sentinel_proc)

        # 3. R2-076: cancel() during _notify_complete() returns False without mutating stageText
        runner_fin = setup_manager.LocalSetupRunner()
        cancel_during_notify: list[bool] = []
        stage_during_notify: list[str] = []

        def _on_complete_try_cancel(_snap):
            cancel_during_notify.append(runner_fin.cancel())
            stage_during_notify.append(runner_fin.get_status()["stageText"])

        runner_fin._on_complete = _on_complete_try_cancel
        with mock.patch.object(setup_manager.subprocess, "Popen", side_effect=_fast_popen):
            runner_fin._run(tmp_path / "qil.exe", str(tmp_path / "r2_fin_m"), "", "mirror", "turbo")
        self.assertEqual(cancel_during_notify, [False])
        self.assertNotIn("正在取消", stage_during_notify[0])
        self.assertEqual(runner_fin.get_status()["status"], "completed")
        self.assertFalse(runner_fin._finalizing)

        # 4. R2-069: cancel during 200 OK header read clears v1 .part & .validator and does not write v2 validator
        dl_dir = tmp_path / "r2_dl_200"
        dl_dir.mkdir(parents=True)
        dst_200 = dl_dir / "w.safetensors"
        part_200 = dl_dir / "w.safetensors.part"
        val_200 = dl_dir / "w.safetensors.part.validator"
        part_200.write_bytes(b"OLD1" * 10)
        val_200.write_text('"etag-v1"', encoding="utf-8")

        runner_dl = setup_manager.LocalSetupRunner()

        class _CancelOn200Headers(dict):
            def get(self, key, default=None):
                if str(key).lower() == "content-length":
                    runner_dl._cancel.set()
                return super().get(key, default)

        resp_200 = mock.MagicMock()
        resp_200.__enter__.return_value = resp_200
        resp_200.status_code = 200
        resp_200.headers = _CancelOn200Headers({"Content-Length": "100", "ETag": '"etag-v2"'})
        resp_200.iter_content.return_value = iter([b"NEW2" * 25])
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=resp_200),
        ):
            with self.assertRaises(InterruptedError):
                runner_dl._download_file_resumable(
                    "https://cdn.example.com/w.safetensors", dst_200, 100, "test", 0, 100, dl_dir
                )
        self.assertFalse(part_200.exists())
        self.assertFalse(val_200.exists())
        self.assertFalse(dst_200.exists())

        # 5. R2-077: 5,000-digit Content-Range / Content-Length rejected cleanly before int()
        dl_big = tmp_path / "r2_dl_big"
        dl_big.mkdir(parents=True)
        dst_big = dl_big / "big.safetensors"
        part_big = dl_big / "big.safetensors.part"
        part_big.write_bytes(b"A" * 10)
        runner_big = setup_manager.LocalSetupRunner()

        resp_big_cr = mock.MagicMock()
        resp_big_cr.__enter__.return_value = resp_big_cr
        resp_big_cr.status_code = 206
        resp_big_cr.headers = {
            "Content-Range": "bytes 10-" + ("9" * 5000) + "/10000",
            "Content-Length": "9" * 5000,
        }
        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=resp_big_cr),
            mock.patch.object(runner_big._cancel, "wait", return_value=False),
        ):
            with self.assertRaises(RuntimeError) as ctx_big:
                runner_big._download_file_resumable(
                    "https://cdn.example.com/big.safetensors", dst_big, 10000, "big", 0, 100, dl_big
                )
        self.assertNotIn("Exceeds the limit", str(ctx_big.exception))
        self.assertFalse(part_big.exists())

        # 6. R2-078: 206 resume with mismatched strong ETag clears .part/.validator instead of splicing
        dl_etag = tmp_path / "r2_dl_etag"
        dl_etag.mkdir(parents=True)
        dst_etag = dl_etag / "etag.safetensors"
        part_etag = dl_etag / "etag.safetensors.part"
        val_etag = dl_etag / "etag.safetensors.part.validator"
        part_etag.write_bytes(b"A" * 50)
        val_etag.write_text('"etag-old"', encoding="utf-8")
        runner_etag = setup_manager.LocalSetupRunner()

        resp_bad_206 = mock.MagicMock()
        resp_bad_206.__enter__.return_value = resp_bad_206
        resp_bad_206.status_code = 206
        resp_bad_206.headers = {
            "Content-Range": "bytes 50-99/100",
            "Content-Length": "50",
            "ETag": '"etag-new"',
        }
        resp_bad_206.iter_content.return_value = iter([b"B" * 50])

        resp_clean_200 = mock.MagicMock()
        resp_clean_200.__enter__.return_value = resp_clean_200
        resp_clean_200.status_code = 200
        resp_clean_200.headers = {"Content-Length": "100", "ETag": '"etag-new"'}
        resp_clean_200.iter_content.return_value = iter([b"B" * 100])

        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", side_effect=[resp_bad_206, resp_clean_200]),
            mock.patch.object(runner_etag._cancel, "wait", return_value=False),
        ):
            runner_etag._download_file_resumable(
                "https://cdn.example.com/etag.safetensors", dst_etag, 100, "etag", 0, 100, dl_etag
            )
        self.assertEqual(dst_etag.read_bytes(), b"B" * 100)

        # 7. R2-080: zip download resume does NOT subtract existing_size from unrelated models_dir baseline_gb
        models_80 = tmp_path / "r2_80_models"
        sdcpp_80 = tmp_path / "r2_80_sdcpp"
        models_80.mkdir(parents=True)
        sdcpp_80.mkdir(parents=True)
        zip_dst = sdcpp_80 / "sd-cli-win-vulkan.zip"
        zip_part = sdcpp_80 / "sd-cli-win-vulkan.zip.part"
        zip_part.write_bytes(b"Z" * 100)
        runner_80 = setup_manager.LocalSetupRunner()
        fake_gib = 1024**3
        resp_zip_206 = mock.MagicMock()
        resp_zip_206.__enter__.return_value = resp_zip_206
        resp_zip_206.status_code = 206
        resp_zip_206.headers = {
            "Content-Range": f"bytes {fake_gib}-{fake_gib + 99}/{fake_gib + 100}",
            "Content-Length": "100",
        }
        resp_zip_206.iter_content.return_value = iter([b"Z" * 100])
        real_path_stat = Path.stat

        def _fake_zip_stat(p_self: Path, *a: Any, **kw: Any) -> Any:
            st_real = real_path_stat(p_self, *a, **kw)
            if p_self == zip_part:
                fake_sz = fake_gib if st_real.st_size <= 100 else (fake_gib + 100)
                return os.stat_result((*st_real[:6], fake_sz, *st_real[7:]))
            return st_real

        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=resp_zip_206),
            mock.patch.object(setup_manager, "_measure_models_downloaded_gb", return_value=5.0),
            mock.patch.object(Path, "stat", _fake_zip_stat),
            mock.patch.object(setup_manager.time, "time", side_effect=[100.0, 101.0, 102.0]),
        ):
            runner_80._download_file_resumable(
                "https://cdn.example.com/sd.zip", zip_dst, fake_gib + 100, "sdzip", 0, 100, models_80
            )
        # With existing_size NOT subtracted from unrelated models_dir (5.0 GB), baseline stays 5.0 -> 5.0 + 1.0 = 6.0 GB
        self.assertEqual(runner_80.get_status()["downloadedGb"], 6.0)

        # 8. R2-074: _single_key_cloud_probe forwards model=clean_model to resolve_default_auth_mode
        seen_hdrs: list[dict[str, str]] = []

        def _capture_probe_req(_method, _url, **kwargs):
            seen_hdrs.append(dict(kwargs.get("headers") or {}))
            return mock.MagicMock(status_code=200, headers={}, content=b'{"models":[]}', _content=b'{"models":[]}', _naiwa_decoded=True)

        with mock.patch("app.backends._safe_http_request", side_effect=_capture_probe_req):
            setup_manager._single_key_cloud_probe(
                clean_base="https://relay.example.com",
                probe_url="https://relay.example.com/v1beta/models",
                clean_model="gemini-2.5-flash-image",
                eff_proto="auto",
                raw_auth="auto",
                key_optional=False,
                has_query_key=False,
                probe_key="gem-key-123456",
                all_secrets=("gem-key-123456",),
                safe_ips=["93.184.216.34"],
                allow_loopback=False,
                allow_private_lan=False,
                is_exact=False,
                custom_headers=None,
                max_bytes=1024 * 1024,
                max_pages=2,
            )
        self.assertEqual(seen_hdrs[0].get("x-goog-api-key"), "gem-key-123456")

        # 9. R2-075: sibling loopback checks delegate to cloud_http.is_loopback_host()
        seen_allow_lb: list[bool] = []

        def _spy_resolve(url, *, allow_loopback=False, allow_private_lan=False):
            seen_allow_lb.append(bool(allow_loopback))
            return (False, [], "blocked_by_test")

        with mock.patch.object(cloud_http, "resolve_request_targets", side_effect=_spy_resolve):
            with self.assertRaises(ValueError):
                setup_manager.list_cloud_models("https://127.0.0.2:8000/v1", "sk-test-12345678")
            with self.assertRaises(ValueError):
                setup_manager.test_cloud_connection("https://localhost.:8000/v1", "sk-test-12345678")
            setup_manager.LocalSetupRunner()._fetch_ffmpeg_checksum_sha256("http://127.0.0.2:8000/checksums.sha256")
        self.assertEqual(seen_allow_lb, [True, True, True])

        # 10. R2-073: import_lora_from_bytes / local_path / stream fsync before atomic replace
        lora_dir = tmp_path / "r2_lora_fsync"
        hdr = json.dumps({"__metadata__": {"ok": "1"}}).encode("utf-8")
        st_bytes = len(hdr).to_bytes(8, "little") + hdr + b"\x00" * 16
        fsync_calls: list[int] = []
        real_fsync = os.fsync
        with mock.patch.object(setup_manager.os, "fsync", side_effect=lambda fd: (fsync_calls.append(fd), real_fsync(fd))):
            r_b = setup_manager.import_lora_from_bytes("naiwa_fsync_b.safetensors", st_bytes, lora_dir)
            src_st = tmp_path / "naiwa_fsync_src.safetensors"
            src_st.write_bytes(st_bytes)
            setup_manager.import_lora_from_local_path(src_st, lora_dir)
            setup_manager.import_lora_from_stream("naiwa_fsync_s.safetensors", io.BytesIO(st_bytes), len(st_bytes), lora_dir)
        self.assertGreaterEqual(len(fsync_calls), 3)
        self.assertTrue(Path(r_b["path"]).is_file())

        # 11. R2-086: POSIX open_local_folder detaches & reaps child cleanly
        posix_dir = tmp_path / "r2_posix_open"
        fake_proc = mock.Mock()
        reaped = threading.Event()
        fake_proc.wait.side_effect = lambda: (reaped.set(), 0)[1]
        with (
            mock.patch.object(setup_manager, "_is_safe_models_dir", return_value=True),
            mock.patch.object(setup_manager.os, "name", "posix"),
            mock.patch.object(setup_manager.platform, "system", return_value="Linux"),
            mock.patch.object(setup_manager.subprocess, "Popen", return_value=fake_proc) as m_popen,
        ):
            self.assertTrue(setup_manager.open_local_folder(posix_dir))
        self.assertTrue(reaped.wait(timeout=2.0))
        _, popen_kw = m_popen.call_args
        self.assertEqual(popen_kw.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(popen_kw.get("stdout"), subprocess.DEVNULL)
        self.assertEqual(popen_kw.get("stderr"), subprocess.DEVNULL)
        self.assertTrue(popen_kw.get("start_new_session"))
        self.assertTrue(popen_kw.get("close_fds"))

    def test_r3_setup_manager_fixes(self) -> None:
        import io
        from app import cloud_http

        tmp_path = Path(self._tmp.name)

        # 1. R3-051: _is_safe_models_dir & describe_models_dir_error reject existing regular files and subpaths beneath them
        not_a_dir = tmp_path / "not_a_dir.txt"
        not_a_dir.write_text("file content", encoding="utf-8")
        child_under_file = not_a_dir / "child_models"
        self.assertFalse(setup_manager._is_safe_models_dir(str(not_a_dir)))
        self.assertFalse(setup_manager._is_safe_models_dir(str(child_under_file)))
        err_file = setup_manager.describe_models_dir_error(str(not_a_dir))
        err_child = setup_manager.describe_models_dir_error(str(child_under_file))
        self.assertIsNotNone(err_file)
        self.assertIsNotNone(err_child)
        self.assertIn("文件夹", err_file or "")
        self.assertIn("文件夹", err_child or "")
        # Valid directory & non-existent child directory under existing dir stay accepted
        self.assertTrue(setup_manager._is_safe_models_dir(str(tmp_path)))
        self.assertTrue(setup_manager._is_safe_models_dir(str(tmp_path / "future_models_sub")))
        self.assertIsNone(setup_manager.describe_models_dir_error(str(tmp_path / "future_models_sub")))
        # start_sdcpp refuses regular file path synchronously before spawning background thread
        with self.assertRaises(ValueError):
            setup_manager.LocalSetupRunner().start_sdcpp(str(not_a_dir), existing_sdcpp=not_a_dir)

        # 2. R3-052: _fdopen_safe and LoRA import paths close raw fd if os.fdopen raises
        lora_dir = tmp_path / "r3_fd_guard"
        lora_dir.mkdir()
        hdr = json.dumps({"__metadata__": {"ok": "1"}}).encode("utf-8")
        st_bytes = len(hdr).to_bytes(8, "little") + hdr + b"\x00" * 16
        src_st = tmp_path / "r3_src.safetensors"
        src_st.write_bytes(st_bytes)
        closed_fds: list[int] = []
        real_close = os.close

        def _spy_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        with (
            mock.patch.object(setup_manager.os, "fdopen", side_effect=OSError("fdopen boom")),
            mock.patch.object(setup_manager.os, "close", side_effect=_spy_close),
        ):
            with self.assertRaises(OSError):
                setup_manager.import_lora_from_bytes("naiwa_fd_b.safetensors", st_bytes, lora_dir)
            with self.assertRaises(OSError):
                setup_manager.import_lora_from_local_path(src_st, lora_dir)
            with self.assertRaises(OSError):
                setup_manager.import_lora_from_stream("naiwa_fd_s.safetensors", io.BytesIO(st_bytes), len(st_bytes), lora_dir)
        self.assertEqual(len(closed_fds), 3)

        # 3. R3-053: _single_key_cloud_probe logs scrubbed debug message when fallback /models probe raises
        r404_fb = mock.MagicMock(status_code=404, headers={}, content=b"", _content=b"", _naiwa_decoded=True)
        secret_53 = "sk-r3-probe-fallback-secret-999"

        def _req_53(_m: str, u: str, **_kw: Any) -> mock.MagicMock:
            if u.rstrip("/").endswith("/v1/models"):
                return r404_fb
            raise RuntimeError(f"fallback failed with {secret_53}")

        with (
            mock.patch("app.cloud_http.resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_request", side_effect=_req_53),
            self.assertLogs("naiwa.setup", level="DEBUG") as cm_53,
        ):
            res_53 = setup_manager._single_key_cloud_probe(
                clean_base="https://api.example.com/v1",
                probe_url="https://api.example.com/v1/models",
                clean_model="",
                eff_proto="openai_edits",
                raw_auth="bearer",
                key_optional=False,
                has_query_key=False,
                probe_key=secret_53,
                all_secrets=(secret_53,),
                safe_ips=["93.184.216.34"],
                allow_loopback=False,
                allow_private_lan=False,
                is_exact=False,
                custom_headers=None,
                max_bytes=1024 * 1024,
                max_pages=2,
            )
        self.assertFalse(res_53["ok"])
        self.assertEqual(res_53["status_code"], 404)
        joined_logs = "\n".join(cm_53.output)
        self.assertIn("fallback /models probe failed", joined_logs)
        self.assertNotIn(secret_53, joined_logs)

        # 4. R3-054: _download_file_resumable delegates loopback origin check to cloud_http.is_loopback_host
        dl_lb = tmp_path / "r3_dl_lb"
        dl_lb.mkdir()
        for lb_url in (
            "http://127.0.0.2:19999/lb.zip",
            "http://localhost.:19999/lb.zip",
            "http://[::ffff:127.0.0.1]:19999/lb.zip",
        ):
            seen_lb_flags: list[bool] = []
            r_ok_lb = mock.MagicMock()
            r_ok_lb.__enter__.return_value = r_ok_lb
            r_ok_lb.status_code = 200
            r_ok_lb.headers = {"Content-Length": "4"}
            r_ok_lb.iter_content.return_value = iter([b"DATA"])

            def _spy_res_lb(u: str, *, allow_loopback: bool = False, allow_private_lan: bool = False):
                seen_lb_flags.append(bool(allow_loopback))
                return (False, ["127.0.0.1"], "")

            dest_lb = dl_lb / f"out_{abs(hash(lb_url))}.zip"
            with (
                mock.patch.object(cloud_http, "resolve_request_targets", side_effect=_spy_res_lb),
                mock.patch("app.backends._safe_http_stream", return_value=r_ok_lb),
            ):
                setup_manager.LocalSetupRunner()._download_file_resumable(lb_url, dest_lb, 4, "lb", 0, 100, dl_lb)
            self.assertEqual(seen_lb_flags, [True], f"allow_loopback should be True for {lb_url}")
            self.assertEqual(dest_lb.read_bytes(), b"DATA")

        # 5. R3-055: HTTP 206 resume compares matching validator namespace (Last-Modified vs Last-Modified even when 206 adds strong ETag)
        dl_55 = tmp_path / "r3_dl_55"
        dl_55.mkdir()
        dst_55 = dl_55 / "pkg.zip"
        part_55 = dl_55 / "pkg.zip.part"
        val_55 = dl_55 / "pkg.zip.part.validator"
        lm_date = "Wed, 21 Oct 2015 07:28:00 GMT"
        part_55.write_bytes(b"A" * 50)
        val_55.write_text(lm_date, encoding="utf-8")

        resp_206_cdn = mock.MagicMock()
        resp_206_cdn.__enter__.return_value = resp_206_cdn
        resp_206_cdn.status_code = 206
        resp_206_cdn.headers = {
            "Content-Range": "bytes 50-99/100",
            "Content-Length": "50",
            "Last-Modified": lm_date,
            "ETag": '"etag-cdn-edge"',
        }
        resp_206_cdn.iter_content.return_value = iter([b"B" * 50])

        with (
            mock.patch.object(cloud_http, "resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=resp_206_cdn),
        ):
            setup_manager.LocalSetupRunner()._download_file_resumable(
                "https://cdn.example.com/pkg.zip", dst_55, 100, "pkg", 0, 100, dl_55
            )
        self.assertEqual(dst_55.read_bytes(), (b"A" * 50) + (b"B" * 50))

        # 5b. R4-004: HTTP 206 returning weak ETag against a saved strong ETag resets .part/.validator and retries full 200
        dl_r4_004 = tmp_path / "r4_dl_004"
        dl_r4_004.mkdir()
        dst_r4 = dl_r4_004 / "model.bin"
        part_r4 = dl_r4_004 / "model.bin.part"
        val_r4 = dl_r4_004 / "model.bin.part.validator"
        part_r4.write_bytes(b"AAAA")
        val_r4.write_text('"strong-etag-v1"', encoding="utf-8")

        resp_weak_206 = mock.MagicMock()
        resp_weak_206.__enter__.return_value = resp_weak_206
        resp_weak_206.status_code = 206
        resp_weak_206.headers = {
            "Content-Range": "bytes 4-7/8",
            "Content-Length": "4",
            "ETag": 'W/"strong-etag-v2"',
        }
        resp_weak_206.iter_content.return_value = iter([b"BBBB"])

        resp_fresh_200 = mock.MagicMock()
        resp_fresh_200.__enter__.return_value = resp_fresh_200
        resp_fresh_200.status_code = 200
        resp_fresh_200.headers = {"Content-Length": "8", "ETag": '"strong-etag-v2"'}
        resp_fresh_200.iter_content.return_value = iter([b"CCCCCCCC"])

        seen_req_headers: list[dict[str, str]] = []
        stream_resps = iter([resp_weak_206, resp_fresh_200])

        def _spy_stream(_method: str, _url: str, **kw: Any) -> Any:
            seen_req_headers.append(dict(kw.get("headers") or {}))
            return next(stream_resps)

        runner_r4 = setup_manager.LocalSetupRunner()
        with (
            mock.patch.object(cloud_http, "resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", side_effect=_spy_stream),
            mock.patch.object(runner_r4._cancel, "wait", return_value=False),
        ):
            runner_r4._download_file_resumable(
                "https://cdn.example.com/model.bin", dst_r4, 8, "model", 0, 100, dl_r4_004
            )
        self.assertEqual(dst_r4.read_bytes(), b"CCCCCCCC")
        self.assertFalse(part_r4.exists())
        self.assertFalse(val_r4.exists())
        self.assertEqual(len(seen_req_headers), 2)
        self.assertEqual(seen_req_headers[0].get("If-Range"), '"strong-etag-v1"')
        self.assertNotIn("Range", seen_req_headers[1])
        self.assertNotIn("If-Range", seen_req_headers[1])

        # Verify 206 omitting ETag (with saved strong ETag) and 206 returning weak ETag (with saved Last-Modified) still resume
        dst_no_etag = dl_r4_004 / "no_etag.bin"
        (dl_r4_004 / "no_etag.bin.part").write_bytes(b"AAAA")
        (dl_r4_004 / "no_etag.bin.part.validator").write_text('"strong-etag-v1"', encoding="utf-8")
        resp_206_no_etag = mock.MagicMock()
        resp_206_no_etag.__enter__.return_value = resp_206_no_etag
        resp_206_no_etag.status_code = 206
        resp_206_no_etag.headers = {"Content-Range": "bytes 4-7/8", "Content-Length": "4"}
        resp_206_no_etag.iter_content.return_value = iter([b"BBBB"])
        with (
            mock.patch.object(cloud_http, "resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=resp_206_no_etag),
        ):
            setup_manager.LocalSetupRunner()._download_file_resumable(
                "https://cdn.example.com/no_etag.bin", dst_no_etag, 8, "no_etag", 0, 100, dl_r4_004
            )
        self.assertEqual(dst_no_etag.read_bytes(), b"AAAABBBB")

        dst_lm_weak = dl_r4_004 / "lm_weak.bin"
        (dl_r4_004 / "lm_weak.bin.part").write_bytes(b"AAAA")
        (dl_r4_004 / "lm_weak.bin.part.validator").write_text(lm_date, encoding="utf-8")
        resp_206_lm_weak = mock.MagicMock()
        resp_206_lm_weak.__enter__.return_value = resp_206_lm_weak
        resp_206_lm_weak.status_code = 206
        resp_206_lm_weak.headers = {
            "Content-Range": "bytes 4-7/8",
            "Content-Length": "4",
            "Last-Modified": lm_date,
            "ETag": 'W/"weak-edge"',
        }
        resp_206_lm_weak.iter_content.return_value = iter([b"BBBB"])
        with (
            mock.patch.object(cloud_http, "resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=resp_206_lm_weak),
        ):
            setup_manager.LocalSetupRunner()._download_file_resumable(
                "https://cdn.example.com/lm_weak.bin", dst_lm_weak, 8, "lm_weak", 0, 100, dl_r4_004
            )
        self.assertEqual(dst_lm_weak.read_bytes(), b"AAAABBBB")

        # 6. R3-056: resuming .zip.part inside models_dir==target_dir subtracts existing_size (no double-count in downloadedGb)
        ff_dir = tmp_path / "r3_56_ffmpeg"
        ff_dir.mkdir()
        ff_zip = ff_dir / "ffmpeg-lgpl-download.zip"
        ff_part = ff_dir / "ffmpeg-lgpl-download.zip.part"
        ff_part.write_bytes(b"F" * 100)
        runner_56 = setup_manager.LocalSetupRunner()
        fake_gib = 1024**3
        resp_ff_206 = mock.MagicMock()
        resp_ff_206.__enter__.return_value = resp_ff_206
        resp_ff_206.status_code = 206
        resp_ff_206.headers = {
            "Content-Range": f"bytes {fake_gib}-{fake_gib + 99}/{fake_gib + 100}",
            "Content-Length": "100",
        }
        resp_ff_206.iter_content.return_value = iter([b"F" * 100])
        real_stat = Path.stat

        def _fake_ff_stat(p_self: Path, *a: Any, **kw: Any) -> Any:
            st_r = real_stat(p_self, *a, **kw)
            if p_self == ff_part:
                sz = fake_gib if st_r.st_size <= 100 else (fake_gib + 100)
                return os.stat_result((*st_r[:6], sz, *st_r[7:]))
            return st_r

        with (
            mock.patch.object(cloud_http, "resolve_request_targets", return_value=(False, ["93.184.216.34"], "")),
            mock.patch("app.backends._safe_http_stream", return_value=resp_ff_206),
            mock.patch.object(Path, "stat", _fake_ff_stat),
            mock.patch.object(setup_manager.time, "time", side_effect=[100.0, 101.0, 102.0]),
        ):
            runner_56._download_file_resumable(
                "https://cdn.example.com/ffmpeg.zip", ff_zip, fake_gib + 100, "ffmpeg", 0, 100, ff_dir
            )
        # _measure_models_downloaded_gb(ff_dir) counted 1.0 GB for ffmpeg-lgpl-download.zip.part; subtracting prevents 2.0 GB double-count
        self.assertEqual(runner_56.get_status()["downloadedGb"], 1.0)


if __name__ == "__main__":
    unittest.main()

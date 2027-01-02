from __future__ import annotations

import copy
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image

from app.backends import GenerationResult, LocalQwenBackend, LocalSDCppBackend
from app.presets_loader import load_presets
from app.prompt_compiler import CompileRequest, compile_generation_tasks, compile_local_lora_instruction
from app.server import NaiwaServer, _resolve_unit_lora_spec, invalidate_environment_cache
from app.setup_manager import (
    import_lora_from_bytes,
    import_lora_from_local_path,
    inspect_environment,
    is_valid_safetensors_file,
    sanitize_lora_filename,
    scan_installed_character_loras,
)
from app.storage import StudioStorage

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_valid_safetensors_bytes(meta: dict[str, str] | None = None) -> bytes:
    header = {"__metadata__": meta or {"format": "pt", "test": "naiwa"}}
    header_bytes = json.dumps(header, ensure_ascii=False).encode("utf-8")
    return len(header_bytes).to_bytes(8, "little") + header_bytes + b"\x00" * 32


def _write_valid_safetensors(path: Path, meta: dict[str, str] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_make_valid_safetensors_bytes(meta))
    return path


def _make_fake_sdcpp_env(root: Path) -> tuple[Path, Path, Path]:
    sd_dir = root / "sdcpp"
    sd_dir.mkdir(parents=True, exist_ok=True)
    fake_sd = sd_dir / "sd-cli.exe"
    fake_sd.write_bytes(b"MZ-fake-sd-cli")
    if os.name != "nt":
        fake_sd.chmod(0o755)

    models_dir = root / "models"
    for rel in (
        "diffusion_models/qwen_image_2.1_int8_convrot.safetensors",
        "text_encoders/qwen3vl_8b_w4a8.safetensors",
        "vae/qwen_image_2.1_vae_bf16.safetensors",
    ):
        p = models_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"stub-weights")

    loras_dir = models_dir / "loras"
    loras_dir.mkdir(parents=True, exist_ok=True)
    return fake_sd, models_dir, loras_dir


class TestCharacterLoRAIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.data_dir = self.tmp_path / "studio_data"
        self.presets = load_presets(REPO_ROOT)
        self.storage = StudioStorage(REPO_ROOT, self.presets, data_dir=self.data_dir)
        invalidate_environment_cache()

    def tearDown(self) -> None:
        invalidate_environment_cache()
        self._tmp.cleanup()

    def test_variants_lora_metadata_loaded_and_validated(self) -> None:
        naiwa = self.presets.get_variant("naiwa", strict=True)
        lora = naiwa.get("lora")
        self.assertIsInstance(lora, dict)
        self.assertEqual(lora["trigger_word"], "naiwa_frog")
        self.assertAlmostEqual(float(lora["default_weight"]), 0.8, places=2)
        self.assertIn("naiwa-big-frog-qwen21", lora["file_prefixes"])

        # Copy presets into temp repo and verify strict validation rejects malformed lora blocks
        fake_repo = self.tmp_path / "fake_repo"
        shutil.copytree(REPO_ROOT / "presets", fake_repo / "presets")
        vpath = fake_repo / "presets" / "variants.json"
        raw = json.loads(vpath.read_text(encoding="utf-8"))

        bad_weight = copy.deepcopy(raw)
        bad_weight["variants"][0]["lora"]["default_weight"] = 3.5
        vpath.write_text(json.dumps(bad_weight, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_presets(fake_repo)

        bad_prefixes = copy.deepcopy(raw)
        bad_prefixes["variants"][0]["lora"]["file_prefixes"] = []
        vpath.write_text(json.dumps(bad_prefixes, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_presets(fake_repo)

    def test_storage_local_lora_mode_default_update_and_validation(self) -> None:
        pub = self.storage.get_public_settings()
        self.assertEqual(pub["local_lora_mode"], "auto")

        updated = self.storage.update_settings({"local_lora_mode": "off"})
        self.assertEqual(updated["local_lora_mode"], "off")

        reloaded = StudioStorage(REPO_ROOT, self.presets, data_dir=self.data_dir)
        self.assertEqual(reloaded.get_public_settings()["local_lora_mode"], "off")

        with self.assertRaises(ValueError):
            self.storage.update_settings({"local_lora_mode": "invalid_mode"})

    def test_safetensors_validation_prefix_boundary_and_safe_import(self) -> None:
        loras_dir = self.tmp_path / "loras"
        valid_naiwa = _write_valid_safetensors(loras_dir / "naiwa-big-frog-qwen21_c1-st2000.safetensors")
        valid_xiao = _write_valid_safetensors(loras_dir / "xiaonaiwa-qwen21_v1.safetensors")
        fake_png = loras_dir / "naiwa-fake.safetensors"
        fake_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        bad_html = loras_dir / "naiwa-html.safetensors"
        bad_html.write_text("<html>404 Not Found</html>", encoding="utf-8")

        self.assertTrue(is_valid_safetensors_file(valid_naiwa))
        self.assertFalse(is_valid_safetensors_file(fake_png))
        self.assertFalse(is_valid_safetensors_file(bad_html))

        # Verify `naiwa` prefix never matches `xiaonaiwa` even if only xiaonaiwa file exists
        only_xiao_dir = self.tmp_path / "only_xiao"
        _write_valid_safetensors(only_xiao_dir / "xiaonaiwa-qwen21_v1.safetensors")
        self.assertEqual(scan_installed_character_loras(self.presets.variants, [only_xiao_dir]), {})

        # Verify valid naiwa file is detected cleanly and corrupted ones are ignored
        found = scan_installed_character_loras(self.presets.variants, [loras_dir])
        self.assertIn("naiwa", found)
        self.assertEqual(found["naiwa"]["filename"], valid_naiwa.name)
        self.assertEqual(found["naiwa"]["trigger_word"], "naiwa_frog")
        self.assertEqual(found["naiwa"]["weight"], 0.8)

        # Filename sanitization & dangerous inputs
        self.assertEqual(sanitize_lora_filename("naiwa:bad>name.safetensors"), "naiwa_bad_name.safetensors")
        with self.assertRaises(ValueError):
            sanitize_lora_filename("not_lora.png")
        with self.assertRaises(ValueError):
            sanitize_lora_filename("CON.safetensors")

        # Safe local copy and byte import
        dst_dir = self.tmp_path / "imported_loras"
        res_local = import_lora_from_local_path(valid_naiwa, dst_dir)
        self.assertTrue(Path(res_local["path"]).is_file())
        self.assertEqual(res_local["filename"], valid_naiwa.name)

        res_bytes = import_lora_from_bytes("naiwa_custom_test.safetensors", _make_valid_safetensors_bytes(), dst_dir)
        self.assertTrue(Path(res_bytes["path"]).is_file())
        with self.assertRaises(ValueError):
            import_lora_from_bytes("naiwa_corrupt.safetensors", b"not-a-safetensors-file-at-all", dst_dir)
        with self.assertRaises(ValueError):
            import_lora_from_local_path(valid_xiao.parent / "naiwa-fake.safetensors", dst_dir)

    def test_compile_local_lora_instruction_scene_and_sticker(self) -> None:
        # Scene with style board & Chinese signboard
        req_scene = CompileRequest(
            char_ids=["naiwa"],
            gen_mode="single",
            creation_type="scene",
            scene_text="深夜下雨的街角便利店门口，手里举着一块木牌，木牌上清楚写着「摸鱼万岁」",
            style_mode="world",
            style_id="amber_noir_film",
            ratio="3:4",
        )
        task_scene = compile_generation_tasks(req_scene, self.presets)[0]
        orig_instruction = task_scene.instruction
        naiwa = self.presets.get_variant("naiwa", strict=True)
        lora_prompt = compile_local_lora_instruction(
            task_scene,
            trigger_word=naiwa["lora"]["trigger_word"],
            char_anchor=naiwa["identity_anchor"],
        )
        self.assertEqual(task_scene.instruction, orig_instruction)
        self.assertTrue(lora_prompt.startswith("naiwa_frog"))
        self.assertIn("摸鱼万岁", lora_prompt)
        self.assertNotIn("<image", lora_prompt)
        self.assertNotIn("三视图", lora_prompt)
        self.assertNotIn("参考图", lora_prompt)

        # Sticker mode
        req_sticker = CompileRequest(
            char_ids=["naiwa"],
            gen_mode="single",
            creation_type="sticker",
            action_preset_id="wave_hello",
            ratio="1:1",
        )
        task_sticker = compile_generation_tasks(req_sticker, self.presets)[0]
        sticker_prompt = compile_local_lora_instruction(
            task_sticker,
            trigger_word=naiwa["lora"]["trigger_word"],
            char_anchor=naiwa["identity_anchor"],
        )
        self.assertTrue(sticker_prompt.startswith("naiwa_frog"))
        self.assertIn("纯白", sticker_prompt)
        self.assertNotIn("<image", sticker_prompt)
        self.assertNotIn("参考图", sticker_prompt)

        # Back-view lookback & pure back-view de-confliction (no forced front belly)
        req_back_look = CompileRequest(
            char_ids=["naiwa"],
            gen_mode="single",
            creation_type="scene",
            scene_text="江南小石桥上背对镜头微微侧头回眸眺望远山",
            style_mode="world",
            style_id="shuimo_ink",
            ratio="9:16",
        )
        task_back_look = compile_generation_tasks(req_back_look, self.presets)[0]
        p_back_look = compile_local_lora_instruction(
            task_back_look,
            trigger_word=naiwa["lora"]["trigger_word"],
            char_anchor=naiwa["identity_anchor"],
        )
        self.assertNotIn("浅米白肚皮", p_back_look)
        self.assertIn("不强行扭转露出正面肚皮", p_back_look)

        req_pure_back = CompileRequest(
            char_ids=["naiwa"],
            gen_mode="single",
            creation_type="scene",
            scene_text="雨夜高架桥上纯背影静静眺望远方车流",
            style_mode="world",
            style_id="neon_rain_cyber",
            ratio="21:9",
        )
        task_pure_back = compile_generation_tasks(req_pure_back, self.presets)[0]
        p_pure_back = compile_local_lora_instruction(
            task_pure_back,
            trigger_word=naiwa["lora"]["trigger_word"],
            char_anchor=naiwa["identity_anchor"],
        )
        self.assertNotIn("浅米白肚皮", p_pure_back)
        self.assertIn("圆润饱满梨形背影轮廓", p_pure_back)
        self.assertNotIn("简洁平面一字小嘴", p_pure_back)

        # Pink-elephant head-ring fix & tactile-material override de-confliction
        req_prop_lego = CompileRequest(
            char_ids=["naiwa"],
            gen_mode="single",
            creation_type="scene",
            scene_text="拿着放大镜在乐高积木月球基地挥手",
            style_mode="custom",
            custom_style_text="真实微距玩具摄影，由亮面ABS乐高塑料积木拼搭而成",
            ratio="1:1",
        )
        task_prop_lego = compile_generation_tasks(req_prop_lego, self.presets)[0]
        p_prop_lego = compile_local_lora_instruction(
            task_prop_lego,
            trigger_word=naiwa["lora"]["trigger_word"],
            char_anchor=naiwa["identity_anchor"],
        )
        self.assertNotIn("挂环吊饰", p_prop_lego)
        self.assertIn("头顶圆润完整无多余配件", p_prop_lego)
        self.assertNotIn("圆润光滑卡通面部", p_prop_lego)

    def test_sdcpp_backend_lora_flags_zero_ref_and_prompt_prefix(self) -> None:
        fake_sd, models_dir, loras_dir = _make_fake_sdcpp_env(self.tmp_path)
        lora_file = _write_valid_safetensors(loras_dir / "naiwa-big-frog-qwen21_c1-st2000.safetensors")

        settings = {
            "local_backend_mode": "sdcpp",
            "local_lora_mode": "auto",
            "local_sdcpp_path": str(fake_sd),
            "local_sdcpp_models_dir": str(models_dir),
            "local_sdcpp_vram_gb": "4",
        }
        backend = LocalSDCppBackend(settings, self.storage.tmp_dir, presets=self.presets)

        req = CompileRequest(
            char_ids=["naiwa"],
            gen_mode="single",
            creation_type="scene",
            scene_text="樱花树下开心跳起来的画面",
            style_mode="world",
            style_id="luminous_watercolor",
            ratio="1:1",
        )
        task = compile_generation_tasks(req, self.presets)[0]
        self.assertGreaterEqual(len(task.reference_images), 1)

        captured: dict[str, object] = {}

        def _fake_run(sdcpp, cmd, output_path, **kwargs):
            captured["cmd"] = list(cmd)
            p_idx = cmd.index("--prompt-file") + 1
            captured["prompt"] = Path(cmd[p_idx]).read_text(encoding="utf-8")
            Image.new("RGB", (1024, 1024), (240, 220, 120)).save(output_path, "PNG")
            return (1024, 1024)

        out_png = self.tmp_path / "lora_out.png"
        lora_spec = {
            "char_id": "naiwa",
            "char_name": "大奶蛙",
            "path": str(lora_file),
            "filename": lora_file.name,
            "stem": lora_file.stem,
            "trigger_word": "naiwa_frog",
            "weight": 0.8,
            "char_anchor": self.presets.get_variant("naiwa")["identity_anchor"],
        }
        progress_msgs: list[str] = []
        with mock.patch("app.backends._detect_sdcpp_preferred_vulkan_backend", return_value="Vulkan0"), \
                mock.patch("app.backends._release_comfyui_vram_if_running"), \
                mock.patch.object(backend, "_run_sdcpp_command", side_effect=_fake_run):
            res = backend.generate_image(
                task=task,
                output_path=out_png,
                quality="base",
                seed=42,
                progress_cb=lambda c, t, m: progress_msgs.append(m),
                lora_spec=lora_spec,
            )

        cmd = captured["cmd"]
        assert isinstance(cmd, list)
        self.assertIn("--lora-model-dir", cmd)
        self.assertEqual(cmd[cmd.index("--lora-model-dir") + 1], str(loras_dir.resolve()))
        self.assertIn("--lora-apply-mode", cmd)
        self.assertEqual(cmd[cmd.index("--lora-apply-mode") + 1], "forward")
        self.assertIn("--cfg-scale", cmd)
        self.assertEqual(cmd[cmd.index("--cfg-scale") + 1], "1.0")
        # Strictly zero reference images passed to sd-cli when character LoRA is active
        self.assertNotIn("-r", cmd)

        prompt_text = str(captured["prompt"])
        self.assertTrue(prompt_text.startswith(f"<lora:{lora_file.stem}:0.8> naiwa_frog"))
        self.assertNotIn("<image", prompt_text)
        self.assertNotIn("三视图", prompt_text)

        self.assertEqual(res.reference_strategy, "character_lora_zero_ref")
        self.assertIsNotNone(res.lora_used)
        self.assertEqual(res.lora_used["charId"], "naiwa")
        self.assertTrue(any("专属增强" in m for m in progress_msgs))

    def test_unit_routing_rules_auto_off_qil_ref_group_and_batch(self) -> None:
        fake_sd, models_dir, loras_dir = _make_fake_sdcpp_env(self.tmp_path)
        lora_file = _write_valid_safetensors(loras_dir / "naiwa-big-frog-qwen21_c1-st2000.safetensors")

        fake_env = {
            "sdcpp_ready": True,
            "effective_local_engine": "qil",
            "installed_loras": {
                "naiwa": {
                    "char_id": "naiwa",
                    "char_name": "大奶蛙",
                    "path": str(lora_file),
                    "filename": lora_file.name,
                    "stem": lora_file.stem,
                    "trigger_word": "naiwa_frog",
                    "weight": 0.8,
                    "char_anchor": self.presets.get_variant("naiwa")["identity_anchor"],
                }
            },
        }
        base_settings = {
            "local_backend_mode": "auto",
            "local_lora_mode": "auto",
            "local_sdcpp_path": str(fake_sd),
            "local_sdcpp_models_dir": str(models_dir),
        }

        single_naiwa = compile_generation_tasks(CompileRequest(char_ids=["naiwa"], style_id="amber_noir_film"), self.presets)[0]
        single_xiao = compile_generation_tasks(CompileRequest(char_ids=["xiaonaiwa"], style_id="amber_noir_film"), self.presets)[0]
        group_pair = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa", "xiaonaiwa"], gen_mode="group", style_id="amber_noir_film"),
            self.presets,
        )[0]

        # 1. Auto mode + single naiwa + preset style -> eligible even when effective_local_engine is qil
        hit = _resolve_unit_lora_spec(REPO_ROOT, self.data_dir, base_settings, self.presets, single_naiwa, "world", env_info=fake_env)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["char_id"], "naiwa")

        # 2. Custom text style -> eligible
        hit_custom = _resolve_unit_lora_spec(REPO_ROOT, self.data_dir, base_settings, self.presets, single_naiwa, "custom", env_info=fake_env)
        self.assertIsNotNone(hit_custom)

        # 3. User uploaded style ref image -> NOT eligible (preserve user's style reference image)
        self.assertIsNone(_resolve_unit_lora_spec(REPO_ROOT, self.data_dir, base_settings, self.presets, single_naiwa, "ref", env_info=fake_env))

        # 4. local_lora_mode == "off" -> NOT eligible
        off_settings = {**base_settings, "local_lora_mode": "off"}
        self.assertIsNone(_resolve_unit_lora_spec(REPO_ROOT, self.data_dir, off_settings, self.presets, single_naiwa, "world", env_info=fake_env))

        # 5. Forced local_backend_mode == "qil" -> NOT eligible
        qil_settings = {**base_settings, "local_backend_mode": "qil"}
        self.assertIsNone(_resolve_unit_lora_spec(REPO_ROOT, self.data_dir, qil_settings, self.presets, single_naiwa, "world", env_info=fake_env))

        # 6. Untrained character & multi-char group -> NOT eligible
        self.assertIsNone(_resolve_unit_lora_spec(REPO_ROOT, self.data_dir, base_settings, self.presets, single_xiao, "world", env_info=fake_env))
        self.assertIsNone(_resolve_unit_lora_spec(REPO_ROOT, self.data_dir, base_settings, self.presets, group_pair, "world", env_info=fake_env))

        # 7. sdcpp not ready -> graceful fallback to reference flow
        no_sd_env = {**fake_env, "sdcpp_ready": False}
        self.assertIsNone(_resolve_unit_lora_spec(REPO_ROOT, self.data_dir, base_settings, self.presets, single_naiwa, "world", env_info=no_sd_env))

    def test_http_api_import_lora_open_dir_and_batch_execution(self) -> None:
        fake_sd, models_dir, loras_dir = _make_fake_sdcpp_env(self.tmp_path)
        self.storage.update_settings({
            "local_backend_mode": "auto",
            "local_lora_mode": "auto",
            "local_sdcpp_path": str(fake_sd),
            "local_sdcpp_models_dir": str(models_dir),
            "local_sdcpp_vram_gb": "4",
        })

        server = NaiwaServer(("127.0.0.1", 0), REPO_ROOT, data_dir=self.data_dir)
        port = server.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        try:
            # 1. Import via raw octet-stream (browser upload path)
            raw_st = _make_valid_safetensors_bytes({"trained": "big_naiwa"})
            req = urllib.request.Request(
                f"{base_url}/api/setup/import-lora",
                data=raw_st,
                method="POST",
                headers={
                    "Content-Type": "application/octet-stream",
                    "X-Lora-Filename": urllib.parse.quote("naiwa-big-frog-qwen21_c1-st2000.safetensors"),
                    "Origin": base_url,
                },
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(payload["matched_char"]["char_id"], "naiwa")
            self.assertEqual(payload["matched_char"]["char_name"], "大奶蛙")
            self.assertEqual(payload["environment"]["lora_ready_count"], 1)
            self.assertTrue((loras_dir / "naiwa-big-frog-qwen21_c1-st2000.safetensors").is_file())

            # 2. Invalid file header must return 400
            bad_req = urllib.request.Request(
                f"{base_url}/api/setup/import-lora",
                data=b"corrupt-non-safetensors-data-1234567890",
                method="POST",
                headers={
                    "Content-Type": "application/octet-stream",
                    "X-Lora-Filename": "naiwa-bad.safetensors",
                    "Origin": base_url,
                },
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=10)
            self.assertEqual(ctx.exception.code, 400)

            # 3. Open loras folder endpoint
            with mock.patch("app.server.open_local_folder", return_value=True) as m_open:
                open_req = urllib.request.Request(
                    f"{base_url}/api/setup/open-loras-dir",
                    data=b"{}",
                    method="POST",
                    headers={"Content-Type": "application/json", "Origin": base_url},
                )
                with urllib.request.urlopen(open_req, timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                    open_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(open_res["opened"])
                self.assertEqual(Path(open_res["loras_dir"]).resolve(), loras_dir.resolve())
                m_open.assert_called_once()

            # 4. Mixed batch job: naiwa uses LoRA on LocalSDCppBackend, xiaonaiwa falls back to LocalQwenBackend
            qil_calls: list[str] = []
            sd_lora_calls: list[dict[str, object]] = []

            def _fake_qil_gen(self_b, task, output_path, **kwargs):
                qil_calls.append(task.target_char_ids[0])
                Image.new("RGB", (512, 512), (200, 200, 200)).save(output_path, "PNG")
                return GenerationResult(
                    output_path=output_path,
                    seed=111,
                    width=512,
                    height=512,
                    elapsed_sec=1.2,
                    channel_used="local_qwen",
                    reference_strategy=task.reference_strategy,
                )

            def _fake_sd_gen(self_b, task, output_path, **kwargs):
                lspec = kwargs.get("lora_spec")
                sd_lora_calls.append({"char": task.target_char_ids[0], "lora": lspec})
                Image.new("RGB", (512, 512), (245, 225, 130)).save(output_path, "PNG")
                return GenerationResult(
                    output_path=output_path,
                    seed=222,
                    width=512,
                    height=512,
                    elapsed_sec=2.3,
                    channel_used="local_qwen",
                    reference_strategy="character_lora_zero_ref",
                    lora_used={"charId": "naiwa", "charName": "大奶蛙", "filename": lspec["filename"], "weight": 0.8},
                )

            mock_env = inspect_environment(REPO_ROOT, self.storage.get_internal_settings(), data_dir=self.data_dir)
            mock_env["effective_local_engine"] = "qil"
            mock_env["qil_ready"] = True
            mock_env["sdcpp_ready"] = True
            mock_env["local_ready"] = True

            with mock.patch("app.server._get_cached_environment", return_value=mock_env), \
                    mock.patch.object(LocalQwenBackend, "generate_image", _fake_qil_gen), \
                    mock.patch.object(LocalSDCppBackend, "generate_image", _fake_sd_gen):
                gen_req = urllib.request.Request(
                    f"{base_url}/api/generate",
                    data=json.dumps({
                        "channel": "local_qwen",
                        "quality": "base",
                        "genMode": "batch",
                        "charIds": ["naiwa", "xiaonaiwa"],
                        "creationType": "scene",
                        "styleMode": "world",
                        "worldId": "amber_noir_film",
                        "ratio": "1:1",
                        "scene": "雨夜街角便利店",
                    }).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json", "Origin": base_url},
                )
                with urllib.request.urlopen(gen_req, timeout=10) as resp:
                    self.assertEqual(resp.status, 202)
                    job = json.loads(resp.read().decode("utf-8"))

                # Poll until finished
                deadline = time.time() + 10.0
                final_job = job
                while time.time() < deadline:
                    with urllib.request.urlopen(f"{base_url}/api/jobs/{job['id']}", timeout=10) as jr:
                        final_job = json.loads(jr.read().decode("utf-8"))
                    if final_job["status"] in ("completed", "failed", "cancelled"):
                        break
                    time.sleep(0.05)

            self.assertEqual(final_job["status"], "completed", f"Job failed: {final_job}")
            self.assertEqual(len(sd_lora_calls), 1)
            self.assertEqual(sd_lora_calls[0]["char"], "naiwa")
            self.assertIsNotNone(sd_lora_calls[0]["lora"])
            self.assertEqual(qil_calls, ["xiaonaiwa"])
            items_by_char = {it["charId"]: it for it in final_job["items"]}
            self.assertEqual(items_by_char["naiwa"]["strategy"], "character_lora_zero_ref")
            self.assertEqual(items_by_char["naiwa"]["loraUsed"]["charName"], "大奶蛙")
            self.assertNotIn("loraUsed", items_by_char["xiaonaiwa"])
        finally:
            server.shutdown()
            server.jobs.shutdown(timeout=2.0)
            server.video_jobs.shutdown(timeout=2.0)
            server.server_close()


if __name__ == "__main__":
    unittest.main()

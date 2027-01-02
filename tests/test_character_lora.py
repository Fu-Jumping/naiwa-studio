from __future__ import annotations

import base64
import copy
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

import requests
from PIL import Image

from app import backends as backends_mod, cloud_image_profiles as cip, setup_manager as setup_manager_mod
from app.backends import CloudAPIError, CloudRefBackend, GenerationResult, LocalQwenBackend, LocalSDCppBackend
from app.presets_loader import load_presets
from app.prompt_compiler import CompiledTask, CompileRequest, compile_generation_tasks, compile_local_lora_instruction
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
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.data_dir = self.tmp_path / "studio_data"
        invalidate_environment_cache()
        self.addCleanup(invalidate_environment_cache)
        self.presets = load_presets(REPO_ROOT)
        self.storage = StudioStorage(REPO_ROOT, self.presets, data_dir=self.data_dir)

    def _patch_stub_sdcpp_model_files(self, byte_len: int = len(b"stub-weights")) -> None:
        stub_specs = {
            k: {**v, "expected_bytes": byte_len}
            for k, v in setup_manager_mod.SDCPP_MODEL_FILES.items()
        }
        patcher = mock.patch.dict(setup_manager_mod.SDCPP_MODEL_FILES, stub_specs)
        patcher.start()
        self.addCleanup(patcher.stop)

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
        self._patch_stub_sdcpp_model_files()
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
        self._patch_stub_sdcpp_model_files()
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
        self._patch_stub_sdcpp_model_files()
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
            server.shutdown_workers(timeout=2.0)
            server.shutdown()
            server.server_close()
            srv_thread.join(timeout=2.0)

    def test_r1_local_backends_vulkan_cache_rgb_retry_vram_and_lora_weight(self) -> None:
        self._patch_stub_sdcpp_model_files()
        fake_sd, models_dir, loras_dir = _make_fake_sdcpp_env(self.tmp_path)
        lora_file = _write_valid_safetensors(loras_dir / "naiwa-big-frog-qwen21_c1-st2000.safetensors")

        # R1-069: timeout / OSError / non-zero exit must NOT cache None; stdin=DEVNULL must be passed
        with backends_mod._SDCPP_BACKEND_CACHE_LOCK:
            backends_mod._SDCPP_BACKEND_CACHE.clear()
        seen_stdin: list[object] = []

        def _fake_timeout(*args, **kwargs):
            seen_stdin.append(kwargs.get("stdin"))
            raise subprocess.TimeoutExpired(cmd="sd-cli", timeout=4)

        with mock.patch("app.backends.subprocess.run", side_effect=_fake_timeout):
            self.assertIsNone(backends_mod._detect_sdcpp_preferred_vulkan_backend(fake_sd))
        self.assertEqual(seen_stdin, [subprocess.DEVNULL])
        with backends_mod._SDCPP_BACKEND_CACHE_LOCK:
            self.assertEqual(backends_mod._SDCPP_BACKEND_CACHE, {})

        with mock.patch(
            "app.backends.subprocess.run",
            return_value=mock.Mock(returncode=1, stderr="", stdout=""),
        ):
            self.assertIsNone(backends_mod._detect_sdcpp_preferred_vulkan_backend(fake_sd))
        with backends_mod._SDCPP_BACKEND_CACHE_LOCK:
            self.assertEqual(backends_mod._SDCPP_BACKEND_CACHE, {})

        vk_out = (
            "ggml_vulkan: 0 = NVIDIA GeForce RTX 4060 (NVIDIA) | uma: 0 | bf16: 1 | matrix cores: NV_coopmat2\n"
        )
        with mock.patch(
            "app.backends.subprocess.run",
            return_value=mock.Mock(returncode=0, stderr=vk_out, stdout=""),
        ):
            self.assertEqual(backends_mod._detect_sdcpp_preferred_vulkan_backend(fake_sd), "Vulkan0")
        with backends_mod._SDCPP_BACKEND_CACHE_LOCK:
            self.assertEqual(len(backends_mod._SDCPP_BACKEND_CACHE), 1)
            backends_mod._SDCPP_BACKEND_CACHE.clear()

        # R1-071: _ensure_clean_rgb_png retries transient PermissionError on os.replace
        rgba_png = self.tmp_path / "rgba_retry.png"
        Image.new("RGBA", (32, 32), (100, 120, 140, 200)).save(rgba_png, "PNG")
        real_replace = os.replace
        replace_calls = {"n": 0}

        def _flaky_replace(src, dst):
            replace_calls["n"] += 1
            if replace_calls["n"] < 3:
                raise PermissionError("transient defender lock")
            return real_replace(src, dst)

        with mock.patch("app.backends.os.replace", side_effect=_flaky_replace), mock.patch("app.backends.time.sleep"):
            sz = backends_mod._ensure_clean_rgb_png(rgba_png)
        self.assertEqual(sz, (32, 32))
        self.assertEqual(replace_calls["n"], 3)
        with Image.open(rgba_png) as im_rgb:
            self.assertEqual(im_rgb.mode, "RGB")

        # R1-074: _resolve_vram_budget_gb forwards system_ram_gb so low-RAM AMD/Intel clamps 4.0 -> 3.5 GB
        sd_low_ram = LocalSDCppBackend(
            {"local_sdcpp_vram_gb": "auto"},
            self.storage.tmp_dir,
            env_info={"primary_gpu": {"detected": True, "vendor": "intel", "vram_gb": 4.0}, "system_ram_gb": 8.0},
        )
        sd_high_ram = LocalSDCppBackend(
            {"local_sdcpp_vram_gb": "auto"},
            self.storage.tmp_dir,
            env_info={"primary_gpu": {"detected": True, "vendor": "intel", "vram_gb": 4.0}, "system_ram_gb": 16.0},
        )
        self.assertEqual(sd_low_ram._resolve_vram_budget_gb(), 3.5)
        self.assertEqual(sd_high_ram._resolve_vram_budget_gb(), 4.0)

        # R1-075: NaN / None / bool / inf LoRA weights safely default to 0.8 (never clamp NaN to 2.0 or TypeError)
        backend = LocalSDCppBackend(
            {
                "local_backend_mode": "sdcpp",
                "local_sdcpp_path": str(fake_sd),
                "local_sdcpp_models_dir": str(models_dir),
                "local_sdcpp_vram_gb": "4",
            },
            self.storage.tmp_dir,
            presets=self.presets,
        )
        task = compile_generation_tasks(CompileRequest(char_ids=["naiwa"], style_id="amber_noir_film"), self.presets)[0]
        for bad_w in (float("nan"), None, True, float("inf"), "not-a-number"):
            out_p = self.tmp_path / f"lora_w_{abs(hash(str(bad_w)))}.png"
            captured_p: list[str] = []

            def _fake_sd_run(sdcpp, cmd, output_path, **kw):
                captured_p.append(Path(cmd[cmd.index("--prompt-file") + 1]).read_text(encoding="utf-8"))
                Image.new("RGB", (64, 64), (240, 220, 120)).save(output_path, "PNG")
                return (64, 64)

            with mock.patch("app.backends._detect_sdcpp_preferred_vulkan_backend", return_value="Vulkan0"), \
                    mock.patch("app.backends._release_comfyui_vram_if_running"), \
                    mock.patch.object(backend, "_run_sdcpp_command", side_effect=_fake_sd_run):
                res = backend.generate_image(
                    task=task,
                    output_path=out_p,
                    seed=7,
                    lora_spec={
                        "char_id": "naiwa",
                        "path": str(lora_file),
                        "trigger_word": "naiwa_frog",
                        "weight": bad_w,
                    },
                )
            self.assertEqual(res.lora_used["weight"], 0.8, f"weight={bad_w!r}")
            self.assertTrue(captured_p[0].startswith(f"<lora:{lora_file.stem}:0.8> "), f"weight={bad_w!r}")

    def test_r1_cloud_security_ref_prep_and_parsing_regressions(self) -> None:
        # R1-058: _safe_http_request defaults allow_loopback=False, allow_private_lan=False (no URL auto-opening)
        with self.assertRaises(RuntimeError):
            backends_mod._safe_http_request("GET", "http://127.0.0.1:8188/system_stats", pinned_ip="127.0.0.1")
        with self.assertRaises(RuntimeError):
            backends_mod._safe_http_request("GET", "http://192.168.1.50:8188/system_stats", pinned_ip="192.168.1.50")

        # R1-059: fail closed if use_proxy=True while proxies={} (no silent unpinned direct DNS fallback)
        with mock.patch("app.backends._should_use_proxy", return_value=True), \
                mock.patch("app.backends.cloud_http.resolve_proxy_config", return_value={}):
            with self.assertRaises(RuntimeError):
                backends_mod._safe_http_request("GET", "https://api.example.com/v1/models", pinned_ip="")

        # R1-077: omitted timeout still passes explicit (12.0, 300.0) tuple to session.request
        captured_kw: dict[str, object] = {}

        class _DummyResp:
            status_code = 200
            headers = {"Content-Type": "application/json"}
            content = b"{}"
            raw = None

            def close(self) -> None:
                pass

        class _DummySess:
            def request(self, method, url, **kw):
                captured_kw.update(kw)
                return _DummyResp()

        with mock.patch("app.backends.cloud_http._resolve_proxy_decision", return_value=(False, {})), \
                mock.patch("app.backends.cloud_http._get_thread_session", return_value=_DummySess()), \
                mock.patch("app.backends.cloud_http.decode_response_content", return_value=b"{}"):
            backends_mod._safe_http_request("GET", "https://api.example.com/v1/models", pinned_ip="93.184.216.34")
        self.assertEqual(captured_kw.get("timeout"), (12.0, 300.0))

        # R1-060 & R1-079: blank canvas stays untouched & tier shrinking always reads immutable original bytes
        rng_img = Image.effect_noise((1200, 1200), 64.0).convert("RGB")
        ref_path = self.tmp_path / "noisy_ref.png"
        rng_img.save(ref_path, "PNG")
        ref_task = CompiledTask(
            target_char_ids=["naiwa"],
            label="t",
            reference_strategy="blank_canvas_first",
            canvas_size=(1024, 1024),
            canvas_color=(255, 255, 255),
            reference_images=[ref_path],
            instruction="test",
        )
        seen_inputs: list[bytes] = []
        cache = cip.get_global_ref_cache()
        orig_prepare = cache.prepare

        def _spy_prepare(raw_bytes: bytes, **kw):
            seen_inputs.append(raw_bytes)
            return orig_prepare(raw_bytes, **kw)

        prep_dir = self.tmp_path / "r1_060_prep"
        with mock.patch.object(cache, "prepare", side_effect=_spy_prepare):
            proc, tmp_files, did_drop = backends_mod._prepare_cloud_reference_inputs(
                ref_task,
                prep_dir,
                drop_blank_canvas=False,
                preserve_full_ref=True,
                budget_bytes_override=256_000,
            )
        try:
            self.assertFalse(did_drop)
            self.assertEqual(len(proc), 2)
            # Blank canvas at index 0 must keep exact 1024x1024 size (never shrunk to 512px)
            with Image.open(proc[0]) as blank_im:
                self.assertEqual(blank_im.size, (1024, 1024))
            # Every cache.prepare tier received the identical immutable original bytes
            self.assertGreaterEqual(len(seen_inputs), 2)
            self.assertEqual(len(set(seen_inputs)), 1)
            # Only the winning tier's encoded file was written to disk once
            cref_files = [p for p in prep_dir.iterdir() if p.name.startswith("cref_")]
            self.assertEqual(len(cref_files), 1)
        finally:
            for tp in tmp_files:
                tp.unlink(missing_ok=True)

        # R1-079: _recompress_paths_under_budget encodes every tier from immutable original bytes
        seen_recomp: list[bytes] = []

        def _spy_recomp(raw_bytes: bytes, **kw):
            seen_recomp.append(raw_bytes)
            return orig_prepare(raw_bytes, **kw)

        with mock.patch.object(cache, "prepare", side_effect=_spy_recomp):
            backends_mod._recompress_paths_under_budget([ref_path], budget_bytes=1)
        self.assertEqual(len(seen_recomp), 4)
        self.assertEqual(len(set(seen_recomp)), 1)

        # R1-061: shared tunnel/PaaS/DDNS suffixes must isolate tenants
        for host_suf in (
            "loca.lt", "ngrok-free.dev", "ngrok.app", "cpolar.top", "zeabur.app",
            "ts.net", "koyeb.app", "azurestaticapps.net", "azurecontainerapps.io",
            "gradio.live", "cfargotunnel.com", "serveo.net", "localhost.run",
            "sslip.io", "nip.io", "ddns.net", "pythonanywhere.com", "streamlit.app", "modal.run",
        ):
            self.assertFalse(
                backends_mod.same_credential_domain(f"https://alice.{host_suf}/v1", f"https://bob.{host_suf}/v1"),
                f"must isolate {host_suf}",
            )

        # R1-076: lowercase imageconfig -> canonical imageConfig + enable_interleave
        self.assertEqual(backends_mod._parse_unknown_param_name("Unknown parameter: 'imageconfig'"), "imageConfig")
        self.assertEqual(backends_mod._parse_unknown_param_name("Parameter imageconfig is not supported."), "imageConfig")
        self.assertEqual(backends_mod._parse_unknown_param_name("Parameter enable_interleave is not supported."), "enable_interleave")
        self.assertIsNone(backends_mod._parse_unknown_param_name("This model is not supported on this endpoint."))

        # R1-063 & R1-085: DashScope poll URL preserves query params and query dedup avoids duplicate keys
        poll_q = CloudRefBackend._build_dashscope_poll_url(
            "https://proxy.example.com/dashscope/api/v1/services/aigc/text2image/image-synthesis?token=abc&key=k1",
            "tid-42",
        )
        self.assertEqual(poll_q, "https://proxy.example.com/dashscope/api/v1/tasks/tid-42?token=abc&key=k1")
        self.assertEqual(
            backends_mod._filter_missing_query_params(poll_q, {"KEY": "k1", "extra": "1"}),
            {"extra": "1"},
        )
        self.assertIsNone(backends_mod._filter_missing_query_params(poll_q, {"token": "abc"}))

    def test_r1_cloud_protocols_retries_cancel_and_comfyui_regressions(self) -> None:
        out_im = Image.new("RGB", (64, 64), (100, 180, 90))
        for px_i in range(0, 64, 2):
            out_im.putpixel((px_i, px_i), (240, 60, 30))
        png_buf = io.BytesIO()
        out_im.save(png_buf, "PNG")
        out_png = png_buf.getvalue()
        out_b64 = base64.b64encode(out_png).decode("ascii")
        ok_json = json.dumps({"data": [{"b64_json": out_b64}]}).encode("utf-8")
        r1 = self.tmp_path / "c_r1.png"
        in_im = Image.new("RGB", (64, 64), (40, 90, 210))
        for px_i in range(0, 64, 2):
            in_im.putpixel((px_i, 63 - px_i), (250, 230, 40))
        in_im.save(r1, "PNG")
        task = CompiledTask(
            target_char_ids=["naiwa"],
            label="t",
            reference_strategy="direct_style_embed",
            canvas_size=(512, 512),
            canvas_color=(255, 255, 255),
            reference_images=[r1],
            instruction="test",
        )

        # R1-090(e): CloudRefBackend(None) does not raise AttributeError
        b_none = CloudRefBackend(None)
        self.assertEqual(b_none.model, "gpt-image-1")

        # R1-066: mid-flight ConnectionError must NOT failover to backup; ConnectTimeout DOES failover
        b_fo = CloudRefBackend({
            "cloud_api_base": "http://127.0.0.1:18080/v1",
            "cloud_backup_base": "http://127.0.0.1:18080/bk/v1",
            "cloud_api_key": "sk-fo",
            "cloud_model": "gpt-image-1",
        })
        fo_calls: list[str] = []

        def _mid_reset(method, url, **kw):
            fo_calls.append(url)
            raise requests.exceptions.ConnectionError("RemoteDisconnected('Remote end closed connection')")

        with mock.patch.object(b_fo, "_safe_send", side_effect=_mid_reset):
            with self.assertRaises(CloudAPIError) as ctx_mid:
                b_fo.generate_image(task, self.tmp_path / "mid.png")
        self.assertEqual(len(fo_calls), 1)
        self.assertTrue(ctx_mid.exception.billed_or_submitted)

        fo_calls.clear()

        def _both_connect_to(method, url, **kw):
            fo_calls.append(url)
            raise requests.exceptions.ConnectTimeout("connect timed out")

        with mock.patch.object(b_fo, "_safe_send", side_effect=_both_connect_to):
            with self.assertRaises(CloudAPIError) as ctx_bk:
                b_fo.generate_image(task, self.tmp_path / "bk.png")
        self.assertEqual(len(fo_calls), 2)
        self.assertIn("连接备用地址失败", str(ctx_bk.exception))

        # R1-081 & R1-082: case-insensitive headers, RecursionError on json.loads, UTF-8 Chinese error decode
        b_hdr = CloudRefBackend({"cloud_api_base": "http://127.0.0.1:18080/v1", "cloud_api_key": "sk-h"})
        r_ci = type("R", (), {
            "status_code": 429,
            "headers": {"CONTENT-TYPE": "application/json", "RETRY-AFTER": "3"},
            "content": b'{"error":{"message":"rate limit"}}',
            "text": '{"error":{"message":"rate limit"}}',
        })()
        with self.assertRaises(CloudAPIError) as ctx_ci:
            b_hdr._check_and_unwrap_response(r_ci, protocol="openai_edits")
        self.assertEqual(ctx_ci.exception.retry_after, 3.0)

        with mock.patch("app.backends.json.loads", side_effect=RecursionError("depth")):
            r_rec = type("R", (), {
                "status_code": 200,
                "headers": {"Content-Type": "application/json"},
                "content": b"[]",
                "text": "[]",
            })()
            _rb, _ct, pl_rec, _tr = b_hdr._check_and_unwrap_response(r_rec, protocol="openai_edits")
        self.assertIsNone(pl_rec)

        # R1-082: non-dict system / upload info / ComfyUI history entry handled safely
        with mock.patch.object(b_hdr, "_safe_send", return_value=type("R", (), {"status_code": 200, "headers": {}, "content": b'["not-dict"]', "text": '["not-dict"]'})()):
            with self.assertRaises(CloudAPIError):
                b_hdr._upload_comfyui_refs("http://127.0.0.1:8188", {}, {}, [r1], allow_loopback=True, cancel_event=None)

        # R1-084: _poll_async_image uses monotonic() loop (immune to wall-clock jump) and passes wall deadline
        seen_poll_deadlines: list[float] = []

        def _fake_mono_poll(method, url, **kw):
            seen_poll_deadlines.append(float(kw.get("deadline") or 0.0))
            raw = json.dumps({"status": "SUCCEEDED", "output": {"results": []}}).encode("utf-8")
            return type("A", (), {"response": type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": raw, "text": raw.decode()})()})()

        with mock.patch("app.backends.cloud_http.request_with_policy", side_effect=_fake_mono_poll), \
                mock.patch("app.backends.time.monotonic", side_effect=[1000.0, 1001.0, 1001.0]), \
                mock.patch("app.backends.time.time", return_value=5000.0):
            b_hdr._poll_async_image(
                "http://127.0.0.1:18080/tasks/1", {}, allow_loopback=True, cancel_event=None,
                protocol="dashscope_image", progress_cb=None, deadline_sec=60.0,
            )
        self.assertEqual(seen_poll_deadlines, [5059.0])

        # R1-090(b) & (c): strict hostname matching for openrouter/pollinations & >4 ComfyUI refs warning
        chat_bodies: list[dict[str, object]] = []
        b_or = CloudRefBackend({"cloud_api_base": "https://evil-openrouter.ai/v1", "cloud_api_key": "sk-o", "cloud_model": "gpt-4o"})
        with mock.patch.object(
            b_or,
            "_safe_send",
            side_effect=lambda m, u, **kw: (chat_bodies.append(kw.get("json") or {}), type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": ok_json, "text": ok_json.decode()})())[1],
        ):
            b_or._run_openai_chat("https://evil-openrouter.ai/v1", "sk-o", task, "draw", [r1], allow_loopback=False, cancel_event=None)
        self.assertNotIn("modalities", chat_bodies[0])

        pol_urls: list[str] = []
        b_pol = CloudRefBackend({"cloud_api_base": "https://fake-gen.pollinations.ai", "cloud_protocol": "pollinations"})
        with mock.patch(
            "app.backends.cloud_http.request_with_policy",
            side_effect=lambda m, u, **kw: (pol_urls.append(u), type("A", (), {"response": type("R", (), {"status_code": 200, "headers": {"Content-Type": "image/png"}, "content": out_png, "text": ""})()})())[1],
        ):
            b_pol._run_pollinations("https://fake-gen.pollinations.ai", "", task, "frog", 1, allow_loopback=False, cancel_event=None)
        self.assertIn("/prompt/", pol_urls[0])
        self.assertNotIn("/image/", pol_urls[0])

        cfy_up_warns: list[str] = []
        with mock.patch.object(
            b_hdr,
            "_safe_send",
            return_value=type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": b'{"name":"u.png"}', "text": '{"name":"u.png"}'})(),
        ):
            up_names = b_hdr._upload_comfyui_refs(
                "http://127.0.0.1:8188", {}, {}, [r1, r1, r1, r1, r1],
                allow_loopback=True, cancel_event=None, warnings_out=cfy_up_warns,
            )
        self.assertEqual(len(up_names), 4)
        self.assertTrue(any("4" in w for w in cfy_up_warns))

        # R1-087: _run_comfyui skips cancel_remote_task on ConnectTimeout
        b_cfy_to = CloudRefBackend({"cloud_api_base": "http://127.0.0.1:8188", "cloud_protocol": "comfyui", "cloud_model": "m.safetensors"})
        with mock.patch.object(b_cfy_to, "_safe_send", side_effect=requests.exceptions.ConnectTimeout("down")), \
                mock.patch.object(b_cfy_to, "cancel_remote_task") as m_cancel_cfy:
            with self.assertRaises(requests.exceptions.ConnectTimeout):
                b_cfy_to._run_comfyui("http://127.0.0.1:8188", "", task, "draw", 1, allow_loopback=True, cancel_event=None, progress_cb=None)
        m_cancel_cfy.assert_not_called()

        # R1-065: CloudRefBackend.generate_image progress callback is strictly monotonic through 85% and 100%
        prog_seq: list[int] = []
        b_prog = CloudRefBackend({"cloud_api_base": "http://127.0.0.1:18080/v1", "cloud_api_key": "sk-p", "cloud_model": "gpt-image-1"})
        with mock.patch.object(
            b_prog,
            "_safe_send",
            return_value=type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": ok_json, "text": ok_json.decode()})(),
        ):
            b_prog.generate_image(task, self.tmp_path / "prog_ok.png", progress_cb=lambda p, t, m: prog_seq.append(p))
        self.assertEqual(prog_seq, sorted(prog_seq))
        self.assertEqual(prog_seq[-2:], [85, 100])

        zh_bytes = '{"error":{"message":"图片过大"}}'.encode("utf-8")
        r_zh = type("R", (), {
            "status_code": 400,
            "headers": {"Content-Type": "application/json"},
            "content": zh_bytes,
            "text": zh_bytes.decode("latin-1"),
        })()
        self.assertIn("图片过大", backends_mod._decode_resp_text(r_zh))

        # R1-083: _safe_send tries fallback IP on ConnectTimeout and rewinds seekable file handle
        buf_fh = io.BytesIO(b"hello-file")
        seen_ips: list[str] = []
        seen_payloads: list[bytes] = []

        def _fake_sreq(method, url, *, pinned_ip, **kw):
            seen_ips.append(pinned_ip)
            f_obj = kw["files"][0][1][1]
            seen_payloads.append(f_obj.read())
            if len(seen_ips) == 1:
                raise requests.exceptions.ConnectTimeout("first ip unreachable")
            return type("R", (), {"status_code": 200})()

        with mock.patch("app.backends.cloud_http.resolve_request_targets", return_value=(False, ["1.1.1.1", "2.2.2.2"], "")), \
                mock.patch("app.backends._safe_http_request", side_effect=_fake_sreq):
            b_hdr._safe_send("POST", "https://api.example.com/v1", headers={}, allow_loopback=False, cancel_event=None, files=[("image", ("a.png", buf_fh, "image/png"))])
        self.assertEqual(seen_ips, ["1.1.1.1", "2.2.2.2"])
        self.assertEqual(seen_payloads, [b"hello-file", b"hello-file"])

        # R1-086 & R1-087 & R1-080: cancel_remote_task checks 2xx, forwards custom headers, short-circuits on ConnectTimeout
        b_cfy = CloudRefBackend({
            "cloud_api_base": "http://127.0.0.1:8188",
            "cloud_protocol": "comfyui",
            "cloud_custom_headers": {"X-Custom-Gate": "gate-1"},
        })
        seen_cancel_hdrs: list[dict[str, str]] = []
        with mock.patch.object(
            b_cfy,
            "_safe_send",
            side_effect=lambda m, u, **kw: (seen_cancel_hdrs.append(kw.get("headers") or {}), type("R", (), {"status_code": 500})())[1],
        ), mock.patch(
            "app.backends.cloud_http.request_with_policy",
            return_value=type("A", (), {"response": type("R", (), {"status_code": 200, "headers": {}, "content": b"{}", "text": "{}"})()})(),
        ):
            self.assertFalse(b_cfy.cancel_remote_task("comfyui", "tid-500", allow_loopback=True))
        self.assertEqual(seen_cancel_hdrs[0].get("X-Custom-Gate"), "gate-1")

        with mock.patch.object(b_cfy, "_safe_send", side_effect=requests.exceptions.ConnectTimeout("down")), \
                mock.patch("app.backends.cloud_http.request_with_policy") as m_stats:
            self.assertFalse(b_cfy.cancel_remote_task("comfyui", "tid-down", allow_loopback=True))
        m_stats.assert_not_called()

        # R1-089 & R1-090(a): HTTP 415 skips image[]->image retry and preserves native JSON custom_body types
        b_ed = CloudRefBackend({
            "cloud_api_base": "http://127.0.0.1:18080/v1",
            "cloud_api_key": "sk-ed",
            "cloud_model": "gpt-image-1",
            "cloud_custom_body": {"flag_opt": False, "nested": {"k": 1}},
        })
        ed_reqs: list[dict[str, object]] = []

        def _fake_415_then_json(method, url, **kw):
            ed_reqs.append({"data": kw.get("data"), "json": kw.get("json")})
            if len(ed_reqs) == 1:
                return type("R", (), {"status_code": 415, "headers": {}, "content": b"Unsupported image media type", "text": "Unsupported image media type"})()
            return type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": ok_json, "text": ok_json.decode()})()

        with mock.patch.object(b_ed, "_safe_send", side_effect=_fake_415_then_json):
            b_ed._run_openai_edits("http://127.0.0.1:18080/v1", "sk-ed", task, "draw", "512x512", "turbo", [r1, r1], allow_loopback=True, cancel_event=None)
        self.assertEqual(len(ed_reqs), 2)
        self.assertEqual(ed_reqs[0]["data"]["flag_opt"], "false")
        self.assertIs(ed_reqs[1]["json"]["flag_opt"], False)
        self.assertEqual(ed_reqs[1]["json"]["nested"], {"k": 1})

        # R1-080 & R1-090(d): DashScope strips user x-dashscope-async in sync mode and warns on unused special keys
        b_ds = CloudRefBackend({
            "cloud_api_base": "http://127.0.0.1:18080/api/v1",
            "cloud_api_key": "sk-ds",
            "cloud_model": "qwen-image-max",
            "cloud_protocol": "dashscope_image",
            "cloud_custom_headers": {"x-dashscope-async": "enable"},
            "cloud_custom_body": {"source_lang": "en"},
        })
        ds_hdrs_cap: list[dict[str, str]] = []
        ds_warns: list[str] = []
        with mock.patch.object(
            b_ds,
            "_safe_send",
            side_effect=lambda m, u, **kw: (ds_hdrs_cap.append(kw.get("headers") or {}), type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": ok_json, "text": ok_json.decode()})())[1],
        ):
            b_ds._run_dashscope_image("http://127.0.0.1:18080/api/v1", "sk-ds", task, "draw", "1024*1024", [r1], allow_loopback=True, cancel_event=None, progress_cb=None, warnings_out=ds_warns)
        self.assertFalse(any(k.lower() == "x-dashscope-async" for k in ds_hdrs_cap[0]))
        self.assertTrue(any("source_lang" in w for w in ds_warns))

        # R1-092: Gemini "thought":"false" + multi-candidate safety + classified SSE error category
        b_gem = CloudRefBackend({
            "cloud_api_base": "http://127.0.0.1:18080",
            "cloud_api_key": "sk-g",
            "cloud_model": "gemini-2.5-flash-image",
            "cloud_protocol": "gemini_native",
        })
        gem_multi = json.dumps({
            "candidates": [
                {"finishReason": "IMAGE_SAFETY", "content": {"parts": []}},
                {"finishReason": "STOP", "content": {"parts": [{"thought": "false", "inlineData": {"mimeType": "image/png", "data": out_b64}}]}},
            ]
        }).encode("utf-8")
        with mock.patch.object(
            b_gem,
            "_safe_send",
            return_value=type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": gem_multi, "text": gem_multi.decode()})(),
        ):
            res_gem = b_gem.generate_image(task, self.tmp_path / "gem_ok.png")
        self.assertTrue(res_gem.output_path.is_file())

        with mock.patch.object(
            b_gem,
            "_safe_send",
            return_value=type("R", (), {"status_code": 200, "headers": {"Content-Type": "application/json"}, "content": b"{}", "text": "{}"})(),
        ), mock.patch(
            "app.backends.cloud_parsers.extract_media_candidates",
            return_value={"items": [], "errors": ["insufficient_quota: balance too low"]},
        ):
            with self.assertRaises(CloudAPIError) as ctx_sse:
                b_gem.generate_image(task, self.tmp_path / "gem_err.png")
        self.assertEqual(ctx_sse.exception.category, "billing")

        # R1-093: text-only & muted ComfyUI LoadImage skip _prepare_cloud_reference_inputs
        b_muted = CloudRefBackend({
            "cloud_api_base": "http://127.0.0.1:8188",
            "cloud_protocol": "comfyui",
            "comfyui_workflow": {
                "nodes": [
                    {"id": 1, "type": "LoadImage", "mode": 2, "inputs": [], "widgets_values": ["x.png"]},
                    {"id": 2, "type": "CLIPTextEncode", "mode": 0, "inputs": [], "widgets_values": ["hi"]},
                ],
                "links": [],
            },
        })
        with mock.patch("app.backends._prepare_cloud_reference_inputs", side_effect=AssertionError("must skip ref prep")), \
                mock.patch.object(b_muted, "_run_comfyui", return_value=(out_png, "image/png", {}, {}, {})):
            res_muted = b_muted.generate_image(task, self.tmp_path / "muted_out.png")
        self.assertTrue(res_muted.output_path.is_file())

        # R1-094: safety/region 403 does NOT rotate keys or fail over to backup
        b_noret = CloudRefBackend({
            "cloud_api_base": "http://127.0.0.1:18080/v1",
            "cloud_backup_base": "http://127.0.0.1:18080/bk/v1",
            "cloud_api_key": "k1,k2",
            "cloud_model": "gpt-image-1",
        })
        noret_hits = {"n": 0}

        def _region_403(method, url, **kw):
            noret_hits["n"] += 1
            raw = b'{"error":{"message":"Country, region, or territory not supported"}}'
            return type("R", (), {"status_code": 403, "headers": {"Content-Type": "application/json"}, "content": raw, "text": raw.decode()})()

        with mock.patch.object(b_noret, "_safe_send", side_effect=_region_403):
            with self.assertRaises(CloudAPIError) as ctx_reg:
                b_noret.generate_image(task, self.tmp_path / "reg.png")
        self.assertEqual(ctx_reg.exception.category, "region")
        self.assertEqual(noret_hits["n"], 1)

        # R1-127: _effective_auth_mode forwards model=self.model when supported and handles protocol="auto"
        b_auth = CloudRefBackend({
            "cloud_api_base": "https://relay.example.com",
            "cloud_model": "gemini-2.5-flash-image",
            "cloud_protocol": "auto",
        })
        self.assertEqual(b_auth._effective_auth_mode("auto"), "x_goog_api_key")
        seen_auth_models: list[str] = []

        def _fake_resolve_auth(protocol: str, api_base: str = "", auth_mode: str = "auto", model: str = "") -> str:
            seen_auth_models.append(model)
            return "x_goog_api_key"

        with mock.patch("app.backends.cloud_http.resolve_default_auth_mode", side_effect=_fake_resolve_auth):
            self.assertEqual(b_auth._effective_auth_mode("auto"), "x_goog_api_key")
        self.assertEqual(seen_auth_models, ["gemini-2.5-flash-image"])

        # R1-177: discover_comfyui_workflows overrides colliding ?path=evil while keeping ?token=abc and bare host:port
        seen_wf_urls: list[str] = []

        def _cap_wf(method, url, **kw):
            seen_wf_urls.append(url)
            return type("A", (), {"response": type("R", (), {"status_code": 200, "headers": {}, "content": b"[]", "text": "[]"})()})()

        with mock.patch("app.backends.cloud_http.request_with_policy", side_effect=_cap_wf):
            b_cfy.discover_comfyui_workflows(base="127.0.0.1:8188?token=abc&path=evil", allow_loopback=True)
        self.assertEqual(seen_wf_urls, ["http://127.0.0.1:8188/v2/userdata?token=abc&path=workflows"])


if __name__ == "__main__":
    unittest.main()

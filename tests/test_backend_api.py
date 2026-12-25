from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

import requests
from PIL import Image

from app.server import create_server

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestBackendAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "studio_data"
        self.server = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=self.data_dir)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _wait_job(self, job_id: str, timeout: float = 15.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = requests.get(f"{self.base}/api/jobs/{job_id}", timeout=5)
            r.raise_for_status()
            job = r.json()
            if job["status"] in ("completed", "failed", "cancelled"):
                return job
            time.sleep(0.1)
        self.fail(f"Job {job_id} did not finish within {timeout}s")

    def test_bootstrap_and_setup_inspect(self) -> None:
        r = requests.get(f"{self.base}/api/bootstrap", timeout=5)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(len(data["presets"]["variants"]), 8)
        self.assertEqual(len(data["presets"]["styles"]), 12)
        self.assertGreaterEqual(len(data["sessions"]), 4)
        self.assertNotIn("cloud_api_key", data["settings"])

        ins = requests.get(f"{self.base}/api/setup/inspect", timeout=5)
        self.assertEqual(ins.status_code, 200)
        self.assertIn("recommended_channel", ins.json())

    def test_multi_image_demo_generation_caption_and_zip_export(self) -> None:
        # 1. Generate 2 variations at 1:1 ratio with solid_bg
        resp = requests.post(
            f"{self.base}/api/generate",
            json={
                "charIds": ["naidan"],
                "genMode": "single",
                "genCount": 2,
                "styleMode": "world",
                "worldId": "azure_horizon",
                "ratio": "1:1",
                "scene": "开心大笑表情特写",
                "solidBg": True,
                "channel": "demo",
            },
            timeout=5,
        )
        self.assertEqual(resp.status_code, 202)
        job = self._wait_job(resp.json()["id"])
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["completedCount"], 2)
        self.assertEqual(len(job["items"]), 2)

        # Verify actual output image dimensions match 1:1 (1024x1024)
        first_item = job["items"][0]
        img_resp = requests.get(f"{self.base}/{first_item['image']}", timeout=5)
        self.assertEqual(img_resp.status_code, 200)
        with Image.open(io.BytesIO(img_resp.content)) as im:
            self.assertEqual(im.size, (1024, 1024))

        # 2. Apply real server-side Pillow post-caption
        cap_resp = requests.post(
            f"{self.base}/api/works/{first_item['id']}/caption",
            json={"captionStyle": "redbar", "captionText": "今天也很努力"},
            timeout=5,
        )
        self.assertEqual(cap_resp.status_code, 200)
        cap_item = cap_resp.json()
        self.assertTrue(cap_item["captionedImage"].startswith("data/captioned/"))

        # 3. Export real ZIP containing both images
        ids = [it["id"] for it in job["items"]]
        zip_resp = requests.post(f"{self.base}/api/works/export-zip", json={"workIds": ids}, timeout=5)
        self.assertEqual(zip_resp.status_code, 200)
        self.assertEqual(zip_resp.headers.get("Content-Type"), "application/zip")
        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            names = zf.namelist()
            self.assertEqual(len(names), 2)

    def test_upload_validation_and_security_boundaries(self) -> None:
        # 1. Valid PNG upload succeeds
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (100, 150, 200)).save(buf, "PNG")
        up_ok = requests.post(
            f"{self.base}/api/uploads/style-ref",
            files={"file": ("mood.png", buf.getvalue(), "image/png")},
            timeout=5,
        )
        self.assertEqual(up_ok.status_code, 200)
        self.assertTrue(up_ok.json()["url"].startswith("data/uploads/"))

        # 2. Bad extension rejected
        up_bad_ext = requests.post(
            f"{self.base}/api/uploads/style-ref",
            files={"file": ("evil.exe", b"MZ1234", "application/octet-stream")},
            timeout=5,
        )
        self.assertEqual(up_bad_ext.status_code, 400)

        # 3. Fake PNG bytes rejected
        up_fake = requests.post(
            f"{self.base}/api/uploads/style-ref",
            files={"file": ("fake.png", b"not a real png", "image/png")},
            timeout=5,
        )
        self.assertEqual(up_fake.status_code, 400)

        # 4. Path traversal & sensitive internal JSON exposure under /data/ strictly blocked!
        trav = requests.get(f"{self.base}/assets/..%2Fstart.py", timeout=5)
        self.assertIn(trav.status_code, (403, 404))
        secret_file = requests.get(f"{self.base}/data/settings.json", timeout=5)
        self.assertEqual(secret_file.status_code, 404)
        sessions_file = requests.get(f"{self.base}/data/sessions.json", timeout=5)
        self.assertEqual(sessions_file.status_code, 404)

        # 5. Cross-origin CSRF blocked on mutating requests
        csrf_res = requests.post(
            f"{self.base}/api/sessions",
            headers={"Origin": "https://evil.example"},
            json={"title": "csrf"},
            timeout=5,
        )
        self.assertEqual(csrf_res.status_code, 403)

        # 6. Arbitrary executable in local_qil_path rejected
        bad_qil = requests.put(
            f"{self.base}/api/settings",
            json={"local_qil_path": r"C:\Windows\System32\cmd.exe"},
            timeout=5,
        )
        self.assertEqual(bad_qil.status_code, 400)

        # 7. API Key masking + changing cloud_api_base auto-clears stored key
        put_res = requests.put(
            f"{self.base}/api/settings",
            json={"cloud_api_base": "https://api.openai.com/v1", "cloud_api_key": "sk-super-secret-value-9988"},
            timeout=5,
        )
        self.assertEqual(put_res.status_code, 200)
        pub = put_res.json()
        self.assertNotIn("sk-super-secret-value-9988", json.dumps(pub))
        self.assertTrue(pub["cloud_api_key_set"])
        self.assertIn("****", pub["cloud_api_key_masked"])

        changed_base = requests.put(
            f"{self.base}/api/settings",
            json={"cloud_api_base": "https://other.example/v1"},
            timeout=5,
        )
        self.assertEqual(changed_base.status_code, 200)
        self.assertFalse(changed_base.json()["cloud_api_key_set"])

    def test_two_step_custom_character_creation(self) -> None:
        prev = requests.post(
            f"{self.base}/api/custom-characters/preview",
            json={"name": "企鹅", "trait": "黑背小翅膀橘色扁嘴", "baseCharId": "xiaonaiwa", "channel": "demo"},
            timeout=5,
        )
        self.assertEqual(prev.status_code, 200)
        pdata = prev.json()
        self.assertEqual(pdata["name"], "奶企鹅")

        saved = requests.post(
            f"{self.base}/api/custom-characters/save",
            json={
                "name": pdata["name"],
                "trait": pdata["trait"],
                "baseCharId": pdata["baseCharId"],
                "previewUrl": pdata["previewUrl"],
            },
            timeout=5,
        )
        self.assertEqual(saved.status_code, 201)
        char_obj = saved.json()
        self.assertEqual(char_obj["name"], "奶企鹅")
        thumb_resp = requests.get(f"{self.base}/{char_obj['thumb_path']}", timeout=5)
        self.assertEqual(thumb_resp.status_code, 200)
        with Image.open(io.BytesIO(thumb_resp.content)) as im:
            self.assertEqual(im.size, (512, 512))

        # Verify generating directly with the newly saved custom character succeeds (resolves data/custom_chars!)
        gen = requests.post(
            f"{self.base}/api/generate",
            json={
                "charIds": [char_obj["id"]],
                "genMode": "single",
                "genCount": 1,
                "styleMode": "world",
                "worldId": "azure_horizon",
                "ratio": "3:4",
                "scene": "站在南极冰川上挥手",
                "channel": "demo",
            },
            timeout=5,
        )
        self.assertEqual(gen.status_code, 202)
        job = self._wait_job(gen.json()["id"])
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["completedCount"], 1)

        # Deleting custom character removes it cleanly
        del_resp = requests.delete(f"{self.base}/api/custom-characters/{char_obj['id']}", timeout=5)
        self.assertEqual(del_resp.status_code, 200)
        self.assertTrue(del_resp.json()["deleted"])
        self.assertEqual(del_resp.json()["customCharacters"], [])

        # Whitespace or single "奶" name rejected
        bad_name = requests.post(
            f"{self.base}/api/custom-characters/preview",
            json={"name": "奶", "trait": "测试特征", "baseCharId": "naiwa", "channel": "demo"},
            timeout=5,
        )
        self.assertEqual(bad_name.status_code, 400)

    def test_dns_rebinding_origin_and_env_key_exfiltration_guards(self) -> None:
        import os
        from unittest import mock

        # 1. DNS-rebinding Host header blocked
        bad_host = requests.get(f"{self.base}/api/health", headers={"Host": "localhost.evil.com"}, timeout=5)
        self.assertEqual(bad_host.status_code, 403)
        bad_port_host = requests.get(f"{self.base}/api/health", headers={"Host": "127.0.0.1:1"}, timeout=5)
        self.assertEqual(bad_port_host.status_code, 403)

        # 2. Malformed Origin, implicit default-port Origin, https Origin, Host w/ path, UNC path, and Sec-Fetch-Site blocked
        bad_origin = requests.post(
            f"{self.base}/api/sessions",
            headers={"Origin": "http://[::1"},
            json={"title": "bad"},
            timeout=5,
        )
        self.assertEqual(bad_origin.status_code, 403)
        for bad_orig_val in ("http://127.0.0.1", "https://localhost", f"https://127.0.0.1:{self.port}"):
            r_orig = requests.post(
                f"{self.base}/api/sessions",
                headers={"Origin": bad_orig_val},
                json={"title": "bad"},
                timeout=5,
            )
            self.assertEqual(r_orig.status_code, 403, f"Should reject Origin={bad_orig_val}")
        bad_host_path = requests.get(
            f"{self.base}/api/health",
            headers={"Host": f"127.0.0.1:{self.port}/evil"},
            timeout=5,
        )
        self.assertEqual(bad_host_path.status_code, 403)
        unc_req = requests.get(f"{self.base}/%5C%5Cevil.invalid%5Cshare%5Ca.png", timeout=5)
        self.assertIn(unc_req.status_code, (403, 404))
        bad_sfs = requests.post(
            f"{self.base}/api/sessions",
            headers={"Sec-Fetch-Site": "same-site"},
            json={"title": "bad"},
            timeout=5,
        )
        self.assertEqual(bad_sfs.status_code, 403)

        # 2b. SSRF guard blocks CGNAT 100.64.0.0/10, invalid port URLs, and 307 redirects on CloudRefBackend
        from app.backends import CloudRefBackend, _is_safe_public_url
        from app.prompt_compiler import CompiledTask

        self.assertFalse(_is_safe_public_url("http://100.64.0.1/img.png"))
        self.assertFalse(_is_safe_public_url("https://cdn.example.com:99999/img.png"))
        fake_resp = mock.Mock(status_code=307, text="redirect", headers={"Location": "http://127.0.0.1:8188/"})
        with mock.patch("app.backends.requests.post", return_value=fake_resp) as m_post:
            cb = CloudRefBackend(
                {"cloud_api_base": "https://api.example.com/v1", "cloud_api_key": "sk-test-12345678", "cloud_model": "gpt-image-1"},
                tmp_dir=self.data_dir / "tmp",
            )
            dummy_task = CompiledTask(
                target_char_ids=["naiwa"],
                label="大奶蛙",
                reference_strategy="solid_white_canvas",
                canvas_size=(512, 512),
                canvas_color=(255, 255, 255),
                reference_images=[REPO_ROOT / "assets/characters/naiwa/sheet.png"],
                instruction="test",
            )
            with self.assertRaises(RuntimeError):
                cb.generate_image(dummy_task, self.data_dir / "tmp" / "out.png")
            self.assertEqual(m_post.call_args.kwargs.get("allow_redirects"), False)

        # 3. HEAD requests work cleanly without body
        head_res = requests.head(f"{self.base}/api/health", timeout=5)
        self.assertEqual(head_res.status_code, 200)
        self.assertEqual(head_res.content, b"")

        # 4. Transactional settings update: failing validation MUST NOT partially mutate valid fields
        before_scheme = requests.get(f"{self.base}/api/settings", timeout=5).json()["color_scheme"]
        bad_put = requests.put(
            f"{self.base}/api/settings",
            json={"color_scheme": "light" if before_scheme != "light" else "dark", "local_qil_path": r"C:\Windows\notepad.exe"},
            timeout=5,
        )
        self.assertEqual(bad_put.status_code, 400)
        after_scheme = requests.get(f"{self.base}/api/settings", timeout=5).json()["color_scheme"]
        self.assertEqual(before_scheme, after_scheme)

        # 5. Env NAIWA_CLOUD_API_KEY MUST NOT be forwarded to an attacker cloud_api_base when NAIWA_CLOUD_API_BASE is unset!
        with mock.patch.dict(os.environ, {"NAIWA_CLOUD_API_KEY": "sk-env-secret-12345678"}, clear=False):
            os.environ.pop("NAIWA_CLOUD_API_BASE", None)
            requests.put(
                f"{self.base}/api/settings",
                json={"cloud_api_base": "https://attacker.example/v1", "clear_cloud_api_key": True},
                timeout=5,
            )
            internal = self.server.storage.get_internal_settings()
            self.assertEqual(internal["cloud_api_key"], "")

    def test_input_validation_non_destructive_replace_and_orphan_cleanup(self) -> None:
        # Bad types / NaN / unknown worldId / empty ZIP -> HTTP 400 (never 500!)
        for payload in (
            {"charIds": "naiwa", "channel": "demo"},
            {"charIds": ["naiwa"], "genCount": "2", "channel": "demo"},
            {"charIds": ["naiwa"], "genCount": 99, "channel": "demo"},
            {"charIds": ["naiwa"], "styleMode": "world", "worldId": "no_such_style", "channel": "demo"},
            {"charIds": ["naiwa"], "rerollWorkId": "missing_work_id", "channel": "demo"},
        ):
            r = requests.post(f"{self.base}/api/generate", json=payload, timeout=5)
            self.assertEqual(r.status_code, 400, f"Expected 400 for {payload}, got {r.status_code}: {r.text}")

        nan_resp = requests.post(
            f"{self.base}/api/sessions",
            data=b'{"title": NaN}',
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        self.assertEqual(nan_resp.status_code, 400)

        empty_zip = requests.post(f"{self.base}/api/works/export-zip", json={"workIds": ["missing_id"]}, timeout=5)
        self.assertEqual(empty_zip.status_code, 400)

        # Create fresh session (must start genuinely EMPTY with runs == []), then test keep_versions=False
        sess = requests.post(f"{self.base}/api/sessions", json={"title": "覆盖测试"}, timeout=5).json()
        self.assertEqual(sess["runs"], [])
        sid = sess["id"]
        g1 = requests.post(
            f"{self.base}/api/generate",
            json={"sessionId": sid, "charIds": ["naiwa"], "genCount": 1, "scene": "测试一", "channel": "demo"},
            timeout=5,
        )
        j1 = self._wait_job(g1.json()["id"])
        w1 = j1["items"][0]
        # Apply caption, verify file exists on disk, then clear caption to empty -> resets to none
        cap1 = requests.post(
            f"{self.base}/api/works/{w1['id']}/caption",
            json={"captionStyle": "topstroke", "captionText": "第一版配字"},
            timeout=5,
        ).json()
        cap_file = self.server.storage.resolve_media_url(cap1["captionedImage"])
        self.assertIsNotNone(cap_file)
        assert cap_file is not None
        self.assertTrue(cap_file.is_file())

        cleared = requests.post(
            f"{self.base}/api/works/{w1['id']}/caption",
            json={"captionStyle": "redbar", "captionText": "   "},
            timeout=5,
        ).json()
        self.assertEqual(cleared["captionStyle"], "none")
        self.assertEqual(cleared["captionedImage"], "")
        self.assertFalse(cap_file.exists())

        # Turn keep_versions off -> generating replaces run cleanly (and unlinks old image)
        requests.put(f"{self.base}/api/settings", json={"keep_versions": False}, timeout=5)
        old_img_file = self.server.storage.resolve_media_url(w1["image"])
        g2 = requests.post(
            f"{self.base}/api/generate",
            json={"sessionId": sid, "charIds": ["naidan"], "genCount": 1, "scene": "测试二", "channel": "demo"},
            timeout=5,
        )
        j2 = self._wait_job(g2.json()["id"])
        self.assertEqual(j2["status"], "completed")
        all_sessions = requests.get(f"{self.base}/api/sessions", timeout=5).json()["sessions"]
        target_s = next(s for s in all_sessions if s["id"] == sid)
        run_ids = [r["id"] for r in target_s["runs"]]
        # Fresh session started empty; j1 was cleanly replaced by j2 -> exactly 1 run remains!
        self.assertEqual(len(run_ids), 1)
        self.assertNotIn(j1["runId"], run_ids)
        self.assertEqual(run_ids[0], j2["runId"])
        if old_img_file is not None:
            self.assertFalse(old_img_file.exists())

        # Deleting the sole remaining run returns 400 (last_run); missing run returns 404
        del_last = requests.delete(f"{self.base}/api/sessions/{sid}/runs/{j2['runId']}", timeout=5)
        self.assertEqual(del_last.status_code, 400)
        del_missing = requests.delete(f"{self.base}/api/sessions/{sid}/runs/not_exist", timeout=5)
        self.assertEqual(del_missing.status_code, 404)

    def test_demo_sprite_extraction_captioner_extremes_and_dotenv(self) -> None:
        from app.backends import _extract_front_sprite
        from app.captioner import render_captioned_image
        import start as launcher

        # 1. Demo sprite extraction keeps Naiwa's cream belly 100% opaque (ZERO flood-fill belly holes!)
        naiwa_sprite = _extract_front_sprite(REPO_ROOT / "assets/characters/naiwa/sheet.png")
        w, h = naiwa_sprite.size
        center_alpha = naiwa_sprite.getpixel((w // 2, int(h * 0.62)))[3]
        self.assertEqual(center_alpha, 255)
        # Corner remains cleanly transparent
        self.assertEqual(naiwa_sprite.getpixel((0, 0))[3], 0)

        # 2. Transparent PNG upload composites onto white cleanly (no black premultiply border)
        rgba_buf = io.BytesIO()
        im_rgba = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        im_rgba.putpixel((32, 32), (255, 0, 0, 255))
        im_rgba.save(rgba_buf, "PNG")
        up = requests.post(
            f"{self.base}/api/uploads/style-ref",
            files={"file": ("alpha.png", rgba_buf.getvalue(), "image/png")},
            timeout=5,
        )
        self.assertEqual(up.status_code, 200)
        saved_path = self.server.storage.resolve_media_url(up.json()["url"])
        assert saved_path is not None
        with Image.open(saved_path) as saved_im:
            self.assertEqual(saved_im.getpixel((0, 0))[:3], (255, 255, 255))

        # 3. Captioner handles extreme 21:9 & 9:16 ratios cleanly and rejects unknown style
        src_wide = self.data_dir / "wide.png"
        Image.new("RGB", (1536, 640), (40, 80, 120)).save(src_wide, "PNG")
        out_wide = self.data_dir / "wide_cap.png"
        render_captioned_image(src_wide, out_wide, "redbar", "超长多行测试文案今天也要开心打工人加油冲鸭不放弃")
        with Image.open(out_wide) as im_w:
            self.assertEqual(im_w.size, (1536, 640))

        out_white = self.data_dir / "wide_white.png"
        render_captioned_image(src_wide, out_white, "whitebar", "底部白条居中测试")
        with Image.open(out_white) as im_wb:
            self.assertGreater(im_wb.size[1], 640)

        with self.assertRaises(ValueError):
            render_captioned_image(src_wide, self.data_dir / "bad.png", "invalid_style", "测试")

        # 4. start.py load_dotenv handles UTF-8 BOM, inline comments, and skips empty placeholders
        env_file = self.data_dir / "sample.env"
        env_file.write_bytes(
            "\ufeffNAIWA_TEST_KEY=hello_world # inline comment\nNAIWA_TEST_EMPTY=\n".encode("utf-8")
        )
        import os

        os.environ.pop("NAIWA_TEST_KEY", None)
        os.environ.pop("NAIWA_TEST_EMPTY", None)
        try:
            launcher.load_dotenv(env_file)
            self.assertEqual(os.environ.get("NAIWA_TEST_KEY"), "hello_world")
            self.assertNotIn("NAIWA_TEST_EMPTY", os.environ)
        finally:
            os.environ.pop("NAIWA_TEST_KEY", None)
            os.environ.pop("NAIWA_TEST_EMPTY", None)

        # 5. LocalQwenBackend PeekNamedPipe reader exits cleanly (< 1.5s) even when a 3s grandchild inherits stdout!
        import sys
        from app.backends import LocalQwenBackend

        fake_qil = self.data_dir / "fake_qil.py"
        fake_qil.write_text(
            "import subprocess, sys\n"
            "from PIL import Image\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'], stdout=sys.stdout, stderr=sys.stderr)\n"
            "Image.new('RGB', (64, 64), (10, 20, 30)).save(sys.argv[1])\n"
            "print('Step 4/4 [1.0it/s]', flush=True)\n",
            encoding="utf-8",
        )
        out_png = self.data_dir / "fake_qil_out.png"
        t0 = time.time()
        lb = LocalQwenBackend({}, self.data_dir / "tmp")
        w_out, h_out = lb._run_qil_command(
            Path(sys.executable),
            [sys.executable, str(fake_qil), str(out_png)],
            out_png,
            est_total_sec=5.0,
        )
        elapsed = time.time() - t0
        self.assertEqual((w_out, h_out), (64, 64))
        self.assertLess(elapsed, 2.0, f"stdout.close() deadlocked on inherited pipe handle ({elapsed:.2f}s)")

        # 6. Style texture swatch & single-pose crop break 3:4 background lock-in and 16:9 turnaround cloning
        from app.backends import _prepare_single_pose_char_ref, _prepare_style_texture_swatch

        board_34 = REPO_ROOT / "assets" / "styles" / "impressionist_oil.jpg"
        sw_portrait = _prepare_style_texture_swatch(self.data_dir / "tmp", board_34, (896, 1184), 384)
        with Image.open(sw_portrait) as im_p:
            self.assertEqual(im_p.size[0], im_p.size[1])
            self.assertLessEqual(max(im_p.size), 384)

        sw_square = _prepare_style_texture_swatch(self.data_dir / "tmp", board_34, (1024, 1024), 384)
        with Image.open(sw_square) as im_s:
            self.assertGreater(im_s.size[0], im_s.size[1])
            self.assertLessEqual(max(im_s.size), 384)

        char_crop = _prepare_single_pose_char_ref(
            self.data_dir / "tmp",
            REPO_ROOT / "assets" / "characters" / "naimao" / "sheet.png",
            480,
        )
        assert char_crop is not None
        with Image.open(char_crop) as im_c:
            self.assertEqual(im_c.size[0], im_c.size[1])
            self.assertLessEqual(max(im_c.size), 480)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock
import zipfile
from pathlib import Path
from typing import Any

import requests
from PIL import Image

from app.server import create_server
from tests._mock_cloud import LocalMockCloudServer

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestBackendAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_upd_disable = os.environ.get("NAIWA_DISABLE_UPDATE_CHECK")
        os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = "1"
        self.addCleanup(self._restore_upd_env)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name) / "studio_data"
        self.server = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=self.data_dir)
        self.addCleanup(self.server.server_close)
        self.mock_cloud = LocalMockCloudServer().start()
        self.addCleanup(self.mock_cloud.stop)
        self.addCleanup(self.server.shutdown_workers, timeout=2.0)
        self.mock_cloud.configure_server(self.server)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, timeout=2.0)
        self.addCleanup(self.server.shutdown)

    def _restore_upd_env(self) -> None:
        if self._prev_upd_disable is None:
            os.environ.pop("NAIWA_DISABLE_UPDATE_CHECK", None)
        else:
            os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = self._prev_upd_disable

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
        r = requests.get(f"{self.base}/api/bootstrap", timeout=20)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        expected_styles = len(json.loads((REPO_ROOT / "presets" / "styles.json").read_text(encoding="utf-8"))["styles"])
        self.assertEqual(expected_styles, 18)
        self.assertEqual(len(data["presets"]["variants"]), 8)
        self.assertEqual(len(data["presets"]["styles"]), expected_styles)
        self.assertGreaterEqual(len(data["sessions"]), 4)
        self.assertNotIn("cloud_api_key", data["settings"])

        ins = requests.get(f"{self.base}/api/setup/inspect", timeout=20)
        self.assertEqual(ins.status_code, 200)
        self.assertIn("recommended_channel", ins.json())

    def test_multi_image_cloud_generation_caption_and_zip_export(self) -> None:
        # 1. Generate 2 variations at 1:1 ratio in sticker mode (ignores world style completely)
        resp = requests.post(
            f"{self.base}/api/generate",
            json={
                "creationType": "sticker",
                "charIds": ["naidan"],
                "genMode": "single",
                "genCount": 2,
                "styleMode": "world",
                "worldId": "azure_horizon",
                "ratio": "1:1",
                "scene": "开心大笑表情特写",
                "actionPresetId": "happy_cheer",
                "outfitPresetId": "cool_sunglasses",
                "channel": "cloud_ref",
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
            json={"name": "企鹅", "trait": "黑背小翅膀橘色扁嘴", "baseCharId": "xiaonaiwa", "channel": "cloud_ref"},
            timeout=20,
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
                "channel": "cloud_ref",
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
            json={"name": "奶", "trait": "测试特征", "baseCharId": "naiwa", "channel": "cloud_ref"},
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

        # 2b. SSRF guard blocks CGNAT 100.64.0.0/10, invalid port URLs, private/metadata IPs, and 307 redirects on CloudRefBackend
        from app.backends import CloudRefBackend, _is_safe_public_url
        from app.prompt_compiler import CompiledTask

        self.assertFalse(_is_safe_public_url("http://100.64.0.1/img.png"))
        self.assertFalse(_is_safe_public_url("https://cdn.example.com:99999/img.png"))
        fake_resp = mock.Mock(status_code=307, text="redirect", headers={"Location": "http://127.0.0.1:8188/"})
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
        with (
            mock.patch("app.backends._resolve_safe_public_ips", return_value=["93.184.216.34"]),
            mock.patch("app.backends._safe_http_request", return_value=fake_resp) as m_req,
        ):
            with self.assertRaises(RuntimeError):
                cb.generate_image(dummy_task, self.data_dir / "tmp" / "out.png")
            self.assertEqual(m_req.call_args.args[0], "POST")
            self.assertEqual(m_req.call_args.kwargs.get("pinned_ip"), "93.184.216.34")

        # H1: Private/metadata IP blocked BEFORE _safe_http_request is ever called
        cb_ssrf = CloudRefBackend(
            {"cloud_api_base": "https://169.254.169.254/v1", "cloud_api_key": "sk-test-12345678", "cloud_model": "gpt-image-1"},
            tmp_dir=self.data_dir / "tmp",
        )
        with mock.patch("app.backends._safe_http_request") as m_post_ssrf:
            with self.assertRaises(RuntimeError) as ctx_ssrf:
                cb_ssrf.generate_image(dummy_task, self.data_dir / "tmp" / "out_ssrf.png")
            self.assertIn("安全校验", str(ctx_ssrf.exception))
            m_post_ssrf.assert_not_called()

        # H1: Monotonic loopback latch (external -> loopback blocked) & https -> http downgrade blocked
        redir_to_loopback = mock.MagicMock()
        redir_to_loopback.__enter__.return_value = redir_to_loopback
        redir_to_loopback.status_code = 307
        redir_to_loopback.headers = {"Location": "http://127.0.0.1:8188/system_stats"}
        with (
            mock.patch("app.backends._resolve_safe_public_ips", side_effect=[["93.184.216.34"], []]) as m_safe,
            mock.patch("app.backends._safe_http_stream", return_value=redir_to_loopback),
        ):
            with self.assertRaises(RuntimeError) as ctx_latch:
                cb._download_cloud_image("http://cdn.example.com/a.png", allow_loopback=False, cancel_event=None)
            self.assertIn("安全校验", str(ctx_latch.exception))
            self.assertFalse(m_safe.call_args_list[0].kwargs["allow_loopback"])

        # Loopback origin redirecting to external and back to loopback MUST NOT retain allow_loopback=True
        redir_ext = mock.MagicMock()
        redir_ext.__enter__.return_value = redir_ext
        redir_ext.status_code = 302
        redir_ext.headers = {"Location": "http://cdn.example.com/bounce"}
        with (
            mock.patch("app.backends._is_loopback_host", side_effect=[True, False, True]),
            mock.patch("app.backends._resolve_safe_public_ips", side_effect=[["127.0.0.1"], ["93.184.216.34"], []]) as m_safe2,
            mock.patch("app.backends._safe_http_stream", side_effect=[redir_ext, redir_to_loopback]),
        ):
            with self.assertRaises(RuntimeError):
                cb._download_cloud_image("http://127.0.0.1:9000/start", allow_loopback=True, cancel_event=None)
            self.assertEqual(len(m_safe2.call_args_list), 2)
            self.assertFalse(m_safe2.call_args_list[1].kwargs["allow_loopback"])

        # HTTPS -> HTTP downgrade redirect rejected cleanly
        redir_downgrade = mock.MagicMock()
        redir_downgrade.__enter__.return_value = redir_downgrade
        redir_downgrade.status_code = 302
        redir_downgrade.headers = {"Location": "http://cdn.example.com/plain.png"}
        with (
            mock.patch("app.backends._resolve_safe_public_ips", return_value=["93.184.216.34"]),
            mock.patch("app.backends._safe_http_stream", return_value=redir_downgrade),
        ):
            with self.assertRaises(RuntimeError) as ctx_dg:
                cb._download_cloud_image("https://cdn.example.com/start.png", allow_loopback=False, cancel_event=None)
            self.assertIn("HTTPS 到 HTTP 降级", str(ctx_dg.exception))

        # H1: Loaded settings.json URL sanitization falls back to safe defaults on malicious URLs
        from app.presets_loader import load_presets
        from app.storage import DEFAULT_CLOUD_API_BASE, StudioStorage

        with tempfile.TemporaryDirectory() as tmp_cfg:
            cfg_dir = Path(tmp_cfg) / "data"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "settings.json").write_text(
                json.dumps(
                    {
                        "cloud_api_base": "http://169.254.169.254/v1",
                        "cloud_api_key": "sk-leaked-on-bad-base",
                        "local_endpoint": "https://evil.example:8188",
                    }
                ),
                encoding="utf-8",
            )
            st_loaded = StudioStorage(REPO_ROOT, load_presets(REPO_ROOT), data_dir=cfg_dir)
            internal_cfg = st_loaded.get_internal_settings()
            self.assertEqual(internal_cfg["cloud_api_base"], DEFAULT_CLOUD_API_BASE)
            self.assertEqual(internal_cfg["cloud_api_key"], "")
            self.assertEqual(internal_cfg["local_endpoint"], "http://127.0.0.1:8188")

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
            {"charIds": "naiwa", "channel": "cloud_ref"},
            {"charIds": ["naiwa"], "genCount": "2", "channel": "cloud_ref"},
            {"charIds": ["naiwa"], "genCount": 99, "channel": "cloud_ref"},
            {"charIds": ["naiwa"], "styleMode": "world", "worldId": "no_such_style", "channel": "cloud_ref"},
            {"charIds": ["naiwa"], "rerollWorkId": "missing_work_id", "channel": "cloud_ref"},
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
            json={"sessionId": sid, "charIds": ["naiwa"], "genCount": 1, "scene": "测试一", "channel": "cloud_ref"},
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
            json={"sessionId": sid, "charIds": ["naidan"], "genCount": 1, "scene": "测试二", "channel": "cloud_ref"},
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

    def test_upload_captioner_extremes_and_dotenv(self) -> None:
        from app.captioner import render_captioned_image
        import start as launcher

        # 1. Retired demo channel rejected cleanly on both /api/generate and /api/custom-characters/preview
        self.assertEqual(
            requests.post(f"{self.base}/api/generate", json={"charIds": ["naiwa"], "channel": "demo"}, timeout=5).status_code,
            400,
        )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/custom-characters/preview",
                json={"name": "企鹅", "trait": "测试", "baseCharId": "naiwa", "channel": "demo"},
                timeout=5,
            ).status_code,
            400,
        )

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

        # Front-pose preference for naigou avoids near-profile turnaround crop losing its open mouth
        naigou_sheet = REPO_ROOT / "assets" / "characters" / "naigou" / "sheet.png"
        naigou_front = REPO_ROOT / "assets" / "characters" / "naigou" / "front.png"
        front_crop = _prepare_single_pose_char_ref(self.data_dir / "tmp", naigou_sheet, 480, prefer_front=True)
        center_crop = _prepare_single_pose_char_ref(self.data_dir / "tmp", naigou_sheet, 480, prefer_front=False)
        assert front_crop is not None and center_crop is not None
        with Image.open(front_crop) as im_fc, Image.open(naigou_front) as im_nf, Image.open(center_crop) as im_cc:
            self.assertEqual(im_fc.size[0], im_fc.size[1])
            self.assertLessEqual(max(im_fc.size), 480)
            ref_resized = im_nf.convert("RGB").resize(im_fc.size, Image.Resampling.LANCZOS)
            px_fc = list(im_fc.resize((16, 16)).get_flattened_data())
            px_ref = list(ref_resized.resize((16, 16)).get_flattened_data())
            px_cc = list(im_cc.resize((16, 16)).get_flattened_data())
            diff_front = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2]) for a, b in zip(px_fc, px_ref))
            diff_center = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2]) for a, b in zip(px_cc, px_ref))
            self.assertLess(diff_front, diff_center)

        # LocalQwenBackend routes naigou on 4:3 landscape to char_front_*.png (via mocked runner, zero GPU)
        from unittest import mock as _mock
        from app.backends import LocalQwenBackend
        from app.prompt_compiler import CompileRequest, compile_generation_tasks

        captured_cmd: list[str] = []

        def _fake_run(qil, cmd, output_path, **kwargs):
            captured_cmd.extend(cmd)
            Image.new("RGB", (64, 64), (255, 255, 255)).save(output_path, "PNG")
            return (64, 64)

        b_qwen = LocalQwenBackend({"local_qil_path": str(REPO_ROOT / "start.py")}, self.data_dir / "tmp", self.server.presets)
        t_ng = compile_generation_tasks(
            CompileRequest(char_ids=["naigou"], ratio="4:3", style_mode="world", style_id="azure_horizon", scene_text="深夜下雨"),
            self.server.presets,
        )[0]
        with _mock.patch("app.backends.find_qil_executable", return_value=REPO_ROOT / "start.py"), _mock.patch.object(
            b_qwen, "_run_qil_command", side_effect=_fake_run
        ):
            b_qwen.generate_image(t_ng, self.data_dir / "tmp" / "ng_out.png", seed=12345)
        img_args = [captured_cmd[i + 1] for i, tok in enumerate(captured_cmd) if tok == "-i"]
        self.assertTrue(any("char_front_" in Path(a).name for a in img_args), f"Expected char_front_ ref in {img_args}")

    def test_m8_m9_l17_l19_l24_m14_m13_server_storage_captioner_and_backends(self) -> None:
        import sys
        from unittest import mock
        from PIL import ImageFont
        from app import captioner
        from app.backends import CloudRefBackend, LocalQwenBackend
        from app.prompt_compiler import CompileRequest, compile_generation_tasks

        # --- M8: keep_versions=False replacing an active empty running job walks back to last non-empty run ---
        sess = requests.post(f"{self.base}/api/sessions", json={"title": "M8测试"}, timeout=5).json()
        sid = sess["id"]
        g1 = requests.post(
            f"{self.base}/api/generate",
            json={"sessionId": sid, "charIds": ["naiwa"], "genCount": 1, "scene": "版本一", "channel": "cloud_ref"},
            timeout=5,
        )
        j1 = self._wait_job(g1.json()["id"])
        r1_id = j1["runId"]
        # Simulate an active empty running run created right after r1
        _, empty_run_id, _, _ = self.server.storage.begin_run_in_session(
            sid, {"scene": "进行中空版本"}, keep_versions=False, target_replace_run_id=r1_id
        )
        # Starting another run while activeRunIndex points at empty_run_id MUST walk back to r1_id!
        _, r3_id, _, replace_target = self.server.storage.begin_run_in_session(
            sid, {"scene": "替换版本"}, keep_versions=False, target_replace_run_id=empty_run_id
        )
        self.assertEqual(replace_target, r1_id)
        self.assertTrue(self.server.storage.append_item_to_run(
            sid, r3_id,
            {"id": "w_m8_ok", "charId": "naiwa", "label": "大奶蛙", "image": "assets/showcase/rainy_store_naiwa.png"},
            replace_run_id=replace_target,
        ))
        self.server.storage.discard_empty_run(sid, empty_run_id)
        s_after = self.server.storage.get_session(sid)
        assert s_after is not None
        self.assertEqual([r["id"] for r in s_after["runs"]], [r3_id])

        # --- M9: DELETE /api/custom-characters/<cid> cancels and waits for active jobs referencing cid ---
        prev = requests.post(
            f"{self.base}/api/custom-characters/preview",
            json={"name": "卡皮", "trait": "头顶小橘子", "baseCharId": "naiwa", "channel": "cloud_ref"},
            timeout=20,
        ).json()
        cc = requests.post(
            f"{self.base}/api/custom-characters/save",
            json={
                "name": prev["name"],
                "trait": prev["trait"],
                "baseCharId": prev["baseCharId"],
                "previewUrl": prev["previewUrl"],
            },
            timeout=5,
        ).json()
        cid = cc["id"]
        started_ev = threading.Event()

        def _slow_cloud_gen(self_b, task, output_path, quality="turbo", seed=None, progress_cb=None, cancel_event=None, proc_register=None):
            started_ev.set()
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("cancelled")
                time.sleep(0.03)
            raise RuntimeError("did not cancel")

        with mock.patch.object(CloudRefBackend, "generate_image", _slow_cloud_gen):
            gen_cc = requests.post(
                f"{self.base}/api/generate",
                json={"charIds": [cid], "genCount": 1, "scene": "散步", "channel": "cloud_ref"},
                timeout=5,
            )
            self.assertEqual(gen_cc.status_code, 202)
            job_cc_id = gen_cc.json()["id"]
            self.assertTrue(started_ev.wait(timeout=3.0))
            del_cc = requests.delete(f"{self.base}/api/custom-characters/{cid}", timeout=5)
            self.assertEqual(del_cc.status_code, 200)
            self.assertTrue(del_cc.json()["deleted"])
            final_cc_job = self._wait_job(job_cc_id, timeout=5.0)
            self.assertEqual(final_cc_job["status"], "cancelled")
            self.assertFalse((self.server.storage.custom_chars_dir / cid).exists())

        # --- L17: Cancelled cloud_ref network error marks job as "cancelled", NOT "failed" ---
        cancel_ev = threading.Event()
        cb_l17 = CloudRefBackend(
            {"cloud_api_base": "https://api.example.com/v1", "cloud_api_key": "sk-test-12345678", "cloud_model": "gpt-image-1"},
            tmp_dir=self.data_dir / "tmp",
        )
        dummy_task_l17 = compile_generation_tasks(
            CompileRequest(char_ids=["naiwa"], creation_type="sticker"),
            self.server.presets,
        )[0]

        def _aborting_post(*args, **kwargs):
            cancel_ev.set()
            raise requests.ConnectionError("socket closed on cancel")

        with (
            mock.patch("app.backends._resolve_safe_public_ips", return_value=["93.184.216.34"]),
            mock.patch("app.backends._safe_http_request", side_effect=_aborting_post),
        ):
            with self.assertRaises(InterruptedError):
                cb_l17.generate_image(dummy_task_l17, self.data_dir / "tmp" / "l17.png", cancel_event=cancel_ev)

        # Also verify end-to-end via JobManager -> job["status"] == "cancelled"
        requests.put(
            f"{self.base}/api/settings",
            json={"cloud_api_base": "https://api.example.com/v1", "cloud_api_key": "sk-test-12345678"},
            timeout=5,
        )
        in_post_ev = threading.Event()
        release_post_ev = threading.Event()
        orig_requests_post = requests.post

        def _blocking_cloud_post(method, url, *args, **kwargs):
            if str(url).startswith("https://api.example.com"):
                in_post_ev.set()
                release_post_ev.wait(timeout=3.0)
                raise requests.ConnectionError("aborted")
            return requests.request(method, url, *args, **kwargs)

        with (
            mock.patch("app.backends._resolve_safe_public_ips", return_value=["93.184.216.34"]),
            mock.patch("app.backends._safe_http_request", side_effect=_blocking_cloud_post),
        ):
            try:
                g_cloud = orig_requests_post(
                    f"{self.base}/api/generate",
                    json={"charIds": ["naiwa"], "creationType": "sticker", "channel": "cloud_ref"},
                    timeout=5,
                )
                self.assertEqual(g_cloud.status_code, 202)
                jid_cloud = g_cloud.json()["id"]
                self.assertTrue(in_post_ev.wait(timeout=3.0))
                orig_requests_post(f"{self.base}/api/jobs/{jid_cloud}/cancel", json={}, timeout=5)
                release_post_ev.set()
                j_cloud = self._wait_job(jid_cloud, timeout=5.0)
                self.assertEqual(j_cloud["status"], "cancelled")
            finally:
                release_post_ev.set()
        self.mock_cloud.configure_server(self.server)

        # --- L19: Input validation alignment (charIds>8, group>4, \x00 in /save, strict optional bools) ---
        nine_chars = ["naiwa"] * 9
        self.assertEqual(
            requests.post(f"{self.base}/api/generate", json={"charIds": nine_chars, "channel": "cloud_ref"}, timeout=5).status_code,
            400,
        )
        self.assertEqual(
            requests.post(f"{self.base}/api/sessions", json={"charIds": nine_chars}, timeout=5).status_code,
            400,
        )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/generate",
                json={"charIds": ["naiwa", "xiaonaiwa", "naidan", "naishu", "naidou"], "genMode": "group", "channel": "cloud_ref"},
                timeout=5,
            ).status_code,
            400,
        )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/custom-characters/save",
                json={"name": "奶\x00蛙", "trait": "测试", "baseCharId": "naiwa", "previewUrl": "data/tmp/cc_prev_abc.png"},
                timeout=5,
            ).status_code,
            400,
        )
        for bad_bool_field in ("forcePresetLighting", "replaceActive"):
            self.assertEqual(
                requests.post(
                    f"{self.base}/api/generate",
                    json={"charIds": ["naiwa"], "channel": "cloud_ref", bad_bool_field: "yes"},
                    timeout=5,
                ).status_code,
                400,
            )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/generate",
                json={"charIds": ["naiwa"], "creationType": "bad_type", "channel": "cloud_ref"},
                timeout=5,
            ).status_code,
            400,
        )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/generate",
                json={"charIds": ["naiwa"], "outfitPresetId": "bad_outfit", "channel": "cloud_ref"},
                timeout=5,
            ).status_code,
            400,
        )
        self.assertEqual(
            requests.post(f"{self.base}/api/sessions", json={"creationType": "bad_type"}, timeout=5).status_code,
            400,
        )
        self.assertEqual(
            requests.post(f"{self.base}/api/sessions", json={"outfitPresetId": "bad_outfit"}, timeout=5).status_code,
            400,
        )
        # Enhance prompt in sticker mode returns text unchanged without injecting environment words
        enh_sticker = requests.post(
            f"{self.base}/api/enhance-prompt",
            json={"creationType": "sticker", "scene": "开心挥手"},
            timeout=5,
        )
        self.assertEqual(enh_sticker.status_code, 200)
        self.assertEqual(enh_sticker.json()["enhanced"], "开心挥手")
        # Legacy session migration: solidBg -> creationType & compound actionPresetId -> split fields
        from app.storage import StudioStorage
        with tempfile.TemporaryDirectory() as mig_tmp:
            mig_dir = Path(mig_tmp) / "data"
            mig_dir.mkdir(parents=True, exist_ok=True)
            (mig_dir / "sessions.json").write_text(
                json.dumps([{
                    "id": "s_old_1",
                    "title": "旧纯白会话",
                    "charIds": ["naiwa"],
                    "solidBg": True,
                    "actionPresetId": "cool_sunglasses",
                    "runs": [],
                }]),
                encoding="utf-8",
            )
            mig_storage = StudioStorage(REPO_ROOT, self.server.presets, data_dir=mig_dir)
            s_mig = mig_storage.get_session("s_old_1")
            assert s_mig is not None
            self.assertEqual(s_mig["creationType"], "sticker")
            self.assertNotIn("solidBg", s_mig)
            self.assertEqual(s_mig["actionPresetId"], "hands_on_hips")
            self.assertEqual(s_mig["outfitPresetId"], "cool_sunglasses")
        self.assertEqual(
            requests.post(f"{self.base}/api/works/w_seed_101/star", json={"starred": "yes"}, timeout=5).status_code,
            400,
        )
        self.assertEqual(
            requests.post(f"{self.base}/api/works/batch-star", json={"workIds": ["w_seed_101"], "starred": 1}, timeout=5).status_code,
            400,
        )
        # starred: None still toggles cleanly
        star_ok = requests.post(f"{self.base}/api/works/w_seed_101/star", json={"starred": None}, timeout=5)
        self.assertEqual(star_ok.status_code, 200)

        # --- L24: Transactional StudioStorage state & orphan cleanup ---
        # 1. apply_work_caption failure leaves captionStyle/captionText/captionedImage untouched
        before_work = self.server.storage.find_work("w_seed_101")[2].copy()
        with mock.patch("app.storage.render_captioned_image", side_effect=RuntimeError("render fail")):
            with self.assertRaises(RuntimeError):
                self.server.storage.apply_work_caption("w_seed_101", "redbar", "失败回滚检查")
        after_work = self.server.storage.find_work("w_seed_101")[2]
        self.assertEqual(after_work["captionStyle"], before_work["captionStyle"])
        self.assertEqual(after_work["captionText"], before_work["captionText"])
        self.assertEqual(after_work["captionedImage"], before_work["captionedImage"])

        # 2. save_custom_character cleans up cdir on error
        prev2 = requests.post(
            f"{self.base}/api/custom-characters/preview",
            json={"name": "企鹅二", "trait": "测试清理", "baseCharId": "naiwa", "channel": "cloud_ref"},
            timeout=20,
        ).json()
        prev2_path = self.server.storage.resolve_media_url(prev2["previewUrl"])
        assert prev2_path is not None
        before_cdirs = set(self.server.storage.custom_chars_dir.iterdir())
        with mock.patch("app.storage.crop_square_front_thumb", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                self.server.storage.save_custom_character("奶企鹅二", "测试清理", "naiwa", prev2_path)
        self.assertEqual(set(self.server.storage.custom_chars_dir.iterdir()), before_cdirs)

        # 3. sessions.json preserved on OSError during load
        from app.presets_loader import load_presets
        from app.storage import StudioStorage

        with tempfile.TemporaryDirectory() as tmp_sess:
            sd_dir = Path(tmp_sess) / "sd"
            st_a = StudioStorage(REPO_ROOT, load_presets(REPO_ROOT), data_dir=sd_dir)
            sentinel = '[{"id":"s_sentinel","title":"keep","runs":[]}]'
            st_a._sessions_file.write_text(sentinel, encoding="utf-8")
            orig_read_text = Path.read_text

            def _fail_sessions_read(p_self: Path, *args, **kwargs):
                if p_self == st_a._sessions_file:
                    raise PermissionError("locked")
                return orig_read_text(p_self, *args, **kwargs)

            with mock.patch.object(Path, "read_text", _fail_sessions_read):
                StudioStorage(REPO_ROOT, load_presets(REPO_ROOT), data_dir=sd_dir)
            self.assertEqual(st_a._sessions_file.read_text(encoding="utf-8"), sentinel)

        # --- M14: captioner redbar small-canvas non-overflow & supports_cjk ---
        small_src = self.data_dir / "small_180.png"
        Image.new("RGB", (180, 180), (50, 90, 140)).save(small_src, "PNG")
        small_out = self.data_dir / "small_180_cap.png"
        captioner.render_captioned_image(small_src, small_out, "redbar", "小画布超长多行配字测试不要溢出红底圆角框外边")
        with Image.open(small_out) as im_sm:
            self.assertEqual(im_sm.size, (180, 180))
        self.assertEqual(captioner._safe_text_for_font("测试ABC", supports_cjk=False), "??ABC")
        self.assertEqual(captioner._safe_text_for_font("测试ABC", supports_cjk=True), "测试ABC")
        self.assertFalse(captioner._font_supports_cjk(ImageFont.load_default()))

        # --- M13: LocalQwenBackend preserves full user style_mode="ref" image vs swatch-cropping built-in board ---
        user_ref = self.data_dir / "user_ref_tall.png"
        Image.new("RGB", (720, 960), (200, 120, 60)).save(user_ref, "PNG")
        lb = LocalQwenBackend({}, self.data_dir / "tmp", presets=self.server.presets)
        fake_ok_qil = self.data_dir / "ok_qil.py"
        fake_ok_qil.write_text(
            "import sys; from PIL import Image; Image.new('RGB', (64, 64), (1, 2, 3)).save(sys.argv[sys.argv.index('--out')+1])",
            encoding="utf-8",
        )
        t_ref = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="在竹林石桌旁喝茶",
                style_mode="ref",
                style_ref_path=user_ref,
                ratio="3:4",
            ),
            self.server.presets,
        )[0]
        t_world = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="在竹林石桌旁喝茶",
                style_mode="world",
                style_id="impressionist_oil",
                ratio="3:4",
            ),
            self.server.presets,
        )[0]

        with (
            mock.patch.object(lb, "_require_qil", return_value=Path(sys.executable)),
            mock.patch("app.backends._prepare_style_texture_swatch", wraps=__import__("app.backends", fromlist=["_prepare_style_texture_swatch"])._prepare_style_texture_swatch) as m_swatch,
            mock.patch.object(lb, "_run_qil_command", return_value=(64, 64)),
        ):
            lb.generate_image(t_ref, self.data_dir / "tmp" / "m13_ref.png")
            m_swatch.assert_not_called()
            lb.generate_image(t_world, self.data_dir / "tmp" / "m13_world.png")
            m_swatch.assert_called_once()

    def test_local_sdcpp_backend_flags_progress_and_server_dispatch(self) -> None:
        import os
        import sys
        from unittest import mock
        from app.backends import LocalSDCppBackend, TURBO_8STEP_SIGMAS
        from app.prompt_compiler import CompileRequest, compile_generation_tasks
        from app.server import _create_local_backend

        # Create dummy sd-cli.exe & shared safetensors files
        fake_dir = self.data_dir / "sdcpp_test"
        fake_sd = fake_dir / "sd-cli.exe"
        fake_dir.mkdir(parents=True, exist_ok=True)
        fake_sd.write_bytes(b"MZ")
        if os.name != "nt":
            fake_sd.chmod(0o755)
        models_dir = fake_dir / "models"
        (models_dir / "diffusion_models").mkdir(parents=True, exist_ok=True)
        (models_dir / "text_encoders").mkdir(parents=True, exist_ok=True)
        (models_dir / "vae").mkdir(parents=True, exist_ok=True)
        (models_dir / "diffusion_models" / "qwen_image_2.1_turbo_int8_convrot.safetensors").write_bytes(b"dit")
        (models_dir / "diffusion_models" / "qwen_image_2.1_int8_convrot.safetensors").write_bytes(b"base")
        (models_dir / "text_encoders" / "qwen3vl_8b_w4a8.safetensors").write_bytes(b"llm")
        (models_dir / "vae" / "qwen_image_2.1_vae_bf16.safetensors").write_bytes(b"vae")
        from app import setup_manager as _sm_mod

        _stub_specs = {
            k: {**v, "expected_bytes": 4 if k == "dit_base" else 3}
            for k, v in _sm_mod.SDCPP_MODEL_FILES.items()
        }
        _sd_patch = mock.patch.dict(_sm_mod.SDCPP_MODEL_FILES, _stub_specs)
        _sd_patch.start()
        self.addCleanup(_sd_patch.stop)

        # Verify _create_local_backend dispatches cleanly to LocalSDCppBackend when local_backend_mode="sdcpp"
        cfg = {
            "local_backend_mode": "sdcpp",
            "local_sdcpp_path": str(fake_sd),
            "local_sdcpp_models_dir": str(models_dir),
            "local_sdcpp_vram_gb": "4",
        }
        chosen = _create_local_backend(REPO_ROOT, self.data_dir, cfg, self.server.presets, self.data_dir / "tmp")
        self.assertIsInstance(chosen, LocalSDCppBackend)

        # Verify exact locked CLI flags + temp prompt-file cleanup
        captured_cmd: list[str] = []
        captured_prompt_exists: list[bool] = []
        progress_events: list[tuple[int, str]] = []

        def _fake_sd_run(sdcpp, cmd, output_path, **kwargs):
            captured_cmd.extend(cmd)
            pf = Path(cmd[cmd.index("--prompt-file") + 1])
            captured_prompt_exists.append(pf.is_file() and len(pf.read_text(encoding="utf-8")) > 0)
            Image.new("RGB", (1344, 768), (120, 180, 90)).save(output_path, "PNG")
            if kwargs.get("progress_cb"):
                kwargs["progress_cb"](50, 100, "rendering")
            return (1344, 768)

        task = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "naidan", "naimao"],
                gen_mode="group",
                style_mode="world",
                style_id="clay_stopmotion",
                scene_text="草地野餐吃西瓜",
                ratio="16:9",
            ),
            self.server.presets,
        )[0]
        out_png = self.data_dir / "tmp" / "sd_flag_out.png"
        with (
            mock.patch("app.backends._release_comfyui_vram_if_running"),
            mock.patch.object(chosen, "_run_sdcpp_command", side_effect=_fake_sd_run),
        ):
            res = chosen.generate_image(
                task,
                out_png,
                quality="turbo",
                seed=42,
                progress_cb=lambda cur, _tot, msg: progress_events.append((cur, msg)),
            )

        self.assertEqual(res.channel_used, "local_qwen")
        self.assertEqual((res.width, res.height), (1344, 768))
        self.assertEqual(captured_prompt_exists, [True])
        # Prompt temp file cleaned up after run
        pf_after = Path(captured_cmd[captured_cmd.index("--prompt-file") + 1])
        self.assertFalse(pf_after.exists())
        # Locked flags verified
        self.assertIn("--offload-to-cpu", captured_cmd)
        self.assertIn("--vae-tiling", captured_cmd)
        self.assertEqual(captured_cmd[captured_cmd.index("--attn-type") + 1], "flash,vae=off")
        self.assertNotIn("--diffusion-fa", captured_cmd)
        self.assertEqual(captured_cmd[captured_cmd.index("--cfg-scale") + 1], "1.0")
        self.assertEqual(captured_cmd[captured_cmd.index("--sampling-method") + 1], "euler")
        self.assertEqual(captured_cmd[captured_cmd.index("--steps") + 1], "8")
        self.assertEqual(captured_cmd[captured_cmd.index("--sigmas") + 1], TURBO_8STEP_SIGMAS)
        self.assertEqual(captured_cmd[captured_cmd.index("--max-vram") + 1], "4")
        r_refs = [captured_cmd[i + 1] for i, tok in enumerate(captured_cmd) if tok == "-r"]
        self.assertEqual(len(r_refs), 4)  # blank canvas + 3 chars

        # Real subprocess progress parser check (handles sd-cli "4/8 - 10.2s/it" and "48/48 - 0.1s/it")
        fake_sd_py = fake_dir / "fake_sd.py"
        fake_sd_py.write_text(
            "import sys\n"
            "from PIL import Image\n"
            "print('  |=======| 45/45 - 0.01s/it', flush=True)\n"
            "print('encoding condition with qwen3vl', flush=True)\n"
            "print('  |====>  | 4/8 - 10.50s/it', flush=True)\n"
            "print('  |=======| 48/48 - 0.12s/it', flush=True)\n"
            "Image.new('RGB', (64, 64), (10, 20, 30)).save(sys.argv[1])\n",
            encoding="utf-8",
        )
        sd_events: list[tuple[int, str]] = []
        out_real = self.data_dir / "tmp" / "sd_real_parse.png"
        sz = chosen._run_sdcpp_command(
            Path(sys.executable),
            [sys.executable, str(fake_sd_py), str(out_real)],
            out_real,
            est_total_sec=5.0,
            progress_cb=lambda cur, _tot, msg: sd_events.append((cur, msg)),
        )
        self.assertEqual(sz, (64, 64))
        load_ev = [p for p, m in sd_events if "45/45" in m]
        step_ev = [p for p, m in sd_events if "4/8" in m]
        vae_ev = [p for p, m in sd_events if "48/48" in m]
        self.assertTrue(load_ev and max(load_ev) < 20, sd_events)
        self.assertTrue(step_ev and 40 <= step_ev[0] <= 70, sd_events)
        self.assertTrue(vae_ev and vae_ev[0] >= 90, sd_events)

        # #5c regression: heartbeat must preserve encoding phase text instead of reverting to loading text
        enc_sd_py = fake_dir / "fake_sd_enc.py"
        enc_sd_py.write_text(
            "import sys, time\n"
            "from PIL import Image\n"
            "print('encoding condition with qwen3vl', flush=True)\n"
            "time.sleep(2.2)\n"
            "Image.new('RGB', (64, 64), (10, 20, 30)).save(sys.argv[1])\n",
            encoding="utf-8",
        )
        enc_events: list[tuple[int, str]] = []
        out_enc = self.data_dir / "tmp" / "sd_enc_parse.png"
        chosen._run_sdcpp_command(
            Path(sys.executable),
            [sys.executable, str(enc_sd_py), str(out_enc)],
            out_enc,
            est_total_sec=20.0,
            progress_cb=lambda cur, _tot, msg: enc_events.append((cur, msg)),
        )
        enc_idx = next((i for i, (_, m) in enumerate(enc_events) if "理解提示词" in m), None)
        self.assertIsNotNone(enc_idx, enc_events)
        assert enc_idx is not None
        for _, m in enc_events[enc_idx:]:
            self.assertNotIn("正在装载低显存模型", m, enc_events)

        # Custom character preview route uses LocalSDCppBackend when local_backend_mode="sdcpp"
        requests.put(
            f"{self.base}/api/settings",
            json={
                "local_backend_mode": "sdcpp",
                "local_sdcpp_path": str(fake_sd),
                "local_sdcpp_models_dir": str(models_dir),
                "local_sdcpp_vram_gb": "4",
            },
            timeout=5,
        )
        with mock.patch.object(LocalSDCppBackend, "generate_custom_sheet") as m_cc:
            def _save_fake(base_sheet_path, prompt, output_path, **kwargs):
                Image.new("RGB", (64, 64), (200, 200, 200)).save(output_path, "PNG")
                return output_path

            m_cc.side_effect = _save_fake
            prev = requests.post(
                f"{self.base}/api/custom-characters/preview",
                json={"name": "企鹅", "trait": "小翅膀", "baseCharId": "naiwa", "channel": "local_qwen"},
                timeout=5,
            )
            self.assertEqual(prev.status_code, 200)
            m_cc.assert_called_once()

    def test_stage2_bc03_bc04_bc05_bc06_bc07_bc08_bc09_bc11_bc13_regressions(self) -> None:
        import socket
        from unittest import mock
        from app.backends import (
            CloudRefBackend,
            _PinnedIPAdapter,
            _prepare_pinned_url_and_headers,
            _release_comfyui_vram_if_running,
        )
        from app.server import NaiwaRequestHandler, NaiwaServer

        # --- BC-09: Server queue size & HTTP/1.1 keep-alive ---
        self.assertEqual(NaiwaServer.request_queue_size, 64)
        self.assertEqual(NaiwaRequestHandler.protocol_version, "HTTP/1.1")
        with requests.Session() as sess:
            for _ in range(4):
                r = sess.get(f"{self.base}/api/health", timeout=5)
                self.assertEqual(r.status_code, 200)
                self.assertTrue(r.json()["ok"])
            r_head = sess.head(f"{self.base}/api/health", timeout=5)
            self.assertEqual(r_head.status_code, 200)
            self.assertEqual(r_head.content, b"")

        # --- BC-03: DNS-rebinding TOCTOU resolves once and pins IP w/ preserved SNI/Host ---
        pinned_url, orig_host, is_https, merged_hdrs = _prepare_pinned_url_and_headers(
            "https://api.example.com:8443/v1/images/edits?foo=1",
            "2001:db8::1",
            {"Authorization": "Bearer x"},
        )
        self.assertEqual(pinned_url, "https://[2001:db8::1]:8443/v1/images/edits?foo=1")
        self.assertEqual(orig_host, "api.example.com")
        self.assertTrue(is_https)
        self.assertEqual(merged_hdrs["Host"], "api.example.com:8443")
        ad = _PinnedIPAdapter("api.example.com", is_https=True)
        self.assertEqual(ad.poolmanager.connection_pool_kw.get("assert_hostname"), "api.example.com")
        self.assertEqual(ad.poolmanager.connection_pool_kw.get("server_hostname"), "api.example.com")

        getaddr_calls = 0

        def _rebind_getaddr(host, port, type=0):
            nonlocal getaddr_calls
            getaddr_calls += 1
            if getaddr_calls == 1:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

        cb_pin = CloudRefBackend(
            {"cloud_api_base": "https://rebind.example/v1", "cloud_api_key": "sk-test-12345678", "cloud_model": "gpt-image-1"},
            tmp_dir=self.data_dir / "tmp",
        )
        mock_stream = mock.MagicMock()
        mock_stream.__enter__.return_value = mock_stream
        mock_stream.status_code = 200
        mock_stream.headers = {}
        mock_stream.iter_content.return_value = [b"pngbytes"]
        with (
            mock.patch("app.backends.socket.getaddrinfo", side_effect=_rebind_getaddr),
            mock.patch("app.backends._safe_http_stream", return_value=mock_stream) as m_stream,
        ):
            data = cb_pin._download_cloud_image("https://rebind.example/out.png", allow_loopback=False, cancel_event=None)
        self.assertEqual(data, b"pngbytes")
        self.assertEqual(getaddr_calls, 1)
        self.assertEqual(m_stream.call_args.kwargs["pinned_ip"], "93.184.216.34")

        # --- BC-04: Reroll failure unlinks orphan out_path; post_caption failure surfaces warning ---
        before_outputs = set(self.server.storage.outputs_dir.iterdir())
        with mock.patch.object(self.server.storage, "replace_work_image", side_effect=OSError("disk full")):
            r_reroll = requests.post(
                f"{self.base}/api/generate",
                json={"charIds": ["naiwa"], "rerollWorkId": "w_seed_101", "channel": "cloud_ref"},
                timeout=5,
            )
            self.assertEqual(r_reroll.status_code, 202)
            j_reroll = self._wait_job(r_reroll.json()["id"])
            self.assertEqual(j_reroll["status"], "failed")
        self.assertEqual(set(self.server.storage.outputs_dir.iterdir()), before_outputs)

        with mock.patch.object(self.server.storage, "render_initial_caption_for_new_item", side_effect=RuntimeError("font crash")):
            r_pc_fail = requests.post(
                f"{self.base}/api/generate",
                json={
                    "charIds": ["naiwa"],
                    "channel": "cloud_ref",
                    "postCaption": {"captionStyle": "redbar", "captionText": "会失败"},
                },
                timeout=5,
            )
            self.assertEqual(r_pc_fail.status_code, 202)
            j_pc_fail = self._wait_job(r_pc_fail.json()["id"])
            self.assertEqual(j_pc_fail["status"], "completed")
            self.assertTrue(j_pc_fail["warnings"])
            self.assertIn("自动配字", j_pc_fail["stageText"])

        # --- BC-05: postCaption preserves captionConfig.text == "" for meme_duet ---
        captured_pc: list[dict] = []
        orig_init_cap = self.server.storage.render_initial_caption_for_new_item

        def _capture_pc(item, cfg):
            captured_pc.append(dict(cfg))
            return orig_init_cap(item, cfg)

        with mock.patch.object(self.server.storage, "render_initial_caption_for_new_item", side_effect=_capture_pc):
            r_duet = requests.post(
                f"{self.base}/api/generate",
                json={
                    "charIds": ["naiwa"],
                    "channel": "cloud_ref",
                    "postCaption": {
                        "captionStyle": "meme_duet",
                        "captionText": "底部字",
                        "captionConfig": {"style": "meme_duet", "text": "", "subText": "底部字"},
                    },
                },
                timeout=5,
            )
            self.assertEqual(r_duet.status_code, 202)
            j_duet = self._wait_job(r_duet.json()["id"])
            self.assertEqual(j_duet["status"], "completed")
        self.assertEqual(len(captured_pc), 1)
        self.assertEqual(captured_pc[0]["text"], "")
        self.assertEqual(captured_pc[0]["subText"], "底部字")

        # --- BC-06: Missing source image preserves prior caption; >100 IDs rejected cleanly ---
        g_ok = requests.post(f"{self.base}/api/generate", json={"charIds": ["naiwa"], "channel": "cloud_ref"}, timeout=5)
        w_ok = self._wait_job(g_ok.json()["id"])["items"][0]
        cap_ok = requests.post(
            f"{self.base}/api/works/{w_ok['id']}/caption",
            json={"captionStyle": "redbar", "captionText": "原配字"},
            timeout=5,
        ).json()
        orig_img_p = self.server.storage.resolve_media_url(w_ok["image"])
        old_cap_p = self.server.storage.resolve_media_url(cap_ok["captionedImage"])
        assert orig_img_p is not None and old_cap_p is not None
        orig_img_p.unlink()
        r_miss_src = requests.post(
            f"{self.base}/api/works/{w_ok['id']}/caption",
            json={"captionStyle": "whitebar", "captionText": "新配字"},
            timeout=5,
        )
        self.assertEqual(r_miss_src.status_code, 400)
        self.assertTrue(old_cap_p.exists())
        kept_item = self.server.storage.find_work(w_ok["id"])[2]
        self.assertEqual(kept_item["captionStyle"], "redbar")
        self.assertEqual(kept_item["captionedImage"], cap_ok["captionedImage"])

        r_batch_miss = requests.post(
            f"{self.base}/api/works/batch-caption",
            json={"workIds": [w_ok["id"]], "captionStyle": "whitebar", "captionText": "跳过缺失"},
            timeout=5,
        )
        self.assertEqual(r_batch_miss.status_code, 200)
        self.assertEqual(r_batch_miss.json()["updated"], 0)
        self.assertTrue(old_cap_p.exists())

        too_many = [f"w_{i}" for i in range(101)]
        self.assertEqual(
            requests.post(f"{self.base}/api/works/batch-caption", json={"workIds": too_many, "captionStyle": "redbar", "captionText": "x"}, timeout=5).status_code,
            400,
        )
        self.assertEqual(
            requests.post(f"{self.base}/api/works/export-zip", json={"workIds": too_many}, timeout=5).status_code,
            400,
        )

        # --- BC-07: batch_apply_work_caption renders outside _lock so /api/sessions stays responsive ---
        entered_render = threading.Event()
        release_render = threading.Event()
        from app import storage as storage_mod

        orig_render = storage_mod.render_captioned_image

        def _paused_render(*args, **kwargs):
            entered_render.set()
            release_render.wait(timeout=4.0)
            return orig_render(*args, **kwargs)

        batch_err: list[Exception] = []

        def _run_batch():
            try:
                self.server.storage.batch_apply_work_caption(["w_seed_101"], "redbar", "锁外渲染")
            except Exception as exc:
                batch_err.append(exc)

        with mock.patch("app.storage.render_captioned_image", side_effect=_paused_render):
            bt = threading.Thread(target=_run_batch, daemon=True)
            bt.start()
            self.assertTrue(entered_render.wait(timeout=3.0))
            try:
                r_sess = requests.get(f"{self.base}/api/sessions", timeout=2.0)
                self.assertEqual(r_sess.status_code, 200)
            finally:
                release_render.set()
                bt.join(timeout=5.0)
        self.assertEqual(batch_err, [])

        # --- BC-08: DELETE /api/custom-characters/<cid> returns 409 when wait_for_jobs_for_char returns False ---
        prev_cc = requests.post(
            f"{self.base}/api/custom-characters/preview",
            json={"name": "熊", "trait": "圆耳朵", "baseCharId": "naiwa", "channel": "cloud_ref"},
            timeout=20,
        ).json()
        cc_saved = requests.post(
            f"{self.base}/api/custom-characters/save",
            json={"name": prev_cc["name"], "trait": prev_cc["trait"], "baseCharId": prev_cc["baseCharId"], "previewUrl": prev_cc["previewUrl"]},
            timeout=5,
        ).json()
        with mock.patch.object(self.server.jobs, "wait_for_jobs_for_char", return_value=False):
            r_busy = requests.delete(f"{self.base}/api/custom-characters/{cc_saved['id']}", timeout=5)
        self.assertEqual(r_busy.status_code, 409)
        self.assertTrue((self.server.storage.custom_chars_dir / cc_saved["id"] / "sheet.png").is_file())
        self.assertEqual(requests.delete(f"{self.base}/api/custom-characters/{cc_saved['id']}", timeout=5).status_code, 200)

        # --- BC-11: _release_comfyui_vram_if_running anchors port match ---
        captured_ps: list[str] = []

        def _fake_subproc(cmd, **kwargs):
            captured_ps.append(cmd[-1])
            return mock.Mock(returncode=0)

        with (
            mock.patch("app.backends._probe_comfyui", side_effect=[True, False]),
            mock.patch("app.backends.platform.system", return_value="Windows"),
            mock.patch("app.backends.shutil.which", return_value="pwsh"),
            mock.patch("app.backends.subprocess.run", side_effect=_fake_subproc),
        ):
            _release_comfyui_vram_if_running("http://127.0.0.1:8188")
        self.assertTrue(captured_ps)
        self.assertIn(r"(?:--port(?:\s+|=))8188(?:\s|$)", captured_ps[0])

        # --- BC-13: Non-string captionText, /save validation, conflicting key flags, isolated get_session/find_work ---
        self.assertEqual(
            requests.post(f"{self.base}/api/works/w_seed_101/caption", json={"captionStyle": "redbar", "captionText": ["bad"]}, timeout=5).status_code,
            400,
        )
        self.assertEqual(
            requests.post(f"{self.base}/api/custom-characters/save", json={"name": "奶", "trait": "测试", "baseCharId": "naiwa", "previewUrl": "data/tmp/cc_prev_abc.png"}, timeout=5).status_code,
            400,
        )
        self.assertEqual(
            requests.post(f"{self.base}/api/custom-characters/save", json={"name": "奶蛙\n坏", "trait": "测试", "baseCharId": "naiwa", "previewUrl": "data/tmp/cc_prev_abc.png"}, timeout=5).status_code,
            400,
        )
        self.assertEqual(
            requests.put(f"{self.base}/api/settings", json={"clear_cloud_api_key": True, "cloud_api_key": "sk-new-key-9999"}, timeout=5).status_code,
            400,
        )
        s_copy = self.server.storage.get_session("s_rainy")
        assert s_copy is not None
        s_copy["title"] = "MUTATED"
        self.assertNotEqual(self.server.storage.get_session("s_rainy")["title"], "MUTATED")
        w_copy = self.server.storage.find_work("w_seed_101")
        assert w_copy is not None
        w_copy[2]["label"] = "MUTATED"
        self.assertNotEqual(self.server.storage.find_work("w_seed_101")[2]["label"], "MUTATED")

    def test_low_spec_engine_fixes_backend_preflight_progress_rgb_sheet_and_cache(self) -> None:
        import os
        import sys
        from unittest import mock
        from app import backends as backends_mod
        from app import server as server_mod
        from app.prompt_compiler import CompileRequest, compile_generation_tasks

        # Prepare fake sd-cli.exe and models directory (both dit_turbo and dit_base)
        fake_dir = self.data_dir / "sdcpp_fixes"
        fake_sd = fake_dir / "sd-cli.exe"
        fake_dir.mkdir(parents=True, exist_ok=True)
        fake_sd.write_bytes(b"MZ")
        if os.name != "nt":
            fake_sd.chmod(0o755)
        models_dir = fake_dir / "models"
        (models_dir / "diffusion_models").mkdir(parents=True, exist_ok=True)
        (models_dir / "text_encoders").mkdir(parents=True, exist_ok=True)
        (models_dir / "vae").mkdir(parents=True, exist_ok=True)
        dit_turbo_p = models_dir / "diffusion_models" / "qwen_image_2.1_turbo_int8_convrot.safetensors"
        dit_base_p = models_dir / "diffusion_models" / "qwen_image_2.1_int8_convrot.safetensors"
        dit_turbo_p.write_bytes(b"dit")
        dit_base_p.write_bytes(b"base")
        (models_dir / "text_encoders" / "qwen3vl_8b_w4a8.safetensors").write_bytes(b"llm")
        (models_dir / "vae" / "qwen_image_2.1_vae_bf16.safetensors").write_bytes(b"vae")
        from app import setup_manager as _sm_mod

        _stub_specs2 = {
            k: {**v, "expected_bytes": 4 if k == "dit_base" else 3}
            for k, v in _sm_mod.SDCPP_MODEL_FILES.items()
        }
        _sd_patch2 = mock.patch.dict(_sm_mod.SDCPP_MODEL_FILES, _stub_specs2)
        _sd_patch2.start()
        self.addCleanup(_sd_patch2.stop)

        # 1. Dual-GPU Vulkan backend selector prefers discrete GPU even when listed as Vulkan1
        swapped_stderr = (
            "ggml_vulkan: Found 2 Vulkan devices:\n"
            "ggml_vulkan: 0 = Intel(R) RaptorLake-S Mobile Graphics Controller (Intel Corporation) | uma: 1 | rebar: 1 | fp16: 1 | bf16: 0 | matrix cores: none\n"
            "ggml_vulkan: 1 = NVIDIA GeForce RTX 4060 Laptop GPU (NVIDIA) | uma: 0 | rebar: 1 | fp16: 1 | bf16: 1 | matrix cores: NV_coopmat2\n"
        )
        normal_stderr = (
            "ggml_vulkan: Found 2 Vulkan devices:\n"
            "ggml_vulkan: 0 = NVIDIA GeForce RTX 4060 Laptop GPU (NVIDIA) | uma: 0 | rebar: 1 | fp16: 1 | bf16: 1 | matrix cores: NV_coopmat2\n"
            "ggml_vulkan: 1 = Intel(R) RaptorLake-S Mobile Graphics Controller (Intel Corporation) | uma: 1 | rebar: 1 | fp16: 1 | bf16: 0 | matrix cores: none\n"
        )
        self.assertEqual(backends_mod._parse_preferred_vulkan_backend(swapped_stderr), "Vulkan1")
        self.assertEqual(backends_mod._parse_preferred_vulkan_backend(normal_stderr), "Vulkan0")
        with backends_mod._SDCPP_BACKEND_CACHE_LOCK:
            backends_mod._SDCPP_BACKEND_CACHE.clear()
        with mock.patch("app.backends.subprocess.run", return_value=mock.Mock(stderr=swapped_stderr, stdout="")):
            self.assertEqual(backends_mod._detect_sdcpp_preferred_vulkan_backend(fake_sd), "Vulkan1")
        # Override via settings
        b_override = backends_mod.LocalSDCppBackend(
            {
                "local_sdcpp_path": str(fake_sd),
                "local_sdcpp_models_dir": str(models_dir),
                "local_sdcpp_vram_gb": "4",
                "local_sdcpp_backend": "Vulkan0",
            },
            self.data_dir / "tmp",
            presets=self.server.presets,
        )
        self.assertEqual(b_override._resolve_sdcpp_backend(fake_sd), "Vulkan0")
        # Broken fake exe returns None silently
        broken_sd = fake_dir / "broken_dir" / "sd-cli.exe"
        broken_sd.parent.mkdir(parents=True, exist_ok=True)
        broken_sd.write_bytes(b"MZ")
        with mock.patch("app.backends.subprocess.run", side_effect=OSError("bad exe")):
            self.assertIsNone(backends_mod._detect_sdcpp_preferred_vulkan_backend(broken_sd))

        # 2. direct_style_embed uses unified canvas size (896x1184) + prefix_cache disable flag + --backend
        b_sd = backends_mod.LocalSDCppBackend(
            {
                "local_sdcpp_path": str(fake_sd),
                "local_sdcpp_models_dir": str(models_dir),
                "local_sdcpp_vram_gb": "4",
            },
            self.data_dir / "tmp",
            presets=self.server.presets,
        )
        t_direct = compile_generation_tasks(
            CompileRequest(
                char_ids=["xiaonaiwa"],
                style_mode="world",
                style_id="shuimo_ink",
                scene_preset_id="shuimo_mountain",
                ratio="3:4",
                scene_text="云雾缭绕的青松奇石崖畔，远处水墨群山若隐若现，上方保留大面积诗意宣纸留白",
            ),
            self.server.presets,
        )[0]
        self.assertEqual(t_direct.reference_strategy, "direct_style_embed")
        self.assertEqual(t_direct.canvas_size, (896, 1184))

        cap_cmd: list[str] = []

        def _capture_run(sdcpp, cmd, output_path, **kwargs):
            cap_cmd[:] = list(cmd)
            Image.new("RGB", (896, 1184), (240, 240, 240)).save(output_path, "PNG")
            return (896, 1184)

        with (
            mock.patch("app.backends._release_comfyui_vram_if_running"),
            mock.patch("app.backends._detect_sdcpp_preferred_vulkan_backend", return_value="Vulkan1"),
            mock.patch.object(b_sd, "_run_sdcpp_command", side_effect=_capture_run),
        ):
            res_d = b_sd.generate_image(t_direct, self.data_dir / "tmp" / "direct_out.png", quality="turbo", seed=12)
        self.assertEqual((res_d.width, res_d.height), (896, 1184))
        self.assertEqual(cap_cmd[cap_cmd.index("-W") + 1], "896")
        self.assertEqual(cap_cmd[cap_cmd.index("-H") + 1], "1184")
        self.assertEqual(cap_cmd[cap_cmd.index("--backend") + 1], "Vulkan1")
        self.assertEqual(cap_cmd[cap_cmd.index("--model-args") + 1], "qwen_image_2_1_prefix_cache=0")

        # 8 GB budget does NOT disable prefix_cache
        b_8g = backends_mod.LocalSDCppBackend(
            {
                "local_sdcpp_path": str(fake_sd),
                "local_sdcpp_models_dir": str(models_dir),
                "local_sdcpp_vram_gb": "8",
            },
            self.data_dir / "tmp",
            presets=self.server.presets,
        )
        with (
            mock.patch("app.backends._release_comfyui_vram_if_running"),
            mock.patch.object(b_8g, "_run_sdcpp_command", side_effect=_capture_run),
        ):
            b_8g.generate_image(t_direct, self.data_dir / "tmp" / "direct_8g.png", quality="turbo", seed=12)
        self.assertNotIn("--model-args", cap_cmd)

        # 3. generate_custom_sheet composites real transparent RGBA onto white, downscales <= 1024, prefers base 20-step
        rgba_sheet = self.data_dir / "transparent_sheet.png"
        im_trans = Image.new("RGBA", (1696, 960), (0, 0, 0, 0))
        for x in range(700, 990):
            for y in range(250, 700):
                im_trans.putpixel((x, y), (255, 190, 90, 255))
        im_trans.save(rgba_sheet, "PNG")

        cc_cmd: list[str] = []
        cc_sheet_checks: list[tuple[str, tuple[int, int], tuple[int, int, int], Path]] = []

        def _capture_cc_run(sdcpp, cmd, output_path, **kwargs):
            cc_cmd[:] = list(cmd)
            ref_p = Path(cmd[cmd.index("-r") + 1])
            with Image.open(ref_p) as rim:
                cc_sheet_checks.append((rim.mode, rim.size, rim.getpixel((0, 0)), ref_p))
            Image.new("RGB", (1344, 768), (255, 255, 255)).save(output_path, "PNG")
            return (1344, 768)

        with (
            mock.patch("app.backends._release_comfyui_vram_if_running"),
            mock.patch.object(b_sd, "_run_sdcpp_command", side_effect=_capture_cc_run),
        ):
            b_sd.generate_custom_sheet(rgba_sheet, "三视图测试", self.data_dir / "tmp" / "cc_out.png", seed=7)
        self.assertEqual(len(cc_sheet_checks), 1)
        rmode, rsize, corner_px, rpath = cc_sheet_checks[0]
        self.assertEqual(rmode, "RGB")
        self.assertLessEqual(max(rsize), 1024)
        self.assertEqual(corner_px, (255, 255, 255))
        self.assertFalse(rpath.exists(), "scaled temp custom sheet must be cleaned up")
        self.assertEqual(cc_cmd[cc_cmd.index("--steps") + 1], "20")
        self.assertNotIn("--sigmas", cc_cmd)
        self.assertIn("qwen_image_2.1_int8_convrot.safetensors", cc_cmd[cc_cmd.index("--diffusion-model") + 1])
        self.assertNotIn("--model-args", cc_cmd)  # 1-image custom sheet keeps prefix_cache enabled

        # Only dit_turbo installed -> falls back cleanly to 8-step turbo (isolate from host KNOWN_MODEL_DIRS!)
        dit_base_p.unlink()
        try:
            with (
                mock.patch("app.backends._release_comfyui_vram_if_running"),
                mock.patch("app.backends.collect_sdcpp_model_search_dirs", return_value=[models_dir]),
                mock.patch.object(b_sd, "_run_sdcpp_command", side_effect=_capture_cc_run),
            ):
                b_sd.generate_custom_sheet(rgba_sheet, "三视图回退", self.data_dir / "tmp" / "cc_fb.png", seed=8)
            self.assertEqual(cc_cmd[cc_cmd.index("--steps") + 1], "8")
            self.assertIn("--sigmas", cc_cmd)
        finally:
            dit_base_p.write_bytes(b"base")

        # 4. Preflight hard-block + 6-image reference cap tightening + HTTP 400 without empty run slot
        self.assertIsNotNone(backends_mod.check_sdcpp_vram_preflight(3.5, 5, 3))
        self.assertIsNotNone(backends_mod.check_sdcpp_vram_preflight(4.0, 6, 4))
        self.assertIsNone(backends_mod.check_sdcpp_vram_preflight(4.0, 4, 3))
        self.assertIsNone(backends_mod.check_sdcpp_vram_preflight(5.0, 6, 4))

        t_6img = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa", "naifen", "naigou", "naimao"],
                gen_mode="group",
                style_mode="world",
                style_id="pastel_mist",
                ratio="16:9",
                scene_text="草坪合影",
            ),
            self.server.presets,
        )[0]
        self.assertEqual(len(t_6img.reference_images), 5)  # 4 chars + style board -> 6 total w/ blank canvas
        imgs_6, tmps_6 = backends_mod._prepare_local_reference_inputs(t_6img, self.data_dir / "tmp")
        try:
            self.assertEqual(len(imgs_6), 6)
            for c_img in imgs_6[1:5]:
                with Image.open(c_img) as im_c:
                    self.assertLessEqual(max(im_c.size), 320)
            with Image.open(imgs_6[5]) as im_sw:
                self.assertLessEqual(max(im_sw.size), 288)
        finally:
            for tf in tmps_6:
                tf.unlink(missing_ok=True)

        b_35 = backends_mod.LocalSDCppBackend(
            {
                "local_sdcpp_path": str(fake_sd),
                "local_sdcpp_models_dir": str(models_dir),
                "local_sdcpp_vram_gb": "3.5",
            },
            self.data_dir / "tmp",
            presets=self.server.presets,
        )
        with self.assertRaises(ValueError):
            b_35.generate_image(t_6img, self.data_dir / "tmp" / "blocked.png")

        # HTTP 400 and ZERO empty run slot created
        requests.put(
            f"{self.base}/api/settings",
            json={
                "local_backend_mode": "sdcpp",
                "local_sdcpp_path": str(fake_sd),
                "local_sdcpp_models_dir": str(models_dir),
                "local_sdcpp_vram_gb": "3.5",
            },
            timeout=5,
        )
        sess = requests.post(f"{self.base}/api/sessions", json={"title": "预检测试"}, timeout=5).json()
        r_block = requests.post(
            f"{self.base}/api/generate",
            json={
                "sessionId": sess["id"],
                "charIds": ["naiwa", "naifen", "naigou", "naimao"],
                "genMode": "group",
                "styleMode": "world",
                "worldId": "pastel_mist",
                "ratio": "16:9",
                "scene": "草坪合影",
                "channel": "local_qwen",
            },
            timeout=5,
        )
        self.assertEqual(r_block.status_code, 400)
        sess_after = self.server.storage.get_session(sess["id"])
        assert sess_after is not None
        self.assertEqual(sess_after["runs"], [])

        # 5. Progress 5-stage state machine (ignores plan header, handles vae_encode & tot>100, silences heartbeat after sampling)
        #    + RGBA output normalized cleanly to RGB PNG!
        prog_script = fake_dir / "fake_sd_5stage.py"
        prog_script.write_text(
            "import sys, time\n"
            "from PIL import Image\n"
            "print('[V]   phase vae_decode: load_vae --- run_plan.cpp:97', flush=True)\n"
            "print('[V] VAE encode tile size: 256x256 pixels', flush=True)\n"
            "print('[V] num tiles : 10, 12', flush=True)\n"
            "print('  |=====>| 60/120 - 0.50s/it', flush=True)\n"
            "print('[I] encode_prompt completed in 2.00 s', flush=True)\n"
            "print('[I] sampling started: method=euler, steps=8', flush=True)\n"
            "print('  |=>    | 1/8 - 10.00s/it', flush=True)\n"
            "time.sleep(2.0)\n"
            "print('[V] VAE decode tile size: 256x256 pixels', flush=True)\n"
            "print('  |======| 128/128 - 0.10s/it', flush=True)\n"
            "im = Image.new('RGBA', (64, 64), (0, 0, 0, 0))\n"
            "im.putpixel((10, 10), (20, 40, 60, 255))\n"
            "im.save(sys.argv[1], 'PNG')\n",
            encoding="utf-8",
        )
        events_5: list[tuple[int, str]] = []
        out_5 = self.data_dir / "tmp" / "sd_5stage.png"
        sz_5 = b_sd._run_sdcpp_command(
            Path(sys.executable),
            [sys.executable, str(prog_script), str(out_5)],
            out_5,
            est_total_sec=20.0,
            progress_cb=lambda cur, _tot, msg: events_5.append((cur, msg)),
        )
        self.assertEqual(sz_5, (64, 64))
        with Image.open(out_5) as im_out:
            self.assertEqual(im_out.mode, "RGB")
            self.assertEqual(im_out.getpixel((0, 0)), (255, 255, 255))
            self.assertEqual(im_out.getpixel((10, 10)), (20, 40, 60))
        pcts = [p for p, _ in events_5]
        self.assertEqual(pcts, sorted(pcts), f"Percentages must be monotonic: {events_5}")
        enc_tile_msgs = [m for _, m in events_5 if "60/120" in m]
        self.assertTrue(enc_tile_msgs and "编码参考图分块" in enc_tile_msgs[0], events_5)
        self.assertFalse(any("正在装载模型权重" in m for m in enc_tile_msgs), events_5)
        samp_idx = next((i for i, (_, m) in enumerate(events_5) if "1/8" in m), None)
        self.assertIsNotNone(samp_idx, events_5)
        assert samp_idx is not None
        for _, m in events_5[samp_idx + 1 :]:
            self.assertNotIn("已耗时", m, events_5)
        dec_msgs = [p for p, m in events_5 if "128/128" in m]
        self.assertTrue(dec_msgs and dec_msgs[0] >= 90, events_5)

        # 6. _create_local_backend 20s TTL cache + PUT /api/settings invalidation
        server_mod.invalidate_environment_cache(REPO_ROOT, self.data_dir)
        cfg_cache = {
            "local_backend_mode": "sdcpp",
            "local_sdcpp_path": str(fake_sd),
            "local_sdcpp_models_dir": str(models_dir),
            "local_sdcpp_vram_gb": "4",
        }
        fake_env = {"effective_local_engine": "sdcpp", "sdcpp_recommended_vram_gb": 4.0}
        with mock.patch("app.server.inspect_environment", return_value=fake_env) as m_insp:
            server_mod._create_local_backend(REPO_ROOT, self.data_dir, cfg_cache, self.server.presets, self.data_dir / "tmp")
            server_mod._create_local_backend(REPO_ROOT, self.data_dir, cfg_cache, self.server.presets, self.data_dir / "tmp")
            self.assertEqual(m_insp.call_count, 1)
            requests.put(f"{self.base}/api/settings", json={"local_sdcpp_vram_gb": "5"}, timeout=5)
            server_mod._create_local_backend(REPO_ROOT, self.data_dir, cfg_cache, self.server.presets, self.data_dir / "tmp")
            self.assertEqual(m_insp.call_count, 2)

        # 7. R3 (R-C06): LocalSDCppBackend crops user style_mode="ref" to mismatched swatch while LocalQwenBackend preserves full ref (M13)
        from app.backends import LocalQwenBackend

        user_ref_tall = self.data_dir / "r3_user_ref_tall.png"
        Image.new("RGB", (720, 960), (20, 60, 120)).save(user_ref_tall, "PNG")
        t_ref_r3 = compile_generation_tasks(
            CompileRequest(
                char_ids=["naiwa"],
                scene_text="夜晚街角温暖的小书店橱窗前观察复古地球仪",
                style_mode="ref",
                style_ref_path=user_ref_tall,
                ratio="2:3",
            ),
            self.server.presets,
        )[0]
        self.assertFalse(t_ref_r3.style_ref_is_board)
        self.assertIn("style_ref", t_ref_r3.slots_used)

        sd_ref_cmd: list[str] = []

        def _cap_sd_ref(sdcpp, cmd, output_path, **kwargs):
            sd_ref_cmd[:] = list(cmd)
            r_list = [Path(cmd[i + 1]) for i, tok in enumerate(cmd) if tok == "-r"]
            self.assertEqual(len(r_list), 3)
            with Image.open(r_list[2]) as sw_im:
                self.assertEqual(sw_im.size[0], sw_im.size[1], f"Expected 1:1 swatch crop for 2:3 canvas, got {sw_im.size}")
            Image.new("RGB", (832, 1248), (20, 60, 120)).save(output_path, "PNG")
            return (832, 1248)

        with (
            mock.patch("app.backends._release_comfyui_vram_if_running"),
            mock.patch("app.backends._prepare_style_texture_swatch", wraps=backends_mod._prepare_style_texture_swatch) as m_sw_sd,
            mock.patch.object(b_sd, "_run_sdcpp_command", side_effect=_cap_sd_ref),
        ):
            b_sd.generate_image(t_ref_r3, self.data_dir / "tmp" / "r3_sd_ref.png", seed=9)
            m_sw_sd.assert_called_once()

        lb_qwen = LocalQwenBackend({}, self.data_dir / "tmp", presets=self.server.presets)
        with (
            mock.patch.object(lb_qwen, "_require_qil", return_value=Path(sys.executable)),
            mock.patch("app.backends._prepare_style_texture_swatch", wraps=backends_mod._prepare_style_texture_swatch) as m_sw_qil,
            mock.patch.object(lb_qwen, "_run_qil_command", return_value=(64, 64)),
        ):
            lb_qwen.generate_image(t_ref_r3, self.data_dir / "tmp" / "r3_qwen_ref.png", seed=9)
            m_sw_qil.assert_not_called()

        # 8. R4: Non-blocking 5–6 GB 4-char 6-image slow advisory returns HTTP 202 with conflictsResolved & warnings
        self.assertIsNone(backends_mod.check_sdcpp_vram_advisory(4.5, 6, 4))
        self.assertIsNone(backends_mod.check_sdcpp_vram_advisory(6.6, 6, 4))
        self.assertIsNone(backends_mod.check_sdcpp_vram_advisory(5.0, 5, 3))
        adv_5 = backends_mod.check_sdcpp_vram_advisory(5.0, 6, 4)
        self.assertIsNotNone(adv_5)
        assert adv_5 is not None
        self.assertEqual(adv_5["type"], "vram_slow_advisory")
        self.assertIn("10–12 分钟", adv_5["message"])

        def _fake_group_gen(self_b, task, output_path, quality="turbo", seed=None, progress_cb=None, cancel_event=None, proc_register=None):
            Image.new("RGB", (64, 64), (200, 220, 200)).save(output_path, "PNG")
            return backends_mod.GenerationResult(
                output_path=output_path,
                seed=seed or 1,
                width=64,
                height=64,
                elapsed_sec=0.1,
                channel_used="local_qwen",
                reference_strategy=task.reference_strategy,
            )

        for vram_opt in ("5", "6"):
            requests.put(
                f"{self.base}/api/settings",
                json={
                    "local_backend_mode": "sdcpp",
                    "local_sdcpp_path": str(fake_sd),
                    "local_sdcpp_models_dir": str(models_dir),
                    "local_sdcpp_vram_gb": vram_opt,
                },
                timeout=5,
            )
            with mock.patch.object(backends_mod.LocalSDCppBackend, "generate_image", _fake_group_gen):
                r_adv = requests.post(
                    f"{self.base}/api/generate",
                    json={
                        "charIds": ["naiwa", "naifen", "naigou", "naimao"],
                        "genMode": "group",
                        "styleMode": "world",
                        "worldId": "pastel_mist",
                        "ratio": "16:9",
                        "scene": "草坪合影",
                        "channel": "local_qwen",
                    },
                    timeout=5,
                )
                self.assertEqual(r_adv.status_code, 202)
                j_adv = r_adv.json()
                self.assertTrue(
                    any(c.get("type") == "vram_slow_advisory" for c in j_adv.get("conflictsResolved") or []),
                    j_adv,
                )
                self.assertTrue(
                    any("10–12 分钟" in w for w in j_adv.get("warnings") or []),
                    j_adv,
                )
                done_adv = self._wait_job(j_adv["id"])
                self.assertEqual(done_adv["status"], "completed")

        # 9. R5 (R3-C03): Single-person portrait (9:16) naifen automatically uses square char_front_*.png
        self.assertIn("naifen", backends_mod.FRONT_REF_PREFERRED_CHAR_IDS)
        self.assertIn("naifen", backends_mod.PORTRAIT_FRONT_REF_CHAR_IDS)
        t_naifen_916 = compile_generation_tasks(
            CompileRequest(
                char_ids=["naifen"],
                gen_mode="single",
                style_mode="world",
                style_id="baroque_chiaroscuro",
                scene_text="正午阳光明媚的户外海边木栈道，微风吹拂海浪闪亮",
                action_preset_id="none",
                outfit_preset_id="milk_tea",
                ratio="9:16",
            ),
            self.server.presets,
        )[0]
        self.assertEqual(t_naifen_916.reference_strategy, "blank_canvas_first")
        nf_inputs, nf_tmps = backends_mod._prepare_local_reference_inputs(
            t_naifen_916,
            self.data_dir / "tmp",
            crop_user_style_ref=True,
        )
        try:
            self.assertGreaterEqual(len(nf_inputs), 2)
            char_ref = nf_inputs[1]
            self.assertTrue(char_ref.name.startswith("char_front_"), f"Expected char_front_ ref, got {char_ref.name}")
            with Image.open(char_ref) as im_nf_ref:
                self.assertEqual(im_nf_ref.mode, "RGB")
                self.assertEqual(im_nf_ref.size[0], im_nf_ref.size[1])
        finally:
            for tf in nf_tmps:
                tf.unlink(missing_ok=True)

    def test_run_params_snapshot_restore_on_delete_and_sidecar_cleanup(self) -> None:
        # 1. Ordinary runs snapshot params; video runs do not
        sess = requests.post(
            f"{self.base}/api/sessions",
            json={"title": "版本参数测试", "charIds": ["naiwa"], "scene": "初始场景"},
            timeout=5,
        ).json()
        sid = sess["id"]

        _, r1_id, _, _ = self.server.storage.begin_run_in_session(
            sid,
            {
                "kind": "single",
                "creationType": "scene",
                "charIds": ["naiwa"],
                "genMode": "single",
                "genCount": 1,
                "styleMode": "world",
                "worldId": "amber_noir_film",
                "ratio": "3:4",
                "scenePresetId": "free",
                "actionPresetId": "none",
                "outfitPresetId": "none",
                "scene": "版本一",
            },
            keep_versions=True,
        )
        img1 = self.server.storage.outputs_dir / "gen_test_r1.png"
        img1.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.server.storage.append_item_to_run(
            sid, r1_id, {"id": "w_rp_1", "charId": "naiwa", "label": "大奶蛙", "image": "data/outputs/gen_test_r1.png"}
        )

        _, r_vid_id, _, _ = self.server.storage.begin_run_in_session(
            sid, {"kind": "video", "charIds": ["naiwa"], "scene": "视频不应存参数"}, keep_versions=True
        )
        listed = requests.get(f"{self.base}/api/sessions", timeout=5).json()["sessions"]
        s_listed = next(s for s in listed if s["id"] == sid)
        r1_listed = next(r for r in s_listed["runs"] if r["id"] == r1_id)
        rv_listed = next(r for r in s_listed["runs"] if r["id"] == r_vid_id)
        self.assertEqual(r1_listed["params"]["scene"], "版本一")
        self.assertNotIn("params", rv_listed)

        # Clean up video run so r2 becomes the second run after r1
        self.assertEqual(self.server.storage.delete_run(sid, r_vid_id), "deleted")

        _, r2_id, _, _ = self.server.storage.begin_run_in_session(
            sid,
            {
                "kind": "single",
                "creationType": "sticker",
                "charIds": ["naiwa"],
                "genMode": "single",
                "genCount": 1,
                "styleMode": "world",
                "worldId": "amber_noir_film",
                "ratio": "1:1",
                "scenePresetId": "free",
                "actionPresetId": "none",
                "outfitPresetId": "none",
                "scene": "版本二",
            },
            keep_versions=True,
        )
        # Put a PNG and matching sidecar JSON in outputs/
        img2 = self.server.storage.outputs_dir / "gen_test_sidecar.png"
        json2 = self.server.storage.outputs_dir / "gen_test_sidecar.json"
        img2.write_bytes(b"\x89PNG\r\n\x1a\n")
        json2.write_text('{"prompt": "test"}', encoding="utf-8")
        self.server.storage.append_item_to_run(
            sid,
            r2_id,
            {"id": "w_rp_2", "charId": "naiwa", "label": "大奶蛙", "image": "data/outputs/gen_test_sidecar.png"},
        )

        # Verify API session reflects version 2 before deletion
        s_before = self.server.storage.get_session(sid)
        assert s_before is not None
        self.assertEqual(s_before["scene"], "版本二")
        self.assertEqual(s_before["creationType"], "sticker")
        self.assertTrue(img2.exists() and json2.exists())

        # 2. Deleting run 2 with ?hard=1 restores session top-level params from run 1 AND deletes sidecar .json
        res_del = requests.delete(f"{self.base}/api/sessions/{sid}/runs/{r2_id}?hard=1", timeout=5)
        self.assertEqual(res_del.status_code, 200)
        s_after = self.server.storage.get_session(sid)
        assert s_after is not None
        self.assertEqual(s_after["scene"], "版本一")
        self.assertEqual(s_after["creationType"], "scene")
        self.assertEqual(s_after["ratio"], "3:4")
        self.assertFalse(img2.exists())
        self.assertFalse(json2.exists())
        # Ensure root metadata files remain untouched
        self.assertTrue((self.data_dir / "sessions.json").exists())

    def test_stage3_trash_tmp_cache_list_models_preview_errors_and_srv11(self) -> None:
        from unittest import mock

        # 1. CS-VID-10: Soft delete -> /api/trash -> restore -> purge
        sess = requests.post(
            f"{self.base}/api/sessions",
            json={"title": "回收站测试", "charIds": ["naiwa"], "scene": "测试"},
            timeout=5,
        ).json()
        sid = sess["id"]
        _, rid, _, _ = self.server.storage.begin_run_in_session(
            sid, {"kind": "single", "charIds": ["naiwa"], "scene": "待删"}, keep_versions=True
        )
        t_img = self.server.storage.outputs_dir / "gen_trash_test.png"
        t_img.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.server.storage.append_item_to_run(
            sid, rid, {"id": "w_trash_1", "charId": "naiwa", "label": "大奶蛙", "image": "data/outputs/gen_trash_test.png"}
        )
        r_soft = requests.delete(f"{self.base}/api/works/w_trash_1", timeout=5)
        self.assertEqual(r_soft.status_code, 200)
        self.assertTrue(t_img.exists())
        trash_list = requests.get(f"{self.base}/api/trash", timeout=5).json()
        self.assertTrue(trash_list["supported"])
        trash_item = next(x for x in trash_list["items"] if x.get("kind") == "work")
        r_res = requests.post(f"{self.base}/api/trash/{trash_item['id']}/restore", timeout=5)
        self.assertEqual(r_res.status_code, 200)
        self.assertTrue(r_res.json()["restored"])
        self.assertIsNotNone(self.server.storage.find_work("w_trash_1"))
        # Delete again then permanently purge via DELETE /api/trash/<id>
        self.assertEqual(requests.delete(f"{self.base}/api/works/w_trash_1", timeout=5).status_code, 200)
        trash_item2 = next(x for x in requests.get(f"{self.base}/api/trash", timeout=5).json()["items"] if x.get("kind") == "work")
        r_purge = requests.delete(f"{self.base}/api/trash/{trash_item2['id']}", timeout=5)
        self.assertEqual(r_purge.status_code, 200)
        self.assertFalse(t_img.exists())
        self.assertEqual(requests.delete(f"{self.base}/api/trash/nonexistent", timeout=5).status_code, 404)

        # 2. CS-VID-13: data/tmp/* gets Cache-Control: no-store while outputs/* stays private, max-age=3600
        tmp_png = self.server.storage.tmp_dir / "cc_prev_cache_check.png"
        tmp_png.write_bytes(b"\x89PNG\r\n\x1a\n")
        r_tmp = requests.get(f"{self.base}/data/tmp/cc_prev_cache_check.png", timeout=5)
        self.assertEqual(r_tmp.status_code, 200)
        self.assertEqual(r_tmp.headers.get("Cache-Control"), "no-store")
        out_png = self.server.storage.outputs_dir / "cache_out_check.png"
        out_png.write_bytes(b"\x89PNG\r\n\x1a\n")
        r_out = requests.get(f"{self.base}/data/outputs/cache_out_check.png", timeout=5)
        self.assertEqual(r_out.status_code, 200)
        self.assertEqual(r_out.headers.get("Cache-Control"), "private, max-age=3600")

        # 3. CS-PROV-11: /api/setup/preview-endpoint (image & video) and /api/setup/list-models
        p_img = requests.post(
            f"{self.base}/api/setup/preview-endpoint",
            json={"mode": "image", "base_url": "https://relay.example.com/v1", "protocol": "openai_edits"},
            timeout=5,
        )
        self.assertEqual(p_img.status_code, 200)
        self.assertEqual(p_img.json()["url"], "https://relay.example.com/v1/images/edits")
        p_vid = requests.post(
            f"{self.base}/api/setup/preview-endpoint",
            json={"mode": "video", "base_url": "https://ark.cn-beijing.volces.com/api/v3", "provider": "volc_seedance"},
            timeout=5,
        )
        self.assertEqual(p_vid.status_code, 200)
        self.assertEqual(p_vid.json()["url"], "https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks")
        p_exact = requests.post(
            f"{self.base}/api/setup/preview-endpoint",
            json={"mode": "video", "base_url": "https://relay.example.com/custom/vid#", "exact_url": False},
            timeout=5,
        )
        self.assertEqual(p_exact.status_code, 200)
        self.assertEqual(p_exact.json()["url"], "https://relay.example.com/custom/vid")

        requests.put(
            f"{self.base}/api/settings",
            json={"cloud_api_base": "https://relay.example.com/v1", "cloud_api_key": "sk-list-secret-123456"},
            timeout=5,
        ).raise_for_status()
        # Cross-origin without new key rejected
        lm_cross = requests.post(
            f"{self.base}/api/setup/list-models",
            json={"mode": "image", "cloud_api_base": "https://evil.example.com/v1"},
            timeout=5,
        )
        self.assertEqual(lm_cross.status_code, 400)
        with mock.patch(
            "app.setup_manager.list_cloud_models",
            return_value={"ok": True, "models": ["gpt-image-1"], "model_buckets": {"image": ["gpt-image-1"], "video": [], "chat": []}},
        ) as m_list:
            lm_ok = requests.post(
                f"{self.base}/api/setup/list-models",
                json={"mode": "image", "cloud_api_base": "https://relay.example.com/v1"},
                timeout=5,
            )
            self.assertEqual(lm_ok.status_code, 200)
            self.assertEqual(lm_ok.headers.get("Cache-Control"), "no-store")
            self.assertEqual(lm_ok.json()["models"], ["gpt-image-1"])
            self.assertEqual(m_list.call_args.args[1], "sk-list-secret-123456")

        # 4. SRV-11: non-string cloud_key_pool_mode -> 400; Range +0-5 -> 416; diagnostics zip truncates >5MB log
        bad_pool = requests.post(
            f"{self.base}/api/setup/test-cloud",
            json={"cloud_api_base": "https://relay.example.com/v1", "cloud_key_pool_mode": 123},
            timeout=5,
        )
        self.assertEqual(bad_pool.status_code, 400)
        r_rng = requests.get(f"{self.base}/data/outputs/cache_out_check.png", headers={"Range": "bytes=+0-5"}, timeout=5)
        self.assertEqual(r_rng.status_code, 416)
        audit_path = self.server.storage.data_dir / "logs" / "cloud_audit.jsonl"
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_path.write_bytes((b"A" * (6 * 1024 * 1024)) + b"TAIL_MARKER\n")
        z_diag = requests.post(f"{self.base}/api/diagnostics/export", timeout=10)
        self.assertEqual(z_diag.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(z_diag.content)) as zf:
            audit_txt = zf.read("logs/cloud_audit.jsonl").decode("utf-8")
            self.assertIn("TAIL_MARKER", audit_txt)
            self.assertLess(len(audit_txt), 5_500_000)

        # 5. FE-CONTRACT-07: unhandled exceptions return sanitized Chinese messages (no raw traceback/HTML/secret)
        with mock.patch.object(self.server.storage, "list_sessions", side_effect=RuntimeError("<html>Traceback secret_internal_path C:\\foo</html>")):
            r500_get = requests.get(f"{self.base}/api/sessions", timeout=5)
            self.assertEqual(r500_get.status_code, 500)
            msg_get = r500_get.json()["error"]
            self.assertNotIn("Traceback", msg_get)
            self.assertNotIn("<html>", msg_get)
            self.assertNotIn("secret_internal_path", msg_get)
            self.assertIn("导出诊断包", msg_get)
        with mock.patch("app.server.test_cloud_connection", side_effect=RuntimeError("ConnectionError: raw English urllib3 failure")):
            r500_tc = requests.post(
                f"{self.base}/api/setup/test-cloud",
                json={"cloud_api_base": "https://relay.example.com/v1"},
                timeout=5,
            )
            self.assertEqual(r500_tc.status_code, 500)
            self.assertNotIn("urllib3", r500_tc.json()["error"])
        with mock.patch("app.server.test_video_connection", side_effect=RuntimeError("raw English exception")):
            r500_tv = requests.post(
                f"{self.base}/api/setup/test-video",
                json={"video_api_base": "https://relay.example.com/api/v1", "video_api_key": "sk-vid-123"},
                timeout=5,
            )
            self.assertEqual(r500_tv.status_code, 500)
            self.assertNotIn("raw English exception", r500_tv.json()["error"])

    def test_scrub_walk_strict_b64_and_large_string_speed(self) -> None:
        from app.server import _scrub_obj_secrets

        sec_sk = "sk-REAL_TEST_SECRET_9876543210abcdef"
        sec_ai = "AIzaSyREALTESTSECRET9876543210abcdef"
        bypass_a = "data:image/png;base64," + ("A" * 72) + f'",token="{sec_sk}"'
        bypass_b = "data:image/png;base64," + ("A" * 72) + sec_ai
        bypass_c = "data:image/png;base64," + ("A" * 72) + f";api_key={sec_sk}"
        pure_b64 = "data:image/png;base64," + ("A" * 160) + "=="

        res_a = _scrub_obj_secrets({"v": bypass_a}, [sec_sk])["v"]
        res_b = _scrub_obj_secrets({"v": bypass_b}, [])["v"]
        res_c = _scrub_obj_secrets({"v": bypass_c}, [sec_sk])["v"]
        res_pure = _scrub_obj_secrets({"v": pure_b64}, [sec_sk, sec_ai])["v"]
        self.assertNotIn(sec_sk, res_a)
        self.assertNotIn(sec_ai, res_b)
        self.assertNotIn(sec_sk, res_c)
        self.assertEqual(res_pure, pure_b64)

        huge_plain = "A" * (5 * 1024 * 1024)
        huge_uri_space = "data:image/png;base64," + ("A" * (5 * 1024 * 1024)) + " "
        t0 = time.perf_counter()
        self.assertEqual(_scrub_obj_secrets({"v": huge_plain}, [sec_sk])["v"], huge_plain)
        dt_plain = (time.perf_counter() - t0) * 1000.0
        t1 = time.perf_counter()
        self.assertEqual(_scrub_obj_secrets({"v": huge_uri_space}, [sec_sk])["v"], huge_uri_space)
        dt_uri = (time.perf_counter() - t1) * 1000.0
        self.assertLess(dt_plain, 500.0)
        self.assertLess(dt_uri, 500.0)

        mid_sec = "A" * (2 * 1024 * 1024) + f" Authorization: Bearer {sec_sk} " + "A" * (2 * 1024 * 1024)
        t2 = time.perf_counter()
        res_mid = _scrub_obj_secrets({"v": mid_sec}, [])["v"]
        dt_mid = (time.perf_counter() - t2) * 1000.0
        self.assertNotIn(sec_sk, res_mid)
        self.assertLess(dt_mid, 500.0)

    def test_preview_endpoint_ssot_and_parse_import_video_enrichment(self) -> None:
        cases = [
            ({"mode": "video", "base_url": "https://api.duomiapi.com", "provider": "openai_video", "dialect": "duomi_video"}, "/api/video/generate"),
            ({"mode": "video", "base_url": "https://api.wuyinkeji.com", "provider": "openai_video", "dialect": "suchuang_video"}, "/api/video/submit"),
            ({"mode": "video", "base_url": "https://api.grsai.com", "provider": "openai_video", "dialect": "grsai_video"}, "/v1/video/generations"),
            ({"mode": "video", "base_url": "https://api.duomiapi.com", "provider": "openai_video", "dialect": "auto"}, "/api/video/generate"),
            ({"mode": "video", "base_url": "https://api.wuyinkeji.com", "provider": "openai_video", "dialect": "auto"}, "/api/video/submit"),
            ({"mode": "video", "base_url": "https://api.klingai.com", "provider": "openai_video", "dialect": "auto", "model": "kling-v2"}, "/v1/videos/image2video"),
            ({"mode": "video", "base_url": "https://dashscope.aliyuncs.com/api/v1", "provider": "dashscope_wan", "model": "wanx2.1-kf2v-plus"}, "/api/v1/services/aigc/image2video/video-synthesis"),
            ({"mode": "image", "base_url": "https://image.pollinations.ai", "protocol": "pollinations"}, "/prompt"),
            ({"mode": "image", "base_url": "https://gen.pollinations.ai", "protocol": "pollinations"}, "/image"),
            ({"mode": "image", "base_url": "https://dashscope.aliyuncs.com/api/v1", "protocol": "dashscope_image", "model": "wanx2.1-t2i-turbo"}, "/api/v1/services/aigc/text2image/image-synthesis"),
            ({"mode": "image", "base_url": "https://dashscope.aliyuncs.com/api/v1", "protocol": "dashscope_image", "model": "wan2.5-i2i-preview", "has_refs": True}, "/api/v1/services/aigc/image2image/image-synthesis"),
        ]
        for payload, exp_suffix in cases:
            with self.subTest(payload=payload):
                r = requests.post(f"{self.base}/api/setup/preview-endpoint", json=payload, timeout=5)
                self.assertEqual(r.status_code, 200, r.text)
                body = r.json()
                self.assertEqual(body["endpointSuffix"], exp_suffix)
                self.assertTrue(body["url"].endswith(exp_suffix), body)

        r_sharp = requests.post(
            f"{self.base}/api/setup/preview-endpoint",
            json={"mode": "video", "base_url": "https://relay.example.com/custom/vid#", "exact_url": False},
            timeout=5,
        )
        self.assertEqual(r_sharp.status_code, 200)
        self.assertTrue(r_sharp.json()["exactUrl"])
        self.assertEqual(r_sharp.json()["url"], "https://relay.example.com/custom/vid")

        pi_vid = requests.post(
            f"{self.base}/api/setup/parse-import",
            json={"text": "https://relay.example.com/v1/video/generations\nsk-abc123456"},
            timeout=5,
        )
        self.assertEqual(pi_vid.status_code, 200)
        self.assertEqual(pi_vid.json()["video_provider"], "openai_video")
        self.assertEqual(pi_vid.json()["video_dialect"], "newapi_video")

        pi_sharp = requests.post(
            f"{self.base}/api/setup/parse-import",
            json={"text": "https://dashscope.aliyuncs.com/api/v1#\nsk-ds123456"},
            timeout=5,
        )
        self.assertEqual(pi_sharp.status_code, 200)
        self.assertTrue(pi_sharp.json()["exact_url"])

    def test_setup_probe_restores_masked_query_key_placeholder_and_headers(self) -> None:
        from unittest import mock

        requests.put(
            f"{self.base}/api/settings",
            json={
                "cloud_api_base": "https://generativelanguage.googleapis.com/v1beta?key=AIzaRealQueryKey1234567890",
                "cloud_api_key": "sk-saved-cloud-999999",
                "cloud_custom_headers": {"X-Tenant": "cloud-t1"},
                "video_api_base": "https://relay-vid.example.com/api/v1?key=vkRealQueryKey1234567890",
                "video_api_key": "sk-saved-video-888888",
                "video_custom_headers": {"X-Tenant": "vid-t1"},
            },
            timeout=5,
        ).raise_for_status()

        # Non-dict custom_headers rejected with 400
        bad_hdr = requests.post(
            f"{self.base}/api/setup/test-cloud",
            json={"cloud_api_base": "https://generativelanguage.googleapis.com/v1beta", "custom_headers": ["bad"]},
            timeout=5,
        )
        self.assertEqual(bad_hdr.status_code, 400)

        # Cross-origin masked ?key=**** rejected with 400
        cross_q = requests.post(
            f"{self.base}/api/setup/list-models",
            json={"mode": "image", "cloud_api_base": "https://evil.example.com/v1beta?key=****7890"},
            timeout=5,
        )
        self.assertEqual(cross_q.status_code, 400)

        # Same-origin masked ?key=**** + "***" api_key + saved headers restored
        with mock.patch("app.server.test_cloud_connection", return_value={"ok": True}) as m_tc:
            r_tc = requests.post(
                f"{self.base}/api/setup/test-cloud",
                json={
                    "cloud_api_base": "https://generativelanguage.googleapis.com/v1beta?key=****7890",
                    "cloud_api_key": "***",
                },
                timeout=5,
            )
            self.assertEqual(r_tc.status_code, 200)
            self.assertIn("AIzaRealQueryKey1234567890", m_tc.call_args.args[0])
            self.assertEqual(m_tc.call_args.args[1], "sk-saved-cloud-999999")
            self.assertEqual(m_tc.call_args.kwargs.get("custom_headers"), {"X-Tenant": "cloud-t1"})

        with mock.patch("app.setup_manager.list_cloud_models", return_value={"ok": True, "models": []}) as m_lm:
            r_lm = requests.post(
                f"{self.base}/api/setup/list-models",
                json={
                    "mode": "image",
                    "api_base": "https://generativelanguage.googleapis.com/v1beta?key=****7890",
                    "api_key": "***",
                },
                timeout=5,
            )
            self.assertEqual(r_lm.status_code, 200)
            self.assertIn("AIzaRealQueryKey1234567890", m_lm.call_args.args[0])
            self.assertEqual(m_lm.call_args.args[1], "sk-saved-cloud-999999")
            self.assertEqual(m_lm.call_args.kwargs.get("custom_headers"), {"X-Tenant": "cloud-t1"})

        with mock.patch("app.server.test_video_connection", return_value={"ok": True}) as m_tv:
            r_tv = requests.post(
                f"{self.base}/api/setup/test-video",
                json={
                    "video_api_base": "https://relay-vid.example.com/api/v1?key=****7890",
                    "video_api_key": "***",
                },
                timeout=5,
            )
            self.assertEqual(r_tv.status_code, 200)
            tv_cfg = m_tv.call_args.args[0]
            self.assertIn("vkRealQueryKey1234567890", tv_cfg["video_api_base"])
            self.assertEqual(tv_cfg["video_api_key"], "sk-saved-video-888888")
            self.assertEqual(tv_cfg.get("video_custom_headers"), {"X-Tenant": "vid-t1"})

    def test_active_tasks_summary_counts_preview_procs(self) -> None:
        class _FakeProc:
            def __init__(self, alive: bool) -> None:
                self._alive = alive

            def poll(self):
                return None if self._alive else 0

        alive_p = _FakeProc(True)
        dead_p = _FakeProc(False)
        with self.server._preview_lock:
            self.server._preview_procs.add(alive_p)
            self.server._preview_procs.add(dead_p)
        try:
            r = requests.get(f"{self.base}/api/runtime/active-tasks", timeout=5)
            self.assertEqual(r.status_code, 200)
            data = r.json()
            self.assertTrue(data["hasActive"])
            self.assertEqual(data["previewCount"], 1)
            self.assertGreaterEqual(data["transcode"], 1)
        finally:
            with self.server._preview_lock:
                self.server._preview_procs.discard(alive_p)
                self.server._preview_procs.discard(dead_p)

    def test_user_path_audit_backend_regressions(self) -> None:
        from unittest import mock

        # --- UP-03: test-cloud & list-models honor cloud_custom_headers (priority) and explicit {} ---
        r_set = requests.put(
            f"{self.base}/api/settings",
            json={
                "cloud_api_base": "https://api.example.com/v1",
                "cloud_api_key": "sk-old-cloud-key-1234",
                "cloud_custom_headers": {"X-Old": "old-v"},
                "video_api_base": "https://vid.example.com/v1",
                "video_api_key": "sk-old-vid-key-5678",
                "queue_mode": "replace",
            },
            timeout=5,
        )
        self.assertEqual(r_set.status_code, 200, r_set.text)

        with mock.patch("app.server.test_cloud_connection", return_value={"ok": True}) as m_tc:
            r1 = requests.post(
                f"{self.base}/api/setup/test-cloud",
                json={
                    "cloud_api_base": "https://api.example.com/v1",
                    "cloud_custom_headers": {"X-New": "new-v"},
                    "custom_headers": {"X-Low": "low-v"},
                },
                timeout=5,
            )
            self.assertEqual(r1.status_code, 200, r1.text)
            self.assertEqual(m_tc.call_args.kwargs.get("custom_headers"), {"X-New": "new-v"})

            r2 = requests.post(
                f"{self.base}/api/setup/test-cloud",
                json={"cloud_api_base": "https://api.example.com/v1", "cloud_custom_headers": {}},
                timeout=5,
            )
            self.assertEqual(r2.status_code, 200, r2.text)
            self.assertEqual(m_tc.call_args.kwargs.get("custom_headers"), {})

            r_bad = requests.post(
                f"{self.base}/api/setup/test-cloud",
                json={
                    "cloud_api_base": "https://api.example.com/v1",
                    "cloud_custom_headers": {"Authorization": "Bearer evil"},
                },
                timeout=5,
            )
            self.assertEqual(r_bad.status_code, 400)

        with mock.patch("app.setup_manager.list_cloud_models", return_value={"ok": True, "models": []}) as m_lm:
            rl1 = requests.post(
                f"{self.base}/api/setup/list-models",
                json={
                    "mode": "image",
                    "api_base": "https://api.example.com/v1",
                    "cloud_custom_headers": {"X-Lm": "lm-v"},
                    "custom_headers": {"X-Low": "low-v"},
                },
                timeout=5,
            )
            self.assertEqual(rl1.status_code, 200, rl1.text)
            self.assertEqual(m_lm.call_args.kwargs.get("custom_headers"), {"X-Lm": "lm-v"})

            rl2 = requests.post(
                f"{self.base}/api/setup/list-models",
                json={"mode": "image", "api_base": "https://api.example.com/v1", "custom_headers": {}},
                timeout=5,
            )
            self.assertEqual(rl2.status_code, 200, rl2.text)
            self.assertEqual(m_lm.call_args.kwargs.get("custom_headers"), {})

        # --- UP-31: cross-domain URL ?key=... recognized as key-optional without leaking old saved key ---
        with mock.patch("app.server.test_cloud_connection", return_value={"ok": True}) as m_tc2:
            rc = requests.post(
                f"{self.base}/api/setup/test-cloud",
                json={"cloud_api_base": "https://other.example.com/v1?key=qsecret123"},
                timeout=5,
            )
            self.assertEqual(rc.status_code, 200, rc.text)
            self.assertEqual(m_tc2.call_args.args[1], "")

        with mock.patch("app.setup_manager.list_cloud_models", return_value={"ok": True, "models": []}) as m_lm2:
            rlc = requests.post(
                f"{self.base}/api/setup/list-models",
                json={"mode": "image", "api_base": "https://other.example.com/v1?key=qsecret456"},
                timeout=5,
            )
            self.assertEqual(rlc.status_code, 200, rlc.text)
            self.assertEqual(m_lm2.call_args.args[1], "")

        with mock.patch("app.server.test_video_connection", return_value={"ok": True}) as m_tv2:
            rvc = requests.post(
                f"{self.base}/api/setup/test-video",
                json={"video_api_base": "https://other-vid.example.com/v1?api_key=vsecret789"},
                timeout=5,
            )
            self.assertEqual(rvc.status_code, 200, rvc.text)
            self.assertEqual(m_tv2.call_args.args[0]["video_api_key"], "")

        # --- UP-04: _on_setup_install_complete persists valid fields without overwriting unrelated settings ---
        fake_ff = self.data_dir / "ffmpeg.exe"
        fake_sd = self.data_dir / "sd-cli.exe"
        fake_models = self.data_dir / "sd_models"
        fake_ff.write_bytes(b"MZ")
        fake_sd.write_bytes(b"MZ")
        if os.name != "nt":
            # Real binaries carry the exec bit; without it the POSIX path validator rejects them
            os.chmod(fake_ff, 0o755)
            os.chmod(fake_sd, 0o755)
        fake_models.mkdir(parents=True, exist_ok=True)
        self.server._on_setup_install_complete(
            {"status": "completed", "engine": "ffmpeg", "ffmpegPath": str(fake_ff)}
        )
        s_after_ff = self.server.storage.get_internal_settings()
        self.assertEqual(s_after_ff["ffmpeg_path"], str(fake_ff))
        self.assertEqual(s_after_ff["queue_mode"], "replace")
        self.server._on_setup_install_complete(
            {"status": "completed", "engine": "sdcpp", "sdcppPath": str(fake_sd), "modelsDir": str(fake_models)}
        )
        s_after_sd = self.server.storage.get_internal_settings()
        self.assertEqual(s_after_sd["local_sdcpp_path"], str(fake_sd))
        self.assertEqual(s_after_sd["local_sdcpp_models_dir"], str(fake_models))
        self.assertEqual(s_after_sd["local_backend_mode"], "sdcpp")
        self.assertEqual(s_after_sd["channel"], "local_qwen")
        self.assertTrue(s_after_sd["onboarding_done"])
        self.assertEqual(s_after_sd["queue_mode"], "replace")
        self.assertEqual(s_after_sd["ffmpeg_path"], str(fake_ff))

        # Reconfigure mock cloud for generation tests below
        self.mock_cloud.configure_server(self.server)

        # --- UP-08 & UP-56: createNewRun preserves old run when keep_versions=False; scenePresetId normalized ---
        requests.put(f"{self.base}/api/settings", json={"keep_versions": False, "queue_mode": "queue"}, timeout=5)
        s_new = requests.post(f"{self.base}/api/sessions", json={"charIds": ["naiwa"]}, timeout=5).json()
        g1 = requests.post(
            f"{self.base}/api/generate",
            json={
                "sessionId": s_new["id"],
                "charIds": ["naiwa"],
                "creationType": "scene",
                "styleMode": "world",
                "worldId": "amber_noir_film",
                "scenePresetId": "azure_lake",
                "channel": "cloud_ref",
            },
            timeout=5,
        )
        self.assertEqual(g1.status_code, 202, g1.text)
        j1 = self._wait_job(g1.json()["id"])
        self.assertEqual(j1["status"], "completed")
        sess_after_g1 = self.server.storage.get_session(s_new["id"])
        assert sess_after_g1 is not None
        self.assertEqual(sess_after_g1["runs"][0]["params"]["scenePresetId"], "free")

        g2 = requests.post(
            f"{self.base}/api/generate",
            json={
                "sessionId": s_new["id"],
                "charIds": ["naiwa"],
                "creationType": "scene",
                "styleMode": "world",
                "worldId": "azure_horizon",
                "scenePresetId": "azure_lake",
                "createNewRun": True,
                "channel": "cloud_ref",
            },
            timeout=5,
        )
        self.assertEqual(g2.status_code, 202, g2.text)
        j2 = self._wait_job(g2.json()["id"])
        self.assertEqual(j2["status"], "completed")
        sess_after_g2 = self.server.storage.get_session(s_new["id"])
        assert sess_after_g2 is not None
        self.assertEqual(len(sess_after_g2["runs"]), 2)
        self.assertEqual(sess_after_g2["runs"][1]["params"]["scenePresetId"], "azure_lake")

        # --- UP-12: deleting sole item of a protected active run preserves the run ---
        s_prot = requests.post(f"{self.base}/api/sessions", json={"charIds": ["naiwa"]}, timeout=5).json()
        p_sid, p_rid, _, _ = self.server.storage.begin_run_in_session(s_prot["id"], {"charIds": ["naiwa"]})
        p_img = self.server.storage.outputs_dir / "prot_1.png"
        Image.new("RGB", (64, 64), (10, 20, 30)).save(p_img, "PNG")
        self.server.storage.append_item_to_run(
            p_sid, p_rid, {"id": "w_prot_1", "charId": "naiwa", "label": "保护测试", "image": "data/outputs/prot_1.png"}
        )
        ev_prot = threading.Event()
        with self.server.jobs._lock:
            self.server.jobs._jobs["j_prot_active"] = {
                "id": "j_prot_active",
                "status": "running",
                "sessionId": p_sid,
                "runId": p_rid,
                "items": [],
            }
            self.server.jobs._cancels["j_prot_active"] = ev_prot
        try:
            del_prot = requests.delete(f"{self.base}/api/works/w_prot_1", timeout=5)
            self.assertEqual(del_prot.status_code, 200)
            self.assertEqual(del_prot.json()["deleted"], 1)
            self.assertFalse(ev_prot.is_set())
            self.assertIsNotNone(self.server.storage.get_run_index(p_sid, p_rid))
        finally:
            with self.server.jobs._lock:
                self.server.jobs._jobs.pop("j_prot_active", None)
                self.server.jobs._cancels.pop("j_prot_active", None)

        # --- UP-13 & UP-37: replaceActive scopes to replaceSessionId and returns cancelledJobIds ---
        s_a = requests.post(f"{self.base}/api/sessions", json={"charIds": ["naiwa"]}, timeout=5).json()["id"]
        s_b = requests.post(f"{self.base}/api/sessions", json={"charIds": ["naiwa"]}, timeout=5).json()["id"]
        with self.server.jobs._lock:
            self.server.jobs._jobs["j_sess_a"] = {
                "id": "j_sess_a", "status": "queued", "sessionId": s_a, "runId": None, "rerollWorkId": None, "items": []
            }
            self.server.jobs._cancels["j_sess_a"] = threading.Event()
            self.server.jobs._jobs["j_sess_b"] = {
                "id": "j_sess_b", "status": "queued", "sessionId": s_b, "runId": None, "rerollWorkId": None, "items": []
            }
            self.server.jobs._cancels["j_sess_b"] = threading.Event()
        try:
            rep_r = requests.post(
                f"{self.base}/api/generate",
                json={
                    "sessionId": s_a,
                    "replaceActive": True,
                    "replaceSessionId": s_a,
                    "charIds": ["naiwa"],
                    "channel": "cloud_ref",
                },
                timeout=5,
            )
            self.assertEqual(rep_r.status_code, 202, rep_r.text)
            self.assertIn("j_sess_a", rep_r.json()["cancelledJobIds"])
            self.assertNotIn("j_sess_b", rep_r.json()["cancelledJobIds"])
            self.assertEqual(self.server.jobs._jobs["j_sess_b"]["status"], "queued")
            self._wait_job(rep_r.json()["id"])
        finally:
            with self.server.jobs._lock:
                self.server.jobs._jobs.pop("j_sess_a", None)
                self.server.jobs._cancels.pop("j_sess_a", None)
                self.server.jobs._jobs.pop("j_sess_b", None)
                self.server.jobs._cancels.pop("j_sess_b", None)

        # --- UP-38: DELETE /runs/<rid> returns 200 when cancel triggers discard_empty_run (non-sole run; sole empty run is guarded by R1-014) ---
        self.server.storage.begin_run_in_session(s_b, {"charIds": ["naiwa"]})
        d_sid, d_rid, _, _ = self.server.storage.begin_run_in_session(s_b, {"charIds": ["naiwa"]})
        with self.server.jobs._lock:
            self.server.jobs._jobs["j_del_empty"] = {
                "id": "j_del_empty", "status": "queued", "sessionId": d_sid, "runId": d_rid, "rerollWorkId": None, "items": []
            }
            self.server.jobs._cancels["j_del_empty"] = threading.Event()
        r_del_run = requests.delete(f"{self.base}/api/sessions/{d_sid}/runs/{d_rid}", timeout=5)
        self.assertEqual(r_del_run.status_code, 200, r_del_run.text)
        self.assertEqual(r_del_run.json()["deleted"], 1)

        # --- UP-49: single-prefix normalization & duplicate name blocking ---
        for dup_name in ("奶蛋", "蛋", "奶粉"):
            self.assertEqual(
                requests.post(
                    f"{self.base}/api/custom-characters/preview",
                    json={"name": dup_name, "trait": "重名测试", "baseCharId": "naiwa", "channel": "cloud_ref"},
                    timeout=5,
                ).status_code,
                400,
                msg=f"Expected duplicate built-in name {dup_name!r} to be rejected",
            )
        p_nn = requests.post(
            f"{self.base}/api/custom-characters/preview",
            json={"name": "奶奶", "trait": "慈祥笑脸", "baseCharId": "naiwa", "channel": "cloud_ref"},
            timeout=20,
        )
        self.assertEqual(p_nn.status_code, 200, p_nn.text)
        self.assertEqual(p_nn.json()["name"], "奶奶")
        p_nnt = requests.post(
            f"{self.base}/api/custom-characters/preview",
            json={"name": "奶奶茶", "trait": "珍珠奶茶色", "baseCharId": "naiwa", "channel": "cloud_ref"},
            timeout=20,
        )
        self.assertEqual(p_nnt.status_code, 200, p_nnt.text)
        self.assertEqual(p_nnt.json()["name"], "奶奶茶")
        s_nnt = requests.post(
            f"{self.base}/api/custom-characters/save",
            json={
                "name": p_nnt.json()["name"],
                "trait": p_nnt.json()["trait"],
                "baseCharId": p_nnt.json()["baseCharId"],
                "previewUrl": p_nnt.json()["previewUrl"],
            },
            timeout=5,
        )
        self.assertEqual(s_nnt.status_code, 201, s_nnt.text)
        self.assertEqual(
            requests.post(
                f"{self.base}/api/custom-characters/preview",
                json={"name": "奶奶茶", "trait": "重复测试", "baseCharId": "naiwa", "channel": "cloud_ref"},
                timeout=5,
            ).status_code,
            400,
        )
        self.assertEqual(
            requests.post(
                f"{self.base}/api/custom-characters/save",
                json={
                    "name": "奶奶茶",
                    "trait": "重复测试",
                    "baseCharId": "naiwa",
                    "previewUrl": p_nn.json()["previewUrl"],
                },
                timeout=5,
            ).status_code,
            400,
        )

        # --- UP-50: ZIP export skips missing/unreadable files and exposes X-Export-Count / X-Skipped-Count ---
        rz = requests.post(
            f"{self.base}/api/works/export-zip",
            json={"workIds": ["w_seed_101", "w_nonexistent_zip"]},
            timeout=5,
        )
        self.assertEqual(rz.status_code, 200, rz.text)
        self.assertEqual(rz.headers.get("X-Export-Count"), "1")
        self.assertEqual(rz.headers.get("X-Skipped-Count"), "1")
        with mock.patch("zipfile.ZipFile.write", side_effect=OSError("disk vanished")):
            rz_all_fail = requests.post(
                f"{self.base}/api/works/export-zip",
                json={"workIds": ["w_seed_101"]},
                timeout=5,
            )
            self.assertEqual(rz_all_fail.status_code, 400)

        # --- UP-51: trash sessionSnapshot.styleRefUrl protection & kind=="run" reconciliation ---
        ref_url = "data/uploads/ref_trash_keep.png"
        with self.server.storage._lock:
            self.server.storage._trash.append(
                {
                    "id": "tr_style_keep",
                    "kind": "work",
                    "sessionSnapshot": {"styleRefUrl": ref_url},
                    "items": [],
                    "mediaUrls": [],
                }
            )
            refs_now = self.server.storage._collect_referenced_data_urls_locked()
            self.assertIn(ref_url, refs_now)
            live_sess = next(s for s in self.server.storage._sessions if s.get("runs") and s["runs"][0].get("items"))
            live_run = live_sess["runs"][0]
            self.server.storage._trash.append(
                {
                    "id": "tr_dup_run",
                    "kind": "run",
                    "sessionId": live_sess["id"],
                    "runId": live_run["id"],
                    "items": list(live_run["items"]),
                    "mediaUrls": [],
                }
            )
        self.server.storage._reconcile_trash_with_sessions()
        self.assertFalse(any(t.get("id") == "tr_dup_run" for t in self.server.storage._trash))

    def test_round2_audit_backend_regressions(self) -> None:
        # 1. UP-31: ?token= / ?sig= must NOT satisfy optional-key check in test-cloud, list-models, or test-video
        with (
            mock.patch("app.server.test_cloud_connection", return_value={"ok": True}) as m_tc,
            mock.patch("app.setup_manager.list_cloud_models", return_value={"models": []}) as m_lm,
            mock.patch("app.server.test_video_connection", return_value={"ok": True}) as m_tv,
        ):
            r_tc_sig = requests.post(
                f"{self.base}/api/setup/test-cloud",
                json={"cloud_api_base": "https://relay.example.com/v1?sig=SIG_SECRET", "cloud_api_key": "", "cloud_auth_mode": "auto"},
                timeout=5,
            )
            self.assertEqual(r_tc_sig.status_code, 400, r_tc_sig.text)
            self.assertNotIn("SIG_SECRET", r_tc_sig.text)
            m_tc.assert_not_called()

            r_lm_img_tok = requests.post(
                f"{self.base}/api/setup/list-models",
                json={"mode": "image", "api_base": "https://relay.example.com/v1?token=TOK_SECRET", "api_key": "", "auth_mode": "auto"},
                timeout=5,
            )
            self.assertEqual(r_lm_img_tok.status_code, 400, r_lm_img_tok.text)
            self.assertNotIn("TOK_SECRET", r_lm_img_tok.text)
            r_lm_vid_tok = requests.post(
                f"{self.base}/api/setup/list-models",
                json={"mode": "video", "api_base": "https://relay.example.com/v1?token=TOK_SECRET", "api_key": "", "auth_mode": "auto"},
                timeout=5,
            )
            self.assertEqual(r_lm_vid_tok.status_code, 400, r_lm_vid_tok.text)
            m_lm.assert_not_called()

            r_tv_sig = requests.post(
                f"{self.base}/api/setup/test-video",
                json={
                    "video_provider": "openai_video",
                    "video_api_base": "https://relay.example.com/v1?sig=VSIG_SECRET",
                    "video_api_key": "",
                    "video_auth_mode": "auto",
                },
                timeout=5,
            )
            self.assertEqual(r_tv_sig.status_code, 400, r_tv_sig.text)
            self.assertNotIn("VSIG_SECRET", r_tv_sig.text)
            m_tv.assert_not_called()

            # Valid ?key= passes and video_custom_headers=None falls back to custom_headers (UP-03)
            r_tv_ok = requests.post(
                f"{self.base}/api/setup/test-video",
                json={
                    "video_provider": "openai_video",
                    "video_api_base": "https://relay.example.com/v1?key=VK_QUERY_999",
                    "video_api_key": "",
                    "video_auth_mode": "auto",
                    "video_custom_headers": None,
                    "custom_headers": {"X-Trace": "fallback-ok"},
                },
                timeout=5,
            )
            self.assertEqual(r_tv_ok.status_code, 200, r_tv_ok.text)
            self.assertEqual(m_tv.call_args.args[0].get("video_custom_headers"), {"X-Trace": "fallback-ok"})

            r_tc_ok = requests.post(
                f"{self.base}/api/setup/test-cloud",
                json={"cloud_api_base": "https://relay.example.com/v1?key=CK_QUERY_999", "cloud_api_key": "", "cloud_auth_mode": "auto"},
                timeout=5,
            )
            self.assertEqual(r_tc_ok.status_code, 200, r_tc_ok.text)
            m_tc.assert_called_once()

            r_lm_vid_ok = requests.post(
                f"{self.base}/api/setup/list-models",
                json={"mode": "video", "api_base": "https://relay.example.com/v1?key=VK_QUERY_999", "api_key": "", "auth_mode": "auto"},
                timeout=5,
            )
            self.assertEqual(r_lm_vid_ok.status_code, 200, r_lm_vid_ok.text)
            m_lm.assert_called_once()

        # 2. UP-47: batch-caption RuntimeError returns 400 with redacted per-work error message
        with mock.patch.object(
            self.server.storage,
            "batch_apply_work_caption",
            side_effect=RuntimeError(f"处理作品 「测试图」（w_seed_101） 失败：编码异常 {Path.home()}"),
        ):
            r_bc = requests.post(
                f"{self.base}/api/works/batch-caption",
                json={"workIds": ["w_seed_101"], "captionStyle": "top_bar", "captionText": "你好"},
                timeout=5,
            )
        self.assertEqual(r_bc.status_code, 400, r_bc.text)
        err_text = r_bc.json().get("error", "")
        self.assertIn("w_seed_101", err_text)
        self.assertNotIn(str(Path.home()), err_text)

        # 3. UP-04: _on_setup_install_complete persists qilPath and switches sdcpp -> qil
        fake_qil = self.data_dir / "qil_bin" / "qil.exe"
        fake_qil.parent.mkdir(parents=True, exist_ok=True)
        fake_qil.write_bytes(b"MZ")
        if os.name != "nt":
            os.chmod(fake_qil, 0o755)
        self.server.storage.update_settings({"local_backend_mode": "sdcpp", "local_qil_path": ""})
        self.server._on_setup_install_complete(
            {"status": "completed", "engine": "qil", "qilPath": str(fake_qil)}
        )
        saved_after_qil = self.server.storage.get_internal_settings()
        self.assertEqual(saved_after_qil["local_qil_path"], str(fake_qil))
        self.assertEqual(saved_after_qil["local_backend_mode"], "qil")
        self.assertEqual(saved_after_qil["channel"], "local_qwen")
        self.assertTrue(saved_after_qil["onboarding_done"])
        self.server._on_setup_install_complete({"status": "completed", "engine": "qil", "qilPath": ""})
        self.assertEqual(self.server.storage.get_internal_settings()["local_qil_path"], str(fake_qil))

        # 4. UP-38: DELETE last run returns 400 WITHOUT cancelling active media ops/jobs; race returns deleted=True
        only_sess = self.server.storage.create_session({"charIds": ["naiwa"], "title": "唯一版本测试"})
        _, only_rid, _, _ = self.server.storage.begin_run_in_session(only_sess["id"], {"charIds": ["naiwa"]})
        self.server.storage.append_item_to_run(
            only_sess["id"], only_rid, {"id": "w_last_keep", "charId": "naiwa", "label": "最后一张", "image": "data/outputs/last.png"}
        )
        with (
            mock.patch.object(self.server, "cancel_media_ops_for_works") as m_cm,
            mock.patch.object(self.server.jobs, "cancel_jobs_for_run") as m_cj,
            mock.patch.object(self.server.video_jobs, "cancel_jobs_for_run") as m_cvj,
        ):
            r_last = requests.delete(f"{self.base}/api/sessions/{only_sess['id']}/runs/{only_rid}", timeout=5)
            self.assertEqual(r_last.status_code, 400, r_last.text)
            m_cm.assert_not_called()
            m_cj.assert_not_called()
            m_cvj.assert_not_called()

        _, second_rid, _, _ = self.server.storage.begin_run_in_session(only_sess["id"], {"charIds": ["naiwa"]})
        self.server.storage.append_item_to_run(
            only_sess["id"], second_rid, {"id": "w_race_del", "charId": "naiwa", "label": "竞态版本", "image": "data/outputs/race.png"}
        )
        with mock.patch.object(self.server.storage, "delete_run", return_value="not_found"):
            r_race = requests.delete(f"{self.base}/api/sessions/{only_sess['id']}/runs/{second_rid}", timeout=5)
            self.assertEqual(r_race.status_code, 200, r_race.text)
            self.assertIs(r_race.json().get("deleted"), True)

        # 5. UP-56: create_session normalizes scenePresetId to "free" for non-world styleMode or cross-style/unknown preset
        first_scene = self.server.presets.scenes[0]
        other_style = next(
            (st["id"] for st in self.server.presets.styles if st["id"] != first_scene.get("style_id")),
            None,
        )
        s_custom = self.server.storage.create_session(
            {"charIds": ["naiwa"], "styleMode": "custom", "worldId": first_scene["style_id"], "scenePresetId": first_scene["id"]}
        )
        self.assertEqual(s_custom["scenePresetId"], "free")
        s_ref = self.server.storage.create_session(
            {"charIds": ["naiwa"], "styleMode": "ref", "worldId": first_scene["style_id"], "scenePresetId": first_scene["id"]}
        )
        self.assertEqual(s_ref["scenePresetId"], "free")
        if other_style is not None:
            s_cross = self.server.storage.create_session(
                {"charIds": ["naiwa"], "styleMode": "world", "worldId": other_style, "scenePresetId": first_scene["id"]}
            )
            self.assertEqual(s_cross["scenePresetId"], "free")
        s_valid = self.server.storage.create_session(
            {"charIds": ["naiwa"], "styleMode": "world", "worldId": first_scene["style_id"], "scenePresetId": first_scene["id"]}
        )
        self.assertEqual(s_valid["scenePresetId"], first_scene["id"])

    def test_audit_fixes_http_framing_range_ads_symlinks_and_shutdown_races(self) -> None:
        import socket

        def _raw_http(req_bytes: bytes) -> bytes:
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                sock.sendall(req_bytes)
                sock.shutdown(socket.SHUT_WR)
                chunks: list[bytes] = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                return b"".join(chunks)

        # 1. Duplicate Host / duplicate Origin rejected with 403
        resp_dup_host = _raw_http(
            f"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nHost: evil.example\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        self.assertTrue(resp_dup_host.startswith(b"HTTP/1.1 403"), resp_dup_host[:120])

        resp_dup_orig = _raw_http(
            (
                f"POST /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                f"Origin: http://127.0.0.1:{self.port}\r\nOrigin: https://evil.example\r\n"
                "Content-Length: 2\r\nConnection: close\r\n\r\n{}"
            ).encode("ascii")
        )
        self.assertTrue(resp_dup_orig.startswith(b"HTTP/1.1 403"), resp_dup_orig[:120])

        # 2. Transfer-Encoding: gzip, chunked / duplicate Content-Length / non-strict +5 / oversize -> 400
        for raw_req in (
            f"POST /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nTransfer-Encoding: gzip, chunked\r\n\r\n0\r\n\r\n".encode("ascii"),
            f"POST /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{{}}".encode("ascii"),
            f"POST /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: +2\r\n\r\n{{}}".encode("ascii"),
            f"POST /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: 25000000\r\n\r\n".encode("ascii"),
            f"POST /api/uploads/style-ref HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Type: multipart/form-data; boundary=abc\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n".encode("ascii"),
        ):
            r_raw = _raw_http(raw_req)
            self.assertTrue(r_raw.startswith(b"HTTP/1.1 400"), r_raw[:160])

        # 3. Non-string JSON upload fields rejected with 400
        r_bad_up = requests.post(
            f"{self.base}/api/uploads/style-ref",
            json={"dataUrl": ["not-a-str"], "filename": 123},
            timeout=5,
        )
        self.assertEqual(r_bad_up.status_code, 400)

        # 4. Range edge cases on 0-byte empty file & inverted/zero suffix ranges + NTFS ADS colon blocked
        empty_f = self.server.storage.outputs_dir / "empty_zero.png"
        empty_f.write_bytes(b"")
        for rng in ("bytes=0-0", "bytes=-5", "bytes=-0", "bytes=10-5"):
            r_e = requests.get(f"{self.base}/data/outputs/empty_zero.png", headers={"Range": rng}, timeout=5)
            self.assertEqual(r_e.status_code, 416, f"Expected 416 for Range={rng}")
            self.assertEqual(r_e.headers.get("Content-Range"), "bytes */0")

        r_ads = requests.get(f"{self.base}/assets/characters/naiwa/front.png:secret", timeout=5)
        self.assertEqual(r_ads.status_code, 403)

        # 5. Non-static-image styleRefUrl and custom-character previewUrl rejected with 400 (never 500)
        mp4_fake = self.server.storage.outputs_dir / "not_a_style.mp4"
        mp4_fake.write_bytes(b"\x00\x00\x00\x18ftypisom")
        r_style_mp4 = requests.post(
            f"{self.base}/api/generate",
            json={"charIds": ["naiwa"], "styleMode": "ref", "styleRefUrl": "data/outputs/not_a_style.mp4", "channel": "cloud_ref"},
            timeout=5,
        )
        self.assertEqual(r_style_mp4.status_code, 400)

        tmp_mp4 = self.server.storage.tmp_dir / "cc_prev_bad.mp4"
        tmp_mp4.write_bytes(b"\x00\x00\x00\x18ftypisom")
        r_cc_mp4 = requests.post(
            f"{self.base}/api/custom-characters/save",
            json={"name": "奶视频", "trait": "测试", "baseCharId": "naiwa", "previewUrl": "data/tmp/cc_prev_bad.mp4"},
            timeout=5,
        )
        self.assertEqual(r_cc_mp4.status_code, 400)

        # 6. Pool submit RuntimeError during concurrent shutdown rolls back queued job & empty run
        s_shut = requests.post(f"{self.base}/api/sessions", json={"title": "停机回滚", "charIds": ["naiwa"]}, timeout=5).json()
        with mock.patch.object(
            self.server.jobs._cloud_pool,
            "submit",
            side_effect=RuntimeError("cannot schedule new futures after shutdown"),
        ):
            r_shut = requests.post(
                f"{self.base}/api/generate",
                json={"sessionId": s_shut["id"], "charIds": ["naiwa"], "channel": "cloud_ref"},
                timeout=5,
            )
        self.assertEqual(r_shut.status_code, 400)
        self.assertEqual(self.server.storage.get_session(s_shut["id"])["runs"], [])
        self.assertEqual(self.server.jobs.list_active_jobs(), [])

    def test_wave2_framing_connection_close_urlparse_junction_cache_and_error_codes(self) -> None:
        import socket
        import subprocess
        from app import server as srv_mod

        def _raw_http(req_bytes: bytes) -> bytes:
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                sock.sendall(req_bytes)
                sock.shutdown(socket.SHUT_WR)
                chunks: list[bytes] = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                return b"".join(chunks)

        # 1. Framing desync 400 responses MUST advertise Connection: close; normal HTTP/1.1 keep-alive MUST NOT
        r_te = _raw_http(
            f"POST /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n".encode("ascii")
        )
        head_te = r_te.split(b"\r\n\r\n", 1)[0].decode("latin1")
        self.assertTrue(head_te.startswith("HTTP/1.1 400"))
        self.assertIn("connection: close", head_te.lower())

        r_dup_cl = _raw_http(
            f"POST /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{{}}".encode("ascii")
        )
        head_dup = r_dup_cl.split(b"\r\n\r\n", 1)[0].decode("latin1")
        self.assertTrue(head_dup.startswith("HTTP/1.1 400"))
        self.assertIn("connection: close", head_dup.lower())

        # Normal keep-alive GET without Connection: close should stay keep-alive (no Connection: close header)
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(f"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode("ascii"))
            first_resp = sock.recv(4096)
        head_ok = first_resp.split(b"\r\n\r\n", 1)[0].decode("latin1")
        self.assertTrue(head_ok.startswith("HTTP/1.1 200"))
        self.assertNotIn("connection: close", head_ok.lower())

        # 2. IPv6 [::1]:port Host/Origin & valid empty-body POSTs (CL:0 and omitted CL)
        r_v6 = _raw_http(
            (
                f"POST /api/setup/install-cancel HTTP/1.1\r\nHost: [::1]:{self.port}\r\n"
                f"Origin: http://[::1]:{self.port}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
        )
        self.assertTrue(r_v6.startswith(b"HTTP/1.1 200"), r_v6[:120])

        r_nocl = _raw_http(
            (
                f"POST /api/setup/install-cancel HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                f"Origin: http://127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
        )
        self.assertTrue(r_nocl.startswith(b"HTTP/1.1 200"), r_nocl[:120])

        # 3. Malformed request target http://[invalid/ returns clean 400 on GET/POST/PUT/DELETE (never unhandled crash/500)
        for meth in ("GET", "POST", "PUT", "DELETE"):
            cl_hdr = "Content-Length: 0\r\n" if meth in ("POST", "PUT") else ""
            r_bad_u = _raw_http(
                f"{meth} http://[invalid/ HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: http://127.0.0.1:{self.port}\r\n{cl_hdr}Connection: close\r\n\r\n".encode("ascii")
            )
            self.assertTrue(r_bad_u.startswith(b"HTTP/1.1 400"), f"{meth} failed: {r_bad_u[:120]!r}")

        # 4. Corrupt custom-char preview returns 400 (never 500); missing local qil returns 400 with Chinese guidance
        corrupt_prev = self.server.storage.tmp_dir / "cc_prev_corrupt_w2.png"
        corrupt_prev.write_bytes(b"definitely-not-a-png")
        r_cc_bad = requests.post(
            f"{self.base}/api/custom-characters/save",
            json={"name": "奶坏图", "trait": "测试", "baseCharId": "naiwa", "previewUrl": "data/tmp/cc_prev_corrupt_w2.png"},
            timeout=5,
        )
        self.assertEqual(r_cc_bad.status_code, 400)
        self.assertIn("损坏", r_cc_bad.json()["error"])

        prev_backend_mode = self.server.storage.get_internal_settings().get("local_backend_mode", "auto")
        try:
            self.server.storage.update_settings({"local_backend_mode": "qil"})
            with mock.patch("app.backends.LocalQwenBackend.generate_custom_sheet", side_effect=RuntimeError("未在本机检测到本地千问生图程序（qil.exe）。")):
                r_cc_prev = requests.post(
                    f"{self.base}/api/custom-characters/preview",
                    json={"name": "奶缺引擎", "trait": "测试", "baseCharId": "naiwa", "channel": "local_qwen"},
                    timeout=5,
                )
            self.assertEqual(r_cc_prev.status_code, 400)
            self.assertIn("qil.exe", r_cc_prev.json()["error"])

            self.server.storage.update_settings({"local_backend_mode": "sdcpp"})
            with (
                mock.patch.object(srv_mod, "_get_cached_environment", return_value={"effective_local_engine": "sdcpp", "sdcpp_ready": False}),
                mock.patch("app.backends.LocalSDCppBackend.generate_custom_sheet", side_effect=RuntimeError("未在本机检测到低显存兼容引擎（sd-cli.exe）。")),
            ):
                r_cc_sd = requests.post(
                    f"{self.base}/api/custom-characters/preview",
                    json={"name": "奶缺低显存", "trait": "测试", "baseCharId": "naiwa", "channel": "local_qwen"},
                    timeout=5,
                )
            self.assertEqual(r_cc_sd.status_code, 400)
            self.assertIn("sd-cli.exe", r_cc_sd.json()["error"])
        finally:
            self.server.storage.update_settings({"local_backend_mode": prev_backend_mode})

        # 5. Sealed setup_runner returns 503 instead of 500 on /api/setup/install-ffmpeg
        with mock.patch.object(self.server.setup_runner, "start_ffmpeg", side_effect=RuntimeError("软件正在关闭，已拒绝启动新的本地安装任务")):
            r_ff_sealed = requests.post(f"{self.base}/api/setup/install-ffmpeg", json={}, timeout=5)
        self.assertEqual(r_ff_sealed.status_code, 503)

        # 6. _serve_file rejects Windows NTFS directory junctions inside served roots
        if os.name == "nt":
            ext_dir = Path(self._tmp.name) / "ext_secret_dir"
            ext_dir.mkdir(exist_ok=True)
            (ext_dir / "leak.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            junc = self.server.storage.outputs_dir / "junc_escape"
            try:
                subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(ext_dir)], check=True, capture_output=True)
                r_junc = requests.get(f"{self.base}/data/outputs/junc_escape/leak.png", timeout=5)
                self.assertEqual(r_junc.status_code, 404)
            finally:
                if junc.exists():
                    subprocess.run(["cmd", "/c", "rmdir", str(junc)], check=False, capture_output=True)

        # 7. _ENV_CACHE stays bounded and evicts expired entries
        srv_mod.invalidate_environment_cache()
        with mock.patch.object(srv_mod, "inspect_environment", return_value={"ok": True}):
            for i in range(srv_mod._ENV_CACHE_MAX_ENTRIES + 10):
                srv_mod._get_cached_environment(REPO_ROOT, self.server.storage.data_dir, {"cloud_model": f"m-{i}"})
        with srv_mod._ENV_CACHE_LOCK:
            self.assertLessEqual(len(srv_mod._ENV_CACHE), srv_mod._ENV_CACHE_MAX_ENTRIES)
        srv_mod.invalidate_environment_cache()

        # 8. Local-queue concurrent shutdown rolls back queued job and empty run
        import queue as _q_mod

        s_loc_shut = requests.post(f"{self.base}/api/sessions", json={"title": "本地停机回滚", "charIds": ["naiwa"]}, timeout=5).json()
        orig_put = self.server.jobs._queue.put
        queued_items: list[Any] = []

        def _shut_during_put(item: Any) -> None:
            queued_items.append(item)
            orig_put(item)
            self.server.jobs._shutdown.set()

        try:
            with mock.patch.object(self.server.jobs._queue, "put", side_effect=_shut_during_put):
                r_loc = requests.post(
                    f"{self.base}/api/generate",
                    json={"sessionId": s_loc_shut["id"], "charIds": ["naiwa"], "channel": "local_qwen"},
                    timeout=5,
                )
            self.assertEqual(r_loc.status_code, 400)
            self.assertEqual(self.server.storage.get_session(s_loc_shut["id"])["runs"], [])
        finally:
            if queued_items:
                stale = set(queued_items)
                kept: list[Any] = []
                while True:
                    try:
                        q_it = self.server.jobs._queue.get_nowait()
                    except _q_mod.Empty:
                        break
                    self.server.jobs._queue.task_done()
                    if q_it not in stale:
                        kept.append(q_it)
                for q_it in kept:
                    orig_put(q_it)
            self.server.jobs._shutdown.clear()

        # 9. _terminate_procs_parallel falls back sequentially if ThreadPoolExecutor raises RuntimeError
        killed_procs: list[Any] = []
        p_a = mock.Mock(poll=mock.Mock(return_value=None))
        p_b = mock.Mock(poll=mock.Mock(return_value=None))
        with (
            mock.patch("app.server.concurrent.futures.ThreadPoolExecutor", side_effect=RuntimeError("finalizing")),
            mock.patch("app.server.terminate_process_tree", side_effect=lambda p, grace_sec=1.5: killed_procs.append(p)),
        ):
            srv_mod._terminate_procs_parallel([p_a, p_b], grace_sec=0.2, deadline=time.monotonic() + 1.0, prefix="test")
        self.assertEqual(killed_procs, [p_a, p_b])

        # 10. Setup probe endpoints sanitize "Bearer ***" / empty-after-sanitize keys before scope fallback
        self.server.storage.update_settings({
            "cloud_api_base": "https://probe-a.example/v1",
            "cloud_api_key": "sk-probeA-real-9876",
            "video_api_base": "https://vprobe-a.example/api/v1",
            "video_api_key": "sk-vprobeA-real-6543",
        })
        seen_cloud_keys: list[str] = []
        with mock.patch(
            "app.server.test_cloud_connection",
            side_effect=lambda base, key, *a, **kw: (seen_cloud_keys.append(key), {"ok": True})[1],
        ):
            r_tc_same = requests.post(
                f"{self.base}/api/setup/test-cloud",
                json={"cloud_api_base": "https://probe-a.example/v1", "cloud_api_key": "Bearer ***"},
                timeout=5,
            )
            self.assertEqual(r_tc_same.status_code, 200)
            self.assertEqual(seen_cloud_keys, ["sk-probeA-real-9876"])
            for bad_placeholder in ("Bearer ***", "\u200b,,,", '""'):
                r_tc_diff = requests.post(
                    f"{self.base}/api/setup/test-cloud",
                    json={"cloud_api_base": "https://probe-b.example/v1", "cloud_api_key": bad_placeholder},
                    timeout=5,
                )
                self.assertEqual(r_tc_diff.status_code, 400, bad_placeholder)
                self.assertIn("接口地址已变更", r_tc_diff.json()["error"])

        seen_lm_keys: list[str] = []
        with mock.patch(
            "app.setup_manager.list_cloud_models",
            side_effect=lambda base, key, *a, **kw: (seen_lm_keys.append(key), {"models": []})[1],
        ):
            r_lm_same = requests.post(
                f"{self.base}/api/setup/list-models",
                json={"mode": "image", "api_base": "https://probe-a.example/v1", "api_key": "Bearer ****9876"},
                timeout=5,
            )
            self.assertEqual(r_lm_same.status_code, 200)
            self.assertEqual(seen_lm_keys, ["sk-probeA-real-9876"])
            r_lm_diff = requests.post(
                f"{self.base}/api/setup/list-models",
                json={"mode": "image", "api_base": "https://probe-b.example/v1", "api_key": "\u200b,,,"},
                timeout=5,
            )
            self.assertEqual(r_lm_diff.status_code, 400)
            self.assertIn("接口地址已变更", r_lm_diff.json()["error"])

        seen_vid_keys: list[str] = []
        with mock.patch(
            "app.server.test_video_connection",
            side_effect=lambda cfg, *a, **kw: (seen_vid_keys.append(cfg["video_api_key"]), {"ok": True})[1],
        ):
            r_tv_same = requests.post(
                f"{self.base}/api/setup/test-video",
                json={"video_api_base": "https://vprobe-a.example/api/v1", "video_api_key": "Bearer ***"},
                timeout=5,
            )
            self.assertEqual(r_tv_same.status_code, 200)
            self.assertEqual(seen_vid_keys, ["sk-vprobeA-real-6543"])
            r_tv_diff = requests.post(
                f"{self.base}/api/setup/test-video",
                json={"video_api_base": "https://vprobe-b.example/api/v1", "video_api_key": "Bearer ***"},
                timeout=5,
            )
            self.assertEqual(r_tv_diff.status_code, 400)
            self.assertIn("视频接口地址已变更", r_tv_diff.json()["error"])

        # 11. 0-byte _serve_file GET/HEAD & Range edge cases (416 on empty, 206/200 on multi-range)
        empty_f = self.server.storage.outputs_dir / "zero_w2.png"
        empty_f.write_bytes(b"")
        self.assertEqual(requests.get(f"{self.base}/data/outputs/zero_w2.png", timeout=5).status_code, 200)
        self.assertEqual(requests.head(f"{self.base}/data/outputs/zero_w2.png", timeout=5).headers.get("Content-Length"), "0")
        for rng in ("bytes=0-0", "bytes=-100", "bytes=0-"):
            r_zr = requests.get(f"{self.base}/data/outputs/zero_w2.png", headers={"Range": rng}, timeout=5)
            self.assertEqual(r_zr.status_code, 416, rng)
            self.assertEqual(r_zr.headers.get("Content-Range"), "bytes */0")

    def test_wave3_keepalive_desync_abs_url_options_and_semicolon_target(self) -> None:
        import socket

        def _raw_exchange(payload: bytes) -> bytes:
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                sock.settimeout(1.5)
                sock.sendall(payload)
                chunks: list[bytes] = []
                try:
                    while True:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        chunks.append(chunk)
                except socket.timeout:
                    pass
                return b"".join(chunks)

        smuggled = (
            f"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n"
        ).encode("ascii")

        # 1. Unconsumed request body on 403/404/DELETE/GET MUST advertise Connection: close & never execute smuggled 2nd request
        desync_cases = [
            (
                "POST-403-origin",
                f"POST /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: http://evil.example\r\nContent-Length: {len(smuggled)}\r\n\r\n".encode("ascii")
                + smuggled,
                b"HTTP/1.1 403",
            ),
            (
                "PUT-404",
                f"PUT /api/nonexistent HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: http://127.0.0.1:{self.port}\r\nContent-Length: {len(smuggled)}\r\n\r\n".encode("ascii")
                + smuggled,
                b"HTTP/1.1 404",
            ),
            (
                "DELETE-with-body",
                f"DELETE /api/trash/no_such_item HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: http://127.0.0.1:{self.port}\r\nContent-Length: {len(smuggled)}\r\n\r\n".encode("ascii")
                + smuggled,
                b"HTTP/1.1 404",
            ),
            (
                "GET-with-body",
                f"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: {len(smuggled)}\r\n\r\n".encode("ascii")
                + smuggled,
                b"HTTP/1.1 200",
            ),
            (
                "PATCH-501-with-body",
                f"PATCH /api/settings HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: {len(smuggled)}\r\n\r\n".encode("ascii")
                + smuggled,
                b"HTTP/1.1 501",
            ),
        ]
        for label, req_bytes, expected_prefix in desync_cases:
            raw = _raw_exchange(req_bytes)
            self.assertEqual(raw.count(b"HTTP/1.1 "), 1, f"{label} smuggled extra response: {raw!r}")
            self.assertTrue(raw.startswith(expected_prefix), f"{label} wrong status: {raw[:120]!r}")
            head = raw.split(b"\r\n\r\n", 1)[0].decode("latin1").lower()
            self.assertIn("connection: close", head, f"{label} missing Connection: close")
            self.assertIn("x-content-type-options: nosniff", head, f"{label} missing nosniff")
            self.assertIn("application/json", head, f"{label} must return JSON")

        # 2. Normal keep-alive POST with fully consumed body stays persistent on same socket
        body_ok = b'{"title":"keepalive_ok","charIds":["naiwa"]}'
        req_keep = (
            f"POST /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            f"Origin: http://127.0.0.1:{self.port}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body_ok)}\r\n\r\n"
        ).encode("ascii") + body_ok + smuggled
        raw_keep = _raw_exchange(req_keep)
        self.assertEqual(raw_keep.count(b"HTTP/1.1 "), 2, raw_keep)
        first_head = raw_keep.split(b"\r\n\r\n", 1)[0].decode("latin1").lower()
        self.assertTrue(first_head.startswith("http/1.1 201"))
        self.assertNotIn("connection: close", first_head)

        # 3. Comma-separated Connection: keep-alive, close closes cleanly
        r_cc = _raw_exchange(
            f"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: keep-alive, close\r\n\r\n".encode("ascii")
        )
        self.assertIn("connection: close", r_cc.split(b"\r\n\r\n", 1)[0].decode("latin1").lower())

        # 4. Absolute-form targets: matching local authority works (including empty path -> /), foreign authority/scheme/port rejected 400
        r_abs_ok = _raw_exchange(
            f"GET http://127.0.0.1:{self.port}/api/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        self.assertTrue(r_abs_ok.startswith(b"HTTP/1.1 200"))
        r_abs_root = _raw_exchange(
            f"GET http://127.0.0.1:{self.port} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        self.assertTrue(r_abs_root.startswith(b"HTTP/1.1 200"), r_abs_root[:120])
        for bad_abs in (
            "http://evil.example/api/health",
            f"https://127.0.0.1:{self.port}/api/health",
            "http://127.0.0.1:1/api/health",
            f"http://user:pass@127.0.0.1:{self.port}/api/health",
        ):
            r_ba = _raw_exchange(
                f"GET {bad_abs} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            self.assertTrue(r_ba.startswith(b"HTTP/1.1 400"), f"{bad_abs}: {r_ba[:120]!r}")

        # 5. Query strings with brackets/%20/# work; semicolon path parameter cannot bypass route matching
        r_q = _raw_exchange(
            f"GET /api/sessions?filter=[1,2]&q=a%20b#frag HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        self.assertTrue(r_q.startswith(b"HTTP/1.1 200"))
        r_semi = _raw_exchange(
            f"GET /api/health;bypass HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        self.assertTrue(r_semi.startswith(b"HTTP/1.1 404"), r_semi[:120])

        # 6. OPTIONS returns 405 JSON with Allow & security headers; bad Host gets 403
        r_opt = _raw_exchange(
            f"OPTIONS /api/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        opt_head = r_opt.split(b"\r\n\r\n", 1)[0].decode("latin1").lower()
        self.assertTrue(opt_head.startswith("http/1.1 405"))
        self.assertIn("allow: get, head, post, put, delete", opt_head)
        self.assertIn("x-frame-options: deny", opt_head)
        self.assertIn("application/json", opt_head)
        r_opt_bad = _raw_exchange(
            b"OPTIONS /api/health HTTP/1.1\r\nHost: evil.example\r\nConnection: close\r\n\r\n"
        )
        self.assertTrue(r_opt_bad.startswith(b"HTTP/1.1 403"))

    def test_wave4_linger_slowloris_headers_sent_get_cl0_http09_and_active_job_trash_guard(self) -> None:
        import io
        import socket
        from email.message import Message
        from app.server import NaiwaRequestHandler

        # 1. GET with Content-Length: 0 MUST preserve HTTP/1.1 Keep-Alive (no premature Connection: close)
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.settimeout(2.0)
            req_pair = (
                f"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: 0\r\n\r\n"
                f"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
            sock.sendall(req_pair)
            chunks: list[bytes] = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
            raw_pair = b"".join(chunks)
        self.assertEqual(raw_pair.count(b"HTTP/1.1 200"), 2, raw_pair)
        first_head = raw_pair.split(b"\r\n\r\n", 1)[0].decode("latin1").lower()
        self.assertNotIn("connection: close", first_head)

        # 2. Slowloris trickle during 50ms lingering drain MUST honor wall-clock monotonic deadline (not per-recv!)
        trickle_stop = threading.Event()
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.settimeout(2.0)
            # Trigger 403 with huge unconsumed Content-Length: 65536
            hdr = (
                f"POST /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                f"Origin: http://evil.example\r\nContent-Length: 65536\r\n\r\n"
            ).encode("ascii")
            sock.sendall(hdr)

            def _trickle() -> None:
                try:
                    for _ in range(40):
                        if trickle_stop.is_set():
                            return
                        sock.sendall(b"x")
                        time.sleep(0.015)
                except OSError:
                    pass

            t_tr = threading.Thread(target=_trickle, daemon=True)
            t_tr.start()
            t0 = time.monotonic()
            resp_parts: list[bytes] = []
            while True:
                c = sock.recv(4096)
                if not c:
                    break
                resp_parts.append(c)
            elapsed = time.monotonic() - t0
            trickle_stop.set()
            t_tr.join(timeout=1.0)
            raw_tr = b"".join(resp_parts)
        self.assertTrue(raw_tr.startswith(b"HTTP/1.1 403"), raw_tr[:120])
        # Server closes write side quickly and drains for at most ~50ms wall-clock (not 65536 * 15ms!)
        self.assertLess(elapsed, 0.8, f"Slowloris lingering close exceeded wall-clock bound: {elapsed:.2f}s")

        # 3. finish() handles already-closed socket, non-socket/mock streams, and deterministic trickling sockets cleanly
        class _TrickleConn:
            def __init__(self) -> None:
                self.recv_calls = 0
                self.timeouts: list[float] = []
                self.shutdown_called = False

            def shutdown(self, how: int) -> None:
                self.shutdown_called = True

            def settimeout(self, t: float) -> None:
                self.timeouts.append(t)

            def recv(self, n: int) -> bytes:
                self.recv_calls += 1
                time.sleep(0.02)
                return b"x"

        h_trickle = NaiwaRequestHandler.__new__(NaiwaRequestHandler)
        h_trickle._body_consumed = False
        h_trickle._force_linger_close = False
        hdrs_uncons = Message()
        hdrs_uncons["Content-Length"] = "65536"
        h_trickle.headers = hdrs_uncons
        t_conn = _TrickleConn()
        h_trickle.connection = t_conn
        h_trickle.wfile = io.BytesIO()
        h_trickle.rfile = io.BytesIO()
        t_tr0 = time.monotonic()
        h_trickle.finish()
        self.assertTrue(t_conn.shutdown_called)
        self.assertLessEqual(t_conn.recv_calls, 5, f"Expected monotonic wall-clock cap, got {t_conn.recv_calls} recvs")
        self.assertLess(time.monotonic() - t_tr0, 0.5)
        self.assertTrue(h_trickle.wfile.closed)
        self.assertTrue(h_trickle.rfile.closed)

        h_mock = NaiwaRequestHandler.__new__(NaiwaRequestHandler)
        h_mock._body_consumed = False
        h_mock._force_linger_close = False
        h_mock.headers = hdrs_uncons
        h_mock.connection = object()  # Non-socket stream lacking shutdown/settimeout/recv
        h_mock.wfile = io.BytesIO()
        h_mock.rfile = io.BytesIO()
        h_mock.finish()
        self.assertTrue(h_mock.wfile.closed)
        self.assertTrue(h_mock.rfile.closed)

        # Already-closed socket + closed wfile in finish() must not raise
        closed_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        closed_sock.close()
        h_closed = NaiwaRequestHandler.__new__(NaiwaRequestHandler)
        h_closed._body_consumed = False
        h_closed._force_linger_close = True
        h_closed.headers = hdrs_uncons
        h_closed.connection = closed_sock
        h_closed.wfile = io.BytesIO()
        h_closed.wfile.close()
        h_closed.rfile = io.BytesIO()
        h_closed.finish()
        self.assertTrue(h_closed.rfile.closed)

        # 4. send_error() after headers were already sent mid-stream MUST NOT corrupt response body
        h_mid = NaiwaRequestHandler.__new__(NaiwaRequestHandler)
        h_mid.server = self.server
        h_mid.requestline = "GET / HTTP/1.1"
        h_mid.request_version = "HTTP/1.1"
        h_mid.command = "GET"
        h_mid.close_connection = False
        h_mid._body_consumed = True
        h_mid._headers_sent = False
        h_mid._force_linger_close = False
        h_mid.headers = Message()
        h_mid.wfile = io.BytesIO()
        h_mid.send_response(200)
        h_mid.end_headers()
        h_mid.wfile.write(b"BINARY-STREAM-CHUNK")
        before_bytes = h_mid.wfile.getvalue()
        h_mid.send_error(500)
        self.assertEqual(h_mid.wfile.getvalue(), before_bytes)
        self.assertTrue(h_mid.close_connection)

        # 5. Malformed syntax / HTTP/2.0 (where stdlib leaves request_version == HTTP/0.9) MUST still emit HTTP/1.1 status + security headers
        for raw_bad, expected_code in (
            (b"BADREQUEST\r\n\r\n", b"HTTP/1.1 400"),
            (f"GET /api/health HTTP/2.0\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode("ascii"), b"HTTP/1.1 505"),
            (f"GET relative/no/slash HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n".encode("ascii"), b"HTTP/1.1 400"),
            (f"GET * HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n".encode("ascii"), b"HTTP/1.1 400"),
            (f"GET /api/health\x7f HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n".encode("ascii"), b"HTTP/1.1 400"),
        ):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                sock.settimeout(1.5)
                sock.sendall(raw_bad)
                got = b""
                try:
                    while True:
                        b_chunk = sock.recv(4096)
                        if not b_chunk:
                            break
                        got += b_chunk
                except socket.timeout:
                    pass
            self.assertTrue(got.startswith(expected_code), f"{raw_bad!r} -> {got[:160]!r}")
            head_low = got.split(b"\r\n\r\n", 1)[0].decode("latin1").lower()
            self.assertIn("connection: close", head_low)
            self.assertIn("x-content-type-options: nosniff", head_low)
            self.assertIn("application/json", head_low)

        # 6. Concurrent prune_expired_trash() MUST NOT delete media referenced by an active JobManager job or _track_media_op
        ref_file = self.server.storage.uploads_dir / "active_job_ref_w4.png"
        ref_file.write_bytes(b"\x89PNG\r\n\x1a\nACTIVE")
        ref_url = "data/uploads/active_job_ref_w4.png"
        clip_file = self.server.storage.outputs_dir / "active_clip_w4.mp4"
        clip_file.write_bytes(b"\x00\x00\x00\x18ftypmp42ACTIVE")
        clip_url = "data/outputs/active_clip_w4.mp4"
        with self.server.storage._lock:
            self.server.storage._trash.extend([
                {
                    "id": "tr_exp_img_job_w4",
                    "kind": "work",
                    "deletedAt": 1.0,
                    "expiresAt": 2.0,
                    "items": [{"id": "w_tr_ref_w4", "image": ref_url}],
                    "mediaUrls": [ref_url],
                },
                {
                    "id": "tr_exp_clip_op_w4",
                    "kind": "work",
                    "deletedAt": 1.0,
                    "expiresAt": 2.0,
                    "items": [{"id": "w_tr_clip_w4", "mediaType": "video", "video": clip_url}],
                    "mediaUrls": [clip_url],
                },
            ])
        self.server.jobs._set_active_ref_urls("job_active_w4", [ref_url])
        try:
            with self.server._track_media_op("clip_gif", label="测试保护", work_ids=["w_tr_clip_w4"], ref_urls=[clip_url]):
                purged = self.server.storage.prune_expired_trash(now=time.time() + 100.0)
            self.assertEqual(purged, 2)
            # Both files MUST remain intact on disk while referenced by active image job / media op!
            self.assertTrue(ref_file.is_file())
            self.assertTrue(clip_file.is_file())
        finally:
            self.server.jobs._clear_active_ref_urls("job_active_w4")
            ref_file.unlink(missing_ok=True)
            clip_file.unlink(missing_ok=True)

        # 7. Expect: 100-continue must NOT mark final _headers_sent before handler runs (400 & 501 still returned)
        import socket as _exp_sock
        bad_body = b"{" + (b" " * 1200)
        for req_bytes, expected_final in (
            (
                (
                    f"POST /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                    f"Expect: 100-continue\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(bad_body)}\r\nConnection: close\r\n\r\n"
                ).encode("ascii") + bad_body,
                b"HTTP/1.1 400 ",
            ),
            (
                (
                    f"PATCH /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                    f"Expect: 100-continue\r\nConnection: close\r\n\r\n"
                ).encode("ascii"),
                b"HTTP/1.1 501 ",
            ),
        ):
            with _exp_sock.create_connection(("127.0.0.1", self.port), timeout=5) as s_exp:
                s_exp.sendall(req_bytes)
                raw_out = b""
                while True:
                    chunk = s_exp.recv(4096)
                    if not chunk:
                        break
                    raw_out += chunk
            self.assertTrue(raw_out.startswith(b"HTTP/1.1 100 Continue\r\n\r\n"), raw_out[:120])
            rest_resp = raw_out[len(b"HTTP/1.1 100 Continue\r\n\r\n") :]
            self.assertTrue(rest_resp.startswith(expected_final), f"Expected {expected_final!r}, got {rest_resp[:160]!r}")

    def test_r1_pkg02_server_regressions(self) -> None:
        import socket as _sock
        from app import server as srv_mod
        from app.logging_setup import redact_text

        # R1-002: invalidate_environment_cache prevents stale in-flight writeback
        srv_mod.invalidate_environment_cache()
        entered_ev = threading.Event()
        release_ev = threading.Event()

        def _slow_inspect(*args, **kwargs):
            entered_ev.set()
            release_ev.wait(timeout=3.0)
            return {"stale": True}

        res_holder: list[dict] = []
        with mock.patch.object(srv_mod, "inspect_environment", side_effect=_slow_inspect):
            t_in = threading.Thread(
                target=lambda: res_holder.append(
                    srv_mod._get_cached_environment(REPO_ROOT, self.server.storage.data_dir, {"cloud_model": "race-m"})
                )
            )
            t_in.start()
            self.assertTrue(entered_ev.wait(timeout=3.0))
            srv_mod.invalidate_environment_cache(REPO_ROOT, self.server.storage.data_dir)
            release_ev.set()
            t_in.join(timeout=3.0)
        with srv_mod._ENV_CACHE_LOCK:
            self.assertEqual(len(srv_mod._ENV_CACHE), 0)

        # R1-004: huge JSON integers never raise OverflowError
        huge = 10**400
        self.assertIsNone(srv_mod._parse_finite_timestamp(huge))
        self.assertIsNone(srv_mod._parse_persisted_duration(huge))
        self.assertEqual(srv_mod._safe_sort_ts(huge), 0.0)
        with self.assertRaises(ValueError):
            srv_mod._parse_finite_float(huge, "test_field")

        # R1-005 / R1-006 / R1-007: large-string redaction preserves header keys & never skips >256 hits / tails / middle
        filler = "x" * (260 * 1024)
        blob_auth = '{"authorization": "raw_secret_val_no_bearer_999"} ' + filler
        red_auth = srv_mod._redact_large_string(blob_auth, ["auth"], redact_text)
        self.assertNotIn("raw_secret_val_no_bearer_999", red_auth)
        self.assertIn('"authorization"', red_auth)

        many_keys = "\n".join([f"x-key: k{i}" for i in range(280)])
        tail_cookie = "Cookie: a=1; " + ("b=2; " * 200) + "TAILCOOKIE999"
        blob_spans = filler + "\n" + many_keys + "\n" + tail_cookie + "\n" + "Cookie: SECRETCOOKIE2\n" + filler
        red_spans = srv_mod._redact_large_string(blob_spans, [], redact_text)
        self.assertNotIn("TAILCOOKIE999", red_spans)
        self.assertNotIn("SECRETCOOKIE2", red_spans)

        mid_blob = ("Authorization: Bearer " + ("A" * 300_000) + "MIDTAIL888\n") + ("Authorization: Bearer " + ("B" * 300_000) + "ENDTAIL777")
        red_mid = srv_mod._redact_large_string(mid_blob, [], redact_text)
        self.assertNotIn("MIDTAIL888", red_mid)
        self.assertNotIn("ENDTAIL777", red_mid)

        # R1-009: sticker mode forces styleMode="world" so character LoRA is not disabled
        with mock.patch.object(srv_mod, "_resolve_unit_lora_spec", return_value=None) as m_lora:
            r_stk = requests.post(
                f"{self.base}/api/generate",
                json={"creationType": "sticker", "styleMode": "ref", "charIds": ["naiwa"], "channel": "cloud_ref"},
                timeout=5,
            )
            self.assertEqual(r_stk.status_code, 202)
            self._wait_job(r_stk.json()["id"])
        sess_stk = self.server.storage.get_session(r_stk.json()["sessionId"])
        self.assertEqual(sess_stk["styleMode"], "world")
        self.assertIsNotNone(m_lora)

        # R1-010: JobManager initializes & sets cancelRequested=True on cancel
        with self.server.jobs._lock:
            self.server.jobs._jobs["j_cr_test"] = {
                "id": "j_cr_test", "status": "running", "sessionId": None, "runId": None, "rerollWorkId": None, "items": [], "cancelRequested": False
            }
            self.server.jobs._cancels["j_cr_test"] = threading.Event()
        try:
            self.assertTrue(self.server.jobs.cancel_job("j_cr_test"))
            self.assertTrue(self.server.jobs.get_job("j_cr_test")["cancelRequested"])
        finally:
            with self.server.jobs._lock:
                self.server.jobs._jobs.pop("j_cr_test", None)
                self.server.jobs._cancels.pop("j_cr_test", None)

        # R1-020 & R1-022: overlong Content-Length (>4300 digits) & deeply nested JSON return 400
        with _sock.create_connection(("127.0.0.1", self.port), timeout=5) as s_cl:
            s_cl.sendall(
                f"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: {'9' * 5000}\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            raw_cl_resp = s_cl.recv(4096)
        self.assertTrue(raw_cl_resp.startswith(b"HTTP/1.1 200 "), raw_cl_resp[:120])

        deep_json = ("[" * 5000) + ("]" * 5000)
        r_deep = requests.post(
            f"{self.base}/api/sessions",
            data=deep_json.encode("utf-8"),
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        self.assertEqual(r_deep.status_code, 400)

        # R1-045: get_active_tasks_summary reads status instead of dead state
        with mock.patch.object(self.server.setup_runner, "get_status", return_value={"running": False, "status": "running"}):
            self.assertTrue(self.server.get_active_tasks_summary()["setupRunning"])

        # R1-048: Host without port is rejected; /data/ does not double-unquote %20
        with _sock.create_connection(("127.0.0.1", self.port), timeout=5) as s_h:
            s_h.sendall(b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            raw_h_resp = s_h.recv(4096)
        self.assertTrue(raw_h_resp.startswith(b"HTTP/1.1 403 "), raw_h_resp[:120])

        pct_file = self.server.storage.outputs_dir / "lit%20name.png"
        pct_file.write_bytes(b"\x89PNG\r\n\x1a\n")
        try:
            r_pct = requests.get(f"{self.base}/data/outputs/lit%2520name.png", timeout=5)
            self.assertEqual(r_pct.status_code, 200)
        finally:
            pct_file.unlink(missing_ok=True)

        # R1-032 & R1-034 & R1-259 & R1-031
        self.assertEqual(srv_mod._resolve_endpoint_preview_suffix("image", protocol="pollinations", base_url="http://[invalid"), "/prompt")
        enr = srv_mod._enrich_import_for_video_and_exact("https://maas.qianwenaiapi.com/api/v1", {"api_base": "https://maas.qianwenaiapi.com/api/v1", "model": "wan2.6-i2v"})
        self.assertEqual(enr["video_provider"], "dashscope_wan")
        self.assertNotEqual(srv_mod._env_settings_sig({"local_sdcpp_backend": "cuda"}), srv_mod._env_settings_sig({"local_sdcpp_backend": "vulkan"}))
        log_tmp = Path(self._tmp.name) / "tail.log"
        log_tmp.write_text("hello tail", encoding="utf-8")
        self.assertEqual(srv_mod._read_file_tail_utf8(log_tmp, max_bytes=1024), "hello tail")

        # R1-027: poll() exception treated as alive
        broken_p = mock.Mock(poll=mock.Mock(side_effect=OSError("poll fail")))
        p_ok = mock.Mock(poll=mock.Mock(return_value=0))
        with mock.patch("app.server.terminate_process_tree") as m_term:
            srv_mod._terminate_procs_parallel([broken_p, p_ok], grace_sec=0.1, deadline=time.monotonic() + 0.5, prefix="t")
        self.assertTrue(m_term.called)

        # R1-024: multipart framing & streaming import rejects missing boundary / invalid header cleanly
        with _sock.create_connection(("127.0.0.1", self.port), timeout=5) as s_mp:
            s_mp.sendall(
                f"POST /api/setup/import-lora HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                f"Origin: {self.base}\r\nContent-Type: multipart/form-data; boundary=abc\r\n"
                f"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n0\r\n\r\n".encode("ascii")
            )
            raw_mp = s_mp.recv(4096)
        self.assertTrue(raw_mp.startswith(b"HTTP/1.1 400 "), raw_mp[:120])

        # R1-052: _post_setup_install_local clears empty string overrides
        fake_old_qil = Path(self._tmp.name) / "qil.exe"
        fake_old_qil.write_bytes(b"MZ")
        self.server.storage.update_settings({"local_qil_path": str(fake_old_qil)})
        seen_cfg: list[dict] = []
        with mock.patch.object(srv_mod, "inspect_environment", side_effect=lambda r, s, **kw: (seen_cfg.append(dict(s)), {"preferred_install_engine": "qil"})[1]):
            r_inst = requests.post(
                f"{self.base}/api/setup/install-local",
                json={"local_qil_path": "", "local_sdcpp_path": "", "local_sdcpp_models_dir": ""},
                timeout=5,
            )
        self.assertEqual(r_inst.status_code, 400)
        self.assertEqual(seen_cfg[0]["local_qil_path"], "")

        # R1-003 & R1-011: missing queued LoRA falls back with warning; cancel re-check after gpu_lock skips generate_image
        from app.backends import GenerationResult
        from app.prompt_compiler import CompileRequest, compile_generation_tasks

        c_req = CompileRequest(char_ids=["naiwa"], gen_mode="single", creation_type="sticker", scene_text="hi", style_mode="world", style_id="azure_horizon", ratio="1:1")
        c_task = compile_generation_tasks(c_req, self.server.presets, [])[0]
        fake_gen = mock.Mock(
            return_value=GenerationResult(output_path=Path("x.png"), seed=1, elapsed_sec=0.1, width=512, height=512, channel_used="local_qwen", reference_strategy="blank_canvas_first")
        )
        fake_loc = mock.Mock(generate_image=fake_gen)
        s_lora = self.server.storage.create_session({"title": "lora_fb", "charIds": ["naiwa"]})
        _, r_lora, _, _ = self.server.storage.begin_run_in_session(s_lora["id"], {"kind": "single", "charIds": ["naiwa"]})
        j_lora_id = "j_r1003_fb"
        with self.server.jobs._lock:
            self.server.jobs._jobs[j_lora_id] = {
                "id": j_lora_id, "status": "queued", "channel": "local_qwen", "quality": "turbo", "ratio": "1:1",
                "sessionId": s_lora["id"], "runId": r_lora, "rerollWorkId": None, "totalCount": 1, "completedCount": 0,
                "currentIndex": 0, "stepCurrent": 0, "stepTotal": 100, "stageText": "", "items": [], "warnings": [],
                "error": None, "errorCategory": None, "traceIds": {}, "cancelRequested": False, "createdAt": time.time(), "finishedAt": None,
                "_units": [{"task": c_task, "label": "t1", "variation_idx": 0, "lora_spec": {"path": str(Path(self._tmp.name) / "gone.safetensors"), "weight": 0.8}}],
                "_charIds": ["naiwa"], "_replaceRunId": None, "_postCaption": None,
            }
            self.server.jobs._cancels[j_lora_id] = threading.Event()
        try:
            with mock.patch.object(self.server.jobs, "_make_backend", return_value=fake_loc):
                self.server.jobs._execute_job(j_lora_id)
            j_fb = self.server.jobs.get_job(j_lora_id)
            self.assertEqual(j_fb["status"], "completed")
            self.assertTrue(any("补丁文件已不存在" in w for w in j_fb["warnings"]))
            self.assertNotIn("lora_spec", fake_gen.call_args.kwargs)
        finally:
            with self.server.jobs._lock:
                self.server.jobs._jobs.pop(j_lora_id, None)
                self.server.jobs._cancels.pop(j_lora_id, None)

        fake_gen.reset_mock()
        j_can_id = "j_r1011_can"
        ev_r1011 = threading.Event()
        with self.server.jobs._lock:
            self.server.jobs._jobs[j_can_id] = {
                "id": j_can_id, "status": "queued", "channel": "local_qwen", "quality": "turbo", "ratio": "1:1",
                "sessionId": s_lora["id"], "runId": r_lora, "rerollWorkId": None, "totalCount": 1, "completedCount": 0,
                "currentIndex": 0, "stepCurrent": 0, "stepTotal": 100, "stageText": "", "items": [], "warnings": [],
                "error": None, "errorCategory": None, "traceIds": {}, "cancelRequested": False, "createdAt": time.time(), "finishedAt": None,
                "_units": [{"task": c_task, "label": "t1", "variation_idx": 0, "lora_spec": None}],
                "_charIds": ["naiwa"], "_replaceRunId": None, "_postCaption": None,
            }
            self.server.jobs._cancels[j_can_id] = ev_r1011

        def _acq_and_cancel(ev: threading.Event) -> bool:
            self.server.gpu_lock.acquire()
            ev.set()
            return True

        try:
            with (
                mock.patch.object(self.server.jobs, "_make_backend", return_value=fake_loc),
                mock.patch.object(self.server.jobs, "_acquire_gpu_cancellable", side_effect=_acq_and_cancel),
            ):
                self.server.jobs._execute_job(j_can_id)
            self.assertEqual(self.server.jobs.get_job(j_can_id)["status"], "cancelled")
            self.assertFalse(fake_gen.called)
        finally:
            with self.server.jobs._lock:
                self.server.jobs._jobs.pop(j_can_id, None)
                self.server.jobs._cancels.pop(j_can_id, None)

        # R3-009: host-switch clears echoed cloud/video custom headers case-insensitively (RFC 9110)
        self.server.storage.update_settings({
            "cloud_api_base": "https://host-a.example.com/v1",
            "cloud_custom_headers": {"X-Org-Id": "secret-org-a"},
            "video_api_base": "https://vhost-a.example.com/v1",
            "video_custom_headers": {"X-Org-Id": "secret-vorg-a"},
        })
        sw_ci = self.server.storage.update_settings({
            "cloud_api_base": "https://host-b.example.com/v1",
            "cloud_custom_headers": {"x-org-id": "secret-org-a"},
            "video_api_base": "https://vhost-b.example.com/v1",
            "video_custom_headers": {"X-ORG-ID": "secret-vorg-a"},
        })
        self.assertEqual(sw_ci["cloud_custom_headers"], {})
        self.assertEqual(sw_ci["video_custom_headers"], {})

        # Fresh header values on the new host are preserved even when header name matches case-insensitively
        self.server.storage.update_settings({
            "cloud_api_base": "https://host-c.example.com/v1",
            "cloud_custom_headers": {"X-Org-Id": "org-c"},
            "video_api_base": "https://vhost-c.example.com/v1",
            "video_custom_headers": {"X-Org-Id": "vorg-c"},
        })
        sw_new = self.server.storage.update_settings({
            "cloud_api_base": "https://host-d.example.com/v1",
            "cloud_custom_headers": {"x-org-id": "org-d"},
            "video_api_base": "https://vhost-d.example.com/v1",
            "video_custom_headers": {"x-org-id": "vorg-d"},
        })
        self.assertEqual(sw_new["cloud_custom_headers"], {"x-org-id": "org-d"})
        self.assertEqual(sw_new["video_custom_headers"], {"x-org-id": "vorg-d"})

        # R4-002: _sanitize_settings_dict clears backup URL, exact flag, backup key, and custom headers when primary base is invalid
        from app.storage import StudioStorage

        with tempfile.TemporaryDirectory() as tmp_r4002:
            st_r4002 = StudioStorage(REPO_ROOT, self.server.presets, data_dir=Path(tmp_r4002))
            st_r4002._settings_file.write_text(
                json.dumps({
                    "allow_private_cloud_relay": False,
                    "cloud_api_base": "http://192.168.1.5/v1",
                    "cloud_api_key": "sk-LAN-CLOUD",
                    "cloud_exact_url": True,
                    "cloud_backup_base": "https://lan-backup.example.com/v1",
                    "cloud_backup_exact_url": True,
                    "cloud_custom_headers": {"X-Tenant-Id": "private-tenant-a"},
                    "video_api_base": "http://192.168.1.6/api/v1",
                    "video_api_key": "sk-LAN-VIDEO",
                    "video_exact_url": True,
                    "video_backup_base": "https://vlan-backup.example.com/v1",
                    "video_backup_exact_url": True,
                    "video_backup_api_key": "sk-VLAN-BK-12345",
                    "video_custom_headers": {"X-Video-Tenant": "private-vtenant-a"},
                }),
                encoding="utf-8",
            )
            reloaded_r4002 = StudioStorage(REPO_ROOT, self.server.presets, data_dir=Path(tmp_r4002))
            eff_r4002 = reloaded_r4002.get_internal_settings()
            self.assertEqual(eff_r4002["cloud_api_base"], "https://api.openai.com/v1")
            self.assertEqual(eff_r4002["cloud_api_key"], "")
            self.assertFalse(eff_r4002["cloud_exact_url"])
            self.assertEqual(eff_r4002["cloud_backup_base"], "")
            self.assertFalse(eff_r4002["cloud_backup_exact_url"])
            self.assertEqual(eff_r4002["cloud_custom_headers"], {})
            self.assertEqual(eff_r4002["video_api_base"], "https://dashscope.aliyuncs.com/api/v1")
            self.assertEqual(eff_r4002["video_api_key"], "")
            self.assertFalse(eff_r4002["video_exact_url"])
            self.assertEqual(eff_r4002["video_backup_base"], "")
            self.assertFalse(eff_r4002["video_backup_exact_url"])
            self.assertEqual(eff_r4002["video_backup_api_key"], "")
            self.assertEqual(eff_r4002["video_custom_headers"], {})

        # R4-003: host-switch stale backup URL guard clears case/default-port/trailing-dot/trailing-slash echoes
        for echo_cbk, echo_vbk in (
            ("https://HOST-A.EXAMPLE.COM/backup", "https://vhost-a.example.com:443/backup"),
            ("https://host-a.example.com./backup/", "https://vhost-a.example.com./backup/"),
            ("HTTPS://HOST-A.EXAMPLE.COM:443/backup/", "HTTPS://VHOST-A.EXAMPLE.COM:443/backup"),
        ):
            self.server.storage.update_settings({
                "cloud_api_base": "https://host-a.example.com/v1",
                "cloud_backup_base": "https://host-a.example.com/backup",
                "cloud_backup_exact_url": True,
                "video_api_base": "https://vhost-a.example.com/v1",
                "video_backup_base": "https://vhost-a.example.com/backup",
                "video_backup_exact_url": True,
                "video_backup_api_key": "sk-vbk-r4003",
            })
            sw_bk = self.server.storage.update_settings({
                "cloud_api_base": "https://host-b.example.com/v1",
                "cloud_backup_base": echo_cbk,
                "cloud_backup_exact_url": True,
                "video_api_base": "https://vhost-b.example.com/v1",
                "video_backup_base": echo_vbk,
                "video_backup_exact_url": True,
            })
            self.assertEqual(sw_bk["cloud_backup_base"], "", f"stale cloud backup survived for {echo_cbk}")
            self.assertFalse(sw_bk["cloud_backup_exact_url"])
            self.assertEqual(sw_bk["video_backup_base"], "", f"stale video backup survived for {echo_vbk}")
            self.assertFalse(sw_bk["video_backup_exact_url"])
            self.assertFalse(sw_bk["video_backup_api_key_set"])
            self.assertEqual(self.server.storage.get_internal_settings()["video_backup_api_key"], "")

        # R4-003: masked query-secret canonical echo also clears on host switch, while genuinely new backup path stays
        self.server.storage.update_settings({
            "cloud_api_base": "https://host-q1.example.com/v1",
            "cloud_backup_base": "https://host-q1.example.com/backup?key=secret9999",
            "video_api_base": "https://vhost-q1.example.com/v1",
            "video_backup_base": "https://vhost-q1.example.com/backup?key=vsecret9999",
            "video_backup_api_key": "sk-vbk-q1",
        })
        sw_bk_q = self.server.storage.update_settings({
            "cloud_api_base": "https://host-q2.example.com/v1",
            "cloud_backup_base": "HTTPS://HOST-Q1.EXAMPLE.COM:443/backup/?key=****9999",
            "video_api_base": "https://vhost-q2.example.com/v1",
            "video_backup_base": "https://vhost-q1.example.com./backup/?key=****9999",
        })
        self.assertEqual(sw_bk_q["cloud_backup_base"], "")
        self.assertEqual(sw_bk_q["video_backup_base"], "")
        self.assertFalse(sw_bk_q["video_backup_api_key_set"])

        self.server.storage.update_settings({
            "cloud_api_base": "https://host-q3.example.com/v1",
            "cloud_backup_base": "https://host-q3.example.com/backup",
        })
        sw_bk_new = self.server.storage.update_settings({
            "cloud_api_base": "https://host-q4.example.com/v1",
            "cloud_backup_base": "https://host-q4.example.com/backup-new",
        })
        self.assertEqual(sw_bk_new["cloud_backup_base"], "https://host-q4.example.com/backup-new")

        # R4-031: host-switch clears echoed case-colliding custom headers while preserving genuinely modified ones
        self.server.storage.update_settings({
            "cloud_api_base": "https://coll-a.example.com/v1",
            "cloud_custom_headers": {"X-Org-Id": "secret-a", "x-org-id": "secret-b"},
            "video_api_base": "https://vcoll-a.example.com/v1",
            "video_custom_headers": {"X-Org-Id": "vsecret-a", "x-org-id": "vsecret-b"},
        })
        sw_coll_exact = self.server.storage.update_settings({
            "cloud_api_base": "https://coll-b.example.com/v1",
            "cloud_custom_headers": {"X-Org-Id": "secret-a", "x-org-id": "secret-b"},
            "video_api_base": "https://vcoll-b.example.com/v1",
            "video_custom_headers": {"X-Org-Id": "vsecret-a", "x-org-id": "vsecret-b"},
        })
        self.assertEqual(sw_coll_exact["cloud_custom_headers"], {})
        self.assertEqual(sw_coll_exact["video_custom_headers"], {})

        self.server.storage.update_settings({
            "cloud_api_base": "https://coll-c.example.com/v1",
            "cloud_custom_headers": {"X-Org-Id": "secret-a", "x-org-id": "secret-b"},
            "video_api_base": "https://vcoll-c.example.com/v1",
            "video_custom_headers": {"X-Org-Id": "vsecret-a", "x-org-id": "vsecret-b"},
        })
        sw_coll_recased = self.server.storage.update_settings({
            "cloud_api_base": "https://coll-d.example.com/v1",
            "cloud_custom_headers": {"X-ORG-ID": "secret-a", "x-org-id": "secret-b"},
            "video_api_base": "https://vcoll-d.example.com/v1",
            "video_custom_headers": {"X-ORG-ID": "vsecret-a", "x-org-id": "vsecret-b"},
        })
        self.assertEqual(sw_coll_recased["cloud_custom_headers"], {})
        self.assertEqual(sw_coll_recased["video_custom_headers"], {})

        self.server.storage.update_settings({
            "cloud_api_base": "https://coll-e.example.com/v1",
            "cloud_custom_headers": {"X-Org-Id": "secret-a", "x-org-id": "secret-b"},
            "video_api_base": "https://vcoll-e.example.com/v1",
            "video_custom_headers": {"X-Org-Id": "vsecret-a", "x-org-id": "vsecret-b"},
        })
        sw_coll_mod = self.server.storage.update_settings({
            "cloud_api_base": "https://coll-f.example.com/v1",
            "cloud_custom_headers": {"X-Org-Id": "secret-a", "x-org-id": "secret-NEW"},
            "video_api_base": "https://vcoll-f.example.com/v1",
            "video_custom_headers": {"X-Org-Id": "vsecret-a", "x-org-id": "vsecret-NEW"},
        })
        self.assertEqual(sw_coll_mod["cloud_custom_headers"], {"X-Org-Id": "secret-a", "x-org-id": "secret-NEW"})
        self.assertEqual(sw_coll_mod["video_custom_headers"], {"X-Org-Id": "vsecret-a", "x-org-id": "vsecret-NEW"})

        # R5-003: host-switch clearing stale/omitted video_backup_base must NOT persist an orphaned fresh video_backup_api_key
        self.server.storage.update_settings({
            "video_api_base": "https://r5003-a.example.com/v1",
            "video_backup_base": "https://r5003-a.example.com/bak",
            "video_backup_exact_url": True,
            "video_backup_api_key": "sk-old-bk-1111",
        })
        sw_r5003_echo = self.server.storage.update_settings({
            "video_api_base": "https://r5003-b.example.com/v1",
            "video_backup_base": "https://r5003-a.example.com/bak",
            "video_backup_api_key": "sk-new-bk-2222",
        })
        self.assertEqual(sw_r5003_echo["video_backup_base"], "")
        self.assertFalse(sw_r5003_echo["video_backup_exact_url"])
        self.assertFalse(sw_r5003_echo["video_backup_api_key_set"])
        self.assertEqual(self.server.storage.get_internal_settings()["video_backup_api_key"], "")

        self.server.storage.update_settings({
            "video_api_base": "https://r5003-c.example.com/v1",
            "video_backup_base": "https://r5003-c.example.com/bak",
            "video_backup_api_key": "sk-old-bk-3333",
        })
        sw_r5003_omit = self.server.storage.update_settings({
            "video_api_base": "https://r5003-d.example.com/v1",
            "video_backup_api_key": "sk-new-bk-4444",
        })
        self.assertEqual(sw_r5003_omit["video_backup_base"], "")
        self.assertFalse(sw_r5003_omit["video_backup_api_key_set"])
        self.assertEqual(self.server.storage.get_internal_settings()["video_backup_api_key"], "")

        # Positive controls: genuinely new video_backup_base on host switch OR non-host-switch key update still persist
        sw_r5003_new = self.server.storage.update_settings({
            "video_api_base": "https://r5003-e.example.com/v1",
            "video_backup_base": "https://r5003-e.example.com/bak-new",
            "video_backup_api_key": "sk-real-new-5555",
        })
        self.assertEqual(sw_r5003_new["video_backup_base"], "https://r5003-e.example.com/bak-new")
        self.assertTrue(sw_r5003_new["video_backup_api_key_set"])
        self.assertEqual(self.server.storage.get_internal_settings()["video_backup_api_key"], "sk-real-new-5555")

        sw_r5003_same = self.server.storage.update_settings({
            "video_backup_api_key": "sk-updated-same-6666",
        })
        self.assertTrue(sw_r5003_same["video_backup_api_key_set"])
        self.assertEqual(self.server.storage.get_internal_settings()["video_backup_api_key"], "sk-updated-same-6666")

        # R5-026: stale backup URL guard catches reordered query params, query-key casing, and non-canonical IPv6
        from app.storage import _same_canonical_url as _storage_same_canonical_url

        # _same_canonical_url itself remains strict/verbatim on query order (R4-032 invariant)
        self.assertFalse(
            _storage_same_canonical_url(
                "https://r5026-a.example.com/backup?api-version=1&key=secret9999",
                "https://r5026-a.example.com/backup?key=secret9999&api-version=1",
            )
        )
        for cbk_init, cbk_echo, vbk_init, vbk_echo in (
            (
                "https://r5026-a.example.com/backup?api-version=1&key=secret9999",
                "https://r5026-a.example.com/backup?key=****9999&api-version=1",
                "https://vr5026-a.example.com/backup?api-version=1&key=vsecret9999",
                "https://vr5026-a.example.com/backup?key=****9999&api-version=1",
            ),
            (
                "https://r5026-c.example.com/backup?key=secret9999",
                "https://r5026-c.example.com/backup?KEY=****9999",
                "https://vr5026-c.example.com/backup?key=vsecret9999",
                "https://vr5026-c.example.com/backup?KEY=****9999",
            ),
        ):
            self.server.storage.update_settings({
                "cloud_api_base": "https://r5026-src.example.com/v1",
                "cloud_backup_base": cbk_init,
                "video_api_base": "https://vr5026-src.example.com/v1",
                "video_backup_base": vbk_init,
                "video_backup_api_key": "sk-vbk-r5026",
            })
            sw_r5026 = self.server.storage.update_settings({
                "cloud_api_base": "https://r5026-dst.example.com/v1",
                "cloud_backup_base": cbk_echo,
                "video_api_base": "https://vr5026-dst.example.com/v1",
                "video_backup_base": vbk_echo,
            })
            self.assertEqual(sw_r5026["cloud_backup_base"], "", f"R5-026 cloud bypass: {cbk_echo}")
            self.assertEqual(sw_r5026["video_backup_base"], "", f"R5-026 video bypass: {vbk_echo}")
            self.assertFalse(sw_r5026["video_backup_api_key_set"])
            self.assertEqual(self.server.storage.get_internal_settings()["video_backup_api_key"], "")

        # IPv6 expanded vs compressed form echoed on host switch
        self.server.storage.update_settings({
            "allow_private_cloud_relay": True,
            "cloud_api_base": "https://r5026-ip-a.example.com/v1",
            "cloud_backup_base": "https://[0:0:0:0:0:0:0:1]:8080/bk",
            "video_api_base": "https://vr5026-ip-a.example.com/v1",
            "video_backup_base": "https://[0:0:0:0:0:0:0:1]:8080/vbk",
            "video_backup_api_key": "sk-vbk-ipv6",
        })
        sw_r5026_v6 = self.server.storage.update_settings({
            "cloud_api_base": "https://r5026-ip-b.example.com/v1",
            "cloud_backup_base": "https://[::1]:8080/bk",
            "video_api_base": "https://vr5026-ip-b.example.com/v1",
            "video_backup_base": "https://[::1]:8080/vbk",
        })
        self.assertEqual(sw_r5026_v6["cloud_backup_base"], "")
        self.assertEqual(sw_r5026_v6["video_backup_base"], "")
        self.assertFalse(sw_r5026_v6["video_backup_api_key_set"])
        self.server.storage.update_settings({"allow_private_cloud_relay": False})


if __name__ == "__main__":
    unittest.main()

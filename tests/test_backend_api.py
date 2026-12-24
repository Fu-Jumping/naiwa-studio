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


if __name__ == "__main__":
    unittest.main()

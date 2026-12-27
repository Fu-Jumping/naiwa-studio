from __future__ import annotations

import io
import json
import logging
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

import requests

from app.logging_setup import LOGGER_NAME, redact_text, register_secret, scrub_home_dir, setup_logging, shutdown_logging
from app.server import create_server

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestLoggingAndDiagnostics(unittest.TestCase):
    def tearDown(self) -> None:
        shutdown_logging()

    def test_setup_logging_idempotent_and_switches_dir_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            p1 = setup_logging(Path(d1))
            logger = logging.getLogger(LOGGER_NAME)
            count1 = len(logger.handlers)
            self.assertEqual(count1, 1)

            # Calling again with the same path must not add duplicate handlers
            p1_again = setup_logging(Path(d1))
            self.assertEqual(p1, p1_again)
            self.assertEqual(len(logger.handlers), 1)
            logging.getLogger("naiwa.test").info("hello first dir")

            # Switching to a second directory must close and detach the first file handle
            p2 = setup_logging(Path(d2))
            self.assertNotEqual(p1, p2)
            self.assertEqual(len(logger.handlers), 1)
            logging.getLogger("naiwa.test").info("hello second dir")

            self.assertIn("hello first dir", p1.read_text(encoding="utf-8"))
            self.assertIn("hello second dir", p2.read_text(encoding="utf-8"))
            # Shutdown before TemporaryDirectory exit so Windows releases log handles
            shutdown_logging()
            self.assertEqual(len(logger.handlers), 0)

    def test_secret_redaction_and_home_dir_scrub(self) -> None:
        fake_secret = "my-ultra-secret-token-987654"
        register_secret(fake_secret)
        sample = f"key={fake_secret} openai=sk-abcdefghijklmnop1234 auth=Bearer superSecretBearerValue"
        redacted = redact_text(sample)
        self.assertNotIn(fake_secret, redacted)
        self.assertNotIn("sk-abcdefghijklmnop1234", redacted)
        self.assertNotIn("superSecretBearerValue", redacted)
        self.assertIn("Bearer ***", redacted)

        home = str(Path.home())
        self.assertNotIn(home, scrub_home_dir(f"path={home}/project"))

    def test_diagnostics_export_zip_and_origin_guard(self) -> None:
        fake_key = "sk-DiagTestSecretKey1234567890"
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "studio_data"
            server = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=data_dir)
            port = server.server_address[1]
            base = f"http://127.0.0.1:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # Save a fake secret and write a desktop_error.log entry referencing it
                r_set = requests.put(
                    f"{base}/api/settings",
                    json={"cloud_api_key": fake_key, "cloud_api_base": "https://api.openai.com/v1"},
                    headers={"Origin": base},
                    timeout=5,
                )
                self.assertEqual(r_set.status_code, 200)
                logging.getLogger("naiwa.test").error("leaked? %s auth=Bearer xyz123456", fake_key)
                (data_dir / "desktop_error.log").write_text(f"err={fake_key} home={Path.home()}\n", encoding="utf-8")

                # Cross-origin must return 403
                r_bad_origin = requests.post(
                    f"{base}/api/diagnostics/export",
                    json={},
                    headers={"Origin": "https://evil.example"},
                    timeout=5,
                )
                self.assertEqual(r_bad_origin.status_code, 403)

                # Same-origin export returns valid redacted ZIP
                r_ok = requests.post(
                    f"{base}/api/diagnostics/export",
                    json={},
                    headers={"Origin": base},
                    timeout=15,
                )
                self.assertEqual(r_ok.status_code, 200)
                self.assertEqual(r_ok.headers.get("Content-Type"), "application/zip")
                self.assertIn("naiwa-diagnostics-", r_ok.headers.get("Content-Disposition", ""))

                with zipfile.ZipFile(io.BytesIO(r_ok.content), "r") as zf:
                    names = set(zf.namelist())
                    self.assertIn("environment.json", names)
                    self.assertIn("settings.json", names)
                    self.assertIn("system.json", names)
                    self.assertIn("desktop_error.log", names)
                    self.assertTrue(any(n.startswith("logs/naiwa.log") for n in names))
                    for n in names:
                        text = zf.read(n).decode("utf-8", errors="replace")
                        self.assertNotIn(fake_key, text, f"Secret leaked inside {n}")
                        self.assertNotIn("xyz123456", text, f"Bearer token leaked inside {n}")
                    sys_info = json.loads(zf.read("system.json").decode("utf-8"))
                    self.assertIn("appVersion", sys_info)
                    self.assertIn("platform", sys_info)
                    self.assertIn("python", sys_info)
                    settings_info = json.loads(zf.read("settings.json").decode("utf-8"))
                    self.assertNotIn("cloud_api_key", settings_info)
                    self.assertTrue(settings_info.get("cloud_api_key_set"))
            finally:
                server.shutdown_workers(timeout=2.0)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()

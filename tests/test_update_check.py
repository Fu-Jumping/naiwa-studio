from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import requests

from app import APP_VERSION
from app.server import create_server
from app.update_check import (
    clear_update_cache,
    check_latest_release,
    is_newer_version,
    parse_version_tuple,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestUpdateCheck(unittest.TestCase):
    def setUp(self) -> None:
        clear_update_cache()
        self._prev_disable = os.environ.pop("NAIWA_DISABLE_UPDATE_CHECK", None)

    def tearDown(self) -> None:
        clear_update_cache()
        if self._prev_disable is None:
            os.environ.pop("NAIWA_DISABLE_UPDATE_CHECK", None)
        else:
            os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = self._prev_disable

    def test_version_parsing_and_comparison(self) -> None:
        self.assertEqual(parse_version_tuple("v0.1.2-beta.1"), (0, 1, 2))
        self.assertEqual(parse_version_tuple("1.0"), (1, 0))
        self.assertTrue(is_newer_version("0.1.2", "0.1.1"))
        self.assertTrue(is_newer_version("v0.2.0", "0.1.9"))
        self.assertFalse(is_newer_version("0.1.1", "0.1.1"))
        self.assertFalse(is_newer_version("0.1.0", "0.1.1"))
        self.assertFalse(is_newer_version("0.1.1-rc1", "0.1.1"))

    def test_disable_env_skips_network(self) -> None:
        os.environ["NAIWA_DISABLE_UPDATE_CHECK"] = "1"
        with mock.patch("app.update_check.requests.get") as m_get:
            res = check_latest_release("0.1.1")
        m_get.assert_not_called()
        self.assertFalse(res["enabled"])
        self.assertFalse(res["hasUpdate"])

    def test_mock_responses_new_same_invalid_url_and_error(self) -> None:
        def _fake_resp(payload: dict) -> mock.Mock:
            r = mock.Mock()
            r.raise_for_status = mock.Mock()
            r.json.return_value = payload
            return r

        with mock.patch(
            "app.update_check.requests.get",
            return_value=_fake_resp(
                {
                    "tag_name": "v0.2.0",
                    "name": "Naiwa Studio v0.2.0",
                    "html_url": "https://github.com/Fu-Jumping/naiwa-studio/releases/tag/v0.2.0",
                    "published_at": "2026-12-30T00:00:00Z",
                }
            ),
        ) as m_get:
            r1 = check_latest_release("0.1.1")
            r2 = check_latest_release("0.1.1")
            self.assertEqual(m_get.call_count, 1)  # cached
        self.assertTrue(r1["hasUpdate"])
        self.assertEqual(r1["latest"], "0.2.0")
        self.assertEqual(r2["latest"], "0.2.0")

        clear_update_cache()
        with mock.patch(
            "app.update_check.requests.get",
            return_value=_fake_resp(
                {
                    "tag_name": "v0.1.1",
                    "html_url": "https://github.com/Fu-Jumping/naiwa-studio/releases/tag/v0.1.1",
                }
            ),
        ):
            r_same = check_latest_release("0.1.1")
        self.assertFalse(r_same["hasUpdate"])

        clear_update_cache()
        with mock.patch(
            "app.update_check.requests.get",
            return_value=_fake_resp(
                {
                    "tag_name": "v9.9.9",
                    "html_url": "https://evil.example/fake-release",
                }
            ),
        ):
            r_bad = check_latest_release("0.1.1")
        self.assertFalse(r_bad["hasUpdate"])
        self.assertEqual(r_bad["url"], "")

        clear_update_cache()
        with mock.patch("app.update_check.requests.get", side_effect=requests.ConnectionError("offline")):
            r_err = check_latest_release("0.1.1")
        self.assertFalse(r_err["hasUpdate"])
        self.assertIn("offline", r_err.get("error", ""))

    def test_server_endpoint_respects_disabled_setting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=Path(tmp) / "data")
            port = server.server_address[1]
            base = f"http://127.0.0.1:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                r_set = requests.put(
                    f"{base}/api/settings",
                    json={"update_check_enabled": False},
                    headers={"Origin": base},
                    timeout=5,
                )
                self.assertEqual(r_set.status_code, 200)
                with mock.patch("app.server.check_latest_release") as m_chk:
                    r_chk = requests.get(f"{base}/api/update-check", timeout=5)
                m_chk.assert_not_called()
                self.assertEqual(r_chk.status_code, 200)
                payload = r_chk.json()
                self.assertFalse(payload["enabled"])
                self.assertEqual(payload["current"], APP_VERSION)
                self.assertFalse(payload["hasUpdate"])
            finally:
                server.shutdown_workers(timeout=2.0)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()

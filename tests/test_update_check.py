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
            r.status_code = 200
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

    def test_redirect_traversal_draft_and_proxy_cred_scrub(self) -> None:
        # 1. Redirect response rejected and allow_redirects=False enforced
        r_redir = mock.Mock()
        r_redir.status_code = 302
        r_redir.raise_for_status = mock.Mock()
        with mock.patch("app.update_check.requests.get", return_value=r_redir) as m_get:
            res_redir = check_latest_release("0.1.1")
        self.assertIs(m_get.call_args.kwargs.get("allow_redirects"), False)
        self.assertFalse(res_redir["hasUpdate"])
        self.assertIn("redirect", res_redir.get("error", "").lower())
        r_redir.close.assert_called_once()

        # 2. Path traversal in html_url rejected
        clear_update_cache()
        r_trav = mock.Mock()
        r_trav.status_code = 200
        r_trav.raise_for_status = mock.Mock()
        r_trav.json.return_value = {
            "tag_name": "v9.9.9",
            "html_url": "https://github.com/Fu-Jumping/naiwa-studio/releases/../../evil/repo",
        }
        with mock.patch("app.update_check.requests.get", return_value=r_trav):
            res_trav = check_latest_release("0.1.1")
        self.assertFalse(res_trav["hasUpdate"])
        self.assertEqual(res_trav["url"], "")

        # 3. Draft release ignored
        clear_update_cache()
        r_draft = mock.Mock()
        r_draft.status_code = 200
        r_draft.raise_for_status = mock.Mock()
        r_draft.json.return_value = {
            "tag_name": "v9.9.9",
            "draft": True,
            "html_url": "https://github.com/Fu-Jumping/naiwa-studio/releases/tag/v9.9.9",
        }
        with mock.patch("app.update_check.requests.get", return_value=r_draft):
            res_draft = check_latest_release("0.1.1")
        self.assertFalse(res_draft["hasUpdate"])
        self.assertEqual(res_draft["url"], "")

        # 4. Proxy credentials in exception string scrubbed
        clear_update_cache()
        with mock.patch(
            "app.update_check.requests.get",
            side_effect=requests.ConnectionError("proxy http://alice:topSecretPass99@127.0.0.1:7890 failed"),
        ):
            res_err = check_latest_release("0.1.1")
        self.assertFalse(res_err["hasUpdate"])
        self.assertNotIn("topSecretPass99", res_err.get("error", ""))
        self.assertNotIn("alice", res_err.get("error", ""))

    def test_wave2_prerelease_semver_encoded_traversal_and_non_string_fields(self) -> None:
        # 1. SemVer prerelease precedence and strict non-semver rejection
        self.assertEqual(parse_version_tuple("1foo.2bar"), (0,))
        self.assertEqual(parse_version_tuple("nightly"), (0,))
        self.assertTrue(is_newer_version("0.1.3", "0.1.3-beta.1"))
        self.assertTrue(is_newer_version("0.1.3-beta.2", "0.1.3-beta.1"))
        self.assertTrue(is_newer_version("0.1.3-beta.10", "0.1.3-beta.2"))
        self.assertTrue(is_newer_version("0.1.3-rc.1", "0.1.3-beta.9"))
        self.assertFalse(is_newer_version("0.1.3-beta.1", "0.1.3"))
        self.assertFalse(is_newer_version("nightly", "0.1.3"))
        self.assertFalse(is_newer_version("1foo.2bar", "0.1.3"))

        # 2. Prerelease flag in GitHub API payload is ignored
        clear_update_cache()
        r_pre = mock.Mock(status_code=200)
        r_pre.raise_for_status = mock.Mock()
        r_pre.json.return_value = {
            "tag_name": "v9.9.9-beta.1",
            "prerelease": True,
            "html_url": "https://github.com/Fu-Jumping/naiwa-studio/releases/tag/v9.9.9-beta.1",
        }
        with mock.patch("app.update_check.requests.get", return_value=r_pre):
            res_pre = check_latest_release("0.1.3")
        self.assertFalse(res_pre["hasUpdate"])
        self.assertEqual(res_pre["url"], "")

        # 3. URL-encoded traversal (%2e%2e) and backslash traversal rejected
        for bad_url in (
            "https://github.com/Fu-Jumping/naiwa-studio/releases/%2e%2e/%2e%2e/evil/repo",
            "https://github.com/Fu-Jumping/naiwa-studio/releases/%252e%252e/evil",
            "https://github.com/Fu-Jumping/naiwa-studio/releases/..\\..\\evil",
        ):
            clear_update_cache()
            r_u = mock.Mock(status_code=200)
            r_u.raise_for_status = mock.Mock()
            r_u.json.return_value = {"tag_name": "v9.9.9", "html_url": bad_url}
            with mock.patch("app.update_check.requests.get", return_value=r_u):
                res_u = check_latest_release("0.1.3")
            self.assertFalse(res_u["hasUpdate"], bad_url)
            self.assertEqual(res_u["url"], "", bad_url)

        # 4. Non-string JSON fields handled cleanly without crashing
        clear_update_cache()
        r_ns = mock.Mock(status_code=200)
        r_ns.raise_for_status = mock.Mock()
        r_ns.json.return_value = {"tag_name": ["v9.9.9"], "html_url": 12345, "name": {"a": 1}}
        with mock.patch("app.update_check.requests.get", return_value=r_ns):
            res_ns = check_latest_release("0.1.3")
        self.assertFalse(res_ns["hasUpdate"])
        self.assertIsNone(res_ns["latest"])
        self.assertEqual(res_ns["url"], "")

    def test_wave3_semver_build_metadata_trailing_dash_and_multi_encoded_url(self) -> None:
        # 1. Numeric prerelease ordering, build metadata ignored, final > prerelease
        self.assertTrue(is_newer_version("v0.1.3-rc.10", "v0.1.3-rc.2"))
        self.assertFalse(is_newer_version("v0.1.3-rc.2", "v0.1.3-rc.10"))
        self.assertFalse(is_newer_version("v0.1.3+build.1", "v0.1.3"))
        self.assertFalse(is_newer_version("v0.1.3", "v0.1.3+build.1"))
        self.assertTrue(is_newer_version("v1.0.0", "v1.0.0-alpha.1"))
        self.assertFalse(is_newer_version("v1.0.0-alpha.1", "v1.0.0"))

        # 2. Trailing dash "v0.1.3-" and non-ASCII Unicode digits MUST be rejected as invalid SemVer
        self.assertFalse(is_newer_version("v0.1.3-", "v0.1.3-beta.1"))
        self.assertFalse(is_newer_version("v0.1.3-", "0.1.2"))
        self.assertEqual(parse_version_tuple("١.0.0"), (0,))
        self.assertFalse(is_newer_version("١.0.0", "0.1.3"))

        # 3. Triple-encoded traversal (%25252e%25252e) rejected
        clear_update_cache()
        r_t = mock.Mock(status_code=200)
        r_t.raise_for_status = mock.Mock()
        r_t.json.return_value = {
            "tag_name": "v9.9.9",
            "html_url": "https://github.com/Fu-Jumping/naiwa-studio/releases/%25252e%25252e/evil",
        }
        with mock.patch("app.update_check.requests.get", return_value=r_t):
            res_t = check_latest_release("0.1.3")
        self.assertFalse(res_t["hasUpdate"])
        self.assertEqual(res_t["url"], "")


if __name__ == "__main__":
    unittest.main()
